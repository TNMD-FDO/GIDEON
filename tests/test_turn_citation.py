"""The caselaw citation format, streamed tag resolution, and its report."""

import json
import unittest
from collections import Counter
from collections.abc import MutableMapping
from dataclasses import FrozenInstanceError, replace
from datetime import date
from pathlib import Path
from typing import cast

from gideon.host.render.worker import QUALIFIERS, TREATMENT_SIGNALS
from gideon.turn import citation, prompt, tier

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "rendered-citation.json"
# The format's published caselaw examples, each a recorded form's expected text.
CASELAW_EXAMPLES = (
    "United States v. Burris, 912 F.3d 386, 397 (6th Cir. 2019) (en banc) [3]",
    "Burris, 912 F.3d at 398 [3]",
    "Smith v. Jones, 45 F.4th 100, 112 (9th Cir. 2022) (Lee, J., dissenting) [persuasive] [7]",
    "Doe v. Roe, 500 U.S. 1, 5 (1991) (syllabus — not the opinion of the Court) [12]",
    "State v. Kim, 300 F.3d 10 (6th Cir. 2002) (section not identified) [9]",
    "Jones v. Doe, 12 F. App'x 300 (6th Cir. 2001) [unpublished] [14]",
    "United States v. Bricker, 123 F.3d 456, 460 (6th Cir. 1999) (overruled in part — see Hall, 6th Cir. 2026) [3]",
    "Bricker, 123 F.3d 456 (6th Cir. 1999) (negative cite: Doe, 9th Cir. 2021 — check) [3]",
)


class RenderedCitation(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def hit(self, form: str) -> citation.CitationHit:
        facts = self.fixture["defaults"] | self.fixture["examples"][form]["hit"]
        decided = facts["decided_date"]
        risk = facts.get("risk")
        return citation.CitationHit(**(facts | {
            "decided_date": date.fromisoformat(decided) if decided is not None else None,
            "reporter_cites": tuple(facts["reporter_cites"]),
            "risk": citation.RiskSignal(**risk) if risk is not None else None,
        }))

    def test_recorded_citations(self) -> None:
        self.assertEqual(citation.CITATION_FORMAT, self.fixture["citation_format"])
        for form, example in self.fixture["examples"].items():
            with self.subTest(form=form):
                hit = self.hit(form)
                self.assertEqual(citation.render_citation(hit, short=example.get("short", False)), example["expected"])
                if "shown_cite" in example:
                    self.assertEqual(citation.shown_cite(hit), example["shown_cite"])

    def test_the_caselaw_examples_are_recorded_verbatim(self) -> None:
        expected = {example["expected"] for example in self.fixture["examples"].values()}
        for line in CASELAW_EXAMPLES:
            with self.subTest(line=line):
                self.assertIn(line, expected)

    def test_a_controlling_published_hit_carries_no_badge(self) -> None:
        base = self.hit("full controlling published opinion without a pincite")
        for authority_tier in sorted(tier.CONTROLLING_TIERS - {"authority"}):
            with self.subTest(authority_tier=authority_tier):
                hit = replace(base, authority_tier=cast(tier.AuthorityTier, authority_tier))
                for short in (False, True):
                    rendered = citation.render_citation(hit, short=short)
                    self.assertEqual(rendered.count("["), 1)
                    self.assertTrue(rendered.endswith(" [3]"))

    def test_section_and_status_tables_match_the_turn_vocabularies(self) -> None:
        self.assertEqual(citation.SECTION_LABELS.keys(), prompt.SECTION_LABELS.keys())
        self.assertEqual(citation.STATUS_BADGES.keys(), set(tier.PRECEDENTIAL_VALUES))

    def test_risk_word_tables_match_the_worker_vocabularies(self) -> None:
        self.assertEqual(citation.SIGNAL_WORDS.keys(), set(TREATMENT_SIGNALS))
        self.assertEqual(citation.QUALIFIER_WORDS.keys(), set(QUALIFIERS))

    def test_a_caution_list_signal_refuses_to_render(self) -> None:
        base = self.hit("negative list without a qualifier")
        assert base.risk is not None
        hit = replace(base, risk=replace(base.risk, state="caution"))
        for short in (False, True):
            with self.subTest(short=short), self.assertRaisesRegex(ValueError, "a list risk signal cannot be caution"):
                citation.render_citation(hit, short=short)
        with self.assertRaisesRegex(ValueError, "a list risk signal cannot be caution"):
            citation.CitationStream((hit,))

    def test_risk_counts_and_entries_follow_rendered_mentions(self) -> None:
        forms = (
            "negative pattern in part",
            "negative list without a qualifier",
            "short flagged case",
            "caution pattern without source facts",
            "per curiam",
        )
        hits = tuple(self.hit(form) for form in forms)
        examples = [self.fixture["examples"][form] for form in forms]
        states = [
            None if example.get("short") else example["hit"].get("risk", {}).get("state")
            for example in examples
        ]
        stream = citation.CitationStream(hits)
        initial = stream.report
        tags = "".join(f"[SRC:{hit.number}]" for hit in hits)
        self.assertEqual(stream.feed(tags) + stream.finish(), "; ".join(example["expected"] for example in examples))
        self.assertEqual(stream.report.risk, Counter(state for state in states if state is not None))
        self.assertEqual([entry.risk for entry in stream.report.entries], states)
        self.assertEqual(initial.risk, {})
        with self.assertRaises(TypeError):
            cast(MutableMapping[str, int], stream.report.risk)["negative"] = 100

    def test_reserved_tiers_refuse_to_render(self) -> None:
        base = self.hit("full controlling published opinion without a pincite")
        reserved: dict[tier.AuthorityTier, object] = self.fixture["reserved"]
        for authority_tier in reserved:
            for short in (False, True):
                with self.subTest(authority_tier=authority_tier, short=short):
                    hit = replace(base, authority_tier=authority_tier)
                    with self.assertRaisesRegex(ValueError, "reserved citation authority tier"):
                        citation.render_citation(hit, short=short)

    def test_repr_omits_citation_facts(self) -> None:
        hit = self.hit("whole court name with a record-order non-vendor fallback")
        assert hit.case_name is not None and hit.docket is not None and hit.court_form is not None
        rendered = repr(hit)
        for fact in (hit.case_name, hit.docket, hit.court_form, *hit.reporter_cites):
            self.assertNotIn(fact, rendered)
        for field in ("decided_date", "footnote_label", "section_author", "en_banc", "pincite"):
            self.assertNotIn(f"{field}=", rendered)
        flagged = self.hit("negative pattern in part")
        assert flagged.risk is not None and flagged.risk.name is not None
        self.assertNotIn(flagged.risk.name, repr(flagged))
        self.assertNotIn(flagged.risk.name, repr(flagged.risk))


class StreamedCitation(unittest.TestCase):
    def setUp(self) -> None:
        self.majority = citation.CitationHit(
            number=1, chunk_id="fictitious-majority", doc_id="fictitious-harbor", case_name="Fictitious Harbor v. Beacon",
            reporter_cites=("999 F.3d 42",), docket="98-42", court_form="6th Cir.", decided_date=date(2020, 3, 3),
            section_type="majority", footnote_label=None, authority_tier="persuasive", precedential="unpublished",
        )
        self.footnote = replace(self.majority, number=2, chunk_id="fictitious-footnote", section_type="footnote")
        self.docket = replace(
            self.majority, number=3, chunk_id="fictitious-other-chunk", doc_id="fictitious-other-doc",
            reporter_cites=("2020 WL 999000",), authority_tier="circuit_unpublished", precedential="unknown",
        )
        self.hits = (self.majority, self.footnote, self.docket)
        self.full = "Fictitious Harbor v. Beacon, 999 F.3d 42 (6th Cir. 2020) [persuasive] [unpublished] [1]"
        self.short = "Fictitious Harbor, 999 F.3d 42 [persuasive] [unpublished] [1]"
        self.empty = citation.GateReport(
            citation_format=citation.CITATION_FORMAT, tags=0, resolved=0, outside_final_set=0, malformed=0,
            full=0, short=0, sections={}, badges={}, footnotes_unnumbered=0, docket_form=0,
            entries=(), entries_truncated=False,
        )
        self.first_mention = replace(
            self.empty, tags=1, resolved=1, full=1, sections={"majority": 1}, badges={"persuasive": 1, "unpublished": 1},
            entries=(citation.TagEntry(1, 1, self.majority.chunk_id),),
        )

    def assert_all_splits(self, text: str, expected: str, report: citation.GateReport) -> None:
        for split in range(len(text) + 1):
            with self.subTest(text=text, split=split):
                stream = citation.CitationStream(self.hits)
                self.assertEqual(stream.feed(text[:split]) + stream.feed(text[split:]) + stream.finish(), expected)
                self.assertEqual(stream.report, report)
        stream = citation.CitationStream(self.hits)
        self.assertEqual("".join(stream.feed(char) for char in text) + stream.finish(), expected)
        self.assertEqual(stream.report, report)

    def test_neighbouring_resolutions_keep_each_hit_and_shorten_by_document(self) -> None:
        full_docket = "Fictitious Harbor v. Beacon, No. 98-42 (6th Cir. Mar. 3, 2020) [publication status unknown] [3]"
        short_docket = "Fictitious Harbor, No. 98-42 [publication status unknown] [3]"
        short_footnote = "Fictitious Harbor, 999 F.3d 42 [fn] [persuasive] [unpublished] [2]"
        self.assert_all_splits(
            "The harbor. [SRC:1][SRC:2] \n\t[SRC:3], then [SRC:1] and [SRC:3].",
            f"The harbor. {self.full}; {short_footnote}; {full_docket}, then {self.short} and {short_docket}.",
            replace(
                self.empty, tags=5, resolved=5, full=2, short=3, sections={"majority": 4, "footnote": 1},
                badges={"persuasive": 3, "unpublished": 3, "unknown": 2}, footnotes_unnumbered=1, docket_form=2,
                entries=tuple(citation.TagEntry(index, hit.number, hit.chunk_id) for index, hit in enumerate(
                    (self.majority, self.footnote, self.docket, self.majority, self.docket), 1,
                )),
            ),
        )

    def test_unresolved_tags_pass_through_with_their_reasons(self) -> None:
        malformed = (
            "[SRC:0]", "[SRC:01]", "[SRC:]", "[SRC:+1]", "[SRC:-1]", "[SRC: 1]", "[SRC:1 ]", "[SRC:١]",
            "[SRC:not a number]", "[SRC:[SRC:1]]",
        )
        text = "Fictitious markers [SRC:9] " + " ".join(malformed)
        self.assert_all_splits(text, text, replace(
            self.empty, tags=1 + len(malformed), outside_final_set=1, malformed=len(malformed),
            entries=(citation.TagEntry(1, 9, reason="outside_final_set"), *(
                citation.TagEntry(index, None, reason="malformed") for index, _ in enumerate(malformed, 2)
            )),
        ))

    def test_candidate_bound_distinguishes_closed_and_unclosed_tags(self) -> None:
        digits = "9" * (citation.TAG_LENGTH_LIMIT - len("[SRC:]"))
        closed = f"[SRC:{digits}]"
        self.assert_all_splits(closed, closed, replace(
            self.empty, tags=1, outside_final_set=1,
            entries=(citation.TagEntry(1, int(digits), reason="outside_final_set"),),
        ))
        too_long = f"[SRC:{digits}9"
        malformed = replace(self.empty, tags=1, malformed=1, entries=(citation.TagEntry(1, None, reason="malformed"),))
        for text in (too_long, f"{too_long}99]"):
            self.assert_all_splits(text, text, malformed)
        stream = citation.CitationStream(self.hits)
        self.assertEqual(stream.feed(too_long[:-1]), "")
        self.assertEqual(stream.feed(too_long[-1:]), too_long)
        self.assertEqual(stream.report, malformed)

    def test_divergent_openings_release_plain_text_and_can_start_a_new_tag(self) -> None:
        plain = "A bracket [Note] and [SRx; another [SRC clue]"
        self.assert_all_splits(plain, plain, self.empty)
        self.assert_all_splits("[[SRC:1]", f"[{self.full}", self.first_mention)
        stream = citation.CitationStream(self.hits)
        self.assertEqual(stream.feed("A [SR"), "A ")
        self.assertEqual(stream.feed("x"), "[SRx")
        self.assertEqual(stream.report, self.empty)

    def test_finish_preserves_held_text_without_counting_an_incomplete_tag(self) -> None:
        for suffix in (" \n\t", " [SRC", " \t[SRC:1"):
            self.assert_all_splits(f"[SRC:1]{suffix}", f"{self.full}{suffix}", self.first_mention)
        stream = citation.CitationStream(self.hits)
        self.assertEqual(stream.feed("[SRC:1"), "")
        self.assertEqual(stream.feed("]"), self.full)
        self.assertEqual(stream.feed(" \t[SRC:"), "")
        self.assertEqual(stream.finish(), " \t[SRC:")
        self.assertEqual(stream.finish(), "")
        self.assertEqual(stream.report, self.first_mention)

    def test_unresolved_candidate_preserves_whitespace_and_breaks_neighbouring_resolutions(self) -> None:
        expected_report = replace(
            self.first_mention, tags=3, resolved=2, outside_final_set=1, short=1, sections={"majority": 2},
            badges={"persuasive": 2, "unpublished": 2}, entries=(
                *self.first_mention.entries,
                citation.TagEntry(2, 9, reason="outside_final_set"),
                citation.TagEntry(3, 1, self.majority.chunk_id),
            ),
        )
        self.assert_all_splits("[SRC:1] \t[SRC:9]  [SRC:1]", f"{self.full} \t[SRC:9]  {self.short}", expected_report)

    def test_report_snapshots_stay_frozen_and_content_free(self) -> None:
        stream = citation.CitationStream(self.hits)
        initial = stream.report
        plain = "A fictitious secret sentence. "
        self.assertEqual(stream.feed(f"{plain}[SRC:1]"), f"{plain}{self.full}")
        snapshot = stream.report
        self.assertEqual(snapshot, self.first_mention)
        self.assertEqual(stream.feed(" \t[SRC:"), "")
        self.assertIs(stream.report, snapshot)
        self.assertEqual(stream.feed("fictitious words]"), " \t[SRC:fictitious words]")
        self.assertEqual(stream.feed(" [SRC:2]"), " Fictitious Harbor, 999 F.3d 42 [fn] [persuasive] [unpublished] [2]")
        self.assertEqual(stream.finish(), "")
        self.assertEqual(initial, self.empty)
        self.assertEqual(snapshot, self.first_mention)
        self.assertEqual(stream.report.entries[1], citation.TagEntry(2, None, reason="malformed"))
        for text in (plain, "[SRC:fictitious words]", self.full):
            self.assertNotIn(text, repr(stream.report))
        for record, field in ((snapshot, "tags"), (snapshot.entries[0], "ordinal")):
            with self.assertRaises(FrozenInstanceError):
                setattr(record, field, 100)
        for counts in (snapshot.sections, snapshot.badges):
            with self.assertRaises(TypeError):
                cast(MutableMapping[str, int], counts)["fictitious"] = 100

    def test_an_unrenderable_hit_is_refused_before_any_text(self) -> None:
        for hit in (replace(self.majority, authority_tier="matter"), replace(self.majority, precedential="pending")):
            with self.subTest(hit=hit), self.assertRaises(ValueError):
                citation.CitationStream((hit,))

    def test_report_counts_footnotes_that_render_without_a_label(self) -> None:
        numbered = replace(self.footnote, footnote_label="8")
        overlong = replace(
            self.footnote, number=3, chunk_id="fictitious-overlong",
            footnote_label="x" * (citation.FOOTNOTE_LABEL_LIMIT + 1),
        )
        stream = citation.CitationStream((numbered, overlong))
        self.assertEqual(
            stream.feed("[SRC:2][SRC:3]"),
            "Fictitious Harbor v. Beacon, 999 F.3d 42 (6th Cir. 2020) [fn 8] [persuasive] [unpublished] [2]; "
            "Fictitious Harbor, 999 F.3d 42 [fn] [persuasive] [unpublished] [3]",
        )
        self.assertEqual(stream.report.sections, {"footnote": 2})
        self.assertEqual(stream.report.footnotes_unnumbered, 1)

    def test_entry_limit_preserves_order_and_keeps_counting(self) -> None:
        limit = citation.TAG_ENTRY_LIMIT
        stream = citation.CitationStream(self.hits)
        self.assertEqual(stream.feed("[SRC:1]" * limit), self.full + f"; {self.short}" * (limit - 1))
        entries = tuple(citation.TagEntry(index, 1, self.majority.chunk_id) for index in range(1, limit + 1))
        expected_at_limit = replace(
            self.first_mention, tags=limit, resolved=limit, short=limit - 1, sections={"majority": limit},
            badges={"persuasive": limit, "unpublished": limit}, entries=entries,
        )
        self.assertEqual(stream.report, expected_at_limit)
        self.assertEqual(stream.feed(" [SRC:9][SRC:?][SRC:1]"), f" [SRC:9][SRC:?]{self.short}")
        self.assertEqual(stream.report, replace(
            expected_at_limit, tags=limit + 3, resolved=limit + 1, outside_final_set=1, malformed=1, short=limit,
            sections={"majority": limit + 1}, badges={"persuasive": limit + 1, "unpublished": limit + 1},
            entries_truncated=True,
        ))
