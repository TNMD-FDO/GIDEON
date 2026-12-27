"""Read, summarize and serialize the content-free JSON Lines record of blind sittings."""

import json
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Final
from uuid import UUID

from gideon.evaluation import kept_answers
from gideon.evaluation.evalset import RESEARCH_QA_ID_PATTERN, valid_iso_date
from tools import kits
from tools.pairs import (
    ARMS,
    KINDS,
    POINT_MARKS,
    READER_PATTERN,
    REASON_CODES,
    RECORD_FORMAT,
    SITTING,
    SORTS,
    digest_prefix,
)


@dataclass(frozen=True, slots=True)
class Mark:
    """Fields shared by a pair's preference and its individual points."""

    kind: str
    packet_digest: str
    reader: str
    sat_on: str
    incumbent_run_id: str
    candidate_run_id: str
    ordinal: int
    case_id: str


@dataclass(frozen=True, slots=True)
class Preference(Mark):
    pairs: int
    incumbent_points: int
    candidate_points: int
    preferred: str
    reason: str | None
    arm_a: str


@dataclass(frozen=True, slots=True)
class Point(Mark):
    arm: str
    claim_ordinal: int
    mark: str


@dataclass(frozen=True, slots=True)
class Record:
    preferences: tuple[Preference, ...]
    points: tuple[Point, ...]
    findings: tuple[str, ...]


@dataclass(slots=True)
class Counts:
    """One reader's preferences and point marks, or the same counts pooled."""

    preferences: Counter[str] = field(default_factory=Counter)
    reasons: Counter[tuple[str, str]] = field(default_factory=Counter)
    side_a: int = 0
    points: dict[str, Counter[str]] = field(default_factory=lambda: {arm: Counter() for arm in ARMS})


@dataclass(frozen=True, slots=True)
class Reading:
    readers: dict[str, Counts]
    pooled: Counts
    shared: int
    unanimous: int
    no_incumbent: int


def reading(data: Record, incumbent_run_id: str, candidate_run_id: str) -> Reading:
    """Count sittings for one ordered run pair. Agreement uses case ids, never display positions."""

    def counted(mark: Mark) -> bool:
        return (
            mark.kind == SITTING
            and mark.incumbent_run_id == incumbent_run_id
            and mark.candidate_run_id == candidate_run_id
        )

    readers: dict[str, Counts] = defaultdict(Counts)
    pooled = Counts()
    cases: dict[str, list[Preference]] = defaultdict(list)
    for preference in data.preferences:
        if not counted(preference):
            continue
        cases[preference.case_id].append(preference)
        for counts in (readers[preference.reader], pooled):
            counts.preferences[preference.preferred] += 1
            if preference.reason is not None:
                counts.reasons[preference.preferred, preference.reason] += 1
            if preference.preferred == preference.arm_a:
                counts.side_a += 1
    for point in data.points:
        if not counted(point):
            continue
        for counts in (readers[point.reader], pooled):
            counts.points[point.arm][point.mark] += 1

    shared = unanimous = no_incumbent = 0
    for marks in cases.values():
        if len({mark.reader for mark in marks}) < 2:
            continue
        shared += 1
        choices = {mark.preferred for mark in marks}
        if len(choices) == 1:
            unanimous += 1
        if "incumbent" not in choices:
            no_incumbent += 1
    return Reading(dict(readers), pooled, shared, unanimous, no_incumbent)


_HEADER: Final = ("kind", "packet_digest", "reader", "sat_on", "incumbent_run_id", "candidate_run_id")
PREFERENCE_KEYS: Final = ("record_format", "sort", *(field.name for field in fields(Preference)))
POINT_KEYS: Final = ("record_format", "sort", *(field.name for field in fields(Point)))


def serialize(mark: Preference | Point) -> bytes:
    """Encode one ordered mark line, including its terminating newline."""

    sort = SORTS[0] if isinstance(mark, Preference) else SORTS[1]
    row = {"record_format": RECORD_FORMAT, "sort": sort, **asdict(mark)}
    return (json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate key")
    return row


def _run_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _mark(row: dict[str, Any], line: int, findings: list[str]) -> Preference | Point | None:
    before = len(findings)
    point = row.get("sort") == SORTS[1]
    keys = POINT_KEYS if point else PREFERENCE_KEYS
    if tuple(row) != keys:
        findings.append(f"line {line}: unexpected keys or key order")
    reader, case_id = row.get("reader"), row.get("case_id")
    checks = {
        "record_format": type(row.get("record_format")) is int and row.get("record_format") == RECORD_FORMAT,
        "sort": row.get("sort") in SORTS,
        "kind": row.get("kind") in KINDS,
        "packet_digest": kits.is_hex(row.get("packet_digest")),
        "reader": isinstance(reader, str) and READER_PATTERN.fullmatch(reader) is not None,
        "sat_on": valid_iso_date(row.get("sat_on")),
        "incumbent_run_id": _run_id(row.get("incumbent_run_id")),
        "candidate_run_id": _run_id(row.get("candidate_run_id")),
        "case_id": isinstance(case_id, str) and (
            RESEARCH_QA_ID_PATTERN.fullmatch(case_id) is not None
            or kept_answers.SYNTHETIC_SYNTHESIS_ID_PATTERN.fullmatch(case_id) is not None
        ),
    }
    if point:
        checks["arm"] = row.get("arm") in ARMS
        checks["mark"] = row.get("mark") in POINT_MARKS
    else:
        checks["preferred"] = row.get("preferred") in (*ARMS, "same")
        checks["arm_a"] = row.get("arm_a") in ARMS
    for key, valid in checks.items():
        if not valid:
            findings.append(f"line {line}: invalid {key}")
    if checks["incumbent_run_id"] and row["incumbent_run_id"] == row.get("candidate_run_id"):
        findings.append(f"line {line}: run ids must differ")
    for key in ("ordinal", "claim_ordinal" if point else "pairs"):
        value = row.get(key)
        if type(value) is not int or value < 1:
            findings.append(f"line {line}: invalid {key}")
    if point:
        if len(findings) != before:
            return None
        return Point(**{name: row[name] for name in POINT_KEYS[2:]})
    for key in ("incumbent_points", "candidate_points"):
        value = row.get(key)
        if type(value) is not int or value < 0:
            findings.append(f"line {line}: invalid {key}")
    reason = row.get("reason")
    valid_reason = reason is None if row.get("preferred") == "same" else reason in REASON_CODES
    if "reason" not in row or not valid_reason:
        findings.append(f"line {line}: invalid reason for preference")
    if len(findings) != before:
        return None
    return Preference(**{name: row[name] for name in PREFERENCE_KEYS[2:]})


def _check_packet(lines: list[tuple[int, Preference | Point]], findings: list[str]) -> None:
    first_line, first = lines[0]
    pairs: int | None = None
    packet = digest_prefix(first.packet_digest)
    seen: set[int] = set()
    cases: set[str] = set()
    claims: dict[tuple[int, str], set[int]] = {}
    current: Preference | None = None
    for number, mark in lines:
        for key in _HEADER:
            if getattr(mark, key) != getattr(first, key):
                findings.append(f"line {number}: {key} differs from the packet header")
        if isinstance(mark, Point):
            if current is None or mark.ordinal != current.ordinal:
                findings.append(f"line {number}: packet {packet} ordinal {mark.ordinal} has a point outside its preference")
            elif mark.case_id != current.case_id:
                findings.append(f"line {number}: case_id differs from the preference")
            group = claims.setdefault((mark.ordinal, mark.arm), set())
            if mark.claim_ordinal in group:
                findings.append(f"line {number}: repeated claim_ordinal")
            group.add(mark.claim_ordinal)
            continue
        current = mark
        if pairs is None:
            first_line, pairs = number, mark.pairs
        if mark.pairs != pairs:
            findings.append(f"line {number}: inconsistent pairs count")
        if mark.ordinal > pairs:
            findings.append(f"line {number}: ordinal outside the packet")
        if mark.ordinal in seen:
            findings.append(f"line {number}: repeated ordinal")
        if mark.case_id in cases:
            findings.append(f"line {number}: repeated case_id")
        seen.add(mark.ordinal)
        cases.add(mark.case_id)

    for number, preference in lines:
        if isinstance(preference, Point):
            continue
        for arm, count in zip(ARMS, (preference.incumbent_points, preference.candidate_points), strict=True):
            actual = len(claims.get((preference.ordinal, arm), ()))
            if actual != count:
                problem = "missing point" if actual < count else "extra point"
                findings.append(f"line {number}: packet {packet} ordinal {preference.ordinal}: {problem} lines for {arm}")
    if pairs is None:
        return

    # Report gaps without allocating a range the size of an untrusted count.
    start = 1
    for ordinal in sorted(seen) + [pairs + 1]:
        if ordinal > start:
            end = min(ordinal - 1, pairs)
            gap = str(start) if start == end else f"{start} through {end}"
            findings.append(f"line {first_line}: packet {digest_prefix(first.packet_digest)} missing preference ordinal {gap}")
        if ordinal > pairs:
            break
        start = ordinal + 1


def parse_bytes(data: bytes) -> Record:
    """Read all packets and collect content-free findings before returning any marks."""

    findings: list[str] = []
    packets: dict[str, list[tuple[int, Preference | Point]]] = {}
    previous = None
    lines = data.removesuffix(b"\n").split(b"\n") if data else []
    if data and not data.endswith(b"\n"):
        findings.append(f"line {len(lines)}: missing final newline")
    for number, raw in enumerate(lines, 1):
        try:
            row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        except UnicodeDecodeError:
            findings.append(f"line {number}: invalid UTF-8")
            continue
        except (ValueError, RecursionError):
            findings.append(f"line {number}: invalid JSON or duplicate key")
            continue
        if not isinstance(row, dict):
            findings.append(f"line {number}: expected one JSON object")
            continue
        mark = _mark(row, number, findings)
        if mark is None:
            continue
        if mark.packet_digest != previous and mark.packet_digest in packets:
            findings.append(f"line {number}: packet_digest is not contiguous")
        previous = mark.packet_digest
        packets.setdefault(mark.packet_digest, []).append((number, mark))
    for packet in packets.values():
        _check_packet(packet, findings)
    if findings:
        return Record((), (), tuple(findings))
    marks = [mark for packet in packets.values() for _, mark in packet]
    return Record(
        tuple(mark for mark in marks if isinstance(mark, Preference)),
        tuple(mark for mark in marks if isinstance(mark, Point)),
        (),
    )
