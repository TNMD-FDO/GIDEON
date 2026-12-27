"""Blind pairs over invented synthesis answers and the panel's fake record."""

import ast
import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from html import escape
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

import test_panel_kit
from test_host_import_boundary import PACKAGE, REPO_ROOT, absolute_targets, iter_imports

from gideon.evaluation import kept_answers, span_grounding
from tools import kits, pairs
from tools.pairs import intake, key, packets, record
from tools.panel import hash_json

DRIVER = Path(__file__).parent / "fixtures/pairs/driver.mjs"
SEED = 987654321
SENTINEL = "INVENTED_BLIND_TEXT"
CALLER = (42001, 42002)
OTHER = (43001, 43002)


def _answer(number: int, writer: str) -> kept_answers.KeptAnswer:
    answer = test_panel_kit._answer(number, 1, 1)
    passage, = answer.passages
    tag = f"{SENTINEL}_{writer}_{number}"
    support = kept_answers.KeptSupport(
        span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID,
        (kept_answers.KeptClaim(number + 1, (1,), span_grounding.SUPPORTED, f"{tag}_claim"),),
    )
    return replace(
        answer, question=f"{SENTINEL} Can the moon court hear toy appeal {number}?",
        answer=f"{tag} A paper rocket may appeal. </script><img src='fiction'>",
        passages=(replace(passage, attribution=f"{tag}_attribution"),), support=support,
    )


class Imports(TestCase):
    """The blind kit depends on shared helpers and stays outside the product."""

    def test_pairs_stands_apart_from_the_other_reader_kits(self) -> None:
        self.check_imports(REPO_ROOT / "tools/pairs", ("tools.judgments", "tools.signoffs"))

    def test_product_does_not_import_blind_pairs(self) -> None:
        self.check_imports(PACKAGE, ("tools.pairs",))

    def check_imports(self, directory: Path, forbidden: tuple[str, ...]) -> None:
        sources = sorted(directory.rglob("*.py"))
        self.assertTrue(sources)
        for path in sources:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in iter_imports(tree, module_level_only=False):
                for name in absolute_targets(node, path):
                    if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
                        self.fail(f"{path.relative_to(REPO_ROOT)}:{node.lineno}: forbidden import {name}")


class PairsKit(TestCase):
    """Both command boundaries over the same two invented files."""

    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.checkout = self.home / "checkout"
        self.checkout.mkdir()
        self.private = self.home / "private"
        self.private.mkdir(mode=0o700)
        self.key_path = self.private / "key.json"
        self.out = self.home / "packet"
        self.page = self.out / "packet.html"
        self.marks = self.checkout / "marks.txt"
        self.record = self.checkout / "marks.jsonl"
        self.host = test_panel_kit.PanelHost()
        self.rows: dict[str, dict[str, Any]] = {}
        read = self.host._read

        def read_run(sql: str) -> str:
            self.host.run_row = next((row for run, row in self.rows.items() if run in sql), {"run_id": None})
            return read(sql)

        self.enterContext(patch.object(self.host, "_read", side_effect=read_run))
        self.paths = [self.home / f"arm-{index}.jsonl" for index in range(2)]
        self.headers = [
            kept_answers.KeptHeader(
                kept_answers.FORMAT, run, test_panel_kit.SLICE, test_panel_kit.PROMPT,
                f"0.0.{index}-fictitious", f"example/{writer}-fictitious", revision * 40,
            )
            for index, (run, writer, revision) in enumerate((
                (test_panel_kit.RUN, "Papercraft", "a"), ("22222222-3333-4444-8555-666666666666", "Origami", "b"),
            ))
        ]
        self.answers = [tuple(_answer(n, writer) for n in range(1, 5)) for writer in ("fox", "owl")]
        for index in range(2):
            self.keep(index)

        # Simulate the private root directory and record ownership at the inode across renames.
        self.private_uid = 0
        real_stat = Path.stat
        private = self.private.resolve()

        def status(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            result = real_stat(path, follow_symlinks=follow_symlinks)
            if path != private:
                return result
            values = list(result)
            values[stat.ST_UID] = self.private_uid
            return os.stat_result(values)

        self.enterContext(patch.object(Path, "stat", status))
        self.enterContext(patch.dict(os.environ, SUDO_UID=str(CALLER[0]), SUDO_GID=str(CALLER[1])))
        self.owners: dict[int, tuple[int, int]] = {}

        def chown(path: Path, uid: int, gid: int) -> None:
            self.owners[path.stat().st_ino] = (uid, gid)

        def fchown(fd: int, uid: int, gid: int) -> None:
            self.owners[os.fstat(fd).st_ino] = (uid, gid)

        self.enterContext(patch.object(os, "chown", side_effect=chown))
        self.enterContext(patch.object(os, "fchown", side_effect=fchown))

    def keep(self, index: int) -> None:
        path, header, answers = self.paths[index], self.headers[index], self.answers[index]
        path.unlink(missing_ok=True)
        pin = kept_answers.write(path, header, answers)
        self.rows[header.run_id] = {
            "run_id": header.run_id, "slice": header.slice, "stack": "ci", "product_version": header.product_version,
            "started_at": test_panel_kit.START.isoformat(), "kept_lines": pin.lines, "kept_sha256": pin.sha256,
            "set_digest": "f" * 64,
            "gradings": [
                {"case_id": answer.case_id, "repeat": answer.repeat, "prompt": answer.judge["prompt"],
                 "score": answer.judge.get("score"), "failed": "failed" in answer.judge}
                for answer in answers
            ],
        }

    def build(self, *flags: str) -> test_panel_kit.RunResult:
        output, errors = StringIO(), StringIO()
        result = packets.main([
            "--incumbent", str(self.paths[0]), "--candidate", str(self.paths[1]),
            "--reader", test_panel_kit.READER, "--seed", str(SEED),
            "--out", str(self.out), "--key", str(self.key_path), *flags,
        ], host=self.host, root=self.checkout, stdout=output, stderr=errors)
        return test_panel_kit.RunResult(result, output.getvalue(), errors.getvalue())

    def assert_content_free(self, text: str) -> None:
        for sentinel in (SENTINEL, test_panel_kit.SENTINEL):
            self.assertNotIn(sentinel, text)

    def success(self, result: test_panel_kit.RunResult) -> None:
        self.assertEqual(result.code, 0, result.streams)
        self.assertEqual(result.stderr, "")
        self.assert_content_free(result.streams)

    def refusal(self, result: test_panel_kit.RunResult, problem: str, fix: str) -> None:
        self.assertEqual(result.code, 1, result.streams)
        self.assertIn(problem, result.streams)
        self.assertIn("Fix:", result.streams)
        self.assertIn(fix, result.streams.partition("Fix:")[2])
        self.assert_content_free(result.streams)

    def deal(self, *flags: str) -> dict[str, Any]:
        self.success(self.build(*flags))
        return json.loads(self.key_path.read_bytes())

    def clear_packet(self) -> None:
        self.page.unlink()
        self.out.rmdir()
        self.key_path.unlink()


class Deal(PairsKit):
    """The private deal binds each reader's exact public view."""

    def test_cap_takes_the_seed_prefix_before_dealing_for_a_reader(self) -> None:
        cases = [answer.case_id for answer in self.answers[0]]
        draw = sorted(cases, key=lambda case: hash_json([SEED, case]))
        for reader in (test_panel_kit.READER, test_panel_kit.SECOND_READER):
            for cap in (1, 2, len(cases) + 1):
                with self.subTest(reader=reader, cap=cap):
                    self.deal("--reader", reader, "--pairs", str(cap))
                    packet = key.load_key(self.key_path)
                    self.assertEqual(packet.cap, cap)
                    self.assertEqual(packet.pairs, min(cap, len(cases)))
                    self.assertCountEqual([item.case_id for item in packet.items], draw[:cap])
                    self.assertEqual(
                        [item.case_id for item in packet.items],
                        sorted(draw[:cap], key=lambda case: hash_json(["order", SEED, reader, case])),
                    )
                    self.clear_packet()

    def test_exclusions_are_distinct_case_ids_before_the_cap(self) -> None:
        left, right = self.answers
        self.headers[0] = replace(self.headers[0], generator_repo="example/Papercraft7-large")
        self.headers[1] = replace(self.headers[1], generator_repo="example/Origami-small")
        self.answers[0] = (
            replace(left[0], answer=f"{SENTINEL} (OrIgAmI), again origami!"),
            replace(left[1], answer=f"{SENTINEL} Written by Origami2.5-large."),
            replace(left[2], answer="Examples: preorigami, papercrafts and origamis."),
            left[3], _answer(5, "fox"),
        )
        self.answers[1] = (
            replace(right[0], answer=f"{SENTINEL} PAPErCRAFT."), right[1],
            replace(right[2], reference="Origami"), replace(right[3], answer="An example only."), _answer(6, "owl"),
        )
        for index in range(2):
            self.keep(index)
        excluded = {left[0].case_id, left[1].case_id, self.answers[0][-1].case_id, self.answers[1][-1].case_id}
        for flags in ((), ("--pairs", "1")):
            with self.subTest(flags=flags):
                result = self.build(*flags)
                self.success(result)
                self.assertIn("unpaired 2", result.stdout)
                self.assertIn("names-a-model 2", result.stdout)
                packet = key.load_key(self.key_path)
                self.assertEqual((packet.unpaired, packet.names_a_model), (2, 2))
                self.assertCountEqual([item.case_id for item in packet.items], [left[3].case_id, left[2].case_id][:packet.cap])
                for case_id in excluded:
                    self.assertIn(case_id, result.stdout)
                    self.assertNotIn(case_id, self.key_path.read_text())
                page = self.page.read_text()
                for answer in (self.answers[0][0], self.answers[0][1], self.answers[1][0]):
                    self.assertNotIn(answer.answer, page)
                self.clear_packet()

    def test_rebuild_and_second_reader(self) -> None:
        first = self.deal()
        self.assertEqual(self.host.events, ["run", "run"])
        page, payload = self.page.read_bytes(), self.key_path.read_bytes()
        self.clear_packet()
        self.deal()
        self.assertEqual((self.page.read_bytes(), self.key_path.read_bytes()), (page, payload))
        self.clear_packet()
        second = self.deal("--reader", test_panel_kit.SECOND_READER)
        self.assertCountEqual([item["case_id"] for item in first["items"]], [item["case_id"] for item in second["items"]])
        self.assertNotEqual([item["case_id"] for item in first["items"]], [item["case_id"] for item in second["items"]])
        self.assertNotEqual(
            {item["case_id"]: item["arm_a"] for item in first["items"]},
            {item["case_id"]: item["arm_a"] for item in second["items"]},
        )

    def test_offline_page_uses_the_panel_palette_and_only_closed_choices(self) -> None:
        self.deal()
        page = self.page.read_text(encoding="utf-8")
        panel = (REPO_ROOT / "tools/panel/templates/packet.html").read_text(encoding="utf-8")
        palette = r"(?m)^[ \t]*:root\s*\{[^}]*\}"
        [expected] = re.findall(palette, panel)
        self.assertEqual(re.findall(palette, page), [expected])

        self.assertNotRegex(page, r"(?i)<script\b[^>]*\bsrc\s*=")
        markup = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", page, flags=re.DOTALL | re.IGNORECASE)
        self.assertNotRegex(markup, r"(?i)<(?:link|iframe|img|embed|object|base|textarea)\b|\bcontenteditable\b")
        self.assertNotRegex(markup, r"(?i)\b(?:href|src|srcset|poster|action|formaction)\s*=")
        self.assertNotRegex(page, r"(?i)https?://|@import|\burl\s*\(")
        self.assertNotRegex(page, r"\bfetch\s*\(|XMLHttpRequest|WebSocket|EventSource|sendBeacon")
        inputs = re.findall(r"(?i)<input\b[^>]*>", markup)
        self.assertTrue(inputs)
        for control in inputs:
            self.assertIn('type="radio"', control)
        choices = re.findall(
            r'<input type="radio" data-mark="code" value="([^"]+)"><span><strong>\1</strong> · ([^<]+)</span>',
            markup,
        )
        self.assertEqual(len(choices), 6)
        self.assertEqual(choices, list(zip(pairs.REASON_CODES, map(escape, packets._SENTENCES), strict=True)))

    def test_key_and_page_hashes_and_reader_material(self) -> None:
        manifest = self.deal()
        page = self.page.read_text(encoding="utf-8")
        embedded = re.search(r'<script id="packet" type="application/json">(.*?)</script>', page, re.DOTALL)
        assert embedded is not None
        packet = json.loads(embedded[1])
        self.assertEqual(packet["digest"], manifest["digest"])
        self.assertEqual(packet["prefix"], pairs.digest_prefix(manifest["digest"]))
        self.assertEqual(packet["prefix"], manifest["digest"][:16])
        self.assertIn('link.download = "pairs-" + packet.reader + "-" + packet.prefix + ".txt";', page)
        self.assertEqual(tuple(manifest), pairs.KEY_KEYS)
        self.assertEqual(manifest["digest"], hash_json({k: v for k, v in manifest.items() if k != "digest"}))
        loaded = key.load_key(self.key_path)
        self.assertEqual(loaded.digest, manifest["digest"])
        self.assert_content_free(repr(loaded) + self.key_path.read_text(encoding="utf-8"))
        for path in self.paths:
            self.assert_content_free(repr(packets._read(path)))
        self.assertNotIn("</script><img", page)
        for word in (*pairs.ARMS, str(SEED), "judge", "failure_modes", "score"):
            self.assertNotIn(word, page)
        for header, answers in zip(self.headers, self.answers, strict=True):
            for private in (header.run_id, header.generator_repo, header.generator_repo.split("/")[-1],
                            header.generator_revision, header.judge_prompt):
                self.assertNotIn(private, page)
            for answer in answers:
                passage, = answer.passages
                for hidden in (answer.case_id, answer.message_id, passage.chunk_id, answer.reference, answer.judge["reason"]):
                    self.assertNotIn(str(hidden), page)
                for field in answer.judge:
                    self.assertNotIn(f'"{field}"', page)
        for item, pair in zip(loaded.items, packet["pairs"], strict=True):
            self.assertEqual(item.content_hash, hash_json(pair))
            self.assertEqual(pair["ordinal"], item.ordinal)
            for arm, answers in zip(pairs.ARMS, self.answers, strict=True):
                answer = next(answer for answer in answers if answer.case_id == item.case_id)
                self.assertEqual(pair["question"], answer.question)
                card = pair["A" if item.arm_a == arm else "B"]
                self.assertEqual(card["answer"], answer.answer)
                self.assertEqual(card["passages"], [
                    {"number": passage.number, "caption": passage.caption, "attribution": passage.attribution, "text": passage.text}
                    for passage in answer.passages
                ])
                assert answer.support is not None
                self.assertEqual(item.claims[arm], tuple(claim.ordinal for claim in answer.support.claims))
                self.assertEqual(card["points"], [
                    {"text": claim.text, "passages": list(claim.passages)} for claim in answer.support.claims
                ])
                for result in (answer.support.definition, answer.support.prompt, *(claim.result for claim in answer.support.claims)):
                    # A closed preference code can contain a verdict as part of a longer word.
                    self.assertNotIn(json.dumps(result), page)
        self.assertEqual(sha256(self.key_path.read_bytes()).hexdigest(), "d9189702553f8502b980315c0cf65f64afc39519f2d54e225fdadf099275a37e")
        self.assertEqual(sha256(self.page.read_bytes()).hexdigest(), "dbdfa857a9b9d5b723921a2612e64f48b55fd6edcd4bbfc9a8afa51f5cfb6b18")

    def test_digest_binds_each_field_independently(self) -> None:
        original = self.deal()

        def visit(value: Any, path: tuple[str | int, ...]) -> None:
            if isinstance(value, (dict, list)):
                entries = value.items() if isinstance(value, dict) else enumerate(value)
                for name, child in entries:
                    if name != "digest":
                        visit(child, (*path, name))
                return
            with self.subTest(path=path):
                changed = deepcopy(original)
                parent: Any = changed
                for field in path[:-1]:
                    parent = parent[field]
                parent[path[-1]] = value + 1 if type(value) is int else f"{value}-changed"
                self.assertNotEqual(pairs.key_digest(changed), original["digest"])
                self.key_path.write_text(json.dumps(changed), encoding="utf-8")
                with self.assertRaises(key.OrderKeyError):
                    key.load_key(self.key_path)

        visit(original, ())

    def test_only_the_sender_owns_the_page_and_only_root_owns_the_key(self) -> None:
        self.deal()
        self.assertEqual(list(self.out.iterdir()), [self.page])
        self.assertEqual(list(self.private.iterdir()), [self.key_path])
        for path, owner in ((self.page, CALLER), (self.out, CALLER), (self.key_path, (0, 0))):
            self.assertEqual(self.owners[path.stat().st_ino], owner)
            if path.is_file():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class BuilderRefusals(PairsKit):
    """Every refusal has a remedy and leaves the destinations untouched."""

    def refused(self, problem: str, fix: str, *flags: str) -> None:
        self.refusal(self.build(*flags), problem, fix)
        self.assertFalse(self.out.exists())
        self.assertEqual(list(self.private.iterdir()), [])

    def test_caller_and_arguments(self) -> None:
        self.host.uid = 1
        self.refused("root privileges", "sudo")
        self.host.uid = 0
        self.refused("invalid reader", "--reader", "--reader", "unknown-1")
        self.refused("pair count", "--pairs", "--pairs", "0")
        self.refused("same file", "distinct", "--candidate", str(self.paths[0]))
        link = self.home / "second-name"
        link.hardlink_to(self.paths[0])
        self.refused("same file", "distinct", "--candidate", str(link))
        self.refused("inside the checkout", "Move", "--incumbent", str(self.checkout / "kept"))
        self.refused("inside the checkout", "empty", "--out", str(self.checkout / "out"))
        self.refused("not empty", "empty", "--out", str(self.home))
        self.refused("inside the checkout", "0700", "--key", str(self.checkout / "key"))
        self.refused("packet directory", "0700", "--key", str(self.out / "key"))
        self.refused("cannot be checked", "0700", "--key", str(self.home / "absent" / "key"))
        self.assertEqual(self.host.events, [])

    def test_unresolvable_paths_and_unreadable_input(self) -> None:
        resolve = Path.resolve
        blocked = self.home / "blocked"

        def resolve_path(path: Path, strict: bool = False) -> Path:
            if path == blocked:
                raise PermissionError(SENTINEL)
            return resolve(path, strict=strict)

        with patch.object(Path, "resolve", resolve_path):
            self.refused("kept paths cannot", "kept", "--candidate", str(blocked))
            self.refused("output path cannot", "empty", "--out", str(blocked))
            self.refused("key path cannot", "0700", "--key", str(blocked / "key"))
        with patch.object(Path, "is_file", side_effect=OSError(SENTINEL)):
            self.refused("kept input cannot be checked", "--keep")
        self.assertEqual(self.host.events, [])

    def test_existing_destinations_are_untouched(self) -> None:
        self.key_path.write_text(SENTINEL)
        self.refusal(self.build(), "already exists", "0700")
        self.assertFalse(self.out.exists())
        self.assertEqual(self.key_path.read_text(), SENTINEL)
        self.key_path.unlink()
        self.out.mkdir()
        self.page.write_text(SENTINEL)
        self.refusal(self.build(), "not empty", "empty")
        self.assertEqual(self.page.read_text(), SENTINEL)
        self.assertFalse(self.key_path.exists())

    def test_foreign_owner_and_group_or_world_write(self) -> None:
        for uid, mode in ((OTHER[0], 0o700), (0, 0o720), (0, 0o702)):
            with self.subTest(uid=uid, mode=mode):
                self.private_uid = uid
                self.private.chmod(mode)
                self.refused("not controlled by root", "0700")
        self.assertEqual(self.host.events, [])

    def test_bad_kept_inputs_before_any_record_read(self) -> None:
        self.refused("readable file", "--keep", "--candidate", str(self.home / "missing"))
        self.paths[1].write_text(SENTINEL)
        self.refused("findings", "--keep")
        left, right = self.headers
        for header, problem, fix in (
            (replace(right, slice="fictitious-slice"), "support-reading format", "--keep"),
            (replace(right, run_id=SENTINEL), "invalid run id", "recorded"),
            (replace(right, run_id=left.run_id), "one run", "distinct"),
            (replace(right, generator_repo=left.generator_repo, generator_revision=left.generator_revision),
             "same generator", "--rehearsal"),
        ):
            with self.subTest(problem=problem):
                self.headers[1] = header
                self.keep(1)
                self.refused(problem, fix)
        self.headers[1] = right
        first = self.answers[1][0]
        self.answers[1] = (first, replace(first, repeat=2))
        self.keep(1)
        self.refused("more than one answer", "--keep")
        self.assertEqual(self.host.events, [])

    def test_legacy_format_has_no_support_reading(self) -> None:
        rows = [json.loads(line) for line in self.paths[1].read_bytes().splitlines()]
        rows[0]["format"] = 2
        for row in rows[1:]:
            del row["support"]
            for passage in row["passages"]:
                del passage["attribution"]
        self.paths[1].write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.refused("support-reading format", "--keep")

    def test_failed_metrics_read_does_not_echo_diagnostics_or_read_the_other_run(self) -> None:
        with patch.object(self.host, "run", return_value=CompletedProcess([], 1, SENTINEL, SENTINEL)) as command:
            self.refused("read failed", "logs")
            command.assert_called_once()

    def test_record_holds_both_pins_set_and_stack(self) -> None:
        for header in self.headers:
            row = self.rows[header.run_id]
            for change, problem, fix in (
                ({"run_id": None}, "no matching", "recorded"),
                ({"slice": "other"}, "no matching", "recorded"),
                ({"kept_lines": None, "kept_sha256": None}, "no recorded kept pin", "--rehearsal"),
                ({"kept_sha256": "0" * 64}, "does not match", "original"),
                ({"set_digest": "e" * 64}, "set digests", "same set"),
                ({"stack": "production"}, "stacks", "same set"),
            ):
                with self.subTest(run=header.run_id, change=change), patch.dict(row, change):
                    self.refused(problem, fix)
                    if "kept_sha256" in change and change["kept_sha256"]:
                        self.refused(problem, fix, "--rehearsal")

    def test_rehearsal_admits_an_unpinned_second_run_of_one_generator(self) -> None:
        left, right = self.headers
        self.headers[1] = replace(right, generator_repo=left.generator_repo, generator_revision=left.generator_revision)
        self.keep(1)
        self.rows[right.run_id].update(kept_lines=None, kept_sha256=None)
        result = self.build("--rehearsal")
        self.success(result)
        self.assertIn("unpinned rehearsal", result.stdout)
        self.assertIsNone(key.load_key(self.key_path).candidate.kept_pin)

    def test_every_shared_pair_names_a_model_and_the_rest_are_unpaired(self) -> None:
        left, right = self.answers
        self.answers[0] = (replace(left[0], answer=f"{SENTINEL} Origami!"), left[1], left[2])
        self.answers[1] = (right[0], replace(right[1], answer=f"{SENTINEL} pApErCrAfT-based"), right[3])
        for index in range(2):
            self.keep(index)
        result = self.build("--pairs", "1")
        self.refusal(result, "no pairs left", "share at least one")
        self.assertIn("unpaired 2", result.stdout)
        self.assertIn("names-a-model 2", result.stdout)
        for answer in left:
            self.assertIn(answer.case_id, result.stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.key_path.exists())

    def test_no_shared_case_or_different_questions(self) -> None:
        left, right = self.answers
        self.answers[1] = tuple(replace(answer, question=SENTINEL) for answer in right)
        self.keep(1)
        self.refused(f"{len(left)} questions differ", "identical questions")
        self.answers[1] = (_answer(9, "owl"),)
        self.keep(1)
        self.refused("no pairs", "share at least one")

    def test_failed_order_key_write_removes_the_staged_page(self) -> None:
        replace_file = os.replace

        def fail_key(source: str, destination: Path) -> None:
            if destination == self.key_path:
                raise OSError(SENTINEL)
            replace_file(source, destination)

        with patch.object(os, "replace", side_effect=fail_key):
            self.refused("cannot be published", "0700")
        self.assertFalse(list(self.home.glob(".pairs-*")))

    def test_template_and_publish_failures_leave_neither_file(self) -> None:
        with patch.object(packets, "TEMPLATE_PATH", self.home / "absent"):
            self.refused("template", "Restore")

        def fail_rename(staging: Path, target: Path) -> None:
            self.assertTrue(self.key_path.is_file())
            self.assertTrue((staging / "packet.html").is_file())
            self.assertEqual(target, self.out)
            raise OSError(SENTINEL)

        with patch.object(Path, "replace", fail_rename):
            self.refused("cannot be published", "0700")
        self.assertFalse(list(self.home.glob(".pairs-*")))


class Preferences(PairsKit):
    """One complete sitting or no change to the record."""

    def packet(self, *flags: str) -> key.Key:
        self.deal(*flags)
        loaded = key.load_key(self.key_path)
        self.header = f"pairs: {loaded.reader} {pairs.digest_prefix(loaded.digest)} 2026-12-16"
        self.marks.write_text(
            f"{self.header}\n"
            "1 prefer A clearer\n1 A 1 right\n1 B 1 wrong\n"
            "2 prefer B better-supported\n2 A 1 wrong\n2 B 1 right\n"
            "3 prefer same -\n3 A 1 right\n3 B 1 right\n"
            "4 prefer A more-complete\n4 A 1 wrong\n4 B 1 wrong\n",
            encoding="utf-8",
        )
        return loaded

    def take(self, *flags: str) -> test_panel_kit.RunResult:
        output, errors = StringIO(), StringIO()
        result = intake.main([
            str(self.key_path.relative_to(self.home)), str(self.marks.relative_to(self.home)), "--record",
            str(self.record.relative_to(self.home)), *flags,
        ], host=self.host, root=self.home, stdout=output, stderr=errors)
        return test_panel_kit.RunResult(result, output.getvalue(), errors.getvalue())

    def download(self, actions: Sequence[tuple[int, str, str] | str]) -> bytes:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required; run python3 -m tools.environment for the environment check and fix")
        assert node is not None
        page = self.page.read_text(encoding="utf-8")
        script = re.search(r'<script id="marks">(.*?)</script>', page, re.DOTALL)
        data = re.search(r'<script id="packet" type="application/json">(.*?)</script>', page, re.DOTALL)
        assert data is not None and script is not None
        result = subprocess.run(
            [node, str(DRIVER)], input=json.dumps({
                "script": script[1], "packet": json.loads(data[1]), "actions": actions, "date": "2026-12-16",
            }).encode(), capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return result.stdout

    def test_page_marks_survive_restore_and_unblind_to_claim_ordinals(self) -> None:
        packet = self.packet()
        actions: list[tuple[int, str, str] | str] = [
            (1, "preference", "A"), (1, "code", "clearer"),
            (2, "preference", "B"), (2, "code", "better-supported"),
            (3, "preference", "A"), (3, "code", "more-accurate"),
            (4, "preference", "A"), (4, "code", "more-complete"),
        ]
        self.assertFalse(self.download(actions))
        for ordinal, left, right in ((1, "right", "wrong"), (2, "wrong", "right"), (3, "right", "right"), (4, "wrong", "wrong")):
            actions.extend(((ordinal, "A-1", left), (ordinal, "B-1", right)))
        self.assertFalse(self.download(actions[:-1]))
        self.assertFalse(self.download([*actions, (2, "preference", "A"), "restore"]))
        actions.extend(("restore", (3, "preference", "same"), "restore"))
        returned = self.download(actions)
        self.assertEqual(returned, self.marks.read_bytes())
        header, *lines = returned.decode("utf-8").splitlines()
        self.assertEqual(header, self.header)
        for line in lines:
            words = line.split()
            self.assertEqual(len(words), 4)
            ordinal_text, kind, value, code = words
            self.assertIn(int(ordinal_text), range(1, packet.pairs + 1))
            if kind == "prefer":
                self.assertIn(value, pairs.PREFERENCES)
                if value == "same":
                    self.assertEqual(code, "-")
                else:
                    self.assertIn(code, pairs.REASON_CODES)
            else:
                self.assertIn(kind, pairs.SIDES)
                self.assertEqual(value, "1")
                self.assertIn(code, pairs.POINT_MARKS)
        self.marks.write_bytes(returned)
        self.success(self.take())
        data = self.record.read_bytes()
        self.assert_content_free(data.decode("utf-8"))
        result = record.parse_bytes(data)
        self.assert_content_free(repr(result))
        self.assertFalse(result.findings)
        self.assertIsNone(result.preferences[2].reason)
        expected = []
        for line in returned.decode().splitlines()[1:]:
            raw_ordinal, side, position, value = line.split()
            if side == "prefer":
                continue
            item = packet.items[int(raw_ordinal) - 1]
            arm = item.arm_a if side == "A" else next(name for name in pairs.ARMS if name != item.arm_a)
            expected.append((item.ordinal, item.case_id, arm, item.claims[arm][int(position) - 1], value))
        self.assertEqual(
            [(point.ordinal, point.case_id, point.arm, point.claim_ordinal, point.mark) for point in result.points],
            expected,
        )

    def test_one_answer_without_support_and_one_with_two_nonconsecutive_claims(self) -> None:
        first, second = self.answers[0][0], self.answers[1][0]
        assert second.support is not None
        claim, = second.support.claims
        passage, = second.passages
        extra = replace(passage, number=3, chunk_id="invented-second-chunk", caption=f"{SENTINEL}_other")
        support = replace(second.support, claims=(
            replace(claim, passages=(1, 3)), replace(claim, ordinal=9, text=f"{SENTINEL}_other_claim", passages=(3,)),
        ))
        self.answers[0] = (replace(first, support=None),)
        self.answers[1] = (replace(second, support=support, passages=(passage, extra)),)
        self.keep(0)
        self.keep(1)
        self.deal()
        packet = key.load_key(self.key_path)
        item, = packet.items
        side = "A" if item.arm_a == "candidate" else "B"
        page = self.page.read_text(encoding="utf-8")
        embedded = re.search(r'<script id="packet" type="application/json">(.*?)</script>', page, re.DOTALL)
        assert embedded is not None
        pair, = json.loads(embedded[1])["pairs"]
        empty = pair["B" if side == "A" else "A"]
        self.assertEqual(empty, {"answer": first.answer, "points": [], "passages": []})
        self.assertEqual([point["passages"] for point in pair[side]["points"]], [[1, 3], [3]])
        self.assertEqual([passage["number"] for passage in pair[side]["passages"]], [1, 3])
        self.assertEqual(item.claims, {"incumbent": (), "candidate": (claim.ordinal, 9)})
        actions = [(1, "preference", "same"), (1, side + "-1", "wrong")]
        self.assertFalse(self.download(actions))
        returned = self.download([*actions, (1, side + "-2", "right"), "restore"])
        self.assertEqual(returned.decode().splitlines()[1:], ["1 prefer same -", f"1 {side} 1 wrong", f"1 {side} 2 right"])
        self.marks.write_bytes(returned)
        self.success(self.take())
        result = record.parse_bytes(self.record.read_bytes())
        self.assertFalse(result.findings)
        preference, = result.preferences
        self.assertEqual((preference.incumbent_points, preference.candidate_points), (0, 2))
        self.assertEqual([(mark.arm, mark.claim_ordinal, mark.mark) for mark in result.points],
                         [("candidate", claim.ordinal, "wrong"), ("candidate", 9, "right")])

    # The fixture's seed deals cases 2,4,3,1 to the first reader (candidate on A for 2 and 3)
    # and 4,2,3,1 to the second (incumbent on A throughout). A cap drops the tail by seed rank.
    def sitting(self, *, second: bool = False, cap: int | None = None, rehearsal: bool = False) -> str:
        if self.page.exists():
            self.clear_packet()
        flags = ["--reader", test_panel_kit.SECOND_READER if second else test_panel_kit.READER]
        if cap is not None:
            flags.extend(("--pairs", str(cap)))
        if rehearsal:
            flags.append("--rehearsal")
        packet = self.packet(*flags)
        one, two, three, four = (answer.case_id for answer in self.answers[0])
        if second:
            by_case = {
                four: ("A more-accurate", "right", "right"),
                two: ("B clearer", "wrong", "right"),
                three: ("B more-concise", "wrong", "right"),
                one: ("same -", "right", "wrong"),
            }
        else:
            by_case = {
                two: ("A clearer", "wrong", "right"),
                four: ("B better-supported", "right", "wrong"),
                three: ("same -", "wrong", "right"),
                one: ("A more-complete", "wrong", "right"),
            }
        lines = [self.header]
        for item in packet.items:
            preference, a, b = by_case[item.case_id]
            lines.extend((
                f"{item.ordinal} prefer {preference}", f"{item.ordinal} A 1 {a}", f"{item.ordinal} B 1 {b}",
            ))
        self.marks.write_text("\n".join(lines) + "\n", encoding="utf-8")
        result = self.take("--rehearsal") if rehearsal else self.take()
        self.success(result)
        return result.stdout

    def test_reading_for_one_reader_and_pooled(self) -> None:
        output = self.sitting()
        for label in (test_panel_kit.READER, "pooled"):
            self.assertIn(f"{label} → 4 pairs, incumbent 1, candidate 2, same 1, side A preferred 50.0% (2/4)", output)
            self.assertIn(f"{label} points wrong → incumbent 25.0% (1/4), candidate 75.0% (3/4)", output)
            self.assertIn(f"{label} incumbent reasons → clearer 0, better-organized 0, more-complete 1", output)
            self.assertIn(f"{label} candidate reasons → clearer 1, better-organized 0, more-complete 0", output)
            self.assertIn("better-supported 1", output)
        self.assertIn("0 shared pairs, unanimous not measurable, no reader preferred the incumbent not measurable", output)
        self.assertNotIn("interval", output)

    def test_two_readers_agree_on_one_case_and_neither_prefers_the_incumbent_on_two(self) -> None:
        self.sitting()
        output = self.sitting(second=True)
        self.assertIn(f"{test_panel_kit.READER} → 4 pairs, incumbent 1, candidate 2, same 1, side A preferred 50.0% (2/4)", output)
        self.assertIn(f"{test_panel_kit.SECOND_READER} → 4 pairs, incumbent 1, candidate 2, same 1, side A preferred 25.0% (1/4)", output)
        self.assertIn(f"{test_panel_kit.SECOND_READER} points wrong → incumbent 50.0% (2/4), candidate 25.0% (1/4)", output)
        self.assertIn("pooled → 8 pairs, incumbent 2, candidate 4, same 2, side A preferred 37.5% (3/8)", output)
        self.assertIn("pooled points wrong → incumbent 37.5% (3/8), candidate 50.0% (4/8)", output)
        self.assertIn("pooled incumbent reasons → clearer 0, better-organized 0, more-complete 1, more-accurate 1", output)
        self.assertIn(
            "pooled candidate reasons → clearer 2, better-organized 0, more-complete 0, more-accurate 0, "
            "better-supported 1, more-concise 1", output,
        )
        self.assertIn("4 shared pairs, unanimous 25.0% (1/4), no reader preferred the incumbent 50.0% (2/4)", output)
        self.assertNotIn("interval", output)

    def test_different_caps_count_only_shared_cases_for_agreement(self) -> None:
        # First sees cases 2,4,3; second sees 4,3. Only case 3 has no vote for the incumbent.
        self.sitting(cap=3)
        output = self.sitting(second=True, cap=2)
        self.assertIn(f"{test_panel_kit.READER} → 3 pairs", output)
        self.assertIn(f"{test_panel_kit.SECOND_READER} → 2 pairs", output)
        self.assertIn("pooled → 5 pairs, incumbent 1, candidate 3, same 1", output)
        self.assertIn("2 shared pairs, unanimous 0.0% (0/2), no reader preferred the incumbent 50.0% (1/2)", output)

    def test_rehearsal_stays_apart_and_only_the_ordered_run_pair_enters_the_reading(self) -> None:
        rehearsal = self.sitting(second=True, rehearsal=True)
        self.assertIn("rehearsal, no reading counts it", rehearsal)
        self.assertNotIn("reading:", rehearsal)
        self.headers.reverse()
        self.answers.reverse()
        self.keep(0)
        self.keep(1)
        self.sitting(second=True)
        self.headers.reverse()
        self.answers.reverse()
        self.keep(0)
        self.keep(1)
        output = self.sitting()
        self.assertNotIn(test_panel_kit.SECOND_READER, output)
        self.assertIn("pooled → 4 pairs, incumbent 1, candidate 2, same 1", output)
        self.assertIn("pooled points wrong → incumbent 25.0% (1/4), candidate 75.0% (3/4)", output)
        self.assertIn("0 shared pairs", output)
        parsed = record.parse_bytes(self.record.read_bytes())
        self.assertFalse(parsed.findings)
        self.assertEqual(len(parsed.preferences), 12)

    def test_preference_round_trip_and_replay(self) -> None:
        packet = self.packet()
        proposed = self.take("--dry-run")
        self.success(proposed)
        self.assertIn("proposed 4 preferences", proposed.stdout)
        self.assertFalse(self.record.exists())
        result = self.take()
        self.success(result)
        self.assertIn("recorded 4 pairs", result.stdout)
        data = self.record.read_bytes()
        self.assertTrue(data.endswith(b"\n"))
        self.assertNotIn(SENTINEL, data.decode())
        self.assertEqual(self.owners[self.record.stat().st_ino], CALLER)
        parsed = record.parse_bytes(data)
        self.assertFalse(parsed.findings)
        self.assertEqual(len(parsed.preferences), packet.pairs)
        choices = (("A", "clearer"), ("B", "better-supported"), ("same", None), ("A", "more-complete"))
        totals = dict.fromkeys((*pairs.ARMS, "same"), 0)
        self.assertEqual(len(parsed.points), 2 * packet.pairs)
        lines = iter(data.splitlines())
        for item, (side, reason) in zip(packet.items, choices, strict=True):
            raw = next(lines)
            row = json.loads(raw)
            preferred = side
            if side == "A":
                preferred = item.arm_a
            elif side == "B":
                preferred = "candidate" if item.arm_a == "incumbent" else "incumbent"
            totals[preferred] += 1
            self.assertEqual(tuple(row), record.PREFERENCE_KEYS)
            self.assertEqual(row, {
                "record_format": pairs.RECORD_FORMAT, "sort": "preference", "kind": packet.kind,
                "packet_digest": packet.digest, "reader": packet.reader, "sat_on": "2026-12-16",
                "incumbent_run_id": self.headers[0].run_id, "candidate_run_id": self.headers[1].run_id,
                "ordinal": item.ordinal, "case_id": item.case_id, "pairs": packet.pairs,
                "incumbent_points": 1, "candidate_points": 1, "preferred": preferred,
                "reason": reason, "arm_a": item.arm_a,
            })
            for _ in pairs.SIDES:
                point = json.loads(next(lines))
                self.assertEqual(tuple(point), record.POINT_KEYS)
                self.assertEqual(point["sort"], "point")
                self.assertEqual(point["case_id"], item.case_id)
                self.assertEqual(point["claim_ordinal"], item.claims[point["arm"]][0])
        self.assertIsNone(next(lines, None))
        for word, count in totals.items():
            self.assertIn(f"{word} {count}", result.stdout)
        for flags in ((), ("--dry-run",)):
            self.refusal(self.take(*flags), "already recorded", "existing record")
            self.assertEqual(self.record.read_bytes(), data)

    def test_a_rebuilt_packet_cannot_count_a_reader_twice(self) -> None:
        self.packet()
        self.success(self.take())
        data = self.record.read_bytes()
        self.clear_packet()
        self.packet("--seed", str(SEED + 1))
        for flags in ((), ("--dry-run",)):
            self.refusal(self.take(*flags), "already has 4 of these pairs recorded", "first return")
            self.assertEqual(self.record.read_bytes(), data)

    def test_a_linked_record_is_refused_before_any_write(self) -> None:
        self.packet()
        target = self.home / "elsewhere.jsonl"
        target.write_bytes(b"")
        self.record.symlink_to(target)
        self.refusal(self.take(), "symbolic link", "record file itself")
        self.assertTrue(self.record.is_symlink())
        self.assertEqual(target.read_bytes(), b"")

    def test_lock_covers_the_read_and_dry_run_and_retry(self) -> None:
        self.packet()
        with kits.directory_lock(self.record.parent):
            for flags in ((), ("--dry-run",)):
                self.refusal(self.take(*flags), "holds the lock", "retry")
                self.assertFalse(self.record.exists())
        self.success(self.take())
        self.assertEqual(len(record.parse_bytes(self.record.read_bytes()).preferences), 4)

    def test_append_preserves_existing_bytes_and_owner(self) -> None:
        first = self.packet()
        with patch.dict(os.environ, SUDO_UID="", SUDO_GID=""):
            self.success(self.take())
        owner = self.record.stat().st_uid, self.record.stat().st_gid
        self.assertEqual(owner, kits.owner_of(self.record.parent))
        self.assertEqual(self.owners[self.record.stat().st_ino], owner)
        # Valid leading whitespace and CRLF would disappear on a reserialization.
        prefix = self.record.read_bytes().replace(b"\n", b"\r\n")
        self.record.write_bytes(b" " + prefix)
        self.clear_packet()
        second = self.packet("--reader", test_panel_kit.SECOND_READER)
        with patch.dict(os.environ, SUDO_UID=str(OTHER[0]), SUDO_GID=str(OTHER[1])):
            self.success(self.take("--dry-run"))
            self.assertEqual(self.record.read_bytes(), b" " + prefix)
            self.success(self.take())
        self.assertEqual(self.owners[self.record.stat().st_ino], owner)
        data = self.record.read_bytes()
        self.assertTrue(data.startswith(b" " + prefix))
        result = record.parse_bytes(data)
        self.assertFalse(result.findings)
        self.assertEqual([mark.packet_digest for mark in result.preferences],
                         [first.digest] * first.pairs + [second.digest] * second.pairs)

    def test_missing_preference_refuses_existing_record_without_repair(self) -> None:
        first = self.packet()
        self.success(self.take())
        lines = self.record.read_bytes().splitlines(keepends=True)
        lines = [line for line in lines if json.loads(line)["ordinal"] != 2 or json.loads(line)["sort"] != "preference"]
        damaged = b"".join(lines)
        result = record.parse_bytes(damaged)
        self.assertFalse(result.preferences)
        self.assertIn(pairs.digest_prefix(first.digest), " ".join(result.findings))
        self.assertIn("missing preference ordinal 2", " ".join(result.findings))
        self.record.write_bytes(damaged)
        self.clear_packet()
        self.packet("--reader", test_panel_kit.SECOND_READER)
        self.refusal(self.take(), "record: refused", "Restore")
        self.assertEqual(self.record.read_bytes(), damaged)

    def test_lost_point_refuses_append_and_identifies_the_pair(self) -> None:
        packet = self.packet()
        self.success(self.take())
        lines = self.record.read_bytes().splitlines(keepends=True)
        missing = next(line for line in lines if json.loads(line)["sort"] == "point" and json.loads(line)["ordinal"] == 2)
        lines.remove(missing)
        damaged = b"".join(lines)
        parsed = record.parse_bytes(damaged)
        self.assertFalse(parsed.preferences or parsed.points)
        detail = " ".join(parsed.findings)
        self.assertIn(pairs.digest_prefix(packet.digest), detail)
        self.assertIn("ordinal 2", detail)
        self.assertIn("missing point", detail)
        self.record.write_bytes(damaged)
        self.clear_packet()
        self.packet("--reader", test_panel_kit.SECOND_READER)
        self.refusal(self.take(), "missing point", "Restore")
        self.assertEqual(self.record.read_bytes(), damaged)

    def test_all_point_findings_are_collected_without_echoing_text(self) -> None:
        self.packet()
        original = self.marks.read_text(encoding="utf-8")
        self.marks.write_text(
            original.replace("1 A 1 right\n", "") +
            f"2 B 1 right\n3 A 2 wrong\n4 A {SENTINEL} right\n4 B 1 {SENTINEL}\n1 B 0 right\n",
        )
        result = self.take()
        self.refusal(result, "marks: refused", "completed marks")
        for problem in ("missing a point", "repeated point", "outside its side", "invalid point number", "invalid point mark"):
            self.assertIn(problem, result.stdout)
        self.assertFalse(self.record.exists())

    def test_foreign_prefix_and_kind_mismatch(self) -> None:
        self.packet()
        original = self.marks.read_bytes()
        self.refusal(self.take("--rehearsal"), "does not match", "Remove --rehearsal")
        self.clear_packet()
        self.packet("--seed", str(SEED + 1))
        self.marks.write_bytes(original)
        self.refusal(self.take(), "digest prefix", "completed marks")
        self.assertFalse(self.record.exists())
        self.clear_packet()
        self.packet("--rehearsal")
        self.refusal(self.take(), "does not match", "Pass --rehearsal")
        self.assertFalse(self.record.exists())
        result = self.take("--rehearsal")
        self.success(result)
        self.assertIn("no reading counts it", result.stdout)
        self.assertNotIn("reading:", result.stdout)
        self.assertEqual({row.kind for row in record.parse_bytes(self.record.read_bytes()).preferences}, {pairs.REHEARSAL})

    def test_marks_findings_are_collected_and_never_echo_a_field(self) -> None:
        self.packet()
        self.marks.write_text(
            f"{SENTINEL}: {SENTINEL} {SENTINEL} 2026-02-30\n"
            f"1 prefer A -\n1 prefer B {SENTINEL}\n2 prefer same clearer\n3 prefer {SENTINEL} -\n"
            f"8 prefer B clearer\n{SENTINEL} prefer A clearer\n4 {SENTINEL}\n",
        )
        result = self.take()
        self.refusal(result, "marks: refused", "completed marks")
        for detail in (
            "invalid marks header", "header reader", "header digest prefix", "invalid header date",
            "missing reason code", "more than once", "unknown reason code", "tie has a reason code",
            "invalid preference", "outside this packet", "invalid ordinal", "unknown mark shape",
            "ordinal 4 is missing a preference",
        ):
            self.assertIn(detail, result.stdout)
        self.assertFalse(self.record.exists())

    def test_record_refusal_keeps_untrusted_words_out_of_findings_and_streams(self) -> None:
        self.packet()
        self.success(self.take())
        rows = self.record.read_bytes().splitlines(keepends=True)
        row = json.loads(rows[1])
        row["mark"] = SENTINEL
        row[test_panel_kit.SENTINEL] = SENTINEL
        rows[1] = json.dumps(row).encode() + b"\n"
        damaged = b"".join(rows)
        parsed = record.parse_bytes(damaged)
        self.assertTrue(parsed.findings)
        self.assert_content_free(repr(parsed))
        self.record.write_bytes(damaged)
        self.refusal(self.take(), "record: refused", "Restore")
        self.assertEqual(self.record.read_bytes(), damaged)

    def test_root_and_key_refusals_do_not_take_marks(self) -> None:
        self.packet()
        self.host.uid = 1
        self.refusal(self.take(), "root privileges", "sudo")
        self.host.uid = 0
        self.key_path.write_text(SENTINEL)
        self.refusal(self.take(), "key: refused", "original order key")
        self.assertFalse(self.record.exists())
