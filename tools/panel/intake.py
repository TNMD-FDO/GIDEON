"""Record panel grades with their arm, reference check, and reason code, then report the sitting's figures."""

import argparse
import re
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Final, TextIO
from uuid import UUID, uuid4

from gideon.evaluation import panel_record
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from gideon.host import report
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike, RealHost
from tools import kits
from tools.panel import (
    DIGEST_PREFIX_LENGTH,
    ITEM_KEYS,
    MANIFEST_KEYS,
    PACKET_FORMAT,
    packet_digest,
)

_COMMAND: Final = "sudo python3 -B -m tools.panel.intake"
_MANIFEST_FIX: Final = "Use the original manifest from the packet build, then retry."
_FORMAT_FIX: Final = "Build the packet again with this release's panel packet builder, then retry."
_GRADES_FIX: Final = "Use this packet's completed grades file with a valid date and one line per item, then retry."
_ALREADY_RECORDED_FIX: Final = "Use the existing record for this packet, or build a different packet for a new sitting."
_PARTS: Final = (panel_record.RANDOM, panel_record.FAILURE_ENRICHED)


@dataclass(frozen=True, slots=True)
class _Item:
    ordinal: int
    case_id: str
    repeat: int
    part: str
    judge_grade: int
    arm: str
    basis: str


@dataclass(frozen=True, slots=True)
class _Manifest:
    kind: str
    run_id: str
    run_started_at: datetime
    product_version: str
    stack: str
    judge_prompt: str
    reader: str
    digest: str
    items: tuple[_Item, ...]


def _invalid_manifest() -> kits.IntakeError:
    return kits.IntakeError("manifest", "manifest has an invalid packet shape", _MANIFEST_FIX)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not any(character in value for character in "\r\n\x00")


def _counts(value: object) -> bool:
    return (
        isinstance(value, Mapping) and value.keys() == set(_PARTS)
        and all(type(count) is int and count >= 0 for count in value.values())
    )


def _items(value: object) -> tuple[_Item, ...]:
    if not isinstance(value, list) or not value:
        raise _invalid_manifest()
    items: list[_Item] = []
    identities: set[tuple[str, int]] = set()
    for raw in value:
        if not isinstance(raw, dict) or raw.keys() != set(ITEM_KEYS):
            raise _invalid_manifest()
        ordinal, case_id, repeat, part, grade = (
            raw["ordinal"], raw["case_id"], raw["repeat"], raw["part"], raw["judge_grade"],
        )
        arm, basis = raw["arm"], raw["basis"]
        if (
            type(ordinal) is not int or ordinal < 1 or not _identifier(case_id)
            or type(repeat) is not int or repeat < 1 or part not in _PARTS
            or type(grade) is not int or not 0 <= grade <= 3 or not kits.is_hex(raw["content_hash"])
            or arm not in panel_record.ARMS or basis not in panel_record.BASES or (case_id, repeat) in identities
        ):
            raise _invalid_manifest()
        items.append(_Item(ordinal, case_id, repeat, part, grade, arm, basis))
        identities.add((case_id, repeat))
    items.sort(key=lambda item: item.ordinal)
    if any(item.ordinal != ordinal for ordinal, item in enumerate(items, 1)):
        raise _invalid_manifest()
    return tuple(items)


def _load_manifest(path: Path, *, rehearsal: bool) -> _Manifest:
    try:
        manifest = kits.read_manifest(
            path, keys=MANIFEST_KEYS, format_field="packet_format", format_value=PACKET_FORMAT,
            unreadable=lambda: kits.IntakeError("manifest", "manifest cannot be read as UTF-8", _MANIFEST_FIX),
            not_json=lambda: kits.IntakeError("manifest", "manifest is not JSON", _MANIFEST_FIX),
            unsupported_format=lambda: kits.IntakeError("manifest", "unsupported packet format", _FORMAT_FIX),
            invalid_shape=_invalid_manifest,
        )
    except RecursionError as error:
        raise _invalid_manifest() from error
    kind, reader = manifest["kind"], manifest["reader"]
    raw_run, raw_start, stack = manifest["run_id"], manifest["run_started_at"], manifest["stack"]
    version, prompt, kept_pin = manifest["product_version"], manifest["judge_prompt"], manifest["kept_pin"]
    if (
        kind not in (panel_record.SITTING, panel_record.REHEARSAL)
        or not isinstance(reader, str) or ATTORNEY_ROLE_PATTERN.fullmatch(reader) is None
        or not isinstance(raw_run, str) or not isinstance(raw_start, str) or stack not in (PRODUCTION_STACK, CI_STACK)
        or not _identifier(version) or not _identifier(prompt)
        or type(manifest["seed"]) is not int or not kits.is_hex(manifest["digest"])
        or not kits.is_hex(manifest["set_digest"])
        or not _counts(manifest["asked"]) or not _counts(manifest["drawn"])
    ):
        raise _invalid_manifest()
    if kept_pin is not None and (
        not isinstance(kept_pin, dict) or kept_pin.keys() != {"lines", "sha256"}
        or type(kept_pin["lines"]) is not int or kept_pin["lines"] < 1 or not kits.is_hex(kept_pin["sha256"])
    ):
        raise _invalid_manifest()
    items = _items(manifest["items"])
    try:
        run_id = str(UUID(raw_run))
        started = datetime.fromisoformat(raw_start)
        digest = packet_digest(manifest)
    except (ValueError, OverflowError) as error:
        raise _invalid_manifest() from error
    if started.utcoffset() is None:
        raise _invalid_manifest()
    if digest != manifest["digest"]:
        raise kits.IntakeError("manifest", "packet digest does not match the manifest", _MANIFEST_FIX)
    if rehearsal != (kind == panel_record.REHEARSAL):
        fix = "Pass --rehearsal for this packet." if kind == panel_record.REHEARSAL else "Remove --rehearsal for this packet."
        raise kits.IntakeError("manifest", "--rehearsal does not match the packet kind", fix)
    return _Manifest(kind, run_id, started, version, stack, prompt, reader, digest, items)


def _date(text: str) -> date | None:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text) is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _read_grades(path: Path, manifest: _Manifest) -> tuple[date, tuple[panel_record.PanelGrade, ...]]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, ValueError) as error:
        raise kits.IntakeError("grades", "grades file cannot be read as UTF-8", _GRADES_FIX) from error

    findings: list[str] = []
    rows = ((number, line.split()) for number, line in enumerate(lines, 1) if line.strip())
    _, header = next(rows, (1, []))
    sat_on = None
    if len(header) != 4 or header[0] != "panel:":
        findings.append("invalid panel header")
    else:
        _, reader, prefix, raw_date = header
        if reader != manifest.reader:
            findings.append("header reader differs from the manifest")
        if prefix != manifest.digest[:DIGEST_PREFIX_LENGTH]:
            findings.append("header digest prefix differs from the manifest")
        sat_on = _date(raw_date)
        if sat_on is None:
            findings.append("header date is not a valid YYYY-MM-DD date")

    expected = {item.ordinal: item for item in manifest.items}
    seen: set[int] = set()
    grades: dict[int, panel_record.PanelGrade] = {}
    for number, fields in rows:
        previous_findings = len(findings)
        ordinal = None
        if fields[0].isascii() and fields[0].isdecimal():
            with suppress(ValueError):
                ordinal = int(fields[0])
        if ordinal is None:
            findings.append(f"line {number} has an invalid ordinal")
        else:
            if ordinal in seen:
                findings.append(f"ordinal {ordinal} appears more than once")
            if ordinal not in expected:
                findings.append(f"ordinal {ordinal} is outside this packet")
            seen.add(ordinal)

        location = f"ordinal {ordinal}" if ordinal is not None else f"line {number}"
        if len(fields) != 4:
            findings.append(f"{location} must have four fields")
        grade = int(fields[1]) if len(fields) >= 2 and fields[1] in ("0", "1", "2", "3") else None
        if grade is None:
            findings.append(f"{location} has an invalid grade (expected 0 through 3)")
        reference_check = fields[2] if len(fields) >= 3 else None
        if reference_check is None:
            findings.append(f"{location} is missing a reference check")
        elif reference_check not in panel_record.REFERENCE_CHECKS:
            findings.append(f"{location} has an unknown reference check")
        reason_code = fields[3] if len(fields) >= 4 and fields[3] != "-" else None
        if reason_code is not None and reason_code not in panel_record.REASON_CODES:
            findings.append(f"{location} has an unknown reason code")

        item = expected.get(ordinal) if ordinal is not None else None
        if item is None or grade is None:
            continue
        disagrees = (grade >= panel_record.RIGHT_FLOOR) != (item.judge_grade >= panel_record.RIGHT_FLOOR)
        if disagrees and reason_code is None:
            findings.append(f"{location} is missing a reason code on a disagreeing item")
        elif not disagrees and reason_code is not None:
            findings.append(f"{location} has a reason code on an agreeing item")
        if len(findings) == previous_findings:
            grades[item.ordinal] = panel_record.PanelGrade(
                item.ordinal, item.case_id, item.repeat, item.part, grade, item.judge_grade,
                item.arm, reference_check, reason_code,
            )

    findings.extend(f"ordinal {ordinal} is missing" for ordinal in sorted(expected.keys() - seen))
    if findings:
        raise kits.IntakeError("grades", f"{len(findings)} findings ({' | '.join(findings)})", _GRADES_FIX)
    assert sat_on is not None
    return sat_on, tuple(grades[item.ordinal] for item in manifest.items)


def _hold_record(host: Host, production_dir: PathLike, manifest: _Manifest) -> None:
    run = panel_record.read_gradings(host, production_dir, manifest.run_id)
    if isinstance(run, Problem):
        raise kits.IntakeError("record", run.problem, run.fix)
    if run is None or (run.started_at, run.product_version, run.stack) != (
        manifest.run_started_at, manifest.product_version, manifest.stack,
    ):
        raise kits.IntakeError(
            "record", "recorded run does not match the manifest's run identity",
            "Use the packet and grades for a run present in the production record, then retry.",
        )

    existing = panel_record.read_sitting(host, production_dir, manifest.digest)
    if isinstance(existing, Problem):
        raise kits.IntakeError("record", existing.problem, existing.fix)
    if existing is not None:
        raise kits.IntakeError("record", "packet is already recorded", _ALREADY_RECORDED_FIX)


def _write(host: Host, production_dir: PathLike, sitting: panel_record.Sitting, stdout: TextIO) -> panel_record.Sitting:
    problem = panel_record.write_sitting(host, production_dir, sitting)
    if problem is not None:
        existing = panel_record.read_sitting(host, production_dir, sitting.packet_digest)
        if isinstance(existing, panel_record.Sitting):
            raise kits.IntakeError("write", "packet is already recorded", _ALREADY_RECORDED_FIX)
        raise kits.IntakeError("write", problem.problem, problem.fix)
    print(f"write: ok → {len(sitting.grades)} grades", file=stdout)

    recorded = panel_record.read_sitting(host, production_dir, sitting.packet_digest)
    if isinstance(recorded, Problem):
        raise kits.IntakeError("read-back", recorded.problem, recorded.fix)
    if recorded is None or replace(recorded, at=None) != sitting:
        raise kits.IntakeError(
            "read-back", "recorded sitting differs from the write",
            f"Check this packet digest in panel_grades with {report.command('tables read')} before retrying.",
        )
    print(f"read-back: ok → {len(recorded.grades)} grades match", file=stdout)
    return recorded


def _summary(
    grades: tuple[panel_record.PanelGrade, ...], items: tuple[_Item, ...], *, proposed: bool, kind: str, stdout: TextIO,
) -> None:
    figures = panel_record.part_figures(grades)
    checks_by_part = panel_record.check_figures(grades)
    case_bases = {(item.part, item.case_id): item.basis for item in items}
    prefix = "proposed " if proposed else ""
    for part, counts in figures.items():
        print(
            f"summary: {prefix}{part} → {counts.items} items, {counts.disagreements} disagreements, "
            f"{counts.differing} differing, {counts.two_apart} two or more apart",
            file=stdout,
        )
        kappa, table = panel_record.quadratic_weighted_kappa(grade for grade in grades if grade.part == part)
        agreement = "not measurable" if kappa is None else f"{kappa:.3f}"
        print(f"summary: {prefix}{part} quadratic-weighted κ → {agreement}", file=stdout)
        for reader_grade, row in enumerate(table):
            counts_by_judge = " ".join(map(str, row))
            print(f"summary: {prefix}{part} reader {reader_grade} → {counts_by_judge} (judge 0–3)", file=stdout)
        checks = checks_by_part[part]
        by_basis = ", ".join(
            f"{basis} " + (", ".join(
                case_id for case_id in checks.wrong_or_incomplete if case_bases[part, case_id] == basis
            ) or "none")
            for basis in panel_record.BASES
        )
        by_arm = ", ".join(
            f"{arm} {arm_counts.disagreements}/{arm_counts.items}" for arm, arm_counts in checks.arms.items()
        )
        by_code = ", ".join(f"{code} {count}" for code, count in checks.reason_counts.items())
        print(f"summary: {prefix}{part} references {panel_record.WRONG_OR_INCOMPLETE} → {by_basis}", file=stdout)
        print(f"summary: {prefix}{part} disagreements by arm → {by_arm}", file=stdout)
        print(f"summary: {prefix}{part} reason codes → {by_code}", file=stdout)
    random = figures[panel_record.RANDOM]
    share = random.share
    interval = panel_record.wilson_interval(random.disagreements, random.items)
    m18 = "not measurable"
    if share is not None and interval is not None:
        low, high = interval
        m18 = f"{share:.1%} ({random.disagreements}/{random.items}), 95% Wilson interval {low:.1%} to {high:.1%}"
    print(f"M18: {prefix}{m18}", file=stdout)
    if kind == panel_record.REHEARSAL:
        print("summary: rehearsal, no reading counts it", file=stdout)


def _run(host: Host, production_dir: PathLike, root: Path, options: argparse.Namespace, stdout: TextIO) -> None:
    manifest = _load_manifest(root / options.manifest, rehearsal=options.rehearsal)
    print(f"manifest: ok → {manifest.kind}, {len(manifest.items)} items", file=stdout)
    sat_on, grades = _read_grades(root / options.grades, manifest)
    print(f"grades: ok → {len(grades)} grades", file=stdout)
    _hold_record(host, production_dir, manifest)
    print("record: ok → run matches, packet is unrecorded", file=stdout)
    if options.dry_run:
        _summary(grades, manifest.items, proposed=True, kind=manifest.kind, stdout=stdout)
        return

    sitting = panel_record.Sitting(
        sitting=str(uuid4()), kind=manifest.kind, sat_on=sat_on, packet_digest=manifest.digest,
        run_id=manifest.run_id, run_started_at=manifest.run_started_at, product_version=manifest.product_version,
        stack=manifest.stack, reader=manifest.reader, judge_prompt=manifest.judge_prompt, grades=grades,
    )
    recorded = _write(host, production_dir, sitting, stdout)
    _summary(recorded.grades, manifest.items, proposed=False, kind=recorded.kind, stdout=stdout)


def _parser(errors: TextIO) -> argparse.ArgumentParser:
    parser = kits.ArgumentParser(
        "panel intake", errors, error_message=f"panel intake: invalid arguments. Fix: Run {_COMMAND} --help.",
        description="Record the grades from a synthesis panel packet.",
    )
    parser.add_argument("manifest", type=Path, metavar="MANIFEST")
    parser.add_argument("grades", type=Path, metavar="GRADES_FILE")
    parser.add_argument("--rehearsal", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(
    argv: Sequence[str] | None = None, *, root: Path | None = None, stdout: TextIO | None = None,
    stderr: TextIO | None = None, host: Host | None = None, production_dir: PathLike = "/etc/gideon/rendered",
) -> int:
    """Take in a packet's grades and return the command exit code."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        options = _parser(errors).parse_args(argv)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    io = RealHost() if host is None else host
    if io.geteuid() != 0:
        print(f"panel intake: root privileges are required. Fix: Run {_COMMAND} with the manifest and grades file.", file=errors)
        return 1
    try:
        _run(io, production_dir, Path() if root is None else root, options, output)
    except kits.IntakeError as error:
        print(f"{error.stage}: refused — {error.problem.rstrip('.')}. Fix: {error.fix}", file=output)
        return 1
    except Exception as error:  # noqa: BLE001 - unvalidated inputs stay out of diagnostics
        print(f"panel intake: internal error ({type(error).__name__}). Fix: Retry from a complete release checkout.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
