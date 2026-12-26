"""Kept-turn exits over an invented store and the psql seam."""

import io
import json
import subprocess
import unittest
from collections.abc import Set
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from test_retention_sweep import TOKEN, FakeClient, Frontend
from test_stores import FakeHost

from gideon.host import keptexits, keptturns, owui
from gideon.host.render.worker import METRICS_ROLE
from gideon.host.report import Problem

RENDERED = "/fictional/rendered"
DIAGNOSTIC = "Fictitious private store diagnostic"
BOUNDARY = 2_000_000_000
AT = datetime.fromtimestamp(BOUNDARY, UTC)
CONTROL = ("GET", "/api/v1/users/all")
KEEPER_PSQL = tuple(keptturns.psql_argv(
    RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
))
METRICS_PSQL = tuple(keptturns.psql_argv(
    RENDERED, METRICS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
))


class Exits(unittest.TestCase):
    def run_exits(
        self, host: FakeHost, *, boundary: int | None = None, capture_problem: Problem | None = None,
    ) -> keptexits.ExitsResult:
        client = Mock(spec=owui.Client)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = keptexits.run(
                host, RENDERED, client, boundary=boundary,
                capture=keptturns.CaptureResult(problem=capture_problem),
                listed_chat_ids={"fixture-listed-chat"}, chats_complete=False,
            )
        self.assertEqual(client.mock_calls, [])
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        return result

    def test_off_drops_every_copy_and_a_second_run_drops_nothing(self) -> None:
        copies = {"fixture-first-rating", "fixture-other-rating"}
        before = len(copies)
        table = f"public.{keptturns.KEPT_TURNS_TABLE}"

        def respond(argv: tuple[str, ...], sql: str | None) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv, tuple(keptturns.psql_argv(
                RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
            )))
            self.assertEqual(" ".join((sql or "").split()), (
                f"WITH dropped AS ( DELETE FROM {table} RETURNING 1 ) "
                f"SELECT count(*) FROM dropped; SELECT count(*) FROM {table};"
            ))
            dropped = len(copies)
            copies.clear()
            return subprocess.CompletedProcess(argv, 0, f"{dropped}\n{len(copies)}\n", "")

        host = FakeHost(respond, {})
        self.assertEqual(self.run_exits(host), keptexits.ExitsResult(dropped=before, kept_ids=frozenset()))
        self.assertEqual(copies, set())
        self.assertEqual(self.run_exits(host), keptexits.ExitsResult(kept_ids=frozenset()))
        self.assertEqual(len(host.calls), 2)

    def test_expiry_removes_only_older_copies_even_when_capture_fails(self) -> None:
        for problem in (None, Problem("fictitious capture failure", "Check the fictitious capture.")):
            with self.subTest(capture_failed=problem is not None):
                copies = {
                    "fixture-older-rating": Copy(updated_at=BOUNDARY - 1),
                    "fixture-equal-rating": Copy(updated_at=BOUNDARY),
                    "fixture-younger-rating": Copy(updated_at=BOUNDARY + 1),
                }
                host = Store([], copies)
                result = self.run_exits(host, boundary=BOUNDARY, capture_problem=problem)

                kept = frozenset({"fixture-equal-rating", "fixture-younger-rating"})
                self.assertEqual(host.copies.keys(), kept)
                self.assertEqual(result, keptexits.ExitsResult(
                    expired=len(copies) - len(kept), kept=len(kept), kept_ids=kept,
                ))
                self.assertEqual(host.events, [
                    ("sql", "expiry"), ("sql", "coordinates"), ("sql", "remaining"),
                ])
                self.assertEqual(host.bindings, {"expiry": BOUNDARY})
                self.assertIn("WHERE updated_at < $1::bigint", host.calls[0][1] or "")

    def test_off_reports_command_failures_and_unreadable_counts_without_store_values(self) -> None:
        replies = (
            (3, "2\n0\n", "failed with exit code 3"),
            (0, DIAGNOSTIC, "returned invalid row counts"),
            (0, "2\n", "returned invalid row counts"),
            (0, "2\n-1\n", "returned invalid row counts"),
            (None, "", "command could not run"),
        )
        for returncode, stdout, expected in replies:
            with self.subTest(returncode=returncode, expected=expected):
                reply = (
                    OSError(DIAGNOSTIC) if returncode is None
                    else subprocess.CompletedProcess([], returncode, stdout, DIAGNOSTIC)
                )
                host = FakeHost(Mock(side_effect=[reply]), {})
                result = self.run_exits(host)

                self.assertEqual(len(host.calls), 1)
                # Nothing says how many copies remain, so the count is unknown, never zero.
                self.assertEqual((result.dropped, result.kept, result.kept_ids), (0, None, None))
                assert result.problem is not None
                self.assertIn(expected, result.problem.problem)
                self.assertIn("logs postgres", result.problem.fix)
                self.assertNotIn(DIAGNOSTIC, repr(result.problem))
                self.assertEqual(repr(result), "ExitsResult(expired=0, withdrawn=0, marked=0, dropped=0, kept=None)")


@dataclass
class Copy:
    chat_id: str | None = None
    updated_at: int = BOUNDARY
    rating_swept_at: datetime | None = None
    chat_swept_at: datetime | None = None


@dataclass(frozen=True)
class AuditEntry:
    kind: str
    at: datetime = AT
    feedback_id: str | None = None
    feedback: tuple[str, ...] = ()
    chat_id: str | None = None


class Store(FakeHost):
    """Apply the statements to invented coordinates and audit entries."""

    def __init__(self, events: list[tuple[str, str]], copies: dict[str, Copy]) -> None:
        super().__init__(self._respond, {})
        self.events = events
        self.copies = dict(copies)
        self.audit: list[AuditEntry] = []
        self.bindings: dict[str, object] = {}
        self.failures: dict[str, int | str] = {}

    def _respond(self, argv: tuple[str, ...], sql: str | None) -> subprocess.CompletedProcess[str]:
        assert sql is not None
        lines = sql.splitlines()
        step = {
            "WITH expired AS (": "expiry",
            "SELECT json_build_array(": "coordinates",
            "WITH requested AS (SELECT $1::jsonb AS ids)": "audit",
            "WITH marked AS (": "mark",
            "WITH withdrawn AS (": "withdraw",
        }.get(lines[0], "remaining")
        assert argv == (METRICS_PSQL if step == "audit" else KEEPER_PSQL)
        if step == "mark":
            column = "rating_swept_at" if "SET rating_swept_at" in sql else "chat_swept_at"
            step = column
            assert f"kept.{column} IS NULL" in sql
        self.events.append(("sql", step))
        parameter = None
        if step not in {"coordinates", "remaining"}:
            (bind,) = (line for line in lines if line.startswith("\\bind "))
            assert bind.startswith("\\bind '") and bind.endswith("'")
            assert lines[lines.index(bind) + 1] == "\\g"
            assert "$1::" in sql.split(bind)[0]
            parameter = json.loads(bind[7:-1])
            self.bindings[step] = parameter
        fault = self.failures.get(step)
        if isinstance(fault, int):
            return subprocess.CompletedProcess(argv, fault, DIAGNOSTIC, DIAGNOSTIC)
        if isinstance(fault, str):
            return subprocess.CompletedProcess(argv, 0, fault, DIAGNOSTIC)

        if step == "expiry":
            assert isinstance(parameter, int)
            before = len(self.copies)
            self.copies = {
                identifier: copy for identifier, copy in self.copies.items() if copy.updated_at >= parameter
            }
            out = f"{before - len(self.copies)}\n{len(self.copies)}\n"
        elif step == "coordinates":
            out = "".join(json.dumps([
                identifier, copy.chat_id, copy.rating_swept_at is not None, copy.chat_swept_at is not None,
            ]) + "\n" for identifier, copy in self.copies.items())
        elif step == "audit":
            assert isinstance(parameter, dict)
            out = self._evidence(parameter)
        elif step in {"rating_swept_at", "chat_swept_at"}:
            assert isinstance(parameter, list)
            marked = 0
            for mark in parameter:
                copy = self.copies[mark["rating_id"]]
                if getattr(copy, step) is None:
                    setattr(copy, step, datetime.fromisoformat(mark["at"]))
                    marked += 1
            out = f"{marked}\n"
        elif step == "withdraw":
            assert isinstance(parameter, list)
            for identifier in parameter:
                del self.copies[identifier]
            out = f"{len(parameter)}\n"
        else:
            assert sql == f"SELECT rating_id FROM public.{keptturns.KEPT_TURNS_TABLE};\n"
            out = "".join(identifier + "\n" for identifier in self.copies)
        return subprocess.CompletedProcess(argv, 0, out, "")

    def _evidence(self, requested: dict[str, list[str]]) -> str:
        named: dict[tuple[str, str], datetime] = {}
        for entry in self.audit:
            if entry.kind == "feedback_swept":
                matches = [("ratings", entry.feedback_id)]
            elif entry.kind == "chat_swept":
                matches = [("chats", entry.chat_id), *(("ratings", rating_id) for rating_id in entry.feedback)]
            else:
                continue
            for kind, identifier in matches:
                if identifier is not None and identifier in requested[kind]:
                    key = (kind, identifier)
                    named[key] = max(named.get(key, entry.at), entry.at)
        return "".join(json.dumps([kind, identifier, at.isoformat()]) + "\n"
                       for (kind, identifier), at in named.items())


class Withdrawals(unittest.TestCase):
    def setUp(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.store = Store(self.events, {})
        self.front = Frontend(self.events)
        self.client = FakeClient(self.front, token=TOKEN)

    def run_withdrawals(
        self, capture: keptturns.CaptureResult, *, listed_chat_ids: Set[str] = frozenset(),
        chats_complete: bool = True,
    ) -> keptexits.ExitsResult:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = keptexits.run(
                self.store, RENDERED, self.client, boundary=BOUNDARY, capture=capture,
                listed_chat_ids=listed_chat_ids, chats_complete=chats_complete,
            )
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        for text in (repr(result), repr(result.problem)):
            self.assertNotIn(DIAGNOSTIC, text)
        return result

    def test_switch_expires_a_still_rated_copy_and_keeps_the_one_at_the_switch(self) -> None:
        earlier, edge = "fixture-earlier-copy", "fixture-switch-copy"
        self.store.copies = {earlier: Copy(updated_at=BOUNDARY - 1), edge: Copy(updated_at=BOUNDARY)}
        capture = keptturns.CaptureResult(complete=True, seen=frozenset(self.store.copies))

        result = self.run_withdrawals(capture)

        self.assertEqual(result, keptexits.ExitsResult(expired=1, kept=1, kept_ids=frozenset({edge})))
        self.assertEqual(self.store.copies, {edge: Copy(updated_at=BOUNDARY)})

    def test_removed_and_unrated_ratings_and_deleted_chats_are_withdrawn_in_order(self) -> None:
        removed, unrated = "fixture-removed-rating", "fixture-unrated-rating"
        linked, other = "fixture-linked-rating", "fixture-other-rating"
        survivor, chat_id = "fixture-surviving-rating", "fixture-deleted-chat"
        self.store.copies = {
            removed: Copy(), unrated: Copy(), linked: Copy(chat_id), other: Copy(chat_id), survivor: Copy(),
        }
        capture = keptturns.CaptureResult(
            complete=True, seen=frozenset({unrated, linked, other, survivor}), unrated=frozenset({unrated}),
        )

        result = self.run_withdrawals(capture)

        self.assertEqual(result, keptexits.ExitsResult(withdrawn=4, kept=1, kept_ids=frozenset({survivor})))
        self.assertEqual(self.events, [
            ("sql", "expiry"), ("sql", "coordinates"), ("sql", "audit"),
            ("GET", f"/api/v1/chats/{chat_id}"), CONTROL, ("sql", "withdraw"), ("sql", "remaining"),
        ])
        self.assertEqual(self.store.bindings["audit"], {"ratings": sorted([removed, unrated]), "chats": [chat_id]})
        self.assertEqual(self.store.bindings["withdraw"], sorted([removed, unrated, linked, other]))
        self.assert_private({removed, unrated, linked, other, survivor, chat_id}, result)

    def test_each_sweep_evidence_source_sets_the_latest_mark_and_marks_survive_pruning(self) -> None:
        rating, chat_feedback, chat_rating = "fixture-rated", "fixture-linked", "fixture-chat-rating"
        chat_id = "fixture-swept-chat"
        self.store.copies = {rating: Copy(), chat_feedback: Copy(), chat_rating: Copy(chat_id)}
        later = AT + timedelta(seconds=1)
        self.store.audit = [
            AuditEntry("feedback_swept", AT, feedback_id=rating),
            AuditEntry("feedback_swept", later, feedback_id=rating),
            AuditEntry("feedback_swept", AT, feedback_id=chat_feedback),
            AuditEntry("chat_swept", later, feedback=(chat_feedback,), chat_id=chat_id),
            AuditEntry("chat_swept", AT, feedback=(chat_feedback,), chat_id=chat_id),
        ]
        capture = keptturns.CaptureResult(complete=True, seen=frozenset({chat_rating}))
        kept = frozenset(self.store.copies)

        first = self.run_withdrawals(capture)

        self.assertEqual(first, keptexits.ExitsResult(marked=3, kept=len(kept), kept_ids=kept))
        self.assertEqual(self.store.copies[rating].rating_swept_at, later)
        self.assertEqual(self.store.copies[chat_feedback].rating_swept_at, later)
        self.assertEqual(self.store.copies[chat_rating].chat_swept_at, later)
        self.assertEqual(self.events, [
            ("sql", "expiry"), ("sql", "coordinates"), ("sql", "audit"),
            ("sql", "rating_swept_at"), ("sql", "chat_swept_at"), ("sql", "remaining"),
        ])
        audit_sql = next(sql for argv, sql in self.store.calls if argv == METRICS_PSQL)
        assert audit_sql is not None
        for expression in (
            "entry.detail->'feedback_id'", "entry.detail->'feedback'", "to_jsonb(entry.chat_id)",
            "max(entry.at)", "GROUP BY named.kind, named.id",
        ):
            self.assertIn(expression, audit_sql)
        self.assert_private({*kept, chat_id}, first)
        self.store.audit.clear()
        self.events.clear()

        second = self.run_withdrawals(capture)

        self.assertEqual(second, keptexits.ExitsResult(kept=len(kept), kept_ids=kept))
        self.assertEqual(self.events, [("sql", "expiry"), ("sql", "coordinates"), ("sql", "remaining")])

    def test_a_mark_on_one_half_does_not_protect_a_withdrawal_on_the_other(self) -> None:
        self.store.copies = {
            "fixture-rating-marked": Copy("fixture-deleted-chat", rating_swept_at=AT),
            "fixture-chat-marked": Copy("fixture-swept-chat", chat_swept_at=AT),
        }
        before = len(self.store.copies)

        result = self.run_withdrawals(keptturns.CaptureResult(complete=True))

        self.assertEqual(result, keptexits.ExitsResult(withdrawn=before, kept_ids=frozenset()))
        self.assertEqual(self.front.requests, [("GET", "/api/v1/chats/fixture-deleted-chat"), CONTROL])

    def test_incomplete_inputs_hold_their_candidates(self) -> None:
        rating, chat_id = "fixture-rating", "fixture-unlisted-chat"
        self.store.copies = {rating: Copy(chat_id)}
        read_failure = Problem("fictitious capture read failed", "Check the fictitious frontend.")
        reruns: tuple[tuple[keptturns.CaptureResult, frozenset[str], bool], ...] = (
            (keptturns.CaptureResult(problem=read_failure), frozenset({chat_id}), True),
            (keptturns.CaptureResult(read=1), frozenset({chat_id}), True),
            (keptturns.CaptureResult(complete=True, seen=frozenset({rating})), frozenset(), False),
        )
        for capture, listed, chats_complete in reruns:
            with self.subTest(problem=capture.problem, chats_complete=chats_complete):
                self.events.clear()
                result = self.run_withdrawals(capture, listed_chat_ids=listed, chats_complete=chats_complete)
                self.assertEqual(result, keptexits.ExitsResult(kept=1, kept_ids=frozenset({rating})))
                self.assertEqual(self.events, [("sql", "expiry"), ("sql", "coordinates"), ("sql", "remaining")])

    def test_failed_store_reads_stop_marks_and_withdrawal_after_expiry(self) -> None:
        named, missing = "fixture-audit-named-rating", "fixture-missing-rating"
        for step, fault in (
            ("coordinates", 3), ("coordinates", DIAGNOSTIC),
            ("audit", 4), ("audit", DIAGNOSTIC),
        ):
            with self.subTest(step=step, fault=fault):
                self.events.clear()
                self.store.copies = {
                    "fixture-expired-rating": Copy(updated_at=BOUNDARY - 1),
                    named: Copy(), missing: Copy(),
                }
                self.store.audit = [AuditEntry("feedback_swept", feedback_id=named)]
                self.store.failures = {step: fault}

                result = self.run_withdrawals(keptturns.CaptureResult(complete=True))

                assert result.problem is not None
                kept = frozenset({named, missing})
                self.assertIn("read", result.problem.problem)
                self.assertEqual(self.store.copies, {named: Copy(), missing: Copy()})
                self.assertEqual(result, keptexits.ExitsResult(
                    expired=1, kept=len(kept),
                    kept_ids=None if step == "coordinates" else kept, problem=result.problem,
                ))
                self.assertNotIn(("sql", "withdraw"), self.events)
                self.assertNotIn(("sql", "rating_swept_at"), self.events)
                self.assertEqual(self.front.requests, [])

    def test_failed_read_by_id_does_not_stop_an_independent_chat_withdrawal(self) -> None:
        kept, withdrawn = "fixture-kept-rating", "fixture-withdrawn-rating"
        timeout, gone = "fixture-chat-timeout", "fixture-chat-gone"
        for failure in (owui.Response(503, DIAGNOSTIC), owui.OwuiError(DIAGNOSTIC)):
            with self.subTest(failure=type(failure).__name__):
                self.events.clear()
                self.front.requests.clear()
                self.store.copies = {kept: Copy(timeout), withdrawn: Copy(gone)}
                self.front.overrides[("GET", f"/api/v1/chats/{timeout}")] = failure

                result = self.run_withdrawals(keptturns.CaptureResult(
                    complete=True, seen=frozenset({kept, withdrawn}),
                ))

                assert result.problem is not None
                self.assertIn("chat read failed", result.problem.problem)
                self.assertEqual(result, keptexits.ExitsResult(
                    withdrawn=1, kept=1, kept_ids=frozenset({kept}), problem=result.problem,
                ))
                self.assertEqual(self.front.requests, [
                    ("GET", f"/api/v1/chats/{gone}"), ("GET", f"/api/v1/chats/{timeout}"), CONTROL,
                ])

    def test_not_found_counts_only_after_control_success_and_rating_withdrawal_is_independent(self) -> None:
        chat_rating, missing = "fixture-chat-rating", "fixture-missing-rating"
        chat_id = "fixture-chat-not-found"
        capture = keptturns.CaptureResult(complete=True, seen=frozenset({chat_rating}))
        for status in (401, 404):
            for control_ok in (True, False):
                with self.subTest(status=status, control_ok=control_ok):
                    self.events.clear()
                    self.front.requests.clear()
                    self.store.copies = {chat_rating: Copy(chat_id), missing: Copy()}
                    path = ("GET", f"/api/v1/chats/{chat_id}")
                    self.front.overrides = {path: owui.Response(status, DIAGNOSTIC)}
                    if not control_ok:
                        self.front.overrides[CONTROL] = owui.Response(401, DIAGNOSTIC)

                    result = self.run_withdrawals(capture)

                    self.assertEqual(self.front.requests, [path, CONTROL])
                    if control_ok:
                        self.assertEqual(result, keptexits.ExitsResult(withdrawn=2, kept_ids=frozenset()))
                    else:
                        assert result.problem is not None
                        self.assertIn("control read failed", result.problem.problem)
                        self.assertEqual(result, keptexits.ExitsResult(
                            withdrawn=1, kept=1, kept_ids=frozenset({chat_rating}), problem=result.problem,
                        ))

    def test_chat_absent_from_listing_but_present_by_id_is_kept(self) -> None:
        rating, chat_id = "fixture-rating", "fixture-internal-chat"
        self.store.copies = {rating: Copy(chat_id)}
        self.front.add_chat(chat_id, BOUNDARY)

        result = self.run_withdrawals(keptturns.CaptureResult(complete=True, seen=frozenset({rating})))

        self.assertEqual(result, keptexits.ExitsResult(kept=1, kept_ids=frozenset({rating})))
        self.assertEqual(self.front.requests, [("GET", f"/api/v1/chats/{chat_id}"), CONTROL])

    def test_an_internal_child_deleted_with_its_swept_parent_reads_as_a_withdrawal(self) -> None:
        # The frontend deletes a chat's internal children with it, while the sweep's
        # row names the parent alone. Such a copy is dropped, the accepted direction;
        # a change to that outcome is deliberate.
        rating, parent, child = "fixture-child-rating", "fixture-swept-parent", "fixture-internal-child"
        self.store.copies = {rating: Copy(child)}
        self.store.audit = [AuditEntry("chat_swept", chat_id=parent)]

        result = self.run_withdrawals(keptturns.CaptureResult(complete=True, seen=frozenset({rating})))

        self.assertEqual(result, keptexits.ExitsResult(withdrawn=1, kept_ids=frozenset()))
        self.assertEqual(self.front.requests, [("GET", f"/api/v1/chats/{child}"), CONTROL])

    def test_an_intent_without_applied_evidence_does_not_protect_a_deleted_rating(self) -> None:
        rating = "fixture-interrupted-sweep-rating"
        self.store.copies = {rating: Copy()}
        self.store.audit = [AuditEntry("retention_sweep", feedback_id=rating, feedback=(rating,))]

        first = self.run_withdrawals(keptturns.CaptureResult(complete=True))
        second = self.run_withdrawals(keptturns.CaptureResult(complete=True))

        self.assertEqual(first, keptexits.ExitsResult(withdrawn=1, kept_ids=frozenset()))
        self.assertEqual(second, keptexits.ExitsResult(kept_ids=frozenset()))

    def test_remaining_ids_read_failure_leaves_ids_unread_after_mutation(self) -> None:
        removed, kept = "fixture-removed", "fixture-kept"
        self.store.copies = {removed: Copy(), kept: Copy()}
        self.store.failures["remaining"] = 5

        result = self.run_withdrawals(keptturns.CaptureResult(complete=True, seen=frozenset({kept})))

        self.assertEqual(self.events[-2:], [("sql", "withdraw"), ("sql", "remaining")])
        self.assertEqual(self.store.copies.keys(), {kept})
        assert result.problem is not None
        self.assertIn("remaining ids read failed", result.problem.problem)
        self.assertEqual(result, keptexits.ExitsResult(withdrawn=1, kept=1, problem=result.problem))

    def test_audit_reader_refuses_invalid_ids_before_running_psql(self) -> None:
        invalid = "fictitious invalid identifier"
        for ratings, chats in (({invalid}, set()), (set(), {invalid})):
            with self.subTest(ratings=bool(ratings)):
                result = keptexits.read_swept(self.store, RENDERED, rating_ids=ratings, chat_ids=chats)
                self.assertIsInstance(result, Problem)
                self.assertNotIn(invalid, repr(result))
                self.assertEqual(self.store.calls, [])

    def assert_private(self, identifiers: set[str], result: keptexits.ExitsResult) -> None:
        for argv, sql in self.store.calls:
            assert sql is not None
            unbound = "\n".join(line for line in sql.splitlines() if not line.startswith("\\bind "))
            self.assertNotRegex(sql, r"\b(question|answer|reason|thumb|user_id|message_id)\b")
            for identifier in identifiers:
                self.assertNotIn(identifier, unbound)
                self.assertNotIn(identifier, repr(argv))
        for identifier in identifiers:
            self.assertNotIn(identifier, repr(result))
