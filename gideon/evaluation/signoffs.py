"""Read and validate research-question sign-offs and disputes in JSONL."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from gideon.evaluation.evalset import RESEARCH_QA_ID_PATTERN, Finding, valid_iso_date
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN, SOURCE_ID_PATTERN

SIGNOFFS_PATH: Final[Path] = Path("research-qa", "signoffs.jsonl")
SYNTHETIC_SYNTHESIS_ID_PATTERN: Final = re.compile(r"research-qa-synthesis-[0-9]{3,}")
SIGNOFF_KEYS: Final[tuple[str, ...]] = ("case_id", "expected", "signed")
DISPUTE_KEYS: Final[tuple[str, ...]] = ("case_id", "disputed", "signed")
EXPECTED_KEYS: Final[tuple[str, ...]] = ("answer", "must_cite")
SIGNED_KEYS: Final[tuple[str, ...]] = ("by", "on")
SIGNOFF_LINE_FIX: Final[str] = "Correct the sign-offs JSONL line, then retry."
_FILE_FIX: Final[str] = "Restore the sign-offs JSONL file, then retry."
_DISPUTED_PASSAGE: Final[str] = "passage"


@dataclass(frozen=True, slots=True)
class SignOff:
    """One attorney sign-off, with its answer withheld from repr."""

    case_id: str
    answer: str
    must_cite: tuple[str, ...]
    signed_by: str
    signed_on: str

    def __repr__(self) -> str:
        """Keep the attorney-written answer out of diagnostic representations."""

        return (
            "SignOff("
            f"case_id={self.case_id!r}, answer=<redacted>, "
            f"must_cite={self.must_cite!r}, signed_by={self.signed_by!r}, "
            f"signed_on={self.signed_on!r})"
        )


@dataclass(frozen=True, slots=True)
class Dispute:
    """One attorney's dispute of a synthetic synthesis case's passage."""

    case_id: str
    signed_by: str
    signed_on: str


@dataclass(frozen=True, slots=True)
class SignOffReadResult:
    """The valid sign-offs and disputes, or every finding from reading the file."""

    records: tuple[SignOff, ...] | None = None
    findings: tuple[Finding, ...] = ()
    disputes: tuple[Dispute, ...] = ()

    @property
    def ok(self) -> bool:
        """Whether the file was read without a finding."""

        return self.records is not None and not self.findings


@dataclass(frozen=True, slots=True)
class LocatedSignOff:
    """One valid sign-off and its source line in the JSONL file."""

    line: int
    record: SignOff


@dataclass(frozen=True, slots=True)
class LocatedDispute:
    """One valid dispute and its source line in the JSONL file."""

    line: int
    record: Dispute


@dataclass(frozen=True, slots=True)
class SignOffParseResult:
    """Located sign-offs, located disputes, and findings from the file bytes."""

    records: tuple[LocatedSignOff, ...] = ()
    findings: tuple[Finding, ...] = ()
    disputes: tuple[LocatedDispute, ...] = ()

    @property
    def ok(self) -> bool:
        """Whether the bytes parsed without a finding."""

        return not self.findings


def _finding(
    file: str,
    line: int,
    rule: str,
    fix: str = SIGNOFF_LINE_FIX,
) -> Finding:
    """Build a content-free finding for a sign-offs file location."""

    return Finding(file, None, line, rule, fix)


def validate_line(
    value: object,
    file: str = SIGNOFFS_PATH.as_posix(),
    line: int = 1,
) -> tuple[Finding, ...]:
    """Validate one parsed JSON value without echoing any input value."""

    if not isinstance(value, Mapping):
        return (_finding(file, line, "line is not one JSON object"),)

    keys = tuple(value)
    match keys[1:2]:
        case ("expected",):
            form_keys = SIGNOFF_KEYS
        case ("disputed",):
            form_keys = DISPUTE_KEYS
        case _:
            return (_finding(file, line, "keys or order"),)

    findings: list[Finding] = []
    if keys != form_keys:
        findings.append(_finding(file, line, "keys or order"))

    is_dispute = form_keys == DISPUTE_KEYS
    case_id = value.get("case_id")
    if not isinstance(case_id, str) or (
        SYNTHETIC_SYNTHESIS_ID_PATTERN.fullmatch(case_id) is None
        and (is_dispute or RESEARCH_QA_ID_PATTERN.fullmatch(case_id) is None)
    ):
        findings.append(_finding(file, line, "case_id pattern"))

    if is_dispute:
        if value.get("disputed") != _DISPUTED_PASSAGE:
            findings.append(_finding(file, line, "disputed must be passage"))
    elif not isinstance(expected := value.get("expected"), Mapping):
        findings.append(_finding(file, line, "expected mapping"))
    else:
        if tuple(expected) != EXPECTED_KEYS:
            findings.append(_finding(file, line, "expected keys or order"))
        answer = expected.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            findings.append(_finding(file, line, "expected.answer"))
        must_cite = expected.get("must_cite")
        if (
            not isinstance(must_cite, list)
            or not must_cite
            or any(
                not isinstance(source_id, str)
                or SOURCE_ID_PATTERN.fullmatch(source_id) is None
                for source_id in must_cite
            )
        ):
            findings.append(_finding(file, line, "expected.must_cite"))

    signed = value.get("signed")
    if not isinstance(signed, Mapping):
        findings.append(_finding(file, line, "signed mapping"))
    else:
        if tuple(signed) != SIGNED_KEYS:
            findings.append(_finding(file, line, "signed keys or order"))
        signed_by = signed.get("by")
        if (
            not isinstance(signed_by, str)
            or ATTORNEY_ROLE_PATTERN.fullmatch(signed_by) is None
        ):
            findings.append(_finding(file, line, "signed.by role"))
        if not valid_iso_date(signed.get("on")):
            findings.append(_finding(file, line, "signed.on ISO date"))

    return tuple(findings)


def _record(value: Mapping[str, object]) -> SignOff | Dispute:
    """Build a sign-off or dispute from validated fields."""

    case_id = cast(str, value["case_id"])
    signed = cast(Mapping[str, object], value["signed"])
    signed_by = cast(str, signed["by"])
    signed_on = cast(str, signed["on"])
    if "disputed" in value:
        return Dispute(case_id, signed_by, signed_on)
    expected = cast(Mapping[str, object], value["expected"])
    return SignOff(
        case_id,
        cast(str, expected["answer"]),
        tuple(cast(list[str], expected["must_cite"])),
        signed_by,
        signed_on,
    )


def serialize(record: SignOff | Dispute) -> str:
    """Serialize one record in the fixed, newline-terminated JSONL form."""

    value: dict[str, object] = {"case_id": record.case_id}
    if isinstance(record, Dispute):
        value["disputed"] = _DISPUTED_PASSAGE
    else:
        value["expected"] = {
            "answer": record.answer,
            "must_cite": list(record.must_cite),
        }
    value["signed"] = {
        "by": record.signed_by,
        "on": record.signed_on,
    }
    return json.dumps(value, ensure_ascii=False) + "\n"


def path_for(set_root: str | Path) -> Path:
    """Return the sign-offs file path under one eval-set root."""

    return Path(set_root) / SIGNOFFS_PATH


def _path_and_file(path: str | Path) -> tuple[Path, str]:
    """Accept either the sign-offs file itself or its set root."""

    candidate = Path(path)
    if candidate.is_dir():
        return path_for(candidate), SIGNOFFS_PATH.as_posix()
    return candidate, candidate.as_posix()


def parse_bytes(
    data: bytes,
    file: str = SIGNOFFS_PATH.as_posix(),
) -> SignOffParseResult:
    """Parse already-read sign-offs bytes and retain valid record line numbers."""

    findings: list[Finding] = []
    if data and not data.endswith(b"\n"):
        findings.append(_finding(file, 0, "file has no final newline", _FILE_FIX))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        findings.append(_finding(file, 1, "file is not UTF-8", _FILE_FIX))
        return SignOffParseResult(findings=tuple(findings))

    records: list[LocatedSignOff] = []
    disputes: list[LocatedDispute] = []
    seen: set[str] = set()
    for line, line_text in enumerate(text.splitlines(), start=1):
        try:
            value = json.loads(line_text)
        except (json.JSONDecodeError, TypeError):
            findings.append(_finding(file, line, "line is not one JSON object"))
            continue
        line_findings = validate_line(value, file, line)
        findings.extend(line_findings)
        if line_findings:
            continue
        record = _record(value)
        if record.case_id in seen:
            findings.append(_finding(file, line, "case_id appears more than once"))
        seen.add(record.case_id)
        if isinstance(record, Dispute):
            disputes.append(LocatedDispute(line, record))
        else:
            records.append(LocatedSignOff(line, record))

    return SignOffParseResult(
        records=tuple(records),
        disputes=tuple(disputes),
        findings=tuple(
            sorted(findings, key=lambda item: (item.file, item.line or 0, item.rule))
        ),
    )


def read(path: str | Path) -> SignOffReadResult:
    """Read a sign-offs file, or its set root, and collect all findings."""

    file_path, file = _path_and_file(path)
    try:
        data = file_path.read_bytes()
    except OSError:
        return SignOffReadResult(
            findings=(_finding(file, 0, "file cannot be read", _FILE_FIX),)
        )

    parsed = parse_bytes(data, file)
    if parsed.findings:
        return SignOffReadResult(findings=parsed.findings)
    return SignOffReadResult(
        records=tuple(located.record for located in parsed.records),
        disputes=tuple(located.record for located in parsed.disputes),
    )
