"""The caselaw citation format, streamed tag resolution, and its report."""

import json
import unittest
from collections import Counter
from collections.abc import MutableMapping
from dataclasses import FrozenInstanceError, replace
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import cast, get_args

from test_turn_notice import assert_no_green_state

from gideon.host.render.worker import QUALIFIERS, TREATMENT_SIGNALS
from gideon.turn import citation, matterlegs, prompt, tier
from gideon.worker import sectionforms

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "rendered-citation.json"
NO_ANCHOR = citation.MentionPincite("unpinciteable", "no_anchor", "passage", None)
INVALID_FAMILY_NAMES: tuple[object, ...] = (
    "Quillwhistle", ("Quillwhistle", None), {}, 1, False, [], ["Quillwhistle"],
    ["Quillwhistle", None, None], [None, None], ["", None], [None, " \t"],
    [1, None], [None, False], [["Quillwhistle"], None],
)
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
            "family_names": citation.read_family_names(facts.get("family_names")),
            "risk": citation.RiskSignal(**(risk | {
                "family_names": citation.read_family_names(risk.get("family_names")),
            })) if risk is not None else None,
        }))

    def mention(self, form: str) -> citation.MentionPincite | None:
        facts = self.fixture["examples"][form].get("mention")
        return citation.MentionPincite(**facts) if facts is not None else None

    def parts(self, name: str) -> citation.CitationParts:
        return citation.build_citation_parts(
            self.hit(name), short=self.fixture["examples"][name].get("short", False), pincite=self.mention(name),
        )

    def assert_inline_citation(
        self, hit: citation.CitationHit, expected: str, *, short: bool, pincite: citation.MentionPincite | None = None,
    ) -> citation.RenderedSentence:
        reader = citation.TagReader((hit,))
        pieces = reader.feed(f"[SRC:{hit.number}]") + reader.finish()
        renderer = citation.CitationRenderer()
        if short:
            renderer.render(pieces)
        sentence = renderer.render(pieces, pincites=(pincite,) if pincite is not None else None)
        self.assertEqual(sentence.inline(), expected)
        return sentence

    def test_recorded_citations(self) -> None:
        self.assertEqual(citation.CITATION_FORMAT, self.fixture["citation_format"])
        self.assertEqual(citation.CITATION_FORMAT, 20)
        for form, example in self.fixture["examples"].items():
            with self.subTest(form=form):
                hit = self.hit(form)
                short, pincite = example.get("short", False), self.mention(form)
                self.assertEqual(citation.render_citation(hit, short=short, pincite=pincite), example["expected"])
                self.assert_inline_citation(hit, example["expected"], short=short, pincite=pincite)
                if "shown_cite" in example:
                    self.assertEqual(citation.shown_cite(hit), example["shown_cite"])

    def test_reporter_rank_follows_the_shown_cite(self) -> None:
        fallback = "999 Fictional Rep. 42"
        vendor = "2020 WL 12345"
        for rank, reporter in enumerate(citation._REPORTER_PREFERENCE):
            with self.subTest(reporter=reporter):
                name = reporter.upper().replace("'", "’")
                cite = f"999 {name}. 42"
                self.assertEqual(citation.reporter_rank((vendor, fallback, cite)), rank)
        self.assertEqual(
            citation.reporter_rank(("999 F.3d 42", "999 S. Ct. 42")),
            citation.reporter_rank(("999 S.Ct. 42",)),
        )
        self.assertEqual(citation.reporter_rank((fallback,)), len(citation._REPORTER_PREFERENCE))
        self.assertGreater(citation.reporter_rank((vendor,)), citation.reporter_rank((fallback,)))
        self.assertEqual(citation.reporter_rank(()), citation.reporter_rank((vendor,)))

    def test_full_then_short_across_documents_of_one_case(self) -> None:
        full_slip, short_slip = "full borrowed reporter citation", "short borrowed reporter citation"
        slip = self.hit(full_slip)
        reported = replace(slip, number=1, doc_id="fixture-beacon-reported", chunk_id="fixture-reported-chunk")
        separate = replace(reported, number=3, doc_id="fixture-other-case", case_key=None)
        self.assertEqual(separate.case, separate.doc_id)

        for first, second, expected_slip in ((reported, slip, short_slip), (slip, reported, full_slip)):
            with self.subTest(first=first.doc_id):
                renderer = citation.CitationRenderer()
                for hit, form in ((first, "full"), (second, "short"), (separate, "full")):
                    reader = citation.TagReader((hit,))
                    pieces = reader.feed(f"[SRC:{hit.number}]") + reader.finish()
                    pincite = self.mention(expected_slip) if hit is slip else None
                    sentence = renderer.render(pieces, pincites=(pincite,) if pincite is not None else None)
                    placed, = sentence.placed
                    self.assertEqual(placed.form, form)
                    if hit is slip:
                        self.assertEqual(sentence.inline(), self.fixture["examples"][expected_slip]["expected"])

    def test_recorded_citation_parts(self) -> None:
        expected_parts = json.loads(FIXTURE.with_name("citation-pieces.json").read_text(encoding="utf-8"))
        self.assertEqual(expected_parts.pop("citation_format"), self.fixture["citation_format"])
        self.assertEqual(expected_parts.keys(), self.fixture["examples"].keys())
        for name, expected in expected_parts.items():
            with self.subTest(name=name):
                example = self.fixture["examples"][name]
                parts = self.parts(name)
                self.assertEqual(expected["form"], "short" if example.get("short", False) else "full")
                self.assertEqual(parts.whole, example["expected"])
                self.assertEqual(parts.bare, expected["bare"])
                self.assertEqual(parts.line, expected["line"])
                self.assertEqual(parts.badge_keys, tuple(expected["badge_keys"]))
                self.assertEqual(parts.whole, " ".join(filter(None, (
                    parts.lead, parts.line, parts.risk, parts.section, *parts.badges.values(), parts.marker,
                ))))
                self.assertEqual(repr(parts), f"{type(parts).__name__}()")
                assert_no_green_state(self, parts.bare)

    def test_placed_citation_keeps_the_form_bare_text_and_line_of_its_use(self) -> None:
        expected_parts = json.loads(FIXTURE.with_name("citation-pieces.json").read_text(encoding="utf-8"))
        for name in (
            "en banc with a pincite",
            "short with a pincite",
            "full reporter citation with an unavailable pincite",
        ):
            with self.subTest(name=name):
                hit = self.hit(name)
                example = self.fixture["examples"][name]
                expected = expected_parts[name]
                mention = self.mention(name)
                assert mention is not None
                sentence = self.assert_inline_citation(
                    hit, example["expected"], short=example.get("short", False), pincite=mention,
                )
                self.assertEqual(sentence.placed, (citation.PlacedCitation(
                    0, "", example["expected"], hit.number,
                    form=expected["form"], bare_text=expected["bare"], unpinciteable_line=expected["line"],
                    pages=mention.pages, pincite="found" if mention.pages else "unavailable",
                    full_bare_text=citation.build_citation_parts(hit, pincite=mention).bare,
                ),))
                (placed,) = sentence.placed
                for text in (placed.text, placed.bare_text, placed.unpinciteable_line):
                    if text:
                        self.assertNotIn(text, repr(placed))

    def test_named_badge_cases(self) -> None:
        for name, keys in (
            ("full controlling published opinion without a pincite", ()),
            ("persuasive published opinion", ("persuasive",)),
            ("unpublished Federal Appendix opinion", ("unpublished",)),
            ("unknown publication status", ("unknown",)),
            ("persuasive unpublished opinion", ("persuasive", "unpublished")),
            ("short footnote with both applicable badges", ("persuasive", "unknown")),
        ):
            with self.subTest(name=name):
                parts = self.parts(name)
                self.assertEqual(parts.badge_keys, keys)
                self.assertEqual(parts.whole, " ".join((parts.bare, *parts.badges.values(), parts.marker)))

    def test_named_section_and_footnote_labels_are_bare(self) -> None:
        for name in (
            "named dissent with a pincite and persuasive badge",
            "unidentified section",
            "numbered footnote",
            "unnumbered footnote",
            "bracket-labelled footnote",
            "footnote with a bracketed symbol",
            "footnote label with a stray bracket",
        ):
            with self.subTest(name=name):
                parts = self.parts(name)
                self.assertTrue(parts.section)
                self.assertEqual(parts.bare, f"{parts.lead} {parts.section}")

    def test_shown_footnote_label(self) -> None:
        hit = self.hit("numbered footnote")
        at_limit = "x" * citation.FOOTNOTE_LABEL_LIMIT
        for stored, shown in (
            ("[18]", "18"),
            ("[*]", "*"),
            ("18", "18"),
            ("*", "*"),
            ("[1", None),
            ("1]", None),
            ("[]", None),
            ("[[2]]", None),
            (at_limit + "x", None),
            (f"[{at_limit}]", at_limit),
            ("[ 18 ]", " 18 "),
        ):
            with self.subTest(stored=stored):
                self.assertEqual(citation.shown_section_attribution(replace(hit, footnote_label=stored)), (shown, None))

    def test_writing_labels_follow_own_and_parent_section_attribution(self) -> None:
        labelled = {"concurrence", "dissent", "concurrence_dissent", "plurality", "syllabus", "headmatter"}
        self.assertEqual(citation.LABELLED_SECTIONS, labelled)
        self.assertTrue(all(citation.SECTION_LABELS[section] for section in labelled))
        footnote = self.hit("numbered footnote")
        mark = f"[fn {footnote.footnote_label}]"
        author = "Quillwhistle"
        for section, fixed in citation.SECTION_LABELS.items():
            for stored in (author, None, author.upper()):
                with self.subTest(section=section, author=stored):
                    expected = fixed if section in labelled else None
                    if section in citation.NAMED_SECTIONS and stored == author:
                        expected = f"({author}, J., {citation.NAMED_SECTIONS[section]})"
                    own = replace(footnote, section_type=section, section_author=stored)
                    nested = replace(footnote, parent_section_type=section, parent_section_author=stored)
                    self.assertEqual(citation.writing_label(own), expected)
                    self.assertEqual(citation.writing_label(nested), expected)
                    if expected is not None:
                        self.assertEqual(citation.build_citation_parts(own).section, expected)
                    self.assertEqual(citation.build_citation_parts(nested).section, f"{expected} {mark}" if expected else mark)
                    self.assertEqual(citation.shown_section_attribution(nested), (footnote.footnote_label, None))
        self.assertIsNone(citation.writing_label(footnote))

    def test_form_vocabulary_matches_the_worker(self) -> None:
        self.assertEqual(citation.SECTION_FORMS, sectionforms.FORMS)

    def test_each_form_labels_each_named_type_with_or_without_an_author(self) -> None:
        footnote = self.hit("numbered footnote")
        mark = f"[fn {footnote.footnote_label}]"
        for form in sectionforms.FORMS:
            for section in citation.NAMED_SECTIONS:
                for author in ("Quillwhistle", None, "QUILLWHISTLE"):
                    with self.subTest(form=form, section=section, author=author):
                        if author == "Quillwhistle":
                            expected = f"({author}, J., {form})"
                        elif form in ("concurring", "dissenting"):
                            expected = f"({form} opinion)"
                        else:
                            expected = f"(opinion {form})"
                        own = replace(footnote, section_type=section, section_author=author, section_form=form)
                        nested = replace(footnote, parent_section_type=section, parent_section_author=author,
                                         parent_section_form=form)
                        for hit in (own, nested):
                            self.assertEqual(citation.writing_label(hit), expected)
                            self.assertEqual(citation.writing_form(hit), form)
                            for short in (False, True):
                                label = f"{expected} {mark}" if hit is nested else expected
                                self.assertEqual(citation.build_citation_parts(hit, short=short).section, label)

    def test_form_is_shown_only_for_the_labelled_separate_writing(self) -> None:
        footnote = self.hit("numbered footnote")
        form = "concurring in the judgment"
        for section in citation.SECTION_LABELS:
            if section in citation.NAMED_SECTIONS:
                continue
            with self.subTest(section=section):
                own = replace(footnote, section_type=section, section_form=form)
                nested = replace(footnote, parent_section_type=section, parent_section_form=form, section_form=form)
                for hit in (own, nested):
                    self.assertIsNone(citation.writing_form(hit))
                    without_forms = replace(hit, section_form=None, parent_section_form=None)
                    self.assertEqual(citation.writing_label(hit), citation.writing_label(without_forms))
                    self.assertEqual(citation.render_citation(hit), citation.render_citation(without_forms))
        own = replace(footnote, section_type="concurrence", parent_section_type="dissent", parent_section_form=form)
        nested = replace(footnote, parent_section_type="concurrence", section_form=form)
        for hit in (own, nested):
            self.assertIsNone(citation.writing_form(hit))
            self.assertEqual(citation.writing_label(hit), citation.SECTION_LABELS["concurrence"])

    def test_footnote_without_a_bounded_label_keeps_its_parent_label(self) -> None:
        hit = self.hit("full footnote with named concurrence")
        expected = f"({hit.parent_section_author}, J., concurring)"
        for stored in (None, "", "[1", "x" * (citation.FOOTNOTE_LABEL_LIMIT + 1)):
            with self.subTest(stored=stored):
                unnumbered = replace(hit, footnote_label=stored)
                self.assertEqual(citation.writing_label(unnumbered), expected)
                self.assertEqual(citation.shown_section_attribution(unnumbered), (None, None))
                for short in (False, True):
                    self.assertEqual(citation.build_citation_parts(unnumbered, short=short).section, f"{expected} [fn]")

    def test_named_full_and_short_parts(self) -> None:
        for name, separator in (("en banc with a pincite", ", "), ("short with a pincite", " at ")):
            with self.subTest(name=name):
                mention = self.mention(name)
                assert mention is not None and mention.pages is not None
                parts = self.parts(name)
                self.assertIn(separator + mention.pages, parts.lead)
                self.assertIsNone(parts.line)
        self.assertTrue(self.parts("en banc with a pincite").lead.endswith("(en banc)"))

        name = "full reporter citation with an unavailable pincite"
        parts = self.parts(name)
        self.assertIn(self.hit(name).reporter_cites[0], parts.lead)
        self.assertIsNotNone(parts.line)

        name = "stored singular docket prefix"
        docket = self.hit(name).docket
        assert docket is not None
        parts = self.parts(name)
        self.assertIn(docket, parts.lead)
        self.assertIsNone(parts.line)

        parts = self.parts("negative pattern on other grounds with en banc and attribution")
        assert parts.risk is not None
        self.assertNotIn(parts.risk, parts.bare)
        self.assertIsNone(self.parts("short flagged case").risk)

    def test_bare_citation_can_be_empty(self) -> None:
        hit = self.hit("only attribution and marker without name cite or docket")
        parts = citation.build_citation_parts(replace(hit, section_type=self.fixture["defaults"]["section_type"]))
        self.assertEqual(parts.bare, "")
        self.assertEqual(parts.whole, f"[{hit.number}]")

    def test_supreme_court_docket_court_is_shown_only_in_full_docket_form(self) -> None:
        hit = self.hit("Supreme Court docket with an exact date")
        self.assertEqual(
            citation.render_citation(replace(hit, decided_date=None)),
            "Fictitious Beacon v. Lantern, No. 99-100 (U.S.) [1]",
        )
        self.assertEqual(citation.render_citation(hit, short=True), "Fictitious Beacon, No. 99-100 [1]")
        self.assertEqual(
            citation.render_citation(replace(hit, docket=None)),
            "Fictitious Beacon v. Lantern (Mar. 3, 2020) [1]",
        )

    def test_full_forms_with_false_and_null_en_banc_status(self) -> None:
        for form, status in (("full opinion marked false for en banc", False), ("full opinion with unread en banc status", None)):
            with self.subTest(form=form):
                self.assertIs(self.fixture["examples"][form]["hit"]["en_banc"], status)
                hit = self.hit(form)
                self.assertNotIn("(en banc)", citation.render_citation(hit))

    def test_the_caselaw_examples_are_recorded_verbatim(self) -> None:
        expected = {example["expected"] for example in self.fixture["examples"].values()}
        for line in CASELAW_EXAMPLES:
            with self.subTest(line=line):
                self.assertIn(line, expected)

    def test_short_name_uses_the_named_party_and_preserves_undivided_names(self) -> None:
        for caption, expected in (
            ("Fictitious Harbor v. Beacon", "Fictitious Harbor"),
            ("United States v. Fictitious Beacon", "Fictitious Beacon"),
            ("In re Fictitious Harbor", "In re Fictitious Harbor"),
        ):
            with self.subTest(caption=caption):
                self.assertEqual(citation.short_name(caption), expected)

    def test_short_form_party_agrees_with_the_full_caption_and_source_party(self) -> None:
        captions: set[str | None] = {self.fixture["defaults"]["case_name"]}
        for group in ("examples", "names"):
            for example in self.fixture[group].values():
                facts = example["hit"]
                captions.add(facts.get("case_name"))
                if risk := facts.get("risk"):
                    captions.add(risk["name"])

        base = replace(
            self.hit("full reporter citation with an unavailable pincite"),
            reporter_cites=(), docket=None, court_form=None, decided_date=None, en_banc=None, risk=None,
        )
        for caption in sorted(name for name in captions if name is not None):
            with self.subTest(caption=caption):
                hit = replace(base, case_name=caption)
                full = citation.build_citation_parts(hit).lead
                short = citation.build_citation_parts(hit, short=True).lead
                stepped, shapes = citation.caption_step(caption)
                if not shapes:
                    self.assertEqual(stepped, caption)
                first, versus, second = stepped.partition(" v. ")
                if versus and first.strip() and second.strip():
                    self.assertEqual(short, citation.source_party(caption))
                    self.assertIn(versus, full)
                    self.assertIn(short, full.split(versus, 1))
                else:
                    self.assertEqual(full, stepped)
                    self.assertEqual(short, citation.short_name(stepped))

    def test_a_controlling_published_hit_carries_no_badge(self) -> None:
        base = self.hit("full controlling published opinion without a pincite")
        for authority_tier in sorted(tier.CONTROLLING_TIERS - {"authority"}):
            with self.subTest(authority_tier=authority_tier):
                hit = replace(base, authority_tier=cast(tier.AuthorityTier, authority_tier))
                for short in (False, True):
                    rendered = citation.render_citation(hit, short=short)
                    self.assertEqual(rendered.count("["), 1)
                    self.assertTrue(rendered.endswith(" [3]"))
                    self.assert_inline_citation(hit, rendered, short=short)

    def test_section_and_status_tables_match_the_turn_vocabularies(self) -> None:
        self.assertEqual(citation.SECTION_LABELS.keys(), prompt.SECTION_LABELS.keys())
        self.assertEqual(citation.STATUS_BADGES.keys(), set(tier.PRECEDENTIAL_VALUES))
        self.assertEqual(citation.NAMED_SECTIONS.keys(), {"concurrence", "dissent", "concurrence_dissent"})

    def test_single_name_accepts_letters_and_internal_apostrophes_or_hyphens(self) -> None:
        for value in ("Willow", "Áster", "Finch-Willow", "O'Willow", "O’Willow", "McQuillwhistle"):
            with self.subTest(value=value):
                self.assertEqual(citation.single_name(value), value)

    def test_single_name_refuses_titles_and_values_outside_the_name_shape(self) -> None:
        for value in (
            None, "", "  ", "Rowan Finch", "Justice", "Judge", "Chief", "Court", "The", "Mr",
            "WILLOW", "willow", "W", "Willow-", "Willow’", "Willow.", "Willow2", "Finch--Willow", " Willow",
            "McQUILLWHISTLE",
        ):
            with self.subTest(value=value):
                self.assertIsNone(citation.single_name(value))

    def test_risk_word_tables_match_the_worker_vocabularies(self) -> None:
        self.assertEqual(citation.SIGNAL_WORDS.keys(), set(TREATMENT_SIGNALS))
        self.assertEqual(citation.QUALIFIER_WORDS.keys(), set(QUALIFIERS))

    def test_risk_parenthetical_uses_the_rewritten_in_re_name(self) -> None:
        risk = citation.RiskSignal(
            state="negative", source="pattern", signal="reversed", qualifier="none",
            name=self.hit("full in re with a designation").case_name, court_form=None, year=None,
        )
        self.assertEqual(citation.render_risk(risk), "(reversed — see In re Lantern)")

    def test_a_caution_list_signal_refuses_to_render(self) -> None:
        base = self.hit("negative list without a qualifier")
        assert base.risk is not None
        hit = replace(base, risk=replace(base.risk, state="caution"))
        for short in (False, True):
            with self.subTest(short=short), self.assertRaisesRegex(ValueError, "a list risk signal cannot be caution"):
                citation.render_citation(hit, short=short)
        with self.assertRaisesRegex(ValueError, "a list risk signal cannot be caution"):
            citation.TagReader((base, replace(hit, number=base.number + 1)))

    def test_caution_and_list_signals_refuse_an_actor(self) -> None:
        for form, message in (
            ("caution pattern", "a caution risk signal cannot name an actor"),
            ("negative list without a qualifier", "a list risk signal cannot name an actor"),
        ):
            risk = self.hit(form).risk
            assert risk is not None
            with self.subTest(form=form), self.assertRaisesRegex(ValueError, message):
                citation.render_risk(replace(risk, actor=True))

    def test_risk_counts_and_entries_follow_rendered_mentions(self) -> None:
        forms = (
            "negative pattern on other grounds with en banc and attribution",
            "negative list without a qualifier",
            "short flagged case",
            "caution pattern without source facts",
            "full controlling published opinion without a pincite",
        )
        hits = tuple(self.hit(form) for form in forms)
        examples = [self.fixture["examples"][form] for form in forms]
        states = [
            None if example.get("short") else example["hit"].get("risk", {}).get("state")
            for example in examples
        ]
        reader = citation.TagReader(hits)
        renderer = citation.CitationRenderer()
        tally = citation.TagTally()
        initial = renderer.report(tally)
        tagged = "".join(f"[SRC:{hit.number}]" for hit in hits)
        pieces = reader.feed(tagged) + reader.finish()
        rendered = renderer.render(pieces, pincites=(NO_ANCHOR,) * len(hits))
        tally.add(pieces, shown=rendered.citations)
        report = renderer.report(tally)
        self.assertEqual(rendered.inline(), "; ".join(
            citation.render_citation(hit, short=example.get("short", False), pincite=NO_ANCHOR)
            for hit, example in zip(hits, examples, strict=True)
        ))
        self.assertEqual(report.risk, Counter(state for state in states if state is not None))
        self.assertEqual([entry.risk for entry in report.entries], states)
        self.assertEqual(initial.risk, {})
        keeper = citation.CitationRenderer()
        keeper.keep(rendered)
        self.assertEqual(keeper.report(tally), report)
        with self.assertRaises(TypeError):
            cast(MutableMapping[str, int], report.risk)["negative"] = 100

    def test_matter_forms_keep_the_neutral_name_mark_and_number_alone(self) -> None:
        """Full and short matter forms have no court, pincite or badges."""
        self.assertEqual(citation.UPLOAD_SECTION_TYPES, matterlegs.UPLOAD_SECTION_TYPES)
        pincite = self.mention("en banc with a pincite")
        assert pincite is not None and pincite.pages
        for example in self.fixture["matter"]:
            stored = example["stored"]
            shown = citation.matter_name(stored) if stored else None
            self.assertEqual(shown, example["shown"])
            for section in sorted(matterlegs.UPLOAD_SECTION_TYPES):
                hit = replace(fictitious_hit(), authority_tier="matter", section_type=section, case_name=shown)
                for short in (False, True):
                    with self.subTest(section=section, short=short, named=bool(stored)):
                        parts = citation.build_citation_parts(hit, short=short, pincite=pincite)
                        self.assertEqual((parts.whole, parts.bare), (example["expected"], example["bare"]))
                        self.assertEqual((parts.section, parts.line, parts.risk, parts.badge_keys), ("[matter]", None, None, ()))
                        self.assert_inline_citation(hit, example["expected"], short=short, pincite=pincite)
                        if shown:
                            self.assertNotIn(shown, repr(parts))
                            self.assertNotIn(shown, repr(hit))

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
        for field in ("decided_date", "footnote_label", "section_author", "en_banc", "page_facts",
                      "parent_section_type", "parent_section_author", "section_form", "parent_section_form"):
            self.assertNotIn(f"{field}=", rendered)
        nested = self.hit("full footnote with named concurrence")
        assert nested.parent_section_author is not None and nested.parent_section_type is not None
        self.assertNotIn(nested.parent_section_author, repr(nested))
        self.assertNotIn(nested.parent_section_type, repr(nested))
        for name in ("named concurrence in the judgment", "short footnote with a parent form"):
            formed = self.hit(name)
            form = formed.section_form or formed.parent_section_form
            assert form is not None
            self.assertNotIn(form, repr(formed))
        flagged = self.hit("negative pattern in part")
        assert flagged.risk is not None and flagged.risk.name is not None
        self.assertNotIn(flagged.risk.name, repr(flagged))
        self.assertNotIn(flagged.risk.name, repr(flagged.risk))


class CaptionStep(unittest.TestCase):
    conley_first = "Steven J. Conley"
    conley_second = "Melvin Rigdon Davis Martin Jenetta Dandridge Ted Arnold Angel Navarro James Hager"
    conley_caption = f"{conley_first}, Conley-Appellant v. {conley_second}"

    def test_caption_rewrites_cover_every_shape_and_are_stable_on_a_second_pass(self) -> None:
        rewritten = (
            ("In re John W. Franklin", "In re Franklin", ("in re party",)),
            ("In Re Edward Hanserd, Movant", "In re Hanserd", ("in re opening", "designation", "in re party")),
            ("In re: Anthony Mazzio v.", "In re Mazzio", ("dangling v.", "in re opening", "in re party")),
            ("Larry Boyett, Jr. v.", "Larry Boyett, Jr.", ("dangling v.",)),
            ("Barrett v. United States Revisions: 1/14/26", "Barrett v. United States", ("revision label",)),
            (
                "United States of America, Plaintiff-Appellee/cross-Appellant v. "
                "Anthony Sheppard, Defendant-Appellant/cross-Appellee",
                "United States v. Anthony Sheppard",
                ("designation", "united states of america", "designation"),
            ),
            ("In Re Carl Green, Movant", "In re Green", ("in re opening", "designation", "in re party")),
            ("In re: Bowen, Edward v.", "In re Bowen", ("dangling v.", "in re opening", "in re party")),
            ("Inre Dewitt McDonald v.", "In re McDonald", ("dangling v.", "in re opening", "in re party")),
            (
                "United States of America, and Cross-Appellee v. Ekelman & Associates, Inc.",
                "United States v. Ekelman & Associates, Inc.",
                ("designation", "united states of america"),
            ),
            ("Weir v. The United States of America.", "Weir v. United States", ("united states of america",)),
            (
                "Hindu Incense, Plaintiff-Appellee/cross-Appellant v. "
                "Charles Meadows and Dorothy Meadows, Defendants-Appellants/cross-Appellees",
                "Hindu Incense v. Charles Meadows and Dorothy Meadows",
                ("designation", "designation"),
            ),
            ("In Re Disbarment of Kovler", "In re Disbarment of Kovler", ("in re opening",)),
            (
                "Beacon Works, Attorney-Appellant v. Lantern Works", "Beacon Works v. Lantern Works",
                ("designation", "designation, an unlisted word beside a listed one"),
            ),
            (
                "Beacon Works Plaintiff-Appellant v. Lantern Works", "Beacon Works v. Lantern Works",
                ("designation", "designation, no comma before it"),
            ),
            (
                "Beacon Works, Plaintiff- Appellant v. Lantern Works, Defendant/ Appellee", "Beacon Works v. Lantern Works",
                ("designation", "designation"),
            ),
            (
                self.conley_caption, f"{self.conley_first} v. {self.conley_second}",
                ("designation", "designation, an unlisted word beside a listed one"),
            ),
        )
        unchanged = (
            "In re Eli Lilly",
            "In re Grand Jury Subpoena Duces Tecum",
            "Real Party at Interest-Appellee",
            "Beacon Works, Plaintiff in Error v. Lantern Works",
            "",
            "  \t",
            " v. Mary Lantern",
            "Beacon Works Attorney-Appellant v. Lantern Works",
            ", Conley-Appellant v. Fictitious Harbor",
        )
        adversary_proceedings = (
            "In Re Jack Wayne Bursack, Debtor. Rally Hill Productions, Inc. v. Bursack",
            "In re: v. Byrd",
            "  On Appeal in Re Fictitious Lantern Works, Debtor, Mary Beacon, Trustee v. Fictitious Harbor  ",
        )
        cases = (
            *rewritten,
            *((name, name, ()) for name in unchanged),
            *((name, name, ("in re adversary",)) for name in adversary_proceedings),
        )
        seen_shapes: set[str] = set()
        for name, expected, expected_shapes in cases:
            with self.subTest(name=name):
                caption, shapes = citation.caption_step(name)
                self.assertEqual((caption, shapes), (expected, expected_shapes))
                self.assertEqual(citation.caption_step(caption)[0], caption)
                seen_shapes.update(shapes)
        self.assertEqual(seen_shapes, set(citation.CAPTION_SHAPES))

    def test_caption_keeps_the_party_named_before_a_surname_compound(self) -> None:
        self.assertEqual(citation._read_caption(self.conley_caption), ("Conley v. Rigdon", "Conley"))
        self.assertEqual(citation.source_party(self.conley_caption), "Conley")


class SourceParty(unittest.TestCase):
    """Case parties and the surname forms a source name writes."""

    def test_reading_words_are_closed_and_reachable(self) -> None:
        unlisted_name = "Fictitious Lantern"
        cases = {
            "company named for a person": ("Eli Lilly", False, None),
            "proceeding": ("In re Beacon", False, None),
            "ampersand": ("Beacon & Lantern", False, None),
            "alias": ("Beacon Works a/k/a Lantern Works", False, None),
            "mark or digit": ("One 1998 Lantern", False, None),
            "comma": ("John Beacon, Inc.", False, None),
            "connective": ("Beacon of Lantern", False, None),
            "entity word": ("Beacon Works", False, None),
            "place name": ("Ohio Lantern", False, None),
            "lower-case word": ("John deBeacon", False, None),
            "capitals": ("ABC Lantern", False, None),
            "contraction or possessive": ("Mary Beacon's", False, None),
            "abbreviated last word": ("John B.", False, None),
            "long": ("John Paul George Ringo Beacon", False, None),
            "family name first": ("Garcia Lantern", False, None),
            "descriptive first word": ("Red Lantern", False, None),
            "particle after two names": ("Maria Lantern de Beacon", False, None),
            "second name": ("John Beacon Mary Lantern", False, None),
            "no given name": (unlisted_name, False, None),
            "one word": ("Beacon", False, None),
            "surname alone": ("De La Lantern", False, None),
            "reduced": ("John Q. Beacon", False, "Beacon"),
            "suffix dropped": ("Beacon, Jr.", False, "Beacon"),
            "reduced, a title first": ("Dr. Fictitious Beacon", False, "Beacon"),
            "reduced, the United States opposite": (unlisted_name, True, "Lantern"),
            "first named, alias": ("John Beacon a/k/a Jack Lantern", False, "Beacon"),
            "first named, inverted": ("John Beacon (Jack)", False, "Beacon"),
            "first named, comma": ("Beacon, John", False, "Beacon"),
            "first named, and": ("John Beacon and Mary Lantern", False, "Beacon"),
            "first named, docket numbers": ("John Beacon (98-4242) & Mary Lantern", False, "Beacon"),
            "first named, lost commas": ("John Beacon Mary Beacon", False, "Beacon"),
            "first named, ampersand": ("Beacon, Warden & Mary Lantern", False, "Beacon"),
        }
        self.assertEqual(
            citation.PARTY_READINGS,
            (*cases, "reduced, the reporter's capitals", "first named, run together", "first named, the reporter's capitals"),
        )
        for reason, (party, united_states, shown) in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(citation.read_party(party, united_states), (shown or party, reason))
        self.assertEqual(
            citation.read_party("John Beacon Mary Lantern, Warden", False), ("Beacon", "first named, run together"),
        )

    def test_run_together_people_before_a_comma(self) -> None:
        for head in (
            "John Beacon Mary Lantern",
            "E.P. Beacon Mary Lantern",
            "Captain Beacon Mary Lantern",
            "John Paul Beacon Mary Mary Lantern",
            "Captain John Beacon Mary Mary Lantern",
        ):
            with self.subTest(head=head):
                self.assertEqual(citation.read_party(f"{head}, Warden", False), ("Beacon", "first named, run together"))
        self.assertEqual(
            citation.read_party("John Beacon Mary Lantern, Jack Harbor", False), ("Beacon", "first named, lost commas"),
        )

    def test_run_together_opening_and_family_name_refusals(self) -> None:
        for head in (
            "Quillwhistle Beacon Mary Lantern",
            "John Paul Q. Mary Lantern",
            "John Captain Mary Lantern",
            "John De Mary Lantern",
            "John Jr. Mary Lantern",
            "John Paul Mary Lantern",
            "John Beacon Frostwick Lantern",
            "John Beacon. Mary Lantern",
        ):
            with self.subTest(head=head):
                self.assertIsNone(citation._first_person(head, False))
                party = f"{head}, Warden"
                self.assertEqual(citation.read_party(party, False), (party, "comma"))

    def test_opener_needs_a_following_word(self) -> None:
        head = "John Paul Beacon Mary"
        self.assertIsNone(citation._first_person(head, False))
        self.assertEqual(citation.read_party(f"{head}, Warden", False), ("Mary", "first named, comma"))

    def test_run_together_rule_requires_a_comma_side_and_a_comma_split(self) -> None:
        head = "John Beacon Mary Lantern"
        for tail, reason in (
            ("", "second name"),
            (", Warden & Mosswicket", "ampersand"),
            (", Warden a/k/a Mosswicket", "alias"),
            (", Warden 2", "mark or digit"),
            (", Warden (98-4242)", "mark or digit"),
            (", Warden (98-4242) & Jack Harbor", "ampersand"),
        ):
            with self.subTest(tail=tail):
                party = head + tail
                self.assertEqual(citation.read_party(party, False), (party, reason))

    def test_caption_with_two_respondents_run_together_before_a_role(self) -> None:
        name = "Mary Lantern v. E.P. Quillwhistle John Lantern, Attorney General of Mosswicket"
        self.assertEqual(citation._read_caption(name), ("Lantern v. Quillwhistle", "Lantern"))

    def test_rank_or_dotted_title_requires_one_person_after_it(self) -> None:
        for party, shown, reason in (
            ("Captain Mary Lantern", "Lantern", "reduced, a title first"),
            ("Det. John Beacon", "Beacon", "reduced, a title first"),
            ("Det John Beacon", None, "no given name"),
            ("Captain Beacon Mary Lantern", None, "second name"),
            ("Captain Clerk Lantern", None, "no given name"),
            ("Captain Mary", None, "no given name"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown or party, reason))

    def test_docket_number_closes_the_first_named_party(self) -> None:
        for party, shown, reason in (
            ("John Beacon (98-4242) & Mary Lantern (98-4243)", "Beacon", "first named, docket numbers"),
            (
                "John Beacon, Mary Lantern (98-4242), Jack Harbor (98-4243)",
                "Beacon",
                "first named, docket numbers",
            ),
            ("Mary Lantern, (98-4242) John Beacon, (98-4243)", "Lantern", "first named, docket numbers"),
            ("Beacon Works (No. 98-4242)", None, "mark or digit"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown or party, reason))

    def test_ampersand_list_takes_a_person_before_a_comma(self) -> None:
        for party, shown, reason in (
            ("Beacon, Governor & Mary Lantern", "Beacon", "first named, ampersand"),
            ("John Q. Beacon, Officer in Charge, Beacon & Lantern", "Beacon", "first named, ampersand"),
            ("Abigail Beacon, Warden & Mary Lantern", "Beacon", "first named, ampersand"),
            ("Abigail Beacon, Secretary of Health, Education & Welfare", "Beacon", "first named, ampersand"),
            ("Beacon, Lantern & Harbor", None, "ampersand"),
            ("John Beacon, Mary Lantern & Jack Harbor, Chtd.", None, "ampersand"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown or party, reason))

    def test_names_without_commas_take_the_first_person_on_evidence(self) -> None:
        for party, shown in (
            ("Capt. Beacon Mary Beacon", "Beacon"),
            ("John Beacon Captain Lantern", "Beacon"),
            ("John Beacon J.K. Lantern", "Beacon"),
            ("John Beacon Mary Q. Lantern", "Beacon"),
            ("John Beacon Mary Lantern, Jack Harbor", "Beacon"),
            ("John Beacon J. Beacon", "Beacon"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown, "first named, lost commas"))

    def test_names_without_commas_stay_whole_when_the_split_is_uncertain(self) -> None:
        for party, reason in (
            ("John Beacon J. Lantern", "second name"),
            ("John Paul Mary Beacon Jack Lantern", "long"),
            ("John Beacon Mary Lantern Mary Harbor", "long"),
            ("Jack Lantern John Beacon", "second name"),
            ("John Paul Mary Beacon", "second name"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, reason))

    def test_vocabulary_distinguishes_people_from_other_parties(self) -> None:
        for party, shown, reason in (
            ("Adela Lantern", "Lantern", "reduced"),
            ("Abigail Lantern", "Lantern", "reduced"),
            ("Caspar Beacon", "Beacon", "reduced"),
            ("John Imports", None, "entity word"),
            ("Abigail Assembly", None, "entity word"),
            ("Caspar Resort", None, "entity word"),
            ("Adolfo Hermanos", None, "entity word"),
            ("John Q. Beacon, Chartered", None, "comma"),
            ("Loud Lantern", None, "descriptive first word"),
            ("John Ojeda Lantern", None, "family name first"),
            ("Adolfo Aguiluz Lantern", None, "family name first"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown or party, reason))

    def test_unlisted_given_names_stay_whole(self) -> None:
        for example, party in (
            ("frequent family name", "Blaine Lantern"),
            ("ambiguous name order", "Mei Lantern"),
            ("company or place word", "Mercedes Beacon"),
            ("ordinary word", "Jasmine Lantern"),
            ("possible first family name", "Palma Lantern"),
            ("no observed change", "Belkis Beacon"),
            ("dropped on its sample", "Chuck Lantern"),
        ):
            with self.subTest(example=example, party=party):
                self.assertEqual(citation.read_party(party, False), (party, "no given name"))

    def test_a_word_lifted_from_the_bar_reduces_opposite_the_united_states_alone(self) -> None:
        party = "Mitchell Lantern"
        self.assertEqual(citation.read_party(party, True), ("Lantern", "reduced, the United States opposite"))
        self.assertEqual(citation.read_party(party, False), (party, "no given name"))
        for barred in ("Long Lantern", "Young Lantern"):
            with self.subTest(party=barred):
                self.assertEqual(citation.read_party(barred, True), (barred, "no given name"))

    def test_a_united_states_caption_names_the_surname_in_its_caption_and_alert(self) -> None:
        case_name = "United States v. Van Geffrey Williams"
        party = case_name.partition(" v. ")[2]
        self.assertEqual(citation.read_party(party, True), ("Williams", "reduced, the United States opposite"))
        self.assertEqual(citation.read_party(party, False), (party, "no given name"))
        self.assertEqual(citation.source_party(case_name), "Williams")
        self.assertEqual(citation._read_caption(case_name), ("United States v. Williams", "Williams"))
        risk = citation.RiskSignal(
            state="negative", source="pattern", signal="reversed", qualifier="none",
            name=case_name, court_form=None, year=None,
        )
        self.assertEqual(citation.render_risk(risk), "(reversed — see Williams)")

    def test_private_caption_keeps_the_organization_whole(self) -> None:
        for party, reason in (("Olive Garden", "no given name"), ("Eli Lilly", "company named for a person")):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, reason))
        self.assertEqual(
            citation._read_caption("Norma Jean Harris v. Olive Garden, et al"),
            ("Harris v. Olive Garden, et al", "Harris"),
        )
        self.assertEqual(
            citation._read_caption("Doyle et al v. Eli Lilly"),
            ("Doyle et al v. Eli Lilly", "Doyle et al"),
        )

    def test_companies_named_for_people_stay_whole_with_or_without_the_united_states_opposite(self) -> None:
        for party in ("Eli Lilly", "Merrill Lynch"):
            for united_states in (False, True):
                with self.subTest(party=party, united_states=united_states):
                    self.assertEqual(citation.read_party(party, united_states), (party, "company named for a person"))

    def test_a_united_states_caption_names_the_whole_company_in_its_source_caption_and_alert(self) -> None:
        case_name = "United States v. Eli Lilly"
        self.assertEqual(citation.source_party(case_name), "Eli Lilly")
        self.assertEqual(citation._read_caption(case_name), (case_name, "Eli Lilly"))
        risk = citation.RiskSignal(
            state="negative", source="pattern", signal="reversed", qualifier="none",
            name=case_name, court_form=None, year=None,
        )
        self.assertEqual(citation.render_risk(risk), "(reversed — see Eli Lilly)")

    def test_eli_starts_a_persons_name(self) -> None:
        for united_states in (False, True):
            with self.subTest(united_states=united_states):
                self.assertEqual(citation.read_party("Eli Williams", united_states), ("Williams", "reduced"))
        self.assertEqual(citation.read_party("Eli Lantern", False), ("Lantern", "reduced"))
        self.assertEqual(
            citation.read_party("Eli De Paunto, Alias R. E. Lipscomb", False), ("De Paunto", "first named, alias"),
        )

    def test_ford_parties_without_designators_follow_the_other_party_rules(self) -> None:
        # The generation names these parties with no designator.
        for party, shown, reason in (
            ("Don Hinds Ford", "Ford", "reduced"),
            ("John Hancox Ford", "Ford", "reduced"),
            ("Gene Reed Ford Chuck Mims", "Gene Reed Ford Chuck Mims", "long"),
        ):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown, reason))

    def test_listed_company_phrases_keep_the_whole_party(self) -> None:
        for party in ("Dayton Hudson", "Morgan Stanley Smith Barney", "Midwest Pride IV", "John Wanamaker, NY"):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, "company named for a person"))

    def test_parties_with_dropped_company_phrases_still_reduce(self) -> None:
        for party, shown, reason, drop_reason in (
            ("John Hancock", "Hancock", "reduced", "a person bears it"),
            ("Gary Fishback, E.F. Hutton", "Fishback", "first named, comma", "a person is named first"),
            ("E.F. Hutton", "Hutton", "reduced", "a person is named first"),
            ("Matthew Bender", "Bender", "reduced", "the caption does not say"),
            ("Bennie M. Brown", "Brown", "reduced", "an initial and one name"),
            ("Mary McBride", "McBride", "reduced", "a run cut at an entity word"),
            ("R. J. Reynolds", "Reynolds", "reduced", "a run cut at an entity word"),
        ):
            with self.subTest(party=party, drop_reason=drop_reason):
                self.assertEqual(citation.read_party(party, False), (shown, reason))

    def test_company_phrases_match_in_capitals_and_with_edge_punctuation(self) -> None:
        for party in ("ELI LILLY", "Eli Lilly,"):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, "company named for a person"))

    def test_company_phrases_take_precedence_over_designators_party_lists_and_proceedings(self) -> None:
        for party in ("Eli Lilly and Company", "John Beacon, Eli Lilly", "In re Eli Lilly"):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, "company named for a person"))

    def test_company_phrases_require_consecutive_whole_words(self) -> None:
        for party, shown in (("Eli Q. Lilly", "Lilly"), ("Eli Lillyman", "Lillyman")):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (shown, "reduced"))

    def test_reads_both_nongovernment_parties_of_recorded_captions(self) -> None:
        cases = {
            "federal caption with lost commas": ("first named, lost commas", None),
            "federal caption with consolidated dockets": ("first named, docket numbers", None),
            "federal caption with a family name before the surname": ("family name first", None),
            "private parties with given names": ("reduced", ("Stafford", "reduced")),
            "private party opposite a city": ("reduced", ("City of Brunswick", "connective")),
            "suffix opposite an abbreviated title": ("reduced", ("Vernier", "reduced, a title first")),
        }
        names = json.loads(FIXTURE.read_text(encoding="utf-8"))["names"]
        for form, (reason, other) in cases.items():
            example = names[form]
            caption = example["hit"]["case_name"]
            shown = example["expected"].partition(" (")[0]
            selected, united_states = citation._split_party(caption)
            with self.subTest(caption=caption, side="selected"):
                self.assertEqual(citation.read_party(selected, united_states), (shown, reason))
            if other is not None:
                with self.subTest(caption=caption, side="other"):
                    self.assertEqual(citation.read_party(caption.partition(" v. ")[2], False), other)

    def test_source_party_selects_the_party_and_applies_federal_evidence(self) -> None:
        for caption, shown in (
            ("The UNITED  STATES of America v.  Fictitious Lantern  ", "Lantern"),
            ("Ohio v. Fictitious Lantern", "Fictitious Lantern"),
            ("Fictitious Lantern v. United States", "Fictitious Lantern"),
            ("Ohio v. Mary Lantern", "Lantern"),
            ("Mary Lantern v. Beacon", "Lantern"),
        ):
            with self.subTest(caption=caption):
                self.assertEqual(citation.source_party(caption), shown)

    def test_empty_or_blank_parties_are_read_without_raising(self) -> None:
        for party in ("", " \t\n "):
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, "one word"))
                self.assertEqual(citation.read_party(party, True), (party, "one word"))
                self.assertEqual(citation.source_party(party), "")


class ReporterFamilyNames(unittest.TestCase):
    def test_record_pair_shapes(self) -> None:
        self.assertIsNone(citation.read_family_names(None))
        for value, expected in (
            (["Quillwhistle", "Mosswicket"], ("Quillwhistle", "Mosswicket")),
            ([None, "Mosswicket"], (None, "Mosswicket")),
            (["Quill Whistle", None], ("Quill Whistle", None)),
        ):
            with self.subTest(value=value):
                self.assertEqual(citation.read_family_names(value), expected)
        for invalid in INVALID_FAMILY_NAMES:
            with self.subTest(value=invalid), self.assertRaises(ValueError) as caught:
                citation.read_family_names(invalid)
            self.assertNotIn("Quillwhistle", str(caught.exception))

    def test_capitals_supply_the_family_name_for_the_five_whole_party_readings(self) -> None:
        cases = (
            ("Fictitious Quillwhistle", "no given name", "QUILLWHISTLE", "Quillwhistle"),
            ("John Bureau", "entity word", "Bureau", "Bureau"),
            ("Garcia Quillwhistle", "family name first", "Quillwhistle", "Quillwhistle"),
            ("John Quillwhistle Mary Mosswicket", "second name", "Mosswicket", "Mosswicket"),
            ("Fable Quillwhistle Frostwick Mosswicket Thistlewick", "long", "Mosswicket Thistlewick", "Mosswicket Thistlewick"),
        )
        self.assertEqual(citation._FAMILY_NAME_READINGS, {reading for _, reading, _, _ in cases})
        for party, reading, family, expected in cases:
            with self.subTest(party=party):
                self.assertEqual(citation.read_party(party, False), (party, reading))
                self.assertEqual(citation.read_party(party, False, family), (expected, "reduced, the reporter's capitals"))
                self.assertEqual(citation.read_party(party, False, "Absentquill"), (party, reading))

    def test_capitals_read_the_first_segment_under_each_of_the_five_guards(self) -> None:
        for head, guard, family, shown in (
            ("Fictitious Quillwhistle", "no given name", "QUILLWHISTLE", "Quillwhistle"),
            ("John Bureau", "entity word", "Bureau", "Bureau"),
            ("Garcia Quillwhistle", "family name first", "Quillwhistle", "Quillwhistle"),
            ("John Beacon Mary Lantern", "second name", "Lantern", "Lantern"),
            ("Fable Quillwhistle Frostwick Mosswicket Thistlewick", "long", "Mosswicket Thistlewick", "Mosswicket Thistlewick"),
        ):
            with self.subTest(head=head):
                self.assertEqual(citation._guard(head, False)[0], guard)
                self.assertEqual(
                    citation.read_party(f"{head}, Warden", False, family), (shown, "first named, the reporter's capitals"),
                )

    def test_capitals_refusals_apply_inside_the_first_segment(self) -> None:
        for head, family in (
            ("Fictitious Quillwhistle", "Quill"),
            ("Fictitious Quillwhistle", "Warden"),
            ("Fictitious Quillwhistle Frostwick Mosswicket", "Quillwhistle Mosswicket"),
            ("Quillwhistle Fictitious Quillwhistle", "Quillwhistle"),
            ("Fictitious Van der Quillwhistle", "Quillwhistle"),
            ("Fictitious Quillwhistle LLC", "Quillwhistle"),
            ("Maria Trujillo Quillwhistle", "Quillwhistle"),
            ("Frostwick Mosswicket Frostwick Quillwhistle", "Quillwhistle"),
            ("John Quillwhistle Brewing Co.", "Quillwhistle"),
            ("Fictitious Quillwhistle of Mosswicket", "Quillwhistle"),
        ):
            with self.subTest(head=head, family=family):
                party = f"{head}, Warden"
                self.assertEqual(citation.read_party(party, False, family), (party, "comma"))

    def test_capitals_override_only_the_run_together_reduction(self) -> None:
        party = "John Beacon Mary Lantern, Warden"
        self.assertEqual(citation.read_party(party, False), ("Beacon", "first named, run together"))
        self.assertEqual(citation.read_party(party, False, "Lantern"), ("Lantern", "first named, the reporter's capitals"))
        self.assertEqual(citation.read_party(party, False, "Absentquill"), ("Beacon", "first named, run together"))
        for family in (None, "Lantern"):
            with self.subTest(family=family):
                self.assertEqual(
                    citation.read_party("John Beacon Mary Lantern, Jack Harbor", False, family),
                    ("Beacon", "first named, lost commas"),
                )

    def test_capitals_leave_the_other_readings_to_the_rule(self) -> None:
        for party, united_states, family, reading in (
            ("John Quillwhistle Mosswicket", False, "Quillwhistle", "reduced"),
            ("Fictitious Quillwhistle Mosswicket", True, "Quillwhistle", "reduced, the United States opposite"),
            ("Dr. Fictitious Quillwhistle", False, "Fictitious", "reduced, a title first"),
            ("John Quillwhistle (99-4242) & Mary Mosswicket", False, "Mosswicket", "first named, docket numbers"),
            ("John Quillwhistle a/k/a Jack Mosswicket", False, "Mosswicket", "first named, alias"),
            ("John Quillwhistle and Mary Mosswicket", False, "Mosswicket", "first named, and"),
            ("In re Fictitious Quillwhistle", False, "Quillwhistle", "proceeding"),
            ("Fictitious Quillwhistle & Mosswicket", False, "Mosswicket", "ampersand"),
            ("Fictitious Quillwhistle of Mosswicket", False, "Mosswicket", "connective"),
            ("Fictitious QUILLWHISTLE", False, "QUILLWHISTLE", "capitals"),
            ("United States", False, "States", "entity word"),
        ):
            with self.subTest(party=party):
                baseline = citation.read_party(party, united_states)
                self.assertEqual(baseline[1], reading)
                self.assertEqual(citation.read_party(party, united_states, family), baseline)

    def test_whole_consecutive_words_suffix_and_particle(self) -> None:
        for party, family, shown in (
            ("Fictitious Quillwhistle Mosswicket", "Quill", None),
            ("Fictitious Quillwhistle Frostwick Mosswicket", "Quillwhistle Mosswicket", None),
            ("Quillwhistle Fictitious", "Quillwhistle", None),
            ("Quillwhistle Fictitious Quillwhistle", "Quillwhistle", None),
            ("Fictitious Van der Quillwhistle", "Quillwhistle", None),
            ("John Quillwhistle Mills, Jr.", "MILLS", "Mills"),
            ("Van Quillwhistle Mosswicket", "Quillwhistle", None),
            ("Van Quillwhistle Mosswicket", "Van Quillwhistle", None),
            ("Fictitious van Quillwhistle Mosswicket", "Mosswicket", "Mosswicket"),
        ):
            with self.subTest(party=party, family=family):
                expected = (shown, "reduced, the reporter's capitals") if shown else citation.read_party(party, False)
                self.assertEqual(citation.read_party(party, False, family), expected)

    def test_a_company_phrase_keeps_its_party_whole_whatever_the_capitals(self) -> None:
        party = "Reed Elsevier"
        self.assertEqual(citation.read_party(party, False), (party, "company named for a person"))
        self.assertEqual(citation.read_party(party, False, "Elsevier"), (party, "company named for a person"))

    def test_a_listed_family_name_before_the_capitals_keeps_two_family_names(self) -> None:
        for party, family, shown in (
            ("Maria Trujillo Quillwhistle", "Quillwhistle", None),
            ("Trujillo Quillwhistle", "Quillwhistle", "Quillwhistle"),
            ("Maria Trujillo Quillwhistle", "Trujillo Quillwhistle", "Trujillo Quillwhistle"),
            ("Frostwick Mosswicket Frostwick Quillwhistle", "Quillwhistle", None),
        ):
            with self.subTest(party=party, family=family):
                whole = citation.read_party(party, False)
                self.assertIn(whole, {(party, "family name first"), (party, "second name")})
                expected = (shown, "reduced, the reporter's capitals") if shown else whole
                self.assertEqual(citation.read_party(party, False, family), expected)

    def test_an_entity_words_capitals_need_a_persons_words_around_them(self) -> None:
        for party, family, shown in (
            ("John Quillwhistle Mills", "Mills", "Mills"),
            ("Warden Fictitious Quillwhistle", "Quillwhistle", "Quillwhistle"),
            ("John Quillwhistle Trustee", "Quillwhistle", "Quillwhistle"),
            ("Sgt. Mills", "Mills", "Mills"),
            ("Sergeant Mills", "Mills", "Mills"),
            ("Sgt Mills", "Mills", None),
            ("United Mills", "Mills", None),
            ("John Mills P. C.", "Mills", None),
            ("Fictitious Mills", "Mills", None),
            ("U.S. Bank", "Bank", None),
            ("New Quillwhistle", "Quillwhistle", None),
            ("John Quillwhistle Living Trust", "Quillwhistle", None),
            ("John Quillwhistle Church List", "Quillwhistle Church", None),
            ("John Quillwhistle Brewing Co.", "Quillwhistle", None),
            ("Fictitious Quillwhistle LLC", "LLC", None),
            ("Quillwhistle S.P.A. Frostwick Mosswicket Thistlewick", "Frostwick", None),
        ):
            with self.subTest(party=party):
                whole = citation.read_party(party, False)
                self.assertIn(whole[1], {"entity word", "long"})
                expected = (shown, "reduced, the reporter's capitals") if shown else whole
                self.assertEqual(citation.read_party(party, False, family), expected)

    def test_caption_sides_keep_their_own_names_through_the_caption_step(self) -> None:
        for name, names, caption, party in (
            ("Mary Lantern v. Fictitious Quillwhistle, Secretary of State, Mosswicket", (None, "Quillwhistle"),
             "Lantern v. Quillwhistle", "Lantern"),
            ("In re John Beacon Mary Lantern, Warden", ("Lantern", None), "In re Beacon", "In re Beacon"),
            ("Fictitious Quillwhistle, Plaintiff v. Fictitious Mosswicket, Defendant", ("Quillwhistle", "Mosswicket"),
             "Quillwhistle v. Mosswicket", "Quillwhistle"),
            ("United States of America, Plaintiff v. John Bureau, Defendant", ("States", "Bureau"),
             "United States v. Bureau", "Bureau"),
            ("Fictitious Quillwhistle v. United States", ("Quillwhistle", "States"),
             "Quillwhistle v. United States", "Quillwhistle"),
            ("State v. Fictitious Mosswicket", (None, "Mosswicket"), "State v. Mosswicket", "Mosswicket"),
            ("Fictitious Quillwhistle v. Fictitious Mosswicket", (None, "Mosswicket"),
             "Fictitious Quillwhistle v. Mosswicket", "Fictitious Quillwhistle"),
            ("Fictitious Quillwhistle v. Fictitious Mosswicket", ("Mosswicket", "Quillwhistle"),
             "Fictitious Quillwhistle v. Fictitious Mosswicket", "Fictitious Quillwhistle"),
            ("In re John Bureau", ("Bureau", None), "In re John Bureau", "In re John Bureau"),
            ("Fictitious Quillwhistle", ("Quillwhistle", None), "Fictitious Quillwhistle", "Fictitious Quillwhistle"),
            ("Fictitious Quillwhistle v.", ("Quillwhistle", None), "Fictitious Quillwhistle", "Fictitious Quillwhistle"),
        ):
            with self.subTest(name=name, names=names):
                self.assertEqual(citation._read_caption(name, names), (caption, party))
                self.assertEqual(citation.source_party(name, names), party)

    def test_risk_uses_the_named_cases_pair_and_repr_omits_it(self) -> None:
        risk = citation.RiskSignal("negative", "pattern", "overruled", "none", "United States v. John Bureau",
                                   "6th Cir.", 2099, family_names=(None, "Bureau"))
        self.assertEqual(citation.render_risk(risk), "(overruled — see Bureau, 6th Cir. 2099)")
        self.assertEqual(citation.render_risk(replace(risk, actor=True)), "(overruled by Bureau, 6th Cir. 2099)")
        self.assertNotIn("Bureau", repr(risk))
        hit = replace(fictitious_hit(), family_names=("Quillwhistle", "Mosswicket"), risk=risk)
        for name in ("Quillwhistle", "Mosswicket", "Bureau", "family_names"):
            self.assertNotIn(name, repr(hit))


def fictitious_hit() -> citation.CitationHit:
    return citation.CitationHit(
        number=1, chunk_id="fictitious-majority", doc_id="fictitious-harbor", case_name="Fictitious Harbor v. Beacon",
        reporter_cites=("999 F.3d 42",), docket="98-42", court_form="6th Cir.", decided_date=date(2020, 3, 3),
        section_type="majority", footnote_label=None, authority_tier="persuasive", precedential="unpublished",
    )


def _coalesce(pieces: tuple[citation.Piece, ...]) -> tuple[citation.Piece, ...]:
    combined: list[citation.Piece] = []
    for plain, run in groupby(pieces, lambda piece: isinstance(piece, citation.TextPiece)):
        if plain:
            combined.append(citation.TextPiece("".join(piece.text for piece in run)))
        else:
            combined.extend(run)
    return tuple(combined)


class TagPieces(unittest.TestCase):
    def setUp(self) -> None:
        self.hit = fictitious_hit()

    def assert_all_splits(self, text: str, *expected: citation.Piece) -> None:
        for split in range(len(text) + 1):
            with self.subTest(text=text, split=split):
                reader = citation.TagReader((self.hit,))
                pieces = reader.feed(text[:split]) + reader.feed(text[split:]) + reader.finish()
                self.assertEqual(_coalesce(pieces), expected)
        reader = citation.TagReader((self.hit,))
        pieces = tuple(piece for char in text for piece in reader.feed(char)) + reader.finish()
        self.assertEqual(_coalesce(pieces), expected)

    def test_text_runs_find_markers_at_every_feed_split(self) -> None:
        text = "Fictitious [31][SRC:1] [0][03] [SRC:[6] [5] [3"
        for split in range(len(text) + 1):
            with self.subTest(split=split):
                reader = citation.TagReader((self.hit,))
                pieces = reader.feed(text[:split]) + reader.feed(text[split:]) + reader.finish()
                resolved, failed = (piece for piece in pieces if not isinstance(piece, citation.TextPiece))
                runs = tuple(citation.read_text_runs(pieces))
                self.assertEqual(runs, (
                    citation.TextRun("Fictitious [31]", ((11, 15),)),
                    resolved,
                    citation.TextRun(" [0][03] ", ((1, 4), (4, 8))),
                    failed,
                    citation.TextRun(" [5] [3", ((1, 4),)),
                ))
                self.assertIsInstance(resolved, citation.ResolvedTag)
                self.assertIsInstance(failed, citation.FailedTag)
                self.assertIs(runs[1], resolved)
                self.assertIs(runs[3], failed)
                self.assertNotIn("Fictitious [31]", repr(runs))

    def test_neighbouring_resolutions_keep_raw_tags_hits_ordinals_and_joins(self) -> None:
        self.assert_all_splits(
            "The harbor. [SRC:1][SRC:1] \n\t[SRC:1], then [SRC:1] and [SRC:1].",
            citation.TextPiece("The harbor. "),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(1, 1, self.hit.chunk_id), False),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(2, 1, self.hit.chunk_id), True),
            citation.TextPiece(" \n\t"),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(3, 1, self.hit.chunk_id), True),
            citation.TextPiece(", then "),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(4, 1, self.hit.chunk_id), False),
            citation.TextPiece(" and "),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(5, 1, self.hit.chunk_id), False),
            citation.TextPiece("."),
        )

    def test_failed_pieces_keep_their_reasons(self) -> None:
        malformed = (
            "[SRC:0]", "[SRC:01]", "[SRC:]", "[SRC:+1]", "[SRC:-1]", "[SRC: 1]", "[SRC:1 ]", "[SRC:١]",
            "[SRC:not a number]", "[SRC:[SRC:1]",
        )
        for text in malformed:
            self.assert_all_splits(text, citation.FailedTag(text, citation.TagEntry(1, None, reason="malformed")))
        self.assert_all_splits(
            "[SRC:1] \t[SRC:9]  [SRC:1]",
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(1, 1, self.hit.chunk_id), False),
            citation.TextPiece(" \t"),
            citation.FailedTag("[SRC:9]", citation.TagEntry(2, 9, reason="outside_final_set")),
            citation.TextPiece("  "),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(3, 1, self.hit.chunk_id), False),
        )

    def test_candidate_bound_distinguishes_closed_and_unclosed_tags(self) -> None:
        digits = "9" * (citation.TAG_LENGTH_LIMIT - len("[SRC:]"))
        closed = f"[SRC:{digits}]"
        self.assert_all_splits(
            closed, citation.FailedTag(closed, citation.TagEntry(1, int(digits), reason="outside_final_set")),
        )
        too_long = f"[SRC:{digits}9"
        malformed = citation.FailedTag(too_long, citation.TagEntry(1, None, reason="malformed"))
        self.assert_all_splits(too_long, malformed)
        self.assert_all_splits(f"{too_long}99]", malformed, citation.TextPiece("99]"))
        reader = citation.TagReader((self.hit,))
        self.assertEqual(reader.feed(too_long[:-1]), ())
        self.assertEqual(reader.feed(too_long[-1:]), (malformed,))

    def test_divergent_openings_release_plain_text_and_can_start_a_new_tag(self) -> None:
        plain = "A bracket [Note] and [SRx; another [SRC clue]"
        self.assert_all_splits(plain, citation.TextPiece(plain))
        self.assert_all_splits(
            "[[SRC:1]", citation.TextPiece("["),
            citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(1, 1, self.hit.chunk_id), False),
        )
        reader = citation.TagReader((self.hit,))
        self.assertEqual(reader.feed("A [SR"), (citation.TextPiece("A "),))
        self.assertEqual(reader.feed("x"), (citation.TextPiece("[SRx"),))

    def test_finish_preserves_unfinished_candidates_as_uncounted_text(self) -> None:
        resolved = citation.ResolvedTag("[SRC:1]", self.hit, citation.TagEntry(1, 1, self.hit.chunk_id), False)
        for suffix in (" \n\t", " [SRC", " \t[SRC:1"):
            self.assert_all_splits(f"[SRC:1]{suffix}", resolved, citation.TextPiece(suffix))
        reader = citation.TagReader((self.hit,))
        self.assertEqual(reader.feed("[SRC:1"), ())
        self.assertEqual(reader.feed("]"), (resolved,))
        self.assertEqual(reader.feed(" \t[SRC:"), (citation.TextPiece(" \t"),))
        self.assertEqual(reader.finish(), (citation.TextPiece("[SRC:"),))
        self.assertEqual(reader.finish(), ())

    def test_look_ahead_matches_the_later_feed_without_advancing_the_reader(self) -> None:
        for suffix in ("", "[", "[SR", "[SRC:1", "[SRC:1]"):
            text = "Fictitious [Note] [SRC:1] \t[SRC:1][SRC:9][SRC:?] " + suffix
            for split in range(len(text) + 1):
                with self.subTest(suffix=suffix, split=split):
                    reader = citation.TagReader((self.hit,))
                    prefix = reader.feed(text[:split])
                    ahead = reader.look_ahead(text[split:])
                    self.assertEqual(reader.look_ahead(text[split:]), ahead)
                    actual = reader.feed(text[split:])
                    self.assertEqual(actual, ahead)
                    whole = citation.TagReader((self.hit,))
                    self.assertEqual(_coalesce(prefix + actual), _coalesce(whole.feed(text)))
                    self.assertEqual(reader.finish(), whole.finish())


class SeparatorRuns(unittest.TestCase):
    def test_classifier_reads_only_the_closed_separator_vocabulary(self) -> None:
        punctuation, word = "punctuation", "word"
        self.assertEqual(get_args(citation.SeparatorRunKind), (punctuation, word))
        for text, expected in (
            ("", None),
            (" \t\n\u2003\x1c", None),
            (",", punctuation),
            (";", punctuation),
            (",;\u2003,", punctuation),
            ("and", word),
            (",AND;\tAnD", word),
            ("and\x1cand", word),
            ("sand", None),
            ("and/or", None),
            ("android", None),
            ("andand", None),
            ("and_", None),
            ("ａｎｄ", None),
            (",\u200b", None),
            ("; or", None),
            (" and see ", None),
            ("/", None),
            ("and.", None),
            (", [SRC:9],", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(citation.classify_separator_run(text), expected)


class ReleaseCitations(unittest.TestCase):
    def setUp(self) -> None:
        self.majority = fictitious_hit()
        self.footnote = replace(self.majority, number=2, chunk_id="fictitious-footnote", section_type="footnote")
        self.docket = replace(
            self.majority, number=3, chunk_id="fictitious-other-chunk", doc_id="fictitious-other-doc",
            reporter_cites=("2020 WL 999000",), authority_tier="circuit_unpublished", precedential="unknown",
        )
        self.hits = (self.majority, self.footnote, self.docket)
        self.reader = citation.TagReader(self.hits)
        self.renderer = citation.CitationRenderer()
        self.tags = citation.TagTally()
        self.bare_full = "Fictitious Harbor v. Beacon, 999 F.3d 42 (6th Cir. 2020)"
        self.bare_short = "Fictitious Harbor, 999 F.3d 42"
        self.bare_short_footnote = f"{self.bare_short} [fn]"
        self.full = f"{self.bare_full} [persuasive] [unpublished] [1]"
        self.short = f"{self.bare_short} [persuasive] [unpublished] [1]"
        self.short_footnote = f"{self.bare_short_footnote} [persuasive] [unpublished] [2]"
        self.empty = citation.GateReport(
            citation_format=citation.CITATION_FORMAT, tags=0, resolved=0, outside_final_set=0, malformed=0,
            full=0, short=0, sections={}, badges={}, footnotes_unnumbered=0, docket_form=0,
            entries=(), entries_truncated=False,
        )
        self.first_mention = replace(
            self.empty, tags=1, resolved=1, full=1, sections={"majority": 1}, badges={"persuasive": 1, "unpublished": 1},
            entries=(citation.TagEntry(1, 1, self.majority.chunk_id),),
        )

    def release(self, text: str) -> citation.RenderedSentence:
        pieces = self.reader.feed(text)
        self.tags.add(pieces)
        return self.renderer.render(pieces)

    def test_pincite_words_and_full_bare_text_in_both_forms(self) -> None:
        """Each mention carries its computed page and full citation in either form."""
        cases: tuple[
            tuple[citation.CitationHit, citation.MentionPincite | None, citation.PinciteWord, str | None], ...
        ] = (
            (self.majority, citation.MentionPincite("pinned", None, "quotation", "49"), "found", "49"),
            (self.majority, citation.MentionPincite("ranged", None, "passage", "54–55"), "found", "54–55"),
            (self.majority, NO_ANCHOR, "unavailable", None),
            (self.majority, citation.MentionPincite("unpinciteable", "unbound", "passage", None), "unavailable", None),
            (
                self.majority, citation.MentionPincite("unpinciteable", "uncovered", "quotation", None), "unavailable", None,
            ),
            (self.docket, citation.MentionPincite("unpinciteable", "no_reporter", "passage", None), "none", None),
            (self.majority, None, "none", None),
            (self.majority, citation.MentionPincite("pinned", None, "passage", None), "none", None),
            (self.majority, citation.MentionPincite("ranged", None, "passage", ""), "none", None),
        )
        for hit, mention, word, pages in cases:
            with self.subTest(hit=hit.number, mention=mention):
                reader = citation.TagReader((hit,))
                pieces = reader.feed(f"[SRC:{hit.number}]") + reader.finish()
                renderer = citation.CitationRenderer()
                pincites = (mention,) if mention is not None else None
                full, = renderer.render(pieces, pincites=pincites).placed
                short, = renderer.render(pieces, pincites=pincites).placed
                self.assertEqual((full.form, short.form), ("full", "short"))
                self.assertEqual((full.pincite, full.pages), (word, pages))
                self.assertEqual((short.pincite, short.pages), (word, pages))
                self.assertEqual(full.unpinciteable_line is not None, word == "unavailable")
                self.assertIsNone(short.unpinciteable_line)
                self.assertEqual(full.full_bare_text, full.bare_text)
                self.assertEqual(short.full_bare_text, full.bare_text)
                if pages is not None:
                    self.assertIn(f", {pages} (", full.bare_text)
                    self.assertIn(f" at {pages}", short.bare_text)
                for placed in (full, short):
                    self.assertNotIn("pages=", repr(placed))
                    self.assertNotIn("full_bare_text=", repr(placed))

    def test_two_passages_of_one_case_keep_their_own_pincite(self) -> None:
        """A later passage's short citation carries its own page and full form."""
        pieces = self.reader.feed("[SRC:1] [SRC:2]") + self.reader.finish()
        page = "49"
        full, short = self.renderer.render(pieces, pincites=(
            NO_ANCHOR, citation.MentionPincite("pinned", None, "passage", page),
        )).placed
        self.assertEqual(
            (full.passage, full.form, full.pincite, full.pages), (self.majority.number, "full", "unavailable", None),
        )
        self.assertEqual(
            (short.passage, short.form, short.pincite, short.pages), (self.footnote.number, "short", "found", page),
        )
        self.assertEqual(full.full_bare_text, self.bare_full)
        self.assertIsNotNone(full.unpinciteable_line)
        self.assertEqual(short.full_bare_text, self.bare_full.replace(" (", f", {page} (", 1) + " [fn]")
        self.assertIn(f" at {page}", short.bare_text)
        self.assertIsNone(short.unpinciteable_line)

    def test_bare_markers_remove_only_preceding_spaces_and_tabs(self) -> None:
        long_marker = "[" + "6" * citation.TAG_LENGTH_LIMIT + "]"
        for typed, expected, removed in (
            ("Fictitious lantern [4].", "Fictitious lantern.", 1),
            ("“The fictitious [4] lantern”", "“The fictitious lantern”", 1),
            ("[4]Fictitious lantern", "Fictitious lantern", 1),
            ("\t[4]", "", 1),
            ("Fictitious \t [4]\tlantern", "Fictitious\tlantern", 1),
            ("Fictitious \r\n\t [4]\nlantern", "Fictitious \r\n\nlantern", 1),
            ("Fictitious[4]lantern", "Fictitiouslantern", 1),
            ("Fictitious [4][5] \t[6] lantern", "Fictitious lantern", 3),
            ("Fictitious [[4]] lantern", "Fictitious [] lantern", 1),
            ("Fictitious paragraph [2 [7]] lantern", "Fictitious paragraph lantern", 2),
            ("Fictitious [[2 [7]]3] lantern", "Fictitious lantern", 3),
            (f"Fictitious [0] [03] {long_marker} lantern", "Fictitious lantern", 3),
        ):
            with self.subTest(typed=typed):
                reader = citation.TagReader(self.hits)
                pieces = tuple(piece for char in typed for piece in reader.feed(char)) + reader.finish()
                shown = self.renderer.render(pieces)
                self.assertEqual(shown.text, expected)
                self.assertEqual(shown.bare_markers_removed, removed)

    def test_a_removed_marker_maps_its_typed_offsets_to_where_it_was_cut(self) -> None:
        typed = "Fictitious lantern [4]."
        pieces = self.reader.feed(typed) + self.reader.finish()
        shown = self.renderer.render(pieces)
        cut = len("Fictitious lantern")
        self.assertEqual(shown.text, "Fictitious lantern.")
        self.assertEqual(shown.offsets, (*range(cut), *(cut,) * len(" [4]"), cut, cut + 1))

    def test_bare_markers_after_and_between_citations(self) -> None:
        typed = "[SRC:1] \t[8] [SRC:1]\t[SRC:1] [8]."
        shown = self.release(typed)
        self.assertEqual(shown.inline(), f"{self.full} {self.short}; {self.short}.")
        self.assertEqual((shown.text, shown.offsets), (".", (0,) * len(typed) + (1,)))
        self.assertEqual(shown.bare_markers_removed, 2)

    def test_separator_runs_preserve_rendering_at_every_split(self) -> None:
        full = citation.PlacedCitation(0, "", self.full, 1, "full", self.bare_full, None, None, "none", self.bare_full)
        short = citation.PlacedCitation(1, " ", self.short, 1, "short", self.bare_short, None, None, "none", self.bare_full)
        zero = citation.SeparatorRunCounts()
        punctuation = citation.SeparatorRunCounts(punctuation=1)
        word = citation.SeparatorRunCounts(word=1)
        for typed, text, offsets, placed, counts in (
            ("[SRC:1], [SRC:1].", ",.", (0,) * 8 + (1,) * 9 + (2,), (full, short), punctuation),
            ("[SRC:1]; [SRC:1].", ";.", (0,) * 8 + (1,) * 9 + (2,), (full, short), punctuation),
            (
                "[SRC:1], and [SRC:1].", ", and.", (0,) * 8 + (1, 2, 3, 4) + (5,) * 9 + (6,),
                (full, replace(short, offset=5)), word,
            ),
            (
                "[SRC:1], [SRC:1], [SRC:1].", ",,.", (0,) * 8 + (1,) * 9 + (2,) * 9 + (3,),
                (full, short, replace(short, offset=2)), citation.SeparatorRunCounts(punctuation=2),
            ),
            ("[SRC:1], [4].", ",.", (0,) * 8 + (1,) * 5 + (2,), (full,), punctuation),
            (
                "[4] and [SRC:1].", " and.", (0,) * 4 + (1, 2, 3) + (4,) * 9 + (5,),
                (replace(full, offset=4, before=" "),), word,
            ),
            ("[4]; [5].", ";.", (0,) * 4 + (1,) * 5 + (2,), (), punctuation),
            ("[4][5].", ".", (0,) * 7 + (1,), (), zero),
            (
                "[SRC:1]\u2003\x1c[SRC:1].", ".", (0,) * 17 + (1,),
                (full, replace(short, offset=0, before="; ")), zero,
            ),
            (
                "[SRC:1] and/or [SRC:1].", " and/or.", (0,) * 8 + tuple(range(1, 7)) + (7,) * 9 + (8,),
                (full, replace(short, offset=7)), zero,
            ),
            (
                "[SRC:1], [SRC:9], [SRC:1].", ", [SRC:9],.", (0,) * 8 + tuple(range(1, 10)) + (10,) * 9 + (11,),
                (full, replace(short, offset=10)), zero,
            ),
            (", [SRC:1],", ",,", (0,) + (1,) * 9 + (2,), (replace(full, offset=1, before=" "),), zero),
        ):
            for split in range(len(typed) + 1):
                with self.subTest(typed=typed, split=split):
                    reader = citation.TagReader(self.hits)
                    pieces = reader.feed(typed[:split]) + reader.feed(typed[split:]) + reader.finish()
                    shown = citation.CitationRenderer().render(pieces)
                    self.assertEqual((shown.text, shown.offsets, shown.placed), (text, offsets, placed))
                    self.assertEqual(shown.separator_runs, counts)

    def test_other_brackets_and_tags_render_as_before(self) -> None:
        typed = "Fictitious [a] [1a] [] [٣] [SRC:1] [SRC:9] [SRC:[6] [3"
        pieces = self.reader.feed(typed) + self.reader.finish()
        shown = self.renderer.render(pieces)
        self.assertEqual(shown.inline(), typed.replace("[SRC:1]", self.full))
        self.assertEqual(shown.bare_markers_removed, 0)

    def test_bare_marker_entries_follow_the_typed_runs_and_number_bounds(self) -> None:
        hit = self.majority
        limit_digits = "7" * (citation.TAG_LENGTH_LIMIT - len("[]"))
        overlong = f"[{limit_digits}7]"
        typed = f"The fictitious lantern [0][0{hit.number}] [SRC:{hit.number}] [{hit.number}][{limit_digits}]{overlong}"
        pieces = tuple(piece for char in typed for piece in self.reader.feed(char)) + self.reader.finish()
        tally = citation.TagTally({hit.number: hit.chunk_id})
        tally.add(iter(pieces))
        tally.add(self.reader.feed("The fictitious quay [9] [SRC:[6]."))

        report = self.renderer.report(tally)
        entries = (
            citation.BareMarkerEntry(1, 0, None),
            citation.BareMarkerEntry(2, hit.number, None),
            citation.BareMarkerEntry(3, hit.number, hit.chunk_id),
            citation.BareMarkerEntry(4, int(limit_digits), None),
            citation.BareMarkerEntry(5, None, None),
            citation.BareMarkerEntry(6, 9, None),
        )
        self.assertEqual((report.bare_markers, report.bare_marker_entries), (len(entries), entries))
        self.assertEqual((report.tags, report.resolved, report.malformed, report.bare_markers_removed), (2, 1, 1, 0))
        for record in (report, report.bare_marker_entries):
            self.assertNotIn("The fictitious lantern", repr(record))
            self.assertNotIn(f"[0{hit.number}]", repr(record))
            self.assertNotIn(overlong, repr(record))
        for field in ("ordinal", "number", "chunk_id"):
            with self.subTest(field=field), self.assertRaises(FrozenInstanceError):
                setattr(report.bare_marker_entries[0], field, None)

        empty_set = citation.TagTally()
        empty_set.add(pieces)
        self.assertEqual(tuple(empty_set.bare_marker_entries), tuple(replace(entry, chunk_id=None) for entry in entries[:-1]))

    def test_bare_marker_entry_limit_preserves_order_and_keeps_counting(self) -> None:
        limit = citation.TAG_ENTRY_LIMIT
        self.release("[4]" * limit)
        at_limit = self.renderer.report(self.tags)
        self.assertEqual(at_limit, replace(
            self.empty, bare_markers=limit, bare_markers_removed=limit,
            bare_marker_entries=tuple(citation.BareMarkerEntry(ordinal, 4, None) for ordinal in range(1, limit + 1)),
        ))
        self.release("Fictitious lantern [5][6].")
        self.assertEqual(self.renderer.report(self.tags), replace(
            at_limit, bare_markers=limit + 2, bare_markers_removed=limit + 2, bare_marker_entries_truncated=True,
        ))

    def test_keep_counts_the_markers_removed_by_the_original_render_once(self) -> None:
        shown = self.release("Fictitious lantern [7][8] [SRC:1].")
        original = self.renderer.report(self.tags)
        self.assertEqual(original.bare_markers_removed, 2)
        kept = citation.CitationRenderer()
        self.assertEqual(kept.report(self.tags).bare_markers_removed, 0)
        kept.keep(shown)
        self.assertEqual(kept.report(self.tags), original)

    def test_report_freezes_the_totals_from_rendered_sentences(self) -> None:
        initial = self.renderer.report(self.tags)
        self.release("[SRC:1], [SRC:1];")
        self.release("and [SRC:1], and [SRC:1].")
        report = self.renderer.report(self.tags)
        self.assertEqual(initial.separator_runs, citation.SeparatorRunCounts())
        self.assertEqual(report.separator_runs, citation.SeparatorRunCounts(punctuation=1, word=1))
        self.assertEqual(repr(report.separator_runs), "SeparatorRunCounts(punctuation=1, word=1)")
        self.release("[4]; [5].")
        self.assertEqual(self.renderer.report(self.tags).separator_runs, citation.SeparatorRunCounts(2, 1))
        self.assertEqual(report.separator_runs, citation.SeparatorRunCounts(1, 1))

    def test_keep_counts_the_separator_runs_from_the_original_render_once(self) -> None:
        shown = self.release("[SRC:1], [4] and [SRC:1].")
        kept = citation.CitationRenderer()
        self.assertEqual(kept.report(self.tags).separator_runs, citation.SeparatorRunCounts())
        kept.keep(shown)
        self.assertEqual(kept.report(self.tags).separator_runs, citation.SeparatorRunCounts(1, 1))
        kept.render(self.reader.feed("[SRC:1]; [5]."))
        self.assertEqual(kept.report(self.tags).separator_runs, citation.SeparatorRunCounts(2, 1))

    def test_neighbouring_citations_keep_each_hit_and_shorten_by_document(self) -> None:
        full_docket = "Fictitious Harbor v. Beacon, No. 98-42 (6th Cir. Mar. 3, 2020) [publication status unknown] [3]"
        short_docket = "Fictitious Harbor, No. 98-42 [publication status unknown] [3]"
        shown = self.release("The harbor. [SRC:1][SRC:2] \t[SRC:3], then [SRC:1] and [SRC:3].")
        self.assertEqual(
            shown.inline(),
            f"The harbor. {self.full}; {self.short_footnote}; {full_docket}, then {self.short} and {short_docket}.",
        )
        self.assertEqual(self.renderer.report(self.tags), replace(
            self.empty, tags=5, resolved=5, full=2, short=3, sections={"majority": 4, "footnote": 1},
            badges={"persuasive": 3, "unpublished": 3, "unknown": 2}, footnotes_unnumbered=1, docket_form=2,
            entries=tuple(citation.TagEntry(index, hit.number, hit.chunk_id) for index, hit in enumerate(
                (self.majority, self.footnote, self.docket, self.majority, self.docket), 1,
            )),
            separator_runs=citation.SeparatorRunCounts(word=1),
        ))

    def test_a_withheld_mention_leaves_the_later_shown_citation_full(self) -> None:
        withheld = self.reader.feed("Fictitious withheld sentence [SRC:1][SRC:9].")
        shown = self.release("Fictitious shown sentence [SRC:1].")
        self.assertEqual(shown.inline(), f"Fictitious shown sentence {self.full}.")
        self.assertEqual(self.release("Next fictitious sentence [SRC:1].").inline(), f"Next fictitious sentence {self.short}.")
        self.assertEqual(len(withheld), 4)
        self.assertEqual(self.renderer.report(self.tags).tags, 2)
        self.assertEqual(self.renderer.report(self.tags).entries[0].ordinal, 3)

    def test_sentence_boundary_ends_the_citation_run(self) -> None:
        first = self.release("[SRC:1]\n")
        self.assertEqual(first.inline(), f"{self.full}\n")
        self.assertEqual(first.text, "\n")
        self.assertEqual(first.offsets, (0,) * (len("[SRC:1]") + 1) + (1,))
        second = self.release("[SRC:1]")
        self.assertEqual(second.inline(), self.short)
        self.assertEqual(second.text, "")
        self.assertEqual(second.placed, (citation.PlacedCitation(
            0, "", self.short, self.majority.number, form="short", bare_text=self.bare_short, unpinciteable_line=None,
            pages=None, pincite="none", full_bare_text=self.bare_full,
        ),))
        self.assertEqual(second.offsets, (0,) * (len("[SRC:1]") + 1))

    def test_placement_and_offsets_survive_every_split(self) -> None:
        opening, joined, closing = " \n[SRC:1]", "\t[SRC:2]", "\n\t[SRC:1]"
        body = " The fictitious 🪧 reads [SRC:?]."
        source = opening + joined + body + closing
        placed = (
            citation.PlacedCitation(
                0, " \n", self.full, self.majority.number, form="full", bare_text=self.bare_full, unpinciteable_line=None,
                pages=None, pincite="none", full_bare_text=self.bare_full,
            ),
            citation.PlacedCitation(
                0, "; ", self.short_footnote, self.footnote.number,
                form="short", bare_text=self.bare_short_footnote, unpinciteable_line=None,
                pages=None, pincite="none", full_bare_text=f"{self.bare_full} [fn]",
            ),
            citation.PlacedCitation(
                len(body), "\n\t", self.short, self.majority.number,
                form="short", bare_text=self.bare_short, unpinciteable_line=None,
                pages=None, pincite="none", full_bare_text=self.bare_full,
            ),
        )
        offsets = (0,) * len(opening + joined) + tuple(range(len(body))) + (len(body),) * (len(closing) + 1)
        for split in range(len(source) + 1):
            with self.subTest(split=split):
                reader = citation.TagReader(self.hits)
                pieces = reader.feed(source[:split]) + reader.feed(source[split:]) + reader.finish()
                shown = citation.CitationRenderer().render(pieces)
                self.assertEqual(shown.inline(), f" \n{self.full}; {self.short_footnote}{body}\n\t{self.short}")
                self.assertEqual((shown.text, shown.placed, shown.offsets), (body, placed, offsets))

    def test_non_joined_neighbour_keeps_its_whitespace(self) -> None:
        first = self.reader.feed("[SRC:1]")
        second = citation.TagReader(self.hits).feed(" \t[SRC:2]")
        shown = self.renderer.render(first + second)
        self.assertEqual(shown.inline(), f"{self.full} \t{self.short_footnote}")
        self.assertEqual(shown.text, "")
        self.assertEqual(shown.placed, (
            citation.PlacedCitation(
                0, "", self.full, self.majority.number, form="full", bare_text=self.bare_full, unpinciteable_line=None,
                pages=None, pincite="none", full_bare_text=self.bare_full,
            ),
            citation.PlacedCitation(
                0, " \t", self.short_footnote, self.footnote.number,
                form="short", bare_text=self.bare_short_footnote, unpinciteable_line=None,
                pages=None, pincite="none", full_bare_text=f"{self.bare_full} [fn]",
            ),
        ))

    def test_report_snapshots_stay_frozen_and_content_free(self) -> None:
        initial = self.renderer.report(self.tags)
        plain = "A fictitious secret sentence. "
        shown = self.release(f"{plain}[SRC:1]")
        snapshot = self.renderer.report(self.tags)
        self.assertEqual(shown.inline(), f"{plain}{self.full}")
        self.assertEqual(snapshot, self.first_mention)
        pieces = self.reader.feed(" \t[SRC:fictitious words]")
        self.tags.add(pieces)
        self.assertEqual(self.renderer.render(pieces).inline(), " \t[SRC:fictitious words]")
        self.assertEqual(initial, self.empty)
        self.assertEqual(snapshot, self.first_mention)
        final = self.renderer.report(self.tags)
        self.assertEqual(final.entries[1], citation.TagEntry(2, None, reason="malformed"))
        for record in (shown, pieces, final):
            for text in (plain, "[SRC:fictitious words]", self.full):
                self.assertNotIn(text, repr(record))
        (placed,) = shown.placed
        for field in ("before", "text", "offsets"):
            self.assertNotIn(f"{field}=", repr(shown))
        self.assertNotIn(self.full, repr(placed))
        for frozen, field in ((placed, "offset"), (snapshot, "tags"), (snapshot.entries[0], "ordinal")):
            with self.assertRaises(FrozenInstanceError):
                setattr(frozen, field, 100)
        for counts in (snapshot.sections, snapshot.badges):
            with self.assertRaises(TypeError):
                cast(MutableMapping[str, int], counts)["fictitious"] = 100

    def test_report_counts_footnotes_that_render_without_a_label(self) -> None:
        numbered = replace(self.footnote, footnote_label="8")
        overlong = replace(
            self.footnote, number=3, chunk_id="fictitious-overlong",
            footnote_label="x" * (citation.FOOTNOTE_LABEL_LIMIT + 1),
        )
        bracketed = replace(self.footnote, number=4, chunk_id="fictitious-bracketed", footnote_label="[18]")
        stray = replace(self.footnote, number=5, chunk_id="fictitious-stray", footnote_label="[1")
        self.reader = citation.TagReader((numbered, overlong, bracketed, stray))
        self.assertEqual(
            self.release("[SRC:2][SRC:3][SRC:4][SRC:5]").inline(),
            "Fictitious Harbor v. Beacon, 999 F.3d 42 (6th Cir. 2020) [fn 8] [persuasive] [unpublished] [2]; "
            "Fictitious Harbor, 999 F.3d 42 [fn] [persuasive] [unpublished] [3]; "
            "Fictitious Harbor, 999 F.3d 42 [fn 18] [persuasive] [unpublished] [4]; "
            "Fictitious Harbor, 999 F.3d 42 [fn] [persuasive] [unpublished] [5]",
        )
        report = self.renderer.report(self.tags)
        self.assertEqual(report.sections, {"footnote": 4})
        self.assertEqual(report.footnotes_unnumbered, 2)

    def test_report_counts_a_matter_footnote_as_a_section_and_never_as_an_unnumbered_marker(self) -> None:
        matter = replace(self.footnote, authority_tier="matter", case_name="Fictitious brief.pdf", footnote_label=None)
        self.reader = citation.TagReader((matter,))
        self.assertEqual(self.release("[SRC:2]").inline(), "Fictitious brief.pdf [matter] [2]")
        report = self.renderer.report(self.tags)
        self.assertEqual(report.sections, {"footnote": 1})
        self.assertEqual(report.footnotes_unnumbered, 0)

    def test_entry_limit_preserves_order_and_keeps_counting(self) -> None:
        limit = citation.TAG_ENTRY_LIMIT
        self.assertEqual(self.release("[SRC:1]" * limit).inline(), self.full + f"; {self.short}" * (limit - 1))
        entries = tuple(citation.TagEntry(index, 1, self.majority.chunk_id) for index in range(1, limit + 1))
        expected_at_limit = replace(
            self.first_mention, tags=limit, resolved=limit, short=limit - 1, sections={"majority": limit},
            badges={"persuasive": limit, "unpublished": limit}, entries=entries,
        )
        self.assertEqual(self.renderer.report(self.tags), expected_at_limit)
        self.assertEqual(self.release(" [SRC:9][SRC:?][SRC:1]").inline(), f" [SRC:9][SRC:?]{self.short}")
        self.assertEqual(self.renderer.report(self.tags), replace(
            expected_at_limit, tags=limit + 3, resolved=limit + 1, outside_final_set=1, malformed=1, short=limit,
            sections={"majority": limit + 1}, badges={"persuasive": limit + 1, "unpublished": limit + 1},
            entries_truncated=True,
        ))

    def test_reader_refuses_unrenderable_hits_before_any_text(self) -> None:
        for hit in (
            replace(self.majority, authority_tier="authority"), replace(self.majority, authority_tier="matter"),
            replace(self.majority, precedential="pending"),
        ):
            hit = replace(hit, number=2)
            with self.subTest(hit=hit), self.assertRaises(ValueError):
                citation.TagReader((self.majority, hit))
