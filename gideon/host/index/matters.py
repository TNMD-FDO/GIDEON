"""Deterministic identity and convergence of the matters generation."""

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from gideon.host import derivedstores, models, report
from gideon.host.corpus.snapshots import retry_fix
from gideon.host.index import aliases, bindingcheck, build, guards, record, room
from gideon.host.index.generations import valid_generation_name
from gideon.host.index.matterslayout import (
    COLLECTION_NAME,
    INDEX_BODY,
    LAYOUT_NUMBER,
    PAYLOAD_INDEXES,
    collection_body,
)
from gideon.host.render.opensearch import OPENSEARCH_PASSWORD_SECRET_NAME
from gideon.host.render.qdrant import QDRANT_SECRET_NAME
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

_REPAIR_PATH = "index level --repair"


def generation_name(space_id: str) -> str:
    """Name the release's matters generation in the profile's embedding space."""

    name = f"{COLLECTION_NAME}__m{LAYOUT_NUMBER}__{space_id}"
    if not valid_generation_name(name):
        raise ValueError(
            "Invalid matters generation name. Fix: use a lowercase embedding space id "
            "within the index name byte limit."
        )
    return name


def inputs_hash(space_id: str) -> str:
    """Hash the collection, layout number, and embedding space in canonical lines."""

    text = "\n".join((COLLECTION_NAME, str(LAYOUT_NUMBER), space_id, ""))
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class GuardWait:
    """The command holding the corpus lock when the candidate was whole."""

    holder: str


BeforeGuard = Callable[[], Literal["proceed"] | GuardWait | Problem]
FillReason = Literal["jobs", "busy", "work", "failed", "room", "corpus"]


@dataclass(frozen=True, slots=True)
class EnsureResult:
    """The generation's convergence outcome and any refusal."""

    name: str | None
    outcome: Literal["created", "made-live", "live", "building", "filling", "switched", "held", "refused", "apply"]
    problem: Problem | None = None
    points: bindingcheck.BindingReport | None = None
    held_problem: Problem | None = None
    candidate: bindingcheck.CandidatePass | None = None
    ci: bool = False
    reason: FillReason | None = None
    outstanding: int = 0
    holder: str | None = None

    @property
    def clause(self) -> str:
        """The stores stage's description of the outcome."""

        subject = f"matters {self.name}" if self.name is not None else "matters"
        detail = {
            "created": "created and live",
            "made-live": "made live",
            "live": "live, aliases converged",
            "building": "building, another generation is live",
            "filling": "filling",
            "switched": "switched, aliases converged",
            "held": "held, points unchecked",
            "apply": f"waiting for {report.command('apply')} to check the generation",
            "refused": "refused",
        }[self.outcome]
        if self.points is not None:
            detail += f"; {bindingcheck.binding_clause(self.points)}"
        if self.candidate is not None:
            counts = self.candidate.report
            indexed = counts.whole + counts.short + counts.over
            detail += (
                f"; {counts.whole} of {indexed} indexed bindings whole, {counts.short} short, {counts.over} over, "
                f"{counts.dense_deleted + counts.lexical_deleted} points deleted, "
                f"{self.candidate.fills} fills asked, {self.candidate.jobs} jobs outstanding"
            )
            if self.candidate.failed:
                detail += f", {self.candidate.failed} fills failed"
        if self.outcome == "filling":
            if self.reason == "jobs" and self.candidate is None:
                return f"{subject}: {detail}; {self.outstanding} binding jobs outstanding"
            if self.reason == "corpus":
                return f"{subject}: {detail}; corpus lock held by {self.holder}"
            if self.held_problem is not None:
                detail += f"; {self.held_problem.problem}"
            if self.candidate is None:
                detail += "; 0 fills asked"
            if self.reason != "failed":
                detail += f"; run {_promote_command(self.name, self.ci)} when room is available and the jobs finish"
        elif self.outcome == "switched" and self.candidate is not None:
            detail += f"; {self.candidate.report.asked} binding jobs asked"
        return f"{subject}: {detail}"


def _contains(actual: object, expected: Mapping[str, object]) -> bool:
    """Match the release's keys while allowing store defaults."""

    if not isinstance(actual, Mapping):
        return False
    for key, value in expected.items():
        if key not in actual:
            return False
        if isinstance(value, Mapping):
            if not _contains(actual[key], value):
                return False
        elif type(actual[key]) is not type(value) or actual[key] != value:
            return False
    return True


def _configuration_matches(info: derivedstores.QdrantCollection, body: Mapping[str, object]) -> bool:
    return _contains(info.config, {
        "params": {"vectors": body["vectors"]},
        **{key: value for key, value in body.items() if key != "vectors"},
    })


def _payload_matches(actual: object, expected: str | Mapping[str, object]) -> bool:
    if isinstance(expected, str):
        return _contains(actual, {"data_type": expected})
    return _contains(actual, {
        "data_type": expected["type"],
        "params": {key: value for key, value in expected.items() if key != "type"},
    })


def _absent_fix(retry: str) -> str:
    # A restore rewinds the record as well, so the operator chooses its set.
    return (
        "Follow docs/runbooks/backup-restore.md §4 to put the stores back from a set you choose; "
        f"its level step demotes a generation a store lacks. Then run {retry} again."
    )


def _live_presence(host: Host, rendered_dir: PathLike, name: str, fix: str) -> Problem | None:
    """Refuse a live generation either store lacks, whatever its layout."""

    password = derivedstores.store_secret(host, OPENSEARCH_PASSWORD_SECRET_NAME)
    if isinstance(password, Problem):
        return password
    key = derivedstores.store_secret(host, QDRANT_SECRET_NAME)
    if isinstance(key, Problem):
        return key
    lexical = derivedstores.opensearch_layout_number(host, rendered_dir, password, name)
    if isinstance(lexical, Problem):
        return lexical
    dense = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
    if isinstance(dense, Problem):
        return dense
    absent = ", ".join(store for store, value in (("opensearch", lexical), ("qdrant", dense)) if value is None)
    return Problem(f"{name}: live generation absent in {absent}", fix) if absent else None


def _ensure_stores(
    host: Host, rendered_dir: PathLike, name: str, state: str, dimensions: int, command_path: str,
    *, repair_fix: str | None = None, read_only: bool = False,
) -> Problem | None:
    password = derivedstores.store_secret(host, OPENSEARCH_PASSWORD_SECRET_NAME)
    if isinstance(password, Problem):
        return password
    key = derivedstores.store_secret(host, QDRANT_SECRET_NAME)
    if isinstance(key, Problem):
        return key
    layout = derivedstores.opensearch_layout_number(host, rendered_dir, password, name)
    if isinstance(layout, Problem):
        return layout
    info = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
    if isinstance(info, Problem):
        return info

    retry = report.command(command_path)
    layout_fix = repair_fix or (
        f"Run {report.command(f'index report {name}')} and restore the recorded store layout, "
        f"then run {retry} again."
    )
    body = collection_body(dimensions)
    if state == "live" and (layout is None or info is None):
        absent = ", ".join(store for store, value in (("opensearch", layout), ("qdrant", info)) if value is None)
        return Problem(
            f"{name}: live generation absent in {absent}",
            repair_fix or _absent_fix(retry),
        )
    if layout is not None and layout != LAYOUT_NUMBER:
        return Problem(f"{name}: opensearch layout number differs", layout_fix)
    if info is not None and not _configuration_matches(info, body):
        return Problem(f"{name}: qdrant configuration differs", layout_fix)

    if layout is None:
        if read_only:
            return Problem(f"{name}: opensearch index absent", f"Run {report.command('apply')} to create it.")
        problem = derivedstores.create_opensearch_index(host, rendered_dir, password, name, INDEX_BODY)
        if problem is not None:
            return problem
    if info is None:
        if read_only:
            return Problem(f"{name}: qdrant collection absent", f"Run {report.command('apply')} to create it.")
        problem = derivedstores.create_qdrant_collection(host, rendered_dir, key, name, body)
        if problem is not None:
            return problem
        info = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
        if isinstance(info, Problem):
            return info
        if info is None or not _configuration_matches(info, body):
            return Problem(f"{name}: qdrant configuration could not be confirmed", layout_fix)

    missing = []
    for field, expected in PAYLOAD_INDEXES.items():
        if field not in info.payload_schema:
            missing.append(field)
        elif not _payload_matches(info.payload_schema[field], expected):
            return Problem(f"{name}: qdrant payload index {field} differs", layout_fix)
    if missing and (state == "live" or read_only):
        fix = f"Run {report.command('apply')} to create the missing indexes." if read_only and state != "live" else layout_fix
        return Problem(f"{name}: qdrant payload indexes absent: {', '.join(missing)}", fix)
    for field in missing:
        problem = derivedstores.create_qdrant_payload_index(
            host, rendered_dir, key, name, field, PAYLOAD_INDEXES[field],
        )
        if problem is not None:
            return problem
    if state in ("building", "built"):
        info = derivedstores.qdrant_collection_info(host, rendered_dir, key, name)
        if isinstance(info, Problem):
            return info
        if info is None or not _configuration_matches(info, body):
            return Problem(f"{name}: qdrant configuration could not be confirmed", layout_fix)
        for field, expected in PAYLOAD_INDEXES.items():
            if not _payload_matches(info.payload_schema.get(field), expected):
                return Problem(f"{name}: qdrant payload index {field} could not be confirmed", layout_fix)
    return None


def _promote_command(name: str | None, ci: bool) -> str:
    path = f"index promote {name}" if name else "index promote <generation>"
    return report.command(path + (" --stack ci" if ci else ""))


def _admit(
    host: Host, rendered_dir: PathLike, name: str, live: str | None, limits: models.ChunkGuards, command_path: str,
) -> guards.GuardVerdict | Problem | None:
    """Reserve the exact live size or, with none live, the room promised to uploads."""

    answer = ""
    while True:
        resident = guards.read_resident(host, rendered_dir, candidate=name, command_path=command_path)
        if isinstance(resident, Problem):
            return resident
        if live is not None:
            if live not in resident.store_points:
                return Problem(f"{live}: live point count unavailable", f"Check Qdrant and rerun {report.command(command_path)}.")
            chunks = resident.store_points[live]
        else:
            chunks = next((row.reserved for row in resident.rows if row.reserved is not None), 0) or 0
        if not chunks:
            return None
        # The entire source is measured, so no sample extrapolation is needed.
        projection = guards.ChunkProjection(ready=1, chunked=1, chunks=chunks, projected=chunks)
        verdict = guards.judge_guard(projection, limits, resident.rows, candidate=name)
        if verdict.kind == "refused":
            return verdict
        if answer == "room":
            break
        reply = room.admit_build(
            host, rendered_dir, name, verdict.chunks_to_hold, verdict.ceiling,
            resident.store_points, resident.release_count, command_path=command_path,
        )
        if isinstance(reply, Problem):
            return reply
        if reply == "moved" and answer == "moved":
            break
        answer = reply
        if answer not in ("room", "moved"):
            return None
    return Problem(f"{name}: search room moved during the guard", f"Run {report.command(command_path)} again to count the current room.")


def _candidate(
    host: Host, rendered_dir: PathLike, name: str, state: str, live: str | None,
    limits: models.ChunkGuards, command_path: str, *, ci: bool, retry: str, repair_fix: str | None,
    unattended: bool, before_guard: BeforeGuard | None, begun: bool,
) -> bindingcheck.CandidatePass | EnsureResult | Problem:
    """Record a waiting pass or switch a whole candidate under the serving ceiling."""

    def finished[T](result: T) -> T | Problem:
        if begun:
            cleared = record.write_fill_begun(host, rendered_dir, name, clear=True, command_path=command_path)
            if isinstance(cleared, Problem):
                return cleared
        return result

    def waiting(
        reason: FillReason, candidate: bindingcheck.CandidatePass | None, problem: Problem | None = None,
    ) -> EnsureResult | Problem:
        figures = bindingcheck.fill_figures(candidate, room_refused=reason == "room", build_busy=reason == "busy")
        written = record.write_fill(host, rendered_dir, name, figures, command_path=command_path)
        if isinstance(written, Problem):
            return written
        return finished(EnsureResult(name, "filling", candidate=candidate, held_problem=problem, ci=ci, reason=reason))

    def blocked(
        verdict: guards.GuardVerdict | guards.PromotionVerdict | Problem, candidate: bindingcheck.CandidatePass | None,
    ) -> EnsureResult | Problem:
        if isinstance(verdict, Problem):
            # read_resident distinguishes a competing job from a failed room read.
            if not verdict.problem.endswith(" is queued or running"):
                return verdict
            wait = Problem(verdict.problem, f"Wait for the build job to finish, then run {retry} again.")
            return waiting("busy", candidate, wait)
        counted = guards.counted_text(verdict.counted)
        figures = f"{counted}; serving ceiling {verdict.ceiling}"
        if isinstance(verdict, guards.GuardVerdict):
            figures += f"; projected chunks {verdict.projection.projected}, build refusal {verdict.refusal}"
        fix = f"Check the resident collections: {counted}. "
        if any(row.state == "retired" for row in verdict.counted):
            sweep = report.command("index gc --stack ci" if ci else "index gc")
            fix += f"Run {sweep} after the retirement hold to free retired generations. "
        fix += guards.matters_fix(host, rendered_dir, verdict.counted, command_path=command_path)
        fix += f"Select a larger hardware_profile, then run {retry} again."
        if live is None and repair_fix is not None:
            fix += f" {repair_fix}"
        elif live is None and not ci:
            fix += (
                f" To go back, run {report.command('upgrade --rollback')} or follow docs/runbooks/backup-restore.md §4 "
                "with the release that reads the held generation."
            )
        return waiting("room", candidate, Problem(f"{verdict.reason}; {figures}", fix))

    if state == "building":
        admission = _admit(host, rendered_dir, name, live, limits, command_path)
        if admission is not None:
            return blocked(admission, None)
    checked = bindingcheck.check_candidate(host, rendered_dir, name, command_path=command_path, unattended=unattended)
    if isinstance(checked, Problem):
        return checked
    if not checked.whole:
        if checked.failed:
            return waiting("failed", checked)
        return waiting("jobs" if checked.jobs else "work", checked)
    written = record.write_fill(host, rendered_dir, name, bindingcheck.fill_figures(checked), command_path=command_path)
    if isinstance(written, Problem):
        return written
    if unattended and before_guard is None:
        return Problem("the unattended switch lacks its corpus check", f"Run {_promote_command(name, ci)}.")
    if before_guard is not None:
        decision = before_guard()
        if isinstance(decision, Problem):
            return decision
        if isinstance(decision, GuardWait):
            return finished(EnsureResult(
                name, "filling", reason="corpus", holder=decision.holder, candidate=checked, ci=ci,
            ))
    resident = guards.read_resident(host, rendered_dir, candidate=name, command_path=command_path)
    if isinstance(resident, Problem):
        return blocked(resident, checked)
    verdict = guards.judge_promotion(resident.rows, limits)
    if verdict.kind == "refused":
        return blocked(verdict, checked)
    if state == "building":
        built = record.make_matters_built(host, rendered_dir, name, command_path=command_path)
        if isinstance(built, Problem):
            return built
    promoted = record.promote_generation(host, rendered_dir, name, COLLECTION_NAME, command_path=command_path)
    if isinstance(promoted, Problem):
        return promoted
    return finished(checked)


def ensure_generation(
    host: Host, rendered_dir: PathLike, checkout: Path, site_path: PathLike, *, command_path: str = "apply",
    profile: models.HardwareProfile | None = None,
    retry_command: str | None = None,
    repair_fix: str | None = None,
    carry_check: bool = False,
    unchecked_marker: Path | None = None,
    finish_switch: bool = False,
    unattended: bool = False,
    before_guard: BeforeGuard | None = None,
) -> EnsureResult:
    """Check the release's building generation before it can serve, then converge its aliases."""

    name: str | None = None
    points: bindingcheck.BindingReport | None = None
    retry = report.command(command_path)

    def refuse(problem: Problem) -> EnsureResult:
        if retry not in problem.fix and (retry_command is None or retry_command not in problem.fix):
            problem = replace(problem, fix=retry_fix(problem.fix, command_path=command_path))
        if retry_command is not None:
            problem = replace(problem, fix=problem.fix.replace(retry, retry_command))
        return EnsureResult(name, "refused", problem, points=points)

    selected = profile if profile is not None else build.selected_profile(host, checkout, site_path, command_path)
    if isinstance(selected, Problem):
        return refuse(selected)
    space = selected.embedding_space
    if space is None:
        return refuse(Problem("the selected profile has no embedding space", "Restore the embedding space in models.lock."))
    try:
        name = generation_name(space.id)
    except ValueError:
        return refuse(Problem("invalid matters generation name", "Restore a valid embedding space id in models.lock."))

    collection = COLLECTION_NAME
    digest = inputs_hash(space.id)
    rows = record.read_generations(host, rendered_dir, command_path=command_path)
    if isinstance(rows, Problem):
        return refuse(rows)
    matters_rows = [row for row in rows if row.collection == collection]
    live = [row for row in matters_rows if row.state == "live"]
    if len(live) > 1:
        return refuse(Problem(
            f"collection {collection} has multiple live generations",
            repair_fix or f"Run {report.command('index report')} and restore a single live generation for {collection}.",
        ))
    if unchecked_marker is not None and (live or unattended) and host.exists(unchecked_marker):
        if unattended:
            return EnsureResult(name, "apply")
        # A restore that stopped before its level step left a row live, of
        # this layout or another, and no check has read it since.
        holding = record.hold_matters(host, rendered_dir, live[0].gen_id, command_path=command_path)
        if isinstance(holding, Problem):
            return refuse(holding)
        matters_rows = [holding if row.gen_id == holding.gen_id else row for row in matters_rows]
        live = []
    state_fix = repair_fix or f"Run {report.command(f'index report {name}')} to read its identity and state."
    matching = [row for row in matters_rows if row.gen_id == name or row.inputs_hash == digest]
    begun = False
    created = False
    if matching:
        row = matching[0]
        if len(matching) != 1 or (row.gen_id, row.inputs_hash, row.embedding_space) != (name, digest, space.id):
            return refuse(Problem(f"{name}: generation identity differs", state_fix))
        state = row.state
        begun = row.counts.get("fill_begun", 0) > 0
    else:
        if unattended:
            return refuse(Problem(f"{name}: generation is not recorded", f"Run {report.command('apply')} to create it."))
        written = record.write_matters_building(
            host, rendered_dir, name, digest, space.id, command_path=command_path,
        )
        if isinstance(written, Problem):
            return refuse(written)
        state = written.state
        created = written.outcome == "created"
    if state not in ("building", "built", "live"):
        return refuse(Problem(f"{name}: generation is {state}", state_fix))

    beside = any(other.gen_id != name and other.state in ("building", "live") for other in matters_rows)
    if unattended and state == "building" and not beside:
        return EnsureResult(name, "apply")
    ci = retry_command is not None or "--stack ci" in command_path
    if unattended and (state == "built" or (state == "building" and beside)):
        # A fill still queued is a wait, so no store is read until the queue is empty.
        queued = bindingcheck.outstanding_jobs(host, rendered_dir, command_path=command_path)
        if isinstance(queued, Problem):
            return refuse(queued)
        if queued:
            return EnsureResult(name, "filling", reason="jobs", outstanding=queued, ci=ci)
        started = record.write_fill_begun(host, rendered_dir, name, clear=False, command_path=command_path)
        if isinstance(started, Problem):
            return refuse(started)
        begun = True
    problem = _ensure_stores(
        host, rendered_dir, name, state, space.dimensions, command_path, repair_fix=repair_fix, read_only=unattended,
    )
    if problem is not None:
        return refuse(problem)
    outcome: Literal["created", "made-live", "live", "switched"] = "live"
    candidate: bindingcheck.CandidatePass | None = None
    if state == "built" or (state == "building" and beside):
        previous = live[0].gen_id if live else None
        if previous is not None:
            problem = _live_presence(host, rendered_dir, previous, repair_fix or _absent_fix(retry))
            if problem is not None:
                return refuse(problem)
        result = _candidate(
            host, rendered_dir, name, state, previous, selected.chunk_guards, command_path,
            ci=ci, retry=retry_command or retry, repair_fix=repair_fix,
            unattended=unattended, before_guard=before_guard, begun=begun,
        )
        if isinstance(result, Problem):
            return refuse(result)
        if isinstance(result, EnsureResult):
            return result
        candidate = result
        outcome = "switched"
    elif state == "building":
        checked = bindingcheck.repair(host, rendered_dir, name, command_path=command_path)
        if isinstance(checked, Problem):
            if carry_check:
                return EnsureResult(name, "held", held_problem=checked)
            return refuse(checked)
        points = checked
        promoted = record.make_matters_live(host, rendered_dir, name, command_path=command_path)
        if isinstance(promoted, Problem):
            return refuse(promoted)
        if promoted.state == "building":
            return EnsureResult(name, "building", points=points)
        if promoted.state != "live":
            return refuse(Problem(f"{name}: generation is {promoted.state}", state_fix))
        outcome = "created" if created else "made-live"

    switching = outcome == "switched" or (finish_switch and state == "live")

    def unfinished(problem: Problem) -> EnsureResult:
        if switching:
            return EnsureResult(name, "refused", replace(problem, fix=f"Run {_promote_command(name, ci)} again."), candidate=candidate)
        # Once this run has made the generation live, a plain apply would skip
        # the check and the ask, so only the repair finishes what is owed.
        if points is None:
            return refuse(problem)
        if repair_fix is not None:
            return refuse(replace(problem, fix=repair_fix))
        repair = report.command(_REPAIR_PATH)
        fix = problem.fix.replace(f"{retry} again", repair).replace(retry, repair)
        if repair not in fix:
            fix = f"{fix.rstrip('.')}, then run {repair}."
        if retry != repair:
            fix += f" Then run {retry} again."
        return EnsureResult(name, "refused", replace(problem, fix=fix), points=points)

    targets = aliases.read_aliases(host, rendered_dir, collection, command_path=command_path)
    if isinstance(targets, Problem):
        return unfinished(replace(targets, problem=f"{name}: could not read store aliases"))
    lexical = aliases.point_alias(
        host, rendered_dir, "lexical", collection, name, targets.lexical, command_path=command_path,
    )
    if isinstance(lexical, Problem):
        return unfinished(replace(lexical, problem=f"{name}: could not point the lexical alias"))
    dense = aliases.point_alias(
        host, rendered_dir, "dense", collection, name, targets.dense, command_path=command_path,
    )
    if isinstance(dense, Problem):
        return unfinished(replace(dense, problem=f"{name}: could not point the dense alias"))
    if switching:
        jobs = bindingcheck.switch_ask(host, rendered_dir, name, command_path=command_path)
        if isinstance(jobs, Problem):
            return unfinished(jobs)
        if candidate is not None and jobs is not None:
            candidate = replace(candidate, report=replace(candidate.report, asked=jobs))
    elif points is not None:
        asked = bindingcheck.ask(host, rendered_dir, points, command_path=_REPAIR_PATH)
        if isinstance(asked, Problem):
            return unfinished(asked)
        points = asked
    if (points is not None or switching) and unchecked_marker is not None:
        try:
            host.unlink(unchecked_marker, missing_ok=True)
        except OSError as exc:
            problem = Problem(
                f"{name}: could not clear the unchecked mark ({type(exc).__name__})",
                "Check that /etc/gideon is writable.",
            )
            return unfinished(problem) if switching else refuse(problem)
    return EnsureResult(name, outcome, points=points, candidate=candidate)
