"""The claims packet builder over fictitious kept claims and a fake record."""

import ast
import json
import re
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date, timedelta
from hashlib import sha256
from html import escape
from io import BytesIO
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

import test_panel_kit

from gideon.evaluation import kept_answers, kepthome, panel_record, span_grounding
from gideon.host.render.ci import PRODUCTION_STACK
from tools import kits, panel
from tools.panel import claims, claims_manifest
from tools.panel.manifest import ManifestError


def _support_row(answer: kept_answers.KeptAnswer, *, problem: bool) -> dict[str, Any]:
    document = None
    if answer.support is not None:
        chunks = {passage.number: passage.chunk_id for passage in answer.passages}
        document = span_grounding.row_mapping(span_grounding.Reading(tuple(
            span_grounding.ClaimOutcome(
                claim.ordinal, claim.passages, tuple(chunks[number] for number in claim.passages), claim.result,
            )
            for claim in answer.support.claims
        ), unread=0, citation_only=0))
    return {"case_id": answer.case_id, "repeat": answer.repeat, "problem": problem, "support": document}


class ClaimsFixture(test_panel_kit.PanelFixture):
    def __init__(self, case: TestCase) -> None:
        super().__init__(case, host=test_panel_kit.PanelHost(claims=True))
        supported, unsupported = span_grounding.SUPPORTED, span_grounding.UNSUPPORTED
        specifications = (
            ((2, (1, 3), supported), (5, (3,), unsupported), (9, (1,), "request-failed")),
            ((3, (1,), unsupported), (8, (), "passage-missing")),
            ((4, (1,), supported), (7, (3,), "attribution-missing")),
            ((1, (1,), supported), (2, (1,), unsupported)),
            ((1, (1,), unsupported),),
            ((1, (1,), supported), (6, (3,), unsupported)),
            (),
        )
        answers = []
        for index, (answer, specs) in enumerate(zip(self.answers, specifications, strict=True)):
            first, = answer.passages
            passages = (
                replace(first, attribution=f"{test_panel_kit.SENTINEL}_attribution_{index}_1"),
                replace(first, number=3, chunk_id=f"fictitious-chunk-{index}-3", text=f"{test_panel_kit.SENTINEL}_passage_{index}_3",
                        attribution=None if index == 2 else f"{test_panel_kit.SENTINEL}_attribution_{index}_3"),
            )
            support = None if not specs else kept_answers.KeptSupport(
                span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID,
                tuple(kept_answers.KeptClaim(
                    ordinal, numbers, result, f"{test_panel_kit.SENTINEL}_claim_{index}_{ordinal} <fictitious claim>",
                ) for ordinal, numbers, result in specs),
            )
            answers.append(replace(answer, passages=passages, support=support))
        self.answers = tuple(answers)
        pin = self.rewrite_kept(self.header, self.answers)
        run = self.host.run_row
        del run["gradings"], run["set_digest"]
        run.update(kept_lines=pin.lines, kept_sha256=pin.sha256, rows=[
            _support_row(answer, problem=index == 3) for index, answer in enumerate(self.answers)
        ])

    def replace_kept(self, answers: tuple[kept_answers.KeptAnswer, ...]) -> None:
        pin = self.rewrite_kept(self.header, answers)
        self.host.run_row.update(kept_lines=pin.lines, kept_sha256=pin.sha256)

    def verdicts_file(
        self, manifest: dict[str, Any], verdicts: dict[int, str] | None = None, *,
        sat_on: date = test_panel_kit.SAT_ON, name: str = "panel-verdicts.txt",
    ) -> Path:
        prefix = manifest["digest"][:panel.DIGEST_PREFIX_LENGTH]
        lines = [f"panel: {manifest['reader']} {prefix} {sat_on.isoformat()}"]
        for item in manifest["items"]:
            ordinal = item["ordinal"]
            verdict = item["judge_verdict"] if verdicts is None else verdicts[ordinal]
            lines.append(f"{ordinal} {verdict}")
        path = self.directory / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path


class ClaimsCase(test_panel_kit.KitTestCase):
    fixture: ClaimsFixture

    def setUp(self) -> None:
        self.fixture = ClaimsFixture(self)

    def build_claims(self, *flags: str, **options: Any) -> dict[str, Any]:
        self.assert_success(self.fixture.build("--claims", *flags, **options))
        return self.fixture.manifest(options.get("out"))

    def refuse(self, stage: str | None, problem: str, fix: str, *flags: str, **options: Any) -> test_panel_kit.RunResult:
        before = set(self.fixture.directory.iterdir())
        kept = self.fixture.kept.read_bytes()
        result = self.fixture.build("--claims", *flags, **options)
        self.assert_refusal(result, problem, fix)
        if stage is None:
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr.startswith("panel packets: "), result.streams)
        else:
            stages = ("kept", "record", "draw", "write")
            lines = result.stdout.splitlines()
            self.assertEqual([line.split(":", 1)[0] for line in lines], list(stages[:stages.index(stage) + 1]))
            self.assertTrue(lines[-1].startswith(f"{stage}: refused"), result.streams)
            self.assertEqual(result.stderr, "")
        self.assertFalse(self.fixture.output.exists())
        self.assertEqual(set(self.fixture.directory.iterdir()), before)
        self.assertEqual(self.fixture.kept.read_bytes(), kept)
        return result


class HomeClaims(ClaimsCase):
    def test_claims_match_the_path_form_and_print_only_rows_and_manifest(self) -> None:
        fixture = self.fixture
        paths = fixture.prepare_home()
        named = fixture.build("--claims")
        home = fixture.build("--claims", home=paths.home)
        packet = self.assert_home_bytes(paths, named, home, fixture.output)
        page = (packet / kepthome.PAGE).read_text()
        self.assertIn(f"{test_panel_kit.SENTINEL}_claim_", page)
        self.assert_home_refusal(paths, "occupied", "--claims")

    def test_claims_refusals_leave_no_output_or_diagnostic_text(self) -> None:
        fixture = self.fixture
        run = fixture.prepare_home()
        self.assert_home_refusal(run, "--claims", "--claims", "--first-packet", "a" * 64, enriched=None)
        self.assert_home_refusal(run, "draw:", "--claims", random=0)
        pin = fixture.host.run_row["kept_sha256"]
        fixture.host.run_row["kept_sha256"] = sha256(b"fictional changed pin").hexdigest()
        self.assert_home_refusal(run, "record:", "--claims")
        fixture.host.run_row["kept_sha256"] = pin
        with patch.object(Path, "replace", side_effect=OSError(test_panel_kit.SENTINEL)):
            self.assert_home_refusal(run, "write:", "--claims")
        fixture.replace_kept(tuple(replace(answer, support=None) for answer in fixture.answers))
        run.answers.write_bytes(fixture.kept.read_bytes())
        refused = self.assert_home_refusal(run, "kept:", "--claims")
        self.assertIn("--keep", refused.stdout)
        self.assertNotIn("<file>", refused.stdout)
        run.answers.unlink()
        self.assert_home_refusal(run, "kept:", "--claims")
        self.assertFalse(run.packets.exists())


class ClaimsDraw(ClaimsCase):
    def test_seeded_parts_and_display_order_over_the_kept_claims_are_reproducible(self) -> None:
        fixture = self.fixture
        record_rows = fixture.host.run_row["rows"]
        eligible = [
            (row["case_id"], row["repeat"], claim["ordinal"], claim["verdict"])
            for row in record_rows if not row["problem"] and row["support"] is not None
            for claim in row["support"]["claims"] if "verdict" in claim
        ]
        seed, random_count, enriched_count = 7, 2, 2

        def order(identity: tuple[str, int, int], *prefix: str) -> tuple[str, tuple[str, int, int]]:
            return sha256(json.dumps([*prefix, seed, *identity], separators=(",", ":")).encode()).hexdigest(), identity

        ranked = sorted(eligible, key=lambda entry: order(entry[:3]))
        random = ranked[:random_count]
        enriched = [entry for entry in ranked[random_count:] if entry[3] == span_grounding.UNSUPPORTED][:enriched_count]
        self.assertEqual(len(enriched), enriched_count)
        picks = [(entry, panel_record.RANDOM) for entry in random] + [(entry, panel_record.FAILURE_ENRICHED) for entry in enriched]
        display = sorted(picks, key=lambda pick: order(pick[0][:3], "display"))
        self.assertNotEqual(display, picks)

        result = fixture.build("--claims", seed=seed, random=random_count, enriched=enriched_count)
        self.assert_success(result)
        self.assertEqual([line.split(":", 1)[0] for line in result.stdout.splitlines()], ["kept", "record", "draw", "write"])
        draw = result.stdout.splitlines()[2]
        for detail in ("random 2/2", "failure-enriched 2/2", "failed gradings 1", "passage-missing 1",
                       "attribution-missing 1", "claims on problem rows 2"):
            self.assertIn(detail, draw)
        first = claims_manifest.load_manifest(fixture.manifest_path)
        self.assertEqual(first.eligible_claims, len(eligible))
        self.assertEqual(first.unsupported_claims, sum(entry[3] == span_grounding.UNSUPPORTED for entry in eligible))
        self.assertEqual(first.unkept_claims, 0)
        self.assertEqual(first.drawn, {panel_record.RANDOM: len(random), panel_record.FAILURE_ENRICHED: len(enriched)})
        self.assertEqual([
            (item.ordinal, (item.case_id, item.repeat, item.claim, item.judge_verdict), item.part) for item in first.items
        ], [(ordinal, entry, part) for ordinal, (entry, part) in enumerate(display, 1)])
        self.assertEqual(first.kept_file_pin, kept_answers.pin(fixture.kept.read_bytes()))
        self.assertEqual(first.kept_pin, first.kept_file_pin)
        self.assertEqual((fixture.output / "packet.html").stat().st_mode & 0o777, 0o600)

        other = fixture.directory / "rebuilt"
        self.assert_success(fixture.build("--claims", seed=seed, random=random_count, enriched=enriched_count, out=other))
        for name in ("manifest.json", "packet.html"):
            self.assertEqual((fixture.output / name).read_bytes(), (other / name).read_bytes())
        self.assertEqual(fixture.host.events, ["run", "run"])
        for command, sql in fixture.host.calls:
            self.assertEqual(command, test_panel_kit.READER_PSQL)
            assert sql is not None
            self.assertNotIn("result.judge", sql)
            self.assertEqual(re.findall(r"result\.metrics[^,]*", sql), ["result.metrics ? 'problem'"])

    def test_unkept_eligible_claims_refuse_a_counted_build_and_are_reported_in_rehearsal(self) -> None:
        fixture = self.fixture
        original = deepcopy(fixture.host.run_row["rows"][0])
        assert original["support"] is not None
        eligible = [claim for claim in original["support"]["claims"] if "verdict" in claim]
        failing = [claim for claim in original["support"]["claims"] if "failed" in claim]
        self.assertTrue(failing)
        baseline = fixture.build("--claims", "--rehearsal", out=fixture.directory / "baseline")
        self.assert_success(baseline)
        extra = "research-qa-synthesis-701"
        fixture.host.run_row["rows"].extend((
            original | {"case_id": extra},
            original | {"case_id": "research-qa-synthesis-702", "problem": True},
            original | {"case_id": "research-qa-synthesis-703", "support": original["support"] | {"claims": failing}},
        ))
        result = self.refuse(
            "record", f"{len(eligible)} recorded eligible claims are absent from the kept file",
            "Use a kept run in which every counted synthesis case has a reference",
        )
        self.assertIn(extra, result.stdout)
        self.assertNotIn("research-qa-synthesis-702", result.stdout)
        self.assertNotIn("research-qa-synthesis-703", result.stdout)
        rehearsal = fixture.build("--claims", "--rehearsal")
        self.assert_success(rehearsal)
        self.assertIn(f"unkept eligible claims {len(eligible)}", rehearsal.stdout.splitlines()[1])
        packet = claims_manifest.load_manifest(fixture.manifest_path)
        self.assertEqual(packet.kind, panel_record.REHEARSAL)
        self.assertEqual(packet.unkept_claims, len(eligible))
        self.assertTrue(all(item.case_id != extra for item in packet.items))

        # Left-out counts cover the recorded rows the file does not keep.
        def left_out(stdout: str) -> tuple[int, int]:
            [row] = [line for line in stdout.splitlines() if line.startswith("draw: ok")]
            excluded = sum(int(count) for count in re.findall(
                r"(?:failed gradings|passage-missing|attribution-missing) (\d+)", row,
            ))
            [problem] = re.findall(r"claims on problem rows (\d+)", row)
            return excluded, int(problem)

        (before_excluded, before_problem), (after_excluded, after_problem) = (
            left_out(baseline.stdout), left_out(rehearsal.stdout),
        )
        self.assertEqual(after_excluded - before_excluded, 2 * len(failing))
        self.assertEqual(after_problem - before_problem, len(original["support"]["claims"]))


class ClaimsRefusals(ClaimsCase):
    def test_argument_refusals_run_before_any_stage_or_record_read(self) -> None:
        fixture = self.fixture
        inside = fixture.checkout / "kept.jsonl"
        inside.write_bytes(fixture.kept.read_bytes())
        occupied = fixture.directory / "occupied"
        occupied.mkdir()
        existing = occupied / "existing.txt"
        existing.write_text("Fictitious pre-existing contents.", encoding="utf-8")
        for options, problem, fix in (
            ({"run": None}, "--run is required", "Pass the recorded synthesis run id with --run"),
            ({"enriched": None}, "--enriched is required", "Pass the failure-enriched count with --enriched"),
            ({"random": -1}, "draw counts cannot be negative", "Set --random and --enriched to non-negative counts"),
            ({"enriched": -1}, "draw counts cannot be negative", "Set --random and --enriched to non-negative counts"),
            ({"reader": f"{test_panel_kit.SENTINEL}_reader"}, "reader is not an attorney", "Use a CHU or TRAD attorney role id"),
            ({"kept": inside}, "kept file is inside the checkout", "Move the kept file outside the checkout"),
            ({"out": occupied}, "output directory is not empty", "Choose an empty output directory"),
            ({"out": fixture.checkout / "packet"}, "output is inside the checkout", "Choose an empty output directory"),
        ):
            with self.subTest(problem=problem):
                self.refuse(None, problem, fix, **options)
        fixture.host.uid = 1
        self.refuse(None, "root privileges are required", "Run sudo python3 -B -m tools.panel.packets")
        self.assertEqual(fixture.host.events, [])
        self.assertEqual(list(occupied.iterdir()), [existing])
        self.assertEqual(existing.read_text(encoding="utf-8"), "Fictitious pre-existing contents.")

    def test_kept_header_file_and_prompt_holds_precede_the_record(self) -> None:
        fixture = self.fixture
        malformed = fixture.directory / "bad-kept.jsonl"
        malformed.write_text(f"{test_panel_kit.SENTINEL}_malformed\n", encoding="utf-8")
        self.refuse("kept", "not a readable file", "Use the original kept answers file", kept=fixture.directory / "absent")
        self.refuse("kept", "findings", "Use the original kept answers file", kept=malformed)
        self.refuse("kept", "kept header does not name", "Use the id of the recorded synthesis run", run=str(UUID(int=7)))
        fixture.rewrite_kept(replace(fixture.header, slice="fictitious-other-slice"), fixture.answers)
        self.refuse("kept", "kept header does not name", "Use the id of the recorded synthesis run")
        fixture.rewrite_kept(fixture.header, fixture.answers)
        fixture.rewrite_kept_as_format_two()
        fix = f"Run sudo python3 -m gideon eval run --slice {fixture.header.slice} --keep <file> from this release"
        self.refuse("kept", "no span-grounding support readings", fix)
        self.refuse("kept", "no span-grounding support readings", fix, "--rehearsal")
        fixture.replace_kept(tuple(replace(answer, support=None) for answer in fixture.answers))
        self.refuse("kept", "no span-grounding support readings", fix)
        unknown = tuple(replace(answer, support=replace(answer.support, prompt="fictitious-support@2"))
                        if answer.support is not None else answer for answer in fixture.answers)
        fixture.replace_kept(unknown)
        self.refuse("kept", "no packet verdict wording", fix)
        fixture.replace_kept((fixture.answers[0], *unknown[1:]))
        self.refuse("kept", "kept file has 2 support prompts", fix)
        self.assertEqual(fixture.host.events, [])

    def test_record_identity_pin_and_read_refusals_leave_no_packet(self) -> None:
        fixture = self.fixture
        invalid_id = f"{test_panel_kit.SENTINEL}_run"
        fixture.rewrite_kept(replace(fixture.header, run_id=invalid_id), fixture.answers)
        self.refuse("record", "panel run id is invalid", "Use the UUID of a recorded evaluation run", run=invalid_id)
        self.assertEqual(fixture.host.events, [])
        fixture.replace_kept(fixture.answers)
        run = deepcopy(fixture.host.run_row)
        for change in ({"run_id": str(UUID(int=71))}, {"slice": "fictitious-other-slice"}):
            with self.subTest(field=next(iter(change))):
                fixture.host.run_row = run | change
                self.refuse("record", "no matching recorded synthesis run", "Use the id of the recorded synthesis run")
        fixture.host.run_row = run | {"kept_sha256": sha256(b"Fictitious other kept file.").hexdigest()}
        for flags in ((), ("--rehearsal",)):
            self.refuse("record", "kept file does not match the recorded pin", "Use the original kept answers file", *flags)
        fixture.host.run_row = run.copy()
        fixture.unpin()
        self.refuse("record", "run has no recorded kept pin", "Use a pinned run or pass --rehearsal")
        failed = CompletedProcess((), 6, f"{test_panel_kit.SENTINEL}_stdout", f"{test_panel_kit.SENTINEL}_stderr")
        with patch.object(fixture.host, "run", return_value=failed):
            self.refuse("record", "panel run support read failed (exit 6)", "Run", "--rehearsal")
        rehearsal = fixture.build("--claims", "--rehearsal")
        self.assert_success(rehearsal)
        self.assertIn("unpinned rehearsal", rehearsal.stdout)
        self.assertIsNone(claims_manifest.load_manifest(fixture.manifest_path).kept_pin)

    def test_each_claim_coordinate_and_outcome_is_held_to_the_record(self) -> None:
        fixture = self.fixture
        run = fixture.host.run_row
        source_rows = deepcopy(run["rows"])
        first = source_rows[0]["support"]["claims"][0]
        self.assertGreater(len(first["passages"]), 1)
        for change in (
            {"ordinal": first["ordinal"] + 1},
            {"passages": [first["passages"][0]], "chunk_ids": [first["chunk_ids"][0]]},
            {"chunk_ids": ["fictitious-other-chunk", *first["chunk_ids"][1:]]},
            {"verdict": span_grounding.UNSUPPORTED},
        ):
            with self.subTest(keys=tuple(change)):
                run["rows"] = deepcopy(source_rows)
                run["rows"][0]["support"]["claims"][0].update(change)
                result = self.refuse("record", "1 support readings differ", "Use the original kept answers file")
                self.assertIn(f"{source_rows[0]['case_id']!r}/{source_rows[0]['repeat']}", result.stdout)
        for scenario in ("claim removed", "support dropped", "support added", "row missing", "malformed support"):
            with self.subTest(scenario=scenario):
                run["rows"] = deepcopy(source_rows)
                rows = run["rows"]
                if scenario == "claim removed":
                    del rows[0]["support"]["claims"][0]
                elif scenario == "support dropped":
                    rows[0]["support"] = None
                elif scenario == "support added":
                    rows[-1]["support"] = rows[0]["support"]
                elif scenario == "row missing":
                    del rows[0]
                else:
                    for row in rows[:2]:
                        row["support"] = {"claims": test_panel_kit.SENTINEL}
                    self.refuse("record", "unreadable support documents (2)", "Use a recorded run with readable")
                    continue
                self.refuse("record", "1 support readings differ", "Use the original kept answers file")
        run["rows"] = source_rows
        answer = fixture.answers[0]
        assert answer.support is not None
        fixture.replace_kept((replace(answer, support=replace(answer.support, definition="fictitious-definition@1")),
                              *fixture.answers[1:]))
        self.refuse("record", "1 support readings differ", "Use the original kept answers file")

    def test_empty_draw_and_write_failures_publish_neither_file(self) -> None:
        fixture = self.fixture
        self.refuse("draw", "random part is empty", "Ask for at least one random item", random=0)
        original_rows = fixture.host.run_row["rows"]
        fixture.host.run_row["rows"] = [row | {"problem": True} for row in original_rows]
        self.refuse("draw", "random part is empty (random 0/2", "Ask for at least one random item")
        fixture.host.run_row["rows"] = original_rows
        with patch.object(claims, "TEMPLATE_PATH", fixture.directory / "absent.html"):
            self.refuse("write", "claims template could not be rendered", "Restore the kit's claims template")

        write_atomic = kits.write_atomic

        def fail_manifest(path: Path, payload: bytes, **kwargs: Any) -> None:
            if path.name == fixture.manifest_path.name:
                raise OSError(test_panel_kit.SENTINEL)
            write_atomic(path, payload, **kwargs)

        with patch.object(kits, "write_atomic", side_effect=fail_manifest):
            self.refuse("write", "packet files could not be published", "Choose a writable, empty output directory")


class ClaimsManifest(ClaimsCase):
    def test_digest_binds_every_identity_ground_and_item_field(self) -> None:
        document = self.build_claims()
        digest = document["digest"]
        self.assertEqual(panel.claims_digest(document), digest)
        other_pin = asdict(kept_answers.pin(b"Fictitious other kept bytes.\n"))
        changes = {
            "claims_format": document["claims_format"] + 1,
            "kind": panel_record.REHEARSAL,
            "run_id": str(UUID(int=81)),
            "run_started_at": "2099-01-01T00:00:00+00:00",
            "product_version": "0.0.0-fictitious-claims",
            "stack": PRODUCTION_STACK,
            "kept_pin": other_pin,
            "support_prompt": "fictitious-support@2",
            "reader": test_panel_kit.SECOND_READER,
            "seed": document["seed"] + 1,
            "kept_file_pin": other_pin,
            "eligible_claims": document["eligible_claims"] + 1,
            "unsupported_claims": document["unsupported_claims"] + 1,
            "unkept_claims": document["unkept_claims"] + 1,
            "items": document["items"][:-1],
        }
        self.assertEqual(set(changes), document.keys() - {"asked", "drawn", "digest"})
        for key, value in changes.items():
            with self.subTest(key=key):
                self.assertNotEqual(panel.claims_digest(document | {key: value}), digest)
        for key in ("asked", "drawn"):
            with self.subTest(key=key):
                self.assertEqual(panel.claims_digest(document | {key: {panel_record.RANDOM: 0}}), digest)
        self.assertEqual(panel.claims_digest(document | {"items": list(reversed(document["items"]))}), digest)

        first, *rest = document["items"]
        item_changes = {
            "ordinal": len(document["items"]) + 1,
            "case_id": "research-qa-synthesis-801",
            "repeat": first["repeat"] + 1,
            "claim": first["claim"] + 1,
            "part": next(part for part in (panel_record.RANDOM, panel_record.FAILURE_ENRICHED) if part != first["part"]),
            "judge_verdict": next(word for word in span_grounding.VERDICTS if word != first["judge_verdict"]),
            "content_hash": sha256(b"Fictitious other claim content.").hexdigest(),
        }
        self.assertEqual(item_changes.keys(), first.keys())
        for key, value in item_changes.items():
            with self.subTest(item_key=key):
                self.assertNotEqual(panel.claims_digest(document | {"items": [first | {key: value}, *rest]}), digest)

    def test_manifest_reader_refuses_each_edited_ground_count(self) -> None:
        document = self.build_claims()
        path = self.fixture.directory / "edited-manifest.json"
        for key in ("eligible_claims", "unsupported_claims", "unkept_claims"):
            with self.subTest(key=key):
                self.assert_manifest_refused(path, document | {key: document[key] + 1}, "packet digest does not match")

    def test_manifest_reader_checks_format_before_shape_and_refuses_invalid_fields(self) -> None:
        document = self.build_claims()
        path = self.fixture.directory / "bad-manifest.json"
        self.assert_manifest_refused(path, {"claims_format": document["claims_format"] + 1}, "unsupported claims packet format")
        first, second, *rest = document["items"]
        for index, (key, value) in enumerate((
            ("kind", panel_record.SECOND_READER),
            ("reader", test_panel_kit.SENTINEL),
            ("kept_file_pin", document["kept_file_pin"] | {"lines": 0}),
            ("kept_pin", document["kept_pin"] | {"sha256": test_panel_kit.SENTINEL}),
            ("eligible_claims", -1),
            ("unsupported_claims", True),
            ("unkept_claims", test_panel_kit.SENTINEL),
            ("items", [first | {"unexpected": test_panel_kit.SENTINEL}, second, *rest]),
            ("items", [first | {"judge_verdict": test_panel_kit.SENTINEL}, second, *rest]),
            ("items", [first | {"claim": 0}, second, *rest]),
            ("items", [first, *rest]),
            ("items", [first, second | {"ordinal": first["ordinal"]}, *rest]),
            ("items", [first, first | {"ordinal": second["ordinal"]}, *rest]),
        ), 1):
            with self.subTest(key=key, case=index):
                self.assert_manifest_refused(path, document | {key: value}, "invalid claims packet shape")

    def assert_manifest_refused(self, path: Path, document: dict[str, Any], problem: str) -> None:
        data = json.dumps(document).encode()
        path.write_bytes(data)
        with self.assertRaises(ManifestError) as raised:
            claims_manifest.load_manifest(path)
        error = raised.exception
        self.assertIn(problem, error.problem)
        self.assertTrue(error.fix.endswith(", then retry."))
        self.assertNotIn(test_panel_kit.SENTINEL, str(error) + error.fix)
        self.assertEqual(path.read_bytes(), data)


class ClaimsPage(ClaimsCase):
    def page(self) -> tuple[str, str, claims_manifest.Manifest]:
        self.build_claims(random=20, enriched=0)
        output = self.fixture.output
        source = (output / "packet.html").read_text(encoding="utf-8")
        script, = re.findall(r"<script\s*>(.*?)</script>", source, re.S)
        return source, script, claims_manifest.load_manifest(output / "manifest.json")

    def test_claim_content_is_hashed_and_judge_readings_are_only_in_json(self) -> None:
        source, _, packet = self.page()
        data = re.findall(r'<script type="application/json" id="([^"]+)">(.*?)</script>', source, re.S)
        self.assertEqual([key for key, _ in data], ["judge-readings"])
        self.assertEqual(json.loads(data[0][1]), [entry.judge_verdict for entry in packet.items])
        nonvisible = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.S)
        visible = nonvisible.sub("", source)
        self.assertNotRegex(visible, r"Judge’s verdict:|\bdata-judge|failure-enriched|fictitious-(?:message|chunk|document)")
        self.assertNotRegex(visible, r'<(?:link|iframe|img|embed|object|base)\b|\b(?:src|href|srcset|action|poster)\s*=')
        self.assertEqual(visible.count('<aside class="comparison" hidden></aside>'), len(packet.items))
        self.assertNotIn(test_panel_kit.SENTINEL, self.fixture.manifest_path.read_text(encoding="utf-8"))

        answers = {(answer.case_id, answer.repeat): answer for answer in self.fixture.answers}
        cards = re.findall(r'<section class="item" data-ordinal="(\d+)">(.*?)</aside>\s*</section>', visible, re.S)
        self.assertEqual([int(ordinal) for ordinal, _ in cards], [item.ordinal for item in packet.items])
        for (_, card), entry in zip(cards, packet.items, strict=True):
            with self.subTest(ordinal=entry.ordinal):
                answer = answers[entry.case_id, entry.repeat]
                assert answer.support is not None
                claim = next(claim for claim in answer.support.claims if claim.ordinal == entry.claim)
                tagged = [passage for passage in answer.passages if passage.number in claim.passages]
                self.assertIn(escape(claim.text), card)
                self.assertEqual(re.findall(r"<h3>Passage (.*?)</h3>", card), [
                    f"{passage.number} · {escape(passage.attribution or '')}" for passage in tagged
                ])
                for passage in tagged:
                    self.assertIn(escape(passage.text), card)
                    self.assertNotIn(passage.caption, card)
                for text in (answer.question, answer.reference, answer.answer, answer.case_id):
                    self.assertNotIn(text, card)
                expected = {"claim": claim.text, "passages": [
                    {"number": passage.number, "attribution": passage.attribution, "text": passage.text} for passage in tagged
                ]}
                self.assertEqual(entry.content_hash, panel.hash_json(expected))

        fixture = self.fixture
        answer, *other_answers = fixture.answers
        assert answer.support is not None
        first, *other_claims = answer.support.claims
        verdict = next(word for word in span_grounding.VERDICTS if word != first.result)
        changed = replace(answer, support=replace(answer.support, claims=(replace(first, result=verdict), *other_claims)))
        fixture.replace_kept((changed, *other_answers))
        fixture.host.run_row["rows"][0] = _support_row(changed, problem=False)
        out = fixture.directory / "changed-verdict"
        revised = self.build_claims(random=20, enriched=0, out=out)
        revised_page = (out / "packet.html").read_text(encoding="utf-8")
        self.assertEqual(nonvisible.sub("", revised_page), visible)
        self.assertEqual([item["content_hash"] for item in revised["items"]], [item.content_hash for item in packet.items])
        revised_json, = re.findall(r'<script type="application/json" id="judge-readings">(.*?)</script>', revised_page, re.S)
        self.assertEqual(json.loads(revised_json), [
            verdict if (item.case_id, item.repeat, item.claim) == (answer.case_id, answer.repeat, first.ordinal)
            else item.judge_verdict for item in packet.items
        ])

    def test_page_freezes_every_verdict_and_reveals_only_on_save_confirmation(self) -> None:
        source, script, packet = self.page()
        phases, = re.findall(r"\bconst phases = \{(.*?)\}\s*;", script, re.S)
        self.assertEqual({name: ast.literal_eval(actions) for name, actions in re.findall(r"(\w+):\s*(\[[^]]*\])", phases)}, {
            "grading": ["freeze"], "save": ["download-again", "reveal"], "complete": ["download-again"],
        })
        groups = re.findall(r'<fieldset data-input="verdicts" disabled>(.*?)</fieldset>', source, re.S)
        self.assertEqual(len(groups), len(packet.items))
        for group in groups:
            self.assertCountEqual(re.findall(r'<input type="radio"[^>]*value="([^"]+)"', group), span_grounding.VERDICTS)
        self.assertEqual(source.count("<fieldset"), len(groups))
        self.assertRegex(source, r'<button id="freeze"[^>]*\bdisabled>')
        self.assertRegex(source, r'<button id="reveal"[^>]*\bhidden disabled>I saved the verdicts file\.')
        self.assertRegex(source, r"<noscript>.+needs scripts enabled.+</noscript>")

        refresh, _, _ = script.partition("function step(")
        reveal = 'document.getElementById("judge-readings")'
        _, _, gate = refresh.partition('const complete = state.phase === "complete";')
        self.assertRegex(gate, r"if \(complete && !comparisonsPlaced\)\s*\{\s*const judges = JSON\.parse\(")
        self.assertIn(reveal, gate.split("for (const button of buttons)", 1)[0])
        self.assertEqual(script.count(reveal), 1)
        self.assertIn('const grading = state.phase === "grading";', refresh)
        self.assertIn("field.disabled = !grading;", refresh)
        self.assertIn("button.hidden = !phases[state.phase].includes(button.id);", refresh)
        self.assertIn('button.disabled = button.hidden || (button.id === "freeze" && !state.verdicts.every(isVerdict));', refresh)
        self.assertRegex(script, r'freeze: \(\) => \{ if \(step\("save", localDate\(\)\)\) offerDownload\(\); \}')
        self.assertRegex(script, r'reveal: \(\) => step\("complete", state.date\)')
        self.assertCountEqual(re.findall(r'\bstep\("(\w+)"', script), ["save", "complete"])

        guard = r"if \(stale\(\)\) \{\s*window\.location\.reload\(\);"
        click = script.split('button.addEventListener("click"', 1)[1].split("});", 1)[0]
        change = script.split('main.addEventListener("change"', 1)[1]
        self.assertRegex(click, guard)
        self.assertRegex(click, r"else if \(!button.disabled\) \{\s*actions\[button.id\]\(\);")
        self.assertRegex(change.split("const input", 1)[0], guard)
        self.assertIn('state.phase !== "grading" || !field || field.disabled', change)

        prefix = packet.digest[:panel.DIGEST_PREFIX_LENGTH]
        self.assertIn(f'const header = "panel: {packet.reader} {prefix} " + state.date;', script)
        self.assertIn('const name = "panel-verdicts.txt";', script)
        self.assertIn('[header, ...state.verdicts.map((verdict, index) => items[index].dataset.ordinal + " " + verdict)]', script)


class HomeClaimsIntake(ClaimsCase):
    def setUp(self) -> None:
        super().setUp()
        self.paths = self.fixture.prepare_home()
        built = self.fixture.build("--claims", home=self.paths.home)
        self.assert_success(built)
        self.document = json.loads(built.stdout.splitlines()[-1])
        self.digest = self.document["digest"]
        self.manifest_path = self.paths.packets / self.digest / kepthome.MANIFEST
        self.verdicts = self.fixture.verdicts_file(self.document)

    def take_home(self, *flags: str, digest: str | None = None, content: bytes | None = None) -> test_panel_kit.RunResult:
        response = self.fixture.take(
            Path("-"), *flags, home=self.paths.home, packet=self.digest if digest is None else digest,
            stdin=BytesIO(self.verdicts.read_bytes() if content is None else content),
        )
        self.assertNotIn(test_panel_kit.SENTINEL, response.streams)
        self.assertNotIn(str(self.paths.home.path), response.streams)
        return response

    def test_open_run_keeps_confirmed_claims_until_close(self) -> None:
        before = self.home_contents(self.paths)
        result = self.take_home()
        self.assert_success(result)
        self.assertIn("verdicts: ok", result.stdout)
        self.assertIn("summary: ground", result.stdout)
        self.assertEqual(len(self.fixture.host.rows), len(self.document["items"]))
        self.assertEqual({row["packet_digest"] for row in self.fixture.host.rows}, {self.digest})
        self.assertEqual(self.home_contents(self.paths), before)
        self.assert_success(self.close_home(self.paths))
        self.assertFalse(self.paths.directory.exists())

    def test_closed_run_removes_manifest_only_after_recording(self) -> None:
        self.assert_success(self.close_home(self.paths))
        self.assertTrue(self.manifest_path.exists())
        self.assertFalse(self.paths.answers.exists())
        before = self.home_contents(self.paths)
        self.assert_success(self.take_home("--dry-run"))
        for result, stage in (
            (self.take_home(digest=sha256(b"missing claims packet").hexdigest()), "manifest"),
            (self.take_home(content=test_panel_kit.SENTINEL.encode()), "verdicts"),
        ):
            self.assertEqual(result.code, 1)
            self.assertIn(f"{stage}: refused", result.stdout)
        self.assertEqual(self.fixture.host.rows, [])
        self.assertEqual(self.home_contents(self.paths), before)
        recorded = self.take_home()
        self.assert_success(recorded)
        self.assertIn("read-back: ok", recorded.stdout)
        self.assertIn("summary: ground", recorded.stdout)
        self.assertFalse(self.paths.directory.exists())

    def test_verdict_bound_in_both_forms(self) -> None:
        self.build_claims()
        self.assert_bounded_intake(self.paths, self.digest, self.verdicts, "verdicts")


class ClaimsIntake(ClaimsCase):
    def assert_intake_refusal(self, result: test_panel_kit.RunResult, stage: str, problem: str, fix: str) -> None:
        self.assert_refusal(result, f"{stage}: refused — {problem}", fix)
        stages = ("manifest", "verdicts", "record", "write", "read-back")
        self.assertEqual([line.split(":", 1)[0] for line in result.stdout.splitlines()], list(stages[:stages.index(stage) + 1]))
        self.assertEqual(result.stderr, "")

    def test_built_packet_and_verdicts_round_trip_with_the_hand_counted_summary(self) -> None:
        fixture = self.fixture
        document = self.build_claims()
        random = [item for item in document["items"] if item["part"] == panel_record.RANDOM]
        enriched = [item for item in document["items"] if item["part"] == panel_record.FAILURE_ENRICHED]
        supported, unsupported = span_grounding.SUPPORTED, span_grounding.UNSUPPORTED
        self.assertCountEqual([item["judge_verdict"] for item in random], [supported, unsupported])
        self.assertEqual([item["judge_verdict"] for item in enriched], [unsupported, unsupported])
        verdicts = fixture.verdicts_file(document, {item["ordinal"]: supported for item in document["items"]})
        fixture.kept.unlink()
        (fixture.output / "packet.html").unlink()
        before = len(fixture.host.events)
        result = fixture.take(verdicts)
        self.assert_success(result)
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "write", "sitting"])
        self.assertEqual(result.stdout.splitlines(), [
            "manifest: ok → sitting, 4 items",
            "verdicts: ok → 4 verdicts",
            "record: ok → run and judge verdicts match, packet is unrecorded",
            "write: ok → 4 verdicts",
            "read-back: ok → 4 verdicts match",
            f"summary: ground → {document['eligible_claims']} eligible claims, {document['unsupported_claims']} judged unsupported, "
            "0 unkept eligible claims",
            "summary: random → 2 items, 1 disagreements",
            "summary: random reader supported → 1 1 (judge supported, unsupported)",
            "summary: random reader unsupported → 0 0 (judge supported, unsupported)",
            "summary: failure-enriched → 2 items, 2 disagreements",
            "summary: failure-enriched reader supported → 0 2 (judge supported, unsupported)",
            "summary: failure-enriched reader unsupported → 0 0 (judge supported, unsupported)",
            "claim-disagreement@1: 50.0% (1/2), 95% Wilson interval 9.5% to 90.5%",
            "summary: failure-enriched share → 100.0% (2/2)",
        ])
        rows = fixture.host.rows.copy()
        sitting = rows[0]["sitting"]
        assert sitting is not None
        self.assertEqual(UUID(sitting).version, 4)
        self.assertEqual(rows, [
            {
                "sitting": sitting, "kind": document["kind"], "sat_on": test_panel_kit.SAT_ON.isoformat(),
                "packet_digest": document["digest"], "run_id": document["run_id"], "run_started_at": document["run_started_at"],
                "product_version": document["product_version"], "stack": document["stack"],
                "reader": document["reader"], "support_prompt": document["support_prompt"],
                **{key: str(item[key]) for key in ("ordinal", "case_id", "repeat", "claim", "part", "judge_verdict")},
                "reader_verdict": supported,
            }
            for item in document["items"]
        ])
        self.assertNotIn(test_panel_kit.SENTINEL, repr(rows) + repr(fixture.host.calls))

        before = len(fixture.host.events)
        self.assert_intake_refusal(fixture.take(verdicts), "record", "packet is already recorded", "Use the existing record")
        self.assertEqual(fixture.host.events[before:], ["run", "sitting"])
        self.assertEqual(fixture.host.rows, rows)
        self.assertEqual(fixture.host.attempts, [rows])

    def test_dry_run_stops_after_record_and_marks_every_summary_line_proposed(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        extra = fixture.host.run_row["rows"][0] | {"case_id": "research-qa-synthesis-701"}
        fixture.host.run_row["rows"].append(extra)
        document = self.build_claims("--rehearsal", enriched=0)
        self.assertGreater(document["unkept_claims"], 0)
        verdicts = fixture.verdicts_file(document)
        before = len(fixture.host.events)
        result = fixture.take(verdicts, "--rehearsal", "--dry-run")
        self.assert_success(result)
        self.assertEqual(fixture.host.events[before:], ["run", "sitting"])
        self.assertEqual(fixture.host.attempts, [])
        self.assertEqual(fixture.host.rows, [])
        stages, lines = result.stdout.splitlines()[:3], result.stdout.splitlines()[3:]
        self.assertEqual([line.split(":", 1)[0] for line in stages], ["manifest", "verdicts", "record"])
        self.assertTrue(all(line.partition(": ")[2].startswith("proposed ") for line in lines), lines)
        self.assertEqual(lines[0], (
            f"summary: proposed ground → {document['eligible_claims']} eligible claims, {document['unsupported_claims']} judged unsupported, "
            f"{document['unkept_claims']} unkept eligible claims"
        ))
        self.assertIn("summary: proposed failure-enriched → 0 items, 0 disagreements", lines)
        self.assertIn("summary: proposed failure-enriched reader supported → 0 0 (judge supported, unsupported)", lines)
        self.assertIn("summary: proposed failure-enriched reader unsupported → 0 0 (judge supported, unsupported)", lines)
        self.assertEqual(lines[-3:], [
            "claim-disagreement@1: proposed 0.0% (0/2), 95% Wilson interval 0.0% to 65.8%",
            "summary: proposed failure-enriched share → not measurable",
            "summary: proposed rehearsal, no reading counts it",
        ])

    def test_rehearsal_flag_must_match_both_ways_before_record_access(self) -> None:
        fixture = self.fixture
        rehearsal_path = fixture.directory / "rehearsal"
        self.build_claims()
        self.build_claims("--rehearsal", out=rehearsal_path)
        before = fixture.host.events.copy()
        unused = fixture.directory / "unread-verdicts.txt"
        for manifest, flags, fix in (
            (fixture.manifest_path, ("--rehearsal",), "Remove --rehearsal for this packet"),
            (rehearsal_path / "manifest.json", (), "Pass --rehearsal for this packet"),
        ):
            with self.subTest(flags=flags):
                result = fixture.take(unused, *flags, manifest=manifest)
                self.assert_intake_refusal(result, "manifest", "--rehearsal does not match the packet kind", fix)
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_intake_refuses_each_edited_ground_count_before_record_access(self) -> None:
        fixture = self.fixture
        document = self.build_claims()
        before = fixture.host.events.copy()
        path = fixture.directory / "edited-claims-manifest.json"
        verdicts = fixture.verdicts_file(document)
        for key in ("eligible_claims", "unsupported_claims", "unkept_claims"):
            with self.subTest(key=key):
                path.write_text(json.dumps(document | {key: document[key] + 1}), encoding="utf-8")
                self.assert_intake_refusal(fixture.take(verdicts, manifest=path), "manifest",
                                           "packet digest does not match", "Use the original claims manifest")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_every_verdicts_file_finding_is_reported_before_record_access(self) -> None:
        fixture = self.fixture
        document = self.build_claims()
        before = fixture.host.events.copy()
        fix = "Use this packet's completed verdicts file"
        missing = fixture.directory / "missing-verdicts.txt"
        self.assert_intake_refusal(fixture.take(missing), "verdicts", "verdicts file cannot be read as UTF-8", fix)
        bad = fixture.directory / "bad-verdicts.txt"
        bad.write_bytes(b"\xff")
        self.assert_intake_refusal(fixture.take(bad), "verdicts", "verdicts file cannot be read as UTF-8", fix)
        bad.write_text(f"{test_panel_kit.SENTINEL}\n", encoding="utf-8")
        self.assert_intake_refusal(fixture.take(bad), "verdicts", "5 findings (invalid panel header", fix)

        sentinel = test_panel_kit.SENTINEL
        first, second, *omitted = [item["ordinal"] for item in document["items"]]
        outside = max(item["ordinal"] for item in document["items"]) + 1
        supported = span_grounding.SUPPORTED
        bad.write_text("\n".join((
            f"panel: {sentinel}_reader {sentinel}_digest 2099-02-29",
            f"{first} {sentinel}_verdict", f"{first} {supported} {sentinel}_extra", f"{sentinel}_ordinal {supported}",
            f"{outside} {supported}", f"{second}",
        )) + "\n", encoding="utf-8")
        expected = [
            "header reader differs from the manifest", "header digest prefix differs from the manifest",
            "header date is not a valid YYYY-MM-DD date", f"ordinal {first} has an invalid verdict",
            f"ordinal {first} appears more than once", f"ordinal {first} must have two fields",
            "line 4 has an invalid ordinal", f"ordinal {outside} is outside this packet",
            f"ordinal {second} must have two fields", f"ordinal {second} has an invalid verdict",
            *(f"ordinal {ordinal} is missing" for ordinal in omitted),
        ]
        result = fixture.take(bad)
        self.assert_intake_refusal(result, "verdicts", f"{len(expected)} findings ({' | '.join(expected)})", fix)
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_run_identity_and_judge_verdict_holds_stop_at_record(self) -> None:
        fixture = self.fixture
        document = self.build_claims()
        verdicts = fixture.verdicts_file(document)
        run = fixture.host.run_row
        for key, change in (
            ("run_id", str(UUID(int=55))), ("slice", "fictitious-other-slice"),
            ("product_version", "0.0-fictitious-other-version"), ("started_at", "2099-02-12T18:00:00+00:00"),
            ("stack", PRODUCTION_STACK), ("kept_sha256", sha256(b"Fictitious different kept file").hexdigest()),
        ):
            with self.subTest(key=key):
                fixture.host.run_row = run | {key: change}
                before = len(fixture.host.events)
                self.assert_intake_refusal(fixture.take(verdicts), "record", "recorded run does not match",
                                           "Use the packet and verdicts for a run present")
                self.assertEqual(fixture.host.events[before:], ["run"])

        fixture.host.run_row = run
        first, second, *_ = document["items"]
        for item in (first, second):
            row = next(row for row in run["rows"] if (row["case_id"], row["repeat"]) == (item["case_id"], item["repeat"]))
            claim = next(claim for claim in row["support"]["claims"] if claim["ordinal"] == item["claim"])
            claim["verdict"] = next(word for word in span_grounding.VERDICTS if word != claim["verdict"])
        before = len(fixture.host.events)
        result = fixture.take(verdicts)
        self.assert_intake_refusal(result, "record", "2 judge verdicts differ from the recorded run",
                                   "Use the original claims manifest")
        self.assertIn(f"packet ordinals: {first['ordinal']}, {second['ordinal']}", result.stdout)
        self.assertNotIn(first["case_id"], result.stdout)
        self.assertNotIn(second["case_id"], result.stdout)
        self.assertEqual(fixture.host.events[before:], ["run"])
        self.assertEqual(fixture.host.attempts, [])

    def test_write_lost_to_an_overlapping_intake_reports_the_existing_record(self) -> None:
        fixture = self.fixture
        document = self.build_claims()
        verdicts = fixture.verdicts_file(document)
        other_date = test_panel_kit.SAT_ON + timedelta(days=1)
        other_file = fixture.verdicts_file(document, sat_on=other_date, name="other-day.txt")
        winners: list[test_panel_kit.RunResult] = []
        fixture.host.before_write = lambda: winners.append(fixture.take(other_file))
        before = len(fixture.host.events)
        result = fixture.take(verdicts)
        winner, = winners
        self.assert_success(winner)
        self.assert_intake_refusal(result, "write", "packet is already recorded", "Use the existing record")
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "write", "run", "sitting", "write", "sitting", "sitting"])
        rejected, accepted = fixture.host.attempts
        self.assertEqual({row["sat_on"] for row in rejected}, {test_panel_kit.SAT_ON.isoformat()})
        self.assertEqual({row["sat_on"] for row in accepted}, {other_date.isoformat()})
        self.assertEqual(fixture.host.rows, accepted)
