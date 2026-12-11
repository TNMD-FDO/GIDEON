"""Contracts for setting engine completion priority by source."""

import ast
import sys
import unittest
from pathlib import Path

from gideon import guardrail
from gideon.api import priority


class CompletionPriority(unittest.TestCase):
    def test_eval_sets_and_replaces_priority_with_compact_serialization(self) -> None:
        expected = (
            rb'{"model":"fictitious-mod\u00e8le","priority":' + str(priority.EVAL_PRIORITY).encode() + b"}"
        )
        for text in (
            ' { "model": "fictitious-modèle" }\n',
            ' { "model": "fictitious-modèle", "priority": "fictitious override" }\n',
        ):
            with self.subTest(text=text):
                self.assertEqual(priority.apply_priority(text.encode(), guardrail.EVAL_SOURCE), expected)

    def test_other_sources_remove_priority_even_if_null(self) -> None:
        body = b' { "model": "fictitious-model", "priority": null }\n'
        for source in (guardrail.USER_SOURCE, "fictitious-source"):
            with self.subTest(source=source):
                self.assertEqual(priority.apply_priority(body, source), b'{"model":"fictitious-model"}')

    def test_user_body_without_priority_preserves_bytes(self) -> None:
        body = ' { "model": "fictitious-modèle" }\n'.encode()
        self.assertIs(priority.apply_priority(body, guardrail.USER_SOURCE), body)

    def test_unreadable_and_non_object_bodies_preserve_bytes(self) -> None:
        for body in (b"fictitious invalid JSON", b"\xff", b" []\n", b"null", b'"fictitious scalar"'):
            for source in guardrail.SOURCE_VOCABULARY:
                with self.subTest(body=body, source=source):
                    self.assertIs(priority.apply_priority(body, source), body)

    def test_module_imports_only_standard_library_and_guardrail(self) -> None:
        path = Path(priority.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                if node.module == "gideon":
                    self.assertEqual([alias.name for alias in node.names], ["guardrail"])
                else:
                    assert node.module is not None
                    self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)
