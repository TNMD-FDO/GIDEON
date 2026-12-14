"""Take in claim verdicts and report the span-grounding panel's disagreement."""

import argparse
from datetime import date
from pathlib import Path
from typing import Final, TextIO
from uuid import uuid4

from gideon.evaluation import panel_claims, panel_record, span_grounding
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from tools import kits
from tools.panel import _intake, _packet, claims_manifest
from tools.panel.manifest import ManifestError

_VERDICTS_FIX: Final = "Use this packet's completed verdicts file with a valid date and one line per item, then retry."


def _read_verdicts(path: Path, manifest: claims_manifest.Manifest) -> tuple[date, tuple[panel_claims.ClaimVerdict, ...]]:
    lines = _intake.read_lines(path, stage="verdicts", fix=_VERDICTS_FIX)
    findings: list[str] = []
    rows = ((number, line.split()) for number, line in enumerate(lines, 1) if line.strip())
    _, header = next(rows, (1, []))
    sat_on = _intake.header_date(header, manifest.reader, manifest.digest, findings)

    expected = {item.ordinal: item for item in manifest.items}
    seen: set[int] = set()
    verdicts: dict[int, panel_claims.ClaimVerdict] = {}
    for number, fields in rows:
        previous_findings = len(findings)
        ordinal = _intake.packet_ordinal(fields[0], number, expected, seen, findings)
        location = f"ordinal {ordinal}" if ordinal is not None else f"line {number}"
        if len(fields) != 2:
            findings.append(f"{location} must have two fields")
        verdict = fields[1] if len(fields) >= 2 else None
        if verdict not in span_grounding.VERDICTS:
            findings.append(f"{location} has an invalid verdict")
        if len(findings) == previous_findings:
            assert ordinal is not None and verdict is not None
            item = expected[ordinal]
            verdicts[ordinal] = panel_claims.ClaimVerdict(
                ordinal, item.case_id, item.repeat, item.claim, item.part, verdict, item.judge_verdict,
            )

    findings.extend(f"ordinal {ordinal} is missing" for ordinal in sorted(expected.keys() - seen))
    if findings:
        raise kits.IntakeError("verdicts", f"{len(findings)} findings ({' | '.join(findings)})", _VERDICTS_FIX)
    assert sat_on is not None
    return sat_on, tuple(verdicts[item.ordinal] for item in manifest.items)


def _hold_record(host: Host, production_dir: PathLike, manifest: claims_manifest.Manifest) -> None:
    run = panel_claims.read_run_support(host, production_dir, manifest.run_id)
    if isinstance(run, Problem):
        raise kits.IntakeError("record", run.problem, run.fix)
    if run is None or (run.slice, run.started_at, run.product_version, run.stack, run.kept_pin) != (
        _packet.SLICE, manifest.run_started_at, manifest.product_version, manifest.stack, manifest.kept_pin,
    ):
        raise kits.IntakeError(
            "record", "recorded run does not match the manifest's run identity",
            "Use the packet and verdicts for a run present in the production record, then retry.",
        )

    recorded = {
        (row.case_id, row.repeat, claim.ordinal): claim.result
        for row in run.rows if row.support is not None for claim in row.support.claims
    }
    differing = [
        str(item.ordinal) for item in manifest.items
        if recorded.get((item.case_id, item.repeat, item.claim)) != item.judge_verdict
    ]
    if differing:
        raise kits.IntakeError(
            "record", f"{len(differing)} judge verdicts differ from the recorded run (packet ordinals: {', '.join(differing)})",
            "Use the original claims manifest for the recorded run, then retry.",
        )

    existing = panel_claims.read_sitting(host, production_dir, manifest.digest)
    if isinstance(existing, Problem):
        raise kits.IntakeError("record", existing.problem, existing.fix)
    if existing is not None:
        raise kits.IntakeError("record", "packet is already recorded", _intake.ALREADY_RECORDED_FIX)


def _summary(
    verdicts: tuple[panel_claims.ClaimVerdict, ...], manifest: claims_manifest.Manifest, *, proposed: bool, stdout: TextIO,
) -> None:
    prefix = "proposed " if proposed else ""
    label = f"summary: {prefix}"
    print(
        f"{label}ground → {manifest.eligible_claims} eligible claims, {manifest.unsupported_claims} judged unsupported, "
        f"{manifest.unkept_claims} unkept eligible claims", file=stdout,
    )
    figures = panel_claims.part_figures(verdicts)
    judge_order = ", ".join(panel_claims.VERDICT_ORDER)
    for part, counts in figures.items():
        print(f"{label}{part} → {counts.items} items, {counts.disagreements} disagreements", file=stdout)
        for reader, row in zip(panel_claims.VERDICT_ORDER, counts.table, strict=True):
            counts_by_judge = " ".join(map(str, row))
            print(f"{label}{part} reader {reader} → {counts_by_judge} (judge {judge_order})", file=stdout)
    random = figures[panel_record.RANDOM]
    share = _intake.share(random.disagreements, random.items, interval=random.interval)
    print(f"{panel_claims.DEFINITION}: {prefix}{share}", file=stdout)
    enriched = figures[panel_record.FAILURE_ENRICHED]
    print(f"{label}{panel_record.FAILURE_ENRICHED} share → {_intake.share(enriched.disagreements, enriched.items)}", file=stdout)
    if manifest.kind == panel_record.REHEARSAL:
        print(f"{label}rehearsal, no reading counts it", file=stdout)


def run(host: Host, production_dir: PathLike, root: Path, options: argparse.Namespace, stdout: TextIO) -> None:
    """Validate, record, and summarize a claims packet's verdicts."""

    try:
        manifest = claims_manifest.load_manifest(root / options.manifest)
    except ManifestError as error:
        raise kits.IntakeError("manifest", error.problem, error.fix) from error
    rehearsal = manifest.kind == panel_record.REHEARSAL
    if options.rehearsal != rehearsal:
        fix = "Pass --rehearsal for this packet." if rehearsal else "Remove --rehearsal for this packet."
        raise kits.IntakeError("manifest", "--rehearsal does not match the packet kind", fix)
    print(f"manifest: ok → {manifest.kind}, {len(manifest.items)} items", file=stdout)
    sat_on, verdicts = _read_verdicts(root / options.grades, manifest)
    print(f"verdicts: ok → {len(verdicts)} verdicts", file=stdout)
    _hold_record(host, production_dir, manifest)
    print("record: ok → run and judge verdicts match, packet is unrecorded", file=stdout)
    if options.dry_run:
        _summary(verdicts, manifest, proposed=True, stdout=stdout)
        return

    sitting = panel_claims.Sitting(
        sitting=str(uuid4()), kind=manifest.kind, sat_on=sat_on, packet_digest=manifest.digest, run_id=manifest.run_id,
        run_started_at=manifest.run_started_at, product_version=manifest.product_version, stack=manifest.stack,
        reader=manifest.reader, support_prompt=manifest.support_prompt, verdicts=verdicts,
    )
    recorded = _intake.write_and_check(
        host, production_dir, sitting, stdout, write=panel_claims.write_sitting, read=panel_claims.read_sitting,
        table="panel_claims", count=len(sitting.verdicts), label="verdicts",
    )
    _summary(recorded.verdicts, manifest, proposed=False, stdout=stdout)
