"""Document removal needs a complete reading and an intent before the first pass."""

import contextlib
import io
import json
import re
from collections import deque
from pathlib import Path
from typing import Any
from unittest.mock import patch

import test_retention_sweep as sweep

import gideon
from gideon.host import documentends, owui, report, stack
from gideon.host.render.worker import WORKER_SERVICE_NAME

A, B, C = ("a" * 64, "b" * 64, "c" * 64)
RUN = "10000000-0000-4000-8000-000000000000"
CONTROL = ("GET", "/api/v1/users/all")


def file_read(identifier: str) -> tuple[str, str]:
    return "GET", f"/api/v1/files/{identifier}/process/status?stream=false"


def candidate(doc_id: str, *files: str, member: bool = False, status: str = "ready") -> dict[str, Any]:
    return {"doc_id": doc_id, "status": status, "is_member": member, "file_ids": list(files)}


def reading(*rows: dict[str, Any]) -> str:
    return "".join(json.dumps(row) + "\n" for row in rows)


class Stage(sweep.SweepCase):
    def stage_run(self) -> documentends.DocumentResult:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = documentends.run(
                self.host, sweep.RENDERED, sweep.FakeClient(self.front, token=sweep.TOKEN),
                run_id=RUN, actor_user_id=sweep.ADMIN,
            )
        for secret in (sweep.MESSAGE, sweep.TITLE, sweep.FILENAME):
            for text in (
                out.getvalue(), err.getvalue(), repr(result), repr(result.problem), repr(result.audit_problem),
                documentends.counts_text(result), repr(self.host.document_calls), *self.host.audit_sql,
            ):
                self.assertNotIn(secret, text)
        return result

    def removals(self) -> list[str]:
        return [args["v_doc_id"] for action, args in self.host.document_calls if action == "remove"]

    def test_audit_kinds_and_answers_match_the_record(self) -> None:
        migration = Path(__file__).resolve().parents[1] / "migrations/0107_document_removal.sql"
        sql = migration.read_text()
        kind, = re.findall(r"VALUES \(p_run_id, '([^']+)'", sql)
        self.assertEqual(documentends.REMOVED_KIND, kind)
        self.assertEqual(documentends.SWEEP_KIND, "document_sweep")
        removal = sql.split("FUNCTION public.document_remove(")[1].split("$function$;")[0]
        words = re.findall(r"RETURN '([a-z]+)';", removal)
        rows = [candidate(f"{index:064x}") for index in range(len(words))]
        self.host.document_replies["candidates"] = deque([reading(*rows)])
        # A removal gives the member one more pass, when another sweep may have taken it.
        replies = [*words, "absent"]
        self.host.document_replies["remove"] = deque(replies)
        result = self.stage_run()
        self.assertIsNone(result.problem)
        # The member's second answer is its last, so it counts there alone.
        expected = {word: words.count(word) for word in words}
        expected["member"] -= 1
        expected["absent"] += 1
        for word in words:
            self.assertEqual(getattr(result, word), expected[word])
        self.assertEqual(sum(expected.values()), result.asked)
        self.assertEqual(result.audit_written, 1 + result.removed)

    def test_waiting_is_normal_and_a_reask_reports_the_worker_without_stopping_removals(self) -> None:
        for asked in (0, 3):
            with self.subTest(asked=asked):
                self.reset_case()
                self.host.document_replies["drops_ask"] = deque([f"2|{asked}\n"])
                self.host.document_replies["candidates"] = deque([reading(candidate(A))])
                result = self.stage_run()
                self.assertEqual((result.drops_waiting, result.drops_asked), (2, asked))
                self.assertEqual((result.removed, result.audit_written), (1, 2))
                self.assertIsNone(result.audit_problem)
                self.assertEqual(self.removals(), [A])
                if asked:
                    assert result.problem is not None
                    self.assertEqual(result.problem.problem, "A document's home points remain after an earlier run.")
                    self.assertIn(stack.logs_fix(sweep.RENDERED, WORKER_SERVICE_NAME), result.problem.fix)
                else:
                    self.assertIsNone(result.problem)

    def test_failed_or_malformed_drop_ask_never_blocks_the_candidate_read_or_removal(self) -> None:
        for bad in (
            None, "", "\n", "0", "0|", "|0", "0|0|1", "0|0\n0|0\n", "0|0\n\n", "-1|0", "0|+1", "1.0|0",
            "01|0", "0|01", " 0|1", "0|1 ", "０|0", f"{2**63}|0", f"0|{2**63}", sweep.MESSAGE,
        ):
            with self.subTest(reply=bad):
                self.reset_case()
                self.host.document_replies["drops_ask"] = deque([bad])
                self.host.document_replies["candidates"] = deque([reading(candidate(A))])
                result = self.stage_run()
                assert result.problem is not None
                self.assertIn("logs postgres", result.problem.fix)
                self.assertEqual((result.drops_waiting, result.drops_asked), (0, 0))
                self.assertEqual((result.removed, result.audit_written), (1, 2))
                self.assertEqual(self.removals(), [A])

    def test_reask_preserves_the_first_problem_and_a_later_intent_failure_still_reaches_audit(self) -> None:
        self.host.document_replies["drops_ask"] = deque(["0|1", "0|1"])
        self.host.document_replies["candidates"] = deque([None, reading(candidate(A))])
        self.host.fail_writes = {0}
        first = self.stage_run()
        assert first.problem is not None
        self.assertIn(stack.logs_fix(sweep.RENDERED, WORKER_SERVICE_NAME), first.problem.fix)
        second = self.stage_run()
        self.assertEqual(second.problem, first.problem)
        self.assertIsNotNone(second.audit_problem)
        self.assertEqual(self.removals(), [])

    def test_invalid_row_refuses_the_entire_reading_and_a_fresh_read_can_proceed(self) -> None:
        row = candidate(B)
        file = sweep.UPLOAD
        bad_files: list[object] = [
            None, {}, file, [None], [{}], [1], [file, file], [sweep.TOP_UPLOAD, sweep.MESSAGE_UPLOAD],
            [sweep.FILENAME], [file + "\n"], [file.replace("-4", "-3")],
            [file.replace("-8", "-7")], [file[:-1]], ["A" + file[1:]],
        ]
        invalid = [
            "\n", "{", "null", "[]", json.dumps(sweep.TITLE), reading(candidate(A)),
            '{"status":"failed",' + json.dumps(row)[1:],
            *(reading({k: v for k, v in row.items() if k != key}) for key in row),
            *(reading(dict(row, **changes)) for changes in (
                {"name": sweep.FILENAME}, {"doc_id": None}, {"doc_id": B.upper()}, {"doc_id": B + "\n"},
                {"doc_id": B[:-1]}, {"doc_id": B + "0"}, {"doc_id": "g" * 64},
                {"status": None}, {"status": "processing"}, {"status": sweep.MESSAGE},
                {"is_member": 1}, {"is_member": None}, {"is_member": "false"},
            )),
            *(reading(dict(row, file_ids=value)) for value in bad_files),
        ]
        for line in invalid:
            with self.subTest(line=line):
                self.reset_case()
                self.host.document_replies["candidates"] = deque([reading(candidate(A)) + line, reading(candidate(A))])
                result = self.stage_run()
                assert result.problem is not None
                self.assertIn("invalid rows", result.problem.problem)
                self.assertIn("logs postgres", result.problem.fix)
                self.assertEqual(self.host.document_calls, [("drops_ask", {}), ("candidates", {})])
                self.assertEqual((self.front.requests, self.host.audit_sql), ([], []))
                self.assertEqual(self.stage_run().removed, 1)

    def test_empty_and_present_only_readings_need_no_intent(self) -> None:
        for rows in ([], [candidate(A, sweep.UPLOAD), candidate(B, sweep.MESSAGE_UPLOAD, sweep.TOP_UPLOAD)]):
            with self.subTest(rows=rows):
                self.reset_case()
                self.host.document_replies["candidates"] = deque([reading(*rows)])
                files = sorted(identifier for row in rows for identifier in row["file_ids"])
                for identifier in files:
                    self.front.uploads[identifier] = {"name": sweep.FILENAME, "data": sweep.MESSAGE}
                result = self.stage_run()
                self.assertEqual(result, documentends.DocumentResult(read=len(rows), file_held=len(rows)))
                self.assertIn(f"file-held={len(rows)}", documentends.counts_text(result))
                self.assertEqual(self.front.requests, [file_read(identifier) for identifier in files])
                self.assertEqual((self.host.audit_sql, self.removals()), ([], []))

    def test_intent_precedes_the_ordered_calls_and_only_names_those_asked(self) -> None:
        rows = reading(candidate(C, status="withdrawn"), candidate(A, status="failed"))
        self.host.document_replies["candidates"] = deque([rows])
        result = self.stage_run()
        self.assertEqual(result, documentends.DocumentResult(read=2, asked=2, removed=2, audit_written=3))
        self.assertEqual(self.front.requests, [])
        self.assertEqual([name for name, _ in self.events], ["drops_ask", "candidates", "SQL", "remove", "remove"])
        intent, = self.rows(documentends.SWEEP_KIND)
        self.assertEqual((intent["actor_user_id"], intent["run_id"]), (sweep.ADMIN, RUN))
        self.assertEqual(intent["detail"], {"read": 2, "file_held": 0, "unread": 0, "asked": [A, C]})
        self.assertEqual([values for action, values in self.host.document_calls if action == "remove"], [
            {"v_doc_id": doc_id, "v_gone_file_ids": "[]", "v_run_id": RUN, "v_release": gideon.__version__}
            for doc_id in (A, C)
        ])

    def test_shared_missing_file_is_read_once_and_each_call_receives_its_own_confirmed_ids(self) -> None:
        first, second = sweep.MESSAGE_UPLOAD, sweep.TOP_UPLOAD
        self.host.document_replies["candidates"] = deque([reading(candidate(B, second), candidate(A, first, second))])
        self.front.overrides[file_read(first)] = sweep.Response(404, {"detail": sweep.MESSAGE})
        result = self.stage_run()
        self.assertEqual(result, documentends.DocumentResult(read=2, asked=2, removed=2, audit_written=3))
        self.assertEqual(self.front.requests, [file_read(first), file_read(second), CONTROL])
        self.assertLess(self.events.index(CONTROL), next(i for i, (name, _) in enumerate(self.events) if name == "SQL"))
        self.assertEqual([
            (args["v_doc_id"], json.loads(args["v_gone_file_ids"]))
            for action, args in self.host.document_calls if action == "remove"
        ], [(A, [first, second]), (B, [second])])

    def test_failed_reads_never_confirm_absence_or_trigger_a_control_on_their_own(self) -> None:
        request = file_read(sweep.UPLOAD)
        for reply in (
            sweep.Response(401, {"detail": sweep.MESSAGE}), sweep.Response(403), sweep.Response(503, sweep.TITLE),
            sweep.Response(204), sweep.Response(200, None), sweep.Response(200, [sweep.FILENAME]),
            sweep.Response(200, sweep.MESSAGE), owui.OwuiError(sweep.MESSAGE), OSError(sweep.FILENAME),
        ):
            with self.subTest(reply=type(reply).__name__):
                self.reset_case()
                self.host.document_replies["candidates"] = deque([reading(candidate(A, sweep.UPLOAD))])
                self.front.overrides[request] = reply
                result = self.stage_run()
                assert result.problem is not None
                self.assertIn(stack.logs_fix(sweep.RENDERED, "open-webui"), result.problem.fix)
                self.assertEqual((result.unread, result.asked, result.audit_written), (1, 0, 0))
                self.assertIn("unread=1", documentends.counts_text(result))
                self.assertEqual((self.front.requests, self.host.audit_sql, self.removals()), ([request], [], []))

    def test_present_and_failed_files_hold_only_their_own_documents_and_the_intent_counts_both(self) -> None:
        present, missing, failed = sweep.MESSAGE_UPLOAD, sweep.TOP_UPLOAD, sweep.SHARED_UPLOAD
        self.host.document_replies["candidates"] = deque([reading(
            candidate(A, present, missing), candidate(B, missing, failed), candidate(C, missing),
        )])
        self.front.uploads[present] = {"name": sweep.FILENAME, "body": sweep.MESSAGE}
        self.front.overrides[file_read(failed)] = sweep.Response(401, sweep.MESSAGE)
        result = self.stage_run()
        assert result.problem is not None
        self.assertIn(stack.logs_fix(sweep.RENDERED, "open-webui"), result.problem.fix)
        self.assertEqual(self.front.requests, [file_read(present), file_read(missing), file_read(failed), CONTROL])
        self.assertEqual((result.file_held, result.unread, result.asked, result.removed), (1, 1, 1, 1))
        self.assertEqual(self.removals(), [C])
        intent, = self.rows(documentends.SWEEP_KIND)
        self.assertEqual(intent["detail"], {"read": 3, "file_held": 1, "unread": 1, "asked": [C]})

    def test_failed_control_withholds_every_missing_file_but_allows_a_fileless_document(self) -> None:
        first, second = sweep.MESSAGE_UPLOAD, sweep.TOP_UPLOAD
        for reply in (sweep.Response(401, sweep.MESSAGE), sweep.Response(200, [sweep.TITLE]), OSError(sweep.MESSAGE)):
            with self.subTest(reply=type(reply).__name__):
                self.reset_case()
                self.host.document_replies["candidates"] = deque([reading(
                    candidate(A, first), candidate(B, second), candidate(C),
                )])
                self.front.overrides[CONTROL] = reply
                result = self.stage_run()
                assert result.problem is not None
                self.assertIn("control read", result.problem.problem)
                self.assertIn(stack.logs_fix(sweep.RENDERED, "open-webui"), result.problem.fix)
                self.assertEqual(self.front.requests, [file_read(first), file_read(second), CONTROL])
                self.assertEqual(self.removals(), [C])
                self.assertEqual((result.unread, result.asked, result.removed), (2, 1, 1))
                intent, = self.rows(documentends.SWEEP_KIND)
                self.assertEqual(intent["detail"], {"read": 3, "file_held": 0, "unread": 2, "asked": [C]})

    def test_failed_intent_asks_nothing_and_the_next_run_writes_before_asking(self) -> None:
        self.host.document_replies["candidates"] = deque([reading(candidate(A))] * 2)
        self.host.fail_writes = {0}
        result = self.stage_run()
        self.assertEqual(result.problem, result.audit_problem)
        self.assertIsNotNone(result.audit_problem)
        self.assertEqual((result.asked, result.audit_written, self.removals()), (0, 0, []))
        self.assertEqual(self.stage_run().removed, 1)
        self.assertEqual(len(self.rows(documentends.SWEEP_KIND)), 1)

    def test_only_progress_reopens_members_and_a_rerun_finds_only_remaining_rows(self) -> None:
        rows = reading(candidate(A, member=True), candidate(B))
        for container, answers in (("removed", ["member", "removed", "removed"]), ("held", ["member", "held"])):
            with self.subTest(container=container):
                self.reset_case()
                self.host.document_replies["candidates"] = deque([rows])
                self.host.document_replies["remove"] = deque(answers)
                result = self.stage_run()
                self.assertIsNone(result.problem)
                self.assertEqual(self.removals(), [A, B, A] if container == "removed" else [A, B])
                # Each document counts once, under its last answer.
                expected = (2, 0, 2, 0) if container == "removed" else (2, 1, 0, 1)
                self.assertEqual((result.asked, result.member, result.removed, result.held), expected)
                self.assertEqual(result.member + result.removed + result.held, result.asked)
                self.assertEqual(result.audit_written, 1 + result.removed)
                self.assertEqual(self.stage_run(), documentends.DocumentResult())
                self.assertEqual(len(self.rows(documentends.SWEEP_KIND)), 1)

    def test_failed_and_malformed_calls_leave_the_next_document_and_preserve_the_first_problem(self) -> None:
        self.host.document_replies["candidates"] = deque([
            reading(candidate(A), candidate(B), candidate(C)), reading(candidate(A)),
        ])
        self.host.document_replies["remove"] = deque([None, sweep.MESSAGE, "removed", "absent"])
        result = self.stage_run()
        assert result.problem is not None
        self.assertIn("exit code", result.problem.problem)
        self.assertEqual(self.removals(), [A, B, C])
        self.assertEqual((result.failed, result.removed, result.audit_written), (2, 1, 2))
        self.assertEqual(self.stage_run().absent, 1)
        self.assertEqual(self.removals(), [A, B, C, A])

    def test_missing_record_objects_require_apply_and_a_child_that_cannot_start_requires_logs(self) -> None:
        for action in ("drops_ask", "candidates", "remove"):
            for state, missing in (("42P01", "table"), ("42883", "function")):
                with self.subTest(action=action, state=state):
                    self.reset_case()
                    self.host.document_replies["candidates"] = deque([reading(candidate(A))])
                    self.host.document_replies[action] = deque([None])
                    self.host.document_stderr = f"ERROR: {state} {sweep.MESSAGE}"
                    result = self.stage_run()
                    assert result.problem is not None
                    self.assertIn(missing, result.problem.problem)
                    self.assertEqual(result.problem.fix, report.apply_fix())
                    self.assertEqual(result.failed, int(action == "remove"))
                    self.assertEqual(len(self.removals()), int(action != "candidates"))
                    self.assertEqual(result.removed, int(action == "drops_ask"))
        self.reset_case()
        with patch.object(self.host, "run", side_effect=OSError(sweep.MESSAGE)) as child:
            result = self.stage_run()
        self.assertEqual(child.call_count, 2)
        assert result.problem is not None
        self.assertIn("logs postgres", result.problem.fix)

    def test_sweep_counts_both_writers_and_reports_an_intent_failure_on_both_rows(self) -> None:
        intent_index = 0
        for failed in (False, True):
            with self.subTest(failed=failed):
                self.reset_case()
                self.host.document_replies["candidates"] = deque([reading(candidate(A))])
                if failed:
                    self.host.fail_writes = {intent_index}
                code, out, err = self.sweep()
                self.assertEqual((code, err), (int(failed), ""), out)
                self.assertEqual(self.stage("documents").ok, not failed)
                self.assertEqual(self.stage("audit").ok, not failed)
                self.assertEqual(self.counts("documents")["removed"], int(not failed))
                batches = sweep.audit_batches(self.host)
                self.assertEqual(self.counts("audit")["written"], sum(map(len, batches)) + int(not failed))
                if not failed:
                    intent_index, = [
                        index for index, batch in enumerate(batches)
                        if any(row["kind"] == documentends.SWEEP_KIND for row in batch)
                    ]
                self.assertNotIn(sweep.MESSAGE, out)
