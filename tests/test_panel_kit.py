"""The synthesis panel kit over invented kept answers and a fake record."""

import ast
import json
import os
import re
import shutil
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from hashlib import sha256
from importlib.util import resolve_name
from io import BytesIO, StringIO
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, cast
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID

from forms_harness import COMMAND_PREFIXES
from test_evaluation_cross_judge_command import EngineHost, invoke_cli
from test_evaluation_record import PSQL, READER_PSQL, RENDERED, FakeHost, read_psql_set
from test_evaluation_self_agreement import RecordedRegrade, regrade_rows
from test_evaluation_set import (
    _research_qa_case,
    _signoff,
    _synthetic_case,
    _write_research_cases,
    _write_signoffs,
)
from test_judge import PREMISE_CORRECTION_PROMPT

from gideon.evaluation import (
    cross_judge,
    datafile,
    evalset,
    judge,
    kept_answers,
    kepthome,
    panel_claims,
    panel_record,
    record,
    self_agreement,
)
from gideon.host import report, stack
from gideon.host.index.sample import source_id
from gideon.host.render.worker import PRECEDENTIAL_VALUES
from gideon.host.sysio import Command, PathLike
from tools import panel
from tools.panel import _intake, intake, manifest, packets

ROOT = Path(__file__).resolve().parents[1]
RUN = "11111111-2222-4333-8444-555555555555"
START = datetime(2026, 11, 10, 12, tzinfo=UTC)
RECORDED = START + timedelta(days=28)
SAT_ON = date(2026, 12, 5)
VERSION = "0.0.0-fictitious-panel"
SLICE = "research-qa-synthesis"
READER = "CHU-attorney-1"
SECOND_READER = "TRAD-attorney-2"
PROMPT = judge.PROMPT_REGISTRY["synthesis@1"].id
SEED = 7
SENTINEL = "FICTITIOUS_PANEL_TEXT"
EVIDENCE_CASE = 5


def _case_id(number: int) -> str:
    series = "research-qa" if number == EVIDENCE_CASE else "research-qa-synthesis"
    return f"{series}-{number:03d}"


def _text(kind: str, number: int, repeat: int) -> str:
    return f"{SENTINEL}_{kind}_{number}_{repeat}"


def _answer(number: int, repeat: int, grade: int | None) -> kept_answers.KeptAnswer:
    if grade is None:
        grading = judge.Grading(PROMPT, failure=judge.Failure("request-failed", _text("failure", number, repeat)))
    else:
        grading = judge.Grading(PROMPT, verdict=judge.Verdict({
            "score": grade, "failure_modes": [] if grade == 3 else [judge.FAILURE_MODES[0]],
            "reason": _text("reason", number, repeat) + " </script><img src='fictitious'>",
        }))
    return kept_answers.KeptAnswer(
        _case_id(number), repeat, f"fictitious-message-{number}-{repeat}",
        _text("question", number, repeat), _text("reference", number, repeat), _text("answer", number, repeat),
        (kept_answers.KeptPassage(1, f"fictitious-chunk-{number}", f"fictitious-document-{number}",
                                  _text("caption", number, repeat), _text("passage", number, repeat)),),
        judge.render_judge(grading),
    )


class PanelHost(FakeHost):
    """Serve run, caption, and sitting reads and apply inserts at the transaction boundary."""

    def __init__(self, *, claims: bool = False) -> None:
        super().__init__()
        self.table = "panel_claims" if claims else "panel_grades"
        self.collection = "verdicts" if claims else "grades"
        item = panel_claims.ClaimVerdict if claims else panel_record.PanelGrade
        self.item_fields = {field.name for field in fields(item)}
        self.integer_fields = {"ordinal", "repeat", "claim"} if claims else {"ordinal", "repeat", "reader_grade", "judge_grade"}
        migration_name = "0053_panel_claims.sql" if claims else "0043_panel_grades.sql"
        migration = (ROOT / "migrations" / migration_name).read_text(encoding="utf-8")
        key = re.search(r"PRIMARY KEY \(([^)]+)\)", migration)
        assert key is not None
        self.key_columns = tuple(key[1].split(", "))
        self.run_row: dict[str, Any] = {}
        self.regrades: list[RecordedRegrade] = []
        self.regrade_status = 0
        self.opinions: dict[int, dict[str, Any]] = {}
        self.caption_requests: list[list[int]] = []
        self.uid = 0
        self.rows: list[dict[str, str | None]] = []
        self.attempts: list[list[dict[str, str | None]]] = []
        self.events: list[str] = []
        self.before_write: Callable[[], None] | None = None
        self.fail_write = False

    def geteuid(self) -> int:
        return self.uid

    def _read(self, sql: str) -> str:
        binding, statement = sql.split("\n", 1)
        if "FROM opinions" in statement:
            self.events.append("captions")
            ids = json.loads(read_psql_set(binding, "opinion_ids"))
            self.caption_requests.append(ids)
            return json.dumps([self.opinions[key] for key in ids if key in self.opinions])
        [key] = json.loads(read_psql_set(binding, "v_ids"))
        if "FROM public.eval_runs" in statement:
            self.events.append("run")
            return json.dumps(self.run_row) if self.run_row["run_id"] == key else ""
        assert f"FROM public.{self.table}" in statement, statement
        self.events.append("sitting")
        rows = [row for row in self.rows if row["packet_digest"] == key]
        if not rows:
            return ""
        items = [
            {name: int(str(value)) if name in self.integer_fields else value
             for name, value in row.items() if name in self.item_fields}
            for row in sorted(rows, key=lambda row: int(str(row["ordinal"])))
        ]
        metadata = {name: value for name, value in rows[0].items() if name not in self.item_fields}
        return json.dumps({**metadata, "at": RECORDED.isoformat(), self.collection: items})

    def _write(self, sql: str) -> int:
        variables: dict[str, str] = {}
        rows: list[dict[str, str | None]] = []
        insert = f"INSERT INTO public.{self.table} ("
        for block in re.split(rf"({re.escape(insert)}.*?\);)", sql, flags=re.S):
            if block.startswith(insert):
                columns, _, values = block.partition(") VALUES (")
                names = re.findall(r"\b[a-z_]+\b", columns.removeprefix(insert))
                bindings = re.findall(r":'([a-z_]+)'", values)
                row: dict[str, str | None] = dict(zip(names, (variables[name] for name in bindings), strict=True))
                for name in re.findall(r"NULLIF\(:'([a-z_]+)', ''\)", values):
                    if row[name] == "":
                        row[name] = None
                rows.append(row)
            else:
                for line in block.splitlines():
                    if line.startswith("\\set "):
                        name = line.split(" ", 2)[1]
                        variables[name] = read_psql_set(line, name)
        assert rows, sql
        self.events.append("write")
        self.attempts.append(rows)
        first = self.before_write
        self.before_write = None
        if first is not None:
            first()

        keys = {tuple(row[column] for column in self.key_columns) for row in self.rows}
        new_keys = {tuple(row[column] for column in self.key_columns) for row in rows}
        if self.fail_write or keys & new_keys or len(new_keys) != len(rows):
            return 3
        self.rows.extend(rows)
        return 0

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False,
    ) -> CompletedProcess[str]:
        self.calls.append((tuple(argv), input))
        assert input is not None
        if tuple(argv) == READER_PSQL:
            if input.startswith("\\set source_run "):
                self.events.append("regrades")
                source_run = read_psql_set(input.splitlines()[0], "source_run")
                return CompletedProcess(argv, self.regrade_status, regrade_rows(source_run, self.regrades),
                                        f"{SENTINEL}_regrade_diagnostic" if self.regrade_status else "")
            return CompletedProcess(argv, 0, self._read(input), "")
        assert tuple(argv) == PSQL, argv
        status = self._write(input)
        return CompletedProcess(argv, status, "", f"{SENTINEL}_database_diagnostic" if status else "")


@dataclass(frozen=True)
class RunResult:
    code: int
    stdout: str
    stderr: str

    @property
    def streams(self) -> str:
        return self.stdout + self.stderr


class PanelFixture:
    """Temporary inputs and both in-process kit commands."""

    def __init__(self, case: TestCase, *, host: PanelHost | None = None) -> None:
        self.case = case
        self.directory = Path(case.enterContext(TemporaryDirectory()))
        self.checkout = self.directory / "checkout"
        self.checkout.mkdir()
        self.host = host if host is not None else PanelHost()
        self.header = kept_answers.KeptHeader(
            kept_answers.FORMAT, RUN, SLICE, PROMPT, VERSION,
            generator_repo="example/fictitious-panel-generator", generator_revision="b2" * 20,
        )
        self.kept = self.directory / "answers.jsonl"
        self.output = self.directory / "packet"
        self.manifest_path = self.output / "manifest.json"
        self.second_output = self.directory / "second-packet"
        case.enterContext(patch.object(packets.ownership, "sudo_ids", return_value=None))
        self.cases = self.make_cases(range(1, 7))
        self.write_set(self.cases)
        self.answers = tuple(_answer(*entry) for entry in (
            (1, 1, 3), (2, 1, 0), (3, 1, 1), (4, 1, 2), (5, 1, 0), (5, 2, 1), (6, 1, None),
        ))
        self.record_answers(self.answers)

    def make_cases(self, numbers: Iterable[int]) -> dict[str, dict[str, Any]]:
        cases: dict[str, dict[str, Any]] = {}
        for number in numbers:
            case_id = _case_id(number)
            if number == EVIDENCE_CASE:
                cases[case_id] = _research_qa_case(case_id, "synthesis")
                continue
            source = f"fictional/panel-{number}"
            identifier = source_id(source, number)
            quote = _text("gold_quote", number, 1)
            digest = sha256(quote.encode()).hexdigest()
            case = _synthetic_case(case_id, category="synthesis")
            case.update(
                expected={"answer": _text("gold_reference", number, 1), "must_cite": [identifier]},
                gold=[{"source_id": identifier, "sha256": digest, "start": 0, "end": len(quote), "quote": quote}],
                cluster_id=identifier,
            )
            cases[case_id] = case
            self.host.opinions[number] = {
                "opinion_id": number, "doc_id": sha256(_text("gold_document", number, 1).encode()).hexdigest(),
                "source": source, "status": "ready", "canonical_sha256": digest, "court": "fictional",
                "decided_date": "2001-01-02", "reporter_cites": ["1 Fictional Reporter 2"],
                "precedential": PRECEDENTIAL_VALUES[0], "case_name": _text("gold_caption", number, 1),
            }
        return cases

    def write_set(self, cases: Mapping[str, dict[str, Any]]) -> evalset.LoadedSet:
        root = self.checkout / evalset.SET_ROOT
        _write_research_cases(root, tuple(cases.values()))
        _write_signoffs(root, tuple(_signoff(case_id) for case_id, case in cases.items() if "gold" not in case))
        loaded = evalset.load_set(root)
        assert loaded.ok and loaded.loaded is not None, [finding.text() for finding in loaded.findings]
        return loaded.loaded

    def rewrite_kept(
        self, header: kept_answers.KeptHeader, answers: Iterable[kept_answers.KeptAnswer],
    ) -> kept_answers.KeptPin:
        """Replace the kept file on purpose, as a planted mismatch does; the writer never replaces one."""

        self.kept.unlink(missing_ok=True)
        return kept_answers.write(self.kept, header, answers)

    def record_answers(self, answers: Sequence[kept_answers.KeptAnswer]) -> None:
        pin = self.rewrite_kept(self.header, answers)
        result = evalset.load_set(self.checkout / evalset.SET_ROOT)
        assert result.loaded is not None, result.findings
        self.host.run_row = {
            "run_id": self.header.run_id, "slice": self.header.slice, "stack": "ci",
            "product_version": self.header.product_version, "started_at": START.isoformat(),
            "kept_lines": pin.lines, "kept_sha256": pin.sha256, "set_digest": result.loaded.digest,
            "gradings": [
                {"case_id": answer.case_id, "repeat": answer.repeat, "prompt": answer.judge["prompt"],
                 "score": answer.judge.get("score"), "failed": "failed" in answer.judge}
                for answer in answers
            ],
        }

    def rewrite_kept_as_format_two(self) -> kept_answers.KeptPin:
        """Serve a legacy kept file and the pin of its exact bytes."""

        header, *answers = map(json.loads, self.kept.read_bytes().splitlines())
        header["format"] = 2
        for answer in answers:
            del answer["support"]
            for passage in answer["passages"]:
                del passage["attribution"]
        data = b"".join(json.dumps(row).encode("utf-8") + b"\n" for row in (header, *answers))
        self.kept.write_bytes(data)
        pin = kept_answers.pin(data)
        self.host.run_row.update(kept_lines=pin.lines, kept_sha256=pin.sha256)
        return pin

    def unpin(self) -> None:
        self.host.run_row.update(kept_lines=None, kept_sha256=None)

    def recorded_scores(self) -> dict[tuple[str, int], int | None]:
        return {(answer.case_id, answer.repeat): cast(int | None, answer.judge.get("score")) for answer in self.answers}

    def record_regrade(
        self, run_id: str, decoding: str, scores: Mapping[tuple[str, int], int | None], *, partial: bool = False,
    ) -> None:
        self.host.regrades.append(RecordedRegrade(run_id, self.header.run_id, decoding, tuple(
            {"case_id": case_id, "repeat": repeat, "score": score, "failed": score is None}
            for (case_id, repeat), score in scores.items()
        ), started_at=START + timedelta(days=1), partial=partial))

    def prepare_home(self) -> kepthome.Run:
        home = kepthome.Home(self.directory / "state" / "private-home", os.getuid(), os.getgid())
        with patch.object(self.host, "exists", return_value=False):
            self.case.assertIsNone(home.prepare(self.host, self.checkout))
        result = home.run(RUN)
        assert isinstance(result, kepthome.Run)
        self.case.assertIsNone(result.create())
        shutil.copy2(self.kept, result.answers)
        digest = result.copy_set(self.checkout / evalset.SET_ROOT)
        self.case.assertIsInstance(digest, str)
        return result

    def build(
        self, *flags: str, kept: Path | None = None, out: Path | None = None, run: str | None = RUN, reader: str = READER,
        random: int = 2, enriched: int | None = 2, seed: int = SEED, home: kepthome.Home | None = None,
    ) -> RunResult:
        input_args = [str(self.kept if kept is None else kept)] if home is None else ["--home"]
        output_args = ["--out", str(self.output if out is None else out)] if home is None else []
        run_args = [] if run is None else ["--run", run]
        enriched_args = [] if enriched is None else ["--enriched", str(enriched)]
        stdout, stderr = StringIO(), StringIO()
        code = packets.main([
            *input_args, *run_args, "--reader", reader, "--seed", str(seed),
            "--random", str(random), *enriched_args, *output_args, *flags,
        ], root=self.checkout, host=self.host, stdout=stdout, stderr=stderr, kept_home=home)
        return RunResult(code, stdout.getvalue(), stderr.getvalue())

    def build_second(
        self, *flags: str, first: Path | None = None, kept: Path | None = None, out: Path | None = None,
        reader: str = SECOND_READER, random: int = 2, seed: int = SEED,
    ) -> RunResult:
        return self.build(
            "--first", str(self.manifest_path if first is None else first), *flags,
            kept=kept, out=self.second_output if out is None else out, run=None, reader=reader,
            random=random, enriched=None, seed=seed,
        )

    def manifest(self, out: Path | None = None) -> dict[str, Any]:
        return json.loads(((self.output if out is None else out) / "manifest.json").read_text(encoding="utf-8"))

    def grades_file(
        self, manifest: Mapping[str, Any], grades: Mapping[int, int] | None = None, *,
        checks: Mapping[int, str] | None = None, codes: Mapping[int, str] | None = None,
        sat_on: date = SAT_ON, name: str = "grades.txt",
    ) -> Path:
        path = self.directory / name
        prefix = manifest["digest"][:panel.DIGEST_PREFIX_LENGTH]
        lines = [f"panel: {manifest['reader']} {prefix} {sat_on.isoformat()}"]
        holds = next(word for word in panel_record.REFERENCE_CHECKS if word != panel_record.WRONG_OR_INCOMPLETE)
        for item in manifest["items"]:
            ordinal = item["ordinal"]
            grade = item["judge_grade"] if grades is None else grades[ordinal]
            check = holds if checks is None else checks.get(ordinal, holds)
            code = "-" if codes is None else codes.get(ordinal, "-")
            lines.append(f"{ordinal} {grade} {check} {code}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def take(
        self, grades: Path, *flags: str, manifest: Path | None = None, packet: str | None = None,
        home: kepthome.Home | None = None, stdin: BinaryIO | None = None,
    ) -> RunResult:
        source = ["--packet", packet] if packet is not None else [str(self.manifest_path if manifest is None else manifest)]
        stdout, stderr = StringIO(), StringIO()
        code = intake.main([*source, str(grades), *flags],
                           root=self.checkout, host=self.host, stdout=stdout, stderr=stderr, stdin=stdin, kept_home=home)
        return RunResult(code, stdout.getvalue(), stderr.getvalue())


class KitTestCase(TestCase):
    def setUp(self) -> None:
        self.fixture = PanelFixture(self)

    def assert_success(self, result: RunResult) -> None:
        self.assertEqual(result.code, 0, result.streams)
        self.assertEqual(result.stderr, "")
        self.assertNotIn(SENTINEL, result.streams)

    def assert_refusal(self, result: RunResult, problem: str, fix: str, *, code: int = 1) -> None:
        self.assertEqual(result.code, code, result.streams)
        self.assertIn(problem, result.streams)
        self.assertIn("Fix: " + fix, result.streams)
        self.assertNotIn(SENTINEL, result.streams)
        self.assertNotIn("internal error", result.streams)

    def build(self, *flags: str, random: int = 2) -> dict[str, Any]:
        self.assert_success(self.fixture.build(*flags, random=random))
        return self.fixture.manifest()

    def build_second(self, *flags: str, random: int = 2) -> dict[str, Any]:
        self.assert_success(self.fixture.build_second(*flags, random=random))
        return self.fixture.manifest(self.fixture.second_output)

    def assert_home_bytes(self, run: kepthome.Run, path_result: RunResult, built: RunResult, out: Path) -> Path:
        self.assert_success(built)
        self.assertNotIn(str(run.directory), built.streams)
        payload = (out / kepthome.MANIFEST).read_bytes()
        self.assertEqual(built.stdout.encode(), path_result.stdout.encode() + payload)
        packet = run.packets / json.loads(payload)["digest"]
        self.assertEqual(set(packet.iterdir()), {packet / kepthome.PAGE, packet / kepthome.MANIFEST})
        for path in (run.packets, packet, packet / kepthome.PAGE, packet / kepthome.MANIFEST):
            info = path.lstat()
            self.assertEqual((info.st_uid, info.st_gid), (run.home.uid, run.home.gid))
            self.assertEqual(info.st_mode & 0o7777, 0o700 if path.is_dir() else 0o600)
            if path.is_file():
                self.assertEqual(path.read_bytes(), (out / path.name).read_bytes())
        return packet

    def home_contents(self, run: kepthome.Run) -> dict[Path, bytes | None]:
        return {p: p.read_bytes() if p.is_file() and not p.is_symlink() else None for p in run.home.path.rglob("*")}

    def assert_home_refusal(
        self, paths: kepthome.Run, problem: str, *flags: str, **options: Any,
    ) -> RunResult:
        before = self.home_contents(paths)
        result = self.fixture.build(*flags, home=paths.home, **options)
        self.assertEqual(result.code, 1, result.streams)
        self.assertIn(problem, result.streams)
        self.assertIn("Fix:", result.streams)
        for private in (SENTINEL, str(paths.home.path), paths.home.path.name, "internal error"):
            self.assertNotIn(private, result.streams)
        self.assertEqual(self.home_contents(paths), before)
        return result

    def close_home(self, paths: kepthome.Run) -> RunResult:
        host = self.fixture.host
        digests = {str(row["packet_digest"]) for row in host.rows}
        grades = {key: panel_record.read_sitting(host, RENDERED, key) for key in digests if host.table == "panel_grades"}
        claims = {key: panel_claims.read_sitting(host, RENDERED, key) for key in digests if host.table == "panel_claims"}
        with (
            patch.object(cross_judge, "read_source_run", return_value=None),
            patch.object(panel_record, "read_sitting", side_effect=lambda _io, _dir, key: grades.get(key)),
            patch.object(panel_claims, "read_sitting", side_effect=lambda _io, _dir, key: claims.get(key)),
        ):
            return RunResult(*invoke_cli(
                EngineHost(), self.fixture.checkout, None, ("--close", "--rehearsal"),
                conditions=Mock(), run_id=RUN, kept_home=paths.home,
            ))

    def assert_bounded_intake(self, paths: kepthome.Run, digest: str, returned: Path, stage: str) -> None:
        fixture = self.fixture
        before = self.home_contents(paths)
        original = returned.read_bytes()
        full = original.ljust(datafile.MAX_BYTES, b" ")
        self.assertEqual(len(full), datafile.MAX_BYTES)
        oversized = full + b"!"
        returned.write_bytes(oversized)
        events = fixture.host.events.copy()
        for home in (True, False):
            for piped in (False, True):
                with self.subTest(home=home, piped=piped):
                    response = fixture.take(
                        Path("-") if piped else returned, stdin=BytesIO(oversized) if piped else None,
                        home=paths.home if home else None, packet=digest if home else None,
                    )
                    self.assertEqual(response.code, 1, response.streams)
                    self.assertIn(f"{stage}: refused", response.stdout)
                    self.assertIn(f"{datafile.MAX_BYTES}-byte bound", response.stdout)
                    self.assertEqual(response.stderr, "")
                    self.assertNotIn(SENTINEL, response.streams)
                    self.assertNotIn(str(paths.home.path), response.streams)
                    self.assertEqual(fixture.host.events, events)
                    self.assertEqual(fixture.host.rows, [])
                    self.assertEqual(self.home_contents(paths), before)
        returned.write_bytes(original)
        self.assert_success(fixture.take(Path("-"), "--dry-run", stdin=BytesIO(full)))
        self.assertEqual(fixture.host.rows, [])
        self.assertEqual(self.home_contents(paths), before)


class HomeIntake(KitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.paths = self.fixture.prepare_home()

        built = self.fixture.build(home=self.paths.home)
        self.assert_success(built)
        self.document = json.loads(built.stdout.splitlines()[-1])
        self.digest = self.document["digest"]
        self.manifest_path = self.paths.packets / self.digest / kepthome.MANIFEST
        self.grades = self.fixture.grades_file(self.document)

    def take_home(self, *flags: str, content: bytes | None = None, digest: str | None = None) -> RunResult:
        data = self.grades.read_bytes() if content is None else content
        result = self.fixture.take(
            Path("-"), *flags, packet=self.digest if digest is None else digest,
            home=self.paths.home, stdin=BytesIO(data),
        )
        for private in (SENTINEL, str(self.paths.home.path), self.paths.home.path.name, "internal error"):
            self.assertNotIn(private, result.streams)
        return result

    def test_standard_input_round_trip_leaves_an_open_runs_manifest_for_the_close(self) -> None:
        before = self.home_contents(self.paths)
        dry = self.take_home("--dry-run")
        self.assert_success(dry)
        self.assertIn("summary:", dry.stdout)
        self.assertEqual(self.fixture.host.rows, [])
        recorded = self.take_home(content=b"\xef\xbb\xbf" + self.grades.read_bytes())
        self.assert_success(recorded)
        self.assertIn("read-back: ok", recorded.stdout)
        self.assertIn("summary:", recorded.stdout)
        self.assertNotIn("cleanup:", recorded.stdout)
        self.assertEqual({row["packet_digest"] for row in self.fixture.host.rows}, {self.digest})
        self.assertEqual(len(self.fixture.host.rows), len(self.document["items"]))
        self.assertEqual(self.home_contents(self.paths), before)
        self.assertNotIn(SENTINEL, repr(self.fixture.host.rows))
        self.assert_success(self.close_home(self.paths))
        self.assertFalse(self.paths.directory.exists())

    def test_grades_stop_at_the_byte_bound_in_both_forms_before_the_record(self) -> None:
        self.assert_success(self.fixture.build())
        self.assert_bounded_intake(self.paths, self.digest, self.grades, "grades")

    def test_bad_or_missing_digest_does_not_touch_the_return_or_the_record(self) -> None:
        before = self.home_contents(self.paths)
        events = self.fixture.host.events.copy()
        for digest in (SENTINEL, "../" + SENTINEL, self.digest[:-1], self.digest.upper(), sha256(SENTINEL.encode()).hexdigest()):
            with self.subTest(digest=digest), patch.object(datafile, "read") as read:
                refused = self.take_home(digest=digest)
                self.assertEqual(refused.code, 1)
                self.assertIn("manifest:", refused.stdout)
                self.assertIn("packet", refused.stdout)
                self.assertNotIn(digest, refused.streams)
                read.assert_not_called()
        self.assertEqual(self.fixture.host.events, events)
        self.assertEqual(self.home_contents(self.paths), before)

    def test_home_manifest_is_held_to_its_owner_run_and_packet_directory(self) -> None:
        content = self.manifest_path.read_bytes()
        for key, value in (("run_id", str(UUID(int=27))), ("seed", self.document["seed"] + 1)):
            document = {**self.document, key: value}
            document["digest"] = panel.packet_digest(document)
            self.manifest_path.write_text(json.dumps(document))
            with self.subTest(field=key), patch.object(datafile, "read") as read:
                result = self.take_home()
                self.assertEqual(result.code, 1)
                self.assertIn("manifest:", result.stdout)
                self.assertIn("selected packet", result.stdout)
                read.assert_not_called()
        self.manifest_path.write_bytes(content)
        self.manifest_path.chmod(0o640)
        self.assertIn("unsafe packet manifest", self.take_home().stdout)
        self.manifest_path.unlink()
        self.manifest_path.symlink_to(self.fixture.manifest_path)
        self.assertIn("unsafe packet manifest", self.take_home().stdout)
        self.assertEqual(self.fixture.host.rows, [])

    def test_only_a_confirmed_write_cleans_a_closed_packet(self) -> None:
        self.assert_success(self.close_home(self.paths))
        before = self.home_contents(self.paths)
        self.assert_success(self.take_home("--dry-run"))
        self.assertEqual(self.home_contents(self.paths), before)
        for data in (SENTINEL.encode(), b"\xff" + SENTINEL.encode(), self.grades.read_bytes() + SENTINEL.encode()):
            with self.subTest(data_size=len(data)):
                result = self.take_home(content=data)
                self.assertIn("grades:", result.stdout)
                self.assertEqual(result.code, 1)
                self.assertEqual(self.home_contents(self.paths), before)
        self.fixture.host.fail_write = True
        self.assertIn("write: refus", self.take_home().stdout)
        self.assertEqual(self.home_contents(self.paths), before)
        self.fixture.host.fail_write = False
        with patch.object(panel_record, "read_sitting", return_value=None):
            refusal = self.take_home()
        self.assertIn("read-back: refus", refusal.stdout)
        self.assertEqual(refusal.code, 1)
        self.assertTrue(self.fixture.host.rows)
        self.assertEqual(self.home_contents(self.paths), before)

    def test_lock_held_after_record_leaves_the_manifest_for_the_second_close(self) -> None:
        self.assert_success(self.close_home(self.paths))
        with self.paths.lock() as lock:
            self.assertEqual(lock, kepthome.Lock.TAKEN)
            recorded = self.take_home()
        self.assert_success(recorded)
        self.assertIn("summary:", recorded.stdout)
        row, = (line for line in recorded.stdout.splitlines() if line.startswith("cleanup:"))
        self.assertIn("lock held", row)
        self.assertIn("manifest", row)
        self.assertTrue(self.manifest_path.exists())
        self.assertTrue(self.fixture.host.rows)
        self.assert_success(self.close_home(self.paths))
        self.assertFalse(self.paths.directory.exists())

    def test_close_finishing_between_record_confirmation_and_cleanup_is_done(self) -> None:
        confirm = _intake.write_and_check
        closes = []

        def finish_close(*args: Any, **kwargs: Any) -> panel_record.Sitting:
            sitting = confirm(*args, **kwargs)
            assert isinstance(sitting, panel_record.Sitting)
            self.assertEqual(sitting.packet_digest, self.digest)
            closes.append(self.close_home(self.paths))
            self.assertFalse(self.paths.directory.exists())
            return sitting

        with patch.object(_intake, "write_and_check", side_effect=finish_close):
            recorded = self.take_home()
        closed, = closes
        self.assert_success(closed)
        self.assert_success(recorded)
        self.assertIn("summary:", recorded.stdout)
        self.assertNotIn("cleanup:", recorded.stdout)
        self.assertFalse(self.paths.directory.exists())

    def test_after_close_only_the_returned_packet_is_retired_then_empty_parents(self) -> None:
        earlier = self.paths.packets / self.digest
        built = self.fixture.build(
            "--first-packet", self.digest, reader=SECOND_READER, enriched=None, home=self.paths.home,
        )
        self.assert_success(built)
        second = json.loads(built.stdout.splitlines()[-1])
        self.assert_success(self.close_home(self.paths))
        recorded = self.take_home()
        self.assert_success(recorded)
        self.assertFalse(earlier.exists())
        self.assertTrue((self.paths.packets / second["digest"] / kepthome.MANIFEST).exists())
        self.assertTrue(self.paths.packets.exists())
        paired = self.fixture.take(
            self.fixture.grades_file(second), packet=second["digest"], home=self.paths.home,
        )
        self.assert_success(paired)
        self.assertIn("agreement:", paired.stdout)
        self.assertFalse(self.paths.directory.exists())

    def test_cleanup_failures_leave_one_private_retry_after_the_summary(self) -> None:
        self.assert_success(self.close_home(self.paths))
        with patch.object(Path, "unlink", side_effect=PermissionError(SENTINEL)):
            result = self.take_home()
        self.assert_success(result)
        self.assertTrue(self.manifest_path.exists())
        self.assertTrue(self.fixture.host.rows)
        self.assertIn("summary:", result.stdout)
        cleanup, = (line for line in result.stdout.splitlines() if line.startswith("cleanup:"))
        self.assertIn("manifest", cleanup)
        self.assertIn(f"eval cross-judge --close --run {RUN}", cleanup)
        self.assertEqual(result.stdout.splitlines()[-1], cleanup)


class HomePackets(KitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.paths = self.fixture.prepare_home()

    def test_answer_and_second_reader_match_the_path_bytes_after_the_checkout_moves(self) -> None:
        fixture = self.fixture
        original = fixture.build()
        self.assert_success(original)
        second = fixture.build_second()
        self.assert_success(second)
        shutil.rmtree(fixture.checkout / evalset.SET_ROOT)
        home = fixture.build(home=self.paths.home)
        packet = self.assert_home_bytes(self.paths, original, home, fixture.output)
        self.assertIn(SENTINEL, (packet / kepthome.PAGE).read_text())
        self.assert_home_refusal(self.paths, "occupied")
        followup = fixture.build(
            "--first-packet", packet.name, reader=SECOND_READER, enriched=None, home=self.paths.home,
        )
        self.assert_home_bytes(self.paths, second, followup, fixture.second_output)

    def test_forms_and_bad_run_ids_stop_before_files_or_record_reads(self) -> None:
        absent = self.fixture.directory / SENTINEL
        with patch.object(kepthome.Run, "lock") as lock, patch.object(kept_answers, "read") as read:
            cases: tuple[tuple[tuple[str, ...], dict[str, Any], str], ...] = (
                ((str(absent),), {}, "--home"),
                (("--out", str(absent)), {}, "--home"),
                (("--first", str(absent)), {}, "--home"),
                ((), {"run": None}, "--run"),
                ((), {"run": "../" + SENTINEL}, "run id"),
                (("--first-packet", "a" * 64), {}, "--enriched"),
                (("--claims", "--first-packet", "a" * 64), {"enriched": None}, "--claims"),
            )
            for words, options, problem in cases:
                with self.subTest(words=words):
                    self.assert_home_refusal(self.paths, problem, *words, **options)
            self.assertNotEqual(self.fixture.build("--first-packet", "a" * 64).code, 0)
            read.assert_not_called()
            lock.assert_not_called()
        self.assertEqual(self.fixture.host.events, [])
        self.assertFalse(self.fixture.output.exists())

    def test_first_packet_holds_the_directory_the_run_and_the_manifest_digest(self) -> None:
        fixture = self.fixture
        original = fixture.build()
        packet = self.assert_home_bytes(self.paths, original, fixture.build(home=self.paths.home), fixture.output)
        other = self.paths.home.run(str(UUID(int=37)))
        assert isinstance(other, kepthome.Run)
        self.assertIsNone(other.create())
        shutil.copy2(self.paths.answers, other.answers)

        def refuse(digest: str, problem: str, run: kepthome.Run = self.paths) -> None:
            self.assert_home_refusal(
                run, problem, "--first-packet", digest, run=run.directory.name, reader=SECOND_READER, enriched=None,
            )

        with patch.object(kept_answers, "read") as read:
            refuse(packet.name, "another run", other)
            for bad in (SENTINEL, "a" * 63, "../" + packet.name, "a" * 64):
                with self.subTest(digest=bad):
                    refuse(bad, "digest" if len(bad) != 64 else "packet")
                    self.assertNotIn(bad, fixture.host.events)
            manifest = packet / kepthome.MANIFEST
            document = fixture.manifest()
            document["run_id"] = other.directory.name
            document["digest"] = panel.packet_digest(document)
            manifest.write_text(json.dumps(document))
            refuse(packet.name, "another run")
            shutil.copyfile(fixture.manifest_path, manifest)
            packet.rename(packet.with_name("d" * 64))
            refuse("d" * 64, "digest")
            read.assert_not_called()

    def test_first_packet_reader_kind_pins_and_item_hashes_are_held_before_publication(self) -> None:
        fixture = self.fixture
        first = fixture.build()
        packet = self.assert_home_bytes(self.paths, first, fixture.build(home=self.paths.home), fixture.output)
        manifest = packet / kepthome.MANIFEST

        def reject(problem: str, *flags: str, reader: str = SECOND_READER) -> None:
            self.assert_home_refusal(
                self.paths, problem, "--first-packet", packet.name, *flags, reader=reader, enriched=None,
            )

        reject("reader", reader=READER)
        reject("--rehearsal", "--rehearsal")
        manifest.chmod(0o644)
        reject("unsafe")
        manifest.chmod(0o600)
        manifest.write_text(SENTINEL)
        reject("JSON")
        shutil.copyfile(fixture.manifest_path, manifest)
        with patch.dict(fixture.host.run_row, product_version=VERSION + "-changed"):
            reject("run identity")
        mutated = fixture.manifest()
        for item in mutated["items"]:
            item["content_hash"] = sha256(SENTINEL.encode()).hexdigest()
        mutated["digest"] = panel.packet_digest(mutated)
        manifest.write_text(json.dumps(mutated))
        packet = packet.rename(packet.with_name(mutated["digest"]))
        reject("items differ")

    def test_unsafe_run_and_packet_levels_refuse_without_following_links(self) -> None:
        run = self.paths
        before = self.fixture.host.events.copy()
        run.directory.chmod(0o710)
        self.assert_home_refusal(run, "kept:")
        run.directory.chmod(0o700)
        self.assertEqual(self.fixture.host.events, before)
        run.packets.symlink_to(self.fixture.checkout, target_is_directory=True)
        self.assert_home_refusal(run, "write:")
        run.packets.unlink()
        run.packets.mkdir(mode=0o700)
        run.packets.chmod(0o750)
        self.assert_home_refusal(run, "write:")

    def test_set_and_file_refusals_leave_the_home_intact(self) -> None:
        run = self.paths
        source = run.set_root()
        assert isinstance(source, Path)
        shutil.rmtree(source)
        self.assert_home_refusal(run, "gold: refused")
        case = next(iter(self.fixture.cases))
        self.fixture.write_set({
            **self.fixture.cases, case: {**self.fixture.cases[case], "notes": "Fictional changed packet input."},
        })
        shutil.copytree(self.fixture.checkout / evalset.SET_ROOT, source)
        source.chmod(0o700)
        self.assert_home_refusal(run, "differs from the recorded run")
        run.answers.write_text(SENTINEL + "\n")
        refusal = self.assert_home_refusal(run, "findings: 1")
        self.assertNotIn("line 1", refusal.streams)
        run.answers.unlink()
        run.answers.symlink_to(self.fixture.kept)
        self.assert_home_refusal(run, "unsafe")
        run.answers.unlink()
        refusal = self.assert_home_refusal(run, "kept: refused")
        self.assertIn("eval run --slice", refusal.stdout)
        self.assertIn("--keep", refusal.stdout)
        self.assertFalse(run.packets.exists())

    def test_failed_rename_cleans_the_staging_directory_and_only_new_parents(self) -> None:
        for existing in (False, True):
            if existing:
                self.paths.packets.mkdir(mode=0o700)
            with self.subTest(existing=existing), patch.object(Path, "replace", side_effect=OSError(SENTINEL)):
                self.assert_home_refusal(self.paths, "write: refused")

    def test_close_during_publication_refuses_then_the_builder_publishes(self) -> None:
        replace_directory = Path.replace
        closes: list[RunResult] = []
        observations = []

        def pause(staging: Path, destination: Path) -> Path:
            self.assertEqual(staging.parent, self.paths.packets)
            self.assertEqual(destination.parent, self.paths.packets)
            before = self.home_contents(self.paths)
            closed = self.close_home(self.paths)
            closes.append(closed)
            after = self.home_contents(self.paths)
            observations.append((before, after))
            return replace_directory(staging, destination)

        with patch.object(Path, "replace", pause):
            built = self.fixture.build(home=self.paths.home)
        self.assert_success(built)
        closed, = closes
        (before, after), = observations
        self.assertIn("kept: refus", closed.stdout)
        self.assertIn("lock is held", closed.stdout)
        self.assertNotIn(str(self.paths.directory), closed.streams)
        self.assertEqual(before, after)
        self.assertEqual(closed.code, 1)
        self.assertTrue(self.paths.answers.exists())
        self.assertTrue(self.paths.set_copy.exists())
        packet, = self.paths.packets.iterdir()
        self.assertTrue((packet / kepthome.PAGE).is_file())

    def test_close_before_build_leaves_no_place_to_publish(self) -> None:
        with self.paths.lock() as held:
            self.assertEqual(held, kepthome.Lock.TAKEN)
            self.assert_home_refusal(self.paths, "lock is held")
        closed = self.close_home(self.paths)
        self.assertEqual(closed.code, 0, closed.streams)
        self.assertFalse(self.paths.directory.exists())
        refused = self.assert_home_refusal(self.paths, "kept: refused")
        self.assertIn("eval run --slice", refused.stdout)
        self.assertFalse(self.paths.directory.exists())
        self.assertEqual(self.fixture.host.events, [])



class DrawAndBlindness(KitTestCase):
    def test_answers_packets_accept_both_kept_formats(self) -> None:
        fixture = self.fixture
        raw_header, first, *_ = map(json.loads, fixture.kept.read_bytes().splitlines())
        self.assertEqual(raw_header["format"], 3)
        self.assertIn("support", first)
        self.assertIn("attribution", first["passages"][0])
        current = self.build()
        second = self.build_second()

        legacy_pin = fixture.rewrite_kept_as_format_two()
        legacy_dir = fixture.directory / "legacy-packet"
        self.assert_success(fixture.build(out=legacy_dir))
        legacy = fixture.manifest(legacy_dir)
        self.assertEqual(legacy["packet_format"], current["packet_format"])
        self.assertEqual(legacy["items"], current["items"])
        self.assertEqual(legacy["kept_pin"], asdict(legacy_pin))
        self.assertEqual(legacy["kept_file_pin"], asdict(legacy_pin))
        self.assertNotEqual(legacy["digest"], current["digest"])

        legacy_second_dir = fixture.directory / "legacy-second-packet"
        self.assert_success(fixture.build_second(first=legacy_dir / "manifest.json", out=legacy_second_dir))
        legacy_second = fixture.manifest(legacy_second_dir)
        self.assertEqual(legacy_second["items"], second["items"])
        self.assertEqual(legacy_second["first_digest"], legacy["digest"])

    def test_manifests_and_digests_hold_whatever_the_page_looks_like(self) -> None:
        fixture = self.fixture
        first = self.build()
        second = self.build_second()
        for path, packet, file_hash, digest in (
            (fixture.manifest_path, first,
             "c0ff859dcb4d41504eb95a46059bb3f3ac470ea7fc7ccf103d604dcd1a5c6e41",
             "fda6c06447e7d1829b01d1f345cd7f943125e5159fc6a69f4b23e32aecb0247b"),
            (fixture.second_output / "manifest.json", second,
             "a17ce35df41477f5f4bafe314c57e1e9890042cfa7cc1d486a43ab2952948c51",
             "f37d32c31b780896db1017d4f4453d53581e0778b2aad5099212572161281f2b"),
        ):
            with self.subTest(manifest=path.parent.name):
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), file_hash)
                self.assertEqual(packet["digest"], digest)

    def test_builds_are_byte_identical_and_draw_and_display_use_separate_orders(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        second = fixture.directory / "second"
        self.assert_success(fixture.build(out=second))
        for name in ("packet.html", "manifest.json"):
            self.assertEqual((fixture.output / name).read_bytes(), (second / name).read_bytes())

        def order(answer: kept_answers.KeptAnswer, *prefix: str) -> str:
            value = json.dumps([*prefix, SEED, answer.case_id, answer.repeat], separators=(",", ":"))
            return sha256(value.encode()).hexdigest()

        scored = sorted((answer for answer in fixture.answers if "score" in answer.judge), key=order)
        asked = manifest["asked"]
        cutoff = asked[panel_record.RANDOM]
        random = scored[:cutoff]
        enriched = [answer for answer in scored[cutoff:] if answer.judge["score"] in (0, 1)][:asked[panel_record.FAILURE_ENRICHED]]
        self.assertTrue(enriched)
        expected = sorted([*random, *enriched], key=lambda answer: order(answer, "display"))
        self.assertNotEqual(expected, [*random, *enriched])
        self.assertEqual([
            (item["ordinal"], item["case_id"], item["repeat"], item["part"], item["judge_grade"])
            for item in manifest["items"]
        ], [
            (ordinal, answer.case_id, answer.repeat, panel_record.RANDOM if answer in random else panel_record.FAILURE_ENRICHED,
             answer.judge["score"])
            for ordinal, answer in enumerate(expected, 1)
        ])
        self.assertEqual(manifest["drawn"], {panel_record.RANDOM: len(random), panel_record.FAILURE_ENRICHED: len(enriched)})

        self.assertEqual(manifest["packet_format"], panel.PACKET_FORMAT)
        self.assertIsNone(manifest["first_digest"])
        self.assertEqual(manifest["kept_file_pin"], asdict(kept_answers.pin(fixture.kept.read_bytes())))
        self.assertEqual(manifest["set_digest"], fixture.host.run_row["set_digest"])
        gold, evidence = panel_record.BASES
        drawn = {item["case_id"] for item in manifest["items"]}
        present = {case_id: fixture.cases[case_id].get("gold", []) for case_id in drawn}
        self.assertEqual({item["basis"] for item in manifest["items"]}, {gold, evidence})
        self.assertTrue(all(item["arm"] in panel_record.ARMS for item in manifest["items"]))
        self.assertEqual([item["basis"] for item in manifest["items"]],
                         [gold if present[item["case_id"]] else evidence for item in manifest["items"]])
        sources = {span["source_id"] for spans in present.values() for span in spans}
        requested = sorted(number for number, opinion in fixture.host.opinions.items()
                           if source_id(opinion["source"], number) in sources)
        self.assertEqual(fixture.host.caption_requests, [requested, requested])
        self.assertNotIn(SENTINEL, fixture.manifest_path.read_text(encoding="utf-8"))

    def test_blind_third_by_seed_rounds_in_each_part(self) -> None:
        fixture = self.fixture
        numbers = range(1, 45)
        fixture.write_set(fixture.make_cases(numbers))
        fixture.record_answers(tuple(_answer(number, 1, 0) for number in numbers))
        _, blind = panel_record.ARMS
        for size, target in ((22, 7), (11, 4), (2, 1), (1, 0)):
            chosen: list[set[str]] = []
            for seed in (SEED, SEED + 1):
                with self.subTest(size=size, seed=seed):
                    out = fixture.directory / f"draw-{size}-{seed}"
                    result = fixture.build(random=size, enriched=size, seed=seed, out=out)
                    self.assert_success(result)
                    items = fixture.manifest(out)["items"]
                    self.assertEqual(len(items), 2 * size)
                    for part in (panel_record.RANDOM, panel_record.FAILURE_ENRICHED):
                        part_items = [item for item in items if item["part"] == part]
                        self.assertEqual(len(part_items), size)
                        case_ids = sorted((item["case_id"] for item in part_items), key=lambda case_id: (
                            sha256(json.dumps(["arm", seed, case_id], separators=(",", ":")).encode()).hexdigest(), case_id,
                        ))
                        self.assertCountEqual(
                            [item["case_id"] for item in part_items if item["arm"] == blind], case_ids[:target],
                        )
                        self.assertIn(f"{part} {blind} {target}/{target}", result.stdout)
                    chosen.append({item["case_id"] for item in items if item["arm"] == blind})
            if target and len(chosen) == 2:
                self.assertNotEqual(chosen[0], chosen[1])

    def test_repeats_share_an_arm_within_and_across_parts(self) -> None:
        fixture = self.fixture
        shown, blind = panel_record.ARMS
        repeated = [answer for answer in fixture.answers if answer.case_id == _case_id(EVIDENCE_CASE)]
        other = _answer(4, 1, 0)
        fixture.record_answers((*repeated, other))
        out = fixture.directory / "across-parts"
        result = fixture.build(random=1, enriched=2, out=out)
        self.assert_success(result)
        items = fixture.manifest(out)["items"]
        siblings = [item for item in items if item["case_id"] == repeated[0].case_id]
        self.assertCountEqual([item["part"] for item in siblings], (panel_record.RANDOM, panel_record.FAILURE_ENRICHED))
        self.assertCountEqual([item["repeat"] for item in siblings], [answer.repeat for answer in repeated])
        # The repeated case has priority in the seeded order, but its random item would exceed that part's target.
        self.assertEqual([item["arm"] for item in siblings], [shown, shown])
        [single] = [item for item in items if item["case_id"] == other.case_id]
        self.assertEqual((single["part"], single["arm"]), (panel_record.FAILURE_ENRICHED, blind))
        self.assertIn(f"random {blind} 0/0, failure-enriched {blind} 1/1", result.stdout)

        fixture.record_answers(repeated)
        result = fixture.build(random=2, enriched=0)
        self.assert_success(result)
        items = fixture.manifest()["items"]
        self.assertCountEqual([item["repeat"] for item in items], [answer.repeat for answer in repeated])
        self.assertEqual([(item["part"], item["arm"]) for item in items], [(panel_record.RANDOM, shown)] * 2)
        self.assertIn(f"random {blind} 0/1, failure-enriched {blind} 0/0", result.stdout)

    def test_shuffling_unpinned_rehearsal_lines_changes_only_the_file_pin_and_packet_digest(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        manifest = self.build("--rehearsal")
        original = fixture.kept.read_bytes()
        fixture.rewrite_kept(fixture.header, reversed(fixture.answers))
        shuffled = fixture.kept.read_bytes()
        self.assertNotEqual(shuffled, original)
        second = fixture.directory / "shuffled"
        self.assert_success(fixture.build("--rehearsal", out=second))
        revised = fixture.manifest(second)
        self.assertNotEqual(revised["digest"], manifest["digest"])
        self.assertEqual(revised, {
            **manifest, "kept_file_pin": asdict(kept_answers.pin(shuffled)), "digest": panel.packet_digest(revised),
        })
        original_page = (fixture.output / "packet.html").read_text(encoding="utf-8")
        prefix_length = panel.DIGEST_PREFIX_LENGTH
        expected_page = original_page.replace(manifest["digest"], revised["digest"]).replace(
            manifest["digest"][:prefix_length], revised["digest"][:prefix_length],
        )
        self.assertEqual((second / "packet.html").read_text(encoding="utf-8"), expected_page)

    def test_short_parts_and_failed_gradings_are_counted(self) -> None:
        fixture = self.fixture
        requested = len(fixture.answers)
        result = fixture.build(random=1, enriched=requested)
        self.assert_success(result)
        manifest = fixture.manifest()
        drawn = manifest["drawn"][panel_record.FAILURE_ENRICHED]
        self.assertGreater(drawn, 0)
        self.assertLess(drawn, requested)
        self.assertIn(f"failure-enriched {drawn}/{requested}", result.stdout)
        self.assertIn("failed gradings 1", result.stdout)
        failed = fixture.answers[-1]
        self.assertNotIn(failed.case_id, {item["case_id"] for item in manifest["items"]})

        scored = [answer for answer in fixture.answers if "score" in answer.judge]
        fixture.record_answers(tuple(replace(answer, judge={**answer.judge, "score": 3, "failure_modes": []}) for answer in scored))
        empty = fixture.directory / "no-low-scores"
        result = fixture.build(random=requested, enriched=2, out=empty)
        self.assert_success(result)
        self.assertIn(f"random {len(scored)}/{requested}, failure-enriched 0/2, failed gradings 0", result.stdout)
        self.assertEqual(fixture.manifest(empty)["drawn"], {panel_record.RANDOM: len(scored), panel_record.FAILURE_ENRICHED: 0})


class SecondDraw(KitTestCase):
    def test_second_draw_keeps_the_first_random_items_content_and_uses_its_own_seed(self) -> None:
        fixture = self.fixture
        first = self.build(random=4)
        first_random = [item for item in first["items"] if item["part"] == panel_record.RANDOM]
        self.assertLess(len(first_random), len(first["items"]))
        second = self.build_second()
        rebuild = fixture.directory / "rebuild"
        self.assert_success(fixture.build_second(out=rebuild))
        for name in ("packet.html", "manifest.json"):
            self.assertEqual((fixture.second_output / name).read_bytes(), (rebuild / name).read_bytes())

        other_seed = SEED + 1
        other = fixture.directory / "other-seed"
        self.assert_success(fixture.build_second(out=other, seed=other_seed))
        other_manifest = fixture.manifest(other)
        self.assertNotEqual(
            {(item["case_id"], item["repeat"]) for item in second["items"]},
            {(item["case_id"], item["repeat"]) for item in other_manifest["items"]},
        )

        def page_items(out: Path) -> tuple[list[str], list[Any], dict[str, Any]]:
            page = (out / "packet.html").read_text(encoding="utf-8")
            sections = re.findall(r'<section class="item" .*?(?=<section class="(?:item|return)")', page, re.S)
            blocks = dict(re.findall(r'<script type="application/json" id="([^"]+)">(.*?)</script>', page, re.S))
            return sections, json.loads(blocks["judge-readings"]), json.loads(blocks["blind-references"])

        def order(item: Mapping[str, Any], domain: str, seed: int) -> str:
            payload = json.dumps([domain, seed, item["case_id"], item["repeat"]], separators=(",", ":"))
            return sha256(payload.encode()).hexdigest()

        first_sections, first_judge, first_blind = page_items(fixture.output)
        count = 2
        for packet, out, seed in ((second, fixture.second_output, SEED), (other_manifest, other, other_seed)):
            with self.subTest(seed=seed):
                sections, readings, blind = page_items(out)
                expected_counts = {panel_record.RANDOM: count, panel_record.FAILURE_ENRICHED: 0}
                self.assertEqual(packet["asked"], expected_counts)
                self.assertEqual(packet["drawn"], expected_counts)
                bound = set(panel.MANIFEST_KEYS) - {"kind", "reader", "seed", "first_digest", "items", "asked", "drawn", "digest"}
                self.assertEqual({key: packet[key] for key in bound}, {key: first[key] for key in bound})
                self.assertEqual((packet["kind"], packet["reader"], packet["seed"], packet["first_digest"]),
                                 (panel_record.SECOND_READER, SECOND_READER, seed, first["digest"]))

                drawn = sorted(first_random, key=partial(order, domain=panel_record.SECOND_READER, seed=seed))[:count]
                expected = sorted(drawn, key=partial(order, domain="display", seed=seed))
                stable_keys = set(panel.ITEM_KEYS) - {"ordinal", "content_hash"}
                for ordinal, (item, original) in enumerate(zip(packet["items"], expected, strict=True), 1):
                    self.assertEqual(item["ordinal"], ordinal)
                    self.assertEqual({key: item[key] for key in stable_keys}, {key: original[key] for key in stable_keys})
                    old = original["ordinal"]
                    self.assertEqual(item["content_hash"] == original["content_hash"], ordinal == old)
                    ordinal_markup = rf'(data-ordinal="|name="(?:check|grade)-){old}\b'
                    renumbered = re.sub(ordinal_markup, rf"\g<1>{ordinal}", first_sections[old - 1])
                    renumbered = renumbered.replace(
                        f"Answer {old} of {len(first['items'])}</p>", f"Answer {ordinal} of {len(packet['items'])}</p>",
                    )
                    self.assertEqual(sections[ordinal - 1].strip(), renumbered.strip())
                    self.assertEqual(readings[ordinal - 1], first_judge[old - 1])
                    self.assertEqual(blind.get(str(ordinal)), first_blind.get(str(old)))

    def test_second_packet_digest_binds_the_first_digest_and_file_pin_separately(self) -> None:
        first = self.build(random=4)
        second = self.build_second()
        digest = second["digest"]
        self.assertEqual(second["first_digest"], first["digest"])
        self.assertEqual(panel.packet_digest(second), digest)
        other_packet = sha256(b"fictitious replacement first packet").hexdigest()
        other_pin = asdict(kept_answers.pin(b"fictitious other kept answers\n"))
        self.assertNotEqual(panel.packet_digest({**second, "first_digest": other_packet}), digest)
        self.assertNotEqual(panel.packet_digest({**second, "kept_file_pin": other_pin}), digest)


class Page(KitTestCase):
    def page(self) -> tuple[str, str]:
        self.build()
        source = (self.fixture.output / "packet.html").read_text(encoding="utf-8")
        [script] = re.findall(r"<script\s*>(.*?)</script\s*>", source, re.S)
        return source, script

    def function_body(self, script: str, name: str) -> str:
        match = re.search(rf"\bfunction\s+{name}\s*\([^)]*\)\s*\{{(.*?)"
                          r"(?=\bfunction\s+\w+\s*\(|\bconst\s+actions\s*=)", script, re.S)
        self.assertIsNotNone(match, name)
        assert match is not None
        return match[1]

    def test_facts_show_the_reader_item_count_and_time_estimate(self) -> None:
        fixture = self.fixture
        for random, enriched, time in ((1, 0, "about 3 to 4 minutes"), (3, 2, "about 15 to 20 minutes")):
            with self.subTest(random=random, enriched=enriched):
                out = fixture.directory / f"packet-{random}"
                self.assert_success(fixture.build(out=out, random=random, enriched=enriched))
                manifest = fixture.manifest(out)
                source = (out / "packet.html").read_text(encoding="utf-8")
                [facts] = re.findall(r'<dl class="facts">(.*?)</dl>', source, re.S)
                self.assertEqual(re.findall(r"<dt>([^<]+)</dt><dd>([^<]+)</dd>", facts), [
                    ("Reader", manifest["reader"]), ("Answers", str(len(manifest["items"]))), ("Time", time),
                ])

    def test_page_takes_its_title_groups_instructions_and_has_a_save_and_return_section(self) -> None:
        source, _ = self.page()
        self.assertEqual(re.findall(r"<(title|h1)>([^<]+)</\1>", source),
                         [("title", "Research Answer Grading"), ("h1", "Research Answer Grading")])
        [instructions] = re.findall(r'<section class="instructions"[^>]*>(.*?)</section>', source, re.S)
        self.assertEqual(re.findall(r"<h2>([^<]+)</h2>", instructions), [
            "For each answer", "How to grade", "After the last grade", "Saving and returning",
        ])
        self.assertRegex(source, r'<section class="return">\s*<h2>Save and return</h2>')

    def test_items_show_steps_answer_cards_and_folded_passages_without_point_marks(self) -> None:
        source, _ = self.page()
        items = self.fixture.manifest()["items"]
        answers = {(answer.case_id, answer.repeat): answer for answer in self.fixture.answers}
        self.assertEqual(re.findall(r'<p class="label">([^<]+)</p>\s*<h2 class="question">([^<]+)</h2>', source), [
            (f"Answer {item['ordinal']} of {len(items)}", answers[item["case_id"], item["repeat"]].question)
            for item in items
        ])
        cards = re.findall(r'<div class="point">(.*?)</div>\s*<aside class="comparison" hidden>', source, re.S)
        self.assertEqual(len(cards), len(items))
        shown, blind = panel_record.ARMS
        sections = re.findall(r'<section class="item" .*?(?=<section class="(?:item|return)")', source, re.S)
        self.assertEqual({item["arm"] for item in items}, {shown, blind})
        for item, card, section in zip(items, cards, sections, strict=True):
            answer = answers[item["case_id"], item["repeat"]]
            self.assertIn(answer.answer, card)
            self.assertIn(answer.passages[0].text, card)
            self.assertIn('<fieldset data-input="grades" disabled>', card)
            is_blind = item["arm"] == blind
            with self.subTest(ordinal=item["ordinal"], arm=item["arm"]):
                self.assertEqual(re.findall(r'<p class="step">([^<]+)</p>', section), [
                    "After freezing · Check the reference", "Step 1 · Grade the answer",
                ] if is_blind else ["Step 1 · Check the reference", "Step 2 · Grade the answer"])
                # Evidence passages fold to their captions, except where they stand in for a hidden reference.
                self.assertEqual(re.findall(r'<details class="passage"( open)?>', card),
                                 [" open" if is_blind else ""] * len(answer.passages))
                self.assertEqual(is_blind, 'class="note" data-blind-instructions' in section)
                self.assertIn("<h3>The AI judge’s reading</h3>", section)
        self.assertNotRegex(source, r">\s*(?:Right|Wrong|Not sure)\s*<")

    def test_page_exposes_only_reader_material_and_holds_the_judge_data_in_json(self) -> None:
        manifest = self.build()
        source = (self.fixture.output / "packet.html").read_text(encoding="utf-8")
        data_pattern = r'<script type="application/json" id="([^"]+)">(.*?)</script>'
        data_blocks = re.findall(data_pattern, source, re.S)
        self.assertEqual(len(data_blocks), 2)
        blocks = dict(data_blocks)
        self.assertEqual(set(blocks), {"judge-readings", "blind-references"})
        outside = re.sub(data_pattern, "", source, flags=re.S)
        visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", outside, flags=re.S)
        self.assertNotRegex(visible, r'<(?:link|iframe|img|embed|object|base)\b|\b(?:src|href|srcset|action|poster)\s*=')
        self.assertNotRegex(outside, r'https?://|\bfetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon|@import|\burl\s*\(')
        self.assertNotRegex(visible, r"Judge’s (?:grade|reason|failure modes)|\bdata-judge|failure-enriched|fictitious-(?:message|chunk|document)")
        self.assertNotIn(judge.FAILURE_MODES[0], outside)
        self.assertIn("<h3>Reference answer</h3>", visible)
        answers = {(answer.case_id, answer.repeat): answer for answer in self.fixture.answers}
        expected_judge = []
        expected_blind = {}
        shown, _ = panel_record.ARMS
        for item in manifest["items"]:
            answer = answers[item["case_id"], item["repeat"]]
            passage = answer.passages[0]
            for text in (answer.question, answer.answer, passage.caption, passage.text):
                self.assertIn(text, visible)
            gold_passage = None
            if spans := self.fixture.cases[item["case_id"]].get("gold"):
                [span] = spans
                opinion = next(row for row in self.fixture.host.opinions.values()
                               if source_id(row["source"], row["opinion_id"]) == span["source_id"])
                caption = " ".join((opinion["case_name"], *opinion["reporter_cites"], opinion["court"], opinion["decided_date"]))
                gold_passage = {"caption": caption, "text": span["quote"]}
            if item["arm"] == shown:
                self.assertIn(answer.reference, visible)
                if gold_passage is not None:
                    for text in gold_passage.values():
                        self.assertIn(text, visible)
            else:
                self.assertNotIn(answer.reference, outside)
                if gold_passage is not None:
                    for text in gold_passage.values():
                        self.assertNotIn(text, outside)
                expected_blind[str(item["ordinal"])] = {"reference": answer.reference, "gold_passage": gold_passage}
            self.assertIn(f'<p class="label">Answer {item["ordinal"]} of {len(manifest["items"])}</p>', visible)
            self.assertNotIn(answer.case_id, visible)
            self.assertNotIn(str(answer.judge["reason"]).split()[0], outside)
            expected_judge.append({"grade": answer.judge["score"], "failure_modes": answer.judge["failure_modes"],
                                   "reason": answer.judge["reason"]})
        self.assertEqual(json.loads(blocks["judge-readings"]), expected_judge)
        self.assertEqual(json.loads(blocks["blind-references"]), expected_blind)
        self.assertNotIn(SENTINEL, self.fixture.manifest_path.read_text(encoding="utf-8"))

    def test_phase_table_orders_actions_and_limits_editing_to_the_right_phase(self) -> None:
        source, script = self.page()
        [table] = re.findall(r"\bconst\s+phases\s*=\s*\{(.*?)\}\s*;", script, re.S)
        phases = re.findall(r'"([\w-]+)"\s*:\s*\{([^{}]*)\}', table)
        actions = {
            "grading": ["freeze"],
            "blind-checks": ["finish"],
            "save": ["download-frozen-again", "reveal"],
            "reveal-and-codes": ["download-frozen-again", "finish-codes"],
            "complete": ["download-frozen-again", "download-completed-again"],
        }
        self.assertEqual([name for name, _ in phases], list(actions))
        for name, phase in phases:
            with self.subTest(phase=name):
                [controls] = re.findall(r"\bactions\s*:\s*(\[[^\]]*\])", phase)
                self.assertEqual(ast.literal_eval(controls), actions[name])
                self.assertEqual(re.findall(r"\bcheckArm\s*:\s*(\w+)", phase), {
                    "grading": ["shownArm"], "blind-checks": ["blindArm"],
                }.get(name, []))
                for flag, enabled in (
                    ("grade", name == "grading"),
                    ("code", name == "reveal-and-codes"),
                    ("showBlind", name != "grading"),
                    ("showJudge", name in ("reveal-and-codes", "complete")),
                ):
                    values = re.findall(rf"\b{flag}\s*:\s*(\w+)", phase)
                    self.assertIn(values, ([], ["true"], ["false"]))
                    self.assertEqual(values == ["true"], enabled)

        buttons = re.findall(r"<button\b[^>]*\bdata-action\b[^>]*>", source)
        ids = []
        for button in buttons:
            [button_id] = re.findall(r'\bid\s*=\s*"([^"]+)"', button)
            ids.append(button_id)
            self.assertRegex(button, r"\sdisabled\b")
            self.assertEqual(bool(re.search(r"\shidden\b", button)), button_id != "freeze")
        self.assertCountEqual(ids, {control for controls in actions.values() for control in controls})
        self.assertRegex(script, r"\bconst\s+phaseOrder\s*=\s*Object\.keys\(\s*phases\s*\)")
        refresh = self.function_body(script, "refresh")
        self.assertRegex(refresh, r"button\.hidden\s*=\s*!phase\.actions\.includes\(\s*button\.id\s*\)")
        self.assertRegex(refresh, r"button\.disabled\s*=\s*button\.hidden\s*\|\|")
        self.assertRegex(refresh, r"\bconst\s+blind\s*=\s*item\.dataset\.arm\s*===\s*blindArm\b")
        [editable] = re.findall(r"\bconst\s+editable\s*=\s*\{([^{}]*)\}", refresh)
        for field, rule in (
            ("grades", "phase.grade && (blind || state.checks[index] !== null)"),
            ("checks", "phase.checkArm === item.dataset.arm"),
            ("codes", "phase.code"),
        ):
            with self.subTest(field=field):
                [expression] = re.findall(rf"\b{field}\s*:\s*([^,]+)", editable)
                self.assertEqual(re.sub(r"\s+", "", expression), rule.replace(" ", ""))
        self.assertRegex(refresh, r"field\.disabled\s*=\s*!editable\[\s*key\s*\]")
        fields = re.findall(r"<fieldset\b[^>]*\bdata-input\b[^>]*>", source)
        self.assertTrue(fields)
        for field in fields:
            self.assertRegex(field, r"\sdisabled\b")

    def test_finish_freezes_and_offers_the_file_and_only_the_save_confirmation_reveals(self) -> None:
        source, script = self.page()
        self.assertRegex(source, r'<button\b[^>]*\bid\s*=\s*"reveal"[^>]*>[^<]*I saved the frozen file')
        self.assertRegex(script, r'"finish"\s*:\s*saveFrozen\b')
        self.assertRegex(script, r'"reveal"\s*:\s*reveal\b')
        self.assertRegex(script, r"if\s*\(\s*!button\.disabled\s*\)\s*\{\s*actions\[\s*button\.id\s*\]\(")
        advance = self.function_body(script, "advance")
        self.assertRegex(advance, r"state\.phase\s*=\s*phaseOrder\[\s*phaseOrder\.indexOf\(\s*state\.phase\s*\)\s*\+\s*1\s*\]")
        save = self.function_body(script, "saveFrozen")
        self.assertRegex(save, r"\bofferDownload\(\s*false\s*\)")
        self.assertNotRegex(save, r"\b(?:readComparisons|reveal)\s*\(")
        self.assertRegex(self.function_body(script, "reveal"), r"\breadComparisons\(\s*state\.grades\s*\)")
        restore = self.function_body(script, "restore")
        self.assertRegex(restore, r"if\s*\(\s*phase\.showJudge\s*\)\s*\{[^{}]*\breadComparisons\(")
        self.assertEqual(len(re.findall(r"\breadComparisons\s*\(", script)), 3)

    def test_code_choices_are_added_once_at_reveal_and_only_for_disagreements(self) -> None:
        source, script = self.page()
        [choices] = re.findall(r'<template\s+id\s*=\s*"reason-choices"\s*>(.*?)</template>', source, re.S)
        self.assertRegex(choices, r'<fieldset\b[^>]*\bdata-input\s*=\s*"codes"')
        self.assertNotRegex(re.sub(r"<template\b[^>]*>.*?</template>", "", source, flags=re.S),
                            r'<fieldset\b[^>]*\bdata-input\s*=\s*"codes"')
        place = self.function_body(script, "placeComparisons")
        self.assertRegex(place, r'\bif\s*\(\s*disagrees\s*\)\s*\{[^{}]*'
                                r'getElementById\(\s*"reason-choices"\s*\)\s*\.content\s*\.cloneNode\(\s*true\s*\)')
        self.assertRegex(place, r"\bcomparison\.append\(\s*choices\s*\)")
        refresh = self.function_body(script, "refresh")
        [gate] = re.findall(r"if\s*\(\s*phase\.showJudge\s*&&\s*!comparisonsPlaced\s*\)\s*\{([^{}]*)\}", refresh)
        self.assertRegex(gate, r"\bplaceComparisons\(\s*\)")
        self.assertRegex(gate, r"\bcomparisonsPlaced\s*=\s*true\b")
        self.assertEqual(len(re.findall(r"\bplaceComparisons\s*\(", script)), 2)
        compare = self.function_body(script, "readComparisons")
        [expression] = re.findall(r"\bdisagrees\s*:\s*([^,]+),", compare)
        self.assertEqual(re.sub(r"\s+", "", expression), "(grades[index]>=rightFloor)!==(reading.grade>=rightFloor)")
        self.assertRegex(refresh, r'querySelector\(\s*"\.comparison"\s*\)\.hidden\s*=\s*!phase\.showJudge')

    def test_page_places_record_words_and_floor_from_substitutions(self) -> None:
        source, script = self.page()
        template = packets.TEMPLATE_PATH.read_text(encoding="utf-8")
        template_script = re.findall(r"<script\s*>(.*?)</script\s*>", template, re.S)[0]
        for name, placeholder, expected in (
            ("rightFloor", "RIGHT_FLOOR", panel_record.RIGHT_FLOOR),
            ("checkWords", "CHECKS_JSON", list(panel_record.REFERENCE_CHECKS)),
            ("reasonCodes", "CODES_JSON", list(panel_record.REASON_CODES)),
        ):
            with self.subTest(name=name):
                prefix = rf"\bconst\s+{name}\s*=\s*"
                [rendered] = re.findall(prefix + r"([^;]+);", script)
                self.assertEqual(json.loads(rendered), expected)
                self.assertRegex(template_script, prefix + rf"\${placeholder}\s*;")
        [arms] = re.findall(r"\bconst\s+\[\s*shownArm\s*,\s*blindArm\s*\]\s*=\s*([^;]+);", script)
        self.assertEqual(json.loads(arms), list(panel_record.ARMS))
        for kind, words in (("checks", panel_record.REFERENCE_CHECKS), ("codes", panel_record.REASON_CODES)):
            with self.subTest(kind=kind):
                groups = re.findall(rf'<fieldset\b[^>]*\bdata-input\s*=\s*"{kind}"[^>]*>(.*?)</fieldset>', source, re.S)
                count = 1 if kind == "codes" else len(self.fixture.manifest()["items"])
                self.assertEqual(len(groups), count)
                for group in groups:
                    self.assertEqual(re.findall(r'<input\b[^>]*\bvalue\s*=\s*"([^"]+)"', group), list(words))
        for word in (*panel_record.REFERENCE_CHECKS, *panel_record.REASON_CODES):
            quoted = rf"""["']{re.escape(word)}["']"""
            self.assertNotRegex(template, rf"\bvalue\s*=\s*{quoted}")
            self.assertNotRegex(template_script, quoted)

    def test_both_downloads_use_one_header_and_four_field_line_shape(self) -> None:
        _, script = self.page()
        manifest = self.fixture.manifest()
        download = self.function_body(script, "offerDownload")
        [(completed, frozen)] = re.findall(r'\bcompleted\s*\?\s*"([^"]+)"\s*:\s*"([^"]+\.txt)"', download)
        self.assertEqual((completed, frozen), ("panel-grades.txt", "panel-grades-frozen.txt"))
        prefix = manifest["digest"][:panel.DIGEST_PREFIX_LENGTH]
        header = re.escape(f'panel: {manifest["reader"]} {prefix} ')
        self.assertRegex(download, rf'\bconst\s+header\s*=\s*"{header}"\s*\+\s*state\.date')
        self.assertRegex(download, r"\[\s*header\s*,\s*\.\.\.\s*state\.grades\.map\(")
        [line] = re.findall(r'\breturn\s+\[(.*?)\]\s*\.join\(\s*" "\s*\)', download, re.S)
        self.assertEqual([re.sub(r"\s+", "", field) for field in line.split(",")],
                         ["items[index].dataset.ordinal", "grade", "state.checks[index]", "code"])
        self.assertRegex(download, r'\bconst\s+code\s*=\s*completed\s*\?\s*state\.codes\[\s*index\s*\]\s*\?\?\s*"-"\s*:\s*"-"')
        self.assertRegex(download, r"link\.download\s*=\s*name\b")
        self.assertRegex(self.function_body(script, "complete"), r"\bofferDownload\(\s*true\s*\)")
        for button, completed_file in (("download-frozen-again", "false"), ("download-completed-again", "true")):
            self.assertRegex(script, rf'"{button}"\s*:\s*\(\s*\)\s*=>\s*offerDownload\(\s*{completed_file}\s*\)')

    def test_a_phase_moves_only_when_its_save_is_kept(self) -> None:
        _, script = self.page()
        remember = self.function_body(script, "remember")
        # The revision follows the write; a failed write leaves it, and returns false.
        self.assertLess(remember.index("setItem(storageKey"), remember.index("state.revision = next.revision"))
        self.assertRegex(remember, r"catch\s*\(\s*error\s*\)\s*\{\s*return false;")
        step = self.function_body(script, "step")
        self.assertRegex(step, r"if\s*\(\s*!remember\(\)\s*&&\s*savedExists\(\)\s*\)\s*\{\s*Object\.assign\(\s*state,\s*before\s*\)")
        self.assertRegex(step, r"const\s+before\s*=\s*\{\s*phase:\s*state\.phase,\s*date:\s*state\.date\s*\}")
        # Every phase change goes through step: advance() is called only inside a step's change.
        outside = script
        for name in ("saveFrozen", "complete", "reveal"):
            body = self.function_body(script, name)
            self.assertRegex(body, r"\bstep\(")
            outside = outside.replace(body, "")
        start = outside.index("const actions")
        actions = outside[start:outside.index("for (const button of buttons)", start)]
        self.assertRegex(actions, r"step\(\s*advance\s*\)")
        outside = outside.replace(actions, "")
        self.assertEqual(re.findall(r"(?<!function )\badvance\(\)", outside), [])

    def test_a_stale_tab_reloads_before_any_edit_or_action(self) -> None:
        _, script = self.page()
        remember = self.function_body(script, "remember")
        self.assertRegex(remember, r"revision:\s*state\.revision\s*\+\s*1")
        stale = self.function_body(script, "stale")
        self.assertRegex(stale, r"saved\.revision\s*!==\s*state\.revision")
        restore = self.function_body(script, "restore")
        self.assertLess(restore.index("state.revision = saved.revision"), restore.index("Object.hasOwn(phases"))
        guarded = r"if\s*\(\s*stale\(\)\s*\)\s*\{\s*window\.location\.reload\(\);"
        click = script[script.index('button.addEventListener("click"'):]
        self.assertRegex(click[:click.index("});")], guarded)
        change = script[script.index('main.addEventListener("change"'):]
        self.assertRegex(change[:change.index("const input")], guarded)
        self.assertRegex(script, r'addEventListener\(\s*"storage"[^}]*event\.key\s*===\s*storageKey\s*\)\s*\{\s*'
                                 r"window\.location\.reload\(\)")

    def test_noscript_contains_only_the_scripts_needed_notice(self) -> None:
        source, _ = self.page()
        [notice] = re.findall(r"<noscript\b[^>]*>(.*?)</noscript>", source, re.S)
        self.assertEqual(" ".join(notice.split()), "<p>This packet needs scripts enabled to grade and download the completed file.</p>")

    def test_packet_without_blind_items_has_no_blind_rows_or_reference_data(self) -> None:
        self.assert_success(self.fixture.build(random=1, enriched=1))
        source = (self.fixture.output / "packet.html").read_text(encoding="utf-8")
        rows = re.findall(r'<section\b[^>]*\bdata-arm\s*=\s*"([^"]+)"', source)
        self.assertEqual(rows, [panel_record.ARMS[0]] * len(self.fixture.manifest()["items"]))
        self.assertNotRegex(source, r"<(?:div|p)\b[^>]*\bdata-blind-(?:reference|instructions)\b")
        [block] = re.findall(r'<script\b[^>]*\bid\s*=\s*"blind-references"[^>]*>(.*?)</script>', source, re.S)
        self.assertEqual(json.loads(block), {})

    def test_page_lists_grades_in_the_selected_prompt_order(self) -> None:
        fixture = self.fixture
        for prompt, order in (("synthesis@1", [3, 2, 1, 0]), ("synthesis@2", [0, 1, 2, 3])):
            with self.subTest(prompt=prompt):
                prompt_id = judge.PROMPT_REGISTRY[prompt].id
                fixture.header = replace(fixture.header, judge_prompt=prompt_id)
                fixture.record_answers(tuple(replace(answer, judge={**answer.judge, "prompt": prompt_id})
                                             for answer in fixture.answers))
                output = fixture.directory / prompt
                self.assert_success(fixture.build(out=output))
                source = (output / "packet.html").read_text(encoding="utf-8")
                fieldsets = re.findall(r'<fieldset data-input="grades" disabled>(.*?)</fieldset>', source, re.S)
                self.assertEqual(len(fieldsets), len(fixture.manifest(output)["items"]))
                for fieldset in fieldsets:
                    self.assertEqual([int(value) for value in re.findall(r'<input type="radio"[^>]+value="(\d)"', fieldset)], order)
                if prompt == "synthesis@2":
                    self.assertIn("with the lowest score cap governing", source)


class BuilderRefusals(KitTestCase):
    def test_set_and_score_holds_see_the_changed_case_in_an_unpinned_rehearsal(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        low = next(answer for answer in fixture.answers if answer.judge.get("score") == 0)
        extra = replace(low, case_id="research-qa-777", message_id="fictitious-extra-turn")
        failing = fixture.answers[-1]
        changed_score = replace(low, judge={**low.judge, "score": 1})
        for label, answers, detail, item in (
            ("removed", tuple(answer for answer in fixture.answers if answer != low), "1 missing", low),
            ("added", (*fixture.answers, extra), "1 extra", extra),
            ("changed", tuple(changed_score if answer == low else answer for answer in fixture.answers), "1 gradings differ", low),
            ("failed removed", fixture.answers[:-1], "1 missing", failing),
        ):
            with self.subTest(label=label):
                fixture.rewrite_kept(fixture.header, answers)
                result = fixture.build("--rehearsal")
                self.assert_refusal(result, "record: refused", "Use the original kept answers file")
                self.assertIn(detail, result.stdout)
                self.assertIn(item.case_id, result.stdout)
                self.assertFalse(fixture.output.exists())

    def test_pin_mismatch_refuses_both_kinds_and_correct_pin_passes_rehearsal(self) -> None:
        fixture = self.fixture
        stored = fixture.host.run_row["kept_sha256"]
        fixture.host.run_row["kept_sha256"] = sha256(b"fictitious different kept answers").hexdigest()
        for flags in ((), ("--rehearsal",)):
            with self.subTest(flags=flags):
                result = fixture.build(*flags)
                self.assert_refusal(result, "kept file does not match the recorded pin", "Use the original kept answers file")
                self.assertIn("record: refused", result.stdout)
                self.assertFalse(fixture.output.exists())
        fixture.host.run_row["kept_sha256"] = stored
        result = fixture.build("--rehearsal")
        self.assert_success(result)
        self.assertIn("kept pin matches", result.stdout)
        kept_pin = kept_answers.pin(fixture.kept.read_bytes())
        self.assertEqual(fixture.manifest()["kept_pin"], {"lines": kept_pin.lines, "sha256": kept_pin.sha256})

    def test_unpinned_run_requires_rehearsal(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        refusal = fixture.build()
        self.assert_refusal(refusal, "record: refused", "Use a pinned run or pass --rehearsal")
        self.assertFalse(fixture.output.exists())
        result = fixture.build("--rehearsal")
        self.assert_success(result)
        self.assertIn("unpinned rehearsal", result.stdout)
        self.assertIsNone(fixture.manifest()["kept_pin"])
        self.assertIn("<h1>Research Answer Grading — Rehearsal</h1>",
                      (fixture.output / "packet.html").read_text(encoding="utf-8"))

    def test_build_refusals_stop_at_the_first_bad_input_and_leave_outputs_alone(self) -> None:
        fixture = self.fixture
        inside = fixture.checkout / "kept.jsonl"
        inside.write_bytes(fixture.kept.read_bytes())
        nonempty = fixture.directory / "nonempty"
        nonempty.mkdir()
        existing = nonempty / "keep.txt"
        existing.write_text("fictitious pre-existing file", encoding="utf-8")
        for attempt, problem, fix in (
            (lambda: fixture.build(kept=inside), "kept file is inside the checkout", "Move the kept file outside the checkout"),
            (lambda: fixture.build(kept=fixture.directory / "missing"), "kept: refused", "Use the original kept answers file"),
            (lambda: fixture.build(out=nonempty), "output directory is not empty", "Choose an empty output directory"),
            (lambda: fixture.build(out=fixture.checkout / "out"), "output is inside the checkout", "Choose an empty output directory"),
            (lambda: fixture.build(reader=f"{SENTINEL}_reader"), "reader is not an attorney", "Use a CHU or TRAD attorney role id"),
            (lambda: fixture.build(enriched=-1), "draw counts cannot be negative", "Set --random and --enriched to non-negative counts"),
            (lambda: fixture.build(run=str(UUID(int=7))), "kept header does not name", "Use the id of the recorded synthesis run"),
        ):
            with self.subTest(problem=problem):
                result = attempt()
                self.assert_refusal(result, problem, fix)
                self.assertFalse(fixture.output.exists())
        self.assertEqual(fixture.host.events, [])
        self.assertCountEqual(fixture.checkout.iterdir(), [inside, fixture.checkout / evalset.SET_ROOT.parts[0]])
        self.assertEqual(list(nonempty.iterdir()), [existing])
        self.assertEqual(existing.read_text(encoding="utf-8"), "fictitious pre-existing file")

        fixture.host.uid = 1
        self.assert_refusal(fixture.build(), "root privileges are required", "Run sudo python3 -B -m tools.panel.packets")
        self.assertEqual(fixture.host.events, [])
        fixture.host.uid = 0
        self.assert_refusal(fixture.build(random=0), "draw: refused", "Ask for at least one random item")
        self.assertFalse(fixture.output.exists())
        fixture.host.run_row["slice"] = "fictitious-other-slice"
        self.assert_refusal(fixture.build(), "record: refused", "Use the id of the recorded synthesis run")
        self.assertFalse(fixture.output.exists())

    def test_a_failed_file_write_publishes_neither_file(self) -> None:
        fixture = self.fixture
        real_write = packets.kits.write_atomic

        def fail_manifest(path: Path, payload: bytes, **kwargs: Any) -> None:
            if path.name == fixture.manifest_path.name:
                raise OSError(f"{SENTINEL}_write_diagnostic")
            real_write(path, payload, **kwargs)

        before = set(fixture.directory.iterdir())
        with patch.object(packets.kits, "write_atomic", side_effect=fail_manifest):
            result = fixture.build()
        self.assert_refusal(result, "write: refused", "Choose a writable, empty output directory")
        self.assertEqual(set(fixture.directory.iterdir()), before)

    def test_valid_premise_file_refuses_before_the_record_without_text(self) -> None:
        fixture = self.fixture
        prompt = PREMISE_CORRECTION_PROMPT
        properties = prompt.schema["properties"]
        assert isinstance(properties, dict)
        header = replace(fixture.header, slice="research-qa-trap", judge_prompt=prompt.id)
        answer = replace(fixture.answers[0], case_id=f"{header.slice}-901", judge={
            "prompt": prompt.id, "premise": properties["premise"]["enum"][0], "reason": _text("reason", 901, 1),
        })
        pin = fixture.rewrite_kept(header, (answer,))
        self.assertEqual(kept_answers.read(fixture.kept), kept_answers.KeptReadResult(header, (answer,), pin))
        self.assert_refusal(
            fixture.build(), "kept header does not name the selected synthesis run", "Use the id of the recorded synthesis run",
        )
        self.assertEqual(fixture.host.events, [])
        self.assertFalse(fixture.output.exists())

    def test_malformed_kept_file_and_unknown_prompt_refuse_before_the_record(self) -> None:
        fixture = self.fixture
        malformed = fixture.directory / "malformed.jsonl"
        malformed.write_text(f"{SENTINEL}_malformed\n", encoding="utf-8")
        self.assert_refusal(fixture.build(kept=malformed), "kept: refused", "Use the original kept answers file")
        unknown = replace(fixture.header, judge_prompt="fictitious-prompt@1")
        fixture.rewrite_kept(unknown, tuple(
            replace(answer, judge={**answer.judge, "prompt": unknown.judge_prompt}) for answer in fixture.answers
        ))
        self.assert_refusal(fixture.build(), "judge prompt has no packet grading scale", "Use a kept run with a supported")
        self.assertEqual(fixture.host.events, [])
        self.assertFalse(fixture.output.exists())

    def test_gold_refuses_a_set_with_findings_before_caption_read(self) -> None:
        fixture = self.fixture
        path = fixture.checkout / evalset.SET_ROOT / "research-qa/cases.jsonl"
        path.write_text(f"{SENTINEL}_malformed\n", encoding="utf-8")
        result = fixture.build()
        self.assert_refusal(result, "gold: refused — the evaluation set has findings", "Run from the checkout")
        self.assertEqual(fixture.host.events, ["run"])
        self.assertFalse(fixture.output.exists())

    def test_changed_set_with_every_case_is_refused_for_a_sitting_and_reported_in_rehearsal(self) -> None:
        fixture = self.fixture
        original = self.build()
        case_id = original["items"][0]["case_id"]
        changed = {**fixture.cases, case_id: {**fixture.cases[case_id], "notes": "A revised fictitious note."}}
        loaded = fixture.write_set(changed)
        self.assertNotEqual(loaded.digest, original["set_digest"])
        self.assertTrue({item["case_id"] for item in original["items"]} <= loaded.cases_by_id.keys())
        out = fixture.directory / "changed-set"
        before = len(fixture.host.events)
        result = fixture.build(out=out)
        self.assert_refusal(result, "gold: refused — the evaluation set differs", "Run from the checkout")
        self.assertEqual(fixture.host.events[before:], ["run"])
        self.assertFalse(out.exists())
        result = fixture.build("--rehearsal", out=out)
        self.assert_success(result)
        revised = fixture.manifest(out)
        self.assertEqual(revised["set_digest"], loaded.digest)
        self.assertEqual(revised["items"], original["items"])
        self.assertIn(f"set digest {loaded.digest}, set differs from the recorded run's set", result.stdout)

    def test_gold_refuses_missing_cases_and_multiple_spans_before_caption_read(self) -> None:
        fixture = self.fixture
        case_id = _case_id(1)
        case = fixture.cases[case_id]
        [span] = case["gold"]
        second = {**span, "start": span["end"], "end": span["end"] + len(span["quote"])}
        fixture.record_answers((_answer(1, 1, 0),))
        for cases, problem, fix in (
            ({key: item for key, item in fixture.cases.items() if key != case_id},
             f"the evaluation set does not hold cases {case_id}", "Run from the checkout"),
            ({**fixture.cases, case_id: {**case, "gold": [span, second]}},
             f"case {case_id} has more than one gold span", "Choose a seed or run"),
        ):
            with self.subTest(problem=problem):
                loaded = fixture.write_set(cases)
                fixture.host.run_row["set_digest"] = loaded.digest
                before = len(fixture.host.events)
                result = fixture.build()
                self.assert_refusal(result, f"gold: refused — {problem}", fix)
                self.assertEqual(fixture.host.events[before:], ["run"])
                self.assertFalse(fixture.output.exists())

    def test_gold_refuses_a_caption_the_record_lacks(self) -> None:
        fixture = self.fixture
        fixture.record_answers((_answer(1, 1, 0),))
        opinion = fixture.host.opinions.pop(1)
        result = fixture.build()
        identifier = source_id(opinion["source"], opinion["opinion_id"])
        self.assert_refusal(result, f"gold: refused — the record does not hold facts for source {identifier}", "Run ")
        self.assertIn("logs postgres", result.stdout)
        self.assertEqual(fixture.host.events, ["run", "captions"])
        self.assertFalse(fixture.output.exists())


class SecondBuilderRefusals(KitTestCase):
    def test_claims_and_first_refuse_before_any_stage(self) -> None:
        fixture = self.fixture
        before = set(fixture.directory.iterdir())
        result = fixture.build_second("--claims")
        self.assert_refusal(
            result, "--first cannot be used with --claims",
            "Use sudo python3 -B -m tools.panel.packets <kept file> --claims --run <run id>",
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(fixture.host.events, [])
        self.assertEqual(set(fixture.directory.iterdir()), before)

    def test_first_refuses_equal_reader_wrong_rehearsal_and_conflicting_arguments(self) -> None:
        fixture = self.fixture
        first = self.build()
        rehearsal = fixture.directory / "rehearsal"
        self.assert_success(fixture.build("--rehearsal", out=rehearsal))
        out = fixture.second_output
        before = fixture.host.events.copy()
        for attempt, problem, fix in (
            (lambda: fixture.build_second(reader=first["reader"]),
             "first: refused — the second reader is the first packet's reader", "Use a different attorney's role id"),
            (lambda: fixture.build_second("--rehearsal"),
             "first: refused — --rehearsal does not match", "Remove --rehearsal"),
            (lambda: fixture.build_second(first=rehearsal / "manifest.json"),
             "first: refused — --rehearsal does not match", "Pass --rehearsal"),
            (lambda: fixture.build_second("--run", first["run_id"]),
             "--run and --enriched cannot be used with --first", "Use sudo python3 -B -m tools.panel.packets <kept file> --first"),
            (lambda: fixture.build_second("--enriched", "0"),
             "--run and --enriched cannot be used with --first", "Use sudo python3 -B -m tools.panel.packets <kept file> --first"),
        ):
            with self.subTest(problem=problem, fix=fix):
                self.assert_refusal(attempt(), problem, fix)
                self.assertFalse(out.exists())
                self.assertEqual(fixture.host.events, before)

    def test_first_manifest_refusals_stop_before_the_kept_file_and_record(self) -> None:
        fixture = self.fixture
        first = self.build()
        self.build_second()
        inside = fixture.checkout / "manifest.json"
        inside.write_bytes(fixture.manifest_path.read_bytes())
        before = fixture.host.events.copy()
        out = fixture.directory / "refused"
        for path, problem, fix in (
            (fixture.second_output / "manifest.json", "the manifest is for a second-reader packet",
             "Use the first reader's original packet manifest"),
            (inside, "first manifest is inside the checkout", "Move the first packet's manifest outside the checkout"),
        ):
            with self.subTest(problem=problem):
                self.assert_refusal(fixture.build_second(first=path, out=out), f"first: refused — {problem}", fix)
                self.assertFalse(out.exists())
        bad = fixture.directory / "invalid-manifest.json"
        for text, problem, fix in (
            (json.dumps({"packet_format": 2}), "unsupported packet format", "Build the packet again with this release"),
            ("fictitious malformed json", "manifest is not JSON", "Use the original manifest"),
            (json.dumps({"packet_format": first["packet_format"]}), "manifest has an invalid packet shape",
             "Use the original manifest"),
            (json.dumps({**first, "seed": first["seed"] + 1}), "packet digest does not match", "Use the original manifest"),
        ):
            with self.subTest(problem=problem):
                bad.write_text(text, encoding="utf-8")
                result = fixture.build_second(first=bad, out=out)
                self.assert_refusal(result, f"first: refused — {problem}", fix)
                self.assertNotIn("kept:", result.streams)
                self.assertFalse(out.exists())
        self.assertEqual(fixture.host.events, before)

    def test_kept_file_from_another_run_refuses_before_record(self) -> None:
        fixture = self.fixture
        self.build()
        other = fixture.directory / "another-run.jsonl"
        kept_answers.write(other, replace(fixture.header, run_id=str(UUID(int=33))), fixture.answers)
        before = fixture.host.events.copy()
        self.assert_refusal(fixture.build_second(kept=other), "kept: refused — kept header does not name",
                            "Use the kept answers file the first packet was built from")
        self.assertFalse(fixture.second_output.exists())
        self.assertEqual(fixture.host.events, before)

    def test_file_pin_refuses_changed_bytes_inside_and_outside_the_draw(self) -> None:
        for rehearsal in (False, True):
            fixture = PanelFixture(self) if rehearsal else self.fixture
            flags = ("--rehearsal",) if rehearsal else ()
            if rehearsal:
                fixture.unpin()
            self.assert_success(fixture.build(*flags, random=4))
            first = fixture.manifest()
            self.assertEqual(first["kept_pin"], None if rehearsal else first["kept_file_pin"])
            self.assert_success(fixture.build_second(*flags))
            drawn = {(item["case_id"], item["repeat"]) for item in fixture.manifest(fixture.second_output)["items"]}
            out = fixture.directory / "refused"
            before = fixture.host.events.copy()
            for inside in (True, False):
                with self.subTest(rehearsal=rehearsal, inside_draw=inside):
                    original = next(answer for answer in fixture.answers if "score" in answer.judge
                                    and ((answer.case_id, answer.repeat) in drawn) == inside)
                    updated = replace(original, answer=original.answer + " Revised")
                    changed = fixture.directory / f"changed-{inside}.jsonl"
                    pin = kept_answers.write(changed, fixture.header,
                                             (updated if answer == original else answer for answer in fixture.answers))
                    self.assertNotEqual(asdict(pin), first["kept_file_pin"])
                    result = fixture.build_second(*flags, kept=changed, out=out)
                    self.assert_refusal(result, "kept: refused — kept file differs from the first packet's kept file pin",
                                        "Use the kept answers file the first packet was built from")
                    self.assertEqual(fixture.host.events, before)
                    self.assertFalse(out.exists())

    def test_second_draw_count_must_fit_the_first_random_part(self) -> None:
        first = self.build(random=4)
        available = first["drawn"][panel_record.RANDOM]
        for count in (0, available + 1):
            with self.subTest(count=count):
                self.assert_refusal(self.fixture.build_second(random=count), "draw: refused — requested count is outside",
                                    f"Ask for at least one item and at most the first packet's {available} random items")
                self.assertFalse(self.fixture.second_output.exists())

    def test_second_build_holds_the_set_and_the_drawn_gold_content(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        first = self.build("--rehearsal", random=4)
        count = first["drawn"][panel_record.RANDOM]
        item = next(item for item in first["items"] if item["part"] == panel_record.RANDOM and item["basis"] == "gold")
        case_id = item["case_id"]
        [span] = fixture.cases[case_id]["gold"]
        opinion = next(row for row in fixture.host.opinions.values()
                       if source_id(row["source"], row["opinion_id"]) == span["source_id"])
        kept = fixture.kept.read_bytes()
        write_problem = f"write: refused — 1 items differ from the first packet's content (first packet ordinals: {item['ordinal']})"
        write_fix = "Use the kept answers file and checkout the first packet was built from"
        with patch.dict(opinion, case_name=opinion["case_name"] + " Revised"):
            self.assert_refusal(fixture.build_second("--rehearsal", random=count), write_problem, write_fix)
        self.assertFalse(fixture.second_output.exists())

        quote = span["quote"].swapcase()
        self.assertNotEqual(quote, span["quote"])
        revised_case = {**fixture.cases[case_id], "gold": [{**span, "quote": quote}]}
        loaded = fixture.write_set({**fixture.cases, case_id: revised_case})
        self.assertNotEqual(loaded.digest, first["set_digest"])
        self.assert_refusal(fixture.build_second("--rehearsal", random=count),
                            "gold: refused — the evaluation set differs from the first packet's set",
                            "Run from the checkout the first packet was built from")
        self.assertFalse(fixture.second_output.exists())

        # Bind the rewritten set so the original item's content hash is the remaining hold.
        rebound = {**first, "set_digest": loaded.digest}
        rebound["digest"] = panel.packet_digest(rebound)
        path = fixture.directory / "rebound-first.json"
        path.write_text(json.dumps(rebound), encoding="utf-8")
        self.assert_refusal(fixture.build_second("--rehearsal", first=path, random=count), write_problem, write_fix)
        self.assertEqual(fixture.kept.read_bytes(), kept)
        self.assertFalse(fixture.second_output.exists())


class Digest(KitTestCase):
    def test_digest_moves_for_each_bound_field_in_the_loaded_manifest(self) -> None:
        manifest = self.build()
        original = manifest["digest"]
        self.assertEqual(panel.packet_digest(manifest), original)
        different_hash = sha256(b"fictitious replacement content").hexdigest()
        changes = {
            "packet_format": manifest["packet_format"] + 1,
            "kind": panel_record.REHEARSAL,
            "run_id": str(UUID(int=2)),
            "run_started_at": (START + timedelta(seconds=1)).isoformat(),
            "product_version": "0.0.0-fictitious-other-version",
            "stack": "production",
            "judge_prompt": next(key for key in judge.PROMPT_REGISTRY if key.startswith("synthesis@") and key != PROMPT),
            "reader": "TRAD-attorney-2",
            "seed": manifest["seed"] + 1,
            "set_digest": sha256(b"fictitious replacement eval set").hexdigest(),
            "first_digest": sha256(b"fictitious first reader's packet").hexdigest(),
        }
        pin_fields = ("kept_pin", "kept_file_pin")
        self.assertEqual(set(changes), set(panel.MANIFEST_KEYS) - {*pin_fields, "items", "asked", "drawn", "digest"})
        for key, value in changes.items():
            with self.subTest(key=key):
                self.assertNotEqual(panel.packet_digest({**manifest, key: value}), original)
        for key in pin_fields:
            pin = manifest[key]
            for changed_pin in ({**pin, "lines": pin["lines"] + 1}, {**pin, "sha256": different_hash}, None):
                with self.subTest(key=key, pin=changed_pin):
                    self.assertNotEqual(panel.packet_digest({**manifest, key: changed_pin}), original)
        first, *rest = manifest["items"]
        fields_to_change = {
            "ordinal": len(manifest["items"]) + 1,
            "case_id": "research-qa-777",
            "repeat": first["repeat"] + 1,
            "part": panel_record.RANDOM if first["part"] == panel_record.FAILURE_ENRICHED else panel_record.FAILURE_ENRICHED,
            "judge_grade": (first["judge_grade"] + 1) % 4,
            "arm": next(arm for arm in panel_record.ARMS if arm != first["arm"]),
            "basis": next(basis for basis in panel_record.BASES if basis != first["basis"]),
            "content_hash": different_hash,
        }
        self.assertEqual(set(fields_to_change), set(panel.ITEM_KEYS))
        for key, value in fields_to_change.items():
            with self.subTest(item_key=key):
                self.assertNotEqual(panel.packet_digest({**manifest, "items": [{**first, key: value}, *rest]}), original)

    def test_each_reader_text_changes_its_content_hash_without_a_recorded_kept_pin(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        manifest = self.build("--rehearsal")
        first = manifest["items"][0]
        answer = next(answer for answer in fixture.answers if (answer.case_id, answer.repeat) == (first["case_id"], first["repeat"]))
        passage = answer.passages[0]
        variants = {
            "question": replace(answer, question=answer.question + " revised"),
            "reference": replace(answer, reference=answer.reference + " revised"),
            "answer": replace(answer, answer=answer.answer + " revised"),
            "caption": replace(answer, passages=(replace(passage, caption=passage.caption + " revised"),)),
            "passage": replace(answer, passages=(replace(passage, text=passage.text + " revised"),)),
            "reason": replace(answer, judge={**answer.judge, "reason": f"{SENTINEL}_revised_reason"}),
            "failure_modes": replace(answer, judge={**answer.judge, "failure_modes": [judge.FAILURE_MODES[-1]]}),
        }
        for key, changed in variants.items():
            with self.subTest(key=key):
                fixture.rewrite_kept(fixture.header, (changed if item == answer else item for item in fixture.answers))
                out = fixture.directory / f"revised-{key}"
                self.assert_success(fixture.build("--rehearsal", out=out))
                revised = fixture.manifest(out)
                self.assertNotEqual(revised["items"][0]["content_hash"], first["content_hash"])
                expected = deepcopy(manifest)
                expected["digest"] = revised["digest"]
                expected["kept_file_pin"] = asdict(kept_answers.pin(fixture.kept.read_bytes()))
                expected["items"][0]["content_hash"] = revised["items"][0]["content_hash"]
                self.assertEqual(revised, expected)
                self.assertNotEqual(revised["digest"], manifest["digest"])

    def test_gold_caption_and_text_each_move_the_item_hash_and_packet_digest(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        gold, _ = panel_record.BASES
        first = next(item for item in manifest["items"] if item["basis"] == gold)
        ordinal = first["ordinal"]
        case_id = first["case_id"]
        [span] = fixture.cases[case_id]["gold"]
        opinion = next(row for row in fixture.host.opinions.values() if
                       source_id(row["source"], row["opinion_id"]) == span["source_id"])

        caption_out = fixture.directory / "revised-gold-caption"
        with patch.dict(opinion, case_name=opinion["case_name"] + " Revised"):
            self.assert_success(fixture.build(out=caption_out))
        caption = fixture.manifest(caption_out)
        self.assertEqual(caption["set_digest"], manifest["set_digest"])

        quote_out = fixture.directory / "revised-gold-quote"
        # Preserve the caption and span coordinates and vary the committed quote alone.
        quote = span["quote"].swapcase()
        self.assertNotEqual(quote, span["quote"])
        revised_case = {**fixture.cases[case_id], "gold": [{**span, "quote": quote}]}
        loaded = fixture.write_set({**fixture.cases, case_id: revised_case})
        fixture.host.run_row["set_digest"] = loaded.digest
        self.assert_success(fixture.build(out=quote_out))
        text_manifest = fixture.manifest(quote_out)
        self.assertEqual(text_manifest["set_digest"], loaded.digest)
        self.assertNotEqual(text_manifest["set_digest"], manifest["set_digest"])

        for changed in (caption, text_manifest):
            with self.subTest(set_digest=changed["set_digest"]):
                expected = deepcopy(manifest)
                self.assertNotEqual(changed["items"][ordinal - 1]["content_hash"], first["content_hash"])
                expected["items"][ordinal - 1]["content_hash"] = changed["items"][ordinal - 1]["content_hash"]
                self.assertNotEqual(panel.packet_digest(expected), manifest["digest"])
                expected.update(digest=changed["digest"], set_digest=changed["set_digest"])
                self.assertEqual(changed, expected)
                self.assertNotEqual(changed["digest"], manifest["digest"])

    def test_intake_recomputes_the_digest_and_refuses_item_or_set_tampering(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.grades_file(manifest)
        original = fixture.manifest_path.read_bytes()
        tampered = fixture.directory / "tampered.json"
        original_events = fixture.host.events.copy()
        for change in ("ordinal", "part", "arm", "basis", "set_digest"):
            with self.subTest(change=change):
                mutated = deepcopy(manifest)
                first, second = mutated["items"][:2]
                if change == "ordinal":
                    first["ordinal"], second["ordinal"] = second["ordinal"], first["ordinal"]
                elif change == "part":
                    first["part"] = panel_record.RANDOM if first["part"] == panel_record.FAILURE_ENRICHED else panel_record.FAILURE_ENRICHED
                elif change == "arm":
                    first["arm"] = next(arm for arm in panel_record.ARMS if arm != first["arm"])
                elif change == "basis":
                    first["basis"] = next(basis for basis in panel_record.BASES if basis != first["basis"])
                else:
                    mutated["set_digest"] = sha256(b"fictitious different set").hexdigest()
                tampered.write_text(json.dumps(mutated), encoding="utf-8")
                result = fixture.take(grades, manifest=tampered)
                self.assert_refusal(result, "manifest: refused — packet digest does not match", "Use the original manifest")
                self.assertEqual(fixture.host.events, original_events)
        self.assertEqual(fixture.host.rows, [])
        self.assertEqual(fixture.manifest_path.read_bytes(), original)


class IntakeRefusals(KitTestCase):
    def test_intake_selects_claims_only_when_the_claims_format_field_stands_alone(self) -> None:
        fixture = self.fixture
        answers = self.build()
        unused = fixture.directory / "unread-marks.txt"
        missing = fixture.directory / "missing-manifest.json"
        before = fixture.host.events.copy()
        result = fixture.take(unused, manifest=missing)
        self.assert_refusal(result, "manifest cannot be read as UTF-8", "Use the original manifest from the packet build")
        format_field = panel.CLAIMS_FORMAT_FIELD
        too_new = panel.CLAIMS_FORMAT + 1
        for text, problem, fix in (
            (SENTINEL, "manifest is not JSON", "Use the original manifest from the packet build"),
            (json.dumps({"fictitious_field": SENTINEL}), "unsupported packet format", "Build the packet again"),
            (json.dumps(answers | {format_field: too_new}), "invalid packet shape", "Use the original manifest from the packet build"),
            (json.dumps({format_field: too_new}), "unsupported claims packet format", "Build the claims packet again"),
        ):
            with self.subTest(problem=problem):
                path = fixture.directory / "dispatch-manifest.json"
                path.write_text(text, encoding="utf-8")
                result = fixture.take(unused, manifest=path)
                self.assert_refusal(result, problem, fix)
                self.assertTrue(result.stdout.startswith("manifest: refused"), result.streams)
        self.assertEqual(fixture.host.events, before)

    def test_manifest_format_precedes_shape_and_rehearsal_must_match_both_ways(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.grades_file(manifest)
        bad = fixture.directory / "bad-manifest.json"
        before = fixture.host.events.copy()
        for text, problem, fix in (
            ("fictitious malformed json", "manifest is not JSON", "Use the original manifest"),
            (json.dumps({"packet_format": 2}),
             "unsupported packet format", "Build the packet again with this release"),
            (json.dumps({"packet_format": manifest["packet_format"] + 1}),
             "unsupported packet format", "Build the packet again with this release"),
            (json.dumps({"packet_format": manifest["packet_format"]}),
             "manifest has an invalid packet shape", "Use the original manifest"),
        ):
            with self.subTest(problem=problem):
                bad.write_text(text, encoding="utf-8")
                self.assert_refusal(fixture.take(grades, manifest=bad), f"manifest: refused — {problem}", fix)
        self.assert_refusal(fixture.take(grades, manifest=bad.with_name("missing.json")),
                            "manifest cannot be read", "Use the original manifest")
        self.assert_refusal(fixture.take(grades, "--rehearsal"), "manifest: refused", "Remove --rehearsal")
        self.assertEqual(fixture.host.events, before)
        rehearsal = fixture.directory / "rehearsal"
        self.assert_success(fixture.build("--rehearsal", out=rehearsal))
        before = fixture.host.events.copy()
        self.assert_refusal(fixture.take(grades, manifest=rehearsal / "manifest.json"), "manifest: refused", "Pass --rehearsal")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_manifest_requires_a_file_pin_with_a_positive_count_and_full_digest(self) -> None:
        fixture = self.fixture
        first = self.build()
        grades = fixture.grades_file(first)
        bad = fixture.directory / "invalid-file-pin.json"
        pin = first["kept_file_pin"]
        before = fixture.host.events.copy()
        for invalid in (
            None, {"sha256": pin["sha256"]}, {"lines": pin["lines"]}, {**pin, "lines": 0}, {**pin, "lines": -1},
            {**pin, "lines": True}, {**pin, "lines": str(pin["lines"])}, {**pin, "sha256": pin["sha256"][:-1]},
            {**pin, "sha256": pin["sha256"].upper()}, {**pin, "sha256": SENTINEL},
        ):
            with self.subTest(kept_file_pin=invalid):
                changed = {**first, "kept_file_pin": invalid}
                changed["digest"] = panel.packet_digest(changed)
                bad.write_text(json.dumps(changed), encoding="utf-8")
                self.assert_refusal(fixture.take(grades, manifest=bad), "manifest: refused — manifest has an invalid packet shape",
                                    "Use the original manifest")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_manifest_holds_first_digest_to_kind_and_second_items_to_the_random_part(self) -> None:
        fixture = self.fixture
        first = self.build()
        second = self.build_second()
        grades = fixture.grades_file(second)
        path = fixture.directory / "invalid-second-manifest.json"
        before = fixture.host.events.copy()
        enriched = panel_record.FAILURE_ENRICHED
        variants = {
            "sitting with first digest": {**first, "first_digest": first["digest"]},
            "rehearsal with first digest": {**first, "kind": panel_record.REHEARSAL, "first_digest": first["digest"]},
            "second reader without first digest": {**second, "first_digest": None},
            "short first digest": {**second, "first_digest": first["digest"][:-1]},
            "nonhex first digest": {**second, "first_digest": SENTINEL},
            "uppercase first digest": {**second, "first_digest": first["digest"].upper()},
            "unknown kind": {**second, "kind": SENTINEL},
            "enriched item": {**second, "items": [{**second["items"][0], "part": enriched}, *second["items"][1:]]},
            "enriched asked count": {**second, "asked": {**second["asked"], enriched: 1}},
            "enriched drawn count": {**second, "drawn": {**second["drawn"], enriched: 1}},
        }
        for changed in variants.values():
            changed["digest"] = panel.packet_digest(changed)
        variants["self reference"] = {**second, "first_digest": second["digest"]}
        for key in ("first_digest", "kept_file_pin"):
            variants[f"missing {key}"] = {name: value for name, value in second.items() if name != key}
        for label, changed in variants.items():
            with self.subTest(shape=label):
                path.write_text(json.dumps(changed), encoding="utf-8")
                self.assert_refusal(fixture.take(grades, manifest=path), "manifest: refused — manifest has an invalid packet shape",
                                    "Use the original manifest")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_manifest_refuses_unknown_arm_or_basis_and_a_malformed_set_digest(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.grades_file(manifest)
        path = fixture.directory / "invalid-format-two.json"
        before = fixture.host.events.copy()
        for key in ("arm", "basis", "set_digest"):
            with self.subTest(key=key):
                bad = deepcopy(manifest)
                fields = bad if key == "set_digest" else bad["items"][0]
                fields[key] = f"{SENTINEL}_unknown"
                bad["digest"] = panel.packet_digest(bad)
                path.write_text(json.dumps(bad), encoding="utf-8")
                self.assert_refusal(fixture.take(grades, manifest=path), "invalid packet shape", "Use the original manifest")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_all_grade_findings_are_reported_before_any_record_access(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.directory / "invalid-grades.txt"
        outside = len(manifest["items"]) + 1
        judge_grade = manifest["items"][0]["judge_grade"]
        cross = 3 - judge_grade
        check = panel_record.REFERENCE_CHECKS[0]
        code = panel_record.REASON_CODES[0]
        grades.write_text(
            f"panel: {SENTINEL}_reader {SENTINEL}_prefix 2026-02-30\n"
            f"1 4 {SENTINEL}_check {SENTINEL}_code\n"
            f"1 {judge_grade}\n{outside} 3 {check} -\n{SENTINEL}_ordinal 0 {check} -\n"
            f"1 {cross} {check} -\n1 {judge_grade} {check} {code}\n",
            encoding="utf-8",
        )
        before = fixture.host.events.copy()
        result = fixture.take(grades)
        self.assert_refusal(result, "grades: refused", "Use this packet's completed grades file")
        findings = (
            "header reader differs", "header digest prefix differs", "header date is not a valid YYYY-MM-DD date",
            "ordinal 1 has an invalid grade", "ordinal 1 has an unknown reference check", "ordinal 1 has an unknown reason code",
            "ordinal 1 appears more than once", "ordinal 1 must have four fields", "ordinal 1 is missing a reference check",
            f"ordinal {outside} is outside this packet", "line 5 has an invalid ordinal",
            "ordinal 1 appears more than once", "ordinal 1 is missing a reason code on a disagreeing item",
            "ordinal 1 appears more than once", "ordinal 1 has a reason code on an agreeing item",
            *(f"ordinal {item['ordinal']} is missing" for item in manifest["items"][1:]),
        )
        self.assertEqual(sum(line.startswith("grades: refused") for line in result.stdout.splitlines()), 1)
        self.assertIn(f"{len(findings)} findings", result.stdout)
        for finding in dict.fromkeys(findings):
            with self.subTest(finding=finding):
                self.assertEqual(result.stdout.count(finding), findings.count(finding))
        self.assert_refusal(fixture.take(grades.with_name("missing.txt")),
                            "grades file cannot be read", "Use this packet's completed grades file")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_short_grades_file_refuses_the_whole_sitting(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.grades_file(manifest)
        lines = grades.read_text(encoding="utf-8").splitlines()
        grades.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
        before = fixture.host.events.copy()
        result = fixture.take(grades)
        self.assert_refusal(result, "grades: refused", "Use this packet's completed grades file")
        self.assertIn(f"ordinal {manifest['items'][-1]['ordinal']} is missing", result.stdout)
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])

    def test_frozen_file_is_accepted_only_when_no_reason_code_is_owed(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        first, *_ = manifest["items"]
        grades = {item["ordinal"]: item["judge_grade"] for item in manifest["items"]}
        disagreement = {**grades, first["ordinal"]: 3 - first["judge_grade"]}
        before = fixture.host.events.copy()
        result = fixture.take(fixture.grades_file(manifest, disagreement, name="frozen-owes-code.txt"))
        self.assert_refusal(result, f"ordinal {first['ordinal']} is missing a reason code on a disagreeing item",
                            "Use this packet's completed grades file")
        self.assertEqual(fixture.host.events, before)
        self.assertEqual(fixture.host.rows, [])
        result = fixture.take(fixture.grades_file(manifest, grades, name="frozen-agrees.txt"))
        self.assert_success(result)
        self.assertEqual(fixture.host.events[len(before):], ["run", "sitting", "regrades", "write", "sitting"])
        self.assertEqual([row["reason_code"] for row in fixture.host.rows], [None] * len(grades))

    def test_run_identity_mismatch_refuses_before_sitting_reads_or_writes(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.grades_file(manifest)
        for key, different in (
            ("run_id", str(UUID(int=3))), ("started_at", (START + timedelta(seconds=1)).isoformat()),
            ("product_version", "0.0.0-fictitious-other-version"), ("stack", "production"),
        ):
            with self.subTest(key=key):
                before = len(fixture.host.events)
                with patch.dict(fixture.host.run_row, {key: different}):
                    result = fixture.take(grades)
                self.assert_refusal(result, "record: refused", "Use the packet and grades for a run present")
                self.assertEqual(fixture.host.events[before:], ["run"])
        self.assertEqual(fixture.host.rows, [])

    def test_failed_regrade_read_refuses_at_record_before_writing(self) -> None:
        fixture = self.fixture
        grades = fixture.grades_file(self.build())
        fixture.host.regrade_status = 17
        before = len(fixture.host.events)

        result = fixture.take(grades)

        self.assert_refusal(result, "record: refused — self-agreement regrades read failed (exit 17)", record.reader_logs_fix(RENDERED))
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "regrades"])
        self.assertEqual(fixture.host.attempts, [])
        self.assertEqual(fixture.host.rows, [])

    def test_regrade_missing_packet_items_refuses_by_ordinal_before_writing(self) -> None:
        fixture = self.fixture
        packet = self.build()
        missing = packet["items"][1::2]
        scores = fixture.recorded_scores()
        for item in missing:
            del scores[item["case_id"], item["repeat"]]
        run_id = str(UUID(int=319))
        fixture.record_regrade(run_id, self_agreement.SHIPPED, scores)
        before = len(fixture.host.events)

        result = fixture.take(fixture.grades_file(packet))

        ordinals = ", ".join(str(item["ordinal"]) for item in missing)
        self.assert_refusal(
            result, f"record: refused — shipped regrade is missing packet items (ordinals: {ordinals})",
            "Re-run the regrade over the sitting's kept file, then retry.",
        )
        for item in packet["items"]:
            self.assertNotIn(item["case_id"], result.streams)
        self.assertNotIn(run_id, result.streams)
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "regrades"])
        self.assertEqual(fixture.host.attempts, [])
        self.assertEqual(fixture.host.rows, [])

    def test_a_non_root_intake_refuses_before_reading_the_manifest(self) -> None:
        fixture = self.fixture
        fixture.host.uid = 1
        result = fixture.take(fixture.directory / "missing-grades.txt")
        self.assert_refusal(result, "root privileges are required", "Run sudo python3 -B -m tools.panel.intake")
        self.assertEqual(result.stdout, "")
        self.assertEqual(fixture.host.events, [])
        self.assertEqual(fixture.host.rows, [])


class SecondIntake(KitTestCase):
    def test_pairing_refuses_the_first_sitting_of_the_wrong_kind_reader_or_run(self) -> None:
        fixture = self.fixture
        first = self.build(random=4)
        second = self.build_second()
        grades = fixture.grades_file(second, name="second-grades.txt")
        path = fixture.second_output / "manifest.json"
        self.assert_success(fixture.take(fixture.grades_file(first)))
        before = deepcopy(fixture.host.attempts)
        for change, problem, fix in (
            ({"kind": panel_record.SECOND_READER, "first_packet_digest": sha256(b"fictitious earlier packet").hexdigest()},
             "the first packet is recorded as a second-reader sitting", "Use a second-reader packet built from a first reader's"),
            ({"reader": second["reader"]}, "the second reader is the first sitting's reader",
             "Use a second-reader packet for a different attorney's role id"),
            ({"run_id": str(UUID(int=19))}, "the first sitting is from another run",
             "Use the second-reader packet built for the first sitting's run"),
            ({"run_started_at": (START + timedelta(seconds=1)).isoformat()}, "the first sitting is from another run",
             "Use the second-reader packet built for the first sitting's run"),
        ):
            with self.subTest(change=change):
                rows = [{**row, **change} for row in fixture.host.rows]
                with patch.object(fixture.host, "rows", rows):
                    self.assert_refusal(fixture.take(grades, manifest=path), f"record: refused — {problem}", fix)
                self.assertEqual(fixture.host.attempts, before)

    def test_rehearsal_must_match_the_recorded_first_kind_in_both_directions(self) -> None:
        for rehearsal in (False, True):
            with self.subTest(rehearsal=rehearsal):
                fixture = PanelFixture(self) if rehearsal else self.fixture
                flags = ("--rehearsal",) if rehearsal else ()
                self.assert_success(fixture.build(*flags))
                self.assert_success(fixture.build_second(*flags))
                first = fixture.manifest()
                second = fixture.manifest(fixture.second_output)
                first_grades = fixture.grades_file(first, name="first-grades.txt")
                grades = fixture.grades_file(second, name="second-grades.txt")
                self.assert_success(fixture.take(first_grades, *flags))
                before = deepcopy(fixture.host.attempts)
                wrong = () if rehearsal else ("--rehearsal",)
                result = fixture.take(grades, *wrong, manifest=fixture.second_output / "manifest.json")
                action = "Pass" if rehearsal else "Remove"
                self.assert_refusal(result, "record: refused — --rehearsal does not match the first sitting's kind",
                                    f"{action} --rehearsal")
                self.assertEqual(fixture.host.attempts, before)

    def test_pairing_reports_missing_random_partners_and_grade_or_arm_differences_together(self) -> None:
        fixture = self.fixture
        first = self.build(random=4)
        second = self.build_second(random=4)
        grades = fixture.grades_file(second, name="second-grades.txt")
        self.assert_success(fixture.take(fixture.grades_file(first)))
        before = deepcopy(fixture.host.attempts)
        missing, enriched, other_grade, other_arm = second["items"]
        changes = (
            {"repeat": str(max(item["repeat"] for item in first["items"]) + 1)},
            {"part": panel_record.FAILURE_ENRICHED},
            {"judge_grade": str((other_grade["judge_grade"] + 1) % 4)},
            {"arm": next(arm for arm in panel_record.ARMS if arm != other_arm["arm"])},
        )
        rows = deepcopy(fixture.host.rows)
        for second_item, change in zip((missing, enriched, other_grade, other_arm), changes, strict=True):
            [row] = [row for row in rows if (row["case_id"], row["repeat"]) == (second_item["case_id"], str(second_item["repeat"]))]
            row.update(change)
        with patch.object(fixture.host, "rows", rows):
            result = fixture.take(grades, manifest=fixture.second_output / "manifest.json")
        self.assert_refusal(result, "record: refused — 4 items do not match the first sitting's random part",
                            "Use the second-reader manifest the builder wrote from that first packet")
        self.assertIn("(second packet ordinals: 1, 2, 3, 4)", result.stdout)
        self.assertEqual(fixture.host.attempts, before)

    def test_second_intake_waits_for_first_then_reports_and_records_the_paired_grades(self) -> None:
        for rehearsal in (False, True):
            with self.subTest(rehearsal=rehearsal):
                fixture = PanelFixture(self) if rehearsal else self.fixture
                flags = ("--rehearsal",) if rehearsal else ()
                if rehearsal:
                    fixture.unpin()
                self.assert_success(fixture.build(*flags, random=5))
                self.assert_success(fixture.build_second(*flags, random=4))
                first = fixture.manifest()
                second = fixture.manifest(fixture.second_output)
                path = fixture.second_output / "manifest.json"

                pairs = ((0, 0), (0, 0), (1, 2), (3, 1))
                first_by_case = {(item["case_id"], item["repeat"]): left
                                 for item, (left, _) in zip(second["items"], pairs, strict=True)}
                first_grades = {item["ordinal"]: first_by_case.get((item["case_id"], item["repeat"]), item["judge_grade"])
                                for item in first["items"]}
                second_grades = {item["ordinal"]: right for item, (_, right) in zip(second["items"], pairs, strict=True)}

                def codes(packet: Mapping[str, Any], grades: Mapping[int, int]) -> dict[int, str]:
                    return {item["ordinal"]: panel_record.REASON_CODES[-1] for item in packet["items"]
                            if (grades[item["ordinal"]] >= 2) != (item["judge_grade"] >= 2)}

                first_file = fixture.grades_file(first, first_grades, codes=codes(first, first_grades), name="first-grades.txt")
                second_codes = codes(second, second_grades)
                second_file = fixture.grades_file(second, second_grades, codes=second_codes, name="second-grades.txt")
                early = fixture.take(second_file, *flags, manifest=path)
                self.assert_refusal(
                    early, "record: refused — the first packet's sitting is not recorded",
                    "Record the first packet with sudo python3 -B -m tools.panel.intake <first manifest> <first grades file>",
                )
                self.assertIn("then retry.", early.stdout)
                self.assertEqual(fixture.host.attempts, [])
                self.assertEqual(fixture.host.rows, [])

                fixture.record_regrade(str(UUID(int=320)), self_agreement.SHIPPED, fixture.recorded_scores())
                self.assert_success(fixture.take(first_file, *flags))
                first_rows = deepcopy(fixture.host.rows)
                self.assertEqual({row["first_packet_digest"] for row in first_rows}, {None})
                before_second = len(fixture.host.events)
                dry = fixture.take(second_file, *flags, "--dry-run", manifest=path)
                self.assert_success(dry)
                self.assertNotRegex(dry.stdout, r"(?m)^(?:write|read-back):")
                self.assertEqual(fixture.host.rows, first_rows)
                self.assertEqual(len(fixture.host.attempts), 1)

                recorded = fixture.take(second_file, *flags, manifest=path)
                self.assert_success(recorded)
                self.assertNotIn("regrades", fixture.host.events[before_second:])
                self.assertIn("read-back: ok → 4 grades match", recorded.stdout)
                rows = fixture.host.rows[len(first_rows):]
                self.assertEqual(fixture.host.rows[:len(first_rows)], first_rows)
                self.assertEqual(len(rows), len(second["items"]))
                for row, item in zip(rows, second["items"], strict=True):
                    self.assertEqual(
                        {key: row[key] for key in ("kind", "packet_digest", "first_packet_digest", "reader", "part", "reader_grade")},
                        {"kind": panel_record.SECOND_READER, "packet_digest": second["digest"],
                         "first_packet_digest": first["digest"], "reader": second["reader"], "part": panel_record.RANDOM,
                         "reader_grade": str(second_grades[item["ordinal"]])},
                    )

                # Two pairs cross the cut. For n=4 the Wilson half-width at 50% is about 0.35.
                # The observed squared distances total 5 and the expected total is 9.
                agreement_lines = [
                    "paired items → 4",
                    "reader disagreements → 50.0% (2/4), 95% Wilson interval 15.0% to 85.0%",
                    f"quadratic-weighted κ → {1 - 5 / 9:.3f}",
                    "first reader 0 → 2 0 0 0 (second reader 0–3)",
                    "first reader 1 → 0 0 1 0 (second reader 0–3)",
                    "first reader 2 → 0 0 0 0 (second reader 0–3)",
                    "first reader 3 → 0 1 0 0 (second reader 0–3)",
                ]
                summaries = []
                for result, prefix in ((dry, "proposed "), (recorded, "")):
                    lines = result.stdout.splitlines()
                    self.assertIn(f"first packet {first['digest'][:panel.DIGEST_PREFIX_LENGTH]}, 4 paired items", result.stdout)
                    self.assertNotRegex(result.stdout, r"(?m)^M18:")
                    self.assertNotIn(self_agreement.KIND, result.stdout)
                    self.assertNotIn(panel_record.FAILURE_ENRICHED, result.stdout)
                    rehearsal_line = "summary: rehearsal, no reading counts it"
                    self.assertEqual(rehearsal_line in lines, rehearsal)
                    summary = [line for line in lines if line.startswith(("agreement:", "summary:"))]
                    self.assertEqual(summary[:len(agreement_lines)], [f"agreement: {prefix}{line}" for line in agreement_lines])
                    against_judge = summary[len(agreement_lines):]
                    if rehearsal:
                        self.assertEqual(against_judge.pop(), rehearsal_line)
                    self.assertEqual(len(against_judge), 9)
                    label = f"summary: {prefix}random (second reader against the judge)"
                    self.assertTrue(all(line.startswith(label) for line in against_judge))
                    self.assertIn(f"4 items, {len(second_codes)} disagreements", against_judge[0])
                    self.assertTrue(against_judge[1].startswith(f"{label} quadratic-weighted κ → "))
                    for grade in range(4):
                        table_row = " ".join(str(sum(
                            second_grades[item["ordinal"]] == grade and item["judge_grade"] == judge_grade
                            for item in second["items"]
                        )) for judge_grade in range(4))
                        self.assertEqual(against_judge[grade + 2], f"{label} reader {grade} → {table_row} (judge 0–3)")
                    for line, facet in zip(against_judge[6:], ("references wrong-or-incomplete", "disagreements by arm", "reason codes"),
                                           strict=True):
                        self.assertTrue(line.startswith(f"{label} {facet} → "))
                    summaries.append([line.replace(": proposed ", ": ", 1) for line in summary])
                dry_summary, recorded_summary = summaries
                self.assertEqual(dry_summary, recorded_summary)

                again = fixture.take(second_file, *flags, manifest=path)
                self.assert_refusal(again, "record: refused — packet is already recorded", "Use the existing record")
                self.assertEqual(len(fixture.host.attempts), 2)


class RoundTrip(KitTestCase):
    def test_first_reader_summary_keeps_its_literal_output(self) -> None:
        first = self.build()
        result = self.fixture.take(self.fixture.grades_file(first))
        self.assert_success(result)
        start = result.stdout.index("summary: ")
        self.assertEqual(result.stdout[start:], (
            "summary: random → 2 items, 0 disagreements, 0 differing, 0 two or more apart\n"
            "summary: random quadratic-weighted κ → 1.000\n"
            "summary: random reader 0 → 0 0 0 0 (judge 0–3)\n"
            "summary: random reader 1 → 0 1 0 0 (judge 0–3)\n"
            "summary: random reader 2 → 0 0 1 0 (judge 0–3)\n"
            "summary: random reader 3 → 0 0 0 0 (judge 0–3)\n"
            "summary: random references wrong-or-incomplete → gold none, evidence none\n"
            "summary: random disagreements by arm → shown 0/1, blind 0/1\n"
            "summary: random reason codes → reference 0, answer 0, evidence 0, rubric 0, reader 0\n"
            "summary: failure-enriched → 2 items, 0 disagreements, 0 differing, 0 two or more apart\n"
            "summary: failure-enriched quadratic-weighted κ → 1.000\n"
            "summary: failure-enriched reader 0 → 1 0 0 0 (judge 0–3)\n"
            "summary: failure-enriched reader 1 → 0 1 0 0 (judge 0–3)\n"
            "summary: failure-enriched reader 2 → 0 0 0 0 (judge 0–3)\n"
            "summary: failure-enriched reader 3 → 0 0 0 0 (judge 0–3)\n"
            "summary: failure-enriched references wrong-or-incomplete → gold none, evidence none\n"
            "summary: failure-enriched disagreements by arm → shown 0/1, blind 0/1\n"
            "summary: failure-enriched reason codes → reference 0, answer 0, evidence 0, rubric 0, reader 0\n"
            "M18: 0.0% (0/2), 95% Wilson interval 0.0% to 65.8%\n"
            "self-agreement shipped → not measured\n"
            "self-agreement sampled → not measured\n"
        ))

    def test_self_agreement_reports_both_decodings_with_the_same_lines_on_dry_run(self) -> None:
        fixture = self.fixture
        packet = self.build("--rehearsal")
        items = {(item["case_id"], item["repeat"]): item for item in packet["items"]}
        random = [key for key, item in items.items() if item["part"] == panel_record.RANDOM]
        enriched = [key for key, item in items.items() if item["part"] == panel_record.FAILURE_ENRICHED]
        self.assertEqual((len(random), len(enriched)), (2, 2))
        scores = fixture.recorded_scores()
        opposite = {0: 3, 1: 2, 2: 1, 3: 0}
        random_second = items[random[1]]["judge_grade"]
        shipped = "aabbccdd-0000-4000-8000-000000000010"
        sampled = "e122aabb-0000-4000-8000-000000000020"
        fixture.record_regrade(sampled, self_agreement.SAMPLED, {**scores, random[0]: None, enriched[0]: None, enriched[1]: None})
        fixture.record_regrade(shipped, self_agreement.SHIPPED, {**scores, random[1]: opposite[random_second], enriched[0]: None})
        changed = {item["ordinal"]: opposite[item["judge_grade"]] for item in packet["items"]}
        codes = dict.fromkeys(changed, panel_record.REASON_CODES[0])
        dry_grades = fixture.grades_file(packet, changed, codes=codes, name="dry-grades.txt")
        dry = fixture.take(dry_grades, "--rehearsal", "--dry-run")
        self.assertEqual(fixture.host.attempts, [])
        recorded = fixture.take(fixture.grades_file(packet), "--rehearsal")

        for result, prefix in ((dry, "proposed "), (recorded, "")):
            with self.subTest(dry_run=bool(prefix)):
                self.assert_success(result)
                lines = result.stdout.splitlines()
                m18 = next(i for i, line in enumerate(lines) if line.startswith("M18:"))
                self.assertIn(f"M18: {prefix}", lines[m18])
                self.assertEqual(lines[m18 + 1:], [
                    "self-agreement shipped random → 50.0% (1/2), 95% Wilson interval 9.5% to 90.5%, "
                    "regrade failures 0/2, run aabbccdd",
                    "self-agreement shipped failure-enriched → 100.0% (1/1)",
                    "self-agreement sampled random → 100.0% (1/1), 95% Wilson interval 20.7% to 100.0%, "
                    "regrade failures 1/2, run e122aabb",
                    "self-agreement sampled failure-enriched → not measurable",
                    "summary: rehearsal, no reading counts it",
                ])

    def test_only_partial_regrades_are_reported_as_not_measured(self) -> None:
        fixture = self.fixture
        packet = self.build()
        for index, decoding in enumerate(self_agreement.DECODINGS):
            fixture.record_regrade(str(UUID(int=330 + index)), decoding, {}, partial=True)

        result = fixture.take(fixture.grades_file(packet), "--dry-run")

        self.assert_success(result)
        self.assertEqual(result.stdout.splitlines()[-2:], [
            "self-agreement shipped → not measured",
            "self-agreement sampled → not measured",
        ])
        self.assertEqual(fixture.host.attempts, [])

    def test_grades_round_trip_to_rows_and_the_random_part_supplies_m18(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        random = [item for item in manifest["items"] if item["part"] == panel_record.RANDOM]
        enriched = [item for item in manifest["items"] if item["part"] == panel_record.FAILURE_ENRICHED]
        self.assertEqual((len(random), len(enriched)), (2, 2))
        cross_by_two = {0: 2, 1: 3, 2: 0, 3: 1}
        same_side_by_one = {0: 1, 1: 0, 2: 3, 3: 2}
        grades = {item["ordinal"]: 3 for item in enriched}
        grades[random[0]["ordinal"]] = cross_by_two[random[0]["judge_grade"]]
        grades[random[1]["ordinal"]] = same_side_by_one[random[1]["judge_grade"]]
        wrong = panel_record.WRONG_OR_INCOMPLETE
        holds = next(word for word in panel_record.REFERENCE_CHECKS if word != wrong)
        reference, answer, *_ = panel_record.REASON_CODES
        checks = {item["ordinal"]: wrong for item in (*random, enriched[0])}
        codes = {random[0]["ordinal"]: reference, **{item["ordinal"]: answer for item in enriched}}
        grades_path = fixture.grades_file(manifest, grades, checks=checks, codes=codes)
        fixture.kept.unlink()
        (fixture.output / "packet.html").unlink()
        before = len(fixture.host.events)
        with patch.object(intake, "uuid4", wraps=intake.uuid4) as mint:
            result = fixture.take(grades_path)
        self.assert_success(result)
        mint.assert_called_once_with()
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "regrades", "write", "sitting"])
        self.assertEqual([line.split(":", 1)[0] for line in result.stdout.splitlines()[:5]],
                         ["manifest", "grades", "record", "write", "read-back"])
        self.assertIn("random → 2 items, 1 disagreements, 2 differing, 1 two or more apart", result.stdout)
        self.assertIn("failure-enriched → 2 items, 2 disagreements, 2 differing, 2 two or more apart", result.stdout)
        self.assertIn("M18: 50.0% (1/2), 95% Wilson interval 9.5% to 90.5%", result.stdout.splitlines())
        lines = result.stdout.splitlines()
        for part, items in ((panel_record.RANDOM, random), (panel_record.FAILURE_ENRICHED, enriched)):
            pairs = [(grades[item["ordinal"]], item["judge_grade"]) for item in items]
            # Each reader has one grade across both items and the judge grades differ, so chance equals observed.
            self.assertEqual(len({reader for reader, _ in pairs}), 1)
            self.assertEqual(len({judge_grade for _, judge_grade in pairs}), 2)
            self.assertIn(f"summary: {part} quadratic-weighted κ → 0.000", result.stdout.splitlines())
            table = [f"summary: {part} reader {reader} → "
                     + " ".join(str(pairs.count((reader, judge_grade))) for judge_grade in range(4))
                     + " (judge 0–3)" for reader in range(4)]
            self.assertEqual([line for line in lines if line.startswith(f"summary: {part} reader ")], table)
            by_basis = ", ".join(
                f"{basis} " + (", ".join(sorted({item["case_id"] for item in items
                                                if item["basis"] == basis and item["ordinal"] in checks})) or "none")
                for basis in panel_record.BASES
            )
            by_arm = ", ".join(
                f"{arm} {sum(item['arm'] == arm and item['ordinal'] in codes for item in items)}/"
                f"{sum(item['arm'] == arm for item in items)}" for arm in panel_record.ARMS
            )
            code_counts = {reference: 1} if part == panel_record.RANDOM else {answer: 2}
            by_code = ", ".join(f"{code} {code_counts.get(code, 0)}" for code in panel_record.REASON_CODES)
            start = lines.index(table[-1]) + 1
            self.assertEqual(lines[start:start + 3], [
                f"summary: {part} references {wrong} → {by_basis}",
                f"summary: {part} disagreements by arm → {by_arm}",
                f"summary: {part} reason codes → {by_code}",
            ])

        rows = fixture.host.rows
        sitting = rows[0]["sitting"]
        self.assertEqual(UUID(sitting).version, 4)
        self.assertEqual(rows, [
            {
                "sitting": sitting, "kind": manifest["kind"], "sat_on": SAT_ON.isoformat(),
                "packet_digest": manifest["digest"], "run_id": manifest["run_id"], "run_started_at": manifest["run_started_at"],
                "first_packet_digest": manifest["first_digest"],
                "product_version": manifest["product_version"], "stack": manifest["stack"],
                "reader": manifest["reader"], "judge_prompt": manifest["judge_prompt"],
                **{key: str(item[key]) for key in ("ordinal", "case_id", "repeat", "part", "judge_grade", "arm")},
                "reader_grade": str(grades[item["ordinal"]]),
                "reference_check": checks.get(item["ordinal"], holds),
                "reason_code": codes.get(item["ordinal"]),
            }
            for item in manifest["items"]
        ])
        self.assertNotIn(SENTINEL, repr(rows))
        self.assertNotIn(SENTINEL, repr(fixture.host.calls))
        self.assertNotIn(SENTINEL, fixture.manifest_path.read_text(encoding="utf-8"))

    def test_dry_run_stops_after_the_record_checks_and_marks_the_summary_proposed(self) -> None:
        fixture = self.fixture
        fixture.unpin()
        manifest = self.build("--rehearsal")
        grades = fixture.grades_file(manifest)
        before = len(fixture.host.events)
        with patch.object(intake, "uuid4", wraps=intake.uuid4) as mint:
            result = fixture.take(grades, "--rehearsal", "--dry-run")
        self.assert_success(result)
        mint.assert_not_called()
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "regrades"])
        self.assertIn("summary: proposed random", result.stdout)
        count = manifest["drawn"][panel_record.RANDOM]
        self.assertIn(f"M18: proposed 0.0% (0/{count}), 95% Wilson interval 0.0% to 65.8%", result.stdout.splitlines())
        for part in (panel_record.RANDOM, panel_record.FAILURE_ENRICHED):
            self.assertIn(f"summary: proposed {part} quadratic-weighted κ → 1.000", result.stdout.splitlines())
            self.assertEqual(re.findall(rf"^summary: proposed {part} reader (\d) →", result.stdout, re.M), list("0123"))
            bases = ", ".join(f"{basis} none" for basis in panel_record.BASES)
            arms = ", ".join(
                f"{arm} 0/{sum(item['part'] == part and item['arm'] == arm for item in manifest['items'])}"
                for arm in panel_record.ARMS
            )
            codes = ", ".join(f"{code} 0" for code in panel_record.REASON_CODES)
            self.assertIn(f"summary: proposed {part} references {panel_record.WRONG_OR_INCOMPLETE} → {bases}", result.stdout)
            self.assertIn(f"summary: proposed {part} disagreements by arm → {arms}", result.stdout)
            self.assertIn(f"summary: proposed {part} reason codes → {codes}", result.stdout)
            self.assertNotRegex(result.stdout, rf"(?m)^summary: {part} ")
        self.assertIn("rehearsal, no reading counts it", result.stdout)
        self.assertNotRegex(result.stdout, r"(?m)^(?:write|read-back):")
        self.assertEqual(fixture.host.rows, [])

    def test_empty_failure_part_reports_undefined_kappa_and_four_zero_rows(self) -> None:
        fixture = self.fixture
        self.assert_success(fixture.build(enriched=0))
        result = fixture.take(fixture.grades_file(fixture.manifest()))
        self.assert_success(result)
        part = panel_record.FAILURE_ENRICHED
        self.assertIn(f"summary: {part} quadratic-weighted κ → not measurable", result.stdout.splitlines())
        self.assertEqual([line for line in result.stdout.splitlines() if line.startswith(f"summary: {part} reader ")], [
            f"summary: {part} reader {reader} → 0 0 0 0 (judge 0–3)" for reader in range(4)
        ])

    def test_second_intake_refuses_at_record_without_another_write(self) -> None:
        fixture = self.fixture
        grades = fixture.grades_file(self.build())
        self.assert_success(fixture.take(grades))
        before = len(fixture.host.events)
        rows = fixture.host.rows.copy()
        result = fixture.take(grades)
        self.assert_refusal(result, "record: refused — packet is already recorded", "Use the existing record")
        self.assertEqual(fixture.host.events[before:], ["run", "sitting"])
        self.assertEqual(fixture.host.rows, rows)

    def test_an_overlapping_intake_loses_at_the_key_with_the_same_or_a_different_date(self) -> None:
        fixture = self.fixture
        manifest = self.build()
        grades = fixture.grades_file(manifest)
        another_day = SAT_ON + timedelta(days=1)
        another_file = fixture.grades_file(manifest, sat_on=another_day, name="another-date.txt")
        for winner_file, winner_day in ((grades, SAT_ON), (another_file, another_day)):
            with self.subTest(winner_day=winner_day):
                fixture.host.rows.clear()
                fixture.host.attempts.clear()
                before = len(fixture.host.events)
                winners: list[RunResult] = []
                fixture.host.before_write = lambda path=winner_file, results=winners: results.append(fixture.take(path))
                loser = fixture.take(grades)
                [winner] = winners
                self.assert_success(winner)
                self.assert_refusal(loser, "write: refused — packet is already recorded", "Use the existing record")
                self.assertIn("record: ok", loser.stdout)
                self.assertNotIn("read-back:", loser.stdout)
                self.assertEqual(fixture.host.events[before:],
                                 ["run", "sitting", "regrades", "write", "run", "sitting", "regrades", "write", "sitting", "sitting"])
                rejected, accepted = fixture.host.attempts
                self.assertEqual(len(rejected), len(manifest["items"]))
                self.assertEqual({row["sat_on"] for row in rejected}, {SAT_ON.isoformat()})
                self.assertEqual({row["sat_on"] for row in fixture.host.rows}, {winner_day.isoformat()})
                self.assertEqual(fixture.host.rows, accepted)
                self.assertNotEqual(rejected[0]["sitting"], accepted[0]["sitting"])

    def test_other_write_failure_retains_its_exit_status_and_leaves_no_rows(self) -> None:
        fixture = self.fixture
        grades = fixture.grades_file(self.build())
        fixture.host.fail_write = True
        before = len(fixture.host.events)
        result = fixture.take(grades)
        fix = f"Run {stack.logs_fix(RENDERED, record.POSTGRES_SERVICE)}, then retry."
        self.assert_refusal(result, "write: refused — panel write failed (exit 3)", fix)
        self.assertEqual(fixture.host.events[before:], ["run", "sitting", "regrades", "write", "sitting"])
        self.assertEqual(fixture.host.rows, [])

    def test_missing_read_back_names_the_tables_read_command_in_both_forms(self) -> None:
        fixture = self.fixture
        grades = fixture.grades_file(self.build())
        for installed, prefix in COMMAND_PREFIXES.items():
            with (
                self.subTest(installed=installed),
                patch.object(report, "_installed_form", installed),
                patch.object(panel_record, "read_sitting", return_value=None) as read_sitting,
            ):
                fixture.host.rows.clear()
                result = fixture.take(grades)
                self.assertEqual((result.code, result.stderr), (1, ""))
                self.assertEqual(
                    result.stdout.splitlines()[-1],
                    "read-back: refused — recorded sitting differs from the write. "
                    f"Fix: Check this packet digest in panel_grades with {prefix} tables read before retrying.",
                )
                self.assertTrue(fixture.host.rows)
                self.assertEqual(read_sitting.call_count, 2)


class KitContracts(TestCase):
    def test_every_registered_synthesis_prompt_has_its_own_prompt_words(self) -> None:
        synthesis = {name: prompt for name, prompt in judge.PROMPT_REGISTRY.items() if name.startswith("synthesis@")}
        self.assertEqual(set(packets._RUBRICS), set(synthesis))
        score_order = {"synthesis@1": [3, 2, 1, 0], "synthesis@2": [0, 1, 2, 3]}
        for name, prompt in synthesis.items():
            system_text = " ".join(prompt.system.casefold().split())
            choices = packets._RUBRICS[name].choices
            self.assertEqual([grade for grade, _ in choices], score_order[name])
            for grade, words in choices:
                with self.subTest(prompt=name, grade=grade):
                    normalized = " ".join(words.casefold().split())
                    self.assertTrue(normalized)
                    self.assertIn(normalized, system_text)

    def test_imports_keep_the_panel_independent_of_the_other_attorney_kits(self) -> None:
        forbidden = tuple(f"tools.{name}" for name in ("judgments", "signoffs"))
        for module in (panel, manifest, packets, intake):
            assert module.__file__ is not None
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            imports: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    source = resolve_name("." * node.level + (node.module or ""), module.__package__)
                    imports.add(source)
                    imports.update(f"{source}.{alias.name}" for alias in node.names)
            with self.subTest(module=module.__name__):
                self.assertEqual({name for name in imports if any(name == prefix or name.startswith(prefix + ".")
                                                                  for prefix in forbidden)}, set())
                self.assertEqual("gideon.evaluation.self_agreement" in imports, module is intake)

    def test_required_arguments_have_usage_and_a_fix(self) -> None:
        for command in (packets.main, intake.main):
            with self.subTest(command=command.__module__):
                stdout, stderr = StringIO(), StringIO()
                self.assertEqual(command([], stdout=stdout, stderr=stderr), 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertIn("usage: panel", stderr.getvalue())
                self.assertIn("Fix: Run sudo python3 -B -m", stderr.getvalue())
        fixture = PanelFixture(self)
        for flag, result, fix in (
            ("--run", fixture.build(run=None), "Pass the recorded synthesis run id with --run, then retry."),
            ("--enriched", fixture.build(enriched=None), "Pass the failure-enriched count with --enriched, then retry."),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(result.code, 1, result.streams)
                self.assertEqual(result.stdout, "")
                self.assertIn(f"{flag} is required for a first-reader packet", result.stderr)
                self.assertIn(f"Fix: {fix}", result.stderr)
                self.assertFalse(fixture.output.exists())
        self.assertEqual(fixture.host.events, [])
