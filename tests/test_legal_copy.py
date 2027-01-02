"""Hold the Legal Copy Action to the frontend loader and the recorded pastes."""

import ast
import asyncio
import inspect
import json
import os
import re
import sys
import unittest
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import AsyncMock, patch

import test_legal_pipe
from legal_pipe_loader import load_action
from test_turn_legs import turn_fixture

ACTION_PATH = Path(__file__).resolve().parent.parent / "compose/open-webui/functions/legal_copy.py"
ACTION = load_action(ACTION_PATH)
PIPE = test_legal_pipe.PIPE
_CLICKED_ID = "fictitious-clicked-answer"
_BLOB_LITERAL = re.compile(r'("text/(html|plain)": new Blob\(\[)("(?:[^"\\]|\\.)*")\]')


def _clicked_body(content: str) -> dict[str, object]:
    return {"id": _CLICKED_ID, "messages": [{"id": _CLICKED_ID, "content": content}]}


class FileRules(unittest.TestCase):
    def setUp(self) -> None:
        self.source = ACTION_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def test_imports_are_module_level_and_standard_library_only(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                roots = {(node.module or "").split(".")[0]}
            else:
                continue
            with self.subTest(line=node.lineno):
                self.assertIn(node, self.tree.body)
                self.assertLessEqual(roots, sys.stdlib_module_names)

    def test_action_uses_python_311_syntax(self) -> None:
        ast.parse(self.source, filename=str(ACTION_PATH), feature_version=(3, 11))

    def test_docstring_has_no_dependency_install_frontmatter(self) -> None:
        self.assertNotRegex(ast.get_docstring(self.tree) or "", r"(?im)^\s*requirements\s*:")

    def test_source_avoids_import_prefixes_the_frontend_rewrites(self) -> None:
        for prefix in ("from utils", "from apps", "from main", "from config"):
            with self.subTest(prefix=prefix):
                self.assertNotIn(prefix, self.source)

    def test_frontend_loads_one_action_with_the_reserved_parameters_and_no_valves(self) -> None:
        classes = [node.name for node in ast.walk(self.tree) if isinstance(node, ast.ClassDef)]
        self.assertEqual(classes.count("Action"), 1)
        self.assertTrue({"Pipe", "Filter"}.isdisjoint(classes))
        self.assertEqual(ACTION.__name__, "legal_copy")
        self.assertTrue(inspect.iscoroutinefunction(ACTION.Action.action))
        self.assertEqual(tuple(inspect.signature(ACTION.Action.action).parameters), (
            "self", "body", "__event_call__", "__event_emitter__",
        ))
        for owner in (ACTION, ACTION.Action, ACTION.Action()):
            self.assertFalse(hasattr(owner, "Valves"))

    def test_reader_marks_match_the_pipe_by_name(self) -> None:
        for name in (
            "_UNDERLINE_OPEN", "_UNDERLINE_CLOSE", "_CARD_OPEN", "_CARD_CLOSE", "_TABLE_HEADER",
            "_TABLE_DIVIDER", "_ALERT_OPEN", "_CAUTION", "_WARNING", "_NOTE", "_IMPORTANT", "_ALERT_MARKERS",
            "_WRITING_LABEL_MARK",
        ):
            with self.subTest(mark=name):
                self.assertEqual(getattr(ACTION, name), getattr(PIPE, name))
        for name in ("_CARD_SUBJECT", "_SOURCE_ROW"):
            with self.subTest(pattern=name):
                self.assertEqual(getattr(ACTION, name).pattern, getattr(PIPE, name).pattern)
        self.assertEqual(ACTION._LINK_SITE, PIPE._LINK_SITE)


class PasteMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: set[str] = set()
        self.attributes: list[tuple[str, list[tuple[str, str | None]]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag)
        if attrs:
            self.attributes.append((tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        self.tags.add(tag)


class PasteVersions(unittest.TestCase):
    def _assert_versions(self, stored: str, *, html: str, plain: str) -> None:
        blocks = ACTION._read_blocks(stored)
        self.assertEqual(ACTION._write_html(blocks), html)
        self.assertEqual(ACTION._write_plain(blocks), plain)

    def test_each_small_piece_pastes_as_exact_html_and_plain_text(self) -> None:
        pieces = turn_fixture("answer-pastes.json")["pieces"]
        for name, piece in pieces.items():
            with self.subTest(piece=name):
                self._assert_versions(piece["stored"], html=piece["html"], plain=piece["plain"])

    def test_copy_keeps_the_closed_card_subject_and_restores_the_body_and_citation_cell(self) -> None:
        for name, pair in turn_fixture("link-escapes.json").items():
            with self.subTest(site=name):
                subject, text = pair["escaped"], pair["text"]
                opener = f':::source{{subject="{subject}"}}'
                stored = (
                    f"{opener}\n{subject}\n:::\n\n"
                    "| Source | Citation | Notes |\n| --- | --- | --- |\n"
                    f"| [1] | {subject} [matter] | Matter document |"
                )
                blocks = ACTION._read_blocks(stored)
                self.assertEqual(ACTION._write_plain(blocks), f"{subject}. {text}\n\nSources\n[1] {text} [matter]. Matter document.")
                html = ACTION._write_html(blocks)
                self.assertIn(f"<b>{escape(subject)}.</b> {escape(text)}", html)
                self.assertIn(f"<td>{escape(text)} [matter]</td>", html)
                self.assertEqual(ACTION._write_plain(ACTION._read_blocks(opener)), text)

    def test_link_escape_pairs_read_back_as_typed(self) -> None:
        pairs = turn_fixture("link-escapes.json")
        for name, pair in pairs.items():
            with self.subTest(pair=name):
                self.assertEqual(ACTION._undo_link_escapes(pair["escaped"]), pair["text"])
                self.assertEqual(ACTION._write_plain(ACTION._read_blocks(pair["escaped"])), pair["text"])
        for name in ("https", "two-backslashes"):
            text = pairs[name]["text"]
            self.assertEqual(ACTION._undo_link_escapes(text), text)

    def test_every_stored_answer_matches_its_paste_in_both_looks(self) -> None:
        looks = turn_fixture("answer-looks.json")
        pastes = turn_fixture("answer-pastes.json")
        self.assertEqual(set(pastes) - {"pieces"}, set(looks))
        for name, case in looks.items():
            self.assertEqual(len(pastes[name]), 3, name)
            self.assertEqual(set(pastes[name]), set(test_legal_pipe.LOOKS), name)
            for look in test_legal_pipe.LOOKS:
                with self.subTest(case=name, look=look):
                    expected = pastes[name][look]
                    blocks = ACTION._read_blocks(case[look]["stored"])
                    versions = {"html": ACTION._write_html(blocks), "plain": ACTION._write_plain(blocks)}
                    self.assertEqual(versions, expected)
                    for character in ("\u00a0", "\u2011"):
                        self.assertNotIn(character, versions["plain"])
                        self.assertNotIn(character, versions["html"])

    def test_statutes_paste_in_both_looks_and_keep_separate_warnings_in_cards(self) -> None:
        case = turn_fixture("answer-looks.json")["statutes"]
        parts = {part["kind"]: part["text"] for part in case["answer"]["parts"]}
        paragraph = parts["statutes"]
        for look in test_legal_pipe.LOOKS:
            with self.subTest(look=look):
                blocks = ACTION._read_blocks(case[look]["stored"])
                plain, html = ACTION._write_plain(blocks), ACTION._write_html(blocks)
                self.assertEqual(plain.count(paragraph), 1)
                self.assertEqual(html.count(escape(paragraph)), 1)
                if look != "inline":
                    self.assertIn(f"Warning:\n    {parts['cut_short']}\n\nWarning:\n    {paragraph}\n\nSources", plain)
                    self.assertIn(
                        f"<p><b>Warning:</b> {escape(parts['cut_short'])}</p><p><b>Warning:</b> {escape(paragraph)}</p><table>",
                        html,
                    )
                else:
                    self.assertIn(f"{parts['reach']}\n\n{paragraph}\n\n{parts['footer']}", plain)

    def test_labelled_card_headers_survive_paste(self) -> None:
        name = "labelled-writings"
        case = turn_fixture("answer-looks.json")[name]
        expected = turn_fixture("answer-pastes.json")[name]["cards"]
        self._assert_versions(case["cards"]["stored"], html=expected["html"], plain=expected["plain"])
        parent = case["passages"][1]
        subject = f'{parent["name"].removesuffix(" [2]")} {parent["writing_label"]} [2].'
        self.assertIn(f"<b>{escape(subject)}</b>", expected["html"])
        self.assertIn(f"{subject} {parent['document']}[2]", expected["plain"])
        nameless = case["passages"][-1]
        self.assertIn(f"<b>{escape(nameless['bare_citation'])}.</b>", expected["html"])

    def test_stored_tags_attribute_quotes_and_addresses_stay_escaped_in_html(self) -> None:
        planted = "Fictitious <script>noop()</script> <img src=x onerror='noop()'> 'quote' javascript:noop()"
        escaped = escape(planted, quote=True)
        for name, stored, fragment in (
            ("text", planted, f"<p>{escaped}</p>"),
            ("card subject", PIPE._source_card(planted, "Fictitious prose."), f"<b>{escaped}.</b>"),
            ("alert", PIPE._alert(PIPE._NOTE, planted), f"<b>Note:</b> {escaped}"),
            ("table cell", "\n".join((
                PIPE._table_row(*PIPE._TABLE_HEADER), PIPE._TABLE_DIVIDER, PIPE._table_row("[1]", planted, ""),
            )), f"<td>{escaped}</td>"),
        ):
            with self.subTest(block=name):
                html = ACTION._write_html(ACTION._read_blocks(stored))
                self.assertIn(fragment, html)
                markup = PasteMarkup()
                markup.feed(html)
                markup.close()
                self.assertLessEqual(markup.tags, {
                    "div", "p", "b", "u", "br", "blockquote", "table", "thead", "tbody", "tr", "th", "td",
                })
                self.assertEqual(markup.attributes, [("div", [("style", "font-family: Calibri, sans-serif")])])


class CopyCalls(unittest.IsolatedAsyncioTestCase):
    async def _click(
        self, body: object, call: AsyncMock, kind: str, text: str, *, emitter: AsyncMock | None = None,
    ) -> None:
        emit = emitter if emitter is not None else AsyncMock()
        self.assertIsNone(await ACTION.Action().action(body, call, emit))
        emit.assert_awaited_once_with({"type": "notification", "data": {"type": kind, "content": text}})

    def _execute(self, call: AsyncMock) -> tuple[str, dict[str, str]]:
        call.assert_awaited_once()
        args = call.await_args
        assert args is not None
        event, = args.args
        self.assertEqual(event["type"], "execute")
        code = event["data"]["code"]
        assert isinstance(code, str)
        matches = _BLOB_LITERAL.findall(code)
        self.assertEqual([form for _, form, _ in matches], ["html", "plain"])
        return code, {form: literal for _, form, literal in matches}

    async def test_execute_inserts_both_versions_as_ascii_json_literals(self) -> None:
        piece = turn_fixture("answer-pastes.json")["pieces"]["inline"]
        call = AsyncMock(return_value="ok")
        await self._click(_clicked_body(piece["stored"]), call, "success", ACTION._COPIED)
        code, literals = self._execute(call)
        self.assertTrue(code.isascii())
        for form, literal in literals.items():
            with self.subTest(form=form):
                self.assertEqual(json.loads(literal), piece[form])
                self.assertEqual(literal, json.dumps(piece[form], ensure_ascii=True))
                self.assertEqual(code.count(literal), 1)
        self.assertNotIn("Fictitious", _BLOB_LITERAL.sub(r"\1", code))
        self.assertNotIn("//", code.rstrip().splitlines()[-1].strip())

    async def test_pipe_cards_stream_pastes_without_markers_or_table_separators(self) -> None:
        case = turn_fixture("answer-looks.json")["cited"]
        # The borrowed case never runs, so its own cleanups cannot restore the environment it clears.
        self.enterContext(patch.dict(os.environ))
        pipe_calls = test_legal_pipe.Calls()
        pipe_calls.setUp()
        stored, = await pipe_calls.invoke(*test_legal_pipe.answer_look_frames(case), look="cards")
        lines = stored.splitlines()
        self.assertTrue(any(PIPE._CARD_SUBJECT.fullmatch(line) for line in lines))
        self.assertTrue(any(line.startswith("> ") and line not in PIPE._ALERT_MARKERS for line in lines))
        self.assertFalse(PIPE._ALERT_MARKERS.isdisjoint(lines))
        self.assertIn(PIPE._TABLE_DIVIDER, lines)
        self.assertIn(PIPE._UNDERLINE_OPEN, stored)
        self.assertIn(PIPE._UNDERLINE_CLOSE, stored)

        call = AsyncMock(return_value="ok")
        await self._click(_clicked_body(stored), call, "success", ACTION._COPIED)
        _, literals = self._execute(call)
        plain = json.loads(literals["plain"])
        self.assertNotRegex(plain, r"(?m)^:::|^\|")
        for marker in ("> [!", PIPE._UNDERLINE_OPEN, PIPE._UNDERLINE_CLOSE):
            self.assertNotIn(marker, plain)
        citation_with_bar, = (
            citation["bare_text"]
            for sentence in case["answer"]["sentences"] for citation in sentence["citations"]
            if "|" in (citation["bare_text"] or "")
        )
        self.assertIn(citation_with_bar, plain)
        outside_citation = plain.replace(citation_with_bar, "", 1)
        self.assertNotIn(" | ", outside_citation)
        self.assertNotIn("|", outside_citation)

    async def test_success_acknowledgement_emits_one_success_toast(self) -> None:
        call = AsyncMock(return_value="ok")
        await self._click(_clicked_body("Fictitious answer."), call, "success", ACTION._COPIED)
        call.assert_awaited_once()

    async def test_browser_unavailability_and_named_errors_emit_the_refusal_toast(self) -> None:
        self.assertEqual(ACTION._REFUSED, "The answer could not be copied. Click Copy as text again.")
        for answer in ("unavailable", "NotAllowedError"):
            with self.subTest(answer=answer):
                call = AsyncMock(return_value=answer)
                await self._click(_clicked_body("Fictitious answer."), call, "error", ACTION._REFUSED)
                call.assert_awaited_once()

    async def test_error_mappings_and_unknown_acknowledgements_leave_copy_unconfirmed(self) -> None:
        self.assertEqual(ACTION._UNCONFIRMED, "The copy could not be confirmed. Check the paste before trying again.")
        for answer in ({"error": "Fictitious socket error"}, 7):
            with self.subTest(answer=answer):
                call = AsyncMock(return_value=answer)
                await self._click(_clicked_body("Fictitious answer."), call, "warning", ACTION._UNCONFIRMED)
                call.assert_awaited_once()

    async def test_a_page_that_never_answers_leaves_copy_unconfirmed(self) -> None:
        never_answers = asyncio.Event()

        async def wait_for_page(_event: object) -> None:
            await never_answers.wait()

        call = AsyncMock(side_effect=wait_for_page)
        with patch.object(ACTION, "_ANSWER_SECONDS", 0.01):
            await self._click(_clicked_body("Fictitious answer."), call, "warning", ACTION._UNCONFIRMED)
        call.assert_awaited_once()

    async def test_a_raising_event_call_leaves_copy_unconfirmed(self) -> None:
        call = AsyncMock(side_effect=RuntimeError("Fictitious socket failure."))
        await self._click(_clicked_body("Fictitious answer."), call, "warning", ACTION._UNCONFIRMED)
        call.assert_awaited_once()

    async def test_missing_blank_or_mismatched_messages_emit_nothing_to_copy_without_calling_the_page(self) -> None:
        for name, body in (
            ("missing", {"id": _CLICKED_ID, "messages": []}),
            ("blank", _clicked_body(" \n\t")),
            ("mismatched last id", {"id": _CLICKED_ID, "messages": [
                {"id": _CLICKED_ID, "content": "Fictitious earlier answer."},
                {"id": "fictitious-other-id", "content": "Fictitious other answer."},
            ]}),
        ):
            with self.subTest(message=name):
                call = AsyncMock()
                await self._click(body, call, "error", ACTION._NOTHING_TO_COPY)
                call.assert_not_called()

    async def test_a_raising_notification_emitter_still_returns_none(self) -> None:
        call = AsyncMock(return_value="ok")
        emitter = AsyncMock(side_effect=RuntimeError("Fictitious disconnected page."))
        await self._click(_clicked_body("Fictitious answer."), call, "success", ACTION._COPIED, emitter=emitter)
        call.assert_awaited_once()
