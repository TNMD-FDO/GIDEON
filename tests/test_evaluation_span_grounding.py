"""The span-grounding definition over fictitious answers and recorded rows."""

import ast
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from typing import get_args

from gideon.evaluation import decision, judge, research_door, span_grounding
from gideon.turn import events

FIRST = research_door.Passage(
    1, "a" * 64, "b" * 64, "The fictitious panel required a written widget notice.",
    "Fictitious Quay v. Paper Harbor (Imaginary Court 2099) | Persuasive authority | Majority opinion",
)
SECOND = research_door.Passage(
    2, "c" * 64, "d" * 64, "The fictitious panel also required a signed widget notice.",
    "Fictitious Bay v. Cardboard Island (Imaginary Court 2098) | Persuasive authority | Dissenting opinion",
)
CLAIM = "The Imaginary Court decided the fictitious case in 2099."
SIGNAL = "Treatment signal: caution (fictitious later decision)"


def reply(
    released: str, sentences: tuple[research_door.SentenceSpan, ...],
    passages: tuple[research_door.Passage, ...] = (FIRST, SECOND),
) -> research_door.FullReply:
    evidence = tuple(passage.chunk_id for passage in passages)
    retrieval = research_door.Reply(
        generation_id="fictitious-generation", lockfiles=(), config_hash="e" * 64,
        chunk_ids=evidence, latency_ms=0, support_level="ok", exemption=None,
        fused_chunk_ids=evidence, floor_dropped_chunk_ids=frozenset(),
        final_set_chunk_ids=evidence, stage2_depth=0, scope_courts=None,
        scope_out_of_corpus=(), leg_chunk_ids={}, controlling_chunk_ids=(),
    )
    displayed = f"{released} [Fictitious Quay, {SIGNAL}]"
    return research_door.FullReply(
        retrieval=retrieval, evidence=evidence, passages=passages, answer=displayed,
        end="complete", family=None, attempts=1, text_events=1, timings_ms={},
        latency_ms=0, elapsed=None, scope_line=False, released=released, displayed=displayed,
        sentences=sentences,
    )


def claim_span(numbers: tuple[int, ...]) -> research_door.SentenceSpan:
    return research_door.SentenceSpan(0, len(CLAIM), "source_claim", "sentence", numbers)


def measured_row(
    case_id: str, repeat: int, *words: str,
    problem: bool = False, unread: int = 0, citation_only: int = 0,
) -> span_grounding.Row:
    outcomes = tuple(
        span_grounding.ClaimOutcome(
            ordinal, () if word == "passage-missing" else (FIRST.number,),
            () if word == "passage-missing" else (FIRST.chunk_id,), word,
        )
        for ordinal, word in enumerate(words, start=1)
    )
    return span_grounding.Row(case_id, repeat, problem, span_grounding.Reading(outcomes, unread, citation_only))


class Definition(unittest.TestCase):
    def test_imports_stay_within_pure_logic_and_type_references(self) -> None:
        path = Path(span_grounding.__file__)
        allowed = {decision.__name__, "gideon.evaluation.research_door", "gideon.evaluation.results"}
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = tuple(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                if node.module == "gideon.evaluation":
                    names = tuple(f"{node.module}.{alias.name}" for alias in node.names)
                else:
                    names = (node.module or "",)
            else:
                continue
            for name in names:
                self.assertTrue(name in allowed or name.split(".")[0] in sys.stdlib_module_names, name)

    def test_grading_failure_codes_are_the_judges_reasonless_codes(self) -> None:
        # The definition restates the judge's codes rather than importing a module that reaches the host,
        # so a code the judge adds must join the definition's list before a grading can record it.
        tree = ast.parse(Path(judge.__file__).read_text(encoding="utf-8"))
        codes = {
            node.args[1].value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_failed"
            and len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
        }
        self.assertIn("empty-reason", codes)
        self.assertEqual(span_grounding._GRADING_FAILURES, codes - {"empty-reason"})

    def test_only_source_claims_shown_as_sentences_are_eligible(self) -> None:
        span = claim_span((FIRST.number,))
        for kind in get_args(events.SentenceKind):
            for shown in get_args(events.SentenceShown):
                with self.subTest(kind=kind, shown=shown):
                    reading = span_grounding.find_claims(reply(CLAIM, (replace(span, kind=kind, shown=shown),)))
                    eligible = kind == "source_claim" and shown == "sentence"
                    self.assertEqual(reading.claims, (
                        (span_grounding.Claim(1, 0, len(CLAIM), (FIRST.number,)),) if eligible else ()
                    ))
                    self.assertEqual((reading.unread, reading.citation_only), (0, 0))

    def test_unread_and_citation_only_spans_keep_later_ordinals(self) -> None:
        offset = len(CLAIM)
        released = f"{CLAIM}  {CLAIM}"
        last = replace(
            claim_span((SECOND.number, FIRST.number, SECOND.number, 99)), start=offset + 2, end=len(released),
        )
        for field in ("kind", "shown", "passages"):
            with self.subTest(field=field):
                spans = (
                    replace(claim_span((1,)), **{field: None}),
                    research_door.SentenceSpan(offset, offset, "source_claim", "sentence", (1,)),
                    research_door.SentenceSpan(offset, offset + 2, "source_claim", "sentence", (2,)),
                    last,
                )
                reading = span_grounding.find_claims(reply(released, spans))
                self.assertEqual(reading, span_grounding.Claims(
                    (span_grounding.Claim(4, offset + 2, len(released), (FIRST.number, SECOND.number)),),
                    unread=1, citation_only=2,
                ))

    def test_claim_without_held_passages_or_with_missing_attribution_yields_no_slots(self) -> None:
        cases = (
            ((99,), (), (), "passage-missing"),
            ((), (), (), "passage-missing"),
            ((SECOND.number, FIRST.number), (FIRST.number, SECOND.number),
             (FIRST.chunk_id, SECOND.chunk_id), "attribution-missing"),
        )
        for tags, numbers, ids, failure in cases:
            with self.subTest(tags=tags):
                answer = reply(CLAIM, (claim_span(tags),), (FIRST, replace(SECOND, attribution=None)))
                claim, = span_grounding.find_claims(answer).claims
                outcome = span_grounding.prepare_claim(answer, claim)
                self.assertEqual(outcome, span_grounding.ClaimOutcome(1, numbers, ids, failure))
                assert isinstance(outcome, span_grounding.ClaimOutcome)
                row = span_grounding.Row("fictitious-no-evidence", 1, False, span_grounding.Reading((outcome,), 0, 0))
                self.assertIsNone(span_grounding.row_value(row))

    def test_slots_take_only_released_text_and_the_held_headings_and_bodies(self) -> None:
        answer = reply(
            CLAIM, (claim_span((SECOND.number, FIRST.number, 99, SECOND.number)),), (SECOND, FIRST),
        )
        claims = span_grounding.find_claims(answer)
        claim, = claims.claims
        request = span_grounding.prepare_claim(answer, claim)
        assert isinstance(request, span_grounding.ClaimRequest)
        self.assertEqual(dict(request), {
            "claim": CLAIM,
            "passages": (
                f"{FIRST.number}. {FIRST.attribution}\n{FIRST.text}\n\n"
                f"{SECOND.number}. {SECOND.attribution}\n{SECOND.text}"
            ),
        })
        self.assertIn(SIGNAL, answer.answer)
        self.assertNotIn(SIGNAL, request["claim"])
        self.assertNotIn(SIGNAL, request["passages"])

        outcome = request.outcome(span_grounding.SUPPORTED)
        failure = request.outcome("finish-reason")
        reading = span_grounding.Reading((outcome,), claims.unread, claims.citation_only)
        row = span_grounding.Row("fictitious-attribution", 1, False, reading)
        document = span_grounding.row_mapping(reading)
        report = span_grounding.report_lines((row,))
        for value in (answer, claims, claim, request, outcome, failure, reading, row, document, report):
            for private in (CLAIM, FIRST.text, SECOND.text, FIRST.attribution, SECOND.attribution, SIGNAL):
                assert private is not None
                self.assertNotIn(private, repr(value))


class Documents(unittest.TestCase):
    def test_document_has_closed_keys_and_round_trips(self) -> None:
        row = measured_row(
            "fictitious-measured", 1, span_grounding.SUPPORTED, span_grounding.UNSUPPORTED, "schema-violation",
            "passage-missing", "attribution-missing", unread=2, citation_only=3,
        )
        assert row.support is not None
        document = span_grounding.row_mapping(row.support)
        self.assertEqual(document, {
            "definition": span_grounding.DEFINITION_ID,
            "prompt": span_grounding.PROMPT_ID,
            "unread": 2,
            "citation-only": 3,
            "claims": [
                {
                    "ordinal": claim.ordinal, "passages": list(claim.passages), "chunk_ids": list(claim.chunk_ids),
                    **result,
                }
                for claim, result in zip(row.support.claims, (
                    {"verdict": span_grounding.SUPPORTED}, {"verdict": span_grounding.UNSUPPORTED},
                    {"failed": "schema-violation"},
                    {"failed": "passage-missing"}, {"failed": "attribution-missing"},
                ), strict=True)
            ],
        })
        self.assertEqual(span_grounding.read_document(json.loads(json.dumps(document))), row.support)

    def test_absent_malformed_and_unknown_documents_are_unmeasured(self) -> None:
        row = measured_row("fictitious-measured", 1, span_grounding.SUPPORTED)
        assert row.support is not None
        document = span_grounding.row_mapping(row.support)
        claims = document["claims"]
        assert isinstance(claims, list)
        claim, = claims
        assert isinstance(claim, dict)
        invalid: tuple[object, ...] = (
            None, [], {}, document | {"text": CLAIM},
            document | {"definition": "fictitious-other-definition@1"},
            document | {"prompt": "fictitious-other-prompt@1"},
            document | {"citation-only": True}, document | {"unread": -1}, document | {"claims": None},
            document | {"claims": [claim, claim]},
            document | {"claims": [claim | {"ordinal": False}]},
            document | {"claims": [claim | {"reason": CLAIM}]},
            document | {"claims": [claim | {"failed": "schema-violation"}]},
            document | {"claims": [claim | {"verdict": "fictitious verdict"}]},
            document | {"claims": [claim | {"passages": [2, 1], "chunk_ids": [SECOND.chunk_id, FIRST.chunk_id]}]},
            document | {"claims": [claim | {"chunk_ids": []}]},
            document | {"claims": [{"ordinal": 1, "passages": [1], "chunk_ids": [FIRST.chunk_id], "failed": CLAIM}]},
        )
        for value in invalid:
            with self.subTest(value=value):
                self.assertIsNone(span_grounding.read_document(value))


class Reporting(unittest.TestCase):
    def test_pooled_share_uses_claim_counts_and_ignores_rows_with_problems(self) -> None:
        rows = (
            measured_row("fictitious-smaller", 1, span_grounding.SUPPORTED, unread=1),
            measured_row(
                "fictitious-larger", 1, span_grounding.UNSUPPORTED, span_grounding.UNSUPPORTED, span_grounding.UNSUPPORTED,
                "finish-reason", "schema-violation", "finish-reason", "passage-missing", "attribution-missing",
                citation_only=2,
            ),
            measured_row("fictitious-empty", 1),
            measured_row("fictitious-problem", 1, span_grounding.UNSUPPORTED, problem=True, unread=99, citation_only=99),
            span_grounding.Row("fictitious-absent", 1, False, None),
        )
        self.assertEqual(span_grounding.count(rows), span_grounding.Counts(
            graded=4, supported=1, failed=(("finish-reason", 2), ("schema-violation", 1)),
            passage_missing=1, attribution_missing=1, unread=1, citation_only=2, no_source_claim=1,
        ))
        self.assertEqual(span_grounding.report_lines(iter(rows)), (
            "span grounding: 1/4 supported (0.250000)",
            "span grounding failed gradings: finish-reason 2, schema-violation 1",
            "span grounding: passage-missing 1, attribution-missing 1, unread 1, citation-only 2, "
            "answers with no source claim 1",
            "span grounding unsupported claims: fictitious-larger#1, fictitious-larger#2, fictitious-larger#3",
        ))
        self.assertEqual(tuple(span_grounding.row_value(row) for row in rows), (1.0, 0.0, None, None, None))

    def test_report_without_graded_claims_keeps_the_ungraded_counts(self) -> None:
        rows = (
            measured_row("fictitious-failed", 1, "finish-reason", "passage-missing", "attribution-missing"),
            # An unread sentence may have been a source claim, so only the claimless answer counts.
            measured_row("fictitious-unread", 1, unread=1, citation_only=1),
            measured_row("fictitious-claimless", 1),
        )
        self.assertEqual(span_grounding.report_lines(rows), (
            "span grounding: not yet measurable",
            "span grounding failed gradings: finish-reason 1",
            "span grounding: passage-missing 1, attribution-missing 1, unread 1, citation-only 1, "
            "answers with no source claim 1",
            "span grounding unsupported claims: none",
        ))


class PairedReading(unittest.TestCase):
    def test_defined_repeat_values_are_paired_by_case_and_cluster(self) -> None:
        alpha, beta, gamma = "fictitious-alpha", "fictitious-beta", "fictitious-gamma"
        added, removed = "fictitious-added", "fictitious-removed"
        candidate = (
            measured_row(alpha, 1, span_grounding.SUPPORTED),
            measured_row(alpha, 2, span_grounding.SUPPORTED, span_grounding.UNSUPPORTED),
            measured_row(alpha, 3, span_grounding.UNSUPPORTED, problem=True), measured_row(alpha, 4, "finish-reason"),
            measured_row(beta, 1, span_grounding.UNSUPPORTED), measured_row(gamma, 1, span_grounding.SUPPORTED),
            measured_row(added, 1, span_grounding.SUPPORTED),
        )
        comparand = (
            measured_row(alpha, 1, span_grounding.UNSUPPORTED), measured_row(beta, 1, span_grounding.SUPPORTED),
            measured_row(gamma, 1, span_grounding.UNSUPPORTED, span_grounding.SUPPORTED),
            measured_row(removed, 1, span_grounding.SUPPORTED),
        )
        expected_candidate = {alpha: (1.0, 0.5), beta: (0.0,), gamma: (1.0,), added: (1.0,)}
        expected_comparand = {alpha: (0.0,), beta: (1.0,), gamma: (0.5,), removed: (1.0,)}
        clusters = {alpha: "fictitious-shared", beta: "fictitious-shared", gamma: "fictitious-separate"}
        self.assertEqual(span_grounding.per_case_values(candidate), expected_candidate)
        self.assertEqual(span_grounding.per_case_values(comparand), expected_comparand)
        against = "fictitious-baseline"
        decision_metric = decision.DecisionMetric(span_grounding.DEFINITION_ID, True, lambda metrics: None)
        expected = decision.paired_decision(
            expected_candidate, expected_comparand, clusters, decision_metric,
            against=against, requested_repeats=4, completed_repeats=4, digest_equal=True,
        )
        self.assertEqual((expected.paired, expected.clusters, expected.candidate_only, expected.comparand_only), (3, 2, 1, 1))
        self.assertEqual(expected.mean_difference, (0.75 - 1.0 + 0.5) / 3)
        self.assertEqual(
            span_grounding.paired_line(
                iter(candidate), iter(comparand), clusters,
                against=against, requested_repeats=4, completed_repeats=4, digest_equal=True,
            ),
            decision.describe(expected),
        )

    def test_failed_read_and_absent_documents_have_fixed_reasons(self) -> None:
        candidate = (measured_row("fictitious-claim", 1, span_grounding.SUPPORTED),)
        missing = (span_grounding.Row("fictitious-claim", 1, False, None),)
        empty = (measured_row("fictitious-claim", 1),)
        def compare(rows: tuple[span_grounding.Row, ...] | None) -> str:
            return span_grounding.paired_line(
                candidate, rows, {}, against="fictitious-baseline",
                requested_repeats=1, completed_repeats=1, digest_equal=True,
            )

        self.assertEqual(
            compare(None),
            "span grounding: not compared (comparand support read failed)",
        )
        for rows in (missing, (replace(candidate[0], problem=True),), ()):
            self.assertEqual(
                compare(rows),
                "span grounding: not compared (comparand has no support documents)",
            )
        self.assertIn("nothing paired", compare(empty))


if __name__ == "__main__":
    unittest.main()
