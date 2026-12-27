"""Shared result types for evaluation runners."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from gideon.evaluation.rankmetrics import Coordinates
from gideon.host.sysio import Host, PathLike

if TYPE_CHECKING:
    from gideon.evaluation.assessments import Assessments
    from gideon.evaluation.generation import GenerationAccess
    from gideon.evaluation.keeping import KeptTurn
    from gideon.evaluation.sampling import HeldSet
    from gideon.evaluation.turns.access import TurnAccess

type JSONValue = None | bool | int | float | str | list[JSONValue] | Mapping[str, JSONValue]

WEB_SEARCH_OFF: Final[str] = "web-search-off"
LEFT_OUT_REASONS: Final[Mapping[str, str]] = {
    WEB_SEARCH_OFF: "web search is off on this stack",
}
"""Each reason a runner may leave a case out, its code mapped to its report phrase."""
LEFT_OUT_KEY: Final[str] = "left_out"
"""The run's overrides key for the mapping of left-out case ids to reason codes."""
LEFT_OUT_FIX: Final[str] = "Run this slice on a stack with web search."
"""The fix of every refusal a left-out case causes: only a run that sent every case answers it."""


class CallSurface(Enum):
    """A surface an evaluation slice reaches, and whether it is on the box.

    The record surface asks ``preconditions`` for root and the site file but
    probes no reader; a runner reports the database refusal if its read fails.
    The stores surface resolves one index generation before the run and probes
    no store.
    A retrieve-only Research turn reaches no engine while the query plan is
    off. When the plan is on, the slice registry counts the engine for the run.
    A runner whose Research turns generate also names the engine surface.
    """

    ENGINE = ("engine", True)
    IMAGE = ("image", True)
    RECORD = ("record", True)
    RESEARCH = ("research", True)
    STORES = ("stores", True)
    TURNS = ("turns", True)
    RANKED_FILE = ("ranked-file", False)

    def __init__(self, _name: str, on_box: bool) -> None:
        self.on_box = on_box


@dataclass(frozen=True, slots=True)
class CaseResult:
    """One case result with judge-derived values in ``judge`` and ``support`` alone.

    Everything except ``judge`` is content-free, and nothing derived from a
    judge's score may sit outside those two fields. ``support`` holds the span
    grounding document when the answer was measured.
    """

    case_id: str
    repeat: int
    verdict: str
    metrics: Mapping[str, JSONValue]
    judge: Mapping[str, JSONValue] | None = None
    latency_ms: float | None = None
    provenance_ref: str | None = None
    support: Mapping[str, JSONValue] | None = None

    def __repr__(self) -> str:
        """Keep the judge's reason out of diagnostic representations.

        ``judge`` is the one field that can carry model-written text, so the
        generated repr would otherwise print the reason that ``judge.Verdict``
        takes care to redact.
        """

        judge = None if self.judge is None else "<redacted>"
        return (
            "CaseResult("
            f"case_id={self.case_id!r}, repeat={self.repeat!r}, "
            f"verdict={self.verdict!r}, metrics={self.metrics!r}, "
            f"judge={judge}, latency_ms={self.latency_ms!r}, "
            f"provenance_ref={self.provenance_ref!r})"
        )


@dataclass(frozen=True, slots=True)
class SliceResult:
    """The code-computed gate verdict, report, and per-case results.

    ``gated_cases`` counts the cases the zero-tolerance verdict read, each one
    a case whose single failure fails the gate. It is ``None`` for a slice
    whose gate is not zero-tolerance.
    ``left_out`` maps case ids to registered reason codes. Each left-out case
    has no ``CaseResult``, contributes to neither ``gated_cases`` nor the
    bound, and never counts as a pass.
    """

    verdict: bool
    report: str
    results: tuple[CaseResult, ...]
    gated_cases: int | None = field(default=None, kw_only=True)
    left_out: Mapping[str, str] = field(default_factory=dict, kw_only=True)


def no_checkpoint() -> None:
    """Let a run with no deadline pass every checkpoint."""


@dataclass(frozen=True, slots=True)
class ImageAccess:
    """The pinned service image and checkout mounted for one image-backed run."""

    reference: str
    checkout: PathLike


@dataclass(frozen=True, slots=True)
class PartRunFacts:
    """The overrides sent on a part's turns, the expected hash, and the reported keys."""

    turn_overrides: Mapping[str, JSONValue]
    expected_config_hash: str
    override_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RunContext:
    """The host seams and runner settings for one evaluation slice.

    ``turns_dir`` is the rendered directory of the stack whose turns run.
    ``production_dir`` is the rendered directory of the project whose engine the judge calls.
    ``started`` bounds record reads to rows written since the run began.
    ``support_prompt_id`` names the registered prompt for span grounding when enabled.
    ``judge_retry`` holds the sampling settings and seed for either grading prompt.
    ``checkout`` is the tree the run takes its cases, reference, and provenance
    from; a runner reads release content such as seeds beneath it, never beside
    its own module. It is none when no command supplied a checkout.
    ``turns`` is present for a slice that drives turns through the harness's
    service or managed frontend drivers.
    ``image`` is present for a slice that runs code in the pinned service image.
    ``generation`` is present for a slice that names the stores surface.
    ``turn_overrides`` is the mapping sent to the Research turn, or None for
    the shipped configuration. A slice whose plan decides whether it reaches
    the engine carries ``query_plan`` even on a shipped run, so the turn uses
    the plan that decided engine admission. ``research_ids`` names the sampling
    set and Legal instruction when known to the run. ``baseline`` is the selected
    baseline word, or None when omitted. ``override_keys`` names the explicitly
    supplied retrieval override keys. ``turn_generation`` is the name sent to
    ``/turn``, or None for its default live read.
    ``expected_config_hash`` is prepared for the
    selected Research stack, or None for a slice without a Research surface.
    ``part_facts`` holds, by part name, the facts prepared for a composite's
    part that requires overrides. The composite alone reads it, never a
    runner; a part without requirements runs under the run's own facts.
    ``assessments`` is the optional judge-derived input with grades by query
    and coordinates, the prompt, and the model. Runners may put facts derived
    from it under ``judge`` alone in case results.
    The optional ``keep`` sink receives the case's texts for each reference grading.
    ``checkpoint`` is called by a runner between cases and before a case's
    further turns, and a runner never catches what it raises: past the run's
    deadline it raises ``window.WindowOverrun``, so no turn starts after the
    window's end. The command also calls it around every runner call, which
    bounds a runner that never calls it; the default is a no-op.
    ``width`` is the number of cases a wide runner may work at once, set by
    the command. The default is one.
    ``web_search_enabled`` says whether the stack is meant to have web search.
    The command sets it so a runner can read the policy directly.
    ``unsigned`` opts in to unsigned cases and ``tuning`` selects tuning cases.
    Runners that read neither flag are unchanged. ``message_id_factory`` mints
    a message id per call, a random UUID as text by default.
    """

    host: Host
    turns_dir: PathLike
    production_dir: PathLike
    served_model_name: str | None
    judge_prompt_id: str | None
    repeats: int
    progress: Callable[[str], None]
    ranked: Mapping[str, tuple[Coordinates, ...]] | None = None
    assessments: Assessments | None = field(default=None, kw_only=True)
    judge_retry: HeldSet | None = field(default=None, kw_only=True)
    support_prompt_id: str | None = field(default=None, kw_only=True)
    turns: TurnAccess | None = None
    checkpoint: Callable[[], None] = no_checkpoint
    width: int = field(default=1, kw_only=True)
    web_search_enabled: bool = field(default=True, kw_only=True)
    checkout: PathLike | None = None
    image: ImageAccess | None = None
    generation: GenerationAccess | None = None
    turn_overrides: Mapping[str, JSONValue] | None = field(default=None, kw_only=True)
    research_ids: tuple[str | None, str | None] = field(default=(None, None), kw_only=True)
    baseline: str | None = field(default=None, kw_only=True)
    override_keys: tuple[str, ...] = field(default=(), kw_only=True)
    turn_generation: str | None = field(default=None, kw_only=True)
    expected_config_hash: str | None = field(default=None, kw_only=True)
    part_facts: Mapping[str, PartRunFacts] = field(default_factory=dict, kw_only=True)
    unsigned: bool = field(default=False, kw_only=True)
    tuning: bool = field(default=False, kw_only=True)
    started: datetime | None = field(default=None, kw_only=True)
    message_id_factory: Callable[[], str] = field(default=lambda: str(uuid4()), kw_only=True)
    keep: Callable[[KeptTurn], None] | None = field(default=None, kw_only=True)
