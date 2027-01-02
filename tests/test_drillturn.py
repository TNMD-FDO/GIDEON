"""Contracts for the drill's request, door reply, and turn-log read."""

import json
import re
import subprocess
import unittest
from collections.abc import Mapping
from http import HTTPStatus
from typing import cast, get_args
from unittest.mock import Mock
from uuid import UUID, uuid4

from gideon.evaluation import research_door
from gideon.evaluation.turns import door, doorclient
from gideon.host import drillturn, stack, stages
from gideon.host.engine import RUN_TIMEOUT_MARGIN_SECONDS
from gideon.host.render.api import API_SECRET_NAME, API_SERVICE_NAME
from gideon.host.render.drill import DRILL_ROOT
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.turn import citation, events, freeform, hold, kinds, notice, turnlog
from gideon.turn.states import State, TurnFailure

TEXT = "fictitious private text from the door"
API_KEY = "fictitious-secret-key"
ELAPSED = {"kind": "elapsed", "seconds": 1.25}
END = {"kind": "end", "done": False}


def _head(status: int, media_type: str) -> dict[str, object]:
    return {"kind": "head", "status": status, "media_type": media_type}


def _body(value: Mapping[str, object]) -> dict[str, object]:
    return {"kind": "body", "text": json.dumps(value)}


def _event(wire: bytes) -> dict[str, object]:
    name, data, *_ = wire.decode().splitlines()
    return {
        "kind": "event", "name": name.removeprefix("event: "),
        "offset": 0.5, "payload": data.removeprefix("data: "),
    }


def _host(stdout: str = "", *, returncode: int = 0, stderr: str = "") -> Mock:
    io = Mock(spec=Host)
    io.run.return_value = subprocess.CompletedProcess([], returncode, stdout, stderr)
    return io


class Door(unittest.TestCase):
    def _reply(self, *records: Mapping[str, object], returncode: int = 0) -> drillturn.TurnReply:
        io = _host("".join(json.dumps(record) + "\n" for record in records), returncode=returncode, stderr=TEXT)
        _, reply = drillturn.send(io)
        self.assertNotIn(TEXT, repr(reply))
        self.assertNotIn(drillturn.QUESTION, repr(reply))
        return reply

    def test_request_uses_the_mounted_key_path_and_a_fresh_message_id(self) -> None:
        io = _host(returncode=doorclient.KEY_FILE_EXIT_CODE, stderr=API_KEY)
        one, reply = drillturn.send(io)
        two, _ = drillturn.send(io)
        self.assertNotEqual(one, two)
        for message_id, call in zip((one, two), io.run.call_args_list, strict=True):
            with self.subTest(message_id=message_id):
                self.assertEqual(str(UUID(message_id)), message_id)
                argv, = call.args
                self.assertEqual(argv, stack.exec_argv(
                    DRILL_ROOT, API_SERVICE_NAME, "python3", "-m", doorclient.__name__,
                    f"/run/secrets/{API_SECRET_NAME}", f"http://127.0.0.1:{ENGINE_PORT}{research_door.TURN_PATH}",
                    str(drillturn.TURN_DEADLINE_SECONDS),
                ))
                request = call.kwargs["input"]
                self.assertEqual(json.loads(request), {
                    "headers": door.identity_headers(),
                    "body": {"message": drillturn.QUESTION, "message_id": message_id},
                })
                self.assertNotIn(API_KEY, "".join(argv) + request)
                self.assertEqual(
                    call.kwargs["timeout"], drillturn.TURN_DEADLINE_SECONDS + RUN_TIMEOUT_MARGIN_SECONDS,
                )
        self.assertEqual([call[0] for call in io.method_calls], ["run", "run"])
        self.assertNotIn(API_KEY, repr(reply))

    def test_copied_literals_equal_the_turn_protocol(self) -> None:
        self.assertEqual(drillturn.NO_LIVE_GENERATION, State.NO_LIVE_GENERATION.value)
        self.assertEqual(drillturn.SEARCH_UNAVAILABLE, notice.SEARCH_UNAVAILABLE)
        complete, *_ = get_args(events.EndWord)
        self.assertEqual(drillturn.COMPLETE_END, complete)
        self.assertEqual(drillturn._ANSWER_END_WORDS, frozenset(get_args(events.EndWord)))
        self.assertEqual(drillturn.TURN_PATH, research_door.TURN_PATH)
        self.assertEqual(drillturn.TURN_DEADLINE_SECONDS, research_door.FULL_TURN_TIMEOUT_SECONDS)

    def test_unavailable_requires_the_status_code_and_sentence(self) -> None:
        failure = TurnFailure(State.NO_LIVE_GENERATION)
        head = _head(failure.status, "application/json")
        body = failure.to_body()
        self.assertEqual(
            self._reply(head, _body(body), ELAPSED),
            drillturn.TurnReply("unavailable", failure.status, failure.state.value, elapsed=1.25),
        )
        for status, error in (
            (HTTPStatus.BAD_GATEWAY, body["error"]),
            (failure.status, {**body["error"], "message": failure.detail}),
            (failure.status, {**body["error"], "message": TEXT}),
            (failure.status, {**body["error"], "code": State.FRONTEND_UNAVAILABLE.value}),
        ):
            with self.subTest(status=status, code=error["code"]):
                self.assertEqual(
                    self._reply(_head(status, "application/json"), _body({"error": error}), ELAPSED),
                    drillturn.TurnReply("failed", status, cast(str, error["code"]), elapsed=1.25),
                )

    def test_answers_count_passages_and_preserve_the_end_word(self) -> None:
        passages = [
            _event(events.passage(
                number, "fictitious-chunk", number, name=TEXT, citation=TEXT, document=TEXT,
                payload={"doc_id": "fictitious-opinion", "section_type": "majority", "case": "99001", "writing": "majority"},
            ))
            for number in (1, 2)
        ]
        for end in get_args(events.EndWord):
            with self.subTest(end=end):
                answer = _event(events.answer(TEXT, end, {"total": 1200.0}))
                reply = self._reply(
                    _head(HTTPStatus.OK, "text/event-stream"), *passages,
                    _event(events.phase("retrieve", {}, line=TEXT)), _event(events.text(TEXT)),
                    answer, END, ELAPSED,
                )
                self.assertEqual(reply, drillturn.TurnReply(
                    "answered", HTTPStatus.OK, end=end, passage_count=len(passages), elapsed=1.25,
                ))

    def test_a_stream_failure_retains_its_code_and_the_http_status(self) -> None:
        failure = TurnFailure(State.STORE_UNAVAILABLE)
        self.assertEqual(
            self._reply(
                _head(HTTPStatus.OK, "text/event-stream"), _event(events.failure(failure)), END, ELAPSED,
            ),
            drillturn.TurnReply("failed", HTTPStatus.OK, failure.state.value, elapsed=1.25),
        )

    def test_nonzero_exit_reports_the_client_exception_or_exit_code(self) -> None:
        failure = {"kind": "failure", "exception": TimeoutError.__name__}
        head = _head(HTTPStatus.OK, "text/event-stream")
        self.assertEqual(
            self._reply(head, failure, returncode=doorclient.FAILURE_EXIT_CODE),
            drillturn.TurnReply("failed", HTTPStatus.OK, TimeoutError.__name__),
        )
        self.assertEqual(
            self._reply(failure, returncode=doorclient.FAILURE_EXIT_CODE),
            drillturn.TurnReply("failed", code=TimeoutError.__name__),
        )
        for returncode in (doorclient.KEY_FILE_EXIT_CODE, -9):
            with self.subTest(returncode=returncode):
                self.assertEqual(self._reply(returncode=returncode), drillturn.TurnReply("failed", code=returncode))
        answer = _event(events.answer(TEXT, "complete", {}))
        self.assertEqual(
            self._reply(head, answer, END, ELAPSED, returncode=doorclient.USAGE_EXIT_CODE),
            drillturn.TurnReply("failed", HTTPStatus.OK, doorclient.USAGE_EXIT_CODE),
        )

    def test_spawn_failure_returns_only_the_exception_class(self) -> None:
        io = _host()
        io.run.side_effect = FileNotFoundError(TEXT)
        _, reply = drillturn.send(io)
        self.assertEqual(reply, drillturn.TurnReply("failed", code=FileNotFoundError.__name__))
        self.assertNotIn(TEXT, repr(reply))

    def test_a_cut_stream_requires_a_terminal_event_end_and_elapsed(self) -> None:
        head = _head(HTTPStatus.OK, "text/event-stream")
        answer = _event(events.answer(TEXT, "complete", {}))
        for tail, elapsed in (((answer,), None), ((answer, END), None), ((answer, ELAPSED), 1.25), ((END, ELAPSED), 1.25)):
            with self.subTest(tail=len(tail), elapsed=elapsed):
                self.assertEqual(
                    self._reply(head, *tail),
                    drillturn.TurnReply("failed", HTTPStatus.OK, "cut_stream", elapsed=elapsed),
                )

    def test_malformed_envelopes_and_payloads_retain_no_text(self) -> None:
        head = _head(HTTPStatus.OK, "text/event-stream")
        answer = _event(events.answer(TEXT, "complete", {}))
        for tail in (
            ({**answer, "payload": TEXT}, END, ELAPSED),
            (_event(events.encode("answer", {"end": TEXT, "text": TEXT})), END, ELAPSED),
            (answer, answer, END, ELAPSED),
            (answer, {**END, "done": TEXT}, ELAPSED),
            (answer, END, {**ELAPSED, "seconds": True}),
        ):
            with self.subTest(shape=[record["kind"] for record in tail]):
                self.assertEqual(
                    self._reply(head, *tail), drillturn.TurnReply("failed", HTTPStatus.OK, "malformed_reply"),
                )
        io = _host(TEXT)
        _, reply = drillturn.send(io)
        self.assertEqual(reply, drillturn.TurnReply("failed", code="malformed_reply"))
        self.assertNotIn(TEXT, repr(reply))


class LogRow(unittest.TestCase):
    def test_sql_reads_the_two_counts_from_the_turn_log_projection(self) -> None:
        citations = citation.GateReport(
            citation_format=citation.CITATION_FORMAT, tags=5, resolved=5, outside_final_set=0, malformed=0,
            full=3, short=2, sections={}, badges={}, footnotes_unnumbered=0, docket_form=0,
            entries=(), entries_truncated=False,
        )
        message_id = str(uuid4())
        turn = turnlog.TurnLog(
            source="eval", chat_id=None, message_id=message_id, stop_after=None,
            retrieval_config_hash="fictitious-config-hash", overrides=None, plan_mode="off",
            outcome="complete", support_level="ok", gate_report=hold.HoldReport(
                sentence_rule=hold.SENTENCE_RULE, kind_rule=kinds.KIND_RULE, freeform_rule=freeform.FREEFORM_RULE,
                release_unit="paragraph", paragraphs_released=1, sentences_checked=1, source_claims=1,
                source_claims_shown=1, kinds={}, checks={}, entries=(), entries_truncated=False,
                citations=citations,
            ),
        )
        kept = turnlog.kept_values(turn, elapsed_ms=lambda: 1.0)
        pg = cast(Mapping[str, Mapping[str, int]], kept["gate_report"])

        def query(argv: list[str], *, input: str, timeout: float | None) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv, stages.psql_argv(DRILL_ROOT, "gideon", on_error_stop=True))
            self.assertEqual(input.splitlines()[0], f"\\set v_message_id '{kept['message_id']}'")
            self.assertIn(f"FROM public.{turnlog.TURN_LOG_TABLE}\n    WHERE message_id = :'v_message_id'", input)
            paths = re.findall(r"gate_report #>> '\{([^,{}]+),([^{}]+)\}'", input)
            self.assertEqual(len(paths), 2)
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "outcome": kept["outcome"], "failure_state": kept["failure_state"],
                "citation_count": sum(pg[group][leaf] for group, leaf in paths),
            }) + "\n", "")

        io = _host()
        io.run.side_effect = query
        row = drillturn.read_turn_row(io, message_id)
        self.assertEqual(row, drillturn.TurnRow("complete", None, citations.full + citations.short))
        self.assertNotIn(TEXT, repr(row))
        io.run.assert_called_once()

    def test_absent_row_and_failed_turn_are_distinct(self) -> None:
        message_id = str(uuid4())
        self.assertIsNone(drillturn.read_turn_row(_host(), message_id))
        state = State.STORE_UNAVAILABLE.value
        io = _host(json.dumps({"outcome": "failed", "failure_state": state, "citation_count": 0}))
        self.assertEqual(drillturn.read_turn_row(io, message_id), drillturn.TurnRow("failed", state, 0))

    def test_row_read_failures_do_not_echo_sql_diagnostics_or_result_text(self) -> None:
        message_id = str(uuid4())
        projected = json.dumps({"outcome": "complete", "failure_state": TEXT, "citation_count": 2})
        for stdout, returncode in ((TEXT, 1), (TEXT, 0), (projected, 0), (projected + "\n" + projected, 0)):
            with self.subTest(returncode=returncode, size=len(stdout)):
                problem = drillturn.read_turn_row(_host(stdout, returncode=returncode, stderr=TEXT), message_id)
                self.assertIsInstance(problem, Problem)
                self.assertNotIn(TEXT, repr(problem))
        io = _host()
        self.assertIsInstance(drillturn.read_turn_row(io, TEXT), Problem)
        io.run.assert_not_called()
