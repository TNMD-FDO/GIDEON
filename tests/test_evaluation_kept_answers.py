"""The kept JSONL format, its byte pin, and its content-free refusals."""

import hashlib
import json
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

from gideon.evaluation import judge, kept_answers, synthetic

QUESTION = "FICTITIOUS question: Where is the moon court?"
REFERENCE = "FICTITIOUS reference\nBeside the lunar courthouse."
ANSWER = "FICTITIOUS answer\u2028By the café on the moon."
CAPTION = "FICTITIOUS caption: Moon v. Mars"
PASSAGE = "FICTITIOUS passage\r\nThe moon court convened at noon."
REASON = "FICTITIOUS judge reason: Wrong building."
DETAIL = "FICTITIOUS failure detail from the engine."
UNKNOWN_KEY = "FICTITIOUS private text in a key"
CONTENTS = (QUESTION, REFERENCE, ANSWER, CAPTION, PASSAGE, REASON, DETAIL, UNKNOWN_KEY)


class KeptAnswers(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "kept.jsonl"
        self.header = kept_answers.KeptHeader(
            kept_answers.FORMAT, "fictitious-run", "research-qa-synthesis",
            judge.PROMPT_REGISTRY["synthesis@2"].id, "0.0.0-fictitious",
            generator_repo="example/fictitious-kept-generator", generator_revision="a1" * 20,
        )
        grading = judge.Grading(self.header.judge_prompt, verdict=judge.Verdict({
            "score": 1, "reason": REASON, "failure_modes": [judge.FAILURE_MODES[0]],
        }), retry_seed=42)
        self.answer = kept_answers.KeptAnswer(
            "research-qa-901", 1, "moon-message", QUESTION, REFERENCE, ANSWER,
            (kept_answers.KeptPassage(1, "moon-chunk", "moon-document", CAPTION, PASSAGE),),
            MappingProxyType(judge.render_judge(grading)),
        )
        failure = judge.Grading(self.header.judge_prompt, failure=judge.Failure("request-failed", DETAIL))
        self.failed = replace(self.answer, repeat=2, passages=(), judge=judge.render_judge(failure))

    def assert_content_free(self, value: object) -> None:
        for text in CONTENTS:
            self.assertNotIn(text.splitlines()[0], str(value))
            self.assertNotIn(repr(text)[1:-1], repr(value))

    def test_round_trip_matches_the_judge_row_and_pins_the_written_bytes(self) -> None:
        records = (self.answer, self.failed)
        written = kept_answers.write(self.path, self.header, iter(records))
        data = self.path.read_bytes()
        lines = data.splitlines()
        self.assertEqual(kept_answers.KeptPin(len(lines), hashlib.sha256(data).hexdigest()), written)
        self.assertEqual(kept_answers.pin(data), written)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        header = json.loads(lines[0])
        self.assertEqual(header["format"], 2)
        self.assertEqual(header["generator_repo"], self.header.generator_repo)
        self.assertEqual(header["generator_revision"], self.header.generator_revision)
        for line, answer in zip(lines[1:], records, strict=True):
            self.assertEqual(json.loads(line)["judge"], answer.judge)
        read = kept_answers.read(self.path)
        self.assertEqual(read, kept_answers.KeptReadResult(self.header, records, written))
        self.assert_content_free(read)
        self.assert_content_free(self.answer.passages[0])

        # Changing only the line terminators gives the same records with a different pin.
        changed = data.replace(b"\n", b"\r\n").removesuffix(b"\r\n")
        self.path.write_bytes(changed)
        reread = kept_answers.read(self.path)
        self.assertEqual(reread.answers, records)
        self.assertEqual(reread.pin, kept_answers.KeptPin(written.lines, hashlib.sha256(changed).hexdigest()))
        self.assertNotEqual(reread.pin, written)

    def test_format_one_header_is_refused(self) -> None:
        kept_answers.write(self.path, self.header, ())
        header = json.loads(self.path.read_bytes())
        header["format"] = 1
        del header["generator_repo"], header["generator_revision"]
        self.path.write_text(json.dumps(header) + "\n", encoding="utf-8")
        self.assertEqual(kept_answers.read(self.path), kept_answers.KeptReadResult(findings=(
            kept_answers.Finding(1, "format", "invalid value"),
            kept_answers.Finding(1, "generator_repo", "missing key"),
            kept_answers.Finding(1, "generator_revision", "missing key"),
        )))

    def test_malformed_generator_pins_are_refused_by_the_writer_and_reader(self) -> None:
        kept_answers.write(self.path, self.header, ())
        header = self.path.read_text(encoding="utf-8")
        for field, value in (
            ("generator_repo", "fictitious-unqualified-name"),
            ("generator_repo", 42),
            ("generator_revision", self.header.generator_revision.upper()),
            ("generator_revision", "fictitious-branch"),
        ):
            with self.subTest(field=field, value=value):
                malformed = json.loads(header)
                malformed[field] = value
                self.path.write_text(json.dumps(malformed) + "\n", encoding="utf-8")
                findings = (kept_answers.Finding(1, field, "invalid value"),)
                self.assertEqual(kept_answers.read(self.path), kept_answers.KeptReadResult(findings=findings))
                with self.assertRaises(kept_answers.KeptWriteError) as caught:
                    kept_answers.write(self.path, kept_answers.KeptHeader(**malformed), ())
                self.assertEqual(caught.exception.findings, findings)

    def test_read_collects_closed_shape_and_duplicate_findings_without_values(self) -> None:
        kept_answers.write(self.path, self.header, (self.answer,))
        header, answer = map(json.loads, self.path.read_bytes().splitlines())
        header["format"] = True
        header[UNKNOWN_KEY] = QUESTION
        first = {**answer, "passages": [
            {**answer["passages"][0], "number": 2, UNKNOWN_KEY: PASSAGE}, answer["passages"][0],
        ]}
        second = {**answer, "question": [QUESTION], "judge": {
            **answer["judge"], "score": True, "failure_modes": [UNKNOWN_KEY], UNKNOWN_KEY: REASON,
        }}
        del second["reference"]
        data = b"\n".join(json.dumps(record).encode() for record in (header, first, second))
        self.path.write_bytes(data + b'\n{"answer": "FICTITIOUS", "answer": 2}\n\xff\n')

        result = kept_answers.read(self.path)
        self.assertIsNone(result.header)
        self.assertEqual(result.answers, ())
        self.assertIsNone(result.pin)
        self.assertCountEqual(result.findings, (
            kept_answers.Finding(1, "row", "unexpected key"),
            kept_answers.Finding(1, "format", "invalid value"),
            kept_answers.Finding(2, "passages[1]", "unexpected key"),
            kept_answers.Finding(2, "passages[2].number", "out of order"),
            kept_answers.Finding(3, "case_id, repeat", "duplicate case and repeat"),
            kept_answers.Finding(3, "question", "invalid value"),
            kept_answers.Finding(3, "reference", "missing key"),
            kept_answers.Finding(3, "judge", "unexpected key"),
            kept_answers.Finding(3, "judge.score", "invalid value"),
            kept_answers.Finding(3, "judge.failure_modes", "invalid value"),
            kept_answers.Finding(4, "row", "invalid JSON or duplicate key"),
            kept_answers.Finding(5, "row", "invalid UTF-8"),
        ))
        self.assert_content_free(result)

    def test_write_refuses_bad_answers_with_the_read_findings_before_replacing(self) -> None:
        kept_answers.write(self.path, self.header, (self.answer,))
        original = self.path.read_bytes()
        _, answer_line = original.splitlines()
        bad_judge = {**self.failed.judge, "score": 1, "prompt": "fictitious-other@1"}
        malformed = replace(self.answer, judge=bad_judge)
        bad_file = self.path.with_name("malformed.jsonl")
        bad_file.write_bytes(original + json.dumps({**json.loads(answer_line), "judge": bad_judge}).encode() + b"\n")
        findings = kept_answers.read(bad_file).findings
        self.assertCountEqual(findings, (
            kept_answers.Finding(3, "case_id, repeat", "duplicate case and repeat"),
            kept_answers.Finding(3, "judge", "unexpected key"),
            kept_answers.Finding(3, "judge.prompt", "differs from header"),
        ))
        with self.assertRaises(kept_answers.KeptWriteError) as caught:
            kept_answers.write(self.path, self.header, (self.answer, malformed))
        self.assertEqual(caught.exception.findings, findings)
        self.assertEqual(self.path.read_bytes(), original)
        self.assert_content_free(caught.exception)

    def test_an_occupied_path_is_never_replaced(self) -> None:
        kept_answers.write(self.path, self.header, ())
        original = self.path.read_bytes()
        with self.assertRaises(kept_answers.KeptWriteError) as caught:
            kept_answers.write(self.path, self.header, (self.answer,))
        self.assert_content_free(caught.exception)
        self.assertEqual(caught.exception.findings, (kept_answers.Finding(0, "file", "already exists"),))
        self.assertIn("new path", caught.exception.fix)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_failed_publish_leaves_no_file_and_cleans_the_temporary(self) -> None:
        with (
            patch.object(kept_answers.os, "link", side_effect=OSError(QUESTION)),
            self.assertRaises(kept_answers.KeptWriteError) as caught,
        ):
            kept_answers.write(self.path, self.header, (self.answer,))
        self.assert_content_free(caught.exception)
        self.assertEqual(caught.exception.findings, (kept_answers.Finding(0, "file", "cannot write"),))
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_a_case_id_outside_the_set_shape_is_refused_without_its_value(self) -> None:
        with self.assertRaises(kept_answers.KeptWriteError) as caught:
            kept_answers.write(self.path, self.header, (replace(self.answer, case_id=QUESTION),))
        self.assertEqual(caught.exception.findings, (kept_answers.Finding(2, "case_id", "invalid value"),))
        self.assert_content_free(caught.exception)
        self.assertFalse(self.path.exists())

    def test_every_shipped_synthesis_id_is_accepted_and_the_synthetic_copy_matches_its_owner(self) -> None:
        self.assertEqual(
            kept_answers.SYNTHETIC_SYNTHESIS_ID_PATTERN.pattern, synthetic.synthetic_id_pattern("synthesis").pattern,
        )
        slice_dir = Path(__file__).resolve().parents[1] / "eval/sets/eval-v1/slices/research-qa-synthesis"
        ids = [line for path in sorted(slice_dir.glob("*.ids")) for line in path.read_text().split() if line]
        self.assertTrue(any(case_id.startswith("research-qa-synthesis-") for case_id in ids))
        answers = [replace(self.answer, case_id=case_id) for case_id in ids]
        kept_answers.write(self.path, self.header, answers)
        self.assertEqual(kept_answers.read(self.path).findings, ())

    def test_missing_or_empty_file_refuses_without_the_path(self) -> None:
        private_path = self.path.with_name(QUESTION)
        self.assertEqual(kept_answers.read(private_path).findings, (kept_answers.Finding(0, "file", "cannot read"),))
        private_path.touch()
        self.assertEqual(kept_answers.read(private_path).findings, (kept_answers.Finding(1, "header", "missing line"),))
