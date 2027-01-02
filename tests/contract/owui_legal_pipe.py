"""Exercise the Legal Pipe on the throwaway Open WebUI contract stack.

Run with ``python3 -m unittest tests/contract/owui_legal_pipe.py`` on the
self-hosted runner with Docker and the mirrored images. The shared stack
lifecycle holds the contract lock through teardown. The stub replays events
under gates while the test reads each checkpoint from the stored chat.
The answer fixtures exercise all three looks and history across a Valve change.
The evaluation identity also runs a turn through its service-group grant.
It sends the managed turn's new-chat form, and replies into that chat with
its stored history. The stub records the chat id the frontend assigns.
The contract also holds the chat ownership check and the parent message id
forwarded on a follow-up.
"""

import http.client
import json
import sys
import time
import unittest
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

import owui_apply_manifest as manifest_contract

from gideon.host import owui, owuiturn
from gideon.host.render.owui import (
    BREAK_GLASS,
    EVAL_IDENTITY,
    GENERAL_MODEL_ID,
    LEGAL_PIPE_ID,
    SERVICE_GROUP,
)
from gideon.host.report import Problem
from gideon.turn import events, matterfacts, notice, prompt, statusline
from gideon.turn.scope import SearchedCorpus
from gideon.turn.states import State, TurnFailure

_CHECKPOINT_SECONDS = 5.0
_POLL_INTERVAL = 0.05
_LOOK_UPDATE_PATH = f"/api/v1/functions/id/{LEGAL_PIPE_ID}/valves/update"
_LOOKS = ("inline", "cards", "lean")
_ANSWER_LOOKS = manifest_contract.ROOT / "tests/fixtures/turn/answer-looks.json"
_PROMPT = "What does the fictitious record say about the blue hat?"
_CONTEXT_ERROR = "No answer can be given while File Context is on. Ask your CSA to turn it off."
_FOLLOW_UP = "What else does the fictitious record show?"
_FIXTURE_RETRIEVE = "Searched the fictitious collection · %d passages"
_RETRIEVE = _FIXTURE_RETRIEVE % 2
_GENERATE = "Writing the answer from 2 passages"
_REPAIR = "Verifying 1 sentence against the passages"
_ANALYSIS = "That may explain the delay."
_DETAIL = "blue hat"
_FACT = f"The log mentioned a {_DETAIL}."
_RISK_PARENTHETICAL = "(overruled by Fictitious Quay, 2099)"
_TREATMENT_NOTES = f"Published, persuasive. Treatment signal {_RISK_PARENTHETICAL}."
_BARE_CITATION_A = "Fictitious Opinion A"
_BARE_CITATION_B = "Fictitious Opinion B"
_PASSAGES = (
    ("fictitious-chunk-a", "Fictitious Source [1]", f"{_BARE_CITATION_A} {_RISK_PARENTHETICAL} [1]",
     "A blue hat appeared in the log.", _BARE_CITATION_A, ("persuasive",)),
    ("fictitious-chunk-b", "Fictitious Source [2]", f"{_BARE_CITATION_B} [2]",
     "The filing was delayed.", _BARE_CITATION_B, ("unpublished",)),
)
_PREVIEW = f"{_ANALYSIS} {notice.VERIFYING_PLACEHOLDER}\n\n"
_MARKED_PREVIEW = f"{notice.ANALYSIS_LABEL} {_PREVIEW}"
_SUPPORTED = "The log is quoted in"
_REMOVAL_REASON = "source_not_found"
_CUT_SHORT = "Fictitious length-limit notice."
_REMOVALS = "Fictitious removal summary."
_REACH = "Searched the fictitious court records."
_FOOTER = "Fictitious citation footer."
_FINAL = f"{_ANALYSIS} {_SUPPORTED}. {notice.REMOVAL_NOTICE}\n\n{_FACT}"
_MARKED_HISTORY = (
    f"{notice.ANALYSIS_LABEL} {_ANALYSIS} {_SUPPORTED} {_PASSAGES[0][2]}. {notice.REMOVAL_NOTICE}\n\n"
    f"{notice.ANALYSIS_LABEL} {_FACT}\n\n{_REACH}\n\n{_FOOTER}"
)
_MARKED_FINAL = _MARKED_HISTORY.replace(_DETAIL, f"<u>{_DETAIL}</u>")


def _passage_payload(chunk: str) -> dict[str, str]:
    doc_id = f"{chunk}-opinion"
    return {"doc_id": doc_id, "section_type": "majority", "case": doc_id, "writing": "majority"}


@dataclass(frozen=True, slots=True)
class _Group:
    data: bytes
    checkpoint: str | None = None
    expected_value: str | None = None


@dataclass(frozen=True, slots=True)
class _Turn:
    assistant_id: str
    assistant: Mapping[str, object]
    problem: Problem | None
    checkpoints: tuple[Mapping[str, object], ...]
    verdicts: Mapping[str, object]
    response: owui.Response


_FILE_WORDS = {
    "pdf": "PDF", "word": "DOCX", "text": "TXT", "powerpoint": "PPTX",
    "html": "HTML", "excel": "XLSX", "delimited": "CSV",
}


def _matter_notes(payload: Mapping[str, object]) -> str:
    assert _FILE_WORDS.keys() == matterfacts.FILE_TYPES
    kind, section, facts = payload["file_type"], payload["section_type"], payload["source_facts"]
    assert kind is None or isinstance(kind, str)
    assert isinstance(section, str) and isinstance(facts, list)
    word = _FILE_WORDS.get(kind) if kind is not None else None
    words = [word or notice.MATTER_DOCUMENT]
    part = prompt.UPLOAD_SECTION_LABELS[section].lower()
    if kind not in ("excel", "delimited"):
        if section == "body" and word:
            words.append("text")
        elif part:
            words.append(part)
    words.extend(key.replace("_", " ") for key in matterfacts.SOURCE_FACTS if key in facts)
    return ", ".join(words)


def _fixture_group(case: Mapping[str, object]) -> _Group:
    passages, texts, answer = case["passages"], case["texts"], case["answer"]
    generate = case["generate"]
    assert isinstance(passages, list) and isinstance(texts, list) and isinstance(answer, dict)
    assert isinstance(generate, bool)
    phases = [events.phase("retrieve", {}, line=_FIXTURE_RETRIEVE % len(passages))]
    if generate:
        phases.append(events.phase("generate", 1, line="Writing a fictitious answer"))
    return _Group(b"".join((
        *(events.encode("passage", passage) for passage in passages),
        *phases,
        *(events.encode("text", text) for text in texts),
        events.encode("answer", answer),
    )))


def _fixture_text(case: Mapping[str, object], look: str, field: str) -> str:
    rendered = case[look]
    assert isinstance(rendered, dict)
    text = rendered[field]
    assert isinstance(text, str)
    return text


def _opening_groups(
    passage: bytes, text: str, span: events.SentencePayload, *, split: bool, drawing: str,
) -> tuple[_Group, ...]:
    header = (
        passage + events.phase("retrieve", {}, line="Searched the fictitious collection · 1 passage")
        + events.phase("generate", 1, line="Writing a fictitious answer")
    )
    terminal = _Group(events.answer(text, "complete", {}, sentences=[span]))
    if not split:
        return _Group(header + events.text(text, [span]), "content", drawing), terminal
    opening: events.SentencePayload = {
        **span, "end": 1, "citations": [{**citation, "offset": 1} for citation in span["citations"]],
    }
    return (
        _Group(header + events.text(text[:1], [opening]), "content", drawing),
        _Group(events.text(text[1:])),
        terminal,
    )


class LegalPipeContract(manifest_contract.FrontendContract):
    client: owui.Client
    account: owui.User

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        try:
            report = owui.bootstrap(
                manifest_contract.ContractHost(), manifest_contract.client_factory, cls.manifest(),
                rendered_dir=cls.stack.directory,
            )
            assert report.ok, report.problem
            # Reuse the admin sign-in because the frontend bounds attempts per account.
            token = owuiturn.signin(
                manifest_contract.client_factory, BREAK_GLASS.email, cls.stack.passwords["gideon_admin_password"],
            )
            cls.client = manifest_contract.client_factory(token=token)
            admin, = (user for user in cls.client.users_all() if user.email == BREAK_GLASS.email)
            assert admin.role == "admin", admin.role
            cls.account = admin
        except BaseException:
            cls.tearDownClass()
            raise

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self._set_look, None)
        self._set_look("inline")

    def _read_valves(self) -> Mapping[str, object]:
        # The class session stays admin when an individual test switches callers.
        return type(self).client.function_valves(LEGAL_PIPE_ID)

    def _set_look(self, look: str | None) -> None:
        values = {"look": look} if look is not None else {}
        response = type(self).client.request("POST", _LOOK_UPDATE_PATH, values)
        self.assertEqual(response.status, 200, response.body)
        self.assertEqual(self._read_valves(), values)

    @cached_property
    def answer_looks(self) -> dict[str, dict[str, object]]:
        cases = json.loads(_ANSWER_LOOKS.read_text(encoding="utf-8"))
        assert isinstance(cases, dict)
        return cases

    @cached_property
    def chat(self) -> tuple[str, frozenset[str]]:
        """Open one chat per test after the caller's session has been selected."""

        listing = self.client.request("GET", "/api/models")
        self.assertEqual(listing.status, 200)
        assert isinstance(listing.body, dict) and isinstance(listing.body.get("data"), list)
        self.assertIn(LEGAL_PIPE_ID, [row["id"] for row in listing.body["data"]])
        ids_before = owuiturn.chat_ids(self.client)
        return self.enterContext(self._new_chat(ids_before)), ids_before

    @contextmanager
    def _new_chat(self, ids_before: frozenset[str]) -> Iterator[str]:
        # The stub needs the server-minted chat id before accepting the request.
        client = self.client
        response = client.request("POST", "/api/v1/chats/new", {"chat": {
            "title": "Fictitious Legal contract",
            "models": [LEGAL_PIPE_ID],
            "history": {"currentId": None, "messages": {}},
            "messages": [],
        }})
        self.assertEqual(response.status, 200)
        assert isinstance(response.body, dict)
        chat_id = response.body.get("id")
        assert isinstance(chat_id, str) and chat_id and chat_id not in ids_before
        try:
            yield chat_id
        finally:
            problem = owuiturn.delete_chat(client, chat_id)
            self.assertIsNone(problem, "Legal contract chat cleanup failed")

    def _checkpoint(
        self, chat_id: str, assistant_id: str, field: str, expected_value: str | None = None, *,
        running: bool = True,
    ) -> Mapping[str, object]:
        deadline = time.monotonic() + _CHECKPOINT_SECONDS
        while time.monotonic() < deadline:
            messages = owuiturn.candidate_messages(self.client, chat_id)
            message = messages.get(assistant_id) if messages is not None else None
            if isinstance(message, dict):
                value = message.get(field)
                reached = bool(value) if expected_value is None else value == expected_value
                if reached:
                    if running:
                        self.assertIs(message.get("done"), False)
                    return message
            time.sleep(_POLL_INTERVAL)
        self.fail(f"Stored assistant message did not reach the {field} checkpoint.")

    def _stage_script(
        self, groups: Sequence[_Group], expected: Mapping[str, object], *,
        refusal: TurnFailure | None = None,
    ) -> tuple[str, list[Path]]:
        name = uuid4().hex
        script: dict[str, object] = {"name": name, "expect": dict(expected)}
        if refusal is None:
            script["groups"] = [group.data.decode() for group in groups]
        else:
            script["refusal"] = {"status": refusal.status, "body": refusal.to_body()}
        scripts = self.stack.turn_scripts
        staged = scripts / f"{name}.tmp"
        staged.write_text(json.dumps(script), encoding="utf-8")
        staged.replace(scripts / "next.json")
        gates = [scripts / f"{name}.{number}.gate" for number in range(1, len(groups) + 1)]
        return name, gates

    def _play(
        self, *groups: _Group, prompt: str = _PROMPT, parent_id: str | None = None,
        history: Sequence[Mapping[str, str]] = (), system: str | None = None,
        refusal: TurnFailure | None = None, streamed: bool = True,
        files: list[dict[str, object]] | None = None, kb_ids: list[str] | None = None,
        file_ids: list[str] | None = None,
    ) -> _Turn:
        chat_id, ids_before = self.chat
        user_id, assistant_id = str(uuid4()), str(uuid4())
        expected = {
            "email": self.account.email, "user_id": self.account.id, "chat_id": chat_id,
            "message_id": assistant_id, "parent_message_id": parent_id, "history": list(history),
            "kb_ids": kb_ids, "file_ids": file_ids,
            "message": prompt, "form_request": None,
        }
        name, gates = self._stage_script(groups, expected, refusal=refusal)

        messages = [{"role": "user", "content": prompt}]
        if system is not None:
            messages.insert(0, {"role": "system", "content": system})
        request = {
            "model": LEGAL_PIPE_ID, "stream": streamed, "chat_id": chat_id,
            "id": assistant_id, "parent_id": parent_id, "messages": messages,
            "user_message": {
                "id": user_id, "role": "user", "content": prompt, "parentId": parent_id,
                "childrenIds": [assistant_id], "timestamp": int(time.time()), "models": [LEGAL_PIPE_ID],
            },
        }
        if files is not None:
            request["files"] = files
        checkpoints = []
        # Without a socket session the managed request waits for the Pipe.
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(self.client.request, "POST", owuiturn.COMPLETIONS_PATH, request)
            try:
                for gate, group in zip(gates, groups, strict=True):
                    gate.touch()
                    if group.checkpoint is not None:
                        checkpoints.append(self._checkpoint(
                            chat_id, assistant_id, group.checkpoint, group.expected_value,
                        ))
                response = pending.result()
            finally:
                # Release held groups before the worker joins, even on a failed checkpoint.
                for gate in gates:
                    if not gate.exists():
                        gate.touch()

        self.assertEqual(response.status, 200)
        if streamed:
            self.assertIsNone(response.body, "Managed streamed response should be null.")
        found = owuiturn.find_turn_chat(
            self.client, ids_before=ids_before, user_id=user_id, assistant_id=assistant_id,
        )
        self.assertEqual(found.chat_id, chat_id, found.problem)
        stored = found.stored
        assert stored is not None and stored.assistant is not None and stored.user is not None
        self.assertEqual(stored.user.get("content"), prompt)
        self.assertEqual(stored.assistant.get("model"), LEGAL_PIPE_ID)
        verdict = self.stack.turn_verdicts / f"{name}.json"
        self.assertTrue(verdict.is_file(), "The stub did not write a verdict for this turn.")
        verdicts = json.loads(verdict.read_text(encoding="utf-8"))
        self.assertEqual(verdicts, dict.fromkeys(expected, True))
        return _Turn(assistant_id, stored.assistant, stored.problem, tuple(checkpoints), verdicts, response)

    @staticmethod
    def _research_groups() -> tuple[_Group, _Group, _Group]:
        passages = b"".join(
            events.passage(
                number, chunk, number, name=name, citation=citation, document=document, payload=_passage_payload(chunk),
                bare_citation=bare_citation, badges=badges, writing_label=None,
                risk_state="negative" if number == 1 else None, risk_parenthetical=_RISK_PARENTHETICAL if number == 1 else None,
            )
            for number, (chunk, name, citation, document, bare_citation, badges) in enumerate(_PASSAGES, 1)
        )
        analysis: events.SentencePayload = {
            "start": 0, "end": len(_ANALYSIS), "kind": "analysis", "shown": "sentence", "details": (),
            "citations": [], "quotations": [], "reason": None,
        }
        placeholder: events.SentencePayload = {
            "start": len(_ANALYSIS) + 1, "end": len(_PREVIEW.rstrip("\n")),
            "kind": "source_claim", "shown": "placeholder", "details": (), "citations": [], "quotations": [], "reason": None,
        }
        claim_start = _FINAL.index(_SUPPORTED)
        citation_offset = claim_start + len(_SUPPORTED)
        supported: events.SentencePayload = {
            "start": claim_start, "end": citation_offset + 1,
            "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{
                "offset": citation_offset, "passage": 1, "before": " ", "text": _PASSAGES[0][2],
                "form": "full", "bare_text": _BARE_CITATION_A, "unpinciteable_line": None,
                "pages": None, "pincite": "none", "full_bare_text": _BARE_CITATION_A,
            }],
            "quotations": [], "reason": None,
        }
        removal_start = _FINAL.index(notice.REMOVAL_NOTICE)
        removed: events.SentencePayload = {
            "start": removal_start, "end": removal_start + len(notice.REMOVAL_NOTICE),
            "kind": "source_claim", "shown": "removed", "details": (),
            "citations": [], "quotations": [], "reason": _REMOVAL_REASON,
        }
        detail = _FINAL.index(_DETAIL)
        fact: events.SentencePayload = {
            "start": _FINAL.index(_FACT), "end": len(_FINAL), "kind": "user_fact", "shown": "sentence",
            "details": ((detail, detail + len(_DETAIL)),), "citations": [], "quotations": [], "reason": None,
        }
        terminal = events.answer(
            _FINAL, "truncated", {}, sentences=[analysis, supported, removed, fact], parts=(
                {"kind": "cut_short", "text": _CUT_SHORT},
                {"kind": "removals", "text": _REMOVALS, "reasons": [{"reason": _REMOVAL_REASON, "count": 1}]},
                {"kind": "reach", "text": _REACH},
                {"kind": "footer", "text": _FOOTER},
            ),
        )
        return (
            _Group(passages + events.phase("retrieve", {}, line=_RETRIEVE), "statusHistory"),
            _Group(
                events.phase("generate", 1, line=_GENERATE) + events.text(_PREVIEW, [analysis, placeholder]),
                "content", _MARKED_PREVIEW,
            ),
            _Group(events.phase("repair", 1, line=_REPAIR) + terminal),
        )

    def _research_turn(self) -> _Turn:
        return self._play(*self._research_groups())

    def _assert_answer(self, turn: _Turn, text: str) -> None:
        self.assertIsNone(turn.problem)
        self._assert_stored_answer(turn.assistant, text)

    def _assert_stored_answer(self, assistant: Mapping[str, object], text: str) -> None:
        self.assertIs(assistant.get("done"), True)
        self.assertEqual(assistant.get("content"), text)
        output = assistant.get("output")
        assert isinstance(output, list)
        item, = output
        assert isinstance(item, dict)
        self.assertEqual(item.get("type"), "message")
        self.assertEqual(item.get("role"), "assistant")
        parts = item.get("content")
        assert isinstance(parts, list)
        texts = []
        for part in parts:
            assert isinstance(part, dict) and isinstance(part.get("text"), str)
            self.assertEqual(part.get("type"), "output_text")
            texts.append(part["text"])
        self.assertEqual("".join(texts), text)

    def _assert_stream_error(self, turn: _Turn, failure: TurnFailure) -> None:
        detail = failure.to_body()["error"]["message"]
        self.assertEqual(turn.assistant.get("error"), {"content": {"detail": detail}})
        self.assertEqual(turn.assistant.get("content"), "")
        self.assertEqual(turn.assistant.get("output"), [])

    def test_sources_are_stored_before_text(self) -> None:
        turn = self._research_turn()
        chips, _ = turn.checkpoints
        self.assertEqual(chips.get("content"), "")
        self.assertFalse(chips.get("output"))
        expected_sources = [
            {
                "source": {"name": name.replace(" ", "\u00a0").replace("-", "\u2011")},
                "document": [f"**Citation**\n\n{bare_citation}\n\n*{notes}*", f"**Passage**\n\n{document}"],
                "metadata": [{"source": chunk}, {**_passage_payload(chunk), "source": chunk}],
            }
            for (chunk, name, _, document, bare_citation, _), notes in zip(
                _PASSAGES, (_TREATMENT_NOTES, "Unpublished"), strict=True,
            )
        ]
        self.assertEqual(chips.get("sources"), expected_sources)
        self.assertEqual(turn.assistant.get("sources"), expected_sources)

    def test_both_looks_store_the_escaped_address_in_the_passage_block(self) -> None:
        case = self.answer_looks["addresses"]
        passages = case["passages"]
        assert isinstance(passages, list)
        passage, = passages
        chunk = passage["chunk_id"]
        name = passage["name"].replace(" ", "\u00a0").replace("-", "\u2011")
        expected_sources = [{
            "source": {"name": name},
            "document": [
                f"**Citation**\n\n{passage['bare_citation']}\n\n*Published*",
                "**Passage**\n\n" + passage["document"].replace("https://", "https\\://"),
            ],
            "metadata": [{"source": chunk}, {**passage["payload"], "source": chunk}],
        }]
        for look in ("inline", "cards"):
            with self.subTest(look=look):
                self._set_look(look)
                turn = self._play(_fixture_group(case))
                self.assertEqual(turn.assistant.get("sources"), expected_sources)

    def test_every_look_stores_the_opinion_link_only_for_the_passage_with_a_path(self) -> None:
        cases = json.loads(_ANSWER_LOOKS.with_name("source-escapes.json").read_text(encoding="utf-8"))
        linked, plain = cases["opinion-link"], cases["opinion-null"]
        # The page groups sources by chunk id, so give the second passage its own id.
        second = plain["passage"] | {"number": 2, "chunk_id": "ab" * 32, "name": "Fictitious Source [2]"}
        group = _Group(
            events.encode("passage", linked["passage"]) + events.encode("passage", second)
            + events.phase("retrieve", {}, line=_RETRIEVE)
            + events.answer("Fictitious answer.", "complete", {}),
        )
        for look in _LOOKS:
            with self.subTest(look=look):
                self._set_look(look)
                turn = self._play(group)
                sources = turn.assistant.get("sources")
                assert isinstance(sources, list)
                first_source, second_source = sources
                self.assertEqual(set(first_source["source"]), {"name"})
                self.assertEqual(first_source["document"], linked["document"])
                self.assertEqual(second_source["document"], plain["document"])

    def test_treatment_panel_stores_three_documents_under_one_source(self) -> None:
        chunk, name, citation, document, bare_citation, badges = _PASSAGES[0]
        panel: events.TreatmentPanelPayload = {
            "heading": "Fictitious treatment signals",
            "paragraphs": ["Fictitious citing opinion count.", "Fictitious treatment finding."],
        }
        passage = events.passage(
            1, chunk, 1, name=name, citation=citation, document=document, payload=_passage_payload(chunk),
            bare_citation=bare_citation, badges=badges, writing_label=None,
            risk_state="negative", risk_parenthetical=_RISK_PARENTHETICAL, treatment_panel=panel,
        )
        text = _SUPPORTED + "."
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{
                "offset": len(_SUPPORTED), "passage": 1, "before": " ", "text": citation,
                "form": "full", "bare_text": bare_citation, "unpinciteable_line": None,
                "pages": None, "pincite": "none", "full_bare_text": bare_citation,
            }],
            "quotations": [], "reason": None,
        }
        turn = self._play(
            _Group(passage + events.phase("retrieve", {}, line="Searched the fictitious collection · 1 passage"), "statusHistory"),
            _Group(events.phase("generate", 1, line="Writing the answer from 1 passage")
                   + events.answer(text, "complete", {}, sentences=(span,))),
        )
        chips, = turn.checkpoints
        self.assertEqual(chips.get("content"), "")
        expected_sources = [{
            "source": {"name": name.replace(" ", "\u00a0").replace("-", "\u2011")},
            "document": [
                f"**Citation**\n\n{bare_citation}\n\n*{_TREATMENT_NOTES}*",
                f"**Passage**\n\n{document}",
                "**Fictitious treatment signals**\n\nFictitious citing opinion count.\n\nFictitious treatment finding.",
            ],
            "metadata": [{"source": chunk}, {**_passage_payload(chunk), "source": chunk}, {"source": chunk}],
        }]
        self.assertEqual(chips.get("sources"), expected_sources)
        self.assertEqual(turn.assistant.get("sources"), expected_sources)
        self._assert_answer(turn, f"{_SUPPORTED} {citation}.")

    def test_status_history_leaves_retrieval_last_and_done(self) -> None:
        turn = self._research_turn()
        self.assertEqual(turn.assistant.get("statusHistory"), [
            {"description": _RETRIEVE, "done": False},
            {"description": _GENERATE, "done": False},
            {"description": _REPAIR, "done": False},
            {"description": _RETRIEVE, "done": True},
        ])

    def test_lean_status_history_ends_with_removals_and_the_count(self) -> None:
        self._set_look("lean")
        for name in ("removed-single", "removed-runs"):
            with self.subTest(case=name):
                case = self.answer_looks[name]
                passages, answer = case["passages"], case["answer"]
                assert isinstance(passages, list) and isinstance(answer, dict)
                removals, = (part for part in answer["parts"] if part["kind"] == "removals")
                count = sum(reason["count"] for reason in removals["reasons"])
                piece = "1 sentence removed" if count == 1 else f"{count} sentences removed"
                closing = statusline._PIECE_SEPARATOR.join((_FIXTURE_RETRIEVE % len(passages), piece))
                turn = self._play(_fixture_group(case))
                self._assert_answer(turn, _fixture_text(case, "lean", "stored"))
                history = turn.assistant.get("statusHistory")
                assert isinstance(history, list)
                self.assertEqual(history[-2:], [
                    {"description": removals["text"], "done": True},
                    {"description": closing, "done": True},
                ])

    def test_held_text_preserves_the_placeholder_and_marks_analysis(self) -> None:
        _, held = self._research_turn().checkpoints
        self.assertEqual(held.get("content"), _MARKED_PREVIEW)
        self.assertFalse(held.get("output"))

    def test_shared_box_grows_in_stored_content_at_each_checkpoint(self) -> None:
        self._set_look("cards")
        case = json.loads(_ANSWER_LOOKS.with_name("answer-drawings.json").read_text(encoding="utf-8"))["shared-box"]
        first, second = case["texts"]
        first_drawing, second_drawing = case["cards"]["streamed"]
        turn = self._play(
            _Group(
                b"".join(events.encode("passage", passage) for passage in case["passages"])
                + events.phase("retrieve", {}, line="Searched the fictitious collection · 1 passage")
                + events.phase("generate", 1, line="Writing the answer from 1 passage")
                + events.encode("text", first),
                "content", first_drawing,
            ),
            _Group(events.encode("text", second), "content", second_drawing),
            _Group(events.encode("answer", case["answer"])),
        )
        held, grown = turn.checkpoints
        self.assertEqual(held.get("content"), first_drawing)
        self.assertEqual(grown.get("content"), second_drawing)
        self.assertEqual(second_drawing.count(":::source{"), 1)
        self.assertIn(first["text"], second_drawing)
        self.assertIn(second["text"].strip(), second_drawing)
        self._assert_answer(turn, _fixture_text(case, "cards", "stored"))

    def test_final_answer_replaces_held_text_in_content_and_output(self) -> None:
        turn = self._research_turn()
        self._assert_answer(turn, _MARKED_FINAL)
        content = turn.assistant["content"]
        assert isinstance(content, str)
        self.assertNotIn(notice.VERIFYING_PLACEHOLDER, content)
        self.assertNotIn(_CUT_SHORT, content)
        self.assertNotIn(_REMOVALS, content)

    def test_managed_new_chats_keep_the_first_letter_in_content_and_output(self) -> None:
        text = "The fictitious harbor stayed open."
        first = text[:1]
        source = "Fictitious Harbor"
        citation = f"{source} [1]"
        chunk = "fictitious-harbor"
        passage = events.passage(
            1, chunk, 1, name=citation, citation=citation, document=text,
            payload=_passage_payload(chunk), bare_citation=source,
        )
        span: events.SentencePayload = {
            "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{
                "offset": len(text) - 1, "passage": 1, "before": " ", "text": citation,
                "form": "full", "bare_text": source, "unpinciteable_line": None,
                "pages": None, "pincite": "none", "full_bare_text": source,
            }],
            "quotations": [], "reason": None,
        }
        card_header = f':::source{{subject="{source}"}}\n'
        opening_prose = {"inline": f"{first} {citation}", "cards": f"{first}[1]"}
        whole_prose = {"inline": f"{text[:-1]} {citation}.", "cards": f"{text}[1]"}
        opening_drawings = {"inline": opening_prose["inline"], "cards": f"{card_header}{opening_prose['cards']}\n:::"}
        whole_drawings = {"inline": whole_prose["inline"], "cards": f"{card_header}{whole_prose['cards']}\n:::"}
        finished = {
            "inline": whole_drawings["inline"],
            "cards": whole_drawings["cards"] + (
                f"\n\n| Source | Citation | Notes |\n| --- | --- | --- |\n| [1] | {source} | Published |"
            ),
        }

        for look in ("inline", "cards"):
            self._set_look(look)
            for split in (True, False):
                with self.subTest(look=look, split=split):
                    drawing = opening_drawings[look] if split else whole_drawings[look]
                    prose = opening_prose[look] if split else whole_prose[look]
                    opening = drawing.index(prose)
                    groups = _opening_groups(passage, text, span, split=split, drawing=drawing)
                    ids_before = owuiturn.chat_ids(self.client)
                    listed_model = owuiturn.require_listed_model(
                        self.client, LEGAL_PIPE_ID, rendered_dir=self.stack.directory,
                    )
                    if isinstance(listed_model, Problem):
                        self.fail(f"{listed_model.problem} {listed_model.fix}")
                    user_id, assistant_id = str(uuid4()), str(uuid4())
                    expected: dict[str, object] = {
                        "email": self.account.email, "user_id": self.account.id, "chat_id": None,
                        "message_id": assistant_id, "parent_message_id": None, "kb_ids": None, "file_ids": None,
                        "history": [], "message": _PROMPT, "form_request": None,
                    }
                    name, gates = self._stage_script(groups, expected)
                    verdict = self.stack.turn_verdicts / f"{name}.json"
                    try:
                        with ThreadPoolExecutor(max_workers=1) as worker:
                            pending = worker.submit(
                                owuiturn.managed_turn, self.client, listed_model=listed_model, prompt=_PROMPT,
                                user_id=user_id, assistant_id=assistant_id, timestamp=int(time.time()),
                            )
                            try:
                                # The stub publishes the assigned id before sending any gated text.
                                deadline = time.monotonic() + _CHECKPOINT_SECONDS
                                while not verdict.is_file() and time.monotonic() < deadline:
                                    if pending.done():
                                        self.fail(f"Managed turn ended before the stub verdict: {pending.result()}")
                                    time.sleep(_POLL_INTERVAL)
                                self.assertTrue(verdict.is_file(), "The stub did not write a verdict for this turn.")
                                verdicts = json.loads(verdict.read_text(encoding="utf-8"))
                                chat_id, = verdicts["received_chat_id"]
                                self.assertIsInstance(chat_id, str)
                                self.assertTrue(chat_id)
                                self.assertNotIn(chat_id, ids_before)
                                self.assertEqual(verdicts, {
                                    "email": True, "user_id": True, "message_id": True,
                                    "parent_message_id": True, "history": True, "kb_ids": True, "file_ids": True,
                                    "received_chat_id": [chat_id], "message": True, "form_request": True,
                                })
                                for gate, group in zip(gates, groups, strict=True):
                                    gate.touch()
                                    if group.checkpoint is not None:
                                        held = self._checkpoint(chat_id, assistant_id, group.checkpoint, group.expected_value)
                                        content = held["content"]
                                        assert isinstance(content, str)
                                        self.assertEqual(content, drawing)
                                        self.assertEqual(content[opening:opening + 1], first)
                                self.assertIsNone(pending.result())
                            finally:
                                for gate in gates:
                                    if not gate.exists():
                                        gate.touch()

                        found = owuiturn.find_turn_chat(
                            self.client, ids_before=ids_before, user_id=user_id, assistant_id=assistant_id,
                        )
                        self.assertEqual(found.chat_id, chat_id, found.problem)
                        self.assertIsNone(found.problem)
                        self.assertEqual(found.candidates, 1)
                        stored = found.stored
                        assert stored is not None and stored.assistant is not None and stored.user is not None
                        self.assertIsNone(stored.problem)
                        self.assertEqual(stored.user.get("content"), _PROMPT)
                        self.assertEqual(stored.assistant.get("model"), LEGAL_PIPE_ID)
                        self._assert_stored_answer(stored.assistant, finished[look])
                        opening = finished[look].index(whole_prose[look])
                        content = stored.assistant["content"]
                        output = stored.assistant["output"]
                        assert isinstance(content, str) and isinstance(output, list)
                        item, = output
                        output_text = "".join(part["text"] for part in item["content"])
                        self.assertEqual(content[opening:opening + 1], first)
                        self.assertEqual(output_text[opening:opening + 1], first)
                    finally:
                        # Identify our own chat by both message ids even after a refused turn.
                        own = owuiturn.find_turn_chat(
                            self.client, ids_before=ids_before, user_id=user_id, assistant_id=assistant_id,
                        )
                        if own.chat_id is not None:
                            self.assertIsNone(owuiturn.delete_chat(self.client, own.chat_id), "Legal contract chat cleanup failed")
                    self.assertEqual(owuiturn.chat_ids(self.client), ids_before)

    def test_caller_headers_and_message_id_match_the_signed_in_admin(self) -> None:
        turn = self._research_turn()
        self.assertEqual(turn.verdicts, dict.fromkeys((
            "email", "user_id", "chat_id", "message_id", "parent_message_id", "kb_ids", "file_ids", "history",
            "message", "form_request",
        ), True))

    def _use_eval_identity(self) -> None:
        account, = (user for user in self.client.users_all() if user.email == EVAL_IDENTITY.email)
        self.assertEqual(account.role, "user")
        group, = (group for group in self.client.groups() if group.name == SERVICE_GROUP)
        self.assertIn(account.id, self.client.group_members(group.id))
        token = owuiturn.signin(
            manifest_contract.client_factory, EVAL_IDENTITY.email, self.stack.passwords["gideon_eval_password"],
        )
        self.client = manifest_contract.client_factory(token=token)
        self.account = account

    def test_evaluation_identity_runs_legal_through_its_service_group_grant(self) -> None:
        self._use_eval_identity()
        answer = "Fictitious answer for the evaluation identity."
        turn = self._play(_Group(events.answer(answer, "complete", {})))
        self._assert_answer(turn, answer)

    def test_evaluation_identity_runs_legal_in_a_managed_new_chat(self) -> None:
        self._use_eval_identity()
        reference = self._research_turn().assistant
        sources = reference.get("sources")
        status_history = reference.get("statusHistory")
        self.assertTrue(sources)
        self.assertTrue(status_history)

        ids_before = owuiturn.chat_ids(self.client)
        self.assertIn(self.chat[0], ids_before)
        listed_model = owuiturn.require_listed_model(
            self.client, LEGAL_PIPE_ID, rendered_dir=self.stack.directory,
        )
        if isinstance(listed_model, Problem):
            self.fail(f"{listed_model.problem} {listed_model.fix}")

        user_id, assistant_id = str(uuid4()), str(uuid4())
        expected: dict[str, object] = {
            "email": self.account.email, "user_id": self.account.id, "chat_id": None,
            "message_id": assistant_id, "parent_message_id": None, "kb_ids": None, "file_ids": None, "history": [],
            "message": _PROMPT, "form_request": None,
        }
        name, gates = self._stage_script(self._research_groups(), expected)
        for gate in gates:
            gate.touch()
        send_problem = owuiturn.managed_turn(
            self.client, listed_model=listed_model, prompt=_PROMPT, user_id=user_id,
            assistant_id=assistant_id, timestamp=int(time.time()),
        )
        found = owuiturn.find_turn_chat(
            self.client, ids_before=ids_before, user_id=user_id, assistant_id=assistant_id,
        )
        chat_id = found.chat_id
        if chat_id is None:
            refusal = found.refusal()
            detail = f"{refusal.problem} {refusal.fix}"
            if send_problem is not None:
                detail += f"\n{send_problem.problem} {send_problem.fix}"
            self.fail(detail)

        try:
            self.assertIsNone(send_problem)
            self.assertIsNone(found.problem)
            self.assertEqual(found.candidates, 1)
            stored = found.stored
            assert stored is not None
            assert stored.assistant is not None and stored.user is not None, stored.problem
            self.assertEqual(stored.user.get("content"), _PROMPT)
            self.assertEqual(stored.assistant.get("model"), LEGAL_PIPE_ID)
            self.assertIsNone(stored.problem)
            self._assert_stored_answer(stored.assistant, _MARKED_FINAL)
            self.assertEqual(stored.assistant.get("sources"), sources)
            self.assertEqual(stored.assistant.get("statusHistory"), status_history)
            verdict = self.stack.turn_verdicts / f"{name}.json"
            self.assertTrue(verdict.is_file(), "The stub did not write a verdict for this turn.")
            self.assertEqual(json.loads(verdict.read_text(encoding="utf-8")), {
                "email": True, "user_id": True, "message_id": True, "parent_message_id": True, "history": True,
                "kb_ids": True, "file_ids": True, "received_chat_id": [chat_id],
                "message": True, "form_request": True,
            })

            history = owuiturn.chat_history(self.client, chat_id, assistant_id)
            self.assertEqual(history, [
                {"role": "user", "content": _PROMPT}, {"role": "assistant", "content": _MARKED_FINAL},
            ])
            listed_model = owuiturn.require_listed_model(
                self.client, LEGAL_PIPE_ID, rendered_dir=self.stack.directory,
            )
            if isinstance(listed_model, Problem):
                self.fail(f"{listed_model.problem} {listed_model.fix}")
            next_user_id, next_assistant_id = str(uuid4()), str(uuid4())
            expected = {
                "email": self.account.email, "user_id": self.account.id, "chat_id": chat_id,
                "message_id": next_assistant_id, "parent_message_id": assistant_id, "kb_ids": None, "file_ids": None,
                "message": _FOLLOW_UP, "form_request": None,
                "history": [{"role": "user", "text": _PROMPT}, {"role": "assistant", "text": _MARKED_HISTORY}],
            }
            answer = "Fictitious answer to the managed follow-up."
            name, gates = self._stage_script((_Group(events.answer(answer, "complete", {})),), expected)
            for gate in gates:
                gate.touch()
            send_problem = owuiturn.managed_turn(
                self.client, listed_model=listed_model, prompt=_FOLLOW_UP, user_id=next_user_id,
                assistant_id=next_assistant_id, timestamp=int(time.time()), chat_id=chat_id,
                parent_message_id=assistant_id, history_messages=history,
            )
            self.assertIsNone(send_problem)
            followed = owuiturn.read_turn_chat(
                self.client, chat_id, user_id=next_user_id, assistant_id=next_assistant_id,
            )
            self.assertEqual(followed.chat_id, chat_id, followed.problem)
            self.assertIsNone(followed.problem)
            stored = followed.stored
            assert stored is not None and stored.assistant is not None and stored.user is not None
            self.assertIsNone(stored.problem)
            self.assertEqual(stored.user.get("content"), _FOLLOW_UP)
            self.assertEqual(stored.assistant.get("model"), LEGAL_PIPE_ID)
            self._assert_stored_answer(stored.assistant, answer)
            self.assertEqual(stored.assistant.get("parentId"), next_user_id)
            self.assertEqual(stored.user.get("parentId"), assistant_id)
            verdict = self.stack.turn_verdicts / f"{name}.json"
            self.assertTrue(verdict.is_file(), "The stub did not write a verdict for the follow-up.")
            self.assertEqual(json.loads(verdict.read_text(encoding="utf-8")), dict.fromkeys(expected, True))

            messages = owuiturn.candidate_messages(self.client, chat_id)
            assert messages is not None
            chain = (user_id, assistant_id, next_user_id, next_assistant_id)
            self.assertEqual(set(messages), set(chain))
            for message_id, parent_id in zip(chain, (None, *chain[:-1]), strict=True):
                message = messages[message_id]
                assert isinstance(message, Mapping)
                self.assertEqual(message.get("parentId"), parent_id)
            self.assertEqual(owuiturn.chat_ids(self.client), ids_before | {chat_id})
        finally:
            self.assertIsNone(owuiturn.delete_chat(self.client, chat_id), "Legal contract chat cleanup failed")
        self.assertEqual(owuiturn.chat_ids(self.client), ids_before)

    def _delete_file(self, reader: owui.Client, file_id: str) -> None:
        deleted = reader.request("DELETE", f"/api/v1/files/{quote(file_id, safe='')}")
        self.assertEqual(deleted.status, 200, "File deletion was refused.")

    def _composer_upload(self) -> tuple[str, dict[str, object]]:
        filename = f"fictitious-{uuid4().hex}.txt"
        contents = b"The fictitious record mentions a blue hat."
        reader, uploaded = self._upload_to_frontend(
            filename, "text/plain", contents, reply={"status": 200, "text": contents.decode()},
        )
        self.assertEqual(uploaded.status, 200)
        assert isinstance(uploaded.body, dict)
        file_id = uploaded.body["id"]
        assert isinstance(file_id, str) and file_id

        self.addCleanup(self._delete_file, reader, file_id)
        data = self._processed_file(reader, uploaded)
        self.assertEqual(data["status"], "completed")
        meta = uploaded.body["meta"]
        return file_id, {
            "type": "file", "id": file_id, "url": file_id, "name": filename, "status": "uploaded",
            "error": "", "itemId": str(uuid4()), "size": meta["size"], "content_type": meta["content_type"],
            "file": {**uploaded.body, "data": {"status": data["status"]}},
        }

    def test_composer_upload_sends_its_id_without_a_knowledge_base(self) -> None:
        file_id, file = self._composer_upload()
        answer = "Fictitious answer about the upload."
        turn = self._play(_Group(events.answer(answer, "complete", {})), files=[file], file_ids=[file_id])
        self._assert_answer(turn, answer)

    def test_repeated_file_with_different_fields_sends_its_id_once(self) -> None:
        file_id, file = self._composer_upload()
        files = [file, {**file, "itemId": str(uuid4()), "context": "full"}]
        answer = "Fictitious answer about the repeated upload."
        turn = self._play(_Group(events.answer(answer, "complete", {})), files=files, file_ids=[file_id])
        self._assert_answer(turn, answer)

    def test_file_ids_follow_each_turns_resubmitted_list(self) -> None:
        file_id, file = self._composer_upload()
        answer = "Fictitious answer about the chat."
        group = _Group(events.answer(answer, "complete", {}))
        history: list[dict[str, str]] = []
        parent_id = None
        for files in ([file], [file], None):
            prompt = _PROMPT if parent_id is None else _FOLLOW_UP
            turn = self._play(
                group, prompt=prompt, parent_id=parent_id, history=history,
                files=files, file_ids=[file_id] if files else None,
            )
            self._assert_answer(turn, answer)
            parent_id = turn.assistant_id
            history.extend(({"role": "user", "text": prompt}, {"role": "assistant", "text": answer}))

    def test_knowledge_base_ids_follow_each_turns_files_list(self) -> None:
        created = self.client.request("POST", "/api/v1/knowledge/create", {
            "name": f"Fictitious Legal archive {uuid4().hex}",
            "description": "Fictitious records for the Legal Pipe contract.",
            "access_grants": [],
        })
        self.assertEqual(created.status, 200)
        assert isinstance(created.body, dict)
        kb_id = created.body["id"]
        assert isinstance(kb_id, str) and kb_id
        try:
            base = {**created.body, "type": "collection", "status": "processed"}
            file_id, file = self._composer_upload()
            answer = "Fictitious answer about the archive."
            group = _Group(events.answer(answer, "complete", {}))
            history: list[dict[str, str]] = []
            parent_id = None
            for files in ([base], [base, file], [base, base], [base], None):
                with self.subTest(entries=None if files is None else [entry["type"] for entry in files]):
                    prompt = _PROMPT if parent_id is None else _FOLLOW_UP
                    turn = self._play(
                        group, prompt=prompt, parent_id=parent_id, history=history,
                        files=files, kb_ids=[kb_id] if files else None,
                        file_ids=[file_id] if files and file in files else None,
                    )
                    self._assert_answer(turn, answer)
                    parent_id = turn.assistant_id
                    history.extend(({"role": "user", "text": prompt}, {"role": "assistant", "text": answer}))
        finally:
            deleted = self.client.request("DELETE", f"/api/v1/knowledge/{quote(kb_id, safe='')}/delete")
            self.assertEqual(deleted.status, 200, "Knowledge deletion was refused.")

    def _turn_posts(self) -> int:
        logs = self.stack.compose("logs", "--no-color", "--no-log-prefix", "stub")
        self.assertEqual(logs.returncode, 0, "Could not read the stub request log.")
        return sum(line.startswith("POST /turn ") for line in logs.stdout.splitlines())

    def _refused_before_the_service(
        self, files: list[dict[str, object]], detail: str, *, session_id: str | None = None,
    ) -> None:
        """Post a new-chat turn the Pipe must refuse, and require the stored error and no stub verdict."""

        chat_id, ids_before = self.chat
        user_id, assistant_id = str(uuid4()), str(uuid4())
        request = {
            "model": LEGAL_PIPE_ID, "stream": True, "chat_id": chat_id,
            "id": assistant_id, "parent_id": None, "messages": [{"role": "user", "content": _PROMPT}],
            "files": files,
            "user_message": {
                "id": user_id, "role": "user", "content": _PROMPT, "parentId": None,
                "childrenIds": [assistant_id], "timestamp": int(time.time()), "models": [LEGAL_PIPE_ID],
            },
        }
        if session_id is not None:
            request["session_id"] = session_id
        before = self._turn_posts()
        name, gates = self._stage_script((_Group(events.answer("Fictitious answer.", "complete", {})),), {
            "email": self.account.email, "user_id": self.account.id, "chat_id": chat_id,
            "message_id": assistant_id, "parent_message_id": None, "kb_ids": None, "file_ids": None, "history": [],
        })
        try:
            for gate in gates:
                gate.touch()
            response = self.client.request("POST", owuiturn.COMPLETIONS_PATH, request)
            self.assertEqual(response.status, 200)
            if session_id is not None:
                self._checkpoint(chat_id, assistant_id, "error", running=False)
            found = owuiturn.find_turn_chat(
                self.client, ids_before=ids_before, user_id=user_id, assistant_id=assistant_id,
            )
            self.assertEqual(found.chat_id, chat_id, found.problem)
            stored = found.stored
            assert stored is not None and stored.assistant is not None
            self.assertEqual(stored.assistant.get("error"), {"content": {"detail": detail}})
            self.assertFalse(stored.assistant.get("content"))
            self.assertFalse(stored.assistant.get("output"))
            self.assertFalse((self.stack.turn_verdicts / f"{name}.json").exists())
            self.assertEqual(self._turn_posts(), before)
        finally:
            (self.stack.turn_scripts / "next.json").unlink(missing_ok=True)

    def test_collection_without_an_id_stores_the_error_before_calling_the_service(self) -> None:
        chat_id, ids_before = self.chat
        user_id, assistant_id = str(uuid4()), str(uuid4())
        request = {
            "model": LEGAL_PIPE_ID, "stream": True, "chat_id": chat_id,
            "id": assistant_id, "parent_id": None, "messages": [{"role": "user", "content": _PROMPT}],
            "files": [{"type": "collection", "status": "processed"}],
            "user_message": {
                "id": user_id, "role": "user", "content": _PROMPT, "parentId": None,
                "childrenIds": [assistant_id], "timestamp": int(time.time()), "models": [LEGAL_PIPE_ID],
            },
        }
        name, gates = self._stage_script((_Group(events.answer("Fictitious answer.", "complete", {})),), {
            "email": self.account.email, "user_id": self.account.id, "chat_id": chat_id,
            "message_id": assistant_id, "parent_message_id": None, "kb_ids": None, "file_ids": None, "history": [],
        })
        try:
            for gate in gates:
                gate.touch()
            response = self.client.request("POST", owuiturn.COMPLETIONS_PATH, request)
            self.assertEqual(response.status, 200)
            found = owuiturn.find_turn_chat(
                self.client, ids_before=ids_before, user_id=user_id, assistant_id=assistant_id,
            )
            self.assertEqual(found.chat_id, chat_id, found.problem)
            stored = found.stored
            assert stored is not None and stored.assistant is not None
            self.assertEqual(stored.assistant.get("error"), {
                "content": {"detail": "An attached matter could not be found. Attach it again."},
            })
            self.assertFalse((self.stack.turn_verdicts / f"{name}.json").exists())
        finally:
            (self.stack.turn_scripts / "next.json").unlink(missing_ok=True)

    def test_file_without_an_id_stores_the_error_before_calling_the_service(self) -> None:
        _, file = self._composer_upload()
        del file["id"]
        self._refused_before_the_service([file], "An attached file could not be found. Attach it again.")

    def _check_file_context(self, enabled: bool) -> None:
        # Listing the models refreshes the frontend's per-process chat cache.
        _, legal = self._assert_live_model_listing(self.client, [GENERAL_MODEL_ID, LEGAL_PIPE_ID])
        self.assertIs(legal["info"]["meta"]["capabilities"]["file_context"], enabled)

    @contextmanager
    def _file_context_enabled(self) -> Iterator[None]:
        legal = self._base_models(self.client)[LEGAL_PIPE_ID]
        edited = {
            field: legal[field]
            for field in ("id", "base_model_id", "name", "params", "access_grants", "is_active")
        }
        meta = legal["meta"]
        edited["meta"] = {**meta, "capabilities": {**meta["capabilities"], "file_context": True}}
        try:
            changed = self.client.request("POST", "/api/v1/models/model/update", edited)
            self.assertEqual(changed.status, 200)
            self._check_file_context(True)
            yield
        finally:
            report = owui.bootstrap(
                manifest_contract.ContractHost(), manifest_contract.client_factory, self.manifest(),
                rendered_dir=self.stack.directory,
            )
            self.assertTrue(report.ok, report.problem)
            self._check_file_context(False)

    def _refuse_planted_text(self, *, session_id: str | None = None) -> None:
        files: list[dict[str, object]] = [{
            "type": "text", "id": "planted", "name": "planted.txt", "context": "full",
            "content": "The fictitious witness carried a red umbrella.",
        }]
        with self._file_context_enabled():
            self._refused_before_the_service(files, _CONTEXT_ERROR, session_id=session_id)

    def test_injected_text_is_refused_before_retrieval(self) -> None:
        self._refuse_planted_text()

    def test_browser_turn_with_injected_text_is_refused_before_retrieval(self) -> None:
        self._refuse_planted_text(session_id=str(uuid4()))

    def test_injected_file_with_empty_text_is_refused_before_retrieval(self) -> None:
        boundary = uuid4().hex
        body = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="pending.txt"\r\n'
            "Content-Type: text/plain\r\n\r\nFictitious pending record.\r\n"
            f"--{boundary}--\r\n"
        ).encode("ascii")
        connection = http.client.HTTPConnection("127.0.0.1", manifest_contract.PORT, timeout=15)
        try:
            connection.request("POST", "/api/v1/files/?process=false", body=body, headers={
                "Authorization": f"Bearer {self.admin_token()}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            })
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            uploaded = json.loads(response.read())
        finally:
            connection.close()
        file_id = uploaded["id"]
        assert isinstance(file_id, str) and file_id
        self.addCleanup(self._delete_file, self.client, file_id)
        self.assertFalse(uploaded["data"].get("content"))
        with self._file_context_enabled():
            self._refused_before_the_service(
                [{"type": "file", "id": file_id, "name": "pending.txt", "context": "full"}], _CONTEXT_ERROR,
            )

    def test_file_context_enabled_without_files_reaches_the_service(self) -> None:
        with self._file_context_enabled():
            self._assert_answer(self._research_turn(), _MARKED_FINAL)

    def test_turn_without_files_reaches_the_service_after_file_context_is_restored(self) -> None:
        with self._file_context_enabled():
            pass
        self._set_look("inline")
        self._assert_answer(self._research_turn(), _MARKED_FINAL)

    def test_failure_and_http_refusal_store_errors_and_stay_out_of_history(self) -> None:
        failure = TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")
        refused = TurnFailure(State.CALLER_NOT_ADMITTED)
        failed_turn = self._play(_Group(events.failure(failure)))
        self._assert_stream_error(failed_turn, failure)
        first_question = {"role": "user", "text": _PROMPT}
        refused_turn = self._play(
            prompt=_FOLLOW_UP, parent_id=failed_turn.assistant_id, history=(first_question,), refusal=refused,
        )
        self._assert_stream_error(refused_turn, refused)
        answer = "Fictitious follow-up answer."
        third = self._play(
            _Group(events.answer(answer, "complete", {})),
            prompt="What is in the fictitious third record?", parent_id=refused_turn.assistant_id,
            history=(first_question, {"role": "user", "text": _FOLLOW_UP}),
        )
        self.assertIs(third.verdicts["history"], True)
        self._assert_answer(third, answer)

    def test_cut_short_stream_keeps_the_prefix_and_stores_an_error(self) -> None:
        first = "Fictitious held paragraph. "
        second = f"{notice.VERIFYING_PLACEHOLDER}\n\n"
        turn = self._play(_Group(events.text(first) + events.text(second)))
        error = turn.assistant.get("error")
        assert isinstance(error, dict) and isinstance(error.get("content"), dict)
        self.assertIsInstance(error["content"].get("detail"), str)
        self.assertTrue(error["content"]["detail"])
        self.assertEqual(turn.assistant.get("content"), first + second)
        self.assertEqual(turn.assistant.get("output"), [])
        # The frontend can close the stream and still record an unsuccessful turn.
        self.assertIsNotNone(turn.problem)

    def test_nonstreamed_refusal_returns_an_error_and_stores_no_answer(self) -> None:
        refused = TurnFailure(State.CALLER_NOT_ADMITTED)
        turn = self._play(refusal=refused, streamed=False)
        detail = refused.to_body()["error"]["message"]
        self.assertEqual(turn.response.body, {"error": {"detail": detail}})
        self.assertEqual(turn.assistant.get("error"), {"content": detail})
        self.assertEqual(turn.assistant.get("content"), "")
        self.assertFalse(turn.assistant.get("output"))

    def test_follow_up_replays_label_without_underline_or_system_message(self) -> None:
        first = self._research_turn()
        self._assert_answer(first, _MARKED_FINAL)
        answer = "Fictitious answer to the follow-up."
        second = self._play(
            _Group(events.answer(answer, "complete", {})), prompt=_FOLLOW_UP,
            parent_id=first.assistant_id, system="Fictitious system instruction.",
            history=({"role": "user", "text": _PROMPT}, {"role": "assistant", "text": _MARKED_HISTORY}),
        )
        self.assertIs(second.verdicts["history"], True)
        self._assert_answer(second, answer)

    def test_abstention_stores_the_notice_without_sources(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example", "Eastern Court of Example"), "2099-09-07")
        text = notice.abstention_notice(corpus, ())
        line = "Searched the fictitious collection · 0 passages"
        turn = self._play(_Group(events.phase("retrieve", {}, line=line) + events.answer(text, "abstained", {})))
        self._assert_answer(turn, text)
        self.assertFalse(turn.assistant.get("sources"))

    def test_matter_sections_keep_their_notes_and_share_one_document_card(self) -> None:
        case = self.answer_looks["matter-document"]
        passages = case["passages"]
        assert isinstance(passages, list)
        body = passages[0]
        group = _fixture_group(case)
        for look in ("inline", "cards"):
            with self.subTest(look=look):
                self._set_look(look)
                turn = self._play(group)
                self._assert_answer(turn, _fixture_text(case, look, "stored"))
                sources = turn.assistant.get("sources")
                assert isinstance(sources, list)
                content = turn.assistant["content"]
                assert isinstance(content, str)
                for passage, source in zip(passages, sources, strict=True):
                    notes = _matter_notes(passage["payload"])
                    bare = passage["bare_citation"]
                    self.assertEqual(source["document"][0], f"**Citation**\n\n{bare}\n\n*{notes}*")
                    if look == "cards":
                        self.assertIn(f"| [{passage['number']}] | {bare} | {notes} |", content.splitlines())
                if look == "cards":
                    subject = body["name"].removesuffix(" [1]")
                    self.assertEqual(content.count(f':::source{{subject="{subject}"}}'), 1)
                    first_card = content.split("\n:::\n", 1)[0]
                    self.assertIn("[1]", first_card)
                    self.assertIn("[2]", first_card)

    def test_matter_facts_reach_the_stored_sources_and_notes_in_both_looks(self) -> None:
        case = self.answer_looks["matter-facts"]
        passages = case["passages"]
        assert isinstance(passages, list)
        group = _fixture_group(case)
        for look in ("inline", "cards"):
            with self.subTest(look=look):
                self._set_look(look)
                turn = self._play(group)
                self._assert_answer(turn, _fixture_text(case, look, "stored"))
                sources = turn.assistant.get("sources")
                content = turn.assistant["content"]
                assert isinstance(sources, list) and isinstance(content, str)
                shown: set[str] = set()
                for passage, source in zip(passages, sources, strict=True):
                    payload = passage["payload"]
                    notes = _matter_notes(payload)
                    bare = passage["bare_citation"]
                    block = source["document"][0]
                    self.assertEqual(block, f"**Citation**\n\n{bare}\n\n*{notes}*")
                    shown.update(block.split("\n\n")[-1].strip("*").split(", "))
                    metadata = source["metadata"][1]
                    for key in ("file_type", "source_facts"):
                        self.assertEqual(metadata[key], payload[key])
                    if look == "cards":
                        self.assertIn(f"| [{passage['number']}] | {bare} | {notes} |", content.splitlines())
                for fact in matterfacts.SOURCE_FACTS:
                    self.assertIn(fact.replace("_", " "), shown)

    def test_stored_answers_match_each_fixture_in_both_looks(self) -> None:
        for look in _LOOKS:
            self._set_look(look)
            for name, case in self.answer_looks.items():
                with self.subTest(case=name, look=look):
                    turn = self._play(_fixture_group(case))
                    self._assert_answer(turn, _fixture_text(case, look, "stored"))

    def _assert_history_after_switch(self, name: str, before: str, after: str) -> None:
        case = self.answer_looks[name]
        group = _fixture_group(case)
        self._set_look(before)
        first = self._play(group)
        self._assert_answer(first, _fixture_text(case, before, "stored"))

        self._set_look(after)
        followup = self._play(
            group, prompt=_FOLLOW_UP, parent_id=first.assistant_id,
            history=(
                {"role": "user", "text": _PROMPT},
                {"role": "assistant", "text": _fixture_text(case, before, "history")},
            ),
        )
        self.assertIs(followup.verdicts["history"], True)
        self._assert_answer(followup, _fixture_text(case, after, "stored"))

    def test_follow_up_reads_inline_history_after_switching_to_cards(self) -> None:
        for name in ("cited", "addresses"):
            with self.subTest(case=name):
                self._assert_history_after_switch(name, "inline", "cards")

    def test_follow_up_reads_cards_history_after_switching_to_inline(self) -> None:
        for name in ("cited", "addresses"):
            with self.subTest(case=name):
                self._assert_history_after_switch(name, "cards", "inline")

    def test_follow_up_reads_lean_history_after_switching_to_cards_or_inline(self) -> None:
        for after in ("cards", "inline"):
            for name in ("cited", "addresses", "labelled-writings"):
                with self.subTest(case=name, after=after):
                    self._assert_history_after_switch(name, "lean", after)

    def test_follow_up_reads_cards_or_inline_history_after_switching_to_lean(self) -> None:
        for before in ("cards", "inline"):
            for name in ("cited", "addresses", "labelled-writings"):
                with self.subTest(case=name, before=before):
                    self._assert_history_after_switch(name, before, "lean")

    def test_invalid_look_is_refused_and_the_saved_choice_stays(self) -> None:
        for look in _LOOKS:
            with self.subTest(look=look):
                self._set_look(look)
                response = self.client.request("POST", _LOOK_UPDATE_PATH, {"look": "fictitious-look"})
                self.assertEqual(response.status, 400, response.body)
                self.assertEqual(self._read_valves(), {"look": look})

    def _users_group_member(self, name: str) -> tuple[owui.User, owui.Client]:
        models = self.manifest()["models"]
        assert isinstance(models, list)
        legal, = (row for row in models if row["id"] == LEGAL_PIPE_ID)
        users_group, = (grant["group"] for grant in legal["access_grants"] if grant["group"] != SERVICE_GROUP)
        groups = {group.name: group for group in self.client.groups()}
        password = uuid4().hex
        user = self.client.add_user(name, f"{name}@example.invalid", password, "user")
        self.assertEqual(user.role, "user")
        self.client.add_group_users(groups[users_group].id, [user.id])
        self.assertIn(user.id, self.client.group_members(groups[users_group].id))
        self.assertNotIn(user.id, self.client.group_members(groups[SERVICE_GROUP].id))
        token = owuiturn.signin(manifest_contract.client_factory, user.email, password)
        return user, manifest_contract.client_factory(token=token)

    def test_legal_is_listed_for_a_users_group_member_in_both_looks(self) -> None:
        _, client = self._users_group_member("fictitious-legal-group-member")
        for look in _LOOKS:
            with self.subTest(look=look):
                self._set_look(look)
                self.assertIn(LEGAL_PIPE_ID, owui.list_live_model_ids(client))

    def test_managed_regeneration_keeps_the_saved_question_and_its_parent(self) -> None:
        # Seed an earlier exchange so dropping the history or the parent fails the contract.
        earlier_answer = "The fictitious log lists a blue hat."
        earlier = self._play(_Group(events.answer(earlier_answer, "complete", {})))
        self._assert_answer(earlier, earlier_answer)
        chat_id, _ = self.chat
        history = owuiturn.chat_history(self.client, chat_id, earlier.assistant_id)
        user_id, original_id = str(uuid4()), str(uuid4())
        revision_id = str(uuid4())
        for assistant_id, form_request, answer in (
            (original_id, None, "The fictitious log also lists a blue scarf."),
            (revision_id, "More Concise", "A blue scarf."),
        ):
            expected = {
                "email": self.account.email, "user_id": self.account.id, "chat_id": chat_id,
                "message_id": assistant_id, "parent_message_id": earlier.assistant_id, "kb_ids": None,
                "file_ids": None,
                "history": [{"role": "user", "text": _PROMPT}, {"role": "assistant", "text": earlier_answer}],
                "message": _FOLLOW_UP, "form_request": form_request,
            }
            listed_model = owuiturn.require_listed_model(
                self.client, LEGAL_PIPE_ID, rendered_dir=self.stack.directory,
            )
            if isinstance(listed_model, Problem):
                self.fail(f"{listed_model.problem} {listed_model.fix}")
            name, gates = self._stage_script((_Group(events.answer(answer, "complete", {})),), expected)
            for gate in gates:
                gate.touch()
            if form_request is None:
                send_problem = owuiturn.managed_turn(
                    self.client, listed_model=listed_model, prompt=_FOLLOW_UP, user_id=user_id,
                    assistant_id=assistant_id, timestamp=int(time.time()), chat_id=chat_id,
                    parent_message_id=earlier.assistant_id, history_messages=history,
                )
            else:
                send_problem = owuiturn.managed_regeneration(
                    self.client, listed_model=listed_model, chat_id=chat_id, user_id=user_id,
                    previous_assistant_id=original_id, assistant_id=assistant_id, regeneration_prompt=form_request,
                )
            self.assertIsNone(send_problem)
            verdict = self.stack.turn_verdicts / f"{name}.json"
            self.assertTrue(verdict.is_file(), "The stub did not write a verdict for this turn.")
            self.assertEqual(json.loads(verdict.read_text(encoding="utf-8")), dict.fromkeys(expected, True))

            found = owuiturn.read_turn_chat(
                self.client, chat_id, user_id=user_id, assistant_id=assistant_id,
            )
            self.assertIsNone(found.problem)
            stored = found.stored
            assert stored is not None and stored.assistant is not None and stored.user is not None
            self.assertIsNone(stored.problem)
            self.assertTrue(stored.user.get("content") == _FOLLOW_UP, "The stored question changed.")
            self.assertEqual(stored.user.get("parentId"), earlier.assistant_id)
            self.assertEqual(stored.assistant.get("parentId"), user_id)
            self._assert_stored_answer(stored.assistant, answer)

        messages = owuiturn.candidate_messages(self.client, chat_id)
        assert messages is not None
        question = messages[user_id]
        assert isinstance(question, Mapping)
        self.assertCountEqual(question["childrenIds"], [original_id, revision_id])

    def test_legal_refuses_another_users_chat_before_calling_the_pipe(self) -> None:
        answer = "Fictitious answer for the chat's owner."
        group = _Group(events.answer(answer, "complete", {}))
        with self._new_chat(owuiturn.chat_ids(self.client)) as chat_id:
            self.assertIn(chat_id, owuiturn.chat_ids(self.client))
            account, client = self._users_group_member("fictitious-legal-other-chat")
            self.assertIn(LEGAL_PIPE_ID, owui.list_live_model_ids(client))
            self.assertNotIn(chat_id, owuiturn.chat_ids(client))
            user_id, assistant_id = str(uuid4()), str(uuid4())
            request = {
                "model": LEGAL_PIPE_ID, "stream": True, "chat_id": chat_id,
                "id": assistant_id, "parent_id": None, "messages": [{"role": "user", "content": _PROMPT}],
                "user_message": {
                    "id": user_id, "role": "user", "content": _PROMPT, "parentId": None,
                    "childrenIds": [assistant_id], "timestamp": int(time.time()), "models": [LEGAL_PIPE_ID],
                },
            }
            name, gates = self._stage_script((group,), {
                "email": account.email, "user_id": account.id, "chat_id": chat_id,
                "message_id": assistant_id, "parent_message_id": None, "kb_ids": None, "file_ids": None, "history": [],
                "message": _PROMPT, "form_request": None,
            })
            try:
                for gate in gates:
                    gate.touch()
                response = client.request("POST", owuiturn.COMPLETIONS_PATH, request)
                self.assertEqual(response.status, 404)
                self.assertFalse((self.stack.turn_verdicts / f"{name}.json").exists())
            finally:
                (self.stack.turn_scripts / "next.json").unlink(missing_ok=True)

        self.client, self.account = client, account
        turn = self._play(group)
        self._assert_answer(turn, answer)

    def test_bootstrap_restores_the_manifest_functions_and_clears_the_saved_look(self) -> None:
        self.assertEqual(self._read_valves(), {"look": "inline"})
        manifest = self.manifest()
        report = owui.bootstrap(
            manifest_contract.ContractHost(), manifest_contract.client_factory, manifest,
            rendered_dir=self.stack.directory,
        )
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(self._read_valves(), {})
        self._assert_manifest_function_state(self.client)
        case = self.answer_looks["cited"]
        turn = self._play(_fixture_group(case))
        self._assert_answer(turn, _fixture_text(case, "lean", "stored"))


if __name__ == "__main__":
    unittest.main()
