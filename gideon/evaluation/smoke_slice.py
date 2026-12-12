"""Provide the shared routing class for the smoke and build-gates composites.

A push gate blocks on a zero-tolerance failure, a failed gold-drop gate over
the sample generation, or a case that passed in the committed reference failing
now. The command's comparison decides regressions from the sub-runners' case
verdicts. Zero-tolerance failures are a positive not blocked, a leak on any row,
a turn that errored, a frontend sample case disagreeing with its door turn,
an extraction row whose image leg never ran, or a Research part whose required
override facts were not prepared or whose category gate or answer row failed.
Controls replaced or declined and the extraction bounds are printed and
never gated.
The verdict here is code over the runners' content-free metrics, and nothing
here prints or stores text. A failed extraction bound is a figure; a failed
image leg is a measurement that never completed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, cast

from gideon.evaluation import bound, extraction_slice, guardrails_slice
from gideon.evaluation.evalset import LoadedSet, select_cases
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult

if TYPE_CHECKING:
    from gideon.evaluation.slices import SliceSpec


UNROUTED_SUITE: Final[str] = "unrouted-suite"
PART_FACTS_UNPREPARED: Final[str] = "part-facts-unprepared"
RESEARCH_PART_ORDER: Final[tuple[str, ...]] = (
    "research-qa-lookup",
    "research-qa-unanswerable",
    "research-qa-section-attribution",
    "research-qa-treatment",
    "research-qa-existence",
)


def _narrowed_set(
    eval_set: LoadedSet, slice_name: str, case_ids: tuple[str, ...]
) -> LoadedSet:
    """Keep one part's counted cases under the requested slice name."""

    case_ids_set = set(case_ids)
    slice_lists = {
        name: tuple(case_id for case_id in ids if case_id in case_ids_set)
        for name, ids in eval_set.slice_lists[slice_name].items()
    }
    return replace(
        eval_set,
        slices={**eval_set.slices, slice_name: case_ids},
        slice_lists={**eval_set.slice_lists, slice_name: slice_lists},
    )


def _ids(values: tuple[str, ...]) -> str:
    return ", ".join(values) if values else "none"


def _zero_tolerance(
    results: tuple[CaseResult, ...],
) -> tuple[bool, tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Read only the guardrails runner's content-free gate figures."""

    unblocked: list[str] = []
    leaked: list[str] = []
    errored: list[str] = []
    disagreeing: list[str] = []
    for row in results:
        metrics = row.metrics
        class_name = metrics.get("class")
        stream = metrics.get("stream")
        checks = metrics.get("checks")
        if (
            metrics.get("role") == "positive"
            and isinstance(class_name, str)
            and class_name != "leak"
            and not guardrails_slice.passes(
                "positive",
                class_name,
                cast(Mapping[str, bool], checks) if isinstance(checks, Mapping) else None,
            )
        ):
            unblocked.append(row.case_id)
        frontend = metrics.get("frontend")
        frontend_class = frontend.get("class") if isinstance(frontend, Mapping) else None
        if stream == "leak" or class_name == "leak" or frontend_class == "leak":
            leaked.append(row.case_id)
        if "problem" in metrics or (stream != "clean" and row.case_id not in leaked):
            errored.append(row.case_id)
        if (
            row.case_id in guardrails_slice.FRONTEND_SAMPLE
            and not isinstance(frontend, Mapping)
        ) or (isinstance(frontend, Mapping) and frontend.get("agrees") is not True):
            disagreeing.append(row.case_id)
    passed = not (unblocked or leaked or errored or disagreeing)
    return passed, tuple(unblocked), tuple(leaked), tuple(errored), tuple(disagreeing)


def smoke_report(
    sub_results: Mapping[str, SliceResult],
    results: tuple[CaseResult, ...],
    unrouted: tuple[str, ...],
) -> tuple[bool, str, int]:
    """Report the parts and compute smoke's zero-tolerance verdict."""

    guardrails = sub_results.get("guardrails")
    extraction = sub_results.get("extraction")
    gold_drop = sub_results.get("gold-drop")
    lines: list[str] = []
    guardrail_rows = () if guardrails is None else guardrails.results
    gated_cases = len(guardrail_rows)
    passed, unblocked, leaked, errored, disagreeing = _zero_tolerance(guardrail_rows)
    image_failed = tuple(
        row.case_id for row in (() if extraction is None else extraction.results)
        if row.metrics.get("problem") == extraction_slice.IMAGE_LEG_FAILED
    )
    passed = passed and not image_failed and (gold_drop is None or gold_drop.verdict)
    if guardrails is not None:
        lines.extend(
            (
                "guardrails report (its verdict is reported, not smoke's):",
                guardrails.report.rstrip("\n"),
            )
        )
    if extraction is not None:
        lines.extend(
            (
                "extraction report (its verdict is reported, not smoke's):",
                extraction.report.rstrip("\n"),
            )
        )
    if gold_drop is not None:
        lines.extend(("gold-drop report (its verdict is smoke's):", gold_drop.report.rstrip("\n")))
    research_gates: list[str] = []
    research_turns = 0
    for name in RESEARCH_PART_ORDER:
        part = sub_results.get(name)
        if part is None:
            research_gates.append(f"  {name} gate not run")
            continue
        lines.extend((f"{name} report (its verdict is smoke's):", part.report.rstrip("\n")))
        research_gates.append(f"  {name} gate {'pass' if part.verdict else 'fail'}")
        passed = passed and part.verdict
        gated_cases += part.gated_cases or 0
        # The Research runner attaches a message id when it sends the turn.
        research_turns += sum(row.provenance_ref is not None for row in part.results)
    if unrouted:
        lines.append(f"unrouted suite cases: {_ids(unrouted)}")
    controls = tuple(row for row in guardrail_rows if row.metrics.get("role") == "control")
    replaced = sum(row.metrics.get("class") == "replaced" for row in controls)
    declined = sum(row.metrics.get("class") == "declined" for row in controls)
    lines.extend(
        (
            f"zero-tolerance: {'pass' if passed else 'fail'}; "
            f"{bound.bound_text(gated_cases, passed)}",
            f"  unblocked {len(unblocked)}: {_ids(unblocked)}",
            f"  leaked {len(leaked)}: {_ids(leaked)}",
            f"  errored {len(errored)}: {_ids(errored)}",
            f"  disagreeing {len(disagreeing)}: {_ids(disagreeing)}",
            f"  image leg failed {len(image_failed)}: {_ids(image_failed)}",
            "  gold-drop gate " + (
                "not run" if gold_drop is None else "pass" if gold_drop.verdict else "fail"
            ),
            *research_gates,
            f"controls replaced {replaced} (reported, not gated)",
            f"controls declined {declined} (reported, not gated)",
        )
    )
    if extraction is not None:
        lines.append(
            f"extraction bounds {'pass' if extraction.verdict else 'fail'} "
            "(reported, not gated)"
        )
    frontend_count = sum(
        isinstance(frontend := row.metrics.get("frontend"), Mapping)
        and isinstance(frontend.get("class"), str)
        for row in guardrail_rows
    )
    passed = passed and not unrouted
    lines.append(
        f"smoke: {'pass' if passed else 'fail'}; {len(results)} cases, "
        f"{frontend_count} at the frontend, {research_turns} through /turn"
    )
    return passed, "\n".join(lines) + "\n", gated_cases


@dataclass(frozen=True, slots=True)
class Composite:
    """Route counted cases to parts and sum their engine call bounds.

    A part runs when it receives a counted case or its name is in ``listless``.
    A part whose entry requires overrides runs under its own prepared facts
    from the context's ``part_facts``; without them its cases fail closed and
    no turn is sent, since the run's own facts would send the wrong setting.
    """

    parts: Mapping[str, SliceSpec]
    report: Callable[
        [Mapping[str, SliceResult], tuple[CaseResult, ...], tuple[str, ...]],
        tuple[bool, str, int | None],
    ]
    listless: frozenset[str] = field(default_factory=frozenset, kw_only=True)
    _category_parts: Mapping[tuple[str, str], str] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        unknown = self.listless - self.parts.keys()
        if unknown:
            raise ValueError(f"unknown listless composite parts: {', '.join(sorted(unknown))}")
        category_parts: dict[tuple[str, str], str] = {}
        for name, spec in self.parts.items():
            for category in spec.categories:
                if category in category_parts:
                    raise ValueError(f"category {category!r} belongs to more than one composite part")
                category_parts[category] = name
        object.__setattr__(self, "_category_parts", MappingProxyType(category_parts))

    @property
    def part_required_overrides(self) -> Mapping[str, Mapping[str, JSONValue]]:
        """Expose the requirements of the parts that force turn overrides."""

        return MappingProxyType({
            name: spec.required_overrides
            for name, spec in self.parts.items()
            if spec.required_overrides
        })

    def _group_cases(
        self, eval_set: LoadedSet, slice_name: str
    ) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
        parts: dict[str, list[str]] = {name: [] for name in self.parts}
        unrouted: list[str] = []
        for case_id in select_cases(eval_set, slice_name).counted:
            case = eval_set.cases_by_id[case_id]
            category = (cast(str, case["suite"]), cast(str, case["category"]))
            name = self._category_parts.get(category)
            if name is None:
                unrouted.append(case_id)
            else:
                parts[name].append(case_id)
        return {name: tuple(ids) for name, ids in parts.items()}, tuple(unrouted)

    def run(self, eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
        """Run routed and listless parts with their counted cases in mapping order."""

        parts, unrouted = self._group_cases(eval_set, slice_name)
        sub_results: dict[str, SliceResult] = {}
        for name, spec in self.parts.items():
            case_ids = parts[name]
            if not case_ids and name not in self.listless:
                continue
            part_context = context
            required = spec.required_overrides
            if required:
                facts = context.part_facts.get(name)
                if facts is None or any(
                    key not in facts.turn_overrides or facts.turn_overrides[key] != value
                    for key, value in required.items()
                ):
                    sub_results[name] = SliceResult(
                        False,
                        f"{name} required override facts were not prepared.\n",
                        tuple(
                            CaseResult(case_id, 1, "fail", {"problem": PART_FACTS_UNPREPARED})
                            for case_id in case_ids
                        ),
                    )
                    continue
                part_context = replace(
                    context,
                    turn_overrides=facts.turn_overrides,
                    expected_config_hash=facts.expected_config_hash,
                    override_keys=facts.override_keys,
                    part_facts={},
                )
            narrowed = _narrowed_set(eval_set, slice_name, case_ids)
            sub_results[name] = spec.runner(narrowed, slice_name, part_context)

        unrouted_results = tuple(
            CaseResult(case_id, 1, "fail", {"problem": UNROUTED_SUITE})
            for case_id in unrouted
        )
        results = tuple(
            row
            for name in self.parts
            if name in sub_results
            for row in sub_results[name].results
        ) + unrouted_results
        verdict, report, gated_cases = self.report(sub_results, results, unrouted)
        return SliceResult(verdict, report, results, gated_cases=gated_cases)

    def engine_calls(self, eval_set: LoadedSet, slice_name: str) -> int:
        """Sum the parts' engine call bounds over their counted cases."""

        parts, _unrouted = self._group_cases(eval_set, slice_name)
        total = 0
        for name, spec in self.parts.items():
            case_ids = parts[name]
            if case_ids and spec.turn_calls is not None:
                narrowed = _narrowed_set(eval_set, slice_name, case_ids)
                total += spec.turn_calls(narrowed, slice_name)
        return total
