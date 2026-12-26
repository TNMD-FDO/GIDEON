"""Capture rated turns over an invented frontend read and a fake Postgres writer."""

import io
import json
import re
import subprocess
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from test_render_consumers import inputs
from test_stores import FakeHost

from gideon.host import keptturns, owuifeedbackshapes, sessionhook, stack, stores
from gideon.host.render import owui
from gideon.host.render.compose import service_blocks
from gideon.host.report import Problem

FIXTURE = (Path(__file__).parent / "fixtures/frontend/kept-turns.jsonl").read_text(encoding="utf-8")
CLOCK, UP, DOWN, BOOLEAN, MARKER, ABSENT, ORPHAN, RECENT = (
    json.loads(line) for line in FIXTURE.splitlines()
)
BOUNDARY = UP["updated_at"]
READ_SECOND = CLOCK[owuifeedbackshapes.READ_SECOND_KEY]
RELEASE_BEFORE = READ_SECOND - keptturns.UNREADABLE_HOLD_SECONDS
OLD_MARKER = dict(MARKER, id="fictional-old-marker", updated_at=RELEASE_BEFORE - 1)
RENDERED = Path("/fictional/rendered")
DIAGNOSTIC = f"{UP['question']}\n{UP['answer']}"


def read_lines(*rows: object, read_second: int = READ_SECOND) -> str:
    clock = {owuifeedbackshapes.READ_SECOND_KEY: read_second}
    return "".join(f"{json.dumps(row)}\n" for row in (clock, *rows))


class CaptureHost(FakeHost):
    """Answer the read and record the writes that the fake database commits."""

    def __init__(self, source: str = FIXTURE) -> None:
        super().__init__(self._respond, {})
        self.source = source
        self.read_failure: OSError | int | None = None
        self.write_replies: dict[int, tuple[int, str, str]] = {}
        self.scripts: list[str] = []
        self.rows: dict[str, dict[str, Any]] = {}

    def _respond(self, argv: tuple[str, ...], script: str | None) -> subprocess.CompletedProcess[str]:
        if argv == self._argv(keptturns.SUPERUSER, keptturns.FRONTEND_DATABASE):
            if isinstance(self.read_failure, OSError):
                raise self.read_failure
            return subprocess.CompletedProcess(argv, self.read_failure or 0, self.source, DIAGNOSTIC)

        assert argv == self._argv(
            keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction", "-F", "|",
        )
        assert script is not None
        self.scripts.append(script)
        reply = self.write_replies.get(len(self.scripts))
        if reply is not None:
            return subprocess.CompletedProcess(argv, *reply)

        outcomes = [f"{row['rating_id']}|{self._commit(row)}\n" for row in self.payload(script)]
        return subprocess.CompletedProcess(argv, 0, "".join(outcomes), "")

    @staticmethod
    def _argv(role: str, database: str, *flags: str) -> tuple[str, ...]:
        return tuple(stack.exec_argv(
            RENDERED, keptturns.POSTGRES_SERVICE, "psql",
            "-X", "-q", "-U", role, "-d", database, "-v", "ON_ERROR_STOP=1", "-tA", *flags, "-f", "-",
        ))

    @staticmethod
    def payload(script: str) -> list[dict[str, Any]]:
        _, bind, execute = script.rstrip("\n").rsplit("\n", 2)
        assert bind.startswith("\\bind '") and bind.endswith("'") and execute == "\\g"
        return json.loads(re.sub(r"\\\\|''", lambda match: match[0][0], bind[7:-1]))

    def _commit(self, row: dict[str, Any]) -> str:
        rating_id = row["rating_id"]
        stored = self.rows.get(rating_id)
        if stored is None:
            self.rows[rating_id] = row
            return "new"
        if row["updated_at"] < stored["updated_at"]:
            return "stale"
        content = {key: row[key] for key in ("thumb", "reason", "question", "answer")}
        changed = any(stored[key] != incoming for key, incoming in content.items())
        stored.update(content, updated_at=row["updated_at"])
        return "changed" if changed else "unchanged"


def _fixture_swept_chats(chat_ids: frozenset[str]) -> frozenset[str]:
    return chat_ids & {ORPHAN["chat_id"]}


def _capture(
    host: CaptureHost,
    *,
    boundary: int = BOUNDARY,
    read_swept_chats: Callable[[frozenset[str]], frozenset[str] | Problem] = _fixture_swept_chats,
) -> keptturns.CaptureResult:
    return keptturns.capture(
        host, RENDERED, boundary=boundary, read_swept_chats=read_swept_chats,
    )


class Capture(unittest.TestCase):
    def assert_problem(self, result: keptturns.CaptureResult, message: str) -> None:
        problem = result.problem
        assert problem is not None
        self.assertEqual(problem.problem, message)
        self.assertEqual(problem.fix, f"Run {stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE)}, then retry.")

    def test_copies_fixture_rows_and_confirms_only_settled_ratings(self) -> None:
        host = CaptureHost()
        result = _capture(host)

        uncopied = frozenset(row["id"] for row in (BOOLEAN, ABSENT))
        self.assertEqual(result, keptturns.CaptureResult(
            read=7, new=4, unreadable=1, uncopied=len(uncopied), uncopied_ids=uncopied,
            released=0, released_stamps={},
            confirmed={row["id"]: row["updated_at"] for row in (UP, DOWN, BOOLEAN, ABSENT, ORPHAN)},
            seen=frozenset(row["id"] for row in (UP, DOWN, BOOLEAN, MARKER, ABSENT, ORPHAN, RECENT)),
            unrated=frozenset({BOOLEAN["id"]}), complete=True, swept_chats=frozenset({ORPHAN["chat_id"]}),
        ))
        self.assertEqual(host.rows.keys(), {row["id"] for row in (UP, DOWN, ORPHAN, RECENT)})
        self.assertEqual(host.rows[UP["id"]], {
            "rating_id": UP["id"], "chat_id": UP["chat_id"], "message_id": UP["message_id"],
            "model_id": UP["model_id"], "thumb": "up", "reason": None, "question": UP["question"],
            "answer": UP["answer"], "created_at": UP["created_at"], "updated_at": UP["updated_at"],
        })
        self.assertEqual(host.rows[DOWN["id"]], {
            "rating_id": DOWN["id"], "chat_id": None, "message_id": None, "model_id": DOWN["model_id"],
            "thumb": "down", "reason": DOWN["reason"], "question": None, "answer": None,
            "created_at": DOWN["created_at"], "updated_at": DOWN["updated_at"],
        })
        self.assertIsNone(host.rows[RECENT["id"]]["reason"])
        for identifier in (*result.seen, *result.swept_chats):
            self.assertNotIn(identifier, repr(result))

    def test_reader_failure_holds_every_absent_chat_rating_and_keeps_other_ratings(self) -> None:
        unrated = dict(ABSENT, id="fictional-unrated-absent-chat", rating=0)
        expired = dict(ORPHAN, id="fictional-expired-absent-chat", updated_at=BOUNDARY - 1)
        rows = (UP, ABSENT, ORPHAN, unrated, expired)
        host = CaptureHost(read_lines(*rows))
        problem = Problem("fictitious swept-chat read failed", "Check the fictitious audit log.")
        chat_reads: list[frozenset[str]] = []

        def read_swept_chats(chat_ids: frozenset[str]) -> Problem:
            self.assertEqual(host.scripts, [])
            chat_reads.append(chat_ids)
            return problem

        result = _capture(host, read_swept_chats=read_swept_chats)

        self.assertEqual(chat_reads, [frozenset({ABSENT["chat_id"], ORPHAN["chat_id"]})])
        self.assertEqual(result, keptturns.CaptureResult(
            read=len(rows), new=1, seen=frozenset(row["id"] for row in rows), complete=True,
            confirmed={UP["id"]: UP["updated_at"]}, unrated=frozenset({unrated["id"]}),
            problem=problem,
        ))
        self.assertEqual(host.rows.keys(), {UP["id"]})

    def test_partial_read_keeps_shaped_ids_and_counts_recent_uncopied_ratings(self) -> None:
        confirm_before = READ_SECOND - keptturns.CONFIRMATION_MARGIN_SECONDS
        unrated = dict(BOOLEAN, updated_at=confirm_before)
        absent = dict(ABSENT, updated_at=confirm_before)
        without_id = {key: value for key, value in MARKER.items() if key != owuifeedbackshapes.ID_KEY}
        host = CaptureHost(read_lines(UP, unrated, absent, OLD_MARKER, without_id))

        result = _capture(host)

        uncopied_ids = frozenset({unrated["id"], absent["id"]})
        self.assertEqual(result, keptturns.CaptureResult(
            read=5, new=1, unreadable=2, uncopied=len(uncopied_ids), uncopied_ids=uncopied_ids,
            confirmed={UP["id"]: UP["updated_at"]}, complete=False,
            seen=frozenset(row["id"] for row in (UP, unrated, absent, OLD_MARKER)),
            released=1, released_stamps={OLD_MARKER["id"]: OLD_MARKER["updated_at"]},
            unrated=frozenset({unrated["id"]}), problem=result.problem,
        ))
        assert result.problem is not None
        self.assertEqual(result.problem.problem, "kept turn read returned a line with no rating id")
        self.assertEqual(host.rows.keys(), {UP["id"]})

    def test_thumb_and_reason_updates_keep_the_rating_id(self) -> None:
        host = CaptureHost(read_lines(UP))
        self.assertEqual(_capture(host).new, 1)
        rating_id = UP["id"]
        for offset, reason in enumerate(owuifeedbackshapes.DOWN_REASONS[:2], 1):
            with self.subTest(reason=reason):
                stamp = UP["updated_at"] + offset
                host.source = read_lines(dict(UP, rating=-1, reason=reason, updated_at=stamp))
                self.assertEqual(_capture(host), keptturns.CaptureResult(
                    read=1, changed=1, confirmed={rating_id: stamp}, seen=frozenset({rating_id}), complete=True,
                ))
                self.assertEqual(host.rows.keys(), {rating_id})
                self.assertEqual(host.rows[rating_id]["thumb"], "down")
                self.assertEqual(host.rows[rating_id]["reason"], reason)

    def test_time_only_move_is_unchanged_and_an_older_copy_is_stale(self) -> None:
        host = CaptureHost(read_lines(UP))
        self.assertEqual(_capture(host).new, 1)
        rating_id = UP["id"]
        stamp = UP["updated_at"] + 1
        host.source = read_lines(dict(UP, updated_at=stamp))
        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=1, unchanged=1, confirmed={rating_id: stamp}, seen=frozenset({rating_id}), complete=True,
        ))
        self.assertEqual(host.rows[rating_id]["updated_at"], stamp)

        before = host.rows[rating_id].copy()
        host.source = read_lines(dict(UP, answer="An invented older answer."))
        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=1, stale=1, seen=frozenset({rating_id}), complete=True,
        ))
        self.assertEqual(host.rows[rating_id], before)

    def test_second_version_at_the_same_second_is_copied(self) -> None:
        host = CaptureHost(read_lines(UP))
        self.assertEqual(_capture(host).new, 1)
        version = dict(UP, answer="An invented second answer.")
        host.source = read_lines(version)
        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=1, changed=1, confirmed={version["id"]: version["updated_at"]},
            seen=frozenset({version["id"]}), complete=True,
        ))
        self.assertEqual(host.rows[version["id"]]["answer"], version["answer"])
        self.assertEqual(host.rows[version["id"]]["updated_at"], version["updated_at"])

    def test_confirmation_margin_does_not_limit_what_is_copied(self) -> None:
        boundary = READ_SECOND - keptturns.CONFIRMATION_MARGIN_SECONDS
        inside = dict(UP, id="fictional-inside", updated_at=boundary + 1)
        edge = dict(UP, id="fictional-edge", updated_at=boundary)
        outside = dict(UP, id="fictional-outside", updated_at=boundary - 1)
        host = CaptureHost(read_lines(inside, edge, outside))

        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=3, new=3, confirmed={outside["id"]: outside["updated_at"]},
            seen=frozenset(row["id"] for row in (inside, edge, outside)), complete=True,
        ))
        self.assertEqual({rid: row["updated_at"] for rid, row in host.rows.items()}, {
            row["id"]: row["updated_at"] for row in (inside, edge, outside)
        })

    def test_switch_excludes_earlier_ratings_and_accepts_a_flip_on_the_same_copy(self) -> None:
        switch = READ_SECOND - keptturns.CONFIRMATION_MARGIN_SECONDS - 3
        before = dict(UP, id="fictional-before-notice", updated_at=switch - 1)
        edge = dict(UP, id="fictional-at-notice", updated_at=switch)
        later = dict(UP, id="fictional-after-notice", updated_at=switch + 1)
        host = CaptureHost(read_lines(before, edge, later))

        first = _capture(host, boundary=switch)

        self.assertEqual(first.uncopied_ids, {before["id"]})
        self.assertEqual(first.new, 2)
        self.assertEqual(host.rows.keys(), {edge["id"], later["id"]})
        self.assertEqual(host.rows[later["id"]]["thumb"], "up")

        host.source = read_lines(before, edge, dict(later, rating=-1, updated_at=switch + 2))
        second = _capture(host, boundary=switch)

        self.assertEqual((second.changed, second.unchanged, second.new), (1, 1, 0))
        self.assertEqual(host.rows.keys(), {edge["id"], later["id"]})
        self.assertEqual(host.rows[later["id"]]["thumb"], "down")
        self.assertEqual(host.rows[later["id"]]["updated_at"], switch + 2)

    def test_ratings_past_the_boundary_are_uncopied_and_only_confirmed_when_settled(self) -> None:
        confirm_before = READ_SECOND - keptturns.CONFIRMATION_MARGIN_SECONDS
        boundary = confirm_before + 1
        settled = dict(UP, id="fictional-expired-settled", updated_at=boundary - 2)
        recent = dict(UP, id="fictional-expired-recent", updated_at=boundary - 1)
        equal = dict(UP, id="fictional-equal-to-cutoff", updated_at=boundary)
        younger = dict(UP, id="fictional-younger-than-cutoff", updated_at=boundary + 1)
        host = CaptureHost(read_lines(settled, recent, equal, younger))

        result = _capture(host, boundary=boundary)

        uncopied_ids = frozenset((settled["id"], recent["id"]))
        self.assertEqual(result, keptturns.CaptureResult(
            read=4, new=2, uncopied=len(uncopied_ids), uncopied_ids=uncopied_ids,
            confirmed={settled["id"]: settled["updated_at"]},
            seen=frozenset(row["id"] for row in (settled, recent, equal, younger)), complete=True,
        ))
        self.assertEqual(host.rows.keys(), {equal["id"], younger["id"]})
        for rating_id in uncopied_ids:
            self.assertNotIn(rating_id, repr(result))

    def test_duplicate_ids_keep_only_the_newest_line(self) -> None:
        newest = dict(UP, updated_at=UP["updated_at"] + 2, question="An invented replacement question?")
        older = dict(UP, updated_at=UP["updated_at"] + 1)
        host = CaptureHost(read_lines(UP, newest, older))

        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=3, new=1, unreadable=2, confirmed={newest["id"]: newest["updated_at"]},
            seen=frozenset({newest["id"]}), complete=True,
        ))
        (script,) = host.scripts
        (copied,) = host.payload(script)
        self.assertEqual(copied["question"], newest["question"])
        self.assertEqual(copied["updated_at"], newest["updated_at"])

    def test_rating_readable_the_next_night_is_copied_and_confirmed(self) -> None:
        host = CaptureHost(read_lines(dict(MARKER, id=UP["id"], updated_at=UP["updated_at"])))
        seen = frozenset({UP["id"]})
        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=1, unreadable=1, seen=seen, complete=True,
        ))
        self.assertEqual(host.rows, {})

        host.source = read_lines(UP, read_second=READ_SECOND + 24 * 60 * 60)
        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=1, new=1, confirmed={UP["id"]: UP["updated_at"]}, seen=seen, complete=True,
        ))
        self.assertEqual(host.rows[UP["id"]]["answer"], UP["answer"])

    def test_only_stamps_strictly_older_than_the_hold_are_released(self) -> None:
        """The hold runs from the rating's last change to the database clock, its edge held."""
        inside = dict(MARKER, id="fictional-inside-hold", updated_at=RELEASE_BEFORE + 1)
        edge = dict(MARKER, id="fictional-at-hold", updated_at=RELEASE_BEFORE)
        stampless = dict(MARKER, id="fictional-stampless")
        del stampless["updated_at"]
        question = dict(UP, updated_at=RELEASE_BEFORE - 2, question=["An invented question?"])
        other = dict(DOWN, updated_at=RELEASE_BEFORE - 3, model_id="fictional-other-model")
        rows = (inside, edge, OLD_MARKER, stampless, question, other)
        host = CaptureHost(read_lines(*rows))

        self.assertEqual(_capture(host), keptturns.CaptureResult(
            read=len(rows), unreadable=len(rows), seen=frozenset(row["id"] for row in rows), complete=True,
            released=2, released_stamps={row["id"]: row["updated_at"] for row in (OLD_MARKER, question)},
        ))
        self.assertEqual(host.scripts, [])

    def test_unreadable_answer_waits_for_its_absent_chats_sweep_record(self) -> None:
        """A rating on an absent chat waits for the swept-chat answer before its release."""
        row = dict(ORPHAN, updated_at=RELEASE_BEFORE - 1, answer=3)
        host = CaptureHost(read_lines(row, OLD_MARKER))
        chats = frozenset({row["chat_id"]})
        seen = frozenset({row["id"], OLD_MARKER["id"]})
        problem = Problem("fictitious swept-chat read failed", "Check the fictitious audit log.")
        lookups: list[frozenset[str]] = []

        def read_swept_chats(chat_ids: frozenset[str]) -> frozenset[str] | Problem:
            lookups.append(chat_ids)
            return problem if len(lookups) == 1 else chat_ids

        self.assertEqual(_capture(host, read_swept_chats=read_swept_chats), keptturns.CaptureResult(
            read=2, unreadable=2, seen=seen, complete=True, problem=problem,
            released=1, released_stamps={OLD_MARKER["id"]: OLD_MARKER["updated_at"]},
        ))
        self.assertEqual(_capture(host, read_swept_chats=read_swept_chats), keptturns.CaptureResult(
            read=2, unreadable=2, seen=seen, complete=True, swept_chats=chats,
            released=2, released_stamps={item["id"]: item["updated_at"] for item in (row, OLD_MARKER)},
        ))
        self.assertEqual(lookups, [chats, chats])
        self.assertEqual(host.scripts, [])

    def test_unreadable_lines_never_reach_the_writer(self) -> None:
        without_id = UP.copy()
        del without_id["id"]
        rating_id = UP["id"]
        cases = {
            "marker": (json.dumps(MARKER), MARKER["id"]),
            "malformed JSON": ("{invented", None),
            "non-object": (json.dumps([UP]), None),
            "absent id": (json.dumps(without_id), None),
            "malformed id": (json.dumps(dict(UP, id="fictional rating")), None),
            "non-integer time": (json.dumps(dict(UP, created_at=str(UP["created_at"]))), rating_id),
            "boolean time": (json.dumps(dict(UP, updated_at=True)), rating_id),
            "non-text question": (json.dumps(dict(UP, question=["An invented question?"])), rating_id),
            "non-text answer": (json.dumps(dict(UP, answer=3)), rating_id),
            "NUL": (json.dumps(dict(UP, question="An invented\x00 question?")), rating_id),
            "surrogate": (json.dumps(dict(UP, answer="An invented\ud800 answer.")), rating_id),
            "invalid chat presence": (json.dumps(dict(UP, chat_present="fictional")), rating_id),
            "invalid absent chat id": (json.dumps(dict(ABSENT, chat_id="fictional chat")), ABSENT["id"]),
        }
        for name, (line, identifier) in cases.items():
            with self.subTest(name=name):
                host = CaptureHost(read_lines() + line + "\n")
                seen = frozenset() if identifier is None else frozenset({identifier})
                result = _capture(host)
                self.assertEqual(result, keptturns.CaptureResult(
                    read=1, unreadable=1, seen=seen, complete=identifier is not None,
                    released=0, released_stamps={}, problem=result.problem,
                ))
                self.assertEqual(len(host.calls), 1)
                # A line with no rating id leaves the read partial, and the run says so.
                if identifier is None:
                    assert result.problem is not None
                    self.assertEqual(result.problem.problem, "kept turn read returned a line with no rating id")
                    self.assertIn("logs postgres", result.problem.fix)
                else:
                    self.assertIsNone(result.problem)

    def test_read_failures_report_only_the_action_or_exit_code(self) -> None:
        for failure, message in (
            (OSError(DIAGNOSTIC), "kept turn read command could not run"),
            (7, "kept turn read failed with exit code 7"),
        ):
            with self.subTest(action=message):
                host = CaptureHost(read_lines(UP, OLD_MARKER))
                host.read_failure = failure
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    result = _capture(host)
                self.assert_problem(result, message)
                self.assertEqual(result.read, 0)
                self.assertEqual(result.released, 0)
                self.assertEqual(result.released_stamps, {})
                self.assertFalse(result.complete)
                self.assertEqual(len(host.calls), 1)
                self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
                for key in ("question", "answer"):
                    self.assertNotIn(UP[key], repr(result))

    def test_missing_or_malformed_clock_refuses_the_read(self) -> None:
        row = json.dumps(OLD_MARKER)
        sources = (
            "", f"{row}\n", f"{{invented\n{row}\n", f'{{"read_second": "later"}}\n{row}\n',
            f'{{"read_second": true}}\n{row}\n',
        )
        for source in sources:
            with self.subTest(source=source):
                host = CaptureHost(source)
                result = _capture(host)
                self.assert_problem(result, "kept turn read returned no valid database clock")
                self.assertEqual(result.read, 0)
                self.assertEqual(result.released, 0)
                self.assertEqual(result.released_stamps, {})
                self.assertFalse(result.complete)
                self.assertEqual(len(host.calls), 1)

    def test_failed_second_batch_keeps_the_first_confirmed(self) -> None:
        host = CaptureHost(read_lines(UP, DOWN, RECENT, OLD_MARKER))
        host.write_replies[2] = (9, f"{DOWN['id']}|new\n", DIAGNOSTIC)
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(keptturns, "BATCH_SIZE", 1), redirect_stdout(stdout), redirect_stderr(stderr):
            result = _capture(host)

        self.assert_problem(result, "kept turn write failed with exit code 9")
        self.assertEqual(result, keptturns.CaptureResult(
            read=4, new=1, unreadable=1, confirmed={UP["id"]: UP["updated_at"]}, problem=result.problem,
            released=1, released_stamps={OLD_MARKER["id"]: OLD_MARKER["updated_at"]},
            seen=frozenset(row["id"] for row in (UP, DOWN, RECENT, OLD_MARKER)), complete=True,
        ))
        assert result.problem is not None
        for value in (OLD_MARKER["id"], str(OLD_MARKER["updated_at"])):
            self.assertNotIn(value, repr(result))
            self.assertNotIn(value, result.problem.problem)
            self.assertNotIn(value, result.problem.fix)
        self.assertEqual(host.rows.keys(), {UP["id"]})
        self.assertEqual(len(host.scripts), 2)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        for key in ("question", "answer"):
            self.assertNotIn(UP[key], repr(result))

    def test_invalid_writer_outcomes_never_confirm_a_batch(self) -> None:
        up, down = f"{UP['id']}|new\n", f"{DOWN['id']}|changed\n"
        cases = {
            "missing": up,
            "duplicate": up + up + down,
            "foreign id": up + "fictional-unknown|new\n",
            "unknown outcome": up + f"{DOWN['id']}|invented\n",
            "malformed": up + f"{DOWN['id']}\n",
            "empty": "",
        }
        for name, reply in cases.items():
            with self.subTest(name=name):
                host = CaptureHost(read_lines(UP, DOWN))
                host.write_replies[1] = (0, reply, "")
                result = _capture(host)
                self.assert_problem(result, "kept turn write returned invalid batch outcomes")
                self.assertEqual(result, keptturns.CaptureResult(
                    read=2, seen=frozenset(row["id"] for row in (UP, DOWN)), complete=True,
                    problem=result.problem,
                ))

    def test_only_the_bind_argument_carries_text_and_no_rater_is_copied(self) -> None:
        rater = "fictional-rater"
        updated = dict(UP, user_id=rater, rater=rater, rating=-1, reason=DOWN["reason"])
        host = CaptureHost(read_lines(updated))
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = _capture(host)
        self.assertIsNone(result.problem)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

        (script,) = host.scripts
        statement, bind, execute = script.rstrip("\n").rsplit("\n", 2)
        rating = keptturns._decode_rating(updated, updated["id"])
        assert rating is not None and rating.turn is not None
        turn = rating.turn
        self.assertEqual(repr(turn), "KeptTurn")
        payload = asdict(turn)
        for key in ("question", "answer", "reason"):
            self.assertEqual(payload[key], updated[key])
            self.assertNotIn(updated[key], statement)
            self.assertNotIn(updated[key], repr(host.calls[-1][0]))
            self.assertNotIn(updated[key], repr(result))
        self.assertEqual(host.payload(script), [payload])
        quoted = json.dumps([payload], ensure_ascii=True, separators=(",", ":")).translate(
            {ord("\\"): "\\\\", ord("'"): "''"},
        )
        self.assertEqual(bind, f"\\bind '{quoted}'")
        self.assertTrue(bind.isascii())
        self.assertEqual(execute, "\\g")
        self.assertIn("jsonb_to_recordset($1::jsonb)", statement)
        self.assertNotRegex(statement + bind, r"\b(user_id|rater)\b")
        self.assertNotIn(rater, repr(payload))

        host.source = read_lines(DOWN)
        self.assertIsNone(_capture(host).problem)
        next_statement, next_bind, _ = host.scripts[-1].rstrip("\n").rsplit("\n", 2)
        self.assertEqual(next_statement, statement)
        self.assertNotEqual(next_bind, bind)

    def test_writer_updates_content_only_for_current_or_newer_stamps(self) -> None:
        host = CaptureHost(read_lines(UP))
        self.assertEqual(_capture(host).new, 1)
        (script,) = host.scripts
        statement = " ".join(script.split("\n\\bind", 1)[0].split())

        self.assertIn("ON CONFLICT (rating_id) DO UPDATE SET updated_at = EXCLUDED.updated_at", statement)
        self.assertIn("WHERE EXCLUDED.updated_at >= kept.updated_at", statement)
        # An accepted update refreshes the coordinates, so a later rating that
        # supplies a missing chat or message id is the copy the sweep confirms.
        self.assertIn("chat_id = EXCLUDED.chat_id, message_id = EXCLUDED.message_id,", statement)
        fields =("thumb", "reason", "question", "answer")
        for name in fields:
            with self.subTest(field=name):
                self.assertIn(
                    f"{name} = CASE WHEN kept.{name} IS DISTINCT FROM EXCLUDED.{name} "
                    f"THEN EXCLUDED.{name} ELSE kept.{name} END", statement,
                )
        kept, incoming, old, new = (
            ", ".join(f"{row}.{name}" for name in fields) for row in ("kept", "EXCLUDED", "OLD", "NEW")
        )
        self.assertIn(
            f"content_changed_at = CASE WHEN ({kept}) IS DISTINCT FROM ({incoming}) "
            "THEN now() ELSE kept.content_changed_at END", statement,
        )
        self.assertIn("WHEN OLD.rating_id IS NULL THEN 'new'", statement)
        self.assertIn(f"WHEN ({old}) IS DISTINCT FROM ({new}) THEN 'changed' ELSE 'unchanged'", statement)
        self.assertIn("COALESCE(written.outcome, 'stale')", statement)


class Statements(unittest.TestCase):
    def test_bind_quotes_compact_ascii_json_after_one_line_feed(self) -> None:
        statement = "SELECT $1::jsonb"
        payload = {"text": "Fictional O'Brien\\café"}
        expected = "SELECT $1::jsonb\n" r"""\bind '{"text":"Fictional O''Brien\\\\caf\\u00e9"}'""" "\n\\g\n"
        for suffix in ("", "\n"):
            with self.subTest(suffix=suffix):
                self.assertEqual(keptturns.bind_script(statement + suffix, payload), expected)

    def test_only_keptturns_writes_the_bind_line(self) -> None:
        root = Path(__file__).resolve().parents[1]
        writers = {
            path.relative_to(root)
            for directory in ("gideon", "tools")
            for path in (root / directory).rglob("*.py")
            if r"\bind" in path.read_text(encoding="utf-8")
        }
        self.assertEqual(writers, {Path("gideon/host/keptturns.py")})

    def test_capture_rejects_a_model_id_that_cannot_be_a_literal(self) -> None:
        for model_id in ("", "fictional chat", "fictional.chat", "fictional'chat", "fictional\nchat"):
            with self.subTest(model_id=model_id), self.assertRaisesRegex(ValueError, "model_id must be id-shaped"):
                owuifeedbackshapes.capture_statement(model_id)

    def test_capture_guards_json_before_extraction_and_filters_only_the_requested_model(self) -> None:
        host = CaptureHost(read_lines())
        result = _capture(host)
        self.assertIsNone(result.problem)
        self.assertTrue(result.complete)
        ((_, read),) = host.calls
        assert read is not None
        self.assertEqual(read, owuifeedbackshapes.capture_statement(owui.LEGAL_PIPE_ID))
        self.assertNotIn(owui.GENERAL_MODEL_ID, read)
        self.assertNotRegex(read, r"\b(user_id|rater)\b")
        self.assertNotRegex(read, r"\\set|\b(?:created_at|updated_at)\s*[<>]")
        self.assertIn("WHERE type = 'rating'", read)
        self.assertIn(
            "CASE WHEN data IS NULL THEN NULL WHEN NOT pg_input_is_valid(data::text, 'jsonb') THEN false "
            f"WHEN data->>'model_id' = '{owui.LEGAL_PIPE_ID}' THEN CASE "
            "WHEN (meta IS NOT NULL AND NOT pg_input_is_valid(meta::text, 'jsonb')) "
            "OR (snapshot IS NOT NULL AND NOT pg_input_is_valid(snapshot::text, 'jsonb')) "
            "THEN false ELSE true END END AS readable", " ".join(read.split()),
        )
        # The texts are projected as JSON values, never their text form, so an
        # object or array there reaches the decoder as one and is unreadable.
        self.assertIn("'answer', rated_message->'content',", read)
        self.assertIn("'question', messages->(rated_message->>'parentId')->'content'", read)
        self.assertIn("CASE WHEN readable THEN (", read)
        recorded = " ".join(read.split())
        arm = recorded.partition("CASE WHEN readable THEN (")[2].partition(" ELSE ")[2].partition(" END ")[0]
        self.assertEqual(arm, "json_build_object('id', id, 'unreadable', true, 'updated_at', updated_at)")
        self.assertNotRegex(arm, r"\b(data|meta|snapshot)\b")
        self.assertIn("WHERE readable IS NOT NULL", read)
        self.assertIn("extract(epoch FROM statement_timestamp())", read)
        chat_key = owuifeedbackshapes.CHAT_ID_KEY
        present_key = owuifeedbackshapes.CHAT_PRESENT_KEY
        table = owuifeedbackshapes.CHAT_TABLE
        self.assertIn(f"meta->>'{chat_key}' AS {chat_key}", recorded)
        self.assertIn(
            f"'{chat_key}', {chat_key}, '{present_key}', CASE WHEN {chat_key} IS NOT NULL THEN EXISTS ( "
            f"SELECT 1 FROM {table} WHERE {table}.id = snapshot_fields.{chat_key} ) END,",
            recorded,
        )
        self.assertIn("SELECT 0 AS line_order", recorded)
        self.assertIn("ORDER BY line_order, created_at, id;", recorded)

    def test_capture_constants_match_their_owners(self) -> None:
        self.assertEqual(keptturns.POSTGRES_SERVICE, stores._POSTGRES_SERVICE)
        self.assertEqual(keptturns.SUPERUSER, stores._SUPERUSER)
        self.assertIn(keptturns.FRONTEND_DATABASE, {db.name for db in stores.DATABASE_SPECS})
        self.assertEqual(keptturns.KEEPER_DATABASE, stores._SCHEMA_DATABASE)
        self.assertIn(keptturns.KEEPER_ROLE, {role.name for role in stores.ROLE_SPECS})
        self.assertEqual(keptturns.KEPT_TURNS_TABLE, sessionhook.KEPT_TURNS_TABLE)

    def test_rendered_postgres_command_has_no_statement_logging_settings(self) -> None:
        postgres = service_blocks(inputs())[stores._POSTGRES_SERVICE]
        assert isinstance(postgres, dict)
        command = postgres["command"]
        assert isinstance(command, list)
        self.assertNotRegex(
            " ".join(cast(list[str], command)),
            r"\b(log_statement|log_min_duration_statement|log_min_duration_sample|"
            r"log_parameter_max_length_on_error|shared_preload_libraries)\b",
        )
