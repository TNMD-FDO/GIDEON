"""The search query prompt's opening, single variable, and final frame."""

import unittest
from collections.abc import Iterator
from pathlib import Path

import yaml  # type: ignore[import-untyped]

from gideon.host import querytemplate

SITE_EXAMPLE = Path(__file__).resolve().parent.parent / "config/site.example.yaml"


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for nested in value.values():
            yield from _strings(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _strings(nested)
    elif isinstance(value, str):
        yield value


class QueryTemplate(unittest.TestCase):
    def test_opening_and_instructions_precede_the_final_frame(self) -> None:
        self.assertEqual(
            querytemplate.TEMPLATE.split("\n\n"),
            [
                querytemplate.OPENING,
                querytemplate.INSTRUCTIONS,
                "\n".join((
                    querytemplate.FRAME_OPEN,
                    querytemplate.MESSAGE_VARIABLE,
                    querytemplate.FRAME_CLOSE,
                )),
            ],
        )

    def test_only_the_last_message_is_expanded(self) -> None:
        self.assertEqual(querytemplate.MESSAGE_VARIABLE, "{{MESSAGES:END:1}}")
        self.assertEqual(querytemplate.TEMPLATE.count("{{"), 1)
        self.assertNotIn("$", querytemplate.TEMPLATE)

    def test_template_contains_no_example_site_value(self) -> None:
        site = yaml.safe_load(SITE_EXAMPLE.read_text(encoding="utf-8"))
        for value in _strings(site):
            with self.subTest(value=value):
                self.assertNotIn(value, querytemplate.TEMPLATE)
