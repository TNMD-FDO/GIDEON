"""Contracts for one frozen-evidence Research attempt of engine verification."""

import json
import unittest
from collections.abc import Iterable, Mapping
from dataclasses import replace
from http import HTTPStatus
from subprocess import CompletedProcess, TimeoutExpired
from typing import ClassVar, cast, get_args
from uuid import UUID

from test_drillturn import ELAPSED, END, _body, _event, _head, _host
from test_enginesample import SAMPLE, DictHost

from gideon.api import app, sse
from gideon.evaluation import research_door
from gideon.evaluation.turns import door, doorclient
from gideon.guardrail import EVAL_SOURCE
from gideon.host import drill, drillturn, engineresearch, report, stack
from gideon.host.engine import RUN_TIMEOUT_MARGIN_SECONDS
from gideon.host.enginesample import ResearchCase, load_sample, render_errors
from gideon.host.render.api import API_SECRET_NAME, API_SERVICE_NAME
from gideon.host.render.engine import ENGINE_PORT
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.turn import citation, events, freeform, hold, kinds, repair, turnlog
from gideon.turn.states import State, TurnFailure

RENDERED = "/etc/gideon/rendered"
LOCKFILE_LABEL = "corpus-2099-12-31"
KEY = "fictitious-mounted-research-key"
TEXT = "The fictitious pier keeper hides a lavender ledger."
ANSWER_MS = 875.0
HEAD = _head(HTTPStatus.OK, sse.EVENT_STREAM_MEDIA_TYPE)

ROW_PATHS = {
    "citations_full": "citations,full",
    "citations_short": "citations,short",
    "quotes_read": "quotes,read",
    "quotes_passed": "quotes,passed",
    "figures_read": "details,read",
    "figures_matched": "details,matched",
    "sentences_held": "hold,sentences,held",
    "sentences_repaired": "hold,sentences,repaired",
    "sentences_removed": "hold,sentences,removed",
    "repair_sent": "repair,sent",
    "citation_format": "citation_format",
    "quote_rule": "quote_rule",
    "pincite_rule": "pincite_rule",
    "sentence_rule": "sentence_rule",
    "kind_rule": "kind_rule",
    "freeform_rule": "freeform_rule",
    "detail_rule": "detail_rule",
    "equivalence_list": "equivalence_list",
    "lean_rule": "hold,lean_rule",
}


class Clock:
    def __init__(self) -> None:
        self.now = 20.0
        self.sleeps: list[float] = []

    def read(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _reply(*records: Mapping[str, object], returncode: int = 0) -> CompletedProcess[str]:
    return CompletedProcess([], returncode, "".join(json.dumps(record) + "\n" for record in records), f"{KEY} {TEXT}")


def _answer(
    case: ResearchCase, *, end: events.EndWord = "complete", text: str = TEXT,
    rendered: tuple[str, ...] | None = None,
) -> dict[str, object]:
    forms = case.citations[:1] if rendered is None else rendered
    entries: list[events.CitationPayload] = [
        {
            "offset": len(text), "passage": number, "before": " ", "text": form,
            "form": "full", "bare_text": form, "unpinciteable_line": None,
        }
        for number, form in enumerate(forms, start=1)
    ]
    sentences: list[events.SentencePayload] = [{
        "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
        "citations": entries, "quotations": [], "reason": None,
    }] if entries else []
    return _event(events.answer(text, end, {"total": ANSWER_MS}, sentences=sentences))


def _row(*, full: int = 1, short: int = 0, outcome: turnlog.Outcome = "complete") -> dict[str, object]:
    """Project a fictitious kept row through the fields the operator reads."""

    citations = citation.GateReport(
        citation_format=citation.CITATION_FORMAT, tags=full + short, resolved=full + short,
        outside_final_set=0, malformed=0, full=full, short=short, sections={}, badges={},
        footnotes_unnumbered=0, docket_form=0, entries=(), entries_truncated=False,
    )
    gate = hold.HoldReport(
        sentence_rule=hold.SENTENCE_RULE, kind_rule=kinds.KIND_RULE, freeform_rule=freeform.FREEFORM_RULE,
        release_unit="paragraph", paragraphs_released=1, sentences_checked=12, source_claims=1,
        source_claims_shown=1, kinds={}, checks={}, entries=(), entries_truncated=False, citations=citations,
        sentences=hold.CheckCounts(9, 4, 2),
        tallies={"quote_verbatim": {"read": 5, "passed": 3}, "details": {"read": 11, "matched": 7}},
    )
    turn = turnlog.TurnLog(
        source=EVAL_SOURCE, chat_id=None, message_id=None, stop_after=None, retrieval_config_hash="fictitious-config",
        overrides=None, plan_mode="off", outcome=outcome, support_level="ok", gate_report=gate,
        repair=repair.RepairOutcome(
            thinking_arm="off", sent=6, outcome="complete", tag_counts=repair.RewriteTagCounts(0, 0, 0, 0),
            ends={}, finish_reason=None, usage=None, trip=None,
        ),
    )
    return _project_row(turnlog.kept_values(turn, elapsed_ms=lambda: ANSWER_MS))


def _project_row(kept: Mapping[str, object]) -> dict[str, object]:
    """Read the fields and nulls returned by the metrics-role projection."""

    row = {key: kept[key] for key in ("outcome", "source")}
    for name, path in ROW_PATHS.items():
        value = kept["gate_report"]
        for key in path.split(","):
            value = value.get(key) if isinstance(value, Mapping) else None
        row[name] = value
    return row


class Attempt(unittest.TestCase):
    case: ClassVar[ResearchCase]

    @classmethod
    def setUpClass(cls) -> None:
        result = load_sample(SAMPLE, host=DictHost({str(SAMPLE): SAMPLE.read_text(encoding="utf-8")}))
        assert result.sample is not None, render_errors(result.errors)
        cls.case = result.sample.research[0]

    def setUp(self) -> None:
        self.clock = Clock()
        self.io = _host()

    def _judge(self, *, row_reads: int, case: ResearchCase | None = None) -> engineresearch.AttemptResult:
        result = engineresearch.attempt(
            self.io, RENDERED, self.case if case is None else case, LOCKFILE_LABEL,
            sleep=self.clock.sleep, clock=self.clock.read,
        )
        self.assertEqual([call[0] for call in self.io.method_calls], ["run"] * (row_reads + 1))
        send, *queries = self.io.run.call_args_list
        self.assertIn(doorclient.__name__, send.args[0])
        for query in queries:
            self.assertIn("psql", query.args[0])
        for sentinel in (KEY, TEXT):
            for value in (result.detail, result.fix, repr(result.figures), repr(result)):
                self.assertNotIn(sentinel, value)
        return result

    def _run(
        self, door_reply: CompletedProcess[str] | BaseException, *rows: CompletedProcess[str] | BaseException,
        case: ResearchCase | None = None,
    ) -> engineresearch.AttemptResult:
        self.io.reset_mock()
        self.io.run.side_effect = (door_reply, *rows)
        return self._judge(row_reads=len(rows), case=case)

    def _assert_broken(self, result: engineresearch.AttemptResult, detail: str, fix: str) -> None:
        self.assertEqual(result.outcome, "broken")
        self.assertIn(detail, result.detail)
        self.assertEqual(result.fix, fix)

    def _api_fix(self) -> str:
        return f"Run {stack.logs_fix(RENDERED, API_SERVICE_NAME)}. {report.apply_fix()}"

    def _row_fix(self) -> str:
        return f"Run {stack.logs_fix(RENDERED, WORKER_DATABASE_HOST)}, then retry."

    def _guarantee_fix(self) -> str:
        return (
            f"Do not go live on this engine. Run {stack.logs_fix(RENDERED, API_SERVICE_NAME)}, "
            f"revert the driver or engine change, then re-run {report.command('engine verify')}."
        )

    def test_pass_sends_frozen_evidence_and_retains_only_figures(self) -> None:
        passages = [
            _event(events.passage(
                number, cast(str, passage["chunk_id"]), number, name=cast(str, passage["case_name"]), citation=form,
                document=cast(str, passage["text"]), payload={
                    "doc_id": passage["doc_id"], "section_type": passage["section_type"],
                    "case": passage["doc_id"], "writing": passage["section_type"],
                },
            ))
            for number, (passage, form) in enumerate(
                zip(self.case.passages, self.case.citations[::2], strict=True), start=1,
            )
        ]
        reply = _reply(
            HEAD, *passages, _event(events.phase("retrieve", {}, line=TEXT)),
            _event(events.phase("generate", 1, line=TEXT)), _event(events.text(TEXT)),
            _answer(self.case), END, ELAPSED,
        )
        row = _row()
        answer = self._run(reply, _reply(row))
        self.assertEqual(answer.outcome, "passed")
        elapsed = cast(float, ELAPSED["seconds"])
        self.assertIn(f"1 rendered citation(s) in {elapsed:.1f} s", answer.detail)
        self.assertEqual(answer.fix, "")
        self.assertEqual(answer.figures, {
            "end": "complete", "elapsed_seconds": elapsed, "answer_seconds": ANSWER_MS / 1000,
            "passages_sent": len(self.case.passages), "turn_log": row,
        })
        send, query = self.io.run.call_args_list
        argv, = send.args
        self.assertEqual(argv, stack.exec_argv(
            RENDERED, API_SERVICE_NAME, "python3", "-m", doorclient.__name__,
            f"/run/secrets/{API_SECRET_NAME}", f"http://127.0.0.1:{ENGINE_PORT}{research_door.TURN_PATH}",
            str(drillturn.TURN_DEADLINE_SECONDS),
        ))
        self.assertEqual(send.kwargs["timeout"], drillturn.TURN_DEADLINE_SECONDS + RUN_TIMEOUT_MARGIN_SECONDS)
        request = json.loads(send.kwargs["input"])
        message_id = request["body"]["message_id"]
        self.assertEqual(message_id, str(UUID(message_id, version=4)))
        self.assertEqual(request, {
            "headers": door.identity_headers(),
            "body": {
                "message": self.case.question, "message_id": message_id,
                "evidence": {"lockfiles": [LOCKFILE_LABEL], "passages": list(self.case.passages)},
            },
        })
        self.assertNotIn(KEY, repr(argv))
        self.assertNotIn(KEY, send.kwargs["input"])
        self.assertEqual(query.args[0], stack.exec_argv(
            RENDERED, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE, "-d", WORKER_DATABASE_NAME,
            "-X", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
        ))
        binding, statement = query.kwargs["input"].split("\n", 1)
        self.assertEqual(binding, rf"\set v_message_id '{message_id}'")
        projection = ", ".join(f"gate_report #> '{{{path}}}' AS {name}" for name, path in ROW_PATHS.items())
        self.assertEqual(" ".join(statement.split()), (
            f"SELECT row_to_json(kept) FROM ( SELECT outcome, source, {projection} "
            f"FROM public.{turnlog.TURN_LOG_TABLE} WHERE message_id = :'v_message_id' "
            f"AND at >= now() - interval '{drillturn.TURN_DEADLINE_SECONDS + drillturn.ROW_WAIT_SECONDS} seconds' "
            "LIMIT 2 ) AS kept;"
        ))
        self.assertEqual(query.kwargs["timeout"], drillturn.ROW_WAIT_SECONDS)

        self.assertEqual(self._run(reply, _reply(row)).outcome, "passed")
        resent = json.loads(self.io.run.call_args_list[0].kwargs["input"])
        self.assertNotEqual(resent["body"]["message_id"], message_id)

    def test_transport_and_envelope_failures_stop_after_one_request(self) -> None:
        answer = _answer(self.case)
        body = _body({"error": {"message": f"{TEXT} {KEY}"}})
        client_failure = {"kind": "failure", "exception": TimeoutError.__name__}
        key_fix = f"Run {report.command(f'secrets rotate {API_SECRET_NAME}')}, then retry."
        api_fix = self._api_fix()
        failure = TurnFailure(State.GENERATOR_UNAVAILABLE)
        for label, reply, detail, fix in (
            ("spawn", FileNotFoundError(TEXT), FileNotFoundError.__name__, api_fix),
            ("nonzero exit", _reply(HEAD, answer, END, ELAPSED, returncode=doorclient.USAGE_EXIT_CODE),
             f"exit {doorclient.USAGE_EXIT_CODE}", api_fix),
            ("key file refused", _reply(returncode=doorclient.KEY_FILE_EXIT_CODE),
             f"exit {doorclient.KEY_FILE_EXIT_CODE}", key_fix),
            ("failed client", _reply(HEAD, client_failure, returncode=doorclient.FAILURE_EXIT_CODE),
             TimeoutError.__name__, api_fix),
            ("client failure record on zero exit", _reply(HEAD, client_failure),
             TimeoutError.__name__, api_fix),
            ("non-200", _reply(_head(HTTPStatus.BAD_GATEWAY, "application/json"), body, ELAPSED),
             f"HTTP {HTTPStatus.BAD_GATEWAY}", api_fix),
            ("401", _reply(_head(HTTPStatus.UNAUTHORIZED, "application/json"), body, ELAPSED),
             f"HTTP {HTTPStatus.UNAUTHORIZED}", key_fix),
            ("200 body", _reply(_head(HTTPStatus.OK, "application/json"), body, ELAPSED),
             "malformed_reply", api_fix),
            ("body in stream", _reply(HEAD, body, answer, END, ELAPSED), "malformed_reply", api_fix),
            ("unknown event", _reply(HEAD, {**answer, "name": "fictitious_event"}, END, ELAPSED),
             "malformed_reply", api_fix),
            ("unnamed data", _reply(HEAD, {"kind": "data", "offset": 0.5, "payload": "{}"}, answer, END, ELAPSED),
             "malformed_reply", api_fix),
            ("event after answer", _reply(HEAD, answer, _event(events.text(TEXT)), END, ELAPSED),
             "malformed_reply", api_fix),
            ("failure event", _reply(HEAD, _event(events.failure(failure)), END, ELAPSED), failure.state.value, api_fix),
            ("missing answer", _reply(HEAD, _event(events.text(TEXT)), END, ELAPSED), "cut_stream", api_fix),
            ("missing end", _reply(HEAD, answer, ELAPSED), "cut_stream", api_fix),
            ("missing elapsed", _reply(HEAD, answer, END), "cut_stream", api_fix),
        ):
            with self.subTest(label=label):
                result = self._run(reply)
                self._assert_broken(result, detail, fix)
                self.assertEqual(result.detail, detail)
                self.assertIsNone(result.figures["end"])
                self.assertIsNone(result.figures["turn_log"])

    def test_malformed_envelope_values_refuse_without_echoing_payloads(self) -> None:
        answer = _answer(self.case)
        payload = json.loads(cast(str, answer["payload"]))
        for label, reply, detail in (
            ("invalid JSON line", CompletedProcess([], 0, TEXT, KEY), "malformed_reply"),
            ("invalid head", _reply({**HEAD, "status": True}, answer, END, ELAPSED), "malformed_reply"),
            ("invalid offset", _reply(HEAD, {**answer, "offset": -1}, END, ELAPSED), "malformed_reply"),
            ("invalid payload", _reply(HEAD, {**answer, "payload": TEXT}, END, ELAPSED), "malformed_reply"),
            ("invalid end word", _reply(HEAD, {**answer, "payload": json.dumps({**payload, "end": TEXT})}, END, ELAPSED),
             "malformed_reply"),
            ("invalid answer spans", _reply(
                HEAD, {**answer, "payload": json.dumps({**payload, "sentences": [{"citations": TEXT}]})}, END, ELAPSED,
            ), "malformed_reply"),
            ("invalid answer timing", _reply(
                HEAD, {**answer, "payload": json.dumps({**payload, "timings_ms": {"total": TEXT}})}, END, ELAPSED,
            ), "malformed_reply"),
            ("invalid end flag", _reply(HEAD, answer, {**END, "done": TEXT}, ELAPSED), "cut_stream"),
            ("invalid elapsed", _reply(HEAD, answer, END, {**ELAPSED, "seconds": True}), "cut_stream"),
        ):
            with self.subTest(label=label):
                self._assert_broken(self._run(reply), detail, self._api_fix())

    def test_a_citation_the_composer_cannot_place_is_malformed(self) -> None:
        answer = _answer(self.case)
        payload = json.loads(cast(str, answer["payload"]))
        span = payload["sentences"][0]
        cite = span["citations"][0]
        length = len(payload["text"])
        for label, changed_span in (
            ("offset past the text", {**span, "citations": [{**cite, "offset": length + 1}]}),
            ("offset before the span", {**span, "start": 1, "citations": [{**cite, "offset": 0}]}),
            ("span past the text", {**span, "end": length + 1}),
            ("span reversed", {**span, "start": length, "end": 0}),
            ("empty span without citations", {**span, "start": 0, "end": 0, "citations": []}),
            ("passage zero", {**span, "citations": [{**cite, "passage": 0}]}),
            ("before missing", {**span, "citations": [{key: value for key, value in cite.items() if key != "before"}]}),
        ):
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    events.compose_inline(payload["text"], [changed_span])
                changed = json.dumps({**payload, "sentences": [changed_span]})
                result = self._run(_reply(HEAD, {**answer, "payload": changed}, END, ELAPSED))
                self._assert_broken(result, "malformed_reply", self._api_fix())

    def test_text_guarantees_are_checked_before_the_end_word_or_row(self) -> None:
        tag = f"{citation._TAG_OPENING}1]"
        outside = "Fictitious Lavender Ledger v. Unlisted Pier"
        for label, answer, detail in (
            ("complete with raw tag", _answer(self.case, text=f"{TEXT} {tag}", rendered=()), "1 raw source tag"),
            ("truncated with raw tag", _answer(self.case, end="truncated", text=f"{TEXT} {tag}"), "1 raw source tag"),
            ("unverified with citation", _answer(self.case, end="unverified", rendered=(outside,)),
             "1 rendered citation(s) outside the case's forms"),
        ):
            with self.subTest(label=label):
                result = self._run(_reply(HEAD, answer, END, ELAPSED))
                self._assert_broken(result, detail, self._guarantee_fix())
                for content in (tag, outside):
                    for value in (result.detail, result.fix, repr(result.figures), repr(result)):
                        self.assertNotIn(content, value)

    def test_unfinished_tag_candidate_can_pass(self) -> None:
        unfinished = f"{citation._TAG_OPENING}1"
        reader = citation.TagReader(())
        self.assertEqual(reader.feed(unfinished), ())
        self.assertEqual(reader.finish(), (citation.TextPiece(unfinished),))
        answer = _answer(self.case, text=f"{TEXT} {unfinished}")
        self.assertEqual(self._run(_reply(HEAD, answer, END, ELAPSED), _reply(_row())).outcome, "passed")

    def test_turn_log_guarantees_are_checked_even_without_answer_citations(self) -> None:
        answer = _answer(self.case)
        no_citations = _answer(self.case, rendered=())
        for label, event, row, detail in (
            ("row outcome", answer, _row(outcome="truncated"), "turn_log outcome truncated"),
            ("full count", answer, _row(full=0), "answer has 1 full and 0 short. turn_log has 0 full and 0 short"),
            ("short count", answer, _row(short=1), "answer has 1 full and 0 short. turn_log has 1 full and 1 short"),
            ("same total", answer, _row(full=0, short=1),
             "answer has 1 full and 0 short. turn_log has 0 full and 1 short"),
            ("zero rendered", no_citations, _row(), "answer has 0 full and 0 short. turn_log has 1 full and 0 short"),
        ):
            with self.subTest(label=label):
                result = self._run(_reply(HEAD, event, END, ELAPSED), _reply(row))
                self._assert_broken(result, detail, self._guarantee_fix())
                self.assertEqual(result.figures["turn_log"], row)

    def test_row_failures_name_postgres_and_do_not_poll_again(self) -> None:
        door_reply = _reply(HEAD, _answer(self.case), END, ELAPSED)
        row = _row()
        for label, reply, detail in (
            ("duplicate rows", _reply(row, row), "more than one row"),
            ("unreadable row", CompletedProcess([], 0, TEXT, KEY), "unreadable row"),
            ("extra field", _reply({**row, "fictitious_text": TEXT}), "unreadable row"),
            ("invalid word", _reply({**row, "source": TEXT}), "unreadable row"),
            ("boolean count", _reply({**row, "figures_read": True}), "unreadable row"),
            ("negative count", _reply({**row, "quotes_passed": -1}), "unreadable row"),
            ("could not run", FileNotFoundError(TEXT), FileNotFoundError.__name__),
            ("query timeout", TimeoutExpired(["psql"], drillturn.ROW_WAIT_SECONDS, output=TEXT, stderr=KEY),
             TimeoutExpired.__name__),
            ("nonzero exit", _reply(row, returncode=1), "exit 1"),
        ):
            with self.subTest(label=label):
                result = self._run(door_reply, reply)
                self._assert_broken(result, detail, self._row_fix())
                self.assertIsNone(result.figures["turn_log"])
                self.assertEqual(self.clock.sleeps, [])

    def test_absent_row_polls_at_the_drill_spacing_until_the_wait_bound(self) -> None:
        wait, spacing = drillturn.ROW_WAIT_SECONDS, drill._ROW_POLL_SECONDS
        timeouts = list(range(wait, 0, -spacing))
        result = self._run(_reply(HEAD, _answer(self.case), END, ELAPSED), *(_reply() for _ in timeouts))
        self._assert_broken(result, f"no turn_log row arrived within {wait} s", self._row_fix())
        self.assertEqual(self.clock.sleeps, [min(spacing, remaining) for remaining in timeouts])
        queries = self.io.run.call_args_list[1:]
        self.assertEqual([call.kwargs["timeout"] for call in queries], timeouts)
        self.assertEqual({call.kwargs["input"] for call in queries}, {queries[0].kwargs["input"]})

    def test_row_returned_at_the_bound_is_read_without_another_poll(self) -> None:
        row = _row()
        wait, spacing = drillturn.ROW_WAIT_SECONDS, drill._ROW_POLL_SECONDS
        started = self.clock.read()

        def replies() -> Iterable[CompletedProcess[str]]:
            yield _reply(HEAD, _answer(self.case), END, ELAPSED)
            yield _reply()
            yield _reply()
            self.clock.now = started + wait
            yield _reply(row)

        self.io.run.side_effect = replies()
        result = self._judge(row_reads=3)
        self.assertEqual(result.outcome, "passed")
        self.assertEqual(result.figures["turn_log"], row)
        self.assertEqual(self.clock.sleeps, [spacing, spacing])
        self.assertEqual(
            [call.kwargs["timeout"] for call in self.io.run.call_args_list[1:]],
            [wait, wait - spacing, wait - 2 * spacing],
        )
        self.assertEqual(self.clock.read(), started + wait)
        self.assertEqual(result.figures["elapsed_seconds"], ELAPSED["seconds"])

    def test_noncomplete_end_proves_nothing_without_reading_the_row(self) -> None:
        for end in get_args(events.EndWord)[1:]:
            with self.subTest(end=end):
                result = self._run(_reply(HEAD, _answer(self.case, end=end), END, ELAPSED))
                self.assertEqual(result.outcome, "proved_nothing")
                self.assertEqual(result.detail, f"end {end}")
                self.assertEqual(result.fix, "")
                self.assertEqual(result.figures["end"], end)
                self.assertIsNone(result.figures["turn_log"])

    def test_no_citations_and_an_agreeing_row_prove_nothing(self) -> None:
        row = {**_row(full=0), "repair_sent": None}
        reply = _reply(HEAD, _answer(self.case, rendered=()), END, ELAPSED)
        result = self._run(reply, _reply(row))
        self.assertEqual(result.outcome, "proved_nothing")
        self.assertEqual(result.detail, "complete with no rendered citations")
        self.assertEqual(result.fix, "")
        self.assertEqual(result.figures["turn_log"], row)

    def test_question_passage_answer_and_citation_text_stay_out_of_reprs(self) -> None:
        case = replace(
            self.case, question=f"{self.case.question} {TEXT}",
            passages=tuple({**passage, "text": f"{passage['text']} {TEXT}"} for passage in self.case.passages),
        )
        reply = _reply(HEAD, _answer(case), END, ELAPSED)
        result = self._run(reply, _reply(_row()), case=case)
        self.assertEqual(result.outcome, "passed")
        send = self.io.run.call_args_list[0]
        body = json.loads(send.kwargs["input"])["body"]
        self.assertIn(TEXT, body["message"])
        self.assertTrue(all(TEXT in passage["text"] for passage in body["evidence"]["passages"]))
        retained, _ = engineresearch._read_reply(reply, RENDERED)
        self.assertIsInstance(retained, engineresearch._Answer)
        for content in (KEY, TEXT, *case.citations):
            for value in (repr(case), repr(retained), result.detail, repr(result.figures), repr(result)):
                self.assertNotIn(content, value)


class WireWords(unittest.TestCase):
    def test_host_copies_match_the_service_and_door_client(self) -> None:
        self.assertEqual(engineresearch.TURN_PATH, app._TURN_PATH)
        self.assertEqual(engineresearch.TURN_PATH, research_door.TURN_PATH)
        self.assertEqual(engineresearch._DOOR_CLIENT_MODULE, doorclient.__name__)
        self.assertEqual(engineresearch._KEY_FILE_EXIT_CODE, doorclient.KEY_FILE_EXIT_CODE)
        self.assertEqual(engineresearch._EVENT_STREAM_MEDIA_TYPE, doorclient._EVENT_STREAM_MEDIA_TYPE)
        self.assertEqual(
            (*engineresearch._PROGRESS_EVENTS, engineresearch._ANSWER_EVENT, engineresearch._FAILURE),
            get_args(events.EventKind),
        )
        self.assertEqual(engineresearch._END_WORDS, get_args(events.EndWord))
        self.assertEqual(engineresearch._COMPLETE_END, get_args(events.EndWord)[0])
        self.assertEqual((engineresearch._FULL, engineresearch._SHORT), get_args(events.CitationForm))
        self.assertEqual(engineresearch._TAG_OPENING, citation._TAG_OPENING)
        self.assertEqual(engineresearch._TAG_LENGTH_LIMIT, citation.TAG_LENGTH_LIMIT)
        self.assertEqual(engineresearch.TURN_DEADLINE_SECONDS, research_door.FULL_TURN_TIMEOUT_SECONDS)
        self.assertEqual(engineresearch.TURN_DEADLINE_SECONDS, drillturn.TURN_DEADLINE_SECONDS)
        self.assertEqual(engineresearch._RUN_TIMEOUT_MARGIN_SECONDS, RUN_TIMEOUT_MARGIN_SECONDS)
        self.assertEqual(engineresearch.ROW_WAIT_SECONDS, drillturn.ROW_WAIT_SECONDS)
        self.assertEqual(engineresearch.ROW_POLL_SECONDS, drill._ROW_POLL_SECONDS)
