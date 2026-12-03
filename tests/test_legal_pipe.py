"""Hold the Legal Pipe to the frontend loader and the research turn's wire format."""

import ast
import asyncio
import importlib.util
import inspect
import json
import os
import sys
import unittest
from collections.abc import AsyncIterator, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, get_args
from unittest.mock import patch

import httpx
from test_turn_endpoint import replay_recorded_turns
from test_turn_events import MALFORMED_CLOSING_PARTS

from gideon.api.upstream import (
    UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS,
    UPSTREAM_CONNECT_TIMEOUT_SECONDS,
)
from gideon.host.render.api import (
    API_CHAT_HEADER,
    API_SOURCE_HEADER,
    API_USER_ID_HEADER,
    api_base_url,
)
from gideon.turn import admission, endpoint, events, notice
from gideon.turn.finalset import FinalHit
from gideon.turn.states import State, TurnFailure

PIPE_PATH = Path(__file__).resolve().parent.parent / "compose/open-webui/functions/legal_pipe.py"


def load_pipe(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("legal_pipe", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


PIPE = load_pipe(PIPE_PATH)
KEY = "fictitious-connection-key"
TOKEN = "fictitious-session-token"
MESSAGE_ID = "11111111-1111-4111-8111-111111111111"
USER = {"email": "person@example.invalid", "id": "fictitious-user"}
METADATA = {"chat_id": "local:fictitious-chat", "message_id": MESSAGE_ID}
ENVIRONMENT = {"OPENAI_API_BASE_URLS": api_base_url(), "OPENAI_API_KEYS": KEY}
QUESTION = "A fictitious research question."
BODY = {"messages": [{"role": "user", "content": QUESTION}]}
RETRIEVE_LINE = "Searched the fictitious collection · 2 passages"


def status(line: str, *, done: bool = False) -> dict[str, object]:
    return {"type": "status", "data": {"description": line, "done": done}}


def error(message: str) -> dict[str, object]:
    return {"error": {"detail": message}}


def signed_request(token: str) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(token=SimpleNamespace(credentials=token)))


class FileRules(unittest.TestCase):
    def setUp(self) -> None:
        self.source = PIPE_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def test_module_imports_are_standard_library_and_http_client_is_deferred(self) -> None:
        imports = (ast.Import, ast.ImportFrom)
        deferred = {
            node for scope in ast.walk(self.tree) if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(scope) if isinstance(node, imports)
        }
        deferred_roots = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                roots = {(node.module or "").split(".")[0]}
            else:
                continue
            if node in deferred:
                deferred_roots.update(roots - sys.stdlib_module_names)
            else:
                self.assertLessEqual(roots, sys.stdlib_module_names)
        self.assertEqual(deferred_roots, {"httpx"})

    def test_function_source_uses_python_311_syntax(self) -> None:
        ast.parse(self.source, filename=str(PIPE_PATH), feature_version=(3, 11))

    def test_no_dependency_install_frontmatter(self) -> None:
        self.assertNotRegex(ast.get_docstring(self.tree) or "", r"(?im)^\s*requirements\s*:")

    def test_no_import_rewriter_prefixes(self) -> None:
        for prefix in ("from utils", "from apps", "from main", "from config"):
            with self.subTest(prefix=prefix):
                self.assertNotIn(prefix, self.source)

    def test_no_reasoning_openers_or_delta_keys(self) -> None:
        self.assertNotRegex(self.source, r"<(?:think|thinking|reason|reasoning|thought|Thought|details)\b")
        for opener in ("<|begin_of_thought|>", "◁think▷"):
            self.assertNotIn(opener, self.source)
        self.assertNotRegex(self.source, r"['\"](?:reasoning_content|reasoning|thinking|reasoning_details)['\"]")

    def test_pipe_has_only_the_reserved_parameters_it_reads_and_no_valves(self) -> None:
        pipe = PIPE.Pipe()
        self.assertTrue(inspect.iscoroutinefunction(pipe.pipe))
        self.assertEqual(tuple(inspect.signature(pipe.pipe).parameters), (
            "body", "__request__", "__metadata__", "__user__", "__event_emitter__", "__task__",
        ))
        for name in ("Valves", "UserValves", "valves"):
            self.assertFalse(hasattr(pipe, name))
            self.assertFalse(hasattr(PIPE, name))


class Request(unittest.TestCase):
    def test_settings_follow_the_general_connection(self) -> None:
        with patch.dict(os.environ, ENVIRONMENT, clear=True):
            self.assertEqual(PIPE._settings(), (api_base_url().removesuffix("/v1") + "/turn", KEY))

    def test_settings_refuse_missing_empty_or_multiple_values(self) -> None:
        for variable, value in ENVIRONMENT.items():
            for bad in (None, " ", f"{value};{value}"):
                with self.subTest(variable=variable, bad=bad), patch.dict(os.environ, ENVIRONMENT, clear=True):
                    if bad is None:
                        del os.environ[variable]
                    else:
                        os.environ[variable] = bad
                    with self.assertRaises(PIPE._PipeError) as refusal:
                        PIPE._settings()
                    self.assertEqual(str(refusal.exception), PIPE._SETTINGS_ERROR)

    def test_request_headers_use_the_service_names_and_the_signed_in_user(self) -> None:
        content, headers = PIPE._request(BODY, signed_request(TOKEN), METADATA, USER, KEY)
        self.assertEqual(headers, {
            API_SOURCE_HEADER: USER["email"], API_USER_ID_HEADER: USER["id"], API_CHAT_HEADER: METADATA["chat_id"],
            "Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
        })
        self.assertEqual(json.loads(content), {
            "message": QUESTION, "history": [], "session_token": TOKEN, "message_id": MESSAGE_ID,
        })

    def test_only_the_request_token_path_is_used_and_a_key_passes_through(self) -> None:
        body = {**BODY, "session_token": "fictitious-body-token"}
        metadata = {**METADATA, "session_token": "fictitious-metadata-token"}
        for token in (None, "fictitious-user-api-key"):
            with self.subTest(token=token):
                request = signed_request(token) if token is not None else SimpleNamespace(state=SimpleNamespace())
                content, _ = PIPE._request(body, request, metadata, USER, KEY)
                payload = json.loads(content)
                if token is None:
                    self.assertNotIn("session_token", payload)
                else:
                    self.assertEqual(payload["session_token"], token)
                self.assertEqual(admission.parse(content).session_token, token)

    def test_request_uses_the_last_user_and_only_earlier_nonempty_chat_messages(self) -> None:
        assistant = f' {notice.ANALYSIS_LABEL} <u>A fictitious detail</u>. <U>Keep</U> <u class="fictitious"> '
        earlier_question = "First question about <u>this</u>."
        messages = [
            {"role": "system", "content": "Fictitious instructions."},
            {"role": "user", "content": earlier_question},
            {"role": "assistant", "content": "", "error": {"content": "Fictitious refusal."}},
            {"role": "assistant", "content": assistant, "error": {"content": "Fictitious interruption."}},
            {"role": "tool", "content": "Fictitious tool output."},
            {"role": "user", "content": [
                {"type": "text", "text": " Fictional first part."},
                {"type": "image_url", "image_url": {"url": "https://example.invalid/image"}},
                {"type": "text", "text": "Fictional second part. "},
            ]},
            {"role": "assistant", "content": "Fictitious trailing placeholder."},
        ]
        content, _ = PIPE._request({"messages": messages}, None, {}, USER, KEY)
        self.assertEqual(json.loads(content), {
            "message": " Fictional first part.\nFictional second part. ",
            "history": [
                {"role": "user", "text": earlier_question},
                {"role": "assistant", "text": (
                    f' {notice.ANALYSIS_LABEL} A fictitious detail. <U>Keep</U> <u class="fictitious"> '
                )},
            ],
        })

    def test_history_count_matches_admission_and_keeps_the_newest_entries(self) -> None:
        limit = admission._HISTORY_LIMIT
        self.assertEqual(PIPE._HISTORY_LIMIT, limit)
        history = [{"role": "assistant", "content": f"Fictitious earlier answer {i}."} for i in range(limit + 2)]
        noise = [{"role": "system", "content": "Fictitious instruction."}, {"role": "assistant", "content": " "}]
        content, _ = PIPE._request({"messages": [*history, *noise, *BODY["messages"]]}, None, {}, USER, KEY)
        self.assertEqual(json.loads(content)["history"], [
            {"role": row["role"], "text": row["content"]} for row in history[-limit:]
        ])
        self.assertEqual(len(admission.parse(content).history or ()), limit)

    def test_body_limit_matches_endpoint_and_drops_oldest_history_until_it_fits(self) -> None:
        limit = endpoint._BODY_LIMIT_BYTES
        self.assertEqual(PIPE._BODY_LIMIT_BYTES, limit)
        plain = ' Fictitious café "detail".\n '
        recent = {"role": "assistant", "content": ' <u>Fictitious café</u> "detail".\n '}
        request = signed_request(TOKEN)
        sample_body = {"messages": [{**recent, "content": plain}, *BODY["messages"]]}
        sample, _ = PIPE._request(sample_body, request, METADATA, USER, KEY)
        question = QUESTION + "x" * (limit - len(sample))
        older = {"role": "user", "content": "Fictitious older question."}
        content, _ = PIPE._request(
            {"messages": [older, recent, {"role": "user", "content": question}]}, request, METADATA, USER, KEY,
        )
        self.assertEqual(len(content), limit)
        self.assertEqual(json.loads(content)["history"], [{"role": "assistant", "text": plain}])
        self.assertEqual(admission.parse(content).message, question)
        shorter_body = {"messages": [recent, {"role": "user", "content": question + "x"}]}
        content, _ = PIPE._request(shorter_body, request, METADATA, USER, KEY)
        self.assertLessEqual(len(content), limit)
        self.assertEqual(json.loads(content)["history"], [])

    def test_body_limit_counts_the_utf8_bytes_sent_not_escaped_json(self) -> None:
        limit = endpoint._BODY_LIMIT_BYTES
        # Three UTF-8 bytes each, six as an ASCII escape: it fits only when measured as sent.
        question = "法" * (limit // 4)
        earlier = {"role": "user", "content": "Fictitious earlier question."}
        content, _ = PIPE._request(
            {"messages": [earlier, {"role": "user", "content": question}]}, None, {}, USER, KEY,
        )
        self.assertLessEqual(len(content), limit)
        self.assertGreater(len(json.dumps(question)), limit)
        self.assertEqual(json.loads(content)["history"], [{"role": "user", "text": earlier["content"]}])
        self.assertEqual(admission.parse(content).message, question)

    def test_hit_fields_do_not_enable_html_or_override_the_chip_name(self) -> None:
        hit = FinalHit(1, "fictitious-chunk", 1, 1, None, "fictitious-tier", "score", None, "fictitious-doc", 4)
        self.assertTrue({"html", "name"}.isdisjoint(hit.to_wire()))


class Marking(unittest.TestCase):
    def test_label_matches_the_service(self) -> None:
        self.assertEqual(PIPE._ANALYSIS_LABEL, notice.ANALYSIS_LABEL)

    def test_each_sentence_kind_and_shown_state(self) -> None:
        texts = {
            "sentence": "Fictitious detail in a sentence.",
            "placeholder": notice.VERIFYING_PLACEHOLDER,
            "removed": notice.REMOVAL_NOTICE,
        }
        for kind in get_args(events.SentenceKind):
            for shown in get_args(events.SentenceShown):
                with self.subTest(kind=kind, shown=shown):
                    text = texts[shown]
                    label = f"{notice.ANALYSIS_LABEL} "
                    match (kind, shown):
                        case ("analysis", "sentence"):
                            expected = label + text
                            details = []
                        case ("user_fact", "sentence"):
                            expected = f"{label}<u>Fictitious detail</u> in a sentence."
                            details = [[0, len("Fictitious detail")]]
                        case _:
                            expected = text
                            details = []
                    payload = {"text": text, "sentences": [{
                        "start": 0, "end": len(text), "kind": kind, "shown": shown, "details": details,
                    }]}
                    self.assertEqual(PIPE._marked_text(payload), expected)

    def test_citations_at_a_shared_offset_follow_list_order_between_marks(self) -> None:
        first, second = "Fictitious 🪧", "Fictitious bell"
        at = len(first)
        label = notice.ANALYSIS_LABEL
        sentences = [
            {"start": 0, "end": at, "kind": "user_fact", "shown": "sentence", "details": [[0, at]]},
            {
                "start": at, "end": at, "kind": "source_claim", "shown": "sentence", "details": [],
                "citations": [
                    {"offset": at, "passage": 1, "before": " ", "text": "Fictitious Quay [1]", "future_field": True},
                    {"offset": at, "passage": 2, "before": "; ", "text": "Fictitious Zed [2]"},
                    {"offset": at, "passage": 3, "before": "; ", "text": "Fictitious Alder [3]"},
                ],
                "future_field": True,
            },
            {
                "start": at, "end": len(first + second), "kind": "user_fact", "shown": "sentence",
                "details": [[at, len(first + second)]],
            },
        ]
        self.assertEqual(
            PIPE._marked_text({"text": first + second, "sentences": sentences}),
            f"{label} <u>{first}</u> Fictitious Quay [1]; Fictitious Zed [2]; Fictitious Alder [3]{label} <u>{second}</u>",
        )

    def test_a_citation_only_event_displays_with_empty_text(self) -> None:
        displayed = "Fictitious Quay [1]"
        self.assertEqual(PIPE._marked_text({"text": "", "sentences": [{
            "start": 0, "end": 0, "kind": "source_claim", "shown": "sentence", "details": [],
            "citations": [{"offset": 0, "passage": 1, "before": "", "text": displayed}],
            "quotations": [], "reason": None,
        }]}), displayed)


class FakeStream(httpx.AsyncByteStream):
    def __init__(self, chunks: Iterable[bytes | BaseException]) -> None:
        self.chunks = tuple(chunks)
        self.reads = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.reads += 1
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class Calls(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.requests: list[httpx.Request] = []
        self.emitted: list[dict[str, Any]] = []
        self.enterContext(patch.dict(os.environ, ENVIRONMENT, clear=True))

    async def emit(self, event: dict[str, Any]) -> None:
        self.emitted.append(event)

    async def invoke(
        self, *chunks: bytes | BaseException, status_code: int = 200, streamed: bool = True,
        task: str | None = None, user: dict[str, str] | None = USER, body: dict[str, Any] = BODY,
    ) -> Any:
        self.stream = FakeStream(chunks)

        def reply(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(status_code, stream=self.stream)

        client_class = httpx.AsyncClient

        def connect(**kwargs: Any) -> httpx.AsyncClient:
            return client_class(transport=httpx.MockTransport(reply), **kwargs)

        with patch.object(httpx, "AsyncClient", side_effect=connect):
            result = await PIPE.Pipe().pipe(
                {**body, "stream": streamed}, __request__=signed_request(TOKEN), __metadata__=METADATA,
                __user__=user, __event_emitter__=self.emit, __task__=task,
            )
            if inspect.isasyncgen(result):
                self.assertTrue(streamed)
                return [item async for item in result]
            return result

    async def test_mapping_sends_two_sources_three_phases_text_and_the_full_answer(self) -> None:
        name_a, name_b = "Fictitious Party A [1]", "Fictitious Party B [2]"
        cite_a, cite_b = "Fictitious Opinion A [1]", "Fictitious Opinion B [2]"
        doc_a, doc_b = "Fictitious passage A.\n ", "Fictitious passage B."
        meta_a, meta_b = {"section_type": "fictitious-section"}, {"tokens": 5}
        first = f"Fictitious first paragraph. {notice.VERIFYING_PLACEHOLDER}\n\n"
        second = "Fictitious second paragraph. "
        final = first.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE) + second
        span: events.SentencePayload = {
            "start": 0, "end": len(second.rstrip()), "kind": "analysis", "shown": "sentence", "details": (),
            "citations": [], "quotations": [], "reason": None,
        }
        second_start = len(final) - len(second)
        final_span: events.SentencePayload = {**span, "start": second_start, "end": second_start + span["end"]}
        marked_second = f"{notice.ANALYSIS_LABEL} {second}"
        result = await self.invoke(
            events.passage(1, "fictitious-a", 2, name=name_a, citation=cite_a, document=doc_a, payload=meta_a),
            events.passage(2, "fictitious-b", 1, name=name_b, citation=cite_b, document=doc_b, payload=meta_b),
            events.phase("retrieve", {}, line=RETRIEVE_LINE),
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(first),
            events.text(second, [span]),
            events.phase("repair", 1, line="Verifying a fictitious sentence"),
            events.answer(final, "complete", {}, sentences=[final_span]),
            AssertionError("A terminal event must end the read."),
        )
        self.assertEqual(self.emitted, [
            {"type": "source", "data": {
                "source": {"name": name_a}, "document": [f"{cite_a}\n\n{doc_a}"],
                "metadata": [meta_a | {"source": "fictitious-a"}],
            }},
            {"type": "source", "data": {
                "source": {"name": name_b}, "document": [f"{cite_b}\n\n{doc_b}"],
                "metadata": [meta_b | {"source": "fictitious-b"}],
            }},
            status(RETRIEVE_LINE), status("Writing a fictitious answer"),
            {"type": "message", "data": {"content": first}},
            {"type": "message", "data": {"content": marked_second}},
            status("Verifying a fictitious sentence"), status(RETRIEVE_LINE, done=True),
        ])
        self.assertEqual(
            "".join(item["data"]["content"] for item in self.emitted if item["type"] == "message"), first + marked_second,
        )
        self.assertEqual(result, [final[:second_start] + marked_second])
        self.assertTrue(self.stream.closed)
        request, = self.requests
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), api_base_url().removesuffix("/v1") + "/turn")
        self.assertEqual(request.headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(json.loads(request.content)["session_token"], TOKEN)
        timeout = request.extensions["timeout"]
        self.assertEqual(timeout["connect"], PIPE._CONNECT_SECONDS)
        self.assertEqual(PIPE._CONNECT_SECONDS, UPSTREAM_CONNECT_TIMEOUT_SECONDS)
        self.assertEqual(timeout["read"], PIPE._SILENCE_SECONDS)
        self.assertGreater(timeout["read"], UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS)

    async def test_passage_risk_fields_leave_source_emission_unchanged(self) -> None:
        parenthetical = "(fictitious treatment)"
        passage = {
            "number": 1, "chunk_id": "fictitious-chunk", "pool_rank": 2,
            "name": "Fictitious Quay [1]", "citation": f"Fictitious Quay {parenthetical} [1]",
            "document": "Fictitious court text.", "payload": {"section_type": "majority"},
        }
        answer = "Fictitious answer."
        terminal = events.answer(answer, "complete", {})
        risk_fields: tuple[dict[str, object], ...] = (
            {},
            {"risk_state": None, "risk_parenthetical": None},
            {"risk_state": "negative", "risk_parenthetical": parenthetical},
            {"risk_state": "caution", "risk_parenthetical": parenthetical},
        )
        for fields in risk_fields:
            with self.subTest(fields=fields):
                self.emitted.clear()
                self.assertEqual(await self.invoke(events.encode("passage", passage | fields), terminal), [answer])
                self.assertEqual(self.emitted, [{"type": "source", "data": {
                    "source": {"name": passage["name"]},
                    "document": [f"{passage['citation']}\n\n{passage['document']}"],
                    "metadata": [{"section_type": "majority", "source": passage["chunk_id"]}],
                }}])

    async def test_malformed_passage_risk_fields_fail_closed(self) -> None:
        passage = {
            "number": 1, "chunk_id": "fictitious-chunk", "pool_rank": 2, "payload": {},
            "name": "Fictitious Quay [1]", "citation": "Fictitious Quay [1]", "document": "Fictitious court text.",
        }
        parenthetical = "(fictitious treatment)"
        cases = (
            {"risk_state": "fictitious signal", "risk_parenthetical": parenthetical},
            {"risk_state": True, "risk_parenthetical": parenthetical},
            {"risk_state": "negative", "risk_parenthetical": {}},
            {"risk_state": "caution", "risk_parenthetical": False},
            {"risk_state": "negative", "risk_parenthetical": None},
            {"risk_state": None, "risk_parenthetical": parenthetical},
            {"risk_state": "caution"},
            {"risk_parenthetical": parenthetical},
        )
        for fields in cases:
            with self.subTest(fields=fields):
                self.assertEqual(await self.invoke(
                    events.encode("passage", passage | fields), AssertionError("Malformed risk must stop the read."),
                ), [error(PIPE._STREAM_ERROR)])
                self.assertEqual(self.emitted, [])
                self.assertTrue(self.stream.closed)

    async def test_code_point_offsets_mark_two_details_and_keep_the_label_outside(self) -> None:
        source = "Fictitious 🦉 “quotation”."
        citation = "Fictitious Quay [1]"
        analysis = "That may explain the delay."
        first_detail, second_detail = "Café", "a blue hat"
        fact = f"{first_detail} received {second_detail}."
        text = f"  {source} {analysis}\n\n{fact}  "
        analysis_start = text.index(analysis)
        fact_start = text.index(fact)
        second_start = text.index(second_detail)
        spans: list[events.SentencePayload] = [
            {
                "start": 2, "end": 2 + len(source), "kind": "source_claim", "shown": "sentence", "details": (),
                "citations": [{
                    "offset": 2 + len(source) - 1, "passage": 1, "before": " ", "text": citation,
                    "form": "full", "bare_text": "Fictitious Quay", "unpinciteable_line": None,
                }],
                "quotations": [{"start": 2 + source.index("“"), "end": 2 + source.index("”") + 1, "whole": False}], "reason": None,
            },
            {
                "start": analysis_start, "end": analysis_start + len(analysis), "kind": "analysis",
                "shown": "sentence", "details": (), "citations": [], "quotations": [], "reason": None,
            },
            {
                "start": fact_start, "end": fact_start + len(fact), "kind": "user_fact", "shown": "sentence",
                "details": ((fact_start, fact_start + len(first_detail)), (second_start, second_start + len(second_detail))),
                "citations": [], "quotations": [], "reason": None,
            },
        ]
        expected = (
            f"  {source.removesuffix('.')} {citation}. {notice.ANALYSIS_LABEL} {analysis}\n\n"
            f"{notice.ANALYSIS_LABEL} <u>{first_detail}</u> received <u>{second_detail}</u>.  "
        )
        frames = (events.text(text, spans), events.answer(text, "complete", {}, sentences=spans))
        self.assertEqual(await self.invoke(*frames), [expected])
        self.assertEqual(self.emitted, [{"type": "message", "data": {"content": expected}}])
        self.emitted.clear()
        self.assertEqual(await self.invoke(*frames, streamed=False), expected)
        self.assertEqual(self.emitted, [])

    async def test_nested_overlapping_and_touching_details_underline_once(self) -> None:
        fact = 'They ask "922(g) conviction" ever, as asked.'
        whole, inner, word = fact.index("922(g) conviction"), fact.index("922(g)"), fact.index("ever")
        overlap = fact.index("conviction")
        details = (
            (whole, whole + len("922(g) conviction")), (inner, inner + len("922(g)")),
            (overlap, overlap + len('conviction" ever')), (word + len("ever"), word + len("ever,")),
        )
        span: events.SentencePayload = {
            "start": 0, "end": len(fact), "kind": "user_fact", "shown": "sentence", "details": details,
            "citations": [], "quotations": [], "reason": None,
        }
        expected = f'{notice.ANALYSIS_LABEL} They ask "<u>922(g) conviction" ever,</u> as asked.'
        self.assertEqual(await self.invoke(events.answer(fact, "complete", {}, sentences=[span])), [expected])

    async def test_absent_and_empty_sentences_pass_text_through(self) -> None:
        text = " Fictitious text with [1].\n\n"
        for frames in (
            (events.encode("text", {"text": text}), events.encode("answer", {"text": text, "end": "complete"})),
            (events.text(text), events.answer(text, "complete", {})),
        ):
            with self.subTest(frames=frames):
                self.emitted.clear()
                self.assertEqual(await self.invoke(*frames), [text])
                self.assertEqual(self.emitted, [{"type": "message", "data": {"content": text}}])

    async def test_malformed_sentence_spans_and_pieces_fail_closed(self) -> None:
        text = " A fictitious detail. "
        span = {"start": 1, "end": len(text) - 1, "kind": "user_fact", "shown": "sentence", "details": []}
        cases: dict[str, object] = {
            "null sentences": None,
            "non-list sentences": {},
            "non-object sentence": ["fictitious entry"],
            "missing details": [{key: value for key, value in span.items() if key != "details"}],
            "unknown kind": [span | {"kind": "fictitious-kind"}],
            "unknown shown state": [span | {"shown": "fictitious-state"}],
            "negative offset": [span | {"start": -1}],
            "past the text": [span | {"end": len(text) + 1}],
            "empty span": [span | {"end": span["start"]}],
            "boolean offset": [span | {"start": True}],
            "fractional offset": [span | {"start": 1.5}],
            "non-list details": [span | {"details": "fictitious detail"}],
            "incomplete detail": [span | {"details": [[1]]}],
            "detail before its sentence": [span | {"details": [[0, 2]]}],
            "detail after its sentence": [span | {"details": [[2, len(text)]]}],
            "detail past the text": [span | {"details": [[2, len(text) + 1]]}],
            "malformed hidden detail": [span | {"shown": "removed", "details": [[2, False]]}],
            "reason on a shown sentence": [span | {"reason": "fictitious"}],
            "reason on a placeholder": [span | {"shown": "placeholder", "reason": "fictitious"}],
            "null reason on a removed sentence": [span | {"shown": "removed", "reason": None}],
            "non-string reason on a removed sentence": [span | {"shown": "removed", "reason": 1}],
        }
        citation = {"offset": 2, "passage": 1, "before": " ", "text": "Fictitious Quay [1]"}
        quotation = {"start": 2, "end": 10, "whole": True}
        bad_citations: dict[str, object] = {
            "null list": None, "non-list": {}, "non-object": [False],
            "before span": [citation | {"offset": 0}], "after span": [citation | {"offset": len(text)}],
            "boolean offset": [citation | {"offset": True}], "fractional offset": [citation | {"offset": 2.0}],
            "boolean passage": [citation | {"passage": True}], "fractional passage": [citation | {"passage": 1.5}],
            "zero passage": [citation | {"passage": 0}], "negative passage": [citation | {"passage": -1}],
            "non-string before": [citation | {"before": False}], "non-string text": [citation | {"text": []}],
            **{f"missing {key}": [{field: value for field, value in citation.items() if field != key}] for key in citation},
        }
        bad_quotations: dict[str, object] = {
            "null list": None, "non-list": {}, "non-object": [False],
            "before span": [quotation | {"start": 0}], "after span": [quotation | {"end": len(text)}],
            "empty": [quotation | {"end": quotation["start"]}], "reversed": [quotation | {"end": 1}],
            "boolean start": [quotation | {"start": True}], "fractional end": [quotation | {"end": 10.0}],
            "non-boolean whole": [quotation | {"whole": 1}],
            **{f"missing {key}": [{field: value for field, value in quotation.items() if field != key}] for key in quotation},
        }
        cases.update({f"citation {label}": [span | {"citations": value}] for label, value in bad_citations.items()})
        cases.update({f"quotation {label}": [span | {"quotations": value}] for label, value in bad_quotations.items()})
        later = events.answer("Fictitious later answer.", "complete", {})
        for case, sentences in cases.items():
            payload = {"text": text, "sentences": sentences}
            by_event = {"text": (events.encode("text", payload), later), "answer": (events.encode("answer", payload),)}
            for kind, frames in by_event.items():
                for streamed in (True, False):
                    with self.subTest(case=case, kind=kind, streamed=streamed):
                        expected = error(PIPE._STREAM_ERROR)
                        self.assertEqual(await self.invoke(*frames, streamed=streamed), [expected] if streamed else expected)
                        self.assertEqual(self.emitted, [])
                        self.assertTrue(self.stream.closed)

    async def test_recorded_turns_marked_text_matches_the_original_page_text(self) -> None:
        turns = await asyncio.to_thread(lambda: list(replay_recorded_turns()))
        for record, emitted in turns:
            with self.subTest(cases=record["cases"]):
                displayed = []
                for kind, data in emitted:
                    if kind == "text":
                        displayed.append((kind, PIPE._marked_text(data)))
                    elif kind == "answer":
                        displayed.append((kind, await self.invoke(events.encode("answer", data), streamed=False)))
                self.assertEqual(displayed, [(event["kind"], event["marked_text"]) for event in record["events"]])

    async def test_answer_composes_parts_and_uses_wire_content_for_the_refusal_separator(self) -> None:
        refusal = "Fictitious refusal."
        parts: list[dict[str, object]] = [
            {"kind": "refusal", "text": refusal},
            {"kind": "thin_support", "text": "Fictitious support."},
            {"kind": "cut_short", "text": "Fictitious truncation."},
            {"kind": "removals", "text": "Fictitious removal.", "reasons": [{"reason": "fictitious", "count": 1}]},
            {"kind": "reach", "text": "Fictitious reach."},
            {"kind": "fictitious_new_part", "text": "Fictitious extra."},
            {"kind": "footer", "text": "Fictitious footer."},
        ]
        closing = f"{refusal}\n\nFictitious support.\n\nFictitious reach.\n\nFictitious footer."
        span = {"start": 0, "end": 0, "kind": "source_claim", "shown": "sentence", "details": []}
        cited = span | {"citations": [{"offset": 0, "passage": 1, "before": "", "text": "Fictitious Quay [1]"}]}
        whitespace = span | {"kind": "analysis", "end": 2}
        for text, sentences, prefix in (
            ("", [], ""),
            ("Fictitious answer.", [], "Fictitious answer.\n\n"),
            (" \t", [whitespace], f"{notice.ANALYSIS_LABEL}  \t"),
            ("", [cited], "Fictitious Quay [1]\n\n"),
        ):
            with self.subTest(text=text, sentences=sentences):
                frame = events.encode("answer", {"text": text, "sentences": sentences, "parts": parts})
                self.assertEqual(await self.invoke(frame), [prefix + closing])

    async def test_malformed_closing_parts_fail_closed(self) -> None:
        removal = {"kind": "removals", "text": "Fictitious removals."}
        reason = {"reason": "fictitious", "count": 1}
        malformed_reasons: tuple[object, ...] = (
            None, {}, [False], [{}], [{"reason": "fictitious"}], [{"count": 1}], [reason | {"reason": False}],
            *([reason | {"count": count}] for count in (False, 0, -1, 1.0, "1")),
        )
        for index, parts in enumerate((
            *MALFORMED_CLOSING_PARTS, [removal], *([removal | {"reasons": reasons}] for reasons in malformed_reasons),
        )):
            frame = events.encode("answer", {"text": "Fictitious answer.", "sentences": [], "parts": parts})
            for streamed in (True, False):
                with self.subTest(case=index, streamed=streamed):
                    expected = error(PIPE._STREAM_ERROR)
                    self.assertEqual(await self.invoke(frame, streamed=streamed), [expected] if streamed else expected)
                    self.assertEqual(self.emitted, [])
                    self.assertTrue(self.stream.closed)

    async def test_removed_span_with_a_reason_keeps_its_text(self) -> None:
        text = notice.REMOVAL_NOTICE
        span = {"start": 0, "end": len(text), "kind": "source_claim", "shown": "removed", "details": []}
        for fields in (span, span | {"reason": "fictitious"}):
            with self.subTest(reason=fields.get("reason")):
                self.emitted.clear()
                body = {"text": text, "sentences": [fields]}
                self.assertEqual(await self.invoke(events.encode("text", body), events.encode("answer", body)), [text])
                self.assertEqual(self.emitted, [{"type": "message", "data": {"content": text}}])

    async def test_marked_answer_round_trips_as_history_with_label_and_without_underline(self) -> None:
        detail = "Fictitious hat"
        text = f"{detail} was blue."
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "user_fact", "shown": "sentence", "details": ((0, len(detail)),),
            "citations": [], "quotations": [], "reason": None,
        }
        marked, = await self.invoke(events.answer(text, "complete", {}, sentences=[span]))
        self.assertEqual(marked, f"{notice.ANALYSIS_LABEL} <u>{detail}</u> was blue.")

        followup = "Fictitious follow-up question."
        body = {"messages": [
            *BODY["messages"],
            {"role": "assistant", "content": marked},
            {"role": "user", "content": followup},
        ]}
        await self.invoke(events.answer("Fictitious follow-up answer.", "complete", {}), body=body)
        self.assertEqual(json.loads(self.requests[-1].content)["history"], [
            {"role": "user", "text": QUESTION},
            {"role": "assistant", "text": f"{notice.ANALYSIS_LABEL} {text}"},
        ])

    async def test_each_answer_end_word_yields_only_the_service_text(self) -> None:
        for end in get_args(events.EndWord):
            with self.subTest(end=end):
                answer = f" Fictitious answer ending {end}.\n"
                self.assertEqual(await self.invoke(events.answer(answer, end, {})), [answer])
        self.assertEqual(self.emitted, [])

    async def test_answer_that_looks_like_sse_is_still_one_content_chunk(self) -> None:
        text = "data: a fictitious answer."
        result = await self.invoke(events.answer(text, "complete", {}))
        self.assertEqual(result, [{"choices": [{"delta": {"content": text}}]}])

    async def test_failure_keeps_painted_text_and_yields_only_the_frontend_error(self) -> None:
        failure = TurnFailure(State.INVALID_REQUEST)
        partial = f"Fictitious partial text. {notice.VERIFYING_PLACEHOLDER}\n\n"
        result = await self.invoke(
            events.phase("retrieve", {}, line=RETRIEVE_LINE), events.text(partial), events.failure(failure),
        )
        self.assertEqual(result, [error(cast(str, failure.to_body()["error"]["message"]))])
        self.assertEqual(self.emitted, [
            status(RETRIEVE_LINE), {"type": "message", "data": {"content": partial}}, status(RETRIEVE_LINE, done=True),
        ])

    async def test_task_returns_empty_text_before_settings_or_any_request(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for streamed in (True, False):
                self.assertEqual(await self.invoke(task="fictitious-task", streamed=streamed, user=None, body={}), "")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_request_refuses_a_missing_user_email_id_or_question_before_http(self) -> None:
        for user in (None, {}, {"id": USER["id"]}, {"email": USER["email"]}, {**USER, "email": " "}):
            with self.subTest(user=user):
                self.assertEqual(await self.invoke(user=user), error(PIPE._USER_ERROR))
        self.assertEqual(await self.invoke(body={"messages": []}), error(PIPE._MESSAGE_ERROR))
        oversized = {"messages": [{"role": "user", "content": "x" * endpoint._BODY_LIMIT_BYTES}]}
        self.assertEqual(await self.invoke(body=oversized), error(PIPE._SIZE_ERROR))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_nonstreamed_call_returns_the_whole_answer_and_emits_no_text(self) -> None:
        whole = "Fictitious whole answer."
        result = await self.invoke(
            events.phase("retrieve", {}, line=RETRIEVE_LINE), events.text("Fictitious partial text."),
            events.answer(whole, "truncated", {}), streamed=False,
        )
        self.assertEqual(result, whole)
        self.assertEqual(self.emitted, [status(RETRIEVE_LINE), status(RETRIEVE_LINE, done=True)])

    async def test_nonstreamed_failures_return_the_frontend_error_value(self) -> None:
        failure = TurnFailure(State.INVALID_REQUEST)
        message = cast(str, failure.to_body()["error"]["message"])
        self.assertEqual(await self.invoke(events.failure(failure), streamed=False), error(message))
        self.assertEqual(await self.invoke(json.dumps(failure.to_body()).encode(), status_code=failure.status,
                                           streamed=False), error(message))
        self.assertEqual(await self.invoke(events.text("Fictitious partial text."), streamed=False),
                         error(PIPE._INCOMPLETE_ERROR))
        self.assertEqual(self.emitted, [])

    async def test_streamed_refusal_uses_service_message_and_other_bodies_get_fixed_error(self) -> None:
        failure = TurnFailure(State.INVALID_REQUEST)
        message = cast(str, failure.to_body()["error"]["message"])
        self.assertEqual(await self.invoke(json.dumps(failure.to_body()).encode(), status_code=failure.status),
                         [error(message)])
        for data in (b"Fictitious proxy body", b'{"detail":"Fictitious detail"}', b'{"error":{"message":42}}'):
            with self.subTest(data=data):
                self.assertEqual(await self.invoke(data, status_code=503), [error(PIPE._REFUSAL_ERROR)])
        self.assertEqual(self.emitted, [])

    async def test_search_unavailable_is_reported_as_a_frontend_error(self) -> None:
        failure = TurnFailure(State.NO_LIVE_GENERATION)
        body = json.dumps(failure.to_body()).encode()
        expected = error(notice.SEARCH_UNAVAILABLE)
        self.assertEqual(failure.status, 503)
        self.assertEqual(await self.invoke(body, status_code=failure.status), [expected])
        self.assertEqual(await self.invoke(body, status_code=failure.status, streamed=False), expected)
        self.assertEqual(self.emitted, [])

    async def test_malformed_stream_fails_closed_before_the_next_event(self) -> None:
        for bad in (
            b"event: fictitious-kind\ndata: {}\n\n", b"event: text\ndata: {\n\n", b"event: text\ndata: []\n\n",
            b"data: {}\n\n", b"event: text\n\n", b"event: text\ndata: {}\ndata: {}\n\n",
            events.encode("text", {"text": 42}), events.encode("answer", {}), events.encode("failure", {}),
            events.encode("passage", {
                "number": 1, "chunk_id": "fictitious-a", "pool_rank": 1,
                "citation": "Fictitious Opinion A [1]", "document": "Fictitious passage A.", "payload": {},
            }),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(await self.invoke(bad, events.answer("Fictitious later answer.", "complete", {})),
                                 [error(PIPE._STREAM_ERROR)])
                self.assertTrue(self.stream.closed)
        self.assertEqual(self.emitted, [])

    async def test_eof_without_terminal_event_keeps_the_prefix_and_returns_error(self) -> None:
        text = "Fictitious paragraph.\n\n"
        self.assertEqual(await self.invoke(events.phase("retrieve", {}, line=RETRIEVE_LINE), events.text(text)),
                         [error(PIPE._INCOMPLETE_ERROR)])
        self.assertEqual(self.emitted, [
            status(RETRIEVE_LINE), {"type": "message", "data": {"content": text}}, status(RETRIEVE_LINE, done=True),
        ])

    async def test_incomplete_terminal_frame_is_a_stream_error(self) -> None:
        partial = events.answer("Fictitious incomplete answer.", "complete", {}).removesuffix(b"\n")
        self.assertEqual(await self.invoke(partial), [error(PIPE._STREAM_ERROR)])

    async def test_read_timeout_is_a_fixed_error_and_cancellation_passes_through(self) -> None:
        phase = events.phase("retrieve", {}, line=RETRIEVE_LINE)
        self.assertEqual(await self.invoke(phase, httpx.ReadTimeout("fictitious internal detail")),
                         [error(PIPE._CONNECTION_ERROR)])
        self.assertEqual(self.emitted, [status(RETRIEVE_LINE), status(RETRIEVE_LINE, done=True)])
        self.assertTrue(self.stream.closed)
        self.emitted.clear()
        with self.assertRaises(asyncio.CancelledError):
            await self.invoke(phase, asyncio.CancelledError())
        self.assertEqual(self.emitted, [status(RETRIEVE_LINE)])
        self.assertTrue(self.stream.closed)
