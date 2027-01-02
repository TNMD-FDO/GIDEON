"""Check the opinion's text boundaries, reader notices and browser policy."""

import ast
import base64
import hashlib
import inspect
import re
import sys
import unittest
from html import escape

from test_turn_notice import assert_no_green_state

from gideon.api import opinionpage


class OpinionPage(unittest.TestCase):
    def test_only_the_cited_characters_are_marked(self) -> None:
        citation = 'Fixture & </title><script>"case"</script>'
        before = "§ <header> &\n"
        passage = """</mark><mark id="passage">'quoted' & more"""
        after = "\n</article><script>fixture()</script>"
        page = opinionpage.opinion_page(
            citation, before + passage + after, len(before), len(before + passage),
        )
        self.assertIn(f"<title>{escape(citation)}</title>", page)
        self.assertIn(f"<h1>{escape(citation)}</h1>", page)
        self.assertEqual(page.count("<mark"), 1)
        self.assertEqual(page.count('id="passage"'), 1)
        self.assertIn(
            f'<article>{escape(before)}<mark id="passage">{escape(passage)}</mark>'
            f"{escape(after)}</article>", page,
        )
        self.assertNotIn("<script", page)

    def test_fixed_words(self) -> None:
        page = opinionpage.opinion_page("", "Fixture", 0, 7)
        self.assertIn("<title>Full text of the cited opinion</title>", page)
        self.assertIn("<h1>Full text of the cited opinion</h1>", page)
        self.assertIn(
            "<p>Only the text is shown, with the cited passage highlighted. "
            "Check whether the case still stands before relying on it.</p>",
            page,
        )
        self.assertIn("<header>GIDEON", page)
        self.assert_page_language(page)
        for refusal, heading, fix in (
            (opinionpage.not_found_page, "Opinion not found",
             "Ask the question again and open the source from the new answer."),
            (opinionpage.unavailable_page, "Opinion temporarily unavailable",
             "Try opening the opinion again in a few minutes."),
            (opinionpage.not_shown_page, "Opinion cannot be shown",
             "Look the case up by the citation in the answer."),
            (opinionpage.not_permitted_page, "Opinion not open to this account",
             "Ask your administrator for access before opening this opinion."),
        ):
            with self.subTest(heading=heading):
                body = refusal()
                self.assertIn(f"<title>{heading}</title>", body)
                self.assertIn(f"<header>GIDEON<h1>{heading}</h1><p>{fix}</p></header>", body)
                self.assertNotIn("<mark", body)
                self.assert_page_language(body)

    def assert_page_language(self, page: str) -> None:
        assert_no_green_state(self, page)
        for service in ("Westlaw", "Lexis", "KeyCite", "Shepard"):
            self.assertNotIn(service.casefold(), page.casefold())
        self.assertIn("<header>GIDEON<h1>", page)
        paragraph, = re.findall(r"<p>(.*?)</p>", page, re.DOTALL)
        self.assertNotIn(opinionpage.PRODUCT.casefold(), paragraph.casefold())

    def test_notice_and_refusal_language(self) -> None:
        for phrase in ("Only the text", "cited passage", "still stands", "before relying"):
            self.assertIn(phrase, opinionpage.NOTICE)
        for message in (opinionpage.NOTICE, opinionpage.NOT_SHOWN_FIX):
            self.assertLessEqual(len(message.split()), 20)
            self.assertLessEqual(len(re.findall(r"[.!?]+", message)), 3)
            self.assertNotIn("—", message)
        for heading in (opinionpage.NOT_SHOWN_HEADING, opinionpage.NOT_PERMITTED_HEADING):
            self.assertLessEqual(len(heading.split()), 6)
            self.assertNotRegex(heading.casefold(), r"\b(?:you|your)\b")
            self.assertNotIn("—", heading)

    def test_policy_admits_only_the_rendered_style_on_every_page(self) -> None:
        for page in (
            opinionpage.opinion_page("Fixture", "Opinion", 0, 7),
            opinionpage.not_found_page(),
            opinionpage.unavailable_page(),
            opinionpage.not_shown_page(),
            opinionpage.not_permitted_page(),
        ):
            with self.subTest(title=page.partition("<title>")[2].partition("</title>")[0]):
                style, = re.findall(r"<style>(.*?)</style>", page, re.DOTALL)
                digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
                self.assertEqual(opinionpage.HEADERS, {
                    "Content-Security-Policy": (
                        f"default-src 'none'; style-src 'sha256-{digest}'; base-uri 'none'; "
                        "form-action 'none'; frame-ancestors 'none'"
                    ),
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                })

    def test_standard_library_only(self) -> None:
        for node in ast.walk(ast.parse(inspect.getsource(opinionpage))):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").split(".")[0], sys.stdlib_module_names)
