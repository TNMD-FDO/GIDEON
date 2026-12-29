"""Validate the human-checked page marks and transcriptions for discovery eval documents.

The marks file holds one line per document with a mark for every page: its
kinds, its stamped numbers with what each is and where it sits, and the
expected answer. The transcriptions file holds one line per transcribed page.
Both are append-only and pinned by prefix, each line signed with the checker's
role id, and a corrected value keeps the drafted one beside it. The loader
holds a marks line to its case's hash and page count and a transcription to
its page's mark, accepts any subset of the documents, and keeps a superseded
case's lines inert.
"""

import json
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, TypeGuard, cast

from gideon.evaluation.evalset import (
    DISCOVERY_CORNERS,
    DISCOVERY_ID_PATTERN,
    DISCOVERY_PAGE_KINDS,
    ROLE_PATTERN,
    SHA256_PATTERN,
    Finding,
    valid_iso_date,
)

MARKS_PATH: Final[Path] = Path("build-gates", "discovery-50.marks.jsonl")
TRANSCRIPTIONS_PATH: Final[Path] = Path("build-gates", "discovery-50.transcriptions.jsonl")
MARKS_KEYS: Final[tuple[str, ...]] = ("case_id", "file", "pages", "signed")
TRANSCRIPTION_KEYS: Final[tuple[str, ...]] = ("case_id", "page", "kind", "text", "signed")
FILE_KEYS: Final[tuple[str, ...]] = ("sha256", "pages")
DRAFTED_KEYS: Final[tuple[str, ...]] = ("kinds", "numbers", "expected")
PAGE_KEYS: Final[tuple[str, ...]] = ("page", *DRAFTED_KEYS)
NUMBER_KEYS: Final[tuple[str, ...]] = ("text", "what", "where")
EXPECTED_KEYS: Final[tuple[str, ...]] = ("state", "any_of")
SIGNED_KEYS: Final[tuple[str, ...]] = ("by", "on")
PRODUCTION_STAMP: Final[str] = "production-stamp"
RELEASE_STAMP: Final[str] = "release-stamp"
NUMBER_KINDS: Final[tuple[str, ...]] = (PRODUCTION_STAMP, RELEASE_STAMP)
EXPECTED_STATES: Final[tuple[str, ...]] = ("number", "none", "unreadable")
SAMPLE_KINDS: Final[tuple[str, ...]] = ("typed-scan", "fax", "rotated-page", "table", "handwriting", "born-digital")
UNREADABLE_WORD: Final[str] = "[illegible]"
MARKS_LINE_FIX: Final[str] = "Correct the discovery marks JSONL line, then retry."
TRANSCRIPTION_LINE_FIX: Final[str] = "Correct the discovery transcriptions JSONL line, then retry."
_FILE_FIX: Final[str] = "Restore the discovery marks JSONL file, then retry."
_TRANSCRIPTION_FILE_FIX: Final[str] = "Restore the discovery transcriptions JSONL file, then retry."
_SCAN_KINDS: Final[frozenset[str]] = frozenset({"scan-text-layer", "scan-no-text-layer"})


@dataclass(frozen=True, slots=True)
class NumberMark:
    """One stamped number and all its positions on a page."""

    text: str = field(repr=False)
    what: str
    where: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ExpectedAnswer:
    """The checked state and acceptable production numbers."""

    state: str
    any_of: tuple[str, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class DraftedPage:
    """The original values of the fields corrected by the checker."""

    kinds: tuple[str, ...] | None = None
    numbers: tuple[NumberMark, ...] | None = None
    expected: ExpectedAnswer | None = None


@dataclass(frozen=True, slots=True)
class PageMark:
    """The checked marks of one numbered page."""

    page: int
    kinds: tuple[str, ...]
    numbers: tuple[NumberMark, ...]
    expected: ExpectedAnswer
    drafted: DraftedPage | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryMarks:
    """The checked marks of every page, bound to the document's file pin."""

    case_id: str
    sha256: str
    page_count: int
    pages: tuple[PageMark, ...] = field(repr=False)
    signed_by: str
    signed_on: str


@dataclass(frozen=True, slots=True)
class MarksReadResult:
    """Valid marks or every finding collected while reading the file."""

    records: tuple[DiscoveryMarks, ...] | None = None
    findings: tuple[Finding, ...] = ()

    @property
    def ok(self) -> bool:
        return self.records is not None and not self.findings


@dataclass(frozen=True, slots=True)
class LocatedMarks:
    """One valid document's marks and their source line."""

    line: int
    record: DiscoveryMarks


@dataclass(frozen=True, slots=True)
class MarksParseResult:
    """Located valid marks and all findings from a byte stream."""

    records: tuple[LocatedMarks, ...] = ()
    findings: tuple[Finding, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.findings


@dataclass(frozen=True, slots=True)
class Transcription:
    """One checked transcription of a sampled page."""

    case_id: str
    page: int
    kind: str
    text: str = field(repr=False)
    signed_by: str
    signed_on: str
    drafted: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class TranscriptionReadResult:
    """Valid transcriptions or every finding collected while reading the file."""

    records: tuple[Transcription, ...] | None = None
    findings: tuple[Finding, ...] = ()

    @property
    def ok(self) -> bool:
        return self.records is not None and not self.findings


@dataclass(frozen=True, slots=True)
class LocatedTranscription:
    """One valid transcription and its source line."""

    line: int
    record: Transcription


@dataclass(frozen=True, slots=True)
class TranscriptionParseResult:
    """Located valid transcriptions and all findings from a byte stream."""

    records: tuple[LocatedTranscription, ...] = ()
    findings: tuple[Finding, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.findings


def sample_kinds(kinds: Iterable[str]) -> tuple[str, ...]:
    """Return the sample kinds a page's kinds admit, in sample vocabulary order."""

    page_kinds = frozenset(kinds)
    admitted = page_kinds.intersection(SAMPLE_KINDS, DISCOVERY_PAGE_KINDS)
    if not _SCAN_KINDS.intersection(page_kinds):
        admitted |= {"born-digital"}
    elif not admitted:
        admitted = frozenset({"typed-scan"})
    return tuple(kind for kind in SAMPLE_KINDS if kind in admitted)


def text_rules(value: object) -> tuple[str, ...]:
    """Return the transcription text rules violated by a single value."""

    if not isinstance(value, str) or not value:
        return ("non-empty text",)
    rules: list[str] = []
    if not unicodedata.is_normalized("NFC", value):
        rules.append("NFC")
    if any(char != "\n" and unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in value):
        rules.append("control character or non-LF line separator")
    lines = value.split("\n")
    if any(line.startswith(" ") or line.endswith(" ") for line in lines):
        rules.append("space at either end of line")
    if "  " in value:
        rules.append("run of spaces")
    if any(not line.strip() for line in lines):
        rules.append("blank line")
    return tuple(rules)


def _finding(file: str, line: int, case_id: str | None, rule: str, fix: str = MARKS_LINE_FIX) -> Finding:
    return Finding(file, case_id, line, rule, fix)


def _located_id(value: object) -> str | None:
    return value if isinstance(value, str) and DISCOVERY_ID_PATTERN.fullmatch(value) else None


def _positive_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _number_text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and value == " ".join(value.split())


def _ordered_texts(
    value: object, prefix: str, add: Callable[[str], None],
    *, vocabulary: tuple[str, ...] | None = None, required: bool = False,
) -> tuple[str, ...] | None:
    if not isinstance(value, list) or (required and not value):
        add(f"{prefix} {'non-empty list' if required else 'list'}")
        return None
    if any(not isinstance(item, str) for item in value):
        add(f"{prefix} vocabulary" if vocabulary is not None else f"{prefix} text")
        return None
    texts = tuple(value)
    if vocabulary is not None and any(item not in vocabulary for item in texts):
        add(f"{prefix} vocabulary")
    if vocabulary is None and any(not _number_text(item) for item in texts):
        add(f"{prefix} text")
    if texts != tuple(sorted(texts)):
        add(f"{prefix} sorted")
    if len(set(texts)) != len(texts):
        add(f"{prefix} unique")
    return texts


def _validate_kinds(value: object, prefix: str, add: Callable[[str], None]) -> tuple[str, ...] | None:
    kinds = _ordered_texts(value, prefix, add, vocabulary=DISCOVERY_PAGE_KINDS)
    if kinds is not None:
        scans = _SCAN_KINDS.intersection(kinds)
        if len(scans) > 1:
            add(f"{prefix} scan conflict")
        if "clean-print" in kinds and scans:
            add(f"{prefix} clean-print scan conflict")
    return kinds


def _validate_numbers(value: object, prefix: str, add: Callable[[str], None]) -> dict[str, str] | None:
    if not isinstance(value, list):
        add(f"{prefix} list")
        return None
    texts: list[str] = []
    numbers: dict[str, str] = {}
    for index, number in enumerate(value, start=1):
        located = f"{prefix}[{index}]"
        if not isinstance(number, Mapping):
            add(f"{located} mapping")
            continue
        if tuple(number) != NUMBER_KEYS:
            add(f"{located} keys or order")
        text, what = number.get("text"), number.get("what")
        valid_text = _number_text(text)
        if not valid_text:
            add(f"{located}.text")
        else:
            texts.append(cast(str, text))
        if what not in NUMBER_KINDS:
            add(f"{located}.what vocabulary")
        elif valid_text:
            numbers[cast(str, text)] = cast(str, what)
        _ordered_texts(number.get("where"), f"{located}.where", add, vocabulary=DISCOVERY_CORNERS, required=True)
    if texts != sorted(texts):
        add(f"{prefix} sorted by text")
    if len(set(texts)) != len(texts):
        add(f"{prefix} unique text")
    return numbers if len(numbers) == len(value) else None


def _validate_expected(
    value: object, prefix: str, add: Callable[[str], None],
) -> tuple[str, tuple[str, ...]] | None:
    if not isinstance(value, Mapping):
        add(f"{prefix} mapping")
        return None
    if tuple(value) != EXPECTED_KEYS:
        add(f"{prefix} keys or order")
    state = value.get("state")
    valid_state = isinstance(state, str) and state in EXPECTED_STATES
    if not valid_state:
        add(f"{prefix}.state vocabulary")
    texts = _ordered_texts(value.get("any_of"), f"{prefix}.any_of", add)
    if texts is None or not valid_state:
        return None
    if state == "number" and not texts:
        add(f"{prefix}.any_of non-empty for number")
    if state in ("none", "unreadable") and texts:
        add(f"{prefix}.any_of empty for {state}")
    return cast(str, state), texts


def _validate_drafted(page: Mapping[str, object], prefix: str, add: Callable[[str], None]) -> None:
    drafted = page["drafted"]
    if not isinstance(drafted, Mapping):
        add(f"{prefix} mapping")
        return
    if not drafted or tuple(drafted) != tuple(key for key in DRAFTED_KEYS if key in drafted):
        add(f"{prefix} keys or order")
    for key in DRAFTED_KEYS:
        if key not in drafted:
            continue
        value = drafted[key]
        located = f"{prefix}.{key}"
        if value == page.get(key):
            add(f"{located} must differ from checked value")
        if key == "kinds":
            _validate_kinds(value, located, add)
        elif key == "numbers":
            _validate_numbers(value, located, add)
        else:
            _validate_expected(value, located, add)


def validate_page(
    value: object, file: str = MARKS_PATH.as_posix(), line: int = 1,
    case_id: str | None = None, *, page_index: int | None = None,
) -> tuple[Finding, ...]:
    """Validate a page's marks, including their relationships, at its location."""

    prefix = f"pages[{page_index}]" if page_index is not None else "page"
    located_id = _located_id(case_id)
    findings: list[Finding] = []

    def add(rule: str) -> None:
        findings.append(_finding(file, line, located_id, rule))

    if not isinstance(value, Mapping):
        add(f"{prefix} mapping")
        return tuple(findings)
    keys = (*PAGE_KEYS, "drafted") if "drafted" in value else PAGE_KEYS
    if tuple(value) != keys:
        add(f"{prefix} keys or order")
    page = value.get("page")
    if not _positive_int(page):
        add(f"{prefix}.page positive integer")
    elif page_index is not None and page != page_index:
        add(f"{prefix}.page sequence")
    kinds = _validate_kinds(value.get("kinds"), f"{prefix}.kinds", add)
    numbers = _validate_numbers(value.get("numbers"), f"{prefix}.numbers", add)
    expected = _validate_expected(value.get("expected"), f"{prefix}.expected", add)
    if numbers is not None and expected is not None:
        state, texts = expected
        if kinds is not None and "clean-print" in kinds and not numbers and state != "unreadable":
            add(f"{prefix}.kinds clean-print requires a stamp")
        if state == "none" and PRODUCTION_STAMP in numbers.values():
            add(f"{prefix}.expected none with production number")
        if state == "number":
            if any(numbers.get(text) == RELEASE_STAMP for text in texts):
                add(f"{prefix}.expected release-stamp")
            if any(text not in numbers for text in texts):
                add(f"{prefix}.expected number absent from numbers")
    if "drafted" in value:
        _validate_drafted(value, f"{prefix}.drafted", add)
    return tuple(findings)


def validate_line(
    value: object, file: str = MARKS_PATH.as_posix(), line: int = 1,
) -> tuple[Finding, ...]:
    """Validate one JSON marks object without exposing its contents."""

    if not isinstance(value, Mapping):
        return (_finding(file, line, None, "line is not one JSON object"),)
    case_id = _located_id(value.get("case_id"))
    findings: list[Finding] = []

    def add(rule: str) -> None:
        findings.append(_finding(file, line, case_id, rule))

    if tuple(value) != MARKS_KEYS:
        add("keys or order")
    if case_id is None:
        add("case_id pattern")
    document = value.get("file")
    page_count = None
    if not isinstance(document, Mapping):
        add("file mapping")
    else:
        if tuple(document) != FILE_KEYS:
            add("file keys or order")
        sha256 = document.get("sha256")
        if not isinstance(sha256, str) or SHA256_PATTERN.fullmatch(sha256) is None:
            add("file.sha256 pattern")
        count = document.get("pages")
        if _positive_int(count):
            page_count = count
        else:
            add("file.pages positive integer")
    pages = value.get("pages")
    if not isinstance(pages, list) or not pages:
        add("pages non-empty list")
    else:
        if page_count is not None and len(pages) != page_count:
            add("pages count differs from file.pages")
        for index, page in enumerate(pages, start=1):
            findings.extend(validate_page(page, file, line, case_id, page_index=index))
    _validate_signed(value.get("signed"), add)
    return tuple(findings)


def _validate_signed(signed: object, add: Callable[[str], None]) -> None:
    if not isinstance(signed, Mapping):
        add("signed mapping")
    else:
        if tuple(signed) != SIGNED_KEYS:
            add("signed keys or order")
        role = signed.get("by")
        if not isinstance(role, str) or ROLE_PATTERN.fullmatch(role) is None:
            add("signed.by role")
        if not valid_iso_date(signed.get("on")):
            add("signed.on ISO date")


def validate_transcription_line(
    value: object, file: str = TRANSCRIPTIONS_PATH.as_posix(), line: int = 1,
) -> tuple[Finding, ...]:
    """Validate a transcription object without exposing either text."""

    if not isinstance(value, Mapping):
        return (_finding(file, line, None, "line is not one JSON object", TRANSCRIPTION_LINE_FIX),)
    case_id = _located_id(value.get("case_id"))
    findings: list[Finding] = []

    def add(rule: str) -> None:
        findings.append(_finding(file, line, case_id, rule, TRANSCRIPTION_LINE_FIX))

    keys = (*TRANSCRIPTION_KEYS[:-1], "drafted", "signed") if "drafted" in value else TRANSCRIPTION_KEYS
    if tuple(value) != keys:
        add("keys or order")
    if case_id is None:
        add("case_id pattern")
    if not _positive_int(value.get("page")):
        add("page positive integer")
    if value.get("kind") not in SAMPLE_KINDS:
        add("kind vocabulary")
    for rule in text_rules(value.get("text")):
        add(f"text {rule}")
    if "drafted" in value:
        for rule in text_rules(value["drafted"]):
            add(f"drafted {rule}")
        if value["drafted"] == value.get("text"):
            add("drafted must differ from checked value")
    _validate_signed(value.get("signed"), add)
    return tuple(findings)


def _numbers(value: object) -> tuple[NumberMark, ...]:
    return tuple(
        NumberMark(cast(str, part["text"]), cast(str, part["what"]), tuple(cast(list[str], part["where"])))
        for part in cast(list[Mapping[str, object]], value)
    )


def _expected(value: object) -> ExpectedAnswer:
    expected = cast(Mapping[str, object], value)
    return ExpectedAnswer(cast(str, expected["state"]), tuple(cast(list[str], expected["any_of"])))


def _page(value: Mapping[str, object]) -> PageMark:
    drafted = None
    if "drafted" in value:
        raw = cast(Mapping[str, object], value["drafted"])
        drafted = DraftedPage(
            tuple(cast(list[str], raw["kinds"])) if "kinds" in raw else None,
            _numbers(raw["numbers"]) if "numbers" in raw else None,
            _expected(raw["expected"]) if "expected" in raw else None,
        )
    return PageMark(
        cast(int, value["page"]), tuple(cast(list[str], value["kinds"])),
        _numbers(value["numbers"]), _expected(value["expected"]), drafted,
    )


def marks_record(value: Mapping[str, object]) -> DiscoveryMarks:
    """Build a marks record from a validated object."""

    document = cast(Mapping[str, object], value["file"])
    signed = cast(Mapping[str, object], value["signed"])
    return DiscoveryMarks(
        cast(str, value["case_id"]), cast(str, document["sha256"]), cast(int, document["pages"]),
        tuple(_page(page) for page in cast(list[Mapping[str, object]], value["pages"])),
        cast(str, signed["by"]), cast(str, signed["on"]),
    )


def transcription_record(value: Mapping[str, object]) -> Transcription:
    """Build a transcription record from a validated object."""

    signed = cast(Mapping[str, object], value["signed"])
    return Transcription(
        cast(str, value["case_id"]), cast(int, value["page"]), cast(str, value["kind"]),
        cast(str, value["text"]), cast(str, signed["by"]), cast(str, signed["on"]),
        cast(str | None, value.get("drafted")),
    )


def _number_values(numbers: tuple[NumberMark, ...]) -> list[dict[str, object]]:
    return [{"text": number.text, "what": number.what, "where": list(number.where)} for number in numbers]


def _expected_value(expected: ExpectedAnswer) -> dict[str, object]:
    return {"state": expected.state, "any_of": list(expected.any_of)}


def _page_value(page: PageMark) -> dict[str, object]:
    value: dict[str, object] = {
        "page": page.page, "kinds": list(page.kinds), "numbers": _number_values(page.numbers),
        "expected": _expected_value(page.expected),
    }
    if page.drafted is not None:
        drafted: dict[str, object] = {}
        if page.drafted.kinds is not None:
            drafted["kinds"] = list(page.drafted.kinds)
        if page.drafted.numbers is not None:
            drafted["numbers"] = _number_values(page.drafted.numbers)
        if page.drafted.expected is not None:
            drafted["expected"] = _expected_value(page.drafted.expected)
        value["drafted"] = drafted
    return value


def serialize(record: DiscoveryMarks) -> str:
    """Serialize a document's marks in their ordered JSONL form."""

    value = {
        "case_id": record.case_id,
        "file": {"sha256": record.sha256, "pages": record.page_count},
        "pages": [_page_value(page) for page in record.pages],
        "signed": {"by": record.signed_by, "on": record.signed_on},
    }
    return json.dumps(value, ensure_ascii=False) + "\n"


def serialize_transcription(record: Transcription) -> str:
    """Serialize a checked transcription in its ordered JSONL form."""

    value: dict[str, object] = {
        "case_id": record.case_id, "page": record.page, "kind": record.kind, "text": record.text,
    }
    if record.drafted is not None:
        value["drafted"] = record.drafted
    value["signed"] = {"by": record.signed_by, "on": record.signed_on}
    return json.dumps(value, ensure_ascii=False) + "\n"


def path_for(set_root: str | Path) -> Path:
    """Return the marks file under one eval-set root."""

    return Path(set_root) / MARKS_PATH


def transcription_path_for(set_root: str | Path) -> Path:
    """Return the transcriptions file under one eval-set root."""

    return Path(set_root) / TRANSCRIPTIONS_PATH


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON key")
    return value


def _parse_values(
    data: bytes, file: str, *, transcriptions: bool,
) -> tuple[list[tuple[int, Mapping[str, object]]], tuple[Finding, ...]]:
    """Read either JSONL shape, collecting located values and findings."""

    file_fix = _TRANSCRIPTION_FILE_FIX if transcriptions else _FILE_FIX
    line_fix = TRANSCRIPTION_LINE_FIX if transcriptions else MARKS_LINE_FIX
    validator = validate_transcription_line if transcriptions else validate_line
    duplicate_rule = "case_id and page appear more than once" if transcriptions else "case_id appears more than once"
    findings: list[Finding] = []
    if data and not data.endswith(b"\n"):
        findings.append(_finding(file, 0, None, "file has no final newline", file_fix))
    records: list[tuple[int, Mapping[str, object]]] = []
    seen: set[str | tuple[str, int]] = set()
    lines = data.removesuffix(b"\n").split(b"\n") if data else ()
    for line, raw in enumerate(lines, start=1):
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except UnicodeDecodeError:
            findings.append(_finding(file, line, None, "file is not UTF-8", file_fix))
            continue
        except (ValueError, RecursionError):
            findings.append(_finding(file, line, None, "line is not one JSON object", line_fix))
            continue
        line_findings = validator(value, file, line)
        findings.extend(line_findings)
        if not isinstance(value, Mapping):
            continue
        case_id = _located_id(value.get("case_id"))
        if case_id is not None:
            key: str | tuple[str, int] | None = case_id
            if transcriptions:
                page = value.get("page")
                key = (case_id, page) if _positive_int(page) else None
            if key is not None:
                if key in seen:
                    findings.append(_finding(file, line, case_id, duplicate_rule, line_fix))
                seen.add(key)
        if not line_findings:
            records.append((line, value))
    return records, tuple(sorted(findings, key=lambda item: (item.file, item.line or 0, item.id or "", item.rule)))


def parse_bytes(data: bytes, file: str = MARKS_PATH.as_posix()) -> MarksParseResult:
    """Parse already-read marks, retaining line locations and all findings."""

    records, findings = _parse_values(data, file, transcriptions=False)
    return MarksParseResult(
        records=tuple(LocatedMarks(line, marks_record(value)) for line, value in records),
        findings=findings,
    )


def parse_transcription_bytes(data: bytes, file: str = TRANSCRIPTIONS_PATH.as_posix()) -> TranscriptionParseResult:
    """Parse already-read transcriptions, retaining line locations and all findings."""

    records, findings = _parse_values(data, file, transcriptions=True)
    return TranscriptionParseResult(
        records=tuple(LocatedTranscription(line, transcription_record(value)) for line, value in records),
        findings=findings,
    )


def _read_file(path: str | Path, relative: Path, fix: str) -> tuple[str, bytes | None, tuple[Finding, ...]]:
    candidate = Path(path)
    is_root = candidate.is_dir()
    file_path = candidate / relative if is_root else candidate
    file = relative.as_posix() if is_root else candidate.as_posix()
    try:
        return file, file_path.read_bytes(), ()
    except (OSError, ValueError):
        return file, None, (_finding(file, 0, None, "file cannot be read", fix),)


def read(path: str | Path) -> MarksReadResult:
    """Read the marks file or its set root, collecting all findings."""

    file, data, findings = _read_file(path, MARKS_PATH, _FILE_FIX)
    if data is None:
        return MarksReadResult(findings=findings)
    parsed = parse_bytes(data, file)
    if parsed.findings:
        return MarksReadResult(findings=parsed.findings)
    return MarksReadResult(records=tuple(located.record for located in parsed.records))


def read_transcriptions(path: str | Path) -> TranscriptionReadResult:
    """Read the transcriptions file or its set root, collecting all findings."""

    file, data, findings = _read_file(path, TRANSCRIPTIONS_PATH, _TRANSCRIPTION_FILE_FIX)
    if data is None:
        return TranscriptionReadResult(findings=findings)
    parsed = parse_transcription_bytes(data, file)
    if parsed.findings:
        return TranscriptionReadResult(findings=parsed.findings)
    return TranscriptionReadResult(records=tuple(located.record for located in parsed.records))
