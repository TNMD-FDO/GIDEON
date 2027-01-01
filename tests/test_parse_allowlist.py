"""Contracts for the versioned upload allowlist."""

import ast
import hashlib
import json
import sys
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from gideon.parse import allowlist, propertywire
from gideon.parse.child import CHILD_STATUS
from gideon.parse.limits import READER_REFUSAL_REASONS, REASON_CODES
from gideon.parse.readers import READERS

# A change to the list's content takes a new version and a new digest.
VERSION_DIGESTS = {
    1: "4301f845402d45b4e7c567b17fb3df3ab0905156376d24a413999e98b2ab8b1b",
    2: "88ddd77fcde716d7f0f3de2406e0292c2a55c427f7b8c938cc3ac8f394ee9267",
    3: "c9b00713367970a4197926d6f191e73a1009c8aad5456ae9907e06d3485ef368",
    4: "1dc5581543d811d1be47e141f467cfd59f010ea0b99baaf158f998cf36d79a99",
    5: "420244b4fe8750d4e571de87da38c7bd7c92b2ed9b99f8097dd192ead464582c",
    6: "48a0ac877bfddb3a3edf57e8301bf52a1454f57c7ababe84ae9d7b25fc67f6c7",
    7: "101248640365924da3f94a2bcfa885c743e226526f9ac77f7ba4e55d5c2f3ce6",
    8: "b95c68e41b13718f0ccf4fc99c1b8dd2690d5c6fd50d5aac8b46a000c4ffdb9f",
    9: "32939895ef8fb73f896914f4074888500c0ba0209ba99e2fe99d7c78ee6b8b49",
}


class Allowlist(unittest.TestCase):
    def test_version_matches_content_digest(self) -> None:
        content = {
            "accepted": [asdict(entry) for entry in allowlist.ACCEPTED_TYPES.values()],
            "reasons": sorted(allowlist.REFUSAL_REASONS),
            "rechecked": sorted(allowlist.RECHECKED_REASONS),
            "formats": {
                key: asdict(verdict) if isinstance(verdict, allowlist.AcceptedType) else verdict
                for key, verdict in allowlist.FORMAT_VERDICTS.items()
            },
        }
        digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()
        self.assertEqual(digest, VERSION_DIGESTS.get(allowlist.ALLOWLIST_VERSION))

    def test_entries_and_verdicts(self) -> None:
        entries = allowlist.ACCEPTED_TYPES
        self.assertTrue(entries)
        self.assertEqual(
            {entry.reader_key for entry in entries.values()},
            READERS.keys() - {
                "filetype", "detect", "layout", "layout-cells", "ocr", propertywire.PACKAGE_KIND, propertywire.PDF_KIND,
            },
        )
        for key, entry in entries.items():
            with self.subTest(key=key):
                self.assertEqual(entry.key, key)
                self.assertTrue(entry.words)
        for key, verdict in allowlist.FORMAT_VERDICTS.items():
            with self.subTest(format_key=key):
                self.assertRegex(key, r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
                self.assertEqual(allowlist.verdict_for(key), verdict)
                if isinstance(verdict, allowlist.AcceptedType):
                    self.assertIs(verdict, entries[verdict.key])
                else:
                    self.assertIn(verdict, allowlist.REFUSAL_REASONS)
        self.assertEqual(
            set(allowlist.FORMAT_VERDICTS.values()),
            {*entries.values(), *allowlist.REFUSAL_REASONS},
        )
        self.assertEqual(allowlist.verdict_for("fictitious-moon-format"), "unlisted")
        sheet = entries["sheet"]
        self.assertEqual(sheet.reader_key, "sheet")
        self.assertEqual(sheet.words, "Excel (.xlsx) and CSV spreadsheets")
        for key in ("ooxml-sheet", "delimited"):
            self.assertIs(allowlist.verdict_for(key), sheet)
        self.assertIs(allowlist.verdict_for("pdf"), entries["pdf"])
        self.assertEqual(entries["pdf"].reader_key, "pdf")
        self.assertEqual(entries["word"], allowlist.AcceptedType("word", "word", "Word (.docx) documents"))
        self.assertIs(allowlist.verdict_for("ooxml-word"), entries["word"])
        self.assertEqual(
            entries["presentation"],
            allowlist.AcceptedType("presentation", "presentation", "PowerPoint (.pptx) presentations"),
        )
        self.assertIs(allowlist.verdict_for("ooxml-presentation"), entries["presentation"])
        self.assertEqual(entries["html"], allowlist.AcceptedType("html", "html", "web pages (.html)"))
        self.assertIs(allowlist.verdict_for("html"), entries["html"])
        self.assertEqual(entries["captions"], allowlist.AcceptedType("captions", "text", "caption files (.srt)"))
        self.assertIs(allowlist.verdict_for("subrip"), entries["captions"])
        self.assertEqual(allowlist.typed_wire("subrip"), b"captions text")
        self.assertEqual(allowlist.read_typed_wire(b"captions text"), (entries["captions"], "text"))
        self.assertEqual(entries["zip"], allowlist.AcceptedType("zip", "zip", "zip archives", container=True))
        self.assertIs(allowlist.verdict_for("zip"), entries["zip"])
        self.assertEqual({key for key, entry in entries.items() if entry.container}, {"zip"})
        self.assertEqual(allowlist.verdict_for("ole2"), "unlisted")

    def test_file_types_cover_exactly_the_accepted_document_formats(self) -> None:
        documents = {
            key for key, entry in allowlist.FORMAT_VERDICTS.items()
            if isinstance(entry, allowlist.AcceptedType) and not entry.container
        }
        self.assertEqual(allowlist.FORMAT_FILE_TYPES.keys(), documents)
        self.assertEqual(allowlist.FILE_TYPES, set(allowlist.FORMAT_FILE_TYPES.values()))

    def test_typed_wire_round_trip(self) -> None:
        for key, entry in allowlist.FORMAT_VERDICTS.items():
            with self.subTest(key=key):
                if isinstance(entry, str):
                    with self.assertRaises(ValueError):
                        allowlist.typed_wire(key)
                    continue
                word = None if entry.container else allowlist.FORMAT_FILE_TYPES[key]
                wire = allowlist.typed_wire(key)
                self.assertEqual(allowlist.read_typed_wire(wire), (entry, word))

    def test_typed_wire_refuses_malformed_or_inconsistent_replies(self) -> None:
        for wire in (
            b"", b"moon", b"moon pdf", b"pdf", b"sheet", b"zip pdf", b"zip ",
            b"sheet moon", b"sheet pdf", b"pdf excel", b"sheet  excel", b"sheet\texcel",
            b" sheet excel", b"sheet excel ", b"sheet excel\n", b"sheet excel extra", b"pdf \xff",
        ):
            with self.subTest(wire=wire), self.assertRaises(ValueError):
                allowlist.read_typed_wire(wire)

    def test_refusal_words_match_limits_and_child(self) -> None:
        reasons = allowlist.REFUSAL_REASONS
        self.assertEqual(READER_REFUSAL_REASONS, reasons | {"undecodable", "damaged", "split", "models"})
        self.assertEqual(
            reasons,
            {reason for reason, code in REASON_CODES.items() if REASON_CODES["empty"] <= code <= REASON_CODES["unlisted"]},
        )
        self.assertEqual(
            READER_REFUSAL_REASONS,
            {reason for reason, code in REASON_CODES.items()
             if code >= REASON_CODES["undecodable"] and reason != "members"},
        )
        for reason in READER_REFUSAL_REASONS:
            with self.subTest(reason=reason):
                self.assertEqual(
                    CHILD_STATUS[reason] - CHILD_STATUS["empty"],
                    REASON_CODES[reason] - REASON_CODES["empty"],
                )
        self.assertEqual(allowlist.RECHECKED_REASONS, reasons - {"empty", "zeros"})

    def test_accepted_sentence(self) -> None:
        self.assertEqual(
            allowlist.accepted_sentence(),
            "GIDEON reads plain text files, Excel (.xlsx) and CSV spreadsheets, PDF files, "
            "Word (.docx) documents, PowerPoint (.pptx) presentations, web pages (.html), "
            "caption files (.srt), and zip archives.",
        )
        fictitious = {
            key: allowlist.AcceptedType(key, key, wording)
            for key, wording in (
                ("moon", "moon maps"), ("star", "star charts"), ("comet", "comet diaries")
            )
        }
        with patch.object(allowlist, "ACCEPTED_TYPES", {key: fictitious[key] for key in ("moon", "star")}):
            self.assertEqual(allowlist.accepted_sentence(), "GIDEON reads moon maps and star charts.")
        with patch.object(allowlist, "ACCEPTED_TYPES", fictitious):
            self.assertEqual(allowlist.accepted_sentence(), "GIDEON reads moon maps, star charts, and comet diaries.")

    def test_imports_only_standard_library(self) -> None:
        source = Path(allowlist.__file__).read_text(encoding="utf-8")
        imports: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                assert node.module is not None
                imports.add(node.module.split(".", 1)[0])
        self.assertEqual(imports - sys.stdlib_module_names, set())
