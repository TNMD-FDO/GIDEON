"""Validate one reader's blind marks and append the unblinded sitting atomically."""

import argparse
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Final, TextIO

from gideon.evaluation.evalset import valid_iso_date
from gideon.host.sysio import Host, PathLike, RealHost
from tools import kits, ownership
from tools.pairs import (
    ARMS,
    POINT_MARKS,
    PREFERENCES,
    REASON_CODES,
    REHEARSAL,
    SIDES,
    SITTING,
    digest_prefix,
    record,
)
from tools.pairs.key import Item, Key, OrderKeyError, load_key
from tools.panel import _intake

_COMMAND: Final = "sudo python3 -B -m tools.pairs.intake"
_MARKS_FIX: Final = "Use this packet's completed marks file with a valid date and one mark per point and preference per pair, then retry."
_RECORD_FIX: Final = "Restore the complete marks record from its original sittings, then retry."
_WRITE_FIX: Final = "Check the record directory's ownership, write permissions and free space, then retry."


def _key(path: Path, rehearsal: bool) -> Key:
    try:
        key = load_key(path)
    except OrderKeyError as error:
        raise kits.IntakeError("key", error.problem, error.fix) from error
    if (key.kind == REHEARSAL) != rehearsal:
        action = "Pass" if key.kind == REHEARSAL else "Remove"
        raise kits.IntakeError("key", "--rehearsal does not match the packet kind", f"{action} --rehearsal for this packet.")
    return key


def _header(number: int, fields: list[str], key: Key, findings: list[str]) -> str:
    if len(fields) != 4 or fields[0] != "pairs:":
        findings.append(f"line {number}: invalid marks header")
    if len(fields) < 2 or fields[1] != key.reader:
        findings.append(f"line {number}: header reader differs from the key")
    if len(fields) < 3 or fields[2] != digest_prefix(key.digest):
        findings.append(f"line {number}: header digest prefix differs from the key")
    if len(fields) < 4 or not valid_iso_date(fields[3]):
        findings.append(f"line {number}: invalid header date, expected YYYY-MM-DD")
        return ""
    return fields[3]


def _arms(item: Item) -> dict[str, str]:
    arm_b = next(arm for arm in ARMS if arm != item.arm_a)
    return {SIDES[0]: item.arm_a, SIDES[1]: arm_b}


def _point(
    fields: list[str], line: int, expected: range, counts: dict[tuple[int, str], int],
    points: dict[tuple[int, str, int], str], findings: list[str],
) -> None:
    if len(fields) != 4:
        findings.append(f"line {line}: point must have four fields")
    # Point lines share the preference's ordinal; only the side and point together must be unique.
    ordinal = _intake.packet_ordinal(fields[0], line, expected, set(), findings)
    side = fields[1]
    number = fields[2] if len(fields) >= 3 else ""
    value = fields[3] if len(fields) >= 4 else None
    if value not in POINT_MARKS:
        findings.append(f"line {line}: invalid point mark")
    if not number.isascii() or not number.isdecimal() or len(number) > len(str(sys.maxsize)):
        findings.append(f"line {line}: invalid point number")
        return
    if ordinal is None or ordinal not in expected:
        return
    index = int(number)
    position = ordinal, side, index
    if not 1 <= index <= counts[ordinal, side]:
        findings.append(f"line {line}: point outside its side's count")
    elif position in points:
        findings.append(f"line {line}: repeated point")
    else:
        points[position] = value or ""


def _marks(path: Path, key: Key) -> tuple[str, dict[int, tuple[str, str | None]], dict[tuple[int, str, int], str]]:
    lines = _intake.read_lines(path, stage="marks", fix=_MARKS_FIX)
    rows = ((number, line.split()) for number, line in enumerate(lines, 1) if line.strip())
    findings: list[str] = []
    number, header = next(rows, (1, []))
    sat_on = _header(number, header, key, findings)
    expected = range(1, key.pairs + 1)
    seen: set[int] = set()
    choices: dict[int, tuple[str, str | None]] = {}
    counts = {
        (item.ordinal, side): len(item.claims[arm])
        for item in key.items for side, arm in _arms(item).items()
    }
    points: dict[tuple[int, str, int], str] = {}
    for number, fields in rows:
        if len(fields) >= 2 and fields[1] in SIDES:
            _point(fields, number, expected, counts, points, findings)
            continue
        before = len(findings)
        if len(fields) < 2 or fields[1] != "prefer":
            findings.append(f"line {number}: unknown mark shape")
            continue
        ordinal = _intake.packet_ordinal(fields[0], number, expected, seen, findings)
        if len(fields) != 4:
            findings.append(f"line {number}: preference must have four fields")
        side = fields[2] if len(fields) >= 3 else None
        code = fields[3] if len(fields) >= 4 and fields[3] != "-" else None
        if side not in PREFERENCES:
            findings.append(f"line {number}: invalid preference")
        if side in SIDES and code is None:
            findings.append(f"line {number}: missing reason code")
        if side == "same" and code is not None:
            findings.append(f"line {number}: tie has a reason code")
        if code is not None and code not in REASON_CODES:
            findings.append(f"line {number}: unknown reason code")
        if len(findings) == before and ordinal is not None and side is not None:
            choices[ordinal] = (side, code)
    findings.extend(f"ordinal {ordinal} is missing a preference" for ordinal in expected if ordinal not in seen)
    for (ordinal, side), count in counts.items():
        for index in range(1, count + 1):
            if (ordinal, side, index) not in points:
                findings.append(f"ordinal {ordinal} is missing a point on side {side} at position {index}")
    if findings:
        raise kits.IntakeError("marks", f"{len(findings)} findings ({' | '.join(findings)})", _MARKS_FIX)
    return sat_on, choices, points


def _unblind(
    key: Key, sat_on: str, choices: dict[int, tuple[str, str | None]], points: dict[tuple[int, str, int], str],
) -> list[record.Preference | record.Point]:
    marks: list[record.Preference | record.Point] = []
    for item in key.items:
        side, code = choices[item.ordinal]
        arms = _arms(item)
        common = asdict(record.Mark(
            kind=key.kind, packet_digest=key.digest, reader=key.reader, sat_on=sat_on,
            incumbent_run_id=key.incumbent.run_id, candidate_run_id=key.candidate.run_id,
            ordinal=item.ordinal, case_id=item.case_id,
        ))
        marks.append(record.Preference(
            **common, pairs=key.pairs, incumbent_points=len(item.claims["incumbent"]),
            candidate_points=len(item.claims["candidate"]), preferred=arms.get(side, "same"), reason=code, arm_a=item.arm_a,
        ))
        for side, arm in arms.items():
            for index, claim in enumerate(item.claims[arm], 1):
                marks.append(record.Point(
                    **common, arm=arm, claim_ordinal=claim, mark=points[item.ordinal, side, index],
                ))
    return marks


def _validate(data: bytes, stage: str) -> record.Record:
    result = record.parse_bytes(data)
    if result.findings:
        detail = " | ".join(result.findings)
        raise kits.IntakeError(stage, f"{len(result.findings)} findings ({detail})", _RECORD_FIX)
    return result


def _existing(path: Path, key: Key) -> bytes:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return b""
    except OSError as error:
        raise kits.IntakeError("record", "marks record cannot be read", "Check the record path and read permissions, then retry.") from error
    existing = _validate(data, "record")
    if any(mark.packet_digest == key.digest for mark in existing.preferences):
        raise kits.IntakeError("record", "packet is already recorded", _intake.ALREADY_RECORDED_FIX)
    if key.kind == SITTING:
        # A rebuilt packet has a new digest, so a reader's second return is caught by its cases.
        cases = {item.case_id for item in key.items}
        repeated = sum(
            1 for mark in existing.preferences
            if mark.kind == SITTING and mark.reader == key.reader and mark.case_id in cases
            and (mark.incumbent_run_id, mark.candidate_run_id) == (key.incumbent.run_id, key.candidate.run_id)
        )
        if repeated:
            raise kits.IntakeError(
                "record", f"reader already has {repeated} of these pairs recorded for this pair of runs",
                "Take in only the reader's first return for these runs; a correction to a recorded sitting is not taken here.",
            )
    return data


def _write(path: Path, existing: bytes, marks: list[record.Preference | record.Point], *, dry_run: bool) -> record.Record:
    proposed = existing + b"".join(record.serialize(mark) for mark in marks)
    validated = _validate(proposed, "write")
    if dry_run:
        return validated
    try:
        # An existing record keeps its owner; a new one takes the caller's, else its directory's.
        owner = kits.owner_of(path) if existing else ownership.sudo_ids() or kits.owner_of(path)
        kits.write_atomic(path, proposed, owner=owner)
    except OSError as error:
        raise kits.IntakeError("write", "marks record cannot be written", _WRITE_FIX) from error
    return validated


def _counts(label: str, counts: record.Counts, stdout: TextIO) -> None:
    total = counts.preferences.total()
    preferences = ", ".join(f"{word} {counts.preferences[word]}" for word in (*ARMS, "same"))
    print(f"reading: {label} → {total} pairs, {preferences}, side A preferred {_intake.share(counts.side_a, total)}", file=stdout)
    for arm in ARMS:
        codes = ", ".join(f"{code} {counts.reasons[arm, code]}" for code in REASON_CODES)
        print(f"reading: {label} {arm} reasons → {codes}", file=stdout)
    wrong = ", ".join(
        f"{arm} {_intake.share(marks['wrong'], marks.total())}" for arm, marks in counts.points.items()
    )
    print(f"reading: {label} points wrong → {wrong}", file=stdout)


def _summary(key: Key, data: record.Record, *, status: str, stdout: TextIO) -> None:
    if key.kind == REHEARSAL:
        print("summary: rehearsal, no reading counts it", file=stdout)
        return
    reading = record.reading(data, key.incumbent.run_id, key.candidate.run_id)
    print(f"reading: {status} run pair → incumbent {key.incumbent.run_id}, candidate {key.candidate.run_id}", file=stdout)
    for reader, counts in sorted(reading.readers.items()):
        _counts(reader, counts, stdout)
    _counts("pooled", reading.pooled, stdout)
    print(
        f"reading: across readers → {reading.shared} shared pairs, "
        f"unanimous {_intake.share(reading.unanimous, reading.shared)}, "
        f"no reader preferred the incumbent {_intake.share(reading.no_incumbent, reading.shared)}", file=stdout,
    )


def _run(root: Path, options: argparse.Namespace, stdout: TextIO) -> None:
    key = _key(root / options.key, options.rehearsal)
    print(f"key: ok → {key.kind}, {key.pairs} pairs", file=stdout)
    sat_on, choices, points = _marks(root / options.marks, key)
    counts_text = f"{len(choices)} preferences, {len(points)} points"
    print(f"marks: ok → {counts_text}", file=stdout)
    path = root / options.record
    if path.is_symlink():
        # The atomic replace would swap the link for a file and leave its target without this sitting.
        raise kits.IntakeError("record", "marks record is a symbolic link", "Name the record file itself with --record, then retry.")
    with kits.directory_lock(path.parent):
        existing = _existing(path, key)
        print("record: ok → packet is unrecorded", file=stdout)
        marks = _unblind(key, sat_on, choices, points)
        validated = _write(path, existing, marks, dry_run=options.dry_run)
        status = "proposed" if options.dry_run else "recorded"
        print(f"write: ok → {status} {counts_text}", file=stdout)
        counts = Counter(mark.preferred for mark in marks if isinstance(mark, record.Preference))
        print(
            f"summary: {status} {key.pairs} pairs, unpaired {key.unpaired}, names-a-model {key.names_a_model}, "
            f"incumbent {counts['incumbent']}, candidate {counts['candidate']}, same {counts['same']}", file=stdout,
        )
        _summary(key, validated, status=status, stdout=stdout)


def _parser(errors: TextIO) -> argparse.ArgumentParser:
    parser = kits.ArgumentParser(
        "pairs intake", errors, error_message=f"pairs intake: invalid arguments. Fix: Run {_COMMAND} --help.",
        description="Record one reader's blind preferences using the packet's private order key.",
    )
    parser.add_argument("key", type=Path, metavar="KEY")
    parser.add_argument("marks", type=Path, metavar="MARKS_FILE")
    parser.add_argument("--record", required=True, type=Path, metavar="FILE")
    parser.add_argument("--rehearsal", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(
    argv: Sequence[str] | None = None, *, root: Path | None = None, stdout: TextIO | None = None,
    stderr: TextIO | None = None, host: Host | None = None, production_dir: PathLike = "/etc/gideon/rendered",
) -> int:
    """Take in a blind packet's marks and return the command exit code."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        options = _parser(errors).parse_args(argv)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    io = RealHost() if host is None else host
    if io.geteuid() != 0:
        print(f"pairs intake: root privileges are required. Fix: Run {_COMMAND} with the key, marks and --record.", file=errors)
        return 1
    try:
        _run(Path() if root is None else root, options, output)
    except kits.IntakeError as error:
        stage = "record" if error.stage == "lock" else error.stage
        print(f"{stage}: refused — {error.problem.rstrip('.')}. Fix: {error.fix}", file=output)
        return 1
    except Exception as error:  # noqa: BLE001 - unvalidated inputs stay out of diagnostics
        print(f"pairs intake: internal error ({type(error).__name__}). Fix: Retry from a complete release checkout.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
