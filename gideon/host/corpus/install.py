"""Install corpus lockfiles through worker jobs and changed collection builds.

Fetch, verify, record, stage, ingest, overruled, and agreement lead to collections,
installed, clean, retain, and coverage.

A stage counts write is one transaction: an interrupt leaves either no rows or
the source's rows, which the next run compares.
"""

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from gideon.host import (
    agreement,
    backuplock,
    caselaw,
    fetch,
    models,
    overruled,
    owui,
    report,
    site,
    stack,
    staging,
    tls,
)
from gideon.host.corpus import artifacts, coverage, record, snapshots
from gideon.host.corpus.lockfile import (
    LABEL,
    Lockfile,
    SourcePin,
    check_courts,
    check_egress_hosts,
)
from gideon.host.corpus.sources import SOURCES, SourceDefinition, data_file
from gideon.host.courts import CourtMap
from gideon.host.index import build, buildreport, dense, generations, smoke
from gideon.host.index import record as indexrecord
from gideon.host.render.worker import (
    AGREEMENT_TABLE,
    CITE_FORMS,
    CITE_TYPES,
    NO_STATE_REASONS,
    OVERRULED_COURT,
    OVERRULED_SOURCE,
    PATTERN_SET_ID,
    PIPELINE_CHUNK_SIZES,
    PRECEDENTIAL_VALUES,
    QUALIFIERS,
    RESOLVE_DIR,
    SECTION_TYPES,
    SNAPSHOTS_ROOT,
    STAGE_TABLES,
    TEXT_SOURCES,
    TREATMENT_SIGNALS,
    TREATMENT_STATES,
    WORK_ROOT,
    WORKER_SERVICE_NAME,
)
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import LockingHost, PathLike, RealHost, WritableBytesHost

COMMAND_PATH = "corpus install"


class CorpusHost(WritableBytesHost, LockingHost, Protocol):
    """The host operations needed for a locked corpus install."""

    def listdir(self, path: PathLike) -> list[str]: ...

    def rmtree(self, path: PathLike) -> None: ...


def _retry_fix(fix: str) -> str:
    return snapshots.retry_fix(fix, command_path=COMMAND_PATH)


def _refuse(name: str, detail: str, fix: str) -> int:
    stage = StageResult(name, False, detail, fix)
    if name == "preconditions":
        print(report.stage_line(stage), file=sys.stderr)
    else:
        report.print_stage(stage)
    return 1


def _preconditions(
    args: argparse.Namespace,
    host: CorpusHost,
    rendered_dir: PathLike,
    checkout: Path,
    registry: Sequence[SourceDefinition],
    clock: Callable[[], datetime],
    site_path: PathLike,
) -> tuple[StageResult, Lockfile | None, CourtMap | None, tuple[dense.DenseInputs, ...], backuplock.Claim | None]:
    """Claim the corpus lock and validate the lockfile and generation build inputs."""

    label = args.label
    if LABEL.fullmatch(label) is None:
        return StageResult(
            "preconditions", False, f"lockfile label {label!r} has the wrong form",
            f"Use a label in the form corpus-YYYY-MM-DD, then run {report.command(COMMAND_PATH)} again.",
        ), None, None, (), None
    if host.geteuid() != 0:
        return StageResult(
            "preconditions", False, "root privileges are required",
            report.root_fix(COMMAND_PATH),
        ), None, None, (), None
    claim = backuplock.claim(
        host, command=report.command_name(COMMAND_PATH), now=clock(),
        lock=backuplock.CORPUS_LOCK,
    )
    if claim.refusal is not None:
        return StageResult(
            "preconditions", False, claim.refusal.detail, _retry_fix(claim.refusal.fix),
        ), None, None, (), None
    if not claim.taken:
        return StageResult(
            "preconditions", False, "a corpus command is already running in this process",
            f"Wait for it to finish, then run {report.command(COMMAND_PATH)} again.",
        ), None, None, (), None
    try:
        stage, lockfile, court_map, inputs_by_collection = _artifact_preconditions(
            host, rendered_dir, checkout, registry, label, site_path,
        )
    except BaseException:
        backuplock.release_claim(host, claim, lock=backuplock.CORPUS_LOCK)
        raise
    return stage, lockfile, court_map, inputs_by_collection, claim


def _build_refusal(problem: Problem) -> StageResult:
    """Refuse a shared build check, its fix naming this command once."""

    # The profile's refusal names no command; the other checks already name it.
    fix = problem.fix if report.command(COMMAND_PATH) in problem.fix else _retry_fix(problem.fix)
    return StageResult("preconditions", False, problem.problem, fix)


def _artifact_preconditions(
    host: CorpusHost,
    rendered_dir: PathLike,
    checkout: Path,
    registry: Sequence[SourceDefinition],
    label: str,
    site_path: PathLike,
) -> tuple[StageResult, Lockfile | None, CourtMap | None, tuple[dense.DenseInputs, ...]]:
    """Read the committed artifacts, corpus record, services, and embedding target."""

    loaded, issue = artifacts.load_artifacts(
        host, rendered_dir, checkout, registry, command_path=COMMAND_PATH,
    )
    if issue is not None:
        return issue, None, None, ()
    assert loaded is not None
    profile = build.selected_profile(host, checkout, site_path, COMMAND_PATH)
    if isinstance(profile, Problem):
        return _build_refusal(profile), None, None, ()
    lockfile = next((item for item in loaded.directory.lockfiles if item.label == label), None)
    if lockfile is None:
        labels = ", ".join(item.label for item in loaded.directory.lockfiles) or "none"
        return StageResult(
            "preconditions", False, f"lockfile label {label} is not committed",
            f"Use a committed label from corpus/lockfiles/: {labels}; then run "
            f"{report.command(COMMAND_PATH)} again.",
        ), None, None, ()
    problem = artifacts.line_problem(
        loaded.directory, lockfile, profile.corpus_line, command_path=COMMAND_PATH,
    )
    if problem is not None:
        return _build_refusal(problem), None, None, ()
    if lockfile.pipeline not in PIPELINE_CHUNK_SIZES:
        versions = ", ".join(sorted(PIPELINE_CHUNK_SIZES))
        return StageResult(
            "preconditions", False,
            f"lockfile {label} pipeline {lockfile.pipeline} is not registered",
            f"Use a registered pipeline ({versions}) from a new "
            f"{report.command('corpus cut')}, then run {report.command(COMMAND_PATH)} "
            "with its new label.",
        ), None, None, ()
    issue = artifacts.artifact_problem(
        check_courts(lockfile, loaded.court_map), label, command_path=COMMAND_PATH,
    )
    if issue is not None:
        return issue, None, None, ()
    issue = artifacts.artifact_problem(
        check_egress_hosts(lockfile, loaded.allowlist), label, command_path=COMMAND_PATH,
    )
    if issue is not None:
        return issue, None, None, ()
    row = record.read_cut(host, rendered_dir, label, command_path=COMMAND_PATH)
    if isinstance(row, Problem):
        return StageResult("preconditions", False, row.problem, row.fix), None, None, ()
    if row is not None and row.state == "superseded":
        newest = loaded.directory.newest_on(profile.corpus_line)
        assert newest is not None
        return StageResult(
            "preconditions", False, f"lockfile label {label} is superseded",
            f"Run {report.command(f'{COMMAND_PATH} {newest.label}')} instead.",
        ), None, None, ()
    base_text = ""
    if lockfile.base is not None:
        base_row = record.read_cut(host, rendered_dir, lockfile.base, command_path=COMMAND_PATH)
        if isinstance(base_row, Problem):
            return StageResult("preconditions", False, base_row.problem, base_row.fix), None, None, ()
        if base_row is None:
            # The record's base column is a foreign key, so a derived lockfile
            # follows its base onto a box, and the refusal comes before any fetch.
            return StageResult(
                "preconditions", False,
                f"base {lockfile.base} of lockfile {label} is not recorded on this box",
                f"Run {report.command(f'{COMMAND_PATH} {lockfile.base}')}, then run "
                f"{report.command(f'{COMMAND_PATH} {label}')} again.",
            ), None, None, ()
        base_text = f"; base {lockfile.base} {base_row.state}"
    problem = build.check_services(host, rendered_dir, f"{COMMAND_PATH} {label}")
    if problem is not None:
        return _build_refusal(problem), None, None, ()
    target = build.embed_target(host, checkout, site_path, COMMAND_PATH, profile=profile)
    if isinstance(target, Problem):
        return _build_refusal(target), None, None, ()
    inputs_by_collection: list[dense.DenseInputs] = []
    for collection in generations.COLLECTIONS:
        inputs = build.collection_inputs(loaded, lockfile, collection, registry, target, COMMAND_PATH)
        if isinstance(inputs, Problem):
            return _build_refusal(inputs), None, None, ()
        inputs_by_collection.append(inputs)
    snapshots_text = ", ".join(
        f"{name} {pin.snapshot_date}" for name, pin in lockfile.sources.items()
    )
    state = row.state if row is not None else "not yet recorded"
    return StageResult(
        "preconditions", True,
        f"{label}: {snapshots_text}; {state}{base_text}; embedding space {target.space_id}", "",
    ), lockfile, loaded.court_map, tuple(inputs_by_collection)


def _run_install_stages(
    host: CorpusHost,
    rendered_dir: PathLike,
    checkout: Path,
    snapshots_root: PathLike,
    work_root: PathLike,
    lockfile: Lockfile,
    court_map: CourtMap,
    inputs_by_collection: tuple[dense.DenseInputs, ...],
    chunk_guards: models.ChunkGuards,
    stage_clock: build.StageClock,
    *,
    site_path: PathLike,
    client_factory: Callable[..., owui.Client] | None,
) -> int:
    """Run the worker stages, changed generation builds, installed move, and cleanup."""

    stage_clock.stage = "fetch"
    fetched: dict[str, snapshots.FetchedSource] = {}
    for name, pin in lockfile.sources.items():
        if pin.captured:
            entry = pin.entries[0]
            companion = checkout / "corpus/lockfiles" / lockfile.label / f"{name}.{entry.path}"
            try:
                data = host.read_bytes(companion)
            except OSError as exc:
                return _refuse(
                    "fetch", f"{name}: committed copy {companion} is unreadable ({type(exc).__name__})",
                    _retry_fix("Restore the lockfile and its companion files from the release checkout."),
                )
            target = Path(snapshots_root) / fetch.snapshot_destination(name, pin.snapshot_date, entry.path)
            result = snapshots.seed_source(
                host, snapshots_root, name, pin.snapshot_date, entry.path, data,
                url=pin.base_url, now=stage_clock.clock(), command_path=COMMAND_PATH,
                other_bytes_fix=snapshots.refetch_fix(target, command_path=COMMAND_PATH),
            )
        else:
            base = (pin.mirror_url or pin.base_url).rstrip("/") + "/"
            result = snapshots.fetch_source(
                host, rendered_dir, snapshots_root, name, pin.snapshot_date,
                tuple((entry.path, base + entry.path) for entry in pin.entries),
                sleep=stage_clock.sleep, monotonic=stage_clock.monotonic, command_path=COMMAND_PATH,
            )
        if isinstance(result, Problem):
            return _refuse("fetch", f"{name}: {result.problem}", result.fix)
        fetched[name] = result
        report.print_stage(StageResult("fetch", True, f"{name}: {result.summary()}", ""))
    stage_clock.stage = "verify"
    verified_count = 0
    for name, pin in lockfile.sources.items():
        entries, issue = snapshots.verify(
            host, snapshots_root, name, pin.snapshot_date,
            tuple((entry.path, (entry.sha256, entry.size)) for entry in pin.entries),
            command_path=COMMAND_PATH,
            expected_paths={entry.path for entry in pin.entries},
            fetched_paths=fetched[name].deferred_paths,
            repin_fix=(
                f"Set mirror_url for {name} in corpus/lockfiles/{lockfile.label}.yaml "
                "to a source serving the pinned bytes, or make a new cut."
            ),
        )
        if issue is not None:
            return _refuse("verify", issue.detail, issue.fix)
        assert entries is not None
        verified_count += len(entries)
    report.print_stage(StageResult(
        "verify", True, f"{verified_count} files match fetch records and pinned sidecars", "",
    ))
    stage_clock.stage = "record"
    verified_at = stage_clock.clock()
    if verified_at.tzinfo is None:
        return _refuse("record", "install clock has no timezone",
                       f"Use a UTC clock, then run {report.command(COMMAND_PATH)} again.")
    fetched_at: dict[str, str] = {}
    for name, result in fetched.items():
        latest = result.latest_fetch()
        if latest is None:
            return _refuse(
                "record", f"source {name} has no fetch records",
                _retry_fix("Restore its snapshot files."),
            )
        fetched_at[name] = latest
    write_issue = record.write_install(
        host, rendered_dir, lockfile, fetched_at, verified_at.astimezone(UTC).isoformat(),
        command_path=COMMAND_PATH,
    )
    if write_issue is not None:
        return _refuse("record", write_issue.problem, write_issue.fix)
    row = record.read_cut(host, rendered_dir, lockfile.label, command_path=COMMAND_PATH)
    if isinstance(row, Problem):
        return _refuse("record", row.problem, row.fix)
    if row is None:
        return _refuse(
            "record", f"lockfile {lockfile.label} was not found after writing",
            _retry_fix(f"Inspect the record with {stack.logs_fix(rendered_dir, 'postgres')}."),
        )
    report.print_stage(StageResult("record", True, f"{row.label}: {row.state}", ""))
    installed = row.state == "installed"
    for name, run in (
        ("stage", lambda: _stage(host, rendered_dir, work_root, lockfile, stage_clock.sleep, stage_clock.monotonic)),
        ("ingest", lambda: _ingest(host, rendered_dir, work_root, lockfile, court_map, stage_clock.sleep, stage_clock.monotonic)),
        ("overruled", lambda: _overruled(host, rendered_dir, work_root, lockfile, stage_clock.sleep, stage_clock.monotonic)),
        ("agreement", lambda: _agreement(host, rendered_dir, work_root, lockfile, stage_clock.sleep, stage_clock.monotonic)),
    ):
        stage_clock.stage = name
        if installed:
            report.print_stage(StageResult(name, True, f"{lockfile.label} is installed; nothing to do", ""))
        else:
            code = run()
            if code:
                return code
    stage_clock.stage = "collections"
    names = _collections(
        host, rendered_dir, checkout, work_root, lockfile, inputs_by_collection, chunk_guards, stage_clock,
    )
    if isinstance(names, int):
        return names
    stage_clock.stage = "installed"
    rows = _installed(host, rendered_dir, lockfile, names, stage_clock.clock, installed=installed)
    if isinstance(rows, int):
        return rows
    stage_clock.stage = "clean"
    code = _clean(host, work_root, lockfile.label)
    if code:
        return code
    stage_clock.stage = "retain"
    code = _retain(host, rendered_dir, snapshots_root)
    if code:
        return code
    stage_clock.stage = "coverage"
    try:
        coverage_row = _coverage_stage(
            host, rendered_dir, checkout, site_path, lockfile.label, stage_clock.clock, stage_clock.sleep, client_factory,
        )
    except KeyboardInterrupt:
        coverage_row = StageResult(
            "coverage", False, f"interrupted; {lockfile.label} is installed", _coverage_fix(lockfile.label),
        )
    report.print_stage(coverage_row)
    built = [generation for generation in rows if generation.state == "built"]
    if built:
        print("A built generation serves nothing until it is promoted.")
        for generation in built:
            print(report.next_step(f"index promote {generation.gen_id}"))
    return int(not coverage_row.ok)


def _collections(
    host: CorpusHost, rendered_dir: PathLike, checkout: Path, work_root: PathLike, lockfile: Lockfile,
    inputs_by_collection: tuple[dense.DenseInputs, ...], chunk_guards: models.ChunkGuards,
    stage_clock: build.StageClock,
) -> tuple[str, ...] | int:
    """Report changed inputs, record each generation, and build or finish the changed ones."""

    counts = record.read_stage_counts(host, rendered_dir, lockfile.label, command_path=COMMAND_PATH)
    if isinstance(counts, Problem):
        return _refuse("collections", counts.problem, counts.fix)
    verdicts: list[tuple[dense.DenseInputs, bool, bool]] = []
    for inputs in inputs_by_collection:
        row = indexrecord.read_generation_by_inputs(
            host, rendered_dir, inputs.collection, inputs.inputs_hash, command_path=COMMAND_PATH,
        )
        if isinstance(row, Problem):
            return _refuse("collections", row.problem, row.fix)
        if row is not None and row.state == "retired":
            return _refuse(
                "collections", f"{row.gen_id}: generation is retired",
                "A retired generation is not rebuilt in place: make a new lockfile with "
                f"{report.command('corpus cut')} and build it with {report.command(COMMAND_PATH)}.",
            )
        needs_build = row is None or row.state in {"building", "failed"}
        # A built generation's stages after built leave no mark but the report row they end in;
        # a report written before the treatment stage existed carries no treatment object.
        unfinished = False
        report_only = False
        if row is not None and row.state == "built":
            newest = buildreport.read_report(host, rendered_dir, row.gen_id, command_path=COMMAND_PATH)
            if isinstance(newest, Problem):
                return _refuse("collections", newest.problem, newest.fix)
            unfinished = newest is None or newest.failed_stage is not None or newest.treatment is None
            if newest is not None:
                source = inputs.snapshot[:-staging.DATE_SUFFIX_LENGTH]
                accounted = newest.gates.get("accounted", {})
                missing_staged = any(
                    court in counts.get(source, {})
                    and (court not in accounted or accounted[court].staged is None)
                    for court in inputs.courts
                )
                report_only = missing_staged and not unfinished
                unfinished = unfinished or missing_staged
        verdict = "needs build" if needs_build else "unchanged"
        generation = inputs.name if row is None else f"{row.gen_id} {row.state}"
        if row is not None and row.failure_reason is not None:
            generation += f": {row.failure_reason}"
        if unfinished:
            generation += ", its report to re-gather" if report_only else ", its treatment and report to finish"
        report.print_stage(StageResult(
            "collections", True,
            f"{inputs.collection}: {verdict}; generation {generation}, inputs hash {inputs.inputs_hash}", "",
        ))
        verdicts.append((inputs, needs_build, unfinished))
    to_finish = sum(unfinished for _, _, unfinished in verdicts)
    report.print_stage(StageResult(
        "collections", True,
        f"{sum(needs_build for _, needs_build, _ in verdicts)} of {len(verdicts)} need a build"
        + (f", {to_finish} to finish" if to_finish else ""), "",
    ))
    names: list[str] = []
    for inputs, needs_build, unfinished in verdicts:
        if needs_build:
            stage_clock.stage = "smoke"
            evidence = smoke.smoke_evidence(host, rendered_dir, checkout, inputs, COMMAND_PATH)
            if isinstance(evidence, Problem):
                return _refuse("smoke", evidence.problem, evidence.fix)
            report.print_stage(StageResult("smoke", True, smoke.stage_detail(evidence), ""))
        stage_clock.stage = "generation"
        stage_clock.mark_start()
        outcome = indexrecord.write_building(host, rendered_dir, inputs, command_path=COMMAND_PATH)
        if isinstance(outcome, Problem):
            return _refuse("generation", outcome.problem, outcome.fix)
        report.print_stage(StageResult(
            "generation", True, f"{outcome.name}: {outcome.state}, {outcome.outcome}", "",
        ))
        names.append(outcome.name)
        if needs_build:
            result = build.build_generation(
                host, rendered_dir, replace(inputs, name=outcome.name), COMMAND_PATH,
                created=outcome.outcome == "created", stage_clock=stage_clock,
                treatment_snapshot=build.treatment_snapshot(lockfile), chunk_guards=chunk_guards,
                work_root=work_root,
            )
            if result:
                return result
        elif unfinished:
            result = build.finish_generation(
                host, rendered_dir, replace(inputs, name=outcome.name), COMMAND_PATH,
                stage_clock=stage_clock,
                treatment_snapshot=build.treatment_snapshot(lockfile), work_root=work_root,
            )
            if result:
                return result
    return tuple(names)


def _installed(
    host: CorpusHost, rendered_dir: PathLike, lockfile: Lockfile,
    names: tuple[str, ...], clock: Callable[[], datetime], *, installed: bool = False,
) -> tuple[indexrecord.GenerationRow, ...] | int:
    """Require finished generations, then record the installed label and superseded rows."""

    rows: list[indexrecord.GenerationRow] = []
    for name in names:
        row = indexrecord.read_generation(host, rendered_dir, name, command_path=COMMAND_PATH)
        if isinstance(row, Problem):
            return _refuse("installed", row.problem, row.fix)
        if row is None or row.state not in {"built", "live"}:
            state = "missing" if row is None else row.state
            return _refuse(
                "installed", f"generation {name} is {state}",
                f"Run {report.command(COMMAND_PATH)} again.",
            )
        rows.append(row)
    installed_at = clock()
    if installed_at.tzinfo is None:
        return _refuse("installed", "install clock has no timezone",
                       f"Use a UTC clock, then run {report.command(COMMAND_PATH)} again.")
    outcome = record.write_installed(
        host, rendered_dir, lockfile.label, installed_at.astimezone(UTC).isoformat(),
        command_path=COMMAND_PATH,
    )
    if isinstance(outcome, Problem):
        return _refuse("installed", outcome.problem, outcome.fix)
    detail = "installed (kept)" if installed else f"installed at {outcome.installed_at}"
    superseded = f"superseded {', '.join(outcome.superseded)}" if outcome.superseded else "none superseded"
    report.print_stage(StageResult("installed", True, f"{outcome.label}: {detail}; {superseded}", ""))
    return tuple(rows)


def _clean(host: CorpusHost, work_root: PathLike, label: str) -> int:
    """Remove a label's whole work directory, including an interrupted removal."""

    directory = Path(work_root) / label
    try:
        names = host.listdir(work_root)
    except OSError as exc:
        return _refuse(
            "clean", f"work root {work_root} could not be listed ({type(exc).__name__})",
            _retry_fix(f"Restore access to {work_root}."),
        )
    if label not in names:
        report.print_stage(StageResult("clean", True, f"{directory} is absent; nothing removed", ""))
        return 0
    try:
        host.rmtree(directory)
    except OSError as exc:
        return _refuse(
            "clean", f"could not remove {directory} ({type(exc).__name__})",
            _retry_fix(f"Restore access to {directory}."),
        )
    report.print_stage(StageResult("clean", True, f"removed {directory}", ""))
    return 0


def _stage(
    host: CorpusHost, rendered_dir: PathLike, work_root: PathLike,
    lockfile: Lockfile, sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> int:
    """Keep matching work, or defer and wait for each source carrying courts."""

    for name, pin in lockfile.sources.items():
        if pin.courts is None:
            continue
        snapshot = f"{name}-{pin.snapshot_date}"
        entries = {entry.path: entry for entry in pin.entries}
        inputs: dict[str, dict[str, str]] = {}
        for table in STAGE_TABLES:
            path = data_file(table, pin.snapshot_date)
            entry = entries.get(path)
            if entry is None:
                return _refuse(
                    "stage", f"{name}: pinned stage input {path} is missing",
                    f"Run {report.command('corpus cut')} to pin {path}, then run "
                    f"{report.command(COMMAND_PATH)} with the new label.",
                )
            inputs[table] = {"path": path, "sha256": entry.sha256}
        courts = list(pin.courts)
        existing = staging.read_record(
            host, lockfile.label, name, work_root=work_root, command_path=COMMAND_PATH,
            rendered_dir=rendered_dir,
        )
        if isinstance(existing, Problem):
            return _refuse("stage", f"{name}: {existing.problem}", existing.fix)
        if existing is not None:
            if not _stage_matches(existing, snapshot, courts, inputs):
                return _refuse("stage", f"{name}: stage record disagrees with the lockfile",
                               _stage_removal_fix(lockfile.label, name, work_root))
            written = record.write_stage_counts(
                host, rendered_dir, lockfile.label, name, existing, command_path=COMMAND_PATH,
            )
            if isinstance(written, Problem):
                return _refuse("stage", f"{name}: {written.problem}", written.fix)
            _court_stage_rows(existing)
            detail = "counts already recorded" if written == 0 else "counts recorded"
            report.print_stage(StageResult("stage", True, f"{name}: complete; nothing deferred; {detail}", ""))
            continue
        job = staging.defer_stage(
            host, rendered_dir, label=lockfile.label, snapshot=snapshot,
            courts=courts, inputs=inputs, command_path=COMMAND_PATH,
        )
        if isinstance(job, Problem):
            return _refuse("stage", f"{name}: {job.problem}", job.fix)
        heartbeat_at = monotonic()
        started = heartbeat_at
        while True:
            outcome = staging.read_stage(
                host, rendered_dir, job, label=lockfile.label, snapshot=snapshot,
                work_root=work_root, command_path=COMMAND_PATH,
            )
            if isinstance(outcome, Problem):
                return _refuse("stage", f"{name}: {outcome.problem}", outcome.fix)
            if outcome.failure is not None:
                return _refuse("stage", f"{name}: {outcome.failure.problem}", outcome.failure.fix)
            if outcome.record is not None:
                if not _stage_matches(outcome.record, snapshot, courts, inputs):
                    return _refuse("stage", f"{name}: stage record disagrees with the lockfile",
                                   _stage_removal_fix(lockfile.label, name, work_root))
                written = record.write_stage_counts(
                    host, rendered_dir, lockfile.label, name, outcome.record, command_path=COMMAND_PATH,
                )
                if isinstance(written, Problem):
                    return _refuse("stage", f"{name}: {written.problem}", written.fix)
                _court_stage_rows(outcome.record)
                read_count = sum(outcome.record.records.values())
                detail = "counts already recorded" if written == 0 else "counts recorded"
                report.print_stage(StageResult(
                    "stage", True,
                    f"{name}: {len(courts)} courts staged, {read_count} records read, "
                    f"{round(outcome.record.seconds)} seconds; {detail}", "",
                ))
                break
            now = monotonic()
            if now - heartbeat_at >= snapshots.HEARTBEAT_SECONDS:
                report.print_stage(StageResult(
                    "stage", True, f"{name}: staging, {round(now - started)} seconds", "",
                ))
                heartbeat_at = now
            sleep(1.0)
    return 0


def _stage_matches(
    record: staging.StageRecord, snapshot: str, courts: list[str],
    inputs: dict[str, dict[str, str]],
) -> bool:
    return (
        record.snapshot == snapshot and record.courts == courts
        and all(
            record.inputs[table]["path"] == inputs[table]["path"]
            and record.inputs[table]["sha256"] == inputs[table]["sha256"]
            for table in STAGE_TABLES
        )
    )


def _stage_removal_fix(label: str, source: str, work_root: PathLike) -> str:
    directory = staging.work_directory(label, source, work_root=work_root)
    return f"Remove {directory}, then run {report.command(COMMAND_PATH)} again."


def _court_stage_rows(record: staging.StageRecord) -> None:
    for court in record.courts:
        counts = record.counts[court]
        report.print_stage(StageResult(
            "stage", True,
            f"{court}: dockets {counts['dockets']}, "
            f"opinion-clusters {counts['opinion-clusters']}, "
            f"citations {counts['citations']}, opinions {counts['opinions']}", "",
        ))


def _percent(part: int, whole: int) -> int:
    return round(100 * part / whole) if whole else 0


def _token_figure(value: int | float | None) -> str:
    return "-" if value is None else f"{value:g}"


def _map_input(pin: SourcePin) -> dict[str, str] | None:
    """Ingest and agreement share the pinned map so both read the same snapshot."""

    path = data_file(AGREEMENT_TABLE, pin.snapshot_date)
    entry = next((item for item in pin.entries if item.path == path), None)
    return None if entry is None else {"path": path, "sha256": entry.sha256}


def _ingest(
    host: CorpusHost, rendered_dir: PathLike, work_root: PathLike,
    lockfile: Lockfile, court_map: CourtMap, sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> int:
    """Defer every court, wait for the jobs, and compare their recorded counts."""

    started = heartbeat_at = monotonic()
    courts: list[tuple[str, str, str, int]] = []
    pending: dict[int, tuple[str, str, str]] = {}
    for name, pin in lockfile.sources.items():
        if pin.courts is None:
            continue
        stage_record = staging.read_record(
            host, lockfile.label, name, work_root=work_root, command_path=COMMAND_PATH,
            rendered_dir=rendered_dir,
        )
        if isinstance(stage_record, Problem):
            return _refuse("ingest", f"{name}: {stage_record.problem}", stage_record.fix)
        if stage_record is None:
            return _refuse(
                "ingest", f"{name}: stage record is missing",
                _stage_removal_fix(lockfile.label, name, work_root),
            )
        if stage_record.courts != list(pin.courts):
            return _refuse("ingest", f"{name}: stage record disagrees with the lockfile",
                           _stage_removal_fix(lockfile.label, name, work_root))
        geography = caselaw.court_geography(court_map, pin.courts)
        if isinstance(geography, Problem):
            return _refuse("ingest", f"{name}: {geography.problem}", geography.fix)
        snapshot = f"{name}-{pin.snapshot_date}"
        map_input = _map_input(pin)
        problem = caselaw.map_input_problem(pin.courts, snapshot, map_input, COMMAND_PATH)
        if problem is not None:
            return _refuse("ingest", f"{name}: {problem.problem}", problem.fix)
        for court in pin.courts:
            job = caselaw.defer_caselaw(
                host, rendered_dir, label=lockfile.label, snapshot=snapshot,
                court=court, courts=geography, pipeline=lockfile.pipeline, map_input=map_input,
                command_path=COMMAND_PATH,
            )
            if isinstance(job, Problem):
                return _refuse("ingest", f"{court}: {job.problem}", job.fix)
            courts.append((name, pin.snapshot_date, court, stage_record.counts[court]["opinions"]))
            pending[job] = (name, pin.snapshot_date, court)

    while pending:
        for job, (source, snapshot_date, court) in tuple(pending.items()):
            outcome = caselaw.read_caselaw(
                host, rendered_dir, job, label=lockfile.label,
                snapshot=f"{source}-{snapshot_date}", court=court,
                work_root=work_root, command_path=COMMAND_PATH,
            )
            if isinstance(outcome, Problem):
                return _refuse("ingest", f"{court}: {outcome.problem}", outcome.fix)
            if outcome.failure is not None:
                return _refuse("ingest", f"{court}: {outcome.failure.problem}", outcome.failure.fix)
            if outcome.done:
                del pending[job]
        if not pending:
            break
        sleep(1.0)
        now = monotonic()
        if now - heartbeat_at >= snapshots.HEARTBEAT_SECONDS:
            report.print_stage(StageResult(
                "ingest", True,
                f"caselaw: ingesting, {len(courts)} courts, {round(now - started)} seconds", "",
            ))
            heartbeat_at = now

    total = ready = failed = 0
    for source, snapshot_date, court, expected in courts:
        counts = caselaw.read_counts(
            host, rendered_dir, source=source, snapshot_date=snapshot_date,
            court=court, command_path=COMMAND_PATH,
        )
        if isinstance(counts, Problem):
            return _refuse("ingest", f"{court}: {counts.problem}", counts.fix)
        detail = (
            f"{court}: {counts.opinions} opinions; ready {counts.by_status.get('ready', 0)}, "
            f"failed {counts.by_status.get('failed', 0)} ("
            + ", ".join(
                f"{reason} {counts.by_failure_reason.get(reason, 0)}"
                for reason in ("no-text", "unparseable", "empty", "illegible", "interrupted")
            ) + "); "
            + ", ".join(
                f"{source_name} {counts.by_text_source.get(source_name, 0)}"
                for source_name in TEXT_SOURCES
            ) + "; "
            + ", ".join(
                f"{value} {counts.by_precedential.get(value, 0)}"
                for value in PRECEDENTIAL_VALUES
            )
        )
        report.print_stage(StageResult("ingest", True, detail, ""))
        if counts.opinions < expected:
            return _refuse(
                "ingest", f"{court}: {counts.opinions} opinions recorded; {expected} staged",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again.",
            )
        section_counts = caselaw.read_section_counts(
            host, rendered_dir, source=source, snapshot_date=snapshot_date,
            court=court, pipeline=lockfile.pipeline, command_path=COMMAND_PATH,
        )
        if isinstance(section_counts, Problem):
            return _refuse("ingest", f"{court}: {section_counts.problem}", section_counts.fix)
        if section_counts.sectioned < section_counts.ready:
            return _refuse(
                "ingest",
                f"{court}: {section_counts.sectioned} of {section_counts.ready} ready documents have sections under {lockfile.pipeline}",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again.",
            )
        total_chars = sum(section_counts.chars_by_type.values())
        section_detail = ", ".join(
            f"{section_type} "
            f"{_percent(section_counts.chars_by_type.get(section_type, 0), total_chars)} % "
            f"({section_counts.sections_by_type.get(section_type, 0)})"
            for section_type in SECTION_TYPES
        )
        report.print_stage(StageResult(
            "ingest", True,
            f"{court} sections: {section_counts.sectioned} of {section_counts.ready} "
            f"ready documents have sections under {lockfile.pipeline}; {section_detail}", "",
        ))
        anchor_counts = caselaw.read_anchor_counts(
            host, rendered_dir, source=source, snapshot_date=snapshot_date,
            court=court, pipeline=lockfile.pipeline, command_path=COMMAND_PATH,
        )
        if isinstance(anchor_counts, Problem):
            return _refuse("ingest", f"{court}: {anchor_counts.problem}", anchor_counts.fix)
        if anchor_counts.anchored < anchor_counts.ready:
            return _refuse(
                "ingest",
                f"{court}: {anchor_counts.anchored} of {anchor_counts.ready} ready documents anchored",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again.",
            )
        anchor_detail = "; ".join(
            f"{source_name} {coverage.documents} documents, "
            f"{_percent(coverage.with_anchors, coverage.documents)} % with a page, "
            f"{_percent(coverage.anchored_chars, coverage.chars)} % of characters"
            for source_name in TEXT_SOURCES
            if (coverage := anchor_counts.by_text_source.get(source_name)) is not None
        )
        report.print_stage(StageResult(
            "ingest", True,
            f"{court} anchors: {anchor_counts.anchored} of {anchor_counts.ready} "
            f"ready documents anchored" + (f"; {anchor_detail}" if anchor_detail else ""), "",
        ))
        citation_counts = caselaw.read_citation_counts(
            host, rendered_dir, source=source, snapshot_date=snapshot_date,
            court=court, pipeline=lockfile.pipeline, command_path=COMMAND_PATH,
        )
        if isinstance(citation_counts, Problem):
            return _refuse("ingest", f"{court}: {citation_counts.problem}", citation_counts.fix)
        if citation_counts.cited < citation_counts.ready:
            return _refuse(
                "ingest",
                f"{court}: {citation_counts.cited} of {citation_counts.ready} ready documents have citations parsed",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again.",
            )
        edge_rate = citation_counts.edges / citation_counts.ready if citation_counts.ready else 0
        resolved_share = round(100 * citation_counts.case_resolved / citation_counts.case_rows) if citation_counts.case_rows else 0
        case_forms = ", ".join(
            f"{form} {citation_counts.by_form.get(form, 0)}" for form in CITE_FORMS
        )
        other_types = ", ".join(
            f"{kind} {citation_counts.by_type.get(kind, 0)}"
            for kind in CITE_TYPES if kind != "case_cite"
        )
        report.print_stage(StageResult(
            "ingest", True,
            f"{court} citations: {citation_counts.cited} of {citation_counts.ready} "
            f"ready documents; {citation_counts.edges} edges, {edge_rate:.1f} per document; "
            f"case_cite {citation_counts.case_rows} ({resolved_share} % resolved; {case_forms}); "
            f"{other_types}", "",
        ))
        treatment_counts = caselaw.read_treatment_counts(
            host, rendered_dir, source=source, snapshot_date=snapshot_date,
            court=court, pipeline=lockfile.pipeline, command_path=COMMAND_PATH,
        )
        if isinstance(treatment_counts, Problem):
            return _refuse("ingest", f"{court}: {treatment_counts.problem}", treatment_counts.fix)
        if treatment_counts.treated < treatment_counts.ready:
            return _refuse(
                "ingest",
                f"{court}: {treatment_counts.treated} of {treatment_counts.ready} ready documents treated under {PATTERN_SET_ID}",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again.",
            )
        treatment_detail = "; ".join((
            ", ".join(
                f"{signal} {treatment_counts.by_signal.get(signal, 0)}"
                for signal in TREATMENT_SIGNALS
            ),
            ", ".join(
                f"{outcome} {treatment_counts.by_outcome.get(outcome, 0)}"
                for outcome in (*TREATMENT_STATES, *NO_STATE_REASONS)
            ),
            ", ".join(
                f"{qualifier} {treatment_counts.by_qualifier.get(qualifier, 0)}"
                for qualifier in QUALIFIERS
            ),
        ))
        report.print_stage(StageResult(
            "ingest", True,
            f"{court} treatment: {treatment_counts.treated} of {treatment_counts.ready} "
            f"ready documents under {PATTERN_SET_ID}; "
            f"{treatment_counts.signalled} signalled edges; {treatment_detail}", "",
        ))
        chunk_counts = caselaw.read_chunk_counts(
            host, rendered_dir, source=source, snapshot_date=snapshot_date,
            court=court, pipeline=lockfile.pipeline, command_path=COMMAND_PATH,
        )
        if isinstance(chunk_counts, Problem):
            return _refuse("ingest", f"{court}: {chunk_counts.problem}", chunk_counts.fix)
        if chunk_counts.chunked < chunk_counts.ready:
            return _refuse(
                "ingest",
                f"{court}: {chunk_counts.chunked} of {chunk_counts.ready} ready documents have chunks under {lockfile.pipeline}",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again.",
            )
        if chunk_counts.over_maximum:
            return _refuse(
                "ingest",
                f"{court}: {chunk_counts.over_maximum} chunks exceed pipeline {lockfile.pipeline}'s maximum",
                f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run "
                f"{report.command(COMMAND_PATH)} again after the fix.",
            )
        target, maximum, _minimum = PIPELINE_CHUNK_SIZES[lockfile.pipeline]
        per_document = chunk_counts.chunks / chunk_counts.ready if chunk_counts.ready else 0
        chunk_detail = ", ".join(
            f"{section_type} {chunk_counts.by_section_type.get(section_type, 0)}"
            for section_type in SECTION_TYPES
        )
        report.print_stage(StageResult(
            "ingest", True,
            f"{court} chunks: {chunk_counts.chunked} of {chunk_counts.ready} ready documents "
            f"under {lockfile.pipeline}; {chunk_counts.chunks} chunks, "
            f"{per_document:.1f} per document; tokens minimum "
            f"{_token_figure(chunk_counts.token_minimum)}, median "
            f"{_token_figure(chunk_counts.token_median)}, p95 "
            f"{_token_figure(chunk_counts.token_p95)}, maximum "
            f"{_token_figure(chunk_counts.token_maximum)} "
            f"(target {target}, maximum {maximum}); "
            f"over maximum {chunk_counts.over_maximum}, "
            f"under minimum {chunk_counts.under_minimum}; {chunk_detail}", "",
        ))
        total += counts.opinions
        ready += counts.by_status.get("ready", 0)
        failed += counts.by_status.get("failed", 0)
    report.print_stage(StageResult(
        "ingest", True,
        f"caselaw: {len(courts)} courts, {total} opinions, {ready} ready, "
        f"{failed} failed, {round(monotonic() - started)} seconds", "",
    ))
    return 0


def _overruled(
    host: CorpusHost, rendered_dir: PathLike, work_root: PathLike,
    lockfile: Lockfile, sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> int:
    """Replay the captured list job and report its recorded resolution counts."""

    pin = lockfile.sources.get(OVERRULED_SOURCE)
    if pin is None:
        return 0
    caselaw_pin = next(((name, item) for name, item in lockfile.sources.items() if item.courts is not None), None)
    if caselaw_pin is None or OVERRULED_COURT not in (caselaw_pin[1].courts or ()):
        return _refuse(
            "overruled", "the known-overruled list is Supreme Court only and "
            f"{OVERRULED_COURT} is not among the lockfile's courts",
            f"Run {report.command(f'corpus cut --base {lockfile.label} --add-courts {OVERRULED_COURT}')}, "
            f"then run {report.command(COMMAND_PATH)} with the new label.",
        )
    name, case_pin = caselaw_pin
    caselaw_snapshot = f"{name}-{case_pin.snapshot_date}"
    stage_record = staging.read_record(
        host, lockfile.label, name, work_root=work_root, command_path=COMMAND_PATH,
        rendered_dir=rendered_dir,
    )
    if isinstance(stage_record, Problem):
        return _refuse("overruled", f"{name}: {stage_record.problem}", stage_record.fix)
    if stage_record is None:
        return _refuse(
            "overruled", f"{name}: stage record is missing",
            _stage_removal_fix(lockfile.label, name, work_root),
        )
    if stage_record.courts != list(case_pin.courts or ()) or stage_record.snapshot != caselaw_snapshot:
        return _refuse(
            "overruled", f"{name}: stage record disagrees with the lockfile",
            _stage_removal_fix(lockfile.label, name, work_root),
        )
    started = heartbeat_at = monotonic()
    snapshot = f"{OVERRULED_SOURCE}-{pin.snapshot_date}"
    entry = pin.entries[0]
    job = overruled.defer_overruled(
        host, rendered_dir, label=lockfile.label, snapshot=snapshot,
        caselaw_snapshot=caselaw_snapshot, court=OVERRULED_COURT,
        input={"path": entry.path, "sha256": entry.sha256}, command_path=COMMAND_PATH,
    )
    if isinstance(job, Problem):
        return _refuse("overruled", f"{OVERRULED_SOURCE}: {job.problem}", job.fix)
    while True:
        outcome = overruled.read_overruled(
            host, rendered_dir, job, label=lockfile.label, snapshot=snapshot,
            work_root=work_root, command_path=COMMAND_PATH,
        )
        if isinstance(outcome, Problem):
            return _refuse("overruled", f"{OVERRULED_SOURCE}: {outcome.problem}", outcome.fix)
        if outcome.failure is not None:
            return _refuse("overruled", f"{OVERRULED_SOURCE}: {outcome.failure.problem}", outcome.failure.fix)
        if outcome.done:
            break
        sleep(1.0)
        now = monotonic()
        if now - heartbeat_at >= snapshots.HEARTBEAT_SECONDS:
            report.print_stage(StageResult(
                "overruled", True, f"{OVERRULED_SOURCE}: resolving, {round(now - started)} seconds", "",
            ))
            heartbeat_at = now
    counts = overruled.read_overruled_counts(
        host, rendered_dir, source=OVERRULED_SOURCE, snapshot_date=pin.snapshot_date,
        caselaw_source=name, caselaw_snapshot_date=case_pin.snapshot_date,
        court=OVERRULED_COURT, command_path=COMMAND_PATH,
    )
    if isinstance(counts, Problem):
        return _refuse("overruled", f"{OVERRULED_SOURCE}: {counts.problem}", counts.fix)
    if counts.rows == 0:
        return _refuse(
            "overruled", f"{OVERRULED_SOURCE}: job succeeded but the record holds zero rows",
            _retry_fix(f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}."),
        )
    ruled, ruling = counts.overruled, counts.overruling
    cite, named = ruled.get("cite", 0), ruled.get("name", 0)
    ambiguous, absent = ruled.get("ambiguous", 0), ruled.get("absent", 0)
    ruling_cite, docket = ruling.get("cite", 0), ruling.get("docket", 0)
    unresolved = ruling.get("ambiguous", 0) + ruling.get("absent", 0)
    report.print_stage(StageResult(
        "overruled", True,
        f"{OVERRULED_SOURCE}: {counts.list_rows} table rows, {counts.rows} listed decisions; "
        f"overruled resolved {cite + named} (cite {cite}, name {named}), "
        f"unresolved {ambiguous + absent} (ambiguous {ambiguous}, absent {absent}); "
        f"overruling resolved {ruling_cite + docket} (cite {ruling_cite}, docket {docket}), "
        f"unresolved {unresolved}", "",
    ))
    report.print_stage(StageResult(
        "overruled", True,
        f"{OVERRULED_SOURCE}: {counts.rows} rows over {counts.clusters} clusters, "
        f"{round(monotonic() - started)} seconds", "",
    ))
    return 0


def _agreement(
    host: CorpusHost, rendered_dir: PathLike, work_root: PathLike,
    lockfile: Lockfile, sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> int:
    """Defer all court comparisons, wait once, and report their figures."""

    started = heartbeat_at = monotonic()
    courts: list[tuple[str, int]] = []
    pending: dict[int, tuple[str, str]] = {}
    records: dict[int, agreement.AgreementRecord] = {}
    for name, pin in lockfile.sources.items():
        if pin.courts is None:
            continue
        stage_record = staging.read_record(
            host, lockfile.label, name, work_root=work_root, command_path=COMMAND_PATH,
            rendered_dir=rendered_dir,
        )
        if isinstance(stage_record, Problem):
            return _refuse("agreement", f"{name}: {stage_record.problem}", stage_record.fix)
        if stage_record is None:
            return _refuse(
                "agreement", f"{name}: stage record is missing",
                _stage_removal_fix(lockfile.label, name, work_root),
            )
        if stage_record.courts != list(pin.courts):
            return _refuse(
                "agreement", f"{name}: stage record disagrees with the lockfile",
                _stage_removal_fix(lockfile.label, name, work_root),
            )
        map_input = _map_input(pin)
        if map_input is None:
            path = data_file(AGREEMENT_TABLE, pin.snapshot_date)
            return _refuse(
                "agreement", f"{name}: pinned agreement input {path} is missing",
                caselaw.map_pin_fix(path, COMMAND_PATH),
            )
        snapshot = f"{name}-{pin.snapshot_date}"
        for court in pin.courts:
            job = agreement.defer_agreement(
                host, rendered_dir, label=lockfile.label, snapshot=snapshot,
                court=court, input=map_input,
                pipeline=lockfile.pipeline, command_path=COMMAND_PATH,
            )
            if isinstance(job, Problem):
                return _refuse("agreement", f"{court}: {job.problem}", job.fix)
            courts.append((court, job))
            pending[job] = (snapshot, court)

    while pending:
        for job, (snapshot, court) in tuple(pending.items()):
            outcome = agreement.read_agreement(
                host, rendered_dir, job, label=lockfile.label, snapshot=snapshot,
                court=court, work_root=work_root, command_path=COMMAND_PATH,
            )
            if isinstance(outcome, Problem):
                return _refuse("agreement", f"{court}: {outcome.problem}", outcome.fix)
            if outcome.failure is not None:
                return _refuse("agreement", f"{court}: {outcome.failure.problem}", outcome.failure.fix)
            if outcome.done:
                assert outcome.record is not None
                records[job] = outcome.record
                del pending[job]
        if not pending:
            break
        sleep(1.0)
        now = monotonic()
        if now - heartbeat_at >= snapshots.HEARTBEAT_SECONDS:
            report.print_stage(StageResult(
                "agreement", True,
                f"caselaw: measuring, {len(courts)} courts, {round(now - started)} seconds", "",
            ))
            heartbeat_at = now

    for court, job in courts:
        figure = records[job]
        report.print_stage(StageResult(
            "agreement", True,
            f"{court} agreement: {figure.documents} documents under {lockfile.pipeline}; "
            f"{figure.gideon_pairs} GIDEON pairs, {figure.map_pairs} map pairs, "
            f"{figure.map_outside} map rows beyond the label; agreed {figure.agreed} "
            f"({figure.gideon_share()} % of GIDEON's, {figure.map_share()} % of the map's); "
            f"picked {figure.map_picked}; "
            f"map-only {figure.map_only_seen} seen unresolved, {figure.map_only_missed} missed", "",
        ))
    report.print_stage(StageResult(
        "agreement", True,
        f"caselaw: {len(courts)} courts measured, {round(monotonic() - started)} seconds", "",
    ))
    return 0


def _retain(host: CorpusHost, rendered_dir: PathLike, snapshots_root: PathLike) -> int:
    rows = record.read_lockfiles(host, rendered_dir, command_path=COMMAND_PATH)
    if isinstance(rows, Problem):
        return _refuse("retain", rows.problem, rows.fix)
    previous: record.CutRow | None = None
    latest: datetime | None = None
    for row in rows:
        if row.state != "superseded" or row.installed_at is None:
            continue
        try:
            installed_at = datetime.fromisoformat(row.installed_at.replace("Z", "+00:00"))
        except ValueError:
            return _refuse(
                "retain", f"lockfile {row.label} has an invalid installed_at",
                _retry_fix(f"Inspect the record with {stack.logs_fix(rendered_dir, 'postgres')}."),
            )
        if installed_at.tzinfo is None:
            return _refuse(
                "retain", f"lockfile {row.label} has an installed_at without a timezone",
                _retry_fix(f"Inspect the record with {stack.logs_fix(rendered_dir, 'postgres')}."),
            )
        if latest is None or installed_at > latest:
            latest, previous = installed_at, row

    live = {"cut", "installing", "installed"}
    kept_labels = tuple(sorted(
        row.label for row in rows if row.state in live or row == previous
    ))
    bindings: dict[str, list[record.CutRow]] = {}
    for row in rows:
        for binding in row.sources:
            name = f"{binding.source}-{binding.snapshot_date}"
            bindings.setdefault(name, []).append(row)
    try:
        names = host.listdir(snapshots_root)
    except OSError as exc:
        return _refuse(
            "retain", f"snapshots root {snapshots_root} could not be listed ({type(exc).__name__})",
            f"Run {report.command('host provision')}, then run {report.command(COMMAND_PATH)} again.",
        )
    kept = removed = unpinned = 0
    for name in sorted(names):
        if name == RESOLVE_DIR:
            continue
        pinned = bindings.get(name)
        if pinned is None:
            unpinned += 1
        elif any(row.state in live or row == previous for row in pinned):
            kept += 1
        else:
            directory = Path(snapshots_root) / name
            try:
                host.rmtree(directory)
            except OSError as exc:
                return _refuse(
                    "retain", f"could not remove {directory} ({type(exc).__name__})",
                    _retry_fix(f"Restore access to {directory}."),
                )
            removed += 1
            report.print_stage(StageResult("retain", True, f"removed {directory}", ""))
    labels = ", ".join(kept_labels) or "none"
    report.print_stage(StageResult(
        "retain", True,
        f"{kept} kept ({labels}), {removed} removed, {unpinned} unpinned", "",
    ))
    return 0


def _coverage_fix(label: str, repair: str = "") -> str:
    apply_command = report.command("apply")
    if apply_command not in repair:
        repair = f"{repair} Run {apply_command} to write and verify Legal's description.".lstrip()
    return (
        f"{repair} "
        f"Running {report.command(f'{COMMAND_PATH} {label}')} again also writes it "
        "after re-reading every pinned file."
    )


def _coverage_removals(detail: str, removed_models: tuple[str, ...]) -> str:
    if removed_models:
        return f"{detail}; removed models: {', '.join(removed_models)}"
    return detail


def _coverage_refusal(
    label: str, problem: Problem, *, state: owui.ModelWriteState = owui.ModelWriteState.NOT_WRITTEN,
    removed_models: tuple[str, ...] = (), description: str = "the coverage line",
) -> StageResult:
    if state is owui.ModelWriteState.WRITTEN:
        status = f"{description.capitalize()} was written and the live listing was not refreshed"
    elif state is owui.ModelWriteState.UNCONFIRMED:
        status = f"{label} is installed and the stage could not confirm whether {description} was written"
    else:
        status = f"{label} is installed and Legal's description was not written"
    detail = _coverage_removals(f"{status}. {problem.problem}", removed_models)
    fix = _coverage_fix(label)
    if problem.fix and problem.fix != fix:
        fix = _coverage_fix(label, problem.fix)
    return StageResult("coverage", False, detail, fix)


def _coverage_manifest(host: CorpusHost, path: Path) -> Mapping[str, object] | Problem | None:
    try:
        manifest = owui.load_manifest(host, path)
        return manifest if owui.has_legal_record(manifest) else None
    except ValueError as exc:
        return Problem(str(exc), "")
    except owui.OwuiError as exc:
        return Problem(exc.problem, exc.fix)


def _coverage_input_problem(errors: Sequence[site.SiteError | models.ModelsLockError]) -> Problem:
    return Problem(
        "; ".join(error.problem for error in errors),
        " ".join(dict.fromkeys(error.fix for error in errors)),
    )


def _coverage_stage(
    host: CorpusHost,
    rendered_dir: PathLike,
    checkout: Path,
    site_path: PathLike,
    label: str,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    client_factory: Callable[..., owui.Client] | None,
) -> StageResult:
    manifest_path = Path(rendered_dir) / "open-webui/manifest.yaml"
    no_legal = StageResult("coverage", True, "this host has no Legal record; nothing was written", "")
    manifest = _coverage_manifest(host, manifest_path)
    if isinstance(manifest, Problem):
        return _coverage_refusal(label, manifest)
    if manifest is None:
        return no_legal

    model_lock = backuplock.MODEL_RECORDS_LOCK
    try:
        outcome = backuplock.take_with_wait(
            host, command=report.command_name(f"{COMMAND_PATH} {label}"),
            now=clock(), lock=model_lock, sleep=sleep,
        )
    except OSError as exc:
        return _coverage_refusal(label, Problem(
            f"the {model_lock.noun} lock could not be taken: {exc}",
            f"Repair access to the {model_lock.noun} lock.",
        ))
    if outcome.problem is not None:
        return _coverage_refusal(label, Problem(outcome.problem.problem, "Wait for the lock holder to finish."))

    try:
        manifest = _coverage_manifest(host, manifest_path)
        if isinstance(manifest, Problem):
            return _coverage_refusal(label, manifest)
        if manifest is None:
            return no_legal

        loaded_site = site.load_site(Path(site_path), host=host)
        if loaded_site.errors:
            return _coverage_refusal(label, _coverage_input_problem(loaded_site.errors))
        assert loaded_site.config is not None
        config = loaded_site.config
        loaded_models = models.load_models_lock(checkout / "models.lock", host=host)
        if loaded_models.errors:
            return _coverage_refusal(label, _coverage_input_problem(loaded_models.errors))
        assert loaded_models.lock is not None
        profile = models.select_profile(loaded_models.lock, config.hardware_profile)
        if isinstance(profile, Problem):
            return _coverage_refusal(label, profile)

        # Apply can recover this last stage without repeating snapshot verification.
        source = coverage.read_coverage(host, rendered_dir, checkout, profile.corpus_line, command_path="apply")
        if isinstance(source, Problem):
            return _coverage_refusal(label, source)
        make_client = client_factory or owui.ingress_client_factory(config.hostname, ca_path=tls.CA_PATH)
        retry = _coverage_fix(label)
        pushed = owui.sync_legal_coverage(
            host, make_client, manifest, rendered_dir=rendered_dir, legal_coverage=source.sentence,
            missing_key_fix=retry, missing_group_fix=retry,
        )
        if pushed.problem is not None:
            fix = pushed.fix
            if fix == stack.logs_fix(rendered_dir, "open-webui"):
                fix = f"Run {fix}."
            return _coverage_refusal(
                label, Problem(pushed.problem, fix), state=pushed.state, removed_models=pushed.removed_models,
                description="the coverage line" if source.sentence is not None else "Legal's fixed description",
            )
        if source.label is None:
            detail = f"Legal's description is its fixed text because no installed lockfile is on line {source.line!r}"
        else:
            detail = (
                f"Legal coverage is from {source.label}: {source.court_count} "
                f"{'court' if source.court_count == 1 else 'courts'}, snapshot date {source.snapshot_date}"
            )
        return StageResult("coverage", True, _coverage_removals(detail, pushed.removed_models), "")
    finally:
        if outcome.state is backuplock.State.HELD:
            backuplock.release(host, lock=model_lock)


def run_corpus_install(
    args: argparse.Namespace,
    *,
    host: CorpusHost | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered",
    checkout: PathLike | None = None,
    site_path: PathLike = "/etc/gideon/site.yaml",
    snapshots_root: PathLike = SNAPSHOTS_ROOT,
    work_root: PathLike = WORK_ROOT,
    stage_clock: build.StageClock | None = None,
    sources: Sequence[SourceDefinition] = SOURCES,
    client_factory: Callable[..., owui.Client] | None = None,
) -> int:
    """Install a lockfile, build changed generations, clean its work, and retain snapshots."""
    io = host if host is not None else RealHost()
    root = Path(checkout) if checkout is not None else Path(__file__).parents[3]
    if stage_clock is None:
        stage_clock = build.StageClock()
    stage_clock.stage = "preconditions"
    lock_claim: backuplock.Claim | None = None
    try:
        stage, lockfile, court_map, inputs_by_collection, lock_claim = _preconditions(
            args, io, rendered_dir, root, sources, stage_clock.clock, site_path,
        )
        if not stage.ok:
            return _refuse("preconditions", stage.detail, stage.fix)
        assert lockfile is not None and court_map is not None
        chunk_guards = build.chunk_guards(io, root, site_path, COMMAND_PATH)
        if isinstance(chunk_guards, Problem):
            refusal = _build_refusal(chunk_guards)
            return _refuse("preconditions", refusal.detail, refusal.fix)
        report.print_stage(stage)
        return _run_install_stages(
            io, rendered_dir, root, snapshots_root, work_root, lockfile, court_map,
            inputs_by_collection, chunk_guards, stage_clock,
            site_path=site_path, client_factory=client_factory,
        )
    except KeyboardInterrupt:
        if stage_clock.stage == "fetch":
            return _refuse(
                "fetch", "interrupted; downloads continue in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin them.",
            )
        if stage_clock.stage == "stage":
            return _refuse(
                "stage", "interrupted; the stage continues in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin it.",
            )
        if stage_clock.stage == "ingest":
            return _refuse(
                "ingest", "interrupted; the ingest continues in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin it.",
            )
        if stage_clock.stage == "overruled":
            return _refuse(
                "overruled", "interrupted; the overruled job continues in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin it.",
            )
        if stage_clock.stage == "agreement":
            return _refuse(
                "agreement", "interrupted; agreement jobs continue in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin them.",
            )
        if stage_clock.stage == "collections":
            return _refuse(
                "collections", "interrupted; the verdicts stand",
                f"Run {report.command(COMMAND_PATH)} again.",
            )
        if stage_clock.stage in {"generation", "guard", "reserve", "counts", "built"}:
            return _refuse(
                stage_clock.stage, "interrupted; the row stands",
                f"Run {report.command(COMMAND_PATH)} again.",
            )
        if stage_clock.stage == "cluster":
            return _refuse(
                "cluster", "interrupted; the clustering continues in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin it.",
            )
        if stage_clock.stage == "treatment":
            return _refuse(
                "treatment", "interrupted; the generation's states are replaced whole by the next run",
                f"Run {report.command(COMMAND_PATH)} again.",
            )
        if stage_clock.stage == "report":
            return _refuse(
                "report", "interrupted; the report row may stand",
                f"Run {report.command(COMMAND_PATH)} again.",
            )
        if stage_clock.stage == "build":
            return _refuse(
                "build", "interrupted; the build continues in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin it.",
            )
        if stage_clock.stage == "dense":
            return _refuse(
                "dense", "interrupted; the embed continues in the worker",
                f"Run {report.command(COMMAND_PATH)} again to rejoin it.",
            )
        if stage_clock.stage == "installed":
            return _refuse(
                "installed", "interrupted; the installed move is one transaction",
                f"Run {report.command(COMMAND_PATH)} again.",
            )
        if stage_clock.stage == "clean":
            return _refuse(
                "clean", "interrupted; a directory removed in part is removed whole by the next run",
                f"Run {report.command(COMMAND_PATH)} again to finish cleanup.",
            )
        if stage_clock.stage == "retain":
            return _refuse(
                "retain", "interrupted; a directory removed in part is removed whole by the next run",
                f"Run {report.command(COMMAND_PATH)} again to finish retention.",
            )
        if stage_clock.stage == "coverage":
            return _refuse(
                "coverage", "interrupted; the label is installed and Legal's description may not be written",
                _coverage_fix(args.label),
            )
        return _refuse(
            stage_clock.stage, "interrupted; nothing was recorded",
            f"Run {report.command(COMMAND_PATH)} again to start again.",
        )
    finally:
        if lock_claim is not None:
            backuplock.release_claim(io, lock_claim, lock=backuplock.CORPUS_LOCK)
