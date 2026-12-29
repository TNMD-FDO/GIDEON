"""Human-checked discovery page marks, transcriptions and document bindings."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from gideon.evaluation import discovery_marks as marks
from gideon.evaluation.evalset import SHAPE_REGISTRY, load_set, select_cases

SENTINEL = "FICTITIOUS STAMP 000123"
RELEASE = "FICTITIOUS RELEASE 000001"
TRANSCRIBED_TEXT = "FICTITIOUS TRANSCRIPTION É\nSecond line"
DRAFTED_TEXT = "FICTITIOUS DRAFT TRANSCRIPTION"


def marks_value(case_id: str = "discovery-901") -> dict[str, Any]:
    return {
        "case_id": case_id,
        "file": {"sha256": "a" * 64, "pages": 2},
        "pages": [
            {
                "page": 1,
                "kinds": ["clean-print", "table"],
                "numbers": [
                    {"text": RELEASE, "what": "release-stamp", "where": ["stamp-top"]},
                    {"text": SENTINEL, "what": "production-stamp", "where": ["stamp-bottom-left", "stamp-bottom-right"]},
                ],
                "expected": {"state": "number", "any_of": [SENTINEL]},
            },
            {"page": 2, "kinds": [], "numbers": [], "expected": {"state": "none", "any_of": []}},
        ],
        "signed": {"by": "CSA-1", "on": "2099-01-04"},
    }


def discovery_case(case_id: str = "discovery-901") -> dict[str, Any]:
    return {
        "id": case_id,
        "suite": "build-gates",
        "category": "discovery-50",
        "branch": "legal",
        "source": {
            "collection": "govinfo",
            "ref": "fictional-901",
            "url": "https://example.test/fictional.pdf",
            "name": "fictional.pdf",
            "retrieved": "2099-01-03",
        },
        "rights": "government-work",
        "file": {"sha256": "a" * 64, "bytes": 123, "pages": 2},
        "shapes": ["table", "unstamped"],
        "labels": ["public"],
        "cluster_id": case_id,
        "review": {"by": "CSA-1", "on": "2099-01-04"},
        "notes": "A fictitious document.",
    }


def transcription_value(case_id: str = "discovery-901", page: int = 1, kind: str = "table") -> dict[str, Any]:
    return {
        "case_id": case_id,
        "page": page,
        "kind": kind,
        "text": TRANSCRIBED_TEXT,
        "signed": {"by": "CSA-1", "on": "2099-01-04"},
    }


def _bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")


class Shape(unittest.TestCase):
    """Every page has a closed, ordered, checked reading of the stamps."""

    def test_key_tuples_and_valid_roles(self) -> None:
        self.assertEqual(marks.MARKS_KEYS, ("case_id", "file", "pages", "signed"))
        self.assertEqual(marks.FILE_KEYS, ("sha256", "pages"))
        self.assertEqual(marks.PAGE_KEYS, ("page", "kinds", "numbers", "expected"))
        self.assertEqual(marks.NUMBER_KEYS, ("text", "what", "where"))
        self.assertEqual(marks.EXPECTED_KEYS, ("state", "any_of"))
        self.assertEqual(marks.DRAFTED_KEYS, ("kinds", "numbers", "expected"))
        self.assertEqual(marks.SIGNED_KEYS, ("by", "on"))
        for role in ("CSA-1", "CHU-paralegal-1", "CHU-attorney-1"):
            with self.subTest(role=role):
                value = marks_value()
                value["signed"]["by"] = role
                self.assertTrue(marks.parse_bytes(_bytes(value)).ok)

    def test_each_field_refuses_without_echoing_values(self) -> None:
        changes = (
            ("keys or order", lambda v: v.update(extra=SENTINEL)),
            ("case_id pattern", lambda v: v.update(case_id=SENTINEL)),
            ("file mapping", lambda v: v.update(file=SENTINEL)),
            ("file keys or order", lambda v: v["file"].update(extra=SENTINEL)),
            ("file.sha256 pattern", lambda v: v["file"].update(sha256="A" * 64)),
            ("file.pages positive integer", lambda v: v["file"].update(pages=True)),
            ("file.pages positive integer", lambda v: v["file"].update(pages=0)),
            ("pages non-empty list", lambda v: v.update(pages=[])),
            ("pages count differs from file.pages", lambda v: v["pages"].pop()),
            ("pages[1] mapping", lambda v: v["pages"].__setitem__(0, SENTINEL)),
            ("pages[1] keys or order", lambda v: v["pages"][0].update(extra=SENTINEL)),
            ("pages[1].page positive integer", lambda v: v["pages"][0].update(page=True)),
            ("pages[1].page positive integer", lambda v: v["pages"][0].update(page=0)),
            ("pages[2].page sequence", lambda v: v["pages"][1].update(page=1)),
            ("pages[1].page sequence", lambda v: v["pages"].reverse()),
            ("pages[1].kinds list", lambda v: v["pages"][0].update(kinds=SENTINEL)),
            ("pages[1].kinds vocabulary", lambda v: v["pages"][0].update(kinds=[SENTINEL])),
            ("pages[1].kinds vocabulary", lambda v: v["pages"][0].update(kinds=[[]])),
            ("pages[1].kinds sorted", lambda v: v["pages"][0]["kinds"].reverse()),
            ("pages[1].kinds unique", lambda v: v["pages"][0].update(kinds=["table", "table"])),
            ("pages[1].kinds scan conflict", lambda v: v["pages"][0].update(
                kinds=["scan-no-text-layer", "scan-text-layer"])),
            ("pages[1].kinds clean-print scan conflict", lambda v: v["pages"][0].update(
                kinds=["clean-print", "scan-text-layer"])),
            ("pages[2].kinds clean-print requires a stamp", lambda v: v["pages"][1].update(kinds=["clean-print"])),
            ("pages[1].numbers list", lambda v: v["pages"][0].update(numbers=SENTINEL)),
            ("pages[1].numbers[1] mapping", lambda v: v["pages"][0]["numbers"].__setitem__(0, SENTINEL)),
            ("pages[1].numbers[1] keys or order", lambda v: v["pages"][0]["numbers"][0].update(extra=SENTINEL)),
            ("pages[1].numbers[1].what vocabulary", lambda v: v["pages"][0]["numbers"][0].update(what=SENTINEL)),
            ("pages[1].numbers[1].where non-empty list", lambda v: v["pages"][0]["numbers"][0].update(where=[])),
            ("pages[1].numbers[1].where vocabulary", lambda v: v["pages"][0]["numbers"][0].update(where=[SENTINEL])),
            ("pages[1].numbers[2].where sorted", lambda v: v["pages"][0]["numbers"][1]["where"].reverse()),
            ("pages[1].numbers[1].where unique", lambda v: v["pages"][0]["numbers"][0].update(
                where=["stamp-top", "stamp-top"])),
            ("pages[1].numbers sorted by text", lambda v: v["pages"][0]["numbers"].reverse()),
            ("pages[1].numbers unique text", lambda v: v["pages"][0]["numbers"].append(v["pages"][0]["numbers"][1])),
            ("pages[1].expected mapping", lambda v: v["pages"][0].update(expected=SENTINEL)),
            ("pages[1].expected keys or order", lambda v: v["pages"][0]["expected"].update(extra=SENTINEL)),
            ("pages[1].expected.state vocabulary", lambda v: v["pages"][0]["expected"].update(state=SENTINEL)),
            ("pages[1].expected.any_of list", lambda v: v["pages"][0]["expected"].update(any_of=SENTINEL)),
            ("pages[1].expected.any_of text", lambda v: v["pages"][0]["expected"].update(any_of=[None])),
            ("pages[1].expected.any_of sorted", lambda v: v["pages"][0]["expected"].update(any_of=[SENTINEL, RELEASE])),
            ("pages[1].expected.any_of unique", lambda v: v["pages"][0]["expected"].update(any_of=[SENTINEL, SENTINEL])),
            ("pages[1].expected.any_of non-empty for number", lambda v: v["pages"][0]["expected"].update(any_of=[])),
            ("pages[1].expected.any_of empty for none", lambda v: v["pages"][0]["expected"].update(state="none")),
            ("pages[1].expected.any_of empty for unreadable", lambda v: v["pages"][0]["expected"].update(state="unreadable")),
            ("pages[1].expected none with production number", lambda v: v["pages"][0]["expected"].update(state="none", any_of=[])),
            ("pages[1].expected release-stamp", lambda v: v["pages"][0]["expected"].update(any_of=[RELEASE])),
            ("pages[1].expected number absent from numbers", lambda v: v["pages"][0]["expected"].update(any_of=["FICTITIOUS MISSING"])),
            ("signed mapping", lambda v: v.update(signed=SENTINEL)),
            ("signed keys or order", lambda v: v["signed"].update(extra=SENTINEL)),
            ("signed.by role", lambda v: v["signed"].update(by=SENTINEL)),
            ("signed.on ISO date", lambda v: v["signed"].update(on="2099-02-30")),
        )
        for rule, change in changes:
            with self.subTest(rule=rule):
                value = marks_value()
                change(value)
                parsed = marks.parse_bytes(_bytes(value))
                self.assertIn(rule, tuple(finding.rule for finding in parsed.findings))
                self.assertTrue(all(f.file == marks.MARKS_PATH.as_posix() and f.line == 1 and f.fix for f in parsed.findings))
                self.assertNotIn(SENTINEL, repr(parsed))
                self.assertNotIn(RELEASE, "\n".join(f.text() for f in parsed.findings))

    def test_number_text_grammar(self) -> None:
        for text in (None, 123, "", " " + SENTINEL, SENTINEL + " ", "FICTIONAL  123", "FICTIONAL\n123", "FICTIONAL\t123", "FICTIONAL\r123"):
            with self.subTest(text=text):
                value = marks_value()
                value["pages"][0]["numbers"][0]["text"] = text
                self.assertIn("pages[1].numbers[1].text", tuple(f.rule for f in marks.validate_line(value)))
                value["pages"][0]["expected"]["any_of"] = [text]
                self.assertIn("pages[1].expected.any_of text", tuple(f.rule for f in marks.validate_line(value)))

    def test_ordered_keys(self) -> None:
        for target in ("line", "file", "page", "number", "expected", "signed"):
            with self.subTest(target=target):
                value = marks_value()
                page = value["pages"][0]
                if target == "line":
                    value = dict(reversed(tuple(value.items())))
                    rule = "keys or order"
                else:
                    parent, key, prefix = {
                        "file": (value, "file", "file"),
                        "page": (value["pages"], 0, "pages[1]"),
                        "number": (page["numbers"], 0, "pages[1].numbers[1]"),
                        "expected": (page, "expected", "pages[1].expected"),
                        "signed": (value, "signed", "signed"),
                    }[target]
                    parent[key] = dict(reversed(tuple(parent[key].items())))
                    rule = f"{prefix} keys or order"
                self.assertEqual(tuple(f.rule for f in marks.validate_line(value)), (rule,))

    def test_valid_expected_states_and_multiple_production_numbers(self) -> None:
        value = marks_value()
        first, second = value["pages"]
        first["numbers"][0]["what"] = "production-stamp"
        first["expected"]["any_of"] = [RELEASE, SENTINEL]
        self.assertTrue(marks.parse_bytes(_bytes(value)).ok)
        first["expected"] = {"state": "unreadable", "any_of": []}
        second.update(kinds=["clean-print"], expected={"state": "unreadable", "any_of": []})
        self.assertTrue(marks.parse_bytes(_bytes(value)).ok)
        first["numbers"][0]["what"] = "release-stamp"
        first["numbers"].pop()
        first["expected"]["state"] = "none"
        self.assertTrue(marks.parse_bytes(_bytes(value)).ok)

    def test_page_validator_and_drafted_refusals(self) -> None:
        page = marks_value()["pages"][0]
        self.assertEqual(marks.validate_page(page), ())
        cases: tuple[tuple[str, object], ...] = (
            ("keys or order", {}),
            ("mapping", SENTINEL),
            ("keys or order", {"expected": {"state": "none", "any_of": []}, "kinds": []}),
            ("keys or order", {"extra": SENTINEL}),
        )
        for rule, drafted in cases:
            with self.subTest(rule=rule, drafted=drafted):
                findings = marks.validate_page({**page, "drafted": drafted}, "draft.jsonl", 7, "discovery-901")
                self.assertIn(f"page.drafted {rule}", tuple(f.rule for f in findings))
                self.assertTrue(all((f.file, f.line, f.id) == ("draft.jsonl", 7, "discovery-901") for f in findings))
        for key, invalid, rule in (
            ("kinds", [SENTINEL], "kinds vocabulary"),
            ("numbers", [{"text": SENTINEL, "what": SENTINEL, "where": []}], "numbers[1].what vocabulary"),
            ("expected", {"state": "none", "any_of": [SENTINEL]}, "expected.any_of empty for none"),
        ):
            with self.subTest(key=key):
                same = marks.validate_page({**page, "drafted": {key: page[key]}})
                self.assertIn(f"page.drafted.{key} must differ from checked value", tuple(f.rule for f in same))
                malformed = marks.validate_page({**page, "drafted": {key: invalid}})
                self.assertIn(f"page.drafted.{rule}", tuple(f.rule for f in malformed))
                self.assertNotIn(SENTINEL, repr(malformed))

    def test_collects_all_findings_on_one_line(self) -> None:
        value = marks_value()
        value["file"]["sha256"] = SENTINEL
        value["pages"][0]["expected"]["any_of"] = sorted([RELEASE, "FICTITIOUS MISSING"])
        value["pages"][1]["page"] = 1
        value["signed"]["on"] = SENTINEL
        parsed = marks.parse_bytes(_bytes(value))
        self.assertEqual({f.rule for f in parsed.findings}, {
            "file.sha256 pattern", "pages[1].expected release-stamp", "pages[1].expected number absent from numbers",
            "pages[2].page sequence", "signed.on ISO date",
        })
        self.assertTrue(all(f.id == value["case_id"] and f.line == 1 for f in parsed.findings))
        self.assertNotIn(SENTINEL, repr(parsed))
        self.assertNotIn(RELEASE, repr(parsed))


class File(unittest.TestCase):
    """Located JSONL parsing and canonical serialization with content-free reprs."""

    def test_serialize_read_and_repr(self) -> None:
        value = marks_value()
        value["pages"][0]["drafted"] = {
            "kinds": [], "numbers": [], "expected": {"state": "none", "any_of": []},
        }
        value["pages"][1]["drafted"] = {
            "numbers": [{"text": "FICTITIOUS DRAFT É00002", "what": "production-stamp", "where": ["stamp-top"]}],
            "expected": {"state": "number", "any_of": ["FICTITIOUS DRAFT É00002"]},
        }
        parsed = marks.parse_bytes(_bytes(value))
        self.assertTrue(parsed.ok, parsed.findings)
        record = parsed.records[0].record
        self.assertEqual(marks.serialize(record).encode("utf-8"), _bytes(value))
        self.assertEqual(record.page_count, len(value["pages"]))
        self.assertEqual(record.pages[0].expected.any_of, (SENTINEL,))
        for item in (parsed, record, record.pages, record.pages[0].numbers, record.pages[1].drafted):
            self.assertNotIn(SENTINEL, repr(item))
            self.assertNotIn(RELEASE, repr(item))
            self.assertNotIn("FICTITIOUS DRAFT É00002", repr(item))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.path_for(root)
            path.parent.mkdir(parents=True)
            path.write_bytes(_bytes(value))
            for candidate in (root, path):
                result = marks.read(candidate)
                self.assertTrue(result.ok)
                self.assertEqual(result.records, (record,))

    def test_file_rules_and_duplicate(self) -> None:
        valid = _bytes(marks_value())
        for data, rule in (
            (valid.rstrip(b"\n"), "file has no final newline"),
            (valid + b"\n", "line is not one JSON object"),
            (b"\xff\n", "file is not UTF-8"),
            (b"null\n", "line is not one JSON object"),
            (valid + valid, "case_id appears more than once"),
            (valid.replace(b'"page": 1', b'"page": 1, "page": 1'), "line is not one JSON object"),
        ):
            with self.subTest(rule=rule):
                parsed = marks.parse_bytes(data)
                self.assertIn(rule, tuple(f.rule for f in parsed.findings))
                self.assertTrue(all(f.fix for f in parsed.findings))
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "marks.jsonl"
                    path.write_bytes(data)
                    self.assertIsNone(marks.read(path).records)
        with tempfile.TemporaryDirectory() as directory:
            result = marks.read(Path(directory) / "missing.jsonl")
            self.assertEqual(result.findings[0].rule, "file cannot be read")

    def test_only_line_feed_delimits_lines_and_valid_lines_survive_findings(self) -> None:
        invalid = marks_value()
        invalid["signed"]["by"] = SENTINEL + "\u2028\u2029"
        valid = marks_value("discovery-902")
        parsed = marks.parse_bytes(_bytes(invalid) + b"\xff\n" + _bytes(valid) + _bytes(valid))
        self.assertEqual(tuple((f.line, f.rule) for f in parsed.findings), (
            (1, "signed.by role"), (2, "file is not UTF-8"), (4, "case_id appears more than once"),
        ))
        self.assertEqual(tuple(item.line for item in parsed.records), (3, 4))
        self.assertNotIn(SENTINEL, repr(parsed))


class Relations(unittest.TestCase):
    """Marks resolve to the exact discovery case and its pinned file."""

    def test_missing_case_wrong_shape_hash_and_page_count(self) -> None:
        case = discovery_case()
        other = discovery_case("discovery-902")
        other["category"] = "other"
        other["question"] = "A fictitious question."
        other_shape = replace(
            SHAPE_REGISTRY[("build-gates", "discovery-50")], category="other",
            base_keys=tuple(other),
            fixed_fields={"suite": "build-gates", "category": "other", "branch": "legal"},
        )
        wrong_pin = marks_value()
        wrong_pin["file"]["sha256"] = "b" * 64
        wrong_pin["file"]["pages"] = 1
        wrong_pin["pages"].pop()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.path_for(root)
            path.parent.mkdir(parents=True)
            (path.parent / "cases.jsonl").write_bytes(_bytes(case) + _bytes(other))
            path.write_bytes(_bytes(marks_value("discovery-999")) + _bytes(marks_value("discovery-902")) + _bytes(wrong_pin))
            with patch.dict(SHAPE_REGISTRY, {("build-gates", "other"): other_shape}):
                result = load_set(root)
        self.assertIsNone(result.loaded)
        self.assertTrue(all(f.file == marks.MARKS_PATH.as_posix() and f.fix for f in result.findings))
        self.assertEqual(tuple((f.line, f.id, f.rule) for f in result.findings), (
            (1, "discovery-999", "case_id names no case"),
            (2, "discovery-902", "case_id names a non-discovery-50 case"),
            (3, "discovery-901", "file.pages differs from case"),
            (3, "discovery-901", "file.sha256 differs from case"),
        ))

    def test_superseding_case_keeps_old_marks_inert(self) -> None:
        original = discovery_case()
        successor = discovery_case("discovery-902")
        successor["supersedes"] = original["id"]
        successor["file"]["sha256"] = "b" * 64
        latest = marks_value("discovery-902")
        latest["file"]["sha256"] = successor["file"]["sha256"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.path_for(root)
            path.parent.mkdir(parents=True)
            (path.parent / "cases.jsonl").write_bytes(_bytes(original) + _bytes(successor))
            path.write_bytes(_bytes(marks_value()) + _bytes(latest))
            ids = root / "slices/discovery-50/sample.ids"
            ids.parent.mkdir(parents=True)
            ids.write_text(f"{original['id']}\n{successor['id']}\n", encoding="utf-8")
            result = load_set(root)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        loaded = result.loaded
        self.assertEqual(loaded.active_ids, (successor["id"],))
        self.assertEqual(select_cases(loaded, "discovery-50").counted, (successor["id"],))
        self.assertEqual(tuple(mark.case_id for mark in loaded.discovery_marks), (original["id"], successor["id"]))
        self.assertEqual(loaded.unsigned_ids, frozenset())


class TranscriptionShape(unittest.TestCase):
    """Checked and drafted transcriptions have the same text grammar."""

    def test_key_tuple_sample_words_and_token(self) -> None:
        self.assertEqual(marks.TRANSCRIPTION_KEYS, ("case_id", "page", "kind", "text", "signed"))
        self.assertEqual(marks.SAMPLE_KINDS, ("typed-scan", "fax", "rotated-page", "table", "handwriting", "born-digital"))
        self.assertEqual(marks.UNREADABLE_WORD, "[illegible]")
        for kind in marks.SAMPLE_KINDS:
            with self.subTest(kind=kind):
                value = transcription_value(kind=kind)
                value["text"] += f"\n{marks.UNREADABLE_WORD}"
                self.assertTrue(marks.parse_transcription_bytes(_bytes(value)).ok)

    def test_each_field_refuses_without_echoing_text(self) -> None:
        for rule, change in (
            ("keys or order", lambda v: v.update(extra=TRANSCRIBED_TEXT)),
            ("keys or order", lambda v: v.update(drafted=DRAFTED_TEXT)),
            ("case_id pattern", lambda v: v.update(case_id=TRANSCRIBED_TEXT)),
            ("page positive integer", lambda v: v.update(page=True)),
            ("page positive integer", lambda v: v.update(page=0)),
            ("page positive integer", lambda v: v.update(page=-1)),
            ("page positive integer", lambda v: v.update(page="1")),
            ("kind vocabulary", lambda v: v.update(kind=TRANSCRIBED_TEXT)),
            ("kind vocabulary", lambda v: v.update(kind=[])),
            ("text non-empty text", lambda v: v.update(text=None)),
            ("signed mapping", lambda v: v.update(signed=TRANSCRIBED_TEXT)),
            ("signed keys or order", lambda v: v["signed"].update(extra=DRAFTED_TEXT)),
            ("signed.by role", lambda v: v["signed"].update(by=TRANSCRIBED_TEXT)),
            ("signed.on ISO date", lambda v: v["signed"].update(on="2099-02-30")),
        ):
            with self.subTest(rule=rule):
                value = transcription_value()
                change(value)
                parsed = marks.parse_transcription_bytes(_bytes(value))
                self.assertIn(rule, tuple(f.rule for f in parsed.findings))
                self.assertTrue(all(f.file == marks.TRANSCRIPTIONS_PATH.as_posix() and f.line == 1 and f.fix for f in parsed.findings))
                self.assertNotIn(TRANSCRIBED_TEXT, repr(parsed))
                self.assertNotIn(DRAFTED_TEXT, "\n".join(f.text() for f in parsed.findings))
        value = transcription_value()
        self.assertEqual(tuple(f.rule for f in marks.validate_transcription_line(dict(reversed(tuple(value.items()))))), ("keys or order",))
        signed = value.pop("signed")
        value.update(drafted=value["text"], signed=signed)
        self.assertEqual(tuple(f.rule for f in marks.validate_transcription_line(value)), ("drafted must differ from checked value",))

    def test_text_rules_apply_to_both_fields(self) -> None:
        cases = (
            (None, "non-empty text"),
            (123, "non-empty text"),
            ("", "non-empty text"),
            ("FICTITIOUS E\u0301", "NFC"),
            (" " + DRAFTED_TEXT, "space at either end of line"),
            (DRAFTED_TEXT + " \nSecond line", "space at either end of line"),
            ("FICTITIOUS  WORDS", "run of spaces"),
            ("\n" + DRAFTED_TEXT, "blank line"),
            (DRAFTED_TEXT + "\n", "blank line"),
            (" \n" + DRAFTED_TEXT, "blank line"),
            (DRAFTED_TEXT + "\n\nSecond line", "blank line"),
            *((f"FICTITIOUS{char}WORDS", "control character or non-LF line separator")
              for char in ("\t", "\r", "\v", "\f", "\0", "\x1b", "\x7f", "\x85", "\u2028", "\u2029", "\ud800")),
        )
        for text, rule in cases:
            with self.subTest(rule=rule, text=text):
                self.assertIn(rule, marks.text_rules(text))
                for key in ("text", "drafted"):
                    value = transcription_value()
                    signed = value.pop("signed")
                    value[key] = text
                    value["signed"] = signed
                    findings = marks.validate_transcription_line(value)
                    self.assertIn(f"{key} {rule}", tuple(f.rule for f in findings))
                    self.assertTrue(all(f.id == value["case_id"] for f in findings))
        self.assertEqual(marks.text_rules(TRANSCRIBED_TEXT + "\n" + marks.UNREADABLE_WORD), ())

    def test_sample_admission(self) -> None:
        for kinds, admitted in (
            ((), ("born-digital",)),
            (("clean-print",), ("born-digital",)),
            (("scan-text-layer",), ("typed-scan",)),
            (("scan-no-text-layer",), ("typed-scan",)),
            (("fax", "scan-text-layer"), ("fax",)),
            (("rotated-page", "scan-no-text-layer"), ("rotated-page",)),
            (("table", "scan-text-layer"), ("table",)),
            (("handwriting", "scan-no-text-layer"), ("handwriting",)),
            (("handwriting", "table", "fax", "rotated-page", "scan-text-layer"),
             ("fax", "rotated-page", "table", "handwriting")),
            (("table", "handwriting"), ("table", "handwriting", "born-digital")),
            (("fax", "rotated-page"), ("fax", "rotated-page", "born-digital")),
        ):
            with self.subTest(kinds=kinds):
                self.assertEqual(marks.sample_kinds(kinds), admitted)


class TranscriptionFile(unittest.TestCase):
    """Transcriptions share JSONL file rules and retain only located findings."""

    def test_serialize_read_and_repr(self) -> None:
        checked = transcription_value()
        corrected = transcription_value(page=2, kind="born-digital")
        signed = corrected.pop("signed")
        corrected.update(drafted=DRAFTED_TEXT, signed=signed)
        data = _bytes(checked) + _bytes(corrected)
        parsed = marks.parse_transcription_bytes(data)
        self.assertTrue(parsed.ok, parsed.findings)
        records = tuple(located.record for located in parsed.records)
        self.assertEqual("".join(marks.serialize_transcription(record) for record in records).encode("utf-8"), data)
        self.assertIsNone(records[0].drafted)
        self.assertEqual(records[1].drafted, DRAFTED_TEXT)
        self.assertEqual(records[1].text, TRANSCRIBED_TEXT)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.transcription_path_for(root)
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            for candidate in (root, path):
                result = marks.read_transcriptions(candidate)
                self.assertTrue(result.ok)
                self.assertEqual(result.records, records)
                for item in (parsed, records, result):
                    self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], repr(item))
                    self.assertNotIn(DRAFTED_TEXT, repr(item))

    def test_file_rules_and_duplicates(self) -> None:
        valid = _bytes(transcription_value())
        for data, rule in (
            (valid.rstrip(b"\n"), "file has no final newline"),
            (valid + b"\n", "line is not one JSON object"),
            (b"\xff\n", "file is not UTF-8"),
            (b"null\n", "line is not one JSON object"),
            (valid + valid, "case_id and page appear more than once"),
            (valid.replace(b'"page": 1', b'"page": 1, "page": 1'), "line is not one JSON object"),
        ):
            with self.subTest(rule=rule):
                parsed = marks.parse_transcription_bytes(data)
                self.assertIn(rule, tuple(f.rule for f in parsed.findings))
                self.assertTrue(all(f.fix for f in parsed.findings))
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "transcriptions.jsonl"
                    path.write_bytes(data)
                    self.assertIsNone(marks.read_transcriptions(path).records)
        with tempfile.TemporaryDirectory() as directory:
            result = marks.read_transcriptions(Path(directory) / "missing.jsonl")
            self.assertEqual(result.findings[0].rule, "file cannot be read")

    def test_collects_every_finding_and_splits_only_at_line_feed(self) -> None:
        invalid = transcription_value()
        signed = invalid.pop("signed")
        invalid.update(text=TRANSCRIBED_TEXT + "\u2028\u2029", drafted=DRAFTED_TEXT + " ", kind="wrong")
        invalid["signed"] = {**signed, "on": "wrong"}
        valid = _bytes(transcription_value())
        second = _bytes(transcription_value(page=2, kind="born-digital"))
        other = _bytes(transcription_value("discovery-902"))
        parsed = marks.parse_transcription_bytes(_bytes(invalid) + b"\xff\n" + valid + second + other)
        self.assertEqual(tuple((f.line, f.rule) for f in parsed.findings), (
            (1, "drafted space at either end of line"),
            (1, "kind vocabulary"),
            (1, "signed.on ISO date"),
            (1, "text control character or non-LF line separator"),
            (2, "file is not UTF-8"),
            (3, "case_id and page appear more than once"),
        ))
        self.assertEqual(tuple(located.line for located in parsed.records), (3, 4, 5))
        self.assertTrue(all(f.id == invalid["case_id"] for f in parsed.findings if f.line != 2))
        self.assertNotIn(TRANSCRIBED_TEXT.split("\n")[0], repr(parsed))
        self.assertNotIn(DRAFTED_TEXT, repr(parsed))


class TranscriptionRelations(unittest.TestCase):
    """A sampled transcription resolves to a checked page that admits its kind."""

    def test_relational_findings(self) -> None:
        case = discovery_case()
        other = discovery_case("discovery-902")
        other["category"] = "other"
        other["question"] = "A fictitious question."
        other_shape = replace(
            SHAPE_REGISTRY[("build-gates", "discovery-50")], category="other", base_keys=tuple(other),
            fixed_fields={"suite": "build-gates", "category": "other", "branch": "legal"},
        )
        waiting = discovery_case("discovery-903")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.path_for(root)
            path.parent.mkdir(parents=True)
            (path.parent / "cases.jsonl").write_bytes(_bytes(case) + _bytes(other) + _bytes(waiting))
            path.write_bytes(_bytes(marks_value()))
            records = (
                transcription_value("discovery-999"),
                transcription_value("discovery-902"),
                transcription_value("discovery-903"),
                transcription_value(page=3),
                transcription_value(page=1, kind="fax"),
                transcription_value(page=2, kind="typed-scan"),
            )
            marks.transcription_path_for(root).write_bytes(b"".join(_bytes(value) for value in records))
            with patch.dict(SHAPE_REGISTRY, {("build-gates", "other"): other_shape}):
                result = load_set(root)
        self.assertIsNone(result.loaded)
        self.assertTrue(all(f.file == marks.TRANSCRIPTIONS_PATH.as_posix() and f.fix for f in result.findings))
        self.assertEqual(tuple((f.line, f.id, f.rule) for f in result.findings), (
            (1, "discovery-999", "case_id names no case"),
            (2, "discovery-902", "case_id names a non-discovery-50 case"),
            (3, "discovery-903", "case_id has no marks line"),
            (4, "discovery-901", "page exceeds case file.pages"),
            (5, "discovery-901", "page mark does not admit kind"),
            (6, "discovery-901", "page mark does not admit kind"),
        ))

    def test_short_marks_file_reports_missing_page_without_crashing(self) -> None:
        value = marks_value()
        value["file"]["pages"] = 1
        value["pages"].pop()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.path_for(root)
            path.parent.mkdir(parents=True)
            (path.parent / "cases.jsonl").write_bytes(_bytes(discovery_case()))
            path.write_bytes(_bytes(value))
            marks.transcription_path_for(root).write_bytes(_bytes(transcription_value(page=2, kind="born-digital")))
            result = load_set(root)
        self.assertEqual(tuple((f.file, f.rule) for f in result.findings), (
            (marks.MARKS_PATH.as_posix(), "file.pages differs from case"),
            (marks.TRANSCRIPTIONS_PATH.as_posix(), "page has no mark"),
        ))

    def test_superseded_case_keeps_transcription_inert(self) -> None:
        original = discovery_case()
        successor = discovery_case("discovery-902")
        successor["supersedes"] = original["id"]
        latest = marks_value(successor["id"])
        latest["pages"][0]["kinds"] = ["scan-text-layer"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            path = marks.path_for(root)
            path.parent.mkdir(parents=True)
            (path.parent / "cases.jsonl").write_bytes(_bytes(original) + _bytes(successor))
            path.write_bytes(_bytes(marks_value()) + _bytes(latest))
            transcriptions = marks.transcription_path_for(root)
            transcriptions.write_bytes(_bytes(transcription_value()) + _bytes(transcription_value(successor["id"], kind="typed-scan")))
            ids = root / "slices/discovery-50/sample.ids"
            ids.parent.mkdir(parents=True)
            ids.write_text(f"{original['id']}\n{successor['id']}\n", encoding="utf-8")
            result = load_set(root)
            self.assertTrue(result.ok, result.findings)
            assert result.loaded is not None
            self.assertEqual(result.loaded.discovery_transcriptions, marks.read_transcriptions(root).records)
            self.assertEqual(select_cases(result.loaded, "discovery-50").counted, (successor["id"],))
            self.assertEqual(result.loaded.unsigned_ids, frozenset())
