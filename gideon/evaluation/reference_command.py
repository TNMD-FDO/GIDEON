"""Write or print committed reference files from one recorded evaluation run."""

import argparse
import hashlib
import json
import subprocess
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from stat import S_ISDIR
from typing import Final, TypedDict, cast

from gideon.evaluation import generation, record, reference
from gideon.evaluation.command import git_argv, load_set_with_courts
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, print_findings
from gideon.evaluation.results import LEFT_OUT_FIX, LEFT_OUT_KEY, LEFT_OUT_REASONS
from gideon.evaluation.slices import SLICE_RUNNERS, SliceSpec, is_plain_run
from gideon.host import courts, releasetag
from gideon.host.render.ci import PRODUCTION_STACK
from gideon.host.report import Problem, StageResult, command, print_stage
from gideon.host.sysio import Host, PathLike, RealHost

_READER_FIX: Final[str] = "Use a recorded run from the release's eval set, then retry."
_CLEAN_FIX: Final[str] = "Run the evaluation from a clean checkout at the release tag, then retry."
_OVERRIDES_FIX: Final[str] = "Run the evaluation without overrides, then retry."
_LIVE_GENERATION_FIX: Final[str] = (
    "Run a plain production evaluation on the live generation, then retry with its run id."
)
# A suite-wide run names no slice, so it has no key under eval/reference/;
# a slice defines the reference when its suite lands.
_SUITE_WIDE_FIX: Final[str] = (
    "Use a run of one slice; a suite-wide run has no reference key until "
    "a later release chooses one."
)
_WRITE_FIX: Final[str] = "Restore the release checkout's reference directory ownership, then retry."
_UNSIGNED_FIX: Final[str] = (
    "Sign the case through the sign-off kit or re-run once the runner selects "
    "through the loader, then retry."
)
# The registry's compares_reference is the one switch: a reference eval run
# never reads would be a committed file nothing holds.
_NO_REFERENCE_FIX: Final[str] = (
    "Use a run of a slice that eval run compares against a reference, then retry."
)

type CheckResult = tuple[
    str, Mapping[str, reference.Verdict], reference.Comparison, reference.SliceReference | None
] | Problem


class ReferenceFrame(TypedDict):
    path: str
    sha256: str
    text: str
    compared: str | None


PRINT_DETAIL: Final = "{count} reference files"


def _stage_refusal(stage: str, problem: Problem) -> int:
    print_stage(StageResult(stage, False, problem.problem, problem.fix))
    return 1


def _tag_fix(checkout: Path, product_version: str) -> str:
    tag = f"v{product_version}^{{commit}}"
    argv = git_argv(checkout, "rev-parse", "--verify", tag)
    return f"Run {' '.join(argv)} as the checkout owner, then retry."


def _check(
    loaded: LoadedSet,
    run: record.RecordedRun,
    slice_spec: SliceSpec | None,
    *,
    live_generation: str | None,
    checkout: Path,
    host: Host,
) -> CheckResult:
    if run.partial:
        return Problem(
            "recorded run is partial",
            "Use a run that completed every repeat, then retry.",
        )
    if run.git_dirty is not False:
        return Problem("recorded run was not clean", _CLEAN_FIX)
    if run.git_sha is None:
        return Problem("recorded run has no git sha", _CLEAN_FIX)
    if run.slice is None:
        return Problem("recorded run names no slice", _SUITE_WIDE_FIX)
    if run.slice not in loaded.slices:
        return Problem(
            f"recorded run names slice {run.slice!r}, which the loaded eval set does not hold",
            _READER_FIX,
        )
    research_reference = slice_spec is not None and slice_spec.research_reference
    left_out = run.overrides.get(LEFT_OUT_KEY)
    if isinstance(left_out, Mapping) and left_out and all(
        isinstance(case_id, str) and case_id
        and isinstance(reason, str) and reason in LEFT_OUT_REASONS
        for case_id, reason in left_out.items()
    ):
        detail = "; ".join(
            f"{case_id}: {LEFT_OUT_REASONS[reason]}" for case_id, reason in sorted(left_out.items())
        )
        return Problem(f"recorded run left out cases: {detail}", LEFT_OUT_FIX)
    plain = not run.overrides if slice_spec is None else is_plain_run(slice_spec, run.overrides)
    if not plain:
        return Problem("recorded run has overrides", _OVERRIDES_FIX)
    if slice_spec is not None and not slice_spec.compares_reference:
        return Problem(f"slice {run.slice!r} keeps no reference", _NO_REFERENCE_FIX)
    if run.eval_set_version != loaded.version:
        return Problem(
            f"recorded run is for {run.eval_set_version}, not {loaded.version}",
            _READER_FIX,
        )
    if run.set_digest != loaded.digest:
        return Problem("recorded run has a different eval-set digest", _READER_FIX)
    if research_reference:
        if run.generation_id is None:
            return Problem("recorded run has no generation id", _LIVE_GENERATION_FIX)
        if run.generation_id != live_generation:
            return Problem(
                f"recorded run did not use production's live generation {live_generation}",
                _LIVE_GENERATION_FIX,
            )

    tag = f"v{run.product_version}"
    try:
        marker = None if host.exists(checkout / ".git") else releasetag.read_marker(checkout)
        if isinstance(marker, Problem):
            return marker
        if marker is None:
            result = host.run(git_argv(checkout, "rev-parse", "--verify", f"{tag}^{{commit}}"))
            tag_fix = _tag_fix(checkout, run.product_version)
            if result.returncode != 0:
                return Problem(f"product tag {tag} could not be resolved", tag_fix)
            commit = result.stdout.strip()
        else:
            if marker.tag != tag:
                return Problem(f"release copy does not hold product tag {tag}", _CLEAN_FIX)
            commit, tag_fix = marker.commit, _CLEAN_FIX
    except (OSError, subprocess.SubprocessError):
        return Problem("product tag could not be resolved", _tag_fix(checkout, run.product_version))
    if commit != run.git_sha:
        return Problem(f"product tag {tag} does not name the recorded git sha", tag_fix)

    reference_result = reference.read_reference(
        checkout,
        run.slice,
        loaded.slice_lists[run.slice],
        loaded.version,
        host=host,
    )
    if reference_result.findings:
        print_findings(reference_result.findings)
        return Problem("slice reference is malformed", reference.SLICE_REPAIR_FIX)
    try:
        current = reference.fold_repeats(run.results)
    except ValueError as exc:
        return Problem(f"recorded run has invalid results ({exc})", _READER_FIX)
    unsigned_ids = tuple(
        dict.fromkeys(
            case_id
            for case_id, _repeat, _verdict in run.results
            if case_id in loaded.unsigned_ids
        )
    )
    if unsigned_ids:
        return Problem(
            f"recorded run names unsigned cases: {' '.join(unsigned_ids)}",
            _UNSIGNED_FIX,
        )
    previous = reference_result.reference
    if (
        research_reference and previous is not None
        and previous.files and previous.files[0].eval_set_version == loaded.version
    ):
        previous_generation = reference.reference_generation(previous)
        if previous_generation is not None and previous_generation != run.generation_id:
            return run.slice, current, reference.UNCOMPARED, previous

    comparison = reference.compare_reference(
        previous,
        current,
        loaded.version,
        ceiling_cases=(
            slice_spec.ceiling_cases(loaded, run.slice)
            if slice_spec is not None and slice_spec.ceiling_cases is not None else ()
        ),
    )
    if comparison.outcome == "regressed":
        count = len(comparison.regressed)
        noun = "case" if count == 1 else "cases"
        return Problem(
            f"recorded run regresses {count} reference {noun}: {' '.join(comparison.regressed)}",
            reference.REGRESSION_FIX,
        )
    return run.slice, current, comparison, previous


def _reference_texts(
    loaded: LoadedSet,
    run: record.RecordedRun,
    current: Mapping[str, reference.Verdict],
    slice_name: str,
) -> Iterator[tuple[Path, str]]:
    for list_name, ids in sorted(loaded.slice_lists[slice_name].items()):
        file = reference.ReferenceFile(
            format=reference.FORMAT_VERSION,
            product_version=run.product_version,
            corpus_lockfile=run.corpus_lockfile,
            eval_set_version=run.eval_set_version,
            hardware_profile=run.hardware_profile,
            tag=f"v{run.product_version}",
            slice=slice_name,
            list=list_name,
            repeats=run.repeats,
            set_digest=run.set_digest,
            cases={case_id: current[case_id] for case_id in ids if case_id in current},
            generation_id=run.generation_id,
            verdict=cast(reference.Verdict, run.verdict),
        )
        yield Path(slice_name) / f"{list_name}.json", reference.serialize_reference(file)


def _write(
    texts: Iterable[tuple[Path, str]],
    comparison: reference.Comparison,
    *,
    slice_name: str,
    checkout: Path,
    host: Host,
) -> Problem | str:
    directory = checkout / reference.REFERENCE_ROOT / slice_name
    try:
        owner = host.stat(checkout)
        if not host.exists(directory):
            host.mkdir(directory, parents=True, exist_ok=True)
        elif not S_ISDIR(host.stat(directory).st_mode):
            return Problem("reference path is not a directory", _WRITE_FIX)
        # Ownership is handed back on every run, not only where bytes moved: a
        # run whose write succeeded and whose chown failed must be repaired by
        # the retry, never reported unchanged over root-owned files.
        host.chown(directory, owner.st_uid, owner.st_gid)

        changed = False
        for relative, text in texts:
            path = checkout / reference.REFERENCE_ROOT / relative
            unchanged = False
            if host.exists(path):
                try:
                    unchanged = host.read_text(path, encoding="utf-8") == text
                except (OSError, UnicodeError, ValueError):
                    unchanged = False
            if not unchanged:
                host.write_text(path, text, encoding="utf-8")
                changed = True
            host.chown(path, owner.st_uid, owner.st_gid)
    except (OSError, UnicodeError, ValueError) as exc:
        return Problem(f"reference files could not be written ({exc})", _WRITE_FIX)
    status = "written" if changed else "unchanged"
    return (
        f"gained {len(comparison.gained)}, new {len(comparison.new)}, "
        f"dropped {len(comparison.dropped)}, ceiling {len(comparison.ceiling)}; {status}"
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _print(texts: Iterable[tuple[Path, str]], previous: reference.SliceReference | None) -> str:
    # The reader accepts a file only when its text is its own serialization, so this
    # digest is of the file the check judged, whatever the checkout holds now. A file
    # with other line endings has another digest, which the importer refuses to replace.
    compared = {} if previous is None else {
        Path(file.slice) / f"{file.list}.json": _digest(reference.serialize_reference(file)) for file in previous.files
    }
    count = 0
    for path, text in texts:
        print(json.dumps(ReferenceFrame(
            path=path.as_posix(), sha256=_digest(text), text=text, compared=compared.get(path),
        )))
        count += 1
    return PRINT_DETAIL.format(count=count)


def run_reference(
    args: argparse.Namespace,
    *,
    host: Host | None = None,
    checkout_root: PathLike | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered",
    court_path: PathLike | None = None,
) -> int:
    """Read one recorded run and write or print its canonical reference files."""

    checkout = Path(__file__).parents[2] if checkout_root is None else Path(checkout_root)
    io = RealHost() if host is None else host
    selected_court_path = courts.default_courts_path() if court_path is None else Path(court_path)

    loaded_result = load_set_with_courts(
        checkout / SET_ROOT, court_path=selected_court_path, host=io
    )
    if loaded_result.findings:
        print_findings(loaded_result.findings)
        return _stage_refusal("load", Problem("eval set refused", "Correct every listed eval-set finding, then retry."))
    loaded = loaded_result.loaded
    if loaded is None:
        return _stage_refusal("load", Problem("eval set was not loaded", "Correct the eval set, then retry."))
    print_stage(
        StageResult(
            "load",
            True,
            f"{loaded.version}: {len(loaded.cases_by_id)} cases, digest {loaded.digest}",
            "",
        )
    )

    run_id = getattr(args, "run", None)
    if not isinstance(run_id, str) or not run_id:
        return _stage_refusal(
            "read",
            Problem("no recorded run id was supplied", "Supply --run <id>, then retry."),
        )
    run, read_problem = record.read_run(io, rendered_dir, run_id)
    if read_problem is not None:
        return _stage_refusal("read", read_problem)
    if run is None:
        return _stage_refusal(
            "read",
            Problem("recorded run was not read", "Use a recorded run id, then retry."),
        )
    slice_spec = None if run.slice is None else SLICE_RUNNERS.get(run.slice)
    live_generation = None
    if slice_spec is not None and slice_spec.research_reference:
        resolved = generation.resolve_generation(
            io, rendered_dir, None, stack_name=PRODUCTION_STACK,
            retry_command=command(f"eval reference --run {run_id}"),
        )
        if isinstance(resolved, Problem):
            return _stage_refusal(
                "read",
                Problem(resolved.problem, f"Check production with {command('index report')}. {_LIVE_GENERATION_FIX}"),
            )
        if resolved.state != "live":
            return _stage_refusal(
                "read", Problem("production's generation record is not live", _LIVE_GENERATION_FIX),
            )
        live_generation = resolved.name
    print_stage(
        StageResult(
            "read",
            True,
            f"run {run.run_id} read ({len(run.results)} result rows)",
            "",
        )
    )

    checked = _check(loaded, run, slice_spec, live_generation=live_generation, checkout=checkout, host=io)
    if isinstance(checked, Problem):
        return _stage_refusal("check", checked)
    slice_name, current, comparison, previous = checked
    detail = (
        "reference uncompared; replacing the predecessor generation's reference"
        if comparison.outcome == "uncompared"
        else f"reference {comparison.outcome}; no regression; ceiling {len(comparison.ceiling)}"
    )
    print_stage(
        StageResult(
            "check",
            True,
            detail,
            "",
        )
    )

    texts = _reference_texts(loaded, run, current, slice_name)
    if getattr(args, "print", False):
        print_stage(StageResult("print", True, _print(texts, previous), ""))
        return 0
    written = _write(
        texts,
        comparison,
        slice_name=slice_name,
        checkout=checkout,
        host=io,
    )
    if isinstance(written, Problem):
        return _stage_refusal("write", written)
    print_stage(StageResult("write", True, written, ""))
    return 0
