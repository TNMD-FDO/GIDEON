"""Write Legal's coverage for a live caselaw generation under the model records lock."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol

from gideon.host import backuplock, models, owui, report, site, stack, tls
from gideon.host.corpus import coverage
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import LockingHost, PathLike, ReadBytesHost


class CoverageHost(LockingHost, ReadBytesHost, Protocol):
    """Take the shared lock and read the checkout's lockfiles and companions."""


def _coverage_fix(generation: str | None = None, repair: str = "") -> str:
    apply_command = report.command("apply")
    if apply_command not in repair:
        repair = f"{repair} Run {apply_command} to write and verify Legal's description.".lstrip()
    if generation is not None:
        repair += f" Running {report.command(f'index promote {generation}')} again also writes it."
    return repair


def _coverage_removals(detail: str, removed_models: tuple[str, ...]) -> str:
    if removed_models:
        return f"{detail}; removed models: {', '.join(removed_models)}"
    return detail


def _coverage_refusal(
    generation: str, problem: Problem, *, state: owui.ModelWriteState = owui.ModelWriteState.NOT_WRITTEN,
    removed_models: tuple[str, ...] = (), description: str = "the coverage line",
    retry: bool = False,
) -> StageResult:
    if state is owui.ModelWriteState.WRITTEN:
        subject = description[0].upper() + description[1:]
        status = f"{generation} is live. {subject} was written and the live listing was not refreshed"
    elif state is owui.ModelWriteState.UNCONFIRMED:
        status = f"{generation} is live and the stage could not confirm whether {description} was written"
    else:
        status = f"{generation} is live and Legal's description was not written"
    detail = _coverage_removals(f"{status}. {problem.problem}", removed_models)
    fix = _coverage_fix(generation if retry else None, problem.fix)
    return StageResult("coverage", False, detail, fix)


def _coverage_manifest(host: CoverageHost, path: Path) -> Mapping[str, object] | Problem | None:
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


def coverage_stage(
    host: CoverageHost,
    rendered_dir: PathLike,
    checkout: Path,
    site_path: PathLike,
    generation: str,
    clock: Callable[[], datetime],
    sleep: Callable[[float], None],
    client_factory: Callable[..., owui.Client] | None = None,
) -> StageResult:
    """Refresh Legal's description from the live record after promotion."""
    manifest_path = Path(rendered_dir) / "open-webui/manifest.yaml"
    no_legal = StageResult("coverage", True, "this host has no Legal record; nothing was written", "")
    manifest = _coverage_manifest(host, manifest_path)
    if isinstance(manifest, Problem):
        return _coverage_refusal(generation, manifest)
    if manifest is None:
        return no_legal

    model_lock = backuplock.MODEL_RECORDS_LOCK
    try:
        outcome = backuplock.take_with_wait(
            host, command=report.command_name(f"index promote {generation}"),
            now=clock(), lock=model_lock, sleep=sleep,
        )
    except OSError as exc:
        return _coverage_refusal(generation, Problem(
            f"the {model_lock.noun} lock could not be taken: {exc}",
            f"Repair access to the {model_lock.noun} lock.",
        ))
    if outcome.problem is not None:
        return _coverage_refusal(generation, outcome.problem, retry=True)

    try:
        manifest = _coverage_manifest(host, manifest_path)
        if isinstance(manifest, Problem):
            return _coverage_refusal(generation, manifest)
        if manifest is None:
            return no_legal

        loaded_site = site.load_site(Path(site_path), host=host)
        if loaded_site.errors:
            return _coverage_refusal(generation, _coverage_input_problem(loaded_site.errors))
        assert loaded_site.config is not None
        config = loaded_site.config
        loaded_models = models.load_models_lock(checkout / "models.lock", host=host)
        if loaded_models.errors:
            return _coverage_refusal(generation, _coverage_input_problem(loaded_models.errors))
        assert loaded_models.lock is not None
        profile = models.select_profile(loaded_models.lock, config.hardware_profile)
        if isinstance(profile, Problem):
            return _coverage_refusal(generation, profile)

        source = coverage.read_coverage(host, rendered_dir, checkout, profile.corpus_line, command_path="apply")
        if isinstance(source, Problem):
            return _coverage_refusal(generation, source)
        make_client = client_factory or owui.ingress_client_factory(config.hostname, ca_path=tls.CA_PATH)
        apply_fix = _coverage_fix()
        pushed = owui.sync_legal_coverage(
            host, make_client, manifest, rendered_dir=rendered_dir, legal_coverage=source.sentence,
            missing_key_fix=apply_fix, missing_group_fix=apply_fix,
        )
        if pushed.problem is not None:
            fix = pushed.fix
            frontend_failure = fix == stack.logs_fix(rendered_dir, "open-webui")
            if frontend_failure:
                fix = f"Run {fix}."
            return _coverage_refusal(
                generation, Problem(pushed.problem, fix), state=pushed.state, removed_models=pushed.removed_models,
                retry=frontend_failure or pushed.state is not owui.ModelWriteState.NOT_WRITTEN,
                description="the coverage line" if source.sentence is not None else "Legal's fixed description",
            )
        if source.label is None:
            detail = coverage.fixed_text_reason(source.line)
        else:
            detail = (
                f"Legal coverage is from {source.label}: {source.court_count} "
                f"{'court' if source.court_count == 1 else 'courts'}, snapshot date {source.snapshot_date}"
            )
        return StageResult("coverage", True, _coverage_removals(detail, pushed.removed_models), "")
    finally:
        if outcome.state is backuplock.State.HELD:
            backuplock.release(host, lock=model_lock)
