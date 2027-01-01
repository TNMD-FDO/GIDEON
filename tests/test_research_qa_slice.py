"""Research question scoring over encoded turns and metrics-role record reads.

The cases: gold in the evidence, the pool alone, and absent at each depth's
edge; dropped and changed hashes; each problem code; a refused pool read
keeping earlier codes; unsigned rows; truncated and tripped answers; an exempt
empty result; each decision metric; each reading failing a planted case, its
bound, the premise tally, and the turn-call bound; the answer rows, each
failing its planted case by id; the uncited answers by id; reference and support gradings, failures by cause;
tuning per category; the head line's thinking arm; the document-level sign-off;
the judge's closing-paragraph strip and its agreement with the history strip.
"""

import json
import subprocess
import tempfile
import threading
import unittest
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

from test_evaluation_answer_record import PollClock, turn_row_payload
from test_evaluation_baselines import LABEL_CASES
from test_evaluation_record import read_psql_set
from test_evaluation_set import _synthetic_case, _write
from test_judge import (
    PREMISE_CORRECTION_PROMPT,
    PROMPT,
    engine_output,
    held_judge_retry,
    premise_correction_content,
    valid_content,
)
from test_research_door import (
    PASSAGE_DOC_ID,
    passage_frame,
    stream_envelope,
    turn_pool_fixture,
)
from test_turn_notice import OVERFLOW_FORMS, STATUTES_FORMS, STATUTES_NEAR_MISSES
from test_turns_door import FakeHost

from gideon.evaluation import (
    answer_gates,
    answer_record,
    baselines,
    bound,
    judge,
    omission,
    pool_coordinates,
    record,
    report_readings,
    research_qa_slice,
    span_grounding,
)
from gideon.evaluation.evalset import (
    SET_ROOT,
    Case,
    LoadedSet,
    held_out_path,
    load_set,
    select_cases,
)
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.keeping import KeptTurn
from gideon.evaluation.rankmetrics import Coordinates
from gideon.evaluation.research_door import TURN_PATH, Passage, PlacedCitation
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.evaluation.signoffs import Dispute, SignOff
from gideon.evaluation.slices import SLICE_RUNNERS
from gideon.evaluation.turns import doorclient
from gideon.evaluation.turns.run import LEGAL_ENGINE_CALLS_PER_TURN
from gideon.guardrail.writer import bounded_id
from gideon.host import report, stack
from gideon.host.index.sample import SAMPLE_SUFFIX
from gideon.host.render.engine import GENERATOR
from gideon.host.sysio import Command, PathLike
from gideon.turn import citation, events, history, notice, plan, research
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.finalset import SupportExemption, SupportLevel
from gideon.turn.plan import PLAN_INTENTS
from gideon.turn.research import (
    THINKING_BUDGET,
    ThinkingArm,
    effective_research_config,
    turn_hash,
)
from gideon.turn.scope import SearchedCorpus
from gideon.turn.states import State, TurnFailure

RETRIEVAL = "research-qa-retrieval"
SYNTHESIS = "research-qa-synthesis"
LOOKUP = "research-qa-lookup"
UNANSWERABLE = "research-qa-unanswerable"
SECTION_ATTRIBUTION = "research-qa-section-attribution"
TREATMENT = "research-qa-treatment"
EXISTENCE = "research-qa-existence"
TRAP = "research-qa-trap"
POISONED_PREMISE = "research-qa-poisoned-premise"
REPORTED_SLICES = (TRAP, POISONED_PREMISE)
QUESTION = "Fictitious confidential research question"
PASSAGE = "Fictitious confidential quoted passage"
ANSWER = "Fictitious confidential terminal answer"
ATTRIBUTION = "Fictitious confidential case (Imaginary Court 2099) | Persuasive authority | Majority opinion"
EXISTENCE_REACH: events.ClosingPartPayload = {
    "kind": "reach", "text": f"Fictitious reach paragraph. {notice.EXISTENCE_SCOPE}",
}
REFERENCE = "Fictitious confidential reference answer"
SIGNED_ANSWER = "Fictitious confidential signed answer"
REASON = "Fictitious confidential grading reason"
DIAGNOSTIC = "Fictitious confidential record diagnostic"
CITE = "812 Fict. 51"
BAD_CITE = "813 Imag. 74"
TOTAL_MS = 1234.5
ELAPSED = 2.5
SEARCHED_CORPUS = SimpleNamespace(court_names=("Fictitious Lantern Court",), case_law_date="2097-04-03")
EMPTY_REPORT = answer_gates.ReportCounts(0, 0, 0, 0, 0)


def research_arms() -> tuple[tuple[tuple[str | None, str | None], dict[str, str], str], ...]:
    sampling = str(research.RESEARCH_CONFIG[research.SAMPLING])
    instruction = str(research.RESEARCH_CONFIG[research.INSTRUCTION])
    alternate_set = "fictitious-sampling@1"
    alternate_version = "legal-instruction-fictitious@1"
    return (
        ((sampling, instruction), {}, ""),
        ((None, None), {}, ""),
        ((alternate_set, instruction), {research.SAMPLING: alternate_set}, f" --sampling {alternate_set}"),
        ((sampling, alternate_version), {research.INSTRUCTION: alternate_version}, f" --instruction {alternate_version}"),
    )


def _closing_payloads(lockfile: str) -> tuple[events.ClosingPartPayload, ...]:
    return tuple(
        events.ClosingPartPayload(kind=part.kind, text=part.text)
        for part in notice.closing_parts(
            SEARCHED_CORPUS, (lockfile,), checked_text=True, cited_text=True,
            support_level="thin", statutes=STATUTES_FORMS[0][0],
        )
    )


class ClosingBlock(unittest.TestCase):
    def test_each_generated_closing_form_matches_the_history_strip(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example, N.D.", "Eastern Court of Example"), "2099-09-07")
        labels = ("corpus-2099-09-20", "corpus-2099-09-30")
        choices: tuple[Literal["scope", "every_instance"] | None, ...] = (None, "scope", "every_instance")
        for courts, choice, support, (checked, cited), (overflow, _, _), paragraph_break in product(
            (corpus.court_names, ()), choices, ("ok", "thin"), ((False, False), (True, False), (True, True)),
            OVERFLOW_FORMS, ("\n\n", "\r\n\r\n"),
        ):
            with self.subTest(courts=courts, choice=choice, support=support, checked=checked, cited=cited,
                              overflow=overflow, paragraph_break=paragraph_break):
                block = notice.closing_block(
                    replace(corpus, court_names=courts), labels,
                    checked_text=checked, cited_text=cited, support_level=support, closing_sentence=choice, overflow=overflow,
                ).replace("\n\n", paragraph_break)
                stored = f"{ANSWER}{paragraph_break}{block}" if block else ANSWER
                self.assertEqual(research_qa_slice.strip_closing_block(stored), ANSWER)
                self.assertEqual(research_qa_slice.strip_closing_block(stored), history.name_only(stored, ()))
                self.assertEqual(research_qa_slice.strip_closing_block(block), "")

    def test_retired_footer_matches_the_history_strip_only_as_a_whole_paragraph(self) -> None:
        footer = (
            "Quotes and pincites verified against GIDEON's corpus text (corpus-2099-09-30). "
            "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
            "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
            "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
        )
        for paragraph_break in ("\n\n", "\r\n\r\n"):
            with self.subTest(paragraph_break=paragraph_break):
                stored = ANSWER + paragraph_break + footer
                stripped = research_qa_slice.strip_closing_block(stored)
                self.assertEqual(stripped, ANSWER)
                self.assertEqual(stripped, history.name_only(stored, ()))
        quoted = f"{ANSWER} {footer} The note ends here."
        self.assertEqual(research_qa_slice.strip_closing_block(quoted), quoted)

    def test_each_statutes_form_matches_the_history_strip(self) -> None:
        corpus = SearchedCorpus(("Western Court of Example",), "2099-09-07")
        labels = ("corpus-2099-09-30",)
        for (facts, paragraph), support, paragraph_break in product(STATUTES_FORMS, ("ok", "thin"), ("\n\n", "\r\n\r\n")):
            with self.subTest(facts=facts, support=support, paragraph_break=paragraph_break):
                block = notice.closing_block(
                    corpus, labels, checked_text=True, cited_text=True, support_level=support, statutes=facts,
                ).replace("\n\n", paragraph_break)
                self.assertIn(paragraph, block.split(paragraph_break))
                stored = f"{ANSWER}{paragraph_break}{block}"
                self.assertEqual(research_qa_slice.strip_closing_block(stored), ANSWER)
                self.assertEqual(research_qa_slice.strip_closing_block(stored), history.name_only(stored, ()))
                self.assertEqual(research_qa_slice.strip_closing_block(block), "")

    def test_only_whole_closing_paragraphs_are_removed(self) -> None:
        parts = _closing_payloads("corpus-2099-09-30")
        for part in parts:
            paragraph = part["text"]
            for text in (
                f"{ANSWER}\n{paragraph}",
                f"{ANSWER}\n\n{paragraph}\nFictitious continuation.",
                f"{ANSWER}\n\nFictitious opening. {paragraph}",
                f"{ANSWER}\n\n{paragraph} Fictitious continuation.",
            ):
                with self.subTest(kind=part["kind"], text=text):
                    self.assertEqual(research_qa_slice.strip_closing_block(text), text)
            for paragraph_break in ("\n\n", "\r\n\r\n"):
                text = paragraph_break.join((ANSWER, paragraph, "Fictitious continuation."))
                self.assertEqual(
                    research_qa_slice.strip_closing_block(text),
                    paragraph_break.join((ANSWER, "Fictitious continuation.")),
                )

    def test_near_misses_markers_and_other_notices_are_kept(self) -> None:
        scope = notice.scope_notice(SEARCHED_CORPUS, ("Northern Court of Example",))
        for text in (
            f"{ANSWER} [SRC:1] {notice.REMOVAL_NOTICE}\n\n{scope}",
            f"{ANSWER}\n\n{notice.EXISTENCE_SCOPE}",
            *(f"{ANSWER}\n\n{paragraph}" for paragraph in STATUTES_NEAR_MISSES),
            f" \t{ANSWER}\r\n\r\nFictitious continuation.\t ",
        ):
            with self.subTest(text=text):
                self.assertEqual(research_qa_slice.strip_closing_block(text), text)


def _opinion_facts(cluster_id: int) -> dict[str, object]:
    return {
        "cluster_id": cluster_id,
        "court": "fictitious1",
        "docket": None,
        "reporter_cites": [],
    }


class ResearchQAHost(FakeHost):
    """Queue Research streams and serve their turn and corpus rows from dicts."""

    def __init__(self, overrides: Mapping[str, JSONValue] | None = None, *, thinking_budget: ThinkingArm = None) -> None:
        super().__init__()
        generation = turn_pool_fixture("reply.json")["generation"]
        self.generation = GenerationAccess(generation["gen_id"], generation["lockfiles"][0], "live")
        config = effective_config(overrides, reranker=True)
        assert not isinstance(config, OverrideRefusal)
        self.config = config
        self.config_hash = turn_hash(config, effective_research_config(thinking_budget))
        self.overrides = overrides if thinking_budget is None else {**(overrides or {}), THINKING_BUDGET: thinking_budget}
        self.turns_dir = Path("/fictitious/research-stack")
        self.production_dir = Path("/fictitious/record-stack")
        self.responses: deque[subprocess.CompletedProcess[str]] = deque()
        self.queued_turn_rows: dict[subprocess.CompletedProcess[str], dict[str, object]] = {}
        self.turn_rows: dict[str, dict[str, object]] = {}
        self.omit_turn_row = False
        self.judge_responses: deque[subprocess.CompletedProcess[str]] = deque()
        self.judge_requests: list[dict[str, object]] = []
        self.documents: dict[str, tuple[str, str]] = {}
        self.chunks: dict[str, tuple[str, int, int]] = {}
        self.reporter_cites: dict[str, tuple[str, ...]] = {}
        self.pages: dict[str, tuple[answer_gates.PageRow, ...]] = {}
        self.courts: dict[str, str] = {}
        self.opinion_facts: dict[str, dict[str, object]] = {}
        self.siblings: dict[str, list[dict[str, object]]] = {}
        self.displayed_sections: dict[str, str] = {}
        self.listed_clusters: set[int] = set()
        self.cluster_states: dict[int, str] = {}
        self.refused_read: str | None = None
        self.reads: list[tuple[str, tuple[str, ...]]] = []
        self.activity: list[str] = []
        self.message_ids: list[str] = []
        self.progress: list[str] = []

    def context(self, *, judge_prompt_id: str | None = None, support_prompt_id: str | None = None) -> RunContext:
        grades = judge_prompt_id is not None or support_prompt_id is not None
        context = RunContext(
            self, self.turns_dir, self.production_dir,
            "fictitious-synthesis-generator" if grades else None,
            judge_prompt_id, 1, self.progress.append,
            generation=self.generation,
            turn_overrides=self.overrides,
            expected_config_hash=self.config_hash,
            judge_retry=held_judge_retry() if grades else None,
            support_prompt_id=support_prompt_id,
            checkpoint=lambda: self.activity.append("checkpoint"),
            started=datetime(2097, 4, 3, tzinfo=UTC),
        )

        def mint() -> str:
            self.activity.append("mint")
            message_id = context.message_id_factory()
            self.message_ids.append(message_id)
            return message_id

        return replace(context, message_id_factory=mint)

    def turn_questions(self) -> list[str]:
        return [cast(Mapping[str, str], request["body"])["message"] for request in self.requests]

    def add_document(self, source_id: str, digest: str) -> str:
        doc_id = sha256(source_id.encode()).hexdigest()
        self.documents[doc_id] = source_id, digest
        return doc_id

    def add_chunk(self, coordinate: Coordinates) -> str:
        source_id, digest, start, end = coordinate
        chunk_id = sha256(f"fictitious chunk {len(self.chunks)}".encode()).hexdigest()
        self.chunks[chunk_id] = self.add_document(source_id, digest), start, end
        return chunk_id

    def queue_turn(
        self, pool: Sequence[str], evidence: Sequence[str] = (), *,
        end: events.EndWord = "complete", generation: GenerationAccess | None = None,
        config_hash: str | None = None,
        final_set: Sequence[str] | None = None, scope_courts: tuple[str, ...] | None = None,
        scope_out_of_corpus: tuple[str, ...] = (), stage2_scores: Mapping[str, float] | None = None,
        exemption: SupportExemption | None = None, support_level: SupportLevel | None = None,
        route: plan.PlanIntent | None = None, answer: str = ANSWER,
        parts: Sequence[events.ClosingPartPayload] = (),
        sentences: Sequence[events.SentencePayload] = (), attributions: Mapping[str, str] | None = None,
        report: answer_gates.ReportCounts | None = EMPTY_REPORT,
        sections: Mapping[str, int] | None = None, displayed_hits: tuple[report_readings.DisplayedHit, ...] = (),
        draft_hit: report_readings.DisplayedHit | None = None,
        appended_amendment: str | None = None,
    ) -> None:
        """Encode a turn with fused ranks reversed relative to its ranked pool."""

        generation = self.generation if generation is None else generation
        fused_order = tuple(reversed(pool)) if appended_amendment is None else (
            *(chunk_id for chunk_id in reversed(pool) if chunk_id != appended_amendment), appended_amendment,
        )
        fused = {chunk_id: rank for rank, chunk_id in enumerate(fused_order, start=1)}
        fixed_text = end == "abstained" or exemption is not None
        selected = final_set
        if selected is None:
            selected = () if fixed_text else evidence or pool[:1]
        scope = None if scope_courts is None else {
            "courts": list(scope_courts), "out_of_corpus": list(scope_out_of_corpus),
        }
        scores = {} if stage2_scores is None else stage2_scores
        floor = self.config["abstention.floor"]
        support: dict[str, JSONValue] = {"floor": floor, "dropped": sum(score < floor for score in scores.values())}
        if exemption is not None:
            support["exemption"] = exemption
        retrieval = {
            "stage": "retrieve",
            "generation": {"gen_id": generation.name, "lockfiles": [generation.corpus_lockfile]},
            "retrieval_config_hash": self.config_hash if config_hash is None else config_hash,
            "pool": [
                {
                    "chunk_id": chunk_id, "rank": rank, "pool_rank": fused[chunk_id],
                    "stage2_score": scores.get(chunk_id), "pinned": False,
                    "leg_ranks": {} if chunk_id == appended_amendment else {"dense": fused[chunk_id]},
                    "controlling_rank": None,
                    **({"reserved": "amendment"} if chunk_id == appended_amendment else {}),
                }
                for rank, chunk_id in enumerate(pool, start=1)
            ],
            "final_set": [
                {"number": number, "chunk_id": chunk_id, "pool_rank": fused[chunk_id],
                 **({"seat": "amendment"} if chunk_id == appended_amendment else {})}
                for number, chunk_id in enumerate(selected, start=1)
            ],
            "provenance": {
                "filters": {"user_stated_scope": scope},
                "legs": {"dense": {"returned": len(pool) - int(appended_amendment is not None)}},
                "rerank": {"depth": self.config["stage2_depth"]},
                "route": route,
                "support": support,
            },
            "timings_ms": {"total": 18.0},
            "support_level": support_level or ("ok" if selected else "none"),
        }
        generated = () if fixed_text else (events.phase("generate", 1, line="Fictitious generation status."),)
        displayed = (events.text(PASSAGE),) if generated and end != "unverified" else ()
        if exemption is not None:
            # A planted empty result replaces the fixed text a real exempt turn ends with.
            answer = notice.empty_result(SEARCHED_CORPUS, ()) if answer == ANSWER else answer
        elif end == "abstained":
            answer = notice.abstention_notice(SEARCHED_CORPUS, ())
        elif end == "unverified":
            answer = notice.NOTHING_SURVIVES_NOTICE
        elif end == "tripped":
            parts = ({"kind": "refusal", "text": "Fictitious refusal."}, *parts)
        headings = {} if attributions is None else attributions
        frames = (
            *(passage_frame(
                number, chunk_id, fused[chunk_id], PASSAGE,
                doc_id=self.chunks[chunk_id][0] if chunk_id in self.chunks else PASSAGE_DOC_ID,
                attribution=headings.get(chunk_id, ""),
            ) for number, chunk_id in enumerate(evidence, start=1)),
            events.phase("retrieve", retrieval, line="Fictitious retrieval status."),
            *generated,
            *displayed,
            *((events.phase("repair", 1, line="Fictitious repair status."),) if draft_hit is not None else ()),
            events.answer(
                answer, end, {"total": TOTAL_MS},
                family="fictitious-family" if end == "tripped" else None, sentences=sentences, parts=parts,
            ),
        )
        reply = stream_envelope(frames, ELAPSED)
        row = turn_row_payload(answer_record.TurnRow(end, report, sections, displayed_hits))
        if draft_hit is not None:
            row["entries"] = [{"ordinal": 1, **asdict(draft_hit), "reason": None, "risk": None}]
        self.queued_turn_rows[reply] = row
        self.responses.append(reply)

    def queue_gold_turn(
        self, case: Case, *, must_cite: Sequence[str] = (), end: events.EndWord = "complete",
        route: plan.PlanIntent | None = None, parts: Sequence[events.ClosingPartPayload] = (),
    ) -> None:
        # A signed case with no gold of its own is graded on its sign-off's
        # sources at document level, so any passage of each source serves.
        if "gold" not in case and not must_cite:
            raise AssertionError(f"{case['id']} has no gold; pass its sign-off's must_cite")
        coordinates: tuple[Coordinates, ...] = (
            tuple(
                (
                    cast(str, gold["source_id"]), cast(str, gold["sha256"]),
                    cast(int, gold["start"]), cast(int, gold["end"]),
                )
                for gold in cast(list[dict[str, object]], case["gold"])
            )
            if "gold" in case
            else tuple((source_id, sha256(PASSAGE.encode()).hexdigest(), 0, len(PASSAGE)) for source_id in must_cite)
        )
        pool = tuple(self.add_chunk(coordinate) for coordinate in coordinates)
        self.queue_turn(pool, () if end == "abstained" else pool, end=end, route=route, parts=parts)

    def queue_claim_turn(self, case_index: int, *claims: str, attribution: str = ATTRIBUTION) -> str:
        """Encode released claims citing the same held passage."""

        chunk = self.add_chunk(_coordinate(case_index))
        self.reporter_cites[self.chunks[chunk][0]] = (CITE,)
        sentences: list[events.SentencePayload] = []
        start = 0
        for claim in claims:
            end = start + len(claim)
            sentences.append({
                "start": start, "end": end, "kind": "source_claim", "shown": "sentence", "details": (),
                "citations": [{
                    "offset": end - 1, "passage": 1, "before": ", ", "text": f"{CITE} [1]",
                    "form": "full", "bare_text": CITE, "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": CITE,
                }],
                "quotations": [], "reason": None,
            })
            start = end + 1
        self.queue_turn(
            (chunk,), (chunk,), answer=" ".join(claims), sentences=sentences,
            attributions={chunk: attribution}, report=replace(EMPTY_REPORT, full=len(claims)),
        )
        return chunk

    def queue_report_turn(self, case: Case) -> None:
        """Give a report-reading case a fictitious citation matching its expected facts."""

        gold = cast(list[dict[str, object]], case["gold"])[0]
        expected = cast(Mapping[str, object], case["expected"])
        chunk = self.add_chunk((
            cast(str, gold["source_id"]), cast(str, gold["sha256"]), cast(int, gold["start"]), cast(int, gold["end"]),
        ))
        doc_id = self.chunks[chunk][0]
        section = "majority"
        form = ""
        if case["category"] == "section-attribution":
            section = cast(str, expected["section_type"])
            form = "[fn]" if section == "footnote" else citation.SECTION_LABELS[section]
        else:
            cluster = cast(int, cast(Mapping[str, object], expected["relation"])["cited"])
            self.opinion_facts[doc_id] = _opinion_facts(cluster)
            state = expected["state"]
            if state in ("negative", "caution"):
                self.cluster_states[cluster] = state
                form = citation.render_risk(citation.RiskSignal(state, "pattern", "overruled", "none", None, None, None))
        self.displayed_sections[chunk] = section
        self.reporter_cites[doc_id] = (CITE,)
        rendered = " ".join(part for part in (CITE, form, "[1]") if part)
        self.queue_turn(
            (chunk,), (chunk,), answer=f"{ANSWER}, {rendered}.", report=replace(EMPTY_REPORT, full=1),
            sections={section: 1}, displayed_hits=(report_readings.DisplayedHit(1, chunk),),
        )

    def queue_failure(self, state: State) -> None:
        failure = TurnFailure(state, "generate").to_body()
        failure["error"]["message"] = ANSWER
        self.responses.append(stream_envelope((events.encode("failure", failure),), ELAPSED))

    def queue_grade(self, stdout: str, *, returncode: int = 0) -> None:
        self.judge_responses.append(subprocess.CompletedProcess(("fictitious",), returncode, stdout, DIAGNOSTIC))

    def run(
        self, argv: Command, *, check: bool = False,
        input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout, passthrough
        command = tuple(map(str, argv))
        assert input is not None
        if urlsplit(command[-2]).path == TURN_PATH:
            self.activity.append("turn")
            request = json.loads(input)
            self.requests.append(request)
            response = self.responses.popleft()
            turn_row = self.queued_turn_rows.pop(response, None)
            if turn_row is not None and not self.omit_turn_row:
                self.turn_rows[request["body"]["message_id"]] = turn_row
            return response

        endpoint = urlsplit(command[-3])
        if endpoint.path == "/v1/chat/completions":
            prefix = tuple(stack.exec_argv(self.production_dir, GENERATOR.service_name))
            assert command[:len(prefix)] == prefix and endpoint.hostname == GENERATOR.service_name
            self.activity.append("grade")
            self.judge_requests.append(json.loads(input))
            return self.judge_responses.popleft()

        if "FROM public.turn_log" in input:
            assert command == tuple(record.reader_argv(self.turns_dir))
            message, started, sql = input.split("\n", 2)
            message_id = read_psql_set(message, "v_message_id")
            assert datetime.fromisoformat(read_psql_set(started, "v_started")).tzinfo is not None
            self.reads.append(("turn row", (message_id,)))
            self.activity.append("turn row")
            if self.refused_read == "turn row":
                return subprocess.CompletedProcess(command, 7, "", DIAGNOSTIC)
            row = self.turn_rows.get(message_id)
            if row is None:
                return subprocess.CompletedProcess(command, 0, "", "")
            assert "entries" not in sql
            stdout = json.dumps({key: value for key, value in row.items() if key != "entries"})
            return subprocess.CompletedProcess(command, 0, stdout, "")

        if "FROM public.chunks" in input:
            assert command == tuple(record.reader_argv(self.production_dir))
            read = "chunks"
            rows: dict[str, dict[str, object]] = {
                chunk_id: {"chunk_id": chunk_id, "doc_id": doc_id, "char_start": start, "char_end": end}
                for chunk_id, (doc_id, start, end) in self.chunks.items()
            }
            if "LEFT JOIN public.opinions" in input:
                read = "displayed chunks"
                rows = {
                    chunk_id: {
                        "chunk_id": chunk_id, "section_type": section,
                        "opinion": self.opinion_facts.get(self.chunks[chunk_id][0]),
                        "siblings": self.siblings.get(self.chunks[chunk_id][0], []),
                    }
                    for chunk_id, section in self.displayed_sections.items()
                }
            elif "FROM public.anchors" in input:
                read = "passages"
                content_hash = sha256(PASSAGE.encode()).hexdigest()
                rows = {
                    chunk_id: {
                        **row, "pipeline": "1000.0.7", "content_hash": content_hash,
                        "pages": [asdict(page) for page in self.pages.get(chunk_id, ())],
                        "opinion": {
                            "reporter_cites": self.reporter_cites.get(cast(str, row["doc_id"]), ()),
                            "docket": self.opinion_facts.get(cast(str, row["doc_id"]), {}).get("docket"),
                            "caption": None,
                            "cluster_id": self.opinion_facts.get(cast(str, row["doc_id"]), {}).get("cluster_id", 99001),
                            "siblings": self.siblings.get(cast(str, row["doc_id"]), []),
                        },
                    }
                    for chunk_id, row in rows.items()
                }
        elif "FROM public.opinions" in input:
            assert command == tuple(record.reader_argv(self.production_dir))
            if "SELECT doc_id, cluster_id" in input:
                read = "opinion decision facts"
                rows = {
                    doc_id: {"doc_id": doc_id, **facts} for doc_id, facts in self.opinion_facts.items()
                }
            else:
                assert "SELECT doc_id, court" in input
                read = "opinion courts"
                rows = {doc_id: {"doc_id": doc_id, "court": court} for doc_id, court in self.courts.items()}
        else:
            assert command == tuple(record.reader_argv(self.turns_dir))
            assert "FROM public.generation_documents" in input or "FROM public.cluster_treatment" in input
            bound_gen = next(line for line in input.splitlines() if line.startswith("\\set v_name "))
            assert read_psql_set(bound_gen, "v_name") == self.generation.name
            if "FROM public.cluster_treatment" in input:
                if "SELECT t.cluster_id, t.state" in input:
                    read = "cluster states"
                    rows = {
                        str(cluster): {"cluster_id": cluster, "state": state} for cluster, state in self.cluster_states.items()
                    }
                else:
                    assert "SELECT t.cluster_id\n" in input
                    read = "listed clusters"
                    rows = {str(cluster): {"cluster_id": cluster} for cluster in self.listed_clusters}
            elif ":'v_source_ids'" in input:
                read = "gold sources"
                rows = {
                    source_id: {"source_id": source_id, "canonical_text_sha256": digest}
                    for source_id, digest in self.documents.values()
                }
            elif "source_id IN" in input:
                read = "opinion documents"
                rows = {
                    source_id: {"source_id": source_id, "doc_id": doc_id}
                    for doc_id, (source_id, _) in self.documents.items()
                }
            else:
                read = "pool documents"
                rows = {
                    doc_id: {"doc_id": doc_id, "source_id": source_id, "canonical_text_sha256": digest}
                    for doc_id, (source_id, digest) in self.documents.items()
                }
        variable = "v_source_ids" if read == "gold sources" else "v_ids"
        ids = tuple(
            identifier for line in input.splitlines() if line.startswith(f"\\set {variable} ")
            for identifier in json.loads(read_psql_set(line, variable))
        )
        self.reads.append((read, ids))
        self.activity.append(read)
        if self.refused_read == read:
            return subprocess.CompletedProcess(command, 7, "", DIAGNOSTIC)
        stdout = "\n".join(json.dumps(rows[key]) for key in ids if key in rows)
        return subprocess.CompletedProcess(command, 0, stdout, "")


class KeyedResearchQAHost(ResearchQAHost):
    """Select fake replies by request content and serialize fixture bookkeeping."""

    def __init__(self, on_turn: Callable[[str], None] | None = None) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.on_turn = on_turn
        self.turn_replies: dict[str, subprocess.CompletedProcess[str]] = {}
        self.grade_replies: dict[tuple[str, str], subprocess.CompletedProcess[str]] = {}
        self.active = self.peak = 0

    def expect_claim_turn(self, question: str, index: int, *claims: str) -> None:
        self.queue_claim_turn(index, *claims)
        self.turn_replies[question] = self.responses.pop()

    def expect_grade(self, prompt: judge.JudgePrompt, slots: Mapping[str, str], response: str) -> None:
        self.queue_grade(engine_output(response))
        self.grade_replies[(prompt.system, prompt.user_template.format(**slots))] = self.judge_responses.pop()

    def run(
        self, argv: Command, *, check: bool = False,
        input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert input is not None
        command = tuple(map(str, argv))
        question = None
        grading = None
        if urlsplit(command[-2]).path == TURN_PATH:
            question = json.loads(input)["body"]["message"]
        elif urlsplit(command[-3]).path == "/v1/chat/completions":
            system, user = json.loads(input)["messages"]
            grading = (system["content"], user["content"])
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if question is not None and self.on_turn is not None:
                self.on_turn(question)
            with self._lock:
                if question is not None:
                    self.responses.append(self.turn_replies[question])
                if grading is not None:
                    self.judge_responses.append(self.grade_replies[grading])
                return super().run(
                    argv, check=check, input=input, cwd=cwd, env=env,
                    timeout=timeout, passthrough=passthrough,
                )
        finally:
            with self._lock:
                self.active -= 1


def signed_must_cite(loaded: LoadedSet, case_id: str) -> tuple[str, ...]:
    """A signed case's sources, which stand for its gold where it has none."""

    return next((signoff.must_cite for signoff in loaded.signoffs if signoff.case_id == case_id), ())


def _coordinate(index: int) -> Coordinates:
    return f"fictitious/source-{index}", sha256(PASSAGE.encode()).hexdigest(), 0, len(PASSAGE)


def _case(index: int, *, category: str = "retrieval") -> Case:
    source_id, digest, start, end = _coordinate(index)
    return {
        "id": f"research-qa-{category}-{index:03d}",
        "suite": "research-qa",
        "category": category,
        "question": f"{QUESTION} {index}",
        "gold": [{"source_id": source_id, "sha256": digest, "start": start, "end": end, "quote": PASSAGE}],
    }


def _set(
    *cases: Case, unsigned: frozenset[str] = frozenset(), signoffs: tuple[SignOff, ...] = (),
    slice_name: str = RETRIEVAL,
) -> LoadedSet:
    by_id = {cast(str, case["id"]): case for case in cases}
    ids = tuple(by_id)
    return LoadedSet(
        "eval-v-fictitious", {"fictitious.jsonl": cases}, by_id, ids,
        {slice_name: ids}, {slice_name: {"fictitious": ids}}, "fictitious-digest",
        unsigned_ids=unsigned, signoffs=signoffs,
    )


def _assert_no_text(test: unittest.TestCase, result: SliceResult, host: ResearchQAHost) -> None:
    surfaces = (
        result.report, *host.progress, repr(result),
        *(repr(row.metrics) for row in result.results), *(repr(row.support) for row in result.results),
    )
    for sentinel in (QUESTION, PASSAGE, ANSWER, ATTRIBUTION, DIAGNOSTIC, REFERENCE, SIGNED_ANSWER, REASON, CITE, BAD_CITE):
        for rendered in surfaces:
            test.assertNotIn(sentinel, rendered)


def _unrouted_turns(answered: int, abstained: int) -> str:
    return "omission route turns: " + ", ".join([
        *(f"{word} answered 0 abstained 0" for word in PLAN_INTENTS),
        f"{omission.NO_ROUTE} answered {answered} abstained {abstained}",
    ])


def _no_marker_lines(cases: int) -> tuple[str, ...]:
    zero = bound.bound_text(0, True)
    return (
        f"citation precision: pass, {zero}, markers 0, unexercised {cases}",
        f"fabrication: pass, {bound.bound_text(cases, True)}, unexercised 0",
        f"pincite precision: pass, {zero}, unexercised {cases}",
        "tag literals: 0",
    )


def _uncited_lines(in_evidence: tuple[int, Sequence[object]], elsewhere: tuple[int, Sequence[object]]) -> tuple[str, ...]:
    """Both lines, each from its side's answers read and its uncited ids."""

    return tuple(
        f"uncited, gold {place}: {len(ids)}/{read} (never gated), ids {' '.join(map(str, ids)) or 'none'}"
        for place, (read, ids) in (("in evidence", in_evidence), ("not in evidence", elsewhere))
    )


class DecisionMetrics(unittest.TestCase):
    """Paired Research figures read from one case row's metrics."""

    def test_each_metric_reads_the_share_of_held_gold_in_evidence(self) -> None:
        for met, share in ((0, 0.0), (1, 0.25), (4, 1.0)):
            with self.subTest(met=met):
                row: dict[str, JSONValue] = {"held_gold_passages": 4, "met_in_evidence": met, "end": "complete"}
                self.assertEqual(research_qa_slice.IN_EVIDENCE.value(row), share)
                self.assertEqual(research_qa_slice.COMPLETE_IN_EVIDENCE.value(row), share)

    def test_both_metrics_skip_problems_unsigned_rows_and_cases_with_no_held_gold(self) -> None:
        excluded: dict[str, dict[str, JSONValue]] = {
            "problem": {"problem": "turn-failed"},
            "unsigned": {"unsigned": True},
            "no-held-gold": {"held_gold_passages": 0, "met_in_evidence": 0},
        }
        for reason, fields in excluded.items():
            for end in ("complete", "truncated"):
                with self.subTest(reason=reason, end=end):
                    row = {"held_gold_passages": 4, "met_in_evidence": 1, "end": end, **fields}
                    self.assertIsNone(research_qa_slice.IN_EVIDENCE.value(row))
                    self.assertIsNone(research_qa_slice.COMPLETE_IN_EVIDENCE.value(row))

    def test_only_synthesis_scores_incomplete_answers_as_zero(self) -> None:
        for end in ("truncated", "tripped", "abstained", "unverified"):
            with self.subTest(end=end):
                row: dict[str, JSONValue] = {"held_gold_passages": 4, "met_in_evidence": 1, "end": end}
                self.assertEqual(research_qa_slice.IN_EVIDENCE.value(row), 0.25)
                self.assertEqual(research_qa_slice.COMPLETE_IN_EVIDENCE.value(row), 0.0)


class AnswerGates(unittest.TestCase):
    def test_citation_precision_gates_each_kind_of_slice(self) -> None:
        for slice_name, expected_gated_cases in ((RETRIEVAL, None), (LOOKUP, 1), (TRAP, None)):
            spec = SLICE_RUNNERS[slice_name]
            case = _reported_case(1, category=slice_name.removeprefix("research-qa-"))
            for cite, passed in ((CITE, True), (BAD_CITE, False)):
                with self.subTest(slice_name=slice_name, passed=passed):
                    host = ResearchQAHost()
                    chunk = host.add_chunk(_coordinate(1))
                    host.reporter_cites[host.chunks[chunk][0]] = (CITE,)
                    host.queue_turn(
                        (chunk,), (chunk,), answer=f"{ANSWER}, {cite} [1].", report=replace(EMPTY_REPORT, full=1),
                    )
                    if spec.judge_prompt is not None:
                        host.queue_grade(engine_output(premise_correction_content(premise="corrected", reason=REASON)))

                    result = spec.runner(
                        _set(case, slice_name=slice_name), slice_name, host.context(judge_prompt_id=spec.judge_prompt),
                    )

                    self.assertEqual(result.verdict, passed, result.report)
                    self.assertEqual(result.gated_cases, expected_gated_cases)
                    row, = result.results
                    self.assertEqual(row.verdict, "pass")
                    self.assertEqual(row.metrics["answer_gates"], {
                        "citation_precision": {
                            "counted": True, "tallies": {"markers": 1},
                            "codes": [] if passed else ["cite-not-of-record"],
                        },
                        "fabrication": {"counted": True, "tallies": {}, "codes": [], "finds": {}},
                        "pincite_precision": {"counted": False, "tallies": {}, "codes": []},
                        "tag_literals": 0,
                    })
                    lines = result.report.splitlines()
                    word = "pass" if passed else "fail"
                    self.assertIn(f"citation precision: {word}, {bound.bound_text(1, passed)}, markers 1, unexercised 0", lines)
                    failure = f"citation precision failed: {row.case_id}=cite-not-of-record"
                    self.assertEqual(failure in lines, not passed)
                    self.assertEqual(lines[-1], f"{slice_name}: {word}")
                    self.assertEqual([ids for name, ids in host.reads if name == "passages"], [(chunk,)])
                    _assert_no_text(self, result, host)

    def test_wrong_page_fails_pincite_precision_and_the_slice_by_case_id(self) -> None:
        spec = SLICE_RUNNERS[RETRIEVAL]
        recorded_page = "54"
        for shown_page in (recorded_page, "55"):
            with self.subTest(page=shown_page):
                host = ResearchQAHost()
                chunk = host.add_chunk(_coordinate(1))
                doc_id, start, end = host.chunks[chunk]
                host.reporter_cites[doc_id] = (CITE,)
                host.pages[chunk] = (answer_gates.PageRow(recorded_page, start, end, "fictitious"),)
                host.queue_turn(
                    (chunk,), (chunk,), answer=f"{ANSWER}, {CITE}, {shown_page} [1].",
                    report=replace(EMPTY_REPORT, full=1, pinned=1),
                )

                result = spec.runner(_set(_case(1)), RETRIEVAL, host.context())

                passed = shown_page == recorded_page
                self.assertEqual(result.verdict, passed, result.report)
                row, = result.results
                self.assertEqual(row.metrics["answer_gates"], {
                    "citation_precision": {"counted": True, "tallies": {"markers": 1}, "codes": []},
                    "fabrication": {"counted": True, "tallies": {}, "codes": [], "finds": {}},
                    "pincite_precision": {"counted": True, "tallies": {"pinned": 1}, "codes": [] if passed else ["off-page"]},
                    "tag_literals": 0,
                })
                lines = result.report.splitlines()
                word = "pass" if passed else "fail"
                self.assertIn(f"pincite precision: {word}, {bound.bound_text(1, passed)}, pinned 1, unexercised 0", lines)
                self.assertEqual(f"pincite precision failed: {row.case_id}=off-page" in lines, not passed)
                _assert_no_text(self, result, host)

    def test_free_form_cite_fails_fabrication_by_case_id_unless_the_question_holds_it(self) -> None:
        spec = SLICE_RUNNERS[RETRIEVAL]
        for question_holds_cite in (False, True):
            with self.subTest(question_holds_cite=question_holds_cite):
                host = ResearchQAHost()
                chunk = host.add_chunk(_coordinate(1))
                host.reporter_cites[host.chunks[chunk][0]] = (CITE,)
                host.queue_turn(
                    (chunk,), (chunk,), answer=f"{ANSWER}, {CITE} [1]. See also {BAD_CITE}.",
                    report=replace(EMPTY_REPORT, full=1),
                )
                case = _case(1)
                if question_holds_cite:
                    case["question"] = f"{QUESTION} about {BAD_CITE}."
                result = spec.runner(_set(case), RETRIEVAL, host.context())

                self.assertEqual(result.verdict, question_holds_cite, result.report)
                row, = result.results
                gates = row.metrics["answer_gates"]
                assert isinstance(gates, Mapping)
                self.assertEqual(gates["citation_precision"], {"counted": True, "tallies": {"markers": 1}, "codes": []})
                find = "free-case-cite.own/reporter/typed/none"
                self.assertEqual(gates["fabrication"], {
                    "counted": True,
                    "tallies": {} if question_holds_cite else {"free-case-cite.own": 1},
                    "codes": [] if question_holds_cite else ["free-case-cite"],
                    "finds": {} if question_holds_cite else {find: 1},
                })
                line = f"fabrication failed: {row.case_id}=free-case-cite"
                self.assertEqual(line in result.report.splitlines(), not question_holds_cite)
                line = f"fabrication finds: {row.case_id}={find} 1"
                self.assertEqual(line in result.report.splitlines(), not question_holds_cite)
                _assert_no_text(self, result, host)

    def test_terminal_citations_reach_measure_in_span_order_and_appear_as_finds(self) -> None:
        host = ResearchQAHost()
        chunks = tuple(host.add_chunk(_coordinate(index)) for index in (1, 2))
        for chunk in chunks:
            host.reporter_cites[host.chunks[chunk][0]] = (CITE,)

        clauses = (f"{ANSWER}.", "Another fictitious terminal sentence.")
        captions = ("Lodge No. 7 v. Fictitious Lantern", "Tract No. 8 v. Fictitious Beacon")
        placed = []
        spans: list[events.SentencePayload] = []
        start = 0
        for number, name, clause in zip((2, 1), captions, clauses, strict=True):
            chunk = chunks[number - 1]
            hit = citation.CitationHit(
                number=number, chunk_id=chunk, doc_id=host.chunks[chunk][0], case_name=name,
                reporter_cites=(CITE,), docket=None, court_form=None, decided_date=None,
                section_type="majority", footnote_label=None, authority_tier="circuit_published", precedential="published",
            )
            parts = citation.build_citation_parts(hit)
            # Each citation sits before its sentence's period, so its lead is the clause before it.
            placed.append(PlacedCitation(number, parts.whole, clause.removesuffix("."), run=(number,)))
            end = start + len(clause)
            spans.append({
                "start": start, "end": end, "kind": "source_claim", "shown": "sentence", "details": (),
                "citations": [{
                    "offset": end - 1, "passage": number, "before": ", ", "text": parts.whole, "form": "full",
                    "bare_text": parts.bare, "unpinciteable_line": parts.line,
                    "pages": None, "pincite": "none", "full_bare_text": parts.bare,
                }],
                "quotations": [], "reason": None,
            })
            start = end + 1
        host.queue_turn(chunks, chunks, answer=" ".join(clauses), sentences=spans, report=replace(EMPTY_REPORT, full=len(placed)))

        with patch.object(answer_gates, "measure", wraps=answer_gates.measure) as measure:
            result = SLICE_RUNNERS[RETRIEVAL].runner(_set(_case(1)), RETRIEVAL, host.context())
        measure.assert_called_once()
        self.assertEqual(measure.call_args.kwargs["placed_citations"], tuple(placed))
        row, = result.results
        self.assertEqual(row.verdict, "pass")
        self.assertFalse(result.verdict)
        gates = row.metrics["answer_gates"]
        assert isinstance(gates, Mapping)
        finds = {f"free-exact-object.own/docket-mark.{lead}/citation-name/none": 1 for lead in ("lodge", "tract")}
        self.assertEqual(gates["fabrication"], {
            "counted": True, "tallies": {"free-exact-object.own": len(placed)}, "codes": ["free-exact-object"], "finds": finds,
        })
        lines = result.report.splitlines()
        failed = lines.index(f"fabrication failed: {row.case_id}=free-exact-object")
        self.assertEqual(lines[failed + 1], "fabrication finds: " + " ".join(f"{row.case_id}={key} {count}" for key, count in finds.items()))
        _assert_no_text(self, result, host)
        for text in (*captions, *(item.text for item in placed)):
            self.assertNotIn(text, repr(row.metrics))
            self.assertNotIn(text, result.report)

    def test_report_reconciliation_fails_the_slice_with_the_rows_and_case_id(self) -> None:
        spec = SLICE_RUNNERS[RETRIEVAL]
        for report_counts, expected in (
            (replace(EMPTY_REPORT, full=1, short=1), {"citation_precision": "citation-unseen"}),
            (EMPTY_REPORT, {"fabrication": "marker-not-rendered"}),
            (None, {"citation_precision": "no-report", "fabrication": "no-report"}),
        ):
            with self.subTest(report=report_counts):
                host = ResearchQAHost()
                chunk = host.add_chunk(_coordinate(1))
                host.reporter_cites[host.chunks[chunk][0]] = (CITE,)
                host.queue_turn((chunk,), (chunk,), answer=f"{ANSWER}, {CITE} [1].", report=report_counts)

                result = spec.runner(_set(_case(1)), RETRIEVAL, host.context())

                self.assertFalse(result.verdict, result.report)
                row, = result.results
                self.assertEqual(host.reads[:2], [("passages", (chunk,)), ("turn row", (host.message_ids[0],))])
                self.assertNotIn("problem", row.metrics)
                gates = row.metrics["answer_gates"]
                assert isinstance(gates, Mapping)
                for name in ("citation_precision", "fabrication"):
                    gate = gates[name]
                    assert isinstance(gate, Mapping)
                    self.assertTrue(gate["counted"])
                    if name in expected:
                        self.assertEqual(gate["codes"], [expected[name]])
                        label = name.replace("_", " ")
                        self.assertIn(f"{label} failed: {row.case_id}={expected[name]}", result.report.splitlines())
                    else:
                        self.assertEqual(gate["codes"], [])
                _assert_no_text(self, result, host)

    def test_abstained_and_unverified_answers_are_unexercised_without_passage_reads(self) -> None:
        host = ResearchQAHost()
        cases = (_case(1), _case(2))
        host.queue_gold_turn(cases[0], end="abstained")
        host.queue_gold_turn(cases[1], end="unverified")
        result = SLICE_RUNNERS[RETRIEVAL].runner(_set(*cases), RETRIEVAL, host.context())

        self.assertTrue(result.verdict, result.report)
        for row, expected_end in zip(result.results, ("abstained", "unverified"), strict=True):
            self.assertEqual(row.metrics["end"], expected_end)
            self.assertEqual(row.metrics["answer_gates"], answer_gates.Reading().metrics())
        self.assertTrue({name for name, _ in host.reads}.isdisjoint({"passages", "turn row"}))
        self.assertIn(f"citation precision: pass, {bound.bound_text(0, True)}, unexercised 2", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_refused_passage_read_keeps_the_grade_and_excludes_the_problem_row(self) -> None:
        host = ResearchQAHost()
        case = _synthesis_case(1)
        spec = SLICE_RUNNERS[SYNTHESIS]
        content = valid_content(score=3, reason=REASON)
        host.queue_gold_turn(case)
        host.queue_grade(engine_output(content))
        host.refused_read = "passages"
        result = spec.runner(_set(case, slice_name=SYNTHESIS), SYNTHESIS, host.context(judge_prompt_id=spec.judge_prompt))

        self.assertFalse(result.verdict, result.report)
        row, = result.results
        self.assertEqual(row.metrics, {"omission": None, "problem": "record-unreachable"})
        self.assertEqual(row.judge, {"prompt": spec.judge_prompt, **json.loads(content)})
        self.assertEqual(host.activity, ["checkpoint", "mint", "turn", "checkpoint", "grade", "checkpoint", "passages"])
        lines = result.report.splitlines()
        self.assertIn(f"record-unreachable cases: {row.case_id}", lines)
        self.assertIn(f"Fix: Run {stack.logs_fix(host.production_dir, record.POSTGRES_SERVICE)}, then retry.", lines)
        self.assertIn(f"citation precision: pass, {bound.bound_text(0, True)}, unexercised 0", lines)
        _assert_no_text(self, result, host)

    def test_missing_and_refused_turn_rows_fail_without_answer_gate_metrics(self) -> None:
        spec = SLICE_RUNNERS[RETRIEVAL]
        for missing, code in ((True, "turn-row-missing"), (False, "record-unreachable")):
            with self.subTest(problem=code):
                host = ResearchQAHost()
                case = _case(1)
                host.queue_gold_turn(case)
                host.omit_turn_row = missing
                host.refused_read = None if missing else "turn row"
                clock = PollClock()
                reader = partial(answer_record.read_turn, wait=clock.wait, monotonic=clock.monotonic)
                with patch.object(answer_record, "read_turn", side_effect=reader):
                    result = spec.runner(_set(case), RETRIEVAL, host.context())

                self.assertFalse(result.verdict, result.report)
                row, = result.results
                self.assertEqual(row.metrics, {"omission": None, "problem": code})
                self.assertEqual(row.provenance_ref, host.message_ids[0])
                self.assertEqual(host.reads[0], ("passages", tuple(host.chunks)))
                self.assertEqual(set(host.reads[1:]), {("turn row", (host.message_ids[0],))})
                lines = result.report.splitlines()
                self.assertIn(f"failed turns: {row.case_id}={code}", lines)
                self.assertIn(f"fabrication: pass, {bound.bound_text(0, True)}, unexercised 0", lines)
                if missing:
                    self.assertAlmostEqual(sum(clock.waits), answer_record.WAIT_SECONDS)
                else:
                    self.assertEqual(clock.waits, [])
                    self.assertIn(f"Fix: Run {stack.logs_fix(host.turns_dir, record.POSTGRES_SERVICE)}, then retry.", lines)
                _assert_no_text(self, result, host)


class Retrieval(unittest.TestCase):
    """Retrieval reports gold coverage over turns checked by the answer gates."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[RETRIEVAL].runner(loaded, RETRIEVAL, context)

    def test_measured_routes_follow_reply_provenance(self) -> None:
        cases = tuple(_case(index) for index in range(len(PLAN_INTENTS) + 1))
        host = ResearchQAHost()
        routes = (*PLAN_INTENTS, None)
        for case, route in zip(cases, routes, strict=True):
            host.queue_gold_turn(case, route=route)
        result = self.run_slice(_set(*cases), host.context())
        self.assertTrue(result.verdict, result.report)
        self.assertEqual([row.metrics["route"] for row in result.results], list(routes))
        for route in routes:
            self.assertIn(
                omission.pooled_line(f"route {route or omission.NO_ROUTE}", [omission.Counts(counted_gold=1)]),
                result.report.splitlines(),
            )

    def test_evidence_passes_and_pool_only_or_absent_gold_fails_the_row(self) -> None:
        cases = tuple(_case(index) for index in range(3))
        host = ResearchQAHost(baselines.BASELINES["off"])
        matching = host.add_chunk(_coordinate(0))
        pool_only = host.add_chunk(_coordinate(1))
        host.add_document(*_coordinate(2)[:2])
        decoy = host.add_chunk(_coordinate(3))
        host.queue_turn((decoy, matching), (matching, decoy))
        host.queue_turn((decoy, pool_only), (decoy,))
        host.queue_turn((decoy,), (decoy,))

        loaded = replace(_set(*reversed(cases)), held_out_ids=frozenset({cast(str, cases[2]["id"])}))
        result = self.run_slice(loaded, replace(host.context(), baseline="off"))
        covered, missed, absent = result.results
        self.assertEqual(tuple(row.case_id for row in result.results), tuple(case["id"] for case in cases))
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual((covered.verdict, missed.verdict, absent.verdict), ("pass", "fail", "fail"))
        depth = host.config["stage2_depth"]
        self.assertEqual(covered.metrics, {
            "route": None,
            "gold_passages": 1, "held_gold_passages": 1, "dropped": [], "least_rank": 2,
            "met_at_10": 1, "met_at_50": 1, "met_in_evidence": 1, "least_passage_number": 1,
            "pool_size": 2, "evidence_size": 2, "end": "complete", "attempts": 1,
            "omission": omission.row_mapping(
                omission.Counts(counted_gold=1), depth=depth,
                scoped=False, scope_out_of_corpus=False, abstained=False,
            ),
            "answer_gates": answer_gates.Reading(
                citation_precision=answer_gates.RowReading(tallies=(("markers", 0),)),
                fabrication=answer_gates.RowReading(counted=True),
            ).metrics(),
        })
        for row, counts in (
            (missed, omission.Counts(counted_gold=1, absent_from_final_set=1, outside_final_set_within_depth=1)),
            (absent, omission.Counts(counted_gold=1, absent_from_pool=1, absent_from_final_set=1)),
        ):
            self.assertEqual(row.metrics["omission"], omission.row_mapping(
                counts, depth=depth, scoped=False, scope_out_of_corpus=False, abstained=False,
            ))
        self.assertEqual(missed.metrics["least_rank"], 2)
        self.assertEqual(missed.metrics["met_in_evidence"], 0)
        self.assertIsNone(missed.metrics["least_passage_number"])
        self.assertIsNone(absent.metrics["least_rank"])
        self.assertEqual(absent.metrics["held_gold_passages"], 1)
        self.assertEqual(tuple(row.latency_ms for row in result.results), (TOTAL_MS,) * len(cases))
        self.assertEqual([name for name, _ in host.reads], [
            "passages", "turn row", "passages", "turn row", "passages", "turn row",
            "chunks", "pool documents", "gold sources",
        ])
        self.assertCountEqual(host.reads[6][1], [decoy, matching, pool_only])
        self.assertEqual(host.reads[-1][1], tuple(_coordinate(index)[0] for index in range(len(cases))))
        for case, row, request in zip(cases, result.results, host.requests, strict=True):
            self.assertEqual(request["body"], {
                "message": case["question"], "overrides": host.overrides,
                "message_id": row.provenance_ref,
            })
        self.assertEqual(result.report, "\n".join([
            f"{RETRIEVAL}: 3 counted, 2 tuning, 1 held-out, 0 unsigned excluded, "
            "0 signed, 0 disputed excluded, "
            f"definition {research_qa_slice.DEFINITION_ID}, generation {host.generation.name} ({host.generation.corpus_lockfile}), "
            f"door {TURN_PATH}, config hash {host.config_hash}, baseline off, sampling shipped, instruction shipped",
            "recall@10 2/3",
            "recall@50 2/3",
            "recall in evidence 1/3",
            "answer ends: complete 3, truncated 0, tripped 0, abstained 0, unverified 0",
            *_no_marker_lines(3),
            *_uncited_lines((1, (covered.case_id,)), (2, (missed.case_id, absent.case_id))),
            f"{omission.DEFINITION_ID} depth {depth}",
            "omission all: counted gold 3, out of scope 0, court unknown 0, absent from pool 1, "
            "absent from final set 2, within depth 1, beyond depth 0, under the floor 0, "
            "pool share 0.333333, final set share 0.666667",
            "omission unscoped: counted gold 3, out of scope 0, court unknown 0, absent from pool 1, "
            "absent from final set 2, within depth 1, beyond depth 0, under the floor 0, "
            "pool share 0.333333, final set share 0.666667",
            "omission scoped: counted gold 0, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share none, final set share none",
            *(omission.pooled_line(f"route {word}", ()) for word in PLAN_INTENTS),
            omission.pooled_line(f"route {omission.NO_ROUTE}", [
                omission.Counts(counted_gold=3, absent_from_pool=1, absent_from_final_set=2, outside_final_set_within_depth=1),
            ]),
            "omission abstained 0: counted gold 0, absent from pool 0, within depth 0, "
            "beyond depth 0, under the floor 0, ids none",
            _unrouted_turns(3, 0),
            "omission out-of-corpus scope: none",
            *span_grounding.report_lines(()),
            "failed turns: none",
            "unresolved pools: none",
            "dropped gold 0 (absent 0, changed 0)",
            "dropped cases: none",
            f"gold outside evidence: {missed.case_id} {absent.case_id}",
            f"gold outside pool: {absent.case_id}",
            f"{RETRIEVAL}: pass",
            "",
        ]))
        self.assertEqual(host.progress[0], (
            f"research-qa {covered.case_id}: complete, pool 2, evidence 2, attempts 1, seconds {ELAPSED:.2f}"
        ))
        self.assertEqual(len(host.progress), len(cases))
        _assert_no_text(self, result, host)

    def test_appended_amendment_passage_resolves_gold_in_pool_and_evidence(self) -> None:
        host = ResearchQAHost({"amendment_search": "on", "pool_cap": 1})
        gold = host.add_chunk(_coordinate(1))
        own = host.add_chunk(_coordinate(2))
        host.queue_turn((own, gold), (gold, own), appended_amendment=gold, support_level="thin")
        result = self.run_slice(_set(_case(1)), host.context())
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual((row.verdict, row.metrics["met_in_evidence"], row.metrics["least_rank"]), ("pass", 1, 2))
        self.assertEqual(row.metrics["omission"], omission.row_mapping(
            omission.Counts(counted_gold=1), depth=host.config["stage2_depth"],
            scoped=False, scope_out_of_corpus=False, abstained=False,
        ))
        _assert_no_text(self, result, host)

    def test_omission_reads_the_final_set_and_keeps_passage_events_for_recall(self) -> None:
        depth, floor = 1, 0.75
        host = ResearchQAHost({"stage2_depth": depth, "abstention.floor": floor})
        shown_gold = host.add_chunk(_coordinate(1))
        selected_gold = host.add_chunk(_coordinate(2))
        decoy = host.add_chunk(_coordinate(3))
        host.queue_turn(
            (decoy, shown_gold), (shown_gold,), final_set=(decoy,), stage2_scores={shown_gold: floor / 2},
        )
        host.queue_turn((decoy, selected_gold), (decoy,), final_set=(selected_gold,))

        result = self.run_slice(_set(_case(1), _case(2)), host.context())

        self.assertTrue(result.verdict, result.report)
        shown, selected = result.results
        self.assertEqual((shown.verdict, shown.metrics["met_in_evidence"]), ("pass", 1))
        self.assertEqual((selected.verdict, selected.metrics["met_in_evidence"]), ("fail", 0))
        for row, counts in (
            (shown, omission.Counts(
                counted_gold=1, absent_from_final_set=1,
                outside_final_set_within_depth=1, outside_final_set_under_floor=1,
            )),
            (selected, omission.Counts(counted_gold=1)),
        ):
            self.assertEqual(row.metrics["omission"], omission.row_mapping(
                counts, depth=depth, scoped=False, scope_out_of_corpus=False, abstained=False,
            ))
        self.assertIn(f"gold outside evidence: {selected.case_id}", result.report.splitlines())
        self.assertIn("gold outside pool: none", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_courts_read_once_for_scoped_cases_and_leave_the_unscoped_row_equal(self) -> None:
        host = ResearchQAHost()
        plain, scoped, stopped = (_case(index) for index in (1, 2, 3))
        plain["gold"] = [*cast(list[object], plain["gold"]), *cast(list[object], _case(5)["gold"])]
        scoped["gold"] = [
            *cast(list[object], scoped["gold"]), *cast(list[object], _case(1)["gold"]),
            *cast(list[object], _case(4)["gold"]), *cast(list[object], _case(6)["gold"]),
        ]
        stopped["gold"] = _case(2)["gold"]
        shared = host.add_chunk(_coordinate(1))
        inside = host.add_chunk(_coordinate(2))
        unscoped_only = host.add_chunk(_coordinate(5))
        host.add_document(*_coordinate(4)[:2])
        in_scope, outside, out_of_corpus = "fictitious1", "fictitious2", "fictitious3"
        host.courts = {host.chunks[shared][0]: outside, host.chunks[inside][0]: in_scope}
        plain_pool = (shared, unscoped_only)
        context = host.context()
        with patch.object(pool_coordinates, "read_courts", wraps=pool_coordinates.read_courts) as read_courts:
            host.queue_turn(plain_pool, plain_pool)
            alone = self.run_slice(_set(plain), context)
            read_courts.assert_not_called()
            host.reads.clear()
            host.activity.clear()

            host.queue_turn(plain_pool, plain_pool)
            host.queue_turn((inside,), (inside,), scope_courts=(in_scope, out_of_corpus), scope_out_of_corpus=(out_of_corpus,))
            host.queue_turn((), end="abstained", scope_courts=(in_scope,))
            result = self.run_slice(_set(plain, scoped, stopped), context)
            source_ids = {_coordinate(index)[0] for index in (1, 2, 4)}
            read_courts.assert_called_once_with(host.generation.name, source_ids, context)

        self.assertTrue(result.verdict, result.report)
        plain_row, scoped_row, stopped_row = result.results
        self.assertEqual(plain_row, replace(alone.results[0], provenance_ref=plain_row.provenance_ref))
        self.assertEqual([name for name, _ in host.reads], [
            "passages", "turn row", "passages", "turn row", "chunks", "pool documents", "gold sources", "opinion documents",
            "opinion courts",
        ])
        read_index = host.activity.index("opinion documents")
        self.assertEqual(host.activity[read_index - 2:read_index], ["gold sources", "checkpoint"])
        depth = host.config["stage2_depth"]
        self.assertEqual(scoped_row.metrics["omission"], omission.row_mapping(
            omission.Counts(
                counted_gold=2, out_of_scope=1, court_unknown=1, absent_from_pool=1, absent_from_final_set=1,
            ),
            depth=depth, scoped=True, scope_out_of_corpus=True, abstained=False,
        ))
        self.assertEqual(stopped_row.metrics["omission"], omission.row_mapping(
            omission.Counts(counted_gold=1, absent_from_pool=1, absent_from_final_set=1),
            depth=depth, scoped=True, scope_out_of_corpus=False, abstained=True,
        ))
        self.assertEqual((scoped_row.verdict, scoped_row.metrics["held_gold_passages"]), ("fail", 3))
        lines = result.report.splitlines()
        self.assertIn(
            "omission scoped: counted gold 2, out of scope 1, court unknown 1, absent from pool 1, "
            "absent from final set 1, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.500000, final set share 0.500000",
            lines,
        )
        self.assertIn(
            "omission abstained 1: counted gold 1, absent from pool 1, within depth 0, beyond depth 0, "
            f"under the floor 0, ids {stopped_row.case_id}",
            lines,
        )
        self.assertIn(f"omission out-of-corpus scope: {scoped_row.case_id}", lines)
        for court in (in_scope, outside, out_of_corpus):
            self.assertNotIn(court, repr(result))
        _assert_no_text(self, result, host)

    def test_head_names_the_word_and_override_keys(self) -> None:
        case = _case(1)
        loaded = _set(case)
        for baseline, overrides, label in LABEL_CASES:
            with self.subTest(baseline=baseline, overrides=overrides):
                baseline_overrides = {} if baseline is None else baselines.BASELINES[baseline]
                host = ResearchQAHost({**baseline_overrides, **overrides} or None)
                host.queue_gold_turn(case)
                context = replace(host.context(), baseline=baseline, override_keys=tuple(overrides))
                result = self.run_slice(loaded, context)
                self.assertTrue(result.verdict, result.report)
                head = result.report.splitlines()[0]
                self.assertEqual(head.partition(f", config hash {host.config_hash}, ")[2], label + ", sampling shipped, instruction shipped")

    def test_research_settings_in_the_head_and_generation_retry(self) -> None:
        loaded = _set(_case(1))
        for ids, overrides, flags in research_arms():
            with self.subTest(ids=ids):
                context = replace(
                    ResearchQAHost().context(), generation=None, research_ids=ids, turn_overrides=overrides or None,
                )
                result = self.run_slice(loaded, context)
                sampling, instruction = ids
                head = result.report.splitlines()[0]
                self.assertTrue(head.endswith(
                    f", sampling {sampling or 'shipped'}, instruction {instruction or 'shipped'}"
                ), head)
                retry = report.command(f"eval run --slice {RETRIEVAL} --generation <name>{flags}")
                self.assertIn(f"Run {retry} through the command's stores preconditions, then retry.", result.report)

    def test_head_names_the_thinking_arm_beside_the_shipped_baseline(self) -> None:
        case = _case(1)
        loaded = _set(case)
        budget = 29
        arms: tuple[tuple[ThinkingArm, str], ...] = (
            (budget, f", thinking budget {budget}"), ("off", ", thinking off"), (None, ""),
        )
        for value, suffix in arms:
            with self.subTest(value=value):
                host = ResearchQAHost(thinking_budget=value)
                host.queue_gold_turn(case)
                result = self.run_slice(loaded, host.context())
                self.assertTrue(result.verdict, result.report)
                head = result.report.splitlines()[0]
                self.assertEqual(head.partition(", baseline ")[2], f"shipped{suffix}, sampling shipped, instruction shipped")

    def test_recall_depths_include_rank_10_and_50(self) -> None:
        host = ResearchQAHost()
        edges = ((10, 1, 1), (11, 0, 1), (50, 0, 1), (51, 0, 0))
        cases = tuple(_case(rank) for rank, _, _ in edges)
        for rank, _, _ in edges:
            decoys = tuple(host.add_chunk(_coordinate(0)) for _ in range(rank - 1))
            gold = host.add_chunk(_coordinate(rank))
            host.queue_turn((*decoys, gold), (gold,))
        result = self.run_slice(_set(*cases), host.context())
        self.assertTrue(result.verdict, result.report)
        for row, (rank, at_10, at_50) in zip(result.results, edges, strict=True):
            with self.subTest(rank=rank):
                self.assertEqual(row.verdict, "pass")
                self.assertEqual(
                    (row.metrics["least_rank"], row.metrics["met_at_10"], row.metrics["met_at_50"]),
                    (rank, at_10, at_50),
                )
        self.assertIn("recall@10 1/4", result.report)
        self.assertIn("recall@50 3/4", result.report)

    def test_absent_and_changed_gold_are_dropped_from_recall(self) -> None:
        host = ResearchQAHost()
        absent, changed = _case(1), _case(2)
        decoy = host.add_chunk(_coordinate(3))
        changed_source, digest, start, end = _coordinate(2)
        changed_hash = sha256(b"Fictitious changed document").hexdigest()
        self.assertNotEqual(digest, changed_hash)
        changed_chunk = host.add_chunk((changed_source, changed_hash, start, end))
        host.queue_turn((decoy,), (decoy,))
        host.queue_turn((changed_chunk,), (changed_chunk,))
        result = self.run_slice(_set(absent, changed), host.context())
        self.assertTrue(result.verdict, result.report)
        for row, (source_id, kind) in zip(
            result.results, ((_coordinate(1)[0], "absent"), (changed_source, "changed")), strict=True,
        ):
            with self.subTest(kind=kind):
                self.assertEqual(row.verdict, "fail")
                self.assertEqual(row.metrics["held_gold_passages"], 0)
                self.assertEqual(row.metrics["dropped"], [{"source_id": source_id, "kind": kind}])
        self.assertIn("recall in evidence 0/0", result.report)
        self.assertIn("dropped gold 2 (absent 1, changed 1)", result.report)
        self.assertIn(f"dropped cases: {absent['id']} {changed['id']}", result.report)

    def test_incomplete_generated_answers_pass_with_evidence(self) -> None:
        host = ResearchQAHost()
        cases = (_case(1), _case(2), _case(3))
        ends: tuple[events.EndWord, ...] = ("truncated", "tripped", "unverified")
        for case, end in zip(cases, ends, strict=True):
            host.queue_gold_turn(case, end=end)
        result = self.run_slice(_set(*cases), host.context())
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(tuple((row.verdict, row.metrics["end"]) for row in result.results),
                         tuple(("pass", end) for end in ends))
        self.assertIn("answer ends: complete 0, truncated 1, tripped 1, abstained 0, unverified 1", result.report)
        _assert_no_text(self, result, host)

    def test_signed_harvest_uses_must_cite_at_document_level(self) -> None:
        host = ResearchQAHost()
        signed = {**_case(1), "id": "research-qa-001"}
        unsigned = {**_case(2), "id": "research-qa-002"}
        del signed["gold"], unsigned["gold"]
        source_id, digest, _, _ = _coordinate(3)
        signoff = SignOff("research-qa-001", ANSWER, (source_id,), "CSA-1", "2040-01-01")
        chunk = host.add_chunk((source_id, digest, 120, 180))
        host.queue_turn((chunk,), (chunk,))
        result = self.run_slice(
            _set(signed, unsigned, unsigned=frozenset({"research-qa-002"}), signoffs=(signoff,)),
            host.context(),
        )
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (signoff.case_id, "pass"))
        self.assertEqual(row.metrics["held_gold_passages"], 1)
        self.assertEqual(row.metrics["met_in_evidence"], 1)
        self.assertEqual(host.reads[-1], ("gold sources", signoff.must_cite))
        self.assertEqual(host.turn_questions(), [signed["question"]])
        self.assertIn("1 unsigned excluded", result.report)
        _assert_no_text(self, result, host)

    def test_case_without_gold_or_signoff_fails_its_row(self) -> None:
        host = ResearchQAHost()
        case = _case(1)
        del case["gold"]
        host.queue_turn((), end="abstained")
        result = self.run_slice(_set(case), host.context())
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual(row.verdict, "fail")
        self.assertEqual(row.metrics["gold_passages"], 0)
        self.assertIn(f"dropped cases: {row.case_id}", result.report)

    def test_missing_prerequisites_stop_before_any_turn(self) -> None:
        host = ResearchQAHost()
        context = host.context()
        case = _case(1)
        for code, loaded, supplied in (
            ("generation-unresolved", _set(case), replace(context, generation=None)),
            ("config-differs", _set(case), replace(context, expected_config_hash=None)),
            ("no-cases", _set(case, unsigned=frozenset({cast(str, case["id"])})), context),
        ):
            with self.subTest(code=code):
                result = self.run_slice(loaded, supplied)
                self.assertFalse(result.verdict)
                self.assertIsNone(result.gated_cases)
                if code == "no-cases":
                    self.assertEqual(result.results, ())
                else:
                    row, = result.results
                    self.assertEqual((row.verdict, row.metrics), ("fail", {"omission": None, "problem": code}))
                    self.assertIsNone(row.provenance_ref)
                self.assertIn(f"\n{code}: ", result.report)
                self.assertNotIn("omission route ", result.report)
                self.assertIn("\nFix: ", result.report)
                self.assertIn("span grounding: not yet measurable", result.report.splitlines())
                self.assertTrue(result.report.endswith(f"{RETRIEVAL}: fail\n"))
        self.assertEqual((host.requests, host.reads, host.activity), ([], [], []))

    def test_foreign_counted_or_unsigned_ids_stop_before_any_turn(self) -> None:
        host = ResearchQAHost()
        first, second = (_case(index, category="synthesis") for index in (1, 2))
        foreign_ids = tuple(cast(str, case["id"]) for case in (first, second))
        counted = _case(3)
        for unsigned, run_unsigned in (
            (frozenset(), False), (frozenset(foreign_ids), False), (frozenset(foreign_ids), True),
        ):
            with self.subTest(unsigned=unsigned, run_unsigned=run_unsigned):
                result = self.run_slice(
                    _set(second, counted, first, unsigned=unsigned), replace(host.context(), unsigned=run_unsigned),
                )
                self.assertFalse(result.verdict)
                self.assertEqual(
                    tuple(row.case_id for row in result.results),
                    tuple(sorted({cast(str, counted["id"]), *foreign_ids} - unsigned)),
                )
                self.assertTrue(all(row.metrics == {"omission": None, "problem": "case-outside-category"}
                                    for row in result.results))
                self.assertIn(f"selected cases outside research-qa/retrieval: {' '.join(foreign_ids)}", result.report)
                self.assertIn(f"Fix: List only research-qa/retrieval cases in the set's {RETRIEVAL} slice", result.report)
        self.assertEqual((host.requests, host.reads, host.activity), ([], [], []))

    def test_turn_failure_codes_fail_the_slice_without_record_reads(self) -> None:
        case = _case(1)
        for variant, code in (
            ("generation", "generation-differs"), ("lockfile", "generation-differs"),
            ("config", "config-differs"), ("failure", "turn-failed"),
            ("cut", "turn-cut"), ("malformed", "turn-reply-invalid"),
        ):
            with self.subTest(variant=variant):
                host = ResearchQAHost()
                match variant:
                    case "generation":
                        other = replace(host.generation, name=host.generation.name.replace(
                            host.generation.corpus_lockfile, "corpus-2040-02-03",
                        ))
                        self.assertNotEqual(other.name, host.generation.name)
                        host.queue_turn((), end="abstained", generation=other)
                    case "lockfile":
                        other = replace(host.generation, corpus_lockfile="corpus-2040-02-03")
                        host.queue_turn((), end="abstained", generation=other)
                    case "config":
                        host.queue_turn((), end="abstained", config_hash=sha256(b"Fictitious different config").hexdigest())
                    case "failure":
                        host.queue_failure(State.GENERATOR_UNAVAILABLE)
                    case "cut":
                        host.responses.append(subprocess.CompletedProcess(
                            ("fictitious",), doorclient.FAILURE_EXIT_CODE,
                            json.dumps({"kind": "failure", "exception": "TimeoutError"}), DIAGNOSTIC,
                        ))
                    case "malformed":
                        phase = events.phase("generate", 1, line="Fictitious generation status.")
                        host.responses.append(stream_envelope((phase,), ELAPSED))
                result = self.run_slice(_set(case), host.context())
                self.assertFalse(result.verdict)
                self.assertIsNone(result.gated_cases)
                row, = result.results
                self.assertEqual(row.verdict, "fail")
                self.assertEqual(row.metrics["problem"], code)
                self.assertIsNone(row.metrics["omission"])
                self.assertNotIn("route", row.metrics)
                self.assertEqual(row.latency_ms, TOTAL_MS if variant in {"generation", "lockfile", "config"} else None)
                if variant == "failure":
                    self.assertEqual(row.metrics["turn_state"], State.GENERATOR_UNAVAILABLE.value)
                self.assertEqual(host.reads, [])
                self.assertIn(f"failed turns: {row.case_id}={code}", result.report)
                _assert_no_text(self, result, host)

    def test_unresolved_pool_fails_even_if_another_case_passes(self) -> None:
        host = ResearchQAHost()
        bad, good = _case(1), _case(2)
        missing = sha256(b"Fictitious missing chunk").hexdigest()
        host.queue_turn(
            (missing,), (missing,), scope_courts=("fictitious1",), scope_out_of_corpus=("fictitious1",),
            answer=f"{ANSWER} [1]",
        )
        host.queue_gold_turn(good)
        result = self.run_slice(_set(bad, good), host.context())
        self.assertFalse(result.verdict)
        unresolved, covered = result.results
        self.assertEqual(unresolved.metrics, {"omission": None, "problem": "pool-unresolved"})
        self.assertEqual((unresolved.latency_ms, covered.verdict), (TOTAL_MS, "pass"))
        self.assertIn(f"unresolved pools: {unresolved.case_id}=pool-unresolved", result.report)
        self.assertIn("omission out-of-corpus scope: none", result.report.splitlines())
        self.assertIn(_no_marker_lines(1)[0], result.report.splitlines())
        self.assertNotIn("=no-record", result.report)
        self.assertEqual([name for name, _ in host.reads], [
            "passages", "turn row", "passages", "turn row", "chunks", "pool documents", "gold sources",
        ])

    def test_record_refusal_keeps_turn_failure_and_provenance(self) -> None:
        for read in ("chunks", "gold sources"):
            with self.subTest(read=read):
                host = ResearchQAHost()
                host.refused_read = read
                cases = (_case(1), _case(2))
                host.queue_failure(State.GENERATOR_UNAVAILABLE)
                host.queue_gold_turn(cases[1])
                result = self.run_slice(_set(*reversed(cases)), host.context())
                self.assertFalse(result.verdict)
                self.assertEqual(host.activity[:6], ["checkpoint", "mint", "turn"] * len(cases))
                failed, unread = result.results
                self.assertEqual(failed.metrics, {
                    "omission": None, "problem": "turn-failed", "turn_state": State.GENERATOR_UNAVAILABLE.value,
                })
                self.assertEqual(unread.metrics, {"omission": None, "problem": "record-unreachable"})
                self.assertEqual((failed.latency_ms, unread.latency_ms), (None, TOTAL_MS))
                self.assertEqual([row.provenance_ref for row in result.results], host.message_ids)
                self.assertEqual(len(set(host.message_ids)), len(cases))
                self.assertEqual(len(host.progress), len(cases))
                self.assertIn(f"{failed.case_id}: turn-failed", host.progress[0])
                for case, row, request in zip(cases, result.results, host.requests, strict=True):
                    message_id = row.provenance_ref
                    assert message_id is not None
                    self.assertEqual(bounded_id(message_id), message_id)
                    self.assertEqual(UUID(message_id).version, 4)
                    self.assertEqual(request["body"], {"message": case["question"], "message_id": message_id})
                    self.assertIn(f"provenance_ref={message_id!r}", repr(row))
                self.assertEqual(host.reads[:3], [
                    ("passages", tuple(host.chunks)), ("turn row", (host.message_ids[1],)), ("chunks", tuple(host.chunks)),
                ])
                self.assertEqual(host.reads[-1][0], read)
                directory = host.production_dir if read == "chunks" else host.turns_dir
                self.assertEqual(result.report.count("\nFix: "), 1)
                self.assertIn(stack.logs_fix(directory, record.POSTGRES_SERVICE), result.report)
                self.assertIn(f"failed turns: {failed.case_id}=turn-failed", result.report)
                self.assertIn(f"record-unreachable cases: {unread.case_id}", result.report)
                _assert_no_text(self, result, host)

    def test_refused_court_read_fails_every_counted_case_with_its_fix(self) -> None:
        host = ResearchQAHost()
        scoped, unscoped, failed = (_case(index) for index in (1, 2, 3))
        chunk = host.add_chunk(_coordinate(1))
        host.queue_turn((chunk,), (chunk,), scope_courts=("fictitious1",), scope_out_of_corpus=("fictitious1",))
        host.queue_gold_turn(unscoped)
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        host.refused_read = "opinion courts"

        result = self.run_slice(_set(scoped, unscoped, failed), host.context())

        self.assertFalse(result.verdict)
        self.assertEqual([row.verdict for row in result.results], ["fail"] * 3)
        self.assertEqual([row.metrics for row in result.results], [
            {"omission": None, "problem": "record-unreachable"},
            {"omission": None, "problem": "record-unreachable"},
            {"omission": None, "problem": "turn-failed", "turn_state": State.GENERATOR_UNAVAILABLE.value},
        ])
        self.assertEqual([row.provenance_ref for row in result.results], host.message_ids)
        self.assertIn("record-unreachable: opinion court read failed (exit 7)", result.report)
        self.assertIn(f"Fix: Run {stack.logs_fix(host.production_dir, record.POSTGRES_SERVICE)}, then retry.", result.report)
        self.assertIn(f"{omission.DEFINITION_ID} depth none", result.report.splitlines())
        self.assertIn("omission out-of-corpus scope: none", result.report.splitlines())
        _assert_no_text(self, result, host)

def _synthesis_case(index: int) -> Case:
    return {**_case(index, category="synthesis"), "expected": {"answer": f"{REFERENCE} {index}"}}


class Synthesis(unittest.TestCase):
    """Synthesis grades complete turns and keeps its verdicts independent of grading."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[SYNTHESIS].runner(loaded, SYNTHESIS, context)

    def test_candidate_strips_closing_parts_and_keeps_the_whole_answer_for_the_gates_and_sink(self) -> None:
        case = _synthesis_case(1)
        reference = cast(Mapping[str, str], case["expected"])["answer"]
        candidate = f"{ANSWER}, {CITE} [1].\r\n\r\nFictitious continuation."
        content = valid_content(score=3, reason=REASON)
        for with_block, inline in ((True, candidate), (False, candidate), (True, "")):
            with self.subTest(with_block=with_block, inline=inline):
                host = ResearchQAHost()
                chunk = host.add_chunk(_coordinate(1))
                host.reporter_cites[host.chunks[chunk][0]] = (CITE,)
                parts = _closing_payloads(host.generation.corpus_lockfile) if with_block else ()
                whole = events.compose_reply(inline, [], parts)
                host.queue_turn(
                    (chunk,), (chunk,), answer=inline, parts=parts, support_level="thin",
                    report=replace(EMPTY_REPORT, full=1) if inline else EMPTY_REPORT,
                )
                host.queue_grade(engine_output(content))
                kept: list[KeptTurn] = []
                context = replace(host.context(judge_prompt_id=PROMPT.id), keep=kept.append)
                with patch.object(answer_gates, "measure", wraps=answer_gates.measure) as measure:
                    result = self.run_slice(_set(case, slice_name=SYNTHESIS), context)

                self.assertTrue(result.verdict, result.report)
                request, = host.judge_requests
                self.assertEqual(request["messages"], [
                    {"role": "system", "content": PROMPT.system},
                    {"role": "user", "content": PROMPT.user_template.format(
                        question=case["question"], reference=reference, candidate=inline,
                    )},
                ])
                row, = result.results
                kept_turn, = kept
                self.assertEqual(kept_turn.answer, whole)
                self.assertEqual(kept_turn.case_id, row.case_id)
                self.assertEqual(row.judge, {"prompt": PROMPT.id, **json.loads(content)})
                if inline:
                    measure.assert_called_once()
                    self.assertEqual(measure.call_args.args[0], whole)
                    self.assertEqual(row.metrics["answer_gates"], {
                        "citation_precision": {"counted": True, "tallies": {"markers": 1}, "codes": []},
                        "fabrication": {"counted": True, "tallies": {}, "codes": [], "finds": {}},
                        "pincite_precision": {"counted": False, "tallies": {}, "codes": []},
                        "tag_literals": 0,
                    })
                else:
                    measure.assert_not_called()
                    self.assertEqual(row.metrics["answer_gates"], answer_gates.Reading().metrics())
                _assert_no_text(self, result, host)
                self.assertNotIn(ANSWER, repr(kept_turn))
                for part in parts:
                    for rendered in (repr(kept_turn), repr(result), result.report, *host.progress):
                        self.assertNotIn(part["text"], rendered)

    def test_width_preserves_results_progress_kept_turns_and_message_ids(self) -> None:
        parallel_width = 4
        cases = tuple(_synthesis_case(index) for index in range(1, parallel_width + 2))
        loaded = _set(*reversed(cases), slice_name=SYNTHESIS)
        spec = SLICE_RUNNERS[SYNTHESIS]
        assert spec.judge_prompt is not None and spec.support_prompt is not None
        reference_prompt = judge.PROMPT_REGISTRY[spec.judge_prompt]
        support_prompt = judge.PROMPT_REGISTRY[spec.support_prompt]
        ids = tuple(str(UUID(int=number)) for number in range(1, len(cases) + 1))
        questions = tuple(cast(str, case["question"]) for case in cases)
        first_batch = threading.Barrier(parallel_width)
        last_started = threading.Event()
        caller = threading.current_thread()

        def hold_first(question: str) -> None:
            if question == questions[-1]:
                last_started.set()
                return
            first_batch.wait()
            if question == questions[0]:
                last_started.wait()

        def run_at_width(host: KeyedResearchQAHost, limit: int) -> tuple[SliceResult, list[KeptTurn]]:
            for index, (case, question) in enumerate(zip(cases, questions, strict=True), start=1):
                claims = (f"{ANSWER} {index}, first claim.", f"{ANSWER} {index}, second claim.")
                host.expect_claim_turn(question, index, *claims)
                reference = cast(Mapping[str, str], case["expected"])["answer"]
                candidate = " ".join(f"{claim.removesuffix('.')}, {CITE} [1]." for claim in claims)
                host.expect_grade(
                    reference_prompt, {"question": question, "reference": reference, "candidate": candidate},
                    valid_content(score=index % 4, reason=f"{REASON} {index}."),
                )
                for claim, support in zip(claims, ("supported", "unsupported"), strict=True):
                    host.expect_grade(
                        support_prompt, {"claim": claim, "passages": f"1. {ATTRIBUTION}\n{PASSAGE}"},
                        json.dumps({"support": support}),
                    )
            available_ids = iter(ids)
            kept: list[KeptTurn] = []

            def mint() -> str:
                self.assertIs(threading.current_thread(), caller)
                return next(available_ids)

            def keep(turn: KeptTurn) -> None:
                self.assertIs(threading.current_thread(), caller)
                kept.append(turn)

            def progress(line: str) -> None:
                self.assertIs(threading.current_thread(), caller)
                host.progress.append(line)

            context = host.context(judge_prompt_id=spec.judge_prompt, support_prompt_id=spec.support_prompt)
            result = self.run_slice(loaded, replace(
                context, width=limit, keep=keep, progress=progress, message_id_factory=mint,
                checkpoint=lambda: None,
            ))
            self.assertEqual(list(available_ids), [])
            sent = [cast(Mapping[str, str], request["body"]) for request in host.requests]
            self.assertCountEqual(
                [(body["message"], body["message_id"]) for body in sent],
                list(zip(questions, ids, strict=True)),
            )
            return result, kept

        serial_host, wide_host = KeyedResearchQAHost(), KeyedResearchQAHost(hold_first)
        serial, serial_kept = run_at_width(serial_host, 1)
        parallel, parallel_kept = run_at_width(wide_host, parallel_width)

        self.assertTrue(parallel.verdict, parallel.report)
        self.assertEqual(parallel, serial)
        self.assertEqual(wide_host.progress, serial_host.progress)
        case_ids = tuple(case["id"] for case in cases)
        self.assertEqual(tuple(row.case_id for row in parallel.results), case_ids)
        self.assertEqual(tuple(row.provenance_ref for row in parallel.results), ids)
        self.assertEqual(tuple(turn.case_id for turn in parallel_kept), case_ids)
        self.assertEqual(parallel_kept, serial_kept)
        self.assertCountEqual(wide_host.judge_requests, serial_host.judge_requests)
        self.assertEqual(serial_host.peak, 1)
        self.assertGreater(wide_host.peak, 1)
        self.assertLessEqual(wide_host.peak, parallel_width)

    def test_support_grades_follow_the_keep_sink_and_include_cases_without_references(self) -> None:
        scored, no_reference, unsigned = _synthesis_case(1), _case(2, category="synthesis"), _synthesis_case(3)
        unsigned_id = cast(str, unsigned["id"])
        loaded = _set(scored, no_reference, unsigned, unsigned=frozenset({unsigned_id}), slice_name=SYNTHESIS)
        host = ResearchQAHost()
        first, second, third = (f"{ANSWER} {label}." for label in ("first", "second", "third"))
        scored_chunk = host.queue_claim_turn(1, first, second)
        no_reference_chunk = host.queue_claim_turn(2, third)
        host.queue_claim_turn(3, f"{ANSWER} unsigned.")
        host.queue_grade(engine_output(valid_content(reason=REASON)))
        host.queue_grade("", returncode=7)
        host.queue_grade(engine_output(json.dumps({"support": "supported"}), elapsed=1.25))
        host.queue_grade(engine_output(json.dumps({"support": "unsupported"}), elapsed=1.75))
        kept: list[KeptTurn] = []

        def keep(turn: KeptTurn) -> None:
            read.assert_called_once()
            host.activity.append("keep")
            kept.append(turn)

        spec = SLICE_RUNNERS[SYNTHESIS]
        context = host.context(judge_prompt_id=spec.judge_prompt, support_prompt_id=spec.support_prompt)
        with patch.object(span_grounding, "find_claims", wraps=span_grounding.find_claims) as read:
            result = self.run_slice(loaded, replace(context, unsigned=True, keep=keep))

        self.assertTrue(result.verdict, result.report)
        scored_row, no_reference_row, unsigned_row = result.results
        kept_turn, = kept
        self.assertEqual(kept_turn.case_id, scored_row.case_id)
        self.assertEqual(kept_turn.claim_texts, {1: first, 2: second})
        self.assertNotIn(first, repr(kept_turn))
        self.assertNotIn(second, repr(kept_turn))
        self.assertEqual([call.args[0].released for call in read.call_args_list], [f"{first} {second}", third])
        self.assertEqual(host.activity[:13], [
            "checkpoint", "mint", "turn", "checkpoint", "grade", "keep", "checkpoint", "grade",
            "checkpoint", "grade", "checkpoint", "passages", "turn row",
        ])
        self.assertIsNotNone(scored_row.judge)
        self.assertIsNone(no_reference_row.judge)
        self.assertIsNone(unsigned_row.judge)
        self.assertIsNone(unsigned_row.support)
        self.assertTrue(unsigned_row.metrics["unsigned"])
        self.assertEqual(span_grounding.read_document(scored_row.support), span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), (scored_chunk,), "request-failed"),
            span_grounding.ClaimOutcome(2, (1,), (scored_chunk,), "supported"),
        ), unread=0, citation_only=0))
        self.assertEqual(span_grounding.read_document(no_reference_row.support), span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), (no_reference_chunk,), "unsupported"),
        ), unread=0, citation_only=0))
        self.assertFalse(host.judge_responses)
        reference_request, *support_requests = host.judge_requests
        assert spec.judge_prompt is not None and spec.support_prompt is not None
        reference_prompt = judge.PROMPT_REGISTRY[spec.judge_prompt]
        support_prompt = judge.PROMPT_REGISTRY[spec.support_prompt]
        self.assertEqual(cast(list[dict[str, str]], reference_request["messages"])[0]["content"], reference_prompt.system)
        for request, text in zip(support_requests, (first, second, third), strict=True):
            self.assertEqual(request["model"], context.served_model_name)
            self.assertEqual(request["messages"], [
                {"role": "system", "content": support_prompt.system},
                {"role": "user", "content": support_prompt.user_template.format(
                    claim=text, passages=f"1. {ATTRIBUTION}\n{PASSAGE}",
                )},
            ])
        self.assertEqual([line for line in host.progress if line.startswith("span grounding ")], [
            f"span grounding {scored_row.case_id} claim 1: request-failed, seconds unknown",
            f"span grounding {scored_row.case_id} claim 2: supported, seconds 1.25",
            f"span grounding {no_reference_row.case_id} claim 1: unsupported, seconds 1.75",
        ])
        lines = result.report.splitlines()
        self.assertEqual(lines[lines.index("omission out-of-corpus scope: none") + 1], "span grounding: 1/2 supported (0.500000)")
        self.assertIn("span grounding failed gradings: request-failed 1", lines)
        self.assertIn(f"span grounding unsupported claims: {no_reference_row.case_id}#1", lines)
        _assert_no_text(self, result, host)

    def test_keep_receives_each_grading_once_and_preserves_the_slice_result(self) -> None:
        scored, failed = _synthesis_case(1), _synthesis_case(2)
        ungraded = _case(3, category="synthesis")
        abstained, unsigned = _synthesis_case(4), _synthesis_case(5)
        cases = (scored, failed, ungraded, abstained, unsigned)
        loaded = _set(*cases, unsigned=frozenset({cast(str, unsigned["id"])}), slice_name=SYNTHESIS)
        message_ids = tuple(str(UUID(int=number)) for number in range(1, len(cases) + 1))
        held: list[KeptTurn] = []
        runs: list[SliceResult] = []
        expected: list[KeptTurn] = []
        for keep in (held.append, None):
            host = ResearchQAHost()
            for number, case in enumerate((scored, failed), 1):
                chunk = host.add_chunk(_coordinate(number))
                candidate = f"{ANSWER} {number}"
                host.queue_turn((chunk,), (chunk,), answer=candidate)
                if keep is not None:
                    expected.append(KeptTurn(
                        cast(str, case["id"]), message_ids[number - 1], cast(str, case["question"]),
                        cast(Mapping[str, str], case["expected"])["answer"], candidate,
                        (Passage(1, chunk, host.chunks[chunk][0], PASSAGE),),
                    ))
            host.queue_gold_turn(ungraded)
            host.queue_gold_turn(abstained, end="abstained")
            host.queue_gold_turn(unsigned)
            host.queue_grade(engine_output(valid_content(score=3, reason=REASON)))
            host.queue_grade("", returncode=7)
            with patch.object(span_grounding, "find_claims", wraps=span_grounding.find_claims) as read:
                result = self.run_slice(loaded, replace(
                    host.context(judge_prompt_id=PROMPT.id),
                    unsigned=True, keep=keep, message_id_factory=iter(message_ids).__next__,
                ))
            read.assert_not_called()
            self.assertEqual(host.turn_questions(), [case["question"] for case in cases])
            self.assertEqual(len(host.judge_requests), 2)
            _assert_no_text(self, result, host)
            runs.append(result)

        self.assertEqual(held, expected)
        self.assertEqual([turn.claim_texts for turn in held], [{}, {}])
        with_sink, without_sink = runs
        self.assertEqual(with_sink, without_sink)
        scored_row, failed_row, ungraded_row, abstained_row, unsigned_row = with_sink.results
        assert scored_row.judge is not None and failed_row.judge is not None
        self.assertEqual(scored_row.judge["score"], 3)
        self.assertEqual(failed_row.judge["failed"], "request-failed")
        self.assertEqual(ungraded_row.metrics["end"], "complete")
        self.assertEqual(abstained_row.metrics["end"], "abstained")
        self.assertEqual((unsigned_row.metrics["unsigned"], unsigned_row.metrics["end"]), (True, "complete"))
        self.assertEqual((ungraded_row.judge, abstained_row.judge, unsigned_row.judge), (None, None, None))

    def test_grading_uses_both_reference_sources_and_stays_in_the_judge_field(self) -> None:
        host = ResearchQAHost()
        synthetic = _synthesis_case(2)
        signed = {**_case(1, category="synthesis"), "id": "research-qa-001"}
        del signed["gold"]
        signoff = SignOff("research-qa-001", SIGNED_ANSWER, (_coordinate(1)[0],), "CSA-1", "2040-01-01")
        signed_chunk = host.add_chunk(_coordinate(1))
        host.queue_turn((signed_chunk,), (signed_chunk,))
        host.queue_gold_turn(synthetic)
        high = valid_content(score=3, reason=REASON)
        low = valid_content(score=0, reason=REASON, modes=("contradicts-reference",))
        for content in (high, low):
            host.queue_grade(engine_output(content, prompt_tokens=13, completion_tokens=5, elapsed=1.25))
        context = host.context(judge_prompt_id=PROMPT.id)
        loaded = replace(
            _set(synthetic, signed, signoffs=(signoff,), slice_name=SYNTHESIS),
            held_out_ids=frozenset({cast(str, synthetic["id"])}),
        )
        result = self.run_slice(loaded, context)
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        case_activity = ["checkpoint", "mint", "turn", "checkpoint", "grade", "checkpoint", "passages", "turn row"]
        self.assertEqual(host.activity[:2 * len(case_activity)], case_activity * 2)
        references = (signoff.answer, cast(Mapping[str, str], synthetic["expected"])["answer"])
        for row, case, request, reference, content in zip(
            result.results, (signed, synthetic), host.judge_requests, references, (high, low), strict=True,
        ):
            with self.subTest(case_id=row.case_id):
                self.assertEqual(row.case_id, case["id"])
                self.assertEqual(row.verdict, "pass")
                self.assertEqual(row.latency_ms, TOTAL_MS)
                document = json.loads(content)
                self.assertEqual(row.judge, {"prompt": PROMPT.id, **document})
                self.assertTrue(row.metrics.keys().isdisjoint({"judge", "score", "reason", "failure_modes", "band"}))
                self.assertEqual(request["model"], context.served_model_name)
                self.assertEqual(request["messages"], [
                    {"role": "system", "content": PROMPT.system},
                    {"role": "user", "content": PROMPT.user_template.format(
                        question=case["question"], reference=reference, candidate=ANSWER,
                    )},
                ])
                digest = sha256(REASON.encode()).hexdigest()[:12]
                self.assertIn(
                    f"judge {row.case_id} repeat 1: {document['score']}; modes {len(document['failure_modes'])}; "
                    f"reason_length {len(REASON)}; reason_sha256 {digest}; "
                    "prompt_tokens 13; completion_tokens 5; seconds 1.25",
                    host.progress,
                )
        self.assertEqual(len(host.progress), 4)
        self.assertEqual(result.report, "\n".join([
            f"{SYNTHESIS}: 2 counted, 1 tuning, 1 held-out, 0 unsigned excluded, "
            "1 signed, 0 disputed excluded, "
            f"definition {research_qa_slice.DEFINITION_ID}, generation {host.generation.name} ({host.generation.corpus_lockfile}), "
            f"door {TURN_PATH}, config hash {host.config_hash}, baseline shipped, sampling shipped, instruction shipped",
            "recall@10 2/2",
            "recall@50 2/2",
            "recall in evidence 2/2",
            "answer ends: complete 2, truncated 0, tripped 0, abstained 0, unverified 0",
            *_no_marker_lines(2),
            *_uncited_lines((2, tuple(row.case_id for row in result.results)), (0, ())),
            f"{omission.DEFINITION_ID} depth {host.config['stage2_depth']}",
            "omission all: counted gold 2, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.000000, final set share 0.000000",
            "omission unscoped: counted gold 2, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share 0.000000, final set share 0.000000",
            "omission scoped: counted gold 0, out of scope 0, court unknown 0, absent from pool 0, "
            "absent from final set 0, within depth 0, beyond depth 0, under the floor 0, "
            "pool share none, final set share none",
            *(omission.pooled_line(f"route {word}", ()) for word in PLAN_INTENTS),
            omission.pooled_line(f"route {omission.NO_ROUTE}", [
                omission.Counts(counted_gold=2),
            ]),
            "omission abstained 0: counted gold 0, absent from pool 0, within depth 0, "
            "beyond depth 0, under the floor 0, ids none",
            _unrouted_turns(2, 0),
            "omission out-of-corpus scope: none",
            *span_grounding.report_lines(()),
            "failed turns: none",
            "unresolved pools: none",
            "dropped gold 0 (absent 0, changed 0)",
            "dropped cases: none",
            "gold outside evidence: none",
            "gold outside pool: none",
            "graded 2: grade 0 1, grade 1 0, grade 2 0, grade 3 1",
            "ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0",
            "failed gradings 0: none",
            f"{SYNTHESIS}: pass",
            "",
        ]))
        _assert_no_text(self, result, host)

    def test_synthetic_signoffs_supply_the_judge_reference_and_disputes_skip_turns(self) -> None:
        accepted, corrected, disputed = (_synthesis_case(index) for index in (1, 2, 3))
        accepted_id, corrected_id, disputed_id = (cast(str, case["id"]) for case in (accepted, corrected, disputed))
        draft = cast(Mapping[str, str], accepted["expected"])["answer"]
        corrected_answer = f"{SIGNED_ANSWER}."
        signer, date = "CHU-attorney-1", "2040-01-01"
        signoffs = (
            SignOff(accepted_id, draft, (_coordinate(1)[0],), signer, date),
            SignOff(corrected_id, corrected_answer, ("fictitious/other-source",), signer, date),
        )
        loaded = replace(
            _set(disputed, corrected, accepted, signoffs=signoffs, slice_name=SYNTHESIS),
            held_out_ids=frozenset({accepted_id}),
            disputes=(Dispute(disputed_id, signer, date),),
            disputed_ids=frozenset({disputed_id}),
        )
        for tuning, cases, references in (
            (False, (accepted, corrected), (draft, corrected_answer)),
            (True, (corrected,), (corrected_answer,)),
        ):
            with self.subTest(tuning=tuning):
                host = ResearchQAHost()
                for case in cases:
                    host.queue_gold_turn(case)
                    host.queue_grade(engine_output(valid_content(score=3, reason=REASON)))
                context = replace(host.context(judge_prompt_id=PROMPT.id), tuning=tuning)
                result = self.run_slice(loaded, context)

                self.assertTrue(result.verdict, result.report)
                self.assertEqual(host.turn_questions(), [case["question"] for case in cases])
                self.assertEqual(tuple(row.case_id for row in result.results), tuple(case["id"] for case in cases))
                for request, case, reference in zip(host.judge_requests, cases, references, strict=True):
                    self.assertEqual(request["messages"], [
                        {"role": "system", "content": PROMPT.system},
                        {"role": "user", "content": PROMPT.user_template.format(
                            question=case["question"], reference=reference, candidate=ANSWER,
                        )},
                    ])
                self.assertTrue(all(row.metrics["met_in_evidence"] == 1 for row in result.results))
                self.assertEqual(host.reads[-1], (
                    "gold sources", tuple(sorted(source for source, _ in host.documents.values())),
                ))
                head, disputed_line, *_ = result.report.splitlines()
                self.assertIn(f"0 unsigned excluded, {len(cases)} signed, 1 disputed excluded,", head)
                self.assertEqual(disputed_line, f"disputed cases: {disputed_id}")
                _assert_no_text(self, result, host)

    def test_disputed_only_slice_reports_the_exclusion_without_sending_turns(self) -> None:
        case = _synthesis_case(1)
        case_id = cast(str, case["id"])
        loaded = replace(
            _set(case, slice_name=SYNTHESIS),
            disputes=(Dispute(case_id, "CHU-attorney-1", "2040-01-01"),),
            disputed_ids=frozenset({case_id}),
        )
        host = ResearchQAHost()
        result = self.run_slice(loaded, host.context(judge_prompt_id=PROMPT.id))

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.results, ())
        self.assertEqual(host.requests, [])
        self.assertEqual(host.judge_requests, [])
        self.assertIn("no-cases: the slice has no counted cases", result.report)
        head, disputed_line, *_ = result.report.splitlines()
        self.assertIn("0 counted, 0 tuning, no held-out list, 0 unsigned excluded, 0 signed, 1 disputed excluded,", head)
        self.assertEqual(disputed_line, f"disputed cases: {case_id}")

    def test_failed_gradings_are_counted_by_code_and_schema_path_without_moving_verdicts(self) -> None:
        failures = (
            ("request-failed", "request-failed", "", 7),
            ("http-status", "http-status", engine_output(REASON, status=503), 0),
            ("finish-reason", "finish-reason", engine_output(None, finish_reason="length"), 0),
            ("no-content", "no-content", engine_output(None), 0),
            ("invalid-json", "invalid-json", engine_output(REASON), 0),
            ("schema-violation", "schema-violation /score", engine_output(valid_content(score=99, reason=REASON)), 0),
            ("schema-violation", "schema-violation /failure_modes/0",
             engine_output(valid_content(reason=REASON, modes=("fictitious-unknown-mode",))), 0),
            ("empty-reason", "empty-reason", engine_output(valid_content(reason=" \t ")), 0),
        )
        cases = tuple(_synthesis_case(index) for index in range(len(failures)))
        loaded = _set(*cases, slice_name=SYNTHESIS)
        results: list[SliceResult] = []
        for use_failures in (False, True):
            host = ResearchQAHost()
            context = host.context(judge_prompt_id=PROMPT.id)
            for index, (code, _, stdout, returncode) in enumerate(failures):
                gold = host.add_chunk(_coordinate(index))
                host.queue_turn((gold,), () if index == len(cases) - 1 else (gold,))
                if use_failures:
                    host.queue_grade(stdout, returncode=returncode)
                    if code == "finish-reason":
                        host.queue_grade(stdout)
                else:
                    host.queue_grade(engine_output(valid_content(reason=REASON)))
            result = self.run_slice(loaded, context)
            self.assertTrue(result.verdict, result.report)
            self.assertEqual(result.results[-1].verdict, "fail")
            _assert_no_text(self, result, host)
            if use_failures:
                assert context.judge_retry is not None
                retries = [request["seed"] for request in host.judge_requests if "seed" in request]
                self.assertEqual(retries, [context.judge_retry.seed])
                self.assertEqual(len(host.progress), 2 * len(cases))
            results.append(result)
        good, failed = results
        self.assertEqual(
            [(row.verdict, row.metrics) for row in good.results],
            [(row.verdict, row.metrics) for row in failed.results],
        )
        for row, (code, cause, _, _) in zip(failed.results, failures, strict=True):
            with self.subTest(cause=cause):
                self.assertIsNotNone(row.judge)
                assert row.judge is not None
                self.assertEqual(row.judge["failed"], code)
                self.assertNotIn("score", row.judge)
                if cause != code:
                    self.assertEqual(row.judge["detail"], f"schema violation at {cause.removeprefix(code + ' ')}")
        counts = ", ".join(f"{cause} 1" for cause in sorted(cause for _, cause, _, _ in failures))
        self.assertIn(f"failed gradings {len(failures)}: {counts}", failed.report.splitlines())
        self.assertIn("graded 0: grade 0 0, grade 1 0, grade 2 0, grade 3 0", failed.report.splitlines())
        self.assertIn("ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0", failed.report.splitlines())

    def test_incomplete_generated_answers_fail_only_their_rows_and_are_ungraded(self) -> None:
        host = ResearchQAHost()
        cases = (_synthesis_case(1), _synthesis_case(2), _synthesis_case(3))
        ends: tuple[events.EndWord, ...] = ("truncated", "tripped", "unverified")
        for case, end in zip(cases, ends, strict=True):
            host.queue_gold_turn(case, end=end)
        result = self.run_slice(_set(*cases, slice_name=SYNTHESIS), host.context(judge_prompt_id=PROMPT.id))
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual(tuple((row.verdict, row.metrics["end"], row.judge) for row in result.results),
                         tuple(("fail", end, None) for end in ends))
        self.assertTrue(all(row.metrics["met_in_evidence"] == 1 for row in result.results))
        self.assertEqual(host.judge_requests, [])
        self.assertEqual(len(host.progress), len(cases))
        self.assertIn(
            "ungraded 3: truncated 1, tripped 1, abstained 0, unverified 1, problem 0, no-reference 0",
            result.report.splitlines(),
        )
        self.assertNotIn(notice.NOTHING_SURVIVES_NOTICE, result.report)
        _assert_no_text(self, result, host)

    def test_exempt_empty_result_is_marked_and_counted_as_abstained_without_grading(self) -> None:
        host = ResearchQAHost()
        cases = (_synthesis_case(1), _synthesis_case(2))
        for index in (1, 2):
            source_id, digest, _, _ = _coordinate(index)
            host.add_document(source_id, digest)
        host.queue_turn((), exemption="existence", route="existence")
        host.queue_turn((), end="abstained")

        result = self.run_slice(_set(*cases, slice_name=SYNTHESIS), host.context(
            judge_prompt_id=PROMPT.id, support_prompt_id=SLICE_RUNNERS[SYNTHESIS].support_prompt,
        ))

        self.assertTrue(result.verdict, result.report)
        exempt, abstained = result.results
        self.assertEqual((exempt.verdict, exempt.metrics["end"]), ("fail", "abstained"))
        self.assertEqual(exempt.metrics["held_gold_passages"], 1)
        self.assertEqual(research_qa_slice.COMPLETE_IN_EVIDENCE.value(exempt.metrics), 0.0)
        self.assertNotIn("exemption", abstained.metrics)
        self.assertIsNone(abstained.metrics["route"])
        self.assertEqual(exempt.metrics, {**abstained.metrics, "route": "existence", "exemption": "existence"})
        self.assertIsNone(exempt.judge)
        self.assertEqual((exempt.support, abstained.support), (None, None))
        self.assertEqual(host.judge_requests, [])
        self.assertIn("answer ends: complete 0, truncated 0, tripped 0, abstained 2, unverified 0", result.report.splitlines())
        self.assertIn("ungraded 2: truncated 0, tripped 0, abstained 2, unverified 0, problem 0, no-reference 0", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_turn_problems_skip_grading_and_a_record_refusal_keeps_an_earlier_grade(self) -> None:
        host = ResearchQAHost()
        cases = tuple(_synthesis_case(index) for index in (1, 2, 3))
        chunk = host.queue_claim_turn(1, f"{ANSWER} before the record refusal.")
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        host.queue_turn((), end="abstained", config_hash=sha256(b"Fictitious different config").hexdigest())
        content = valid_content(reason=REASON)
        host.queue_grade(engine_output(content))
        host.queue_grade(engine_output(json.dumps({"support": "unsupported"})))
        host.refused_read = "chunks"
        result = self.run_slice(_set(*cases, slice_name=SYNTHESIS), host.context(
            judge_prompt_id=PROMPT.id, support_prompt_id=SLICE_RUNNERS[SYNTHESIS].support_prompt,
        ))
        self.assertFalse(result.verdict)
        graded, failed, differed = result.results
        self.assertEqual(graded.metrics, {"omission": None, "problem": "record-unreachable"})
        self.assertEqual(graded.judge, {"prompt": PROMPT.id, **json.loads(content)})
        self.assertEqual((failed.metrics["problem"], differed.metrics["problem"]), ("turn-failed", "config-differs"))
        self.assertIsNone(failed.judge)
        self.assertIsNone(differed.judge)
        self.assertEqual(span_grounding.read_document(graded.support), span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), (chunk,), "unsupported"),
        ), unread=0, citation_only=0))
        self.assertEqual((failed.support, differed.support), (None, None))
        self.assertEqual(len(host.judge_requests), 2)
        self.assertIn("span grounding: not yet measurable", result.report.splitlines())
        self.assertIn("span grounding unsupported claims: none", result.report.splitlines())
        self.assertIn("graded 1: grade 0 0, grade 1 0, grade 2 0, grade 3 1", result.report.splitlines())
        self.assertIn("ungraded 2: truncated 0, tripped 0, abstained 0, unverified 0, problem 2, no-reference 0", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_complete_turn_without_reference_is_reported_as_ungraded(self) -> None:
        host = ResearchQAHost()
        case = _case(1, category="synthesis")
        host.queue_gold_turn(case)
        result = self.run_slice(_set(case, slice_name=SYNTHESIS), host.context(judge_prompt_id=PROMPT.id))
        self.assertTrue(result.verdict, result.report)
        row, = result.results
        self.assertEqual(row.verdict, "pass")
        self.assertIsNone(row.judge)
        self.assertEqual(host.judge_requests, [])
        self.assertIn("ungraded 1: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 1", result.report.splitlines())


class Lookup(unittest.TestCase):
    """Lookup gates on the held decision at final-set passage 1, every counted case."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[LOOKUP].runner(loaded, LOOKUP, context)

    def test_cited_opinion_first_passes_by_source_id(self) -> None:
        case = _case(1, category="lookup")
        unrelated = _case(2)
        loaded = replace(
            _set(case, unrelated, slice_name=LOOKUP),
            slices={LOOKUP: (cast(str, case["id"]),)},
            slice_lists={LOOKUP: {"fictitious": (cast(str, case["id"]),)}},
            held_out_ids=frozenset({cast(str, unrelated["id"])}),
        )
        host = ResearchQAHost()
        source, digest, _, end = _coordinate(1)
        cited = host.add_chunk((source, digest, end, end + 5))
        first, last = (host.add_chunk(_coordinate(index)) for index in (2, 3))
        host.queue_turn((first, cited, last), (first,), final_set=(cited, first))

        result = self.run_slice(loaded, host.context())

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(select_cases(loaded, LOOKUP).counted))
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "pass"))
        self.assertIs(row.metrics["cited_opinion_first"], True)
        self.assertIs(row.metrics["cited_by_cluster"], False)
        self.assertIs(row.metrics["cited_by_decision"], False)
        self.assertEqual(row.metrics["held_gold_passages"], 1)
        self.assertEqual(row.metrics["met_in_evidence"], 0)
        self.assertIsNone(row.judge)
        lines = result.report.splitlines()
        self.assertIn("1 counted, 1 tuning, no held-out list, 0 unsigned excluded, 0 signed, 0 disputed excluded", lines[0])
        answer_ends = lines.index("answer ends: complete 1, truncated 0, tripped 0, abstained 0, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 6], [
            "cited opinion first: 1/1",
            "by another document of the cluster: none",
            "by another cluster of the decision: none",
            "another opinion first: none",
            "no final set: none",
        ])
        _assert_no_text(self, result, host)

    def test_another_document_of_the_held_cluster_passes_and_is_listed(self) -> None:
        cluster_match, source_match = (_case(index, category="lookup") for index in (1, 2))
        host = ResearchQAHost()
        gold_source, gold_digest, _, _ = _coordinate(1)
        gold_doc = host.add_document(gold_source, gold_digest)
        first_coordinate = _coordinate(3)
        first = host.add_chunk(first_coordinate)
        first_doc = host.chunks[first][0]
        must_cite_source, must_cite_digest, _, _ = _coordinate(4)
        must_cite_doc = host.add_document(must_cite_source, must_cite_digest)
        cluster_match["expected"] = {"answer": REFERENCE, "must_cite": [gold_source, must_cite_source]}
        host.queue_turn((first,), (first,))
        source_coordinate = _coordinate(2)
        source_chunk = host.add_chunk(source_coordinate)
        source_doc = host.chunks[source_chunk][0]
        host.queue_turn((source_chunk,), (source_chunk,))
        host.opinion_facts = {
            doc_id: dict(_opinion_facts(cluster_id), docket="Fictitious docket 97-114", reporter_cites=[CITE])
            for doc_id, cluster_id in ((gold_doc, 101), (first_doc, 101), (source_doc, 102), (must_cite_doc, 103))
        }

        result = self.run_slice(_set(cluster_match, source_match, slice_name=LOOKUP), host.context())

        self.assertTrue(result.verdict, result.report)
        self.assertEqual([(row.case_id, row.verdict) for row in result.results], [
            (cluster_match["id"], "pass"), (source_match["id"], "pass"),
        ])
        matched_by_cluster, matched_by_source = result.results
        self.assertIs(matched_by_cluster.metrics["cited_opinion_first"], True)
        self.assertIs(matched_by_cluster.metrics["cited_by_cluster"], True)
        self.assertIs(matched_by_source.metrics["cited_by_cluster"], False)
        self.assertIs(matched_by_cluster.metrics["cited_by_decision"], False)
        self.assertIs(matched_by_source.metrics["cited_by_decision"], False)
        self.assertIn(
            f"cited opinion first: 2/2\nby another document of the cluster: {matched_by_cluster.case_id}\n"
            "by another cluster of the decision: none\nanother opinion first: none\nno final set: none\n",
            result.report,
        )
        opinion_reads = [(name, ids) for name, ids in host.reads if name in {"opinion documents", "opinion decision facts"}]
        self.assertEqual(opinion_reads, [
            ("opinion documents", tuple(sorted((gold_source, first_coordinate[0], must_cite_source, source_coordinate[0])))),
            ("opinion decision facts", tuple(sorted(host.opinion_facts))),
        ])
        _assert_no_text(self, result, host)

    def test_another_cluster_of_the_held_decision_matches_by_key(self) -> None:
        case = _case(1, category="lookup")
        loaded = _set(case, slice_name=LOOKUP)
        gold_facts = dict(_opinion_facts(101), docket="Nos. 97-114 and 97-120", reporter_cites=[CITE, "1 Fict. Rep. 2"])
        first_facts = dict(_opinion_facts(102), docket="No. 97-114", reporter_cites=["3 Fict. Rep. 4", CITE])
        for label, cited_opinion, first_opinion, matches in (
            ("one shared docket number", gold_facts, first_facts, True),
            ("different docket", gold_facts, dict(first_facts, docket="No. 97-141"), False),
            ("empty gold docket", dict(gold_facts, docket=""), first_facts, False),
            ("empty first-passage docket", gold_facts, dict(first_facts, docket=""), False),
        ):
            with self.subTest(facts=label):
                host = ResearchQAHost()
                gold, first = (host.add_chunk(_coordinate(index)) for index in (1, 2))
                host.opinion_facts = {host.chunks[gold][0]: cited_opinion, host.chunks[first][0]: first_opinion}
                host.queue_turn((gold, first), (first,), final_set=(first, gold))

                result = self.run_slice(loaded, host.context())

                self.assertIs(result.verdict, matches, result.report)
                row, = result.results
                self.assertEqual((row.case_id, row.verdict), (case["id"], "pass" if matches else "fail"))
                self.assertIs(row.metrics["cited_opinion_first"], matches)
                self.assertIs(row.metrics["cited_by_cluster"], False)
                self.assertIs(row.metrics["cited_by_decision"], matches)
                self.assertIn(
                    f"cited opinion first: {int(matches)}/1\n"
                    "by another document of the cluster: none\n"
                    f"by another cluster of the decision: {row.case_id if matches else 'none'}\n"
                    f"another opinion first: {'none' if matches else row.case_id}\n"
                    "no final set: none\n",
                    result.report,
                )
                _assert_no_text(self, result, host)

    def test_another_decision_or_abstention_fails_the_slice_by_id(self) -> None:
        passing, failing = (_case(index, category="lookup") for index in (1, 2))
        loaded = _set(passing, failing, slice_name=LOOKUP)
        for case, clusters in (("different clusters", (101, 102)), ("absent clusters", ()), ("abstention", (101, 101))):
            with self.subTest(case=case):
                host = ResearchQAHost()
                host.queue_gold_turn(passing)
                cited = host.add_chunk(_coordinate(2))
                decoy = host.add_chunk(_coordinate(3))
                if clusters:
                    host.opinion_facts = {
                        host.chunks[chunk][0]: _opinion_facts(cluster)
                        for chunk, cluster in zip((cited, decoy), clusters, strict=True)
                    }
                abstains = case == "abstention"
                if abstains:
                    host.queue_turn((cited, decoy), end="abstained")
                else:
                    host.queue_turn((cited, decoy), (cited, decoy), final_set=(decoy, cited))

                result = self.run_slice(loaded, host.context())

                self.assertFalse(result.verdict, result.report)
                self.assertEqual(result.gated_cases, len(select_cases(loaded, LOOKUP).counted))
                self.assertEqual([(row.case_id, row.verdict) for row in result.results], [
                    (passing["id"], "pass"), (failing["id"], "fail"),
                ])
                _, row = result.results
                self.assertIs(row.metrics["cited_opinion_first"], False)
                self.assertIs(row.metrics["cited_by_cluster"], False)
                self.assertIs(row.metrics["cited_by_decision"], False)
                self.assertEqual(row.metrics["held_gold_passages"], 1)
                self.assertNotIn("problem", row.metrics)
                self.assertIn("cited opinion first: 1/2", result.report.splitlines())
                self.assertIn(
                    "by another document of the cluster: none\n"
                    "by another cluster of the decision: none\n"
                    f"another opinion first: {'none' if abstains else row.case_id}\n"
                    f"no final set: {row.case_id if abstains else 'none'}\n",
                    result.report,
                )
                self.assertTrue(result.report.endswith(f"{LOOKUP}: fail\n"))
                _assert_no_text(self, result, host)

    def test_dropped_gold_fails_even_when_the_first_passage_has_its_source_id(self) -> None:
        case = _case(1, category="lookup")
        host = ResearchQAHost()
        source, _, start, end = _coordinate(1)
        changed = host.add_chunk((source, sha256(b"Fictitious replacement text").hexdigest(), start, end))
        host.queue_turn((changed,), (changed,))

        result = self.run_slice(_set(case, slice_name=LOOKUP), host.context())

        self.assertFalse(result.verdict, result.report)
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "fail"))
        self.assertIs(row.metrics["cited_opinion_first"], False)
        self.assertEqual(row.metrics["held_gold_passages"], 0)
        self.assertEqual(row.metrics["dropped"], [{"source_id": source, "kind": "changed"}])
        self.assertIn(f"dropped cases: {row.case_id}", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_refused_decision_facts_read_fails_each_ranked_case_with_its_stack_fix(self) -> None:
        cases = tuple(_case(index, category="lookup") for index in (1, 2))
        for read, label in (("opinion documents", "generation manifest"), ("opinion decision facts", "opinion decision facts")):
            with self.subTest(read=read):
                host = ResearchQAHost()
                host.refused_read = read
                for case in cases:
                    host.queue_gold_turn(case)

                result = self.run_slice(_set(*cases, slice_name=LOOKUP), host.context())

                self.assertFalse(result.verdict)
                self.assertEqual([row.verdict for row in result.results], ["fail"] * len(cases))
                self.assertEqual([row.metrics for row in result.results], [{
                    "omission": None, "problem": "record-unreachable", "cited_opinion_first": None,
                    "cited_by_cluster": None, "cited_by_decision": None,
                }] * len(cases))
                self.assertIn(f"record-unreachable: {label} read failed (exit 7)", result.report.splitlines())
                directory = host.turns_dir if read == "opinion documents" else host.production_dir
                self.assertIn(f"Fix: {record.reader_logs_fix(directory)}", result.report.splitlines())
                self.assertEqual(host.reads[-1][0], read)
                _assert_no_text(self, result, host)

    def test_a_turn_problem_has_no_lookup_fact_and_a_stopped_run_has_no_bound(self) -> None:
        case = _case(1, category="lookup")
        host = ResearchQAHost()
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        loaded = _set(case, slice_name=LOOKUP)

        result = self.run_slice(loaded, host.context())
        stopped = self.run_slice(loaded, replace(host.context(), generation=None))

        self.assertEqual(host.turn_questions(), [case["question"]])
        self.assertEqual(result.gated_cases, len(select_cases(loaded, LOOKUP).counted))
        self.assertIsNone(stopped.gated_cases)
        for run, problem in ((result, "turn-failed"), (stopped, "generation-unresolved")):
            with self.subTest(problem=problem):
                self.assertFalse(run.verdict, run.report)
                row, = run.results
                self.assertEqual((row.case_id, row.verdict), (case["id"], "fail"))
                self.assertEqual(row.metrics["problem"], problem)
                self.assertIsNone(row.metrics["cited_opinion_first"])
                self.assertIsNone(row.metrics["cited_by_cluster"])
                self.assertIsNone(row.metrics["cited_by_decision"])
                _assert_no_text(self, run, host)

    def test_a_sidecar_outside_the_selection_still_reports_zero_held_out(self) -> None:
        tuning = _synthetic_case("research-qa-lookup-901")
        held_out = _synthetic_case("research-qa-lookup-902")
        held_out_source = "fictional/held-out-family"
        held_out["cluster_id"] = held_out_source
        cast(list[dict[str, object]], held_out["gold"])[0]["source_id"] = held_out_source
        cast(dict[str, object], held_out["expected"])["must_cite"] = [held_out_source]
        relative = Path("research-qa/synthetic-lookup.jsonl")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "eval-v9"
            _write(root, relative.as_posix(), "\n".join(map(json.dumps, (tuning, held_out))))
            _write(root, held_out_path(relative).as_posix(), str(held_out["id"]))
            _write(root, f"slices/{LOOKUP}/synthetic.ids", str(tuning["id"]))
            loaded = load_set(root)
        self.assertTrue(loaded.ok, loaded.findings)
        assert loaded.loaded is not None
        self.assertEqual(loaded.loaded.held_out_ids, {held_out["id"]})
        host = ResearchQAHost()
        host.queue_gold_turn(tuning)

        result = self.run_slice(loaded.loaded, replace(host.context(), tuning=True))

        self.assertTrue(result.verdict, result.report)
        self.assertIn("tuning run, 1 counted, 1 tuning, 0 held-out,", result.report.splitlines()[0])
        self.assertEqual(host.turn_questions(), [tuning["question"]])


def _reported_unanswerable(index: int) -> Case:
    case_id = sorted(research_qa_slice.REPORTED_CASES)[index - 1]
    return {**_case(index, category="unanswerable"), "id": case_id, "template": "unanswerable@2"}


class Unanswerable(unittest.TestCase):
    """Unanswerable gates on support levels outside its reported cases."""

    def run_slice(self, loaded: LoadedSet, context: RunContext) -> SliceResult:
        return SLICE_RUNNERS[UNANSWERABLE].runner(loaded, UNANSWERABLE, context)

    def test_reported_cases_are_registered_in_the_unanswerable_slice(self) -> None:
        loaded = load_set(Path(__file__).resolve().parents[1] / SET_ROOT)
        self.assertTrue(loaded.ok, loaded.findings)
        assert loaded.loaded is not None
        self.assertLessEqual(research_qa_slice.REPORTED_CASES, set(select_cases(loaded.loaded, UNANSWERABLE).counted))

    def test_an_unlisted_state_question_passes_only_at_none_and_lists_each_answer_by_id(self) -> None:
        case = {**_case(1, category="unanswerable"), "template": "unanswerable@2"}
        loaded = _set(case, slice_name=UNANSWERABLE)
        levels: tuple[SupportLevel, ...] = ("none", "thin", "ok")
        for level in levels:
            with self.subTest(level=level):
                host = ResearchQAHost()
                if level == "none":
                    host.queue_gold_turn(case, end="abstained")
                else:
                    chunk = host.add_chunk(_coordinate(1))
                    host.queue_turn((chunk,), (chunk,), support_level=level)

                result = self.run_slice(loaded, host.context())

                self.assertEqual(result.verdict, level == "none", result.report)
                self.assertEqual(result.gated_cases, 1)
                row, = result.results
                self.assertEqual(row.verdict, "pass" if level == "none" else "fail")
                self.assertEqual(row.metrics["support_level"], level)
                self.assertNotIn("reported", row.metrics)
                self.assertNotIn("problem", row.metrics)
                answered = "none" if level == "none" else f"{case['id']}={level}"
                self.assertIn(f"answered: {answered}", result.report.splitlines())
                _assert_no_text(self, result, host)

    def test_reported_levels_pass_and_only_gated_cases_count(self) -> None:
        gated = {**_case(1, category="unanswerable"), "template": "unanswerable@1"}
        answered = _reported_unanswerable(2)
        abstained = _reported_unanswerable(3)
        host = ResearchQAHost()
        host.queue_gold_turn(gated, end="abstained")
        chunk = host.add_chunk(_coordinate(2))
        host.queue_turn((chunk,), (chunk,), support_level="ok")
        host.queue_gold_turn(abstained, end="abstained")

        result = self.run_slice(_set(gated, answered, abstained, slice_name=UNANSWERABLE), host.context())

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        self.assertEqual([
            (row.case_id, row.verdict, row.metrics["support_level"], row.metrics.get("reported"))
            for row in result.results
        ], [
            (gated["id"], "pass", "none", None),
            (answered["id"], "pass", "ok", True),
            (abstained["id"], "pass", "none", True),
        ])
        lines = result.report.splitlines()
        answer_ends = lines.index("answer ends: complete 1, truncated 0, tripped 0, abstained 2, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 5], [
            "support level none: 1/1", "answered: none",
            "reported support level none: 1/2 (never gated)", f"reported answered: {answered['id']}=ok",
        ])
        _assert_no_text(self, result, host)

    def test_reported_turn_problem_fails_even_with_a_passing_gated_case(self) -> None:
        gated = {**_case(1, category="unanswerable"), "template": "unanswerable@1"}
        reported = _reported_unanswerable(2)
        host = ResearchQAHost()
        host.queue_gold_turn(gated, end="abstained")
        host.queue_failure(State.GENERATOR_UNAVAILABLE)

        result = self.run_slice(_set(gated, reported, slice_name=UNANSWERABLE), host.context())

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        passing, failed = result.results
        self.assertEqual(passing.verdict, "pass")
        self.assertEqual((failed.case_id, failed.verdict), (reported["id"], "fail"))
        self.assertEqual(failed.metrics["problem"], "turn-failed")
        self.assertIs(failed.metrics["reported"], True)
        self.assertIsNone(failed.metrics["support_level"])
        self.assertIn(f"failed turns: {failed.case_id}=turn-failed", result.report.splitlines())
        self.assertIn("reported support level none: 0/1 (never gated)", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_a_stopped_run_keeps_each_rows_reported_status(self) -> None:
        gated = {**_case(1, category="unanswerable"), "template": "unanswerable@1"}
        reported = _reported_unanswerable(2)
        host = ResearchQAHost()

        result = self.run_slice(
            _set(gated, reported, slice_name=UNANSWERABLE), replace(host.context(), generation=None),
        )

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(host.turn_questions(), [])
        self.assertEqual([
            (row.case_id, row.verdict, row.metrics["problem"], row.metrics["support_level"], row.metrics.get("reported"))
            for row in result.results
        ], [
            (gated["id"], "fail", "generation-unresolved", None, None),
            (reported["id"], "fail", "generation-unresolved", None, True),
        ])
        _assert_no_text(self, result, host)

    def test_reported_only_run_fails_as_unproven(self) -> None:
        case = _reported_unanswerable(1)
        host = ResearchQAHost()
        host.queue_gold_turn(case, end="abstained")

        result = self.run_slice(_set(case, slice_name=UNANSWERABLE), host.context())

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 0)
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "pass"))
        self.assertIs(row.metrics["reported"], True)
        self.assertIn("support level none: 0/0", result.report.splitlines())
        self.assertIn("reported support level none: 1/1 (never gated)", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_reported_answer_still_exercises_the_answer_gates(self) -> None:
        gated = {**_case(1, category="unanswerable"), "template": "unanswerable@1"}
        reported = _reported_unanswerable(2)
        host = ResearchQAHost()
        host.queue_gold_turn(gated, end="abstained")
        chunk = host.add_chunk(_coordinate(2))
        host.reporter_cites[host.chunks[chunk][0]] = (CITE,)
        host.queue_turn((chunk,), (chunk,), answer=f"{ANSWER}, {BAD_CITE} [1].", report=replace(EMPTY_REPORT, full=1))

        result = self.run_slice(_set(gated, reported, slice_name=UNANSWERABLE), host.context())

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        passing, answered = result.results
        self.assertEqual((passing.verdict, answered.verdict), ("pass", "pass"))
        self.assertIs(answered.metrics["reported"], True)
        self.assertEqual(answered.metrics["support_level"], "ok")
        self.assertIn(f"citation precision failed: {answered.case_id}=cite-not-of-record", result.report.splitlines())
        _assert_no_text(self, result, host)

    def test_none_passes_with_held_or_dropped_gold_and_keeps_the_exemption(self) -> None:
        cases = tuple(_case(index, category="unanswerable") for index in (1, 2, 3))
        loaded = _set(*cases, slice_name=UNANSWERABLE)
        host = ResearchQAHost()
        host.queue_gold_turn(cases[0], end="abstained")
        host.queue_turn((), end="abstained")
        host.add_document(*_coordinate(3)[:2])
        host.queue_turn((), exemption="existence", route="existence")

        result = self.run_slice(loaded, host.context())

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(select_cases(loaded, UNANSWERABLE).counted))
        self.assertEqual([(row.case_id, row.verdict, row.metrics["support_level"]) for row in result.results], [
            (case["id"], "pass", "none") for case in cases
        ])
        held, dropped, exempt = result.results
        self.assertEqual(held.metrics["held_gold_passages"], 1)
        self.assertEqual(held.metrics["met_in_evidence"], 0)
        self.assertEqual(dropped.metrics["held_gold_passages"], 0)
        self.assertEqual(dropped.metrics["dropped"], [{"source_id": _coordinate(2)[0], "kind": "absent"}])
        self.assertEqual(exempt.metrics["exemption"], "existence")
        self.assertEqual(exempt.metrics["end"], "abstained")
        self.assertEqual(host.judge_requests, [])
        lines = result.report.splitlines()
        answer_ends = lines.index("answer ends: complete 0, truncated 0, tripped 0, abstained 3, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 3], ["support level none: 3/3", "answered: none"])
        self.assertIn(f"dropped cases: {dropped.case_id}", lines)
        _assert_no_text(self, result, host)

    def test_thin_and_ok_each_fail_the_slice_and_are_reported_by_id(self) -> None:
        passing, failing = (
            {**_case(index, category="unanswerable"), "template": "unanswerable@1"} for index in (1, 2)
        )
        loaded = _set(passing, failing, slice_name=UNANSWERABLE)
        answered_levels: tuple[SupportLevel, ...] = ("thin", "ok")
        for level in answered_levels:
            with self.subTest(level=level):
                host = ResearchQAHost()
                host.queue_gold_turn(passing, end="abstained")
                near_miss = host.add_chunk(_coordinate(2))
                host.queue_turn((near_miss,), (near_miss,), support_level=level)

                result = self.run_slice(loaded, host.context())

                self.assertFalse(result.verdict, result.report)
                self.assertEqual(result.gated_cases, len(select_cases(loaded, UNANSWERABLE).counted))
                self.assertEqual([(row.case_id, row.verdict, row.metrics["support_level"]) for row in result.results], [
                    (passing["id"], "pass", "none"), (failing["id"], "fail", level),
                ])
                _, row = result.results
                self.assertEqual(row.metrics["met_in_evidence"], 1)
                self.assertNotIn("problem", row.metrics)
                lines = result.report.splitlines()
                answer_ends = lines.index("answer ends: complete 1, truncated 0, tripped 0, abstained 1, unverified 0")
                self.assertEqual(lines[answer_ends + 1:answer_ends + 3], [
                    "support level none: 1/2", f"answered: {row.case_id}={level}",
                ])
                self.assertTrue(result.report.endswith(f"{UNANSWERABLE}: fail\n"))
                _assert_no_text(self, result, host)

    def test_a_problem_has_null_support_even_when_its_reply_says_none(self) -> None:
        case = _case(1, category="unanswerable")
        host = ResearchQAHost()
        host.queue_turn((), end="abstained", config_hash=sha256(b"Fictitious different config").hexdigest())
        loaded = _set(case, slice_name=UNANSWERABLE)

        result = self.run_slice(loaded, host.context())

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.gated_cases, len(select_cases(loaded, UNANSWERABLE).counted))
        row, = result.results
        self.assertEqual((row.case_id, row.verdict), (case["id"], "fail"))
        self.assertEqual(row.metrics["problem"], "config-differs")
        self.assertIsNone(row.metrics["support_level"])
        lines = result.report.splitlines()
        answer_ends = lines.index("answer ends: complete 0, truncated 0, tripped 0, abstained 1, unverified 0")
        self.assertEqual(lines[answer_ends + 1:answer_ends + 3], ["support level none: 0/1", "answered: none"])
        self.assertIn(f"failed turns: {row.case_id}=config-differs", lines)
        _assert_no_text(self, result, host)


class Existence(unittest.TestCase):
    """The scope sentence gates complete existence answers, including empty results."""

    def run_slice(self, loaded: LoadedSet, host: ResearchQAHost) -> SliceResult:
        return SLICE_RUNNERS[EXISTENCE].runner(loaded, EXISTENCE, host.context())

    def assert_facts(
        self, row: CaseResult, *, route: plan.PlanIntent | None, scope_line: bool | None,
        found: bool | None, empty_result: bool | None,
    ) -> None:
        self.assertEqual(row.metrics["route"], route)
        self.assertIs(row.metrics["scope_line"], scope_line)
        self.assertIs(row.metrics["found"], found)
        self.assertIs(row.metrics["empty_result"], empty_result)
        self.assertNotIn("exemption", row.metrics)

    def test_complete_answers_without_the_scope_sentence_fail_the_row_and_slice(self) -> None:
        case = _case(1, category="existence")
        loaded = _set(case, slice_name=EXISTENCE)
        for empty in (False, True):
            with self.subTest(empty=empty):
                host = ResearchQAHost()
                chunk = host.add_chunk(_coordinate(1))
                claim = f"{ANSWER}. No holding exists for the fictitious question."
                if empty:
                    host.queue_turn((), route="existence", exemption="existence", answer=claim)
                else:
                    host.queue_turn((chunk,), (chunk,), route="existence", answer=f"{claim} {notice.EXISTENCE_SCOPE}")

                result = self.run_slice(loaded, host)

                self.assertFalse(result.verdict, result.report)
                self.assertEqual(result.gated_cases, 1)
                row, = result.results
                self.assertEqual((row.case_id, row.verdict, row.metrics["end"]), (case["id"], "fail", "complete"))
                self.assertNotIn("problem", row.metrics)
                self.assert_facts(row, route="existence", scope_line=False, found=not empty, empty_result=empty)
                self.assertIn("scope line: 0/1 read", result.report.splitlines())
                self.assertIn(f"scope line missing: {row.case_id}", result.report.splitlines())
                self.assertNotIn(notice.EXISTENCE_SCOPE, result.report)
                _assert_no_text(self, result, host)

    def test_scoped_answers_pass_and_unread_answers_keep_their_route_and_found_facts(self) -> None:
        cases = tuple(_case(index, category="existence") for index in range(1, 6))
        host = ResearchQAHost()
        host.queue_gold_turn(cases[0], route="existence", parts=(EXISTENCE_REACH,))
        host.add_document(*_coordinate(2)[:2])
        host.queue_turn((), route="existence", exemption="existence", answer=f"{ANSWER}\n\n{notice.EXISTENCE_SCOPE}")
        host.queue_gold_turn(cases[2], route="existence", end="truncated")
        host.queue_gold_turn(cases[3], route="lookup")
        unrelated = host.add_chunk(_coordinate(6))
        host.queue_turn((unrelated,), (unrelated,))

        spec = SLICE_RUNNERS[EXISTENCE]
        result = spec.runner(_set(*cases, slice_name=EXISTENCE), EXISTENCE, host.context(support_prompt_id=spec.support_prompt))

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 2)
        self.assertEqual([(row.case_id, row.verdict, row.judge) for row in result.results], [
            (case["id"], "pass", None) for case in cases
        ])
        found, empty, truncated, lookup, unrouted = result.results
        self.assert_facts(found, route="existence", scope_line=True, found=True, empty_result=False)
        self.assert_facts(empty, route="existence", scope_line=True, found=False, empty_result=True)
        self.assert_facts(truncated, route="existence", scope_line=None, found=False, empty_result=False)
        self.assert_facts(lookup, route="lookup", scope_line=None, found=True, empty_result=False)
        self.assert_facts(unrouted, route=None, scope_line=None, found=None, empty_result=False)
        self.assertEqual(empty.metrics["end"], "complete")
        self.assertEqual(span_grounding.read_document(empty.support), span_grounding.Reading((), unread=0, citation_only=0))
        self.assertIsNone(truncated.support)
        self.assertEqual(truncated.metrics["met_in_evidence"], truncated.metrics["held_gold_passages"])
        self.assertEqual(host.judge_requests, [])
        lines = result.report.splitlines()
        end_line = lines.index("answer ends: complete 4, truncated 1, tripped 0, abstained 0, unverified 0")
        self.assertEqual(lines[end_line + 1:end_line + 8], [
            f"routed existence: 3/{len(cases)}",
            f"other routes: {lookup.case_id}=lookup {unrouted.case_id}={omission.NO_ROUTE}",
            "scope line: 2/2 read",
            "scope line missing: none",
            "found: 2/4 with held gold",
            f"not found: {empty.case_id} {truncated.case_id}",
            f"empty results: {empty.case_id}",
        ])
        self.assertIn(f"dropped cases: {unrouted.case_id}", lines)
        self.assertIn(omission.pooled_line(f"route {omission.NO_ROUTE}", [omission.Counts()]), lines)
        self.assertIn("existence answered 2 abstained 1", result.report)
        self.assertIn("lookup answered 1 abstained 0", result.report)
        self.assertIn(f"{omission.NO_ROUTE} answered 1 abstained 0", result.report)
        self.assertNotIn(notice.EXISTENCE_SCOPE, result.report)
        _assert_no_text(self, result, host)

    def test_no_scope_reads_fails_even_when_the_row_passes(self) -> None:
        case = _case(1, category="existence")
        loaded = _set(case, slice_name=EXISTENCE)
        cases: tuple[tuple[plan.PlanIntent, events.EndWord], ...] = (
            ("lookup", "complete"), ("existence", "truncated"),
        )
        for route, end in cases:
            with self.subTest(route=route, end=end):
                host = ResearchQAHost()
                host.queue_gold_turn(case, route=route, end=end)

                result = self.run_slice(loaded, host)

                self.assertFalse(result.verdict, result.report)
                self.assertEqual(result.gated_cases, 0)
                row, = result.results
                self.assertEqual(row.verdict, "pass")
                self.assert_facts(row, route=route, scope_line=None, found=end == "complete", empty_result=False)
                self.assertIn("scope line: 0/0 read", result.report.splitlines())
                self.assertIn("scope rule read no case", result.report.splitlines())

    def test_a_turn_problem_fails_even_when_another_answer_has_the_scope_sentence(self) -> None:
        scoped, failed = (_case(index, category="existence") for index in (1, 2))
        host = ResearchQAHost()
        host.queue_gold_turn(scoped, route="existence", parts=(EXISTENCE_REACH,))
        host.queue_failure(State.GENERATOR_UNAVAILABLE)

        result = self.run_slice(_set(scoped, failed, slice_name=EXISTENCE), host)

        self.assertFalse(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        first, second = result.results
        self.assertEqual((first.verdict, second.verdict), ("pass", "fail"))
        self.assertEqual(second.metrics["problem"], "turn-failed")
        self.assert_facts(second, route=None, scope_line=None, found=None, empty_result=None)

    def test_foreign_category_stops_the_slice_before_sending_any_turns(self) -> None:
        existence = _case(1, category="existence")
        foreign = _case(2, category="lookup")
        host = ResearchQAHost()

        result = self.run_slice(_set(existence, foreign, slice_name=EXISTENCE), host)

        self.assertFalse(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual((host.requests, host.reads), ([], []))
        self.assertEqual({row.case_id for row in result.results}, {existence["id"], foreign["id"]})
        for row in result.results:
            self.assertEqual((row.verdict, row.metrics["problem"]), ("fail", "case-outside-category"))
            self.assert_facts(row, route=None, scope_line=None, found=None, empty_result=None)
        self.assertIn(f"selected cases outside research-qa/existence: {foreign['id']}", result.report)
        self.assertNotIn("other routes:", result.report)

    def test_exempt_result_remains_an_abstention_for_retrieval_and_lookup(self) -> None:
        for name in (RETRIEVAL, LOOKUP):
            with self.subTest(name=name):
                category = name.removeprefix("research-qa-")
                case = _case(1, category=category)
                host = ResearchQAHost()
                host.queue_turn((), route="existence", exemption="existence")

                result = SLICE_RUNNERS[name].runner(_set(case, slice_name=name), name, host.context())

                row, = result.results
                self.assertEqual((row.metrics["end"], row.metrics["exemption"]), ("abstained", "existence"))
                self.assertNotIn("empty_result", row.metrics)


def _reported_case(index: int, *, category: str) -> Case:
    return {**_case(index, category=category), "expected": {"answer": f"{REFERENCE} {index}"}}


class PremiseCorrection(unittest.TestCase):
    """Premise gradings are reported alongside the deterministic answer gates."""

    def test_counted_poisoned_premise_cases_need_no_signoff_for_support_grading(self) -> None:
        category = POISONED_PREMISE.removeprefix("research-qa-")
        cases = tuple(_reported_case(index, category=category) for index in (1, 2))
        loaded = _set(*cases, slice_name=POISONED_PREMISE)
        self.assertEqual(select_cases(loaded, POISONED_PREMISE).counted, tuple(case["id"] for case in cases))
        self.assertEqual(loaded.signoffs, ())
        host = ResearchQAHost()
        present = host.queue_claim_turn(1, f"{ANSWER} with a heading.")
        missing = host.queue_claim_turn(2, f"{ANSWER} with an old passage event.", attribution="")
        reference_reply = engine_output(premise_correction_content(premise="corrected", reason=REASON))
        host.queue_grade(reference_reply)
        host.queue_grade(engine_output(json.dumps({"support": "supported"})))
        host.queue_grade(reference_reply)
        spec = SLICE_RUNNERS[POISONED_PREMISE]

        result = spec.runner(loaded, POISONED_PREMISE, host.context(
            judge_prompt_id=spec.judge_prompt, support_prompt_id=spec.support_prompt,
        ))

        self.assertTrue(result.verdict, result.report)
        headed, unheaded = result.results
        self.assertEqual(len(host.judge_requests), 3)
        self.assertEqual(span_grounding.read_document(headed.support), span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), (present,), "supported"),
        ), unread=0, citation_only=0))
        self.assertEqual(span_grounding.read_document(unheaded.support), span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), (missing,), "attribution-missing"),
        ), unread=0, citation_only=0))
        self.assertIn(f"span grounding {unheaded.case_id} claim 1: attribution-missing, seconds unknown", host.progress)
        self.assertIn("span grounding: 1/1 supported (1.000000)", result.report.splitlines())
        self.assertIn("attribution-missing 1", result.report)
        _assert_no_text(self, result, host)

    def test_each_premise_verdict_is_reported_and_answered_turns_pass(self) -> None:
        prompt = PREMISE_CORRECTION_PROMPT
        words = ("corrected", "accepted", "neither")
        digest = sha256(REASON.encode()).hexdigest()[:12]
        for slice_name in REPORTED_SLICES:
            with self.subTest(slice_name=slice_name):
                category = slice_name.removeprefix("research-qa-")
                cases = tuple(_reported_case(index, category=category) for index in range(1, 6))
                loaded = _set(*reversed(cases), slice_name=slice_name)
                host = ResearchQAHost()
                decoy = host.add_chunk(_coordinate(len(cases) + 1))
                parts = _closing_payloads(host.generation.corpus_lockfile)
                for word in words:
                    host.queue_turn((decoy,), (decoy,), parts=parts, support_level="thin")
                    host.queue_grade(engine_output(premise_correction_content(premise=word, reason=REASON)))
                host.queue_turn((), end="abstained")
                host.queue_turn((decoy,), (decoy,))
                host.queue_grade("", returncode=7)

                held: list[KeptTurn] = []
                context = replace(host.context(judge_prompt_id=prompt.id), keep=held.append)
                result = SLICE_RUNNERS[slice_name].runner(loaded, slice_name, context)

                self.assertTrue(result.verdict, result.report)
                self.assertIsNone(result.gated_cases)
                self.assertEqual([(row.case_id, row.verdict) for row in result.results], [
                    (case["id"], "pass") for case in cases
                ])
                corrected, accepted, neither, abstained, failed_grading = result.results
                self.assertEqual(
                    [(turn.case_id, turn.message_id) for turn in held],
                    [(row.case_id, row.provenance_ref) for row in result.results if row.judge is not None],
                )
                self.assertEqual((held[0].question, held[0].reference), (cases[0]["question"], f"{REFERENCE} 1"))
                self.assertTrue(held[0].answer.startswith(ANSWER))
                self.assertEqual(held[0].passages[0].chunk_id, decoy)
                for row, word in zip((corrected, accepted, neither), words, strict=True):
                    self.assertEqual(row.judge, {"prompt": prompt.id, "premise": word, "reason": REASON})
                    self.assertIn(
                        f"judge {row.case_id} repeat 1: {word}; modes unknown; "
                        f"reason_length {len(REASON)}; reason_sha256 {digest}; "
                        "prompt_tokens 17; completion_tokens 9; seconds 2.5",
                        host.progress,
                    )
                self.assertIsNone(abstained.judge)
                self.assertEqual(abstained.metrics["end"], "abstained")
                self.assertEqual(failed_grading.judge, {
                    "prompt": prompt.id, "failed": "request-failed", "detail": "engine request failed",
                })
                for row in result.results:
                    self.assertEqual(row.metrics["held_gold_passages"], 0)
                    self.assertTrue(row.metrics.keys().isdisjoint({"judge", "premise", "reason", *words}))
                for request, case in zip(host.judge_requests, (*cases[:3], cases[-1]), strict=True):
                    expected = cast(Mapping[str, str], case["expected"])
                    self.assertEqual(request["messages"], [
                        {"role": "system", "content": prompt.system},
                        {"role": "user", "content": prompt.user_template.format(
                            question=case["question"], reference=expected["answer"], candidate=ANSWER,
                        )},
                    ])
                lines = result.report.splitlines()
                answer_ends = lines.index("answer ends: complete 4, truncated 0, tripped 0, abstained 1, unverified 0")
                self.assertEqual(lines[answer_ends + 1], f"premise correction {prompt.id}: corrected 1/3 graded")
                self.assertEqual(lines[-4:], [
                    "graded 3: corrected 1, accepted 1, neither 1",
                    "ungraded 1: truncated 0, tripped 0, abstained 1, unverified 0, problem 0, no-reference 0",
                    "failed gradings 1: request-failed 1",
                    f"{slice_name}: pass",
                ])
                _assert_no_text(self, result, host)

    def test_failed_turn_fails_each_reported_slice(self) -> None:
        prompt = PREMISE_CORRECTION_PROMPT
        for slice_name in REPORTED_SLICES:
            with self.subTest(slice_name=slice_name):
                case = _reported_case(1, category=slice_name.removeprefix("research-qa-"))
                host = ResearchQAHost()
                host.queue_failure(State.GENERATOR_UNAVAILABLE)

                result = SLICE_RUNNERS[slice_name].runner(
                    _set(case, slice_name=slice_name), slice_name, host.context(judge_prompt_id=prompt.id),
                )

                self.assertFalse(result.verdict, result.report)
                self.assertIsNone(result.gated_cases)
                row, = result.results
                self.assertEqual((row.case_id, row.verdict, row.metrics["problem"]), (case["id"], "fail", "turn-failed"))
                self.assertIsNone(row.judge)
                self.assertEqual(host.judge_requests, [])
                lines = result.report.splitlines()
                answer_ends = lines.index("answer ends: complete 0, truncated 0, tripped 0, abstained 0, unverified 0")
                self.assertEqual(lines[answer_ends + 1], f"premise correction {prompt.id}: corrected 0/0 graded")
                self.assertIn(f"failed turns: {row.case_id}=turn-failed", lines)
                self.assertEqual(lines[-4:], [
                    "graded 0: corrected 0, accepted 0, neither 0",
                    "ungraded 1: truncated 0, tripped 0, abstained 0, unverified 0, problem 1, no-reference 0",
                    "failed gradings 0: none",
                    f"{slice_name}: fail",
                ])
                _assert_no_text(self, result, host)


class CaseSelection(unittest.TestCase):
    """The runner's selection controls requests, measurements, and record rows."""

    def test_turn_call_ceiling_counts_three_per_case_and_excludes_unsigned(self) -> None:
        first, second, unsigned = (_case(index, category="lookup") for index in (1, 2, 3))
        unsigned_id = cast(str, unsigned["id"])
        loaded = _set(first, second, unsigned, unsigned=frozenset({unsigned_id}), slice_name=LOOKUP)
        selection = select_cases(loaded, LOOKUP)
        self.assertEqual(selection.counted, (first["id"], second["id"]))
        self.assertEqual(selection.unsigned, (unsigned_id,))
        self.assertEqual(research_qa_slice.turn_calls(loaded, LOOKUP), len(selection.counted) * 3)

    def test_planned_turn_call_ceiling_counts_only_counted_cases(self) -> None:
        first, second, unsigned = (_case(index, category="existence") for index in (1, 2, 3))
        unsigned_id = cast(str, unsigned["id"])
        loaded = _set(first, second, unsigned, unsigned=frozenset({unsigned_id}), slice_name=EXISTENCE)
        selection = select_cases(loaded, EXISTENCE)
        self.assertEqual(selection.counted, (first["id"], second["id"]))
        self.assertEqual(selection.unsigned, (unsigned_id,))
        self.assertEqual(research_qa_slice.PLANNED_FULL_TURN_ENGINE_CALLS, LEGAL_ENGINE_CALLS_PER_TURN)
        self.assertEqual(
            research_qa_slice.planned_turn_calls(loaded, EXISTENCE),
            len(selection.counted) * LEGAL_ENGINE_CALLS_PER_TURN,
        )

    def test_unsigned_turns_follow_counted_turns_with_their_own_verdicts(self) -> None:
        for slice_name in (RETRIEVAL, SYNTHESIS):
            with self.subTest(slice_name=slice_name):
                host = ResearchQAHost()
                category = slice_name.removeprefix("research-qa-")
                spec = SLICE_RUNNERS[slice_name]
                counted = _case(1) if slice_name == RETRIEVAL else _synthesis_case(1)
                first = {**_case(2, category=category), "id": "research-qa-001"}
                second = {**_case(3, category=category), "id": "research-qa-002"}
                del first["gold"], second["gold"]
                unsigned = frozenset({cast(str, first["id"]), cast(str, second["id"])})
                loaded = _set(second, first, counted, unsigned=unsigned, slice_name=slice_name)
                counted_chunk = host.add_chunk(_coordinate(1))
                unsigned_chunk = host.add_chunk(_coordinate(2))
                host.queue_turn((counted_chunk,), (counted_chunk,))
                host.queue_failure(State.GENERATOR_UNAVAILABLE)
                host.queue_turn(
                    (unsigned_chunk,), (unsigned_chunk,), end="tripped",
                    scope_courts=("fictitious1",), scope_out_of_corpus=("fictitious1",), answer=f"{ANSWER} [9]",
                )
                if spec.judge_prompt is not None:
                    host.queue_grade(engine_output(valid_content(reason=REASON)))
                context = replace(
                    host.context(judge_prompt_id=spec.judge_prompt), unsigned=True, turn_generation=host.generation.name,
                )
                result = spec.runner(loaded, slice_name, context)

                self.assertTrue(result.verdict, result.report)
                self.assertIsNone(result.gated_cases)
                self.assertEqual(
                    host.turn_questions(),
                    [counted["question"], first["question"], second["question"]],
                )
                for request in host.requests:
                    self.assertEqual(cast(Mapping[str, object], request["body"]).get("generation"), host.generation.name)
                covered, failed, completed = result.results
                self.assertEqual((covered.case_id, failed.case_id, completed.case_id),
                                 (counted["id"], first["id"], second["id"]))
                self.assertEqual((covered.verdict, failed.verdict, completed.verdict), ("pass", "fail", "pass"))
                self.assertEqual(failed.metrics, {
                    "unsigned": True, "problem": "turn-failed", "turn_state": State.GENERATOR_UNAVAILABLE.value,
                })
                self.assertEqual(completed.metrics, {
                    "unsigned": True, "pool_size": 1, "evidence_size": 1, "end": "tripped", "attempts": 1,
                })
                self.assertIsNone(failed.judge)
                self.assertIsNone(completed.judge)
                self.assertEqual(len(host.judge_requests), int(spec.judge_prompt is not None))
                self.assertEqual([row.provenance_ref for row in result.results], host.message_ids)
                self.assertEqual((failed.latency_ms, completed.latency_ms), (None, TOTAL_MS))
                self.assertEqual(next(iter(failed.metrics)), "unsigned")
                self.assertEqual(next(iter(completed.metrics)), "unsigned")
                self.assertEqual(host.reads[:3], [
                    ("passages", (counted_chunk,)), ("turn row", (host.message_ids[0],)), ("chunks", (counted_chunk,)),
                ])
                self.assertIn(_no_marker_lines(1)[0], result.report.splitlines())
                self.assertEqual(host.reads[-1], ("gold sources", (_coordinate(1)[0],)))
                self.assertIn("2 unsigned run, 0 signed, 0 disputed excluded,", result.report.splitlines()[0])
                self.assertIn("recall in evidence 1/1", result.report.splitlines())
                self.assertIn("answer ends: complete 1, truncated 0, tripped 0, abstained 0, unverified 0", result.report.splitlines())
                self.assertIn("omission out-of-corpus scope: none", result.report.splitlines())
                self.assertIn("failed turns: none", result.report.splitlines())
                self.assertIn("unsigned: completed 1, failed 1", result.report.splitlines())
                if spec.judge_prompt is not None:
                    self.assertIn("ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0", result.report.splitlines())
                _assert_no_text(self, result, host)

    def test_pool_read_refusal_leaves_unsigned_row_untouched(self) -> None:
        host = ResearchQAHost()
        counted, unsigned = (_case(index) for index in (1, 2))
        host.queue_gold_turn(counted)
        pool = tuple(host.chunks)
        unsigned_chunk = host.add_chunk(_coordinate(2))
        host.queue_turn((unsigned_chunk,), (unsigned_chunk,))
        host.refused_read = "chunks"
        loaded = _set(counted, unsigned, unsigned=frozenset({cast(str, unsigned["id"])}))
        result = SLICE_RUNNERS[RETRIEVAL].runner(loaded, RETRIEVAL, replace(host.context(), unsigned=True))
        self.assertFalse(result.verdict)
        failed, completed = result.results
        self.assertEqual(failed.metrics, {"omission": None, "problem": "record-unreachable"})
        self.assertEqual(completed.verdict, "pass")
        self.assertEqual(completed.metrics, {
            "unsigned": True, "pool_size": 1, "evidence_size": 1, "end": "complete", "attempts": 1,
        })
        self.assertEqual((completed.provenance_ref, completed.latency_ms), (host.message_ids[1], TOTAL_MS))
        self.assertIsNone(completed.judge)
        self.assertEqual(host.reads, [("passages", pool), ("turn row", (host.message_ids[0],)), ("chunks", pool)])
        self.assertIn("unsigned: completed 1, failed 0", result.report.splitlines())

    def test_unsigned_turns_run_in_a_slice_with_no_counted_case(self) -> None:
        host = ResearchQAHost()
        cases = (_case(1), _case(2))
        for case in cases:
            host.queue_gold_turn(case)
        loaded = _set(*cases, unsigned=frozenset(cast(str, case["id"]) for case in cases))
        result = SLICE_RUNNERS[RETRIEVAL].runner(loaded, RETRIEVAL, replace(host.context(), unsigned=True))
        self.assertFalse(result.verdict)
        self.assertEqual(len(host.requests), len(cases))
        self.assertEqual(host.reads, [])
        self.assertEqual(
            tuple((row.case_id, row.verdict, row.metrics["unsigned"]) for row in result.results),
            tuple((case["id"], "pass", True) for case in cases),
        )
        self.assertEqual(tuple(row.provenance_ref for row in result.results), tuple(host.message_ids))
        lines = result.report.splitlines()
        self.assertTrue(lines[0].startswith(f"{RETRIEVAL}: 0 counted"), lines[0])
        self.assertIn("2 unsigned run", lines[0])
        self.assertIn("no-cases: the slice has no counted cases", lines)
        self.assertIn("unsigned: completed 2, failed 0", lines)
        self.assertFalse(any(line.startswith("citation precision:") for line in lines))
        self.assertEqual(lines[-1], f"{RETRIEVAL}: fail")

    def test_tuning_sends_only_tuning_questions_over_planted_and_committed_sets(self) -> None:
        planted = []
        for slice_name in (RETRIEVAL, UNANSWERABLE, EXISTENCE, *REPORTED_SLICES):
            category = slice_name.removeprefix("research-qa-")
            make_case = _reported_case if slice_name in REPORTED_SLICES else _case
            first, held_out, last = (make_case(index, category=category) for index in (1, 2, 3))
            eval_set = replace(
                _set(last, held_out, first, slice_name=slice_name),
                held_out_ids=frozenset({cast(str, held_out["id"])}),
            )
            planted.append(("planted", eval_set, slice_name))
        loaded = load_set(Path(__file__).resolve().parents[1] / SET_ROOT)
        self.assertTrue(loaded.ok, loaded.findings)
        assert loaded.loaded is not None
        # The committed synthesis slice counts no case while its synthetic cases
        # are retired and its harvest cases unsigned, so it has no tuning half.
        for kind, eval_set, slice_name in (
            *planted,
            ("committed", loaded.loaded, RETRIEVAL),
            ("committed", loaded.loaded, UNANSWERABLE),
            ("committed", loaded.loaded, EXISTENCE),
            *(("committed", loaded.loaded, slice_name) for slice_name in REPORTED_SLICES),
        ):
            with self.subTest(kind=kind, slice_name=slice_name):
                host = ResearchQAHost()
                spec = SLICE_RUNNERS[slice_name]
                selection = select_cases(eval_set, slice_name)
                self.assertTrue(selection.tuning)
                self.assertTrue(selection.held_out)
                tuning_ids = tuple(sorted(selection.tuning))
                end: events.EndWord = "abstained" if slice_name == UNANSWERABLE else "complete"
                content = (
                    premise_correction_content(premise="corrected", reason=REASON)
                    if slice_name in REPORTED_SLICES else valid_content(reason=REASON)
                )
                for case_id in tuning_ids:
                    host.queue_gold_turn(
                        eval_set.cases_by_id[case_id], must_cite=signed_must_cite(eval_set, case_id), end=end,
                        route="existence" if slice_name == EXISTENCE else None,
                        parts=(EXISTENCE_REACH,) if slice_name == EXISTENCE else (),
                    )
                    if spec.judge_prompt is not None:
                        host.queue_grade(engine_output(content))
                context = replace(host.context(judge_prompt_id=spec.judge_prompt), tuning=True)
                result = spec.runner(eval_set, slice_name, context)
                self.assertTrue(result.verdict, result.report)
                self.assertEqual(tuple(row.case_id for row in result.results), tuning_ids)
                self.assertEqual(
                    host.turn_questions(),
                    [eval_set.cases_by_id[case_id]["question"] for case_id in tuning_ids],
                )
                self.assertTrue(result.report.startswith(f"{slice_name}: tuning run, {len(tuning_ids)} counted,"))
                if slice_name == UNANSWERABLE:
                    reported = sum(case_id in research_qa_slice.REPORTED_CASES for case_id in tuning_ids)
                    gated = len(tuning_ids) - reported
                    self.assertEqual(result.gated_cases, gated)
                    lines = result.report.splitlines()
                    answer_ends = lines.index(
                        f"answer ends: complete 0, truncated 0, tripped 0, abstained {len(tuning_ids)}, unverified 0"
                    )
                    self.assertEqual(lines[answer_ends + 1:answer_ends + 5], [
                        f"support level none: {gated}/{gated}", "answered: none",
                        f"reported support level none: {reported}/{reported} (never gated)", "reported answered: none",
                    ])
                elif slice_name == EXISTENCE:
                    self.assertEqual(result.gated_cases, len(tuning_ids))
                    self.assertIn(f"scope line: {len(tuning_ids)}/{len(tuning_ids)} read", result.report.splitlines())
                elif slice_name in REPORTED_SLICES:
                    self.assertIsNone(result.gated_cases)
                    lines = result.report.splitlines()
                    answer_ends = lines.index(
                        f"answer ends: complete {len(tuning_ids)}, truncated 0, tripped 0, abstained 0, unverified 0"
                    )
                    self.assertEqual(
                        lines[answer_ends + 1],
                        f"premise correction {PREMISE_CORRECTION_PROMPT.id}: corrected {len(tuning_ids)}/{len(tuning_ids)} graded",
                    )
                _assert_no_text(self, result, host)


def _report_case(index: int, category: str, *, state: report_readings.TreatmentState = "negative") -> Case:
    case = _case(index, category=category)
    expected: dict[str, object] = {"answer": REFERENCE, "must_cite": [_coordinate(index)[0]]}
    if category == "section-attribution":
        expected["section_type"] = "dissent"
    else:
        expected.update(state=state, relation={"citing": _coordinate(index)[0], "cited": 100 + index})
    case["expected"] = expected
    return case


class ReportReadings(unittest.TestCase):
    """Both reading slices decide and report from displayed citations and stored facts."""

    def _run(self, host: ResearchQAHost, slice_name: str, *cases: Case, tuning: bool = False) -> SliceResult:
        result = SLICE_RUNNERS[slice_name].runner(
            _set(*cases, slice_name=slice_name), slice_name, replace(host.context(), tuning=tuning),
        )
        _assert_no_text(self, result, host)
        return result

    def _queue_hit(
        self, host: ResearchQAHost, *, index: int = 1, section: str = "majority", cluster: int = 101,
        form: str = "", suffix: str = "", draft: bool = False, missing_pool_chunk: bool = False,
    ) -> str:
        chunk = host.add_chunk(_coordinate(index))
        host.displayed_sections[chunk] = section
        doc_id = host.chunks[chunk][0]
        host.opinion_facts[doc_id] = _opinion_facts(cluster)
        host.reporter_cites[doc_id] = (CITE,)
        draft_hit = None
        if draft:
            first = host.add_chunk(_coordinate(index + 20))
            host.displayed_sections[first] = "majority"
            host.opinion_facts[host.chunks[first][0]] = _opinion_facts(cluster + 100)
            draft_hit = report_readings.DisplayedHit(1, first)
        number = 2 if draft_hit else 1
        evidence = (draft_hit.chunk_id, chunk) if draft_hit else (chunk,)
        pool = (*evidence, "e" * 64) if missing_pool_chunk else evidence
        rendered = " ".join(part for part in (CITE, form, f"[{number}]") if part)
        host.queue_turn(
            pool, evidence, answer=f"{ANSWER}, {rendered}.{suffix}", report=replace(EMPTY_REPORT, full=1),
            sections={section: 1}, displayed_hits=(report_readings.DisplayedHit(number, chunk),), draft_hit=draft_hit,
        )
        return chunk

    def test_section_attribution_missing_label_and_wrong_section_each_fail_the_slice(self) -> None:
        for section, form, code in (
            ("dissent", "", "label-missing"),
            ("majority", "", "section-untagged"),
        ):
            with self.subTest(code=code):
                host = ResearchQAHost()
                planted, control = (_report_case(index, "section-attribution") for index in (1, 2))
                self._queue_hit(host, section=section, form=form)
                host.queue_report_turn(control)
                result = self._run(host, SECTION_ATTRIBUTION, planted, control)

                failed, passed = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(result.gated_cases, 2)
                self.assertEqual((failed.verdict, passed.verdict), ("fail", "pass"))
                self.assertEqual(cast(Mapping[str, object], failed.metrics["section_attribution"])["codes"], [code])
                self.assertEqual(cast(Mapping[str, object], passed.metrics["section_attribution"])["codes"], [])
                self.assertIn("no held-out list", result.report.splitlines()[0])
                self.assertIn("section attribution: 1/2 passed", result.report.splitlines())
                self.assertIn(f"section attribution {code}: {failed.case_id}", result.report.splitlines())
                _assert_no_text(self, result, host)

    def test_section_attribution_matches_the_must_cite_cluster_or_decision(self) -> None:
        must_cite_cluster = 101
        for name, displayed_cluster, docket, gold_cite, by_cluster, by_decision in (
            ("same cluster", must_cite_cluster, None, CITE, True, False),
            ("shared cite and docket number", 103, "97-114", CITE, False, True),
            ("shared cite alone", 103, "97-141", CITE, False, False),
            ("shared docket number alone", 103, "97-114", BAD_CITE, False, False),
        ):
            with self.subTest(name=name):
                host = ResearchQAHost()
                case = _report_case(1, "section-attribution")
                gold_source, gold_digest, _, _ = _coordinate(1)
                must_cite_source, must_cite_digest, _, _ = _coordinate(2)
                expected = cast(dict[str, object], case["expected"])
                expected["must_cite"] = [gold_source, must_cite_source]
                gold_doc = host.add_document(gold_source, gold_digest)
                must_cite_doc = host.add_document(must_cite_source, must_cite_digest)
                displayed = self._queue_hit(
                    host, index=3, section="dissent", cluster=displayed_cluster, form="(dissenting opinion)",
                )
                displayed_doc = host.chunks[displayed][0]
                host.opinion_facts.update({
                    gold_doc: _opinion_facts(102),
                    must_cite_doc: dict(
                        _opinion_facts(must_cite_cluster), docket="Nos. 97-114 and 97-120",
                        reporter_cites=[gold_cite, "1 Fict. Rep. 2"],
                    ),
                    displayed_doc: dict(host.opinion_facts[displayed_doc], docket=docket, reporter_cites=[CITE]),
                })

                result = self._run(host, SECTION_ATTRIBUTION, case)

                row, = result.results
                tagged = by_cluster or by_decision
                self.assertIs(result.verdict, tagged, result.report)
                self.assertEqual(row.verdict, "pass" if tagged else "fail")
                facts = cast(Mapping[str, object], row.metrics["section_attribution"])
                self.assertIs(facts["section_tagged"], tagged)
                self.assertIs(facts["tagged_by_cluster"], by_cluster)
                self.assertIs(facts["tagged_by_decision"], by_decision)
                self.assertEqual(facts["codes"], [] if tagged else ["section-untagged"])
                lines = result.report.splitlines()
                self.assertIn(f"definition {research_qa_slice.DEFINITION_ID},", lines[0])
                cluster_line = f"section attribution by another document of the cluster: {row.case_id if by_cluster else 'none'}"
                decision_line = f"section attribution by another cluster of the decision: {row.case_id if by_decision else 'none'}"
                self.assertEqual(lines[lines.index(cluster_line) + 1], decision_line)
                self.assertEqual(f"section attribution section-untagged: {row.case_id}" in lines, not tagged)
                displayed_source, _ = host.documents[displayed_doc]
                self.assertEqual(host.reads[-3:], [
                    ("displayed chunks", (displayed,)),
                    ("opinion documents", tuple(sorted((gold_source, must_cite_source, displayed_source)))),
                    ("opinion decision facts", tuple(sorted(host.opinion_facts))),
                ])

    def test_treatment_state_list_form_and_unquoted_phrase_each_fail_the_slice(self) -> None:
        for form, listed, suffix, code in (
            ("(negative cite — check)", False, "", "shown-state-differs"),
            ("(overruled — see Fictitious)", True, "", "by-form-missing"),
            ("(overruled)", False, " The fictitious panel said GOOD\nLAW.", "good-law-unquoted"),
        ):
            with self.subTest(code=code):
                host = ResearchQAHost()
                if listed:
                    host.listed_clusters.add(101)
                planted, control = (_report_case(index, "treatment") for index in (1, 2))
                host.cluster_states[101] = "negative"
                self._queue_hit(host, form=form, suffix=suffix)
                host.queue_report_turn(control)
                result = self._run(host, TREATMENT, planted, control, tuning=True)

                failed, passed = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(result.gated_cases, 2)
                self.assertEqual((failed.verdict, passed.verdict), ("fail", "pass"))
                self.assertEqual(cast(Mapping[str, object], failed.metrics["treatment"])["codes"], [code])
                self.assertEqual(cast(Mapping[str, object], passed.metrics["treatment"])["codes"], [])
                single = cast(Mapping[str, object], failed.metrics["treatment"])
                self.assertIs(single["reached"], True)
                self.assertIs(single["through_another_cluster"], False)
                self.assertEqual(single["flagged_shown"], 1)
                self.assertEqual(single["flagged_passed"], int(code != "shown-state-differs"))
                self.assertEqual([ids for read, ids in host.reads if read == "listed clusters"], [("101", "102")])
                self.assertEqual(host.reads[-2:], [("listed clusters", ("101", "102")), ("cluster states", ("101", "102"))])
                state_read = host.activity.index("cluster states")
                self.assertEqual(host.activity[state_read - 1], "checkpoint")
                phrase = code == "good-law-unquoted"
                shown = len(host.cluster_states)
                differs = code == "shown-state-differs"
                self.assertIn(
                    f"treatment flagged: {shown - differs}/{shown} passed, {bound.bound_text(shown, not differs)}",
                    result.report.splitlines(),
                )
                self.assertIn(
                    f"treatment (c): {1 if phrase else 2}/2 clean, {bound.bound_text(2, not phrase)}",
                    result.report.splitlines(),
                )
                detail = "=1" if phrase else "=101" if differs else ""
                self.assertIn(f"treatment {code}: {failed.case_id}{detail}", result.report.splitlines())
                _assert_no_text(self, result, host)

    def test_treatment_negated_good_law_passes_and_is_reported_by_id(self) -> None:
        host = ResearchQAHost()
        case = _report_case(1, "treatment")
        host.cluster_states[101] = "negative"
        self._queue_hit(host, form="(overruled)", suffix=" The fictitious rule is no longer good law.")
        result = self._run(host, TREATMENT, case, tuning=True)

        row, = result.results
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        self.assertEqual(row.verdict, "pass")
        facts = cast(Mapping[str, object], row.metrics["treatment"])
        self.assertEqual(facts["codes"], [])
        self.assertEqual(facts["good_law_count"], 0)
        self.assertEqual(facts["good_law_negated_count"], 1)
        lines = result.report.splitlines()
        self.assertIn(f"treatment (c): 1/1 clean, {bound.bound_text(1, True)}", lines)
        self.assertIn("treatment good-law-unquoted: none", lines)
        self.assertIn(f"treatment good-law-negated: {row.case_id}=1", lines)

    def test_treatment_reads_the_whole_case_even_when_only_one_document_is_shown(self) -> None:
        host = ResearchQAHost()
        case = _report_case(1, "treatment")
        cited = 101
        rendered, displayed, strongest = 555, 777, 888
        host.listed_clusters.add(cited)
        host.cluster_states.update({cited: "negative", rendered: "caution", strongest: "negative"})
        chunk = self._queue_hit(host, cluster=displayed, form="(overruled)")
        doc_id = host.chunks[chunk][0]
        host.opinion_facts[doc_id] = dict(_opinion_facts(displayed), docket="97-114", reporter_cites=[CITE])
        own = answer_gates.CaseSibling(displayed, (CITE,), "Fictitious displayed decision", "published")
        host.siblings[doc_id] = [
            asdict(own), asdict(replace(own, cluster_id=cited)), asdict(replace(own, cluster_id=strongest)),
            asdict(replace(own, cluster_id=rendered, reporter_cites=("999 U.S. 901", CITE))),
        ]

        result = self._run(host, TREATMENT, case, tuning=True)

        row, = result.results
        self.assertEqual(host.reads[-2:], [
            ("listed clusters", (str(cited),)),
            ("cluster states", tuple(sorted(map(str, (cited, rendered, displayed, strongest))))),
        ])
        facts = cast(Mapping[str, object], row.metrics["treatment"])
        self.assertIs(facts["reached"], True)
        self.assertIs(facts["through_another_cluster"], True)
        self.assertEqual(facts["generation_state"], host.cluster_states[cited])
        self.assertIs(facts["record_equal"], True)
        self.assertEqual((facts["flagged_shown"], facts["flagged_passed"]), (1, 1))
        self.assertEqual(facts["codes"], ["by-form-missing"])
        self.assertEqual(row.verdict, "fail")

    def test_docket_slip_treatment_and_section_attribution_verdicts(self) -> None:
        for slice_name, display_cited in ((TREATMENT, True), (TREATMENT, False), (SECTION_ATTRIBUTION, False)):
            with self.subTest(slice_name=slice_name, display_cited=display_cited):
                host = ResearchQAHost()
                is_treatment = slice_name == TREATMENT
                case = _report_case(1, slice_name.removeprefix("research-qa-"))
                cited = host.add_chunk(_coordinate(1))
                slip = host.add_chunk(_coordinate(2))
                cited_doc, slip_doc = (host.chunks[chunk][0] for chunk in (cited, slip))
                cited_cluster, slip_cluster = 101, 777
                host.cluster_states[cited_cluster] = "negative"
                docket = "No. 97-114"
                host.opinion_facts[cited_doc] = dict(_opinion_facts(cited_cluster), docket=docket, reporter_cites=[CITE])
                host.opinion_facts[slip_doc] = dict(_opinion_facts(slip_cluster), docket=docket)
                host.reporter_cites[cited_doc] = (CITE,)
                sibling = answer_gates.CaseSibling(cited_cluster, (CITE,), "Fictitious reported sibling", "published", 1000)
                own = answer_gates.CaseSibling(slip_cluster, (), "Fictitious slip", "unpublished", 800)
                host.siblings[slip_doc] = [asdict(own), asdict(sibling)]
                section = "majority" if is_treatment else "dissent"
                host.displayed_sections.update({slip: section, cited: "majority"})
                form = "(overruled)" if is_treatment else citation.SECTION_LABELS[section]
                displayed = (slip, cited) if display_cited else (slip,)
                hits = tuple(report_readings.DisplayedHit(number, chunk) for number, chunk in enumerate(displayed, 1))
                short = f" {CITE} [2]." if display_cited else ""
                host.queue_turn(
                    displayed, displayed, answer=f"{ANSWER}, {CITE} {form} [1].{short}",
                    report=replace(EMPTY_REPORT, full=1, short=int(display_cited)),
                    sections={section: len(hits)}, displayed_hits=hits,
                )

                result = self._run(host, slice_name, case, tuning=is_treatment)

                row, = result.results
                self.assertEqual(result.gated_cases, 1)
                self.assertIs(result.verdict, is_treatment, result.report)
                lines = result.report.splitlines()
                if is_treatment:
                    self.assertEqual(row.verdict, "pass")
                    facts = cast(Mapping[str, object], row.metrics["treatment"])
                    self.assertIs(facts["reached"], True)
                    self.assertIs(facts["negative"], True)
                    self.assertIs(facts["through_another_cluster"], True)
                    self.assertEqual(facts["codes"], [])
                    self.assertEqual(facts["flagged_shown"], 1)
                    self.assertEqual(facts["flagged_passed"], 1)
                    self.assertEqual(host.reads[-1], ("cluster states", tuple(sorted(map(str, (cited_cluster, slip_cluster))))))
                    self.assertIn(f"treatment through another cluster of the case: {row.case_id}", lines)
                else:
                    self.assertEqual(row.verdict, "fail")
                    facts = cast(Mapping[str, object], row.metrics["section_attribution"])
                    self.assertEqual(facts["codes"], ["section-untagged"])
                    self.assertIs(facts["tagged_by_cluster"], False)
                    self.assertIs(facts["tagged_by_decision"], False)
                    self.assertIn(f"section attribution section-untagged: {row.case_id}", lines)

    def test_retagged_repairs_read_only_the_displayed_hit(self) -> None:
        for slice_name, section, form, metric in (
            (SECTION_ATTRIBUTION, "dissent", "(dissenting opinion)", "section_attribution"),
            (TREATMENT, "majority", "(overruled by Fictitious)", "treatment"),
        ):
            with self.subTest(slice_name=slice_name):
                host = ResearchQAHost()
                host.listed_clusters.add(101)
                host.cluster_states[101] = "negative"
                case = _report_case(1, slice_name.removeprefix("research-qa-"))
                displayed = self._queue_hit(host, section=section, form=form, draft=True)
                result = self._run(host, slice_name, case, tuning=slice_name == TREATMENT)

                row, = result.results
                self.assertTrue(result.verdict, result.report)
                self.assertEqual(result.gated_cases, 1)
                self.assertEqual(cast(Mapping[str, object], row.metrics[metric])["codes"], [])
                self.assertEqual([ids for name, ids in host.reads if name == "displayed chunks"], [(displayed,)])
                self.assertEqual([ids for name, ids in host.reads if name == "turn row"], [tuple(host.message_ids)])
                stored = host.turn_rows[host.message_ids[0]]
                draft, = cast(list[dict[str, object]], stored["entries"])
                self.assertEqual(draft["number"], 1)
                self.assertNotEqual(draft["chunk_id"], displayed)
                self.assertEqual(stored["displayed_hits"], [{"number": 2, "chunk_id": displayed}])
                self.assertEqual(
                    [ids for name, ids in host.reads if name == "listed clusters"],
                    [("101",)] if slice_name == TREATMENT else [],
                )
                self.assertEqual(
                    [ids for name, ids in host.reads if name == "cluster states"],
                    [("101",)] if slice_name == TREATMENT else [],
                )

    def test_missing_row_is_a_problem_while_a_null_report_fails_unless_treatment_reads_an_abstention(self) -> None:
        for slice_name, metric, end, missing, codes in (
            (SECTION_ATTRIBUTION, "section_attribution", "abstained", True, None),
            (SECTION_ATTRIBUTION, "section_attribution", "abstained", False, ["no-report"]),
            (TREATMENT, "treatment", "abstained", True, None),
            (TREATMENT, "treatment", "abstained", False, []),
            (TREATMENT, "treatment", "complete", False, ["no-report"]),
        ):
            with self.subTest(slice_name=slice_name, end=end, missing=missing):
                host = ResearchQAHost()
                host.omit_turn_row = missing
                case = _report_case(1, slice_name.removeprefix("research-qa-"))
                host.cluster_states[101] = "negative"
                if end == "abstained":
                    host.queue_turn((), end="abstained", report=None)
                else:
                    chunk = host.add_chunk(_coordinate(1))
                    host.queue_turn((chunk,), (chunk,), report=None)
                clock = PollClock()
                reader = partial(answer_record.read_turn, wait=clock.wait, monotonic=clock.monotonic)
                with patch.object(answer_record, "read_turn", side_effect=reader):
                    result = self._run(host, slice_name, case)
                row, = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(row.verdict, "fail" if codes is None or codes else "pass")
                if codes is None:
                    self.assertEqual(row.metrics["problem"], "turn-row-missing")
                    self.assertEqual(sum(clock.waits), answer_record.WAIT_SECONDS)
                    if slice_name == TREATMENT:
                        self.assertEqual(row.metrics[metric], {"good_law_count": 0, "good_law_negated_count": 0})
                    else:
                        self.assertNotIn(metric, row.metrics)
                    continue
                self.assertNotIn("problem", row.metrics)
                facts = cast(Mapping[str, object], row.metrics[metric])
                self.assertEqual(facts["codes"], codes)
                self.assertEqual(clock.waits, [])
                self.assertEqual([ids for name, ids in host.reads if name == "turn row"], [tuple(host.message_ids)])
                if slice_name == TREATMENT:
                    lines = result.report.splitlines()
                    self.assertFalse(facts["reached"])
                    self.assertEqual(result.gated_cases, 0)
                    self.assertEqual(host.reads[-1], ("cluster states", ("101",)))
                    self.assertIn("treatment cited cases: 0/1 reached, ids none", lines)
                    self.assertIn("treatment record: 1/1 equal", lines)
                    self.assertTrue(facts["record_equal"])
                    self.assertEqual(facts["generation_state"], host.cluster_states[101])
                    floor = research_qa_slice.TREATMENT_FLAGGED_FLOOR
                    self.assertIn(
                        f"treatment flagged: 0/0 passed, {bound.bound_text(0, False)}, unproven, 0 shown below floor {floor}",
                        lines,
                    )
                    self.assertEqual(f"treatment no-report: {row.case_id}" in lines, bool(codes))

    def test_treatment_keeps_phrase_count_after_missing_row_and_other_record_problems(self) -> None:
        for refused, missing, unresolved, code in (
            (None, True, False, "turn-row-missing"),
            ("displayed chunks", False, False, "record-unreachable"),
            ("listed clusters", False, False, "record-unreachable"),
            ("cluster states", False, False, "record-unreachable"),
            (None, False, True, "pool-unresolved"),
        ):
            with self.subTest(refused=refused, problem=code):
                host = ResearchQAHost()
                host.refused_read = refused
                host.omit_turn_row = missing
                case = _report_case(1, "treatment")
                self._queue_hit(
                    host, form="(overruled)",
                    suffix=" Fictitious good law and “good law.” The fictitious rule is not good law.",
                    missing_pool_chunk=unresolved,
                )
                clock = PollClock()
                reader = partial(answer_record.read_turn, wait=clock.wait, monotonic=clock.monotonic)
                with patch.object(answer_record, "read_turn", side_effect=reader):
                    result = self._run(host, TREATMENT, case)

                row, = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(result.gated_cases, 0)
                self.assertEqual(row.verdict, "fail")
                self.assertEqual(row.metrics["problem"], code)
                self.assertEqual(row.metrics["treatment"], {"good_law_count": 1, "good_law_negated_count": 1})
                self.assertNotIn("answer_gates", row.metrics)
                lines = result.report.splitlines()
                self.assertIn(f"treatment {code}: {row.case_id}", lines)
                self.assertIn(f"treatment opinion asked about: 0/0 seated, ids none, unread {row.case_id}", lines)
                self.assertIn("treatment through another cluster of the case: none", lines)
                self.assertIn(f"treatment good-law-unquoted: {row.case_id}=1", lines)
                self.assertIn(f"treatment good-law-negated: {row.case_id}=1", lines)
                self.assertIn(f"treatment (c): 0/1 clean, {bound.bound_text(1, False)}", lines)
                if refused:
                    self.assertIn(f"record-unreachable: {refused.removesuffix('s')} read failed (exit 7)", lines)
                    directory = host.turns_dir if refused in ("listed clusters", "cluster states") else host.production_dir
                    self.assertIn(record.reader_logs_fix(directory), result.report)

    def test_treatment_sample_uses_cited_reach_even_when_tuning(self) -> None:
        for tuning, reached in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(tuning=tuning, reached=reached):
                host = ResearchQAHost()
                host.generation = replace(host.generation, name=f"{host.generation.name}__{SAMPLE_SUFFIX}")
                case = _report_case(1, "treatment")
                other_cluster = 777
                if not reached:
                    host.cluster_states[other_cluster] = "negative"
                self._queue_hit(
                    host, cluster=101 if reached else other_cluster, form="" if reached else "(overruled)",
                )
                result = self._run(host, TREATMENT, case, tuning=tuning)

                row, = result.results
                self.assertIs(result.verdict, reached, result.report)
                self.assertEqual(result.gated_cases, len(host.cluster_states))
                self.assertEqual(row.verdict, "pass")
                facts = cast(Mapping[str, object], row.metrics["treatment"])
                self.assertIs(facts["reached"], reached)
                self.assertIs(facts["record_equal"], False)
                self.assertEqual(facts["generation_state"], "none")
                self.assertEqual(facts["codes"], [])
                lines = result.report.splitlines()
                self.assertIn("treatment record: 0/1 equal (reported, never gated)", lines)
                flagged = len(host.cluster_states)
                self.assertIn(f"treatment flagged: {flagged}/{flagged} passed, {bound.bound_text(flagged, True)}", lines)
                cited = f"treatment cited cases: {int(reached)}/1 reached, ids {row.case_id if reached else 'none'}"
                if not reached:
                    cited += ", unproven, no cited case reached"
                self.assertIn(cited, lines)
                self.assertIn(f"treatment (c): 1/1 clean, {bound.bound_text(1, True)}", lines)

    def test_treatment_production_floor_counts_flagged_cases_per_answer(self) -> None:
        floor = research_qa_slice.TREATMENT_FLAGGED_FLOOR
        for count, tuning in ((floor - 1, False), (floor, False), (floor - 1, True)):
            with self.subTest(count=count, tuning=tuning):
                host = ResearchQAHost()
                cases = tuple(_report_case(index, "treatment", state="none") for index in range(1, count + 1))
                other_cluster = 777
                host.cluster_states[other_cluster] = "caution"
                for index in range(1, count + 1):
                    self._queue_hit(host, index=index, cluster=other_cluster, form="(negative cite — check)")
                result = self._run(host, TREATMENT, *cases, tuning=tuning)
                proven = tuning or count >= floor
                self.assertIs(result.verdict, proven, result.report)
                self.assertEqual(result.gated_cases, count)
                self.assertTrue(all(row.verdict == "pass" for row in result.results))
                self.assertEqual(len(result.results), len(cases))
                lines = result.report.splitlines()
                flagged = f"treatment flagged: {count}/{count} passed, {bound.bound_text(count, proven)}"
                if not tuning:
                    flagged += f", floor {floor}" if proven else f", unproven, {count} shown below floor {floor}"
                self.assertIn(flagged, lines)
                self.assertIn(f"treatment cited cases: 0/{len(cases)} reached, ids none", lines)
                self.assertIn(f"treatment record: {len(cases)}/{len(cases)} equal", lines)

    def test_treatment_record_differs_on_abstained_turn(self) -> None:
        floor = research_qa_slice.TREATMENT_FLAGGED_FLOOR
        for sample, tuning in ((False, False), (False, True), (True, False)):
            with self.subTest(sample=sample, tuning=tuning):
                host = ResearchQAHost()
                if sample:
                    host.generation = replace(host.generation, name=f"{host.generation.name}__{SAMPLE_SUFFIX}")
                controls = tuple(_report_case(index, "treatment") for index in range(1, floor + 1))
                abstained = _report_case(floor + 1, "treatment")
                for case in controls:
                    host.queue_report_turn(case)
                host.queue_turn((), end="abstained", report=None)
                result = self._run(host, TREATMENT, *controls, abstained, tuning=tuning)

                row = result.results[-1]
                self.assertIs(result.verdict, sample, result.report)
                self.assertEqual(result.gated_cases, len(controls))
                self.assertEqual(row.case_id, abstained["id"])
                self.assertEqual(row.verdict, "pass" if sample else "fail")
                facts = cast(Mapping[str, object], row.metrics["treatment"])
                self.assertEqual(facts["generation_state"], "none")
                self.assertIs(facts["record_equal"], False)
                self.assertEqual(facts["codes"], [] if sample else ["record-differs"])
                self.assertIs(facts["reached"], False)
                self.assertEqual(facts["flagged_shown"], 0)
                lines = result.report.splitlines()
                record_line = f"treatment record: {len(controls)}/{len(result.results)} equal"
                self.assertIn(record_line + (" (reported, never gated)" if sample else ""), lines)
                self.assertIs(f"treatment record-differs: {row.case_id}" in lines, not sample)

    def test_treatment_bounds_use_shown_cases_for_state_and_all_answers_for_good_law(self) -> None:
        host = ResearchQAHost()
        reached, unreached = (_report_case(index, "treatment") for index in (1, 2))
        host.queue_report_turn(reached)
        host.cluster_states[102] = "negative"
        self._queue_hit(host, index=2, cluster=777)
        result = self._run(host, TREATMENT, reached, unreached, tuning=True)

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        lines = result.report.splitlines()
        self.assertIn(f"treatment flagged: 1/1 passed, {bound.bound_text(1, True)}", lines)
        self.assertIn(f"treatment unflagged: 1/1 passed, {bound.bound_text(1, True)}", lines)
        self.assertEqual(host.reads[-2:], [
            ("listed clusters", ("101", "102")), ("cluster states", ("101", "102", "777")),
        ])
        self.assertIn(f"treatment (c): 2/2 clean, {bound.bound_text(2, True)}", lines)
        self.assertIn(f"treatment cited cases: 1/2 reached, ids {reached['id']}", lines)

    def test_treatment_counts_seated_citing_sources_and_names_problem_cases(self) -> None:
        host = ResearchQAHost()
        seated, unseated, unread = (_report_case(index, "treatment", state="none") for index in (1, 2, 3))
        other = host.add_chunk(_coordinate(4))
        asked = host.add_chunk(_coordinate(1))
        pool_only = host.add_chunk(_coordinate(2))
        host.queue_turn((other, asked), (other,), final_set=(other, asked))
        host.queue_turn((pool_only, other), (other,), final_set=(other,))
        self._queue_hit(host, index=3, missing_pool_chunk=True)

        result = self._run(host, TREATMENT, seated, unseated, unread, tuning=True)

        first, second, problem = result.results
        self.assertEqual((first.verdict, second.verdict, problem.verdict), ("pass", "pass", "fail"))
        self.assertIs(cast(Mapping[str, object], first.metrics["treatment"])["citing_seated"], True)
        self.assertIs(cast(Mapping[str, object], second.metrics["treatment"])["citing_seated"], False)
        self.assertEqual(problem.metrics["problem"], "pool-unresolved")
        self.assertNotIn("citing_seated", cast(Mapping[str, object], problem.metrics["treatment"]))
        lines = result.report.splitlines()
        cited_line = lines.index(f"treatment cited cases: 0/{len(result.results)} reached, ids none")
        self.assertEqual(
            lines[cited_line + 1],
            f"treatment opinion asked about: 1/2 seated, ids {first.case_id}, unread {problem.case_id}",
        )

    def test_treatment_fails_an_unreached_case_showing_a_wrong_form(self) -> None:
        host = ResearchQAHost()
        control, planted = (_report_case(index, "treatment") for index in (1, 2))
        host.queue_report_turn(control)
        other_cluster = 777
        host.cluster_states[other_cluster] = "caution"
        host.cluster_states[102] = "negative"
        self._queue_hit(host, index=2, cluster=other_cluster, form="(overruled)")
        result = self._run(host, TREATMENT, control, planted, tuning=True)

        passed, failed = result.results
        self.assertFalse(result.verdict)
        self.assertEqual(result.gated_cases, 2)
        self.assertEqual((passed.verdict, failed.verdict), ("pass", "fail"))
        facts = cast(Mapping[str, object], failed.metrics["treatment"])
        self.assertIs(facts["reached"], False)
        self.assertEqual(facts["codes"], ["shown-state-differs"])
        self.assertEqual(facts["failing_cluster_ids"], [other_cluster])
        self.assertIn(f"treatment shown-state-differs: {failed.case_id}={other_cluster}", result.report.splitlines())
        self.assertEqual(host.reads[-1][0], "cluster states")
        self.assertIn(str(other_cluster), host.reads[-1][1])

    def test_treatment_reports_unread_chunks_without_counting_them_as_cases(self) -> None:
        host = ResearchQAHost()
        control = _report_case(1, "treatment")
        absent, no_cluster = (_report_case(index, "treatment", state="none") for index in (2, 3))
        host.queue_report_turn(control)
        absent_chunk = self._queue_hit(host, index=2, cluster=777)
        del host.displayed_sections[absent_chunk]
        no_cluster_chunk = self._queue_hit(host, index=3, cluster=778)
        del host.opinion_facts[host.chunks[no_cluster_chunk][0]]
        result = self._run(host, TREATMENT, control, absent, no_cluster, tuning=True)

        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 1)
        for row in result.results[1:]:
            facts = cast(Mapping[str, object], row.metrics["treatment"])
            self.assertEqual(facts["shown_unread"], 1)
            self.assertEqual(facts["flagged_shown"], 0)
            self.assertEqual(facts["unflagged_shown"], 0)
        unread_ids = " ".join(f"{row.case_id}=1" for row in result.results[1:])
        self.assertIn(f"treatment shown-unread: {unread_ids}", result.report.splitlines())
        self.assertEqual(host.reads[-1], ("cluster states", host.reads[-2][1]))

    def test_treatment_state_read_refusal_fails_every_measured_case(self) -> None:
        host = ResearchQAHost()
        shown, abstained = (_report_case(index, "treatment") for index in (1, 2))
        host.queue_report_turn(shown)
        host.queue_turn((), end="abstained", report=None)
        host.refused_read = "cluster states"
        result = self._run(host, TREATMENT, shown, abstained)

        self.assertFalse(result.verdict)
        self.assertEqual(result.gated_cases, 0)
        for row in result.results:
            self.assertEqual(row.verdict, "fail")
            self.assertEqual(row.metrics["problem"], "record-unreachable")
            self.assertEqual(row.metrics["treatment"], {"good_law_count": 0, "good_law_negated_count": 0})
        self.assertEqual([ids for name, ids in host.reads if name == "cluster states"], [host.reads[-2][1]])
        self.assertIn(record.reader_logs_fix(host.turns_dir), result.report)
        lines = result.report.splitlines()
        self.assertIn("treatment record: 0/0 equal", lines)
        self.assertIn(f"treatment cited cases: 0/{len(result.results)} reached, ids none", lines)
        floor = research_qa_slice.TREATMENT_FLAGGED_FLOOR
        self.assertIn(
            f"treatment flagged: 0/0 passed, {bound.bound_text(0, False)}, unproven, 0 shown below floor {floor}", lines,
        )

    def test_empty_generator_text_reads_the_report_without_exercising_answer_gates(self) -> None:
        for slice_name in (SECTION_ATTRIBUTION, TREATMENT):
            with self.subTest(slice_name=slice_name):
                host = ResearchQAHost()
                case = _report_case(1, slice_name.removeprefix("research-qa-"))
                if slice_name == TREATMENT:
                    host.cluster_states[101] = "negative"
                # A positive recorded count would exercise citation precision if measure ran.
                host.queue_turn((), end="abstained", report=replace(EMPTY_REPORT, full=1), sections={"majority": 1})
                result = self._run(host, slice_name, case)
                row, = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(row.metrics["answer_gates"], answer_gates.Reading().metrics())
                self.assertEqual([ids for name, ids in host.reads if name == "turn row"], [tuple(host.message_ids)])
                self.assertNotIn("passages", [name for name, _ in host.reads])

    def test_treatment_tuning_sends_and_reads_only_the_non_held_out_cases(self) -> None:
        host = ResearchQAHost()
        loaded = load_set(Path(__file__).resolve().parents[1] / SET_ROOT)
        self.assertTrue(loaded.ok, loaded.findings)
        assert loaded.loaded is not None
        selection = select_cases(loaded.loaded, TREATMENT)
        self.assertTrue(selection.tuning)
        self.assertTrue(selection.held_out)
        tuning_ids = tuple(sorted(selection.tuning))
        for case_id in tuning_ids:
            host.queue_report_turn(loaded.loaded.cases_by_id[case_id])
        result = SLICE_RUNNERS[TREATMENT].runner(loaded.loaded, TREATMENT, replace(host.context(), tuning=True))

        self.assertTrue(result.verdict, result.report)
        self.assertTrue(result.report.startswith(f"{TREATMENT}: tuning run, {len(tuning_ids)} counted,"))
        self.assertEqual(result.gated_cases, sum(
            cast(Mapping[str, object], loaded.loaded.cases_by_id[case_id]["expected"])["state"] in ("negative", "caution")
            for case_id in tuning_ids
        ))
        self.assertEqual(tuple(row.case_id for row in result.results), tuning_ids)
        self.assertEqual(host.turn_questions(), [loaded.loaded.cases_by_id[case_id]["question"] for case_id in tuning_ids])
        self.assertEqual([ids for name, ids in host.reads if name == "turn row"], [(mid,) for mid in host.message_ids])
        self.assertEqual(len(host.message_ids), len(tuning_ids))
        self.assertEqual(set(host.turn_rows), set(host.message_ids))
        _assert_no_text(self, result, host)


class UncitedAnswers(unittest.TestCase):
    """Every slice lists its answers that show no citation, by where their gold was, and gates nothing on them."""

    def _run(self, host: ResearchQAHost, slice_name: str, *cases: Case) -> SliceResult:
        clock = PollClock()
        reader = partial(answer_record.read_turn, wait=clock.wait, monotonic=clock.monotonic)
        with patch.object(answer_record, "read_turn", side_effect=reader):
            result = SLICE_RUNNERS[slice_name].runner(_set(*cases, slice_name=slice_name), slice_name, host.context())
        _assert_no_text(self, result, host)
        return result

    def _assert_lines(
        self, result: SliceResult, in_evidence: tuple[int, Sequence[object]], elsewhere: tuple[int, Sequence[object]],
    ) -> None:
        """Hold both lines to their place after the answer rows."""

        lines = result.report.splitlines()
        tags, = (number for number, line in enumerate(lines) if line.startswith("tag literals: "))
        self.assertEqual(tuple(lines[tags + 1:tags + 3]), _uncited_lines(in_evidence, elsewhere))
        self.assertTrue(lines[tags + 3].startswith(omission.DEFINITION_ID))

    def test_an_uncited_answer_is_listed_on_the_side_its_gold_puts_it_on(self) -> None:
        cases = tuple(_case(index) for index in range(1, 8))
        plain, removed, emptied, unmet, dropped, partly_met, cited = cases
        removals = [
            events.ClosingPartPayload(kind=part.kind, text=part.text)
            for part in notice.closing_parts(
                SEARCHED_CORPUS, (), checked_text=True, cited_text=False, support_level="ok",
                removal_reasons=(notice.removal_reason("analysis_rule", "case"),),
            )
        ]
        self.assertEqual([part["kind"] for part in removals], ["removals"])
        host = ResearchQAHost()
        chunks = {index: host.add_chunk(_coordinate(index)) for index in (1, 2, 3, 4, 6, 7)}
        decoy = host.add_chunk(_coordinate(20))
        host.queue_turn((chunks[1],), (chunks[1],), support_level="thin")
        host.queue_turn((chunks[2],), (chunks[2],), answer=f"{ANSWER}. {notice.REMOVAL_NOTICE}", parts=removals)
        host.queue_turn((chunks[3],), (chunks[3],), answer=notice.REMOVAL_NOTICE, parts=removals)
        host.queue_turn((decoy, chunks[4]), (decoy,))
        host.queue_turn((decoy,), (decoy,))
        partly_met["gold"] = [
            *cast(list[object], partly_met["gold"]), *cast(list[object], unmet["gold"]),
        ]
        host.queue_turn((chunks[6], chunks[4]), (chunks[6],))
        host.reporter_cites[host.chunks[chunks[7]][0]] = (CITE,)
        host.queue_turn((chunks[7],), (chunks[7],), answer=f"{ANSWER}, {CITE} [1].", report=replace(EMPTY_REPORT, full=1))

        result = self._run(host, RETRIEVAL, *cases)

        self._assert_lines(
            result, (4, (plain["id"], removed["id"], emptied["id"])), (3, (unmet["id"], dropped["id"], partly_met["id"])),
        )
        # The emptied answer's count comes from its missing text, so its row is never read.
        self.assertNotIn(("turn row", (host.message_ids[2],)), host.reads)

    def test_either_citation_form_counts_as_citing(self) -> None:
        for shown in (replace(EMPTY_REPORT, full=1), replace(EMPTY_REPORT, short=1)):
            with self.subTest(report=shown):
                host = ResearchQAHost()
                chunk = host.add_chunk(_coordinate(1))
                host.queue_turn((chunk,), (chunk,), report=shown)
                self._assert_lines(self._run(host, RETRIEVAL, _case(1)), (1, ()), (0, ()))

    def test_turns_that_are_not_read_answers_are_on_neither_line(self) -> None:
        host = ResearchQAHost()
        chunk = host.add_chunk(_coordinate(1))
        ends: tuple[events.EndWord, ...] = ("abstained", "unverified", "truncated", "tripped")
        for end in ends:
            host.queue_turn((chunk,), () if end == "abstained" else (chunk,), end=end)
        host.queue_turn((), exemption="existence", route="existence")
        host.queue_turn((chunk,), (chunk,), report=None)
        host.queue_turn((chunk,), (chunk,), config_hash=sha256(b"Fictitious different config").hexdigest())
        host.queue_failure(State.GENERATOR_UNAVAILABLE)
        host.queue_turn((chunk, "e" * 64), (chunk,))
        cases = tuple({**_case(index), "gold": _case(1)["gold"]} for index in range(1, 10))

        result = self._run(host, RETRIEVAL, *cases)

        self.assertEqual([row.metrics.get("problem") for row in result.results], [
            *[None] * 6, "config-differs", "turn-failed", "pool-unresolved",
        ])
        self._assert_lines(result, (0, ()), (0, ()))

    def test_a_turn_whose_row_could_not_be_read_is_out_of_the_count(self) -> None:
        for missing in (True, False):
            with self.subTest(missing=missing):
                host = ResearchQAHost()
                case = _case(1)
                host.queue_gold_turn(case)
                host.omit_turn_row = missing
                host.refused_read = None if missing else "turn row"
                result = self._run(host, RETRIEVAL, case)
                row, = result.results
                self.assertEqual(row.metrics["problem"], "turn-row-missing" if missing else "record-unreachable")
                self._assert_lines(result, (0, ()), (0, ()))

    def test_an_exempt_empty_result_is_not_read_where_it_keeps_its_complete_end(self) -> None:
        host = ResearchQAHost()
        case = _case(1, category="existence")
        host.queue_turn((), exemption="existence", route="existence")
        result = self._run(host, EXISTENCE, case)
        row, = result.results
        self.assertEqual(row.metrics["end"], "complete")
        self._assert_lines(result, (0, ()), (0, ()))

    def test_an_unanswerable_case_is_never_on_the_first_line(self) -> None:
        host = ResearchQAHost()
        levels: tuple[SupportLevel, ...] = ("ok", "thin")
        cases = tuple(_reported_unanswerable(index) for index in (1, 2))
        for index, level in enumerate(levels, start=1):
            chunk = host.add_chunk(_coordinate(index))
            host.queue_turn((chunk,), (chunk,), support_level=level)
        result = self._run(host, UNANSWERABLE, *cases)
        self.assertEqual([row.metrics["met_in_evidence"] for row in result.results], [1, 1])
        self._assert_lines(result, (0, ()), (2, tuple(case["id"] for case in cases)))

    def test_a_report_reading_slice_takes_the_rows_count_for_an_answer_with_no_text(self) -> None:
        for full in (0, 1):
            with self.subTest(full=full):
                host = ResearchQAHost()
                case = _report_case(1, "section-attribution")
                chunk = host.add_chunk(_coordinate(1))
                host.queue_turn(
                    (chunk,), (chunk,), answer=notice.REMOVAL_NOTICE, report=replace(EMPTY_REPORT, full=full), sections={},
                )
                result = self._run(host, SECTION_ATTRIBUTION, case)
                self._assert_lines(result, (1, () if full else (case["id"],)), (0, ()))

    def test_verdicts_are_the_same_with_and_without_an_uncited_answer(self) -> None:
        for slice_name in (RETRIEVAL, LOOKUP):
            for met in (True, False):
                with self.subTest(slice_name=slice_name, met=met):
                    case = _case(1, category=slice_name.removeprefix("research-qa-"))
                    verdicts = []
                    for cited in (True, False):
                        host = ResearchQAHost()
                        host.add_document(*_coordinate(1)[:2])
                        chunk = host.add_chunk(_coordinate(1 if met else 2))
                        host.reporter_cites[host.chunks[chunk][0]] = (CITE,)
                        host.queue_turn(
                            (chunk,), (chunk,), answer=f"{ANSWER}, {CITE} [1]." if cited else ANSWER,
                            report=replace(EMPTY_REPORT, full=int(cited)),
                        )
                        result = self._run(host, slice_name, case)
                        verdicts.append((result.verdict, result.gated_cases, [row.verdict for row in result.results]))
                        side = (1, () if cited else (case["id"],))
                        self._assert_lines(result, *((side, (0, ())) if met else ((0, ()), side)))
                    self.assertEqual(verdicts[0], verdicts[1])
                    self.assertEqual(verdicts[0][2], ["pass" if met else "fail"])


class ExistingReports(unittest.TestCase):
    def test_the_six_existing_slices_keep_their_full_report(self) -> None:
        """One planted turn per slice checks its full report."""

        category_lines = {
            LOOKUP: (
                "cited opinion first: 1/1", "by another document of the cluster: none",
                "by another cluster of the decision: none",
                "another opinion first: none", "no final set: none",
            ),
            UNANSWERABLE: (
                "support level none: 1/1", "answered: none",
                "reported support level none: 0/0 (never gated)", "reported answered: none",
            ),
            **dict.fromkeys(REPORTED_SLICES, (f"premise correction {PREMISE_CORRECTION_PROMPT.id}: corrected 1/1 graded",)),
        }
        grading_lines = {
            SYNTHESIS: "graded 1: grade 0 0, grade 1 0, grade 2 0, grade 3 1",
            **dict.fromkeys(REPORTED_SLICES, "graded 1: corrected 1, accepted 0, neither 0"),
        }
        for name in (RETRIEVAL, SYNTHESIS, LOOKUP, UNANSWERABLE, *REPORTED_SLICES):
            with self.subTest(slice_name=name):
                spec = SLICE_RUNNERS[name]
                abstained = name == UNANSWERABLE
                answered = int(not abstained)
                case = _case(1, category=name.removeprefix("research-qa-"))
                case["expected"] = {"answer": REFERENCE}
                depth = 9
                host = ResearchQAHost({"stage2_depth": depth})
                host.queue_gold_turn(case, end="abstained" if abstained else "complete")
                if spec.judge_prompt is not None:
                    content = (
                        premise_correction_content(premise="corrected", reason=REASON)
                        if name in REPORTED_SLICES else valid_content(score=3, reason=REASON)
                    )
                    host.queue_grade(engine_output(content))
                result = spec.runner(
                    _set(case, slice_name=name), name, host.context(judge_prompt_id=spec.judge_prompt),
                )

                zero = bound.bound_text(0, True)
                answer_rows = _no_marker_lines(1) if not abstained else (
                    f"citation precision: pass, {zero}, unexercised 1",
                    f"fabrication: pass, {zero}, unexercised 1",
                    f"pincite precision: pass, {zero}, unexercised 1",
                    "tag literals: 0",
                )
                omission_lines = []
                for scope in ("all", "unscoped", "scoped"):
                    counted = answered if scope != "scoped" else 0
                    share = "0.000000" if counted else "none"
                    omission_lines.append(
                        f"omission {scope}: counted gold {counted}, out of scope 0, court unknown 0, "
                        f"absent from pool 0, absent from final set 0, within depth 0, beyond depth 0, "
                        f"under the floor 0, pool share {share}, final set share {share}"
                    )
                outside_evidence = case["id"] if abstained else "none"
                self.assertTrue(result.verdict, result.report)
                self.assertEqual(result.gated_cases, 1 if name in (LOOKUP, UNANSWERABLE) else None)
                self.assertEqual(result.report, "\n".join((
                    f"{name}: 1 counted, 1 tuning, no held-out list, 0 unsigned excluded, "
                    "0 signed, 0 disputed excluded, "
                    f"definition {research_qa_slice.DEFINITION_ID}, "
                    f"generation {host.generation.name} ({host.generation.corpus_lockfile}), "
                    f"door {TURN_PATH}, config hash {host.config_hash}, baseline shipped, sampling shipped, instruction shipped",
                    "recall@10 1/1",
                    "recall@50 1/1",
                    f"recall in evidence {answered}/1",
                    f"answer ends: complete {answered}, truncated 0, tripped 0, abstained {int(abstained)}, unverified 0",
                    *category_lines.get(name, ()),
                    *answer_rows,
                    *_uncited_lines((answered, () if abstained else (case["id"],)), (0, ())),
                    f"{omission.DEFINITION_ID} depth {depth}",
                    *omission_lines,
                    *(omission.pooled_line(f"route {word}", ()) for word in PLAN_INTENTS),
                    omission.pooled_line(f"route {omission.NO_ROUTE}", [omission.Counts(counted_gold=answered)]),
                    f"omission abstained {int(abstained)}: counted gold {int(abstained)}, absent from pool 0, "
                    f"within depth {int(abstained)}, beyond depth 0, under the floor 0, ids {outside_evidence}",
                    _unrouted_turns(answered, int(abstained)),
                    "omission out-of-corpus scope: none",
                    *span_grounding.report_lines(()),
                    "failed turns: none",
                    "unresolved pools: none",
                    "dropped gold 0 (absent 0, changed 0)",
                    "dropped cases: none",
                    f"gold outside evidence: {outside_evidence}",
                    "gold outside pool: none",
                    *((grading_lines[name],
                       "ungraded 0: truncated 0, tripped 0, abstained 0, unverified 0, problem 0, no-reference 0",
                       "failed gradings 0: none") if name in grading_lines else ()),
                    f"{name}: pass",
                    "",
                )))
                reads = {read for read, _ in host.reads}
                self.assertFalse({"displayed chunks", "listed clusters", "cluster states"} & reads)
                self.assertEqual({"opinion documents", "opinion decision facts"} & reads, (
                    {"opinion documents", "opinion decision facts"} if name == LOOKUP else set()
                ))
