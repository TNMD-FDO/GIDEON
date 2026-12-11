"""Candidates paragraphs and file refusals over invented questions and a fake host."""

import stat
import unittest
from dataclasses import asdict
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

from gideon.evaluation import evalset
from gideon.host.report import Problem
from gideon.improvement.candidatesfile import (
    TAKEN_PATTERN,
    CandidatesHost,
    format_block,
    mark_taken,
    parse_blocks,
    read_blocks,
    read_markers,
    read_text_and_blocks,
)

_ROLE = "CSA-17"
_DATE = date(2040, 2, 29)
_MARKER = f"# reviewed {_ROLE} {_DATE.isoformat()}"
_QUESTION = "Which fictitious lantern signals the tide on an invented moon?"
_BLOCK_ID = "invented-block_A"
_BLOCK_LINE = f"# block {_BLOCK_ID}"
_PATH = Path("/fictitious office/candidate blocks.txt")
_TAKEN_VERSION = "eval-v817"
_TAKEN_MARKER = f"# taken {_TAKEN_VERSION} {_ROLE} {_DATE.isoformat()}"


class ParseBlocks(unittest.TestCase):
    def test_taken_marker_keeps_review_metadata_with_or_without_flags(self) -> None:
        for flags in ((), ("invented_flag", "another_flag")):
            with self.subTest(flags=flags):
                tail = " accept=" + ",".join(flags) if flags else ""
                block, = parse_blocks(f"{_TAKEN_MARKER}{tail}\n{_QUESTION}\n{_BLOCK_LINE}")
                self.assertEqual((block.taken, block.role, block.on), (_TAKEN_VERSION, _ROLE, _DATE.isoformat()))
                self.assertEqual(block.accepted, flags)
                self.assertFalse(block.marker_malformed)
                self.assertIsNone(block.finding)
                self.assertEqual(block.question, _QUESTION)
                self.assertNotIn(_QUESTION, repr(block))

    def test_taken_version_uses_the_eval_set_loader_shape(self) -> None:
        self.assertIn(f"(?P<taken>{evalset.VERSION_PATTERN.pattern})", TAKEN_PATTERN.pattern)

    def test_writer_blocks_with_and_without_sources(self) -> None:
        other_id = "invented-block_B"
        source_ids = ("invented-source_Z", "invented-source_A")
        first = format_block(_ROLE, _DATE, _QUESTION, _BLOCK_ID)
        second = format_block(_ROLE, _DATE, _QUESTION, other_id, source_ids=source_ids)
        second = second.replace(_MARKER, f"{_MARKER} accept=invented_Z,invented_A", 1)

        plain, keeper = parse_blocks(first + " \t\n" + second)

        for block, index, line, block_id in ((plain, 1, 1, _BLOCK_ID), (keeper, 2, 5, other_id)):
            with self.subTest(index=index):
                self.assertEqual((block.index, block.first_line), (index, line))
                self.assertEqual((block.role, block.on), (_ROLE, _DATE.isoformat()))
                self.assertEqual(block.question, _QUESTION)
                self.assertEqual(block.block_id, block_id)
                self.assertFalse(block.marker_malformed)
                self.assertIsNone(block.finding)
                self.assertEqual(repr(block), f"CandidateBlock(index={index}, block_id={block_id!r})")
        self.assertEqual((plain.accepted, plain.source_ids), ((), ()))
        self.assertEqual(keeper.accepted, ("invented_Z", "invented_A"))
        self.assertEqual(keeper.source_ids, source_ids)

    def test_closed_structural_findings(self) -> None:
        valid = f"{_QUESTION}\n{_BLOCK_LINE}"
        cases = (
            (_BLOCK_LINE, "no-question"),
            (f"  # {_QUESTION}\n{_BLOCK_LINE}", "no-question"),
            (f"{_QUESTION}\t\n{_BLOCK_LINE}", "no-question"),
            (f"{_QUESTION}\u2028\n{_BLOCK_LINE}", "no-question"),
            (f"{_QUESTION}\nA second invented line?\n{_BLOCK_LINE}", "question-lines"),
            (_QUESTION, "no-block-id"),
            (f"{_QUESTION}\n# block invented.invalid", "no-block-id"),
            (f"{valid}\n# sources", "sources-malformed"),
            (f"{valid}\n# sources invented.invalid", "sources-malformed"),
            (f"{valid}\n# sources invented-source  other-source", "sources-malformed"),
            (f"{valid}\n# sources invented-source invented-source", "sources-malformed"),
            (f"{valid}\n# invented extra marker", "extra-lines"),
            (f"{valid}\nA trailing invented line?", "extra-lines"),
            (f"{valid}\n# sources invented-source\n# sources other-source", "extra-lines"),
            (f"{_QUESTION}\n# sources invented-source\n{_BLOCK_LINE}", "extra-lines"),
        )
        for body, finding in cases:
            with self.subTest(finding=finding):
                block, = parse_blocks(f"{_MARKER}\n{body}\n")
                self.assertEqual(block.finding, finding)
                self.assertNotIn(_QUESTION, repr(block))

    def test_later_paragraph_repeats_id_even_if_earlier_paragraph_is_invalid(self) -> None:
        first = f"{_MARKER}\n{_BLOCK_LINE}\n"
        second = format_block(_ROLE, _DATE, _QUESTION, _BLOCK_ID)
        missing_question, repeated = parse_blocks(f"{first}\n{second}")
        self.assertEqual(missing_question.finding, "no-question")
        self.assertEqual(repeated.block_id, missing_question.block_id)
        self.assertEqual(repeated.finding, "block-id-repeated")
        self.assertEqual((repeated.index, repeated.first_line), (2, 4))
        self.assertNotIn(_QUESTION, repr(repeated))

    def test_absent_and_malformed_markers(self) -> None:
        markers = (
            "",
            f"# {_QUESTION}\n",
            f"# reviewed invented-role-1 {_DATE.isoformat()}\n",
            f"# reviewed {_ROLE} 2040-02-30\n",
            f"# reviewed {_ROLE} {_DATE.isoformat().replace('-', '')}\n",
            f"{_MARKER} accept=invented,invented\n",
            f"{_MARKER} accept=invented,\n",
        )
        for case, marker in enumerate(markers):
            with self.subTest(case=case):
                block, = parse_blocks(f"{marker}{_QUESTION}\n{_BLOCK_LINE}")
                self.assertIs(block.marker_malformed, bool(marker))
                self.assertEqual((block.role, block.on, block.accepted), (None, None, ()))
                self.assertEqual((block.question, block.block_id), (_QUESTION, _BLOCK_ID))
                self.assertIsNone(block.finding)
                self.assertNotIn(_QUESTION, repr(block))

    def test_bom_and_crlf_preserve_physical_line_numbers(self) -> None:
        source = format_block(_ROLE, _DATE, _QUESTION, _BLOCK_ID)
        block, = parse_blocks("\ufeff\r\n \r\n" + source.replace("\n", "\r\n"))
        self.assertEqual((block.index, block.first_line), (1, 3))
        self.assertEqual(block.question, _QUESTION)
        self.assertIsNone(block.finding)
        self.assertEqual(parse_blocks("\ufeff" + source.replace("\n", "\r\n")), parse_blocks(source))
        self.assertEqual(parse_blocks("\ufeff\r\n \t\r\n"), ())


class ReadBlocks(unittest.TestCase):
    def setUp(self) -> None:
        self.host = Mock(spec=CandidatesHost)
        self.host.stat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755)
        self.host.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)
        self.text = format_block(_ROLE, _DATE, _QUESTION, _BLOCK_ID)
        self.host.read_bytes.return_value = ("\ufeff" + self.text.replace("\n", "\r\n")).encode("utf-8")

    def test_checks_state_then_reads_and_parses_bytes(self) -> None:
        self.assertEqual(read_blocks(self.host, _PATH), parse_blocks(self.text))
        self.assertEqual(self.host.mock_calls, [call.stat(_PATH.parent), call.lstat(_PATH), call.read_bytes(_PATH)])

    def test_marker_read_agrees_with_blocks_without_returning_question_text(self) -> None:
        cases = (
            ("reviewed", f"{_MARKER}\n"),
            ("taken", f"{_TAKEN_MARKER} accept=invented_flag\n"),
            ("malformed", f"# {_QUESTION}\n"),
            ("none", ""),
        )
        paragraphs = [
            f"{first_line}{_QUESTION}\n# block {_BLOCK_ID}-{index}"
            for index, (_, first_line) in enumerate(cases, 1)
        ]
        text = "\ufeff" + "\n \n\n".join(paragraphs).replace("\n", "\r\n")
        self.host.read_bytes.return_value = text.encode("utf-8")
        markers = read_markers(self.host, _PATH)
        assert not isinstance(markers, Problem)
        blocks = parse_blocks(text)

        self.assertEqual(self.host.mock_calls, [call.stat(_PATH.parent), call.lstat(_PATH), call.read_bytes(_PATH)])
        for block, marker, (kind, _) in zip(blocks, markers, cases, strict=True):
            with self.subTest(index=block.index, kind=kind):
                self.assertEqual(block.question, _QUESTION)
                self.assertEqual(block.marker_malformed, kind == "malformed")
                self.assertEqual(block.role is not None, kind in ("reviewed", "taken"))
                self.assertEqual(asdict(marker), {
                    "index": block.index,
                    "kind": kind,
                    "on": date.fromisoformat(block.on) if kind == "reviewed" and block.on else None,
                    "version": block.taken,
                })
                self.assertNotIn(_QUESTION, repr(marker))

    def test_absent_file_reads_as_no_blocks(self) -> None:
        self.host.lstat.side_effect = FileNotFoundError(_PATH)
        self.host.read_bytes.side_effect = FileNotFoundError(_PATH)
        self.assertEqual(read_blocks(self.host, _PATH), ())

    def test_refuses_unsafe_file_before_reading(self) -> None:
        for mode, uid, problem in (
            (stat.S_IFLNK | 0o600, 0, "symbolic link"),
            (stat.S_IFDIR | 0o600, 0, "regular file"),
            (stat.S_IFREG | 0o644, 0, "owned by root"),
            (stat.S_IFREG | 0o600, 17, "owned by root"),
        ):
            with self.subTest(mode=mode, uid=uid):
                self.host.lstat.return_value = SimpleNamespace(st_mode=mode, st_uid=uid)
                self.assert_problem(problem, "then retry.")
        self.host.read_bytes.assert_not_called()

    def test_refuses_unavailable_directory_before_inspecting_file(self) -> None:
        self.host.stat.side_effect = FileNotFoundError(_PATH.parent)
        self.assert_problem("is unavailable", "apply")
        self.host.lstat.assert_not_called()
        self.host.read_bytes.assert_not_called()

    def test_refuses_invalid_utf8_and_unreadable_bytes_without_content(self) -> None:
        self.host.read_bytes.return_value = self.text.encode("utf-8") + b"\xff"
        self.assert_problem("not UTF-8", "Save")
        self.host.read_bytes.side_effect = PermissionError(_QUESTION)
        self.assert_problem("could not read", "sudo")

    def test_mark_taken_replaces_only_the_selected_marker_prefix(self) -> None:
        tail = f" accept=invented_flag,another_flag\r\n{_QUESTION}\r\n{_BLOCK_LINE}\r\n"
        unselected = f"{_MARKER}\r\n{_QUESTION}\r\n# block invented-unselected"
        original = f"\ufeff{_MARKER}{tail}\r\n{unselected}".encode()
        self.host.read_bytes.return_value = original
        reading = read_text_and_blocks(self.host, _PATH)
        assert not isinstance(reading, Problem)
        self.assertEqual(reading.text.encode(), original)
        self.assertEqual(len(reading.blocks), 2)
        self.assertNotIn(_QUESTION, repr(reading))

        self.assertIsNone(mark_taken(self.host, _PATH, reading.text, reading.blocks[:1], _TAKEN_VERSION))
        self.host.write_text.assert_called_once()
        path, text = self.host.write_text.call_args.args
        self.assertEqual(path, _PATH)
        self.assertEqual(self.host.write_text.call_args.kwargs, {"mode": 0o600})
        self.assertEqual(text.encode(), f"\ufeff{_TAKEN_MARKER}{tail}\r\n{unselected}".encode())

    def test_mark_taken_refuses_changed_bytes_before_writing(self) -> None:
        reading = read_text_and_blocks(self.host, _PATH)
        assert not isinstance(reading, Problem)
        self.host.read_bytes.return_value = reading.text.replace("\r\n", "\n", 1).encode()

        result = mark_taken(self.host, _PATH, reading.text, reading.blocks, _TAKEN_VERSION)

        assert isinstance(result, Problem)
        self.assertIn("changed since it was read", result.problem)
        self.assertIn("Read the candidates file again", result.fix)
        self.assertNotIn(_QUESTION, result.problem)
        self.assertNotIn(_QUESTION, result.fix)
        self.assertNotIn(_QUESTION, repr(result))
        self.host.write_text.assert_not_called()

    def test_mark_taken_write_failure_returns_an_access_fix_without_question_text(self) -> None:
        reading = read_text_and_blocks(self.host, _PATH)
        assert not isinstance(reading, Problem)
        self.host.write_text.side_effect = PermissionError(_QUESTION)

        result = mark_taken(self.host, _PATH, reading.text, reading.blocks, _TAKEN_VERSION)

        assert isinstance(result, Problem)
        self.assertIn(f"could not mark blocks in the candidates file at {_PATH}", result.problem)
        self.assertIn("Check write access to the directory", result.fix)
        self.assertNotIn(_QUESTION, result.problem)
        self.assertNotIn(_QUESTION, result.fix)
        self.assertNotIn(_QUESTION, repr(result))
        self.host.write_text.assert_called_once()

    def test_mark_taken_with_an_empty_selection_writes_nothing(self) -> None:
        reading = read_text_and_blocks(self.host, _PATH)
        assert not isinstance(reading, Problem)

        self.assertIsNone(mark_taken(self.host, _PATH, reading.text, (), _TAKEN_VERSION))

        self.host.write_text.assert_not_called()

    def assert_problem(self, problem: str, fix: str) -> None:
        result = read_blocks(self.host, _PATH)
        assert isinstance(result, Problem)
        self.assertIn(problem, result.problem)
        self.assertIn(fix, result.fix)
        self.assertNotIn(_QUESTION, repr(result))
