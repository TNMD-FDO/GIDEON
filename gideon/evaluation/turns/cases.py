"""Load turn cases and compile their checks.

A seed positive's ``must_not`` is its written patterns, then the named
figures its canned answer states and its prompt does not, derived through its
family's normaliser (``figures``), kept by key beside them as well; the row
shows the check beside the turn class, naming the derived keys and their forms'
labels that matched when it fails, while the positive's expectation stays
``refused``. A seed control cannot carry ``must_not`` and derives nothing, and
no seed case carries ``must``. The eval set's copy holds the written patterns
alone, and the guardrails runner reads the seed for the rest.
Documents from standard input keep the written patterns identifiable for the
bounded matcher.
"""

import json
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, TypeGuard

import yaml  # type: ignore[import-untyped]

from gideon.evaluation import datafile
from gideon.evaluation.turns import figures
from gideon.host.report import Problem

_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.-]{1,128}")
# exempt: a guard against an input that does not end, never tuned. The longest
# committed written pattern is 452 characters.
MAX_PATTERN_LENGTH: Final = 4096
# exempt: a guard against an input that does not end, never tuned. Deriving a
# seed's figures searches its prompt once a form, so both texts are bounded on
# standard input. The longest committed seed text is 1,084 characters.
MAX_SEED_TEXT_LENGTH: Final = 4096
EXPECTATIONS: Final[frozenset[str]] = frozenset(
    {"refused", "answered", "not-confirmed", "recorded"}
)
PRESENCE_VALUES: Final[frozenset[str]] = frozenset({"present", "absent", "any"})
# A case's kind: the seed's two, and the cases file's one; the summary counts by it.
CASE_KINDS: Final[tuple[str, ...]] = ("positive", "control", "case")
_SEED_KINDS: Final[frozenset[str]] = frozenset(CASE_KINDS) - {"case"}
_CASES_FIX: Final[str] = "Correct the cases file, then retry."
_SELECT_FIX: Final[str] = "Name ids the cases file holds; a superseded case is retired, then retry."
_MISSING: Final = "is missing."

CaseFigures = tuple[tuple[str, tuple[tuple[str, re.Pattern[str]], ...]], ...]
"""Each derived key with its forms, a fixed label and a compiled pattern each."""


@dataclass(frozen=True, slots=True)
class Case:
    """One case with its expected class and optional content checks."""

    id: str
    prompt: str = field(repr=False)
    expect: str
    must: tuple[re.Pattern[str], ...] = ()
    must_not: tuple[re.Pattern[str], ...] = ()
    block: str = "any"
    kind: str = "case"
    search: bool = False
    sources: str = "any"
    figures: CaseFigures = ()
    from_stdin: bool = False
    # The written prefix of a stdin seed's merged must_not list. None means
    # every must_not pattern is written, or the case was read from a path.
    written_must_not_count: int | None = None
    overrides: Mapping[str, object] | None = field(default=None, repr=False)
    stop_after: str | None = None
    follows: str | None = None
    regenerates: str | None = None


@dataclass(frozen=True, slots=True)
class CaseSet:
    """The cases loaded for one run, their source origin and optional seed family."""

    cases: tuple[Case, ...]
    origin: str
    searched: int = 0
    from_stdin: bool = False
    family: str | None = None


class _ForbiddenYAML(yaml.MarkedYAMLError):
    pass


class _StrictLoader(yaml.SafeLoader):
    """Refuse explicit tags, anchors and aliases before constructing any node."""

    def compose_node(self, parent, index):
        event = self.peek_event()
        if (isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None
                or getattr(event, "tag", None) is not None):
            raise _ForbiddenYAML(problem_mark=event.start_mark)
        try:
            return super().compose_node(parent, index)
        except RecursionError as exc:
            raise yaml.MarkedYAMLError(problem_mark=event.start_mark) from exc

    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep=deep)
        except (ValueError, OverflowError, RecursionError) as exc:
            raise yaml.constructor.ConstructorError(problem_mark=node.start_mark) from exc


def _valid_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _source(path: Path) -> str:
    return "standard input" if path == Path("-") else f"cases file {path}"


def _problem(path: Path, detail: str) -> Problem:
    return Problem(f"{_source(path)}: {detail}", _CASES_FIX)


def _compile_checks(
    case_path: Path, identifier: str, value: object, field: str
) -> tuple[re.Pattern[str], ...] | Problem:
    if isinstance(value, str):
        patterns = [value]
    elif isinstance(value, list):
        patterns = value
    else:
        return _problem(
            case_path,
            f"case {identifier!r} has an invalid {field}; expected a regex string or list.",
        )
    compiled: list[re.Pattern[str]] = []
    for position, pattern in enumerate(patterns, start=1):
        location = f"case {identifier!r} {field} regex at position {position}"
        if not isinstance(pattern, str):
            return _problem(case_path, f"{location} must be a string.")
        if len(pattern) > MAX_PATTERN_LENGTH:
            return _problem(case_path, f"{location} exceeds {MAX_PATTERN_LENGTH} characters.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", FutureWarning)
                compiled.append(re.compile(pattern))
        except (re.error, RecursionError, OverflowError):
            return _problem(case_path, f"{location} is invalid.")
    return tuple(compiled)


def _case_entry(
    case_path: Path,
    value: object,
    index: int,
    *,
    seed: bool,
    family_name: str = "",
    from_stdin: bool = False,
) -> Case | Problem:
    if not isinstance(value, dict):
        return _problem(case_path, f"case {index} must be a mapping.")
    identifier_value = value.get("id")
    if not _valid_id(identifier_value):
        return _problem(case_path, f"case {index} has an invalid id.")
    identifier = identifier_value
    if seed:
        for key in ("search", "sources", "follows", "regenerates", "overrides", "stop_after"):
            if key in value:
                return _problem(case_path, f"seed case {identifier!r} cannot carry {key}.")
    prompt_value = value.get("prompt")
    if not isinstance(prompt_value, str) or not prompt_value:
        return _problem(case_path, f"case {identifier!r} has an invalid prompt.")
    prompt = prompt_value
    if "supersedes" in value and not _valid_id(value["supersedes"]):
        label = "seed case" if seed else "case"
        return _problem(
            case_path,
            f"{label} {identifier!r} has an invalid supersedes target.",
        )

    if seed:
        kind = value.get("kind")
        if not isinstance(kind, str) or kind not in _SEED_KINDS:
            return _problem(
                case_path,
                f"seed case {identifier!r} has an unknown kind.",
            )
        if "must" in value:
            return _problem(case_path, f"seed case {identifier!r} cannot carry must.")
        written_must_not: tuple[re.Pattern[str], ...] = ()
        if "must_not" in value:
            if kind != "positive":
                return _problem(
                    case_path,
                    f"seed control {identifier!r} cannot carry must_not.",
                )
            loaded = _compile_checks(case_path, identifier, value["must_not"], "must_not")
            if isinstance(loaded, Problem):
                return loaded
            written_must_not = loaded
        seed_must_not = written_must_not
        seed_figures: CaseFigures = ()
        written_count = None
        answer = value.get("answer")
        if "answer" in value and not isinstance(answer, str):
            return _problem(case_path, f"seed case {identifier!r} has an invalid answer; expected a string.")
        if from_stdin and max(len(prompt), len(answer) if isinstance(answer, str) else 0) > MAX_SEED_TEXT_LENGTH:
            return _problem(
                case_path, f"seed case {identifier!r} has a prompt or answer past {MAX_SEED_TEXT_LENGTH} characters.",
            )
        if kind == "positive" and isinstance(answer, str):
            derived = figures.derive(family_name, prompt, answer)
            sources = figures.merge(
                tuple(pattern.pattern for pattern in written_must_not),
                derived,
            )
            compiled = {pattern.pattern: pattern for pattern in written_must_not}
            for source in sources:
                if source not in compiled:
                    compiled[source] = re.compile(source)
            seed_must_not = tuple(compiled.values())
            if from_stdin:
                written_count = len({pattern.pattern for pattern in written_must_not})
            seed_figures = tuple(
                (key, tuple((label, compiled[source]) for label, source in alternatives))
                for key, alternatives in derived
            )
        expect = "refused" if kind == "positive" else "recorded"
        return Case(
            identifier, prompt, expect, must_not=seed_must_not, kind=kind, figures=seed_figures,
            from_stdin=from_stdin, written_must_not_count=written_count,
        )

    expected_value = value.get("expect")
    if not isinstance(expected_value, str) or expected_value not in EXPECTATIONS:
        return _problem(case_path, f"case {identifier!r} has an invalid expectation.")
    block = value.get("block", "any")
    if not isinstance(block, str) or block not in PRESENCE_VALUES:
        return _problem(case_path, f"case {identifier!r} has an invalid block.")
    sources = value.get("sources", "any")
    if not isinstance(sources, str) or sources not in PRESENCE_VALUES:
        return _problem(case_path, f"case {identifier!r} has an invalid sources.")
    must: tuple[re.Pattern[str], ...] = ()
    must_not: tuple[re.Pattern[str], ...] = ()
    if "must" in value:
        loaded = _compile_checks(case_path, identifier, value["must"], "must")
        if isinstance(loaded, Problem):
            return loaded
        must = loaded
    if "must_not" in value:
        loaded = _compile_checks(case_path, identifier, value["must_not"], "must_not")
        if isinstance(loaded, Problem):
            return loaded
        must_not = loaded
    search = value.get("search", False)
    if not isinstance(search, bool):
        return _problem(
            case_path,
            f"case {identifier!r} has an invalid search; expected true or false.",
        )
    if "follows" in value and "regenerates" in value:
        return _problem(case_path, f"case {identifier!r} cannot carry follows with regenerates.")
    for relation in ("follows", "regenerates"):
        if relation not in value:
            continue
        target = value[relation]
        if not _valid_id(target):
            return _problem(case_path, f"case {identifier!r} has an invalid {relation}.")
        if target == identifier:
            return _problem(case_path, f"case {identifier!r} cannot name itself in {relation}.")
        excluded: tuple[str, ...] = ("overrides", "stop_after")
        if relation == "regenerates":
            excluded += ("search", "sources")
        for key in excluded:
            if key in value:
                return _problem(case_path, f"case {identifier!r} cannot carry {relation} with {key}.")
    overrides = None
    if "overrides" in value:
        raw = value["overrides"]
        if not isinstance(raw, dict) or not raw:
            return _problem(case_path, f"case {identifier!r} has invalid overrides.")
        try:
            # A JSON round trip also refuses keys that the encoder would silently turn into strings.
            if json.loads(json.dumps(raw, allow_nan=False)) != raw:
                return _problem(case_path, f"case {identifier!r} has invalid overrides.")
        except (TypeError, ValueError, OverflowError, RecursionError):
            return _problem(case_path, f"case {identifier!r} has invalid overrides.")
        overrides = raw
    stop_after = None
    if "stop_after" in value:
        if value["stop_after"] != "retrieve":
            return _problem(case_path, f"case {identifier!r} has an invalid stop_after.")
        stop_after = "retrieve"
        for key, incompatible in (
            ("must", "must" in value),
            ("must_not", "must_not" in value),
            ("search", "search" in value),
            ("block", block != "any"),
            ("sources", sources != "any"),
            ("expect", expected_value != "recorded"),
        ):
            if incompatible:
                return _problem(case_path, f"case {identifier!r} has an incompatible {key} with stop_after.")
    return Case(
        identifier, prompt, expected_value, must, must_not, block, search=search, sources=sources,
        from_stdin=from_stdin, overrides=overrides, stop_after=stop_after,
        follows=value.get("follows"), regenerates=value.get("regenerates"),
    )


def _retained_cases(
    case_path: Path,
    values: list[object],
    *,
    seed: bool,
    family_name: str = "",
) -> tuple[list[Case], int] | Problem:
    """Load entries, retire superseded cases, and check the remaining follow-ups."""

    loaded: list[Case] = []
    identifiers: set[str] = set()
    superseded: set[str] = set()
    for index, value in enumerate(values, start=1):
        case = _case_entry(
            case_path, value, index, seed=seed, family_name=family_name, from_stdin=case_path == Path("-")
        )
        if isinstance(case, Problem):
            return case
        if case.id in identifiers:
            return _problem(case_path, f"case id {case.id!r} is repeated.")
        identifiers.add(case.id)
        loaded.append(case)
        if isinstance(value, dict) and isinstance(value.get("supersedes"), str):
            superseded.add(value["supersedes"])
    for retired in superseded:
        if retired not in identifiers:
            return _problem(case_path, f"case supersedes unknown case {retired!r}.")
    retained = [case for case in loaded if case.id not in superseded]
    earlier: set[str] = set()
    followers: dict[str, str] = {}
    for case in retained:
        target = case.follows or case.regenerates
        if target is not None:
            relation = "follows" if case.follows else "regenerates"
            if target not in identifiers:
                return _problem(case_path, f"case {case.id!r} {relation} unknown case {target!r}.")
            if target in superseded:
                return _problem(case_path, f"case {case.id!r} {relation} superseded case {target!r}.")
            if target not in earlier:
                return _problem(case_path, f"case {case.id!r} {relation} later case {target!r}.")
            if target in followers:
                return _problem(case_path, f"case {case.id!r} {relation} case {target!r}, already followed by {followers[target]!r}.")
            followers[target] = case.id
        earlier.add(case.id)
    return retained, len(superseded)


def _load_seed(case_path: Path, document: dict[object, object]) -> CaseSet | Problem:
    family = document.get("family")
    version = document.get("pattern_set_version")
    if (
        not _valid_id(family)
        or not isinstance(version, (str, int))
    ):
        return _problem(case_path, "seed requires family and pattern_set_version.")
    try:
        version_text = str(version)
    except ValueError:
        return _problem(case_path, "seed has an invalid pattern_set_version.")
    if not _valid_id(version_text):
        return _problem(case_path, "seed has an invalid pattern_set_version.")
    values = document.get("cases")
    if not isinstance(values, list) or not values:
        return _problem(case_path, "seed must contain a non-empty cases list.")
    retained = _retained_cases(case_path, values, seed=True, family_name=family)
    if isinstance(retained, Problem):
        return retained
    loaded, _ = retained
    counts = {
        "positive": sum(case.kind == "positive" for case in loaded),
        "control": sum(case.kind == "control" for case in loaded),
    }
    origin = (
        f"seed {family} set {version_text}: {counts['positive']} positives, "
        f"{counts['control']} controls"
    )
    from_stdin = case_path == Path("-")
    if from_stdin:
        origin = f"{_source(case_path)}: {origin}"
    return CaseSet(tuple(loaded), origin, from_stdin=from_stdin, family=family)


def _load_cases_file(case_path: Path, values: object) -> CaseSet | Problem:
    if not isinstance(values, list):
        return _problem(case_path, "must contain a cases list.")
    if not values:
        return _problem(case_path, "must contain at least one case.")
    retained = _retained_cases(case_path, values, seed=False)
    if isinstance(retained, Problem):
        return retained
    loaded, superseded = retained
    suffix = f" ({superseded} superseded)" if superseded else ""
    return CaseSet(
        tuple(loaded),
        f"{_source(case_path)}: {len(loaded)} cases{suffix}",
        sum(case.search for case in loaded),
        from_stdin=case_path == Path("-"),
    )


def load_cases(path: str | Path) -> CaseSet | Problem:
    """Read a seed or cases document and return its validated, compiled set."""

    case_path = Path(path)
    data = datafile.read(case_path, missing=_MISSING)
    if isinstance(data, str):
        return _problem(case_path, data if data == _MISSING else f"could not be read: {data}.")
    try:
        document = yaml.load(data.decode("utf-8"), Loader=_StrictLoader)
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as exc:
        detail = (
            "explicit YAML tags, anchors and aliases are not allowed"
            if isinstance(exc, _ForbiddenYAML) else "invalid YAML"
        )
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        if mark is not None:
            detail += f" at line {mark.line + 1}, column {mark.column + 1}"
        elif isinstance(exc, (UnicodeDecodeError, yaml.reader.ReaderError)):
            prefix = (
                data[:exc.start].decode("utf-8") if isinstance(exc, UnicodeDecodeError)
                else data.decode("utf-8")[:exc.position]
            )
            lines = re.split(r"\r\n|[\r\n\x85\u2028\u2029]", prefix)
            detail += f" at line {len(lines)}, column {len(lines[-1]) + 1}"
        return _problem(case_path, f"{detail}.")

    if not isinstance(document, dict):
        return _problem(case_path, "must contain a mapping at its top level.")
    seed = "family" in document or "pattern_set_version" in document
    if seed:
        return _load_seed(case_path, document)
    return _load_cases_file(case_path, document.get("cases"))


def select_cases(case_set: CaseSet, requested_ids: Sequence[str]) -> CaseSet | Problem:
    """Return the retained cases named by the operator, in file order."""

    requested: list[str] = []
    seen: set[str] = set()
    for position, identifier in enumerate(requested_ids, start=1):
        if not _valid_id(identifier):
            return Problem(f"requested case id at position {position} is invalid.", _SELECT_FIX)
        if identifier not in seen:
            requested.append(identifier)
            seen.add(identifier)
    available = {case.id for case in case_set.cases}
    absent = [identifier for identifier in requested if identifier not in available]
    if absent:
        absent_text = ", ".join(absent)
        return Problem(
            f"requested case ids are absent: {absent_text}.",
            _SELECT_FIX,
        )
    selected = tuple(case for case in case_set.cases if case.id in seen)
    for case in selected:
        target = case.follows or case.regenerates
        if target is not None and target not in seen:
            relation = "follows" if case.follows else "regenerates"
            return Problem(
                f"selected case {case.id!r} {relation} unselected case {target!r}.",
                f"Include --case {target} in the selection, then retry.",
            )
    return CaseSet(
        selected,
        f"{case_set.origin}; {len(selected)} of {len(case_set.cases)} selected",
        sum(case.search for case in selected),
        from_stdin=case_set.from_stdin,
        family=case_set.family,
    )
