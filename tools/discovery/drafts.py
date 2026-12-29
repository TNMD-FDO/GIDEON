"""Read discovery drafts and freeze their exact inputs for a person's check."""

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, cast

from gideon.evaluation import discovery_marks, evalset
from tools import kits

DEFAULT_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
CASE_PATH: Final[Path] = Path("build-gates/discovery-50.jsonl")
MARKS_DRAFT_PATH: Final[Path] = Path("marks.draft.jsonl")
SAMPLE_PATH: Final[Path] = Path("sample.json")
TRANSCRIPTIONS_DRAFT_PATH: Final[Path] = Path("transcriptions.draft.jsonl")
MANIFEST_PATH: Final[Path] = Path("manifest.json")
MANIFEST_FORMAT: Final[int] = 1
MANIFEST_KEYS: Final[tuple[str, ...]] = ("format", "pins")
SAMPLE_KEYS: Final[tuple[str, ...]] = ("seed", "passed", "pages")
PAGE_REF_KEYS: Final[tuple[str, ...]] = ("case_id", "page")
SAMPLE_PAGE_KEYS: Final[tuple[str, ...]] = (*PAGE_REF_KEYS, "kind")
PER_KIND: Final[int] = 8
_DRAFT_FIX: Final[str] = "Correct the draft files outside the checkout, then retry."
_MANIFEST_FIX: Final[str] = "Restore the exact pinned cases and draft files, then retry."

type PageRef = tuple[str, int]


class ManifestError(kits.DraftError):
    """Every failed pin in a manifest read."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("manifest", ", ".join(problems), _MANIFEST_FIX)
        self.problems = tuple(problems)


@dataclass(frozen=True, slots=True)
class SamplePage:
    """A page serving one sample kind."""

    case_id: str
    page: int
    kind: str

    @property
    def ref(self) -> PageRef:
        return self.case_id, self.page


@dataclass(frozen=True, slots=True)
class Sample:
    """The seed, the passed pages, and the ordered assignments."""

    seed: int
    passed: tuple[PageRef, ...]
    pages: tuple[SamplePage, ...]


@dataclass(frozen=True, slots=True)
class MarksDraft:
    """The active documents and their validated drafted mark objects."""

    cases: tuple[evalset.Case, ...] = field(repr=False)
    marks: tuple[dict[str, Any], ...] = field(repr=False)

    @property
    def page_kinds(self) -> dict[PageRef, tuple[str, ...]]:
        """The drawn population's page identities and drafted kinds."""

        return {
            (document["case_id"], page["page"]): tuple(page["kinds"])
            for document in self.marks for page in document["pages"]
        }


@dataclass(frozen=True, slots=True)
class Drafts:
    """The validated drafts used by the workbook."""

    documents: MarksDraft
    sample: Sample
    transcriptions: tuple[dict[str, Any], ...] = field(repr=False)


def check_directory(directory: Path, root: Path = DEFAULT_ROOT) -> Path:
    """Resolve a draft directory outside the checkout, including symlinks."""

    fix = "Name the draft directory outside the checkout, then retry."
    try:
        resolved = directory.resolve()
        checkout = root.resolve()
    except (OSError, RuntimeError) as error:
        raise kits.DraftError("draft", "draft directory cannot be resolved", fix) from error
    if resolved.is_relative_to(checkout):
        raise kits.DraftError("draft", "draft directory is inside the checkout", fix)
    if not resolved.is_dir():
        raise kits.DraftError("draft", "draft directory does not exist", fix)
    return resolved


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON key")
    return value


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except (OSError, ValueError) as error:
        raise kits.DraftError(path.name, "file cannot be read", _DRAFT_FIX) from error


def _jsonl(path: Path) -> tuple[dict[str, Any], ...]:
    data = _read_bytes(path)
    if data and not data.endswith(b"\n"):
        raise kits.DraftError(path.name, "file has no final newline", _DRAFT_FIX)
    rows = []
    for line, raw in enumerate(data.removesuffix(b"\n").split(b"\n") if data else (), 1):
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (ValueError, RecursionError) as error:
            raise kits.DraftError(path.name, f"line {line}: invalid UTF-8 or JSON object", _DRAFT_FIX) from error
        if not isinstance(value, dict):
            raise kits.DraftError(path.name, f"line {line}: line is not one JSON object", _DRAFT_FIX)
        rows.append(value)
    return tuple(rows)


def _active_cases(set_root: Path) -> tuple[evalset.Case, ...]:
    result = evalset.load_set(set_root)
    if not result.ok or result.loaded is None:
        raise kits.DraftError("cases", "eval set has findings", "Restore a valid eval set, then retry.")
    loaded = result.loaded
    active = set(loaded.active_ids)
    cases = tuple(case for case in loaded.cases_by_file.get(CASE_PATH.as_posix(), ()) if case["id"] in active)
    if not cases or any(case.get("category") != "discovery-50" for case in cases):
        raise kits.DraftError("cases", "case file lacks the active discovery cases", "Restore the discovery cases file, then retry.")
    return cases


def _read_marks(directory: Path, set_root: Path) -> MarksDraft:
    cases = _active_cases(set_root)
    records = _jsonl(directory / MARKS_DRAFT_PATH)
    if len(records) != len(cases):
        raise kits.DraftError(MARKS_DRAFT_PATH.name, "line count differs from active cases", _DRAFT_FIX)
    for line, (case, record) in enumerate(zip(cases, records, strict=True), 1):
        case_id = cast(str, case["id"])
        location = f"line {line} {case_id}"
        rules = []
        if tuple(record) != discovery_marks.MARKS_KEYS[:-1]:
            rules.append("keys or order")
        if record.get("case_id") != case_id:
            rules.append("case_id differs from active case order")
        case_file = cast(Mapping[str, object], case["file"])
        document = record.get("file")
        if (
            not isinstance(document, dict) or tuple(document) != discovery_marks.FILE_KEYS
            or type(document.get("pages")) is not int
            or document != {key: case_file[key] for key in discovery_marks.FILE_KEYS}
        ):
            rules.append("file differs from case")
        pages = record.get("pages")
        if not isinstance(pages, list) or len(pages) != case_file["pages"]:
            rules.append("pages count differs from case")
        if isinstance(pages, list):
            for index, page in enumerate(pages, 1):
                if isinstance(page, Mapping) and "drafted" in page:
                    rules.append(f"pages[{index}] drafted forbidden")
                rules.extend(finding.rule for finding in discovery_marks.validate_page(
                    page, MARKS_DRAFT_PATH.as_posix(), line, case_id, page_index=index,
                ))
        if rules:
            raise kits.DraftError(MARKS_DRAFT_PATH.name, f"{location}: {', '.join(rules)}", _DRAFT_FIX)
    return MarksDraft(cases, records)


def _page_ref(value: object, keys: tuple[str, ...], location: str) -> PageRef:
    if not isinstance(value, Mapping) or tuple(value) != keys:
        raise kits.DraftError(SAMPLE_PATH.name, f"{location}: keys or order", _DRAFT_FIX)
    case_id, page = value.get("case_id"), value.get("page")
    if not isinstance(case_id, str) or not evalset.DISCOVERY_ID_PATTERN.fullmatch(case_id) or type(page) is not int or page <= 0:
        raise kits.DraftError(SAMPLE_PATH.name, f"{location}: case_id or page", _DRAFT_FIX)
    return case_id, page


def _read_sample(directory: Path, page_kinds: Mapping[PageRef, tuple[str, ...]]) -> Sample:
    try:
        value = json.loads(_read_bytes(directory / SAMPLE_PATH).decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as error:
        raise kits.DraftError(SAMPLE_PATH.name, "invalid UTF-8 or JSON object", _DRAFT_FIX) from error
    if (
        not isinstance(value, dict) or tuple(value) != SAMPLE_KEYS or type(value["seed"]) is not int
        or not isinstance(value["passed"], list) or not isinstance(value["pages"], list)
    ):
        raise kits.DraftError(SAMPLE_PATH.name, "sample keys or fields", _DRAFT_FIX)
    passed: list[PageRef] = []
    pages: list[SamplePage] = []
    seen: set[PageRef] = set()
    for index, item in enumerate(value["passed"], 1):
        location = f"passed[{index}]"
        ref = _page_ref(item, PAGE_REF_KEYS, location)
        if ref not in page_kinds or ref in seen:
            raise kits.DraftError(SAMPLE_PATH.name, f"{location}: unknown or repeated page", _DRAFT_FIX)
        passed.append(ref)
        seen.add(ref)
    for index, item in enumerate(value["pages"], 1):
        location = f"pages[{index}]"
        ref = _page_ref(item, SAMPLE_PAGE_KEYS, location)
        if ref not in page_kinds or ref in seen:
            raise kits.DraftError(SAMPLE_PATH.name, f"{location}: unknown, passed or repeated page", _DRAFT_FIX)
        kind = item["kind"]
        if kind not in discovery_marks.sample_kinds(page_kinds[ref]):
            raise kits.DraftError(SAMPLE_PATH.name, f"{location}: page mark does not admit kind", _DRAFT_FIX)
        pages.append(SamplePage(*ref, kind))
        seen.add(ref)
    if any(count > PER_KIND for count in Counter(page.kind for page in pages).values()):
        raise kits.DraftError(SAMPLE_PATH.name, "sample kind exceeds its count", _DRAFT_FIX)
    return Sample(value["seed"], tuple(passed), tuple(pages))


def sample_bytes(sample: Sample) -> bytes:
    """Serialize the seed and ordered assignments in their draft file form."""

    value = {
        "seed": sample.seed,
        "passed": [{"case_id": case_id, "page": page} for case_id, page in sample.passed],
        "pages": [{"case_id": item.case_id, "page": item.page, "kind": item.kind} for item in sample.pages],
    }
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _read_transcriptions(directory: Path, sample: Sample) -> tuple[dict[str, Any], ...]:
    records = _jsonl(directory / TRANSCRIPTIONS_DRAFT_PATH)
    if len(records) != len(sample.pages):
        raise kits.DraftError(TRANSCRIPTIONS_DRAFT_PATH.name, "line count differs from sample pages", _DRAFT_FIX)
    for line, (record, page) in enumerate(zip(records, sample.pages, strict=True), 1):
        rules = []
        if tuple(record) != discovery_marks.TRANSCRIPTION_KEYS[:-1]:
            rules.append("keys or order")
        if (record.get("case_id"), record.get("page"), record.get("kind")) != (page.case_id, page.page, page.kind) or type(record.get("page")) is not int:
            rules.append("case_id, page or kind differs from sample order")
        rules.extend(f"text {rule}" for rule in discovery_marks.text_rules(record.get("text")))
        if rules:
            raise kits.DraftError(TRANSCRIPTIONS_DRAFT_PATH.name, f"line {line} {page.case_id} page {page.page}: {', '.join(rules)}", _DRAFT_FIX)
    return records


def _pin_paths(directory: Path, set_root: Path) -> dict[str, Path]:
    paths = {CASE_PATH.as_posix(): set_root / CASE_PATH}
    paths.update({path.as_posix(): directory / path for path in (MARKS_DRAFT_PATH, SAMPLE_PATH, TRANSCRIPTIONS_DRAFT_PATH)})
    return paths


def _pin_files(directory: Path, set_root: Path, problems: list[str]) -> dict[str, tuple[int, str]]:
    pins: dict[str, tuple[int, str]] = {}
    for name, path in _pin_paths(directory, set_root).items():
        try:
            pin = kits.pin_file(path)
        except OSError:
            problems.append(f"{name} cannot be pinned")
            continue
        if pin is None:
            problems.append(f"{name} is absent")
        else:
            pins[name] = pin
    return pins


def _manifest_pins(directory: Path, set_root: Path) -> dict[str, tuple[int, str]]:
    def refusal(problem: str) -> kits.DraftError:
        return kits.DraftError("manifest", problem, _MANIFEST_FIX)

    value = kits.read_manifest(
        directory / MANIFEST_PATH, keys=MANIFEST_KEYS, format_field="format", format_value=MANIFEST_FORMAT,
        unreadable=lambda: refusal("manifest cannot be read"), not_json=lambda: refusal("manifest is not JSON"),
        unsupported_format=lambda: refusal("manifest format"), invalid_shape=lambda: refusal("manifest keys or order"),
    )
    problems: list[str] = []
    actual = _pin_files(directory, set_root, problems)
    pins = value["pins"]
    paths = _pin_paths(directory, set_root)
    if not isinstance(pins, dict):
        raise refusal("manifest pin keys or order")
    if tuple(pins) != tuple(paths):
        problems.append("manifest pin keys or order")
    for name in paths:
        pin = pins.get(name)
        if not isinstance(pin, list) or len(pin) != 2 or type(pin[0]) is not int or pin[0] < 0 or not kits.is_hex(pin[1]):
            problems.append(f"{name} pin shape")
        elif name in actual and tuple(pin) != actual[name]:
            problems.append(f"{name} differs from pin")
    if problems:
        raise ManifestError(problems)
    return actual


def _hold_pins(directory: Path, set_root: Path, pins: Mapping[str, tuple[int, str]]) -> None:
    problems: list[str] = []
    for name, pin in _pin_files(directory, set_root, problems).items():
        if pin != pins[name]:
            problems.append(f"{name} differs from pin")
    if problems:
        raise ManifestError(problems)


def read_marks(directory: Path, *, root: Path = DEFAULT_ROOT, set_root: Path | None = None) -> MarksDraft:
    """Read the population before drawing, holding any existing manifest."""

    directory = check_directory(directory, root)
    selected_set = root / evalset.SET_ROOT if set_root is None else set_root
    pins = _manifest_pins(directory, selected_set) if (directory / MANIFEST_PATH).exists() else None
    documents = _read_marks(directory, selected_set)
    if pins is not None:
        _hold_pins(directory, selected_set, pins)
    return documents


def read_sample(directory: Path, documents: MarksDraft, *, root: Path = DEFAULT_ROOT) -> Sample:
    """Read existing assignments against their drafted population."""

    directory = check_directory(directory, root)
    set_root = root / evalset.SET_ROOT
    pins = _manifest_pins(directory, set_root) if (directory / MANIFEST_PATH).exists() else None
    sample = _read_sample(directory, documents.page_kinds)
    if pins is not None:
        _hold_pins(directory, set_root, pins)
    return sample


def _read(directory: Path, set_root: Path) -> Drafts:
    documents = _read_marks(directory, set_root)
    sample = _read_sample(directory, documents.page_kinds)
    return Drafts(documents, sample, _read_transcriptions(directory, sample))


def read(directory: Path, *, root: Path = DEFAULT_ROOT, set_root: Path | None = None) -> Drafts:
    """Read the complete frozen draft, requiring all four exact pins."""

    directory = check_directory(directory, root)
    selected_set = root / evalset.SET_ROOT if set_root is None else set_root
    pins = _manifest_pins(directory, selected_set)
    result = _read(directory, selected_set)
    _hold_pins(directory, selected_set, pins)
    return result


def freeze(directory: Path, *, root: Path = DEFAULT_ROOT, set_root: Path | None = None) -> Drafts:
    """Validate and pin a complete draft once, before exporting its workbook."""

    directory = check_directory(directory, root)
    selected_set = root / evalset.SET_ROOT if set_root is None else set_root
    path = directory / MANIFEST_PATH
    if path.exists():
        return read(directory, root=root, set_root=selected_set)
    problems: list[str] = []
    pins = _pin_files(directory, selected_set, problems)
    if problems:
        raise ManifestError(problems)
    result = _read(directory, selected_set)
    _hold_pins(directory, selected_set, pins)
    value = {"format": MANIFEST_FORMAT, "pins": pins}
    try:
        kits.write_atomic(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError as error:
        raise kits.DraftError("manifest", "manifest cannot be written", "Make the draft directory writable, then retry.") from error
    return result
