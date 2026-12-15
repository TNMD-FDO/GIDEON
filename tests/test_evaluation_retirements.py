"""Retirement sidecar grammar and serialization contracts."""

import json
import unittest
from dataclasses import replace
from pathlib import Path

from gideon.evaluation import retirements
from gideon.evaluation.evalset import Finding

CASE_FILE = Path("research-qa/fictional.v1.jsonl")
SIDECAR = retirements.path_for(CASE_FILE).as_posix()
RECORD = retirements.Retirement("research-qa-901", "2089-01-02", "Fictional café reason.")


class RetirementRecords(unittest.TestCase):
    def test_sidecar_name_canonical_line_and_round_trip(self) -> None:
        self.assertEqual(SIDECAR, "research-qa/fictional.v1.retired.jsonl")
        text = retirements.serialize(RECORD)
        self.assertEqual(
            text,
            '{"id":"research-qa-901","retired":{"on":"2089-01-02","reason":"Fictional caf\\u00e9 reason."}}\n',
        )
        other = replace(RECORD, case_id="research-qa-902")
        result = retirements.parse_bytes((text + retirements.serialize(other)).encode("ascii"), SIDECAR)
        self.assertEqual(result.findings, ())
        self.assertEqual(result.records, (
            retirements.LocatedRetirement(1, RECORD), retirements.LocatedRetirement(2, other),
        ))

    def test_shape_findings_locate_the_id_and_keep_reason_text_private(self) -> None:
        details = {"on": RECORD.on, "reason": RECORD.reason}
        value = {"id": RECORD.case_id, "retired": details}
        for row, case_id, rule in (
            ({"retired": details, "id": RECORD.case_id}, RECORD.case_id, "keys or order"),
            ({**value, "extra": RECORD.reason}, RECORD.case_id, "keys or order"),
            ({**value, "id": 901}, None, "id is not a string"),
            ({**value, "id": f"What rule applies? {RECORD.reason}"}, None, "id pattern"),
            ({**value, "retired": []}, RECORD.case_id, "retired keys or order"),
            ({**value, "retired": {"reason": RECORD.reason, "on": RECORD.on}},
             RECORD.case_id, "retired keys or order"),
            ({**value, "retired": {**details, "extra": RECORD.reason}}, RECORD.case_id, "retired keys or order"),
        ):
            with self.subTest(rule=rule, row=row):
                result = retirements.parse_bytes(json.dumps(row).encode("ascii") + b"\n", SIDECAR)
                self.assertEqual(result.records, ())
                self.assertEqual(result.findings, (Finding(SIDECAR, case_id, 1, rule, retirements.RETIREMENT_LINE_FIX),))
                self.assertNotIn(RECORD.reason, result.findings[0].text())

    def test_dates_use_iso_normal_form(self) -> None:
        for date in ("20890102", "2089-02-30", " 2089-01-02"):
            with self.subTest(date=date):
                data = retirements.serialize(replace(RECORD, on=date)).encode("ascii")
                result = retirements.parse_bytes(data, SIDECAR)
                self.assertEqual(result.findings, (
                    Finding(SIDECAR, RECORD.case_id, 1, "retired.on ISO date", retirements.RETIREMENT_LINE_FIX),
                ))

    def test_reason_requires_one_non_empty_trimmed_line(self) -> None:
        for reason in (901, "", " ", f" {RECORD.reason}", f"{RECORD.reason} ", f"{RECORD.reason}\nSecond line.",
                       f"{RECORD.reason}\rSecond line.", f"{RECORD.reason}\u2028Second line."):
            with self.subTest(reason=reason):
                value = {"id": RECORD.case_id, "retired": {"on": RECORD.on, "reason": reason}}
                data = json.dumps(value).encode("ascii") + b"\n"
                result = retirements.parse_bytes(data, SIDECAR)
                self.assertEqual(len(result.findings), 1)
                finding = result.findings[0]
                self.assertTrue(finding.rule.startswith("retired.reason "))
                self.assertEqual((finding.file, finding.id, finding.line), (SIDECAR, RECORD.case_id, 1))
                self.assertNotIn(RECORD.reason, finding.text())

    def test_repeated_object_keys_are_refused(self) -> None:
        data = retirements.serialize(RECORD).encode("ascii")
        for old, new, rule in (
            (b'{"id":', b'{"id":"research-qa-900","id":', "keys or order"),
            (b'{"on":', b'{"on":"2089-01-01","on":', "retired keys or order"),
        ):
            with self.subTest(rule=rule):
                result = retirements.parse_bytes(data.replace(old, new), SIDECAR)
                self.assertEqual(result.findings, (
                    Finding(SIDECAR, RECORD.case_id, 1, rule, retirements.RETIREMENT_LINE_FIX),
                ))

    def test_collects_utf8_json_duplicate_id_and_final_newline_findings(self) -> None:
        line = retirements.serialize(RECORD).encode("ascii")
        data = line + b"\xff\n[]\n{\n" + line.removesuffix(b"\n")
        result = retirements.parse_bytes(data, SIDECAR)
        self.assertEqual(result.records, ())
        self.assertEqual(result.findings, (
            Finding(SIDECAR, None, 0, "file has no final newline", retirements.RETIREMENT_FILE_FIX),
            Finding(SIDECAR, None, 2, "line is not UTF-8", retirements.RETIREMENT_LINE_FIX),
            Finding(SIDECAR, None, 3, "line is not one JSON object", retirements.RETIREMENT_LINE_FIX),
            Finding(SIDECAR, None, 4, "line is not one JSON object", retirements.RETIREMENT_LINE_FIX),
            Finding(SIDECAR, RECORD.case_id, 5, "id appears more than once", retirements.RETIREMENT_LINE_FIX),
        ))
