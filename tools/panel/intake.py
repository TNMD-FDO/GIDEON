"""Record synthesis panel grades and claim verdicts."""

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import BinaryIO, Final, TextIO
from uuid import uuid4

from gideon.evaluation import kepthome, panel_record, self_agreement
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike, RealHost
from tools import kits
from tools.panel import (
    CLAIMS_FORMAT_FIELD,
    DIGEST_PREFIX_LENGTH,
    _intake,
    claims_intake,
    claims_manifest,
)
from tools.panel.manifest import Item, Manifest, ManifestError, load_manifest

_COMMAND: Final = "sudo python3 -B -m tools.panel.intake"
_GRADES_FIX: Final = "Use this packet's completed grades file with a valid date and one line per item, then retry."


def _read_grades(path: Path, manifest: Manifest, *, stdin: BinaryIO | None) -> tuple[date, tuple[panel_record.PanelGrade, ...]]:
    lines = _intake.read_lines(path, stage="grades", fix=_GRADES_FIX, stdin=stdin)

    findings: list[str] = []
    rows = ((number, line.split()) for number, line in enumerate(lines, 1) if line.strip())
    _, header = next(rows, (1, []))
    sat_on = _intake.header_date(header, manifest.reader, manifest.digest, findings)

    expected = {item.ordinal: item for item in manifest.items}
    seen: set[int] = set()
    grades: dict[int, panel_record.PanelGrade] = {}
    for number, fields in rows:
        previous_findings = len(findings)
        ordinal = _intake.packet_ordinal(fields[0], number, expected, seen, findings)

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


def _hold_record(host: Host, production_dir: PathLike, manifest: Manifest) -> None:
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
        raise kits.IntakeError("record", "packet is already recorded", _intake.ALREADY_RECORDED_FIX)


def _hold_regrades(host: Host, production_dir: PathLike, manifest: Manifest) -> dict[str, self_agreement.Regrade]:
    regrades = self_agreement.read_regrades(host, production_dir, manifest.run_id)
    if isinstance(regrades, Problem):
        raise kits.IntakeError("record", regrades.problem, regrades.fix)
    for decoding in self_agreement.DECODINGS:
        regrade = regrades.get(decoding)
        if regrade is None:
            continue
        missing = [str(item.ordinal) for item in manifest.items if (item.case_id, item.repeat) not in regrade.gradings]
        if missing:
            raise kits.IntakeError(
                "record", f"{decoding} regrade is missing packet items (ordinals: {', '.join(missing)})",
                "Re-run the regrade over the sitting's kept file, then retry.",
            )
    return regrades


def _hold_first(host: Host, production_dir: PathLike, manifest: Manifest, *, rehearsal: bool) -> panel_record.Sitting:
    assert manifest.first_digest is not None
    first = panel_record.read_sitting(host, production_dir, manifest.first_digest)
    if isinstance(first, Problem):
        raise kits.IntakeError("record", first.problem, first.fix)
    if first is None:
        raise kits.IntakeError(
            "record", "the first packet's sitting is not recorded",
            f"Record the first packet with {_COMMAND} <first manifest> <first grades file> [--rehearsal], then retry.",
        )
    if first.kind == panel_record.SECOND_READER:
        raise kits.IntakeError(
            "record", "the first packet is recorded as a second-reader sitting",
            "Use a second-reader packet built from a first reader's manifest, then retry.",
        )
    first_is_rehearsal = first.kind == panel_record.REHEARSAL
    if rehearsal != first_is_rehearsal:
        action = "Pass" if first_is_rehearsal else "Remove"
        raise kits.IntakeError(
            "record", "--rehearsal does not match the first sitting's kind",
            f"{action} --rehearsal for this packet, then retry.",
        )
    if first.reader == manifest.reader:
        raise kits.IntakeError(
            "record", "the second reader is the first sitting's reader",
            "Use a second-reader packet for a different attorney's role id, then retry.",
        )
    if (first.run_id, first.run_started_at) != (manifest.run_id, manifest.run_started_at):
        raise kits.IntakeError(
            "record", "the first sitting is from another run",
            "Use the second-reader packet built for the first sitting's run, then retry.",
        )

    by_item = {(grade.case_id, grade.repeat): grade for grade in first.grades if grade.part == panel_record.RANDOM}
    differing: list[int] = []
    for item in manifest.items:
        grade = by_item.get((item.case_id, item.repeat))
        if grade is None or (grade.judge_grade, grade.arm) != (item.judge_grade, item.arm):
            differing.append(item.ordinal)
    if differing:
        ordinals = ", ".join(map(str, differing))
        raise kits.IntakeError(
            "record", f"{len(differing)} items do not match the first sitting's random part (second packet ordinals: {ordinals})",
            "Use the second-reader manifest the builder wrote from that first packet, then retry.",
        )
    return first


def _disagreement_share(count: int, items: int) -> str:
    return _intake.share(count, items, interval=panel_record.wilson_interval(count, items))


def _self_agreement_summary(
    items: tuple[Item, ...], regrades: Mapping[str, self_agreement.Regrade], stdout: TextIO,
) -> None:
    for decoding in self_agreement.DECODINGS:
        label = f"{self_agreement.KIND} {decoding}"
        regrade = regrades.get(decoding)
        if regrade is None:
            print(f"{label} → not measured", file=stdout)
            continue
        for part in (panel_record.RANDOM, panel_record.FAILURE_ENRICHED):
            pairs = [(item.judge_grade, regrade.gradings[item.case_id, item.repeat]) for item in items if item.part == part]
            agreeing, scored, failures = self_agreement.part_share(pairs)
            if part == panel_record.RANDOM:
                detail = (
                    f"{_disagreement_share(agreeing, scored)}, regrade failures {failures}/{len(pairs)}, "
                    f"run {regrade.run_id[:8]}"
                )
            else:
                detail = _intake.share(agreeing, scored)
            print(f"{label} {part} → {detail}", file=stdout)


def _agreement_summary(
    first: panel_record.Sitting, grades: tuple[panel_record.PanelGrade, ...], *, prefix: str, stdout: TextIO,
) -> None:
    first_grades = (grade for grade in first.grades if grade.part == panel_record.RANDOM)
    figures = panel_record.agreement_figures(first_grades, grades)
    label = f"agreement: {prefix}"
    print(f"{label}paired items → {figures.items}", file=stdout)
    print(f"{label}reader disagreements → {_disagreement_share(figures.disagreements, figures.items)}", file=stdout)
    kappa = "not measurable" if figures.kappa is None else f"{figures.kappa:.3f}"
    print(f"{label}quadratic-weighted κ → {kappa}", file=stdout)
    for first_grade, row in enumerate(figures.table):
        counts_by_second = " ".join(map(str, row))
        print(f"{label}first reader {first_grade} → {counts_by_second} (second reader 0–3)", file=stdout)


def _summary(
    grades: tuple[panel_record.PanelGrade, ...], items: tuple[Item, ...],
    *, proposed: bool, kind: str, first: panel_record.Sitting | None,
    regrades: Mapping[str, self_agreement.Regrade], stdout: TextIO,
) -> None:
    figures = panel_record.part_figures(grades)
    checks_by_part = panel_record.check_figures(grades)
    case_bases = {(item.part, item.case_id): item.basis for item in items}
    prefix = "proposed " if proposed else ""
    if first is not None:
        _agreement_summary(first, grades, prefix=prefix, stdout=stdout)
    parts = tuple(figures) if first is None else (panel_record.RANDOM,)
    for part in parts:
        counts = figures[part]
        label = f"summary: {prefix}{part}"
        if first is not None:
            label += " (second reader against the judge)"
        print(
            f"{label} → {counts.items} items, {counts.disagreements} disagreements, "
            f"{counts.differing} differing, {counts.two_apart} two or more apart",
            file=stdout,
        )
        kappa, table = panel_record.quadratic_weighted_kappa(grade for grade in grades if grade.part == part)
        agreement = "not measurable" if kappa is None else f"{kappa:.3f}"
        print(f"{label} quadratic-weighted κ → {agreement}", file=stdout)
        for reader_grade, row in enumerate(table):
            counts_by_judge = " ".join(map(str, row))
            print(f"{label} reader {reader_grade} → {counts_by_judge} (judge 0–3)", file=stdout)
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
        print(f"{label} references {panel_record.WRONG_OR_INCOMPLETE} → {by_basis}", file=stdout)
        print(f"{label} disagreements by arm → {by_arm}", file=stdout)
        print(f"{label} reason codes → {by_code}", file=stdout)
    if first is None:
        random = figures[panel_record.RANDOM]
        print(f"M18: {prefix}{_disagreement_share(random.disagreements, random.items)}", file=stdout)
        _self_agreement_summary(items, regrades, stdout)
    if (kind if first is None else first.kind) == panel_record.REHEARSAL:
        print("summary: rehearsal, no reading counts it", file=stdout)


def _run(
    host: Host, production_dir: PathLike, manifest: Manifest, returned: Path, options: argparse.Namespace, stdout: TextIO,
    *, stdin: BinaryIO | None,
) -> None:
    second_reader = manifest.kind == panel_record.SECOND_READER
    rehearsal = manifest.kind == panel_record.REHEARSAL
    if not second_reader and options.rehearsal != rehearsal:
        fix = "Pass --rehearsal for this packet." if rehearsal else "Remove --rehearsal for this packet."
        raise kits.IntakeError("manifest", "--rehearsal does not match the packet kind", fix)
    print(f"manifest: ok → {manifest.kind}, {len(manifest.items)} items", file=stdout)
    sat_on, grades = _read_grades(returned, manifest, stdin=stdin)
    print(f"grades: ok → {len(grades)} grades", file=stdout)
    _hold_record(host, production_dir, manifest)
    detail = "run matches, packet is unrecorded"
    first = None
    regrades: dict[str, self_agreement.Regrade] = {}
    if second_reader:
        first = _hold_first(host, production_dir, manifest, rehearsal=options.rehearsal)
        detail += f", first packet {first.packet_digest[:DIGEST_PREFIX_LENGTH]}, {len(grades)} paired items"
    else:
        regrades = _hold_regrades(host, production_dir, manifest)
    print(f"record: ok → {detail}", file=stdout)
    if options.dry_run:
        _summary(grades, manifest.items, proposed=True, kind=manifest.kind, first=first, regrades=regrades, stdout=stdout)
        return

    sitting = panel_record.Sitting(
        sitting=str(uuid4()), kind=manifest.kind, sat_on=sat_on, packet_digest=manifest.digest,
        run_id=manifest.run_id, run_started_at=manifest.run_started_at, product_version=manifest.product_version,
        stack=manifest.stack, reader=manifest.reader, judge_prompt=manifest.judge_prompt, grades=grades,
        first_packet_digest=manifest.first_digest,
    )
    recorded = _intake.write_and_check(
        host, production_dir, sitting, stdout, write=panel_record.write_sitting, read=panel_record.read_sitting,
        table="panel_grades", count=len(sitting.grades), label="grades",
    )
    _summary(recorded.grades, manifest.items, proposed=False, kind=recorded.kind, first=first, regrades=regrades, stdout=stdout)


def _parser(errors: TextIO) -> argparse.ArgumentParser:
    parser = kits.ArgumentParser(
        "panel intake", errors, error_message=f"panel intake: invalid arguments. Fix: Run {_COMMAND} --help.",
        description="Record the grades or claim verdicts from a synthesis panel packet.",
    )
    parser.add_argument("--packet", metavar="DIGEST", help="Use the packet's complete digest in the root-only home instead of a manifest path.")
    parser.add_argument("manifest", type=Path, nargs="?", metavar="MANIFEST")
    parser.add_argument("grades", type=Path, metavar="GRADES_OR_VERDICTS_FILE", help="Returned file or - for standard input.")
    parser.add_argument("--rehearsal", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def _is_claims_manifest(path: Path) -> bool:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(document, dict) and CLAIMS_FORMAT_FIELD in document and "packet_format" not in document


def main(
    argv: Sequence[str] | None = None, *, root: Path | None = None, stdout: TextIO | None = None,
    stderr: TextIO | None = None, stdin: BinaryIO | None = None, host: Host | None = None,
    kept_home: kepthome.Home | None = None, production_dir: PathLike = "/etc/gideon/rendered",
) -> int:
    """Take in a packet's grades or verdicts and return the command exit code."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        parser = _parser(errors)
        options = parser.parse_args(argv)
        if (options.packet is None) == (options.manifest is None):
            parser.error("supply either a manifest or --packet")
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    io = RealHost() if host is None else host
    if io.geteuid() != 0:
        print(f"panel intake: root privileges are required. Fix: Run {_COMMAND} with the manifest and grades file.", file=errors)
        return 1
    try:
        checkout = Path() if root is None else root
        if options.packet is None:
            path = checkout / options.manifest
        else:
            home = kepthome.Home() if kept_home is None else kept_home
            path = _intake.home_manifest(home, options.packet)
        try:
            manifest = claims_manifest.load_manifest(path) if _is_claims_manifest(path) else load_manifest(path)
        except ManifestError as error:
            raise kits.IntakeError("manifest", error.problem, error.fix) from error
        if options.packet is not None:
            run = home.run(manifest.run_id)
            if isinstance(run, Problem):
                raise kits.IntakeError("manifest", run.problem, run.fix)
            if path.parent != run.packets / manifest.digest:
                raise kits.IntakeError(
                    "manifest", "manifest does not match the selected packet and run",
                    "Use the digest printed by the packet builder and retry.",
                )
        else:
            run = None
        returned = options.grades if options.grades == Path("-") else checkout / options.grades
        if isinstance(manifest, claims_manifest.Manifest):
            claims_intake.run(io, production_dir, manifest, returned, options, output, stdin=stdin)
        else:
            _run(io, production_dir, manifest, returned, options, output, stdin=stdin)
        if isinstance(run, kepthome.Run) and not options.dry_run:
            _intake.cleanup(run, path, output)
    except kits.IntakeError as error:
        print(f"{error.stage}: refused — {error.problem.rstrip('.')}. Fix: {error.fix}", file=output)
        return 1
    except Exception as error:  # noqa: BLE001 - unvalidated inputs stay out of diagnostics
        print(f"panel intake: internal error ({type(error).__name__}). Fix: Retry from a complete release checkout.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
