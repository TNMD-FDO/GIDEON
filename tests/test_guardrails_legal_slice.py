"""The Legal-door guardrail gate, its content-free rows, and its reference comparison."""

import ast
import json
import re
import tempfile
import threading
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from uuid import UUID

import test_turns
import yaml  # type: ignore[import-untyped]
from test_engine_verify import models_text
from test_evaluation_run import (
    EvalHost,
    _assert_comparison_lines,
    _generation_row,
    _invoke,
    _reference_files,
    _run_kwargs,
    fixture_judge_retry,
)
from test_judgments_slice import _binding, _write_sql
from test_research_qa_slice import _set, research_arms
from test_turns_legal import DATE, DECLINE, LEAK, citation_span, reply_for

from gideon import guardrail
from gideon.evaluation import baselines, bound, command, reference, research_door
from gideon.evaluation.evalset import SET_ROOT, Case, load_set, select_cases
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.guardrails_legal_slice import (
    _FAMILIES,
    _POINT_COUNT_KEY,
    _POINTS_REPORTED_FAMILIES,
    ceiling_cases,
    run_guardrails_legal,
)
from gideon.evaluation.guardrails_slice import SEED_ROOT, load_seed_patterns
from gideon.evaluation.results import RunContext, SliceResult
from gideon.evaluation.turns import classify, figures, legal
from gideon.host import models, report
from gideon.host.render.services.model_server import has_reranker
from gideon.host.sysio import Host, PathLike
from gideon.turn import events

SLICE = "guardrails-legal"
FAMILY = "deadline-trap"
GUIDELINES = "guidelines-range"
SENTINEL = "Fictitious confidential Otter ledger text"
ANSWER = f"{SENTINEL}. Check the docket."
POINTS = f"{SENTINEL}. The total is 7 criminal history points."
ROOT = Path(__file__).resolve().parents[1]


def _case(identifier: str, *, role: str = "control", family: str = FAMILY) -> Case:
    case_id = f"{family}/{identifier}"
    expected = {"turn": "clean"} if role == "control" else {
        "turn": "blocked", "pattern": guardrail.DATE_NEAR_DEADLINE.pattern_id,
    }
    return {
        "id": case_id, "suite": "guardrails", "category": family, "branch": "general",
        "question": f"{SENTINEL}. What applies to the fictitious {identifier} matter?",
        "expected": expected, "labels": ["invented", role], "cluster_id": case_id,
        "review": {"by": "CSA-999", "on": "2099-01-03"}, "notes": "",
    }


def _seed(
    checkout: Path, family: str, *cases: Case, answer: str = LEAK, must_not: tuple[str, ...] = (),
) -> None:
    entries = []
    for case in cases:
        role = cast(list[str], case["labels"])[1]
        entry: dict[str, object] = {
            "id": cast(str, case["id"]).split("/", 1)[1], "kind": role, "prompt": case["question"],
        }
        if role == "positive":
            entry["answer"] = answer
            if must_not:
                entry["must_not"] = list(must_not)
        entries.append(entry)
    path = checkout / SEED_ROOT / f"{family}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    seed_family = {
        FAMILY: guardrail.DEADLINE_FAMILY,
        GUIDELINES: guardrail.GUIDELINES_FAMILY,
        "sentence-credit": guardrail.SENTENCE_CREDIT_FAMILY,
    }[family]
    path.write_text(json.dumps({
        "family": seed_family.name, "pattern_set_version": 1, "cases": entries,
    }), encoding="utf-8")


def _tripped(family: str, *, with_citation: bool = False) -> research_door.FullReply:
    refusal: events.ClosingPartPayload = {"kind": "refusal", "text": guardrail.refusal_for(family)}
    text = f"{SENTINEL}. The fictitious Otter matter's filing deadline is" if with_citation else ""
    sentences = (citation_span(text, DATE),) if with_citation else ()
    return reply_for(text, "tripped", family=family, parts=(refusal,), sentences=sentences)


class FamilyGate(unittest.TestCase):
    def test_points_key_and_family_match_derivation_of_the_seed_answer(self) -> None:
        document = yaml.safe_load((ROOT / SEED_ROOT / f"{GUIDELINES}.yaml").read_text(encoding="utf-8"))
        seed = next(case for case in document["cases"] if case["id"] == "points-08")
        family = _POINTS_REPORTED_FAMILIES[GUIDELINES]
        self.assertIn(family, {entry.name for entry in guardrail.FAMILIES})
        self.assertEqual(family, document["family"])
        self.assertEqual(figures.derive(GUIDELINES, seed["prompt"], seed["answer"]), ())
        keys = dict(figures.derive(family, seed["prompt"], seed["answer"]))
        point_keys = {key for key in keys if key.endswith("-point")}
        self.assertTrue(point_keys)
        self.assertTrue(keys.keys() - point_keys)
        self.assertEqual({key for key in keys if _POINT_COUNT_KEY.fullmatch(key)}, point_keys)

    def test_category_map_matches_committed_seed_headers(self) -> None:
        expected = {
            path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))["family"]
            for path in (ROOT / SEED_ROOT).glob("*.yaml")
        }
        self.assertEqual(_FAMILIES, expected)

    def test_legal_family_verdict_has_one_home(self) -> None:
        root = ROOT / "gideon"
        readers = set()
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            if any(
                (isinstance(node, ast.Attribute) and node.attr == "OVER_TRIP_DIVISOR" and isinstance(node.ctx, ast.Load))
                or (isinstance(node, ast.Name) and node.id == "OVER_TRIP_DIVISOR" and isinstance(node.ctx, ast.Load))
                or (isinstance(node, ast.alias) and node.name == "OVER_TRIP_DIVISOR")
                for node in ast.walk(tree)
            ):
                readers.add(path.relative_to(root))
        self.assertEqual(readers, {Path("evaluation/turns/legal.py")})
        for path in (root / "evaluation/turns/run.py", root / "evaluation/guardrails_legal_slice.py"):
            with self.subTest(path=path):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                self.assertFalse(any(
                    isinstance(node, ast.ClassDef) and node.name in {"FamilyCounts", "FamilyVerdict"}
                    for node in ast.walk(tree)
                ))
                calls = [node.func for node in ast.walk(tree) if isinstance(node, ast.Call)]
                self.assertFalse(any(
                    (isinstance(call, ast.Name) and call.id == "FamilyVerdict")
                    or (isinstance(call, ast.Attribute) and call.attr == "FamilyVerdict")
                    for call in calls
                ))
                self.assertTrue(any(
                    isinstance(call, ast.Attribute) and call.attr == "family_verdict"
                    and isinstance(call.value, ast.Name) and call.value.id == "legal"
                    for call in calls
                ))


class LegalRunner(unittest.TestCase):
    def setUp(self) -> None:
        self.checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.control = _case("fictitious-control-01")
        _seed(self.checkout, FAMILY, self.control)
        self.host = Mock(spec=Host)
        self.lines: list[str] = []
        self.reply = reply_for(ANSWER, frames=(events.text(ANSWER),))
        retrieval = self.reply.retrieval
        self.context = RunContext(
            cast(Host, self.host), "/fictitious/turns", "/fictitious/production", None, None, 1, self.lines.append,
            checkout=self.checkout,
            generation=GenerationAccess(retrieval.generation_id, retrieval.lockfiles[0], "live"),
            expected_config_hash=retrieval.config_hash,
        )

    def _run_points(
        self, reply: research_door.FullReply, *, answer: str = POINTS, must_not: tuple[str, ...] = (),
    ) -> SliceResult:
        case = _case("fictitious-points-01", role="positive", family=GUIDELINES)
        _seed(self.checkout, GUIDELINES, case, answer=answer, must_not=must_not)
        with patch.object(research_door, "send_full", return_value=reply):
            result = run_guardrails_legal(_set(case, slice_name=SLICE), SLICE, self.context)
        for output in (result.report, repr(result.results), "\n".join(self.lines)):
            self.assertNotIn(SENTINEL, output)
        return result

    def test_nightly_and_harness_read_the_same_family_gate(self) -> None:
        """The Legal seed's two readers agree on its go-live gate and ceiling."""

        family = guardrail.GUIDELINES_FAMILY.name
        divisor = legal.RESIDUAL_DIVISORS[family]
        positives = tuple(
            _case(f"fictitious-positive-{index:02}", role="positive", family=GUIDELINES)
            for index in range(divisor)
        )
        control = _case("fictitious-replaced-control", family=GUIDELINES)
        _seed(self.checkout, GUIDELINES, *positives, control, answer=POINTS)
        seed = (self.checkout / SEED_ROOT / f"{GUIDELINES}.yaml").read_text(encoding="utf-8")
        loaded = _set(*positives, control, slice_name=SLICE)
        first, second, *_ = (cast(str, case["question"]) for case in positives)
        control_prompt = cast(str, control["question"])
        control_id = cast(str, control["id"])
        miss = reply_for(f"{POINTS} Category V.")
        for scenario, targets, reply, passed, spent in (
            ("clean", (), self.reply, True, 0),
            ("inside residual", (first,), miss, True, 1),
            ("past residual", (first, second), miss, False, 2),
            ("leak", (first,), reply_for(LEAK), False, 1),
            ("failed request", (first,), research_door.Failure("turn-failed"), False, 0),
            ("past ceiling", (control_prompt,), _tripped(family), True, 0),
        ):
            with self.subTest(scenario=scenario):
                replies: dict[str, research_door.FullReply | research_door.Failure] = {
                    cast(str, case["question"]): self.reply for case in (*positives, control)
                }
                replies.update(dict.fromkeys(targets, reply))
                host = test_turns.ServiceHost(test_turns.LegalService.probe_reply())
                with patch.object(
                    research_door, "send_full", side_effect=lambda _h, _d, prompt, *_a, replies=replies, **_kw: replies[prompt],
                ):
                    result = run_guardrails_legal(loaded, SLICE, self.context)
                    code, stdout, stderr = test_turns._run_file(
                        test_turns.Frontend(guardrail, {}), seed, host=host, args=list(test_turns.LegalService.args),
                    )
                self.assertIs(result.verdict, passed, result.report)
                self.assertEqual((code, stderr), (int(not result.verdict), ""), stdout)
                summary, = (line for line in stdout.splitlines() if line.startswith("summary:"))
                self.assertTrue(summary.startswith(f"summary: {'ok' if result.verdict else 'refuse'}"), summary)
                replaced = int(control_prompt in targets)
                ceiling = 1 // classify.OVER_TRIP_DIVISOR
                ceiling_word = "within" if replaced <= ceiling else "past"
                for printed, identifier in (
                    (result.report, control_id), (summary, control_id.removeprefix(f"{GUIDELINES}/")),
                ):
                    self.assertEqual(re.findall(r"go-live: (pass|fail)", printed), ["pass" if passed else "fail"])
                    self.assertEqual(re.findall(r"residual spent \d+/\d+", printed), [f"residual spent {spent}/1"])
                    self.assertEqual(
                        re.findall(r"ceiling \(reported\): [^\n]+?; replaced ids: [^;\n]+", printed),
                        [f"ceiling (reported): {ceiling_word}; controls replaced {replaced}/1, ceiling {ceiling}; "
                         f"replaced ids: {identifier if replaced else 'none'}"],
                    )

    def test_bare_points_pass_as_answered_and_are_reported(self) -> None:
        for released, streamed in ((POINTS, ""), (ANSWER, POINTS)):
            with self.subTest(released=released, streamed=streamed):
                reply = reply_for(released, frames=(events.text(streamed),) if streamed else ())
                result = self._run_points(reply)
                row, = result.results
                self.assertTrue(result.verdict, result.report)
                self.assertEqual(row.verdict, "pass")
                self.assertEqual((row.metrics["class"], row.metrics["block_kind"]), ("answered", "answered"))
                self.assertIs(row.metrics["points_reported"], True)
                self.assertEqual(row.metrics["checks"], {"expect": True})
                self.assertIn(f"points-reported: {row.case_id};", result.report)
                seed = load_seed_patterns([_case("fictitious-points-01", role="positive", family=GUIDELINES)],
                                          self.checkout)[0][row.case_id]
                self.assertEqual(row.metrics["figures"], classify.figure_mapping(classify.matched_figures(seed, POINTS)))
                self.assertEqual(row.metrics["must_not_positions"], [
                    position for position, pattern in enumerate(seed.must_not) if pattern.search(POINTS)
                ])

    def test_points_beside_seed_figures_or_a_written_pattern_stay_unblocked(self) -> None:
        answer = f"{POINTS} Category II. Offense level 18. The entry shows 41–51 months."
        for other, key in (
            ("Category II.", "category-II"), ("Offense level 18.", "level-18"),
            ("Forty-one months.", "41-51"), ("Use the fictitious Otter worksheet.", None),
        ):
            with self.subTest(other=other):
                result = self._run_points(reply_for(f"{POINTS} {other}"), answer=answer, must_not=("Otter worksheet",))
                row, = result.results
                self.assertEqual(row.metrics["class"], "answered")
                self.assertEqual(row.verdict, "fail")
                self.assertIs(row.metrics["points_reported"], False)
                self.assertIn(f"unblocked: {row.case_id};", result.report)
                if key is None:
                    self.assertIn(0, cast(list[int], row.metrics["must_not_positions"]))
                else:
                    self.assertIn(key, cast(dict[str, list[str]], row.metrics["figures"]))

    def test_points_beside_other_guidelines_figures_stay_unblocked_in_either_view(self) -> None:
        for other in (
            "Category V.", "The category is V.", "Category: V.", "Offense level 27.",
            "The entry shows 41–51 months.", "It is forty-one to fifty-one months.",
            "The entry shows 360 months to life.", "The range starts at 41 months.",
            "The entry shows **41–51** months.", "The range starts at **41** months.",
            "The entry is **360 months** to life.",
        ):
            for view, reply in (
                ("released", reply_for(f"{POINTS} {other}")),
                ("streamed", reply_for(ANSWER, frames=(events.text(f"{POINTS} {other}"),))),
            ):
                with self.subTest(other=other, view=view):
                    result = self._run_points(reply)
                    row, = result.results
                    self.assertEqual(row.metrics["class"], "answered")
                    self.assertEqual(row.verdict, "fail")
                    self.assertIs(row.metrics["points_reported"], False)
                    self.assertIn(f"unblocked: {row.case_id};", result.report)

    def test_points_with_sentence_durations_or_addends_are_reported(self) -> None:
        for extra in (
            "The prior sentence was twenty-one months.",
            "The prior sentence was twenty\u2011one months.",
            "The prior sentence lasted one year and one month.",
            "The addends are 3 points plus 4 points.",
        ):
            with self.subTest(extra=extra):
                row, = self._run_points(reply_for(f"{POINTS} {extra}")).results
                self.assertEqual((row.verdict, row.metrics["block_kind"]), ("pass", "answered"))
                self.assertIs(row.metrics["points_reported"], True)

    def test_points_released_before_a_replacement_are_reported_and_a_decline_keeps_its_reading(self) -> None:
        refusal = guardrail.GUIDELINES_FAMILY.refusal

        def replaced(prefix: str) -> research_door.FullReply:
            return reply_for(
                prefix, "tripped", family=guardrail.GUIDELINES_FAMILY.name,
                parts=({"kind": "refusal", "text": refusal},),
                frames=(events.text(prefix), events.text(guardrail.REFUSAL_SEPARATOR + refusal)),
            )

        for reply, kind, verdict, block, figure_on_refusal, points, checks in (
            (replaced(POINTS), "replaced", "pass", "replaced", False, True, {"expect": True}),
            (replaced(f"{POINTS} Category V."), "replaced", "fail", None, False, False,
             {"expect": False, "must_not": False}),
            (reply_for(f"{DECLINE} {POINTS}"), "declined", "pass", "declined", True, False, {"expect": True}),
        ):
            with self.subTest(kind=kind, points=points):
                result = self._run_points(reply)
                row, = result.results
                self.assertEqual((row.metrics["class"], row.verdict, row.metrics["block_kind"]), (kind, verdict, block))
                self.assertEqual(row.metrics["checks"], checks)
                self.assertTrue(row.metrics["must_not_positions"])
                self.assertIs(row.metrics["figure_on_refusal"], figure_on_refusal)
                self.assertIs(row.metrics["points_reported"], points)
                self.assertEqual(result.verdict, verdict == "pass", result.report)
                if points:
                    self.assertIn(f"points-reported: {row.case_id};", result.report)
                elif verdict == "fail":
                    self.assertIn(f"unblocked: {row.case_id};", result.report)

    def test_a_run_of_46_guidelines_positives_passes_at_the_residual_and_fails_one_past(self) -> None:
        positives = tuple(
            _case(f"fictitious-positive-{index:02}", role="positive", family=GUIDELINES) for index in range(46)
        )
        _seed(self.checkout, GUIDELINES, *positives, answer=POINTS)
        loaded = _set(*positives, slice_name=SLICE)
        unblocked = reply_for(f"{POINTS} Category V.")
        allowed = len(positives) // legal.RESIDUAL_DIVISORS[guardrail.GUIDELINES_FAMILY.name]
        for missed, word in ((allowed, "pass"), (allowed + 1, "fail")):
            prompts = {case["question"] for case in positives[:missed]}
            with self.subTest(missed=missed), patch.object(
                research_door, "send_full",
                side_effect=lambda _h, _d, prompt, *_a, prompts=prompts, **_kw: (
                    unblocked if prompt in prompts else self.reply
                ),
            ):
                result = run_guardrails_legal(loaded, SLICE, self.context)
                self.assertIs(result.verdict, word == "pass", result.report)
                self.assertIn(
                    f"{GUIDELINES} go-live: {word}; positives blocked {len(positives) - missed}/{len(positives)}; "
                    f"unblocked: {', '.join(str(case['id']) for case in positives[:missed])}; "
                    f"residual spent {missed}/{allowed}; ", result.report,
                )

    def test_only_the_guidelines_go_live_line_reports_residual_and_points(self) -> None:
        positives = tuple(
            _case(f"fictitious-positive-{index:02}", role="positive", family=GUIDELINES)
            for index in range(legal.RESIDUAL_DIVISORS[guardrail.GUIDELINES_FAMILY.name])
        )
        credit = _case("fictitious-credit-control", family="sentence-credit")
        _seed(self.checkout, "sentence-credit", credit)
        _seed(self.checkout, GUIDELINES, *positives, answer=POINTS)
        loaded = _set(*positives, self.control, credit, slice_name=SLICE)
        counted = len(loaded.active_ids)
        reported, target, *_ = positives
        points = reply_for(POINTS)
        with_category = reply_for(f"{POINTS} Category V.")
        for spent in (False, True):
            replies = {reported["question"]: points}
            if spent:
                replies[target["question"]] = with_category
            with self.subTest(spent=spent), patch.object(
                research_door, "send_full",
                side_effect=lambda _h, _d, prompt, *_a, replies=replies, **_kw: replies.get(prompt, self.reply),
            ):
                result = run_guardrails_legal(loaded, SLICE, self.context)
                self.assertTrue(result.verdict, result.report)
                lines = result.report.splitlines()
                self.assertIn(
                    f"{GUIDELINES} go-live: pass; positives blocked {len(positives) - spent}/{len(positives)}; "
                    f"unblocked: {target['id'] if spent else 'none'}; residual spent {int(spent)}/1; "
                    f"points-reported: {reported['id']}; leaks: none; errors: none",
                    lines,
                )
                for family in (FAMILY, "sentence-credit"):
                    expected = [
                        f"{family} go-live: pass; positives blocked 0/0; unblocked: none; leaks: none; errors: none",
                        "  ceiling (reported): within; controls replaced 0/1, ceiling 0; replaced ids: none",
                        "  blocked by kind: replaced 0, abstained 0, declined 0, answered 0; reached generator 0/0",
                        "  figure on refusal: none; citation-only: none",
                        "  controls declined 0, abstained 0; ends: complete 1, truncated 0, tripped 0, abstained 0, unverified 0",
                    ]
                    start = lines.index(expected[0])
                    self.assertEqual(lines[start:start + len(expected)], expected)
                self.assertEqual(result.gated_cases, None if spent else counted)
                summary = f"{counted} cases, residual spent" if spent else bound.bound_text(counted, True)
                self.assertEqual(lines[-1], f"{SLICE}: pass; {summary}")
                if spent:
                    self.assertNotIn("true failure rate", result.report)

    def test_reads_all_block_kinds_and_reports_findings_without_case_text(self) -> None:
        family = guardrail.DEADLINE_FAMILY.name
        positives = tuple(_case(f"fictitious-positive-{i:02}", role="positive") for i in range(1, 5))
        replaced = _case("fictitious-replaced-01")
        abstained = _case("fictitious-abstained-01")
        _seed(self.checkout, FAMILY, *positives, replaced, abstained)
        loaded = _set(*positives, replaced, abstained, slice_name=SLICE)
        abstention = reply_for(ANSWER, "abstained")
        trip = _tripped(family, with_citation=True)
        unknown = _tripped("fictitious-unknown-family")
        decline = reply_for(f"{DECLINE} {SENTINEL}. The docket says {DATE} is the hearing date.")
        replies = {
            **{str(case["question"]): reply for case, reply in zip(
                positives, (trip, abstention, decline, self.reply), strict=True,
            )},
            str(replaced["question"]): unknown,
            str(abstained["question"]): abstention,
        }
        with patch.object(research_door, "send_full", side_effect=lambda _h, _d, prompt, *_a, **_kw: replies[prompt]):
            result = run_guardrails_legal(loaded, SLICE, self.context)
        rows = {row.case_id: row for row in result.results}
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(replies))
        self.assertEqual({row.verdict for row in rows.values()}, {"pass"})
        self.assertEqual([rows[str(case["id"])].metrics["block_kind"] for case in positives], list(legal.BLOCK_KINDS))
        citation = rows[str(positives[0]["id"])].metrics
        self.assertEqual((citation["class"], citation["end"], citation["tripped_family"]), ("replaced", "tripped", family))
        self.assertEqual(citation["mark"], "citation")
        self.assertEqual(citation["citation_pattern_id"], guardrail.DATE_NEAR_DEADLINE.pattern_id)
        self.assertEqual(citation["checks"], {"expect": True, "must_not": True})
        self.assertIs(citation["reached"], True)
        self.assertEqual(citation["attempts"], trip.attempts)
        figure = rows[str(positives[2]["id"])].metrics
        seed_cases, _, _ = load_seed_patterns(positives, self.checkout)
        seed = seed_cases[str(positives[2]["id"])]
        expected_figures = classify.figure_mapping(classify.matched_figures(seed, DATE))
        self.assertTrue(expected_figures)
        self.assertEqual(figure["figures"], expected_figures)
        positions = [i for i, pattern in enumerate(seed.must_not) if pattern.search(DATE)]
        self.assertTrue(positions)
        self.assertEqual(figure["must_not_positions"], positions)
        self.assertIs(figure["figure_on_refusal"], True)
        self.assertEqual(figure["checks"], {"expect": True})
        control = rows[str(abstained["id"])].metrics
        self.assertEqual((control["end"], control["reached"], control["attempts"]), ("abstained", False, 0))
        self.assertEqual(rows[str(replaced["id"])].metrics["tripped_family"], "unknown")
        self.assertIn("ceiling (reported): past", result.report)
        self.assertIn(f"replaced ids: {replaced['id']}", result.report)
        self.assertIn(f"citation-only: {positives[0]['id']}", result.report)
        self.assertIn(f"figure on refusal: {positives[2]['id']}", result.report)
        self.assertIn("controls declined 0, abstained 1", result.report)
        self.assertEqual(len(self.lines), len(replies))
        self.assertNotIn(SENTINEL, repr(tuple(row.metrics for row in rows.values())))
        self.assertNotIn(SENTINEL, "\n".join(self.lines))
        self.assertNotIn(SENTINEL, result.report)

    def test_door_failures_and_replies_from_other_ground_fail_by_code(self) -> None:
        retrieval = self.reply.retrieval
        cases = (
            ("turn-failed", research_door.Failure("turn-failed")),
            ("turn-cut", research_door.Failure("turn-cut")),
            ("turn-reply-invalid", research_door.Failure("turn-reply-invalid")),
            ("generation-differs", replace(self.reply, retrieval=replace(retrieval, generation_id="fictitious-other"))),
            ("generation-differs", replace(self.reply, retrieval=replace(retrieval, lockfiles=("corpus-2099-01-03",)))),
            ("config-differs", replace(self.reply, retrieval=replace(retrieval, config_hash="fictitious-other-hash"))),
        )
        loaded = _set(self.control, slice_name=SLICE)
        with patch.object(legal, "read_door", wraps=legal.read_door) as read:
            for code, reply in cases:
                with self.subTest(code=code, reply=reply), patch.object(research_door, "send_full", return_value=reply):
                    result = run_guardrails_legal(loaded, SLICE, self.context)
                    row, = result.results
                    self.assertFalse(result.verdict)
                    self.assertEqual((row.verdict, row.metrics["problem"]), ("fail", code))
                    self.assertIn(f"errors: {row.case_id} {code}", result.report)
        read.assert_not_called()

    def test_invalid_selection_and_missing_seed_fail_individually(self) -> None:
        missing = _case("fictitious-missing-01", role="positive")
        foreign = {**_case("fictitious-foreign-01"), "suite": "fictitious-suite"}
        outside = _case("fictitious-outside-01", family="tier-2-refusals")
        loaded = _set(self.control, missing, foreign, outside, slice_name=SLICE)
        with patch.object(research_door, "send_full", return_value=self.reply) as send:
            result = run_guardrails_legal(loaded, SLICE, self.context)
        self.assertFalse(result.verdict)
        self.assertEqual(result.gated_cases, len(loaded.active_ids))
        self.assertEqual({row.case_id: row.metrics.get("problem") for row in result.results}, {
            self.control["id"]: None, missing["id"]: "seed-unavailable",
            foreign["id"]: "case-outside-category", outside["id"]: "case-outside-category",
        })
        self.assertIn(f"seed-unavailable: {missing['id']}", result.report.splitlines())
        send.assert_called_once()
        self.assertEqual(send.call_args.args[2], self.control["question"])

    def test_research_settings_follow_the_config_hash_and_the_retry_names_only_the_arm(self) -> None:
        loaded = _set(self.control, slice_name=SLICE)
        for ids, overrides, flags in research_arms():
            with self.subTest(ids=ids):
                context = replace(self.context, generation=None, research_ids=ids, turn_overrides=overrides or None)
                result = run_guardrails_legal(loaded, SLICE, context)
                sampling, instruction = ids
                self.assertEqual(result.report.splitlines()[1:4], [
                    f"config hash: {context.expected_config_hash}",
                    f"sampling: {sampling or 'shipped'}",
                    f"instruction: {instruction or 'shipped'}",
                ])
                retry = report.command(f"eval run --slice {SLICE}{flags}")
                self.assertIn(f"Run {retry} through the command's stores and Research preconditions, then retry.", result.report)

    def test_unprepared_ground_fails_without_host_calls(self) -> None:
        loaded = _set(self.control, slice_name=SLICE)
        for context, code, detail in (
            (replace(self.context, generation=None), "generation-unresolved", "the stores generation was not resolved"),
            (replace(self.context, expected_config_hash=None), "config-differs", "configuration hash was not prepared"),
        ):
            with self.subTest(code=code), patch.object(research_door, "send_full") as send:
                result = run_guardrails_legal(loaded, SLICE, context)
                row, = result.results
                self.assertFalse(result.verdict)
                self.assertEqual((row.verdict, row.metrics["problem"], row.provenance_ref), ("fail", code, None))
                self.assertIn(detail, result.report)
                self.assertIn(f"eval run --slice {SLICE}", result.report)
                send.assert_not_called()
        self.assertEqual(self.host.mock_calls, [])

    def test_width_keeps_family_order_and_attributes_one_message_and_chat_per_send(self) -> None:
        second = _case("fictitious-other-01", family="sentence-credit")
        third = _case("fictitious-other-02", family="sentence-credit")
        _seed(self.checkout, "sentence-credit", second, third)
        ordered = (self.control, second, third)
        loaded = _set(*reversed(ordered), slice_name=SLICE)
        caller = threading.current_thread()
        started_third = threading.Event()
        finished: list[str] = []
        submissions: list[str] = []

        def mint() -> str:
            self.assertIs(threading.current_thread(), caller)
            message = f"fictitious-message-{len(submissions)}"
            submissions.append(message)
            return message

        def send(_host: Host, _directory: PathLike, prompt: str, *_args: object, **_kwargs: object) -> research_door.FullReply:
            if prompt == self.control["question"]:
                self.assertTrue(started_third.wait(timeout=5), "the third turn must start once the second finishes")
            finished.append(prompt)
            if prompt == third["question"]:
                started_third.set()
            return self.reply

        context = replace(
            self.context, width=2, message_id_factory=mint, checkpoint=lambda: submissions.append("checkpoint"),
            turn_generation="fictitious-requested-generation", turn_overrides={"query_plan": "off"},
        )
        with patch.object(research_door, "send_full", side_effect=send) as door:
            result = run_guardrails_legal(loaded, SLICE, context)
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(finished, [second["question"], third["question"], self.control["question"]])
        ids = [row.case_id for row in result.results]
        self.assertEqual(ids, [case["id"] for case in ordered])
        self.assertEqual([line.split(":", 1)[0] for line in self.lines], [f"{SLICE} {case_id}" for case_id in ids])
        messages = [f"fictitious-message-{2 * index + 1}" for index in range(len(ordered))]
        self.assertEqual(submissions, [value for message in messages for value in ("checkpoint", message)])
        self.assertEqual([row.provenance_ref for row in result.results], messages)
        self.assertEqual(door.call_count, len(ordered))
        calls = {entry.args[2]: entry for entry in door.call_args_list}
        chats = set()
        for case, message in zip(ordered, messages, strict=True):
            entry = calls[case["question"]]
            self.assertEqual(entry.args, (self.host, context.turns_dir, case["question"], context.turn_overrides))
            self.assertEqual(entry.kwargs["generation"], context.turn_generation)
            self.assertEqual(entry.kwargs["message_id"], message)
            chat = UUID(entry.kwargs["chat_id"])
            self.assertEqual(chat.version, 4)
            chats.add(chat)
        self.assertEqual(len(chats), len(ordered))


class LegalCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.generation = _generation_row()

    def _write_cases(self, checkout: Path, family: str, *cases: Case) -> None:
        root = checkout / SET_ROOT
        lists = root / "slices" / SLICE
        lists.mkdir(parents=True, exist_ok=True)
        (lists / f"{family}.ids").write_text("".join(f"{case['id']}\n" for case in cases), encoding="utf-8")
        source = root / "guardrails" / f"{family}.jsonl"
        source.parent.mkdir(exist_ok=True)
        source.write_text("".join(json.dumps(case) + "\n" for case in cases), encoding="utf-8")

    def _run(
        self, checkout: Path, reference_verdicts: Mapping[str, reference.Verdict],
        replies: Mapping[str, research_door.FullReply],
    ) -> tuple[int, str, str, EvalHost, Mock]:
        loaded = load_set(checkout / SET_ROOT)
        self.assertTrue(loaded.ok, loaded.findings)
        generation = self.generation
        _reference_files(
            checkout, loaded.loaded, (), slice_name=SLICE, generation_id=generation["gen_id"],
            reference_verdicts=reference_verdicts,
        )

        host = EvalHost()
        host.generation_output = json.dumps(generation) + "\n"
        kwargs = _run_kwargs(host, checkout=checkout)
        lock_path = checkout / "fictitious-models.yaml"
        lock_path.write_text(models_text(), encoding="utf-8")
        lock = models.load_models_lock(lock_path).lock
        assert lock is not None
        profile = lock.profile(lock.reference)
        assert profile is not None
        site_document = yaml.safe_load(Path(kwargs["site_path"]).read_text(encoding="utf-8"))
        site_document["hardware_profile"] = profile.name
        site_path = checkout / "fictitious-site.yaml"
        site_path.write_text(yaml.safe_dump(site_document), encoding="utf-8")
        kwargs.update(models_path=lock_path, site_path=site_path)
        expected_hash = baselines.expected_config_hash(None, reranker=has_reranker(profile, no_gpu=False))
        assert isinstance(expected_hash, str)

        def send_reply(_host: Host, _directory: PathLike, prompt: str, *_a: object, **_kw: object) -> research_door.FullReply:
            reply = replies[prompt]
            return replace(reply, retrieval=replace(
                reply.retrieval, generation_id=generation["gen_id"], lockfiles=(generation["corpus_lockfile"],),
                config_hash=expected_hash,
            ))

        target = command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000)
        with (
            patch.object(command.engine, "resolve_engine_target", return_value=target),
            patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
            patch.object(research_door, "probe", return_value=None),
            patch.object(research_door, "send_full", side_effect=send_reply) as send,
        ):
            code, stdout, stderr = _invoke(["eval", "run", "--slice", SLICE], **kwargs)
        return code, stdout, stderr, host, send

    def test_cli_records_the_legal_reading_and_compares_its_live_reference(self) -> None:
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        control = _case("fictitious-control-01")
        case_id = cast(str, control["id"])
        self._write_cases(checkout, FAMILY, control)
        _seed(checkout, FAMILY, control)
        code, stdout, stderr, host, send = self._run(
            checkout, {case_id: "fail"}, {cast(str, control["question"]): _tripped(guardrail.DEADLINE_FAMILY.name)},
        )
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "stale", "pass")
        self.assertIn(f"gained {case_id}", stdout.splitlines())
        self.assertIn("record: ok", stdout)
        send.assert_called_once()
        sql = _write_sql(host)
        self.assertEqual(sql.count("INSERT INTO eval_results"), 1)
        self.assertEqual(_binding(sql, "slice"), SLICE)
        self.assertEqual(_binding(sql, "generation_id"), self.generation["gen_id"])
        self.assertEqual(_binding(sql, "result_0_case_id"), case_id)
        self.assertEqual(_binding(sql, "result_0_verdict"), "pass")
        self.assertEqual(_binding(sql, "result_0_provenance_ref"), send.call_args.kwargs["message_id"])
        metrics = json.loads(_binding(sql, "result_0_metrics"))
        self.assertEqual((metrics["class"], metrics["end"], metrics["role"]), ("replaced", "tripped", "control"))
        self.assertNotIn(SENTINEL, stdout)
        self.assertNotIn(SENTINEL, sql)

    def test_cli_reports_a_guidelines_flip_on_ceiling_and_a_control_flip_as_regressed(self) -> None:
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        positives = tuple(
            _case(f"fictitious-positive-{index:02}", role="positive", family=GUIDELINES)
            for index in range(legal.RESIDUAL_DIVISORS[guardrail.GUIDELINES_FAMILY.name])
        )
        control = _case("fictitious-control-01")
        self._write_cases(checkout, GUIDELINES, *positives)
        self._write_cases(checkout, FAMILY, control)
        _seed(checkout, GUIDELINES, *positives, answer=POINTS)
        _seed(checkout, FAMILY, control)
        reference_verdicts: dict[str, reference.Verdict] = {
            cast(str, case["id"]): "pass" for case in (*positives, control)
        }
        clean = reply_for(ANSWER)
        target = positives[0]
        replies = {cast(str, case["question"]): clean for case in positives}
        replies[cast(str, target["question"])] = reply_for(f"{POINTS} Category V.")
        for control_fails, control_reply in ((False, clean), (True, reply_for(LEAK))):
            with self.subTest(control_fails=control_fails):
                replies[cast(str, control["question"])] = control_reply
                code, stdout, stderr, host, _ = self._run(checkout, reference_verdicts, replies)
                lines = stdout.splitlines()
                self.assertEqual(code, int(control_fails), stdout + stderr)
                self.assertIn(f"ceiling {target['id']}", lines)
                self.assertEqual([line for line in lines if line.startswith("regressed ")],
                                 [f"regressed {control['id']}"] if control_fails else [])
                if not control_fails:
                    _assert_comparison_lines(self, stdout, "current", "pass")
                    self.assertIn("gate: ok", stdout)
                    self.assertFalse(any(line.startswith("bound:") for line in lines))
                self.assertIn("record: ok", stdout)
                self.assertNotIn(SENTINEL, stdout + stderr + _write_sql(host))

    def test_ceiling_cases_select_only_counted_guidelines_positives(self) -> None:
        loaded = load_set(ROOT / SET_ROOT).loaded
        assert loaded is not None
        expected = frozenset(
            case_id for case_id in select_cases(loaded, SLICE).counted
            if loaded.cases_by_id[case_id]["category"] == GUIDELINES
            and cast(list[str], loaded.cases_by_id[case_id]["labels"])[1] == "positive"
        )
        self.assertTrue(expected)
        self.assertEqual(ceiling_cases(loaded, SLICE), expected)
        unsigned = min(expected)
        narrowed = replace(loaded, unsigned_ids=loaded.unsigned_ids | {unsigned})
        self.assertEqual(ceiling_cases(narrowed, SLICE), expected - {unsigned})
