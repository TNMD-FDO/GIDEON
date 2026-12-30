"""Long-context production draws over an invented record and counting generator."""

import hashlib
import io
import json
import random
import subprocess
import tempfile
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, cast
from unittest.mock import patch

from test_index_record import row_for
from test_longcontext_slice import OpinionHost, write_longcontext_set
from test_segmenter_kit import DraftHost

from gideon.evaluation import (
    evalset,
    longcontext,
    longcontext_slice,
    record,
    sampling,
    synthetic,
)
from gideon.host import backuplock, courts, engine, report
from gideon.host.sysio import PathLike
from tools import kits
from tools.longcontext import assemble, draw, intake, manifest

_SECRET: Final = "NEVER-DISCLOSE-FICTION"
_NOW: Final = datetime(2099, 1, 4, tzinfo=UTC)
_KEY: Final = "/us/usc/t99/s9876A"
_QUOTE: Final = f"The imaginary turnip barge {_SECRET} had a disputed cargo of fictional pears and peaches."


class _Host(DraftHost):
    def __init__(self) -> None:
        super().__init__(_SECRET)
        self.rows: list[dict[str, Any]] = []
        self.generation = replace(row_for(), state="live")
        self.sql: list[str] = []
        for number in range(1, 31):
            quote = f"In opinion {number} {_QUOTE}"
            body = (quote + "\n\n" + "Imaginary apples. " * draw.MIN_OPINION_CHARS)[:draw.MIN_OPINION_CHARS]
            digest = hashlib.sha256(body.encode()).hexdigest()
            self.objects[digest] = body.encode()
            self.rows.append({
                "source_id": f"fictitious:opinion:{number}", "opinion_id": number, "doc_id": digest,
                "sha256": digest, "cluster_id": number, "court": "scotus", "case_name": _SECRET,
                "decided_date": f"2099-01-{number:02d}", "sections": [["majority", 0, len(body)]],
                "citations": [[len(body) - 1, len(body), f"/us/usc/t99/s{number}A"]], "duplicates": [],
            })

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        assert Path(path) == courts.default_courts_path()
        return (Path(__file__).parent / "fixtures/corpus-coverage/courts.yaml").read_text(encoding=encoding)

    def run(self, argv: Any, *, input: str | None = None, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert input
        if "public.index_generations" in input:
            output = json.dumps(asdict(self.generation))
        else:
            assert list(argv) == record.reader_argv(draw.draft.RENDERED_DIR)
            self.sql.append(input)
            output = json.dumps(self.rows)
        return subprocess.CompletedProcess(argv, self.record_rc, output, _SECRET)


class DrawTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "checkout"
        self.out = self.root.parent / "output"
        (self.root / evalset.SET_ROOT).mkdir(parents=True)
        self.host = _Host()
        self.blocks: list[str] = []
        self.target = sampling.CheckedTarget(
            engine.EngineTarget("fake", "invented-engine", max(longcontext.LENGTHS.values())), "",
            _NOW + timedelta(hours=1),
        )

    def measure(self, *args: Any, **kwargs: Any) -> tuple[int, None]:
        self.assertEqual(kwargs["served_name"], self.target.target.served_model_name)
        self.blocks.append(kwargs["messages"][0]["content"])
        return max(longcontext.LENGTHS.values()) // 3, None

    def run_draw(self, *options: str, code: int = 0, failure: bool = False) -> str:
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(sampling, "check_target", return_value=self.target) as checked,
            patch.object(engine, "running_window", return_value=self.target.target.window),
            patch.object(engine, "tokenize", side_effect=self.measure if not failure else
                         lambda *a, **kw: (None, report.Problem(f"tokenize request failed: {_SECRET}", "Check the generator."))) as tokenizer,
        ):
            result = draw.main(
                ["--out", str(self.out), "--seed", "42", *options],
                root=self.root, host=cast(kits.DraftHost, self.host), clock=lambda: _NOW,
                stdout=output, stderr=errors,
            )
        if checked.called:
            self.assertEqual(checked.call_args.kwargs["force"], "--force" in options)
        streams = output.getvalue() + errors.getvalue()
        self.assertNotIn(_SECRET, streams)
        self.assertEqual(result, code, streams)
        if failure:
            self.assertEqual(tokenizer.call_count, 1)
        return streams

    def test_seeded_draw_screen_pin_counts_and_owner(self) -> None:
        streams = self.run_draw()
        self.assertEqual([line.split()[0] for line in streams.splitlines()],
                         ["start", "window:", "engine", "generation", "pool",
                          *["cases"] * draw.DEFAULT_COUNT, "write"])
        self.assertEqual(len(self.host.sql), 1)
        for term in ("generation_documents", "superseded_by IS NULL", "ready", "caselaw",
                     "decided_date_is_approximate", "decided_date_contradicted", "dupe_clusters",
                     "sections", "citations", self.host.generation.gen_id):
            self.assertIn(term, self.host.sql[0])
        self.assertEqual(len(self.host.released), 1)
        for path in (self.out, self.out / "drafts.jsonl", self.out / "manifest.json"):
            self.assertEqual((path.stat().st_uid, path.stat().st_gid), kits.owner_of(self.out.parent))
        payload = (self.out / "drafts.jsonl").read_bytes()
        raw = (self.out / "manifest.json").read_bytes()
        self.assertNotIn(_SECRET.encode(), raw + payload)
        doc = json.loads(raw)
        self.assertEqual(tuple(doc), manifest.MANIFEST_KEYS)
        self.assertEqual(doc["format"], manifest.MANIFEST_FORMAT)
        self.assertEqual(doc["draft_sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(doc["generation"], self.host.generation.gen_id)
        self.assertEqual(doc["corpus_lockfile"], self.host.generation.corpus_lockfile)
        self.assertEqual(doc["model"], self.target.target.served_model_name)
        self.assertIsNone(doc["case_pin"])
        self.assertEqual(tuple(doc["discards"]), manifest.DISCARD_REASONS)
        cases = []
        for line, entry in zip(payload.splitlines(keepends=True), doc["entries"], strict=True):
            case = json.loads(line)
            cases.append(case)
            self.assertEqual(tuple(case), manifest.DRAFT_KEYS)
            self.assertEqual(tuple(entry), manifest.ENTRY_KEYS)
            self.assertEqual(entry["draft_sha256"], hashlib.sha256(line).hexdigest())
            self.assertEqual(entry["opinions"], len(case["fillers"]) + 1)
            unit = max(longcontext.LENGTHS.values()) // 3
            threshold = max(longcontext.LENGTHS.values()) * (1 + draw.SURPLUS_SHARE)
            self.assertEqual(entry["tokens"], unit * entry["opinions"])
            self.assertGreater(entry["tokens"], threshold)
            self.assertLessEqual(entry["tokens"] - unit, threshold)
            notes = case.pop("notes")
            case["review"] = {"by": "CSA-1", "on": "2099-01-01"}
            case["notes"] = notes
            self.assertFalse(evalset.case_findings(case, draw.CASE_PATH, len(cases)))
        self.assertEqual(len({case["cluster_id"] for case in cases}), len(cases))
        refs = {ref["source_id"] for case in cases for ref in [case["answer"], *case["fillers"]]}
        self.assertEqual(len(self.blocks), len(refs))
        self.assertTrue(all(_SECRET in block for block in self.blocks))
        for kind, size, screen in zip(longcontext.KINDS, (7, 7, 6), (4, 3, 3), strict=True):
            depths = [case["depth"] for case in cases if case["kind"] == kind]
            self.assertEqual(len(depths), size)
            self.assertLess(min(depths[:screen]), .2)
            self.assertGreater(max(depths[:screen]), .8)
        self.out = self.out.with_name("again")
        self.host.rows.reverse()
        self.run_draw("--generation", self.host.generation.gen_id)
        self.assertEqual((self.out / "drafts.jsonl").read_bytes(), payload)

    def test_preflight_engine_and_exhaustion_release_without_publication(self) -> None:
        self.host.root = False
        self.assertIn("start refused", self.run_draw(code=1))
        self.host.root = True
        self.host.no_gpu = True
        self.assertIn("start refused", self.run_draw(code=1))
        self.host.no_gpu = False
        self.out.mkdir()
        self.assertIn("start refused", self.run_draw(code=1))
        self.out.rmdir()
        self.assertIn("generation refused", self.run_draw("--generation", _SECRET, code=1))
        self.assertIn("cases refused", self.run_draw(code=1, failure=True))
        self.host.rows = self.host.rows[:1]
        self.assertIn("cases refused", self.run_draw(code=1))
        self.assertFalse(self.out.exists())
        self.assertEqual(len(self.host.released), 3)

    def test_existing_prefix_and_answer_exclusions(self) -> None:
        root = self.root / evalset.SET_ROOT
        loaded = write_longcontext_set(root)
        path = root / draw.CASE_PATH
        active = {loaded.cases_by_id[key]["cluster_id"] for key in loaded.active_ids}
        self.run_draw("--count", "3")
        document = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(document["case_pin"], list(cast(tuple[int, str], kits.pin_file(path))))
        cases = [json.loads(line) for line in (self.out / "drafts.jsonl").read_bytes().splitlines()]
        self.assertEqual(cases[0]["id"], "long-context-003")
        self.assertTrue(active.isdisjoint(case["cluster_id"] for case in cases))
        self.assertEqual([case["kind"] for case in cases], list(longcontext.KINDS))
        path.write_bytes(path.read_bytes().replace(b"drawn", b"other"))
        self.assertFalse(kits.hold_file(path, tuple(document["case_pin"])))

    def test_bad_court_and_out_of_range_answers_are_counted(self) -> None:
        self.host.rows[0]["court"] = "unknown-court"
        valid = self.host.rows[1]
        for row, size in zip(self.host.rows[2:], (draw.MIN_OPINION_CHARS - 1, draw.MAX_OPINION_CHARS + 1),
                             strict=False):
            body = b"X" * size
            row["sha256"] = hashlib.sha256(body).hexdigest()
            self.host.objects[row["sha256"]] = body
        for row in self.host.rows[4:]:
            row["citations"] = []
        with patch.object(synthetic, "draw_order", side_effect=lambda items, seed: tuple(reversed(list(items)))):
            self.run_draw("--count", "1")
        doc = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(doc["discards"]["court"], 1)
        self.assertEqual(doc["discards"]["opinion-size"], 2)
        self.assertEqual(doc["discards"]["no-section-key"], len(self.host.rows[4:]))
        case = json.loads((self.out / "drafts.jsonl").read_bytes())
        self.assertEqual(case["answer"]["source_id"], valid["source_id"])

    def test_pool_record_and_canonical_object_fail_closed(self) -> None:
        self.host.rows[0]["sha256"] = _SECRET
        self.assertIn("pool refused", self.run_draw(code=1))
        self.host.rows.pop(0)
        self.host.objects.clear()
        self.assertIn("cases refused", self.run_draw(code=1))
        self.assertFalse(self.blocks)
        self.assertFalse(self.out.exists())

    def test_answer_eligibility(self) -> None:
        document = synthetic.DrawDocument("fiction:opinion:1", "a" * 64, "b" * 64, 1, "scotus", 2090, ())
        item = draw._Candidate(document, 1, "2099-01-01", _SECRET, _SECRET, ((0, len(_QUOTE)),), (), frozenset())
        rng = random.Random(11)
        self.assertNotIn(_SECRET, repr(item))
        self.assertIsNone(draw._answer(item, _QUOTE, "statute", rng))
        for key in ("fake", _KEY, _KEY + "/extra"):
            candidate = replace(item, document=replace(document, cites=(key,)))
            self.assertEqual(draw._answer(candidate, _QUOTE, "statute", rng) is not None, key == _KEY)
        self.assertIsNotNone(draw._answer(item, _QUOTE, "source", rng))
        for candidate, text in (
            (replace(item, sections=()), _QUOTE), (replace(item, spans=((1, 2),)), _QUOTE),
            (item, _QUOTE + " " + _QUOTE), (item, "Tiny."), (item, "a" * longcontext.MAX_SENTENCE_CHARS + "."),
        ):
            self.assertIsNone(draw._answer(candidate, text, "date", rng))

    def test_filler_rules(self) -> None:
        document = synthetic.DrawDocument("fiction:opinion:1", "a" * 64, "b" * 64, 1, "scotus", 2090, ())
        item = draw._Candidate(document, 1, "2099-01-01", _SECRET, _SECRET, (), (), frozenset({"shared"}))
        other = replace(item, cluster=2, duplicates=frozenset(), document=replace(document, sha256="c" * 64))
        for filler, kind, text, reason in (
            (item, "source", "", "same-cluster"),
            (replace(other, duplicates=item.duplicates), "source", "", "duplicate"),
            (other, "date", "", "same-date"), (other, "source", "prefix " + _QUOTE, "same-quote"),
            (replace(other, document=replace(other.document, cites=(_KEY,))), "statute", "", "same-key"),
            (other, "statute", "section 9876A.", "section-number"), (other, "statute", "x9876Ax", None),
        ):
            self.assertEqual(draw._reject(item, filler, kind, {"key": _KEY}, _QUOTE, text), reason)

    def admit(self, *args: str, code: int = 0, reviewer: str = "CSA-1") -> str:
        output, errors = io.StringIO(), io.StringIO()
        status = intake.main(
            [str(self.out / "manifest.json"), "--set", str(self.root / evalset.SET_ROOT),
             "--reviewer", reviewer, "--on", "2099-01-01", *args],
            stdout=output, stderr=errors,
        )
        streams = output.getvalue() + errors.getvalue()
        self.assertNotIn(_SECRET, streams)
        self.assertEqual(status, code, streams)
        if code:
            self.assertIn("refused:", streams)
            self.assertIn("Fix: ", streams)
        return streams

    def test_dry_run_then_review_and_publish_identical_lists(self) -> None:
        self.run_draw("--force")
        root = self.root / evalset.SET_ROOT
        self.admit("--dry-run")
        self.assertFalse(list(root.iterdir()))
        self.admit()
        loaded = evalset.load_set(root).loaded
        assert loaded is not None
        cases = loaded.cases_by_file[draw.CASE_PATH]
        self.assertEqual(len(cases), draw.DEFAULT_COUNT)
        screen: set[str] = set()
        for kind, quota in zip(longcontext.KINDS, draw.SCREEN_COUNTS, strict=True):
            screen.update([str(case["id"]) for case in cases if case["kind"] == kind][:quota])
        for case in cases:
            self.assertEqual(case["review"], {"by": "CSA-1", "on": "2099-01-01"})
        for name in longcontext.LENGTHS:
            for stem, keys in (("screen", screen), ("rest", set(loaded.active_ids) - screen)):
                path = root / "slices" / name / f"{stem}.ids"
                self.assertEqual(path.read_bytes(), "".join(f"{key}\n" for key in sorted(keys)).encode("ascii"))
                self.assertEqual((path.stat().st_uid, path.stat().st_gid), kits.owner_of(root))

    def test_draft_and_manifest_refusals_leave_no_files(self) -> None:
        self.run_draw("--count", "3")
        path = self.out / "manifest.json"
        draft_path = self.out / "drafts.jsonl"
        original = path.read_bytes()
        lines = draft_path.read_bytes().splitlines(keepends=True)
        self.admit(code=1, reviewer=_SECRET)
        for bad in (b"{", b"[]", b"{}", original.replace(b'"format":', b'"extra":0,"format":')):
            path.write_bytes(bad)
            self.admit(code=1)
        path.write_bytes(original)
        draft_path.write_bytes(b"".join(lines[:-1]))
        self.admit(code=1)
        for field, value in (("cluster_id", json.loads(lines[0])["cluster_id"]), ("depth", -1), ("notes", [_SECRET])):
            doc = json.loads(original)
            case = json.loads(lines[-1])
            case[field] = value
            line = (json.dumps(case) + "\n").encode()
            raw = b"".join([*lines[:-1], line])
            draft_path.write_bytes(raw)
            doc["draft_sha256"] = hashlib.sha256(raw).hexdigest()
            path.write_text(json.dumps(doc))
            self.admit(code=1)
            doc["entries"][-1]["draft_sha256"] = hashlib.sha256(line).hexdigest()
            path.write_text(json.dumps(doc))
            self.admit(code=1)
        self.assertFalse(list((self.root / evalset.SET_ROOT).iterdir()))

    def test_prefix_active_cluster_and_rollback(self) -> None:
        root = self.root / evalset.SET_ROOT
        loaded = write_longcontext_set(root)
        self.run_draw()
        path = root / draw.CASE_PATH
        before = {item: item.read_bytes() for item in root.rglob("*") if item.is_file()}
        path.write_bytes(before[path] + b" ")
        self.assertIn("prefix", self.admit(code=1))
        path.write_bytes(before[path])
        first = json.loads((self.out / "drafts.jsonl").read_bytes().splitlines()[0])
        loaded.cases_by_id[loaded.active_ids[0]]["cluster_id"] = first["cluster_id"]
        with patch.object(evalset, "load_set", return_value=evalset.EvalSetLoadResult(loaded=loaded)):
            self.assertIn("cluster", self.admit(code=1))
        write = kits.write_atomic

        def fail_on_screen(destination: Path, payload: bytes) -> None:
            if destination.name == "screen.ids" and payload != before[destination]:
                raise OSError(_SECRET)
            write(destination, payload)

        with patch.object(kits, "write_atomic", side_effect=fail_on_screen):
            self.assertIn("write refused", self.admit(code=1))
        self.assertEqual(before, {item: item.read_bytes() for item in root.rglob("*") if item.is_file()})
        self.admit()
        self.assertTrue(path.read_bytes().startswith(before[path]))
        self.assertEqual(len(path.read_bytes().splitlines()), len(loaded.active_ids) + draw.DEFAULT_COUNT)

    def assembly(self, host: OpinionHost, length: int, *options: str, code: int = 0) -> str:
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sampling, "check_target", return_value=self.target) as checked:
            status = assemble.main(
                ["--length", str(length), *options], host=cast(kits.DraftHost, host),
                root=self.root, rendered_dir="/fixture/production", clock=lambda: _NOW,
                stdout=output, stderr=errors,
            )
        if checked.called:
            self.assertEqual(checked.call_args.kwargs["force"], "--force" in options)
        streams = output.getvalue() + errors.getvalue()
        self.assertNotIn(_SECRET, streams)
        for body in host.objects.values():
            self.assertNotIn(body.decode(), streams)
        self.assertEqual(status, code, streams)
        self.assertFalse(host.completions)
        return streams

    def test_native_band_rows_for_every_length_under_engine_lock(self) -> None:
        loaded = write_longcontext_set(self.root / evalset.SET_ROOT)
        for length in longcontext.LENGTHS.values():
            host = OpinionHost(loaded)
            host.window = min(longcontext.LENGTHS.values())
            floor, target = longcontext.band(length, length, margin=engine.NEEDLE_SIZING_MARGIN_TOKENS,
                                              fill_share=engine.NEEDLE_MIN_FILL)
            host.counts = [target, target // 2] * len(loaded.active_ids)
            streams = self.assembly(host, length, "--force")
            self.assertIn("window:", streams)
            for key in loaded.active_ids:
                self.assertIn(f"cases {key} tokens {target} band {floor}-{target}", streams)
            self.assertIn("fillers 1 skipped 0 cut 0 rounds 1 depth 0.500", streams)
            self.assertEqual(host.bounds, [longcontext_slice.REQUEST_SECONDS[length]] * len(host.requests))
            self.assertEqual(host.lock_records[0][0], str(backuplock.ENGINE_LOCK.path))
            self.assertFalse(host.locks)

    def test_case_filter_refusals_and_lock_release(self) -> None:
        loaded = write_longcontext_set(self.root / evalset.SET_ROOT)
        length = min(longcontext.LENGTHS.values())
        host = OpinionHost(loaded)
        host.effective_uid = 1000
        self.assertIn("start refused", self.assembly(host, length, code=1))
        host.effective_uid = 0
        host.locks[backuplock.ENGINE_LOCK.path] = "busy"
        self.assertIn("engine refused", self.assembly(host, length, code=1))
        self.assertTrue(host.locks)
        host.locks.clear()
        self.assertIn("load refused", self.assembly(host, length, "--case", _SECRET, code=1))
        self.assertFalse(host.locks)
        host.counts = [1]
        streams = self.assembly(host, length, "--case", loaded.active_ids[0], code=1)
        self.assertIn("haystack-short", streams)
        self.assertNotIn(loaded.active_ids[1], streams)
        host.fail_at = "tokenize"
        self.assertIn("tokenize-failed", self.assembly(host, length, code=1))
        host.objects.clear()
        self.assertIn("answer-dropped", self.assembly(host, length, code=1))
        self.assertFalse(host.locks)
