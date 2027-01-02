"""Check the frontend contract against the readers and routes that depend on it."""

import ast
import inspect
import re
import unittest
from collections.abc import Mapping
from pathlib import Path

from legal_pipe_loader import load_pipe
from test_turn_frontend import SESSION_ROUTE

from gideon.api import contextwindow, opinion, process, searchquery, titlecall
from gideon.host.render.api import OPINION_INGRESS_PREFIX
from gideon.host.render.owui import LEGAL_PIPE_TEMPLATE
from gideon.turn import admission, endpoint, events, frontend, matterstatus


class FrontendContractDocument(unittest.TestCase):
    def test_row_14_names_the_opinion_path_and_matches_the_pipe_and_route(self) -> None:
        root = Path(__file__).resolve().parents[1]
        document = root / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 14 |"))
        rule = row.split("|")[3]
        pipe = load_pipe(root / "compose" / LEGAL_PIPE_TEMPLATE)
        self.assertIn("`opinion_path`", rule)
        prefix, = re.findall(r"prefix `([^`]+)`", rule)
        self.assertEqual(prefix, opinion.OPINION_PREFIX)
        self.assertEqual(prefix, events.OPINION_PREFIX)
        self.assertEqual(prefix, pipe._OPINION_PREFIX)
        words, = re.findall(r"the link `([^`]+)`", rule)
        self.assertEqual(pipe._OPINION_LINK, f"[{words}](%s)")
        self.assertEqual(opinion._ADDRESS.pattern, f"({events.PASSAGE_ID.pattern})({opinion.TEXT_SUFFIX})?")

    def test_row_49_names_the_status_route_and_its_request_and_display_bounds(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 49 |"))
        _, _, _, rule, change, _ = row.split("|")
        kib, remainder = divmod(endpoint._BODY_LIMIT_BYTES, 1024)
        self.assertEqual(remainder, 0)
        for fragment in (
            f"`POST {matterstatus.STATUS_PATH}`", f"at most {kib} KiB", "`kb_ids`", "`session_token`",
            f"at most {admission._KB_IDS_LIMIT} after duplicates are removed",
            f"up to {matterstatus.STATUS_FAILED_LIMIT} entries in `failed_documents`", "`failed_more`",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, rule)
        self.assertIn("tests/test_turn_matterstatus.py", change)

    def test_row_7_quotes_the_title_opening_and_both_empty_answers(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 7 |"))
        self.assertTrue(row.startswith("| 7 | **The task calls** |"))
        rule = row.split("|")[3]
        empty_queries = searchquery.completion_text(searchquery.answer_body([], None, "fixture-model", 123))
        for text in (*titlecall.TITLE_TELL.splitlines(), titlecall.EMPTY_TITLE_TEXT, empty_queries):
            self.assertIn(f"`{text}`", rule)

    def test_rows_13_and_17_quote_the_pipe_refusals_and_failed_turn(self) -> None:
        root = Path(__file__).resolve().parents[1]
        pipe = load_pipe(root / "compose/open-webui/functions/legal_pipe.py")
        lines = (root / "docs/frontend-contract.md").read_text(encoding="utf-8").splitlines()
        for number, sentences in (
            (13, (pipe._KB_ERROR, pipe._FILE_ERROR)),
            (17, (pipe._CONTEXT_ERROR, pipe._FAILED_TURN)),
        ):
            with self.subTest(row=number):
                row, = (line for line in lines if line.startswith(f"| {number} |"))
                rule = row.split("|")[3]
                for sentence in sentences:
                    self.assertIn(f"`{sentence}`", rule)

    def test_rows_30_and_31_name_the_kept_turn_readers_and_chat_activity_update(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        lines = document.read_text(encoding="utf-8").splitlines()
        capture, = (line for line in lines if line.startswith("| 30 |"))
        chats, = (line for line in lines if line.startswith("| 31 |"))
        self.assertIn("gideon/host/keptturns.py", capture)
        self.assertIn("tests/test_keptturns.py", capture)
        for dependency in (
            "gideon/host/keptexits.py",
            "tests/test_keptexits.py",
            "gideon/host/retention.py",
            "tests/test_retention_sweep.py",
            "GET /api/v1/chats/list/user/{id}",
            "the page saves the chat after a rating",
            "this save updates the chat's `updated_at`",
            "The rating routes alone leave that timestamp unchanged",
        ):
            with self.subTest(dependency=dependency):
                self.assertIn(dependency, chats)

    def test_row_33_quotes_every_hook_refusal_with_its_status_and_page_prefix(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 33 |"))
        self.assertTrue(row.startswith("| 33 | **The extraction hook** |"))
        self.assertIn(f"Error loading document: 422 {process.TYPE_REFUSAL_TEXTS['media']}", row)

        constants = {
            name: value for name, value in vars(process).items()
            if name.endswith(("_TEXT", "_TEXTS"))
        }
        expected: set[str] = set()
        referenced: set[str] = set()
        # Read the status codes at the response sites so a new refusal is
        # covered without a second list of the hook's texts or statuses.
        for call in ast.walk(ast.parse(inspect.getsource(process))):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != "PlainTextResponse":
                continue
            argument = call.args[0]
            if isinstance(argument, ast.Subscript):
                argument = argument.value
            assert isinstance(argument, ast.Name)
            name = argument.id
            status, = (keyword.value for keyword in call.keywords if keyword.arg == "status_code")
            assert isinstance(status, ast.Constant) and type(status.value) is int
            value = constants[name]
            texts = value.values() if isinstance(value, Mapping) else (value,)
            for text in texts:
                assert isinstance(text, str)
                expected.add(f"Error loading document: {status.value} {text}")
            referenced.add(name)
        self.assertEqual(referenced, set(constants))
        for text in (process.PAGES_TEXT, process.DAMAGED_TEXT):
            self.assertIn(f"Error loading document: 422 {text}", expected)

        documented = re.findall(r"`(Error loading document: [45][0-9]{2} [^`]+)`", row)
        self.assertCountEqual(documented, expected, "Update row 33 of docs/frontend-contract.md to match the hook's replies.")

    def test_row_39_quotes_the_window_refusal_and_history_note(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 39 |"))
        self.assertTrue(row.startswith("| 39 | **General at the context window** |"))
        documented = re.findall(r"`([^`]+)`", row.split("|")[3])
        self.assertEqual(documented, [
            contextwindow.NEARING_SENTENCE, contextwindow.LEFT_OUT_SENTENCE, contextwindow.REFUSAL_TEXT,
        ])

    def test_row_48_names_the_opinion_prefix_session_and_sign_in_return(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 48 |"))
        self.assertTrue(row.startswith("| 48 | **The opinion route** |"))
        self.assertEqual(OPINION_INGRESS_PREFIX, opinion.OPINION_PREFIX)
        for dependency in (
            f"ingress reserves `{OPINION_INGRESS_PREFIX}`",
            f"no page route named `{opinion.OPINION_PREFIX.strip('/')}`",
            f"`{frontend.SESSION_COOKIE}` cookie",
            "`HttpOnly`", "`Secure`", "`SameSite=Strict`",
            f"`GET {SESSION_ROUTE}`",
            "role `user` or `admin`",
            f"to `{frontend.SIGN_IN_PATH}`",
            f"`{frontend.RETURN_PARAMETER}` parameter",
        ):
            with self.subTest(dependency=dependency):
                self.assertIn(dependency, row)
