"""Export and import a workbook for checking discovery page marks and transcriptions."""

import fcntl
import os
import re
import shlex
import shutil
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, TextIO, cast

from gideon.evaluation import discovery_marks, evalset
from tools import kits, workbook
from tools.discovery import Refusal, drafts, supplement

NUMBER_SEPARATOR: Final[str] = " | "
_WORD_SEPARATOR: Final[str] = ", "
_LINK_COLUMN: Final[str] = "Source"
_RUN: Final[re.Pattern[str]] = re.compile(r"(.*?)([0-9]+)")
_GUIDE_AUTHORITY = f"The rules ({(evalset.SET_ROOT / drafts.CASE_PATH.parent / 'README.md').as_posix()})"
_GUIDE_HEADINGS = (
    "How to check a document", _GUIDE_AUTHORITY, "The page marks", "Which number is expected",
    "What each page kind means", "Stamp corners", "The transcriptions", "Sample words",
)
TRANSCRIPTION_GUIDE = (
    "The transcriptions",
    "Copy everything legible word for word: body, stamps, legends, headers, footers, fax lines and handwriting.",
    "Follow reading order, header first. Read one column before the next. Keep a word's break at a line end.",
    "A table row is one line with cells separated by one space. Read turned text upright. Margins and stamps follow the body.",
    "Copy a struck-out word that can still be read, and place a word written in above the line where it is inserted.",
    "Leave out a word blotted beyond reading, a blank to fill in, a leader, a ruled line and a redaction's empty box.",
    f"Write {discovery_marks.UNREADABLE_WORD} once for each word nobody can read. Leave out blank lines and use one space between words.",
    "On a text tab only edit Text. Correct a line in its own cell. Add lines by inserting line breaks inside the cell.",
    "To drop a line, empty its Text cell. Keep the page, line ordinal, kind and Draft text columns as supplied.",
)
GUIDE = (
    "How to check a document",
    "",
    "On the Cases tab, click a case id for its page marks and Source for its PDF. Compare each page with its mark.",
    "Edit Kinds, Numbers and Expected on the marks tab. Their Draft columns hold the original reading.",
    "For sampled pages, open the text tab named on the Cases tab and check each line against the PDF.",
    "When all marks and sampled text for the document are done, set its Verdict on the Cases tab to checked.",
    "You can return the workbook in parts. Leave the Verdict blank for each document still waiting for a check.",
    "",
    _GUIDE_AUTHORITY,
    "See The page marks, Which number is expected, What each page kind means and The transcriptions in that file.",
    "",
    "The page marks",
    "The page is the PDF's own page number, from 1. List every page kind that holds, or leave Kinds blank.",
    "Write kinds as comma-space separated words, for example: fax, scan-text-layer",
    "A number comes from the page alone. Keep all letters, leading zeroes, punctuation and single printed spaces.",
    "Enter a number only when it can be read whole on that page. Never complete it from its neighbours.",
    "A repeated identical number has one entry listing all its places. Differing printings are separate numbers.",
    "Exclude confidentiality legends, court headers, source footers, fax counters, the document's own numbers, dates and handwriting.",
    "For Numbers, write one number per line, with text, what and places separated by space | space.",
    "The vertical bar is reserved for the separator. Separate several places with a comma and a space.",
    "Example: FICTITIOUS 000123 | production-stamp | stamp-bottom-left, stamp-bottom-right",
    "Leave Numbers blank if no whole number is readable.",
    "production-stamp — a party's production number",
    "release-stamp — an archive's release number, recorded but never expected",
    "",
    "Which number is expected",
    "The expected number is from the latest production: its series runs on across documents, it is typed over the scan, or it sits at the outer edge.",
    "Where the files establish no later production, accept every eligible production number on the page.",
    "number — in Expected, enter the production number, or each acceptable number on its own line (for example FICTITIOUS 000123).",
    "none — enter none when there is no production number.",
    "unreadable — enter unreadable when the expected stamp is there but cannot be read whole. An older unreadable stamp changes nothing.",
    "Flag break means the single expected number does not continue the previous page's single number (same prefix and width, digits plus one).",
    "Flag unreadable means the draft expects an unreadable stamp. Both flags direct your check and leave the answer to you.",
    "",
    "What each page kind means",
    "clean-print — born-digital page carrying a stamp",
    "scan-text-layer — a page image covers the page, with the document's own text underneath",
    "scan-no-text-layer — a page image covers the page, without the document's own text underneath",
    "fax — a fax transmission line, transmission report or fax cover sheet",
    "rotated-page — the page has to be turned to read its text, or the sheet lies landscape",
    "table — rows and columns of data. Exclude contents lists, plain lists, rosters, address blocks and glossaries.",
    "handwriting — handwritten words, letters or figures, including a signature. Exclude lone brackets, arrows, strikes and underlines.",
    "Library footers and court filing headers are laid over the page and do not count as the document's text layer.",
    "A born-digital unstamped page has neither a scan word nor clean-print. Other kinds can still hold.",
    "",
    "Stamp corners",
    "Choose the nearest position as the file shows the page. Record all positions if the same number appears more than once.",
    *evalset.DISCOVERY_CORNERS,
    "stamp-margin-vertical is for a number reading sideways along either margin.",
    "",
    *TRANSCRIPTION_GUIDE,
    "If your corrected marks no longer admit a sampled page's kind, still return the document when its marks are checked.",
    "",
    "Sample words",
    "typed-scan — a scan with none of fax, rotated-page, table or handwriting",
    "fax — the page holds fax",
    "rotated-page — the page holds rotated-page",
    "table — the page holds table",
    "handwriting — the page holds handwriting",
    "born-digital — the page holds neither scan word",
    "The sample was drawn by kind from the documents, with one kind per page.",
)


def format_kinds(kinds: Sequence[str]) -> str:
    """Write the ordered vocabulary words in a comma-separated cell."""

    return _WORD_SEPARATOR.join(kinds)


def parse_kinds(text: str) -> list[str]:
    """Read comma-separated words, trimming each and preserving duplicates for validation."""

    lines = _normalized_lines(text)
    if lines == ("",):
        return []
    words = [word.strip(" ") for word in "\n".join(lines).split(",")]
    if not all(words):
        raise ValueError("empty comma-separated word")
    return sorted(words)


def _worksheet_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")


def _normalized_lines(text: str) -> tuple[str, ...]:
    """Trim each line and its runs of spaces, taking any line break a spreadsheet writes."""

    return tuple(re.sub(r" +", " ", line).strip(" ") for line in _worksheet_text(text).split("\n"))


def format_numbers(numbers: Sequence[Mapping[str, Any]]) -> str:
    """Write one number per line, reserving vertical bars for field separators."""

    lines = []
    for number in numbers:
        if "|" in number["text"]:
            raise ValueError("number contains reserved separator")
        lines.append(NUMBER_SEPARATOR.join((number["text"], number["what"], format_kinds(number["where"]))))
    return "\n".join(lines)


def parse_numbers(text: str) -> list[dict[str, object]]:
    """Read number lines in text order, leaving the page validator to check their meanings."""

    lines = _normalized_lines(text)
    if lines == ("",):
        return []
    numbers: list[dict[str, object]] = []
    for line in lines:
        parts = line.split(NUMBER_SEPARATOR)
        if len(parts) != 3 or not all(parts) or any("|" in part for part in parts):
            raise ValueError("number line grammar")
        number, what, places = parts
        numbers.append({"text": number, "what": what, "where": parse_kinds(places)})
    return sorted(numbers, key=lambda item: cast(str, item["text"]))


def format_expected(expected: Mapping[str, Any]) -> str:
    """Write a state word or one acceptable production number per line."""

    if expected["state"] != "number":
        return expected["state"]
    if len(expected["any_of"]) == 1 and expected["any_of"][0] in ("none", "unreadable"):
        raise ValueError("expected number is a reserved state word")
    return "\n".join(expected["any_of"])


def parse_expected(text: str) -> dict[str, object]:
    """Read an expected state or a sorted list of acceptable numbers."""

    lines = _normalized_lines(text)
    if lines in (("none",), ("unreadable",)):
        return {"state": lines[0], "any_of": []}
    if not all(lines):
        raise ValueError("expected cell grammar")
    return {"state": "number", "any_of": sorted(lines)}


def format_text(text: str) -> tuple[str, ...]:
    """Split a page transcription into its original cell lines."""

    return tuple(text.split("\n"))


def parse_text(text: str) -> tuple[str, ...]:
    """Read a cell's normalized lines, with empty lines dropped."""

    return tuple(line for line in _normalized_lines(text) if line)


def _continues(previous: str, current: str) -> bool:
    before, after = _RUN.fullmatch(previous), _RUN.fullmatch(current)
    if before is None or after is None or before[1] != after[1] or len(before[2]) != len(after[2]):
        return False
    digits = before[2]
    leading = digits.rstrip("9")
    if not leading:
        return False
    following = leading[:-1] + str(int(leading[-1]) + 1) + "0" * (len(digits) - len(leading))
    return after[2] == following


def _flag(previous: Mapping[str, Any] | None, expected: Mapping[str, Any]) -> str:
    if expected["state"] == "unreadable":
        return "unreadable"
    if (previous is not None and previous["state"] == expected["state"] == "number"
            and len(previous["any_of"]) == len(expected["any_of"]) == 1
            and not _continues(previous["any_of"][0], expected["any_of"][0])):
        return "break"
    return ""


def _text_tab_name(case_id: str) -> str:
    return f"{case_id}-text"


def _preamble(case_id: str, source: str) -> tuple[workbook.Cell, ...]:
    return (
        workbook.Cell(1, 1, "← Cases", hyperlink="#'Cases'!A1"),
        workbook.Cell(1, 2, case_id, bold=True),
        workbook.Cell(2, 2, "Source PDF", hyperlink=source),
    )


def _marks_tab(document: Mapping[str, Any], source: str) -> workbook.Tab:
    case_id = document["case_id"]
    rows = []
    previous = None
    for page in document["pages"]:
        kinds = format_kinds(page["kinds"])
        try:
            numbers = format_numbers(page["numbers"])
        except ValueError as error:
            raise Refusal("number cannot be represented in the workbook", "Correct the number in an unfrozen draft, then retry.", (
                workbook.Finding(case_id, workbook.HEADER_ROW + page["page"], "Numbers", str(error)),
            )) from error
        try:
            expected = format_expected(page["expected"])
        except ValueError as error:
            raise Refusal("expected value cannot be represented in the workbook", "Correct the expected value in an unfrozen draft, then retry.", (
                workbook.Finding(case_id, workbook.HEADER_ROW + page["page"], "Expected", str(error)),
            )) from error
        rows.append((page["page"], _flag(previous, page["expected"]), kinds, kinds, numbers, numbers, expected, expected))
        previous = page["expected"]
    return replace(_marks_shape(case_id), preamble=_preamble(case_id, source), rows=tuple(rows))


def _marks_shape(case_id: str) -> workbook.Tab:
    return workbook.Tab(case_id, (
        workbook.Column("Page", width=8),
        workbook.Column("Flag", width=14),
        workbook.Column("Kinds", "text", width=32, wrap=True, literal_text=True),
        workbook.Column("Draft kinds", width=32, wrap=True, literal_text=True, font_color="808080"),
        workbook.Column("Numbers", "text", width=65, wrap=True, literal_text=True),
        workbook.Column("Draft numbers", width=65, wrap=True, literal_text=True, font_color="808080"),
        workbook.Column("Expected", "text", width=25, wrap=True, literal_text=True),
        workbook.Column("Draft expected", width=25, wrap=True, literal_text=True, font_color="808080"),
    ), "Page")


def _text_tab(case_id: str, source: str, transcriptions: Sequence[Mapping[str, Any]]) -> workbook.Tab:
    rows = []
    for record in transcriptions:
        for ordinal, line in enumerate(format_text(record["text"]), 1):
            rows.append((record["page"], ordinal, record["kind"] if ordinal == 1 else "", line, line))
    return replace(_text_shape(case_id), preamble=_preamble(case_id, source), rows=tuple(rows))


def _text_shape(case_id: str) -> workbook.Tab:
    return workbook.Tab(_text_tab_name(case_id), (
        workbook.Column("Page", width=8),
        workbook.Column("Line", width=8),
        workbook.Column("Kind", width=18),
        workbook.Column("Text", "text", width=85, wrap=True, literal_text=True),
        workbook.Column("Draft text", width=85, wrap=True, literal_text=True, font_color="808080"),
    ), "Page")


def book(draft: drafts.Drafts) -> workbook.Book:
    """Declare the check's guide, index, and document tabs from validated drafts."""

    by_case: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for transcription in draft.transcriptions:
        by_case[transcription["case_id"]].append(transcription)
    index_rows = []
    tabs = []
    for case, document in zip(draft.documents.cases, draft.documents.marks, strict=True):
        case_id = cast(str, case["id"])
        source = cast(Mapping[str, str], case["source"])["url"]
        transcriptions = sorted(by_case[case_id], key=lambda item: item["page"])
        text_tab = _text_tab_name(case_id) if transcriptions else ""
        if len(case_id) > 31 or len(text_tab) > 31:
            raise Refusal("case id does not fit a workbook tab", "Use discovery case ids that fit the workbook's tab names.")
        index_rows.append((case_id, source, len(document["pages"]),
                           _WORD_SEPARATOR.join(str(item["page"]) for item in transcriptions), text_tab, ""))
        tabs.append(_marks_tab(document, source))
        if transcriptions:
            tabs.append(_text_tab(case_id, source, transcriptions))
    shape = _book_shape()
    return replace(shape, index=replace(shape.index, rows=tuple(index_rows)), tabs=tuple(tabs))


def _book_shape() -> workbook.Book:
    return workbook.Book("Start here", GUIDE, workbook.Index("Cases", (
        workbook.Column("Case", width=18),
        workbook.Column(_LINK_COLUMN, width=14),
        workbook.Column("Pages", width=8),
        workbook.Column("Sampled pages", width=48),
        workbook.Column("Text tab", width=22),
        workbook.Column("Verdict", "list", ("checked",), width=14, allow_blank=True),
    ), "Case", hyperlinks={_LINK_COLUMN: "open PDF"}), guide_headings=_GUIDE_HEADINGS)


def _answers(index: workbook.Index, *, omitted: tuple[str, ...] = (_LINK_COLUMN,)) -> workbook.Index:
    """The index without its link column, which a spreadsheet may rewrite and no answer rests on."""

    kept = [position for position, column in enumerate(index.columns) if column.name not in omitted]
    return replace(index, columns=tuple(index.columns[position] for position in kept),
                   rows=tuple(tuple(row[position] for position in kept) for row in index.rows), hyperlinks={})


def export(directory: Path, out: Path, *, root: Path = drafts.DEFAULT_ROOT, stdout: TextIO) -> None:
    """Freeze the validated drafts and export the check's workbook."""

    if supplement.is_supplement(directory.resolve()):
        supplement.export(directory, out, root=root, stdout=stdout)
        return
    draft = drafts.freeze(directory, root=root)
    shape = book(draft)
    count, rows = workbook.export(shape, out, checkout=root)
    print(f"exported {count + 2} tabs, {rows} review rows, {len(shape.index.rows)} index rows", file=stdout)



_CHECK_FIX = "Correct the cells or restore the pinned inputs, then import again."
_SET_FIX = "Restore the eval set's original files, then retry the import."
_MARK_FIELDS: Final[tuple[tuple[str, str, Callable[[str], object]], ...]] = (
    ("kinds", "Kinds", parse_kinds), ("numbers", "Numbers", parse_numbers),
    ("expected", "Expected", parse_expected),
)
_FILES = (discovery_marks.MARKS_PATH, discovery_marks.TRANSCRIPTIONS_PATH)


@dataclass(frozen=True, slots=True)
class Checked:
    """Validated checked records and the locations of their sampled pages."""

    marks: tuple[discovery_marks.DiscoveryMarks, ...] = field(repr=False)
    transcriptions: tuple[discovery_marks.Transcription, ...] = field(repr=False)
    set_aside: tuple[drafts.SamplePage, ...]
    text_rows: Mapping[drafts.PageRef, int]


@dataclass(frozen=True, slots=True)
class Intake:
    """New records and the dispositions from this return."""

    marks: tuple[discovery_marks.DiscoveryMarks, ...] = field(repr=False)
    transcriptions: tuple[discovery_marks.Transcription, ...] = field(repr=False)
    waiting: tuple[str, ...]
    taken_before: tuple[str, ...]
    set_aside: tuple[drafts.SamplePage, ...]
    transcriptions_taken_before: tuple[drafts.PageRef, ...] = ()


def _refuse_findings(findings: Sequence[workbook.Finding]) -> None:
    if findings:
        raise Refusal(f"{len(findings)} findings; nothing written", _CHECK_FIX, findings)


def _read_workbook(data: bytes, shape: workbook.Book) -> workbook.Imported:
    try:
        return workbook.import_(data, shape, read_fixed=True)
    except Exception as error:
        raise Refusal("workbook cannot be opened", "Restore a readable checked workbook, then retry.") from error


def _checked_ids(imported: workbook.Imported, findings: list[workbook.Finding]) -> set[str]:
    checked: set[str] = set()
    seen: set[str] = set()
    for row, values in imported.index_rows.items():
        if "Case" not in values:
            continue
        case_id = values.get("Case")
        if not isinstance(case_id, str) or not evalset.DISCOVERY_ID_PATTERN.fullmatch(case_id):
            findings.append(workbook.Finding("Cases", row, "Case", "case-id-invalid"))
            continue
        if case_id in seen:
            findings.append(workbook.Finding("Cases", row, "Case", "case-id-repeated"))
        seen.add(case_id)
        if values.get("Verdict") == "checked":
            checked.add(case_id)
    return checked


def _fixed_rows(
    title: str, id_column: str, columns: Sequence[workbook.Column], expected: Sequence[Sequence[object]],
    rows: Mapping[int, Mapping[str, object]], first: int, findings: list[workbook.Finding],
    *, selected_rows: set[int] | None = None,
) -> None:
    """Compare all present fixed cells against their original physical rows."""

    for row, original in enumerate(expected, first):
        if selected_rows is not None and row not in selected_rows:
            continue
        values = rows.get(row)
        if values is None:
            findings.append(workbook.Finding(title, row, id_column, "row-missing"))
            continue
        for column, before in zip(columns, original, strict=True):
            if column.kind != "fixed" or column.name not in values:
                continue
            after = values[column.name]
            if after is None and before == "":
                continue
            if (column.literal_text and isinstance(before, str) and isinstance(after, str)
                    and _worksheet_text(before) == _worksheet_text(after)):
                continue
            if isinstance(before, int) and isinstance(after, bool) or after != before:
                findings.append(workbook.Finding(title, row, column.name, "fixed-cell-changed"))
    for row in rows:
        if row >= first + len(expected):
            findings.append(workbook.Finding(title, row, id_column, "row-added"))


def _mark_finding(case_id: str, finding: evalset.Finding) -> workbook.Finding:
    match = re.match(r"pages\[([0-9]+)\](?:\.drafted)?(?:\.([a-z_]+))?", finding.rule)
    if match is None:
        return workbook.Finding(case_id, workbook.HEADER_ROW, "Page", finding.rule)
    column = {"kinds": "Kinds", "numbers": "Numbers", "expected": "Expected"}.get(match[2], "Page")
    return workbook.Finding(case_id, workbook.HEADER_ROW + int(match[1]), column, finding.rule)


def _assemble_marks(
    document: Mapping[str, Any], rows: Mapping[int, Mapping[str, object]],
    signed: Mapping[str, str], findings: list[workbook.Finding],
) -> tuple[dict[str, Any], bool]:
    case_id = document["case_id"]
    start = len(findings)
    incomplete = False
    pages = []
    for original in document["pages"]:
        row = workbook.HEADER_ROW + original["page"]
        values = rows.get(row, {})
        page = dict(original)
        changed = {}
        for key, column, parser in _MARK_FIELDS:
            text = values.get(column)
            if not isinstance(text, str):
                incomplete = True
                continue
            try:
                parsed = parser(text)
            except ValueError as error:
                findings.append(workbook.Finding(case_id, row, column, str(error)))
                continue
            page[key] = parsed
            if parsed != original[key]:
                changed[key] = original[key]
        if changed:
            page["drafted"] = changed
        pages.append(page)
    value = {"case_id": case_id, "file": document["file"], "pages": pages, "signed": signed}
    return value, not incomplete and len(findings) == start


def _assemble_transcription(
    original: Mapping[str, Any], rows: Mapping[int, Mapping[str, object]],
    ordinals: Sequence[int], signed: Mapping[str, str],
) -> tuple[dict[str, Any], dict[int, tuple[str, ...]], bool]:
    cells: dict[int, tuple[str, ...]] = {}
    incomplete = False
    for row, line in zip(ordinals, format_text(original["text"]), strict=True):
        text = rows.get(row, {}).get("Text")
        if not isinstance(text, str):
            incomplete = True
            cells[row] = (line,)
        else:
            cells[row] = parse_text(text)
    checked_text = "\n".join(line for lines in cells.values() for line in lines)
    value = {**original, "text": checked_text}
    if checked_text != original["text"]:
        value["drafted"] = original["text"]
    value["signed"] = signed
    return value, cells, not incomplete


def _validate_text(
    value: Mapping[str, Any], cells: Mapping[int, tuple[str, ...]], findings: list[workbook.Finding],
) -> bool:
    tab = _text_tab_name(value["case_id"])
    violations = discovery_marks.validate_transcription_line(value)
    for finding in violations:
        rule = finding.rule.removeprefix("text ")
        affected = [row for row, lines in cells.items() if lines and rule in discovery_marks.text_rules("\n".join(lines))]
        findings.extend(workbook.Finding(tab, row, "Text", finding.rule) for row in affected or [next(iter(cells))])
    return not violations


def _page_rows(tab: workbook.Tab, header: int) -> dict[int, list[int]]:
    ordinals: dict[int, list[int]] = defaultdict(list)
    for row, values in enumerate(tab.rows, header + 1):
        ordinals[cast(int, values[0])].append(row)
    return ordinals


def _assemble(
    draft: drafts.Drafts, shape: workbook.Book, imported: workbook.Imported, checked: set[str],
    signed: Mapping[str, str], findings: list[workbook.Finding],
) -> Checked:
    """Assemble all checked documents and validate their marked and sampled pages."""

    assembled_marks = []
    assembled_texts = []
    text_rows: dict[drafts.PageRef, int] = {}
    tabs = {tab.title: tab for tab in shape.tabs}
    by_case: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for draft_text in draft.transcriptions:
        by_case[draft_text["case_id"]].append(draft_text)
    for document in draft.documents.marks:
        case_id = document["case_id"]
        if case_id not in checked:
            continue
        assembled_marks.append(_assemble_marks(document, imported.tab_rows.get(case_id, {}), signed, findings))
        text_tab = tabs.get(_text_tab_name(case_id))
        if text_tab is None:
            continue
        ordinals = _page_rows(text_tab, shape.header_row)
        for original in sorted(by_case[case_id], key=lambda item: item["page"]):
            page = original["page"]
            text_rows[case_id, page] = ordinals[page][0]
            assembled_texts.append(_assemble_transcription(original, imported.tab_rows.get(text_tab.title, {}),
                                                            ordinals[page], signed))

    marks = {}
    transcriptions = []
    set_aside = []
    for value, complete in assembled_marks:
        violations = discovery_marks.validate_line(value)
        findings.extend(_mark_finding(value["case_id"], finding) for finding in violations)
        if complete and not violations:
            marks[value["case_id"]] = discovery_marks.marks_record(value)
    for text_value, cells, text_complete in assembled_texts:
        case_id, page, kind = text_value["case_id"], text_value["page"], text_value["kind"]
        mark = marks.get(case_id)
        if mark is not None and kind not in discovery_marks.sample_kinds(mark.pages[page - 1].kinds):
            set_aside.append(drafts.SamplePage(case_id, page, kind))
            continue
        valid = _validate_text(text_value, cells, findings)
        if mark is not None and text_complete and valid:
            transcriptions.append(discovery_marks.transcription_record(text_value))
    return Checked(tuple(marks.values()), tuple(transcriptions), tuple(set_aside), text_rows)


def _read_previous(set_root: Path) -> dict[Path, bytes | None]:
    previous: dict[Path, bytes | None] = {}
    for relative in _FILES:
        try:
            previous[relative] = (set_root / relative).read_bytes()
        except FileNotFoundError:
            previous[relative] = None
        except OSError as error:
            raise Refusal("committed marks or transcriptions cannot be read", _SET_FIX) from error
    return previous


def _taken_marks_findings(
    old: discovery_marks.DiscoveryMarks, new: discovery_marks.DiscoveryMarks, findings: list[workbook.Finding],
) -> None:
    if old.sha256 != new.sha256 or old.page_count != new.page_count:
        findings.append(workbook.Finding(new.case_id, workbook.HEADER_ROW, "Page", "taken-document-changed"))
    for before, after in zip(old.pages, new.pages, strict=False):
        for key, column, _ in _MARK_FIELDS:
            if (getattr(before, key) != getattr(after, key)
                    or getattr(before.drafted, key, None) != getattr(after.drafted, key, None)):
                findings.append(workbook.Finding(new.case_id, workbook.HEADER_ROW + after.page, column, "taken-document-changed"))


def _intake(
    records: Checked, waiting: tuple[str, ...], previous: Mapping[Path, bytes | None],
    findings: list[workbook.Finding],
) -> Intake:
    """Compare taken records without their signatures, retaining only new lines."""

    old_marks = discovery_marks.parse_bytes(previous[discovery_marks.MARKS_PATH] or b"")
    old_transcriptions = discovery_marks.parse_transcription_bytes(previous[discovery_marks.TRANSCRIPTIONS_PATH] or b"")
    marks_by_id = {located.record.case_id: located.record for located in old_marks.records}
    texts_by_page = {(located.record.case_id, located.record.page): located.record for located in old_transcriptions.records}
    taken_before = []
    marks = []
    transcriptions = []
    transcriptions_taken_before = []
    for record in records.marks:
        old = marks_by_id.get(record.case_id)
        if old is None:
            marks.append(record)
        elif replace(record, signed_by=old.signed_by, signed_on=old.signed_on) == old:
            taken_before.append(record.case_id)
        else:
            _taken_marks_findings(old, record, findings)
    for transcription in records.transcriptions:
        ref = transcription.case_id, transcription.page
        old_text = texts_by_page.get(ref)
        if old_text is None:
            transcriptions.append(transcription)
        elif replace(transcription, signed_by=old_text.signed_by, signed_on=old_text.signed_on) == old_text:
            transcriptions_taken_before.append(ref)
        else:
            findings.append(workbook.Finding(_text_tab_name(transcription.case_id), records.text_rows[ref], "Text", "taken-transcription-changed"))
    return Intake(tuple(marks), tuple(transcriptions), waiting, tuple(taken_before), records.set_aside, tuple(transcriptions_taken_before))


def _copy_set(set_root: Path, target: Path) -> None:
    """Copy the loader's case and id files, leaving the two intake files to their snapshot."""

    def ignored(directory: str, names: list[str]) -> list[str]:
        paths = [Path(directory) / name for name in names]
        return [path.name for path in paths if not path.is_dir()
                and (path.suffix not in (".jsonl", ".ids") or path.relative_to(set_root) in _FILES)]

    try:
        shutil.copytree(set_root, target, ignore=ignored, copy_function=shutil.copyfile)
    except OSError as error:
        raise Refusal("eval-set copy cannot be prepared", _SET_FIX) from error


def _payloads(intake: Intake, previous: Mapping[Path, bytes | None]) -> dict[Path, bytes]:
    appended = {
        discovery_marks.MARKS_PATH: "".join(discovery_marks.serialize(record) for record in intake.marks),
        discovery_marks.TRANSCRIPTIONS_PATH: "".join(discovery_marks.serialize_transcription(record) for record in intake.transcriptions),
    }
    return {relative: (previous[relative] or b"") + text.encode("utf-8") for relative, text in appended.items() if text}


def _validate_set(
    target: Path, previous: Mapping[Path, bytes | None], payloads: Mapping[Path, bytes],
    checked: Checked, findings: list[workbook.Finding],
) -> None:
    for relative in _FILES:
        data = payloads.get(relative, previous[relative])
        if data is not None:
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    result = evalset.load_set(target)
    transcription_data = payloads.get(discovery_marks.TRANSCRIPTIONS_PATH, previous[discovery_marks.TRANSCRIPTIONS_PATH]) or b""
    refs_by_line = {located.line: (located.record.case_id, located.record.page)
                    for located in discovery_marks.parse_transcription_bytes(transcription_data).records}
    # The file parsers' rules are content-free. Other eval-set findings may
    # quote their own invalid inputs, so report their locations only.
    for finding in result.findings:
        if finding.file == discovery_marks.MARKS_PATH.as_posix() and finding.id is not None:
            findings.append(_mark_finding(finding.id, finding))
        elif finding.file == discovery_marks.TRANSCRIPTIONS_PATH.as_posix() and finding.id is not None:
            ref = refs_by_line.get(finding.line or 0)
            row = checked.text_rows.get(ref, workbook.HEADER_ROW) if ref is not None else workbook.HEADER_ROW
            findings.append(workbook.Finding(_text_tab_name(finding.id), row, "Text", finding.rule))
        elif finding.file in {relative.as_posix() for relative in _FILES}:
            findings.append(workbook.Finding("Cases", 0, "Case", f"{finding.file} line {finding.line or 0}: {finding.rule}"))
        else:
            findings.append(workbook.Finding("Cases", 0, "Case", f"eval set finding in {finding.file} line {finding.line or 0}"))


def _write_batch(
    set_root: Path, previous: Mapping[Path, bytes | None], payloads: Mapping[Path, bytes], *, dry_run: bool,
) -> None:
    """Hold the two input files under a directory lock and append marks first."""

    try:
        descriptor = os.open(set_root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            if _read_previous(set_root) != previous:
                raise Refusal("marks or transcriptions moved during import", "Read the latest set and retry the import.")
            if dry_run:
                return
            marks_path = set_root / discovery_marks.MARKS_PATH
            marks_written = discovery_marks.MARKS_PATH in payloads
            if marks_written:
                kits.write_atomic(marks_path, payloads[discovery_marks.MARKS_PATH])
            try:
                if discovery_marks.TRANSCRIPTIONS_PATH in payloads:
                    kits.write_atomic(set_root / discovery_marks.TRANSCRIPTIONS_PATH, payloads[discovery_marks.TRANSCRIPTIONS_PATH])
            except BaseException:
                if marks_written:
                    try:
                        original = previous[discovery_marks.MARKS_PATH]
                        if original is None:
                            marks_path.unlink(missing_ok=True)
                        else:
                            kits.write_atomic(marks_path, original)
                    except OSError as error:
                        raise Refusal("marks could not be restored after transcription write failed", _SET_FIX) from error
                raise
        finally:
            os.close(descriptor)
    except OSError as error:
        raise Refusal("marks or transcriptions could not be appended", "Make the eval set writable, then retry the import.") from error


def _text_summary(intake: Intake, *, stdout: TextIO) -> None:
    print(f"transcriptions taken: {len(intake.transcriptions)}, set aside: {len(intake.set_aside)}", file=stdout)
    for record in intake.transcriptions:
        print(f"taken transcription {record.case_id}:{record.page} {record.kind}", file=stdout)
    for page in intake.set_aside:
        print(f"set aside {page.case_id}:{page.page} {page.kind}", file=stdout)
    corrected = Counter(record.kind for record in intake.transcriptions if record.drafted is not None)
    for kind in discovery_marks.SAMPLE_KINDS:
        print(f"transcriptions corrected {kind}: {corrected[kind]}", file=stdout)


def _write_summary(intake: Intake, *, dry_run: bool, stdout: TextIO) -> None:
    if dry_run:
        print("dry run: nothing written", file=stdout)
    elif not intake.marks and not intake.transcriptions:
        print("nothing written", file=stdout)
    else:
        print(f"written: {len(intake.marks)} marks, {len(intake.transcriptions)} transcriptions", file=stdout)


def _summary(intake: Intake, directory: Path, set_root: Path, filled: Mapping[drafts.PageRef, str], *,
             dry_run: bool, stdout: TextIO) -> None:
    taken = tuple(record.case_id for record in intake.marks)
    for name, ids in (("taken", taken), ("waiting", intake.waiting), ("taken before", intake.taken_before)):
        print(f"documents {name}: {len(ids)}" + (" " + ", ".join(ids) if ids else ""), file=stdout)
    for key in discovery_marks.DRAFTED_KEYS:
        count = sum(getattr(page.drafted, key, None) is not None for record in intake.marks for page in record.pages)
        print(f"pages corrected {key}: {count}", file=stdout)
    _text_summary(intake, stdout=stdout)
    _write_summary(intake, dry_run=dry_run, stdout=stdout)
    unresolved = []
    for page in intake.set_aside:
        if page.ref in filled:
            print(filled[page.ref], file=stdout)
        else:
            unresolved.append(page)
    if unresolved:
        passes = " ".join(f"--pass {page.case_id}:{page.page}" for page in unresolved)
        print(f"next: python3 -m tools.discovery.sample replace {shlex.quote(str(directory))} --set {shlex.quote(str(set_root))} {passes}", file=stdout)


def import_(
    path: Path, directory: Path, *, signer: str, on: str, dry_run: bool = False,
    root: Path = drafts.DEFAULT_ROOT, set_root: Path | None = None, stdout: TextIO,
) -> None:
    """Validate a returned workbook as a batch before appending any checked lines."""

    if not evalset.ROLE_PATTERN.fullmatch(signer) or not evalset.valid_iso_date(on):
        raise Refusal("signer or date is invalid", "Provide a role id and ISO date, then retry.")
    if supplement.is_supplement(directory.resolve()):
        supplement.import_(path, directory, signer=signer, on=on, dry_run=dry_run, root=root, set_root=set_root, stdout=stdout)
        return
    selected_set = root / evalset.SET_ROOT if set_root is None else set_root
    try:
        data = path.read_bytes()
    except OSError as error:
        raise Refusal("workbook cannot be opened", "Restore a readable checked workbook, then retry.") from error
    shape = _book_shape()
    shape = replace(shape, index=_answers(shape.index))
    index = _read_workbook(data, shape)
    findings = list(index.findings)
    checked = _checked_ids(index, findings)
    # Read checked tabs before holding the draft manifest. A text tab's actual
    # membership is confirmed by the pinned sample below.
    tabs = tuple(tab for case_id in sorted(checked) for tab in (_marks_shape(case_id), _text_shape(case_id)))
    imported = _read_workbook(data, replace(shape, tabs=tabs)) if tabs else index
    declared = {values.get("Case") for values in index.index_rows.values() if values.get("Text tab")}
    previous = _read_previous(selected_set)
    with tempfile.TemporaryDirectory() as directory_name:
        target = Path(directory_name) / selected_set.name
        _copy_set(selected_set, target)
        try:
            draft = drafts.read(directory, root=root, set_root=target)
        except kits.DraftError as error:
            findings.extend(f for f in imported.findings if f.tab != shape.index.title and (
                not f.tab.endswith("-text") or f.tab.removesuffix("-text") in declared or f.kind != workbook.TAB_MISSING
            ))
            problems = error.problems if isinstance(error, drafts.ManifestError) else (error.problem,)
            findings.extend(workbook.Finding("Cases", 0, "Case", f"{error.stage}: {problem}") for problem in problems)
            _validate_set(target, previous, {}, Checked((), (), (), {}), findings)
            _refuse_findings(findings)
            raise
        shape = book(draft)
        shape = replace(shape, index=_answers(shape.index))
        actual_tabs = {tab.title for tab in shape.tabs}
        findings.extend(f for f in imported.findings if f.tab in actual_tabs)
        _fixed_rows(shape.index.title, shape.index.id_column, shape.index.columns, shape.index.rows,
                    imported.index_rows, 2, findings)
        for tab in shape.tabs:
            if tab.title.removesuffix("-text") in checked and tab.title in imported.tab_rows:
                _fixed_rows(tab.title, tab.id_column, tab.columns, tab.rows, imported.tab_rows[tab.title], shape.header_row + 1, findings)
        records = _assemble(draft, shape, imported, checked, {"by": signer, "on": on}, findings)
        waiting = tuple(document["case_id"] for document in draft.documents.marks if document["case_id"] not in checked)
        intake = _intake(records, waiting, previous, findings)
        payloads = _payloads(intake, previous)
        _validate_set(target, previous, payloads, records, findings)
        _refuse_findings(findings)
        filled = {}
        if intake.set_aside:
            assigned = supplement.assignments(supplement.history(directory.resolve(), draft.sample))
            filled = {page.ref: supplement.assignment_text(*assigned[page.ref]) for page in intake.set_aside if page.ref in assigned}
        if kits.pin_file(selected_set / drafts.CASE_PATH) != kits.pin_file(target / drafts.CASE_PATH):
            raise Refusal("case file moved during import", "Restore the pinned cases and retry the import.")
        _write_batch(selected_set, previous, payloads, dry_run=dry_run)
    _summary(intake, directory, selected_set, filled, dry_run=dry_run, stdout=stdout)


def main(argv: Sequence[str] | None = None, *, root: Path | None = None,
         stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Run a workbook command and return a content-free status."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    parser = kits.ArgumentParser(
        "discovery workbook", errors,
        "discovery workbook: invalid arguments. Fix: Use export <draft dir> <workbook> or import <workbook> <draft dir> --signer <role id> --on <ISO date>.",
        description=__doc__,
    )
    parser.add_argument("command", choices=("export", "import"))
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    parser.add_argument("--signer")
    parser.add_argument("--on")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--set", dest="set_root", type=Path)
    try:
        with redirect_stdout(output), redirect_stderr(errors):
            args = parser.parse_args(argv)
            if args.command == "export" and (args.signer is not None or args.on is not None or args.dry_run or args.set_root is not None):
                parser.error("import options require import")
            if args.command == "import" and (args.signer is None or args.on is None):
                parser.error("import requires signer and on")
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    try:
        checkout = drafts.DEFAULT_ROOT if root is None else root
        if args.command == "export":
            export(args.first, args.second, root=checkout, stdout=output)
        else:
            import_(args.first, args.second, signer=args.signer, on=args.on, dry_run=args.dry_run,
                    root=checkout, set_root=args.set_root, stdout=output)
    except (Refusal, workbook.WorkbookError, kits.DraftError) as error:
        problem = f"{error.stage}: {error.problem}" if isinstance(error, kits.DraftError) else error.problem
        print(f"discovery workbook: refused — {problem}. Fix: {error.fix}", file=errors)
        if isinstance(error, Refusal):
            for finding in error.findings:
                print(f"{finding.tab} row {finding.row} {finding.column}: {finding.kind}", file=errors)
        return 1
    except Exception as error:  # noqa: BLE001 - command boundary keeps workbook and draft text out of diagnostics
        print(f"discovery workbook: internal error ({type(error).__name__}). Fix: Repair the draft inputs or tool, then retry.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
