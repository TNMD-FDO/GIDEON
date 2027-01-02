"""Hold the Legal Pipe to the frontend loader and the research turn's wire format.

The groups: the Pipe's source rules, `look` Valve, and service couplings. The
fail-closed reader, recorded turns byte-equal under `inline`, and each
`answer-looks.json` case and `answer-drawings.json` stream in all three looks.
The lean status lines, their separator `statusline.py`'s, and the history's
names restored by the name-only form. The opinion link after the address
escape, and its refusals. Matter notes by type, part, and fact. A forced end
of thinking's stream shapes through the mechanics and the service's encoders
into the Pipe in every look, streamed and not, and the one-event paragraph
shape of 2026-12-03.
"""

import ast
import asyncio
import inspect
import json
import os
import re
import sys
import unittest
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast, get_args
from unittest.mock import patch

import httpx
import pytest
import test_turn_hold
from legal_pipe_loader import load_pipe
from test_turn_answer import (
    CITATION_HIT,
    event_data,
    forced_end_streams,
    mechanics_for,
    payload,
)
from test_turn_chip import recorded_names
from test_turn_endpoint import replay_recorded_turns
from test_turn_events import MALFORMED_CLOSING_PARTS
from test_turn_legs import turn_fixture
from test_turn_notice import assert_no_green_state
from test_turn_states import sample_failure

from gideon import guardrail
from gideon.api import contextwindow
from gideon.api.upstream import (
    UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS,
    UPSTREAM_CONNECT_TIMEOUT_SECONDS,
)
from gideon.casecite.found import FoundCitation
from gideon.evaluation.turns import legal
from gideon.host.render.api import (
    API_CHAT_HEADER,
    API_SOURCE_HEADER,
    API_USER_ID_HEADER,
    api_base_url,
)
from gideon.turn import (
    admission,
    attachments,
    chip,
    endpoint,
    events,
    history,
    hold,
    matterfacts,
    notice,
    prompt,
    research,
    statusline,
)
from gideon.turn.answer import AnswerMechanics, _sentence_payloads, stream_state
from gideon.turn.citation import (
    LABELLED_SECTIONS,
    NAMED_SECTIONS,
    SECTION_LABELS,
    UPLOAD_SECTION_TYPES,
    CanonicalSpan,
    PageFacts,
    PageRow,
    TextPiece,
    build_citation_parts,
    writing_label,
)
from gideon.turn.finalset import FinalHit
from gideon.turn.passages import Passage
from gideon.turn.states import State, TurnFailure

PIPE_PATH = Path(__file__).resolve().parent.parent / "compose/open-webui/functions/legal_pipe.py"
PIPE = load_pipe(PIPE_PATH)
KEY = "fictitious-connection-key"
TOKEN = "fictitious-session-token"
MESSAGE_ID = "11111111-1111-4111-8111-111111111111"
USER = {"email": "person@example.invalid", "id": "fictitious-user"}
METADATA = {"chat_id": "local:fictitious-chat", "message_id": MESSAGE_ID}
FILE_IDS = ("22222222-2222-4222-8222-222222222222", "33333333-3333-4333-9333-333333333333")
ENVIRONMENT = {"OPENAI_API_BASE_URLS": api_base_url(), "OPENAI_API_KEYS": KEY}
QUESTION = "A fictitious research question."
BODY = {"messages": [{"role": "user", "content": QUESTION}]}
RETRIEVE_LINE = "Searched the fictitious collection · 2 passages"
LOOKS: tuple[Literal["lean", "cards", "inline"], ...] = ("inline", "cards", "lean")
CARDS_PASSAGE: dict[str, Any] = {
    "number": 1, "chunk_id": "fictitious-chunk", "pool_rank": 2,
    "name": "Fictitious Quay [1]", "citation": "Fictitious Quay [1]",
    "document": "Fictitious court text.",
    "payload": {"doc_id": "fictitious-document", "section_type": "majority", "case": "99001", "writing": "majority"},
    "badges": ["persuasive", "fictitious-future-badge"], "bare_citation": "",
    "writing_label": None,
    "risk_state": None, "risk_parenthetical": None,
}


def status(line: str, *, done: bool = False) -> dict[str, object]:
    return {"type": "status", "data": {"description": line, "done": done}}


def error(message: str) -> dict[str, object]:
    return {"error": {"detail": message}}


def signed_request(token: str) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(token=SimpleNamespace(credentials=token)))


def malformed_fields(
    payload: dict[str, Any], fields: dict[str, tuple[object, ...]],
) -> Iterator[tuple[str, dict[str, Any]]]:
    for field, values in fields.items():
        yield f"missing {field}", {key: value for key, value in payload.items() if key != field}
        for value in values:
            yield f"{field}={value!r}", payload | {field: value}


def answer_look_frames(case: dict[str, Any]) -> tuple[bytes, ...]:
    generate = (events.phase("generate", 1, line="Writing a fictitious answer"),) if case["generate"] else ()
    return (
        *(events.encode("passage", passage) for passage in case["passages"]),
        events.phase("retrieve", {}, line=RETRIEVE_LINE),
        *generate,
        *(events.encode("text", event) for event in case["texts"]),
        events.encode("answer", case["answer"]),
    )


def joined_quotation_payloads(case: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    passage, = case["passages"]
    text = passage["document"]
    hit = replace(CITATION_HIT, span=CanonicalSpan(CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(text), text))
    mechanics = AnswerMechanics(
        stream_state(QUESTION, guardrail.EVAL_SOURCE), (hit,), test_turn_hold.PARAGRAPH_CONFIG,
        **test_turn_hold.citation_inputs(),
    )
    terminal = mechanics.process(payload({"content": case["typed"]}, finish_reason="stop"))
    answer = terminal.answer_event({})
    assert terminal.outcome == "finished" and terminal.end == "complete" and answer is not None
    return [event_data(event, "text") for event in terminal.events], event_data(answer, "answer")


def fictitious_span(
    start: int, text: str, *passages: dict[str, Any],
    kind: events.SentenceKind = "source_claim", shown: events.SentenceShown = "sentence",
) -> events.SentencePayload:
    end = start + len(text)
    return {
        "start": start, "end": end, "kind": kind, "shown": shown, "details": (),
        "citations": [{
            "offset": end, "passage": passage["number"], "before": " ", "text": passage["citation"],
            "form": "full", "bare_text": passage["bare_citation"], "unpinciteable_line": None,
            "pages": None, "pincite": "none", "full_bare_text": passage["bare_citation"],
        } for passage in passages],
        "quotations": [], "reason": "source_not_found" if shown == "removed" else None,
    }


class FileRules(unittest.TestCase):
    def setUp(self) -> None:
        self.source = PIPE_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def test_import_boundary_allows_pydantic_at_module_level_and_defers_httpx(self) -> None:
        imports = (ast.Import, ast.ImportFrom)
        deferred = {
            node for scope in ast.walk(self.tree) if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(scope) if isinstance(node, imports)
        }
        deferred_roots = set()
        module_roots = set()
        pydantic_names: set[str] = set()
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
                module_roots.update(roots - sys.stdlib_module_names)
                if "pydantic" in roots:
                    assert isinstance(node, ast.ImportFrom)
                    self.assertEqual(node.module, "pydantic")
                    self.assertTrue(all(alias.asname is None for alias in node.names))
                    pydantic_names.update(alias.name for alias in node.names)
        self.assertEqual(module_roots, {"pydantic"})
        self.assertEqual(pydantic_names, {"BaseModel", "Field"})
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

    def test_pipe_has_only_the_reserved_parameters_it_reads_and_one_valve(self) -> None:
        pipe = PIPE.Pipe()
        self.assertTrue(inspect.iscoroutinefunction(pipe.pipe))
        self.assertEqual(tuple(inspect.signature(pipe.pipe).parameters), (
            "body", "__request__", "__metadata__", "__user__", "__event_emitter__", "__task__",
        ))
        self.assertEqual(pipe.Valves.__qualname__, "Pipe.Valves")
        self.assertEqual(pipe.Valves.__annotations__, {"look": Literal["lean", "cards", "inline"]})
        self.assertIsInstance(vars(pipe)["valves"], pipe.Valves)
        self.assertEqual(pipe.valves.look, "lean")
        self.assertEqual(pipe.Valves(look="inline").look, "inline")
        self.assertEqual(pipe.Valves(look="lean").look, "lean")
        self.assertFalse(hasattr(pipe, "UserValves"))
        for name in ("Valves", "UserValves", "valves"):
            self.assertFalse(hasattr(PIPE, name))

    def test_status_piece_separator_matches_the_service(self) -> None:
        self.assertEqual(PIPE._PIECE_SEPARATOR, statusline._PIECE_SEPARATOR)


class Request(unittest.TestCase):
    def test_history_keeps_link_site_backslashes_only_on_a_closed_cards_opener(self) -> None:
        for name, pair in turn_fixture("link-escapes.json").items():
            with self.subTest(site=name):
                subject, body = pair["escaped"], pair["text"]
                opener = f':::source{{subject="{subject}"}}'
                stored = f"{opener}\r\n{subject}\r\n:::\r\n{subject}"
                self.assertEqual(PIPE._strip_history(stored), f"{subject}. {body}\r\n{body}")
                self.assertEqual(PIPE._strip_history(opener), f':::source{{subject="{body}"}}')

    def test_left_out_note_matches_the_legal_note_alert(self) -> None:
        self.assertEqual(contextwindow.NOTE_OPEN, PIPE._ALERT_OPEN % PIPE._NOTE)
        self.assertEqual(
            contextwindow.left_out_note(),
            PIPE._alert(PIPE._NOTE, contextwindow.LEFT_OUT_SENTENCE),
        )

    def test_lean_history_names_the_same_cases_as_cards_in_the_service(self) -> None:
        def name_only(text: str) -> str:
            # Supply the fictitious reporter spans at the citation adapter seam.
            findings = [
                FoundCitation(match.start(), match.end(), "full", "case", None, None, None, None, None, None)
                for match in re.finditer(r"\b[0-9]+ F\.3d [0-9]+\b", text)
            ]
            return history.name_only(text, findings)

        for name, case in turn_fixture("answer-looks.json").items():
            with self.subTest(case=name):
                rows = {}
                for line in case["cards"]["stored"].splitlines():
                    if line.startswith("| ["):
                        pill, citation, _ = PIPE._undo_link_escapes(line)[2:-2].split(" | ", 2)
                        rows[int(pill[1:-1])] = citation.replace(r"\|", "|")
                shown = {
                    citation["passage"] for span in case["answer"]["sentences"]
                    if span["shown"] == "sentence" for citation in span["citations"]
                }
                self.assertEqual(set(rows), shown)
                passages = [passage for passage in case["passages"] if passage["number"] in rows]
                expected_cases = {passage["payload"]["case"] for passage in passages}
                cards = name_only(PIPE._strip_history(case["cards"]["stored"]))
                lean = name_only(PIPE._strip_history(case["lean"]["stored"]))
                # A short name and a Citation cell can name the same case differently.
                card_cases = {
                    passage["payload"]["case"] for passage in passages
                    if name_only(passage["name"]).strip() in cards
                }
                lean_cases = {
                    passage["payload"]["case"] for passage in passages
                    if name_only(rows[passage["number"]]).strip() in lean
                }
                self.assertEqual(card_cases, expected_cases)
                self.assertEqual(lean_cases, card_cases)

    def test_lean_history_attributes_each_labelled_claim_once(self) -> None:
        case = turn_fixture("answer-looks.json")["labelled-writings"]
        restored = PIPE._strip_history(case["lean"]["stored"])
        answer = case["answer"]
        passages = {passage["number"]: passage for passage in case["passages"]}
        claims = [answer["text"][span["start"]:span["end"]] for span in answer["sentences"]]
        for index, span in enumerate(answer["sentences"]):
            with self.subTest(claim=claims[index]):
                start = restored.index(claims[index])
                end = restored.index(claims[index + 1], start) if index + 1 < len(claims) else len(restored)
                label = passages[span["citations"][0]["passage"]]["writing_label"]
                if label is not None:
                    self.assertEqual(restored[start:end].count(label), 1)
                    self.assertNotIn(f"*{label}*", restored[start:end])

    def test_lean_history_uses_only_the_first_pill_row_of_each_group(self) -> None:
        label = "(Fictitious *Reed*, J., concurring)"
        drawing = ':::source{subject=" "}\n' + r"Fictitious claim. *(Fictitious \*Reed\*, J., concurring)* [1][2] [3]" + "\n:::"
        first = f"Fictitious Quay | Dock {label}"
        other = "Fictitious other source"
        rows = [PIPE._table_row("[2]", "Fictitious other passage", ""), PIPE._table_row("[3]", other, "")]
        header = [PIPE._table_row(*PIPE._TABLE_HEADER), PIPE._TABLE_DIVIDER]
        for first_row in ([], [PIPE._table_row("[1]", first, "")]):
            with self.subTest(has_first_row=bool(first_row)):
                stored = drawing + "\n\n" + "\n".join(header + first_row + rows)
                attribution = first if first_row else f"{label} [1][2]"
                self.assertEqual(PIPE._strip_history(stored), f"Fictitious claim. {attribution} {other}\n")

    def test_nearing_note_matches_the_legal_note_alert(self) -> None:
        self.assertEqual(contextwindow.NOTE_OPEN, PIPE._ALERT_OPEN % PIPE._NOTE)
        self.assertEqual(
            contextwindow.nearing_note(),
            PIPE._alert(PIPE._NOTE, contextwindow.NEARING_SENTENCE),
        )

    def test_inline_history_changes_only_exact_underline_tags(self) -> None:
        text = (
            f" \t{notice.ANALYSIS_LABEL} Fictitious <u>bell</u> [2]. <U>Fictitious casing.</U>\r\n\r\n"
            '| Source | Citation | Notes |\r\n| -- | --- | --- |\r\n| [2] | Fictitious folio | Published |\r\n\r\n'
            ':::source{subject="Fictitious caption" extra="attribute"}\r\nFictitious prose.\r\n:::\r\n\r\n'
            ':::source{subject="Fictitious unclosed example"}\r\nFictitious trailing prose.\r\n:::  '
        )
        self.assertEqual(PIPE._history([{"role": "assistant", "content": text}]), [
            {"role": "assistant", "text": text.replace("<u>bell</u>", "bell")},
        ])

    def test_history_preserves_an_ordinary_quote_and_a_nonopening_alert_marker(self) -> None:
        quote = (
            "> Fictitious quoted prose.  \nFictitious continuation.\n"
            "> [!NOTE]\n> Fictitious quoted marker.\n\n> [!TIP]\n> Fictitious tip.\n\n"
            "> [!NOTE] Fictitious single-line quote."
        )
        self.assertEqual(PIPE._history([{"role": "assistant", "content": quote}]), [
            {"role": "assistant", "text": quote},
        ])

    def test_history_removes_a_block_with_only_one_adjoining_blank_line(self) -> None:
        before = "  Fictitious preface. \r\n\r\n"
        after = "> Fictitious quotation. \r\n\r\nFictitious prose  continues."
        text = before + "> [!NOTE]\r\n> Fictitious notice.\r\n\r\n\r\n" + after.replace(
            "prose  continues", "prose [2 sentences removed] continues",
        )
        self.assertEqual(PIPE._history([{"role": "assistant", "content": text}]), [
            {"role": "assistant", "text": before + "\r\n" + after},
        ])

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

    def assert_turn(
        self, messages: list[object], metadata: Mapping[str, object], question: str,
        history: list[dict[str, str]], parent: str | None, form_request: str | None = None,
    ) -> None:
        encoded, _ = PIPE._request(
            {"messages": messages}, signed_request(TOKEN), {**METADATA, "assistant_message_id": None, **metadata}, USER, KEY,
        )
        expected: dict[str, object] = {
            "message": question, "history": history, "session_token": TOKEN, "message_id": MESSAGE_ID,
        }
        if parent is not None:
            expected["parent_message_id"] = parent
        if form_request is not None:
            expected["form_request"] = form_request
        self.assertEqual(json.loads(encoded), expected)
        parsed = admission.parse(encoded)
        self.assertEqual(parsed.message, question)
        self.assertEqual([{"role": item.role, "text": item.text} for item in parsed.history or ()], history)
        self.assertEqual(parsed.parent_message_id, parent)
        self.assertEqual(parsed.form_request, form_request.strip() if form_request else None)

    def test_regeneration_reuses_the_questions_history_and_parent_in_both_chats(self) -> None:
        earlier = [
            {"role": "user", "content": "Fictitious first question."},
            {"role": "assistant", "content": "Fictitious first answer."},
        ]
        history = [{"role": row["role"], "text": row["content"]} for row in earlier]
        question = " Fictitious next question.\nSecond part. "
        parts = [{"type": "text", "text": part} for part in question.split("\n")]
        parent = "fixture-first-answer"
        # A temporary chat sends the answer being redone at every pin; a saved chat sends it from v0.12.5.
        for temporary, redone, words in product(
            (False, True), (False, True), ("More Concise", "Add Details", "  Use fictitious examples.\n"),
        ):
            if temporary and not redone:
                continue
            with self.subTest(temporary=temporary, redone=redone, words=words):
                metadata = {
                    "chat_id": "local:fixture" if temporary else "fixture-chat",
                    "user_message": {"content": parts if temporary else question, "parentId": parent},
                }
                messages: list[object] = [*earlier, {"role": "user", "content": question if temporary else parts}]
                if redone:
                    messages.append({"role": "assistant", "content": "Fictitious answer being revised."})
                messages.append({"role": "user", "content": words})
                self.assert_turn(messages, metadata, question, history, parent, words)

    def test_typed_follow_ups_and_retries_in_both_chats_send_the_last_question(self) -> None:
        answer = "Fictitious first answer."
        parent = "fixture-first-answer"
        for temporary, words in product((False, True), ("More Concise", "Fictitious typed question?")):
            with self.subTest(temporary=temporary, words=words):
                metadata = {
                    "chat_id": "local:fixture" if temporary else "fixture-chat",
                    "user_message": {"content": words, "parentId": parent},
                }
                messages: list[object] = [
                    *BODY["messages"], {"role": "assistant", "content": answer}, {"role": "user", "content": words},
                ]
                history = [{"role": "user", "text": QUESTION}, {"role": "assistant", "text": answer}]
                self.assert_turn(messages, metadata, words, history, parent)
                # Try Again ends at the stored question, even when the prior user text is identical.
                repeated = {"role": "user", "content": words}
                retry_history = [{"role": "user", "text": words}, {"role": "assistant", "text": answer}]
                self.assert_turn([repeated, messages[1], repeated], metadata, words, retry_history, parent)


    def test_only_the_nearest_user_can_match_and_continue_response_keeps_the_last_user(self) -> None:
        change = {"role": "user", "content": "More Concise"}
        question = {"role": "user", "content": QUESTION}
        history = [{"role": "user", "text": QUESTION}]
        metadata = {"user_message": {"content": QUESTION, "parentId": None}}
        self.assert_turn([question], metadata, QUESTION, [], None)
        self.assert_turn([question, change], {**metadata, "assistant_message_id": ""}, QUESTION, [], None, change["content"])
        self.assert_turn([question, change], {**metadata, "assistant_message_id": "fixture-answer"},
                         change["content"], history, None)
        self.assert_turn([question, change, {"role": "assistant", "content": "Fictitious placeholder."}],
                         metadata, change["content"], history, None)
        edited = {"role": "user", "content": QUESTION + " "}
        self.assert_turn([question, edited], {"user_message": edited}, edited["content"], history, None)
        self.assert_turn([question, edited, change], metadata, change["content"],
                         [*history, {"role": "user", "text": edited["content"]}], None)
        invalid_metadata: tuple[dict[str, object], ...] = (
            {}, {"user_message": None}, {"user_message": "fixture"}, {"user_message": {}},
            {"user_message": {"content": 1}}, {"user_message": {"content": QUESTION + " "}},
        )
        for invalid in invalid_metadata:
            with self.subTest(metadata=invalid):
                self.assert_turn([question, change], invalid, change["content"], history, None)

    def test_regeneration_requires_text_in_the_trailing_user_message(self) -> None:
        metadata = {"user_message": {"content": QUESTION}, "assistant_message_id": None}
        missing_text: tuple[object, ...] = (None, [], {}, [{"type": "image_url"}])
        for missing in missing_text:
            messages = [*BODY["messages"], {"role": "user", "content": missing}]
            with self.subTest(missing=missing), self.assertRaises(PIPE._PipeError) as raised:
                PIPE._request({"messages": messages}, None, metadata, USER, KEY)
            self.assertEqual(str(raised.exception), PIPE._MESSAGE_ERROR)

    def test_regeneration_refuses_a_blank_stored_question(self) -> None:
        for blank in ("", " \t"):
            messages = [{"role": "user", "content": blank}, {"role": "user", "content": "More Concise"}]
            with self.subTest(blank=blank), self.assertRaises(PIPE._PipeError) as raised:
                PIPE._request({"messages": messages}, None, {"user_message": {"content": blank}}, USER, KEY)
            self.assertEqual(str(raised.exception), PIPE._MESSAGE_ERROR)

    def test_form_request_counts_toward_the_body_limit_and_admission_owns_the_character_limit(self) -> None:
        metadata = {"user_message": {"content": QUESTION}}
        words = "界" * (notice.FORM_REQUEST_LIMIT + 1)
        body = {"messages": [*BODY["messages"], {"role": "user", "content": words}]}
        encoded, _ = PIPE._request(body, None, metadata, USER, KEY)
        self.assertEqual(json.loads(encoded)["form_request"], words)
        with self.assertRaises(TurnFailure) as refused:
            admission.parse(encoded)
        self.assertEqual(refused.exception.state, State.FORM_REQUEST_TOO_LONG)
        self.assertEqual(PIPE._service_message(refused.exception.to_body()), notice.FORM_REQUEST_TOO_LONG)
        with patch.object(PIPE, "_BODY_LIMIT_BYTES", len(encoded) - 1), self.assertRaises(PIPE._PipeError) as raised:
            PIPE._request(body, None, metadata, USER, KEY)
        self.assertEqual(str(raised.exception), PIPE._SIZE_ERROR)

    def test_parent_message_id_comes_only_from_the_user_message_parent(self) -> None:
        parent = "fixture-parent-answer"
        content, _ = PIPE._request(BODY, signed_request(TOKEN), {**METADATA, "user_message": {"parentId": parent}}, USER, KEY)
        self.assertEqual(json.loads(content)["parent_message_id"], parent)
        self.assertEqual(admission.parse(content).parent_message_id, parent)
        invalid_parent_ids: tuple[object, ...] = (None, "", True, [], {}, 1)
        invalid_messages: tuple[object, ...] = (
            None, True, [], 1, "Fictitious message", {}, {"parent_id": parent},
            *({"parentId": value} for value in invalid_parent_ids),
        )
        cases: tuple[dict[str, object], ...] = ({}, {"parent_id": parent}, *({"user_message": value} for value in invalid_messages))
        for metadata in cases:
            with self.subTest(metadata=metadata):
                content, _ = PIPE._request(BODY, None, {**METADATA, **metadata}, USER, KEY)
                self.assertNotIn("parent_message_id", json.loads(content))

    def test_files_without_collections_omit_kb_ids(self) -> None:
        for files in (None, [], {"type": "collection", "id": "fictitious"}, [None, {"type": "file", "id": "fictitious"}]):
            with self.subTest(files=files):
                content, _ = PIPE._request(BODY, None, {"files": files}, USER, KEY)
                self.assertNotIn("kb_ids", json.loads(content))

    def test_collection_ids_keep_first_seen_order_and_leave_validation_to_admission(self) -> None:
        ids = ["outside grammar", *(f"fictitious-{i}" for i in range(admission._KB_IDS_LIMIT))]
        collections = [{"type": "collection", "id": value} for value in ids]
        files = [collections[0], {"type": "file", "id": "ignored"}, *collections, collections[1]]
        content, _ = PIPE._request(BODY, None, {"files": files}, USER, KEY)
        self.assertEqual(json.loads(content)["kb_ids"], ids)

    def test_files_without_file_entries_omit_file_ids(self) -> None:
        other_types = [{"type": kind, "id": FILE_IDS[0]} for kind in (
            "text", "note", "chat", "folder", "image", "fictitious-kind", None,
        )]
        for files in (
            None, [], {"type": "file", "id": FILE_IDS[0]}, "fictitious", [None, "fictitious", *other_types],
            [{"type": "collection", "id": "fictitious-base"}],
        ):
            with self.subTest(files=files):
                content, _ = PIPE._request(BODY, None, {"files": files}, USER, KEY)
                self.assertNotIn("file_ids", json.loads(content))
                self.assertIsNone(admission.parse(content).file_ids)

    def test_file_ids_keep_first_seen_order_beside_collections_in_their_own_field(self) -> None:
        base = {"type": "collection", "id": "fictitious-base"}
        first, second = ({"type": "file", "id": value} for value in FILE_IDS)
        files = [second, base, first, {**second, "name": "fictitious-other-name.txt", "status": "uploaded"}]
        content, _ = PIPE._request(BODY, None, {"files": files}, USER, KEY)
        payload = json.loads(content)
        self.assertEqual(payload["file_ids"], [FILE_IDS[1], FILE_IDS[0]])
        self.assertEqual(payload["kb_ids"], ["fictitious-base"])
        parsed = admission.parse(content)
        self.assertEqual(parsed.file_ids, (FILE_IDS[1], FILE_IDS[0]))
        self.assertEqual(parsed.kb_ids, ("fictitious-base",))

    def test_file_entries_send_only_their_ids_and_leave_validation_to_admission(self) -> None:
        planted = "Fictitious planted document sentence."
        entry = {
            "type": "file", "id": FILE_IDS[0], "name": "fictitious-name.txt", "content": planted,
            "file": {"id": FILE_IDS[0], "data": {"content": planted}, "meta": {"name": "fictitious-name.txt"}},
            "collection_name": "fictitious-collection", "context": "full",
        }
        content, _ = PIPE._request(BODY, None, {"files": [entry]}, USER, KEY)
        self.assertEqual(json.loads(content), {"message": QUESTION, "history": [], "file_ids": [FILE_IDS[0]]})
        for text in (planted, "fictitious-name.txt", "fictitious-collection"):
            self.assertNotIn(text.encode(), content)
        ids = ["outside grammar", *(f"fictitious-{i}" for i in range(admission._FILE_IDS_LIMIT))]
        content, _ = PIPE._request(BODY, None, {"files": [{"type": "file", "id": value} for value in ids]}, USER, KEY)
        self.assertEqual(json.loads(content)["file_ids"], ids)
        with self.assertRaises(TurnFailure) as refusal:
            admission.parse(content)
        self.assertEqual(refusal.exception.state, State.INVALID_REQUEST)

    def test_body_limit_counts_the_file_ids(self) -> None:
        limit = endpoint._BODY_LIMIT_BYTES
        metadata = {"files": [{"type": "file", "id": value} for value in FILE_IDS]}
        older = {"role": "user", "content": "Fictitious older question."}
        sample, _ = PIPE._request({"messages": [older, *BODY["messages"]]}, None, metadata, USER, KEY)
        question = QUESTION + "x" * (limit - len(sample))
        content, _ = PIPE._request(
            {"messages": [older, {"role": "user", "content": question}]}, None, metadata, USER, KEY,
        )
        self.assertEqual(len(content), limit)
        self.assertEqual(json.loads(content)["history"], [{"role": "user", "text": older["content"]}])
        content, _ = PIPE._request(
            {"messages": [older, {"role": "user", "content": question + "x"}]}, None, metadata, USER, KEY,
        )
        self.assertLessEqual(len(content), limit)
        self.assertEqual(json.loads(content)["history"], [])
        self.assertEqual(admission.parse(content).file_ids, FILE_IDS)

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
        parent_id = "fixture-parent-answer"
        kb_id = "fictitious-base"
        metadata = {**METADATA, "user_message": {"parentId": parent_id}, "files": [{"type": "collection", "id": kb_id}]}
        sample_body = {"messages": [{**recent, "content": plain}, *BODY["messages"]]}
        sample, _ = PIPE._request(sample_body, request, metadata, USER, KEY)
        question = QUESTION + "x" * (limit - len(sample))
        older = {"role": "user", "content": "Fictitious older question."}
        content, _ = PIPE._request(
            {"messages": [older, recent, {"role": "user", "content": question}]}, request, metadata, USER, KEY,
        )
        self.assertEqual(len(content), limit)
        self.assertEqual(json.loads(content)["history"], [{"role": "assistant", "text": plain}])
        self.assertEqual(admission.parse(content).message, question)
        self.assertEqual(admission.parse(content).parent_message_id, parent_id)
        self.assertEqual(admission.parse(content).kb_ids, (kb_id,))
        shorter_body = {"messages": [recent, {"role": "user", "content": question + "x"}]}
        content, _ = PIPE._request(shorter_body, request, metadata, USER, KEY)
        self.assertLessEqual(len(content), limit)
        self.assertEqual(json.loads(content)["history"], [])
        self.assertEqual(json.loads(content)["parent_message_id"], parent_id)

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
        _, citation_hit, _ = next(recorded_names())
        hit = FinalHit(
            citation_hit.number, citation_hit.chunk_id, 1, 1, None, citation_hit.authority_tier,
            "score", None, citation_hit.doc_id, 4,
        )
        wire = hit.to_wire()
        self.assertTrue({"html", "name"}.isdisjoint(wire))
        self.assertEqual(wire["doc_id"], hit.doc_id)
        passage = Passage(
            hit.chunk_id, hit.pool_rank, citation_hit.section_type, "Fictitious passage.",
            hit.doc_id, "fictitious-section", hit.tokens,
        )
        source, = chip.build_chips((hit,), (passage,), (citation_hit,), (None,), research.RESEARCH_CONFIG)
        self.assertEqual(source.payload["doc_id"], hit.doc_id)
        self.assertEqual(source.payload["section_type"], passage.section_type)


class Marking(unittest.TestCase):
    def test_opinion_route_and_link_match_the_encoder_and_source_fixture(self) -> None:
        self.assertEqual(PIPE._OPINION_PREFIX, events.OPINION_PREFIX)
        self.assertEqual(PIPE._PASSAGE_ID.pattern, events.PASSAGE_ID.pattern)
        self.assertEqual(PIPE._PASSAGE_ID.flags, events.PASSAGE_ID.flags)
        case = turn_fixture("source-escapes.json")["opinion-link"]
        entry = case["passage"]
        path = events.opinion_path(entry["chunk_id"], entry["payload"])
        self.assertIsNotNone(path)
        self.assertEqual(entry["opinion_path"], path)
        link = case["document"][0].split("\n\n")[-1]
        self.assertEqual(PIPE._OPINION_LINK % path, link)
        self.assertEqual(PIPE._undo_link_escapes(link), link)

        frame = events.passage(
            entry["number"], entry["chunk_id"], entry["pool_rank"], name=entry["name"], citation=entry["citation"],
            document=entry["document"], payload=entry["payload"], bare_citation=entry["bare_citation"],
            treatment_panel=entry["treatment_panel"],
        )
        source, _ = PIPE._read_passage(event_data(frame, "passage"), keep=True)
        self.assertEqual(source["document"], case["document"])

    def test_matter_notes_match_the_turns_document_kind_and_upload_sections(self) -> None:
        self.assertEqual(PIPE._MATTER_DOCUMENT, notice.MATTER_DOCUMENT)
        self.assertEqual(PIPE._MATTER_PARTS, {
            section: label.lower() for section, label in prompt.UPLOAD_SECTION_LABELS.items() if label
        })
        self.assertEqual(PIPE._UPLOAD_SECTION_TYPES, UPLOAD_SECTION_TYPES)
        self.assertEqual(PIPE._FILE_TYPE_WORDS.keys(), matterfacts.FILE_TYPES)
        self.assertEqual(tuple(PIPE._SOURCE_FACT_WORDS), matterfacts.SOURCE_FACTS)

    def assert_matter_notes(
        self, file_type: str | None, section: str, facts: list[str], notes: str,
    ) -> None:
        bare = "Fictitious archive [matter]"
        metadata = {
            "authority_tier": "matter", "case": "fictitious-upload", "writing": "document", "section_type": section,
            "file_type": file_type, "source_facts": facts,
        }
        entry = PIPE._CheckedCitation(0, 1, "", "", pincite="unavailable")
        span = PIPE._CheckedSpan(0, 1, "source_claim", "sentence", (), (entry,), ())
        for look in LOOKS:
            with self.subTest(section=section, file_type=file_type, facts=facts, look=look):
                source, passage = PIPE._read_passage(CARDS_PASSAGE | {
                    "payload": metadata, "bare_citation": bare, "badges": [],
                }, keep=look == "cards")
                self.assertEqual(source["document"][0], f"**Citation**\n\n{bare}\n\n*{notes}*")
                if look == "cards":
                    rows = PIPE._sources_table([span], {1: passage}, {})
                    self.assertEqual(rows.splitlines()[-1], f"| [1] | {bare} | {notes} |")

    def test_matter_notes_in_both_looks_and_the_sources_table(self) -> None:
        types = {
            "pdf": "PDF", "word": "DOCX", "text": "TXT", "powerpoint": "PPTX", "html": "HTML",
            "excel": "XLSX", "delimited": "CSV", None: notice.MATTER_DOCUMENT, "fictitious": notice.MATTER_DOCUMENT,
        }
        self.assertEqual(set(types), {*matterfacts.FILE_TYPES, None, "fictitious"})
        for (file_type, word), section in product(types.items(), UPLOAD_SECTION_TYPES):
            part = prompt.UPLOAD_SECTION_LABELS[section].lower()
            if word in ("XLSX", "CSV"):
                part = ""
            elif section == "body" and word != notice.MATTER_DOCUMENT:
                part = "text"
            self.assert_matter_notes(file_type, section, [], word + (f", {part}" if part else ""))

    def test_matter_facts_follow_the_part_in_display_order(self) -> None:
        for fact in matterfacts.SOURCE_FACTS:
            self.assert_matter_notes("word", "table", [fact], "DOCX, table, " + fact.replace("_", " "))
        self.assert_matter_notes(
            "pdf", "body", list(reversed(matterfacts.SOURCE_FACTS)),
            "PDF, text, hidden row, hidden column, hidden sheet, hidden text, scanned text",
        )

    def test_matter_facts_follow_the_fallback(self) -> None:
        self.assert_matter_notes(None, "table", ["hidden_row"], "Matter document, table, hidden row")
        self.assert_matter_notes("fictitious", "body", ["hidden_text"], "Matter document, hidden text")

    def test_spreadsheet_omits_the_labelled_part_before_facts(self) -> None:
        self.assert_matter_notes("excel", "heading", ["hidden_sheet", "hidden_row"], "XLSX, hidden row, hidden sheet")

    def test_case_notes_ignore_matter_fields(self) -> None:
        entry = PIPE._CheckedCitation(0, 1, "", "", pincite="unavailable")
        span = PIPE._CheckedSpan(0, 1, "source_claim", "sentence", (), (entry,), ())
        for fields in ({}, {"file_type": "pdf", "source_facts": ["scanned_text"]}):
            with self.subTest(fields=fields):
                source, passage = PIPE._read_passage(CARDS_PASSAGE | {
                    "payload": CARDS_PASSAGE["payload"] | fields, "bare_citation": "Fictitious Quay",
                }, keep=True)
                self.assertEqual(source["document"][0], "**Citation**\n\nFictitious Quay\n\n*Published, persuasive*")
                rows = PIPE._sources_table([span], {1: passage}, {})
                self.assertEqual(rows.splitlines()[-1], "| [1] | Fictitious Quay | Published, persuasive, no pincite |")

    def test_matter_short_name_and_whole_citation(self) -> None:
        metadata = {
            "authority_tier": "matter", "case": "fictitious-upload", "writing": "document", "section_type": "body",
            "file_type": "pdf", "source_facts": [],
        }
        source, passage = PIPE._read_passage(CARDS_PASSAGE | {
            "payload": metadata, "badges": [], "name": "Fictitious [1]",
            "citation": "Fictitious.pdf [matter] [1]", "bare_citation": "Fictitious.pdf [matter]",
        }, keep=True)
        self.assertEqual(source["source"]["name"], "Fictitious\u00a0[1]")
        entry = PIPE._CheckedCitation(0, 1, "", "", pincite="none")
        span = PIPE._CheckedSpan(0, 1, "source_claim", "sentence", (), (entry,), ())
        names = PIPE._card_names({1: passage})
        body = PIPE._cards_body("A", [span], {1: passage}, names)
        self.assertEqual(body.splitlines()[0], ':::source{subject="Fictitious"}')
        rows = PIPE._sources_table([span], {1: passage}, names)
        self.assertEqual(rows.splitlines()[-1], "| [1] | Fictitious.pdf [matter] | PDF, text |")

    def test_case_keeps_treatment_in_the_citation_and_pincite_status_in_the_row(self) -> None:
        case = CARDS_PASSAGE | {
            "bare_citation": "Fictitious Quay", "risk_state": "negative", "risk_parenthetical": "(fictitious treatment)",
        }
        source, passage = PIPE._read_passage(case, keep=True)
        self.assertEqual(source["document"][0], (
            "**Citation**\n\nFictitious Quay\n\n*Published, persuasive. Treatment signal (fictitious treatment).*"
        ))
        entry = PIPE._CheckedCitation(0, 1, "", "", pincite="unavailable")
        span = PIPE._CheckedSpan(0, 1, "source_claim", "sentence", (), (entry,), ())
        rows = PIPE._sources_table([span], {1: passage}, {})
        self.assertEqual(rows.splitlines()[-1], "| [1] | Fictitious Quay | Published, persuasive, no pincite |")

    def test_hyphenated_caption_keeps_its_original_card_name(self) -> None:
        name = next(name for form, _, name in recorded_names() if form == "federal caption with consolidated dockets")
        entry, = turn_fixture("answer-looks.json")["hyphenated-caption"]["passages"]
        self.assertEqual(entry["name"], name)
        source, passage = PIPE._read_passage(entry, keep=True)
        self.assertEqual(source["source"]["name"], name.replace(" ", "\u00a0").replace("-", "\u2011"))
        self.assertEqual(passage.name, name)

    def test_link_escapes_in_passage_text_follow_the_passage_label(self) -> None:
        for name, pair in turn_fixture("link-escapes.json").items():
            with self.subTest(pair=name):
                source, _ = PIPE._read_passage(CARDS_PASSAGE | {"document": pair["text"]}, keep=False)
                self.assertEqual(source["document"][1], f"**Passage**\n\n{pair['escaped']}")

    def test_source_escapes_leave_the_label_metadata_and_kept_passage_as_received(self) -> None:
        site = "https://elm.invalid/leaf"
        metadata = {"doc_id": site, "section_type": site, "case": site, "writing": site}
        entry = CARDS_PASSAGE | {
            "name": f"Fictitious {site}", "citation": f"Cite {site}", "bare_citation": f"Leaf {site}",
            "document": f"Read {site}", "payload": metadata.copy(), "writing_label": site,
            "risk_state": "caution", "risk_parenthetical": f"(see {site})",
            "treatment_panel": {"heading": f"Signals at {site}", "paragraphs": [f"See {site}"]},
        }
        source, passage = PIPE._read_passage(entry, keep=True)
        self.assertEqual(source["source"], {"name": f"Fictitious\u00a0{site}"})
        key = {"source": entry["chunk_id"]}
        self.assertEqual(source["metadata"], [key, metadata | key, key])
        self.assertEqual(passage, PIPE._Passage(
            entry["number"], site, site, f"Fictitious {site}", f"Cite {site}", "caution", f"(see {site})",
            ("persuasive",), f"Leaf {site}", site,
        ))

    def test_only_the_addresses_passage_changes_in_the_answer_fixtures(self) -> None:
        sites = []
        for fixture in ("answer-looks.json", "answer-drawings.json"):
            for name, case in turn_fixture(fixture).items():
                for entry in case["passages"]:
                    with self.subTest(fixture=fixture, case=name, number=entry["number"]):
                        with patch.object(PIPE, "_escape_links", side_effect=lambda text: text):
                            baseline, _ = PIPE._read_passage(entry, keep=True)
                        source, _ = PIPE._read_passage(entry, keep=True)
                        if not any(PIPE._LINK_SITE.search(block) for block in baseline["document"]):
                            self.assertEqual(source, baseline)
                            continue
                        sites.append((fixture, name))
                        citation, passage = baseline["document"]
                        if name == "matter-address":
                            # Its document's name holds the sites, so its Citation block alone changes.
                            escaped = PIPE._escape_links(citation)
                            self.assertNotEqual(escaped, citation)
                            self.assertEqual(source, baseline | {"document": [escaped, passage]})
                            continue
                        self.assertEqual(passage, f"**Passage**\n\n{entry['document']}")
                        escaped = entry["document"].replace("https://", "https\\://")
                        self.assertNotEqual(escaped, entry["document"])
                        self.assertEqual(source, baseline | {"document": [citation, f"**Passage**\n\n{escaped}"]})
        self.assertEqual(sites, [("answer-looks.json", "addresses"), ("answer-looks.json", "matter-address")])

    def test_sources_table_escapes_link_sites_in_each_citation_form(self) -> None:
        _, passage = PIPE._read_passage(CARDS_PASSAGE, keep=True)
        key = PIPE._source_key(passage)
        for name, pair in turn_fixture("link-escapes.json").items():
            text = pair["text"]
            for full, bare, fallback in ((text, "Other", "Other"), ("", text, "Other"), ("", "", text)):
                with self.subTest(site=name, full=full, bare=bare):
                    entry = PIPE._CheckedCitation(0, 1, "", "", full_bare_text=full)
                    span = PIPE._CheckedSpan(0, 1, "source_claim", "sentence", (), (entry,), ())
                    rows = PIPE._sources_table([span], {1: passage._replace(bare_citation=bare)}, {key: fallback})
                    self.assertEqual(rows.splitlines()[-1], f"| [1] | {pair['escaped']} | Published, persuasive |")

    def test_link_escape_pairs_go_forward_and_back(self) -> None:
        for name, pair in turn_fixture("link-escapes.json").items():
            with self.subTest(pair=name):
                text, escaped = pair["text"], pair["escaped"]
                self.assertEqual(PIPE._escape_links(text), escaped)
                self.assertEqual(PIPE._undo_link_escapes(escaped), text)
                self.assertEqual(PIPE._insert_marks(text, []), escaped)
                self.assertEqual(PIPE._cards_body(text, [], {}, {}), escaped)
                self.assertEqual(PIPE._strip_history(escaped), text)

    def test_link_escape_round_trips_backslash_runs(self) -> None:
        slash = "\\"
        sites = (
            ("http", ":", "//"), ("https", ":", "//"), ("ftp", ":", "//"),
            ("HTTP", ":", "//"), ("HtTpS", ":", "//"), ("FTP", ":", "//"),
            ("www", ".", ""), ("WwW", ".", ""),
            ("clerk", "@", "a"), ("clerk+", "@", "a"), ("clerk.", "@", "1"),
            ("<custom+form", ":", ""), ("<HTTPS", ":", "//"),
            ("[entry]", "(", ""), ("[label]", ":", ""),
        )
        for (context, site, following), before, at, after in product(sites, range(9), range(9), range(9)):
            with self.subTest(context=context, site=site, before=before, at=at, after=after):
                prefix = f"Fictitious {slash * before}{context}"
                suffix = f"{site}{following}{slash * after}cedar.invalid"
                text = prefix + slash * at + suffix
                escaped = prefix + slash * (2 * at + 1) + suffix
                self.assertEqual(PIPE._escape_links(text), escaped)
                self.assertEqual(PIPE._undo_link_escapes(escaped), text)
                if at % 2 == 0:
                    self.assertEqual(PIPE._undo_link_escapes(text), text)

    def test_scheme_sites_are_escaped_after_marks_and_card_layout(self) -> None:
        pair = turn_fixture("link-escapes.json")["https"]
        paragraph, escaped = pair["text"], pair["escaped"]
        text = "\n\n".join((paragraph, paragraph, paragraph))
        start = len(paragraph) + 2
        end = start + len(paragraph)
        _, passage = PIPE._read_passage(CARDS_PASSAGE | {"name": paragraph}, keep=True)
        citation = PIPE._CheckedCitation(end, passage.number, " ", paragraph + " [1]")
        span = PIPE._CheckedSpan(start, end, "source_claim", "sentence", (), (citation,), ())
        passages = {passage.number: passage}
        names = PIPE._card_names(passages)
        self.assertEqual(
            PIPE._insert_marks(text, [span]),
            "\n\n".join((escaped, escaped + " " + escaped + " [1]", escaped)),
        )
        self.assertEqual(
            PIPE._cards_body(text, [span], passages, names),
            "\n\n".join((escaped, f':::source{{subject="{paragraph}"}}\n{escaped}[1]\n:::', escaped)),
        )

    def test_an_empty_full_form_falls_back_to_the_bare_citation_then_the_card_name(self) -> None:
        _, passage = PIPE._read_passage(CARDS_PASSAGE | {"bare_citation": "Fictitious bare form"}, keep=True)
        entry = PIPE._CheckedCitation(0, passage.number, "", "", "full", "", None, None, "none", "")
        span = PIPE._CheckedSpan(0, 1, "source_claim", "sentence", (), (entry,), ())
        key = PIPE._source_key(passage)
        rows = PIPE._sources_table([span], {passage.number: passage}, {key: "Fictitious card name"})
        self.assertEqual(rows.splitlines()[-1], "| [1] | Fictitious bare form | Published, persuasive |")
        bare = passage._replace(bare_citation="")
        rows = PIPE._sources_table([span], {bare.number: bare}, {key: "Fictitious card name"})
        self.assertEqual(rows.splitlines()[-1], "| [1] | Fictitious card name | Published, persuasive |")

    def test_cards_escape_quoted_subjects_and_table_cells(self) -> None:
        self.assertEqual(
            PIPE._source_card('Fictitious "Lantern"\r\n{{{ pier', "Fictitious sentence.[1]"),
            ":::source{subject=\"Fictitious 'Lantern' { { { pier\"}\nFictitious sentence.[1]\n:::",
        )
        self.assertEqual(
            PIPE._table_row("[1]", "Fictitious Lantern | Pier\nfolio 3", "Published"),
            r"| [1] | Fictitious Lantern \| Pier folio 3 | Published |",
        )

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

    def drawings(self) -> list[str]:
        return [event["data"]["content"] for event in self.emitted if event["type"] == "replace"]

    async def invoke(
        self, *chunks: bytes | BaseException, status_code: int = 200, streamed: bool = True,
        task: str | None = None, user: dict[str, str] | None = USER, body: dict[str, Any] = BODY,
        look: Literal["lean", "cards", "inline"] = "inline",
        metadata: dict[str, Any] = METADATA,
        with_emitter: bool = True,
    ) -> Any:
        self.stream = FakeStream(chunks)

        def reply(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(status_code, stream=self.stream)

        client_class = httpx.AsyncClient

        def connect(**kwargs: Any) -> httpx.AsyncClient:
            return client_class(transport=httpx.MockTransport(reply), **kwargs)

        pipe = PIPE.Pipe()
        pipe.valves = pipe.Valves(look=look)
        with patch.object(httpx, "AsyncClient", side_effect=connect):
            result = await pipe.pipe(
                {**body, "stream": streamed}, __request__=signed_request(TOKEN), __metadata__=metadata,
                __user__=user, __event_emitter__=self.emit if with_emitter else None, __task__=task,
            )
            if inspect.isasyncgen(result):
                self.assertTrue(streamed)
                return [item async for item in result]
            return result

    async def test_transport_failures_show_one_sentence_and_log_only_the_cause_once(self) -> None:
        cases: tuple[tuple[str, int, tuple[bytes | BaseException, ...]], ...] = (
            (PIPE._SETTINGS_ERROR, 200, ()),
            (PIPE._CONNECTION_ERROR, 200, (httpx.ReadTimeout("Fictitious private detail"),)),
            (PIPE._REFUSAL_ERROR, 503, (b"Fictitious proxy reply",)),
            (PIPE._STREAM_ERROR, 200, (b"event: fictitious\ndata: {}\n\n",)),
            (PIPE._INCOMPLETE_ERROR, 200, (events.text("Fictitious partial answer."),)),
        )
        expected = error(notice.FAILED_TURN)
        for streamed in (True, False):
            for cause, status_code, chunks in cases:
                settings = {} if cause == PIPE._SETTINGS_ERROR else ENVIRONMENT
                with (
                    self.subTest(cause=cause, streamed=streamed),
                    patch.dict(os.environ, settings, clear=True),
                    self.assertLogs(PIPE._LOG, level="DEBUG") as logged,
                ):
                    result = await self.invoke(*chunks, status_code=status_code, streamed=streamed)
                    # Settings fail before the generator opens.
                    self.assertEqual(result, [expected] if streamed and cause != PIPE._SETTINGS_ERROR else expected)
                self.assertEqual(logged.output, [f"WARNING:{PIPE.__name__}:{cause}"])

    async def test_answers_and_service_messages_write_no_pipe_line(self) -> None:
        answer = "Fictitious answer."
        # A service may use the very same words as a local cause.
        message = PIPE._STREAM_ERROR
        body = {"error": {"message": message}}
        for streamed in (True, False):
            for frame, code, expected in (
                (events.answer(answer, "complete", {}), 200, answer),
                (events.encode("failure", body), 200, error(message)),
                (json.dumps(body).encode(), 503, error(message)),
            ):
                with self.subTest(streamed=streamed, code=code), self.assertNoLogs(PIPE._LOG, level="DEBUG"):
                    result = await self.invoke(frame, status_code=code, streamed=streamed)
                    self.assertEqual(result, [expected] if streamed else expected)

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
                "source": {"name": name_a.replace(" ", "\u00a0")},
                "document": [f"**Citation**\n\n{cite_a}\n\n*Published*", f"**Passage**\n\n{doc_a}"],
                "metadata": [{"source": "fictitious-a"}, meta_a | {"source": "fictitious-a"}],
            }},
            {"type": "source", "data": {
                "source": {"name": name_b.replace(" ", "\u00a0")},
                "document": [f"**Citation**\n\n{cite_b}\n\n*Published*", f"**Passage**\n\n{doc_b}"],
                "metadata": [{"source": "fictitious-b"}, meta_b | {"source": "fictitious-b"}],
            }},
            status(RETRIEVE_LINE), status("Writing a fictitious answer"),
            {"type": "replace", "data": {"content": first}},
            {"type": "replace", "data": {"content": first + marked_second}},
            status("Verifying a fictitious sentence"), status(RETRIEVE_LINE, done=True),
        ])
        self.assertEqual(self.drawings()[-1], first + marked_second)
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

    async def test_matter_source_keeps_the_file_type_ordered_facts_and_metadata_in_both_looks(self) -> None:
        chunk_id = "ab" * 32
        metadata = {
            "authority_tier": "matter", "case": "fictitious-upload", "writing": "document", "section_type": "table",
            "file_type": "excel", "source_facts": ["hidden_row", "hidden_column", "hidden_sheet"],
            "file_created": "2096-02-29", "file_author": "Fictitious Laurel Finch",
        }
        frame = events.encode("passage", CARDS_PASSAGE | {
            "name": "Inventory [1]", "citation": "Inventory.txt [matter] [1]",
            "bare_citation": "Inventory.txt [matter]", "document": "Fictitious inventory.",
            "payload": metadata, "badges": [], "opinion_path": None, "chunk_id": chunk_id,
        })
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                answer = "Fictitious answer."
                final, = await self.invoke(frame, events.answer(answer, "complete", {}), look=look)
                # The cards and lean looks draw an answer with no generate phase as its note.
                self.assertEqual(final, answer if look == "inline" else f"> [!NOTE]\n> {answer}")
                source, = self.emitted
                self.assertEqual(source["type"], "source")
                self.assertEqual(source["data"]["source"]["name"], "Inventory\u00a0[1]")
                self.assertEqual(source["data"]["metadata"][1], metadata | {"source": chunk_id})
                self.assertEqual(len(source["data"]["document"][0].split("\n\n")), 3)

    async def test_invalid_opinion_paths_stop_the_stream_in_both_looks(self) -> None:
        entry = turn_fixture("source-escapes.json")["opinion-link"]["passage"]
        matter = {"authority_tier": "matter", "case": "fictitious-upload", "writing": "document", "section_type": "body"}
        invalid = {
            "non-string": {"opinion_path": False},
            "another id": {"opinion_path": events.OPINION_PREFIX + "ab" * 32},
            "another prefix": {"opinion_path": "/elsewhere/" + entry["chunk_id"]},
            "trailing segment": {"opinion_path": entry["opinion_path"] + "/extra"},
            "malformed id": {"chunk_id": "fixture-chunk", "opinion_path": events.OPINION_PREFIX + "fixture-chunk"},
            "matter": {"payload": matter},
        }
        for label, fields in invalid.items():
            frame = events.encode("passage", entry | fields)
            for look in LOOKS:
                for streamed in (True, False):
                    with self.subTest(case=label, look=look, streamed=streamed):
                        result = await self.invoke(
                            frame, AssertionError("Invalid opinion path must stop the read."), look=look, streamed=streamed,
                        )
                        expected = error(notice.FAILED_TURN)
                        self.assertEqual(result, [expected] if streamed else expected)
                        self.assertEqual(self.emitted, [])

    async def test_asserted_citations_leave_the_matter_source_event_unchanged(self) -> None:
        passage = CARDS_PASSAGE | {
            "name": "Brief [1]", "citation": "Brief.txt [matter] [1]", "bare_citation": "Brief.txt [matter]",
            "document": "Fictitious brief.", "badges": [],
            "payload": {
                "doc_id": "fixture-brief", "authority_tier": "matter", "section_type": "body",
                "case": "fixture-brief", "writing": "document", "file_type": "text", "source_facts": [],
            },
        }
        asserted: events.AssertedCitationsPayload = {
            "state": "read", "document": "Brief.txt", "line": None,
            "entries": [{
                "reading": "held", "coordinate": "9 Test 1", "citation": "Fictitious Quay, 9 Test 1",
                "opinion": "fixture-opinion", "line": None, "mentions": [{"form": "full", "pin": "23"}],
            }],
        }
        answer = events.answer("Fictitious answer.", "complete", {})
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                await self.invoke(events.encode("passage", passage), answer, look=look)
                baseline, = self.emitted
                self.assertEqual(baseline["type"], "source")
                self.emitted.clear()
                await self.invoke(events.encode("passage", passage | {"asserted_citations": asserted}), answer, look=look)
                self.assertEqual(self.emitted, [baseline])

    async def test_matter_requires_an_upload_section_in_both_looks(self) -> None:
        invalid: tuple[dict[str, object], ...] = ({}, {"section_type": "majority"}, {"section_type": []})
        for look in LOOKS:
            for fields in invalid:
                with self.subTest(look=look, fields=fields):
                    metadata = {
                        "authority_tier": "matter", "case": "fictitious-upload", "writing": "document",
                        "file_type": None, "source_facts": [], **fields,
                    }
                    frame = events.encode("passage", CARDS_PASSAGE | {"payload": metadata})
                    self.assertEqual(await self.invoke(
                        frame, AssertionError("Malformed section must stop the read."), look=look,
                    ), [error(notice.FAILED_TURN)])
                    self.assertEqual(self.emitted, [])

    async def test_matter_requires_valid_file_type_and_source_facts_in_both_looks(self) -> None:
        metadata = {
            "authority_tier": "matter", "case": "fictitious-upload", "writing": "document", "section_type": "body",
        }
        invalid: tuple[dict[str, object], ...] = (
            {"source_facts": []},
            {"file_type": [], "source_facts": []},
            {"file_type": None},
            {"file_type": None, "source_facts": None},
            {"file_type": None, "source_facts": "hidden_row"},
            {"file_type": None, "source_facts": [[]]},
            {"file_type": None, "source_facts": ["fictitious"]},
            {"file_type": None, "source_facts": ["hidden_row", "hidden_row"]},
        )
        for look, fields in product(LOOKS, invalid):
            with self.subTest(look=look, fields=fields):
                frame = events.encode("passage", CARDS_PASSAGE | {"payload": metadata | fields})
                self.assertEqual(await self.invoke(
                    frame, AssertionError("Malformed matter fields must stop the read."), look=look,
                ), [error(notice.FAILED_TURN)])
                self.assertEqual(self.emitted, [])

    async def test_absent_or_null_panel_gives_two_documents_with_treatment_in_the_notes(self) -> None:
        parenthetical = "(fictitious treatment)"
        chunk_id = "fictitious-chunk"
        metadata = {"section_type": "majority"}
        name = "Fictitious Quay [1]"
        passage = {
            "number": 1, "chunk_id": chunk_id, "pool_rank": 2,
            "name": name, "citation": f"Fictitious Quay {parenthetical} [1]",
            "document": "Fictitious court text.", "payload": metadata,
            "badges": [], "bare_citation": "Fictitious Quay",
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
            notes = f"Published. Treatment signal {parenthetical}." if fields.get("risk_parenthetical") else "Published"
            for panel_fields in ({}, {"treatment_panel": None}):
                with self.subTest(fields=fields, panel_fields=panel_fields):
                    self.emitted.clear()
                    event = events.encode("passage", passage | fields | panel_fields)
                    self.assertEqual(await self.invoke(event, terminal), [answer])
                    self.assertEqual(self.emitted, [{"type": "source", "data": {
                        "source": {"name": name.replace(" ", "\u00a0")},
                        "document": [
                            f"**Citation**\n\n{passage['bare_citation']}\n\n*{notes}*",
                            f"**Passage**\n\n{passage['document']}",
                        ],
                        "metadata": [{"source": chunk_id}, metadata | {"source": chunk_id}],
                    }}])

    async def test_treatment_panel_adds_one_document_under_the_same_source(self) -> None:
        chunk_id = "fictitious-chunk"
        name = "Fictitious Quay [1]"
        citation = "Fictitious Opinion [1]"
        document = "Fictitious court text.\n "
        metadata = {**CARDS_PASSAGE["payload"], "tokens": 5}
        answer = "Fictitious answer."
        passage = events.passage(
            1, chunk_id, 2, name=name, citation=citation, document=document, payload=metadata,
            treatment_panel={
                "heading": "Treatment signals",
                "paragraphs": ["Fictitious first paragraph.", "Fictitious second paragraph."],
            },
        )
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                result = await self.invoke(passage, events.answer(answer, "complete", {}), look=look)
                self.assertIsInstance(result[0], str)
                self.assertEqual(self.emitted, [{"type": "source", "data": {
                    "source": {"name": name.replace(" ", "\u00a0")},
                    "document": [
                        f"**Citation**\n\n{citation}\n\n*Published*",
                        f"**Passage**\n\n{document}",
                        "**Treatment signals**\n\nFictitious first paragraph.\n\nFictitious second paragraph.",
                    ],
                    "metadata": [{"source": chunk_id}, metadata | {"source": chunk_id}, {"source": chunk_id}],
                }}])

    async def test_both_looks_emit_the_escaped_documents_of_each_source(self) -> None:
        terminal = events.answer("Fictitious answer.", "complete", {})
        for name, case in turn_fixture("source-escapes.json").items():
            entry = case["passage"]
            frame = events.encode("passage", entry)
            without_path = {key: value for key, value in entry.items() if key != "opinion_path"}
            baseline, _ = PIPE._read_passage(without_path, keep=False)
            if entry.get("opinion_path") is not None:
                path = events.opinion_path(entry["chunk_id"], entry["payload"])
                self.assertEqual(entry["opinion_path"], path)
                baseline["document"][0] += "\n\n" + PIPE._OPINION_LINK % path
            for look in LOOKS:
                with self.subTest(case=name, look=look):
                    self.emitted.clear()
                    await self.invoke(frame, terminal, look=look)
                    source, = self.emitted
                    self.assertEqual(source["type"], "source")
                    self.assertEqual(set(source["data"]["source"]), {"name"})
                    self.assertEqual(source["data"]["document"], case["document"])
                    self.assertEqual(source["data"], baseline)

    async def test_source_citation_is_a_paragraph_between_its_label_and_notes(self) -> None:
        bare_citation = "Fictitious Quay, fictitious folio 3"
        fallback = "Fictitious Quay [unpublished] [1]"
        parenthetical = "(negative cite: Fictitious Orchard — check)"
        cases = (
            ("published", {"bare_citation": bare_citation, "badges": []}, bare_citation, "*Published*"),
            ("unpublished persuasive", {"bare_citation": bare_citation, "badges": ["unpublished", "persuasive"]},
             bare_citation, "*Unpublished, persuasive*"),
            ("empty bare citation", {"bare_citation": "", "citation": fallback, "badges": ["unpublished"]},
             fallback, "*Unpublished*"),
            ("flagged", {
                "bare_citation": bare_citation, "citation": f"{bare_citation} {parenthetical} [1]",
                "badges": ["unknown", "persuasive"], "risk_state": "negative", "risk_parenthetical": parenthetical,
            }, bare_citation, f"*Publication status unknown, persuasive. Treatment signal {parenthetical}.*"),
        )
        terminal = events.answer("Fictitious answer.", "complete", {})
        for label, fields, citation, notes in cases:
            for look in LOOKS:
                with self.subTest(case=label, look=look):
                    self.emitted.clear()
                    frame = events.encode("passage", CARDS_PASSAGE | fields)
                    await self.invoke(frame, terminal, look=look)
                    source, = self.emitted
                    citation_block, passage_block = source["data"]["document"]
                    self.assertEqual(citation_block.split("\n\n"), ["**Citation**", citation, notes])
                    self.assertEqual(passage_block, f"**Passage**\n\n{CARDS_PASSAGE['document']}")

    async def test_source_citation_replaces_line_breaks_with_spaces(self) -> None:
        citation = "Fictitious Quay,\r\nfictitious folio\u20283"
        terminal = events.answer("Fictitious answer.", "complete", {})
        for fields, expected in (
            ({"bare_citation": citation}, "Fictitious Quay, fictitious folio 3"),
            ({"bare_citation": "", "citation": f"{citation} [1]"}, "Fictitious Quay, fictitious folio 3 [1]"),
        ):
            for look in LOOKS:
                with self.subTest(fields=fields, look=look):
                    self.emitted.clear()
                    frame = events.encode("passage", CARDS_PASSAGE | fields)
                    await self.invoke(frame, terminal, look=look)
                    source, = self.emitted
                    self.assertEqual(
                        source["data"]["document"][0], f"**Citation**\n\n{expected}\n\n*Published, persuasive*",
                    )

    async def test_both_source_citations_empty_fails_closed(self) -> None:
        frame = events.encode("passage", CARDS_PASSAGE | {"citation": "", "bare_citation": ""})
        for look in LOOKS:
            with self.subTest(look=look):
                self.assertEqual(await self.invoke(
                    frame, AssertionError("An empty citation must stop the read."), look=look,
                ), [error(notice.FAILED_TURN)])
                self.assertEqual(self.emitted, [])
                self.assertTrue(self.stream.closed)

    async def test_malformed_treatment_panels_fail_closed(self) -> None:
        passage = {
            "number": 1, "chunk_id": "fictitious-chunk", "pool_rank": 2, "payload": {},
            "name": "Fictitious Quay [1]", "citation": "Fictitious Quay [1]", "document": "Fictitious court text.",
            "badges": [], "bare_citation": "Fictitious Quay",
        }
        heading, paragraph = "Fictitious treatment", "Fictitious paragraph."
        bad_headings: tuple[object, ...] = (None, False, [], "")
        bad_paragraphs: tuple[object, ...] = (None, False, {}, paragraph, [], [None], [1], [paragraph, ""])
        cases: tuple[object, ...] = (
            [], True, 1, "Fictitious panel", {}, {"heading": heading}, {"paragraphs": [paragraph]},
            *({"heading": value, "paragraphs": [paragraph]} for value in bad_headings),
            *({"heading": heading, "paragraphs": value} for value in bad_paragraphs),
        )
        for panel in cases:
            with self.subTest(panel=panel):
                self.assertEqual(await self.invoke(
                    events.encode("passage", passage | {"treatment_panel": panel}),
                    AssertionError("Malformed treatment must stop the read."),
                ), [error(notice.FAILED_TURN)])
                self.assertEqual(self.emitted, [])
                self.assertTrue(self.stream.closed)

    async def test_malformed_passage_risk_fields_fail_closed(self) -> None:
        passage = {
            "number": 1, "chunk_id": "fictitious-chunk", "pool_rank": 2, "payload": {},
            "name": "Fictitious Quay [1]", "citation": "Fictitious Quay [1]", "document": "Fictitious court text.",
            "badges": [], "bare_citation": "Fictitious Quay",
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
            for look in LOOKS:
                with self.subTest(fields=fields, look=look):
                    base = passage if look == "inline" else CARDS_PASSAGE
                    self.assertEqual(await self.invoke(
                        events.encode("passage", base | fields),
                        AssertionError("Malformed risk must stop the read."), look=look,
                    ), [error(notice.FAILED_TURN)])
                    self.assertEqual(self.emitted, [])
                    self.assertTrue(self.stream.closed)

    async def test_cards_passage_ignores_unknown_badges_and_emits_the_same_source_as_inline(self) -> None:
        metadata = {field: CARDS_PASSAGE["payload"][field] for field in ("case", "writing")}
        frame = events.encode("passage", CARDS_PASSAGE | {"payload": metadata})
        _, passage = PIPE._read_passage(CARDS_PASSAGE | {"payload": metadata}, keep=True)
        self.assertEqual(passage.badges, ("persuasive",))
        self.assertEqual(passage.bare_citation, CARDS_PASSAGE["bare_citation"])

        text = "Fictitious answer."
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [
                {
                    "offset": len(text), "passage": CARDS_PASSAGE["number"],
                    "before": " ", "text": CARDS_PASSAGE["citation"], "form": "full",
                    "bare_text": "Fictitious Quay", "unpinciteable_line": "Fictitious no-pincite line.",
                    "pages": None, "pincite": "unavailable", "full_bare_text": "Fictitious Quay",
                },
                {
                    "offset": len(text), "passage": CARDS_PASSAGE["number"],
                    "before": " ", "text": "Fictitious short cite [1]", "form": "short",
                    "bare_text": "Fictitious short cite", "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": "Fictitious Quay",
                },
            ],
            "quotations": [], "reason": None,
        }
        answer = events.answer(text, "complete", {}, sentences=[span])
        await self.invoke(frame, answer)
        inline_source, = self.emitted
        self.emitted.clear()
        result = await self.invoke(frame, answer, look="cards")
        self.assertIsInstance(result[0], str)
        self.assertEqual(self.emitted, [inline_source])

    async def test_cards_group_by_case_and_writing_and_the_table_keeps_each_passage(self) -> None:
        name = "Fictitious Quay (2099)"
        reporter = "Fictitious Quay v. Lantern, 999 F.4th 41 (6th Cir. 2099)"
        case = "99001"
        opinions = (
            ("fixture-slip", "majority", "majority", reporter, None),
            ("fixture-combined", "majority", "majority", reporter, None),
            ("fixture-typed-court", "per_curiam", "majority", f"{reporter} (per curiam)", None),
            ("fixture-combined", "dissent", "dissent:author:Quillwhistle", f"{reporter} (Quillwhistle, J., dissenting)",
             "(Quillwhistle, J., dissenting)"),
            ("fixture-combined", "dissent", "dissent:author:Mosswicket", f"{reporter} (Mosswicket, J., dissenting)",
             "(Mosswicket, J., dissenting)"),
        )
        frames = []
        spans: list[events.SentencePayload] = []
        sentences = []
        start = 0
        for number, (doc_id, section, writing, bare, label) in enumerate(opinions, 1):
            text = f"The fictitious record states point {number}."
            end = start + len(text)
            short = number in (2, 3)
            frames.append(events.passage(
                number, f"fixture-chunk-{number}", number, name=f"{name} [{number}]", citation=f"{bare} [{number}]",
                bare_citation=bare, document=text, writing_label=label,
                payload={"doc_id": doc_id, "section_type": section, "case": case, "writing": writing},
            ))
            shown_bare = "Fictitious Quay, 999 F.4th 41" if short else bare
            spans.append({
                "start": start, "end": end, "kind": "source_claim", "shown": "sentence", "details": (),
                "citations": [{
                    "offset": end - 1, "passage": number, "before": " ", "text": f"{shown_bare} [{number}]",
                    "form": "short" if short else "full", "bare_text": shown_bare, "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": bare,
                }],
                "quotations": [], "reason": None,
            })
            sentences.append(text)
            start = end + 1

        text = " ".join(sentences)
        stored, = await self.invoke(
            *frames, events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="cards",
        )
        cards = "\n\n".join((
            f':::source{{subject="{name} [1]"}}\n{sentences[0]}[1] {sentences[1]}[2] {sentences[2]}[3]\n:::',
            f':::source{{subject="{name} {opinions[3][4]} [4]"}}\n{sentences[3]}[4]\n:::',
            f':::source{{subject="{name} {opinions[4][4]} [5]"}}\n{sentences[4]}[5]\n:::',
        ))
        self.assertEqual(self.drawings(), [cards])
        self.assertEqual(stored, "\n".join((
            cards, "", "| Source | Citation | Notes |", "| --- | --- | --- |",
            *(f"| [{number}] | {bare} | Published |" for number, (_, _, _, bare, _) in enumerate(opinions, 1)),
        )))
        sources = [item["data"]["metadata"][1] for item in self.emitted if item["type"] == "source"]
        self.assertEqual([(entry["case"], entry["writing"]) for entry in sources], [(case, row[2]) for row in opinions])

    async def test_one_authors_fallback_and_formed_passages_have_their_own_card_labels(self) -> None:
        name = "Fictitious Quay (2099)"
        author = "Quillwhistle"
        form = "concurring in the judgment"
        labels = (f"({author}, J., concurring)", f"({author}, J., {form})")
        base = replace(CITATION_HIT, section_type="concurrence", section_author=author, case_key="99001")
        hits = (base, replace(base, number=2, chunk_id="fixture-formed-chunk", section_form=form))
        sentences = ("The fictitious concurrence discusses the dock.", "The fictitious concurrence explains the rule.")
        frames = []
        parts = [build_citation_parts(hit) for hit in hits]
        for hit, sentence, citation_parts in zip(hits, sentences, parts, strict=True):
            frames.append(events.passage(
                hit.number, hit.chunk_id, hit.number, name=f"{name} [{hit.number}]", citation=citation_parts.whole,
                document=sentence, bare_citation=citation_parts.bare, writing_label=writing_label(hit),
                payload={"doc_id": hit.doc_id, "section_type": hit.section_type, "case": hit.case, "writing": chip._writing(hit)},
            ))
        for cited in ((2,), (1, 2)):
            with self.subTest(cited=cited):
                self.emitted.clear()
                spans: list[events.SentencePayload] = []
                start = 0
                cards = []
                for number in cited:
                    sentence, citation_parts = sentences[number - 1], parts[number - 1]
                    end = start + len(sentence)
                    spans.append({
                        "start": start, "end": end, "kind": "source_claim", "shown": "sentence", "details": (),
                        "citations": [{
                            "offset": end - 1, "passage": number, "before": " ", "text": citation_parts.whole,
                            "form": "full", "bare_text": citation_parts.bare, "unpinciteable_line": None,
                            "pages": None, "pincite": "none", "full_bare_text": citation_parts.bare,
                        }], "quotations": [], "reason": None,
                    })
                    start = end + 1
                    subject = f"{name} {labels[number - 1]}" + (f" [{number}]" if len(cited) > 1 else "")
                    cards.append(f':::source{{subject="{subject}"}}\n{sentence}[{number}]\n:::')
                text = " ".join(sentences[number - 1] for number in cited)
                stored, = await self.invoke(
                    *frames, events.phase("generate", 1, line="Writing a fictitious answer"),
                    events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="cards",
                )
                body = "\n\n".join(cards)
                self.assertEqual(self.drawings(), [body])
                self.assertEqual(stored, "\n".join((
                    body, "", "| Source | Citation | Notes |", "| --- | --- | --- |",
                    *(f"| [{number}] | {parts[number - 1].bare} | Published |" for number in cited),
                )))
                sources = [item["data"]["metadata"][1] for item in self.emitted if item["type"] == "source"]
                self.assertEqual([source["writing"] for source in sources], [
                    f"concurrence:author:{author}", f"concurrence:author:{author}:form:{form}",
                ])

    async def test_each_labelled_section_and_unlabelled_footnote_reaches_the_card_header(self) -> None:
        text = "The fictitious writing discusses the dock."
        name = "Fictitious Quay (2099)"
        cases = (
            *((section, author, None) for section, author in product(sorted(LABELLED_SECTIONS), ("Quillwhistle", None))),
            ("footnote", None, "majority"),
            ("footnote", None, None),
        )
        for section, author, parent in cases:
            with self.subTest(section=section, author=author, parent=parent):
                self.emitted.clear()
                hit = replace(
                    CITATION_HIT, number=1, section_type=section, section_author=author,
                    parent_section_type=parent, footnote_label="2" if section == "footnote" else None,
                )
                label = SECTION_LABELS[section]
                if author and section in NAMED_SECTIONS:
                    label = f"({author}, J., {NAMED_SECTIONS[section]})"
                parts = build_citation_parts(hit)
                metadata = CARDS_PASSAGE["payload"] | {"section_type": section, "writing": section}
                passage = events.passage(
                    1, hit.chunk_id, 1, name=f"{name} [1]", citation=parts.whole,
                    document=text, payload=metadata, bare_citation=parts.bare, writing_label=writing_label(hit),
                )
                span: events.SentencePayload = {
                    "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
                    "citations": [{"offset": len(text) - 1, "passage": 1, "before": " ", "text": parts.whole,
                                   "form": "full", "bare_text": parts.bare, "unpinciteable_line": None,
                                   "pages": None, "pincite": "none", "full_bare_text": parts.bare}],
                    "quotations": [], "reason": None,
                }
                stored, = await self.invoke(
                    passage, events.phase("generate", 1, line="Fictitious writing"),
                    events.text(text, [span]), events.answer(text, "complete", {}, sentences=[span]), look="cards",
                )
                subject = f"{name} {label}" if label else name
                card = f':::source{{subject="{subject}"}}\n{text}[1]\n:::'
                self.assertEqual(self.drawings(), [card])
                self.assertEqual(stored, "\n".join((
                    card, "", "| Source | Citation | Notes |", "| --- | --- | --- |",
                    f"| [1] | {parts.bare} | Published |",
                )))
                if section == "footnote":
                    self.assertEqual(parts.section, "[fn 2]")

    async def test_labelled_card_keeps_the_alert_table_fallback_and_source_names(self) -> None:
        label = "(dissenting opinion)"
        name = "Fictitious Quay"
        risk = "(overruled in part — see Fictitious Marsh)"
        text = "The fictitious dissent describes the dock."
        passage = CARDS_PASSAGE | {
            "name": f"{name} [1]", "citation": f"{name} {risk} {label} [1]", "writing_label": label,
            "risk_state": "negative", "risk_parenthetical": risk, "badges": [],
            "payload": CARDS_PASSAGE["payload"] | {"section_type": "dissent", "writing": "dissent:document:fictitious-document"},
        }
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{"offset": len(text) - 1, "passage": 1, "before": " ", "text": passage["citation"],
                           "form": "full", "bare_text": "", "unpinciteable_line": None,
                           "pages": None, "pincite": "none", "full_bare_text": ""}],
            "quotations": [], "reason": None,
        }
        frames = (
            events.encode("passage", passage), events.phase("generate", 1, line="Fictitious writing"),
            events.text(text, [span]), events.answer(text, "complete", {}, sentences=[span]),
        )
        await self.invoke(*frames, look="inline")
        inline_source, = (entry for entry in self.emitted if entry["type"] == "source")
        self.emitted.clear()
        stored, = await self.invoke(*frames, look="cards")
        self.assertEqual(stored, "\n".join((
            f':::source{{subject="{name} {label}"}}', f"{text}[1]", ":::", "",
            "> [!CAUTION]", f"> {name}: treatment signal {risk}.", "",
            "| Source | Citation | Notes |", "| --- | --- | --- |", f"| [1] | {name} | Published |",
        )))
        self.assertEqual([entry for entry in self.emitted if entry["type"] == "source"], [inline_source])
        self.assertEqual(inline_source["data"]["source"]["name"], passage["name"].replace(" ", "\u00a0"))

    async def test_only_cards_require_a_null_or_nonempty_string_writing_label(self) -> None:
        valid = CARDS_PASSAGE | {"writing_label": "(dissenting opinion)"}
        terminal = events.answer("Fictitious answer.", "complete", {})
        baseline = await self.invoke(events.encode("passage", valid), terminal, look="inline")
        inline_source, = self.emitted
        for reason, passage in malformed_fields(valid, {"writing_label": ("", 42, False, {}, [])}):
            with self.subTest(reason=reason):
                frame = events.encode("passage", passage)
                for look in LOOKS:
                    with self.subTest(look=look):
                        self.emitted.clear()
                        if look == "inline":
                            self.assertEqual(await self.invoke(frame, terminal, look=look), baseline)
                            self.assertEqual(self.emitted, [inline_source])
                            self.assertTrue(self.stream.closed)
                        else:
                            self.assertEqual(await self.invoke(frame, AssertionError("Bad label must stop the read."), look=look),
                                             [error(notice.FAILED_TURN)])
                            self.assertEqual(self.emitted, [])
                            self.assertTrue(self.stream.closed)

    async def test_malformed_cards_passage_fields_fail_closed(self) -> None:
        shared = malformed_fields(CARDS_PASSAGE, {
            "badges": (None, {}, "persuasive", [5]),
            "bare_citation": (None, False),
        })
        cards_only = malformed_fields(CARDS_PASSAGE, {
            "number": (None, True, 0, -1, 1.0, "1"),
            "risk_state": (), "risk_parenthetical": (),
        })
        bad_metadata = malformed_fields(CARDS_PASSAGE["payload"], {
            "case": (None, 42, ""), "writing": (None, 42, ""),
        })
        metadata = ((label, CARDS_PASSAGE | {"payload": value}) for label, value in bad_metadata)
        answer = "Fictitious answer."
        terminal = events.answer(answer, "complete", {})
        for cases, inline_fails in ((shared, True), (cards_only, False), (metadata, False)):
            for label, passage in cases:
                frame = events.encode("passage", passage)
                for look in LOOKS:
                    with self.subTest(case=label, look=look):
                        self.emitted.clear()
                        if look == "inline" and not inline_fails:
                            self.assertEqual(await self.invoke(frame, terminal, look=look), [answer])
                            self.assertEqual([item["type"] for item in self.emitted], ["source"])
                        else:
                            self.assertEqual(await self.invoke(
                                frame, AssertionError("Malformed passage must stop the read."), look=look,
                            ), [error(notice.FAILED_TURN)])
                            self.assertEqual(self.emitted, [])
                        self.assertTrue(self.stream.closed)

    async def test_malformed_cards_source_event_fields_fail_closed(self) -> None:
        fields = malformed_fields(CARDS_PASSAGE, {
            "name": (None, {}), "citation": (None, 42), "document": (False, []),
            "chunk_id": (None, 42), "payload": (None, []),
        })
        for label, passage in fields:
            with self.subTest(case=label):
                self.assertEqual(await self.invoke(
                    events.encode("passage", passage),
                    AssertionError("Malformed source fields must stop the read."), look="cards",
                ), [error(notice.FAILED_TURN)])
                self.assertEqual(self.emitted, [])
                self.assertTrue(self.stream.closed)

    async def test_malformed_cards_citation_fields_and_unseen_passage_fail_closed(self) -> None:
        passage = events.encode("passage", CARDS_PASSAGE)
        text = "Fictitious answer."
        citation = {
            "offset": len(text), "passage": CARDS_PASSAGE["number"], "before": " ", "text": CARDS_PASSAGE["citation"],
            "form": "full", "bare_text": "Fictitious Quay", "unpinciteable_line": None,
            "pages": None, "pincite": "none", "full_bare_text": "Fictitious Quay",
        }
        fields = malformed_fields(citation, {
            "form": (None, 42, "fictitious-form"), "bare_text": (None, []), "unpinciteable_line": (False, {}),
            "pages": ("49", 49, []), "pincite": (None, "fictitious-word", "found"), "full_bare_text": (None, []),
        })
        found = citation | {"pincite": "found", "pages": "49", "full_bare_text": "Fictitious Quay, page 49"}
        malformed_pages = malformed_fields(found, {"pages": (None, "", 49)})
        unavailable_with_page = ("unavailable with page", found | {"pincite": "unavailable"})
        unseen = ("unseen passage", citation | {"passage": CARDS_PASSAGE["number"] + 1})
        for label, entry in (*fields, *malformed_pages, unavailable_with_page, unseen):
            payload = {"text": text, "sentences": [{
                "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": [],
                "citations": [entry],
            }]}
            for kind, frame in (("text", events.encode("text", payload)), ("answer", events.encode("answer", payload))):
                with self.subTest(case=label, kind=kind):
                    self.emitted.clear()
                    self.assertEqual(await self.invoke(
                        passage, frame, AssertionError("Malformed citation must stop the read."), look="cards",
                    ), [error(notice.FAILED_TURN)])
                    self.assertEqual([item["type"] for item in self.emitted], ["source"])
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
                    "pages": None, "pincite": "none", "full_bare_text": "Fictitious Quay",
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
        self.assertEqual(self.emitted, [{"type": "replace", "data": {"content": expected}}])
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
                self.assertEqual(self.emitted, [{"type": "replace", "data": {"content": text}}])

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
                for look, streamed in product(LOOKS, (True, False)):
                    with self.subTest(case=case, kind=kind, streamed=streamed, look=look):
                        expected = error(notice.FAILED_TURN)
                        self.assertEqual(
                            await self.invoke(*frames, streamed=streamed, look=look), [expected] if streamed else expected,
                        )
                        self.assertEqual(self.emitted, [])
                        self.assertTrue(self.stream.closed)

    async def test_cards_reject_malformed_quotation_and_sentence_geometry(self) -> None:
        case = turn_fixture("answer-looks.json")["cited"]
        text = next(event for event in case["texts"] if any(len(span["quotations"]) == 2 for span in event["sentences"]))
        span = next(span for span in text["sentences"] if len(span["quotations"]) == 2)
        whole, short = span["quotations"]
        passages = [events.encode("passage", passage) for passage in case["passages"]]
        cases = {
            "inside the opening mark": [span | {"quotations": [whole | {"start": whole["start"] + 1}]}],
            "inside the closing mark": [span | {"quotations": [whole | {"end": whole["end"] - 1}]}],
            "overlapping quotes": [span | {"quotations": [whole, whole, short]}],
            "out of order quotes": [span | {"quotations": [short, whole]}],
            "overlapping sentences": [span, span],
        }
        for label, spans in cases.items():
            with self.subTest(case=label):
                self.emitted.clear()
                frame = events.encode("text", text | {"sentences": spans})
                self.assertEqual(await self.invoke(
                    *passages, frame, AssertionError("Malformed coordinates must stop the read."), look="cards",
                ), [error(notice.FAILED_TURN)])
                self.assertEqual([event["type"] for event in self.emitted], ["source"] * len(passages))
                self.assertTrue(self.stream.closed)

    async def test_cards_keep_every_word_of_the_producers_sentence_in_order(self) -> None:
        producer = test_turn_hold.QuotationHold()
        producer.setUp()
        first, second = producer.pier.removesuffix(".").split(". ")
        _, (release,) = producer.finish_draft(f"The keeper wrote “{first}.” and “{second}” [SRC:1].")
        span, = _sentence_payloads(release.sentences)
        self.assertEqual([quote["whole"] for quote in span["quotations"]], [True, False])
        stored, = await self.invoke(
            events.encode("passage", CARDS_PASSAGE),
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(release.text, [span]),
            events.answer(release.text, "complete", {}, sentences=[span]),
            look="cards",
        )
        streamed, = self.drawings()
        clean_words = re.findall(r"[^\W_]+", release.text[span["start"]:span["end"]])
        for rendered in (streamed, stored):
            lines = rendered.splitlines()
            self.assertTrue(lines[0].startswith(":::source{"))
            body = "\n".join(lines[1:lines.index(":::")])
            shown_words = re.findall(r"[^\W_]+", re.sub(r"\[\d+\]", "", body))
            self.assertEqual(shown_words, clean_words)
        history, = PIPE._history([{"role": "assistant", "content": stored}])
        history_body = history["text"].removeprefix(f"{CARDS_PASSAGE['name']}. ").rstrip("\r\n")
        self.assertEqual(re.sub(r"\[\d+\]", "", history_body), release.text[span["start"]:span["end"]])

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

    def assert_closed_cards(self, drawing: str) -> None:
        opened = False
        for line in drawing.splitlines():
            if line.startswith(":::source{"):
                self.assertFalse(opened, "A card opened before the previous card closed.")
                opened = True
            elif line == ":::":
                self.assertTrue(opened, "A closing fence had no opening fence.")
                opened = False
        self.assertFalse(opened, "A drawing left a card open.")

    async def test_answer_looks_match_the_fixture_through_the_stream(self) -> None:
        for fixture in ("answer-looks.json", "answer-drawings.json"):
            for name, case in turn_fixture(fixture).items():
                frames = answer_look_frames(case)
                for look in LOOKS:
                    with self.subTest(fixture=fixture, case=name, look=look):
                        self.emitted.clear()
                        expected = case[look]
                        stored, = await self.invoke(*frames, look=look)
                        drawings = self.drawings()
                        self.assertEqual(len(drawings), len(case["texts"]))
                        self.assertEqual(drawings, expected["streamed"])
                        self.assertEqual(stored, expected["stored"])
                        labels = [entry["data"]["source"]["name"] for entry in self.emitted if entry["type"] == "source"]
                        self.assertEqual(len(labels), len(case["passages"]))
                        for label, passage in zip(labels, case["passages"], strict=True):
                            self.assertNotIn(" ", label)
                            self.assertNotIn("-", label)
                            self.assertEqual(label.replace("\u00a0", " ").replace("\u2011", "-"), passage["name"])
                        wire = b"".join(frames).decode()
                        history_text = PIPE._strip_history(stored)
                        for character in ("\u00a0", "\u2011"):
                            self.assertLessEqual(stored.count(character), wire.count(character))
                            self.assertNotIn(character, history_text)
                        self.assertNotIn("message", [event["type"] for event in self.emitted])
                        statuses = [status(RETRIEVE_LINE)]
                        if case["generate"]:
                            statuses.append(status("Writing a fictitious answer"))
                        closing = RETRIEVE_LINE
                        removal = next((part for part in case["answer"]["parts"] if part["kind"] == "removals"), None)
                        if look == "lean" and removal is not None and case["answer"]["end"] != "unverified":
                            statuses.append(status(removal["text"], done=True))
                            count = sum(reason["count"] for reason in removal["reasons"])
                            piece = "1 sentence removed" if count == 1 else f"{count} sentences removed"
                            closing = statusline._PIECE_SEPARATOR.join((closing, piece))
                        statuses.append(status(closing, done=True))
                        self.assertEqual([event for event in self.emitted if event["type"] == "status"], statuses)
                        for drawing in drawings:
                            self.assert_closed_cards(drawing)
                            assert_no_green_state(self, drawing)

                        if drawings and not any(
                            span["shown"] == "placeholder"
                            for event in case["texts"] for span in event.get("sentences", [])
                        ):
                            answer = case["answer"]
                            if look != "inline":
                                passages = {
                                    entry["number"]: PIPE._read_passage(entry, keep=True)[1]
                                    for entry in case["passages"]
                                }
                                text, spans = PIPE._read_spans(answer, passages=passages)
                                names = PIPE._shown_names(spans, passages, PIPE._card_names(passages))
                                body = PIPE._draw_cards_body(text, spans, passages, names, lean=look == "lean")
                            else:
                                body = PIPE._insert_marks(*PIPE._read_spans(answer))
                            if answer["end"] == "tripped":
                                refusal, = (part["text"] for part in answer["parts"] if part["kind"] == "refusal")
                                self.assertEqual(drawings[-1], body + "\n\n" + refusal)
                                self.assertTrue(stored.startswith(body + "\n\n"))
                            else:
                                self.assertEqual(drawings[-1], body)

                        if "history" in expected:
                            followup_body = {"messages": [
                                *BODY["messages"],
                                {"role": "assistant", "content": stored},
                                {"role": "user", "content": "Fictitious follow-up question."},
                            ]}
                            await self.invoke(
                                events.answer("Fictitious follow-up answer.", "complete", {}),
                                body=followup_body, look="cards" if look == "inline" else "inline",
                            )
                            history = json.loads(self.requests[-1].content)["history"]
                            expected_history = [{"role": "user", "text": QUESTION}]
                            if expected["history"]:
                                expected_history.append({"role": "assistant", "text": expected["history"]})
                            self.assertEqual(history, expected_history)
                            if look != "inline":
                                for entry in history[1:]:
                                    self.assertNotRegex(
                                        entry["text"], r"(?m)^:::|^> \[!(?:CAUTION|WARNING|NOTE|IMPORTANT)\]|^\| ",
                                    )
                                    self.assertNotRegex(entry["text"], r"\[\d+ sentences? removed\]|</?u>")
                        if look != "inline":
                            assert_no_green_state(self, stored)

    async def test_lean_groups_interleaved_citations_and_ends_runs_at_prose(self) -> None:
        case = turn_fixture("answer-looks.json")["cited"]
        passages = case["passages"][:3]
        first = "The fictitious lantern is lit."
        second = "The fictitious dock is open."
        analysis = "Fictitious timing may matter."
        detail = "a fictitious blue hat"
        fact = f"You described {detail}."
        placeholder = "[Fictitious placeholder.]"
        text = f"{first} {second} {analysis} {first} {fact} {second} {placeholder} {first}\nFictitious heading\n{second}"
        spans: list[events.SentencePayload] = []
        cursor = 0
        for sentence, numbers in (
            (first, (2, 3, 1, 2)), (second, (3,)), (analysis, ()), (first, (1,)),
            (fact, ()), (second, (3,)), (placeholder, ()), (first, (1,)), (second, (3,)),
        ):
            start = text.index(sentence, cursor)
            cursor = start + len(sentence)
            span = fictitious_span(
                start, sentence, *(passages[number - 1] for number in numbers),
                shown="placeholder" if sentence == placeholder else "sentence",
            )
            if sentence == analysis:
                span["kind"] = "analysis"
            elif sentence == fact:
                span["kind"] = "user_fact"
                first_detail = start + fact.index(detail)
                span["details"] = ((first_detail, first_detail + len(detail)),)
            spans.append(span)
        stored, = await self.invoke(
            *(events.encode("passage", passage) for passage in passages),
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="lean",
        )
        expected = "\n\n".join((
            f':::source{{subject=" "}}\n{first}[2][1] [3] {second}[3]\n:::',
            analysis,
            f':::source{{subject=" "}}\n{first}[1]\n:::',
            f"You described <u>{detail}</u>.",
            f':::source{{subject=" "}}\n{second}[3]\n:::',
            placeholder,
            f':::source{{subject=" "}}\n{first}[1]\n:::',
            "Fictitious heading",
            f':::source{{subject=" "}}\n{second}[3]\n:::',
        ))
        self.assertEqual(self.drawings(), [expected])
        self.assertTrue(stored.startswith(expected + "\n\n| Source | Citation | Notes |"))

    async def test_lean_removed_runs_collapse_only_their_gaps(self) -> None:
        passages = turn_fixture("answer-looks.json")["cited"]["passages"]
        first_passage, second_passage = passages[0], passages[2]
        first = "The fictitious lantern is lit."
        second = "The fictitious dock is open."
        removed = notice.REMOVAL_NOTICE
        first_box = f':::source{{subject=" "}}\n{first}[1]\n:::'
        second_box = f':::source{{subject=" "}}\n{second}[3]\n:::'
        joined = f':::source{{subject=" "}}\n{first}[1] {second}[3]\n:::'
        separated = first_box + "\n\n" + second_box
        for count in (1, 3):
            run = " \t ".join([removed] * count)
            for position, text, expected in (
                ("inside", f"{first}  {run} \t {second}", joined),
                ("start of answer", f"{run} {first}", first_box),
                ("paragraph start", f"{first}\n\n{run} {second}", separated),
                ("paragraph end", f"{first} {run}\n\n{second}", separated),
                ("whole paragraph", f"{first}\n\n{run}\n\n{second}", separated),
                ("end of answer", f"{first} {run}\n\n", first_box),
                ("whole answer", f"{run}\n\n", ""),
                ("single line breaks", f"{first}\n{run}\n{second}",
                 f':::source{{subject=" "}}\n{first}[1]\n{second}[3]\n:::'),
            ):
                with self.subTest(count=count, position=position):
                    spans = [fictitious_span(match.start(), removed, shown="removed")
                             for match in re.finditer(re.escape(removed), text)]
                    for sentence, passage in ((first, first_passage), (second, second_passage)):
                        if sentence in text:
                            spans.append(fictitious_span(text.index(sentence), sentence, passage))
                    spans.sort(key=lambda span: span["start"])
                    self.emitted.clear()
                    stored, = await self.invoke(
                        events.encode("passage", first_passage), events.encode("passage", second_passage),
                        events.phase("generate", 1, line="Writing a fictitious answer"),
                        events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="lean",
                    )
                    self.assertEqual(self.drawings(), [expected])
                    if expected:
                        self.assertTrue(stored.startswith(expected + "\n\n| Source | Citation | Notes |"))
                    else:
                        self.assertEqual(stored, "")

    async def test_lean_removal_between_analysis_and_user_fact_preserves_the_detail(self) -> None:
        first = "Fictitious timing may matter."
        detail = "a fictitious blue hat"
        fact = f"You described {detail}."
        removed = notice.REMOVAL_NOTICE
        text = f"{first} {removed} {fact}"
        fact_span = fictitious_span(text.index(fact), fact, kind="user_fact")
        detail_start = text.index(detail)
        fact_span["details"] = ((detail_start, detail_start + len(detail)),)
        spans = [
            fictitious_span(0, first, kind="analysis"), fictitious_span(text.index(removed), removed, shown="removed"),
            fact_span,
        ]
        stored, = await self.invoke(
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="lean",
        )
        expected = f"{first} You described <u>{detail}</u>."
        self.assertEqual(self.drawings(), [expected])
        self.assertEqual(stored, expected)

    async def test_lean_labels_and_pill_groups_follow_the_claim_or_whole_quote(self) -> None:
        case = turn_fixture("answer-looks.json")["labelled-writings"]
        majority, writing, footnote = case["passages"][:3]
        label = "(Fictitious *Reed*\r\nJ., concurring)"
        writing = writing | {"writing_label": label}
        footnote = footnote | {"writing_label": label}
        lead = "The fictitious writing stated:"
        quote = "“The pier opened.”"
        first = f"{lead} {quote}"
        second = "“The dock stayed shut.”"
        third = "The fictitious keeper agreed."
        removed = notice.REMOVAL_NOTICE
        text = f"{first} {removed} {second} {third}"
        first_span = fictitious_span(0, first, writing, majority, footnote, writing)
        first_span["quotations"] = [{"start": first.index(quote), "end": len(first), "whole": True}]
        second_span = fictitious_span(text.index(second), second, majority, writing, footnote)
        second_span["quotations"] = [{"start": second_span["start"], "end": second_span["end"], "whole": True}]
        spans = [
            first_span, fictitious_span(text.index(removed), removed, shown="removed"), second_span,
            fictitious_span(text.index(third), third, majority, writing, footnote),
        ]
        stored, = await self.invoke(
            *(events.encode("passage", passage) for passage in (majority, writing, footnote)),
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="lean",
        )
        escaped = r"*(Fictitious \*Reed\* J., concurring)*"
        expected = (
            f':::source{{subject=" "}}\n{lead} {escaped} [2][3] [1]\n\n'
            f"> The pier opened.\n\n> The dock stayed shut.\n\n[1] {escaped} [2][3]\n\n"
            f"{third}[1] {escaped} [2][3]\n:::"
            f"\n\n> [!CAUTION]\n> {writing['name']}: treatment signal {writing['risk_parenthetical']}."
        )
        self.assertEqual(self.drawings(), [expected])
        self.assertTrue(stored.startswith(expected + "\n\n| Source | Citation | Notes |"))
        for passage in (majority, writing, footnote):
            self.assertIn(f"| [{passage['number']}] | {passage['bare_citation']} |", stored)

    async def test_lean_treatment_alerts_follow_the_first_box_in_signal_order(self) -> None:
        case = turn_fixture("answer-looks.json")["cited"]
        caution, negative_a, negative_b = case["passages"][-3:]
        first = "The fictitious ledger describes the dock."
        second = "The fictitious bell and ferry agree."
        third = "The fictitious bell is mentioned again."
        text = f"{first} {second}\n\n{third}"
        spans = [
            fictitious_span(0, first, caution), fictitious_span(text.index(second), second, negative_b, negative_a),
            fictitious_span(text.index(third), third, negative_a),
        ]
        stored, = await self.invoke(
            *(events.encode("passage", passage) for passage in (caution, negative_a, negative_b)),
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="lean",
        )
        def signal(passage: dict[str, Any]) -> str:
            name = passage["name"].removesuffix(f" [{passage['number']}]")
            return f"> {name}: treatment signal {passage['risk_parenthetical']}."

        expected = "\n\n".join((
            f':::source{{subject=" "}}\n{first}[5] {second}[7] [6]\n:::',
            f"> [!CAUTION]\n{signal(negative_b)}\n>\n{signal(negative_a)}",
            f"> [!WARNING]\n{signal(caution)}",
            f':::source{{subject=" "}}\n{third}[6]\n:::',
        ))
        self.assertEqual(self.drawings(), [expected])
        self.assertTrue(stored.startswith(expected + "\n\n| Source | Citation | Notes |"))

    async def test_lean_blockquote_claims_keep_one_quote_and_their_attribution_in_the_readers(self) -> None:
        label = "(dissenting opinion)"
        dissent = CARDS_PASSAGE | {"writing_label": label, "bare_citation": "Fictitious Quay, fictitious folio 9"}
        first = "> The fictitious ledger records the vote."
        second = "The fictitious clerk recorded a dissent."
        text = f"{first} {second}"
        spans = [fictitious_span(0, first, dissent), fictitious_span(text.index(second), second, dissent)]
        frames = (
            events.encode("passage", dissent), events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans),
        )
        stored, = await self.invoke(*frames, look="lean")
        # Both sentences stay on the one quoted line, so the page keeps them in one quotation.
        self.assertTrue(stored.startswith(
            f':::source{{subject=" "}}\n{first} *{label}* [1] {second} *{label}* [1]\n:::'
        ))
        history = PIPE._strip_history(stored)
        self.assertEqual(history.count(dissent["bare_citation"]), 2)
        self.assertNotIn(label, history)
        cards, = await self.invoke(*frames, look="cards")
        self.assertIn(f"{first}[1] {second}[1]", cards)
        # The label is product text, so the quoted claim reads as it does in a card.
        shape = legal.stored_shape(guardrail, stored)
        self.assertNotIn(label, shape)
        self.assertEqual(shape, legal.stored_shape(guardrail, cards))

    async def test_existing_answer_fixtures_hold_no_site_in_the_text_the_pipe_escapes(self) -> None:
        for fixture in ("answer-looks.json", "answer-drawings.json"):
            for name, case in turn_fixture(fixture).items():
                if name in ("addresses", "address-split", "matter-address"):
                    continue
                for look in LOOKS:
                    with self.subTest(fixture=fixture, case=name, look=look):
                        self.emitted.clear()
                        with patch.object(PIPE, "_escape_links", wraps=PIPE._escape_links) as escape:
                            await self.invoke(*answer_look_frames(case), look=look)
                        for call in escape.call_args_list:
                            self.assertIsNone(PIPE._LINK_SITE.search(call.args[0]))

    async def test_labelled_writings_keep_their_source_names_and_share_the_parent_card(self) -> None:
        case = turn_fixture("answer-looks.json")["labelled-writings"]
        passages = case["passages"]
        stored, = await self.invoke(*answer_look_frames(case), look="cards")
        self.assertEqual(stored, case["cards"]["stored"])
        self.assertEqual(
            [entry["data"]["source"]["name"] for entry in self.emitted if entry["type"] == "source"],
            [passage["name"].replace(" ", "\u00a0").replace("-", "\u2011") for passage in passages],
        )
        subjects = [
            match[1] for line in stored.splitlines() if (match := PIPE._CARD_SUBJECT.fullmatch(line)) is not None
        ]
        majority, parent, footnote, dissent, nameless = passages
        self.assertEqual(subjects, [
            majority["name"],
            f'{parent["name"].removesuffix(" [2]")} {parent["writing_label"]} [2]',
            f'{dissent["name"].removesuffix(" [4]")} {dissent["writing_label"]}',
            nameless["bare_citation"],
        ])
        self.assertIn(f'{parent["document"]}[2] {footnote["document"]}[3]', stored)
        self.assertIn(f'| [3] | {footnote["bare_citation"]} | Published |', stored)
        self.assertEqual(subjects[-1].count(nameless["writing_label"]), 1)

    def test_joined_quotation_fixtures_match_the_real_hold(self) -> None:
        for fixture in ("answer-looks.json", "answer-drawings.json"):
            with self.subTest(fixture=fixture):
                case = turn_fixture(fixture)["joined-quotation"]
                texts, answer = joined_quotation_payloads(case)
                self.assertEqual((texts, answer), (case["texts"], case["answer"]))
                sentence, = answer["sentences"]
                quotation, = sentence["quotations"]
                citation, = sentence["citations"]
                self.assertTrue(quotation["whole"])
                self.assertEqual(citation["offset"], quotation["end"])
                words = answer["text"][quotation["start"] + 1:quotation["end"] - 1]
                paragraphs = words.split("\n\n")
                self.assertEqual(len(paragraphs), 3)
                cards, = case["cards"]["streamed"]
                self.assertEqual(cards.count(":::source{"), 1)
                self.assertEqual(cards.count(f"[{citation['passage']}]"), 1)
                self.assertEqual(
                    [line for line in cards.splitlines() if line.startswith(">")],
                    ["> " + paragraphs[0], ">", "> " + paragraphs[1], ">", "> " + paragraphs[2]],
                )
                inline, = case["inline"]["streamed"]
                self.assertEqual(inline, answer["text"] + citation["before"] + citation["text"])

    async def test_sentence_and_paragraph_splits_finish_with_the_same_drawing(self) -> None:
        cases = turn_fixture("answer-drawings.json")
        by_paragraph, by_sentence = cases["paragraph-split"], cases["sentence-split"]
        self.assertEqual(by_paragraph["answer"], by_sentence["answer"])
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                paragraph, = await self.invoke(*answer_look_frames(by_paragraph), look=look)
                paragraph_drawing = self.drawings()[-1]
                self.emitted.clear()
                sentence, = await self.invoke(*answer_look_frames(by_sentence), look=look)
                self.assertEqual(self.drawings()[-1], paragraph_drawing)
                self.assertEqual(sentence, paragraph)
                if look != "inline":
                    for drawing in self.drawings():
                        self.assertEqual(drawing.count(":::source{"), 1)

    async def test_new_cases_finish_identically_under_sentence_and_paragraph_drawings(self) -> None:
        looks = turn_fixture("answer-looks.json")
        drawings = turn_fixture("answer-drawings.json")
        for name in ("three-sources", "grouped-writings", "removed-single", "removed-runs"):
            self.assertEqual(looks[name]["answer"], drawings[name]["answer"])
            for look in LOOKS:
                with self.subTest(case=name, look=look):
                    self.assertEqual(looks[name][look]["stored"], drawings[name][look]["stored"])
                    self.assertEqual(looks[name][look]["streamed"][-1], drawings[name][look]["streamed"][-1])

    async def test_real_hold_draws_the_same_finished_answer_under_both_units(self) -> None:
        hit = replace(CITATION_HIT, reporter_cites=("999 F.3d 42",))
        second = replace(hit, number=2, chunk_id="fictitious-second-chunk")
        first_text, second_text = "The fictitious compass points west.", "The fictitious ledger describes the compass."
        first_page, second_page = "49", "53"
        boundary, end = len(first_text), len(first_text + second_text)
        hits = (
            replace(
                hit, span=CanonicalSpan(hit.chunk_id, hit.doc_id, 0, boundary, first_text),
                page_facts=PageFacts((PageRow(first_page, 0, boundary),), 1, int(first_page)),
            ),
            replace(
                second, span=CanonicalSpan(second.chunk_id, second.doc_id, boundary, end, second_text),
                page_facts=PageFacts((PageRow(second_page, boundary, end),), 1, int(first_page)),
            ),
        )
        tag = f"[SRC:{hit.number}]"
        second_tag = f"[SRC:{second.number}]"
        phrase = " the fictitious record describes the compass"
        context = phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        chunks = (
            f"The fictitious compass points west {tag}. The ledger states" + context,
            f" {second_tag}.\n\nThe fictitious keeper writes" + context,
            f" {tag}.",
        )
        passage_payloads = []
        for cited_hit in hits:
            parts = build_citation_parts(cited_hit)
            assert cited_hit.span is not None
            passage_payloads.append(CARDS_PASSAGE | {
                "number": cited_hit.number, "chunk_id": cited_hit.chunk_id,
                "name": f"{cited_hit.case_name} [{cited_hit.number}]", "document": cited_hit.span.text,
                "citation": parts.whole, "bare_citation": parts.bare, "badges": list(parts.badges),
                "payload": {
                    "doc_id": cited_hit.doc_id, "case": cited_hit.case, "section_type": "majority", "writing": "majority",
                },
            })
        counts = {}
        answers = {}
        for config in (
            test_turn_hold.PARAGRAPH_CONFIG, {**research.RESEARCH_CONFIG, research.RELEASE_UNIT: "sentence"},
        ):
            unit = config[research.RELEASE_UNIT]
            with self.subTest(unit=unit):
                mechanics = AnswerMechanics(
                    stream_state(QUESTION, guardrail.EVAL_SOURCE), hits, config,
                    **test_turn_hold.citation_inputs(),
                )
                with patch.object(guardrail.writer, "dispatch_trip_row") as trip:
                    steps = [
                        mechanics.process(payload({"content": chunk}, finish_reason="stop" if index == len(chunks) - 1 else None))
                        for index, chunk in enumerate(chunks)
                    ]
                    trip.assert_not_called()
                terminal = steps[-1]
                self.assertIsNone(mechanics.failure)
                self.assertEqual((terminal.outcome, terminal.end), ("finished", "complete"))
                released = [event.event for step in steps for event in step.events]
                counts[unit] = len(released)
                final = terminal.answer_event({})
                assert final is not None
                answer = event_data(final, "answer")
                self.assertEqual(len(answer["sentences"]), 3)
                self.assertEqual([span["shown"] for span in answer["sentences"]], ["sentence"] * 3)
                mentions = [c for span in answer["sentences"] if span["shown"] == "sentence" for c in span["citations"]]
                self.assertEqual([c["passage"] for c in mentions], [hit.number, second.number, hit.number])
                self.assertEqual([c["form"] for c in mentions], ["full", "short", "short"])
                self.assertEqual([c["pages"] for c in mentions], [first_page, second_page, first_page])
                by_passage: dict[int, list[dict[str, Any]]] = {}
                for mention in mentions:
                    by_passage.setdefault(mention["passage"], []).append(mention)
                expected_table = ["| Source | Citation | Notes |", "| --- | --- | --- |"]
                for number, cited in by_passage.items():
                    found = [mention for mention in cited if mention["pincite"] == "found"]
                    chosen = (found or cited)[0]
                    notes = "Published"
                    if not found and any(mention["pincite"] == "unavailable" for mention in cited):
                        notes += ", no pincite"
                    expected_table.append(f"| [{number}] | {chosen['full_bare_text']} | {notes} |")
                self.assertEqual(answer["text"].count("\n\n"), 1)
                stored_answers = {}
                for look in LOOKS:
                    with self.subTest(look=look):
                        self.emitted.clear()
                        stored, = await self.invoke(
                            *(events.encode("passage", passage) for passage in passage_payloads),
                            events.phase("generate", 1, line="Writing a fictitious answer"),
                            *released, final, look=look,
                        )
                        self.assertEqual(len(self.drawings()), len(released))
                        if look != "inline":
                            passages = {
                                passage["number"]: PIPE._read_passage(passage, keep=True)[1]
                                for passage in passage_payloads
                            }
                            text, spans = PIPE._read_spans(answer, passages=passages)
                            names = PIPE._shown_names(spans, passages, PIPE._card_names(passages))
                            body = PIPE._draw_cards_body(text, spans, passages, names, lean=look == "lean")
                            self.assertEqual(stored.rsplit("\n\n", 1)[-1].splitlines(), expected_table)
                        else:
                            body = PIPE._insert_marks(*PIPE._read_spans(answer))
                        self.assertEqual(self.drawings()[-1], body)
                        stored_answers[look] = stored
                answers[unit] = stored_answers
        self.assertGreater(counts["sentence"], counts["paragraph"])
        self.assertEqual(answers["sentence"], answers["paragraph"])

    def mechanics_frames(self, payloads: Iterable[str], unit: str) -> tuple[tuple[bytes, ...], bytes]:
        mechanics = mechanics_for(
            stream_state(QUESTION, guardrail.EVAL_SOURCE),
            {**research.RESEARCH_CONFIG, research.RELEASE_UNIT: unit},
        )
        with patch.object(guardrail.writer, "dispatch_trip_row") as trip:
            steps = [mechanics.process(item) for item in payloads]
            trip.assert_not_called()
        terminal = steps[-1]
        self.assertEqual((terminal.outcome, terminal.end), ("finished", "complete"))
        self.assertIsNone(mechanics.failure)
        final = terminal.answer_event({})
        assert final is not None
        return tuple(event.event for step in steps for event in step.events), final

    def cited_answer_header(self) -> tuple[bytes, ...]:
        hit = CITATION_HIT
        parts = build_citation_parts(hit)
        passage = CARDS_PASSAGE | {
            "number": hit.number, "chunk_id": hit.chunk_id, "name": f"{hit.case_name} [{hit.number}]",
            "citation": parts.whole, "bare_citation": parts.bare, "badges": list(parts.badges),
        }
        return (
            events.encode("passage", passage),
            events.phase("generate", 1, line="Writing a fictitious answer"),
        )

    async def whole_answer_reference(
        self, header: tuple[bytes, ...], released: tuple[bytes, ...], final: bytes,
        expected_text: str, first_sentence: str,
    ) -> dict[str, tuple[list[str], str, str, int]]:
        answer = event_data(final, "answer")
        self.assertEqual(answer["text"], expected_text)
        first_span = answer["sentences"][0]
        self.assertEqual(expected_text[first_span["start"]:first_span["end"]], first_sentence)
        references: dict[str, tuple[list[str], str, str, int]] = {}
        for look in LOOKS:
            rendered_first = first_sentence
            if look == "inline":
                rendered_first = events.compose_inline(expected_text[:first_span["end"]], [first_span]).lstrip()
            offset = 0
            drawings = []
            stored = None
            for event in released:
                offset += len(event_data(event, "text")["text"])
                # Send each cumulative prefix as a single event with whole-answer offsets.
                prefix = {
                    "text": expected_text[:offset],
                    "sentences": [span for span in answer["sentences"] if span["end"] <= offset],
                }
                self.emitted.clear()
                stored, = await self.invoke(*header, events.encode("text", prefix), final, look=look)
                drawing, = self.drawings()
                if offset >= first_span["end"]:
                    self.assertIn(rendered_first, drawing)
                drawings.append(drawing)
            self.assertEqual(offset, len(expected_text))
            assert isinstance(stored, str)
            self.assertIn(rendered_first, stored)
            references[look] = (drawings, stored, rendered_first, stored.index(rendered_first))
        return references

    async def assert_drawn_answer(
        self, frames: tuple[bytes, ...], references: dict[str, tuple[list[str], str, str, int]],
    ) -> None:
        for look, streamed in product(LOOKS, (True, False)):
            with self.subTest(look=look, streamed=streamed):
                drawings, expected, first, opening = references[look]
                self.emitted.clear()
                result = await self.invoke(*frames, look=look, streamed=streamed)
                if streamed:
                    self.assertEqual(result, [expected])
                    stored, = result
                    self.assertEqual(self.drawings(), drawings)
                else:
                    self.assertEqual(result, expected)
                    stored = result
                    self.assertEqual(self.drawings(), [])
                self.assertEqual(stored[opening:opening + len(first)], first)
                self.assertNotIn("message", [event["type"] for event in self.emitted])

    @pytest.mark.slow
    async def test_forced_reasoning_end_preserves_whole_drawings_in_both_looks(self) -> None:
        first = "Fictitious quay opened."
        second = "Fictitious pier closed."
        tag = f"[SRC:{CITATION_HIT.number}]"
        text = f"{first[:-1]} {tag}.\n\n{second[:-1]} {tag}."
        header = self.cited_answer_header()
        whole = {}
        for shape, key, split, content, payloads in forced_end_streams(text, "ζψω"):
            for unit in research.RELEASE_UNITS:
                with self.subTest(shape=shape, key=key, split=split, unit=unit):
                    if (content, unit) not in whole:
                        released, final = self.mechanics_frames((payload({"content": content}, finish_reason="stop"),), unit)
                        references = await self.whole_answer_reference(
                            header, released, final, content.replace(f" {tag}", ""), first,
                        )
                        whole[content, unit] = released, final, references
                    expected_released, expected_final, references = whole[content, unit]
                    released, final = self.mechanics_frames(payloads, unit)
                    self.assertEqual(released, expected_released)
                    self.assertEqual(final, expected_final)
                    await self.assert_drawn_answer((*header, *released, final), references)

    async def test_one_paragraph_of_four_claims_keeps_the_first_sentence(self) -> None:
        """The interim path changed from an appended message event to replace while the final yield did not."""
        sentences = (
            "Fictitious quay opened.", "Fictitious ferry departed.",
            "Fictitious pier closed.", "Fictitious watch ended.",
        )
        tag = f"[SRC:{CITATION_HIT.number}]"
        text = " ".join(f"{sentence[:-1]} {tag}." for sentence in sentences)
        released, final = self.mechanics_frames((payload({"content": text}, finish_reason="stop"),), "paragraph")
        self.assertEqual(len(released), 1)
        answer = event_data(final, "answer")
        self.assertEqual([span["kind"] for span in answer["sentences"]], ["source_claim"] * len(sentences))
        self.assertEqual(event_data(released[0], "text")["text"], " ".join(sentences))
        header = self.cited_answer_header()
        references = await self.whole_answer_reference(header, released, final, " ".join(sentences), sentences[0])
        await self.assert_drawn_answer((*header, *released, final), references)

    async def test_statutes_are_composed_inline_and_shown_in_their_own_warning_box(self) -> None:
        case = turn_fixture("answer-looks.json")["statutes"]
        answer = case["answer"]
        parts = {part["kind"]: part["text"] for part in answer["parts"]}
        paragraph = parts["statutes"]
        self.assertEqual(paragraph, notice.statutes_notice(notice.StatuteFacts(
            (notice.StatuteSection("18", "9901A"),), year=2099,
        )))
        self.assertIsNotNone(re.fullmatch(notice.STATUTES_PATTERN, paragraph))
        inline, = await self.invoke(*answer_look_frames(case), look="inline")
        self.assertEqual(inline, events.compose_reply(answer["text"], answer["sentences"], answer["parts"]))
        self.assertEqual(inline.split("\n\n")[-3:], [parts["reach"], paragraph, parts["footer"]])

        refusal = "The fictitious turn could not continue."
        tripped = case | {
            "answer": answer | {
                "end": "tripped",
                "parts": [{"kind": "refusal", "text": refusal}, *answer["parts"][1:]],
            },
            "texts": [*case["texts"], {"text": refusal, "sentences": []}],
        }
        for reply, alert in (
            (case, f"> [!WARNING]\n> {parts['cut_short']}"),
            (tripped, f"> [!CAUTION]\n> {refusal}"),
        ):
            with self.subTest(end=reply["answer"]["end"]):
                stored, = await self.invoke(*answer_look_frames(reply), look="cards")
                blocks = stored.split("\n\n")
                self.assertEqual(blocks[1:3], [alert, f"> [!WARNING]\n> {paragraph}"])
                self.assertTrue(blocks[3].startswith(PIPE._table_row(*PIPE._TABLE_HEADER)))
                self.assertEqual(stored.count(paragraph), 1)
                history, = PIPE._history([{"role": "assistant", "content": stored}])
                self.assertEqual(history["text"], case["cards"]["history"])
                self.assertNotIn(paragraph, history["text"])

    async def test_attachments_warn_in_service_order_inline_and_before_the_cards_body(self) -> None:
        case = turn_fixture("answer-looks.json")["attachments"]
        thin, files, reach, footer = case["answer"]["parts"]
        part = notice.attachment_part(attachments.Counts(named=1, preparing=1))
        assert part is not None
        self.assertEqual(files, {"kind": part.kind, "text": part.text})
        warning = f"> [!WARNING]\n> {part.text}"
        for support in ([thin], []):
            with self.subTest(thin=bool(support)):
                parts = [*support, files, reach, footer]
                frames = answer_look_frames(case | {"answer": case["answer"] | {"parts": parts}})
                cards, = await self.invoke(*frames, look="cards")
                inline, = await self.invoke(*frames, look="inline")
                before = [f"> [!WARNING]\n> {item['text']}" for item in support]
                opening = "\n\n".join([*before, warning, *case["cards"]["streamed"]])
                self.assertTrue(cards.startswith(opening + "\n\n"))
                self.assertEqual(inline.split("\n\n"), [
                    *case["inline"]["streamed"], *(item["text"] for item in support), warning,
                    reach["text"], footer["text"],
                ])
                for stored in (cards, inline):
                    self.assertEqual(stored.count(part.text), 1)
                    self.assertNotIn(part.text, PIPE._strip_history(stored))

    async def test_replaced_answer_keeps_attachments_inside_one_note_before_reach(self) -> None:
        case = turn_fixture("answer-looks.json")["attachments-replaced"]
        answer = case["answer"]
        files, = answer["parts"]
        paragraph = files["text"]
        reach = turn_fixture("answer-looks.json")["attachments"]["answer"]["parts"][2]
        frames = answer_look_frames(case | {"answer": answer | {"parts": [files, reach]}})
        cards, = await self.invoke(*frames, look="cards")
        inline, = await self.invoke(*frames, look="inline")
        self.assertEqual(cards, case["cards"]["stored"] + "\n>\n> " + reach["text"])
        self.assertEqual(cards.count("> [!NOTE]"), 1)
        self.assertEqual(inline, f"{answer['text']}\n\n> [!WARNING]\n> {paragraph}\n\n{reach['text']}")
        for stored in (cards, inline):
            self.assertNotIn(paragraph, PIPE._strip_history(stored))

    async def test_cards_draw_a_box_on_its_own_lines_after_any_gap(self) -> None:
        case = turn_fixture("answer-looks.json")["thin"]
        card, = case["cards"]["streamed"]
        intro = "Fictitious opening text."
        next_paragraph = "Fictitious next paragraph."
        for ending, between in (
            ("", ()), ("\n", ()), ("\n\n", ()), ("\n", ("", "\n")), ("\n\n ", ()), ("\r", ()),
        ):
            with self.subTest(ending=ending, between=between):
                self.emitted.clear()
                texts = [
                    {"text": intro + ending}, *({"text": gap} for gap in between),
                    *case["texts"], {"text": next_paragraph},
                ]
                stored, = await self.invoke(*answer_look_frames(case | {"texts": texts}), look="cards")
                drawings = self.drawings()
                body = intro + "\n\n" + card
                self.assertEqual(len(drawings), len(texts))
                self.assertEqual(drawings[-2:], [body, body + "\n\n" + next_paragraph])
                for drawing in drawings:
                    self.assert_closed_cards(drawing)
                self.assertEqual(stored, case["cards"]["stored"])

    def assert_treatment_alerts(self, drawing: str, spans: list[Any], passages: dict[int, Any]) -> None:
        names = PIPE._shown_names(spans, passages, PIPE._card_names(passages))
        cited = {key for span in spans for key in PIPE._card_sources(span, passages)}
        signals = {
            PIPE._labelled_name(names[key], passage.writing_label): f"> {names[key]}: treatment signal {passage.risk_parenthetical}."
            for key, passage in PIPE._first_passages(passages).items()
            if key in cited and passage.risk_parenthetical is not None
        }
        self.assertEqual(drawing.count(": treatment signal "), len(signals))
        for name, signal in signals.items():
            self.assertEqual(drawing.splitlines().count(signal), 1)
            first_card = next(
                card for card in re.finditer(r'^:::source\{subject="([^"]+)"\}\n.*?^:::$', drawing, re.M | re.S)
                if name in card[1].split("; ")
            )
            following = drawing[first_card.end():].split("\n\n")[1:]
            alerts = []
            for block in following:
                if not block.startswith(("> [!CAUTION]\n", "> [!WARNING]\n")):
                    break
                alerts.append(block)
            self.assertIn(signal, "\n".join(alerts).splitlines())

    async def test_risk_alerts_stand_once_under_their_first_card_in_every_drawing(self) -> None:
        for fixture in ("answer-looks.json", "answer-drawings.json"):
            for name, case in turn_fixture(fixture).items():
                with self.subTest(fixture=fixture, case=name):
                    self.emitted.clear()
                    passages = {
                        entry["number"]: PIPE._read_passage(entry, keep=True)[1]
                        for entry in case["passages"]
                    }
                    stored, = await self.invoke(*answer_look_frames(case), look="cards")
                    spans: list[Any] = []
                    for event, drawing in zip(case["texts"], self.drawings(), strict=True):
                        _, checked = PIPE._read_spans(event, passages=passages)
                        spans.extend(checked)
                        self.assert_treatment_alerts(drawing, spans, passages)
                    _, finished = PIPE._read_spans(case["answer"], passages=passages)
                    self.assert_treatment_alerts(stored, finished, passages)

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
        malformed_statutes: tuple[object, ...] = (None, [], False)
        for index, parts in enumerate((
            *MALFORMED_CLOSING_PARTS, [removal], *([removal | {"reasons": reasons}] for reasons in malformed_reasons),
            [{"kind": "statutes"}], *([{"kind": "statutes", "text": value}] for value in malformed_statutes),
        )):
            frame = events.encode("answer", {"text": "Fictitious answer.", "sentences": [], "parts": parts, "end": "complete"})
            for look, streamed in product(LOOKS, (True, False)):
                with self.subTest(case=index, streamed=streamed, look=look):
                    expected = error(notice.FAILED_TURN)
                    self.assertEqual(
                        await self.invoke(frame, streamed=streamed, look=look), [expected] if streamed else expected,
                    )
                    self.assertEqual(self.emitted, [])
                    self.assertTrue(self.stream.closed)

    async def test_lean_removals_status_uses_the_counts_and_the_note_keeps_only_reach(self) -> None:
        text = "The fictitious answer has a surviving sentence."
        generate = "Writing a fictitious answer"
        removal_sentence = "Fictitious removal explanation mentioning 99."
        reach = "Searched the fictitious collection."
        for counts, retrieve, keep_reach, streamed in product(
            ((1,), (2, 3)), (RETRIEVE_LINE, None), (True, False), (True, False),
        ):
            with self.subTest(counts=counts, retrieve=retrieve, reach=keep_reach, streamed=streamed):
                self.emitted.clear()
                parts: list[events.ClosingPartPayload] = [{
                    "kind": "removals", "text": removal_sentence,
                    "reasons": [{"reason": f"fictitious-{index}", "count": count} for index, count in enumerate(counts)],
                }]
                expected = text
                if keep_reach:
                    parts.append({"kind": "reach", "text": reach})
                    expected += f"\n\n> [!NOTE]\n> {reach}"
                phases = [events.phase("retrieve", {}, line=retrieve)] if retrieve is not None else []
                phases.append(events.phase("generate", 1, line=generate))
                self.assertEqual(await self.invoke(
                    *phases, events.text(text), events.answer(text, "complete", {}, parts=parts),
                    look="lean", streamed=streamed,
                ), [expected] if streamed else expected)
                expected_events: list[dict[str, object]] = [status(retrieve)] if retrieve is not None else []
                expected_events.append(status(generate))
                if streamed:
                    expected_events.append({"type": "replace", "data": {"content": text}})
                total = sum(counts)
                piece = "1 sentence removed" if total == 1 else f"{total} sentences removed"
                closing = statusline._PIECE_SEPARATOR.join((retrieve, piece)) if retrieve is not None else piece
                expected_events.extend((status(removal_sentence, done=True), status(closing, done=True)))
                self.assertEqual(self.emitted, expected_events)

    async def test_lean_closes_normally_without_removals_or_on_a_handled_error(self) -> None:
        phase = events.phase("retrieve", {}, line=RETRIEVE_LINE)
        text = "Fictitious answer without removals."
        generate = events.phase("generate", 1, line="Writing a fictitious answer")
        case = turn_fixture("answer-looks.json")["replaced-unverified"]
        for frames, expected, seen in (
            ((phase, generate, events.answer(text, "complete", {})), text,
             [status(RETRIEVE_LINE), status("Writing a fictitious answer")]),
            ((phase, events.encode("answer", case["answer"])), case["cards"]["stored"], [status(RETRIEVE_LINE)]),
            ((phase, events.failure(TurnFailure(State.INVALID_REQUEST))),
             error(cast(str, TurnFailure(State.INVALID_REQUEST).to_body()["error"]["message"])), [status(RETRIEVE_LINE)]),
            ((phase, httpx.ReadTimeout("fictitious interruption")), error(notice.FAILED_TURN), [status(RETRIEVE_LINE)]),
        ):
            self.emitted.clear()
            self.assertEqual(await self.invoke(*frames, look="lean"), [expected])
            self.assertEqual(self.emitted, [*seen, status(RETRIEVE_LINE, done=True)])

    async def test_lean_with_no_emitter_still_returns_the_finished_answer(self) -> None:
        case = turn_fixture("answer-looks.json")["cited"]
        for streamed in (True, False):
            with self.subTest(streamed=streamed):
                expected = case["lean"]["stored"]
                self.assertEqual(await self.invoke(
                    *answer_look_frames(case), look="lean", streamed=streamed, with_emitter=False,
                ), [expected] if streamed else expected)
                self.assertEqual(self.emitted, [])

    async def test_removed_span_with_a_reason_keeps_its_text(self) -> None:
        text = notice.REMOVAL_NOTICE
        span = {"start": 0, "end": len(text), "kind": "source_claim", "shown": "removed", "details": []}
        for fields in (span, span | {"reason": "fictitious"}):
            with self.subTest(reason=fields.get("reason")):
                self.emitted.clear()
                body = {"text": text, "sentences": [fields]}
                self.assertEqual(await self.invoke(events.encode("text", body), events.encode("answer", body)), [text])
                self.assertEqual(self.emitted, [{"type": "replace", "data": {"content": text}}])

    async def test_cards_join_a_lean_removal_with_an_adjacent_removal(self) -> None:
        removed = notice.REMOVAL_NOTICE
        text = f"{removed} {removed}"
        spans: list[events.SentencePayload] = [
            {
                "start": start, "end": start + len(removed), "kind": "analysis", "shown": "removed",
                "details": (), "citations": [], "quotations": [], "reason": reason,
            }
            for start, reason in ((0, "figure_without_passage"), (len(removed) + 1, notice.LEANED_ON_REMOVED))
        ]
        stored, = await self.invoke(
            events.phase("generate", 1, line="Writing a fictitious answer"),
            events.text(text, spans), events.answer(text, "complete", {}, sentences=spans), look="cards",
        )
        streamed = self.drawings()
        self.assertEqual(streamed, ["[2 sentences removed]"])
        self.assertEqual(stored, "[2 sentences removed]")

    async def test_dropped_heading_leaves_only_its_removed_sentences_in_both_looks(self) -> None:
        heading = "## Lantern"
        draft = heading + "\nThe fictitious keeper waited 729 years. The fictitious register listed 731 lanterns."
        gate = hold.ParagraphHold[object]((), test_turn_hold.PARAGRAPH_CONFIG, **test_turn_hold.citation_inputs())
        releases = gate.feed((TextPiece(draft),)) + gate.finish()
        final = gate.resolve()
        assert final is not None
        self.assertEqual(final.report.headings, hold.HeadingCounts(dropped=1))
        self.assertEqual(final.text, f"{notice.REMOVAL_NOTICE} {notice.REMOVAL_NOTICE}")
        self.assertEqual(len(final.sentences), 2)
        frames = tuple(events.text(release.text, _sentence_payloads(release.sentences)) for release in releases + final.releases)
        terminal = events.answer(final.text, "complete", {}, sentences=_sentence_payloads(final.sentences))
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                stored, = await self.invoke(
                    events.phase("generate", 1, line="Writing a fictitious answer"), *frames, terminal, look=look,
                )
                expected = {"inline": final.text, "cards": "[2 sentences removed]", "lean": ""}[look]
                self.assertEqual(self.drawings(), [expected])
                self.assertEqual(stored, expected)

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

    async def test_history_strips_mixed_looks_by_their_marks(self) -> None:
        cases = turn_fixture("answer-looks.json")
        messages = []
        expected = []
        for name, look in (("addresses", "inline"), ("same-name", "cards"), ("grouped-writings", "lean")):
            question = f"Fictitious question about {name}."
            rendering = cases[name][look]
            messages.extend([
                {"role": "user", "content": question},
                {"role": "assistant", "content": rendering["stored"]},
            ])
            expected.extend([
                {"role": "user", "text": question},
                {"role": "assistant", "text": rendering["history"]},
            ])
        messages.append({"role": "user", "content": QUESTION})
        for look in LOOKS:
            with self.subTest(look=look):
                await self.invoke(
                    events.answer("Fictitious follow-up answer.", "complete", {}),
                    body={"messages": messages}, look=look,
                )
                self.assertEqual(json.loads(self.requests[-1].content)["history"], expected)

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
        first = "Fictitious partial text. "
        second = f"{notice.VERIFYING_PLACEHOLDER}\n\n"
        result = await self.invoke(
            events.phase("retrieve", {}, line=RETRIEVE_LINE), events.text(first), events.text(second),
            events.failure(failure),
        )
        self.assertEqual(result, [error(cast(str, failure.to_body()["error"]["message"]))])
        self.assertEqual(self.emitted, [
            status(RETRIEVE_LINE), {"type": "replace", "data": {"content": first}},
            {"type": "replace", "data": {"content": first + second}}, status(RETRIEVE_LINE, done=True),
        ])
        self.assertEqual(self.drawings()[-1], first + second)

    async def test_task_returns_empty_text_before_settings_or_any_request(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for streamed in (True, False):
                self.assertEqual(await self.invoke(task="fictitious-task", streamed=streamed, user=None, body={}), "")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_absent_null_and_empty_sources_allow_the_turn(self) -> None:
        answer = "Fictitious answer."
        terminal = events.answer(answer, "complete", {})
        cases: tuple[dict[str, object], ...] = ({}, {"sources": None}, {"sources": []})
        for fields in cases:
            with self.subTest(fields=fields):
                result = await self.invoke(terminal, metadata={**METADATA, **fields}, streamed=False)
                self.assertEqual(result, answer)
        self.assertEqual(len(self.requests), 3)

    async def test_injected_sources_refuse_before_settings_or_http(self) -> None:
        self.enterContext(self.assertNoLogs(PIPE._LOG, level="DEBUG"))
        planted = "Fictitious planted document sentence."
        cases: tuple[object, ...] = ([{"document": [planted]}], [{"document": [""]}], {}, "", False)
        for sources in cases:
            for streamed in (True, False):
                with self.subTest(sources=sources, streamed=streamed):
                    metadata = {**METADATA, "sources": sources}
                    with patch.dict(os.environ, {}, clear=True):
                        result = await self.invoke(metadata=metadata, streamed=streamed)
                    self.assertEqual(result, error(
                        "No answer can be given while File Context is on. Ask your CSA to turn it off."
                    ))
                    self.assertNotIn(planted, json.dumps(result))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_task_returns_empty_text_even_with_sources(self) -> None:
        metadata = {**METADATA, "sources": [{"document": ["Fictitious document."]}]}
        for streamed in (True, False):
            self.assertEqual(await self.invoke(task="fictitious-task", metadata=metadata, streamed=streamed), "")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_unidentified_collection_refuses_before_http(self) -> None:
        self.enterContext(self.assertNoLogs(PIPE._LOG, level="DEBUG"))
        for fields in ({}, {"collection_names": ["fictitious"]}, {"id": None}, {"id": ""}, {"id": 1}):
            with self.subTest(fields=fields):
                files = [{"type": "collection", "id": "fictitious-base"}, {"type": "collection", **fields}]
                result = await self.invoke(metadata={**METADATA, "files": files})
                self.assertEqual(result, error("An attached matter could not be found. Attach it again."))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_unidentified_file_refuses_before_http(self) -> None:
        self.enterContext(self.assertNoLogs(PIPE._LOG, level="DEBUG"))
        planted = "Fictitious planted document sentence."
        for fields in ({}, {"name": "fictitious-name.txt", "content": planted}, {"id": None}, {"id": ""}, {"id": 1}):
            with self.subTest(fields=fields):
                files = [{"type": "file", "id": FILE_IDS[0]}, {"type": "file", **fields}]
                for streamed in (True, False):
                    result = await self.invoke(metadata={**METADATA, "files": files}, streamed=streamed)
                    self.assertEqual(result, error("An attached file could not be found. Attach it again."))
                    self.assertNotIn(planted, json.dumps(result))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.emitted, [])

    async def test_request_refuses_a_missing_user_email_id_or_question_before_http(self) -> None:
        self.enterContext(self.assertNoLogs(PIPE._LOG, level="DEBUG"))
        for user in (None, {}, {"id": USER["id"]}, {"email": USER["email"]}, {**USER, "email": " "}):
            with self.subTest(user=user):
                self.assertEqual(await self.invoke(user=user), error(notice.SIGN_IN))
        self.assertEqual(await self.invoke(body={"messages": []}), error("No question was sent. Type one and send it."))
        oversized = {"messages": [{"role": "user", "content": "x" * endpoint._BODY_LIMIT_BYTES}]}
        self.assertEqual(await self.invoke(body=oversized), error(
            "This message is too long. Shorten it, or send only the part you want answered."
        ))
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

        case = turn_fixture("answer-drawings.json")["shared-box"]
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                stored = await self.invoke(*answer_look_frames(case), streamed=False, look=look)
                self.assertEqual(stored, case[look]["stored"])
                self.assertEqual(self.drawings(), [])

    async def test_nonstreamed_failures_return_the_frontend_error_value(self) -> None:
        failure = TurnFailure(State.INVALID_REQUEST)
        message = cast(str, failure.to_body()["error"]["message"])
        self.assertEqual(await self.invoke(events.failure(failure), streamed=False), error(message))
        self.assertEqual(await self.invoke(json.dumps(failure.to_body()).encode(), status_code=failure.status,
                                           streamed=False), error(message))
        self.assertEqual(await self.invoke(events.text("Fictitious partial text."), streamed=False),
                         error(notice.FAILED_TURN))
        self.assertEqual(self.emitted, [])

    async def test_streamed_refusal_uses_service_message_and_other_bodies_get_fixed_error(self) -> None:
        failure = TurnFailure(State.INVALID_REQUEST)
        message = cast(str, failure.to_body()["error"]["message"])
        self.assertEqual(await self.invoke(json.dumps(failure.to_body()).encode(), status_code=failure.status),
                         [error(message)])
        for data in (b"Fictitious proxy body", b'{"detail":"Fictitious detail"}', b'{"error":{"message":42}}'):
            with self.subTest(data=data):
                self.assertEqual(await self.invoke(data, status_code=503), [error(notice.FAILED_TURN)])
        self.assertEqual(self.emitted, [])

    async def test_search_unavailable_is_reported_as_a_frontend_error(self) -> None:
        failure = TurnFailure(State.NO_LIVE_GENERATION)
        body = json.dumps(failure.to_body()).encode()
        expected = error(notice.SEARCH_UNAVAILABLE)
        self.assertEqual(failure.status, 503)
        self.assertEqual(await self.invoke(body, status_code=failure.status), [expected])
        self.assertEqual(await self.invoke(body, status_code=failure.status, streamed=False), expected)
        self.assertEqual(self.emitted, [])

    async def test_window_refusals_are_reported_as_frontend_errors(self) -> None:
        for state in (State.MESSAGE_OUTSIDE_WINDOW, State.PAIR_OUTSIDE_WINDOW):
            with self.subTest(state=state):
                failure = sample_failure(state)
                assert failure.bound_words is not None
                expected = error(notice.message_too_long(failure.bound_words))
                body = json.dumps(failure.to_body()).encode()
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
                                 [error(notice.FAILED_TURN)])
                self.assertTrue(self.stream.closed)
        self.assertEqual(self.emitted, [])

    async def test_eof_without_terminal_event_keeps_the_prefix_and_returns_error(self) -> None:
        first, second = "Fictitious paragraph.", " Fictitious next sentence.\n\n"
        result = await self.invoke(
            events.phase("retrieve", {}, line=RETRIEVE_LINE), events.text(first), events.text(second),
        )
        self.assertEqual(result, [error(notice.FAILED_TURN)])
        self.assertEqual(self.emitted, [
            status(RETRIEVE_LINE), {"type": "replace", "data": {"content": first}},
            {"type": "replace", "data": {"content": first + second}}, status(RETRIEVE_LINE, done=True),
        ])
        self.assertEqual(self.drawings()[-1], first + second)

    async def test_malformed_second_text_event_keeps_the_first_drawing(self) -> None:
        case = turn_fixture("answer-drawings.json")["shared-box"]
        second = case["texts"][1]
        span, = second["sentences"]
        malformed = {**second, "sentences": [span | {"end": len(second["text"]) + 1}]}
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                result = await self.invoke(
                    *answer_look_frames(case)[:-2], events.encode("text", malformed),
                    AssertionError("A malformed event must end the read."), look=look,
                )
                self.assertEqual(result, [error(notice.FAILED_TURN)])
                self.assertEqual(self.drawings(), case[look]["streamed"][:1])
                self.assertTrue(self.stream.closed)

    async def test_incomplete_terminal_frame_is_a_stream_error(self) -> None:
        partial = events.answer("Fictitious incomplete answer.", "complete", {}).removesuffix(b"\n")
        self.assertEqual(await self.invoke(partial), [error(notice.FAILED_TURN)])

    async def test_read_timeout_is_a_fixed_error_and_cancellation_passes_through(self) -> None:
        phase = events.phase("retrieve", {}, line=RETRIEVE_LINE)
        text = "Fictitious released text."
        for look in LOOKS:
            with self.subTest(look=look):
                self.emitted.clear()
                self.assertEqual(await self.invoke(phase, httpx.ReadTimeout("fictitious internal detail"), look=look),
                                 [error(notice.FAILED_TURN)])
                self.assertEqual(self.emitted, [status(RETRIEVE_LINE), status(RETRIEVE_LINE, done=True)])
                self.assertTrue(self.stream.closed)
                self.emitted.clear()
                with self.assertRaises(asyncio.CancelledError):
                    await self.invoke(phase, events.text(text), asyncio.CancelledError(), look=look)
                self.assertEqual(self.emitted, [status(RETRIEVE_LINE), {"type": "replace", "data": {"content": text}}])
                self.assertEqual(self.drawings()[-1], text)
                self.assertTrue(self.stream.closed)

    async def test_lean_stop_keeps_the_last_box_and_sends_no_closing_status(self) -> None:
        case = turn_fixture("answer-looks.json")["cited"]
        first_drawing_frames = answer_look_frames(case)[:len(case["passages"]) + 3]
        with self.assertRaises(asyncio.CancelledError):
            await self.invoke(*first_drawing_frames, asyncio.CancelledError(), look="lean")
        self.assertEqual(self.drawings(), case["lean"]["streamed"][:1])
        self.assertEqual([event for event in self.emitted if event["type"] == "status"], [
            status(RETRIEVE_LINE), status("Writing a fictitious answer"),
        ])
        self.assertTrue(self.stream.closed)

    async def test_lean_stop_history_keeps_label_words_and_pills(self) -> None:
        case = turn_fixture("answer-looks.json")["labelled-writings"]
        with self.assertRaises(asyncio.CancelledError):
            await self.invoke(*answer_look_frames(case)[:-1], asyncio.CancelledError(), look="lean")
        self.assertEqual(self.drawings(), case["lean"]["streamed"])
        restored = PIPE._strip_history(self.drawings()[-1])
        passages = {passage["number"]: passage for passage in case["passages"]}
        with_pills = []
        with_names = []
        for span in case["answer"]["sentences"]:
            claim = case["answer"]["text"][span["start"]:span["end"]]
            number = span["citations"][0]["passage"]
            label = passages[number]["writing_label"]
            with_names.append(f"{claim} {label}" if label else claim)
            with_pills.append(f"{claim} {label} [{number}]" if label else f"{claim}[{number}]")
        self.assertEqual(restored.strip(), " ".join(with_pills))
        self.assertEqual(history.name_only(restored, ()).strip(), " ".join(with_names))
