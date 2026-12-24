"""Hold the frontend contract's extraction refusal texts to the hook's replies."""

import ast
import inspect
import re
import unittest
from collections.abc import Mapping
from pathlib import Path

from gideon.api import process


class FrontendContractDocument(unittest.TestCase):
    def test_row_33_quotes_every_hook_refusal_with_its_status_and_page_prefix(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        row, = (line for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("| 33 |"))
        self.assertTrue(row.startswith("| 33 | **The extraction hook** |"))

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

        documented = re.findall(r"`(Error loading document: [45][0-9]{2} [^`]+)`", row)
        self.assertCountEqual(documented, expected, "Update row 33 of docs/frontend-contract.md to match the hook's replies.")
