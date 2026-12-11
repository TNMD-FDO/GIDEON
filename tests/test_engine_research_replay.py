"""Replay the verification sample through the in-process Research route."""

import json
from collections.abc import Mapping
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any, ClassVar, Literal

import test_engine_research
from test_api_completions import FixtureStream
from test_enginesample import SAMPLE, DictHost
from test_turn_endpoint import (
    COMPLETIONS_ROUTE,
    MODELS_ROUTE,
    TurnEndpointFixture,
    completion,
)

from gideon.evaluation.turns import doorclient
from gideon.guardrail import EVAL_SOURCE
from gideon.host import engineresearch
from gideon.host.enginesample import (
    ResearchCase,
    build_evidence,
    load_sample,
    render_errors,
)
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.render.worker import METRICS_ROLE
from gideon.turn import citation, endpoint, frozen, pincite, quotes
from gideon.turn.config import effective_config

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine-verify"

type Regression = Literal["citation text", "source tag", "citation count", "no citations"]


def _plant_regression(
    regression: Regression, answer: dict[str, Any], report: dict[str, Any],
) -> None:
    if regression == "citation text":
        first = next(cite for span in answer["sentences"] for cite in span["citations"])
        first["text"] += " (fictitious alteration)"
    elif regression == "source tag":
        answer["text"] += f" {citation._TAG_OPENING}1]"
    elif regression == "citation count":
        report["citations"]["full"] += 1
    else:
        for span in answer["sentences"]:
            span["citations"] = []
        report["citations"].update(full=0, short=0)


class ResearchReplay(TurnEndpointFixture):
    cases: ClassVar[tuple[ResearchCase, ...]]

    @classmethod
    def setUpClass(cls) -> None:
        loaded = load_sample(SAMPLE, host=DictHost({str(SAMPLE): SAMPLE.read_text(encoding="utf-8")}))
        assert loaded.sample is not None, render_errors(loaded.errors)
        cls.cases = loaded.sample.research

    def _assert_rendered_citations(self, case: ResearchCase, answer: Mapping[str, Any]) -> None:
        self.assertEqual(answer["end"], "complete")
        self.assertNotIn(citation._TAG_OPENING, answer["text"])
        seen_passages = set()
        mentioned = set()
        for span in answer["sentences"]:
            for cited in span["citations"]:
                number = cited["passage"]
                self.assertEqual((span["kind"], span["shown"]), ("source_claim", "sentence"))
                self.assertIn(cited["text"], case.citations)
                self.assertIn(number, range(1, len(case.passages) + 1))
                doc_id = case.passages[number - 1]["doc_id"]
                self.assertEqual(cited["form"], "short" if doc_id in mentioned else "full")
                seen_passages.add(number)
                mentioned.add(doc_id)
        self.assertEqual(seen_passages, set(range(1, len(case.passages) + 1)))

    def _replay(self, case: ResearchCase, regression: Regression | None = None) -> engineresearch.AttemptResult:
        stream = FixtureStream((FIXTURES / f"research-{case.id}.sse").read_bytes())
        self.completions = [completion(stream)]
        kept: dict[str, Any] = {}
        projected: dict[str, object] = {}
        answer_seconds: float | None = None

        def run(argv: list[str], *, input: str, timeout: float) -> CompletedProcess[str]:
            nonlocal answer_seconds
            if API_SERVICE_NAME in argv and doorclient.__name__ in argv:
                body = json.loads(input)["body"]
                response = self.request(rows=(), payload=body, chat_id="")
                emitted = self.read_events(
                    response, passage_sources={item["chunk_id"]: item for item in body["evidence"]["passages"]},
                )
                name, answer = emitted[-1]
                self.assertEqual(name, "answer")
                self._assert_rendered_citations(case, answer)
                self.assertTrue(stream.closed)
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
                self.connect.assert_not_called()
                kept.update(self.turn_row())
                self.assertEqual(kept["message_id"], body["message_id"])
                self.assertEqual(kept["source"], EVAL_SOURCE)
                kept["gate_report"] = json.loads(kept["gate_report"])
                answer_seconds = answer["timings_ms"]["total"] / 1000
                records = [
                    test_engine_research._event(frame) for frame in response.content.split(b"\n\n")[:-1]
                ]
                if regression is not None:
                    _plant_regression(regression, answer, kept["gate_report"])
                    records[-1]["payload"] = json.dumps(answer)
                projected.update(test_engine_research._project_row(kept))
                head = test_engine_research._head(response.status_code, response.headers["content-type"].split(";")[0])
                return test_engine_research._reply(
                    head, *records, test_engine_research.END, test_engine_research.ELAPSED,
                )
            self.assertIn("psql", argv)
            self.assertIn(METRICS_ROLE, argv)
            self.assertTrue(input.startswith(f"\\set v_message_id '{kept['message_id']}'\n"))
            return test_engine_research._reply(projected)

        io = test_engine_research._host()
        io.run.side_effect = run
        clock = test_engine_research.Clock()
        result = engineresearch.attempt(
            io, test_engine_research.RENDERED, case, self.lockfile, sleep=clock.sleep, clock=clock.read,
        )
        reads_row = regression not in ("citation text", "source tag")
        self.assertEqual(io.run.call_count, 2 if reads_row else 1)
        self.assertEqual(result.figures["turn_log"], projected if reads_row else None)
        self.assertEqual(result.figures["answer_seconds"], answer_seconds)
        return result

    def test_every_frozen_case_passes_the_host_verdict(self) -> None:
        for case in self.cases:
            with self.subTest(case=case.id):
                result = self._replay(case)
                self.assertEqual(result.outcome, "passed", result.detail)

    def test_every_frozen_case_refuses_each_planted_regression(self) -> None:
        regressions: tuple[tuple[Regression, str, str], ...] = (
            ("citation text", "broken", "outside the case's forms"),
            ("source tag", "broken", "raw source tag"),
            ("citation count", "broken", "rendered citation counts disagree"),
            ("no citations", "proved_nothing", "complete with no rendered citations"),
        )
        for case in self.cases:
            for regression, outcome, detail in regressions:
                with self.subTest(case=case.id, regression=regression):
                    result = self._replay(case, regression)
                    self.assertEqual(result.outcome, outcome, result.detail)
                    self.assertIn(detail, result.detail)

    def test_committed_citations_match_both_rendered_forms_per_passage(self) -> None:
        turn = endpoint.TurnEndpoint(self.settings)
        config = effective_config(reranker=False)
        assert isinstance(config, dict)
        for case in self.cases:
            with self.subTest(case=case.id):
                evidence = frozen.read(build_evidence(case, self.lockfile))
                _, prepared = turn._frozen_answer_evidence(evidence, config)
                hits = {hit.number: hit for hit in prepared.citation_hits}
                forms: list[str] = []
                for number in hits:
                    pieces = citation.TagReader(hits.values()).feed(f"{citation._TAG_OPENING}{number}]")
                    readings = pincite.read_pincites(pieces, quotes.read_quotations(pieces, hits), hits)
                    renderer = citation.CitationRenderer()
                    full, = renderer.render(pieces, pincites=readings).placed
                    short, = renderer.render(pieces, pincites=readings).placed
                    self.assertEqual((full.form, short.form), ("full", "short"))
                    forms.extend((full.text, short.text))
                self.assertCountEqual(case.citations, forms)
