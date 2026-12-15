"""Parse and serialize the retirement record beside an eval case file."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

from gideon.evaluation.evalset import Finding, valid_iso_date

RETIREMENT_SUFFIX: Final = ".retired.jsonl"
RETIREMENT_LINE_FIX: Final = "Correct the retirement JSONL line, then retry."
RETIREMENT_FILE_FIX: Final = "Restore the retirement JSONL file beside its case file, then retry."
_LINE_KEYS: Final = ("id", "retired")
_RETIRED_KEYS: Final = ("on", "reason")
# A research-qa case id of any series; a string of another shape is never
# echoed in a finding, since it may carry a question's text.
_CASE_ID: Final = re.compile(r"research-qa-(?:[a-z]+(?:-[a-z]+)*-)?[0-9]{3,}")


@dataclass(frozen=True, slots=True)
class Retirement:
    """One case id retired on a date for a recorded reason."""

    case_id: str
    on: str
    reason: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LocatedRetirement:
    """One retirement and its source line."""

    line: int
    record: Retirement


@dataclass(frozen=True, slots=True)
class RetirementParseResult:
    """The located retirements or every finding from the file bytes."""

    records: tuple[LocatedRetirement, ...] = ()
    findings: tuple[Finding, ...] = ()


def path_for(case_file: Path) -> Path:
    """Return the retirement sidecar beside a case file."""

    return case_file.with_suffix(RETIREMENT_SUFFIX)


def serialize(record: Retirement) -> str:
    """Serialize one retirement as compact, ASCII-only JSON with a final newline."""

    value = {"id": record.case_id, "retired": {"on": record.on, "reason": record.reason}}
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")) + "\n"


def parse_bytes(data: bytes, file: str) -> RetirementParseResult:
    """Validate each JSONL line without echoing any reason text."""

    findings: list[Finding] = []
    if data and not data.endswith(b"\n"):
        findings.append(Finding(file, None, 0, "file has no final newline", RETIREMENT_FILE_FIX))
    records: list[LocatedRetirement] = []
    seen: set[str] = set()
    lines = data.removesuffix(b"\n").split(b"\n") if data else ()
    for line, raw in enumerate(lines, start=1):
        try:
            line_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            findings.append(Finding(file, None, line, "line is not UTF-8", RETIREMENT_LINE_FIX))
            continue
        try:
            # Tuples preserve the keys in order, including repeated keys.
            value = json.loads(line_text, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            value = None
        if not isinstance(value, tuple):
            findings.append(Finding(file, None, line, "line is not one JSON object", RETIREMENT_LINE_FIX))
            continue

        fields: dict[str, object] = dict(value)
        raw_id = fields.get("id")
        case_id = raw_id if isinstance(raw_id, str) and _CASE_ID.fullmatch(raw_id) else None
        rules: list[str] = []
        if tuple(key for key, _ in value) != _LINE_KEYS:
            rules.append("keys or order")
        if not isinstance(raw_id, str):
            rules.append("id is not a string")
        elif case_id is None:
            rules.append("id pattern")
        else:
            if case_id in seen:
                rules.append("id appears more than once")
            seen.add(case_id)
        retired = fields.get("retired")
        if not isinstance(retired, tuple):
            rules.append("retired keys or order")
        else:
            if tuple(key for key, _ in retired) != _RETIRED_KEYS:
                rules.append("retired keys or order")
            details: dict[str, object] = dict(retired)
            on, reason = details.get("on"), details.get("reason")
            if not valid_iso_date(on):
                rules.append("retired.on ISO date")
            if not isinstance(reason, str) or reason != reason.strip() or reason.splitlines() != [reason]:
                rules.append("retired.reason must be one non-empty line without surrounding whitespace")
            if not rules:
                records.append(LocatedRetirement(line, Retirement(cast(str, case_id), cast(str, on), cast(str, reason))))
        findings.extend(Finding(file, case_id, line, rule, RETIREMENT_LINE_FIX) for rule in rules)

    if findings:
        return RetirementParseResult(findings=tuple(findings))
    return RetirementParseResult(records=tuple(records))
