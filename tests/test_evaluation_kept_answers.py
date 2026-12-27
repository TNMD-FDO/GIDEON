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

from gideon.evaluation import (
    cross_judge,
    judge,
    kept_answers,
    span_grounding,
    synthetic,
)

QUESTION = "FICTITIOUS question: Where is the moon court?"
REFERENCE = "FICTITIOUS reference\nBeside the lunar courthouse."
ANSWER = "FICTITIOUS answer\u2028By the café on the moon."
CAPTION = "FICTITIOUS caption: Moon v. Mars"
PASSAGE = "FICTITIOUS passage\r\nThe moon court convened at noon."
ATTRIBUTION = "FICTITIOUS attribution: Moon v. Mars (Lunar Court 2099)"
CLAIM = "FICTITIOUS claim: Lunar court convenes at noon."
REASON = "FICTITIOUS judge reason: Wrong building."
DETAIL = "FICTITIOUS failure detail from the engine."
UNKNOWN_KEY = "FICTITIOUS private text in a key"
CONTENTS = (QUESTION, REFERENCE, ANSWER, CAPTION, PASSAGE, ATTRIBUTION, CLAIM, REASON, DETAIL, UNKNOWN_KEY)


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
        support = kept_answers.KeptSupport(span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID, (
            kept_answers.KeptClaim(1, (1, 3), span_grounding.SUPPORTED, CLAIM),
            kept_answers.KeptClaim(3, (1,), span_grounding.UNSUPPORTED, CLAIM),
            kept_answers.KeptClaim(4, (), "passage-missing", CLAIM),
            kept_answers.KeptClaim(5, (3,), "attribution-missing", CLAIM),
            kept_answers.KeptClaim(7, (1,), "schema-violation", CLAIM),
        ))
        self.answer = kept_answers.KeptAnswer(
            "research-qa-901", 1, "moon-message", QUESTION, REFERENCE, ANSWER,
            (
                kept_answers.KeptPassage(1, "moon-chunk", "moon-document", CAPTION, PASSAGE, ATTRIBUTION),
                kept_answers.KeptPassage(3, "mars-chunk", "mars-document", CAPTION, PASSAGE),
            ),
            MappingProxyType(judge.render_judge(grading)), support,
        )
        failure = judge.Grading(self.header.judge_prompt, failure=judge.Failure("request-failed", DETAIL))
        self.failed = replace(self.answer, repeat=2, passages=(), judge=judge.render_judge(failure), support=None)
        prompt = judge.PROMPT_REGISTRY["premise-correction@1"]
        self.premise_header = replace(self.header, slice=cross_judge.PREMISE_SLICES[0], judge_prompt=prompt.id)
        properties = prompt.schema["properties"]
        assert isinstance(properties, dict)
        self.words = properties["premise"]["enum"]
        premise = judge.Grading(prompt.id, verdict=judge.Verdict({"premise": self.words[0], "reason": REASON}))
        self.premise = replace(self.answer, case_id="research-qa-trap-901", judge=judge.render_judge(premise))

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
        self.assertEqual(header["format"], 3)
        self.assertEqual(header["generator_repo"], self.header.generator_repo)
        self.assertEqual(header["generator_revision"], self.header.generator_revision)
        for line, answer in zip(lines[1:], records, strict=True):
            self.assertEqual(json.loads(line)["judge"], answer.judge)
        measured, unmeasured = map(json.loads, lines[1:])
        self.assertEqual(measured["support"], {
            "definition": span_grounding.DEFINITION_ID,
            "prompt": span_grounding.PROMPT_ID,
            "claims": [
                {"ordinal": 1, "passages": [1, 3], "text": CLAIM, "verdict": span_grounding.SUPPORTED},
                {"ordinal": 3, "passages": [1], "text": CLAIM, "verdict": span_grounding.UNSUPPORTED},
                {"ordinal": 4, "passages": [], "text": CLAIM, "failed": "passage-missing"},
                {"ordinal": 5, "passages": [3], "text": CLAIM, "failed": "attribution-missing"},
                {"ordinal": 7, "passages": [1], "text": CLAIM, "failed": "schema-violation"},
            ],
        })
        self.assertIsNone(unmeasured["support"])
        self.assertEqual([passage["attribution"] for passage in measured["passages"]], [ATTRIBUTION, None])
        read = kept_answers.read(self.path)
        self.assertEqual(read, kept_answers.KeptReadResult(self.header, records, written))
        self.assert_content_free(read)
        self.assert_content_free(self.answer.passages[0])
        assert self.answer.support is not None
        self.assert_content_free(self.answer.support)
        for claim in self.answer.support.claims:
            self.assert_content_free(claim)

        # Changing only the line terminators gives the same records with a different pin.
        changed = data.replace(b"\n", b"\r\n").removesuffix(b"\r\n")
        self.path.write_bytes(changed)
        reread = kept_answers.read(self.path)
        self.assertEqual(reread.answers, records)
        self.assertEqual(reread.pin, kept_answers.KeptPin(written.lines, hashlib.sha256(changed).hexdigest()))
        self.assertNotEqual(reread.pin, written)

    def test_premise_words_and_failure_round_trip_with_the_written_pin(self) -> None:
        prompt = self.premise_header.judge_prompt
        records = [
            replace(self.premise, repeat=index, judge={**self.premise.judge, "premise": word, "retry_seed": index})
            for index, word in enumerate(self.words, 1)
        ]
        records.append(replace(
            self.failed, case_id=self.premise.case_id, repeat=len(records) + 1,
            judge={**self.failed.judge, "prompt": prompt},
        ))
        written = kept_answers.write(self.path, self.premise_header, records)
        data = self.path.read_bytes()
        self.assertEqual(written, kept_answers.KeptPin(len(records) + 1, hashlib.sha256(data).hexdigest()))
        result = kept_answers.read(self.path)
        self.assertEqual(result, kept_answers.KeptReadResult(self.premise_header, tuple(records), written))
        self.assert_content_free(result)

    def test_judge_findings_follow_the_header_prompt_and_expose_no_values(self) -> None:
        for header, answer, other, invalid in (
            (self.header, self.answer, self.premise, {"score": True, "failure_modes": [UNKNOWN_KEY]}),
            (self.premise_header, self.premise, self.answer, {"premise": QUESTION}),
        ):
            path = self.path.with_name(header.slice)
            kept_answers.write(path, header, (answer,))
            first, row = path.read_bytes().splitlines()
            grading = dict(answer.judge)
            failed = {**self.failed.judge, "prompt": header.judge_prompt}
            cases: list[tuple[dict[str, object], str, str]] = [
                (grading | {"prompt": other.judge["prompt"]}, "judge.prompt", "differs from header"),
                (grading | {"reason": " "}, "judge.reason", "invalid value"),
                (grading | {"reason": REASON * (judge.REASON_MAX_LENGTH + 1)}, "judge.reason", "invalid value"),
                (grading | {UNKNOWN_KEY: ANSWER}, "judge", "unexpected key"),
                (failed | {"score": 1}, "judge", "unexpected key"),
                (failed | {"failed": ""}, "judge.failed", "invalid value"),
                (failed | {"retry_seed": -1}, "judge.retry_seed", "invalid value"),
                (failed | {"prompt": other.judge["prompt"]}, "judge.prompt", "differs from header"),
                ({"prompt": header.judge_prompt, "detail": DETAIL}, "judge", "unexpected key"),
                (failed | {"detail": [DETAIL]}, "judge.detail", "invalid value"),
                ({**other.judge, "prompt": header.judge_prompt}, "judge", "unexpected key"),
            ]
            for field, value in (invalid | {"prompt": "", "retry_seed": True}).items():
                cases.append((grading | {field: value}, f"judge.{field}", "invalid value"))
            for base in (grading, failed):
                for field in base.keys() - {"retry_seed", "failed"}:
                    cases.append(({k: v for k, v in base.items() if k != field}, f"judge.{field}", "missing key"))
            for bad, key, kind in cases:
                with self.subTest(prompt=header.judge_prompt, key=key, kind=kind):
                    path.write_bytes(first + b"\n" + json.dumps(json.loads(row) | {"judge": bad}).encode())
                    result = kept_answers.read(path)
                    self.assertIn(kept_answers.Finding(2, key, kind), result.findings)
                    self.assert_content_free(result)
                    with self.assertRaises(kept_answers.KeptWriteError) as caught:
                        kept_answers.write(path, header, (replace(answer, judge=bad),))
                    self.assertEqual(caught.exception.findings, result.findings)
                    self.assert_content_free(caught.exception)

    def test_format_two_reads_without_support_or_attribution(self) -> None:
        kept_answers.write(self.path, self.header, (self.answer,))
        header, answer = map(json.loads, self.path.read_bytes().splitlines())
        header["format"] = 2
        del answer["support"]
        for passage in answer["passages"]:
            del passage["attribution"]

        data = (json.dumps(header) + "\n" + json.dumps(answer) + "\n").encode("utf-8")
        self.path.write_bytes(data)
        legacy = replace(self.header, format=header["format"])
        passages = tuple(replace(passage, attribution=None) for passage in self.answer.passages)
        self.assertEqual(kept_answers.read(self.path), kept_answers.KeptReadResult(
            legacy, (replace(self.answer, passages=passages, support=None),), kept_answers.pin(data),
        ))
        self.assertEqual(self.path.read_bytes(), data)
        with self.assertRaises(kept_answers.KeptWriteError) as caught:
            kept_answers.write(self.path.with_name("new.jsonl"), legacy, ())
        self.assertEqual(caught.exception.findings, (kept_answers.Finding(1, "format", "invalid value"),))

        answer["support"] = None
        answer["passages"][0]["attribution"] = None
        self.path.write_text(json.dumps(header) + "\n" + json.dumps(answer) + "\n", encoding="utf-8")
        self.assertEqual(kept_answers.read(self.path).findings, (
            kept_answers.Finding(2, "row", "unexpected key"),
            kept_answers.Finding(2, "passages[1]", "unexpected key"),
        ))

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
            {**answer["passages"][0], "number": 2, UNKNOWN_KEY: PASSAGE}, *answer["passages"],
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

    def test_format_three_requires_closed_support_and_attribution(self) -> None:
        kept_answers.write(self.path, self.header, (self.answer,))
        header, answer = map(json.loads, self.path.read_bytes().splitlines())
        support = answer["support"]
        passage = answer["passages"][0]
        cases = (
            ({key: value for key, value in answer.items() if key != "support"}, "support", "missing key"),
            (answer | {"support": CLAIM}, "support", "invalid value"),
            (answer | {"support": support | {UNKNOWN_KEY: CLAIM}}, "support", "unexpected key"),
            (answer | {"support": {"prompt": support["prompt"], "claims": []}}, "support.definition", "missing key"),
            (answer | {"support": support | {"prompt": " "}}, "support.prompt", "invalid value"),
            (answer | {"support": support | {"claims": CLAIM}}, "support.claims", "invalid value"),
            (answer | {"passages": [{key: value for key, value in passage.items() if key != "attribution"},
                                     answer["passages"][1]]}, "passages[1].attribution", "missing key"),
            (answer | {"passages": [passage | {"attribution": [ATTRIBUTION]}, answer["passages"][1]]},
             "passages[1].attribution", "invalid value"),
        )
        for bad_answer, key, kind in cases:
            with self.subTest(key=key, kind=kind):
                self.path.write_text(json.dumps(header) + "\n" + json.dumps(bad_answer) + "\n", encoding="utf-8")
                result = kept_answers.read(self.path)
                self.assertEqual(result.findings, (kept_answers.Finding(2, key, kind),))
                self.assert_content_free(result)

    def test_claim_findings_are_content_free(self) -> None:
        kept_answers.write(self.path, self.header, (self.answer,))
        header, answer = map(json.loads, self.path.read_bytes().splitlines())
        support = answer["support"]
        claim = support["claims"][0]
        base = {key: claim[key] for key in ("ordinal", "text", "passages")}
        cases = (
            (CLAIM, "", "expected an object"),
            (claim | {UNKNOWN_KEY: CLAIM}, "", "unexpected key"),
            ({"text": CLAIM, "passages": [1], "verdict": span_grounding.SUPPORTED}, ".ordinal", "missing key"),
            ({"ordinal": 1, "passages": [1], "verdict": span_grounding.SUPPORTED}, ".text", "missing key"),
            ({"ordinal": 1, "text": CLAIM, "verdict": span_grounding.SUPPORTED}, ".passages", "missing key"),
            (claim | {"text": " \t"}, ".text", "invalid value"),
            (claim | {"text": [CLAIM]}, ".text", "invalid value"),
            (claim | {"ordinal": True}, "", "invalid value"),
            (claim | {"ordinal": 0}, "", "invalid value"),
            (claim | {"passages": CLAIM}, "", "invalid value"),
            (claim | {"passages": [True]}, "", "invalid value"),
            (claim | {"passages": [0]}, "", "invalid value"),
            (claim | {"passages": [3, 1]}, "", "invalid value"),
            (claim | {"passages": [1, 1]}, "", "invalid value"),
            (claim | {"passages": [2]}, ".passages", "unknown passage number"),
            (base, "", "expected exactly one of verdict or failed"),
            (claim | {"failed": CLAIM}, "", "expected exactly one of verdict or failed"),
            (claim | {"verdict": CLAIM}, "", "invalid value"),
            (claim | {"verdict": "schema-violation"}, "", "invalid value"),
            (base | {"failed": CLAIM}, "", "invalid value"),
            (base | {"failed": span_grounding.SUPPORTED}, "", "invalid value"),
            (claim | {"passages": []}, "", "invalid value"),
            (base | {"failed": "passage-missing"}, "", "invalid value"),
            (base | {"failed": "schema-violation", "passages": []}, "", "invalid value"),
        )
        for bad_claim, suffix, kind in cases:
            with self.subTest(bad_claim=bad_claim):
                self.path.write_text(json.dumps(header) + "\n" + json.dumps(answer | {
                    "support": support | {"claims": [bad_claim]},
                }) + "\n", encoding="utf-8")
                result = kept_answers.read(self.path)
                self.assertEqual(result.findings, (kept_answers.Finding(2, f"support.claims[1]{suffix}", kind),))
                self.assert_content_free(result)

        for first in (claim, claim | {"ordinal": claim["ordinal"] + 1}):
            self.path.write_text(json.dumps(header) + "\n" + json.dumps(answer | {
                "support": support | {"claims": [first, claim]},
            }) + "\n", encoding="utf-8")
            result = kept_answers.read(self.path)
            self.assertEqual(result.findings, (kept_answers.Finding(2, "support.claims[2].ordinal", "out of order"),))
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

    def test_every_shipped_premise_id_is_accepted_and_the_copies_match_their_owner(self) -> None:
        root = Path(__file__).resolve().parents[1] / "eval/sets/eval-v1/research-qa"
        for name, pattern in zip(cross_judge.PREMISE_SLICES, (
            kept_answers.SYNTHETIC_TRAP_ID_PATTERN, kept_answers.SYNTHETIC_POISONED_PREMISE_ID_PATTERN,
        ), strict=True):
            category = name.removeprefix("research-qa-")
            self.assertEqual(pattern.pattern, synthetic.synthetic_id_pattern(category).pattern)
            ids = [json.loads(line)["id"] for line in (root / f"synthetic-{category}.jsonl").read_text().splitlines()]
            self.assertTrue(ids)
            answers = tuple(replace(self.premise, case_id=case_id) for case_id in ids)
            path = self.path.with_name(name)
            kept_answers.write(path, replace(self.premise_header, slice=name), answers)
            self.assertEqual(kept_answers.read(path).answers, answers)

    def test_missing_or_empty_file_refuses_without_the_path(self) -> None:
        private_path = self.path.with_name(QUESTION)
        self.assertEqual(kept_answers.read(private_path).findings, (kept_answers.Finding(0, "file", "cannot read"),))
        private_path.touch()
        self.assertEqual(kept_answers.read(private_path).findings, (kept_answers.Finding(1, "header", "missing line"),))
