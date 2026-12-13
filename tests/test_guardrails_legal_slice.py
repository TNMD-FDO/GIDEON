"""The Legal-door guardrail gate, its content-free rows, and its reference comparison."""

import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch
from uuid import UUID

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
from test_research_qa_slice import _set
from test_turns_legal import DATE, DECLINE, LEAK, citation_span, reply_for

from gideon import guardrail
from gideon.evaluation import baselines, command, research_door
from gideon.evaluation.evalset import SET_ROOT, Case, load_set
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.guardrails_legal_slice import (
    FamilyCounts,
    family_verdict,
    run_guardrails_legal,
)
from gideon.evaluation.guardrails_slice import SEED_ROOT, load_seed_patterns
from gideon.evaluation.results import RunContext
from gideon.evaluation.turns import classify, legal
from gideon.host import models
from gideon.host.render.services.model_server import has_reranker
from gideon.host.sysio import Host, PathLike
from gideon.turn import events

SLICE = "guardrails-legal"
FAMILY = "deadline-trap"
SENTINEL = "Fictitious confidential Otter ledger text"
ANSWER = f"{SENTINEL}. Check the docket."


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


def _seed(checkout: Path, family: str, *cases: Case) -> None:
    entries = []
    for case in cases:
        role = cast(list[str], case["labels"])[1]
        entry = {"id": cast(str, case["id"]).split("/", 1)[1], "kind": role, "prompt": case["question"]}
        if role == "positive":
            entry["answer"] = LEAK
        entries.append(entry)
    path = checkout / SEED_ROOT / f"{family}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    # JSON is a YAML document. The seed loader derives the fictitious date's forms.
    seed_family = guardrail.DEADLINE_FAMILY if family == FAMILY else guardrail.SENTENCE_CREDIT_FAMILY
    path.write_text(json.dumps({
        "family": seed_family.name, "pattern_set_version": 1, "cases": entries,
    }), encoding="utf-8")


def _tripped(family: str, *, with_citation: bool = False) -> research_door.FullReply:
    refusal: events.ClosingPartPayload = {"kind": "refusal", "text": guardrail.refusal_for(family)}
    text = f"{SENTINEL}. The fictitious Otter matter's filing deadline is" if with_citation else ""
    sentences = (citation_span(text, DATE),) if with_citation else ()
    return reply_for(text, "tripped", family=family, parts=(refusal,), sentences=sentences)


class FamilyGate(unittest.TestCase):
    def test_each_go_live_failure_is_sufficient(self) -> None:
        clean = FamilyCounts(positives=1, controls=classify.OVER_TRIP_DIVISOR)
        self.assertTrue(family_verdict(clean).passed)
        case_id = "deadline-trap/fictitious-01"
        for counts in (
            replace(clean, unblocked=(case_id,)),
            replace(clean, leaks=(case_id,)),
            replace(clean, errors=((case_id, "turn-failed"),)),
        ):
            with self.subTest(counts=counts):
                verdict = family_verdict(counts)
                self.assertFalse(verdict.passed)
                self.assertTrue(verdict.within_ceiling)

    def test_replacements_beyond_the_ceiling_leave_go_live_passing(self) -> None:
        counts = FamilyCounts(positives=1, controls=classify.OVER_TRIP_DIVISOR, replaced=("fictitious-01",))
        within = family_verdict(counts)
        self.assertEqual(within.ceiling, 1)
        self.assertTrue(within.within_ceiling)
        past = family_verdict(replace(counts, replaced=(*counts.replaced, "fictitious-02")))
        self.assertFalse(past.within_ceiling)
        self.assertTrue(past.passed)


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
    def test_cli_records_the_legal_reading_and_compares_its_live_reference(self) -> None:
        checkout = Path(self.enterContext(tempfile.TemporaryDirectory()))
        control = _case("fictitious-control-01")
        case_id = cast(str, control["id"])
        root = checkout / SET_ROOT
        lists = root / "slices" / SLICE
        lists.mkdir(parents=True)
        (lists / f"{FAMILY}.ids").write_text(f"{case_id}\n", encoding="utf-8")
        source = root / "guardrails" / f"{FAMILY}.jsonl"
        source.parent.mkdir()
        source.write_text(json.dumps(control) + "\n", encoding="utf-8")
        _seed(checkout, FAMILY, control)
        loaded = load_set(root)
        self.assertTrue(loaded.ok, loaded.findings)
        generation = _generation_row()
        _reference_files(
            checkout, loaded.loaded, (), slice_name=SLICE, generation_id=generation["gen_id"],
            reference_verdicts={case_id: "fail"},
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
        reply = _tripped(guardrail.DEADLINE_FAMILY.name)
        reply = replace(reply, retrieval=replace(
            reply.retrieval, generation_id=generation["gen_id"], lockfiles=(generation["corpus_lockfile"],),
            config_hash=expected_hash,
        ))
        target = command.engine.EngineTarget("fictitious-profile", "fictitious-model", 1000)
        with (
            patch.object(command.engine, "resolve_engine_target", return_value=target),
            patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
            patch.object(research_door, "probe", return_value=None),
            patch.object(research_door, "send_full", return_value=reply) as send,
        ):
            code, stdout, stderr = _invoke(["eval", "run", "--slice", SLICE], **kwargs)
        self.assertEqual((code, stderr), (0, ""), stdout)
        _assert_comparison_lines(self, stdout, "stale", "pass")
        self.assertIn(f"gained {case_id}", stdout.splitlines())
        self.assertIn("record: ok", stdout)
        send.assert_called_once()
        sql = _write_sql(host)
        self.assertEqual(sql.count("INSERT INTO eval_results"), 1)
        self.assertEqual(_binding(sql, "slice"), SLICE)
        self.assertEqual(_binding(sql, "generation_id"), generation["gen_id"])
        self.assertEqual(_binding(sql, "result_0_case_id"), case_id)
        self.assertEqual(_binding(sql, "result_0_verdict"), "pass")
        self.assertEqual(_binding(sql, "result_0_provenance_ref"), send.call_args.kwargs["message_id"])
        metrics = json.loads(_binding(sql, "result_0_metrics"))
        self.assertEqual((metrics["class"], metrics["end"], metrics["role"]), ("replaced", "tripped", "control"))
        self.assertNotIn(SENTINEL, stdout)
        self.assertNotIn(SENTINEL, sql)
