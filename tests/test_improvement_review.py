"""Review sittings over invented rated turns and the keeper's psql boundary."""

import io
import json
import os
import re
import stat
import subprocess
import unittest
from collections.abc import Callable
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, get_args
from unittest.mock import patch
from zoneinfo import ZoneInfo

from forms_harness import assert_logs_fix, command_form, host_without_units
from test_backuplock import LockFake

from gideon.cli import main
from gideon.evaluation.pool_coordinates import BATCH_SIZE
from gideon.guardrail import REFUSAL_BY_FAMILY
from gideon.guardrail.writer import EVAL_SOURCE, USER_SOURCE
from gideon.host import (
    agentsession,
    backuplock,
    keptturns,
    report,
    site,
    stack,
)
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.steps.command import INSTALL_HOME
from gideon.host.sysio import Command, CompletedText, PathLike
from gideon.improvement import candidatesfile, keptreview, review, sections, turnjoin
from gideon.turn.turnlog import Outcome

ROOT = Path(__file__).resolve().parent.parent
SITE_PATH = Path("/etc/gideon/site.yaml")
SITE_TEXT = (ROOT / "config/site.example.yaml").read_text(encoding="utf-8")
CANDIDATES = candidatesfile.CANDIDATES_PATH
RENDERED = Path("/fictitious/rendered")
LOCK = backuplock.REVIEW_LOCK
NOW = datetime(2040, 1, 2, 1, tzinfo=UTC)
REVIEWER = "CSA-17"
ADOPTED_QUESTION = "Which rule governs the invented notice period?"
REPLACEMENT_QUESTION = "When would the invented notice period start?"
FIXTURE = ROOT / "tests/fixtures/improvement/review-turns.jsonl"
type Row = dict[str, Any]
TURNS: tuple[Row, ...] = tuple(json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines())
OLDEST, MIDDLE, NEWEST = sorted(TURNS, key=lambda row: row["created_at"])
RATING = OLDEST["rating_id"]
DIAGNOSTIC = f"Fictitious psql diagnostic quoting {OLDEST['question']} and {OLDEST['answer']}"
PARENT_STAT = "/proc/703/stat"
GRANDPARENT_STAT = "/proc/701/stat"
ROOT_STAT = "/proc/1/stat"


def stamp(at: datetime) -> str:
    return at.isoformat(timespec="microseconds").replace("+00:00", "Z")


def json_lines(rows: list[Row]) -> str:
    return "".join(f"{json.dumps(row, ensure_ascii=False)}\n" for row in rows)


class FileHost:
    """A dictionary-backed host holding the site file and the entries a sitting reads."""

    def __init__(self, *, euid: int = 0) -> None:
        self.euid = euid
        self.nodes: dict[str, tuple[int, int]] = {str(SITE_PATH): (stat.S_IFREG | 0o600, 0)}
        self.files: dict[str, str] = {str(SITE_PATH): SITE_TEXT}
        self.reads: list[str] = []
        self.events: list[tuple[object, ...]] = []
        self.run_calls: list[tuple[tuple[str, ...], str | None]] = []

    def geteuid(self) -> int:
        return self.euid

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.reads.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        del encoding
        key = os.fspath(path)
        if str(Path(key).parent) not in self.nodes:
            raise FileNotFoundError(key)
        self.events.append(("write_text", key, mode))
        self.nodes[key] = (stat.S_IFREG | mode, 0)
        self.files[key] = text

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.nodes or key in self.files

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key not in self.nodes:
            raise FileNotFoundError(key)
        mode, uid = self.nodes[key]
        return cast(os.stat_result, SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=0))

    def listdir(self, path: PathLike) -> list[str]:
        raise AssertionError(f"unexpected listdir of {path}")

    def chmod(self, path: PathLike, mode: int) -> None:
        raise AssertionError(f"unexpected chmod of {path}")


class ReviewFake(FileHost):
    """Keep the candidates file, locks, and database in memory across sittings."""

    def __init__(self, *rows: Row, euid: int = 0) -> None:
        super().__init__(euid=euid)
        self.rows = {row["rating_id"]: row.copy() for row in rows}
        self.ledger: dict[str, str] = {}
        self.lock_host = LockFake()
        self.links: dict[str, str] = {}
        self.operations: list[str] = []
        self.failures: dict[str, int | OSError] = {}
        self.append_error: OSError | KeyboardInterrupt | None = None
        self.before_verdict: Callable[[], None] | None = None
        self.extra_queue_output = ""
        self.turn_log: list[Row] = []
        self.extra_turn_record_output = ""
        self.review_clock = NOW
        self.nodes[str(CANDIDATES.parent)] = (stat.S_IFDIR | 0o755, 0)
        self.files[PARENT_STAT] = "703 (sudo) S 701 0 0\n"
        self.files[GRANDPARENT_STAT] = "701 (fictitious-shell) S 1 0 0\n"
        self.files[ROOT_STAT] = "1 (fictitious-init) S 0 0 0\n"

    def put_candidates(self, text: str | None, *, uid: int = 0, mode: int = 0o600) -> None:
        key = str(CANDIDATES)
        if text is None:
            self.files.pop(key, None)
            self.nodes.pop(key, None)
        else:
            self.nodes[key] = (stat.S_IFREG | mode, uid)
            self.files[key] = text

    def lstat(self, path: PathLike) -> os.stat_result:
        return super().stat(path)

    def stat(self, path: PathLike) -> os.stat_result:
        return self.lstat(self.links.get(os.fspath(path), os.fspath(path)))

    def read_bytes(self, path: PathLike) -> bytes:
        return self.read_text(self.links.get(os.fspath(path), os.fspath(path))).encode("utf-8")

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        assert Path(path) == CANDIDATES
        self.operations.append("append")
        if self.append_error is not None:
            raise self.append_error
        super().write_text(path, text, encoding=encoding, mode=mode)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise AssertionError(f"unexpected unlink of {path}")

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise AssertionError(f"unexpected chown of {path}")

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        assert os.fspath(path) == backuplock.LOCK_DIR
        self.lock_host.mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def take_lock(self, path: PathLike, record: str) -> str | None:
        assert os.fspath(path) == LOCK.path
        return self.lock_host.take_lock(path, record)

    def release_lock(self, path: PathLike) -> None:
        self.lock_host.release_lock(path)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: object | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> CompletedText:
        assert input is not None and env is None
        self.run_calls.append((tuple(argv), input))
        assert LOCK.path in self.lock_host.locks
        if "FROM public.turn_log\n" in input:
            return self._turn_records(argv, input)
        assert tuple(argv) == tuple(stack.exec_argv(
            RENDERED, keptturns.POSTGRES_SERVICE, "psql", "-X", "-q", "-U", keptturns.KEEPER_ROLE,
            "-d", keptturns.KEEPER_DATABASE, "-v", "ON_ERROR_STOP=1", "-tA", "-f", "-",
        ))
        statement, binding, execute = input.rstrip("\n").rsplit("\n", 2)
        assert execute == "\\g" and binding.startswith("\\bind '") and binding.endswith("'")
        values = json.loads(re.sub(r"\\\\|''", lambda match: match[0][0], binding[7:-1]))
        assert "$1" in statement

        if statement.startswith(f"UPDATE public.{keptturns.KEPT_TURNS_TABLE} "):
            operation = "verdict"
        elif statement.startswith("INSERT INTO public.adopted_blocks "):
            operation = "ledger insert"
        elif statement.startswith("DELETE FROM public.adopted_blocks\n"):
            operation = "ledger remove"
        elif f"FROM public.{keptturns.KEPT_TURNS_TABLE} " in statement:
            operation = "queue"
        else:
            assert "FROM public.adopted_blocks\n" in statement
            operation = "missing blocks"
        self.operations.append(operation)

        failure = self.failures.get(operation)
        if isinstance(failure, OSError):
            raise failure
        if failure is not None:
            return subprocess.CompletedProcess(argv, failure, f"{RATING}\n", DIAGNOSTIC)

        output = ""
        match operation:
            case "queue":
                output = self._queue(statement, values)
            case "verdict":
                output = self._verdict(statement, values)
            case "ledger insert":
                block_id = values["block_id"]
                assert block_id not in self.ledger
                self.ledger[block_id] = self.review_clock.date().isoformat()
            case "ledger remove":
                assert "WHERE $1::jsonb ? block_id" in statement
                for block_id in values:
                    self.ledger.pop(block_id, None)
            case "missing blocks":
                assert "WHERE NOT ($1::jsonb ? block_id)" in statement
                output = json_lines([
                    {"block_id": block_id, "adopted_on": day}
                    for block_id, day in sorted(self.ledger.items(), key=lambda item: (item[1], item[0]))
                    if block_id not in values
                ])
        return subprocess.CompletedProcess(argv, 0, output, "")

    def _turn_records(self, argv: Command, script: str) -> CompletedText:
        assert tuple(argv) == tuple(stack.exec_argv(
            RENDERED, sections.POSTGRES_SERVICE, "psql", "-U", sections.METRICS_ROLE, "-d", sections.EVAL_DATABASE,
            "-v", "ON_ERROR_STOP=1", "-tA", "-f", "-",
        ))
        self.operations.append("turn records")
        failure = self.failures.get("turn records")
        if isinstance(failure, OSError):
            raise failure
        if failure is not None:
            return subprocess.CompletedProcess(argv, failure, "", DIAGNOSTIC)

        preamble, *batches = re.split(r"(?m)^\\set v_ids '([^'\n]+)'\n", script)
        assert preamble == "" and batches
        rows: list[Row] = []
        for ids, statement in zip(batches[::2], batches[1::2], strict=True):
            assert "WHERE message_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))" in statement
            assert "ORDER BY message_id, at DESC, id DESC" in statement
            assert "WITH ORDINALITY" in statement and "entry -> 'chunk_id' ORDER BY evidence_position" in statement
            requested = json.loads(ids)
            for message_id in requested:
                newest = max(
                    (row for row in self.turn_log if row["message_id"] == message_id),
                    key=lambda row: (row["at"], row["id"]), default=None,
                )
                if newest is None:
                    continue
                evidence = newest["evidence"]
                chunk_ids = [item.get("chunk_id") for item in evidence] if isinstance(evidence, list) else (
                    [] if evidence is None else None
                )
                rows.append({
                    **{key: newest[key] for key in ("message_id", "chat_id", "outcome", "trip_family")},
                    "chunk_ids": chunk_ids,
                })
        return subprocess.CompletedProcess(argv, 0, json_lines(rows) + self.extra_turn_record_output, "")

    def _queue(self, statement: str, file_ids: list[str]) -> str:
        assert "ORDER BY kept.created_at, kept.rating_id" in statement
        assert "kept.reviewed_at IS NULL" in statement
        assert "kept.content_changed_at IS DISTINCT FROM kept.reviewed_content_at" in statement
        assert "kept.review_block IS NOT NULL AND NOT ($1::jsonb ? kept.review_block)" in statement
        assert "WHERE waiting.reason IS NOT NULL" in statement
        assert isinstance(file_ids, list) and all(isinstance(value, str) for value in file_ids)
        fields = re.findall(r"'([a-z_]+)', (?:kept\.|to_char\(kept\.)", statement)
        rows = []
        for row in sorted(self.rows.values(), key=lambda item: (item["created_at"], item["rating_id"])):
            if row["review_block"] is not None and row["review_block"] not in file_ids:
                reason = "missing_block"
            elif row["reviewed_at"] is None:
                reason = "never_reviewed"
            elif row["content_changed_at"] != row["reviewed_content_at"]:
                reason = "content_changed"
            else:
                continue
            rows.append({**{key: row[key] for key in fields}, "wait_reason": reason})
        return json_lines(rows) + self.extra_queue_output

    def _verdict(self, statement: str, values: Row) -> str:
        assert "kept.rating_id = verdict.rating_id" in statement
        assert re.search(r"to_char\(kept\.content_changed_at .*\) = verdict\.content_changed_at", statement)
        assert re.search(r"to_char\(kept\.reviewed_at .*\) IS NOT DISTINCT FROM verdict\.reviewed_at", statement)
        assert "reviewed_content_at = kept.content_changed_at" in statement
        assert "reviewed_at = clock_timestamp()" in statement
        assert "review = verdict.review" in statement and "review_block = verdict.review_block" in statement
        assert statement.endswith("RETURNING kept.rating_id")
        if self.before_verdict is not None:
            self.before_verdict()
        row = self.rows.get(values["rating_id"])
        if row is None or any(row[key] != values[key] for key in ("content_changed_at", "reviewed_at")):
            return ""
        self.review_clock += timedelta(microseconds=1)
        row.update(
            review=values["review"], review_block=values["review_block"],
            reviewed_at=stamp(self.review_clock), reviewed_content_at=row["content_changed_at"],
        )
        return f"{row['rating_id']}\n"


def sit(
    host: ReviewFake, inputs: str | io.StringIO, *, reviewer: str = REVIEWER,
    terminals: tuple[bool, bool] = (True, True),
) -> tuple[int, str, str]:
    stdin = io.StringIO(inputs) if isinstance(inputs, str) else inputs
    stdout, stderr = io.StringIO(), io.StringIO()
    run = partial(
        review.run_review, host=host, stdin=stdin, stdout=stdout, rendered_dir=RENDERED,
        site_path=SITE_PATH, now=lambda: NOW.timestamp(),
    )
    with (
        patch.object(review, "run_review", new=run),
        patch.object(agentsession.os, "getppid", return_value=703),
        patch.object(stdin, "isatty", return_value=terminals[0]),
        patch.object(stdout, "isatty", return_value=terminals[1]),
        redirect_stdout(stdout), redirect_stderr(stderr),
    ):
        status = main([*review.COMMAND_PATH.split(), "--reviewer", reviewer], host=host_without_units())
    return status, stdout.getvalue(), stderr.getvalue()


def block_ids(host: ReviewFake) -> list[str]:
    return re.findall(r"(?m)^# block (\S+)$", host.files.get(str(CANDIDATES), ""))


def logged_turn(
    rating: Row, evidence: list[Row] | None, *, at: datetime = NOW, row_id: int = 1, source: str = USER_SOURCE,
) -> Row:
    return {
        "message_id": rating["message_id"], "chat_id": rating["chat_id"], "at": at, "id": row_id,
        "source": source, "outcome": "complete", "trip_family": None, "evidence": evidence,
    }


class ReviewCases(unittest.TestCase):
    def setUp(self) -> None:
        self.host = ReviewFake(OLDEST)

    def success(self, inputs: str | io.StringIO, *, host: ReviewFake | None = None) -> str:
        io_host = self.host if host is None else host
        status, output, error = sit(io_host, inputs)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(io_host.lock_host.locks, {})
        return output

    def adopt(self, question: str = ADOPTED_QUESTION, *, prefix: str = "") -> tuple[str, str]:
        previous = block_ids(self.host)
        output = self.success(f"{prefix}e\n  {question}  \n\n")
        written = block_ids(self.host)
        self.assertEqual(written[:-1], previous)
        self.assertEqual(len(written), len(previous) + 1)
        block_id = written[-1]
        self.assertNotIn(block_id, previous)
        self.assertIn(block_id, self.host.ledger)
        self.assertEqual(self.host.rows[RATING]["review_block"], block_id)
        self.assertEqual(self.host.rows[RATING]["review"], "edited")
        self.assertIn(f"edited {RATING} (block written, 0 source IDs)", output)
        return block_id, output

    def test_only_the_oldest_turn_is_shown_until_the_reviewer_advances(self) -> None:
        self.host = ReviewFake(*TURNS)
        output = self.success("q\n")
        rated_at = sections.utc_time(OLDEST["created_at"])
        self.assertIn(f"Turn 1 of {len(TURNS)} | {OLDEST['thumb']} | down reason {OLDEST['reason']} | {rated_at} | {RATING}", output)
        self.assertIn(OLDEST["question"], output)
        self.assertIn(OLDEST["answer"], output)
        for row in (MIDDLE, NEWEST):
            self.assertNotIn(row["rating_id"], output)
            self.assertNotIn(row["question"], output)
        for row in TURNS:
            for key in ("rater_id", "chat_id", "message_id"):
                self.assertNotIn(row[key], output)
        self.assertIn(f"{len(TURNS)} without a verdict this sitting", output)
        self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records"])

    def test_skip_reject_quit_and_invalid_accept_choice(self) -> None:
        self.host = ReviewFake(*TURNS)
        output = self.success("a\ns\nr\nq\n")
        self.assertNotIn("accept", output.lower())
        self.assertEqual(output.count("Enter e to write a question, r to reject, s to skip, or q to quit."), 4)
        positions = [output.index(row["question"]) for row in (OLDEST, MIDDLE, NEWEST)]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(f"rejected {MIDDLE['rating_id']}", output)
        self.assertIn("1 rejected, 1 skipped, 2 without a verdict this sitting", output)
        self.assertEqual([row["review"] for row in self.host.rows.values() if row["review"] is not None], ["rejected"])
        self.assertNotIn(str(CANDIDATES), self.host.files)
        self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records", "verdict"])

    def test_adoption_strips_whitespace_and_joins_file_ledger_and_verdict(self) -> None:
        block_id, output = self.adopt()
        configured = site.load_site_text(SITE_TEXT).config
        assert configured is not None
        local_day = NOW.astimezone(ZoneInfo(configured.office.timezone)).date().isoformat()
        content = f"# reviewed {REVIEWER} {local_day}\n{ADOPTED_QUESTION}\n# block {block_id}\n"
        self.assertEqual(self.host.files[str(CANDIDATES)], content)
        self.assertEqual(self.host.ledger, {block_id: NOW.date().isoformat()})
        self.assertEqual(self.host.events, [("write_text", str(CANDIDATES), 0o600)])
        self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records", "ledger insert", "append", "verdict"])
        self.assertIn(content, output)
        self.assertIn("1 edited, 0 rejected, 0 skipped, 0 without a verdict this sitting, 1 blocks written", output)
        self.assertIn("0 without a verdict this sitting", self.success(""))

    def test_multiple_blocks_preserve_existing_bytes_and_each_have_one_ledger_id(self) -> None:
        self.host = ReviewFake(OLDEST, MIDDLE)
        existing = "# Fictitious existing file\r\n\r\n"
        self.host.put_candidates(existing)
        self.success(f"e\n{ADOPTED_QUESTION}\n\ne\n{REPLACEMENT_QUESTION}\n\n")
        contents = self.host.files[str(CANDIDATES)]
        self.assertTrue(contents.startswith(existing))
        self.assertTrue(contents.endswith("\n"))
        sections = contents[len(existing):].split("\n\n")
        self.assertEqual(len(sections), 2)
        self.assertEqual(len(set(block_ids(self.host))), 2)
        self.assertEqual(set(block_ids(self.host)), set(self.host.ledger))
        for row, block, question in zip((OLDEST, MIDDLE), sections, (ADOPTED_QUESTION, REPLACEMENT_QUESTION), strict=True):
            block_id, = re.findall(r"(?m)^# block (\S+)$", block)
            self.assertIn(f"\n{question}\n", block)
            self.assertEqual(self.host.rows[row["rating_id"]]["review_block"], block_id)

    def test_rejection_leaves_existing_file_unchanged_and_changed_content_reopens(self) -> None:
        for before_review in (False, True):
            with self.subTest(transaction_started_before_review=before_review):
                self.host = ReviewFake(OLDEST)
                existing = "# Fictitious existing candidates\n"
                self.host.put_candidates(existing)
                self.success("r\n")
                self.assertEqual(self.host.files[str(CANDIDATES)], existing)
                self.assertEqual(self.host.events, [])
                self.assertIn("0 without a verdict this sitting", self.success(""))
                row = self.host.rows[RATING]
                reviewed = datetime.fromisoformat(row["reviewed_at"])
                delta = timedelta(seconds=-1 if before_review else 1)
                row.update(content_changed_at=stamp(reviewed + delta), thumb="up")
                self.assertNotEqual(row["content_changed_at"], row["reviewed_content_at"])
                self.assertEqual(row["content_changed_at"] < row["reviewed_at"], before_review)
                output = self.success("s\n")
                self.assertIn(f"Previous review rejected on {reviewed.date().isoformat()} UTC.", output)
                self.assertIn("1 skipped, 1 without a verdict this sitting", output)

    def test_guard_leaves_changed_reviewed_and_withdrawn_rows_alone(self) -> None:
        for change in ("content", "review", "withdrawn"):
            with self.subTest(change=change):
                self.host = ReviewFake(OLDEST)
                concurrent: dict[str, Row] = {}

                def update(kind: str, observed: dict[str, Row]) -> None:
                    row = self.host.rows[RATING]
                    if kind == "withdrawn":
                        del self.host.rows[RATING]
                    elif kind == "content":
                        row.update(content_changed_at=stamp(NOW + timedelta(seconds=1)), thumb="up")
                    else:
                        row.update(review="rejected", reviewed_at=stamp(NOW), reviewed_content_at=row["content_changed_at"])
                    observed.update({key: value.copy() for key, value in self.host.rows.items()})

                self.host.before_verdict = partial(update, change, concurrent)
                output = self.success("r\n")
                self.assertEqual(self.host.rows, concurrent)
                self.assertIn(f"rejected for {RATING} was not recorded", output)
                self.assertIn("0 rejected", output)
                self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records", "verdict"])
                self.assertEqual(self.host.events, [])

    def test_guarded_adoption_retains_block_and_ledger_if_the_turn_changed(self) -> None:
        def capture_changes_turn() -> None:
            self.host.rows[RATING]["content_changed_at"] = stamp(NOW + timedelta(seconds=1))

        self.host.before_verdict = capture_changes_turn
        output = self.success(f"e\n{ADOPTED_QUESTION}\n\n")
        block_id, = block_ids(self.host)
        self.assertIsNone(self.host.rows[RATING]["review"])
        self.assertEqual(self.host.ledger, {block_id: NOW.date().isoformat()})
        self.assertIn("The block stays in the candidates file", output)
        self.assertIn("1 without a verdict this sitting, 1 blocks written", output)

        self.host.put_candidates(None)
        output = self.success("\ns\n")
        self.assertIn(NOW.date().isoformat(), output)
        self.assertIn("missing 1 adopted blocks", output)
        self.assertIn(OLDEST["question"], output)
        self.assertEqual(self.host.ledger, {})

    def test_write_failures_stop_at_the_failed_operation_and_keep_the_correct_state(self) -> None:
        for failed, expected_tail in (
            ("ledger insert", ["ledger insert"]),
            ("append", ["ledger insert", "append", "ledger remove"]),
            ("verdict", ["ledger insert", "append", "verdict"]),
        ):
            with self.subTest(failed=failed):
                self.host = ReviewFake(OLDEST, MIDDLE)
                if failed == "append":
                    self.host.append_error = OSError(DIAGNOSTIC)
                else:
                    self.host.failures[failed] = 43
                status, output, error = sit(self.host, f"e\n{ADOPTED_QUESTION}\n\nr\n")
                self.assertEqual(status, 1)
                self.assertNotIn(MIDDLE["question"], output)
                self.assertNotIn(DIAGNOSTIC, error)
                self.assertNotIn(OLDEST["question"], error)
                self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records", *expected_tail])
                self.assertEqual(self.host.rows[RATING], OLDEST)
                self.assertEqual(self.host.lock_host.locks, {})
                if failed == "verdict":
                    block_id, = block_ids(self.host)
                    self.assertEqual(self.host.ledger, {block_id: NOW.date().isoformat()})
                    self.assertIn("The block was written and the turn still waits", error)
                else:
                    self.assertEqual(self.host.ledger, {})
                    self.assertNotIn(str(CANDIDATES), self.host.files)
                    self.assertEqual(self.host.events, [])
                if failed == "append":
                    self.assertIn(str(CANDIDATES), error)
                    self.assertIn("Check write access", error)
                else:
                    self.assertIn("exit code 43", error)
                    self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), error)

    def test_restore_reopens_adoption_and_writes_a_distinct_block(self) -> None:
        for restore in ("split backup", "point in time", "no file"):
            with self.subTest(restore=restore):
                self.host = ReviewFake(OLDEST)
                old_file = None if restore == "no file" else f"# Fictitious file before {restore}\n"
                self.host.put_candidates(old_file)
                older_row = self.host.rows[RATING].copy()
                old_block, _ = self.adopt()
                later_row = self.host.rows[RATING].copy()
                later_ledger = self.host.ledger.copy()

                self.host.put_candidates(old_file)
                if restore == "point in time":
                    self.host.rows[RATING] = older_row
                    self.host.ledger.clear()
                    self.host.rows[RATING] = later_row
                    self.host.ledger.update(later_ledger)
                new_block, output = self.adopt(REPLACEMENT_QUESTION, prefix="\n")

                self.assertNotEqual(old_block, new_block)
                self.assertNotIn(old_block, self.host.ledger)
                self.assertIn("missing 1 adopted blocks", output)
                self.assertIn("The adopted question is missing from the candidates file", output)
                self.assertIn("Previous review edited", output)
                self.assertIn(REPLACEMENT_QUESTION, self.host.files[str(CANDIDATES)])
                self.assertNotIn(ADOPTED_QUESTION, self.host.files[str(CANDIDATES)])
                self.assertIn("0 without a verdict this sitting", self.success(""))

    def test_lost_adoption_is_named_after_rereview_or_withdrawal_without_reopening(self) -> None:
        for withdrawn in (False, True):
            with self.subTest(withdrawn=withdrawn):
                self.host = ReviewFake(OLDEST)
                block_id, _ = self.adopt()
                if withdrawn:
                    del self.host.rows[RATING]
                else:
                    self.host.rows[RATING]["content_changed_at"] = stamp(NOW + timedelta(seconds=1))
                    self.success("r\n")
                    self.assertIsNone(self.host.rows[RATING]["review_block"])
                adopted_on = self.host.ledger[block_id]
                self.host.put_candidates(None)
                output = self.success("\n")
                self.assertIn("missing 1 adopted blocks", output)
                self.assertIn(f"{adopted_on} (1)", output)
                for cause in ("stopped before writing", "restored from an older", "removed a block by hand"):
                    self.assertIn(cause, output)
                self.assertIn("kept only in the file", output)
                self.assertNotIn(RATING, output)
                self.assertIn("0 without a verdict this sitting", output)
                self.assertEqual(self.host.ledger, {})
                self.assertNotIn("adopted blocks", self.success(""))

    def test_taken_block_counts_as_held_and_hand_deleted_block_is_named_once(self) -> None:
        block_id, _ = self.adopt()
        taken = self.host.files[str(CANDIDATES)].replace("# reviewed ", "# taken ", 1)
        self.host.put_candidates(taken)
        output = self.success("")
        self.assertIn("0 without a verdict this sitting", output)
        self.assertNotIn("adopted blocks", output)
        self.assertIn(block_id, self.host.ledger)

        self.host.put_candidates("")
        output = self.success("\ns\n")
        self.assertIn("missing 1 adopted blocks", output)
        self.assertIn("The adopted question is missing from the candidates file", output)
        self.assertNotIn(block_id, self.host.ledger)
        output = self.success("q\n")
        self.assertNotIn("adopted blocks", output)
        self.assertIn("The adopted question is missing from the candidates file", output)

    def test_eof_and_interrupt_leave_missing_blocks_unacknowledged(self) -> None:
        block_id, _ = self.adopt()
        self.host.put_candidates(None)
        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt):
                stdin = io.StringIO()
                with patch.object(stdin, "readline", side_effect=KeyboardInterrupt) if interrupt else nullcontext():
                    self.host.operations.clear()
                    output = self.success(stdin)
                self.assertIn("Press Enter to acknowledge the missing blocks", output)
                self.assertIn("1 without a verdict this sitting", output)
                self.assertNotIn(OLDEST["question"], output)
                self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records"])
                self.assertIn(block_id, self.host.ledger)

    def test_interrupt_during_append_refuses_and_leaves_the_ledger_entry_visible(self) -> None:
        self.host.append_error = KeyboardInterrupt()
        status, output, error = sit(self.host, f"e\n{ADOPTED_QUESTION}\n\n")
        self.assertEqual(status, 1)
        self.assertIn("interrupted after the block's ledger row", error)
        self.assertNotIn("Review summary", output)
        self.assertEqual(self.host.lock_host.locks, {})
        self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records", "ledger insert", "append"])
        self.assertEqual(len(self.host.ledger), 1)
        self.assertEqual(self.host.rows[RATING], OLDEST)
        self.assertNotIn(str(CANDIDATES), self.host.files)

    def test_interrupt_during_the_ledger_write_refuses_before_any_append_or_verdict(self) -> None:
        with patch.object(keptreview, "record_adopted_block", side_effect=KeyboardInterrupt):
            status, output, error = sit(self.host, f"e\n{ADOPTED_QUESTION}\n\n")
        self.assertEqual(status, 1)
        self.assertIn("while the block's ledger row was being written, before its append and before any verdict", error)
        self.assertNotIn("Review summary", output)
        self.assertNotIn(str(CANDIDATES), self.host.files)
        self.assertEqual(self.host.rows[RATING], OLDEST)
        self.assertNotIn("verdict", self.host.operations)

    def test_interrupt_between_append_and_verdict_refuses_naming_the_written_block(self) -> None:
        def interrupt() -> None:
            raise KeyboardInterrupt

        self.host.before_verdict = interrupt
        status, output, error = sit(self.host, f"e\n{ADOPTED_QUESTION}\n\n")
        self.assertEqual(status, 1)
        self.assertIn("after the block was written to the candidates file", error)
        self.assertNotIn("Review summary", output)
        self.assertEqual(len(block_ids(self.host)), 1)
        self.assertEqual(list(self.host.ledger), block_ids(self.host))
        self.assertEqual(self.host.rows[RATING], OLDEST)

    def test_interrupt_while_recording_a_rejection_refuses(self) -> None:
        def interrupt() -> None:
            raise KeyboardInterrupt

        self.host.before_verdict = interrupt
        status, output, error = sit(self.host, "r\n")
        self.assertEqual(status, 1)
        self.assertIn("while the verdict was being recorded", error)
        self.assertNotIn("Review summary", output)
        self.assertNotIn(str(CANDIDATES), self.host.files)

    def test_a_withdrawn_turn_is_counted_without_a_verdict(self) -> None:
        def withdraw() -> None:
            self.host.rows.pop(RATING)

        self.host.before_verdict = withdraw
        output = self.success("r\n")
        self.assertIn("rejected for", output)
        self.assertIn("0 rejected, 0 skipped, 1 without a verdict this sitting", output)

    def test_a_line_copied_from_the_display_is_refused_as_verbatim(self) -> None:
        stored = "FICTITIOUS_REVIEW_CRLF first line\r\nFICTITIOUS_REVIEW_CRLF second\rthird\tfourth"
        shown = candidatesfile.display_text(stored, multiline=True)
        for copied in shown.split("\n"):
            with self.subTest(copied=copied):
                self.assertEqual(
                    candidatesfile.check_question(copied.replace("\t", " "), question=stored, answer=None),
                    "Write the question in your own words.",
                )

    def test_line_check_refuses_empty_controls_markers_and_verbatim_text(self) -> None:
        question, answer = OLDEST["question"], OLDEST["answer"]
        self.assertIsNotNone(candidatesfile.check_question("", question=question, answer=answer))
        invalid = (
            "   ", "Fictitious control \x1b[31m", "  # Fictitious marker",
            "  ".join(question.swapcase().split()),
            question.splitlines()[-1].lower(), answer.splitlines()[0].lower(),
        )
        output = self.success("\n".join(("e", *invalid, ADOPTED_QUESTION, "b", "e", "", "q", "")))
        for reason in (
            "at least one non-whitespace character", "without control characters", "other than #",
        ):
            self.assertIn(reason, output)
        self.assertEqual(output.count("Write the question in your own words."), 3)
        self.assertIn("Press Enter to write the block or b to go back", output)
        self.assertNotIn("Fictitious control", output)
        self.assertNotIn("Fictitious marker", output)
        self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records"])
        self.assertEqual(self.host.rows[RATING], OLDEST)

    def test_turn_text_stays_inside_display_and_out_of_repr_and_the_file(self) -> None:
        with patch.object(keptreview, "write_verdict", wraps=keptreview.write_verdict) as verdict:
            _, output = self.adopt()
        turn = verdict.call_args.args[2]
        display = f"Question\n{OLDEST['question']}\nAnswer\n{OLDEST['answer']}\n"
        self.assertIn(display, output)
        outside = output.replace(display, "", 1)
        for text in (OLDEST["question"], OLDEST["answer"]):
            for line in text.splitlines():
                self.assertNotIn(line, outside)
                self.assertNotIn(line, repr(turn))
                self.assertNotIn(line, self.host.files[str(CANDIDATES)])
                self.assertNotIn(line, repr(self.host.run_calls))
        self.assertEqual(repr(turn), "WaitingTurn")

    def test_control_characters_are_replaced_without_losing_newlines_or_tabs(self) -> None:
        sentinel = "FICTITIOUS_REVIEW_CONTROL"
        self.host.rows[RATING]["question"] = f"{sentinel}\x1b[2J\r\x08\x7f\u0085\u2028\u202e\n\t{sentinel}"
        self.host.rows[RATING]["answer"] = None
        output = self.success("q\n")
        visible = "\ufffd"
        self.assertIn(f"Question\n{sentinel}{visible}[2J{visible * 6}\n\t{sentinel}\nAnswer\n(absent)\n", output)
        for control in "\x1b\r\x08\x7f\u0085\u2028\u202e":
            self.assertNotIn(control, output)

    def test_unexpected_exception_reports_only_its_class_and_releases_the_lock(self) -> None:
        def fail() -> None:
            raise RuntimeError(DIAGNOSTIC)

        self.host.before_verdict = fail
        status, output, error = sit(self.host, "r\n")
        self.assertEqual(status, 1)
        self.assertIn(OLDEST["question"], output)
        self.assertIn("internal error: RuntimeError", error)
        self.assertNotIn("Traceback", error)
        self.assertNotIn(DIAGNOSTIC, error)
        self.assertNotIn(OLDEST["question"], error)
        self.assertNotIn(OLDEST["answer"], error)
        self.assertEqual(self.host.lock_host.locks, {})

    def test_queue_uses_one_stdin_binding_for_the_file_ids(self) -> None:
        present = ["fictitious-file-id-a", "fictitious-file-id-b"]
        self.host.put_candidates("".join(f"# block {block_id}\n" for block_id in reversed(present)))
        self.success("q\n")
        argv, script = self.host.run_calls[0]
        assert script is not None
        statement, binding, execute = script.rstrip("\n").rsplit("\n", 2)
        self.assertEqual(argv[argv.index("-U") + 1], keptturns.KEEPER_ROLE)
        self.assertEqual(argv[argv.index("-d") + 1], keptturns.KEEPER_DATABASE)
        self.assertEqual(argv[-2:], ("-f", "-"))
        self.assertEqual(execute, "\\g")
        self.assertEqual(statement.count("$1"), 1)
        self.assertEqual(script.count("\\bind "), 1)
        self.assertEqual(json.loads(binding[7:-1]), present)
        for value in (*present, RATING, OLDEST["question"], OLDEST["answer"]):
            self.assertNotIn(value, statement)
            self.assertNotIn(value, argv)
        self.assertNotIn("rater", statement)

    def test_unreadable_rows_are_counted_without_quoting_them(self) -> None:
        bad_text = "FICTITIOUS_REVIEW_UNREADABLE"
        self.host.extra_queue_output = f"{bad_text}\n" + json_lines([
            dict(OLDEST, thumb="sideways", answer=bad_text, wait_reason="never_reviewed"),
            dict(OLDEST, review="unsupported", answer=bad_text, wait_reason="never_reviewed"),
        ])
        output = self.success("q\n")
        self.assertEqual(output.count("Turn 1 of 1"), 1)
        self.assertIn("3 unreadable rows", output)
        self.assertNotIn(bad_text, output)

    def test_read_problems_refuse_before_the_first_turn_is_shown(self) -> None:
        for expected in (["queue"], ["queue", "missing blocks"], ["queue", "missing blocks", "turn records"]):
            failed = expected[-1]
            with self.subTest(failed=failed):
                self.host = ReviewFake(OLDEST)
                self.host.failures[failed] = OSError(DIAGNOSTIC)
                status, output, error = sit(self.host, "r\n")
                self.assertEqual((status, output), (1, ""))
                self.assertIn("command could not run", error)
                self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), error)
                self.assertNotIn(DIAGNOSTIC, error)
                self.assertEqual(self.host.operations, expected)
                self.assertEqual(self.host.events, [])
                self.assertEqual(self.host.lock_host.locks, {})

    def test_read_problem_log_read_in_both_forms(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.host = ReviewFake(OLDEST)
                self.host.failures["queue"] = OSError(DIAGNOSTIC)
                status, output, error = sit(self.host, "r\n")
                self.assertEqual((status, output), (1, ""))
                fix = error.rpartition("Fix: ")[2].strip()
                self.assertTrue(fix.startswith("Run ") and fix.endswith(", then retry."), error)
                read = fix.removeprefix("Run ").removesuffix(", then retry.")
                assert_logs_fix(self, read, (keptturns.POSTGRES_SERVICE,), PRODUCTION_STACK)

    def test_keeper_writes_newest_record_sources_in_evidence_order(self) -> None:
        self.host = ReviewFake(MIDDLE)
        first, second = "fictitious-chunk-z", "fictitious-chunk-a"
        older_id = "fictitious-chunk-older"
        private_text = "FICTITIOUS_EVIDENCE_PAYLOAD_SENTINEL"
        self.host.turn_log.extend([
            logged_turn(MIDDLE, [{"chunk_id": first, "text": private_text}, {"chunk_id": None},
                                {"chunk_id": second}, {"chunk_id": first}], row_id=3, source=EVAL_SOURCE),
            logged_turn(MIDDLE, [{"chunk_id": older_id}], at=NOW - timedelta(seconds=1), row_id=4),
            logged_turn(MIDDLE, [{"chunk_id": "fictitious-chunk-tied"}], row_id=2),
        ])

        output = self.success(f"e\n{ADOPTED_QUESTION}\n\n")
        block_id, = block_ids(self.host)
        expected_line = f"# sources {first} {second}"
        self.assertTrue(self.host.files[str(CANDIDATES)].endswith(f"# block {block_id}\n{expected_line}\n"))
        self.assertIn(expected_line, output)
        self.assertIn("The turn record holds 2 source IDs.", output)
        self.assertIn(f"edited {MIDDLE['rating_id']} (block written, 2 source IDs)", output)
        self.assertIn("keepers without sources (0 no turn record, 0 no evidence)", output)
        for text in (older_id, "fictitious-chunk-tied", private_text, MIDDLE["message_id"], MIDDLE["chat_id"]):
            self.assertNotIn(text, output)
            self.assertNotIn(text, self.host.files[str(CANDIDATES)])

    def test_keepers_without_sources_distinguish_absent_record_from_absent_evidence(self) -> None:
        self.host = ReviewFake(MIDDLE, NEWEST)
        self.host.turn_log.append(logged_turn(NEWEST, None))

        output = self.success(f"e\n{ADOPTED_QUESTION}\n\ne\n{REPLACEMENT_QUESTION}\n\n")
        self.assertNotIn("# sources", self.host.files[str(CANDIDATES)])
        self.assertEqual(len(block_ids(self.host)), 2)
        self.assertIn("No turn record for this rating.", output)
        self.assertIn("The turn record holds no evidence.", output)
        self.assertEqual(output.count("block written, 0 source IDs"), 2)
        self.assertIn("keepers without sources (1 no turn record, 1 no evidence)", output)

    def test_down_rating_has_no_sources_even_with_a_matching_record(self) -> None:
        self.host.turn_log.append(logged_turn(OLDEST, [{"chunk_id": "fictitious-down-source"}]))
        _, output = self.adopt()
        self.assertNotIn("# sources", self.host.files[str(CANDIDATES)])
        self.assertNotIn("The turn record holds", output)
        self.assertNotIn("guardrail refusal", output)
        self.assertNotIn("No turn record for this rating.", output)
        self.assertIn("keepers without sources (0 no turn record, 0 no evidence)", output)

    def test_down_rating_displays_refusal_family_under_the_header_and_keeps_it_out_of_the_file(self) -> None:
        family = next(iter(REFUSAL_BY_FAMILY))
        self.host.turn_log.append(dict(logged_turn(OLDEST, None), outcome=turnjoin.TRIPPED_OUTCOME, trip_family=family))
        previous_review = stamp(NOW - timedelta(days=1))
        self.host.rows[RATING].update(review="rejected", reviewed_at=previous_review, reviewed_content_at=previous_review)

        _, output = self.adopt()
        header, label, previous, *_ = output.splitlines()
        self.assertTrue(header.startswith("Turn 1 of 1 | down |"))
        self.assertEqual(label, f"The turn record shows a guardrail refusal, family {family}.")
        self.assertTrue(previous.startswith("Previous review rejected on "))
        self.assertEqual(output.count(family), 1)
        self.assertNotIn(family, self.host.files[str(CANDIDATES)])

    def test_down_rating_without_a_joined_record_displays_the_missing_record_line(self) -> None:
        output = self.success("q\n")
        self.assertIn("No turn record for this rating.", output)
        self.assertNotIn("guardrail refusal", output)
        self.assertIn("keepers without sources (0 no turn record, 0 no evidence)", output)

    def test_up_rating_with_a_tripped_record_displays_sources_without_the_refusal_line(self) -> None:
        self.host = ReviewFake(MIDDLE)
        family = next(iter(REFUSAL_BY_FAMILY))
        chunk_id = "fictitious-up-source"
        self.host.turn_log.append(dict(
            logged_turn(MIDDLE, [{"chunk_id": chunk_id}]), outcome=turnjoin.TRIPPED_OUTCOME, trip_family=family,
        ))

        output = self.success(f"e\n{ADOPTED_QUESTION}\n\n")
        self.assertIn("The turn record holds 1 source IDs.", output)
        self.assertNotIn("guardrail refusal", output)
        self.assertNotIn(family, output)
        self.assertIn(f"# sources {chunk_id}\n", self.host.files[str(CANDIDATES)])

    def test_mismatched_chat_does_not_supply_sources_from_an_older_record(self) -> None:
        self.host = ReviewFake(MIDDLE)
        evidence = [{"chunk_id": "fictitious-other-chat-source"}]
        self.host.turn_log.extend([
            logged_turn(MIDDLE, evidence, at=NOW - timedelta(seconds=1)),
            dict(logged_turn(MIDDLE, evidence), chat_id="fictitious-other-chat"),
        ])

        output = self.success(f"e\n{ADOPTED_QUESTION}\n\n")
        self.assertIn("No turn record for this rating.", output)
        self.assertIn("keepers without sources (1 no turn record, 0 no evidence)", output)
        self.assertNotIn("# sources", self.host.files[str(CANDIDATES)])
        self.assertNotIn("fictitious-other-chat", output)

    def test_join_projects_only_record_fields_as_the_metrics_role(self) -> None:
        self.success("q\n")
        argv, script = self.host.run_calls[-1]
        assert script is not None
        binding, _, statement = script.partition("\n")
        self.assertEqual(json.loads(binding.removeprefix("\\set v_ids '").removesuffix("'")), [OLDEST["message_id"]])
        self.assertNotIn(OLDEST["message_id"], statement)
        self.assertEqual(argv[argv.index("-U") + 1], sections.METRICS_ROLE)
        selected = re.search(r"SELECT DISTINCT ON \(message_id\) (.+)\n +FROM public\.turn_log", statement)
        assert selected is not None
        self.assertEqual(selected[1].split(", "), ["message_id", "chat_id", "outcome", "trip_family", "evidence"])
        self.assertEqual(
            re.findall(r"'([a-z_]+)',", statement),
            ["message_id", "chat_id", "outcome", "trip_family", "chunk_ids"],
        )
        self.assertNotRegex(statement, r"\b(answer|question|source|text_content)\b")

    def test_unreadable_turn_records_cause_one_refusal_before_display(self) -> None:
        unsafe = "FICTITIOUS_JOIN_VALUE with spaces"
        row = {
            "message_id": OLDEST["message_id"], "chat_id": OLDEST["chat_id"],
            "outcome": "complete", "trip_family": None, "chunk_ids": [],
        }
        invalid = [
            dict(row, **{field: value}) for field, value in (
                ("message_id", "fictitious-unrequested-message"), ("message_id", unsafe), ("chat_id", unsafe),
                ("outcome", unsafe), ("trip_family", unsafe), ("chunk_ids", [unsafe]), ("chunk_ids", None),
            )
        ]
        self.host.extra_turn_record_output = json_lines([row, row, *invalid])
        status, output, error = sit(self.host, "r\n")
        self.assertEqual((status, output), (1, ""))
        self.assertEqual(len(error.splitlines()), 1)
        self.assertIn(f"{1 + len(invalid)} unreadable turn record rows", error)
        self.assertNotIn(unsafe, error)
        self.assertEqual(self.host.operations, ["queue", "missing blocks", "turn records"])
        self.assertEqual(self.host.lock_host.locks, {})


class TurnJoinCases(unittest.TestCase):
    def test_refusal_reading_distinguishes_missing_named_and_unnamed_records(self) -> None:
        outcomes = get_args(Outcome)
        self.assertIn(turnjoin.TRIPPED_OUTCOME, outcomes)
        self.assertNotIn(turnjoin.UNNAMED_FAMILY, REFUSAL_BY_FAMILY)
        self.assertNotIn(turnjoin.UNLISTED_FAMILY, REFUSAL_BY_FAMILY)
        self.assertEqual(turnjoin.read_refusal(None), turnjoin.RefusalReading(False, None))

        message, chat = OLDEST["message_id"], OLDEST["chat_id"]
        family = next(iter(REFUSAL_BY_FAMILY))
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                record = turnjoin.TurnRecord(message, chat, outcome, family, ())
                expected = family if outcome == "tripped" else None
                self.assertEqual(turnjoin.read_refusal(record), turnjoin.RefusalReading(True, expected))

        no_family = turnjoin.TurnRecord(message, chat, turnjoin.TRIPPED_OUTCOME, None, ())
        self.assertEqual(turnjoin.read_refusal(no_family), turnjoin.RefusalReading(True, "unnamed"))

    def test_unlisted_family_is_replaced_even_when_the_turn_did_not_trip(self) -> None:
        family = "fictitiousfamily"
        self.assertNotIn(family, REFUSAL_BY_FAMILY)
        message = OLDEST["message_id"]
        for outcome in get_args(Outcome):
            with self.subTest(outcome=outcome):
                host = ReviewFake()
                host.turn_log.append(dict(logged_turn(OLDEST, []), outcome=outcome, trip_family=family))
                host.lock_host.locks[LOCK.path] = "fictitious reader lock"
                records = turnjoin.read_records(host, RENDERED, [message])
                assert not isinstance(records, report.Problem)
                record = records[message]
                self.assertEqual(record.trip_family, "unlisted")
                self.assertNotIn(family, repr(record))
                expected = "unlisted" if outcome == turnjoin.TRIPPED_OUTCOME else None
                self.assertEqual(turnjoin.read_refusal(record), turnjoin.RefusalReading(True, expected))

    def test_batches_ids_in_one_call_and_retains_tripped_outcome_and_family(self) -> None:
        host = ReviewFake()
        ids = [f"fictitious-batched-message-{number:04}" for number in range(BATCH_SIZE + 1)]
        host.turn_log.append(dict(logged_turn(OLDEST, []), message_id=ids[-1], outcome="tripped", trip_family="deadline"))
        host.lock_host.locks[LOCK.path] = "fictitious reader lock"
        result = turnjoin.read_records(host, RENDERED, [ids[-1], *reversed(ids)])
        self.assertEqual(result, {ids[-1]: turnjoin.TurnRecord(ids[-1], OLDEST["chat_id"], "tripped", "deadline", ())})
        (_, script), = host.run_calls
        assert script is not None
        batches = re.findall(r"(?m)^\\set v_ids '([^']+)'$", script)
        self.assertEqual([json.loads(batch) for batch in batches], [ids[:BATCH_SIZE], ids[BATCH_SIZE:]])
        self.assertEqual(script.count("FROM public.turn_log"), len(batches))

    def test_empty_or_invalid_requested_ids_do_not_reach_psql(self) -> None:
        host = ReviewFake()
        self.assertEqual(turnjoin.read_records(host, RENDERED, ()), {})
        unsafe = "FICTITIOUS_MESSAGE_ID with spaces"
        for invalid in (unsafe, "fictitious-overlong-id" * 20):
            with self.subTest(invalid=invalid):
                result = turnjoin.read_records(host, RENDERED, (OLDEST["message_id"], invalid))
                self.assertIsInstance(result, report.Problem)
                self.assertNotIn(invalid, repr(result))
        self.assertEqual(host.run_calls, [])

    def test_matching_requires_message_id_and_accepts_one_absent_chat_id(self) -> None:
        message, chat = OLDEST["message_id"], OLDEST["chat_id"]
        for stored_chat in (chat, None):
            with self.subTest(stored_chat=stored_chat):
                record = turnjoin.TurnRecord(message, stored_chat, "complete", None, ())
                records = {message: record}
                self.assertIsNone(turnjoin.match_record(records, None, chat))
                self.assertIsNone(turnjoin.match_record(records, MIDDLE["message_id"], chat))
                self.assertIs(turnjoin.match_record(records, message, None), record)
                self.assertIs(turnjoin.match_record(records, message, chat), record)


class ReviewPreconditions(unittest.TestCase):
    def refuses(
        self, host: ReviewFake, expected: str, *, reads: list[str],
        reviewer: str = REVIEWER, terminals: tuple[bool, bool] = (True, True), held: bool = False,
    ) -> str:
        files, nodes, locks = host.files.copy(), host.nodes.copy(), host.lock_host.locks.copy()
        stdin = io.StringIO(f"e\n{ADOPTED_QUESTION}\n\n")
        status, output, error = sit(host, stdin, reviewer=reviewer, terminals=terminals)
        self.assertEqual((status, output, stdin.tell()), (1, "", 0))
        self.assertIn(expected, error)
        self.assertIn("Fix:", error)
        self.assertEqual(len(error.splitlines()), 1)
        self.assertEqual(host.reads, reads)
        self.assertEqual(host.run_calls, [])
        self.assertEqual(host.operations, [])
        self.assertEqual(host.events, [])
        self.assertEqual(host.files, files)
        self.assertEqual(host.nodes, nodes)
        self.assertEqual(host.lock_host.locks, locks)
        self.assertEqual(host.lock_host.take_calls, [LOCK.path] if held else [])
        return error

    def test_root_and_both_terminal_checks_precede_all_reads(self) -> None:
        self.refuses(ReviewFake(OLDEST, euid=123), "root is required", reads=[], terminals=(False, False))
        for terminals in ((False, True), (True, False)):
            with self.subTest(terminals=terminals):
                self.refuses(ReviewFake(OLDEST), "outside any agent session", reads=[], terminals=terminals)

    def test_both_agent_harnesses_refuse_through_sudo_before_the_site(self) -> None:
        for harness in sorted(agentsession.HARNESS_NAMES):
            with self.subTest(harness=harness):
                host = ReviewFake(OLDEST)
                host.files[GRANDPARENT_STAT] = f"701 ({harness}) S 1 0 0\n"
                self.refuses(host, "cannot run from an agent session", reads=[PARENT_STAT, GRANDPARENT_STAT])

    def test_bad_role_and_site_findings_refuse_before_candidates_are_read(self) -> None:
        ancestry = [PARENT_STAT, GRANDPARENT_STAT, ROOT_STAT]
        error = self.refuses(ReviewFake(OLDEST), "the reviewer role ID is invalid", reads=ancestry, reviewer="<role-id>")
        self.assertIn("such as CSA-1", error)
        host = ReviewFake(OLDEST)
        host.files[str(SITE_PATH)] = "office: {timezone: Fictitious/Invalid}\n"
        findings = site.load_site_text(host.files[str(SITE_PATH)]).errors
        error = self.refuses(host, "Correct the site file, then retry.", reads=[*ancestry, str(SITE_PATH)])
        self.assertIn(report.one_line(site.render_errors(findings)), error)

    def test_invalid_candidates_paths_refuse_before_contents_are_read(self) -> None:
        ancestry_and_site = [PARENT_STAT, GRANDPARENT_STAT, ROOT_STAT, str(SITE_PATH)]
        for problem in ("good link", "dangling link", "wrong owner", "wrong mode", "not a file", "missing parent"):
            with self.subTest(problem=problem):
                host = ReviewFake(OLDEST)
                key = str(CANDIDATES)
                if problem in {"good link", "dangling link"}:
                    target = str(CANDIDATES.with_name("fictitious-link-target"))
                    host.links[key] = target
                    host.nodes[key] = (stat.S_IFLNK | 0o777, 0)
                    if problem == "good link":
                        host.nodes[target] = (stat.S_IFREG | 0o600, 0)
                        host.files[target] = candidatesfile.format_block(
                            REVIEWER, NOW.date(), ADOPTED_QUESTION, "fictitious-linked-block",
                        )
                    expected = "Remove the link"
                elif problem == "not a file":
                    host.nodes[key] = (stat.S_IFDIR | 0o700, 0)
                    expected = "not a regular file"
                elif problem == "missing parent":
                    del host.nodes[str(CANDIDATES.parent)]
                    expected = report.apply_fix()
                else:
                    host.put_candidates("", uid=123 if problem == "wrong owner" else 0,
                                        mode=0o644 if problem == "wrong mode" else 0o600)
                    expected = f"sudo chown root {key} and sudo chmod 0600 {key}"
                self.refuses(host, expected, reads=ancestry_and_site)

    def test_held_review_lock_refuses_without_reading_the_file_or_releasing_the_holder(self) -> None:
        for pid in (os.getpid(), os.getpid() + 1000):
            with self.subTest(same_process=pid == os.getpid()):
                host = ReviewFake(OLDEST)
                holder = backuplock.Record(review.COMMAND_PATH, pid, NOW)
                host.lock_host.locks[LOCK.path] = holder.to_json()
                expected = LOCK.wait_fix if pid == os.getpid() else f"(pid {pid})"
                self.refuses(host, expected, reads=[PARENT_STAT, GRANDPARENT_STAT, ROOT_STAT, str(SITE_PATH)], held=True)

    def test_candidates_path_is_under_the_site_directory_and_outside_checkouts(self) -> None:
        self.assertTrue(CANDIDATES.is_absolute())
        self.assertTrue(CANDIDATES.is_relative_to(SITE_PATH.parent))
        for other in (ROOT, INSTALL_HOME, Path("/root/candidates")):
            self.assertFalse(CANDIDATES.is_relative_to(other))
