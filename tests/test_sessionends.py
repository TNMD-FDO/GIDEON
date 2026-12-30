"""Chat upload expiry, recorded outcomes and the next sweep's recovery."""

import contextlib
import io
import json
from collections import deque
from collections.abc import Set
from typing import Any

import test_retention_sweep as sweep

import gideon
from gideon.host import report, sessionends, stack
from gideon.host.render.worker import WORKER_SERVICE_NAME

A = "fixture-chat-a"
B = "fixture-chat-b"
C = "fixture-chat-c"
D = "fixture-chat-d"
FIRST = sweep.MESSAGE_UPLOAD
SECOND = sweep.TOP_UPLOAD
START = int(sweep.NOW)
RUN = "10000000-0000-4000-8000-000000000000"


def reading(*rows: dict[str, Any]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


class Stage(sweep.SweepCase):
    """Chat expiry requires a complete record, confirmed absence and an audit intent."""

    def stage_run(self, *listed: str) -> sessionends.SessionResult:
        self.acts: list[tuple[str, str, Set[str]]] = []
        self.elapsed = 0.0

        def act(owner: str, identifier: str, ending: Set[str]) -> str:
            self.acts.append((owner, identifier, ending))
            self.events.append(("upload", identifier))
            return "gone"

        def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            self.elapsed += seconds

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = sessionends.run(
                self.host, sweep.RENDERED, sweep.FakeClient(self.front, token=sweep.TOKEN),
                run_id=RUN, actor_user_id=sweep.ADMIN, start_second=START, listed_chat_ids=set(listed),
                act_file=act, sleep=sleep, clock=lambda: sweep.NOW + self.elapsed,
            )
        for secret in (sweep.MESSAGE, sweep.TITLE, sweep.FILENAME):
            for text in (
                out.getvalue(), err.getvalue(), repr(result), repr(result.problem), repr(result.audit_problem),
                sessionends.counts_text(result), repr(self.host.session_calls), *self.host.audit_sql,
            ):
                self.assertNotIn(secret, text)
        return result

    def test_reading_rejects_the_whole_list_before_any_chat_read_or_act(self) -> None:
        row = sweep.tenant(A, FIRST)
        file = row["files"][0]
        bad_files: list[object] = [
            None, {}, [None], [{}], [{"id": FIRST}], [{"added_by": sweep.ALICE}],
            [file, file], [dict(file, name=sweep.FILENAME)], [dict(file, added_by=1)],
            [dict(file, added_by="bad adder")], [dict(file, id=None)], [dict(file, id="bad-id")],
            [dict(file, id=FIRST + "\n")], [dict(file, id=FIRST[:-1])],
            [dict(file, id="A" + FIRST[1:])], [dict(file, id=FIRST.replace("4", "3"))], [dict(file, id=FIRST.replace("-8", "-7"))],
        ]
        invalid = [
            "[]", "null", "\n", "{", json.dumps(sweep.TITLE), reading(row),
            '{"chat_id":"other",' + json.dumps(row)[1:],
            json.dumps(row).replace('"added_by":', '"added_by":"other","added_by":'),
            *(reading({k: v for k, v in row.items() if k != key}) for key in row),
            *(reading(dict(row, files=files)) for files in bad_files),
            *(reading(dict(row, **changes)) for changes in (
                {"title": sweep.TITLE}, {"chat_id": ""}, {"chat_id": "local:fixture"}, {"chat_id": 1},
                {"created_by": None}, {"created_by": "x" * 129}, {"created_by": "bad owner"},
                {"ended": 1}, {"ended": True}, {"ended_at": START}, {"ended": True, "ended_at": True},
                {"ended": True, "ended_at": -1}, {"ended": True, "ended_at": 1.5},
                {"bindings": -1}, {"bindings": True}, {"bindings": "0"}, {"bindings": 0.5},
            )),
        ]
        for index, line in enumerate(invalid):
            with self.subTest(index=index):
                self.reset_case()
                self.host.session_replies["tenants"] = deque([reading(row) + line])
                result = self.stage_run()
                self.assertIsNotNone(result.problem)
                assert result.problem is not None
                self.assertIn("invalid rows", result.problem.problem)
                self.assertIn("logs postgres", result.problem.fix)
                self.assertEqual((self.front.requests, self.acts, self.host.audit_sql), ([], [], []))
                self.assertEqual(self.host.session_calls, [("tenants", {})])

    def test_listed_skipped_unlisted_gone_present_and_unread_with_control(self) -> None:
        self.host.tenants = [
            sweep.tenant(D, ended_at=START - 1, bindings=1), sweep.tenant(C, ended_at=START - 1, bindings=1),
            sweep.tenant(B, FIRST, owner=sweep.BOB), sweep.tenant(A, ended_at=START - 1, bindings=1),
        ]
        self.front.add_chat(C, START)
        self.front.overrides["GET", f"/api/v1/chats/{D}"] = sweep.Response(503, sweep.TITLE)
        result = self.stage_run(A)
        self.assertEqual(self.front.requests, [
            ("GET", f"/api/v1/chats/{chat}") for chat in (B, C, D)
        ] + [("GET", "/api/v1/users/all")])
        self.assertEqual((result.read, result.listed, result.kept, result.gone, result.overdue), (4, 1, 2, 1, 0))
        self.assertEqual(self.acts, [(sweep.BOB, FIRST, {B})])
        self.assertEqual([args["v_chat_id"] for args in self.calls_for("end")], [B])
        assert result.problem is not None
        self.assertEqual(result.problem.problem, "Open WebUI session chat read failed.")
        self.assertIn("logs open-webui", result.problem.fix)

    def test_failed_control_revokes_all_not_found_answers(self) -> None:
        self.host.tenants = [sweep.tenant(A, FIRST), sweep.tenant(B)]
        self.front.overrides["GET", "/api/v1/users/all"] = sweep.Response(503, sweep.TITLE)
        result = self.stage_run()
        self.assertEqual((result.kept, result.gone), (2, 0))
        self.assertEqual((self.host.audit_sql, self.acts, self.calls_for("end")), ([], [], []))
        assert result.problem is not None
        self.assertIn("session chat read failed", result.problem.problem)
        self.assertIn("logs open-webui", result.problem.fix)

    def test_intent_precedes_uploads_and_all_ends_precede_closing(self) -> None:
        self.host.tenants = [sweep.tenant(B, SECOND), sweep.tenant(A, FIRST), sweep.tenant(C)]
        self.host.session_replies["end"] = deque(["2", "1"])
        result = self.stage_run(C)
        self.assertIsNone(result.problem)
        self.assertEqual((result.ended, result.bindings_asked, result.settled, result.audit_written), (2, 3, 2, 5))
        self.assertEqual([event for event, _ in self.events], [
            "tenants", "GET", "GET", "GET", "SQL", "upload", "end", "upload", "end", "settle", "settle", "tenants",
        ])
        intent, = self.rows("session_sweep")
        self.assertEqual((intent["actor_user_id"], intent["run_id"]), (sweep.ADMIN, RUN))
        self.assertEqual(intent["detail"], {"read": 3, "listed": 1, "kept": 0, "gone": [A, B]})
        self.assertEqual(self.acts, [(sweep.ALICE, FIRST, {A, B}), (sweep.ALICE, SECOND, {A, B})])
        for action in ("end", "settle"):
            calls = self.calls_for(action)
            self.assertEqual([call["v_chat_id"] for call in calls], [A, B])
            for call, identifier in zip(calls, (FIRST, SECOND), strict=True):
                self.assertEqual(json.loads(call["v_files"]), [{"id": identifier, "outcome": "gone"}])
                self.assertEqual((call["v_run_id"], call["v_release"]), (RUN, gideon.__version__))

    def test_refused_intent_leaves_every_upload_and_binding_for_a_rerun(self) -> None:
        self.host.tenants = [sweep.tenant(A, FIRST)]
        self.host.fail_writes = {0}
        result = self.stage_run()
        self.assertEqual((result.ended, result.audit_written, self.acts), (0, 0, []))
        self.assertEqual(self.host.session_calls, [("tenants", {})])
        self.assertEqual(self.host.committed_sql, [])
        self.assertEqual(result.problem, result.audit_problem)
        assert result.audit_problem is not None
        self.assertIn("intent audit write failed", result.audit_problem.problem)
        self.assertIn("logs postgres", result.audit_problem.fix)
        self.host.fail_writes.clear()
        self.assertEqual(self.stage_run().settled, 1)

    def test_missing_table_or_function_reports_apply_without_repeating_the_child_diagnostic(self) -> None:
        for state, missing in (("42P01", "table"), ("42883", "function")):
            with self.subTest(state=state):
                self.reset_case()
                self.host.session_replies["tenants"] = deque([None])
                self.host.session_stderr = f"ERROR: {state} {sweep.MESSAGE}"
                result = self.stage_run()
                assert result.problem is not None
                self.assertIn(missing, result.problem.problem)
                self.assertEqual(result.problem.fix, report.apply_fix())
                self.assertEqual(len(self.calls_for("tenants")), 1)
                self.assertEqual(self.host.audit_sql, [])

    def test_tenant_absent_at_end_is_left_alone_while_the_next_one_can_close(self) -> None:
        self.host.tenants = [sweep.tenant(A), sweep.tenant(B)]
        self.host.session_replies["end"] = deque(["absent", "0"])
        result = self.stage_run()
        self.assertIsNone(result.problem)
        self.assertEqual((result.ended, result.settled, result.audit_written), (1, 1, 3))
        self.assertEqual([call["v_chat_id"] for call in self.calls_for("settle")], [B])

    def test_each_terminal_reply_stops_its_own_poll_and_only_settled_writes(self) -> None:
        self.host.tenants = [sweep.tenant(chat) for chat in (A, B, C)]
        self.host.session_replies["settle"] = deque(["changed", "absent", "open", "waiting", "settled"])
        result = self.stage_run()
        self.assertIsNone(result.problem)
        self.assertEqual((result.settled, result.changed, result.waiting, result.audit_written), (1, 1, 0, 5))
        self.assertEqual([call["v_chat_id"] for call in self.calls_for("settle")], [A, B, C, C, C])
        self.assertEqual(self.sleeps, [sessionends._SETTLE_POLL_SECONDS] * 2)
        self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START)]
        self.assertEqual(self.stage_run().settled, 1)
        self.assertEqual(json.loads(self.calls_for("settle")[-1]["v_files"]), [{"id": FIRST, "outcome": "gone"}])

    def test_worker_wait_shares_one_bound_and_only_an_earlier_mark_is_overdue(self) -> None:
        interval = sessionends._SETTLE_POLL_SECONDS
        bound = sessionends._SETTLE_WAIT_SECONDS
        rounds = range(0, bound, interval)
        for age in (0, 1):
            with self.subTest(age=age):
                self.reset_case()
                self.host.tenants = [sweep.tenant(chat, ended_at=START - age, bindings=1) for chat in (A, B)]
                self.host.session_replies["end"] = deque(["1", "1"])
                self.host.session_replies["settle"] = deque(["waiting"] * (2 * len(rounds)))
                result = self.stage_run()
                self.assertEqual(self.elapsed, bound)
                self.assertEqual(self.sleeps, [min(interval, bound - offset) for offset in rounds])
                self.assertEqual(result.waiting, 2)
                self.assertEqual([call["v_chat_id"] for call in self.calls_for("settle")], [A, B] * len(rounds))
                self.assertEqual(len(self.calls_for("tenants")), 2)
                self.assertEqual(result.overdue, 2 * age)
                if age:
                    assert result.problem is not None
                    self.assertIn("earlier sweep", result.problem.problem)
                    self.assertIn(stack.logs_fix(sweep.RENDERED, WORKER_SERVICE_NAME), result.problem.fix)
                else:
                    self.assertIsNone(result.problem)
                self.host.tenants = [sweep.tenant(chat, ended_at=START) for chat in (A, B)]
                self.assertEqual(self.stage_run().settled, 2)

    def test_bad_answers_and_child_failures_have_fixes_and_never_close_on_an_error(self) -> None:
        for action, reply in (
            ("tenants", None), ("end", None), ("end", "-1"), ("end", "2147483648"),
            ("settle", None), ("settle", "unrecognized"), ("settle", "settled\nsettled"),
        ):
            with self.subTest(action=action, reply=reply):
                self.reset_case()
                self.host.tenants = [sweep.tenant(A)]
                self.host.session_replies[action] = deque([reply])
                result = self.stage_run()
                assert result.problem is not None
                self.assertIn("tenant read" if action == "tenants" else action, result.problem.problem)
                self.assertIn("logs postgres", result.problem.fix)
                self.assertEqual(result.settled, 0)
                self.assertEqual(result.failed, int(action == "end"))
                if action != "settle":
                    self.assertEqual(self.calls_for("settle"), [])
                self.assertEqual(self.stage_run().settled, 1)

    def test_failed_end_leaves_its_peer_free_to_close_and_the_next_sweep_retries(self) -> None:
        self.host.tenants = [sweep.tenant(A, FIRST), sweep.tenant(B, SECOND)]
        self.host.session_replies["end"] = deque([None, "1"])
        result = self.stage_run()
        self.assertEqual((result.failed, result.ended, result.settled), (1, 1, 1))
        self.assertEqual([call["v_chat_id"] for call in self.calls_for("end")], [A, B])
        self.assertEqual([call["v_chat_id"] for call in self.calls_for("settle")], [B])
        self.host.tenants = [sweep.tenant(A, FIRST)]
        self.assertEqual(self.stage_run().settled, 1)
        self.assertEqual([call["v_chat_id"] for call in self.calls_for("settle")], [B, A])

    def test_closing_read_alone_decides_overdue_even_when_a_claim_is_held(self) -> None:
        for bindings in (0, 1):
            with self.subTest(bindings=bindings):
                self.reset_case()
                self.front.uploads[FIRST] = {"id": FIRST, "user_id": sweep.ALICE}
                self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START - 1, bindings=1)]
                self.host.session_replies["tenants"] = deque([
                    reading(*self.host.tenants), reading(sweep.tenant(A, FIRST, ended_at=START - 1, bindings=bindings)),
                ])
                self.host.session_replies["file_claim"] = deque(["held"])
                code, out, err = self.sweep()
                self.assertEqual((code, err), (bindings, ""), out)
                self.assertEqual(self.counts("sessions")["holding"], 1)
                self.assertEqual(self.counts("sessions")["overdue"], bindings)
                self.assertEqual(self.calls_for("settle"), [])
                self.assertEqual(self.stage("sessions").ok, not bindings)
                if bindings:
                    self.assertIn(stack.logs_fix(sweep.RENDERED, WORKER_SERVICE_NAME), self.stage("sessions").fix)

    def test_failed_final_read_fails_the_stage_and_keeps_the_committed_close(self) -> None:
        self.host.session_replies["tenants"] = deque([reading(sweep.tenant(A)), None])
        result = self.stage_run()
        self.assertEqual((result.settled, result.audit_written), (1, 3))
        assert result.problem is not None
        self.assertIn("tenant read failed", result.problem.problem)
        self.assertIn("logs postgres", result.problem.fix)
        self.assertEqual(self.stage_run().read, 0)
        self.assertEqual(len(self.calls_for("settle")), 1)

    def test_settle_can_be_retried_after_worker_finished_without_repeating_the_end_audit(self) -> None:
        self.host.tenants = [sweep.tenant(A, FIRST)]
        self.host.session_replies["end"] = deque(["1"])
        self.host.session_replies["settle"] = deque([None])
        first = self.stage_run()
        self.assertIsNotNone(first.problem)
        self.assertEqual((first.ended, first.settled, first.audit_written), (1, 0, 2))
        self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START - 1)]
        second = self.stage_run()
        self.assertIsNone(second.problem)
        self.assertEqual((second.ended, second.settled, second.audit_written), (1, 1, 2))
        self.assertEqual(self.settle_calls_without_ending(), self.calls_for("end"))


class Uploads(sweep.SweepCase):
    """Chat expiry and file retention use the same frontend and record over successive nights."""

    def record_upload(self, identifier: str, owner: str = sweep.ALICE) -> None:
        self.front.uploads[identifier] = {
            "id": identifier, "user_id": owner, "filename": sweep.FILENAME, "data": {"content": sweep.MESSAGE},
        }

    def next_night(self) -> None:
        self.stages.clear()
        self.events.clear()
        self.front.requests.clear()
        self.host.committed_sql.clear()
        self.host.session_calls.clear()

    def assert_outcomes(self, action: str, expected: dict[str, list[dict[str, str]]]) -> None:
        calls = self.calls_for(action)
        self.assertEqual([call["v_chat_id"] for call in calls], sorted(expected))
        intent = self.rows("session_sweep")[-1]
        for call in calls:
            self.assertEqual(call["v_run_id"], intent["run_id"])
            self.assertEqual(call["v_release"], gideon.__version__)
            self.assertEqual(json.loads(call["v_files"]), expected[call["v_chat_id"]])

    def test_all_file_outcomes_and_only_deletable_files_claimed_for_every_missing_tenant(self) -> None:
        named, knowledge, foreign, deleted, missing = (
            sweep.MESSAGE_UPLOAD, sweep.TOP_UPLOAD, sweep.SHARED_UPLOAD, sweep.NEXT_UPLOAD, sweep.UPLOAD,
        )
        self.host.tenants = [
            sweep.tenant(C), sweep.tenant(B), sweep.tenant(A, named, knowledge, foreign, deleted, missing),
        ]
        self.front.add_chat(C, START, file_ids=(named,))
        self.front.knowledge = {"fixture-library": [knowledge]}
        self.record_upload(knowledge)
        self.record_upload(foreign, sweep.BOB)
        self.record_upload(deleted)
        out = self.assert_success()
        self.assertEqual(self.front.requests.count(("GET", f"/api/v1/chats/{C}")), 1)
        claim, = self.calls_for("file_claim")
        self.assertEqual(claim["v_file_id"], deleted)
        self.assertEqual(json.loads(claim["v_ending_chat_ids"]), [A, B])
        self.assertEqual(set(self.front.uploads), {foreign, named, knowledge})
        self.assertEqual([route for method, route in self.front.requests if method == "DELETE"],
                         [f"/api/v1/files/{deleted}"])
        self.assertLess(next(i for i, (kind, _) in enumerate(self.events) if kind == "file_claim"),
                        self.events.index(("DELETE", f"/api/v1/files/{deleted}")))
        expected = {
            A: [
                {"id": named, "outcome": "kept", "reason": "still-named"},
                {"id": knowledge, "outcome": "kept", "reason": "knowledge"},
                {"id": foreign, "outcome": "kept", "reason": "other-owner"},
                {"id": deleted, "outcome": "deleted"}, {"id": missing, "outcome": "gone"},
            ],
            B: [],
        }
        self.assert_outcomes("end", expected)
        self.assert_outcomes("settle", expected)
        self.assertEqual(self.counts("sessions")["files-kept"], 3)
        self.assertEqual(self.counts("sessions")["files-gone"], 1)
        self.assertEqual(self.counts("sessions")["files-deleted"], 1)
        self.assertEqual(self.counts("sessions")["settled"], 2)
        self.assertEqual(self.counts("audit")["written"], sum(map(len, sweep.audit_batches(self.host))) + 4)
        for secret in (sweep.TITLE, sweep.MESSAGE, sweep.FILENAME, sweep.KB_NAME):
            for text in (out, repr(self.stages), repr(self.events), repr(self.host.session_calls)):
                self.assertNotIn(secret, text)

    def test_reader_alone_never_deletes_another_accounts_upload(self) -> None:
        self.record_upload(FIRST)
        # The uploader created the chat, but only the reader named the file on a turn.
        self.host.tenants = [dict(sweep.tenant(B, FIRST, owner=sweep.BOB), created_by=sweep.ALICE)]
        self.assert_success()
        self.assertEqual(self.calls_for("file_claim"), [])
        self.assertEqual(self.front.uploads.keys(), {FIRST})
        self.assertNotIn(("DELETE", f"/api/v1/files/{FIRST}"), self.front.requests)
        self.assert_outcomes("settle", {B: [{"id": FIRST, "outcome": "kept", "reason": "other-owner"}]})

    def test_record_only_reader_holds_the_upload_until_both_accounts_chats_are_gone(self) -> None:
        self.record_upload(FIRST)
        self.front.add_chat(A, self.boundary - 1, file_ids=(FIRST,))
        self.front.add_chat(B, START, owner=sweep.BOB)
        reader = sweep.tenant(B, FIRST, owner=sweep.BOB)
        self.host.tenants = [sweep.tenant(A, FIRST), reader]
        self.host.session_replies["file_claim"] = deque(["held", "held"])
        self.assert_success()
        held = [{"id": FIRST, "outcome": "kept", "reason": "session"}]
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], held)
        self.assert_outcomes("end", {A: held})
        self.assertEqual(self.counts("sessions")["holding"], 1)
        self.assertEqual(self.calls_for("settle"), [])
        self.assertIn(FIRST, self.front.uploads)
        self.assertEqual([json.loads(v["v_ending_chat_ids"]) for v in self.calls_for("file_claim")], [[A], [A]])
        self.assertNotIn(("DELETE", f"/api/v1/files/{FIRST}"), self.front.requests)
        self.assertNotIn(("GET", f"/api/v1/chats/{B}"), self.front.requests)
        self.next_night()
        del self.front.chats[B]
        self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START - 1), reader]
        self.assert_success()
        claim, = self.calls_for("file_claim")
        self.assertEqual(claim["v_file_id"], FIRST)
        self.assertEqual(json.loads(claim["v_ending_chat_ids"]), [A, B])
        self.assertEqual(self.front.requests.count(("DELETE", f"/api/v1/files/{FIRST}")), 1)
        self.assertNotIn(FIRST, self.front.uploads)
        outcomes = {A: [{"id": FIRST, "outcome": "deleted"}], B: [{"id": FIRST, "outcome": "gone"}]}
        self.assert_outcomes("end", outcomes)
        self.assert_outcomes("settle", outcomes)
        self.assertEqual(self.counts("sessions")["settled"], 2)

    def test_named_upload_another_chat_records_keeps_the_uploaders_record(self) -> None:
        self.record_upload(FIRST)
        self.front.add_chat(C, START, file_ids=(FIRST,))
        self.front.add_chat(B, START, owner=sweep.BOB)
        self.host.tenants = [sweep.tenant(A, FIRST), sweep.tenant(B, FIRST, owner=sweep.BOB)]
        self.host.session_replies["settle"] = deque(["held\n"])
        self.assert_success()
        named = {A: [{"id": FIRST, "outcome": "kept", "reason": "still-named"}]}
        self.assert_outcomes("end", named)
        self.assert_outcomes("settle", named)
        self.assertEqual([json.loads(call["v_ending_chat_ids"]) for call in self.calls_for("settle")], [[A]])
        self.assertEqual((self.counts("sessions")["holding"], self.counts("sessions")["settled"]), (1, 0))
        self.assertEqual(self.calls_for("file_claim"), [])
        self.assertIn(FIRST, self.front.uploads)

    def test_owner_reference_failure_protects_every_upload_but_bindings_still_end(self) -> None:
        for route in (f"/api/v1/chats/{C}", "/api/v1/knowledge/?page=1"):
            with self.subTest(route=route):
                self.reset_case()
                self.front.add_chat(C, START)
                self.front.overrides["GET", route] = sweep.Response(503, sweep.TITLE)
                self.host.tenants = [sweep.tenant(A, FIRST), sweep.tenant(B, SECOND)]
                self.record_upload(FIRST)
                self.record_upload(SECOND)
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(self.front.requests.count(("GET", route)), 1)
                self.assertEqual(self.counts("sessions")["files-failed"], 2)
                self.assertEqual(self.calls_for("file_claim"), [])
                self.assertEqual(self.calls_for("settle"), [])
                self.assertEqual(set(self.front.uploads), {FIRST, SECOND})
                self.assert_outcomes("end", {
                    A: [{"id": FIRST, "outcome": "failed"}], B: [{"id": SECOND, "outcome": "failed"}],
                })
                self.assertIn("logs open-webui", self.stage("sessions").fix)
                self.assertNotIn(sweep.TITLE, out)

    def test_stop_after_claim_leaves_the_upload_for_a_new_decision_on_rerun(self) -> None:
        self.record_upload(FIRST)
        self.host.tenants = [sweep.tenant(A, FIRST)]
        path = f"/api/v1/files/{FIRST}"
        self.front.overrides["DELETE", path] = RuntimeError("fixture sweep stopped")
        with self.assertRaisesRegex(RuntimeError, "fixture sweep stopped"):
            self.sweep()
        self.assertEqual(len(self.calls_for("file_claim")), 1)
        self.assertIn(FIRST, self.front.uploads)
        self.assertEqual(self.calls_for("end"), [])
        self.next_night()
        self.front.overrides.clear()
        self.assert_success()
        self.assertEqual(len(self.calls_for("file_claim")), 1)
        self.assertNotIn(FIRST, self.front.uploads)
        self.assert_outcomes("settle", {A: [{"id": FIRST, "outcome": "deleted"}]})

    def test_failed_claim_or_delete_defers_close_and_the_next_sweep_can_delete(self) -> None:
        for failure in ("claim", "delete", "read"):
            with self.subTest(failure=failure):
                self.reset_case()
                self.record_upload(FIRST)
                self.host.tenants = [sweep.tenant(A, FIRST)]
                path = f"/api/v1/files/{FIRST}"
                if failure == "claim":
                    self.host.session_replies["file_claim"] = deque([None])
                else:
                    method = "DELETE" if failure == "delete" else "GET"
                    self.front.overrides[method, path] = sweep.Response(503, sweep.FILENAME)
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual((self.counts("sessions")["files-failed"], self.counts("sessions")["ended"]), (1, 1))
                self.assertEqual(self.calls_for("settle"), [])
                self.assert_outcomes("end", {A: [{"id": FIRST, "outcome": "failed"}]})
                if failure != "delete":
                    self.assertNotIn(("DELETE", path), self.front.requests)
                self.assertEqual(len(self.calls_for("file_claim")), int(failure != "read"))
                self.assertIn("logs postgres" if failure == "claim" else "logs open-webui", self.stage("sessions").fix)
                for secret in (sweep.FILENAME, sweep.TITLE, sweep.MESSAGE):
                    self.assertNotIn(secret, out + err + repr(self.stages) + repr(self.host.session_calls))
                self.next_night()
                self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START - 1)]
                self.front.overrides.clear()
                self.assert_success()
                self.assert_outcomes("settle", {A: [{"id": FIRST, "outcome": "deleted"}]})
                self.assertNotIn(FIRST, self.front.uploads)

    def test_successful_delete_after_an_earlier_mark_still_writes_an_end_row(self) -> None:
        self.record_upload(FIRST)
        self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START - 1)]
        self.assert_success()
        self.assertEqual(self.counts("audit")["written"], sum(map(len, sweep.audit_batches(self.host))) + 2)
        self.assert_outcomes("end", {A: [{"id": FIRST, "outcome": "deleted"}]})
        self.assertEqual(self.calls_for("end"), self.settle_calls_without_ending())

    def test_interruption_before_end_replays_gone_without_an_extra_end_row(self) -> None:
        for marked in (False, True):
            with self.subTest(marked=marked):
                self.reset_case()
                self.record_upload(FIRST)
                self.host.tenants = [sweep.tenant(A, FIRST, ended_at=START - 1 if marked else None)]
                self.host.session_replies["end"] = deque([None])
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(self.counts("sessions")["failed"], 1)
                self.assertEqual(self.calls_for("settle"), [])
                self.assertNotIn(FIRST, self.front.uploads)
                self.assert_outcomes("end", {A: [{"id": FIRST, "outcome": "deleted"}]})
                self.assertIn("logs postgres", self.stage("sessions").fix)
                previous_run = self.calls_for("end")[0]["v_run_id"]
                self.next_night()
                self.assert_success()
                gone = {A: [{"id": FIRST, "outcome": "gone"}]}
                self.assert_outcomes("end", gone)
                self.assert_outcomes("settle", gone)
                self.assertNotEqual(self.calls_for("end")[0]["v_run_id"], previous_run)
                self.assertEqual(self.counts("audit")["written"], sum(map(len, sweep.audit_batches(self.host))) + 2 - marked)
                self.assertNotIn(("DELETE", f"/api/v1/files/{FIRST}"), self.front.requests)
