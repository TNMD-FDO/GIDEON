"""Load and run eval slices, optionally keep graded answers, then record and gate.

Synopsis

    eval run [--slice <name>]... [--set <dir>]
        [--ranked <file>|- | --baseline off|plan-off|plan-on|rerank-off|floor-0|rescore-off]
        [--override <KEY=VALUE>]... [--assessed <file>|-] [--generation <name>]
        [--stack production|ci] [--kind manual|smoke|nightly|candidate|weekly-off]
        [--decision --against <run id>] [--challenger] [--unsigned | --tuning]
        [--thinking-budget <n>|off] [--sampling <id>] [--instruction <id>]
        [--keep [<file>]] [--width <n>] [--force]

Printed lines

- ``bound:`` precedes the verdict when the run's ``gated_cases`` is known.
- ``verdict`` prints once past an ok run row, ``pass`` or ``FAIL`` from the
  slice's own verdict. A partial run prints ``FAIL``.
- ``reference:`` prints once for a comparing slice, naming the outcome or
  ``uncompared``.
- ``reference reason:`` follows ``reference: uncompared`` for a Research run
  that fails ``is_plain_run`` or a ``research_reference`` slice whose valid
  reference for this set version names another generation.
- ``prior candidate:`` follows a candidate's generation mismatch when the run
  has a resolved generation. It prints ``unread`` with the read's problem,
  ``none``, or the prior run's id and start date.
- ``reference tag`` names the reference's tag after the comparison outcome
  when reference files were loaded.
- ``reference version`` names the reference's set version in the same case.
- ``regressed`` lists the regressed case ids, space-separated, when present.
- ``gained`` lists the gained case ids, space-separated, when present.
- ``new`` lists the new case ids, space-separated, when present.
- ``dropped`` lists the dropped case ids, space-separated, when present.
- ``ceiling`` lists the ceiling case ids, space-separated, when present.
- ``waiting for the engine lock`` names the holder (and its start time when
  known), the poll interval and the deadline when a nightly or weekly run
  waits on the lock from ``gideon/host/backuplock.py``.

The case-id lists follow the comparison outcome and any identity lines. The
slice's report prints before the bound, including the per-repeat headings of
a decision run. Runners may also print progress through the run context. A
weekly paired reading may print further lines after the beside row.

Flag refusals go to stderr in ``gideon/host/report.py``'s refusal shape.
Set, ranked-file, assessed-file and reference findings go to stderr one per
line through ``print_findings`` before their failed row or the
``reference: malformed`` line. The committed challenger's findings print to
stderr through ``challenger.render_findings`` before its failed row.

Rows

- ``ranked`` under ``--ranked`` gives the query and passage counts and the
  data's SHA-256. It names standard input when supplied as ``-``. Its fixes
  omit the supplied path.
- ``assessed`` under ``--assessed`` gives the query and line counts, prompt,
  model and data's SHA-256. It names standard input when supplied as ``-``.
  Its fixes omit the supplied path.
- ``comparand`` identifies the recorded run named by ``--against``, any run
  of the same slice and set version: its slice, set version, repeat count
  (with completion if partial), result count and whether the set digest
  agrees.
- ``decision`` prints the paired statistic and its verdict after the run's
  report and any reference comparison. The ``run`` row before it counts the
  ``DECISION_REPEATS`` requested and the repeats completed.
- ``span-grounding`` gives the report-only paired support reading for a
  decision slice with a support prompt.
- ``admission`` prints once for a list kind selecting at least one
  engine-reaching suite, before any pass, with the window's judgement and
  deadline, and for a candidate the engine lock taken. A list with only
  engine-free suites goes straight to its suites.
- ``suite`` identifies each pass of a list kind or a multi-slice nightly by
  its position, slice and run id, with the arm's label for a weekly arm.
- ``skip`` is ok for an unnamed list member absent from the loaded set, a
  nightly or weekly pass on production finding no live generation without a
  named one, or a weekly arm whose expected hash equals the shipped one.
- ``beside`` prints a weekly arm's paired reading when the arm was recorded
  whole, or reports that the reading is unavailable.
- ``challenger`` identifies the committed experiment, subject, slice and
  both values, or prints an ok skip when none is set.
- ``side`` identifies the release or challenger pass by run id and value,
  with the release id on the challenger's row.
- ``record`` identifies the recorded run and count of result rows, one per
  returned case and repeat, and names the left-out count when any were left out.
  An engine-reaching run's row names its effective width beside the
  conditions. Wide slices use ``--width`` or
  ``engine.EVAL_WIDTH``, and other slices use width 1.
  A supplied set prints an ok skipped record row.
- ``run`` names the count of left-out cases when the runner leaves any out.
- ``gate`` has three forms.

  * A slice keeping no reference prints its pass or fail text, with the
    bound when ``gated_cases`` is known and the slice's fix on a failure.
    A partial run prints only the partial detail and the window's fix.
  * A comparing slice prints its slice's detail (with the bound when known)
    followed by the reference detail. The fix joins any failed bounds' fix
    with the reference's fix. ``malformed`` and ``other-version`` references
    fail the gate, and regressions fail it according to the slice's
    ``regression_fails_gate`` policy. A partial run prints only the partial
    detail and the window's fix.
  * A decision run prints the slice detail (with the bound if known and
    whole), the reference detail or a clause saying the slice keeps no
    reference, the decision's verdict word and a partial clause when
    partial. Its fix belongs to the first failing half, in order of bounds,
    reference, a losing decision, then partial completion.

  The reference detail offers ``eval reference --run <run id>`` for an
  ``uncompared`` generation mismatch on a recorded, whole run of production's
  live generation from a clean checkout, and for a recorded run with a
  ``stale`` outcome. The reference fix offers the same command for a recorded
  ``other-version`` run, or the record's root fix if no run was written.
  Where a run left cases out, the comparing gate counts them, and those
  offers give the shared left-out fix.
  When every counted case was left out, the comparing gate names that reason
  and gives the same fix for the failed bounds.
  Malformed references carry the reference repair fix, and gated regressions
  carry the regression fix. On a partial comparing run the window's fix and
  detail stand alone. A decision run with failed bounds carries the slice's
  fix first and alone.

Refusals

Flag refusals before any row include the following.

- ``--ranked -`` beside ``--assessed -``. Only one file a call may arrive on
  standard input.
- A missing slice outside the list kinds and challenger mode, a repeated
  slice name, or multiple names outside the nightly and list kinds.
- ``--decision`` without ``--against``, its converse, or a decision with
  a ``--kind`` other than manual. The selected slice must have a decision
  metric.
- A name outside a list kind's list in ``runlists.py``. Either list kind
  refuses ``--baseline``, ``--override``, ``--set``, ``--ranked`` and
  ``--assessed``. A candidate requires ``--stack ci``.
- ``--challenger`` requires ``--stack ci`` and kind manual or nightly. It
  refuses ``--slice``, ``--set``, ``--ranked``, ``--assessed``, ``--baseline``,
  ``--override``, ``--decision``, ``--against``, ``--unsigned``, ``--tuning``,
  ``--thinking-budget``, ``--sampling``, ``--instruction``, ``--keep`` and ``--width``.
- An arm (``--baseline`` or ``--override``) with ``--ranked``, or on any
  selected slice lacking ``research_reference``. Smoke runs as shipped.
  The merge refuses repeated keys, keys set by both the baseline and an
  explicit override, or overrides rejected by the retrieval whitelist.
  A conflict with a slice's or composite part's required overrides is also
  refused. These arm checks cover the whole nightly selection.
- ``--width`` must be an integer from 1 to
  ``engine.CONCURRENT_SESSIONS_CEILING``, and at least one selected slice
  must be wide.
- ``--unsigned`` and ``--tuning`` are mutually exclusive and each requires
  one manual run of one slice accepting selection, excluding decision and
  challenger runs.
- ``--thinking-budget``, ``--sampling`` and ``--instruction`` each require one
  named slice admitting that arm and kind manual. They are mutually exclusive
  and refuse ``--ranked``, ``--baseline``, ``--override``, ``--decision``,
  ``--against`` and ``--challenger``. A budget must be a positive integer up to
  the research configuration's ``max_tokens`` or ``off``.
  Sampling requires a member of ``SAMPLING_IDS`` and a whole-turn slice with
  ``accepts_sampling``.
  Legal's instruction requires a member of ``INSTRUCTION_IDS`` and a whole-turn
  slice with ``accepts_instruction``.
- ``--keep`` requires exactly one named slice from ``research-qa-synthesis``,
  ``research-qa-trap`` and ``research-qa-poisoned-premise`` and kind manual or
  candidate (on the sibling). It refuses ``--set``, ``--decision`` and ``--challenger``.
  Bare ``--keep`` keeps the answers and a verified set copy in the root-only
  home by run id. A supplied file must have an absolute path.
- ``--force`` on a list kind with no engine-reaching suites.

The per-slice flag check also refuses ``--force`` on an engine-free slice
outside the list kinds and ``--generation`` on a slice reading no generation.
For a single slice these refusals precede load. A list checks its passes before
admission, while a multi-slice nightly or a configured challenger checks each
pass after its suite or side row. A multi-slice nightly's ``--against``
without ``--decision`` likewise prints its refusal after each pass's suite
row; ``--decision`` turns the run into a decision run, whose several slices
are refused before any row.

Stage refusals are reported by row.

- ``load`` refuses findings, a set that did not load, or a slice absent from
  the loaded set. An unnamed list member missing from the set skips instead.
- ``run`` refuses a slice that the set holds but no runner serves, after an
  ok load row. It also refuses, by case id, any unsigned case returned
  without all of ``--unsigned``, the slice's unsigned selection and the row's
  unsigned mark, or any held-out case returned under ``--tuning``, before
  record. Each left-out id must be a counted case with a registered reason
  and no result row.
- ``ranked`` and ``assessed`` refuse files for a slice that disallows them
  or files that fail their reader's checks against the active ids. An empty
  ranked path is refused too.
- ``preconditions`` refuses missing root privileges, the no-GPU marker for
  an engine-reaching slice, a bad site file, an unsafe kept home or file path, or
  a failed service image resolution or presence check. An engine-reaching
  single-slice run outside its window needs ``--force`` unless the any-hour
  allowance applies (manual or smoke). A decision run inside its weekend
  needs no force. An engine-free nightly pass outside its night fails here
  too. Other holders of the engine lock refuse the pass, with nightly and
  weekly runs waiting until their deadline. A sibling engine or stores run
  can refuse a live index job. The engine target, judge's held generator, sibling Compose
  file, eval password and frontend door, and generation read each have
  their own refusals. Research checks the no-GPU marker, the live state of
  production's default generation, the expected config hash for the
  profile's reranker on both stacks, and ``research_door.probe``. A slice whose
  query plan determines engine admission sends that plan on every Research
  request and records it. Git provenance and the record writer's connection
  probe can refuse a run of the release set.
- ``admission`` refuses a list reaching the engine if the caller lacks root,
  the site file is invalid, the start is outside the window without
  ``--force``, or, for a candidate, another holder has the engine lock.
- ``comparand`` refuses an unreadable run or a run of another slice or set
  version. A differing digest is reported on an ok row.
- ``challenger`` refuses off the build box or on findings in the committed
  challenger.
- ``suite`` refuses a list pass that did not start before its shared deadline.
- ``side`` refuses the challenger pass if its release pass was unrecorded or
  partial.
- ``keep`` refuses a failing write. The record stage still follows, without
  a kept pin, and the pass fails.
- ``record`` refuses a failed write. A kept file linked before that failure
  stays in place, with the fix naming
  ``eval cross-judge --close --rehearsal --run <run id>`` for the home,
  adding the file argument for a named file.
"""

import argparse
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, cast
from uuid import uuid4

import gideon
from gideon.evaluation import (
    assessments,
    baselines,
    challenger,
    cross_judge,
    generation,
    keeping,
    kepthome,
    pairing,
    ranked,
    rankmetrics,
    rankmetrics2,
    record,
    reference,
    research_door,
    research_qa_slice,
    runlists,
    sampling,
    span_grounding,
    stacks,
    treeconfig,
    width,
    window,
)
from gideon.evaluation import decision as decision_stats
from gideon.evaluation.assessments import Assessments
from gideon.evaluation.bound import bound_text
from gideon.evaluation.conditions import (
    ConditionsReader,
    describe,
    read_engine_conditions,
)
from gideon.evaluation.evalset import (
    SET_ROOT,
    EvalSetLoadResult,
    Finding,
    LoadedSet,
    load_set,
    print_findings,
    select_cases,
)
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.kept_answers import KeptPin
from gideon.evaluation.results import (
    LEFT_OUT_FIX,
    LEFT_OUT_KEY,
    LEFT_OUT_REASONS,
    CaseResult,
    ImageAccess,
    JSONValue,
    PartRunFacts,
    RunContext,
    SliceResult,
    no_checkpoint,
)
from gideon.evaluation.slices import (
    CONFIG_HASH_KEY,
    DEFINITION_KEY,
    DOOR_KEY,
    PARTS_KEY,
    QUERY_PLAN_KEY,
    REQUIRED_OVERRIDES_KEY,
    SLICE_RUNNERS,
    TURN_OVERRIDES_KEY,
    WIDTH_KEY,
    CallSurface,
    SliceSpec,
    is_plain_run,
    render_gate_fix,
)
from gideon.evaluation.turns import access, door, run
from gideon.host import (
    backuplock,
    courts,
    engine,
    images,
    models,
    nogpu,
    releasetag,
    report,
    site,
    stack,
    weights,
)
from gideon.host.index.lexical import live_index_job
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.render.owui import GENERAL_MODEL_ID
from gideon.host.render.services.model_server import has_reranker
from gideon.host.report import Problem, StageResult, print_stage, refusal
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost
from gideon.turn.research import (
    INSTRUCTION,
    INSTRUCTION_IDS,
    RESEARCH_CONFIG,
    SAMPLING,
    SAMPLING_IDS,
    THINKING_BUDGET,
    ThinkingArm,
    valid_instruction,
    valid_sampling,
    valid_thinking_budget,
)

_COMMAND: Final[str] = "eval run"
_MANUAL_KIND: Final[str] = "manual"
_SMOKE_KIND: Final[str] = "smoke"
# The nightly kind runs its ordered suites in one process under one engine-lock claim.
NIGHTLY_KIND: Final[str] = "nightly"
CANDIDATE_KIND: Final[str] = "candidate"
WEEKLY_KIND: Final[str] = "weekly-off"
_DECISION_KIND: Final[str] = "decision"
_KINDS: Final[frozenset[str]] = frozenset({
    _MANUAL_KIND, _SMOKE_KIND, NIGHTLY_KIND, CANDIDATE_KIND, WEEKLY_KIND, _DECISION_KIND,
})
"""The kind words the mode's rules are written for; a word the parser offers outside them is a test failure."""
NIGHTLY_LOCK_POLL_SECONDS: Final[int] = 60
_LOAD_FIX: Final[str] = "Correct every listed eval-set finding, then retry."
_WEEKLY_KEY: Final[str] = "weekly"
_NO_GPU_FIX: Final[str] = "Run the evaluation on a GPU host, then retry."
_UNSIGNED_RESULT_FIX: Final[str] = "The runner must select through the loader, then retry."
_TUNING_RESULT_FIX: Final[str] = "The runner must select through the loader's tuning_cases, then retry."
_LEFT_OUT_RESULT_FIX: Final[str] = (
    "Correct the runner to leave out only counted cases with registered reasons and no result rows, then retry."
)
_WINDOW_START_FIX: Final[str] = "Start the run at the window's opening, then retry."
_LOSES_FIX: Final[str] = "A change that loses is not adopted; keep the default."
_PARTIAL_DETAIL: Final[str] = "partial: aborted at the window's end, nothing kept"
# A set outside the release is never written to the release's run record.
_SET_SKIP_ROW: Final[StageResult] = StageResult(
    "record", True, "skipped — a set outside the release is never recorded", ""
)


def _slice_fix() -> str:
    return f"Run {report.command('eval run --slice extraction')}."


@dataclass(frozen=True, slots=True)
class _Mode:
    """The run kind and the rules it gives an ordinary or challenger pass."""

    kind: str
    challenger: bool

    def judgement(self, started: datetime, timezone: str) -> window.WindowJudgement:
        """Choose the run kind's window and deadline."""

        if self.pairs:
            return window.decision_judgement(started, timezone)
        if self.kind == NIGHTLY_KIND:
            return window.nightly_judgement(started, timezone)
        if self.kind == WEEKLY_KIND:
            return window.weekly_judgement(started, timezone)
        return window.window_judgement(started, timezone)

    @property
    def allows_any_hour(self) -> bool:
        """The any-hour allowance sizes a person's run, not a decision repeat or a scheduled nightly."""

        return self.kind in {_MANUAL_KIND, _SMOKE_KIND}

    @property
    def waits_for_engine_lock(self) -> bool:
        """The scheduled kinds wait for a held engine lock until their deadline."""

        return self.kind in {NIGHTLY_KIND, WEEKLY_KIND}

    @property
    def owns_list(self) -> bool:
        """Whether this kind supplies its own ordered list of passes."""

        return self.kind in {CANDIDATE_KIND, WEEKLY_KIND}

    @property
    def pairs(self) -> bool:
        """Whether the run pairs against a recorded comparand."""

        return self.kind == _DECISION_KIND

    @property
    def kind_flags(self) -> str:
        """The kind's fragment of the retry flags; a decision run's are its own pair."""

        return "" if self.kind in {_MANUAL_KIND, _DECISION_KIND} else f" --kind {self.kind}"

    @property
    def admits_challenger(self) -> bool:
        """Whether a challenger pair runs under this kind."""

        return self.kind in {_MANUAL_KIND, NIGHTLY_KIND}


def _challenger_retry(flags: str) -> str:
    """The challenger pair's one command, which names no slice."""

    return f"eval run --challenger --stack {CI_STACK}{flags}"


def _keep_flag(path: str | None) -> str:
    if path is None:
        return ""
    return " --keep" if path == keeping.KEEP_HOME else " --keep <file>"


@dataclass(frozen=True, slots=True)
class _Request:
    """The selected slice, flags, and commands printed by their fixes.

    An omitted ``width`` uses the release default on wide slices.
    """

    slice_name: object
    mode: _Mode
    paths: stacks.StackPaths
    force: bool
    against: object
    ranked_path: object
    set_root: Path
    supplied_set: bool
    command_flags: str
    paired_problem: Problem | None
    generation_name: object = None
    assessed_path: str | None = None
    baseline: str | None = None
    retrieval_overrides: Mapping[str, JSONValue] | None = None
    arm_flags: str = ""
    unsigned: bool = False
    tuning: bool = False
    thinking_budget: ThinkingArm = None
    sampling: str | None = None
    instruction: str | None = None
    keep_path: str | None = None
    width: int | None = None
    admission: window.WindowJudgement | None = None
    unnamed: bool = False
    reader: treeconfig.Reader = treeconfig.IN_PROCESS

    def pinned_plan(self, slice_spec: SliceSpec) -> Literal["on", "off"] | None | Problem:
        """Read the plan a Research run must send when it decides engine admission."""

        if not slice_spec.plan_decides_engine or (slice_spec.accepts_ranked and self.ranked_path is not None):
            return None
        return baselines.effective_query_plan(self.retrieval_overrides, reader=self.reader)

    def run_surfaces(self, slice_spec: SliceSpec) -> frozenset[CallSurface] | Problem:
        plan = self.pinned_plan(slice_spec)
        if isinstance(plan, Problem):
            return plan
        return slice_spec.run_surfaces(
            has_ranked=self.ranked_path is not None, query_plan_on=plan == "on",
        )

    def effective_width(self, slice_spec: SliceSpec) -> int:
        if not slice_spec.wide:
            return 1
        return engine.EVAL_WIDTH if self.width is None else self.width

    def width_flag(self, names: Iterable[str]) -> str:
        """An explicit width, kept on a suite retry whose suites include a wide one."""

        wide = any(spec is not None and spec.wide for spec in map(SLICE_RUNNERS.get, names))
        return f" --width {self.width}" if self.width is not None and wide else ""

    def retry_command(
        self, *, slice_spec: SliceSpec | None = None, flags: str | None = None,
    ) -> str:
        command_flags = self.command_flags if flags is None else flags
        if self.mode.kind == WEEKLY_KIND:
            # A pass retry runs the same configuration once by hand.
            command_flags = command_flags.replace(self.mode.kind_flags, "", 1)
        if self.mode.owns_list and slice_spec is not None:
            surfaces = self.run_surfaces(slice_spec)
            if not isinstance(surfaces, Problem) and CallSurface.ENGINE not in surfaces:
                # One engine-free pass is a list the engine-free rule refuses --force on.
                command_flags = command_flags.replace(" --force", "", 1)
        keep_flag = _keep_flag(self.keep_path)
        if self.mode.challenger:
            return _challenger_retry(command_flags + keep_flag)
        ranked_flag = (
            " --ranked <file>"
            if slice_spec is not None and slice_spec.accepts_ranked and self.ranked_path is not None
            else ""
        )
        assessed_flag = (
            " --assessed <file>"
            if (
                self.assessed_path is not None
                and slice_spec is not None
                and slice_spec.accepts_assessments
            )
            else ""
        )
        # A supplied set is reprinted as a placeholder, never its path, so a
        # retry neither scores the release's set nor records in its place.
        set_flag = " --set <dir>" if self.supplied_set else ""
        width_flag = (
            f" --width {self.width}"
            if self.width is not None and slice_spec is not None and slice_spec.wide
            else ""
        )
        return (
            f"eval run --slice {self.slice_name}{set_flag}{ranked_flag}{assessed_flag}"
            f"{command_flags}{width_flag}{keep_flag}"
        )

    def challenger_retry_fix(self, slice_spec: SliceSpec | None = None) -> str:
        return f"Run {report.command(self.retry_command(slice_spec=slice_spec))}, then retry."

    def record_root_fix(self, slice_spec: SliceSpec) -> str:
        return (
            f"Run {report.command(self.retry_command(slice_spec=slice_spec))} "
            "as root with the stack up, then retry."
        )

    def engine_lock_label(self) -> str:
        flags = self.command_flags if self.mode.challenger else f" --stack {self.paths.name}"
        return report.command_name(self.retry_command(flags=flags))


@dataclass(frozen=True, slots=True)
class _Seams:
    """The host paths and injected operations available to every pass."""

    host: Host
    checkout: Path
    rendered_dir: PathLike
    site_path: PathLike
    models_path: PathLike
    models_root: PathLike
    court_path: Path
    clock: Callable[[], datetime]
    conditions: ConditionsReader
    sleep: Callable[[float], None]
    lock_claim: "_EngineLockClaim"
    kept_home: kepthome.Home
    reader: treeconfig.Reader = treeconfig.IN_PROCESS


@dataclass(frozen=True, slots=True)
class _Pass:
    """The identity and arm facts of one pass through the stages."""

    run_id: str
    prompt_id: str | None = None
    subject_change: Callable[[RunContext, str], RunContext] | None = None
    overrides: Mapping[str, object] | None = None


def _resolve_mode(args: argparse.Namespace, slice_name: object) -> tuple[_Mode, Problem | None]:
    """Read mode flags once and report incompatible paired flags."""

    kind = getattr(args, "kind", _MANUAL_KIND)
    decision = bool(getattr(args, "decision", False))
    against = getattr(args, "against", None)
    challenger_mode = bool(getattr(args, "challenger", False))
    mode = _Mode(kind, challenger_mode)
    if decision and not challenger_mode and not mode.owns_list:
        mode = _Mode(_DECISION_KIND, False)
    label = slice_name if isinstance(slice_name, str) and slice_name else "<name>"
    return mode, _paired_flag_problem(label, decision=decision, against=against, kind=kind)


def _slice_names(value: object) -> tuple[str, ...]:
    """Read absent, hand-built, or parser-supplied slice names in order."""

    if isinstance(value, str):
        return (value,)
    if isinstance(value, list):
        return tuple(value)
    return ()


@dataclass(frozen=True, slots=True)
class _RecordFacts:
    """The profile and provenance needed to write a run row."""

    hardware_profile: str
    git_sha: str | None
    git_dirty: bool | None


@dataclass(frozen=True, slots=True)
class _ResearchPreparation:
    """The Research turn settings, report detail, and overrides to record."""

    turn_overrides: Mapping[str, JSONValue] | None
    research_ids: tuple[str | None, str | None]
    expected_config_hash: str
    overrides: Mapping[str, object]
    detail: str
    override_keys: tuple[str, ...]
    part_facts: Mapping[str, PartRunFacts]


@dataclass(frozen=True, slots=True)
class _Prepared:
    """The context and record inputs resolved before a slice runs.

    ``record`` is None for a set outside the release, which the record stage
    skips.
    """

    served_model_name: str | None
    turns: access.TurnAccess | None
    ranked: Mapping[str, tuple[rankmetrics.Coordinates, ...]] | None
    checkpoint: Callable[[], None]
    started: datetime
    forced: bool
    overrides: Mapping[str, object]
    record: _RecordFacts | None
    image: ImageAccess | None = None
    generation: GenerationAccess | None = None
    assessments: Assessments | None = None
    judge_retry: sampling.HeldSet | None = None
    support_prompt_id: str | None = None
    turn_overrides: Mapping[str, JSONValue] | None = None
    research_ids: tuple[str | None, str | None] = (None, None)
    turn_generation: str | None = None
    expected_config_hash: str | None = None
    override_keys: tuple[str, ...] = ()
    part_facts: Mapping[str, PartRunFacts] = field(default_factory=dict)
    keep_path: Path | kepthome.Home | None = None
    web_search_enabled: bool = True


@dataclass(frozen=True, slots=True)
class _Skipped:
    """The reason a suite skips during preparation."""

    detail: str


@dataclass(slots=True)
class _EngineLockClaim:
    """Whether this command, rather than a caller, took the engine lock."""

    taken: bool = False


@dataclass(frozen=True, slots=True)
class _RecordOutcome:
    """Whether the record stage refused, and whether it wrote rows at all.

    A skipped record — a set outside the release — leaves the command running
    but writes no run row, so no later fix may name a run id that does not
    exist.
    """

    ok: bool
    written: bool


@dataclass(frozen=True, slots=True)
class _RunBodyOutcome:
    """The pass exit code and whether its row can anchor another pass."""

    exit_code: int
    written: bool = False
    partial: bool = False
    skipped: bool = False


@dataclass(frozen=True, slots=True)
class _RunRepeats:
    """The kept results and counts needed to report a bounded run."""

    result: SliceResult
    requested_repeats: int
    completed_repeats: int
    overrun: datetime | None

    @property
    def partial(self) -> bool:
        """Whether the run reached its deadline before every repeat completed."""

        return self.overrun is not None


def load_set_with_courts(
    set_root: Path,
    *,
    court_path: Path,
    host: Host | None,
) -> EvalSetLoadResult:
    court_result = courts.load_court_map(court_path, host=host)
    if not court_result.ok or court_result.court_map is None:
        details = "; ".join(error.problem for error in court_result.errors)
        return EvalSetLoadResult(
            findings=(
                Finding(
                    court_path.as_posix(),
                    None,
                    0,
                    details or "court map could not be loaded",
                    "Restore courts.yaml from the release checkout, then retry.",
                ),
            )
        )
    return load_set(set_root, court_result.court_map.courts)


def _run_repeats(
    spec: SliceSpec,
    loaded: LoadedSet,
    slice_name: str,
    context: RunContext,
    *,
    mode: _Mode,
) -> _RunRepeats:
    """Call the runner inside the run's deadline and keep only completed calls.

    A decision run calls the runner once per repeat, relabelling each call's
    results with its repeat number, since the runner itself runs one repeat;
    an ordinary run is one call whose results keep the runner's numbering. The
    checkpoint is called before and after every call, so a call whose last turn
    crossed the deadline is discarded rather than kept: work past the window's
    end never reaches a record. The overrun ends the loop here and is never
    re-raised, so the completed repeats are still recorded and gated.
    """

    requested = decision_stats.DECISION_REPEATS if mode.pairs else spec.repeats
    calls = requested if mode.pairs else 1
    completed: list[SliceResult] = []
    kept_results: list[CaseResult] = []
    report_lines: list[str] = []
    overrun: datetime | None = None

    for repeat in range(1, calls + 1):
        try:
            context.checkpoint()
            result = spec.runner(loaded, slice_name, context)
            context.checkpoint()
        except window.WindowOverrun as exc:
            overrun = exc.end
            break
        completed.append(result)
        if mode.pairs:
            kept_results.extend(replace(case, repeat=repeat) for case in result.results)
            verdict = "pass" if result.verdict else "fail"
            report_lines.append(f"repeat {repeat} of {requested}: {verdict}\n")
            report_lines.append(result.report)
            if result.report and not result.report.endswith("\n"):
                report_lines.append("\n")

    if mode.pairs:
        # Zero tolerance holds on every repeat: one failing repeat fails the run.
        return _RunRepeats(
            SliceResult(
                verdict=bool(completed) and all(repeat.verdict for repeat in completed),
                report="".join(report_lines),
                results=tuple(kept_results),
                gated_cases=completed[0].gated_cases if completed and overrun is None else None,
                left_out={
                    case_id: reason
                    for repeat in completed
                    for case_id, reason in repeat.left_out.items()
                },
            ),
            requested,
            len(completed),
            overrun,
        )
    if completed:
        return _RunRepeats(completed[0], requested, requested, None)
    return _RunRepeats(SliceResult(False, "", ()), requested, 0, overrun)


def _gate(
    slice_result: SliceResult, slice_spec: SliceSpec, *,
    partial: bool, turns_dir: PathLike,
) -> bool:
    """Print the gate from the slice verdict, counted cases, and gate texts.

    The gate of a slice that keeps no reference; ``_reference_gate`` is the
    other. The tripwire in ``tests/test_judge_never_gates.py`` reads this
    function's attributes and keeps score, metrics, judge fields, and case
    results out of the gate. A partial run kept nothing, so its row names the
    abort rather than a verdict the slice never reached.
    """

    if partial:
        print_stage(StageResult("gate", False, _PARTIAL_DETAIL, _WINDOW_START_FIX))
        return False
    bounds_ok = slice_result.verdict
    detail = slice_spec.gate_pass if bounds_ok else slice_spec.gate_fail
    if slice_result.gated_cases is not None:
        detail += f"; {bound_text(slice_result.gated_cases, bounds_ok)}"
    fix = "" if bounds_ok else render_gate_fix(slice_spec, turns_dir=turns_dir)
    print_stage(StageResult("gate", bounds_ok, detail, fix))
    return bounds_ok


def _verdict_word(slice_result: SliceResult, *, partial: bool) -> str:
    """Return the word of the run's one ``verdict`` line, which a release's reference check reads.

    The word is the slice's own gate, never the comparison's, so it reads
    ``pass`` beside a regressed or other-version reference. A partial run reads
    ``FAIL`` even when its completed repeats passed: ``verdict pass`` never
    appears on a run that did not finish.
    """

    return "pass" if slice_result.verdict and not partial else "FAIL"


def _reference_arm_reason(request: _Request) -> str:
    """Name the kind of arm or selection without printing its value."""

    for active, kind in (
        (request.unsigned, "an --unsigned selection"),
        (request.tuning, "a --tuning selection"),
        (request.ranked_path is not None, "a ranked-file selection"),
        (request.assessed_path is not None, "an assessments-file selection"),
        (request.thinking_budget is not None, "a thinking-budget arm"),
        (request.sampling is not None, "a sampling arm"),
        (request.instruction is not None, "an instruction arm"),
        (request.baseline is not None, "a baseline arm"),
        (request.mode.challenger, "a challenger arm"),
    ):
        if active:
            return f"run uses {kind}"
    return "run uses an override arm"


def _compare_reference(
    loaded: LoadedSet,
    slice_name: str,
    slice_result: SliceResult,
    slice_spec: SliceSpec,
    *,
    request: _Request,
    prepared: _Prepared,
    checkout: Path,
    host: Host,
    rendered_dir: PathLike,
) -> tuple[reference.Comparison, str, bool]:
    """Compare the run with the slice's committed reference and print its lines.

    Returns the comparison, the reference's set version (empty when absent),
    and whether a generation mismatch skipped comparison. Verdicts are folded
    by case and repeat, with the registry's ceiling cases counted separately.
    Every outcome carries the runner's left-out ids for the gate row.
    """

    left_out = tuple(sorted(slice_result.left_out))
    if slice_spec.door_facts_key is not None and not is_plain_run(slice_spec, prepared.overrides):
        print("reference: uncompared")
        print(f"reference reason: {_reference_arm_reason(request)}")
        return replace(reference.UNCOMPARED, left_out=left_out), "", False

    reference_result = reference.read_reference(
        checkout,
        slice_name,
        loaded.slice_lists[slice_name],
        loaded.version,
        host=host,
    )
    loaded_reference = reference_result.reference
    reference_files = () if loaded_reference is None else loaded_reference.files
    reference_version = reference_files[0].eval_set_version if reference_files else ""
    reference_generation = (
        reference.reference_generation(loaded_reference)
        if (
            slice_spec.research_reference and reference_result.ok
            and loaded_reference is not None and reference_version == loaded.version
        )
        else None
    )
    run_generation = None if prepared.generation is None else prepared.generation.name
    if reference_result.findings:
        print_findings(reference_result.findings)
        comparison = reference.Comparison("malformed", None, (), (), (), (), False, left_out=left_out)
    elif reference_generation is not None and reference_generation != run_generation:
        print("reference: uncompared")
        print(f"reference reason: reference generation {reference_generation} differs from the run generation")
        if request.mode.kind == CANDIDATE_KIND and run_generation is not None:
            prior = record.read_prior_candidate(
                host, rendered_dir, slice_name=slice_name, stack_name=request.paths.name,
                generation_id=run_generation, set_digest=loaded.digest, before=prepared.started,
            )
            if isinstance(prior, Problem):
                print(f"prior candidate: unread ({prior.problem})")
            elif prior is None:
                print("prior candidate: none")
            else:
                print(f"prior candidate: {prior.run_id}, started {prior.started_at.date().isoformat()}")
        return replace(reference.UNCOMPARED, left_out=left_out), reference_version, True
    else:
        current = reference.fold_repeats(
            tuple(
                (result.case_id, result.repeat, result.verdict)
                for result in slice_result.results
            )
        )
        comparison = reference.compare_reference(
            loaded_reference,
            current,
            loaded.version,
            ceiling_cases=(
                slice_spec.ceiling_cases(loaded, slice_name)
                if slice_spec.ceiling_cases is not None else ()
            ),
            left_out=left_out,
        )

    print(f"reference: {comparison.outcome}")
    if reference_files:
        print(f"reference tag {reference_files[0].tag}")
        print(f"reference version {reference_version}")
    for name, ids in (
        ("regressed", comparison.regressed),
        ("gained", comparison.gained),
        ("new", comparison.new),
        ("dropped", comparison.dropped),
        ("ceiling", comparison.ceiling),
    ):
        if ids:
            print(f"{name} {' '.join(ids)}")
    return comparison, reference_version, False


def _reference_command(run_id: str) -> str:
    return report.command(f"eval reference --run {run_id}")


def _reference_detail(
    comparison: reference.Comparison,
    *,
    slice_name: str,
    set_version: str,
    reference_version: str,
    run_id: str,
    written: bool,
    regression_fails_gate: bool,
    rerecord_generation: bool,
) -> str:
    """Word the reference half of a gate row from the comparison and slice policy.

    Shared by ``_reference_gate`` and ``_decision_gate`` and walked by the
    tripwire beside them, since a gate's reads include its helpers'.
    """

    if comparison.outcome == "absent":
        return f"no reference for {slice_name}"
    if comparison.outcome == "malformed":
        return "reference malformed"
    if comparison.outcome == "other-version":
        return f"reference is for {reference_version}, not {set_version}"
    if comparison.outcome == "uncompared":
        detail = "reference uncompared"
        offer_rerecord = rerecord_generation
    elif comparison.regressed:
        count = len(comparison.regressed)
        noun = "regression" if count == 1 else "regressions"
        detail = f"{count} {noun} against {comparison.tag}"
        if not regression_fails_gate:
            detail += "; regressions are reported and not gated"
        return detail
    else:
        detail = f"no regression against {comparison.tag}"
        offer_rerecord = comparison.outcome == "stale"
    if offer_rerecord and written:
        detail += f"; {LEFT_OUT_FIX}" if comparison.left_out else f"; re-record with {_reference_command(run_id)}"
    return detail


def _reference_fix(
    comparison: reference.Comparison,
    *,
    run_id: str,
    written: bool,
    record_root_fix: str,
    regression_fails_gate: bool,
) -> str:
    """Return the fix for a failing reference half, or empty when it held."""

    if regression_fails_gate and comparison.regressed:
        return reference.REGRESSION_FIX
    if comparison.outcome == "other-version":
        if written:
            if comparison.left_out:
                return LEFT_OUT_FIX
            return f"Run {_reference_command(run_id)} as root with the stack up, then retry."
        return record_root_fix
    if comparison.outcome == "malformed":
        return reference.SLICE_REPAIR_FIX
    return ""


def _reference_gate(
    slice_result: SliceResult,
    slice_spec: SliceSpec,
    comparison: reference.Comparison,
    *,
    slice_name: str,
    set_version: str,
    reference_version: str,
    run_id: str,
    written: bool,
    record_root_fix: str,
    partial: bool,
    turns_dir: PathLike,
    rerecord_generation: bool = False,
) -> bool:
    """Print the gate of a slice that compares against its reference.

    Walked by ``tests/test_judge_never_gates.py`` beside ``_gate``: beyond the
    slice verdict and the spec's gate texts it reads the regression policy and
    the comparison, which ``_compare_reference`` folds from per-case verdicts.
    """

    if partial:
        print_stage(StageResult("gate", False, _PARTIAL_DETAIL, _WINDOW_START_FIX))
        return False
    bounds_ok = slice_result.verdict
    comparison_refused = comparison.outcome in {"other-version", "malformed"}
    gate_verdict = bounds_ok and not comparison_refused and not (
        slice_spec.regression_fails_gate and comparison.regressed
    )

    all_left_out = bool(comparison.left_out) and slice_result.gated_cases == 0
    bounds_detail = slice_spec.gate_pass if bounds_ok else slice_spec.gate_fail
    if all_left_out:
        bounds_detail = "no case ran because every counted case was left out"
    elif comparison.left_out:
        # The spec's text speaks of every case, so the row says how many never ran.
        bounds_detail += f"; {len(comparison.left_out)} left out and not run"
    if slice_result.gated_cases is not None:
        bounds_detail += f"; {bound_text(slice_result.gated_cases, bounds_ok)}"
    reference_detail = _reference_detail(
        comparison,
        slice_name=slice_name,
        set_version=set_version,
        reference_version=reference_version,
        run_id=run_id,
        written=written,
        regression_fails_gate=slice_spec.regression_fails_gate,
        rerecord_generation=rerecord_generation,
    )
    fixes: list[str] = []
    if not bounds_ok:
        fixes.append(LEFT_OUT_FIX if all_left_out else render_gate_fix(slice_spec, turns_dir=turns_dir))
    reference_fix = _reference_fix(
        comparison,
        run_id=run_id,
        written=written,
        record_root_fix=record_root_fix,
        regression_fails_gate=slice_spec.regression_fails_gate,
    )
    if reference_fix and reference_fix not in fixes:
        fixes.append(reference_fix)

    print_stage(
        StageResult(
            "gate",
            gate_verdict,
            f"{bounds_detail}; {reference_detail}",
            "; ".join(fixes),
        )
    )
    return gate_verdict


def _decision_gate(
    slice_result: SliceResult,
    slice_spec: SliceSpec,
    comparison: reference.Comparison | None,
    paired: decision_stats.PairedDecision,
    run_result: _RunRepeats,
    *,
    slice_name: str,
    set_version: str,
    reference_version: str,
    run_id: str,
    written: bool,
    record_root_fix: str,
    turns_dir: PathLike,
    rerecord_generation: bool = False,
) -> bool:
    """Print the gate of a decision run: bounds, reference, decision, completion.

    Walked by ``tests/test_judge_never_gates.py`` beside the other two gates:
    beyond the reference gate's reads it reads the decision's verdict word and
    the run's repeat counts alone, never a paired figure, so an interval can
    reject a change but no judge-derived value can reach the gate. The slice
    verdict is already every repeat's, so a bound broken on any one repeat
    fails the run whatever the interval says. The fix is the first failing
    half's.
    """

    bounds_ok = slice_result.verdict
    reference_ok = comparison is None or (
        comparison.outcome not in {"other-version", "malformed"}
        and not (slice_spec.regression_fails_gate and comparison.regressed)
    )
    loses = paired.verdict == decision_stats.LOSES
    gate_verdict = bounds_ok and reference_ok and not loses and not run_result.partial

    bounds_detail = slice_spec.gate_pass if bounds_ok else slice_spec.gate_fail
    if slice_result.gated_cases is not None and not run_result.partial:
        bounds_detail += f"; {bound_text(slice_result.gated_cases, bounds_ok)}"
    if comparison is None:
        reference_detail = f"{slice_name} keeps no reference"
    else:
        reference_detail = _reference_detail(
            comparison,
            slice_name=slice_name,
            set_version=set_version,
            reference_version=reference_version,
            run_id=run_id,
            written=written,
            regression_fails_gate=slice_spec.regression_fails_gate,
            rerecord_generation=rerecord_generation,
        )
    detail = f"{bounds_detail}; {reference_detail}; decision {paired.verdict}"
    if run_result.partial:
        detail += (
            f"; partial: aborted at the window's end after {run_result.completed_repeats} "
            f"of {run_result.requested_repeats} repeats"
        )

    if not bounds_ok:
        fix = render_gate_fix(slice_spec, turns_dir=turns_dir)
    elif comparison is not None and not reference_ok:
        fix = _reference_fix(
            comparison,
            run_id=run_id,
            written=written,
            record_root_fix=record_root_fix,
            regression_fails_gate=slice_spec.regression_fails_gate,
        )
    elif loses:
        fix = _LOSES_FIX
    elif run_result.partial:
        fix = _WINDOW_START_FIX
    else:
        fix = ""

    print_stage(StageResult("gate", gate_verdict, detail, fix))
    return gate_verdict


def git_fix(checkout: str) -> str:
    """Show how to read git provenance as the checkout owner."""

    return (
        f"Run git -c safe.directory={checkout} -C {checkout} rev-parse HEAD and "
        f"git -c safe.directory={checkout} -C {checkout} status --porcelain as the checkout owner, then retry."
    )


def git_argv(checkout: PathLike, *arguments: str) -> list[str]:
    """Build one git probe argv with the checkout's safe-directory grant."""

    checkout_text = str(checkout)
    return [
        "git",
        "-c",
        f"safe.directory={checkout_text}",
        "-C",
        checkout_text,
        *arguments,
    ]


def provenance(
    io: Host, checkout: Path
) -> tuple[tuple[str | None, bool | None] | None, str | None]:
    """Read commit and dirty state, or return a record-stage refusal."""

    checkout_text = str(checkout)
    try:
        if not io.exists(checkout / ".git"):
            marker = releasetag.read_marker(checkout)
            if isinstance(marker, Problem):
                return None, marker.fix
            if marker is None:
                return (None, None), None
            return (marker.commit, False), None
        commit = io.run(git_argv(checkout, "rev-parse", "HEAD"))
    except (OSError, subprocess.SubprocessError):
        return None, git_fix(checkout_text)
    if commit.returncode != 0 or not commit.stdout.strip():
        return None, git_fix(checkout_text)

    try:
        status = io.run(git_argv(checkout, "status", "--porcelain"))
    except (OSError, subprocess.SubprocessError):
        return None, git_fix(checkout_text)
    if status.returncode != 0:
        return None, git_fix(checkout_text)
    return (commit.stdout.strip(), bool(status.stdout.splitlines())), None


def _waited_duration(started: datetime, finished: datetime) -> str:
    """Describe the time spent waiting for the engine lock in hours and minutes."""

    seconds = max(0, int((finished - started).total_seconds()))
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours} h {minutes} min"


def _holder_text(holder: backuplock.Record | None) -> str:
    # A holder between its flock and its write has no record yet, and is waited on.
    if holder is None:
        return "another gideon command (record unreadable)"
    return f"{holder.command} (pid {holder.pid})"


def _ranked_forbidden_fix(slice_name: str) -> str:
    return f"Remove --ranked when running --slice {slice_name}, then retry."


def _paired_flag_problem(
    slice_name: str, *, decision: bool, against: object, kind: str
) -> Problem | None:
    if decision and (not isinstance(against, str) or not against):
        retry = f"eval run --slice {slice_name} --decision --against <run id>"
        return Problem(
            "--decision requires --against",
            f"Run {report.command(retry)}, then retry.",
        )
    if against is not None and not decision:
        return Problem("--against requires --decision", "Remove --against or add --decision, then retry.")
    if decision and kind != _MANUAL_KIND:
        # A decision run's record carries the word decision, so another word would be lost.
        return Problem(
            f"--decision records its own kind, not {kind!r}",
            f"Remove --kind {kind} when running --decision, then retry.",
        )
    return None


def _suite_command(names: tuple[str, ...], flags: str) -> str:
    return _COMMAND + "".join(f" --slice {name}" for name in names) + flags


def _suite_problem(
    names: tuple[str, ...], mode: _Mode, command_flags: str, nightly_flags: str, *, supplied_set: bool,
) -> Problem | None:
    """Refuse repeated names or multiple names for a single-slice run.

    ``command_flags`` are the run's own retry flags; ``nightly_flags`` the same
    run's under the nightly kind. A supplied set is reprinted as its placeholder,
    so a retry never scores the release's set.
    """

    unique = tuple(dict.fromkeys(names))
    accepts_list = mode.kind == NIGHTLY_KIND or mode.owns_list
    flags = command_flags if len(unique) == 1 or accepts_list else nightly_flags
    set_flag = " --set <dir>" if supplied_set else ""
    retry = _suite_command(unique, set_flag + flags)
    if len(unique) != len(names):
        return Problem(
            "a slice was named more than once",
            f"Run {report.command(retry)}, then retry.",
        )
    if len(names) > 1 and not accepts_list:
        return Problem(
            "more than one --slice requires --kind nightly",
            f"Run {report.command(retry)}, then retry.",
        )
    return None


def _width_flag_problem(
    args: argparse.Namespace, names: tuple[str, ...], mode: _Mode, requested: int, flags: str,
    *, expanded: tuple[str, ...] | None = None,
) -> Problem | None:
    """Refuse width against the whole selection before it can print a row.

    A list kind judges ``expanded``, the suites its list runs, and its retry
    reprints the caller's own selection, so an unnamed list stays unnamed.
    """

    judged = names if expanded is None else expanded
    wide = not mode.challenger and any(
        spec is not None and spec.wide for spec in map(SLICE_RUNNERS.get, judged)
    )
    ceiling = engine.CONCURRENT_SESSIONS_CEILING
    if type(requested) is not int or not 1 <= requested <= ceiling:
        detail = f"--width must be an integer from 1 to {ceiling}"
    elif wide:
        return None
    elif mode.challenger:
        detail = "--width cannot be combined with --challenger, which runs serially"
    elif len(names) == 1:
        detail = f"--width is not valid for slice {names[0]!r}"
    elif names:
        detail = f"--width requires a wide slice among {', '.join(map(repr, names))}"
    else:
        detail = "--width requires a wide slice"

    if mode.challenger:
        retry = _challenger_retry(flags)
    else:
        listed = names if mode.owns_list else names or ("guardrails",)
        retry = "eval run" + "".join(f" --slice {name}" for name in listed)
        for flag, placeholder in (("set", "<dir>"), ("ranked", "<file>"), ("assessed", "<file>")):
            if getattr(args, flag, None) is not None:
                retry += f" --{flag} {placeholder}"
        retry += _keep_flag(getattr(args, "keep", None)) + flags
        if wide:
            retry += f" --width {engine.EVAL_WIDTH}"
    return Problem(detail, f"Run {report.command(retry)}, then retry.")


def _selection_flag_problem(
    names: tuple[str, ...], mode: _Mode, flags: str, *,
    unsigned: bool, tuning: bool, supplied_set: bool, stack_flag: str, named_arm: bool,
) -> Problem | None:
    """Refuse selection flags before a slice or nightly suite starts.

    ``flags`` are the run's override, stack, and engine flags. A fix keeps the
    selection flag and reprints one manual run per slice, so following it never
    reads a held-out case or an unsigned case the run did not ask for.
    """

    if not (unsigned or tuning):
        return None
    flag = "--unsigned" if unsigned else "--tuning"
    set_flag = " --set <dir>" if supplied_set else ""

    def manual(selection: str) -> str:
        return " and ".join(
            report.command(f"eval run --slice {name}{set_flag}{flags} {selection}")
            # A slice named twice is printed once, so the fix never runs it twice.
            for name in dict.fromkeys(names or ("<name>",))
        )

    slice_names = ", ".join(repr(name) for name in names) or "'<name>'"
    denied = next(
        (name for name in names if name in SLICE_RUNNERS and not SLICE_RUNNERS[name].accepts_selection),
        None,
    )
    if denied is not None and named_arm:
        retry = report.command(f"eval run --slice {denied}{set_flag}{flags}")
        return Problem(f"{flag} is not valid for slice {denied!r}", f"Run {retry}, then retry.")
    if unsigned and tuning:
        return Problem(
            f"--unsigned and --tuning cannot be combined for slice {slice_names}",
            f"Run {manual('--unsigned')} or {manual('--tuning')}, then retry.",
        )
    if denied is not None:
        if mode.owns_list:
            retry = _suite_command(names, stack_flag + mode.kind_flags)
            return Problem(f"{flag} is not valid for slice {denied!r}", f"Run {report.command(retry)}, then retry.")
        return Problem(
            f"{flag} is not valid for slice {denied!r}",
            f"Remove {flag} when running --slice {denied}, then retry.",
        )
    if mode.pairs:
        detail = f"{flag} cannot be combined with --decision for slice {slice_names}"
    elif mode.kind != _MANUAL_KIND:
        detail = f"{flag} requires --kind manual for slice {slice_names}"
    elif len(names) > 1:
        # Checked here, before the suite rule, whose fix would name a nightly
        # run that reads every case the flag was given to leave out.
        detail = f"{flag} runs one slice at a time, not {slice_names}"
    else:
        return None
    return Problem(detail, f"Run {manual(flag)}, then retry.")


def _flag_problem(
    request: _Request,
    slice_spec: SliceSpec | None,
    *,
    surfaces: frozenset[CallSurface] | None = None,
) -> Problem | None:
    """Refuse a flag the named slice cannot honour.

    A slice no registry entry names is left to ``load``, whose refusal lists
    the slices the set has, so a flag never masks the real mistake.
    """

    if slice_spec is None:
        return None
    slice_name = cast(str, request.slice_name)
    if request.mode.pairs and slice_spec.decision is None:
        names = ", ".join(sorted(name for name, spec in SLICE_RUNNERS.items() if spec.decision))
        return Problem(
            f"slice {slice_name!r} has no decision metric",
            f"Choose a decision slice ({names}), then run "
            f"{report.command('eval run --slice <name> --decision --against <run id>')} and retry.",
        )
    resolved_surfaces = request.run_surfaces(slice_spec) if surfaces is None else surfaces
    if isinstance(resolved_surfaces, Problem):
        return resolved_surfaces
    if request.force and not request.mode.owns_list and CallSurface.ENGINE not in resolved_surfaces:
        return Problem(
            f"--force is not valid for slice {slice_name!r}, which does not reach the engine",
            f"Remove --force when running --slice {slice_name}, then retry.",
        )
    if request.generation_name is not None and CallSurface.STORES not in resolved_surfaces:
        return Problem(
            f"--generation is not valid for slice {slice_name!r}, which reads no generation",
            f"Remove --generation when running --slice {slice_name}, then retry.",
        )
    return None


def _baseline_flag_problem(
    args: argparse.Namespace, names: tuple[str, ...], flags: str, arm_flags: str,
    retrieval_overrides: Mapping[str, JSONValue] | None, *, reader: treeconfig.Reader,
) -> Problem | None:
    """Validate the arm's flags against the whole run before a nightly suite can start."""

    given = tuple(f"--{name}" for name in ("baseline", "override") if getattr(args, name, None))
    arm = " and ".join(given)
    retry = _suite_command(names, "")
    if getattr(args, "set", None) is not None:
        retry += " --set <dir>"
    if getattr(args, "assessed", None) is not None:
        retry += " --assessed <file>"

    def fix(retry_arm: str, overrides: Mapping[str, JSONValue] | None) -> str:
        retry_flags = flags
        if getattr(args, "force", False):
            query_plan_on: bool | Problem = False
            if any(
                (spec := SLICE_RUNNERS.get(name)) is not None and spec.plan_decides_engine
                for name in names
            ):
                query_plan_on = baselines.query_plan_on(overrides, reader=reader)
            if isinstance(query_plan_on, Problem):
                return query_plan_on.fix
            # Neither retry prints --ranked. A slice that does not call /turn
            # cannot accept the file, and the ranked refusal drops it.
            if not all(
                (spec := SLICE_RUNNERS.get(name)) is not None
                and CallSurface.ENGINE in spec.run_surfaces(has_ranked=False, query_plan_on=query_plan_on)
                for name in names
            ):
                retry_flags = flags.replace(" --force", "", 1)
        return f"Run {report.command(retry + retry_arm + retry_flags)}, then retry."

    if arm_flags:
        for name in names:
            spec = SLICE_RUNNERS.get(name)
            if spec is None or not spec.research_reference:
                verb = "is" if len(given) == 1 else "are"
                reason = (
                    "which runs under the shipped configuration"
                    if spec is not None and CallSurface.RESEARCH in spec.surfaces
                    else "which does not call /turn"
                )
                return Problem(
                    f"{arm} {verb} not valid for slice {name!r}, {reason}",
                    fix("", None),
                )
        if getattr(args, "ranked", None) is not None:
            return Problem(
                f"{arm} cannot be combined with --ranked",
                fix(arm_flags, retrieval_overrides),
            )

    def fix_required(key: str) -> str:
        baseline = getattr(args, "baseline", None)
        baseline_keys = () if baseline is None else baselines.BASELINES[baseline]
        if key in baseline_keys:
            baseline = None
        remaining = {
            name: value for name, value in (retrieval_overrides or {}).items()
            if name != key and (baseline is not None or name not in baseline_keys)
        }
        retry_arm = baselines.arm_flags(baseline, remaining, reader=reader)
        return fix(retry_arm or "", remaining if retry_arm is not None else None)

    for name in names:
        spec = SLICE_RUNNERS.get(name)
        if spec is None or CallSurface.RESEARCH not in spec.surfaces or (
            spec.accepts_ranked and getattr(args, "ranked", None) is not None
        ):
            continue
        for required_name, required in ((name, spec.required_overrides), *spec.part_required_overrides.items()):
            if not required:
                continue
            merged = baselines.merge_required_overrides(
                required_name, retrieval_overrides, required, retry_without=fix_required, reader=reader,
            )
            if isinstance(merged, Problem):
                return merged
    return None


def _thinking_budget_flag_problem(
    args: argparse.Namespace, names: tuple[str, ...], budget: object, flags: str,
) -> Problem | None:
    """Validate the thinking arm before any stage and offer manual retries."""

    supported = tuple(name for name, spec in SLICE_RUNNERS.items() if spec.accepts_thinking_budget)
    wanted = tuple(dict.fromkeys(names))
    retry_names = tuple(name for name in wanted if name in supported) or supported[:1]
    set_flag = " --set <dir>" if getattr(args, "set", None) is not None else ""
    valid = valid_thinking_budget(budget)
    retry_budget = budget if valid else "off"
    retry = " and ".join(
        report.command(f"eval run --slice {name}{set_flag} --thinking-budget {retry_budget}{flags}")
        for name in retry_names
    )
    fix = f"Run {retry}, then retry."
    if not valid:
        return Problem(f"--thinking-budget requires an integer from 1 to {RESEARCH_CONFIG['max_tokens']} or off", fix)
    for name in ("ranked", "baseline", "override", "challenger", "decision", SAMPLING, INSTRUCTION):
        value = getattr(args, name, None)
        if value is not None and value is not False:
            return Problem(f"--thinking-budget cannot be combined with --{name}", fix)
    denied = next((name for name in names if name not in supported), None)
    if denied is not None:
        return Problem(f"--thinking-budget is not valid for slice {denied!r}, which does not accept it", fix)
    if getattr(args, "kind", _MANUAL_KIND) != _MANUAL_KIND:
        return Problem("--thinking-budget requires --kind manual", fix)
    if getattr(args, "against", None) is not None:
        return Problem("--against requires --decision", fix)
    if not names:
        return Problem("--thinking-budget requires a slice", fix)
    if len(wanted) != len(names):
        return Problem("a slice was named more than once", fix)
    if len(names) > 1:
        return Problem("--thinking-budget runs one slice at a time", fix)
    return None


def _sampling_flag_problem(
    args: argparse.Namespace, names: tuple[str, ...], set_id: object, flags: str, *, selection: str,
) -> Problem | None:
    """Validate the sampling set and the slices that can run it."""

    return _research_id_flag_problem(
        args, names, flags, selection=selection, key=SAMPLING, registered=SAMPLING_IDS,
        arm_id=set_id if valid_sampling(set_id) else None,
        supported=tuple(name for name, spec in SLICE_RUNNERS.items() if spec.accepts_sampling),
    )


def _instruction_flag_problem(
    args: argparse.Namespace, names: tuple[str, ...], version_id: object, flags: str, *, selection: str,
) -> Problem | None:
    """Validate Legal's instruction and the slices that can run it."""

    return _research_id_flag_problem(
        args, names, flags, selection=selection, key=INSTRUCTION, registered=INSTRUCTION_IDS,
        arm_id=version_id if valid_instruction(version_id) else None,
        supported=tuple(name for name, spec in SLICE_RUNNERS.items() if spec.accepts_instruction),
    )


def _research_id_flag_problem(
    args: argparse.Namespace, names: tuple[str, ...], flags: str, *, selection: str, key: str,
    registered: tuple[str, ...], arm_id: str | None, supported: tuple[str, ...],
) -> Problem | None:
    """Validate one named research arm before any stage and offer manual retries.

    Each retry carries the selection flags only for a slice that accepts them,
    and the kept file only for a kept slice, so no retry is refused again.
    """

    wanted = tuple(dict.fromkeys(names))
    retry_names = tuple(name for name in wanted if name in supported) or supported[:1]
    set_flag = " --set <dir>" if getattr(args, "set", None) is not None else ""
    retry_id = arm_id if arm_id is not None else RESEARCH_CONFIG[key]
    keep_flag = _keep_flag(getattr(args, "keep", None))
    def retry_for(name: str) -> str:
        tail = (
            f"{flags}{selection if SLICE_RUNNERS[name].accepts_selection else ''}"
            f"{keep_flag if name in cross_judge.SLICES else ''}"
        )
        if key == SAMPLING:
            return report.command(f"eval run --slice {name}{set_flag} --sampling {retry_id}{tail}")
        return report.command(f"eval run --slice {name}{set_flag} --instruction {retry_id}{tail}")

    retry = " and ".join(retry_for(name) for name in retry_names)
    fix = f"Run {retry}, then retry."
    if arm_id is None:
        return Problem(f"--{key} requires one of: {', '.join(registered)}", fix)
    other = INSTRUCTION if key == SAMPLING else SAMPLING
    for name in ("ranked", "baseline", "override", "challenger", "decision", "thinking-budget", other):
        value = getattr(args, name.replace("-", "_"), None)
        if value is not None and value is not False:
            return Problem(f"--{key} cannot be combined with --{name}", fix)
    denied = next((name for name in names if name not in supported), None)
    if denied is not None:
        return Problem(f"--{key} is not valid for slice {denied!r}, which does not accept it", fix)
    if getattr(args, "kind", _MANUAL_KIND) != _MANUAL_KIND:
        return Problem(f"--{key} requires --kind manual", fix)
    if getattr(args, "against", None) is not None:
        return Problem("--against requires --decision", fix)
    if not names:
        return Problem(f"--{key} requires a slice", fix)
    if len(wanted) != len(names):
        return Problem("a slice was named more than once", fix)
    if len(names) > 1:
        return Problem(f"--{key} runs one slice at a time", fix)
    return None


def _read_comparand(
    io: Host,
    rendered_dir: PathLike,
    loaded: LoadedSet,
    slice_name: str,
    run_id: str,
) -> record.ComparandRun | Problem:
    """Read the recorded run a decision pairs against, or the refusal.

    Pairing is by case id, so the comparand must be a run of the same slice
    over the same eval-set version; a differing set digest is reported by the
    stage, not refused, since a case's text never changes under its id.
    """

    comparand, problem = record.read_run_metrics(io, rendered_dir, run_id)
    if problem is not None:
        return problem
    assert comparand is not None
    if comparand.slice != slice_name:
        return Problem(
            f"comparand run {run_id} is for slice {comparand.slice!r}, not {slice_name!r}",
            f"Pass --against the id of a recorded {slice_name} run, then retry.",
        )
    if comparand.eval_set_version != loaded.version:
        return Problem(
            f"comparand run {run_id} is for eval-set {comparand.eval_set_version}, not {loaded.version}",
            f"Pass --against the id of a recorded {slice_name} run over {loaded.version}, then retry.",
        )
    return comparand


def _paired_decision(
    loaded: LoadedSet,
    slice_result: SliceResult,
    slice_spec: SliceSpec,
    comparand: record.ComparandRun,
    *,
    requested_repeats: int,
    completed_repeats: int,
) -> decision_stats.PairedDecision:
    metric = slice_spec.decision
    assert metric is not None
    candidate = decision_stats.per_case_values(
        ((result.case_id, result.repeat, result.metrics) for result in slice_result.results),
        metric,
    )
    against = decision_stats.per_case_values(
        (
            (case_id, repeat, cast(Mapping[str, JSONValue], metrics))
            for case_id, repeat, metrics in comparand.results
        ),
        metric,
    )
    paired_ids = candidate.keys() & against.keys()
    clusters = {
        case_id: cast(str, loaded.cases_by_id[case_id]["cluster_id"])
        for case_id in paired_ids
    }
    return decision_stats.paired_decision(
        candidate,
        against,
        clusters,
        metric,
        against=comparand.run_id,
        requested_repeats=requested_repeats,
        completed_repeats=completed_repeats,
        digest_equal=comparand.set_digest == loaded.digest,
    )


def _beside_lines(
    seams: _Seams, loaded: LoadedSet, slice_name: str, slice_spec: SliceSpec,
    pass_value: _Pass, run: _RunRepeats,
) -> tuple[str, ...] | Problem:
    """Read a weekly arm beside its shipped run using case metrics."""

    assert pass_value.overrides is not None
    weekly = pass_value.overrides[_WEEKLY_KEY]
    assert isinstance(weekly, Mapping)
    shipped_id = weekly["beside"]
    if shipped_id is None:
        return ("unpaired, the shipped pass of this slice was not recorded whole",)
    assert isinstance(shipped_id, str)

    if slice_spec.decision is not None:
        shipped = _read_comparand(seams.host, seams.rendered_dir, loaded, slice_name, shipped_id)
        if isinstance(shipped, Problem):
            return shipped
        reading = _paired_decision(
            loaded, run.result, slice_spec, shipped,
            requested_repeats=run.requested_repeats, completed_repeats=run.completed_repeats,
        )
        return (decision_stats.describe(reading),)

    runs = []
    for run_id in (pass_value.run_id, shipped_id):
        recorded, problem = record.read_run_metrics(seams.host, seams.rendered_dir, run_id)
        if problem is not None:
            return problem
        assert recorded is not None
        runs.append(recorded)
    tested, comparand = runs
    paired = pairing.pair(loaded, tested, comparand)
    return paired if isinstance(paired, Problem) else pairing.lines(paired)


def _paired_support_line(
    seams: _Seams, loaded: LoadedSet, run: _RunRepeats, comparand: record.ComparandRun,
) -> str:
    """Read the comparand's support and describe the report-only comparison."""

    recorded = record.read_run_support(seams.host, seams.rendered_dir, comparand.run_id)
    comparand_rows = None if isinstance(recorded, Problem) else recorded
    candidate = tuple(
        span_grounding.Row(row.case_id, row.repeat, "problem" in row.metrics, span_grounding.read_document(row.support))
        for row in run.result.results
    )
    case_ids = {row.case_id for row in candidate}
    case_ids.update(row.case_id for row in comparand_rows or ())
    # An older comparand can still count a retired case as comparand-only.
    clusters = {
        case_id: cluster_id
        for case_id in case_ids & loaded.cases_by_id.keys()
        if isinstance(cluster_id := loaded.cases_by_id[case_id].get("cluster_id"), str)
    }
    return span_grounding.paired_line(
        candidate, comparand_rows, clusters,
        against=comparand.run_id,
        requested_repeats=run.requested_repeats,
        completed_repeats=run.completed_repeats,
        digest_equal=comparand.set_digest == loaded.digest,
    )


def _prepare_image(seams: _Seams, registry: str) -> ImageAccess | Problem:
    """Resolve and probe the built service image used by an image-backed slice."""

    target = images.parse_registry(registry)
    if target is None:
        return Problem("site registry is invalid", "Correct the site registry, then retry.")
    loaded = images.load_image_lock(seams.checkout / "images.lock", host=seams.host)
    if not loaded.ok or loaded.lock is None:
        return Problem("images.lock is unavailable or invalid", images.IMAGE_LOCK_FIX)
    pin = next((pin for pin in loaded.lock.images if pin.name == "gideon"), None)
    if pin is None or not isinstance(pin, images.BuiltImagePin):
        return Problem("gideon built image pin is missing", "Correct images.lock, then retry.")
    if not pin.built:
        return Problem(
            "gideon image is unbuilt",
            f"Run sudo python3 -m tools.imagebuild gideon --to {registry}, then retry.",
        )
    reference = images.reference(target, pin)
    try:
        probe = seams.host.run(stack.image_present_argv(reference))
    except (OSError, subprocess.SubprocessError):
        return Problem(
            "gideon image presence could not be checked",
            f"Run {report.command('registry mirror')}, then retry.",
        )
    if probe.returncode != 0:
        return Problem(
            "gideon image is absent from the Docker daemon",
            f"Run {report.command('registry mirror')}, then retry.",
        )
    return ImageAccess(reference, seams.checkout)


def _sibling_index_job_problem(
    request: _Request, seams: _Seams, slice_spec: SliceSpec,
) -> Problem | None:
    """Refuse a sibling index job before an engine or stores run starts."""

    job = live_index_job(
        seams.host, request.paths.turns_dir,
        report.command(request.retry_command(slice_spec=slice_spec)),
    )
    if isinstance(job, Problem):
        return job
    if job is not None:
        return Problem(
            f"a sample build is running on the sibling (job {job})",
            "Wait for the build's job or rejoin it with "
            f"{report.command('index build caselaw --sample')}, then retry.",
        )
    return None


def _prepare_generation(
    request: _Request, seams: _Seams, slice_spec: SliceSpec, surfaces: frozenset[CallSurface],
) -> GenerationAccess | _Skipped | None | StageResult:
    """Resolve the stores surface and report a skip or refusal when needed."""

    if CallSurface.STORES not in surfaces:
        return None
    name = cast(str | None, request.generation_name)
    # The resolver's fixes name --generation themselves, so the retry drops the
    # fragment the request appended last rather than printing the flag twice.
    flags = (
        request.command_flags
        if name is None
        else request.command_flags.removesuffix(f" --generation {name}")
    )
    retry = request.retry_command(slice_spec=slice_spec, flags=flags)
    # The Pipe follows the live generation, including when the sibling's
    # derived sample is built but a different generation is serving. A
    # candidate's suites read one generation, so its Pipe suite requires the
    # derived sample itself to be live.
    derived_live = request.mode.kind == CANDIDATE_KIND and slice_spec.live_only
    if request.paths.name == CI_STACK and name is None and (derived_live or not slice_spec.live_only):
        selected = generation.sibling_default(
            seams.host, seams.checkout, seams.site_path,
            command_path=retry,
        )
        if isinstance(selected, Problem):
            return StageResult("preconditions", False, selected.problem, selected.fix)
        name = selected
    resolved = generation.resolve_generation(
        seams.host, request.paths.turns_dir, name,
        stack_name=request.paths.name,
        retry_command=report.command(retry),
    )
    if (
        isinstance(resolved, generation.NoLiveGeneration)
        and request.mode.kind in {NIGHTLY_KIND, WEEKLY_KIND}
        and request.paths.name == PRODUCTION_STACK
        and name is None
    ):
        return _Skipped(resolved.problem)
    if isinstance(resolved, generation.NoLiveGeneration) and slice_spec.live_only:
        # A named built generation is refused below, so the resolver's fix would loop.
        target = "<generation>"
        listing = f"a built generation ({report.command('index report')} lists them)"
        if request.paths.name == CI_STACK:
            sample = generation.sibling_default(seams.host, seams.checkout, seams.site_path, command_path=retry)
            target = sample if isinstance(sample, str) else "<production name>__sample"
            listing = "the sibling's sample generation"
        return StageResult(
            "preconditions", False, resolved.problem,
            f"Run {report.command(f'index promote {target}')}, promoting {listing}, "
            f"then run {report.command(retry)} again.",
        )
    if isinstance(resolved, Problem):
        return StageResult("preconditions", False, resolved.problem, resolved.fix)
    if slice_spec.live_only and resolved.state != "live":
        promote = report.command(f"index promote {resolved.name}")
        use_live = f"Run {promote}, then retry, or run {report.command(retry)} without --generation."
        if derived_live and request.generation_name is None:
            use_live = f"Run {promote}, then run {report.command(retry)}."
        return StageResult(
            "preconditions", False,
            f"generation {resolved.name} is {resolved.state} on the {request.paths.name} stack"
            f" and {request.slice_name} requires a live generation",
            use_live,
        )
    return resolved


def _generation_detail(resolved: GenerationAccess | None, *, named_to_turn: bool) -> str:
    """The resolved generation's clause in the preconditions row."""

    if resolved is None:
        return ""
    detail = f", generation {resolved.name} ({resolved.corpus_lockfile}, {resolved.state})"
    return detail + (", named to /turn" if named_to_turn else "")


def _turn_generation(request: _Request, resolved: GenerationAccess | None) -> str | None:
    """Name an explicit generation or the CI sibling's resolved default to /turn."""

    if request.generation_name is None and request.paths.name == CI_STACK and resolved is not None:
        return resolved.name
    return cast(str | None, request.generation_name)


def _override_keys(
    baseline: str | None, overrides: Mapping[str, JSONValue] | None,
) -> tuple[str, ...]:
    """Name the merged override keys that the baseline word does not set."""

    baseline_overrides = {} if baseline is None else baselines.BASELINES[baseline]
    return tuple(key for key in overrides or () if key not in baseline_overrides)


def _prepare_research(
    request: _Request, seams: _Seams, slice_spec: SliceSpec, resolved: GenerationAccess | None,
    retrieval_overrides: Mapping[str, JSONValue] | None, *, profile_name: str,
) -> tuple[str, Mapping[str, PartRunFacts]] | Problem | _Skipped:
    """Resolve the run hash and each requiring part's facts before probing the door."""

    if nogpu.is_no_gpu_host(seams.host):
        # A host without GPUs runs no gideon-api, so no /turn answers there.
        return Problem("this host carries the no-GPU marker and serves no /turn", _NO_GPU_FIX)
    if (
        request.paths.name == PRODUCTION_STACK and request.generation_name is None
        and resolved is not None and resolved.state != "live"
    ):
        promote = report.command(f"index promote {resolved.name}")
        fix = f"Run {promote}, then retry."
        if request.thinking_budget is not None or request.sampling is not None or request.instruction is not None:
            retry = report.command(request.retry_command(slice_spec=slice_spec))
            fix = f"Run {promote}, then {retry}."
        elif slice_spec.accepts_ranked:
            flags = request.command_flags.removeprefix(request.arm_flags)
            if request.force:
                flags = flags.replace(" --force", "", 1)
            request_with_file = replace(
                request, ranked_path="<file>", baseline=None, retrieval_overrides=None,
                arm_flags="", force=False, command_flags=flags,
            )
            retry = report.command(request_with_file.retry_command(slice_spec=slice_spec))
            fix = f"Run {promote}, then retry, or score a ranked file with {retry}."
        return Problem(f"generation {resolved.name} is {resolved.state} and /turn requires a live generation", fix)
    # The sibling renders from the same site file and models lock as production,
    # so the profile's reranker pin determines membership on both stacks.
    loaded_models = models.load_models_lock(seams.models_path, host=seams.host)
    if loaded_models.errors:
        return Problem(models.render_errors(loaded_models.errors), models.MODELS_LOCK_FIX)
    assert loaded_models.lock is not None
    profile = models.select_profile(loaded_models.lock, profile_name)
    if isinstance(profile, Problem):
        return profile
    reranker = has_reranker(profile, no_gpu=False)
    expected_hash = baselines.expected_config_hash(
        retrieval_overrides, reranker=reranker, thinking_budget=request.thinking_budget,
        sampling=request.sampling, instruction=request.instruction, reader=seams.reader,
    )
    if isinstance(expected_hash, Problem):
        return expected_hash
    if request.mode.kind == WEEKLY_KIND and request.baseline is not None:
        shipped_hash = baselines.expected_config_hash(
            slice_spec.required_overrides or None, reranker=reranker, thinking_budget=request.thinking_budget,
            sampling=request.sampling, instruction=request.instruction, reader=seams.reader,
        )
        if isinstance(shipped_hash, Problem):
            return shipped_hash
        if shipped_hash == expected_hash:
            return _Skipped(f"{request.baseline} equals the shipped configuration")

    part_facts: dict[str, PartRunFacts] = {}
    for name, requirement in slice_spec.part_required_overrides.items():
        part_overrides = baselines.merge_required_overrides(name, retrieval_overrides, requirement, reader=seams.reader)
        if isinstance(part_overrides, Problem):
            return part_overrides
        assert part_overrides is not None
        part_hash = baselines.expected_config_hash(
            part_overrides, reranker=reranker, thinking_budget=request.thinking_budget,
            sampling=request.sampling, instruction=request.instruction, reader=seams.reader,
        )
        if isinstance(part_hash, Problem):
            return part_hash
        part_facts[name] = PartRunFacts(part_overrides, part_hash, _override_keys(request.baseline, part_overrides))

    problem = research_door.probe(seams.host, request.paths.turns_dir, sibling=request.paths.name == CI_STACK)
    return (expected_hash, part_facts) if problem is None else problem


def _research_preconditions(
    request: _Request, seams: _Seams, slice_spec: SliceSpec, resolved: GenerationAccess | None,
    overrides: Mapping[str, object], *, door_key: str, door_overrides: Mapping[str, object], profile_name: str,
) -> _ResearchPreparation | Problem | _Skipped:
    """Check the Research door and prepare its run facts and stage detail."""

    retrieval_overrides = baselines.merge_required_overrides(
        cast(str, request.slice_name), request.retrieval_overrides, slice_spec.required_overrides, reader=seams.reader,
    )
    if isinstance(retrieval_overrides, Problem):
        return retrieval_overrides
    research = _prepare_research(request, seams, slice_spec, resolved, retrieval_overrides, profile_name=profile_name)
    if isinstance(research, (Problem, _Skipped)):
        return research
    expected_hash, part_facts = research
    plan = request.pinned_plan(slice_spec)
    if isinstance(plan, Problem):
        return plan
    facts: dict[str, object] = {**door_overrides, DOOR_KEY: "turn", CONFIG_HASH_KEY: expected_hash}
    turn_overrides: Mapping[str, JSONValue] | None = retrieval_overrides
    if request.baseline is not None:
        facts["baseline"] = request.baseline
    if request.thinking_budget is not None:
        turn_overrides = {**(retrieval_overrides or {}), THINKING_BUDGET: request.thinking_budget}
    if request.sampling is not None:
        turn_overrides = {**(turn_overrides or {}), SAMPLING: request.sampling}
    if request.instruction is not None:
        turn_overrides = {**(turn_overrides or {}), INSTRUCTION: request.instruction}
    if turn_overrides is not None:
        facts[TURN_OVERRIDES_KEY] = dict(turn_overrides)
    if slice_spec.required_overrides:
        facts[REQUIRED_OVERRIDES_KEY] = sorted(slice_spec.required_overrides)
    override_keys = _override_keys(request.baseline, retrieval_overrides)
    label = baselines.baseline_label(request.baseline, override_keys)
    if plan is not None:
        if turn_overrides is None or "query_plan" not in turn_overrides:
            turn_overrides = {**(turn_overrides or {}), "query_plan": plan}
        plan = cast(Literal["on", "off"], turn_overrides["query_plan"])
        facts[QUERY_PLAN_KEY] = plan
    research_ids = baselines.research_ids(
        turn_overrides, holds_served_tree=seams.reader is treeconfig.IN_PROCESS and CallSurface.STORES in slice_spec.surfaces,
    )
    detail = (
        f", door {research_door.TURN_PATH} probed, {label}{baselines.plan_clause(plan)}"
        f"{research_qa_slice.thinking_budget_detail(request.thinking_budget)}"
        f"{baselines.research_clause(research_ids)}"
    )
    if part_facts:
        facts[PARTS_KEY] = {
            name: {
                CONFIG_HASH_KEY: part.expected_config_hash,
                TURN_OVERRIDES_KEY: dict(part.turn_overrides),
                REQUIRED_OVERRIDES_KEY: sorted(slice_spec.part_required_overrides[name]),
            }
            for name, part in part_facts.items()
        }
        for name, part in part_facts.items():
            part_label = baselines.baseline_label(request.baseline, part.override_keys)
            detail += f", part {name} {part_label}, config hash {part.expected_config_hash}"
    return _ResearchPreparation(
        turn_overrides=turn_overrides,
        research_ids=research_ids,
        expected_config_hash=expected_hash,
        overrides={**overrides, door_key: facts},
        detail=detail,
        override_keys=override_keys,
        part_facts=part_facts,
    )


def _prepare_research_step(
    request: _Request, seams: _Seams, slice_spec: SliceSpec, resolved: GenerationAccess | None,
    overrides: Mapping[str, object], *, profile_name: str,
) -> _ResearchPreparation | Problem | _Skipped:
    """Prepare Research and file its door facts under the registered key."""

    key = slice_spec.door_facts_key
    assert key is not None
    door_overrides = overrides.get(key, {})
    assert isinstance(door_overrides, Mapping)
    if slice_spec.door_definition_id is not None:
        door_overrides = {**door_overrides, DEFINITION_KEY: slice_spec.door_definition_id}
    return _research_preconditions(
        request, seams, slice_spec, resolved, overrides,
        door_key=key, door_overrides=door_overrides, profile_name=profile_name,
    )


def _on_box_record_facts(
    request: _Request, seams: _Seams, profile_name: str
) -> _RecordFacts | StageResult | None:
    """Return record facts, None for a supplied set, or a preconditions refusal."""

    if request.supplied_set:
        return None
    resolved_provenance, provenance_fix = provenance(seams.host, seams.checkout)
    if resolved_provenance is None:
        return StageResult(
            "preconditions", False, "git provenance could not be read",
            provenance_fix or git_fix(str(seams.checkout)),
        )
    probe_problem = record.probe(seams.host, seams.rendered_dir)
    if probe_problem is not None:
        return StageResult(
            "preconditions", False, probe_problem,
            stack.logs_fix(seams.rendered_dir, record.POSTGRES_SERVICE),
        )
    return _RecordFacts(profile_name, *resolved_provenance)


def _site_config(seams: _Seams) -> site.SiteConfig | Problem:
    result = site.load_site(Path(seams.site_path), host=seams.host)
    if result.ok and result.config is not None:
        return result.config
    fix = result.errors[0].fix if result.errors else "Create a valid site file, then retry."
    return Problem(site.render_errors(result.errors), fix)


def _prepare_on_box(
    request: _Request,
    seams: _Seams,
    pass_value: _Pass,
    slice_spec: SliceSpec,
    loaded: LoadedSet,
    *,
    started: datetime,
    ranked_lists: Mapping[str, tuple[rankmetrics.Coordinates, ...]] | None,
    supplied_assessments: Assessments | None,
    overrides: Mapping[str, object],
) -> _Prepared | _Skipped | None:
    """Run the ``preconditions`` stage.

    Returns the prepared run, a skip, or None after a refusing row.
    """

    surfaces = request.run_surfaces(slice_spec)
    if isinstance(surfaces, Problem):
        print_stage(StageResult("preconditions", False, surfaces.problem, surfaces.fix))
        return None
    if seams.host.geteuid() != 0:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "root privileges are required",
                report.root_fix(request.retry_command(slice_spec=slice_spec)),
            )
        )
        return None
    if CallSurface.ENGINE in surfaces and nogpu.is_no_gpu_host(seams.host):
        print_stage(
            StageResult(
                "preconditions",
                False,
                "the no-GPU marker refuses an engine-reaching slice",
                _NO_GPU_FIX,
            )
        )
        return None
    config = _site_config(seams)
    if isinstance(config, Problem):
        print_stage(StageResult("preconditions", False, config.problem, config.fix))
        return None
    web_search_enabled = stacks.stack_search_enabled(request.paths.name, config)
    keep_path: Path | kepthome.Home | None = None
    if request.keep_path == keeping.KEEP_HOME:
        if problem := seams.kept_home.prepare(seams.host, seams.checkout):
            print_stage(StageResult("preconditions", False, problem.problem, problem.fix))
            return None
        keep_path = seams.kept_home
    elif request.keep_path is not None:
        checked = keeping.new_kept_path(seams.host, Path(request.keep_path), seams.checkout)
        if isinstance(checked, Problem):
            print_stage(StageResult("preconditions", False, checked.problem, checked.fix))
            return None
        keep_path = checked
    image: ImageAccess | None = None
    if CallSurface.IMAGE in surfaces:
        resolved_image = _prepare_image(seams, config.registry)
        if isinstance(resolved_image, Problem):
            print_stage(StageResult(
                "preconditions", False, resolved_image.problem, resolved_image.fix
            ))
            return None
        image = resolved_image
    door_detail = ""
    turn_overrides: Mapping[str, JSONValue] | None = None
    research_ids: tuple[str | None, str | None] = (None, None)
    override_keys: tuple[str, ...] = ()
    part_facts: Mapping[str, PartRunFacts] = {}
    turn_generation: str | None = None
    expected_config_hash: str | None = None
    if CallSurface.ENGINE not in surfaces:
        checkpoint = no_checkpoint
        window_detail = ""
        if request.admission is not None:
            checkpoint = window.deadline_checkpoint(seams.clock, request.admission.end)
        elif request.mode.kind == NIGHTLY_KIND and not request.mode.challenger:
            night = request.mode.judgement(started, config.office.timezone)
            if not night.inside:
                detail, _ = window.refusal_text(night)
                flags = request.command_flags.replace(request.mode.kind_flags, "", 1)
                retry = request.retry_command(slice_spec=slice_spec, flags=flags)
                print_stage(StageResult(
                    "preconditions", False, detail, f"Run this suite by hand with {report.command(retry)}.",
                ))
                return None
            checkpoint = window.deadline_checkpoint(seams.clock, night.end)
            window_detail = f"{night.description}, "
        if request.paths.name == CI_STACK and CallSurface.STORES in surfaces:
            job_problem = _sibling_index_job_problem(request, seams, slice_spec)
            if job_problem is not None:
                print_stage(StageResult(
                    "preconditions", False, job_problem.problem, job_problem.fix
                ))
                return None
        resolved_generation = _prepare_generation(request, seams, slice_spec, surfaces)
        if isinstance(resolved_generation, StageResult):
            print_stage(resolved_generation)
            return None
        if isinstance(resolved_generation, _Skipped):
            return resolved_generation
        if CallSurface.RESEARCH in surfaces:
            research = _prepare_research_step(
                request, seams, slice_spec, resolved_generation, overrides,
                profile_name=config.hardware_profile,
            )
            if isinstance(research, _Skipped):
                return research
            if isinstance(research, Problem):
                print_stage(StageResult("preconditions", False, research.problem, research.fix))
                return None
            turn_overrides = research.turn_overrides
            research_ids = research.research_ids
            expected_config_hash = research.expected_config_hash
            door_detail = research.detail
            overrides = research.overrides
            override_keys = research.override_keys
            part_facts = research.part_facts
            turn_generation = _turn_generation(request, resolved_generation)
        elif CallSurface.RANKED_FILE in surfaces:
            door_detail = ", door ranked-file"
        record_facts = _on_box_record_facts(request, seams, config.hardware_profile)
        if isinstance(record_facts, StageResult):
            print_stage(record_facts)
            return None
        writer = (
            "set supplied, so no writer probe"
            if request.supplied_set
            else f"{record.EVAL_ROLE} connects (the insert is not proven)"
        )
        print_stage(StageResult(
            "preconditions", True,
            f"root, site{', image present' if image is not None else ''}, "
            f"{window_detail}profile {config.hardware_profile}, {writer}"
            + _generation_detail(resolved_generation, named_to_turn=turn_generation is not None) + door_detail, "",
        ))
        return _Prepared(
            served_model_name=None,
            turns=None,
            ranked=ranked_lists,
            assessments=supplied_assessments,
            checkpoint=checkpoint,
            started=started,
            forced=False,
            overrides=overrides,
            record=record_facts,
            image=image,
            generation=resolved_generation,
            turn_overrides=turn_overrides,
            research_ids=research_ids,
            turn_generation=turn_generation,
            expected_config_hash=expected_config_hash,
            override_keys=override_keys,
            part_facts=part_facts,
            keep_path=keep_path,
            web_search_enabled=web_search_enabled,
        )
    judgement = request.admission
    if judgement is None:
        assert not request.mode.owns_list
        judgement = request.mode.judgement(started, config.office.timezone)
    engine_call_count = (
        None
        if slice_spec.engine_calls is None
        else slice_spec.engine_calls(loaded, cast(str, request.slice_name))
    )
    waived = (
        request.admission is None
        and request.mode.allows_any_hour
        and not judgement.inside
        and engine_call_count is not None
        and engine_call_count <= run.SMOKE_TURNS
    )
    if engine_call_count is None:
        calls_detail = ""
    elif waived:
        calls_detail = (
            f"{engine_call_count} engine calls within the any-hour allowance of {run.SMOKE_TURNS}, "
        )
    else:
        calls_detail = f"{engine_call_count} engine calls, "
    if request.admission is None and not judgement.inside and not waived and not request.force:
        over = (
            ""
            if engine_call_count is None
            else f"; {engine_call_count} engine calls exceed the any-hour allowance of {run.SMOKE_TURNS}"
        )
        detail, fix = window.refusal_text(judgement, suffix=over)
        if request.mode.pairs:
            # The weekend judgement's description already says which window it missed.
            detail = judgement.description + over
        print_stage(
            StageResult(
                "preconditions",
                False,
                detail,
                fix,
            )
        )
        return None

    lock_command = request.engine_lock_label()
    effective_start = started
    lock_outcome = backuplock.take(
        cast(LockingHost, seams.host),
        command=lock_command,
        now=effective_start,
        lock=backuplock.ENGINE_LOCK,
    )
    waited_for_lock = (
        lock_outcome.state is backuplock.State.REFUSED and request.mode.waits_for_engine_lock
    )
    first_holder = lock_outcome.holder
    if waited_for_lock:
        weekly = request.mode.kind == WEEKLY_KIND
        since = (
            ""
            if first_holder is None
            else f" since {first_holder.started.isoformat()}"
        )
        print(
            f"waiting for the engine lock held by {_holder_text(first_holder)}{since}; "
            f"polling every {NIGHTLY_LOCK_POLL_SECONDS} s until {judgement.end.isoformat()}"
        )
        while lock_outcome.state is backuplock.State.REFUSED:
            wait_seconds = (
                min(NIGHTLY_LOCK_POLL_SECONDS, (judgement.end - seams.clock()).total_seconds())
                if weekly else NIGHTLY_LOCK_POLL_SECONDS
            )
            if wait_seconds > 0:
                seams.sleep(wait_seconds)
            effective_start = seams.clock()
            if effective_start >= judgement.end:
                # A by-hand retry keeps this pass's stack, baseline, generation, and force.
                flags = (
                    request.command_flags
                    if request.mode.challenger
                    else request.command_flags.replace(request.mode.kind_flags, "", 1)
                )
                retry = request.retry_command(slice_spec=slice_spec, flags=flags)
                end_detail = "until the weekly window ended at" if weekly else "through the night's end"
                next_firing = (
                    "The next weekly fires Saturday at 07:00 office time. Run"
                    if weekly else f"The next nightly fires at {window.NIGHTLY_START_HOUR:02d}:00 office time; run"
                )
                print_stage(
                    StageResult(
                        "preconditions",
                        False,
                        f"engine lock held by {_holder_text(lock_outcome.holder)} {end_detail} "
                        f"{judgement.end.isoformat()}; waited {_waited_duration(started, effective_start)}",
                        f"{next_firing} this suite by hand inside the window with {report.command(retry)}.",
                    )
                )
                return None
            lock_outcome = backuplock.take(
                cast(LockingHost, seams.host),
                command=lock_command,
                now=effective_start,
                lock=backuplock.ENGINE_LOCK,
            )
    if lock_outcome.state is backuplock.State.REFUSED:
        assert lock_outcome.problem is not None
        print_stage(
            StageResult(
                "preconditions",
                False,
                lock_outcome.problem.problem,
                lock_outcome.problem.fix,
            )
        )
        return None
    if lock_outcome.state is backuplock.State.HELD:
        seams.lock_claim.taken = True
        lock_detail = "engine lock taken"
        if waited_for_lock:
            lock_detail += (
                f" after {_waited_duration(started, effective_start)} "
                f"behind {_holder_text(first_holder)}"
            )
    else:
        lock_detail = "engine lock held by this process"

    if request.paths.name == CI_STACK:
        job_problem = _sibling_index_job_problem(request, seams, slice_spec)
        if job_problem is not None:
            print_stage(StageResult(
                "preconditions", False, job_problem.problem, job_problem.fix
            ))
            return None

    target = engine.resolve_engine_target(
        seams.host,
        seams.rendered_dir,
        hardware_profile=config.hardware_profile,
        models_path=seams.models_path,
        sleep=seams.sleep,
    )
    if isinstance(target, Problem):
        print_stage(StageResult("preconditions", False, target.problem, target.fix))
        return None

    prompt_id = pass_value.prompt_id if request.mode.challenger else slice_spec.judge_prompt
    support_prompt_id = None if request.mode.challenger else slice_spec.support_prompt
    judge_retry: sampling.HeldSet | None = None
    if prompt_id is not None or support_prompt_id is not None:
        held = sampling.hold_running(
            seams.host, seams.rendered_dir, seams.models_path, target.profile_name, sampling.DEFAULT_SEED,
            models_root=seams.models_root,
        )
        if isinstance(held, Problem):
            print_stage(StageResult("preconditions", False, held.problem, held.fix))
            return None
        judge_retry = held

    if request.paths.name == CI_STACK and not seams.host.exists(request.paths.turns_dir / "compose.yaml"):
        print_stage(
            StageResult(
                "preconditions",
                False,
                "the CI sibling's Compose file is unavailable",
                "Run sudo python3 -m tools.cistack up, then retry.",
            )
        )
        return None

    turns: access.TurnAccess | None = None
    if CallSurface.TURNS in surfaces:
        password = access.read_eval_password(seams.host)
        if isinstance(password, Problem):
            print_stage(StageResult("preconditions", False, password.problem, password.fix))
            return None
        probe = door.probe(
            seams.host,
            request.paths.turns_dir,
            model=GENERAL_MODEL_ID,
            max_time=run.TURN_TIMEOUT_SECONDS,
        )
        if probe.problem is not None:
            print_stage(
                StageResult("preconditions", False, probe.problem.problem, probe.problem.fix)
            )
            return None
        turns = access.TurnAccess(
            password=password,
            client_factory=access.make_client_factory(
                config.hostname,
                stack=request.paths.name,
                timeout=run.TURN_TIMEOUT_SECONDS,
            ),
            sentinel=run.new_sentinel(),
        )

    resolved_generation = _prepare_generation(request, seams, slice_spec, surfaces)
    if isinstance(resolved_generation, StageResult):
        print_stage(resolved_generation)
        return None
    if isinstance(resolved_generation, _Skipped):
        return resolved_generation
    if CallSurface.RESEARCH in surfaces:
        research = _prepare_research_step(
            request, seams, slice_spec, resolved_generation, overrides, profile_name=config.hardware_profile,
        )
        if isinstance(research, _Skipped):
            return research
        if isinstance(research, Problem):
            print_stage(StageResult("preconditions", False, research.problem, research.fix))
            return None
        turn_overrides = research.turn_overrides
        research_ids = research.research_ids
        expected_config_hash = research.expected_config_hash
        door_detail = research.detail
        overrides = research.overrides
        override_keys = research.override_keys
        part_facts = research.part_facts
        turn_generation = _turn_generation(request, resolved_generation)
    selection_facts: dict[str, object] = {}
    if slice_spec.accepts_selection or request.thinking_budget is not None:
        selection_facts[DEFINITION_KEY] = research_qa_slice.DEFINITION_ID
        if request.unsigned:
            selection_facts["unsigned"] = True
        if request.tuning:
            selection_facts["tuning"] = True
        if request.thinking_budget is not None:
            selection_facts[THINKING_BUDGET] = request.thinking_budget
    if request.sampling is not None:
        selection_facts[SAMPLING] = request.sampling
    if request.instruction is not None:
        selection_facts[INSTRUCTION] = request.instruction
    if selection_facts:
        overrides = {**overrides, research_qa_slice.RUN_KEY: selection_facts}
    if CallSurface.ENGINE in surfaces:
        overrides = {**overrides, WIDTH_KEY: request.effective_width(slice_spec)}
    record_facts = _on_box_record_facts(request, seams, target.profile_name)
    if isinstance(record_facts, StageResult):
        print_stage(record_facts)
        return None
    # One row for the stage, as engine verify prints one. The writer clause
    # states the guarantee and no more: the probe proves the role connects, so a
    # write can still fail after the run and is reported at the record stage.
    prompt_detail = f"prompt {prompt_id or 'none'}"
    if support_prompt_id is not None:
        prompt_detail += f", support prompt {support_prompt_id}"
    if judge_retry is not None:
        prompt_detail += f", judge retry seed {judge_retry.seed}"
    forced = request.force and (request.admission is None or not judgement.inside)
    window_detail = window.passing_detail(judgement, forced)
    writer = (
        "set supplied, so no writer probe"
        if request.supplied_set
        else f"{record.EVAL_ROLE} connects (the insert is not proven)"
    )
    print_stage(
        StageResult(
            "preconditions",
            True,
            f"root, no-GPU marker absent, site, {window_detail}, "
            + f"{calls_detail}{lock_detail}, "
            f"profile {target.profile_name}, served model {target.served_model_name}, "
            f"{prompt_detail}, {writer}"
            + (
                ", eval password read, door probed"
                if CallSurface.TURNS in surfaces
                else ""
            ) + (", image present" if image is not None else "")
            + _generation_detail(resolved_generation, named_to_turn=turn_generation is not None) + door_detail,
            "",
        )
    )
    return _Prepared(
        served_model_name=target.served_model_name,
        turns=turns,
        ranked=ranked_lists,
        assessments=supplied_assessments,
        checkpoint=window.deadline_checkpoint(seams.clock, judgement.end),
        started=effective_start,
        forced=forced,
        overrides=overrides,
        record=record_facts,
        image=image,
        generation=resolved_generation,
        judge_retry=judge_retry,
        support_prompt_id=support_prompt_id,
        turn_overrides=turn_overrides,
        research_ids=research_ids,
        turn_generation=turn_generation,
        expected_config_hash=expected_config_hash,
        override_keys=override_keys,
        part_facts=part_facts,
        keep_path=keep_path,
        web_search_enabled=web_search_enabled,
    )


def active_slice_ids(loaded: LoadedSet, slice_name: str) -> tuple[str, ...]:
    """Return the active slice ids accepted by the file readers."""

    active_ids = set(loaded.active_ids)
    return tuple(case_id for case_id in loaded.slices[slice_name] if case_id in active_ids)


def _prepare_ranked(
    request: _Request,
    slice_spec: SliceSpec,
    loaded: LoadedSet,
    overrides: Mapping[str, object],
) -> tuple[Mapping[str, tuple[rankmetrics.Coordinates, ...]] | None, Mapping[str, object]] | None:
    """Read a supplied ranked-list file or refuse it for a slice that cannot use it.

    Returns the lists and the run row's overrides, which a read file replaces
    with its digest and the definition id, or None after the refusing row.
    """

    ranked_path = request.ranked_path
    if ranked_path is None:
        return None, overrides
    slice_name = cast(str, request.slice_name)
    if slice_spec.accepts_ranked:
        if not isinstance(ranked_path, str) or not ranked_path:
            retry_request = replace(request, ranked_path="<file>")
            retry = report.command(retry_request.retry_command(slice_spec=slice_spec))
            print_stage(
                StageResult(
                    "ranked",
                    False,
                    f"slice {slice_name} requires --ranked",
                    f"Run {retry}, then retry.",
                )
            )
            return None
        ranked_result = ranked.read(ranked_path, active_slice_ids(loaded, slice_name))
        if not ranked_result.ok:
            print_findings(ranked_result.findings)
            detail = "ranked list from standard input refused" if ranked_path == "-" else "ranked file refused"
            print_stage(
                StageResult("ranked", False, detail, ranked.RANKED_FIX)
            )
            return None
        assert ranked_result.ranked is not None and ranked_result.sha256 is not None
        passage_count = sum(len(values) for values in ranked_result.ranked.values())
        source = "standard input, " if ranked_path == "-" else ""
        print_stage(
            StageResult(
                "ranked",
                True,
                f"{source}{len(ranked_result.ranked)} queries, {passage_count} passages, SHA-256 {ranked_result.sha256}",
                "",
            )
        )
        return ranked_result.ranked, {
            "judgments": {
                DEFINITION_KEY: rankmetrics2.DEFINITION_ID,
                "ranked_sha256": ranked_result.sha256,
            }
        }
    print_stage(
        StageResult(
            "ranked",
            False,
            f"slice {slice_name} does not take --ranked",
            _ranked_forbidden_fix(slice_name),
        )
    )
    return None


def _prepare_assessed(
    request: _Request,
    slice_spec: SliceSpec,
    loaded: LoadedSet,
    overrides: Mapping[str, object],
) -> tuple[Assessments | None, Mapping[str, object]] | None:
    """Read an optional assessments file and add its provenance to the run."""

    if request.assessed_path is None:
        return None, overrides
    slice_name = cast(str, request.slice_name)
    if not slice_spec.accepts_assessments:
        print_stage(StageResult(
            "assessed", False, f"slice {slice_name} does not take --assessed",
            f"Remove --assessed when running --slice {slice_name}, then retry.",
        ))
        return None

    result = assessments.read(request.assessed_path, active_slice_ids(loaded, slice_name))
    if not result.ok:
        print_findings(result.findings)
        detail = "assessments from standard input refused" if request.assessed_path == "-" else "assessments file refused"
        print_stage(StageResult(
            "assessed", False, detail, assessments.ASSESSMENTS_FIX,
        ))
        return None
    supplied_assessments = result.assessments
    assert supplied_assessments is not None and result.sha256 is not None
    line_count = sum(len(grades) for grades in supplied_assessments.grades.values())
    source = "standard input, " if request.assessed_path == "-" else ""
    print_stage(StageResult(
        "assessed", True,
        f"{source}{len(supplied_assessments.grades)} queries, {line_count} lines, "
        f"prompt {supplied_assessments.prompt}, model {supplied_assessments.model}, SHA-256 {result.sha256}",
        "",
    ))
    judgments_overrides = overrides.get("judgments", {})
    assert isinstance(judgments_overrides, Mapping)
    return supplied_assessments, {
        **overrides,
        "judgments": {
            **judgments_overrides,
            "assessed_sha256": result.sha256,
            "assessed_prompt": supplied_assessments.prompt,
            "assessed_model": supplied_assessments.model,
        },
    }


def _prepare(
    request: _Request,
    seams: _Seams,
    pass_value: _Pass,
    slice_spec: SliceSpec,
    loaded: LoadedSet,
    *,
    started: datetime,
) -> _Prepared | _Skipped | None:
    """Resolve the slice's surfaces, optional assessments, and record facts.

    Passes through a skip or returns None after a refusing row. Record
    lookups can refuse under ``preconditions`` because a run of the release's
    set must be recordable before it starts. A surface the slice does not name
    leaves its field neutral.
    """

    ranked_step = _prepare_ranked(
        request,
        slice_spec,
        loaded,
        {} if pass_value.overrides is None else pass_value.overrides,
    )
    if ranked_step is None:
        return None
    ranked_lists, overrides = ranked_step
    assessed_step = _prepare_assessed(request, slice_spec, loaded, overrides)
    if assessed_step is None:
        return None
    supplied_assessments, overrides = assessed_step
    return _prepare_on_box(
        request,
        seams,
        pass_value,
        slice_spec,
        loaded,
        started=started,
        ranked_lists=ranked_lists,
        supplied_assessments=supplied_assessments,
        overrides=overrides,
    )


def _record(
    request: _Request,
    seams: _Seams,
    pass_value: _Pass,
    loaded: LoadedSet,
    slice_spec: SliceSpec,
    slice_result: SliceResult,
    prepared: _Prepared,
    *,
    finished: datetime,
    gate_verdict: bool,
    partial: bool,
    requested_repeats: int,
    decision_json: Mapping[str, JSONValue] | None,
    kept_pin: KeptPin | None,
) -> _RecordOutcome:
    """Write the run, its results, and any kept pin, or print the supplied-set skip row."""

    facts = prepared.record
    if facts is None:
        print_stage(_SET_SKIP_ROW)
        return _RecordOutcome(True, False)

    surfaces = request.run_surfaces(slice_spec)
    if isinstance(surfaces, Problem):
        print_stage(StageResult("record", False, surfaces.problem, surfaces.fix))
        return _RecordOutcome(False, False)
    engine_conditions = (
        seams.conditions(prepared.started, finished)
        if CallSurface.ENGINE in surfaces
        else None
    )
    overrides = prepared.overrides
    if slice_result.left_out:
        overrides = {**overrides, LEFT_OUT_KEY: dict(slice_result.left_out)}
    run = record.RunRow(
        run_id=pass_value.run_id,
        started_at=prepared.started,
        finished_at=finished,
        product_version=gideon.__version__,
        corpus_lockfile=(
            None if prepared.generation is None else prepared.generation.corpus_lockfile
        ),
        eval_set_version=loaded.version,
        hardware_profile=facts.hardware_profile,
        stack=request.paths.name,
        generation_id=None if prepared.generation is None else prepared.generation.name,
        kind=request.mode.kind,
        slice=cast(str, request.slice_name),
        overrides=overrides,
        repeats=requested_repeats,
        git_sha=facts.git_sha,
        git_dirty=facts.git_dirty,
        set_digest=loaded.digest,
        verdict="pass" if gate_verdict else "fail",
        forced=prepared.forced,
        partial=partial,
        decision=decision_json,
        engine_in_flight_max=None if engine_conditions is None else engine_conditions.in_flight_max,
        engine_preemptions=None if engine_conditions is None else engine_conditions.preemptions,
        gated_cases=slice_result.gated_cases,
        kept_lines=None if kept_pin is None else kept_pin.lines,
        kept_sha256=None if kept_pin is None else kept_pin.sha256,
    )
    results = tuple(
        record.ResultRow(
            run_id=pass_value.run_id,
            run_started_at=prepared.started,
            case_id=result.case_id,
            repeat=result.repeat,
            verdict=result.verdict,
            metrics=result.metrics,
            judge=result.judge,
            provenance_ref=result.provenance_ref,
            latency_ms=result.latency_ms,
            support=result.support,
        )
        for result in slice_result.results
    )
    write_problem = record.write_rows(seams.host, seams.rendered_dir, run, results)
    if write_problem is not None:
        fix = stack.logs_fix(seams.rendered_dir, record.POSTGRES_SERVICE)
        if kept_pin is not None:
            file_flag = "" if request.keep_path == keeping.KEEP_HOME else " --kept <file>"
            close = report.command(f"eval cross-judge --close --rehearsal --run {pass_value.run_id}{file_flag}")
            # The file was linked before the write failed; eval run removes nothing.
            fix += f"; the kept file stays in place until {close} removes it"
        print_stage(
            StageResult(
                "record",
                False,
                f"run {pass_value.run_id} and {len(results)} result rows were not written ({write_problem})",
                fix,
            )
        )
        return _RecordOutcome(False, False)
    detail = f"run {pass_value.run_id} recorded (1 run row, {len(results)} result rows)"
    if slice_result.left_out:
        detail += f", {len(slice_result.left_out)} left out"
    if WIDTH_KEY in overrides:
        detail += f", width {overrides[WIDTH_KEY]}"
    if engine_conditions is not None:
        detail += "; " + describe(engine_conditions)
    print_stage(
        StageResult(
            "record",
            True,
            detail,
            "",
        )
    )
    return _RecordOutcome(True, True)


def _run_body(
    request: _Request,
    seams: _Seams,
    pass_value: _Pass,
) -> _RunBodyOutcome:
    started = seams.clock()
    slice_name = request.slice_name
    if request.paired_problem is not None:
        print(refusal(_COMMAND, request.paired_problem.problem, request.paired_problem.fix), file=sys.stderr)
        return _RunBodyOutcome(1)
    if not isinstance(slice_name, str) or not slice_name:
        print(refusal(_COMMAND, "no slice was selected", _slice_fix()), file=sys.stderr)
        return _RunBodyOutcome(1)

    slice_spec = SLICE_RUNNERS.get(slice_name)
    flag_problem = _flag_problem(request, slice_spec)
    if flag_problem is not None:
        print(refusal(_COMMAND, flag_problem.problem, flag_problem.fix), file=sys.stderr)
        return _RunBodyOutcome(1)

    loaded_result = load_set_with_courts(
        request.set_root, court_path=seams.court_path, host=seams.host
    )
    if loaded_result.findings:
        print_findings(loaded_result.findings)
        print_stage(StageResult("load", False, "eval set refused", _LOAD_FIX))
        return _RunBodyOutcome(1)
    loaded = loaded_result.loaded
    if loaded is None:
        print_stage(StageResult("load", False, "eval set was not loaded", _LOAD_FIX))
        return _RunBodyOutcome(1)
    if slice_name not in loaded.slices:
        if request.unnamed and request.mode.owns_list:
            print_stage(StageResult("skip", True, f"{slice_name}: not in this eval set", ""))
            return _RunBodyOutcome(0, skipped=True)
        available = ", ".join(sorted(loaded.slices)) or "none"
        fix = _slice_fix()
        if (
            request.thinking_budget is not None or request.sampling is not None
            or request.instruction is not None or request.width is not None
        ):
            retry = report.command(request.retry_command(slice_spec=slice_spec))
            fix = f"Use an eval set containing {slice_name}, then run {retry}."
        print_stage(
            StageResult(
                "load",
                False,
                f"unknown slice {slice_name!r}; available: {available}",
                fix,
            )
        )
        return _RunBodyOutcome(1)

    if slice_spec is None:
        selected = loaded.slices[slice_name]
        print_stage(
            StageResult(
                "load",
                True,
                f"{loaded.version}: {len(loaded.cases_by_id)} cases, {len(selected)} in {slice_name}, digest {loaded.digest}",
                "",
            )
        )
        print_stage(
            StageResult(
                "run",
                False,
                f"no runner serves slice {slice_name!r}",
                "Implement the runner named by the slice, then retry.",
            )
        )
        return _RunBodyOutcome(1)

    selected = loaded.slices[slice_name]
    print_stage(
        StageResult(
            "load",
            True,
            f"{loaded.version}: {len(loaded.cases_by_id)} cases, {len(selected)} in {slice_name}, digest {loaded.digest}",
            "",
        )
    )

    prepared = _prepare(request, seams, pass_value, slice_spec, loaded, started=started)
    if prepared is None:
        return _RunBodyOutcome(1)
    if isinstance(prepared, _Skipped):
        print_stage(StageResult("skip", True, f"{slice_name}: {prepared.detail}", ""))
        return _RunBodyOutcome(0, skipped=True)

    comparand: record.ComparandRun | None = None
    if request.mode.pairs:
        comparand_result = _read_comparand(
            seams.host,
            seams.rendered_dir,
            loaded,
            slice_name,
            cast(str, request.against),
        )
        if isinstance(comparand_result, Problem):
            print_stage(
                StageResult(
                    "comparand",
                    False,
                    comparand_result.problem,
                    comparand_result.fix,
                )
            )
            return _RunBodyOutcome(1)
        comparand = comparand_result
        repeats_word = "repeat" if comparand.repeats == 1 else "repeats"
        repeats_detail = f"{comparand.repeats} {repeats_word}"
        if comparand.partial:
            # A partial comparand pairs what it holds, so the row says how much.
            completed = len({repeat for _case_id, repeat, _metrics in comparand.results})
            repeats_detail = f"{completed} of {comparand.repeats} {repeats_word}, partial"
        digest = "equal" if comparand.set_digest == loaded.digest else "differs"
        print_stage(
            StageResult(
                "comparand",
                True,
                f"run {comparand.run_id}: {comparand.slice}, {comparand.eval_set_version}, "
                f"{repeats_detail}, {len(comparand.results)} result rows, "
                f"set digest {digest}",
                "",
            )
        )

    collector = None if prepared.keep_path is None else keeping.Collector(prepared.keep_path)
    context = RunContext(
        host=seams.host,
        turns_dir=request.paths.turns_dir,
        production_dir=seams.rendered_dir,
        served_model_name=prepared.served_model_name,
        judge_prompt_id=slice_spec.judge_prompt,
        judge_retry=prepared.judge_retry,
        support_prompt_id=prepared.support_prompt_id,
        repeats=slice_spec.repeats,
        width=request.effective_width(slice_spec),
        web_search_enabled=prepared.web_search_enabled,
        progress=print,
        ranked=prepared.ranked,
        turn_overrides=prepared.turn_overrides,
        research_ids=prepared.research_ids,
        baseline=request.baseline,
        override_keys=prepared.override_keys,
        turn_generation=prepared.turn_generation,
        expected_config_hash=prepared.expected_config_hash,
        part_facts=prepared.part_facts,
        assessments=prepared.assessments,
        turns=prepared.turns,
        checkout=seams.checkout,
        image=prepared.image,
        generation=prepared.generation,
        unsigned=request.unsigned,
        tuning=request.tuning,
        started=prepared.started,
        keep=None if collector is None else collector.collect,
    )
    if pass_value.subject_change is not None:
        assert pass_value.prompt_id is not None
        context = pass_value.subject_change(context, pass_value.prompt_id)
    context = replace(context, checkpoint=prepared.checkpoint)
    run_result = _run_repeats(
        slice_spec,
        loaded,
        slice_name,
        context,
        mode=request.mode,
    )
    slice_result = run_result.result
    selection = select_cases(loaded, slice_name)
    selected_unsigned = set(selection.unsigned)
    unsigned_rows = 0
    invalid_unsigned: dict[str, None] = {}
    for result in slice_result.results:
        marked = result.metrics.get("unsigned") is True
        if result.case_id in loaded.unsigned_ids or marked:
            if request.unsigned and result.case_id in selected_unsigned and marked:
                unsigned_rows += 1
            else:
                invalid_unsigned[result.case_id] = None
    if invalid_unsigned:
        print_stage(
            StageResult(
                "run",
                False,
                f"runner returned unsigned cases: {' '.join(invalid_unsigned)}",
                _UNSIGNED_RESULT_FIX,
            )
        )
        return _RunBodyOutcome(1)
    if request.tuning:
        held_out_results = dict.fromkeys(
            result.case_id for result in slice_result.results if result.case_id in loaded.held_out_ids
        )
        if held_out_results:
            print_stage(StageResult(
                "run", False, f"runner returned held-out cases: {' '.join(held_out_results)}",
                _TUNING_RESULT_FIX,
            ))
            return _RunBodyOutcome(1)
    if slice_result.left_out:
        counted_ids = set(selection.counted)
        result_ids = {result.case_id for result in slice_result.results}
        invalid_left_out = [
            case_id for case_id, reason in slice_result.left_out.items()
            if case_id not in counted_ids or case_id in result_ids
            or not isinstance(reason, str) or reason not in LEFT_OUT_REASONS
        ]
        if invalid_left_out:
            print_stage(StageResult(
                "run", False, f"runner returned invalid left-out cases: {' '.join(invalid_left_out)}",
                _LEFT_OUT_RESULT_FIX,
            ))
            return _RunBodyOutcome(1)
    if request.mode.pairs or run_result.partial:
        cases = len({result.case_id for result in slice_result.results})
        run_detail = (
            f"{len(slice_result.results)} results over {cases} active cases, "
            f"{run_result.completed_repeats} of {run_result.requested_repeats} repeats completed"
        )
        if run_result.overrun is not None:
            run_detail += (
                f"; aborted at the window end {run_result.overrun.isoformat()}; "
                "the repeat in flight discarded"
            )
    # A repeated slice returns one result per case AND repeat, so counting the
    # results would call four gradings of two cases "four cases".
    elif slice_spec.repeats == 1:
        run_detail = f"{len(slice_result.results)} active cases evaluated"
    else:
        cases = len({result.case_id for result in slice_result.results})
        run_detail = (
            f"{len(slice_result.results)} results over {cases} active cases "
            f"at {slice_spec.repeats} repeats"
        )
    run_detail += f", {len(selection.tuning)} tuning, {len(selection.held_out)} held out"
    if request.unsigned:
        run_detail += f", {unsigned_rows} unsigned run and marked"
    elif selection.takes_signoff:
        run_detail += f", {len(selection.unsigned)} unsigned excluded"
    if slice_result.left_out:
        run_detail += f", {len(slice_result.left_out)} left out"
    if request.tuning:
        run_detail += "; tuning run read the tuning cases and no held-out case"
    print_stage(StageResult("run", True, run_detail, ""))
    print(slice_result.report, end="")
    if slice_result.report and not slice_result.report.endswith("\n"):
        print()
    if slice_result.gated_cases is not None:
        print(f"bound: {bound_text(slice_result.gated_cases, slice_result.verdict)}")
    print(f"verdict {_verdict_word(slice_result, partial=run_result.partial)}")

    comparison: reference.Comparison | None = None
    reference_version = ""
    generation_mismatch = False
    if slice_spec.compares_reference:
        comparison, reference_version, generation_mismatch = _compare_reference(
            loaded,
            slice_name,
            slice_result,
            slice_spec,
            request=request,
            prepared=prepared,
            checkout=seams.checkout,
            host=seams.host,
            rendered_dir=seams.rendered_dir,
        )
    paired: decision_stats.PairedDecision | None = None
    if request.mode.pairs:
        assert comparand is not None
        paired = _paired_decision(
            loaded,
            slice_result,
            slice_spec,
            comparand,
            requested_repeats=run_result.requested_repeats,
            completed_repeats=run_result.completed_repeats,
        )
        print_stage(StageResult("decision", True, decision_stats.describe(paired), ""))
        if slice_spec.support_prompt is not None:
            print_stage(StageResult("span-grounding", True, _paired_support_line(seams, loaded, run_result, comparand), ""))
    # A refused comparison judges nothing, so the run row carries the slice
    # gate's verdict alone; the gate row still refuses, and its fix is the
    # writer's or the restore. Refusing at load would leave the first run of a
    # new set version unrecordable, and that run is the writer's own input.
    recorded_verdict = (
        slice_result.verdict
        and not (slice_spec.regression_fails_gate and comparison is not None and comparison.regressed)
        and not (paired is not None and paired.verdict == decision_stats.LOSES)
        and not run_result.partial
    )

    kept_pin = None
    if collector is not None:
        kept = keeping.write(
            collector, slice_result.results, run_id=pass_value.run_id, slice_name=slice_name,
            judge_prompt_id=context.judge_prompt_id or "",
            generation="" if prepared.generation is None else prepared.generation.name,
            host=seams.host, production_dir=seams.rendered_dir, turns_dir=request.paths.turns_dir,
            checkout=seams.checkout, retry_command=request.retry_command(slice_spec=slice_spec),
            set_root=request.set_root, set_digest=loaded.digest,
        )
        if isinstance(kept, Problem):
            print_stage(StageResult("keep", False, kept.problem, kept.fix))
        else:
            kept_pin = kept.pin
            print_stage(StageResult(
                "keep", True,
                f"{kept_pin.lines} lines, SHA-256 {kept_pin.sha256}, "
                f"answering generator {kept.generator_repo}@{kept.generator_revision}", "",
            ))

    recorded = _record(
        request,
        seams,
        pass_value,
        loaded,
        slice_spec,
        slice_result,
        prepared,
        finished=seams.clock(),
        gate_verdict=recorded_verdict,
        partial=run_result.partial,
        requested_repeats=run_result.requested_repeats,
        decision_json=None if paired is None else decision_stats.to_json(paired),
        kept_pin=kept_pin,
    )
    if request.mode.kind == WEEKLY_KIND and request.baseline is not None and recorded.written and not run_result.partial:
        beside = _beside_lines(seams, loaded, slice_name, slice_spec, pass_value, run_result)
        if isinstance(beside, Problem):
            print_stage(StageResult("beside", True, f"reading unavailable: {beside.problem}", ""))
        else:
            detail, *lines = beside
            print_stage(StageResult("beside", True, detail, ""))
            for line in lines:
                print(line)
    record_root_fix = request.record_root_fix(slice_spec)
    rerecord_generation = (
        generation_mismatch and not run_result.partial and request.paths.name == PRODUCTION_STACK
        and prepared.generation is not None and prepared.generation.state == "live"
        # The writer refuses a dirty checkout's run, so its command is offered to a clean one alone.
        and prepared.record is not None and prepared.record.git_dirty is False
    )
    if request.mode.pairs:
        assert paired is not None
        gate_ok = _decision_gate(
            slice_result,
            slice_spec,
            comparison,
            paired,
            run_result,
            slice_name=slice_name,
            set_version=loaded.version,
            reference_version=reference_version,
            run_id=pass_value.run_id,
            written=recorded.written,
            record_root_fix=record_root_fix,
            turns_dir=request.paths.turns_dir,
            rerecord_generation=rerecord_generation,
        )
    elif comparison is None:
        gate_ok = _gate(
            slice_result, slice_spec, partial=run_result.partial,
            turns_dir=request.paths.turns_dir,
        )
    else:
        gate_ok = _reference_gate(
            slice_result,
            slice_spec,
            comparison,
            slice_name=slice_name,
            set_version=loaded.version,
            reference_version=reference_version,
            run_id=pass_value.run_id,
            written=recorded.written,
            record_root_fix=record_root_fix,
            partial=run_result.partial,
            turns_dir=request.paths.turns_dir,
            rerecord_generation=rerecord_generation,
        )
    keep_ok = collector is None or (kept_pin is not None and recorded.written)
    return _RunBodyOutcome(
        0 if gate_ok and recorded.ok and keep_ok else 1,
        written=recorded.written,
        partial=run_result.partial,
    )


def _side_overrides(
    entry: challenger.ChallengerEntry, side: str, value: str, *, pairs: str | None = None
) -> Mapping[str, object]:
    """The run row's ``overrides`` for one side of a challenger pair."""

    fields: dict[str, object] = {
        challenger.NAME_FIELD: entry.name,
        challenger.SUBJECT_FIELD: entry.subject,
        challenger.SIDE_FIELD: side,
        challenger.VALUE_FIELD: value,
    }
    if pairs is not None:
        fields[challenger.PAIRS_FIELD] = pairs
    return {challenger.OVERRIDE_KEY: fields}


def _challenger_flag_problem(args: argparse.Namespace) -> Problem | None:
    """Refuse flags that cannot describe a committed challenger pair."""

    mode, _paired_problem = _resolve_mode(args, None)
    flags = (mode.kind_flags if mode.admits_challenger else "") + (
        " --force" if getattr(args, "force", False) else ""
    )
    fix = f"Run {report.command(_challenger_retry(flags))}, then retry."
    for name in ("baseline", "override", "slice", "set", "ranked", "assessed", "decision", "against", "unsigned", "tuning"):
        value = getattr(args, name, None)
        if value is not None and value is not False:
            return Problem(f"--challenger cannot be combined with --{name}", fix)
    if getattr(args, "stack", PRODUCTION_STACK) != CI_STACK:
        return Problem("--challenger requires --stack ci", fix)
    if not mode.admits_challenger:
        return Problem(f"--challenger cannot use --kind {mode.kind}", fix)
    return None


def _keep_retry(names: tuple[str, ...], path: str) -> str:
    if len(names) != 1 or names[0] not in cross_judge.SLICES:
        names = (cross_judge.SLICE,)
    flag = _keep_flag(path)
    manual = report.command(_suite_command(names, flag))
    candidate = report.command(_suite_command(names, f" --kind {CANDIDATE_KIND} --stack {CI_STACK}{flag}"))
    return f"Run {manual}, or {candidate}."


def _keep_flag_problem(args: argparse.Namespace, names: tuple[str, ...], path: str) -> Problem | None:
    """Require one kept slice and either the home mark or an absolute file path."""

    retry = _keep_retry(names, path)
    for name in ("challenger", "decision", "set"):
        value = getattr(args, name, None)
        if value is not None and value is not False:
            flag = f"--{name}"
            return Problem(f"--keep cannot be combined with {flag}", f"Remove --keep to use {flag}. {retry}")
    if len(names) != 1 or names[0] not in cross_judge.SLICES:
        return Problem(f"--keep requires exactly one --slice from: {', '.join(cross_judge.SLICES)}", retry)
    kind = getattr(args, "kind", _MANUAL_KIND)
    if kind not in {_MANUAL_KIND, CANDIDATE_KIND}:
        return Problem(
            f"--keep requires --kind {_MANUAL_KIND} or {CANDIDATE_KIND}",
            f"Remove --keep to use another run kind. {retry}",
        )
    if path != keeping.KEEP_HOME and not Path(path).is_absolute():
        return Problem("--keep requires an absolute path", f"Choose an absolute path. {retry}")
    return None


def _list_passes(
    args: argparse.Namespace, names: tuple[str, ...], mode: _Mode, stack_name: str,
    paired_problem: Problem | None,
) -> tuple[runlists.Pass, ...] | Problem:
    """Expand the list and refuse flags that would change what it runs."""

    candidate = mode.kind == CANDIDATE_KIND
    passes = runlists.candidate_passes(names) if candidate else runlists.weekly_passes(names)
    flags = stacks.flag_fragment(CI_STACK if candidate else stack_name) + mode.kind_flags
    if isinstance(passes, Problem):
        full = report.command(_suite_command((), flags))
        return Problem(passes.problem, f"{passes.fix} For the full list, run {full}.")

    keep_path = getattr(args, "keep", None)
    retry = report.command(_suite_command(tuple(dict.fromkeys(names)), flags + _keep_flag(keep_path)))
    fix = f"Run {retry}, then retry."
    if candidate and stack_name != CI_STACK:
        return Problem(f"--kind {mode.kind} requires --stack {CI_STACK}", fix if keep_path is None else _keep_retry(names, keep_path))
    if paired_problem is not None:
        return Problem(paired_problem.problem, fix)
    for flag in ("baseline", "override", "set", "ranked", "assessed"):
        if getattr(args, flag, None) is not None:
            return Problem(f"--{flag} cannot be combined with --kind {mode.kind}", fix)
    return passes


def _admit_list(request: _Request, seams: _Seams, retry: str) -> window.WindowJudgement | None:
    """Judge the engine window once before dispatching any suite."""

    if seams.host.geteuid() != 0:
        print_stage(StageResult("admission", False, "root privileges are required", report.root_fix(retry)))
        return None
    config = _site_config(seams)
    if isinstance(config, Problem):
        print_stage(StageResult("admission", False, config.problem, config.fix))
        return None
    judgement = request.mode.judgement(seams.clock(), config.office.timezone)
    if not judgement.inside and not request.force:
        detail, fix = window.refusal_text(judgement)
        if request.mode.kind == WEEKLY_KIND:
            detail = judgement.description
        print_stage(StageResult("admission", False, detail, f"{fix} Run {report.command(retry + ' --force')}."))
        return None
    detail = window.passing_detail(judgement, request.force and not judgement.inside)
    if request.mode.kind == CANDIDATE_KIND:
        # Held from the first pass, so no converge of the sibling from another
        # checkout lands between two passes recorded under this checkout's commit.
        taken = backuplock.take(
            cast(LockingHost, seams.host),
            # A fixed label: the list's own flags can outgrow what a holder record shows.
            command=report.command_name(f"eval run --kind {CANDIDATE_KIND} --stack {CI_STACK}"),
            now=seams.clock(),
            lock=backuplock.ENGINE_LOCK,
        )
        if taken.state is backuplock.State.REFUSED:
            assert taken.problem is not None
            print_stage(StageResult("admission", False, taken.problem.problem, taken.problem.fix))
            return None
        seams.lock_claim.taken = taken.state is backuplock.State.HELD
        detail += ", engine lock taken"
    print_stage(StageResult("admission", True, f"{detail}, deadline {judgement.end.isoformat()}", ""))
    return judgement


def _run_suites(
    requests: tuple[_Request, ...], seams: _Seams, new_run_id: Callable[[], str],
) -> int:
    """Run the suites under one lock claim and report any left past the deadline.

    A suite left undispatched names the suites still to run, never one that ran.
    """

    exit_code = 0
    expired = False
    remaining = ""
    shipped_ids: dict[str, str] = {}
    for index, request in enumerate(requests, 1):
        slice_name = cast(str, request.slice_name)
        weekly = request.mode.kind == WEEKLY_KIND
        arm = request.baseline if weekly else None
        label = f"{index} of {len(requests)}: {slice_name}"
        if arm is not None:
            label += f", {baselines.baseline_label(arm, ())}"
        admission = request.admission
        if admission is not None and (expired or seams.clock() >= admission.end):
            if weekly:
                # Each weekly pass carries its own arm, so each row names its own hand run.
                own = request.retry_command(slice_spec=SLICE_RUNNERS[slice_name])
                remaining = f"Inside the window, run {report.command(own)}."
            elif not expired:
                left_names = tuple(cast(str, left.slice_name) for left in requests[index - 1:])
                retry = _suite_command(
                    left_names,
                    request.command_flags + request.width_flag(left_names) + _keep_flag(request.keep_path),
                )
                remaining = f"Inside the window, run {report.command(retry)}."
            expired = True
            exit_code = 1
            print_stage(StageResult(
                "suite", False, f"{label} did not start before the deadline {admission.end.isoformat()}",
                remaining,
            ))
            continue
        run_id = new_run_id()
        print_stage(StageResult("suite", True, f"{label}, run {run_id}", ""))
        overrides = None if arm is None else {_WEEKLY_KEY: {"arm": arm, "beside": shipped_ids.get(slice_name)}}
        outcome = _run_body(request, seams, _Pass(run_id, overrides=overrides))
        if weekly:
            whole = outcome.written and not outcome.partial
            if whole and arm is None:
                shipped_ids[slice_name] = run_id
            if (arm is None and outcome.exit_code != 0) or (not outcome.skipped and not whole):
                exit_code = 1
        elif request.mode.owns_list:
            exit_code = max(exit_code, outcome.exit_code)
        else:
            exit_code = outcome.exit_code
    return exit_code


def _run_list(
    request: _Request, seams: _Seams, passes: tuple[runlists.Pass, ...],
    names: tuple[str, ...], new_run_id: Callable[[], str],
) -> int:
    """Check every pass before admission and share that admission across the list."""

    width_flag = request.width_flag(entry.slice for entry in passes)
    retry = _suite_command(names, request.command_flags + width_flag + _keep_flag(request.keep_path))
    arm_fix = f"Correct the arm in the checkout's run list, then run {report.command(retry)}."
    requests: list[_Request] = []
    surfaces: set[CallSurface] = set()
    for entry in passes:
        merged = baselines.merge_overrides(entry.arm, (), reader=seams.reader)
        spec = SLICE_RUNNERS[entry.slice]
        required = merged if isinstance(merged, Problem) else baselines.merge_required_overrides(
            entry.slice, merged, spec.required_overrides, reader=seams.reader, retry_without=lambda _: arm_fix,
        )
        if isinstance(required, Problem):
            fix = arm_fix if seams.reader is treeconfig.IN_PROCESS else required.fix
            print(refusal(_COMMAND, required.problem, fix), file=sys.stderr)
            return 1
        arm_flags = "" if entry.arm is None else f" --baseline {entry.arm}"
        selected = replace(
            request, slice_name=entry.slice, baseline=entry.arm,
            retrieval_overrides=cast(Mapping[str, JSONValue] | None, merged),
            arm_flags=arm_flags, command_flags=arm_flags + request.command_flags,
        )
        selected_surfaces = selected.run_surfaces(spec)
        if isinstance(selected_surfaces, Problem):
            print(refusal(_COMMAND, selected_surfaces.problem, selected_surfaces.fix), file=sys.stderr)
            return 1
        problem = _flag_problem(selected, spec, surfaces=selected_surfaces)
        if problem is not None:
            retry = _suite_command(
                names, request.paths.flag_fragment + request.mode.kind_flags + width_flag + _keep_flag(request.keep_path),
            )
            print(refusal(_COMMAND, problem.problem, f"Run {report.command(retry)}, then retry."), file=sys.stderr)
            return 1
        requests.append(selected)
        surfaces.update(selected_surfaces)
    if CallSurface.ENGINE in surfaces:
        admission = _admit_list(request, seams, retry)
        if admission is None:
            return 1
        requests = [replace(selected, admission=admission) for selected in requests]
    elif request.force:
        unforced = report.command(_suite_command(names, request.command_flags.replace(" --force", "", 1) + width_flag))
        print(refusal(
            _COMMAND, "--force requires at least one suite that reaches the engine",
            f"Run {unforced}, then retry.",
        ), file=sys.stderr)
        return 1
    return _run_suites(tuple(requests), seams, new_run_id)


def run_eval(
    args: argparse.Namespace,
    *,
    host: Host | None = None,
    checkout_root: PathLike | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered",
    site_path: PathLike = "/etc/gideon/site.yaml",
    clock: Callable[[], datetime] | None = None,
    conditions: ConditionsReader | None = None,
    run_id_factory: Callable[[], str] | None = None,
    court_path: PathLike | None = None,
    models_path: PathLike | None = None,
    models_root: PathLike = weights.MODELS_ROOT,
    sleep: Callable[[float], None] = time.sleep,
    raise_signal: Callable[[int], None] = signal.raise_signal,
    reader: treeconfig.Reader | None = None,
    kept_home: kepthome.Home | None = None,
) -> int:
    """Run ``eval run``'s ordered stages and return the exit code.

    The flag check validates the merged retrieval overrides and reads the
    effective query plan from the request before any stage.
    With ``--keep``, the keep stage writes graded answers after the report and
    reference comparison, before the record stage writes the run and its pin.
    The record stage reads engine conditions over an engine-reaching pass's span.
    """

    if getattr(args, "ranked", None) == "-" and getattr(args, "assessed", None) == "-":
        print(refusal(
            _COMMAND, "--ranked - cannot be combined with --assessed -", "Use one file a call on standard input.",
        ), file=sys.stderr)
        return 1
    checkout = Path(__file__).parents[2] if checkout_root is None else Path(checkout_root)
    reader = treeconfig.IN_PROCESS if reader is None else reader
    io = RealHost() if host is None else host
    now = (lambda: datetime.now(UTC)) if clock is None else clock
    new_run_id = (lambda: str(uuid4())) if run_id_factory is None else run_id_factory
    names = _slice_names(getattr(args, "slice", None))
    keep_path = getattr(args, "keep", None)
    if keep_path is not None and (keep_problem := _keep_flag_problem(args, names, keep_path)) is not None:
        print(refusal(_COMMAND, keep_problem.problem, keep_problem.fix), file=sys.stderr)
        return 1
    mode, paired_problem = _resolve_mode(args, names[0] if names else None)
    stack_name = getattr(args, "stack", PRODUCTION_STACK)
    passes: tuple[runlists.Pass, ...] = ()
    if mode.owns_list:
        expanded = _list_passes(args, names, mode, stack_name, paired_problem)
        if isinstance(expanded, Problem):
            print(refusal(_COMMAND, expanded.problem, expanded.fix), file=sys.stderr)
            return 1
        passes = expanded
    stack_flag = stacks.flag_fragment(stack_name)
    force_flag = " --force" if getattr(args, "force", False) else ""
    generation_name = getattr(args, "generation", None)
    generation_flag = "" if generation_name is None else f" --generation {generation_name}"
    engine_flags = force_flag + generation_flag
    unsigned = bool(getattr(args, "unsigned", False))
    tuning = bool(getattr(args, "tuning", False))
    selection_flags = (" --unsigned" if unsigned else "") + (" --tuning" if tuning else "")
    requested_width = getattr(args, "width", None)
    width_flag = "" if requested_width is None else f" --width {requested_width}"
    retry_selection = " --tuning" if unsigned and tuning else selection_flags
    thinking_budget = getattr(args, "thinking_budget", None)
    budget_flag = ""
    if thinking_budget is not None:
        budget_problem = _thinking_budget_flag_problem(
            args, names, thinking_budget, stack_flag + engine_flags + retry_selection + width_flag,
        )
        if budget_problem is not None:
            print(refusal(_COMMAND, budget_problem.problem, budget_problem.fix), file=sys.stderr)
            return 1
        budget_flag = f" --thinking-budget {thinking_budget}"
    sampling_id = getattr(args, SAMPLING, None)
    sampling_flag = ""
    if sampling_id is not None:
        sampling_problem = _sampling_flag_problem(
            args, names, sampling_id, stack_flag + engine_flags + width_flag, selection=retry_selection,
        )
        if sampling_problem is not None:
            print(refusal(_COMMAND, sampling_problem.problem, sampling_problem.fix), file=sys.stderr)
            return 1
        sampling_flag = f" --sampling {sampling_id}"
    instruction_id = getattr(args, INSTRUCTION, None)
    instruction_flag = ""
    if instruction_id is not None:
        instruction_problem = _instruction_flag_problem(
            args, names, instruction_id, stack_flag + engine_flags + width_flag, selection=retry_selection,
        )
        if instruction_problem is not None:
            print(refusal(_COMMAND, instruction_problem.problem, instruction_problem.fix), file=sys.stderr)
            return 1
        instruction_flag = f" --instruction {instruction_id}"

    if mode.challenger:
        flag_problem = _challenger_flag_problem(args)
        if flag_problem is not None:
            print(refusal(_COMMAND, flag_problem.problem, flag_problem.fix), file=sys.stderr)
            return 1

    baseline = getattr(args, "baseline", None)
    raw_pairs: tuple[tuple[str, str], ...] = tuple(getattr(args, "override", None) or ())
    pairs = tuple((key, baselines.read_override_value(text)) for key, text in raw_pairs)
    # A slice that cannot run an arm keeps the local flag-check ordering without
    # asking a served tree that the pass will never call.
    arm_reader = reader if names and all(
        (spec := SLICE_RUNNERS.get(name)) is not None and CallSurface.RESEARCH in spec.surfaces for name in names
    ) and getattr(args, "ranked", None) is None else treeconfig.IN_PROCESS
    merged = baselines.merge_overrides(baseline, pairs, reader=arm_reader)
    if isinstance(merged, Problem):
        print(refusal(_COMMAND, merged.problem, merged.fix), file=sys.stderr)
        return 1
    # The value reader yields JSON values and the turn validates their shape.
    retrieval_overrides = cast(Mapping[str, JSONValue] | None, merged)
    arm_flags = "" if baseline is None else f" --baseline {baseline}"
    arm_flags += "".join(baselines.override_flag(key, value) for key, value in pairs)
    mode_flags = ("" if mode.challenger else stack_flag) + mode.kind_flags
    against = getattr(args, "against", None)
    decision_flags = ""
    if mode.pairs and isinstance(against, str) and against:
        decision_flags = f" --decision --against {against}"
    research_flags = budget_flag + sampling_flag + instruction_flag
    command_flags = research_flags + mode_flags + decision_flags + engine_flags + selection_flags
    if requested_width is not None:
        listed = tuple(dict.fromkeys(entry.slice for entry in passes)) if mode.owns_list else None
        width_problem = _width_flag_problem(
            args, names, mode, requested_width, arm_flags + command_flags, expanded=listed,
        )
        if width_problem is not None:
            print(refusal(_COMMAND, width_problem.problem, width_problem.fix), file=sys.stderr)
            return 1

    entry: challenger.ChallengerEntry | None = None
    subject: challenger.ChallengerSubject | None = None
    if mode.challenger:
        if not nogpu.is_build_box(io):
            print_stage(
                StageResult(
                    "challenger",
                    False,
                    nogpu.NOT_BUILD_BOX_DETAIL,
                    "The challenger runs on the build box alone; on this box run "
                    f"{report.command('eval run --slice <name>')} instead.",
                )
            )
            return 1
        challenger_result = challenger.load_challenger(
            checkout / challenger.CHALLENGER_PATH, host=io
        )
        if challenger_result.findings:
            print(challenger.render_findings(challenger_result.findings), file=sys.stderr)
            print_stage(
                StageResult(
                    "challenger",
                    False,
                    "committed challenger refused",
                    challenger.CHALLENGER_FIX,
                )
            )
            return 1
        assert challenger_result.config is not None
        entry = challenger_result.config.challenger
        if entry is None:
            print_stage(
                StageResult(
                    "challenger",
                    True,
                    "skipped — none set; nothing was evaluated and nothing recorded",
                    "",
                )
            )
            return 0
        subject = next(item for item in challenger.SUBJECTS if item.name == entry.subject)
        print_stage(
            StageResult(
                "challenger",
                True,
                f"{entry.name}: subject {entry.subject}, slice {subject.slice_name}, "
                f"release {entry.release}, challenger {entry.challenger}",
                "",
            )
        )
    supplied_root = getattr(args, "set", None)
    flag_problem = _selection_flag_problem(
        names, mode, arm_flags + research_flags + ("" if mode.challenger else stack_flag)
        + engine_flags + width_flag,
        unsigned=unsigned, tuning=tuning,
        supplied_set=supplied_root is not None, stack_flag=stack_flag,
        named_arm=sampling_id is not None or instruction_id is not None,
    )
    if flag_problem is not None:
        print(refusal(_COMMAND, flag_problem.problem, flag_problem.fix), file=sys.stderr)
        return 1
    if not mode.owns_list:
        baseline_problem = _baseline_flag_problem(
            args, names, command_flags + width_flag, arm_flags, retrieval_overrides, reader=reader,
        )
        if baseline_problem is not None:
            print(refusal(_COMMAND, baseline_problem.problem, baseline_problem.fix), file=sys.stderr)
            return 1
    command_flags = arm_flags + command_flags
    # Judged before the stack resolves, since a ci stack selects its secrets directory.
    suite_problem = _suite_problem(
        names,
        mode,
        command_flags + width_flag,
        f"{arm_flags}{stack_flag} --kind {NIGHTLY_KIND}{force_flag}{generation_flag}{width_flag}",
        supplied_set=supplied_root is not None,
    )
    if suite_problem is not None:
        print(refusal(_COMMAND, suite_problem.problem, suite_problem.fix), file=sys.stderr)
        return 1
    paths = stacks.resolve_stack(stack_name, rendered_dir)
    actual_models = checkout / "models.lock" if models_path is None else models_path
    set_root = checkout / SET_ROOT if supplied_root is None else Path(supplied_root)
    selected_court_path = courts.default_courts_path() if checkout_root is None else checkout / "courts.yaml"
    if court_path is not None:
        selected_court_path = Path(court_path)
    request = _Request(
        slice_name=(
            subject.slice_name
            if mode.challenger and subject is not None
            else names[0] if names else None
        ),
        mode=mode,
        paths=paths,
        force=bool(getattr(args, "force", False)),
        against=against,
        ranked_path=getattr(args, "ranked", None),
        assessed_path=getattr(args, "assessed", None),
        generation_name=generation_name,
        keep_path=keep_path,
        baseline=baseline,
        retrieval_overrides=retrieval_overrides,
        arm_flags=arm_flags,
        thinking_budget=thinking_budget,
        sampling=sampling_id,
        instruction=instruction_id,
        unsigned=unsigned,
        tuning=tuning,
        set_root=set_root,
        supplied_set=supplied_root is not None,
        command_flags=command_flags,
        paired_problem=paired_problem,
        width=requested_width,
        unnamed=mode.owns_list and not names,
        reader=reader,
    )
    seams = _Seams(
        host=io,
        checkout=checkout,
        rendered_dir=rendered_dir,
        site_path=site_path,
        models_path=actual_models,
        models_root=models_root,
        court_path=selected_court_path,
        clock=now,
        conditions=read_engine_conditions if conditions is None else conditions,
        sleep=sleep,
        lock_claim=_EngineLockClaim(),
        kept_home=kepthome.Home() if kept_home is None else kept_home,
        reader=reader,
    )

    def drain_and_raise(signum: int) -> None:
        width.drain()
        raise_signal(signum)

    try:
        with run.stopping(raise_signal=drain_and_raise), width.stopping():
            if mode.owns_list:
                return _run_list(request, seams, passes, names, new_run_id)
            if not mode.challenger:
                if len(names) <= 1:
                    return _run_body(request, seams, _Pass(new_run_id())).exit_code
                requests = tuple(replace(request, slice_name=name) for name in names)
                return _run_suites(requests, seams, new_run_id)

            assert entry is not None and subject is not None
            release_id, challenger_id = new_run_id(), new_run_id()
            print_stage(
                StageResult(
                    "side", True, f"release run {release_id}: {entry.release}", ""
                )
            )
            release_outcome = _run_body(
                request,
                seams,
                _Pass(
                    release_id,
                    prompt_id=entry.release,
                    overrides=_side_overrides(entry, challenger.RELEASE_SIDE, entry.release),
                ),
            )
            if not release_outcome.written or release_outcome.partial:
                print_stage(
                    StageResult(
                        "side",
                        False,
                        f"challenger run {challenger_id} did not start: release run {release_id} "
                        "was not recorded or was partial, so nothing can pair",
                        request.challenger_retry_fix(),
                    )
                )
                return 1

            print_stage(
                StageResult(
                    "side",
                    True,
                    f"challenger run {challenger_id}: {entry.challenger}, pairs {release_id}",
                    "",
                )
            )
            challenger_outcome = _run_body(
                request,
                seams,
                _Pass(
                    challenger_id,
                    prompt_id=entry.challenger,
                    subject_change=subject.change,
                    overrides=_side_overrides(
                        entry, challenger.CHALLENGER_SIDE, entry.challenger, pairs=release_id
                    ),
                ),
            )
            return 0 if release_outcome.exit_code == challenger_outcome.exit_code == 0 else 1
    finally:
        # A nested pass holds nothing of its own; the real host keys one descriptor per path.
        if seams.lock_claim.taken:
            backuplock.release(cast(LockingHost, io), lock=backuplock.ENGINE_LOCK)
