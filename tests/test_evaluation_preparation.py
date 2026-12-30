"""Contracts for the evaluation slice registry's call surfaces."""

import ast
import hashlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]
from test_engine_verify import completed, models_text
from test_evaluation_assessments import FIXTURE_MODEL, FIXTURE_PROMPT
from test_evaluation_record import read_psql_set
from test_evaluation_run import (
    LOCAL_RESEARCH_DETAIL,
    NOW,
    ROOT,
    EvalHost,
    _copy_sibling_artifacts,
    _generation_row,
    _invoke,
    _invoke_engine_command,
    _nightly_start,
    _run_kwargs,
    _sibling_row,
    fixture_judge_retry,
)
from test_judge import PREMISE_CORRECTION_PROMPT, PROMPT
from test_judgments_slice import (
    _assessed_file,
    _binding,
    _coordinate,
    _fixture,
    _judgments_host,
    _ranked_file,
    _summary_line,
    _write_sql,
)
from test_lastmile_slice import write_set
from test_render_ci import inputs, mapping
from test_research_qa_slice import (
    EXISTENCE,
    LOOKUP,
    REPORTED_SLICES,
    RETRIEVAL,
    SYNTHESIS,
    UNANSWERABLE,
    ResearchQAHost,
    _case,
    _set,
)

from gideon.cli import build_parser
from gideon.evaluation import (
    baselines,
    challenger,
    command,
    guardrails_legal_slice,
    lastmile,
    lastmile_slice,
    longcontext,
    longcontext_slice,
    planted_slice,
    rankmetrics2,
    research_qa_slice,
    sampling,
    slices,
    span_grounding,
    stacks,
    treeconfig,
)
from gideon.evaluation.assessments import (
    ASSESSMENTS_FIX,
    ASSESSMENTS_LABEL,
    Assessments,
)
from gideon.evaluation.evalset import SET_ROOT, EvalSetLoadResult, LoadedSet
from gideon.evaluation.generation import (
    COLLECTION,
    NoLiveGeneration,
    resolve_generation,
)
from gideon.evaluation.rankmetrics import RELEVANT_GRADE
from gideon.evaluation.results import (
    LEFT_OUT_KEY,
    WEB_SEARCH_OFF,
    JSONValue,
    PartRunFacts,
    RunContext,
    SliceResult,
)
from gideon.evaluation.slices import SLICE_RUNNERS, CallSurface, SliceSpec, is_plain_run
from gideon.evaluation.smoke_slice import Composite
from gideon.host import backuplock, images, models, report, secrets, stack, weights
from gideon.host.corpus.lockfile import (
    read_lockfile_directory,
    render_errors,
    render_lockfile,
)
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK, ci_compose_document
from gideon.host.render.engine import GENERATOR, RERANK
from gideon.host.render.owui import GENERAL_MODEL_ID
from gideon.host.sysio import Host, ReadBytesHost
from gideon.turn import config as turn_config
from gideon.turn.research import (
    INSTRUCTION,
    RESEARCH_CONFIG,
    SAMPLING,
    THINKING_BUDGET,
    ThinkingArm,
    turn_hash,
)

_ENGINE_RESEARCH_SURFACES = frozenset({CallSurface.ENGINE, CallSurface.RESEARCH, CallSurface.STORES})


class SliceSurfaces(unittest.TestCase):
    """Each registry entry names the surfaces its runs reach."""

    def test_long_context_lengths_share_one_serial_engine_and_record_shape(self) -> None:
        entries = {name: spec for name, spec in SLICE_RUNNERS.items() if name.startswith("long-context")}
        self.assertEqual(entries.keys(), longcontext.LENGTHS.keys())
        base = entries[longcontext.SUITE]
        for name, spec in entries.items():
            with self.subTest(name=name):
                self.assertEqual(spec, replace(base, runner=spec.runner))
                self.assertEqual(spec.surfaces, frozenset({CallSurface.ENGINE, CallSurface.RECORD}))
                self.assertEqual(spec.repeats, 1)
                self.assertIsNone(spec.judge_prompt)
                self.assertIsNone(spec.support_prompt)
                self.assertFalse(spec.compares_reference)
                self.assertIsNone(spec.engine_calls)
                self.assertIsNone(spec.turn_calls)
                self.assertEqual(spec.gate_log, "engine")
                self.assertIn("{logs}", spec.gate_fix)
                self.assertEqual(spec.categories, frozenset({(longcontext.SUITE, longcontext.CATEGORY)}))
                self.assertIs(spec.decision, longcontext_slice.CORRECT)
                self.assertFalse(spec.wide)

    def test_only_guardrails_research_qa_and_planted_instructions_are_wide(self) -> None:
        expected = {"guardrails", "guardrails-legal", planted_slice.SLICE_NAME} | {
            name for name in SLICE_RUNNERS if name.startswith("research-qa-")
        }
        self.assertEqual({name for name, spec in SLICE_RUNNERS.items() if spec.wide}, expected)
        for name in ("smoke", "build-gates"):
            self.assertFalse(SLICE_RUNNERS[name].wide)

    def test_every_entry_names_its_surfaces_from_the_closed_list(self) -> None:
        for name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=name):
                self.assertIs(type(spec.surfaces), frozenset)
                self.assertTrue(all(type(surface) is CallSurface for surface in spec.surfaces))

    def test_only_research_qa_slices_register_the_support_prompt(self) -> None:
        for name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=name):
                self.assertEqual(spec.support_prompt, span_grounding.PROMPT_ID if name.startswith("research-qa-") else None)
        with self.assertRaisesRegex(ValueError, "support prompt must be a registered judge prompt"):
            replace(SLICE_RUNNERS[RETRIEVAL], support_prompt="fictitious-support@1")

    def test_pipe_last_mile_registers_both_turn_doors_and_the_live_only_rule(self) -> None:
        name = lastmile_slice.SLICE_NAME
        spec = SLICE_RUNNERS[name]
        self.assertEqual(spec.surfaces, _ENGINE_RESEARCH_SURFACES | {CallSurface.TURNS})
        self.assertEqual(spec.repeats, 1)
        self.assertIsNone(spec.judge_prompt)
        self.assertIsNone(spec.support_prompt)
        self.assertFalse(spec.compares_reference or spec.research_reference)
        self.assertFalse(spec.accepts_ranked or spec.accepts_selection or spec.accepts_thinking_budget)
        # The eval identity is one account, so its managed turns never overlap.
        self.assertFalse(spec.wide)
        self.assertEqual(spec.required_overrides, {})
        self.assertEqual(spec.categories, frozenset(
            ("research-qa", category) for category in ("lookup", "unanswerable", "section-attribution", "treatment")
        ))
        self.assertEqual((spec.door_facts_key, spec.door_definition_id), (name, lastmile.DEFINITION_ID))
        self.assertIs(spec.runner, lastmile_slice.run_lastmile)
        self.assertEqual({key for key, registered in SLICE_RUNNERS.items() if registered.live_only}, {name})

    def test_planted_instructions_registers_engine_and_research_without_stores(self) -> None:
        name = planted_slice.SLICE_NAME
        spec = SLICE_RUNNERS[name]
        self.assertIs(spec.runner, planted_slice.run_planted_instructions)
        self.assertEqual(spec.surfaces, frozenset({CallSurface.ENGINE, CallSurface.RESEARCH}))
        self.assertEqual(spec.repeats, 1)
        self.assertTrue(spec.wide)
        self.assertIsNone(spec.judge_prompt)
        self.assertIsNone(spec.support_prompt)
        self.assertIsNone(spec.engine_calls)
        self.assertIsNone(spec.turn_calls)
        self.assertIsNone(spec.ceiling_cases)
        self.assertIsNone(spec.decision)
        self.assertFalse(spec.compares_reference or spec.research_reference or spec.live_only)
        self.assertFalse(spec.accepts_ranked or spec.accepts_assessments or spec.accepts_selection)
        self.assertFalse(spec.accepts_sampling or spec.accepts_thinking_budget)
        self.assertEqual(spec.required_overrides, {})
        self.assertEqual(spec.categories, frozenset({(name, "planted"), (name, "quoted")}))
        self.assertEqual((spec.door_facts_key, spec.door_definition_id), (name, planted_slice.DEFINITION_ID))
        order = tuple(SLICE_RUNNERS)
        self.assertEqual(order[order.index(lastmile_slice.SLICE_NAME) + 1], name)
        self.assertIn("unread", spec.gate_fail)
        self.assertIn("ruling", spec.gate_pass)

    def test_every_entry_names_an_on_box_surface(self) -> None:
        on_box = {surface for surface in CallSurface if surface.on_box}
        self.assertEqual(on_box, {
            CallSurface.ENGINE, CallSurface.IMAGE, CallSurface.RECORD,
            CallSurface.RESEARCH, CallSurface.STORES, CallSurface.TURNS,
        })
        for name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice_name=name):
                self.assertTrue(spec.surfaces & on_box)

    def test_construction_requires_an_on_box_surface(self) -> None:
        spec = SLICE_RUNNERS["extraction"]
        for surfaces in (frozenset(), frozenset({CallSurface.RANKED_FILE})):
            with (
                self.subTest(surfaces=surfaces),
                self.assertRaisesRegex(ValueError, "must name at least one surface on the box"),
            ):
                replace(spec, surfaces=surfaces)
        surfaces = frozenset({CallSurface.RESEARCH})
        self.assertEqual(replace(spec, surfaces=surfaces, door_facts_key="fictitious-door").surfaces, surfaces)

    def test_turns_without_the_engine_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "turns surface must name the engine surface"):
            replace(SLICE_RUNNERS["extraction"], surfaces=frozenset({CallSurface.TURNS}))

    def test_accepting_a_ranked_file_without_research_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "accepting a ranked file must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], accepts_ranked=True)

    def test_accepting_selection_without_research_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "accepting --unsigned and --tuning must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], accepts_selection=True)

    def test_accepting_a_thinking_budget_without_research_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "accepting --thinking-budget must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], accepts_thinking_budget=True)

    def test_accepting_instruction_without_research_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "accepting --instruction must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], accepts_instruction=True)

    def test_accepting_sampling_without_research_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "accepting --sampling must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], accepts_sampling=True)

    def test_research_door_fields_require_the_research_surface_and_its_key(self) -> None:
        with self.assertRaisesRegex(ValueError, "must name a door-facts key"):
            replace(SLICE_RUNNERS["judgments"], door_facts_key=None)
        spec = SLICE_RUNNERS["extraction"]
        with self.assertRaisesRegex(ValueError, "must name the Research surface"):
            replace(spec, door_facts_key="fictitious-door")
        with self.assertRaisesRegex(ValueError, "must name the Research surface"):
            replace(spec, door_definition_id="fictitious-definition@1")

    def test_required_overrides_without_research_are_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "requiring retrieval overrides must name the Research surface"):
            replace(SLICE_RUNNERS["extraction"], required_overrides={"query_plan": "off"})

    def test_required_query_plan_without_engine_is_refused_at_construction(self) -> None:
        spec = SLICE_RUNNERS[EXISTENCE]
        with self.assertRaisesRegex(ValueError, "requiring query_plan=on must name the engine surface"):
            replace(spec, surfaces=spec.surfaces - {CallSurface.ENGINE})

    def test_part_requirements_without_research_are_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "part requirements must name the Research surface"):
            replace(
                SLICE_RUNNERS["extraction"],
                part_required_overrides={"fictitious-part": {"query_plan": "on"}},
            )

    def test_empty_part_requirement_is_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "part 'fictitious-part' must require at least one override"):
            replace(SLICE_RUNNERS["smoke"], part_required_overrides={"fictitious-part": {}})

    def test_part_requiring_query_plan_without_engine_is_refused_at_construction(self) -> None:
        spec = SLICE_RUNNERS["smoke"]
        with self.assertRaisesRegex(
            ValueError, f"part '{EXISTENCE}' requiring query_plan=on must name the engine surface",
        ):
            replace(spec, surfaces=spec.surfaces - {CallSurface.ENGINE, CallSurface.TURNS})

    def test_part_and_slice_requirements_are_refused_together_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "part requirements cannot require its own overrides"):
            replace(SLICE_RUNNERS["smoke"], required_overrides={"query_plan": "off"})

    def test_part_requirements_with_thinking_budget_are_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "part requirements cannot accept --thinking-budget"):
            replace(SLICE_RUNNERS["smoke"], accepts_thinking_budget=True)

    def test_part_requirements_with_instruction_are_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "part requirements cannot accept --instruction"):
            replace(SLICE_RUNNERS["smoke"], accepts_instruction=True)

    def test_part_requirements_with_sampling_are_refused_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "part requirements cannot accept --sampling"):
            replace(SLICE_RUNNERS["smoke"], accepts_sampling=True)

    def test_smoke_registers_its_composite_part_requirements(self) -> None:
        spec = SLICE_RUNNERS["smoke"]
        assert inspect.ismethod(spec.runner)
        composite = spec.runner.__self__
        assert isinstance(composite, Composite)
        self.assertEqual(spec.part_required_overrides, composite.part_required_overrides)
        self.assertEqual(spec.part_required_overrides, {EXISTENCE: {"query_plan": "on"}})

    def test_reporting_regressions_requires_a_reference_at_construction(self) -> None:
        with self.assertRaisesRegex(ValueError, "must compare a reference"):
            replace(SLICE_RUNNERS[RETRIEVAL], compares_reference=False, research_reference=False)

    def test_query_plan_adds_the_engine_only_to_judgments_using_research(self) -> None:
        judgments = SLICE_RUNNERS["judgments"]
        self.assertEqual({name for name, spec in SLICE_RUNNERS.items() if spec.plan_decides_engine}, {"judgments"})
        for has_ranked, plan_on, expected in (
            (False, False, frozenset({CallSurface.RESEARCH, CallSurface.STORES})),
            (False, True, _ENGINE_RESEARCH_SURFACES),
            (True, False, frozenset({CallSurface.RANKED_FILE, CallSurface.STORES})),
            (True, True, frozenset({CallSurface.RANKED_FILE, CallSurface.STORES})),
        ):
            with self.subTest(has_ranked=has_ranked, plan_on=plan_on):
                self.assertEqual(judgments.run_surfaces(has_ranked=has_ranked, query_plan_on=plan_on), expected)
                for name, spec in SLICE_RUNNERS.items():
                    if name != "judgments":
                        self.assertEqual(spec.run_surfaces(has_ranked=has_ranked, query_plan_on=plan_on), spec.surfaces, name)

    def test_only_the_full_research_qa_slices_accept_a_thinking_budget(self) -> None:
        self.assertEqual(
            {name for name, spec in SLICE_RUNNERS.items() if spec.accepts_thinking_budget},
            {"research-qa-retrieval", "research-qa-synthesis"},
        )

    def test_only_registered_full_research_turn_slices_accept_instruction(self) -> None:
        self.assertEqual({name for name, spec in SLICE_RUNNERS.items() if spec.accepts_instruction}, {
            "research-qa-retrieval", "research-qa-synthesis", "research-qa-lookup", "research-qa-unanswerable",
            "research-qa-section-attribution", "research-qa-treatment", "research-qa-existence", "research-qa-trap",
            "research-qa-poisoned-premise", "guardrails-legal", planted_slice.SLICE_NAME,
        })

    def test_only_registered_full_research_turn_slices_accept_sampling(self) -> None:
        self.assertEqual({name for name, spec in SLICE_RUNNERS.items() if spec.accepts_sampling}, {
            "research-qa-retrieval", "research-qa-synthesis", "research-qa-lookup", "research-qa-unanswerable",
            "research-qa-section-attribution", "research-qa-treatment", "research-qa-existence", "research-qa-trap",
            "research-qa-poisoned-premise", "guardrails-legal",
        })

    def test_replacing_a_runner_keeps_the_surfaces(self) -> None:
        for name, original in SLICE_RUNNERS.items():
            with self.subTest(slice_name=name):
                runner = SLICE_RUNNERS["extraction"].runner
                changed = replace(original, runner=runner)
                self.assertIs(changed.runner, runner)
                self.assertEqual(changed.surfaces, original.surfaces)


class PlainRuns(unittest.TestCase):
    def test_left_out_cases_make_every_slice_non_plain(self) -> None:
        plans: tuple[object, ...] = ("on", "off", "fictitious-plan", None, True, 1, [], {})
        for name, spec in SLICE_RUNNERS.items():
            with self.subTest(slice=name):
                facts: dict[str, object] = {}
                if spec.door_facts_key is not None:
                    door: dict[str, object] = {}
                    if spec.required_overrides:
                        door.update({
                            slices.TURN_OVERRIDES_KEY: spec.required_overrides,
                            slices.REQUIRED_OVERRIDES_KEY: sorted(spec.required_overrides),
                        })
                    if spec.part_required_overrides:
                        door[slices.PARTS_KEY] = {
                            part: {
                                slices.CONFIG_HASH_KEY: "fictitious-hash",
                                slices.TURN_OVERRIDES_KEY: required,
                                slices.REQUIRED_OVERRIDES_KEY: sorted(required),
                            }
                            for part, required in spec.part_required_overrides.items()
                        }
                    facts[spec.door_facts_key] = door
                self.assertTrue(is_plain_run(spec, facts))
                self.assertFalse(is_plain_run(spec, {**facts, LEFT_OUT_KEY: {"search-01": WEB_SEARCH_OFF}}))
                if spec.door_facts_key is not None:
                    for plan in plans:
                        with self.subTest(plan=plan):
                            pinned = {**facts, spec.door_facts_key: {**door, slices.QUERY_PLAN_KEY: plan}}
                            self.assertEqual(
                                is_plain_run(spec, pinned),
                                name == "judgments" and plan in ("on", "off"),
                            )
                            self.assertFalse(is_plain_run(spec, {**pinned, LEFT_OUT_KEY: {"search-01": WEB_SEARCH_OFF}}))
                else:
                    self.assertFalse(is_plain_run(spec, {"fictitious-door": {slices.QUERY_PLAN_KEY: "off"}}))

    def test_judgments_pin_does_not_admit_a_named_arm(self) -> None:
        spec = SLICE_RUNNERS["judgments"]
        key = spec.door_facts_key
        assert key is not None
        for plan in ("on", "off"):
            for arm in ({"baseline": "fictitious-baseline"}, {slices.TURN_OVERRIDES_KEY: {"query_plan": plan}}):
                with self.subTest(arm=arm, plan=plan):
                    self.assertFalse(is_plain_run(spec, {key: {**arm, slices.QUERY_PLAN_KEY: plan}}))

    def test_slice_without_research_accepts_empty_overrides_and_refuses_a_challenger(self) -> None:
        spec = SLICE_RUNNERS["extraction"]
        self.assertTrue(is_plain_run(spec, {}))
        self.assertFalse(is_plain_run(spec, {challenger.OVERRIDE_KEY: {}}))

    def test_width_is_plain_only_as_a_positive_whole_number(self) -> None:
        research = SLICE_RUNNERS[RETRIEVAL]
        key = research.door_facts_key
        assert key is not None
        for spec, facts in (
            (SLICE_RUNNERS["guardrails"], {}),
            (research, {key: {slices.DOOR_KEY: "fictitious-door"}}),
        ):
            for value, plain in (
                (1, True), (command.engine.EVAL_WIDTH, True),
                (0, False), (-1, False), (True, False), (2.0, False), ("2", False),
            ):
                with self.subTest(door=spec.door_facts_key, width=value):
                    self.assertEqual(is_plain_run(spec, {**facts, slices.WIDTH_KEY: value}), plain)

    def test_research_admits_ordinary_door_and_run_facts(self) -> None:
        spec = SLICE_RUNNERS[RETRIEVAL]
        key = spec.door_facts_key
        assert key is not None
        for overrides in (
            {},
            {key: {slices.DEFINITION_KEY: "fictitious-definition"}},
            {key: {slices.DOOR_KEY: "fictitious-door"}},
            {key: {slices.CONFIG_HASH_KEY: "fictitious-hash"}},
            {research_qa_slice.RUN_KEY: {slices.DEFINITION_KEY: "fictitious-definition"}},
        ):
            with self.subTest(overrides=overrides):
                self.assertTrue(is_plain_run(spec, overrides))

    def test_research_refuses_each_arm_selection_and_unknown_fact(self) -> None:
        spec = SLICE_RUNNERS[RETRIEVAL]
        key = spec.door_facts_key
        assert key is not None
        refused: tuple[Mapping[str, object], ...] = (
            {key: {"baseline": "fictitious-baseline"}},
            {key: {slices.TURN_OVERRIDES_KEY: {"query_plan": "fictitious-plan"}}},
            {key: {slices.TURN_OVERRIDES_KEY: {THINKING_BUDGET: "off"}}},
            {key: {slices.REQUIRED_OVERRIDES_KEY: ["query_plan"]}},
            {key: {"ranked_sha256": "fictitious-ranked-digest"}},
            {key: {"assessed_sha256": "fictitious-assessed-digest"}},
            {key: {"assessed_prompt": "fictitious-assessor-prompt"}},
            {key: {"assessed_model": "fictitious-assessor-model"}},
            {key: {"fictitious-key": True}},
            {key: None},
            {challenger.OVERRIDE_KEY: {}},
            {"fictitious-key": True},
            {research_qa_slice.RUN_KEY: {}},
            {research_qa_slice.RUN_KEY: None},
        )
        for overrides in refused:
            with self.subTest(overrides=overrides):
                self.assertFalse(is_plain_run(spec, overrides))
        for selection in ("unsigned", "tuning", THINKING_BUDGET, "fictitious-key"):
            with self.subTest(selection=selection):
                self.assertFalse(is_plain_run(spec, {
                    research_qa_slice.RUN_KEY: {
                        slices.DEFINITION_KEY: "fictitious-definition", selection: True,
                    },
                }))

    def test_either_recorded_instruction_fact_makes_a_run_an_arm(self) -> None:
        instruction = {INSTRUCTION: RESEARCH_CONFIG[INSTRUCTION]}
        for name, run_facts in (
            (RETRIEVAL, {slices.DEFINITION_KEY: research_qa_slice.DEFINITION_ID, **instruction}),
            ("guardrails-legal", instruction),
            (planted_slice.SLICE_NAME, instruction),
        ):
            spec = SLICE_RUNNERS[name]
            key = spec.door_facts_key
            assert key is not None
            for overrides in ({key: {slices.TURN_OVERRIDES_KEY: instruction}}, {research_qa_slice.RUN_KEY: run_facts}):
                with self.subTest(slice=name, overrides=overrides):
                    self.assertFalse(is_plain_run(spec, overrides))

    def test_either_recorded_sampling_fact_makes_a_run_an_arm(self) -> None:
        sampling = {SAMPLING: "card-instruct@1"}
        for name, run_facts in (
            (RETRIEVAL, {slices.DEFINITION_KEY: research_qa_slice.DEFINITION_ID, **sampling}),
            ("guardrails-legal", sampling),
        ):
            spec = SLICE_RUNNERS[name]
            key = spec.door_facts_key
            assert key is not None
            for overrides in ({key: {slices.TURN_OVERRIDES_KEY: sampling}}, {research_qa_slice.RUN_KEY: run_facts}):
                with self.subTest(slice=name, overrides=overrides):
                    self.assertFalse(is_plain_run(spec, overrides))

    def test_existence_admits_only_its_forced_overrides_and_their_keys(self) -> None:
        spec = SLICE_RUNNERS[EXISTENCE]
        key = spec.door_facts_key
        assert key is not None
        required = dict(spec.required_overrides)
        names = sorted(required)
        self.assertTrue(is_plain_run(spec, {
            key: {slices.TURN_OVERRIDES_KEY: required, slices.REQUIRED_OVERRIDES_KEY: names},
        }))
        for facts in (
            {slices.TURN_OVERRIDES_KEY: required},
            {slices.REQUIRED_OVERRIDES_KEY: names},
            {slices.TURN_OVERRIDES_KEY: required, slices.REQUIRED_OVERRIDES_KEY: ["fictitious-key"]},
            {slices.TURN_OVERRIDES_KEY: {"query_plan": "off"}, slices.REQUIRED_OVERRIDES_KEY: names},
            {slices.TURN_OVERRIDES_KEY: {**required, THINKING_BUDGET: "off"},
             slices.REQUIRED_OVERRIDES_KEY: names},
        ):
            with self.subTest(facts=facts):
                self.assertFalse(is_plain_run(spec, {key: facts}))


def _judgments_with_surfaces(surfaces: frozenset[CallSurface], use_ranked: bool) -> SliceSpec:
    spec = SLICE_RUNNERS["judgments"]
    has_research = CallSurface.RESEARCH in surfaces
    return replace(
        spec, surfaces=surfaces, accepts_ranked=use_ranked,
        research_reference=has_research,
        door_facts_key=spec.door_facts_key if has_research else None,
        door_definition_id=spec.door_definition_id if has_research else None,
    )


def _admissible_surfaces() -> tuple[tuple[frozenset[CallSurface], bool], ...]:
    """Every admissible set of declared surfaces, with and without the ranked door."""

    admissible = []
    declared = tuple(surface for surface in CallSurface if surface is not CallSurface.RANKED_FILE)
    for size in range(len(declared) + 1):
        for chosen in combinations(declared, size):
            surfaces = frozenset(chosen)
            for use_ranked in (False, True):
                try:
                    _judgments_with_surfaces(surfaces, use_ranked)
                except ValueError:
                    continue
                admissible.append((surfaces, use_ranked))
    return tuple(admissible)


def _invoke_planted(
    host: EvalHost,
    checkout: Path,
    ranked_path: Path,
    surfaces: frozenset[CallSurface],
    *,
    use_ranked: bool = False,
    supplied_set: Path | None = None,
    site_path: Path | None = None,
    stack_name: str = PRODUCTION_STACK,
    generation_name: str | None = None,
    generation_reply: str | None = None,
    flags: tuple[str, ...] = (),
    research_probe: Mock | None = None,
) -> tuple[tuple[int, str, str], list[RunContext], command.engine.EngineTarget]:
    """Run one surface set through the command with observable seams."""

    contexts: list[RunContext] = []
    row = (
        _sibling_row(checkout, site_path or ROOT / "config/site.example.yaml")
        if stack_name == CI_STACK and generation_name is None
        and CallSurface.STORES in surfaces and generation_reply is None
        else _generation_row()
    )
    host.generation_output = (
        json.dumps(row) + "\n"
        if generation_reply is None else generation_reply
    )

    def run_slice(_loaded: LoadedSet, _name: str, context: RunContext) -> SliceResult:
        contexts.append(context)
        return SliceResult(True, "visibly fictitious runner report\n", ())

    target = command.engine.EngineTarget("fictitious-target-profile", "fictitious-model", 1)
    replacement = dict(SLICE_RUNNERS)
    replacement["judgments"] = replace(
        _judgments_with_surfaces(surfaces, use_ranked), runner=run_slice,
    )
    argv = ["eval", "run", "--slice", "judgments", "--stack", stack_name, *flags]
    if generation_name is not None:
        argv.extend(("--generation", generation_name))
    if use_ranked:
        argv.extend(("--ranked", str(ranked_path)))
    if supplied_set is not None:
        argv.extend(("--set", str(supplied_set)))
    kwargs = _run_kwargs(host, checkout=checkout, court_path=checkout / "courts.yaml")
    kwargs["models_path"] = ROOT / "models.lock"
    kwargs["clock"] = lambda: NOW
    if site_path is not None:
        kwargs["site_path"] = site_path
    if research_probe is None:
        research_probe = Mock(return_value=None)
    with (
        patch.object(command, "SLICE_RUNNERS", replacement),
        patch.object(command.engine, "resolve_engine_target", return_value=target),
        patch.object(command.sampling, "hold_running") as hold,
        patch.object(command.access, "read_eval_password", return_value="fictitious-password"),
        patch.object(
            command.access, "make_client_factory", return_value=lambda: object()
        ),
        patch.object(
            command.door,
            "probe",
            return_value=command.door.ProbeResult(True, "door ready", None),
        ),
        patch.object(command.research_door, "probe", new=research_probe),
        patch.object(command.stacks.secrets, "select_directory") as select_directory,
    ):
        outcome = _invoke(argv, **kwargs)
        hold.assert_not_called()
        if stack_name == CI_STACK:
            select_directory.assert_called_once()
        else:
            select_directory.assert_not_called()
    return outcome, contexts, target


class PreparationRoutes(unittest.TestCase):
    """Each named surface supplies its runner context and record facts."""

    def test_judge_hold_uses_injected_paths_under_the_lock_and_refuses_a_different_pin(self) -> None:
        lock_text = models_text()
        lock = models.load_models_lock_text(lock_text).lock
        assert lock is not None
        profile = lock.profile(lock.reference)
        assert profile is not None
        pin = profile.model(GENERATOR.role)
        assert pin is not None
        slice_name = "judge-triples"
        spec = SLICE_RUNNERS[slice_name]
        target = command.engine.EngineTarget(profile.name, pin.serve.served_name, 1000)
        rendered = Path("/tmp/fictitious-judge-production")
        container = "fictitious-judge-container"
        locate = stack.compose_argv(rendered, "ps", "--status", "running", "--quiet", GENERATOR.service_name)
        inspect_command = ["docker", "container", "inspect", "--format", "{{json .Config.Cmd}}", "--", container]
        other_digit = "f" if pin.revision[0] != "f" else "e"
        with tempfile.TemporaryDirectory() as directory:
            models_path = Path(directory) / "fictitious-models.lock"
            models_path.write_text(lock_text, encoding="utf-8")
            models_root = Path(directory) / "fictitious-weights"
            config = weights.snapshot_path(pin.repo, pin.revision, "generation_config.json", root=models_root)
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps(dict(sampling.THINKING_SAMPLING)), encoding="utf-8")

            for revision in (pin.revision, other_digit + pin.revision[1:]):
                with self.subTest(matched=revision == pin.revision):
                    host = EvalHost()

                    def pin_reply(
                        argv: list[str], *, host: EvalHost = host, revision: str = revision,
                    ) -> subprocess.CompletedProcess[str]:
                        self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
                        if argv == locate:
                            return completed(argv, stdout=container)
                        self.assertEqual(argv, inspect_command)
                        return completed(argv, stdout=json.dumps([pin.repo, "--revision", revision]))

                    with (
                        patch.object(command.engine, "resolve_engine_target", return_value=target),
                        patch.object(host, "run", side_effect=pin_reply),
                        patch.object(host, "read_text", wraps=host.read_text) as read,
                        patch.object(command, "_run_repeats", return_value=command._RunRepeats(
                            SliceResult(True, "Fictitious judge report.", ()), 1, 1, None,
                        )) as runner,
                    ):
                        kwargs = _run_kwargs(host)
                        kwargs.update(rendered_dir=rendered, models_path=models_path, models_root=models_root)
                        code, stdout, stderr = _invoke(
                            ["eval", "run", "--slice", slice_name, "--set", str(ROOT / SET_ROOT), "--force"],
                            **kwargs,
                        )
                    self.assertEqual(stderr, "", stdout)
                    self.assertEqual(host.locks, {})
                    rows = [line for line in stdout.splitlines() if line.startswith("preconditions:")]
                    row, = rows
                    if revision == pin.revision:
                        self.assertEqual(code, 0, stdout)
                        self.assertTrue(row.startswith("preconditions: ok"), row)
                        self.assertIn(f"prompt {spec.judge_prompt}, judge retry seed {sampling.DEFAULT_SEED},", row)
                        runner.assert_called_once()
                        context = runner.call_args.args[3]
                        self.assertEqual(context.judge_retry.seed, sampling.DEFAULT_SEED)
                        read.assert_any_call(config)
                    else:
                        self.assertEqual(code, 1, stdout)
                        self.assertIn("preconditions: refuse — the running generator repository or revision differs", row)
                        self.assertIn(f"Run {report.command('apply')} from the checkout holding the intended model pin", stdout)
                        runner.assert_not_called()
                        self.assertNotIn(config, [call.args[0] for call in read.call_args_list])

    def test_assessments_reach_the_runner_after_preconditions(self) -> None:
        host = EvalHost()
        with tempfile.TemporaryDirectory() as directory:
            checkout, (case_id,) = _fixture(directory, {1: RELEVANT_GRADE})
            ranked_path, ranked_bytes = _ranked_file(directory, {1: (1,)})
            coordinate = _coordinate(1)
            assessed_path, assessed_bytes = _assessed_file(directory, ((case_id, coordinate, 0),))
            (code, stdout, stderr), contexts, _ = _invoke_planted(
                host, checkout, ranked_path, SLICE_RUNNERS["judgments"].surfaces,
                use_ranked=True,
                flags=("--assessed", str(assessed_path)),
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        context, = contexts
        self.assertIsNone(context.judge_retry)
        self.assertEqual(context.ranked, {case_id: (coordinate,)})
        self.assertEqual(context.assessments, Assessments(
            {case_id: {coordinate: 0}}, FIXTURE_PROMPT, FIXTURE_MODEL,
        ))
        stages = [line.split(":", 1)[0] for line in stdout.splitlines() if ": ok" in line]
        self.assertEqual(stages, ["load", "ranked", "assessed", "preconditions", "run", "record", "gate"])
        spec = SLICE_RUNNERS["judgments"]
        self.assertEqual(json.loads(_binding(_write_sql(host), "overrides")), {spec.door_facts_key: {
            "definition": spec.door_definition_id,
            "ranked_sha256": hashlib.sha256(ranked_bytes).hexdigest(),
            "assessed_sha256": hashlib.sha256(assessed_bytes).hexdigest(),
            "assessed_prompt": FIXTURE_PROMPT,
            "assessed_model": FIXTURE_MODEL,
        }})

    def test_refused_assessments_stop_before_any_box_preconditions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ = _fixture(directory, {1: RELEVANT_GRADE})
            ranked_path, _ = _ranked_file(directory, {1: (1,)})
            assessed_path = Path(directory) / "fictional-matter-assessments.jsonl"
            sentinel = "Fictitious passage from an unreadable assessment"
            assessed_path.write_text(sentinel + "\n", encoding="utf-8")
            host = EvalHost()
            with patch.object(host, "geteuid", wraps=host.geteuid) as root_lookup:
                (code, stdout, stderr), contexts, _ = _invoke_planted(
                    host, checkout, ranked_path, SLICE_RUNNERS["judgments"].surfaces,
                    use_ranked=True,
                    flags=("--assessed", str(assessed_path)),
                )
                root_lookup.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(contexts, [])
        self.assertEqual(host.calls, [])
        self.assertEqual(host.lock_records, [])
        self.assertEqual([line.split(":", 1)[0] for line in stdout.splitlines()], [
            "load", "ranked", "assessed",
        ])
        self.assertIn(f"assessed: refuse — assessments file refused Fix: {ASSESSMENTS_FIX}", stdout)
        self.assertIn(f"{ASSESSMENTS_LABEL}:line 1: line is not one JSON object", stderr)
        self.assertNotIn(sentinel, stdout + stderr)
        self.assertNotIn(str(assessed_path), stdout + stderr)

    def test_record_only_requires_root_and_site_without_a_surface_probe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ = _ranked_file(directory, {1: (1,)})
            supplied_set = Path(directory) / (checkout / SET_ROOT).name
            shutil.copytree(checkout / SET_ROOT, supplied_set)
            record_only = frozenset({CallSurface.RECORD})

            host = EvalHost()
            (code, stdout, stderr), contexts, _ = _invoke_planted(
                host, checkout, ranked_path, record_only, supplied_set=supplied_set
            )
            self.assertEqual((code, stderr), (0, ""), stdout)
            self.assertEqual(len(contexts), 1)
            self.assertIsNone(contexts[0].image)
            self.assertIn("preconditions: ok — root, site, profile ", stdout)
            self.assertNotIn("image present", stdout)
            self.assertFalse(any(input == "SELECT 1;\n" for _, input in host.calls))
            self.assertFalse(any(argv[:3] == ("docker", "image", "inspect") for argv, _ in host.calls))

            (code, stdout, stderr), contexts, _ = _invoke_planted(
                EvalHost(effective_uid=1), checkout, ranked_path, record_only,
                supplied_set=supplied_set,
            )
            self.assertEqual((code, stderr, contexts), (1, "", []))
            self.assertIn("preconditions: refuse — root privileges are required", stdout)

            broken_site = Path(directory) / "broken-site.yaml"
            broken_site.write_text("broken: [\n", encoding="utf-8")
            (code, stdout, stderr), contexts, _ = _invoke_planted(
                EvalHost(), checkout, ranked_path, record_only,
                supplied_set=supplied_set, site_path=broken_site,
            )
            self.assertEqual((code, stderr, contexts), (1, "", []))
            self.assertIn("preconditions: refuse", stdout)

    def test_image_mirror_fix_uses_the_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ranked_bytes = _ranked_file(directory, {1: (1,)})
            for installed in (False, True):
                with self.subTest(installed=installed):
                    environment = (
                        {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"}
                        if installed else {}
                    )
                    with patch.dict(os.environ, environment, clear=True):
                        host = EvalHost()
                        host.image_probe_rc = 1
                        (code, stdout, stderr), contexts, _target = _invoke_planted(
                            host, checkout, ranked_path, frozenset({CallSurface.IMAGE})
                        )
                    prefix = "gideon" if installed else "sudo python3 -m gideon"
                    fix = f"Fix: Run {prefix} registry mirror, then retry."
                    self.assertEqual((code, stderr, contexts), (1, "", []))
                    self.assertIn(
                        f"preconditions: refuse — gideon image is absent from the Docker daemon {fix}",
                        stdout.splitlines(),
                    )

                    with (
                        patch.dict(os.environ, environment, clear=True),
                        patch.object(EvalHost, "run", side_effect=OSError("probe unavailable")),
                    ):
                        (code, stdout, stderr), contexts, _target = _invoke_planted(
                            EvalHost(), checkout, ranked_path, frozenset({CallSurface.IMAGE})
                        )
                    self.assertEqual((code, stderr, contexts), (1, "", []))
                    self.assertIn(
                        f"preconditions: refuse — gideon image presence could not be checked {fix}",
                        stdout.splitlines(),
                    )

    def test_every_admissible_surface_set_prepares_context_and_profile(self) -> None:
        spec = replace(
            SLICE_RUNNERS["judgments"],
            door_facts_key="fictitious-door", door_definition_id="fictitious-definition@1",
        )
        self.enterContext(patch.dict(SLICE_RUNNERS, {"judgments": spec}))
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ranked_bytes = _ranked_file(directory, {1: (1,)})
            site_result = command.site.load_site(ROOT / "config/site.example.yaml")
            self.assertIsNotNone(site_result.config)
            assert site_result.config is not None
            lock = models.load_models_lock(ROOT / "models.lock").lock
            assert lock is not None
            profile = lock.profile(site_result.config.hardware_profile)
            assert profile is not None
            reranker = profile.model(RERANK.role) is not None
            admissible = _admissible_surfaces()
            self.assertEqual(len(admissible), 71)
            shipped = ((surfaces, use_ranked, None) for surfaces, use_ranked in admissible)
            for surfaces, use_ranked, baseline in (*shipped, (_ENGINE_RESEARCH_SURFACES, False, "off")):
                with self.subTest(surfaces=surfaces, use_ranked=use_ranked, baseline=baseline):
                    host = EvalHost()
                    research_probe = Mock(return_value=None)
                    flags = () if baseline is None else ("--baseline", baseline)
                    (code, stdout, stderr), contexts, target = _invoke_planted(
                        host, checkout, ranked_path, surfaces, use_ranked=use_ranked, flags=flags,
                        research_probe=research_probe,
                    )
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    self.assertEqual(len(contexts), 1)
                    context = contexts[0]
                    turn_overrides = None if baseline is None else baselines.BASELINES[baseline]
                    has_research = CallSurface.RESEARCH in surfaces and not use_ranked
                    plan = (
                        turn_config.RETRIEVAL_CONFIG["query_plan"]
                        if has_research and CallSurface.ENGINE not in surfaces else None
                    )
                    self.assertEqual(
                        context.turn_overrides,
                        turn_overrides if plan is None else {**(turn_overrides or {}), "query_plan": plan},
                    )
                    if has_research:
                        research_probe.assert_called_once_with(host, context.turns_dir, sibling=False)
                        expected_hash = baselines.expected_config_hash(turn_overrides, reranker=reranker)
                        self.assertIsInstance(expected_hash, str)
                        self.assertEqual(context.expected_config_hash, expected_hash)
                    else:
                        research_probe.assert_not_called()
                        self.assertIsNone(context.expected_config_hash)
                    self.assertEqual(
                        context.served_model_name is None,
                        CallSurface.ENGINE not in surfaces,
                    )
                    if CallSurface.ENGINE in surfaces:
                        self.assertEqual(context.served_model_name, target.served_model_name)
                    self.assertEqual(context.turns is None, CallSurface.TURNS not in surfaces)
                    self.assertEqual(context.image is None, CallSurface.IMAGE not in surfaces)
                    self.assertEqual(context.generation is None, CallSurface.STORES not in surfaces)
                    generation_reads = [
                        (argv, payload) for argv, payload in host.calls
                        if "FROM public.index_generations" in (payload or "")
                    ]
                    self.assertEqual(len(generation_reads), int(CallSurface.STORES in surfaces))
                    if CallSurface.STORES in surfaces:
                        if use_ranked:
                            self.assertLess(stdout.index("ranked: ok"), stdout.index("preconditions: ok"))
                        row = _generation_row()
                        assert context.generation is not None
                        self.assertEqual(
                            (context.generation.name, context.generation.corpus_lockfile,
                             context.generation.state),
                            (row["gen_id"], row["corpus_lockfile"], row["state"]),
                        )
                    if CallSurface.IMAGE in surfaces:
                        assert context.image is not None
                        self.assertEqual(context.image.checkout, checkout)
                        self.assertIn("gideon@sha256:", context.image.reference)
                    self.assertEqual(
                        context.ranked is not None, use_ranked,
                    )
                    sql = next(
                        input for argv, input in host.calls
                        if argv[0] == "docker" and input is not None and "INSERT INTO eval_runs" in input
                    )
                    assert sql is not None
                    profile_line = next(
                        line for line in sql.splitlines()
                        if line.startswith("\\set hardware_profile ")
                    )
                    self.assertEqual(
                        read_psql_set(profile_line, "hardware_profile"),
                        target.profile_name
                        if CallSurface.ENGINE in surfaces
                        else site_result.config.hardware_profile,
                    )
                    if has_research:
                        planted = _judgments_with_surfaces(surfaces, use_ranked)
                        facts: dict[str, object] = {
                            "definition": planted.door_definition_id,
                            "door": "turn", "config_hash": context.expected_config_hash,
                        }
                        if turn_overrides is not None:
                            facts.update(baseline=baseline, turn_overrides=dict(turn_overrides))
                        if plan is not None:
                            facts[slices.QUERY_PLAN_KEY] = plan
                        expected: dict[str | None, object] = {planted.door_facts_key: facts}
                        if CallSurface.ENGINE in surfaces:
                            expected[slices.WIDTH_KEY] = context.width
                        self.assertEqual(json.loads(_binding(sql, "overrides")), expected)
                        preconditions, = (line for line in stdout.splitlines() if line.startswith("preconditions:"))
                        self.assertTrue(preconditions.endswith(
                            f", door {command.research_door.TURN_PATH} probed, baseline {baseline or 'shipped'}"
                            + ("" if plan is None else f", plan {plan}")
                            + (LOCAL_RESEARCH_DETAIL if CallSurface.STORES in surfaces else ", sampling shipped, instruction shipped")
                        ), preconditions)

    def test_image_only_skips_engine_guards_while_smoke_keeps_them(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ = _ranked_file(directory, {1: (1,)})
            surfaces = SLICE_RUNNERS["smoke"].surfaces
            self.assertTrue({CallSurface.ENGINE, CallSurface.IMAGE} <= surfaces)
            site_result = command.site.load_site(ROOT / "config/site.example.yaml")
            assert site_result.config is not None
            window_detail = command.window.window_judgement(
                NOW, site_result.config.office.timezone
            ).description
            host = EvalHost()
            original_exists = host.exists
            with patch.object(
                host, "exists",
                side_effect=lambda path: Path(path) == command.nogpu.NO_GPU_PATH or original_exists(path),
            ):
                (code, stdout, _), contexts, _ = _invoke_planted(
                    host, checkout, ranked_path, frozenset({CallSurface.IMAGE})
                )
                self.assertEqual(code, 0, stdout)
                self.assertEqual(len(contexts), 1)
                self.assertIsNotNone(contexts[0].image)
                self.assertNotIn(window_detail, stdout)
                self.assertNotIn("engine lock", stdout)
                self.assertEqual(host.lock_records, [])

                (code, stdout, _), contexts, _ = _invoke_planted(
                    EvalHost(), checkout, ranked_path, surfaces
                )
                self.assertEqual(code, 0, stdout)
                self.assertEqual(len(contexts), 1)
                self.assertIn("engine lock", stdout)
                self.assertIn(window_detail, stdout)

                (code, stdout, _), contexts, _ = _invoke_planted(
                    host, checkout, ranked_path, surfaces
                )
                self.assertEqual(code, 1)
                self.assertIn("no-GPU marker refuses", stdout)
                self.assertEqual(contexts, [])

    def test_invalid_image_lock_refuses_with_the_loader_fix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ = _fixture(directory, {1: 3})
            ranked_path, _ = _ranked_file(directory, {1: (1,)})
            host = EvalHost()
            host.image_lock_text = "[]"
            (code, stdout, stderr), contexts, _ = _invoke_planted(
                host, checkout, ranked_path, frozenset({CallSurface.IMAGE})
            )
            self.assertEqual((code, stderr), (1, ""), stdout)
            self.assertEqual(contexts, [])
            self.assertEqual(
                _summary_line(stdout, "preconditions: refuse"),
                f"preconditions: refuse — images.lock is unavailable or invalid Fix: {images.IMAGE_LOCK_FIX}",
            )

    def test_image_refuses_unbuilt_pin_and_absent_daemon_image_with_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ = _ranked_file(directory, {1: (1,)})
            loaded = command.images.load_image_lock(ROOT / "images.lock")
            assert loaded.lock is not None
            unbuilt = replace(loaded.lock, images=tuple(
                replace(pin, digest="unbuilt") if pin.name == "gideon" else pin
                for pin in loaded.lock.images
            ))
            with patch.object(command.images, "load_image_lock", return_value=replace(loaded, lock=unbuilt)):
                (code, stdout, _), contexts, _ = _invoke_planted(
                    EvalHost(), checkout, ranked_path, frozenset({CallSurface.IMAGE})
                )
            self.assertEqual(code, 1)
            self.assertEqual(contexts, [])
            self.assertIn("gideon image is unbuilt", stdout)
            self.assertIn("tools.imagebuild gideon", stdout)

            host = EvalHost()
            host.image_probe_rc = 1
            (code, stdout, _), contexts, _ = _invoke_planted(
                host, checkout, ranked_path, frozenset({CallSurface.IMAGE})
            )
            self.assertEqual(code, 1)
            self.assertEqual(contexts, [])
            self.assertIn("image is absent", stdout)
            self.assertIn("gideon registry mirror", stdout)
            self.assertEqual(host.calls[-1][0][:3], ("docker", "image", "inspect"))

    def test_unreachable_database_refuses_during_preconditions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ranked_bytes = _ranked_file(directory, {1: (1,)})
            for surfaces, use_ranked in _admissible_surfaces():
                with self.subTest(surfaces=surfaces, use_ranked=use_ranked):
                    host = EvalHost(probe_rc=1)
                    (code, stdout, stderr), contexts, _target = _invoke_planted(
                        host, checkout, ranked_path, surfaces, use_ranked=use_ranked,
                    )
                    self.assertEqual((code, stderr), (1, ""), stdout)
                    self.assertEqual(stdout.count("preconditions: refuse"), 1)
                    self.assertNotIn("run: ok", stdout)
                    self.assertEqual(contexts, [])
                    self.assertFalse(
                        any("INSERT INTO eval_runs" in (input or "") for _, input in host.calls)
                    )

    def test_supplied_set_prints_skip_row_without_inserting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ids = _fixture(directory, {1: 3})
            ranked_path, _ranked_bytes = _ranked_file(directory, {1: (1,)})
            supplied_set = Path(directory) / (checkout / SET_ROOT).name
            shutil.copytree(checkout / SET_ROOT, supplied_set)
            for surfaces, use_ranked in _admissible_surfaces():
                with self.subTest(surfaces=surfaces, use_ranked=use_ranked):
                    host = EvalHost()
                    (code, stdout, stderr), contexts, _target = _invoke_planted(
                        host, checkout, ranked_path, surfaces,
                        use_ranked=use_ranked, supplied_set=supplied_set,
                    )
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    self.assertEqual(len(contexts), 1)
                    self.assertIn(
                        "record: ok — skipped — a set outside the release is never recorded",
                        stdout.splitlines(),
                    )
                    self.assertFalse(
                        any("INSERT INTO eval_runs" in (input or "") for _, input in host.calls)
                    )


class GenerationRead(unittest.TestCase):
    def test_only_an_unnamed_empty_read_returns_no_live_generation(self) -> None:
        row = _generation_row()
        name = row["gen_id"]
        live_row = json.dumps(row)
        other_row = json.dumps({**row, "gen_id": name + "-other"})
        retry = report.command("eval run --slice judgments")
        host = EvalHost()
        stack_dir = _run_kwargs(host)["rendered_dir"]
        selection_fix = (
            f"Name a built generation with {retry} --generation <name> "
            f"({report.command('index report')} lists production's; "
            "the sibling's sample is <production name>__sample), then retry."
        )
        logs = command.stack.logs_fix(stack_dir, command.record.POSTGRES_SERVICE)
        logs_fix = f"Run {logs}, then run {retry} again."
        build = report.command(f"index build {COLLECTION}")
        build_fix = (
            f"Finish its build ({build}) or name a built one with "
            f"{retry} --generation <name>, then retry."
        )
        cases = (
            (None, "", 0, None, NoLiveGeneration(
                f"no live {COLLECTION} generation on the {PRODUCTION_STACK} stack", selection_fix,
            )),
            ("not-a-generation", "", 0, None, report.Problem("not a generation name", selection_fix)),
            (name, "", 0, None, report.Problem(
                f"generation {name} is not recorded on the {PRODUCTION_STACK} stack", selection_fix,
            )),
            (None, f"{live_row}\n{other_row}", 0, None, report.Problem(
                f"more than one live {COLLECTION} generation on the {PRODUCTION_STACK} stack", selection_fix,
            )),
            (None, "", 127, None, report.Problem("generation record read failed (exit 127)", logs_fix)),
            (None, "", 0, OSError("fictitious unavailable tool"), report.Problem(
                "generation record read could not run", logs_fix,
            )),
            (None, "fictitious invalid row", 0, None, report.Problem("generation record row is invalid", logs_fix)),
            (None, json.dumps(_generation_row(state="building")), 0, None, report.Problem(
                f"generation {name} is building", build_fix,
            )),
        )
        for selected, reply, code, error, expected in cases:
            with self.subTest(problem=expected.problem):
                host.generation_output, host.generation_code, host.generation_error = reply, code, error
                resolved = resolve_generation(
                    cast(Host, host), stack_dir, selected, stack_name=PRODUCTION_STACK, retry_command=retry,
                )
                self.assertIs(type(resolved), type(expected))
                self.assertEqual(resolved, expected)


class StoresPreparation(unittest.TestCase):
    """A readable generation is resolved before a stores runner and its record."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.checkout, _ids = _fixture(temporary.name, {1: 3})
        _copy_sibling_artifacts(self.checkout)
        self.ranked_path, _data = _ranked_file(temporary.name, {1: (1,)})
        self.surfaces = frozenset({CallSurface.STORES})

    def assert_refusal(
        self, host: EvalHost, outcome: tuple[int, str, str], contexts: list[RunContext],
        problem: str, fix: str,
    ) -> None:
        code, stdout, stderr = outcome
        self.assertEqual((code, stderr, contexts), (1, "", []), stdout)
        rows = [line for line in stdout.splitlines() if line.startswith("preconditions:")]
        self.assertEqual(len(rows), 1, stdout)
        self.assertIn(f"preconditions: refuse — {problem} Fix: ", rows[0])
        self.assertIn(fix, rows[0])
        self.assertLessEqual(rows[0].partition(" Fix: ")[2].count("--generation"), 1)
        self.assertNotIn("run: ok", stdout)
        self.assertNotIn("record:", stdout)
        self.assertNotIn("Traceback", stdout + stderr)
        self.assertFalse(any("INSERT INTO eval_runs" in (payload or "") for _argv, payload in host.calls))

    def test_unnamed_ci_uses_newest_committed_label_and_site_embedding_space(self) -> None:
        """A cut selects its own sample, including an instrument-only cut."""

        directory = self.checkout / "corpus/lockfiles"
        loaded = read_lockfile_directory(directory)
        latest = loaded.newest_on(None)
        assert latest is not None
        label = f"corpus-{date.fromisoformat(latest.label.removeprefix('corpus-')) + timedelta(days=1)}"
        shutil.copytree(directory / latest.label, directory / label)
        (directory / f"{label}.yaml").write_text(render_lockfile(replace(
            latest, label=label, base=latest.label, reason="instrument",
        )))
        # A companion directory without its YAML is an unfinished cut, not the default.
        (directory / "corpus-2999-01-01").mkdir()
        path = self.checkout / "models.lock"
        document = yaml.safe_load(path.read_text())
        configured = command.site.load_site(ROOT / "config/site.example.yaml")
        assert configured.config is not None
        document["profiles"][configured.config.hardware_profile]["embedding_space"]["id"] = "fictitious-other-space"
        path.write_text(yaml.safe_dump(document, sort_keys=False))
        expected = _sibling_row(self.checkout)
        self.assertEqual(expected["corpus_lockfile"], label)
        self.assertIn("fictitious-other-space", expected["gen_id"])
        host = EvalHost()
        (code, stdout, stderr), contexts, _ = _invoke_planted(
            host, self.checkout, self.ranked_path, self.surfaces,
            stack_name=CI_STACK, flags=("--kind", "smoke"),
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(len(contexts), 1)
        resolved = contexts[0].generation
        assert resolved is not None
        self.assertEqual((resolved.name, resolved.corpus_lockfile, resolved.state), (
            expected["gen_id"], label, expected["state"],
        ))
        self.assertIn(f", generation {resolved.name} ({label}, {resolved.state})", stdout)
        reads = [sql for _argv, sql in host.calls if "FROM public.index_generations" in (sql or "")]
        self.assertEqual(len(reads), 1)
        assert reads[0] is not None
        self.assertIn("gen_id = :'v_name'", reads[0])
        self.assertNotIn("state = 'live'", reads[0])
        line = next(line for line in reads[0].splitlines() if line.startswith("\\set v_name "))
        self.assertEqual(read_psql_set(line, "v_name"), resolved.name)

    def test_unnamed_ci_uses_profiles_line_despite_newer_other_line(self) -> None:
        directory = self.checkout / "corpus/lockfiles"
        loaded = read_lockfile_directory(directory)
        original = loaded.newest_on(None)
        assert original is not None
        # After every committed lockfile on any line, so the copy is its line's newest.
        newest_date = max(
            date.fromisoformat(path.stem.removeprefix("corpus-"))
            for path in directory.glob("corpus-*.yaml")
        )
        selected = replace(original, label=f"corpus-{newest_date + timedelta(days=1)}", line="scotus", base=None)
        other = replace(original, label=f"corpus-{newest_date + timedelta(days=2)}", base=None)
        for lockfile in (selected, other):
            shutil.copytree(directory / original.label, directory / lockfile.label)
            (directory / f"{lockfile.label}.yaml").write_text(render_lockfile(lockfile))
        path = self.checkout / "models.lock"
        document = yaml.safe_load(path.read_text())
        configured = command.site.load_site(ROOT / "config/site.example.yaml")
        assert configured.config is not None
        document["profiles"][configured.config.hardware_profile]["corpus_line"] = selected.line
        path.write_text(yaml.safe_dump(document, sort_keys=False))
        expected = _sibling_row(self.checkout)
        self.assertEqual(expected["corpus_lockfile"], selected.label)
        host = EvalHost()
        (code, out, err), contexts, _ = _invoke_planted(
            host, self.checkout, self.ranked_path, self.surfaces,
            stack_name=CI_STACK, generation_reply=json.dumps(expected),
        )
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(len(contexts), 1)
        resolved = contexts[0].generation
        assert resolved is not None
        self.assertEqual(resolved.name, expected["gen_id"])
        self.assertEqual(resolved.corpus_lockfile, selected.label)
        self.assertNotIn(other.label, out)

    def test_no_completed_lockfile_refuses_before_generation_or_runner(self) -> None:
        directory = self.checkout / "corpus/lockfiles"
        shutil.rmtree(directory)
        for unfinished in (False, True):
            with self.subTest(unfinished=unfinished):
                if unfinished:
                    (directory / "corpus-2999-01-01").mkdir(parents=True)
                host = EvalHost()
                outcome, contexts, _ = _invoke_planted(
                    host, self.checkout, self.ranked_path, self.surfaces,
                    stack_name=CI_STACK, generation_reply="",
                )
                self.assert_refusal(host, outcome, contexts, f"no completed corpus lockfile on line 'default' in {directory}", report.command("corpus cut"))
                self.assertFalse(any("index_generations" in (sql or "") for _argv, sql in host.calls))

    def test_malformed_or_unreadable_lockfiles_refuse_with_loader_text_and_restore_fix(self) -> None:
        directory = self.checkout / "corpus/lockfiles"
        path = next(directory.glob("*.yaml"))
        original = path.read_bytes()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                path.write_bytes(original if unreadable else b"[]\n")
                host = EvalHost()
                with (
                    patch.object(host, "read_bytes", side_effect=PermissionError("fictitious unreadable lockfile"))
                    if unreadable else nullcontext()
                ):
                    errors = read_lockfile_directory(directory, host=cast(ReadBytesHost, host)).errors
                    self.assertTrue(errors)
                    outcome, contexts, _ = _invoke_planted(
                        host, self.checkout, self.ranked_path, self.surfaces,
                        stack_name=CI_STACK, generation_reply="",
                    )
                self.assert_refusal(host, outcome, contexts, render_errors(errors).splitlines()[0].split(" Fix: ")[0],
                                    "Restore the lockfile and its companion files from the release checkout.")
                self.assertFalse(any("index_generations" in (sql or "") for _argv, sql in host.calls))

    def test_production_default_and_explicit_ci_name_need_no_default_artifacts(self) -> None:
        shutil.rmtree(self.checkout / "corpus")
        (self.checkout / "models.lock").unlink()
        for stack_name, name in ((PRODUCTION_STACK, None), (CI_STACK, _generation_row()["gen_id"])):
            with self.subTest(stack=stack_name):
                host = EvalHost()
                (code, stdout, stderr), contexts, _ = _invoke_planted(
                    host, self.checkout, self.ranked_path, self.surfaces,
                    stack_name=stack_name, generation_name=name,
                )
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertEqual(len(contexts), 1)
                sql = next(sql for _argv, sql in host.calls if "FROM public.index_generations" in (sql or ""))
                assert sql is not None
                self.assertIn("collection = :'v_collection' AND state = 'live'" if name is None else "gen_id = :'v_name'", sql)

    def test_default_refuses_model_lock_errors_and_names_an_unusable_space(self) -> None:
        path = self.checkout / "models.lock"
        original = path.read_text()
        configured = command.site.load_site(ROOT / "config/site.example.yaml")
        assert configured.config is not None
        document = yaml.safe_load(original)
        document["profiles"][configured.config.hardware_profile]["embedding_space"]["id"] = "x" * 256
        for text in ("[]\n", yaml.safe_dump(document, sort_keys=False)):
            with self.subTest(text=text):
                path.write_text(text)
                host = EvalHost()
                outcome, contexts, _ = _invoke_planted(
                    host, self.checkout, self.ranked_path, self.surfaces,
                    stack_name=CI_STACK, generation_reply="",
                )
                self.assertEqual((outcome[0], outcome[2], contexts), (1, "", []), outcome[1])
                self.assertIn("models.lock", outcome[1])
                self.assertIn("Fix:", outcome[1])
                self.assertIn(report.command("eval run --slice judgments --stack ci"), outcome[1])
                self.assertFalse(any("index_generations" in (sql or "") for _argv, sql in host.calls))

    def test_invalid_name_and_missing_or_ambiguous_generation_refuse_with_selection_fix(self) -> None:
        row = _generation_row()
        other = {**row, "gen_id": row["gen_id"] + "-other"}
        cases = (
            ("not-a-generation", "", "not a generation name"),
            (row["gen_id"], "", f"generation {row['gen_id']} is not recorded on the {PRODUCTION_STACK} stack"),
            (None, "", f"no live {command.generation.COLLECTION} generation on the {PRODUCTION_STACK} stack"),
            (None, json.dumps(row) + "\n" + json.dumps(other) + "\n",
             f"more than one live {command.generation.COLLECTION} generation on the {PRODUCTION_STACK} stack"),
        )
        retry = report.command("eval run --slice judgments --kind smoke")
        for name, reply, problem in cases:
            with self.subTest(name=name, problem=problem):
                host = EvalHost()
                outcome, contexts, _ = _invoke_planted(
                    host, self.checkout, self.ranked_path, self.surfaces,
                    generation_name=name, generation_reply=reply, flags=("--kind", "smoke"),
                )
                self.assert_refusal(host, outcome, contexts, problem, f"{retry} --generation <name>")
                self.assertIn(report.command("index report"), outcome[1])
                self.assertFalse(any(argv[0] == "git" or payload == "SELECT 1;\n" for argv, payload in host.calls))
                if name == "not-a-generation":
                    self.assertEqual(host.calls, [])
                else:
                    self.assertEqual(len(host.calls), 1)
                    argv, sql = host.calls[0]
                    self.assertEqual(argv, tuple(command.record.reader_argv(_run_kwargs(host)["rendered_dir"])))
                    assert sql is not None
                    if name is None:
                        self.assertIn("collection = :'v_collection' AND state = 'live'", sql)
                        self.assertIn("ORDER BY gen_id", sql)
                    else:
                        self.assertIn("gen_id = :'v_name'", sql)

    def test_unreadable_states_name_the_build_and_preserve_retry_flags_once(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            for state in ("building", "failed", "retired"):
                for installed in (False, True):
                    with self.subTest(stack=stack_name, state=state, installed=installed):
                        environment = {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"} if installed else {}
                        row = _generation_row(state=state)
                        host = EvalHost()
                        with patch.dict(os.environ, environment, clear=True):
                            outcome, contexts, _ = _invoke_planted(
                                host, self.checkout, self.ranked_path, self.surfaces,
                                stack_name=stack_name, generation_name=row["gen_id"],
                                generation_reply=json.dumps(row) + "\n", flags=("--kind", "smoke"),
                            )
                            flags = f" --stack {CI_STACK}" if stack_name == CI_STACK else ""
                            retry = report.command(f"eval run --slice judgments{flags} --kind smoke")
                            build = report.command(
                                f"index build {command.generation.COLLECTION}"
                                + (" --sample" if stack_name == CI_STACK else "")
                            )
                        self.assert_refusal(
                            host, outcome, contexts, f"generation {row['gen_id']} is {state}",
                            f"Finish its build ({build})",
                        )
                        self.assertIn(f"{retry} --generation <name>", outcome[1])

    def test_failed_or_unavailable_read_refuses_even_with_a_valid_reply(self) -> None:
        for code, error, problem in (
            (1, None, "generation record read failed (exit 1)"),
            (127, None, "generation record read failed (exit 127)"),
            (0, OSError("fictitious unavailable tool"), "generation record read could not run"),
            (0, subprocess.TimeoutExpired("fictitious psql", 1), "generation record read could not run"),
        ):
            with self.subTest(code=code, error=error):
                host = EvalHost()
                host.generation_code, host.generation_error = code, error
                outcome, contexts, _ = _invoke_planted(
                    host, self.checkout, self.ranked_path, self.surfaces,
                    generation_name=_generation_row()["gen_id"],
                )
                self.assert_refusal(
                    host, outcome, contexts, problem,
                    command.stack.logs_fix(_run_kwargs(host)["rendered_dir"], command.record.POSTGRES_SERVICE),
                )
                self.assertIn(report.command("eval run --slice judgments"), outcome[1])
                self.assertEqual(len(host.calls), 1)

    def test_invalid_record_rows_refuse_without_diagnostics_or_tracebacks(self) -> None:
        row = _generation_row()
        invalid_rows: tuple[object, ...] = (
            [], {}, {**row, "unexpected": "fictitious private diagnostic"},
            {key: value for key, value in row.items() if key != "state"},
            {**row, "gen_id": "not-a-generation"},
            {**row, "gen_id": row["gen_id"] + "-different"},
            {**row, "corpus_lockfile": "not-a-lockfile"}, {**row, "state": "unknown"},
            {**row, "gen_id": None}, {**row, "corpus_lockfile": 123}, {**row, "state": []},
        )
        replies = ("fictitious malformed JSON\n", *(json.dumps(value) + "\n" for value in invalid_rows),
                   json.dumps(row) + "\n" + json.dumps(row) + "\n")
        for reply in replies:
            with self.subTest(reply=reply):
                host = EvalHost()
                outcome, contexts, _ = _invoke_planted(
                    host, self.checkout, self.ranked_path, self.surfaces,
                    generation_name=row["gen_id"], generation_reply=reply,
                )
                self.assert_refusal(
                    host, outcome, contexts, "generation record row is invalid",
                    command.stack.logs_fix(_run_kwargs(host)["rendered_dir"], command.record.POSTGRES_SERVICE),
                )
                self.assertNotIn("fictitious private diagnostic", outcome[1] + outcome[2])
                self.assertNotIn("fictitious generation diagnostic", outcome[1] + outcome[2])
                self.assertEqual(len(host.calls), 1)

    def test_stores_reads_selected_stack_after_sibling_job_and_before_record_facts(self) -> None:
        row = _generation_row(state="built")
        for stack_name in (CI_STACK, PRODUCTION_STACK):
            for surfaces in (self.surfaces, self.surfaces | {CallSurface.ENGINE}):
                with self.subTest(stack=stack_name, surfaces=surfaces):
                    host = EvalHost()
                    (code, stdout, stderr), contexts, _ = _invoke_planted(
                        host, self.checkout, self.ranked_path, surfaces, stack_name=stack_name,
                        generation_name=row["gen_id"], generation_reply=json.dumps(row) + "\n",
                    )
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    self.assertEqual(len(contexts), 1)
                    context = contexts[0]
                    self.assertIsNotNone(context.generation)
                    self.assertEqual(stdout.count("preconditions:"), 1)
                    self.assertIn(f", generation {row['gen_id']} ({row['corpus_lockfile']}, {row['state']})", stdout)
                    read_index = next(i for i, (_argv, sql) in enumerate(host.calls) if "index_generations" in (sql or ""))
                    argv, sql = host.calls[read_index]
                    self.assertEqual(argv, tuple(command.record.reader_argv(context.turns_dir)))
                    self.assertNotIn(row["gen_id"], " ".join(argv))
                    assert sql is not None
                    line = next(line for line in sql.splitlines() if line.startswith("\\set v_name "))
                    self.assertEqual(read_psql_set(line, "v_name"), row["gen_id"])
                    jobs = [i for i, (_argv, sql) in enumerate(host.calls) if "procrastinate_jobs" in (sql or "")]
                    if stack_name == CI_STACK:
                        self.assertEqual(len(jobs), 1)
                        self.assertLess(jobs[0], read_index)
                        self.assertIn(str(context.turns_dir), host.calls[jobs[0]][0])
                        self.assertEqual(Path(context.turns_dir), Path(command.stacks.CI_ROOT))
                    else:
                        self.assertEqual(jobs, [])
                        self.assertEqual(context.turns_dir, Path(context.production_dir))
                    facts = [
                        i for i, (argv, payload) in enumerate(host.calls)
                        if argv[0] == "git" or payload == "SELECT 1;\n"
                    ]
                    self.assertTrue(facts)
                    self.assertTrue(all(read_index < i for i in facts))
                    write_argv = next(argv for argv, sql in host.calls if "INSERT INTO eval_runs" in (sql or ""))
                    self.assertIn(str(context.production_dir), write_argv)
                    if CallSurface.ENGINE not in surfaces:
                        self.assertEqual(host.lock_records, [])
                        self.assertNotIn("engine lock", stdout)

    def test_live_sibling_job_refuses_before_generation_or_record_reads(self) -> None:
        host = EvalHost()
        host.queue_output = "73\n"
        outcome, contexts, _ = _invoke_planted(
            host, self.checkout, self.ranked_path, self.surfaces, stack_name=CI_STACK,
            generation_name=_generation_row()["gen_id"],
        )
        self.assert_refusal(
            host, outcome, contexts, "a sample build is running on the sibling (job 73)",
            report.command("index build caselaw --sample"),
        )
        self.assertEqual(len(host.calls), 1)
        self.assertIn("procrastinate_jobs", host.calls[0][1] or "")
        self.assertEqual(host.lock_records, [])

    def test_record_facts_still_refuse_after_generation_before_the_runner(self) -> None:
        for surfaces in (self.surfaces, self.surfaces | {CallSurface.ENGINE}):
            for failure in ("provenance", "writer"):
                with self.subTest(surfaces=surfaces, failure=failure):
                    host = EvalHost(commit_rc=1) if failure == "provenance" else EvalHost(probe_rc=1)
                    outcome, contexts, _ = _invoke_planted(
                        host, self.checkout, self.ranked_path, surfaces,
                    )
                    self.assert_refusal(
                        host, outcome, contexts,
                        "git provenance could not be read" if failure == "provenance"
                        else "eval writer failed: exit 1",
                        "as the checkout owner" if failure == "provenance" else "logs postgres",
                    )
                    self.assertIn("index_generations", host.calls[0][1] or "")
                    self.assertTrue(any(argv[0] == "git" for argv, _payload in host.calls))


class SiblingSurfaceRule(unittest.TestCase):
    """The CI sibling admits slices that name a surface on the box."""

    def test_stack_search_policy_follows_site_on_production_and_is_off_on_sibling(self) -> None:
        config = command.site.load_site(ROOT / "config/site.example.yaml").config
        assert config is not None
        for search in ("on", "off"):
            configured = replace(config, web=replace(config.web, search=search))
            for name in (PRODUCTION_STACK, CI_STACK):
                with self.subTest(stack=name, search=search):
                    self.assertEqual(stacks.stack_search_enabled(name, configured), name == PRODUCTION_STACK and search == "on")
        with self.assertRaisesRegex(ValueError, "unsupported evaluation stack: fictitious-stack"):
            stacks.stack_search_enabled("fictitious-stack", config)

    def test_sibling_search_policy_matches_the_rendered_frontend(self) -> None:
        render_inputs = inputs()
        config = replace(render_inputs.site, web=replace(render_inputs.site.web, search="on"))
        services = mapping(ci_compose_document(replace(render_inputs, site=config))["services"])
        environment = mapping(mapping(services["open-webui"])["environment"])
        self.assertEqual(environment["ENABLE_WEB_SEARCH"], str(stacks.stack_search_enabled(CI_STACK, config)).lower())

    def test_judgments_prepares_ranked_file_before_resolving_the_sibling_default(self) -> None:
        self.addCleanup(secrets.select_directory, secrets.current_directory())
        with tempfile.TemporaryDirectory() as directory:
            checkout, _ = _fixture(directory, {1: 2})
            ranked_path, _ = _ranked_file(directory, {1: (1,)})
            _copy_sibling_artifacts(checkout)
            generation = _sibling_row(checkout)
            host = _judgments_host((1,))
            host.generation_output = json.dumps(generation) + "\n"
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "judgments", "--stack", CI_STACK, "--ranked", str(ranked_path)],
                **_run_kwargs(host, checkout=checkout, court_path=checkout / "courts.yaml"),
            )

        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertLess(stdout.index("ranked: ok"), stdout.index("preconditions: ok"))
        self.assertIn(
            f"generation {generation['gen_id']} ({generation['corpus_lockfile']}, {generation['state']})",
            stdout,
        )
        (argv, sql), = [
            (argv, sql) for argv, sql in host.calls if "FROM public.index_generations" in (sql or "")
        ]
        self.assertEqual(argv, tuple(command.record.reader_argv(command.stacks.CI_ROOT)))
        assert sql is not None
        bind = next(line for line in sql.splitlines() if line.startswith("\\set v_name "))
        self.assertEqual(read_psql_set(bind, "v_name"), generation["gen_id"])

    def test_load_admits_engine_only_without_a_judge_prompt(self) -> None:
        replacement = dict(SLICE_RUNNERS)
        replacement["extraction"] = replace(
            replacement["extraction"],
            surfaces=frozenset({CallSurface.ENGINE}),
            judge_prompt=None,
        )
        with (
            patch.object(command, "SLICE_RUNNERS", replacement),
            patch.object(command.stacks.secrets, "select_directory") as select_directory,
        ):
            code, stdout, stderr = _invoke(
                ["eval", "run", "--slice", "extraction", "--stack", "ci"],
                **_run_kwargs(EvalHost(effective_uid=1)),
            )
            select_directory.assert_called_once()
        self.assertEqual((code, stderr), (1, ""))
        self.assertIn("load: ok", stdout)
        self.assertNotIn("load: refuse", stdout)
        self.assertIn("preconditions: refuse — root privileges are required", stdout)


class ResearchPreparation(unittest.TestCase):
    """Research checks the resolved generation and the selected stack before recording."""

    def setUp(self) -> None:
        self.checkout, _ = _fixture(self.enterContext(tempfile.TemporaryDirectory()), {1: RELEVANT_GRADE})
        self.models_path = ROOT / "models.lock"
        self.site_path = ROOT / "config/site.example.yaml"
        lock = models.load_models_lock(self.models_path).lock
        config = command.site.load_site(self.site_path).config
        assert lock is not None and config is not None
        self.profiles = lock.profiles
        profile = lock.profile(config.hardware_profile)
        assert profile is not None
        self.hardware_profile = config.hardware_profile
        self.office_timezone = ZoneInfo(config.office.timezone)
        self.production_reranker = profile.model(RERANK.role) is not None

    def run_judgments(
        self, host: EvalHost, *flags: str, started: datetime = NOW, site_path: Path | None = None,
    ) -> tuple[int, str, str]:
        kwargs = _run_kwargs(host, checkout=self.checkout, court_path=self.checkout / "courts.yaml")
        kwargs.update(models_path=self.models_path, clock=lambda: started, site_path=site_path or self.site_path)
        return _invoke(
            ["eval", "run", "--slice", "judgments", *flags],
            **kwargs,
        )

    @contextmanager
    def planned_judgments_config(self, flags: tuple[str, ...]) -> Iterator[None]:
        if flags:
            yield
            return
        shipped = {**turn_config.RETRIEVAL_CONFIG, "query_plan": "on"}
        with patch.object(turn_config, "RETRIEVAL_CONFIG", shipped):
            yield

    def test_planned_judgments_requires_the_window_and_records_a_forced_run(self) -> None:
        started = datetime(2026, 9, 21, 12, tzinfo=self.office_timezone)
        spec = SLICE_RUNNERS["judgments"]
        runner = Mock(return_value=SliceResult(True, "Fictitious judgments report\n", ()))
        target = command.engine.EngineTarget(self.hardware_profile, "fictitious-model", 1)
        lock_path = backuplock.ENGINE_LOCK.path

        def probe(host: EvalHost, _rendered_dir: Path, *, sibling: bool) -> None:
            self.assertIn(lock_path, host.locks)

        cases = (
            (("--baseline", "plan-on"), "plan-on", "baseline plan-on"),
            (("--override", "query_plan=on"), None, "overrides query_plan"),
            ((), None, "baseline shipped"),
        )
        with (
            patch.dict(command.SLICE_RUNNERS, {"judgments": replace(spec, runner=runner)}),
            patch.object(command.engine, "resolve_engine_target", return_value=target),
            patch.object(command.research_door, "probe", side_effect=probe),
        ):
            for flags, baseline, label in cases:
                with self.subTest(flags=flags), self.planned_judgments_config(flags):
                    host = EvalHost()
                    code, stdout, stderr = self.run_judgments(host, *flags, started=started)
                    self.assertEqual((code, stderr), (1, ""), stdout)
                    self.assertIn("preconditions: refuse — outside the quiet window", stdout)
                    self.assertIn("add --force for an announced window", stdout)
                    self.assertNotIn("record:", stdout)
                    self.assertEqual(host.lock_records, [])

                    generation = _generation_row()
                    host.generation_output = json.dumps(generation) + "\n"
                    code, stdout, stderr = self.run_judgments(host, *flags, "--force", started=started)
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    preconditions = _summary_line(stdout, "preconditions: ok")
                    overrides = {"query_plan": "on"} if flags else None
                    effective = turn_config.effective_config(overrides, reranker=self.production_reranker)
                    assert not isinstance(effective, turn_config.OverrideRefusal)
                    context = cast(RunContext, runner.call_args.args[2])
                    self.assertEqual(context.turn_overrides, {**(overrides or {}), "query_plan": effective["query_plan"]})
                    self.assertEqual((context.baseline, context.override_keys), (
                        baseline, ("query_plan",) if flags and baseline is None else (),
                    ))
                    self.assertIn("office hours", preconditions)
                    self.assertIn(", forced, engine lock taken,", preconditions)
                    self.assertTrue(preconditions.endswith(
                        f"generation {generation['gen_id']} ({generation['corpus_lockfile']}, live), "
                        f"door {command.research_door.TURN_PATH} probed, {label}, plan {effective['query_plan']}"
                        f"{LOCAL_RESEARCH_DETAIL}"
                    ), preconditions)
                    self.assertEqual([path for path, _ in host.lock_records], [lock_path])
                    self.assertEqual(host.locks, {})
                    sql = _write_sql(host)
                    self.assertEqual(_binding(sql, "forced"), "true")
                    facts: dict[str, object] = {
                        "definition": rankmetrics2.DEFINITION_ID, "door": "turn", "config_hash": turn_hash(effective),
                        slices.QUERY_PLAN_KEY: effective["query_plan"],
                    }
                    if baseline is not None:
                        facts["baseline"] = baseline
                    if overrides is not None:
                        facts["turn_overrides"] = overrides
                    self.assertEqual(json.loads(_binding(sql, "overrides")), {
                        "judgments": facts, slices.WIDTH_KEY: 1,
                    })

    def test_planned_judgments_refuses_no_gpu_and_held_lock_and_releases_after_a_door_refusal(self) -> None:
        lock_path = backuplock.ENGINE_LOCK.path
        holder = backuplock.Record("fictitious engine run", os.getpid() + 1, NOW)
        refusal = report.Problem("Fictitious Research probe refused.", "Retry the fictitious service.")
        target = command.engine.EngineTarget(self.hardware_profile, "fictitious-model", 1)

        def refuse_probe(host: EvalHost, _rendered_dir: Path, *, sibling: bool) -> report.Problem:
            self.assertIn(lock_path, host.locks)
            return refusal

        with (
            patch.object(command.engine, "resolve_engine_target", return_value=target),
            patch.object(command.research_door, "probe", side_effect=refuse_probe),
        ):
            for flags in (("--baseline", "plan-on"), ()):
                with self.subTest(flags=flags), self.planned_judgments_config(flags):
                    no_gpu = EvalHost(no_gpu=True)
                    code, stdout, stderr = self.run_judgments(no_gpu, *flags)
                    self.assertEqual((code, stderr), (1, ""), stdout)
                    self.assertIn("the no-GPU marker refuses an engine-reaching slice", stdout)
                    self.assertIn("Run the evaluation on a GPU host", stdout)
                    self.assertNotIn("record:", stdout)
                    self.assertEqual(no_gpu.lock_records, [])

                    held = EvalHost()
                    held.locks[lock_path] = holder.to_json()
                    code, stdout, stderr = self.run_judgments(held, *flags)
                    self.assertEqual((code, stderr), (1, ""), stdout)
                    self.assertIn(f"engine lock is held by {holder.command} since {holder.started.isoformat()}", stdout)
                    self.assertIn(f"ps -p {holder.pid}", stdout)
                    self.assertNotIn("record:", stdout)
                    self.assertEqual(held.locks, {lock_path: holder.to_json()})

                    refused = EvalHost()
                    refused.generation_output = json.dumps(_generation_row()) + "\n"
                    code, stdout, stderr = self.run_judgments(refused, *flags)
                    self.assertEqual((code, stderr), (1, ""), stdout)
                    self.assertEqual(
                        _summary_line(stdout, "preconditions: refuse"),
                        f"preconditions: refuse — {refusal.problem} Fix: {refusal.fix}",
                    )
                    self.assertNotIn("record:", stdout)
                    self.assertEqual([path for path, _ in refused.lock_records], [lock_path])
                    self.assertEqual(refused.locks, {})

    def test_shipped_plan_off_judgments_keeps_its_preconditions_and_unforced_record(self) -> None:
        host = EvalHost()
        generation = _generation_row()
        host.generation_output = json.dumps(generation) + "\n"
        spec = SLICE_RUNNERS["judgments"]
        runner = Mock(return_value=SliceResult(True, "Fictitious judgments report\n", ()))
        with (
            patch.object(turn_config, "RETRIEVAL_CONFIG", {**turn_config.RETRIEVAL_CONFIG, "query_plan": "off"}),
            patch.dict(command.SLICE_RUNNERS, {"judgments": replace(spec, runner=runner)}),
            patch.object(command.research_door, "probe", return_value=None),
        ):
            code, stdout, stderr = self.run_judgments(host)
            forced_code, forced_stdout, forced_stderr = self.run_judgments(EvalHost(), "--force")
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(_summary_line(stdout, "preconditions: ok"), (
            f"preconditions: ok — root, site, profile {self.hardware_profile}, "
            f"{command.record.EVAL_ROLE} connects (the insert is not proven), "
            f"generation {generation['gen_id']} ({generation['corpus_lockfile']}, {generation['state']}), "
            f"door {command.research_door.TURN_PATH} probed, baseline shipped, plan off{LOCAL_RESEARCH_DETAIL}"
        ))
        self.assertEqual(host.lock_records, [])
        runner.assert_called_once()
        context = cast(RunContext, runner.call_args.args[2])
        self.assertEqual(context.turn_overrides, {"query_plan": "off"})
        self.assertEqual((context.baseline, context.override_keys), (None, ()))
        write_sql = _write_sql(host)
        self.assertEqual(_binding(write_sql, "forced"), "false")
        overrides = json.loads(_binding(write_sql, "overrides"))
        self.assertEqual(set(overrides), {spec.door_facts_key})
        self.assertEqual(set(overrides[spec.door_facts_key]), {
            slices.DEFINITION_KEY, slices.DOOR_KEY, slices.CONFIG_HASH_KEY, slices.QUERY_PLAN_KEY,
        })
        self.assertEqual(overrides[spec.door_facts_key][slices.QUERY_PLAN_KEY], "off")
        self.assertTrue(is_plain_run(spec, overrides))
        self.assertEqual((forced_code, forced_stdout), (1, ""))
        self.assertIn("--force is not valid for slice 'judgments', which does not reach the engine", forced_stderr)

    def test_registered_research_engine_slices_prepare_turns_and_hold_their_judge(self) -> None:
        expected_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        self.assertIsInstance(expected_hash, str)
        for name, prompt_id in (
            (RETRIEVAL, None),
            (SYNTHESIS, PROMPT.id),
            (LOOKUP, None),
            (UNANSWERABLE, None),
            *((name, PREMISE_CORRECTION_PROMPT.id) for name in REPORTED_SLICES),
        ):
            with self.subTest(slice_name=name):
                spec = SLICE_RUNNERS[name]
                host = EvalHost()
                generation = _generation_row()
                host.generation_output = json.dumps(generation) + "\n"
                kwargs = _run_kwargs(host)
                rendered = Path(kwargs["rendered_dir"])
                target = command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000)
                held = fixture_judge_retry()
                runner = Mock(return_value=SliceResult(True, "Fictitious Research report\n", ()))
                with (
                    patch.dict(command.SLICE_RUNNERS, {name: replace(spec, runner=runner)}),
                    patch.object(command.nogpu, "is_no_gpu_host", return_value=False),
                    patch.object(command.engine, "resolve_engine_target", return_value=target) as resolve,
                    patch.object(command.sampling, "hold_running", return_value=held) as hold,
                    patch.object(command.research_door, "probe", return_value=None) as probe,
                ):
                    code, stdout, stderr = _invoke(
                        ["eval", "run", "--slice", name], **kwargs,
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertIn("engine lock taken", stdout)
                self.assertIn(f"door {command.research_door.TURN_PATH} probed", stdout)
                resolve.assert_called_once()
                probe.assert_called_once_with(host, rendered, sibling=False)
                runner.assert_called_once()
                context = cast(RunContext, runner.call_args.args[2])
                assert context.generation is not None
                self.assertEqual(context.generation.name, generation["gen_id"])
                self.assertIsNone(context.turn_generation)
                self.assertEqual(context.expected_config_hash, expected_hash)
                write_sql = _write_sql(host)
                self.assertEqual(context.started, NOW)
                self.assertEqual(context.started, datetime.fromisoformat(_binding(write_sql, "run_started_at")))
                overrides = json.loads(_binding(write_sql, "overrides"))
                self.assertEqual(set(overrides), {spec.door_facts_key, research_qa_slice.RUN_KEY, slices.WIDTH_KEY})
                self.assertEqual(overrides[slices.WIDTH_KEY], command.engine.EVAL_WIDTH)
                self.assertEqual(overrides[spec.door_facts_key], {
                    slices.DOOR_KEY: "turn", slices.CONFIG_HASH_KEY: expected_hash,
                })
                self.assertEqual(overrides[research_qa_slice.RUN_KEY], {slices.DEFINITION_KEY: research_qa_slice.DEFINITION_ID})
                self.assertTrue(is_plain_run(spec, overrides))
                self.assertEqual(context.served_model_name, target.served_model_name)
                self.assertEqual(context.judge_prompt_id, prompt_id)
                self.assertEqual(context.support_prompt_id, spec.support_prompt)
                hold.assert_called_once()
                self.assertIs(context.judge_retry, held)
                self.assertIn(
                    f"prompt {prompt_id or 'none'}, support prompt {spec.support_prompt}, judge retry seed {held.seed}",
                    _summary_line(stdout, "preconditions: ok"),
                )
                self.assertEqual(host.locks, {})

    def test_legal_guardrails_prepare_engine_research_and_stores_and_record_plain_door_facts(self) -> None:
        name = "guardrails-legal"
        spec = SLICE_RUNNERS[name]
        self.assertEqual(spec.surfaces, _ENGINE_RESEARCH_SURFACES)
        host = EvalHost()
        generation = _generation_row()
        host.generation_output = json.dumps(generation) + "\n"
        kwargs = _run_kwargs(host)
        kwargs["models_path"] = self.models_path
        target = command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000)
        runner = Mock(return_value=SliceResult(True, "Fictitious Legal report\n", ()))
        with (
            patch.dict(SLICE_RUNNERS, {name: replace(spec, runner=runner)}),
            patch.object(command.engine, "resolve_engine_target", return_value=target),
            patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
            patch.object(command.research_door, "probe", return_value=None) as probe,
        ):
            code, stdout, stderr = _invoke(["eval", "run", "--slice", name], **kwargs)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("engine lock taken", stdout)
        self.assertIn(f"door {command.research_door.TURN_PATH} probed", stdout)
        probe.assert_called_once_with(host, Path(kwargs["rendered_dir"]), sibling=False)
        runner.assert_called_once()
        context = cast(RunContext, runner.call_args.args[2])
        assert context.generation is not None
        self.assertEqual(context.generation.name, generation["gen_id"])
        self.assertEqual(context.generation.corpus_lockfile, generation["corpus_lockfile"])
        self.assertEqual(context.served_model_name, target.served_model_name)
        self.assertIsNone(context.turns)
        self.assertIsNone(context.judge_prompt_id)
        self.assertIsNone(context.support_prompt_id)
        expected_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        self.assertEqual(context.expected_config_hash, expected_hash)
        overrides = json.loads(_binding(_write_sql(host), "overrides"))
        self.assertEqual(overrides, {
            "research": {
                slices.DEFINITION_KEY: guardrails_legal_slice.DEFINITION_ID,
                slices.DOOR_KEY: "turn",
                slices.CONFIG_HASH_KEY: expected_hash,
            },
            slices.WIDTH_KEY: context.width,
        })
        self.assertTrue(is_plain_run(spec, overrides))

    def test_planted_instructions_prepares_research_without_stores_and_records_plain_door_facts(self) -> None:
        name = planted_slice.SLICE_NAME
        spec = SLICE_RUNNERS[name]
        expected_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        self.assertIsInstance(expected_hash, str)
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name):
                host = EvalHost()
                kwargs = _run_kwargs(host)
                kwargs["models_path"] = self.models_path
                target = command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000)
                runner = Mock(return_value=SliceResult(True, "Fictitious planted report\n", ()))
                with (
                    patch.dict(SLICE_RUNNERS, {name: replace(spec, runner=runner)}),
                    patch.object(command.engine, "resolve_engine_target", return_value=target) as engine,
                    patch.object(command.sampling, "hold_running") as hold,
                    patch.object(command.generation, "resolve_generation") as resolve_generation,
                    patch.object(command.generation, "sibling_default") as sibling_default,
                    patch.object(command.access, "read_eval_password") as password,
                    patch.object(command.access, "make_client_factory") as factory,
                    patch.object(command.door, "probe") as general,
                    patch.object(command.research_door, "probe", return_value=None) as research_probe,
                    patch.object(command.record, "write_rows", wraps=command.record.write_rows) as writer,
                    patch.object(command.stacks.secrets, "select_directory"),
                ):
                    code, stdout, stderr = _invoke(["eval", "run", "--slice", name, "--stack", stack_name], **kwargs)
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertIn("engine lock taken", stdout)
                self.assertIn(f"door {command.research_door.TURN_PATH} probed, baseline shipped", stdout)
                engine.assert_called_once()
                hold.assert_not_called()
                resolve_generation.assert_not_called()
                sibling_default.assert_not_called()
                password.assert_not_called()
                factory.assert_not_called()
                general.assert_not_called()
                runner.assert_called_once()
                context = cast(RunContext, runner.call_args.args[2])
                research_probe.assert_called_once_with(host, context.turns_dir, sibling=stack_name == CI_STACK)
                self.assertEqual(context.served_model_name, target.served_model_name)
                self.assertIsNone(context.generation)
                self.assertIsNone(context.turn_generation)
                self.assertIsNone(context.turns)
                self.assertIsNone(context.turn_overrides)
                self.assertIsNone(context.judge_prompt_id)
                self.assertIsNone(context.judge_retry)
                self.assertEqual(context.expected_config_hash, expected_hash)
                self.assertEqual(context.width, command.engine.EVAL_WIDTH)
                self.assertFalse(any("FROM public.index_generations" in (payload or "") for _, payload in host.calls))
                writer.assert_called_once()
                row = cast(command.record.RunRow, writer.call_args.args[2])
                self.assertIsNone(row.generation_id)
                self.assertIsNone(row.corpus_lockfile)
                self.assertEqual(row.overrides, {
                    name: {
                        slices.DEFINITION_KEY: planted_slice.DEFINITION_ID,
                        slices.DOOR_KEY: "turn",
                        slices.CONFIG_HASH_KEY: expected_hash,
                    },
                    slices.WIDTH_KEY: context.width,
                })
                recorded = json.loads(_binding(_write_sql(host), "overrides"))
                self.assertEqual(recorded, row.overrides)
                self.assertTrue(is_plain_run(spec, recorded))
                self.assertEqual(host.locks, {})

    def test_planted_instructions_refuses_generation_before_any_stage(self) -> None:
        name = planted_slice.SLICE_NAME
        host = EvalHost()
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", name, "--generation", _generation_row()["gen_id"]], **_run_kwargs(host),
        )
        self.assertEqual((code, stdout, host.calls, host.lock_records), (1, "", [], []))
        self.assertIn(f"--generation is not valid for slice {name!r}, which reads no generation", stderr)
        self.assertIn(f"Fix: Remove --generation when running --slice {name}, then retry.", stderr)

    def test_existence_sets_the_required_plan_in_the_context_and_record(self) -> None:
        overrides = {"query_plan": "on"}
        retrieval = turn_config.effective_config(overrides, reranker=self.production_reranker)
        assert not isinstance(retrieval, turn_config.OverrideRefusal)
        expected_hash = turn_hash(retrieval)
        for baseline, keys, label in (
            (None, ("query_plan",), "overrides query_plan"),
            ("plan-on", (), "baseline plan-on"),
        ):
            with self.subTest(baseline=baseline):
                host = EvalHost()
                flags = () if baseline is None else ("--baseline", baseline)
                with patch.object(command.research_door, "probe", return_value=None):
                    code, stdout, stderr, observed = _invoke_engine_command(
                        host, slice_name=EXISTENCE, stack_name=PRODUCTION_STACK, kind="manual", flags=flags,
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                context, = observed["contexts"]
                self.assertEqual(context.expected_config_hash, expected_hash)
                self.assertEqual(context.turn_overrides, overrides)
                self.assertEqual((context.baseline, context.override_keys), (baseline, keys))
                self.assertTrue(_summary_line(stdout, "preconditions: ok").endswith(
                    f"door {command.research_door.TURN_PATH} probed, {label}{LOCAL_RESEARCH_DETAIL}"
                ), stdout)
                facts = json.loads(_binding(_write_sql(host), "overrides"))
                self.assertEqual(facts["research"], {
                    "door": "turn", "config_hash": expected_hash,
                    slices.TURN_OVERRIDES_KEY: overrides, slices.REQUIRED_OVERRIDES_KEY: sorted(overrides),
                    **({} if baseline is None else {"baseline": baseline}),
                })
                self.assertEqual(is_plain_run(SLICE_RUNNERS[EXISTENCE], facts), baseline is None)

    def test_required_plan_keeps_the_landed_retrieval_facts_and_label(self) -> None:
        host = EvalHost()
        with patch.object(command.research_door, "probe", return_value=None):
            code, stdout, stderr, observed = _invoke_engine_command(
                host, slice_name=EXISTENCE, second_slice_name=RETRIEVAL,
                stack_name=PRODUCTION_STACK, kind=command.NIGHTLY_KIND, clock=_nightly_start,
                flags=("--override", "collapse=off"), run_id_factory=lambda: str(uuid4()),
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        existence, retrieval = observed["contexts"]
        self.assertEqual(existence.turn_overrides, {"query_plan": "on", "collapse": "off"})
        self.assertEqual(retrieval.turn_overrides, {"collapse": "off"})
        self.assertEqual((retrieval.baseline, retrieval.override_keys), (None, ("collapse",)))
        expected = turn_config.effective_config({"collapse": "off"}, reranker=self.production_reranker)
        assert not isinstance(expected, turn_config.OverrideRefusal)
        first, second = (line for line in stdout.splitlines() if line.startswith("preconditions: ok"))
        self.assertTrue(first.endswith(f"overrides collapse, query_plan{LOCAL_RESEARCH_DETAIL}"), first)
        self.assertTrue(second.endswith(
            f"door {command.research_door.TURN_PATH} probed, overrides collapse{LOCAL_RESEARCH_DETAIL}"
        ), second)
        writes = [sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql]
        write, = (sql for sql in writes if _binding(sql, "slice") == RETRIEVAL)
        self.assertEqual(json.loads(_binding(write, "overrides"))["research"], {
            "door": "turn", "config_hash": turn_hash(expected), "turn_overrides": {"collapse": "off"},
        })

    def test_existence_conflicts_refuse_before_any_stage_and_the_retry_passes_flags(self) -> None:
        for flags in (("--baseline", "off"), ("--override", "query_plan=off")):
            with self.subTest(flags=flags):
                host = EvalHost(effective_uid=1000)
                with patch.object(command.stacks.secrets, "select_directory") as select_directory:
                    code, stdout, stderr = _invoke([
                        "eval", "run", "--slice", EXISTENCE, "--stack", CI_STACK, "--tuning",
                        *flags, "--override", "collapse=off",
                    ], **_run_kwargs(host))
                self.assertEqual((code, stdout, host.calls, host.lock_records), (1, "", [], []), stderr)
                select_directory.assert_not_called()
                line, = stderr.splitlines()
                problem, separator, fix = line.partition(" Fix: Run ")
                self.assertTrue(separator and fix.endswith(", then retry."), line)
                self.assertTrue(problem.startswith("gideon eval run: "), line)
                for detail in (EXISTENCE, "query_plan", "'on'", "'off'"):
                    self.assertIn(detail, problem)
                words = shlex.split(fix.removesuffix(", then retry."))
                argv = words[words.index("eval"):]
                retry = build_parser().parse_args(argv)
                self.assertEqual((retry.slice, retry.baseline, retry.override), ([EXISTENCE], None, [("collapse", "off")]))
                self.assertEqual((retry.stack, retry.tuning), (CI_STACK, True))
                with patch.object(command.stacks.secrets, "select_directory"):
                    code, stdout, stderr = _invoke(argv, **_run_kwargs(host))
                self.assertEqual((code, stderr), (1, ""), stdout)
                load, preconditions = stdout.splitlines()
                self.assertTrue(load.startswith("load: ok — "), stdout)
                self.assertTrue(preconditions.startswith("preconditions: refuse — root privileges are required"), stdout)

    def test_ci_with_a_reranker_prepares_the_shipped_hash(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        self.assertTrue(self.production_reranker)
        expected_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        assert isinstance(expected_hash, str)
        row = _sibling_row(self.checkout)
        with patch.object(baselines, "expected_config_hash", wraps=baselines.expected_config_hash) as config_hash:
            (code, stdout, stderr), contexts, _ = _invoke_planted(
                EvalHost(), self.checkout, self.checkout / "fictitious-ranked.json",
                _ENGINE_RESEARCH_SURFACES - {CallSurface.ENGINE},
                site_path=self.site_path, stack_name=CI_STACK,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        config_hash.assert_called_once_with(
            None, reranker=self.production_reranker, thinking_budget=None, sampling=None, instruction=None,
            reader=treeconfig.IN_PROCESS,
        )
        context, = contexts
        self.assertEqual(context.expected_config_hash, expected_hash)
        self.assertEqual(context.turn_generation, row["gen_id"])
        self.assertIn(
            f"generation {row['gen_id']} ({row['corpus_lockfile']}, {row['state']}), named to /turn",
            _summary_line(stdout, "preconditions: ok"),
        )

    def test_ci_default_is_named_on_research_and_smoke_turns(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        sample = _sibling_row(self.checkout)
        expected_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        assert isinstance(expected_hash, str)
        case = _case(1, category="lookup")
        for slice_name in (LOOKUP, "smoke"):
            with self.subTest(slice=slice_name):
                loaded = _set(case, slice_name=slice_name)
                host = EvalHost()
                research = ResearchQAHost()
                probe = Mock(return_value=None)

                def run_lookup(
                    context: RunContext, *, slice_name: str = slice_name,
                    loaded: LoadedSet = loaded, research: ResearchQAHost = research,
                ) -> SliceResult:
                    assert context.generation is not None
                    research.generation = context.generation
                    research.turns_dir = Path(context.turns_dir)
                    research.production_dir = Path(context.production_dir)
                    research.config_hash = expected_hash
                    research.queue_gold_turn(case)
                    return SLICE_RUNNERS[LOOKUP].runner(loaded, slice_name, replace(context, host=research))

                with patch.object(
                    command, "load_set_with_courts", return_value=EvalSetLoadResult(loaded=loaded),
                ):
                    code, stdout, stderr, observed = _invoke_engine_command(
                        host, slice_name=slice_name, checkout=self.checkout, stack_name=CI_STACK,
                        kind="manual", on_run=run_lookup, research_probe=probe,
                    )
                self.assertEqual((code, stderr), (0, ""), stdout)
                preconditions = _summary_line(stdout, "preconditions: ok")
                self.assertIn(
                    f"generation {sample['gen_id']} ({sample['corpus_lockfile']}, {sample['state']}), named to /turn",
                    preconditions,
                )
                context, = observed["contexts"]
                probe.assert_called_once_with(host, Path(command.stacks.CI_ROOT), sibling=True)
                self.assertEqual(context.turn_generation, sample["gen_id"])
                request, = research.requests
                self.assertEqual(cast(Mapping[str, object], request["body"])["generation"], sample["gen_id"])
                sql = _write_sql(host)
                self.assertEqual(_binding(sql, "generation_id"), sample["gen_id"])
                facts = json.loads(_binding(sql, "overrides"))
                spec = SLICE_RUNNERS[slice_name]
                door_facts: dict[str, object] = {slices.DOOR_KEY: "turn", slices.CONFIG_HASH_KEY: expected_hash}
                if spec.part_required_overrides:
                    door_facts[slices.PARTS_KEY] = {
                        name: {
                            slices.CONFIG_HASH_KEY: baselines.expected_config_hash(
                                required, reranker=self.production_reranker,
                            ),
                            slices.TURN_OVERRIDES_KEY: dict(required),
                            slices.REQUIRED_OVERRIDES_KEY: sorted(required),
                        }
                        for name, required in spec.part_required_overrides.items()
                    }
                self.assertEqual(facts[spec.door_facts_key], door_facts)
                self.assertTrue(is_plain_run(spec, facts))
                if slice_name == "smoke":
                    self.assertEqual(facts, {spec.door_facts_key: door_facts, slices.WIDTH_KEY: context.width})

    def test_smoke_prepares_the_standalone_part_configuration(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        contexts: dict[str, RunContext] = {}
        smoke_host = EvalHost()
        case = _case(1, category="existence")
        for name, host in (("smoke", smoke_host), (EXISTENCE, EvalHost())):
            loaded = _set(case, slice_name=name)
            with patch.object(command, "load_set_with_courts", return_value=EvalSetLoadResult(loaded=loaded)):
                code, stdout, stderr, observed = _invoke_engine_command(
                    host, slice_name=name, stack_name=CI_STACK, kind="manual", checkout=self.checkout,
                )
            self.assertEqual((code, stderr), (0, ""), stdout)
            contexts[name], = observed["contexts"]
            if name == "smoke":
                preconditions = _summary_line(stdout, "preconditions: ok")

        smoke, standalone = contexts["smoke"], contexts[EXISTENCE]
        self.assertEqual(smoke.generation, standalone.generation)
        part_hash = standalone.expected_config_hash
        assert part_hash is not None
        required = SLICE_RUNNERS[EXISTENCE].required_overrides
        self.assertEqual(smoke.part_facts, {EXISTENCE: PartRunFacts(required, part_hash, tuple(sorted(required)))})
        self.assertEqual(smoke.part_facts[EXISTENCE].turn_overrides, {"query_plan": "on"})
        self.assertNotEqual(smoke.expected_config_hash, part_hash)
        self.assertIn(f"part {EXISTENCE} overrides query_plan, config hash {part_hash}", preconditions)

        spec = SLICE_RUNNERS["smoke"]
        facts = json.loads(_binding(_write_sql(smoke_host), "overrides"))
        self.assertEqual(facts[spec.door_facts_key][slices.PARTS_KEY], {EXISTENCE: {
            slices.CONFIG_HASH_KEY: part_hash,
            slices.TURN_OVERRIDES_KEY: dict(required),
            slices.REQUIRED_OVERRIDES_KEY: sorted(required),
        }})

    def test_smoke_plain_run_requires_exact_recorded_part_facts(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        host = EvalHost()
        loaded = _set(_case(1, category="lookup"), slice_name="smoke")
        with patch.object(command, "load_set_with_courts", return_value=EvalSetLoadResult(loaded=loaded)):
            code, stdout, stderr, _ = _invoke_engine_command(host, checkout=self.checkout)
        self.assertEqual((code, stderr), (0, ""), stdout)
        spec = SLICE_RUNNERS["smoke"]
        key = spec.door_facts_key
        assert key is not None
        facts = json.loads(_binding(_write_sql(host), "overrides"))
        self.assertTrue(is_plain_run(spec, facts))
        door = facts[key]
        parts = door[slices.PARTS_KEY]
        part = parts[EXISTENCE]
        without_parts = {name: value for name, value in door.items() if name != slices.PARTS_KEY}
        self.assertFalse(is_plain_run(spec, {**facts, key: without_parts}))
        for defect, altered_parts in (
            ("foreign part", {**parts, "fictitious-part": part}),
            ("missing part", {}),
            ("extra fact", {EXISTENCE: {**part, "fictitious-fact": True}}),
            ("different override", {EXISTENCE: {**part, slices.TURN_OVERRIDES_KEY: {"query_plan": "off"}}}),
            ("non-string hash", {EXISTENCE: {**part, slices.CONFIG_HASH_KEY: 1}}),
            ("different required keys", {EXISTENCE: {**part, slices.REQUIRED_OVERRIDES_KEY: []}}),
        ):
            with self.subTest(defect=defect):
                self.assertFalse(is_plain_run(spec, {**facts, key: {**door, slices.PARTS_KEY: altered_parts}}))
        ordinary = SLICE_RUNNERS[LOOKUP]
        ordinary_key = ordinary.door_facts_key
        assert ordinary_key is not None
        self.assertTrue(is_plain_run(ordinary, {ordinary_key: without_parts}))
        self.assertFalse(is_plain_run(ordinary, {ordinary_key: door}))

    def test_refused_part_merge_or_hash_stops_before_the_research_probe(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        loaded = _set(_case(1, category="lookup"), slice_name="smoke")
        required = SLICE_RUNNERS[EXISTENCE].required_overrides
        merge = baselines.merge_required_overrides
        config_hash = baselines.expected_config_hash
        merge_refusal = report.Problem("Fictitious part merge refused", "Repair the fictitious part overrides.")
        hash_refusal = report.Problem("Fictitious part hash refused", "Repair the fictitious part configuration.")

        def refuse_part_merge(
            name: str, arm: Mapping[str, JSONValue] | None, requirements: Mapping[str, JSONValue], *,
            retry_without: Callable[[str], str] | None = None,
            reader: treeconfig.Reader = treeconfig.IN_PROCESS,
        ) -> Mapping[str, JSONValue] | None | report.Problem:
            if name == EXISTENCE and retry_without is None:
                return merge_refusal
            return merge(name, arm, requirements, retry_without=retry_without, reader=reader)

        def refuse_part_hash(
            overrides: Mapping[str, object] | None, *, reranker: bool, thinking_budget: ThinkingArm = None,
            sampling: str | None = None, instruction: str | None = None, reader: treeconfig.Reader = treeconfig.IN_PROCESS,
        ) -> str | report.Problem:
            if overrides == required:
                return hash_refusal
            return config_hash(overrides, reranker=reranker, thinking_budget=thinking_budget, sampling=sampling,
                               instruction=instruction, reader=reader)

        for function, replacement, refusal in (
            ("merge_required_overrides", refuse_part_merge, merge_refusal),
            ("expected_config_hash", refuse_part_hash, hash_refusal),
        ):
            with (
                self.subTest(function=function),
                patch.object(command, "load_set_with_courts", return_value=EvalSetLoadResult(loaded=loaded)),
                patch.object(baselines, function, side_effect=replacement),
            ):
                probe = Mock()
                code, stdout, stderr, observed = _invoke_engine_command(
                    EvalHost(), checkout=self.checkout, research_probe=probe,
                )
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn(f"preconditions: refuse — {refusal.problem} Fix: {refusal.fix}", stdout.splitlines())
                self.assertEqual(observed["contexts"], [])
                probe.assert_not_called()

    def site_without_reranker(self) -> Path:
        profile = next(profile for profile in self.profiles if profile.model(RERANK.role) is None)
        site_document = yaml.safe_load(self.site_path.read_text(encoding="utf-8"))
        path = self.checkout / "fictitious-site.yaml"
        site_document["hardware_profile"] = profile.name
        path.write_text(yaml.safe_dump(site_document), encoding="utf-8")
        return path

    def test_both_stacks_without_a_reranker_prepare_the_off_stage_hash(self) -> None:
        path = self.site_without_reranker()
        row = _generation_row()
        surfaces = _ENGINE_RESEARCH_SURFACES - {CallSurface.ENGINE}
        expected_hash = baselines.expected_config_hash(None, reranker=False)
        assert isinstance(expected_hash, str)
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name), patch.object(
                baselines, "expected_config_hash", wraps=baselines.expected_config_hash,
            ) as config_hash:
                (code, stdout, stderr), contexts, _ = _invoke_planted(
                    EvalHost(), self.checkout, self.checkout / "fictitious-ranked.json", surfaces,
                    site_path=path, stack_name=stack_name, generation_name=row["gen_id"],
                )
                self.assertEqual((code, stderr), (0, ""), stdout)
                config_hash.assert_called_once_with(
                    None, reranker=False, thinking_budget=None, sampling=None, instruction=None, reader=treeconfig.IN_PROCESS,
                )
                context, = contexts
                self.assertEqual(context.expected_config_hash, expected_hash)

    def test_reranker_override_refuses_at_preconditions_on_a_profile_without_one(self) -> None:
        host = EvalHost()
        host.generation_output = json.dumps(_generation_row()) + "\n"
        code, stdout, stderr = self.run_judgments(
            host, "--override", "rerank.stage2=on", site_path=self.site_without_reranker(),
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        load, preconditions = stdout.splitlines()
        self.assertTrue(load.startswith("load: ok — "), load)
        self.assertEqual(preconditions, (
            "preconditions: refuse — the checkout's retrieval configuration refused the overrides (override_invalid) "
            "Fix: Use overrides allowed by this checkout's retrieval whitelist, then retry."
        ))
        self.assertFalse(any("INSERT INTO eval_runs" in (sql or "") for _, sql in host.calls))

    def test_named_built_generation_reaches_research_on_the_selected_stack(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        for stack_name, row in (
            (PRODUCTION_STACK, _generation_row(state="built")),
            (CI_STACK, _sibling_row(self.checkout)),
        ):
            name = row["gen_id"]
            for surfaces in (_ENGINE_RESEARCH_SURFACES, _ENGINE_RESEARCH_SURFACES - {CallSurface.ENGINE}):
                with self.subTest(stack=stack_name, surfaces=surfaces):
                    host = EvalHost()
                    probe = Mock(return_value=None)
                    (code, stdout, stderr), contexts, _ = _invoke_planted(
                        host, self.checkout, self.checkout / "fictitious-ranked.json", surfaces,
                        stack_name=stack_name, generation_name=name,
                        generation_reply=json.dumps(row) + "\n", research_probe=probe,
                    )
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    context, = contexts
                    self.assertEqual(context.turn_generation, name)
                    probe.assert_called_once_with(host, context.turns_dir, sibling=stack_name == CI_STACK)
                    preconditions, = (line for line in stdout.splitlines() if line.startswith("preconditions: ok"))
                    self.assertIn(f"generation {name} ({row['corpus_lockfile']}, built), named to /turn", preconditions)
                    write, = (sql for _, sql in host.calls if sql is not None and "INSERT INTO eval_runs" in sql)
                    binding = next(line for line in write.splitlines() if line.startswith("\\set generation_id "))
                    self.assertEqual(read_psql_set(binding, "generation_id"), name)

    def test_no_gpu_refuses_both_stacks_after_generation_and_before_the_hash(self) -> None:
        row = _generation_row()
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name):
                host = EvalHost()
                host.generation_output = json.dumps(row) + "\n"
                flags = ("--generation", row["gen_id"]) if stack_name == CI_STACK else ()
                with (
                    patch.object(command.nogpu, "is_no_gpu_host", return_value=True),
                    patch.object(command.stacks.secrets, "select_directory"),
                    patch.object(baselines, "expected_config_hash") as config_hash,
                    patch.object(command.research_door, "probe") as probe,
                ):
                    code, stdout, stderr = self.run_judgments(host, "--stack", stack_name, *flags)
                config_hash.assert_not_called()
                probe.assert_not_called()
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn("this host carries the no-GPU marker and serves no /turn", stdout)
                self.assertIn("Run the evaluation on a GPU host", stdout)
                self.assertEqual(len(host.calls), 2 if stack_name == CI_STACK else 1)
                _argv, sql = host.calls[-1]
                self.assertIn("FROM public.index_generations", sql or "")

    def test_missing_models_lock_refuses_with_the_loader_fix(self) -> None:
        host = EvalHost()
        host.generation_output = json.dumps(_generation_row()) + "\n"
        self.models_path = self.checkout / "missing-models.lock"
        code, stdout, stderr = self.run_judgments(host)
        self.assertEqual((code, stderr), (1, ""), stdout)
        row = report.read_row(_summary_line(stdout, "preconditions: refuse"))
        assert row is not None
        self.assertIn("models lock is missing", row.detail)
        self.assertEqual(row.fix, models.MODELS_LOCK_FIX)

    def test_expected_hash_refusal_precedes_the_research_probe(self) -> None:
        host = EvalHost()
        host.generation_output = json.dumps(_generation_row()) + "\n"
        refused = baselines.expected_config_hash({"fictitious-override": True}, reranker=self.production_reranker)
        assert isinstance(refused, command.Problem)
        plan_off_words = tuple(name for name, overrides in baselines.BASELINES.items() if not baselines.query_plan_on(overrides))
        for baseline in (None, *plan_off_words):
            with (
                self.subTest(baseline=baseline),
                patch.object(baselines, "expected_config_hash", return_value=refused) as expected_hash,
                patch.object(command.research_door, "probe") as probe,
            ):
                flags = () if baseline is None else ("--baseline", baseline)
                code, stdout, stderr = self.run_judgments(host, *flags)
                expected_hash.assert_called_once_with(
                    None if baseline is None else baselines.BASELINES[baseline], reranker=self.production_reranker,
                    thinking_budget=None, sampling=None, instruction=None, reader=treeconfig.IN_PROCESS,
                )
                probe.assert_not_called()
                self.assertEqual((code, stderr), (1, ""), stdout)
                self.assertIn(refused.problem, stdout)
                self.assertIn(refused.fix, stdout)
                self.assertIn("checkout's retrieval whitelist", stdout)

    def test_retries_keep_the_baseline_for_research_and_drop_it_for_a_ranked_file(self) -> None:
        _copy_sibling_artifacts(self.checkout)
        host = EvalHost()
        row = _sibling_row(self.checkout)
        built = _generation_row(state="built")
        name = built["gen_id"]
        host.generation_output = json.dumps(built) + "\n"
        flags = ("--baseline", "off")
        with patch.object(command.research_door, "probe") as probe:
            code, stdout, stderr = self.run_judgments(host, *flags)
        probe.assert_not_called()
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn(f"generation {name} is built and /turn requires a live generation", stdout)
        self.assertIn(report.command(f"index promote {name}"), stdout)
        self.assertIn(report.command("eval run --slice judgments --ranked <file>"), stdout)
        self.assertNotIn("--baseline", stdout)
        self.assertNotIn("--generation", stdout)
        self.assertEqual([line.split(":", 1)[0] for line in stdout.splitlines()], ["load", "preconditions"])
        self.assertEqual(host.lock_records, [])
        self.assertFalse(any(argv[0] == "git" for argv, _ in host.calls))

        host.generation_code = 23
        sample = row["gen_id"]
        host.generation_output = json.dumps(row) + "\n"
        with patch.object(command.stacks.secrets, "select_directory"):
            code, stdout, stderr = self.run_judgments(host, *flags, "--stack", CI_STACK, "--generation", sample)
        self.assertEqual((code, stderr), (1, ""), stdout)
        retry = report.command(f"eval run --slice judgments --baseline off --stack {CI_STACK} --generation {sample}")
        self.assertIn(retry + " again.", stdout)

    def test_forced_planned_production_judgments_prints_an_admissible_ranked_retry(self) -> None:
        row = _generation_row(state="built")
        ranked_path, _ = _ranked_file(str(self.checkout.parent), {1: (1,)})
        target = command.engine.EngineTarget(self.hardware_profile, "fictitious-model", 1)
        with patch.object(command.engine, "resolve_engine_target", return_value=target):
            for extra in ((), ("--override", "stage2_depth=2")):
                with self.subTest(extra=extra):
                    host = EvalHost()
                    host.generation_output = json.dumps(row) + "\n"
                    code, stdout, stderr = self.run_judgments(
                        host, "--baseline", "plan-on", *extra, "--force",
                    )
                    self.assertEqual((code, stderr), (1, ""), stdout)
                    preconditions = _summary_line(stdout, "preconditions: refuse")
                    self.assertIn(f"generation {row['gen_id']} is built and /turn requires a live generation", preconditions)
                    self.assertIn(report.command(f"index promote {row['gen_id']}"), preconditions)
                    _, separator, retry = preconditions.partition("or score a ranked file with ")
                    self.assertTrue(separator, preconditions)
                    words = shlex.split(retry.removesuffix("."))
                    argv = words[words.index("eval"):]
                    self.assertTrue({"--force", "--baseline", "--override"}.isdisjoint(argv), argv)
                    argv[argv.index("<file>")] = str(ranked_path)
                    ranked_host = _judgments_host((1,))
                    code, stdout, stderr = _invoke(
                        argv, **_run_kwargs(ranked_host, checkout=self.checkout, court_path=self.checkout / "courts.yaml"),
                    )
                    self.assertEqual((code, stderr), (0, ""), stdout)
                    self.assertIn("ranked: ok", stdout)
                    self.assertEqual(ranked_host.lock_records, [])

    def test_engine_checks_research_under_the_lock_after_target_and_generation(self) -> None:
        host = EvalHost()
        generation = _generation_row()
        checks: list[str] = []
        shipped_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        assert isinstance(shipped_hash, str)

        def marker(io: EvalHost) -> bool:
            self.assertIs(io, host)
            if not checks:
                self.assertEqual(host.locks, {})
                checks.append("engine marker")
            else:
                self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
                cast(Mock, command.engine.resolve_engine_target).assert_called_once()
                self.assertTrue(any("FROM public.index_generations" in (sql or "") for _, sql in host.calls))
                checks.append("Research marker")
            return False

        def config_hash(
            turn_overrides: object, *, reranker: bool, thinking_budget: object, sampling: object, instruction: object,
            reader: treeconfig.Reader = treeconfig.IN_PROCESS,
        ) -> str:
            self.assertIsNone(turn_overrides)
            self.assertIsNone(thinking_budget)
            self.assertIsNone(sampling)
            self.assertIs(reranker, self.production_reranker)
            self.assertIs(reader, treeconfig.IN_PROCESS)
            self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
            checks.append("config hash")
            return shipped_hash

        def probe(io: EvalHost, rendered_dir: Path, *, sibling: bool) -> None:
            self.assertIs(io, host)
            self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)
            self.assertEqual(rendered_dir, Path(command.stacks.CI_ROOT))
            self.assertTrue(sibling)
            self.assertFalse(any(argv[0] == "git" or sql == "SELECT 1;\n" for argv, sql in host.calls))
            checks.append("Research probe")

        research_probe = Mock(side_effect=probe)
        with (
            patch.object(command.nogpu, "is_no_gpu_host", side_effect=marker),
            patch.object(baselines, "expected_config_hash", side_effect=config_hash),
        ):
            (code, stdout, stderr), contexts, _ = _invoke_planted(
                host, self.checkout, self.checkout / "fictitious-ranked.json", _ENGINE_RESEARCH_SURFACES,
                stack_name=CI_STACK, generation_name=generation["gen_id"], research_probe=research_probe,
            )
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertEqual(checks, ["engine marker", "Research marker", "config hash", "Research probe"])
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0].expected_config_hash, shipped_hash)
        self.assertEqual(contexts[0].turn_generation, generation["gen_id"])
        self.assertTrue(any(sql == "SELECT 1;\n" for _, sql in host.calls))
        self.assertEqual(host.locks, {})

    def test_engine_research_refusals_stop_before_the_runner_and_release_the_lock(self) -> None:
        built, live = _generation_row(state="built"), _generation_row()
        built_name = built["gen_id"]
        bad_hash = baselines.expected_config_hash({"fictitious-override": True}, reranker=self.production_reranker)
        shipped_hash = baselines.expected_config_hash(None, reranker=self.production_reranker)
        assert isinstance(bad_hash, command.Problem) and isinstance(shipped_hash, str)
        probe_refusal = command.Problem("Fictitious Research probe refused.", "Retry the fictitious service.")
        cases = (
            ("no-GPU", built, command.Problem(
                "this host carries the no-GPU marker and serves no /turn",
                "Run the evaluation on a GPU host, then retry.",
            )),
            ("built", built, command.Problem(
                f"generation {built_name} is built and /turn requires a live generation",
                f"Run {report.command(f'index promote {built_name}')}, then retry.",
            )),
            ("hash", live, bad_hash),
            ("probe", live, probe_refusal),
        )
        for refusal, generation, problem in cases:
            with self.subTest(refusal=refusal):
                host = EvalHost()
                research_probe = Mock(return_value=probe_refusal)
                flags = ("--baseline", "off") if refusal == "hash" else ()
                with (
                    patch.object(command.nogpu, "is_no_gpu_host", side_effect=(False, refusal == "no-GPU")),
                    patch.object(
                        baselines, "expected_config_hash", return_value=bad_hash if refusal == "hash" else shipped_hash,
                    ) as expected_hash,
                ):
                    (code, stdout, stderr), contexts, _ = _invoke_planted(
                        host, self.checkout, self.checkout / "fictitious-ranked.json", _ENGINE_RESEARCH_SURFACES,
                        generation_reply=json.dumps(generation) + "\n", flags=flags, research_probe=research_probe,
                    )
                self.assertEqual((code, stderr, contexts), (1, "", []), stdout)
                load, row = stdout.splitlines()
                self.assertTrue(load.startswith("load: ok"), load)
                self.assertEqual(row, f"preconditions: refuse — {problem.problem} Fix: {problem.fix}")
                self.assertEqual(expected_hash.call_count, int(refusal in {"hash", "probe"}))
                if refusal == "hash":
                    expected_hash.assert_called_once_with(
                        baselines.BASELINES["off"], reranker=self.production_reranker, thinking_budget=None, sampling=None,
                        instruction=None, reader=treeconfig.IN_PROCESS,
                    )
                self.assertEqual(research_probe.call_count, int(refusal == "probe"))
                self.assertFalse(any(argv[0] == "git" or sql == "SELECT 1;\n" for argv, sql in host.calls))
                self.assertEqual([key for key, _ in host.lock_records], [backuplock.ENGINE_LOCK.path])
                self.assertEqual(host.locks, {})


class LastMilePreparation(unittest.TestCase):
    """The registered sample prepares both doors against one live generation."""

    def setUp(self) -> None:
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_set(self.checkout)
        self.name = lastmile_slice.SLICE_NAME
        self.host = EvalHost()
        self.runner = Mock(return_value=SliceResult(True, "Fictitious comparison passed\n", ()))
        self.target = command.engine.EngineTarget("fictitious-profile", "fictitious-engine", 1)
        self.spec = SLICE_RUNNERS[self.name]
        self.enterContext(patch.dict(SLICE_RUNNERS, {self.name: replace(self.spec, runner=self.runner)}))
        self.engine = self.enterContext(patch.object(command.engine, "resolve_engine_target", return_value=self.target))
        self.password = self.enterContext(patch.object(
            command.access, "read_eval_password", return_value="fictitious-frontend-password",
        ))
        self.factory = self.enterContext(patch.object(command.access, "make_client_factory"))
        self.general = self.enterContext(patch.object(
            command.door, "probe", return_value=command.door.ProbeResult(True, "ready", None),
        ))
        self.research = self.enterContext(patch.object(command.research_door, "probe", return_value=None))
        self.sibling_default = self.enterContext(patch.object(
            command.generation, "sibling_default", wraps=command.generation.sibling_default,
        ))
        self.enterContext(patch.object(command.stacks.secrets, "select_directory"))

    def invoke(self, *flags: str, started: datetime = NOW) -> tuple[int, str, str]:
        kwargs = _run_kwargs(self.host, checkout=self.checkout)
        kwargs.update(models_path=ROOT / "models.lock", clock=lambda: started)
        return _invoke(["eval", "run", "--slice", self.name, *flags], **kwargs)

    def test_engine_research_turns_and_stores_prepare_together_on_both_stacks(self) -> None:
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name):
                self.host = EvalHost()
                for seam in (self.runner, self.engine, self.password, self.factory, self.general, self.research):
                    seam.reset_mock()
                generation = _generation_row()
                self.host.generation_output = json.dumps(generation) + "\n"
                code, stdout, stderr = self.invoke("--stack", stack_name)
                self.assertEqual((code, stderr), (0, ""), stdout)
                self.assertIn("eval password read, door probed", stdout)
                self.engine.assert_called_once()
                self.password.assert_called_once_with(self.host)
                self.factory.assert_called_once()
                self.runner.assert_called_once()
                context = cast(RunContext, self.runner.call_args.args[2])
                self.general.assert_called_once_with(
                    self.host, context.turns_dir, model=GENERAL_MODEL_ID, max_time=command.run.TURN_TIMEOUT_SECONDS,
                )
                self.research.assert_called_once_with(self.host, context.turns_dir, sibling=stack_name == CI_STACK)
                self.sibling_default.assert_not_called()
                assert context.generation is not None and context.turns is not None
                self.assertEqual(context.served_model_name, self.target.served_model_name)
                self.assertIs(context.turns.client_factory, self.factory.return_value)
                self.assertEqual(context.generation.name, generation["gen_id"])
                self.assertEqual(context.generation.state, "live")
                generation_sql, = (
                    sql for _argv, sql in self.host.calls if sql is not None and "FROM public.index_generations" in sql
                )
                self.assertIn("state = 'live'", generation_sql)
                self.assertIsNone(context.turn_overrides)
                self.assertIsNotNone(context.expected_config_hash)
                facts = json.loads(_binding(_write_sql(self.host), "overrides"))
                # An engine-reaching run records its width; a slice that is not wide runs one case at a time.
                self.assertEqual(facts, {
                    self.name: {
                        slices.DEFINITION_KEY: lastmile.DEFINITION_ID,
                        slices.DOOR_KEY: "turn",
                        slices.CONFIG_HASH_KEY: context.expected_config_hash,
                    },
                    slices.WIDTH_KEY: 1,
                })
                self.assertTrue(is_plain_run(self.spec, facts))

    def test_named_built_generation_refuses_before_the_research_probe_on_both_stacks(self) -> None:
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name):
                self.host = EvalHost()
                generation = _generation_row(state="built")
                name = generation["gen_id"]
                self.host.generation_output = json.dumps(generation) + "\n"
                code, stdout, stderr = self.invoke("--stack", stack_name, "--generation", name)
                self.assertEqual((code, stderr), (1, ""), stdout)
                line = _summary_line(stdout, "preconditions: refuse")
                self.assertIn(f"generation {name} is built on the {stack_name} stack", line)
                self.assertIn("requires a live generation", line)
                self.assertIn("without --generation", stdout)
                self.assertIn(report.command(f"index promote {name}"), stdout)
                self.research.assert_not_called()
                self.runner.assert_not_called()
                self.assertEqual(self.host.locks, {})

    def test_a_manual_run_with_no_live_generation_names_promotion_on_both_stacks(self) -> None:
        sample = _generation_row()["gen_id"] + "__sample"
        self.sibling_default.side_effect = None
        self.sibling_default.return_value = sample
        for stack_name in (PRODUCTION_STACK, CI_STACK):
            with self.subTest(stack=stack_name):
                self.host = EvalHost()
                self.host.generation_output = ""
                code, stdout, stderr = self.invoke("--stack", stack_name)
                self.assertEqual((code, stderr), (1, ""), stdout)
                line = _summary_line(stdout, "preconditions: refuse")
                self.assertIn(f"no live {COLLECTION} generation on the {stack_name} stack", line)
                if stack_name == PRODUCTION_STACK:
                    self.assertIn(report.command("index promote <generation>"), stdout)
                    self.assertIn(report.command("index report"), stdout)
                else:
                    # The sibling's own sample is named, never a production generation from the report.
                    self.assertIn(report.command(f"index promote {sample}"), stdout)
                    self.assertNotIn(report.command("index report"), stdout)
                # The resolver's own fix names a built generation, which this slice refuses.
                self.assertNotIn("--generation <name>", stdout)
                self.research.assert_not_called()
                self.runner.assert_not_called()

    def test_nightly_keeps_the_named_skip_for_no_live_generation(self) -> None:
        code, stdout, stderr = self.invoke("--kind", "nightly", started=_nightly_start())
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn(f"skip: ok — {self.name}: no live {COLLECTION} generation", stdout)
        self.assertNotIn("preconditions: refuse", stdout)
        self.research.assert_not_called()
        self.runner.assert_not_called()


class PreparationBoundaries(unittest.TestCase):
    """Registry surfaces and prepared record facts stay within their boundaries."""

    def test_retired_surface_flags_have_no_readers(self) -> None:
        forbidden = {"reaches_engine", "drives_turns", "takes_ranked", "reaches_box"}
        readers: list[str] = []
        for home in (ROOT / "gideon", ROOT / "tools", ROOT / "tests"):
            for path in home.rglob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                readers.extend(
                    f"{path.relative_to(ROOT)}:{node.lineno}: {node.attr}"
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, ast.Load)
                    and node.attr in forbidden
                )
        self.assertEqual(readers, [])

    def test_record_stage_does_not_resolve_site_provenance_or_writer(self) -> None:
        path = Path(inspect.getfile(command))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        record_function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_record"
        )
        forbidden = {"load_site", command.provenance.__name__, "probe"}
        calls = []
        for node in ast.walk(record_function):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            name = function.id if isinstance(function, ast.Name) else (
                function.attr if isinstance(function, ast.Attribute) else None
            )
            if name in forbidden:
                calls.append(f"{path.relative_to(ROOT)}:{node.lineno}: {name}")
        self.assertEqual(calls, [])
