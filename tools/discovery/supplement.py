"""Draw and check replacement discovery transcriptions in frozen supplements."""

import fcntl
import json
import os
import re
import tempfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final, TextIO, cast

from gideon.evaluation import discovery_marks, evalset
from tools import kits
from tools import workbook as layer
from tools.discovery import Refusal, drafts, sample

SUPPLEMENTS: Final[Path] = Path("supplements")
_SAMPLE_KEYS: Final[tuple[str, ...]] = ("seed", "set_root", "original_manifest", "marks", "slots")
_SLOT_KEYS: Final[tuple[str, ...]] = ("vacated", "replacement", "passed")
_MANIFEST_FIX: Final[str] = "Restore the pinned original and supplement files and checked marks prefix, then retry."
_DRAW_FIX: Final[str] = "Name a set-aside sampled page or a page in an unexported supplement, then retry."


@dataclass(frozen=True, slots=True)
class Slot:
    """A vacated sample slot, its current replacement, and the pages passed within it."""

    vacated: drafts.SamplePage
    replacement: drafts.SamplePage | None
    passed: tuple[drafts.PageRef, ...] = ()


@dataclass(frozen=True, slots=True)
class Supplement:
    """A numbered supplement and the pins of the inputs from which it was drawn."""

    directory: Path
    seed: int
    set_root: Path
    original_pin: tuple[int, str]
    marks_pin: tuple[int, str]
    slots: tuple[Slot, ...]

    @property
    def pages(self) -> tuple[drafts.SamplePage, ...]:
        return tuple(slot.replacement for slot in self.slots if slot.replacement is not None)


@dataclass(frozen=True, slots=True)
class Review:
    """A pinned supplement's sample and transcription draft."""

    supplement: Supplement
    original: drafts.Drafts = field(repr=False)
    transcriptions: tuple[dict[str, Any], ...] = field(repr=False)


def is_supplement(directory: Path) -> bool:
    return directory.parent.name == SUPPLEMENTS.name and re.fullmatch(r"[0-9]{3,}", directory.name) is not None


def _origin(directory: Path) -> Path:
    return directory.parent.parent if is_supplement(directory) else directory


@contextmanager
def _locked(origin: Path):
    """Serialize a supplement's draw and freeze without writing a lock file."""

    descriptor = os.open(origin, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _refusal(problem: str) -> kits.DraftError:
    return kits.DraftError("supplement", problem, _MANIFEST_FIX)


def _pin(path: Path) -> tuple[int, str]:
    try:
        pin = kits.pin_file(path)
    except OSError as error:
        raise _refusal(f"{path.name} cannot be pinned") from error
    if pin is None:
        raise _refusal(f"{path.name} is absent")
    return pin


def _pin_value(value: object) -> tuple[int, str]:
    if not isinstance(value, list) or len(value) != 2 or type(value[0]) is not int or value[0] < 0 or not kits.is_hex(value[1]):
        raise _refusal("supplement pin shape")
    return value[0], value[1]


def _page_value(page: drafts.SamplePage) -> dict[str, object]:
    return {"case_id": page.case_id, "page": page.page, "kind": page.kind}


def _page(value: object) -> drafts.SamplePage:
    ref = drafts._page_ref(value, drafts.SAMPLE_PAGE_KEYS, "supplement page")
    kind = cast(Mapping[str, object], value)["kind"]
    if kind not in discovery_marks.SAMPLE_KINDS:
        raise _refusal("supplement kind vocabulary")
    return drafts.SamplePage(*ref, cast(str, kind))


def _sample_bytes(draw: Supplement) -> bytes:
    value = {
        "seed": draw.seed, "set_root": str(draw.set_root), "original_manifest": draw.original_pin, "marks": draw.marks_pin,
        "slots": [
            {"vacated": _page_value(slot.vacated),
             "replacement": _page_value(slot.replacement) if slot.replacement is not None else None,
             "passed": [{"case_id": case_id, "page": page} for case_id, page in slot.passed]}
            for slot in draw.slots
        ],
    }
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_sample(directory: Path) -> Supplement:
    try:
        value = json.loads(drafts._read_bytes(directory / drafts.SAMPLE_PATH).decode("utf-8"), object_pairs_hook=drafts._unique_object)
    except (ValueError, RecursionError) as error:
        raise _refusal("supplement sample is not JSON") from error
    if (not isinstance(value, dict) or tuple(value) != _SAMPLE_KEYS or type(value["seed"]) is not int
            or not isinstance(value["set_root"], str) or not Path(value["set_root"]).is_absolute()
            or not isinstance(value["slots"], list) or not value["slots"]):
        raise _refusal("supplement sample keys or fields")
    slots = []
    for item in value["slots"]:
        if not isinstance(item, dict) or tuple(item) != _SLOT_KEYS or not isinstance(item["passed"], list):
            raise _refusal("supplement slot keys or fields")
        vacated = _page(item["vacated"])
        replacement = None if item["replacement"] is None else _page(item["replacement"])
        if replacement is not None and replacement.kind != vacated.kind:
            raise _refusal("replacement kind differs from vacated slot")
        passed = tuple(drafts._page_ref(ref, drafts.PAGE_REF_KEYS, "supplement passed page") for ref in item["passed"])
        slots.append(Slot(vacated, replacement, passed))
    return Supplement(directory, value["seed"], Path(value["set_root"]),
                      _pin_value(value["original_manifest"]), _pin_value(value["marks"]), tuple(slots))


def _manifest(directory: Path) -> dict[str, tuple[int, str]]:
    value = kits.read_manifest(
        directory / drafts.MANIFEST_PATH, keys=drafts.MANIFEST_KEYS,
        format_field="format", format_value=drafts.MANIFEST_FORMAT,
        unreadable=lambda: _refusal("supplement manifest cannot be read"), not_json=lambda: _refusal("supplement manifest is not JSON"),
        unsupported_format=lambda: _refusal("supplement manifest format"), invalid_shape=lambda: _refusal("supplement manifest keys or order"),
    )
    pins = value["pins"]
    if not isinstance(pins, dict) or tuple(pins) != ("original_manifest", "marks", drafts.SAMPLE_PATH.name, drafts.TRANSCRIPTIONS_DRAFT_PATH.name):
        raise _refusal("supplement manifest pin keys or order")
    return {name: _pin_value(pin) for name, pin in pins.items()}


def history(origin: Path, original: drafts.Sample) -> tuple[Supplement, ...]:
    """Read the slot ledger in numbered order, checking its lineage and frozen samples."""

    parent = origin / SUPPLEMENTS
    if parent.is_symlink():
        raise _refusal("supplements directory is a symlink")
    if not parent.exists():
        return ()
    original_pin = _pin(origin / drafts.MANIFEST_PATH)
    known = {page.ref: page for page in original.pages}
    used = set(known) | set(original.passed)
    vacated_refs: set[drafts.PageRef] = set()
    draws = []
    for directory in sorted(parent.iterdir(), key=lambda path: int(path.name) if path.name.isdecimal() else 0):
        if not directory.is_dir() or not is_supplement(directory):
            continue
        if directory.resolve().parent != parent.resolve():
            raise _refusal("supplement directory leaves its parent")
        draw = _read_sample(directory)
        if draw.seed != original.seed or draw.original_pin != original_pin:
            raise _refusal("supplement differs from original manifest or seed")
        if (directory / drafts.MANIFEST_PATH).exists():
            pins = _manifest(directory)
            if (pins["original_manifest"] != draw.original_pin or pins["marks"] != draw.marks_pin
                    or pins[drafts.SAMPLE_PATH.name] != _pin(directory / drafts.SAMPLE_PATH)):
                raise _refusal("supplement sample differs from manifest")
        for slot in draw.slots:
            if known.get(slot.vacated.ref) != slot.vacated or slot.vacated.ref in vacated_refs:
                raise _refusal("unknown or repeated vacated slot")
            vacated_refs.add(slot.vacated.ref)
        for slot in draw.slots:
            refs = (*slot.passed, *((slot.replacement.ref,) if slot.replacement is not None else ()))
            for ref in refs:
                if ref in used:
                    raise _refusal("replacement or passed page already held")
                used.add(ref)
            if slot.replacement is not None:
                known[slot.replacement.ref] = slot.replacement
        draws.append(draw)
    return tuple(draws)


def assignments(draws: Sequence[Supplement]) -> dict[drafts.PageRef, tuple[Supplement, Slot]]:
    """Locate the supplement that has already dealt with each vacated slot or passed page."""

    return {ref: (draw, slot) for draw in draws for slot in draw.slots for ref in (slot.vacated.ref, *slot.passed)}


def assignment_text(draw: Supplement, slot: Slot) -> str:
    vacated = slot.vacated
    replacement = slot.replacement
    outcome = f"{replacement.case_id}:{replacement.page}" if replacement is not None else "unfilled"
    return f"supplement {draw.directory.name}: {vacated.case_id}:{vacated.page} {vacated.kind} -> {outcome}"


def _hold_marks(draw: Supplement, set_root: Path) -> None:
    try:
        held = kits.hold_file(discovery_marks.path_for(set_root), draw.marks_pin)
    except OSError as error:
        raise _refusal("checked marks prefix cannot be read") from error
    if not held:
        raise _refusal("checked marks prefix differs from pin")


def _write_draws(draws: Sequence[Supplement]) -> None:
    """Publish new and updated samples, restoring prior samples if a batch fails."""

    previous: dict[Path, bytes | None] = {}
    for draw in draws:
        path = draw.directory / drafts.SAMPLE_PATH
        previous[path] = path.read_bytes() if path.exists() else None
    written: list[Path] = []
    try:
        for draw in draws:
            path = draw.directory / drafts.SAMPLE_PATH
            kits.write_atomic(path, _sample_bytes(draw))
            written.append(path)
    except BaseException:
        for path in reversed(written):
            old = previous[path]
            if old is None:
                path.unlink(missing_ok=True)
            else:
                kits.write_atomic(path, old)
        for path, old in previous.items():
            if old is None and path.parent.exists() and not any(path.parent.iterdir()):
                path.parent.rmdir()
        raise


def replace_pages(directory: Path, *, set_root: Path, passed: Sequence[drafts.PageRef], root: Path, stdout: TextIO) -> None:
    """Fill vacated checked slots, or pass an unread page inside its unfrozen supplement."""

    directory = drafts.check_directory(directory, root)
    origin = _origin(directory)
    set_root = set_root.resolve()
    if not passed or len(set(passed)) != len(passed):
        raise kits.DraftError("replace", "passed pages are absent or repeated", _DRAW_FIX)
    with _locked(origin):
        _replace_pages(origin, set_root, passed, root, stdout)


def _replace_pages(origin: Path, set_root: Path, passed: Sequence[drafts.PageRef], root: Path, stdout: TextIO) -> None:
    original = drafts.read(origin, root=root, set_root=set_root)
    draws = history(origin, original.sample)
    mark_path = discovery_marks.path_for(set_root)
    marks_pin = kits.pin_file(mark_path)
    text_path = discovery_marks.transcription_path_for(set_root)
    text_pin = kits.pin_file(text_path)
    result = evalset.load_set(set_root)
    if not result.ok or result.loaded is None:
        raise kits.DraftError("replace", "eval set has findings", "Restore the valid checked files, then retry.")
    if marks_pin is None:
        raise kits.DraftError("replace", "no documents have been checked", "Import the next return, then retry.")
    cases = {case["id"] for case in original.documents.cases}
    marks = {record.case_id: record for record in result.loaded.discovery_marks if record.case_id in cases}
    page_kinds = {(case_id, page.page): page.kinds for case_id, record in marks.items() for page in record.pages}
    waiting = cases - set(marks)
    original_pin = _pin(origin / drafts.MANIFEST_PATH)
    filled = assignments(draws)
    current = {page.ref: (draw, slot) for draw in draws for slot in draw.slots if (page := slot.replacement) is not None}
    originals = {page.ref: page for page in original.sample.pages}
    blocked = set(originals) | set(original.sample.passed) | set(filled) | set(current)
    transcribed = {(record.case_id, record.page) for record in result.loaded.discovery_transcriptions}
    blocked.update(transcribed)
    orders = sample._orders(page_kinds, original.sample.seed)
    updates: dict[Path, Supplement] = {}
    fresh: list[Slot] = []
    reported: list[tuple[Path, drafts.SamplePage]] = []
    for ref in passed:
        if ref in filled:
            previous, slot = filled[ref]
            reported.append((previous.directory, slot.vacated))
            continue
        owner = current.get(ref)
        page = owner[1].replacement if owner is not None else originals.get(ref)
        if page is None:
            raise kits.DraftError("replace", "passed page is not sampled", _DRAW_FIX)
        unfrozen = owner is not None and not (owner[0].directory / drafts.MANIFEST_PATH).exists()
        checked_kinds = page_kinds.get(ref)
        admitted = checked_kinds is not None and page.kind in discovery_marks.sample_kinds(checked_kinds)
        if checked_kinds is None or ref in transcribed or (not unfrozen and admitted):
            raise kits.DraftError("replace", "passed page is not set aside by checked marks", _DRAW_FIX)
        chosen = next((candidate for candidate in sample._rounds(orders[page.kind]) if candidate not in blocked), None)
        if chosen is None and waiting:
            raise kits.DraftError("replace", "no eligible checked page for the slot", "Import the next return, then retry.")
        replacement = drafts.SamplePage(*chosen, page.kind) if chosen is not None else None
        if chosen is not None:
            blocked.add(chosen)
        if unfrozen and owner is not None:
            draw, slot = owner
            if admitted:
                _hold_marks(draw, set_root)
            draw = updates.get(draw.directory, draw)
            updated = replace(slot, replacement=replacement, passed=(*slot.passed, ref))
            updates[draw.directory] = replace(draw, set_root=set_root, marks_pin=marks_pin,
                                              slots=tuple(updated if item.vacated == slot.vacated else item for item in draw.slots))
            reported.append((draw.directory, slot.vacated))
        else:
            fresh.append(Slot(page, replacement))
    if fresh:
        number = max((int(draw.directory.name) for draw in draws), default=0) + 1
        destination = origin / SUPPLEMENTS / f"{number:03d}"
        draw = Supplement(destination, original.sample.seed, set_root, original_pin, marks_pin, tuple(fresh))
        updates[destination] = draw
        reported.extend((destination, slot.vacated) for slot in fresh)
    if kits.pin_file(mark_path) != marks_pin or kits.pin_file(text_path) != text_pin:
        raise kits.DraftError("replace", "checked files moved during the draw", "Read the latest return and retry.")
    if updates:
        _write_draws(tuple(updates.values()))
    by_path = {draw.directory: draw for draw in draws} | updates
    for path, vacated in reported:
        draw = by_path[path]
        slot = next(slot for slot in draw.slots if slot.vacated == vacated)
        print(assignment_text(draw, slot), file=stdout)
        if slot.replacement is not None:
            print(f"{slot.replacement.case_id}:{slot.replacement.page} {slot.replacement.kind}", file=stdout)


def _review(directory: Path, *, root: Path, set_root: Path | None, freeze: bool) -> Review:
    directory = drafts.check_directory(directory, root)
    origin = _origin(directory)
    sample_pin = _pin(directory / drafts.SAMPLE_PATH)
    draw = _read_sample(directory)
    selected_set = draw.set_root if set_root is None else set_root
    original = drafts.read(origin, root=root, set_root=selected_set)
    if draw not in history(origin, original.sample):
        raise _refusal("supplement has no slot in the original draft")
    _hold_marks(draw, selected_set)
    # Check admission against the marks prefix read at the draw, not against
    # newly appended documents that were not candidates for these slots.
    raw = drafts._read_bytes(discovery_marks.path_for(selected_set))
    prefix = b"\n".join(raw.split(b"\n")[:draw.marks_pin[0]]) + b"\n"
    pinned_marks = discovery_marks.parse_bytes(prefix)
    if not pinned_marks.ok:
        raise _refusal("checked marks prefix has findings")
    population = {(located.record.case_id, page.page): page.kinds
                  for located in pinned_marks.records for page in located.record.pages}
    for slot in draw.slots:
        if slot.vacated.ref not in population or slot.vacated.kind in discovery_marks.sample_kinds(population[slot.vacated.ref]):
            raise _refusal("vacated slot is not set aside by its marks prefix")
        if slot.replacement is not None:
            if slot.replacement.ref not in population:
                raise _refusal("replacement page has no checked marks")
            if slot.replacement.kind not in discovery_marks.sample_kinds(population[slot.replacement.ref]):
                raise _refusal("replacement page is not admitted by its marks prefix")
    pins = {
        "original_manifest": draw.original_pin, "marks": draw.marks_pin,
        drafts.SAMPLE_PATH.name: sample_pin,
        drafts.TRANSCRIPTIONS_DRAFT_PATH.name: _pin(directory / drafts.TRANSCRIPTIONS_DRAFT_PATH),
    }
    manifest_path = directory / drafts.MANIFEST_PATH
    frozen = manifest_path.exists()
    if frozen:
        manifest = _manifest(directory)
        if pins != manifest:
            problems = [f"{name} differs from supplement pin" for name in pins if pins[name] != manifest[name]]
            raise drafts.ManifestError(problems)
    elif not freeze:
        raise _refusal("supplement manifest is absent")
    texts = drafts._read_transcriptions(directory, drafts.Sample(draw.seed, (), draw.pages))
    _hold_marks(draw, selected_set)
    if (_pin(origin / drafts.MANIFEST_PATH) != draw.original_pin
            or any(_pin(directory / name) != pins[name] for name in (drafts.SAMPLE_PATH.name, drafts.TRANSCRIPTIONS_DRAFT_PATH.name))):
        raise _refusal("supplement inputs moved during read")
    if not frozen:
        value = {"format": drafts.MANIFEST_FORMAT, "pins": pins}
        try:
            kits.write_atomic(manifest_path, (json.dumps(value, indent=2) + "\n").encode("utf-8"))
        except OSError as error:
            raise _refusal("supplement manifest cannot be written") from error
    return Review(draw, original, texts)


def _book_shape() -> layer.Book:
    from tools.discovery import workbook

    guide = (
        "How to check a replacement page",
        "These sampled pages replace pages set aside during the document check. Their documents' marks have already been checked.",
        "On Cases, click the text tab and check the page named in the row. Set that page's Verdict to checked when done.",
        "You can return the workbook in parts. Leave the Verdict blank for pages still waiting for a check.",
        "",
        workbook._GUIDE_AUTHORITY,
        *workbook.TRANSCRIPTION_GUIDE,
    )
    return layer.Book("Start here", guide, layer.Index("Cases", (
        layer.Column("Case", width=18), layer.Column("Page", width=8), layer.Column("Kind", width=18),
        layer.Column("Source", width=14), layer.Column("Text tab", width=22),
        layer.Column("Verdict", "list", ("checked",), width=14, allow_blank=True),
    ), "Text tab", hyperlinks={"Source": "open PDF"}), guide_headings=("How to check a replacement page", workbook._GUIDE_AUTHORITY, "The transcriptions"))


def _book(review: Review) -> layer.Book:
    from tools.discovery import workbook

    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in review.transcriptions:
        grouped[record["case_id"]].append(record)
    rows: list[tuple[object, ...]] = []
    tabs = []
    for case in review.original.documents.cases:
        case_id = cast(str, case["id"])
        if case_id not in grouped:
            continue
        source = cast(Mapping[str, str], case["source"])["url"]
        records = sorted(grouped[case_id], key=lambda record: record["page"])
        tab = workbook._text_tab(case_id, source, records)
        if len(tab.title) > 31:
            raise Refusal("case id does not fit a workbook tab", "Use discovery case ids that fit the workbook's tab names.")
        tabs.append(tab)
        rows.extend((case_id, record["page"], record["kind"], source, tab.title, "") for record in records)
    shape = _book_shape()
    return replace(shape, index=replace(shape.index, rows=tuple(rows)), tabs=tuple(tabs))


def _answers(shape: layer.Book) -> layer.Book:
    from tools.discovery import workbook

    # Both links are navigation only and may be rewritten by a spreadsheet.
    index = workbook._answers(replace(shape.index, id_column="Case"), omitted=("Source", "Text tab"))
    return replace(shape, index=index)


def export(directory: Path, out: Path, *, root: Path, stdout: TextIO) -> None:
    """Freeze the supplement pins and export its page-by-page workbook."""

    directory = drafts.check_directory(directory, root)
    with _locked(_origin(directory)):
        review = _review(directory, root=root, set_root=None, freeze=True)
    shape = _book(review)
    count, rows = layer.export(shape, out, checkout=root)
    print(f"exported {count + 2} tabs, {rows} review rows, {len(shape.index.rows)} index rows", file=stdout)


def _checked_pages(imported: layer.Imported, findings: list[layer.Finding]) -> set[drafts.PageRef]:
    checked: set[drafts.PageRef] = set()
    seen: set[drafts.PageRef] = set()
    for row, values in imported.index_rows.items():
        if "Case" not in values or "Page" not in values:
            continue
        case_id, page = values["Case"], values["Page"]
        if not isinstance(case_id, str) or not evalset.DISCOVERY_ID_PATTERN.fullmatch(case_id):
            findings.append(layer.Finding("Cases", row, "Case", "case-id-invalid"))
            continue
        if type(page) is not int or page <= 0:
            findings.append(layer.Finding("Cases", row, "Page", "page-invalid"))
            continue
        ref = case_id, page
        if ref in seen:
            findings.append(layer.Finding("Cases", row, "Page", "page-repeated"))
        seen.add(ref)
        if values.get("Verdict") == "checked":
            checked.add(ref)
    return checked


def _assemble_review(review: Review, shape: layer.Book, imported: layer.Imported,
                     checked: set[drafts.PageRef], signed: Mapping[str, str], findings: list[layer.Finding]):
    from tools.discovery import workbook

    text_rows: dict[drafts.PageRef, int] = {}
    assembled = []
    tables = []
    by_page = {(record["case_id"], record["page"]): record for record in review.transcriptions}
    for tab in shape.tabs:
        case_id = tab.title.removesuffix("-text")
        pages = {page for owner, page in checked if owner == case_id}
        if not pages:
            continue
        ordinals = workbook._page_rows(tab, shape.header_row)
        selected = {row for page in pages for row in ordinals.get(page, ())}
        rows = imported.tab_rows.get(tab.title, {})
        last = shape.header_row + len(tab.rows)
        selected_values = {row: values for row, values in rows.items()
                           if row in selected or (row > last and (values.get("Page") in pages or values.get("Page") is None))}
        findings.extend(finding for finding in imported.findings if finding.tab == tab.title
                        and (finding.row <= shape.header_row or finding.row in selected or finding.row in selected_values))
        tables.append((tab, pages, ordinals, rows, selected, selected_values))
    workbook._fixed_rows(shape.index.title, shape.index.id_column, shape.index.columns, shape.index.rows,
                         imported.index_rows, 2, findings)
    for tab, _, _, _, selected, selected_values in tables:
        if tab.title in imported.tab_rows:
            workbook._fixed_rows(tab.title, tab.id_column, tab.columns, tab.rows, selected_values,
                                 shape.header_row + 1, findings, selected_rows=selected)
    for tab, pages, ordinals, rows, _, _ in tables:
        case_id = tab.title.removesuffix("-text")
        for page in sorted(pages.intersection(ordinals)):
            ref = case_id, page
            text_rows[ref] = ordinals[page][0]
            assembled.append(workbook._assemble_transcription(by_page[ref], rows, ordinals[page], signed))
    records = []
    for value, cells, complete in assembled:
        if workbook._validate_text(value, cells, findings) and complete:
            records.append(discovery_marks.transcription_record(value))
    return workbook.Checked((), tuple(records), (), text_rows)


def _manifest_findings(imported: layer.Imported, checked: set[drafts.PageRef], error: kits.DraftError,
                       findings: list[layer.Finding]) -> None:
    """Keep locatable checked-page findings even when the pinned sample cannot be read."""

    for finding in imported.findings:
        if finding.tab == "Cases":
            continue
        case_id = finding.tab.removesuffix("-text")
        row = imported.tab_rows.get(finding.tab, {}).get(finding.row, {})
        if finding.row <= layer.HEADER_ROW or (case_id, row.get("Page")) in checked:
            findings.append(finding)
    problems = error.problems if isinstance(error, drafts.ManifestError) else (error.problem,)
    findings.extend(layer.Finding("Cases", 0, "Case", f"{error.stage}: {problem}") for problem in problems)


def import_(path: Path, directory: Path, *, signer: str, on: str, dry_run: bool,
            root: Path, set_root: Path | None, stdout: TextIO) -> None:
    """Validate and take only replacement pages whose verdict is checked."""

    from tools.discovery import workbook

    try:
        data = path.read_bytes()
    except OSError as error:
        raise Refusal("workbook cannot be opened", "Restore a readable checked workbook, then retry.") from error
    shape = _answers(_book_shape())
    index = workbook._read_workbook(data, shape)
    findings = list(index.findings)
    checked = _checked_pages(index, findings)
    tabs = tuple(workbook._text_shape(case_id) for case_id in sorted({case_id for case_id, _ in checked}))
    imported = workbook._read_workbook(data, replace(shape, tabs=tabs)) if tabs else index
    directory = drafts.check_directory(directory, root)
    try:
        selected_set = _read_sample(directory).set_root if set_root is None else set_root
    except kits.DraftError as error:
        _manifest_findings(imported, checked, error, findings)
        workbook._refuse_findings(findings)
        raise
    previous = workbook._read_previous(selected_set)
    with tempfile.TemporaryDirectory() as dirname:
        target = Path(dirname) / selected_set.name
        workbook._copy_set(selected_set, target)
        for relative, raw in previous.items():
            if raw is not None:
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(raw)
        try:
            review = _review(directory, root=root, set_root=target, freeze=False)
        except kits.DraftError as error:
            _manifest_findings(imported, checked, error, findings)
            workbook._validate_set(target, previous, {}, workbook.Checked((), (), (), {}), findings)
            workbook._refuse_findings(findings)
            raise
        shape = _answers(_book(review))
        records = _assemble_review(review, shape, imported, checked, {"by": signer, "on": on}, findings)
        intake = workbook._intake(records, (), previous, findings)
        payloads = workbook._payloads(intake, previous)
        workbook._validate_set(target, previous, payloads, records, findings)
        workbook._refuse_findings(findings)
        if kits.pin_file(selected_set / drafts.CASE_PATH) != kits.pin_file(target / drafts.CASE_PATH):
            raise Refusal("case file moved during import", "Restore the pinned cases and retry the import.")
        workbook._write_batch(selected_set, previous, payloads, dry_run=dry_run)
    waiting = tuple(page.ref for page in review.supplement.pages if page.ref not in checked)
    taken = tuple((record.case_id, record.page) for record in intake.transcriptions)
    for name, refs in (("taken", taken), ("waiting", waiting), ("taken before", intake.transcriptions_taken_before)):
        print(f"pages {name}: {len(refs)}" + (" " + ", ".join(f"{case_id}:{page}" for case_id, page in refs) if refs else ""), file=stdout)
    workbook._text_summary(intake, stdout=stdout)
    workbook._write_summary(intake, dry_run=dry_run, stdout=stdout)
