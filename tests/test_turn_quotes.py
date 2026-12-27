"""The recorded quote rule, its document ranges and alteration spans, and its import boundary."""

import ast
import json
import sys
import unittest
from dataclasses import replace
from itertools import chain
from pathlib import Path

from test_turn_citation import fictitious_hit

from gideon.turn import quotes
from gideon.turn.citation import CanonicalSpan, TagReader

FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "quote-rule.json"


class QuoteRule(unittest.TestCase):
    def test_matter_quote_requires_the_upload_text_even_when_the_name_is_shown(self) -> None:
        """The displayed file name cannot supply a quotation."""
        base = fictitious_hit()
        text = "Fictitious lanterns glow beside the inlet."
        name = "Fictitious Inventory Index"
        hit = replace(
            base, authority_tier="matter", section_type="heading", case_name=name,
            span=CanonicalSpan(base.chunk_id, base.doc_id, 0, len(text), text),
        )
        for words, verdict in ((text, "passed"), (name, "failed")):
            with self.subTest(verdict=verdict):
                reader = TagReader((hit,))
                pieces = reader.feed(f'“{words}” [SRC:1].') + reader.finish()
                entry, = quotes.read_quotations(pieces, {1: hit})
                self.assertEqual(entry.verdict, verdict)
                self.assertNotIn(words, repr(entry))

    def test_shared_reader_uses_paired_interiors_and_carried_state(self) -> None:
        for text, incoming, interiors, outgoing, mark in (
            ('The log says "Amber glows. "Ferry waits." \0.', False, ('Amber glows. "Ferry waits.',), False, None),
            ('The log says “Amber “glows” tonight.”', False, ("Amber “glows” tonight.",), False, None),
            ('The log says “Amber glows.', False, ("Amber glows.",), True, "“"),
            ('Amber” glows.', False, (), False, None),
            ('Amber" glows.', False, (" glows.",), True, '"'),
            ('The log says:"Amber glows.', False, ("Amber glows.",), True, '"'),
            ('"Ferry waits.', True, ('"Ferry waits.',), True, None),
            ('“Ferry waits.', True, ("“Ferry waits.",), True, None),
            ('Ferry waits.” Then “Flags fly.”', True, ("Ferry waits.", "Flags fly."), False, "”"),
            ('Ferry waits.” Then "Flags fly."', True, ("Ferry waits.", "Flags fly."), False, '"'),
            ('Ferry waits." Then “Flags fly.', True, ("Ferry waits.", "Flags fly."), True, None),
        ):
            with self.subTest(text=text, incoming=incoming):
                reading = quotes.read_quotation_state(text, incoming)
                self.assertEqual(tuple(text[start:end] for start, end in reading.spans), interiors)
                self.assertEqual((reading.quote_open, reading.quote_mark), (outgoing, mark))

    def test_pending_quotation_uses_the_last_range_after_late_closes(self) -> None:
        closed = '"Amber glows. "Ferry waits." \0.'
        pending = ' "Flags fly.\n'
        for text, opening in (
            (closed, None),
            (closed + pending, len(closed) + 1),
            (closed + pending + "\0", None),
            ("Amber” glows.\n", None),
            ('Amber" glows.\n', None),
            ("“Amber glows.\n", 0),
        ):
            with self.subTest(text=text):
                self.assertEqual(quotes.pending_quotation(text), opening)

    def read(self, sentence: str, *passages: str) -> tuple[quotes.QuotationEntry, ...]:
        base = fictitious_hit()
        evidence = {
            number: replace(base, number=number, span=CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
            for number, passage in enumerate(passages, 1)
        }
        reader = TagReader(evidence.values())
        return quotes.read_quotations(reader.feed(sentence) + reader.finish(), evidence)

    def test_late_close_ranges_and_resumed_pairing(self) -> None:
        first = '"Fictitious lanterns glow. "Imaginary ferries wait."'
        second = '“Violet flags fly. “Paper beacons shine.”'
        for text, expected in (
            (first, ((0, len(first), False),)),
            (first + " \0.", ((0, len(first), True),)),
            (second + "\0.", ((0, len(second), True),)),
            (first + " \0 and " + second + " \0.",
             ((0, len(first), True), (len(first) + len(" \0 and "), len(first) + len(" \0 and ") + len(second), True))),
            (first + " \0 and " + first + " \0.",
             ((0, len(first), True), (len(first) + len(" \0 and "), 2 * len(first) + len(" \0 and "), True))),
            ('“Fictitious “lanterns” glow” \0.', ((0, len('“Fictitious “lanterns” glow”'), True),)),
            ('“Fictitious “lanterns \0 glow”', ((0, len('“Fictitious “lanterns \0 glow”'), False),)),
            ('“Fictitious "lanterns" \0.', ((0, len('“Fictitious "lanterns" \0.'), False),)),
            ('Fictitious"lanterns "glow" \0.', ((len("Fictitious"), len('Fictitious"lanterns "glow" \0.'), False),)),
        ):
            with self.subTest(text=text):
                self.assertEqual(tuple(quotes.quotation_ranges(text)), expected)

    def test_straight_marks_open_by_the_characters_on_both_sides(self) -> None:
        for text, closed in (
            ('"Fictitious lanterns "g', False),
            ('"Fictitious lanterns "', True),
            ('"Fictitious X"lanterns glow"', True),
            ('"Fictitious ["lanterns', False),
            ('"Fictitious {"lanterns', False),
        ):
            with self.subTest(text=text):
                self.assertEqual(tuple(quotes.quotation_ranges(text)), ((0, len(text), closed),))

    def test_reopening_eligibility_uses_the_original_passage_marks(self) -> None:
        kept = '“Fictitious lanterns glow. “Imaginary ferries wait.” [SRC:1].'
        dropped = kept.replace(" “Imaginary", " Imaginary")
        for between, eligible in (
            ('\n"', True),
            ('\r\n \t“', True),
            ('\r”', True),
            ('\n\t‘', False),
            ("\n'", False),
            (' "', False),
            ('\n [8] "', False),
        ):
            passage = 'Fictitious lanterns glow.' + between + 'Imaginary ferries wait.'
            for sentence, refusal in ((kept, "unclosed"), (dropped, "not_in_passage")):
                with self.subTest(between=between, sentence=sentence):
                    entry, = self.read(sentence, passage)
                    self.assertEqual(entry.reason, None if eligible else refusal)
                    self.assertEqual(entry.matched_ranges, ((0, len(passage)),) if eligible else ())
        passage = "Fictitious lanterns glow.\nImaginary ferries wait."
        entry, = self.read(dropped, passage)
        self.assertEqual(entry.matched_ranges, ((0, len(passage)),))
        entry, = self.read(kept, passage)
        self.assertEqual(entry.reason, "unclosed")

    def test_a_space_after_a_reopening_mark_belongs_to_the_mark(self) -> None:
        for before in ("Fictitious lanterns glow—", "Fictitious lanterns glow."):
            passage = before + "\n\n“ (1) Imaginary ferries wait."
            for joint, passes in (("“ (1)", True), ("“(1)", True), ("(1)", True), ("[1]", False), ("“ (2)", False)):
                for gap in (" ", "\n\n"):
                    with self.subTest(before=before, joint=joint, gap=gap):
                        entry, = self.read(f"“{before}{gap}{joint} Imaginary ferries wait.” [SRC:1].", passage)
                        self.assertEqual(entry.verdict, "passed" if passes else "failed")
                        self.assertEqual(entry.matched_ranges, ((0, len(passage)),) if passes else ())
        # Only a reopening mark's own space is free: elsewhere a space still counts.
        entry, = self.read("“Fictitious lanterns “(1) glow” [SRC:1].", "Fictitious lanterns “ (1) glow")
        self.assertEqual(entry.verdict, "failed")

    def test_late_close_uses_a_later_occurrence_with_reopening_marks(self) -> None:
        first = 'Fictitious café glows. "Imaginary ferries wait.'
        second = 'Fictitious café [7] glows.\n  "Imaginary ferries wait.'
        passage = first + "\n" + second
        entry, = self.read('“Fictitious café [8] glows. “Imaginary ferries wait.” [SRC:1].', passage)
        self.assertEqual(entry.verdict, "passed")
        self.assertEqual(entry.matched_ranges, ((len(first) + 1, len(passage)),))

    def test_reopening_marks_across_gaps_the_bracket_bound_and_optional_terminal(self) -> None:
        first = 'Fictitious café [7] glows.\n "Imaginary ferries wait.'
        middle = "Violet flags fly."
        last = '"Paper beacons shine'
        gap = " " + "x" * (quotes.BRACKET_GAP_LIMIT - len(" \n ")) + "\n "
        prefix = first + ' Omitted text.\n "' + middle
        passage = prefix + gap + last
        sentence = '“Fictitious café [8] glows. “Imaginary ferries wait. … Violet flags fly. [recorded] “Paper beacons shine,” [SRC:1].'
        entry, = self.read(sentence, passage)
        self.assertEqual(entry.verdict, "passed")
        self.assertEqual(entry.matched_ranges, (
            (0, len(first)), (len(prefix) - len(middle), len(prefix)),
            (len(prefix) + len(gap), len(passage)),
        ))
        self.assertEqual(tuple(sentence[start:end] for start, end in entry.alteration_spans), ("[recorded]",))
        wide = prefix + "x" + gap + last
        for passages, reason in (
            ((wide, passage), "bracket_too_wide"),
            (("Unrelated fictitious text.", passage), "in_other_passage"),
            ((wide.replace('\n "', ' "'),), "unclosed"),
        ):
            with self.subTest(reason=reason):
                entry, = self.read(sentence, *passages)
                self.assertEqual(entry.reason, reason)
        entry, = self.read(sentence, wide + "\n" + passage)
        self.assertEqual(entry.verdict, "passed")
        self.assertEqual(entry.matched_ranges[-1], (len(wide) + 1 + len(prefix) + len(gap), len(wide) + 1 + len(passage)))

    def test_an_unpaired_mark_in_an_alteration_cannot_match_a_reopening_mark(self) -> None:
        entry, = self.read('“Fictitious [“recorded] lanterns glow” [SRC:1].', 'Fictitious\n "recorded lanterns glow')
        self.assertEqual(entry.reason, "unclosed")

    def test_adjacent_reopening_marks_have_bounded_alternative_alignments(self) -> None:
        text = "Fictitious" + '"' * 80 + "lanterns"
        marks = frozenset(range(len("Fictitious"), len("Fictitious") + 80))
        folded = quotes._Folded(text, tuple((index, index + 1) for index in range(len(text))), marks, marks)
        for beginning, expected in (("Fictitious", True), ("Imaginary", False)):
            pattern = quotes._pattern(beginning + '"' * 40 + "lanterns")
            with self.subTest(beginning=beginning):
                match = quotes._find(pattern, folded, limit=quotes.BRACKET_GAP_LIMIT)
                self.assertEqual(match is not None, expected)
                if match is not None:
                    self.assertEqual(quotes._document_ranges(match, folded, 0), ((0, len(text)),))

    def test_alignment_can_skip_a_mark_to_satisfy_a_required_reopening(self) -> None:
        text = 'A"""B'
        folded = quotes._Folded(text, tuple((index, index + 1) for index in range(len(text))), frozenset({1, 3}), frozenset({1, 3}))
        for required, passes in (({1}, True), ({2}, True), ({1, 2}, False)):
            with self.subTest(required=required):
                matched = quotes._find(quotes._pattern('A""B', frozenset(required)), folded, limit=quotes.BRACKET_GAP_LIMIT)
                self.assertEqual(matched is not None, passes)
                if matched is not None:
                    self.assertEqual(quotes._document_ranges(matched, folded, 0), ((0, len(text)),))

    def test_alignment_can_skip_a_mark_to_reach_the_bracket_bound(self) -> None:
        text = 'A""B'
        folded = quotes._Folded(text, tuple((index, index + 1) for index in range(len(text))), frozenset({1, 2}), frozenset({1, 2}))
        matched = quotes._find(quotes._pattern('A" [recorded] B'), folded, limit=0)
        assert matched is not None
        self.assertEqual(quotes._document_ranges(matched, folded, 0), ((0, 3), (3, 4)))

    def test_failed_late_close_preserves_the_interior_and_following_prose(self) -> None:
        interior = 'Fictitious lanterns glow. “Imaginary ferries wait.'
        sentence = f'The register says “{interior}” and the harbor is quiet [SRC:1].'
        hit = fictitious_hit()
        reader = TagReader((hit,))
        pieces = reader.feed(sentence) + reader.finish()
        entry, = quotes.read_quotations(pieces, {hit.number: hit})
        self.assertEqual(entry.reason, "unclosed")
        self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), ('Fictitious lanterns glow. "Imaginary ferries wait',))
        self.assertEqual(tuple(quotes.folded_prose((pieces,))), ("The register says", "and the harbor is quiet ."))

    def test_folded_prose_carries_sentences_and_splits_at_each_quotation(self) -> None:
        hit = fictitious_hit()
        sentences = []
        for sentence in (
            "Fictitious[SRC:1]lanterns glow.",
            "Imaginary ferries wait.",
            "The register says “Violet flags fly” and “Paper beacons shine” after dusk.",
        ):
            reader = TagReader((hit,))
            sentences.append(reader.feed(sentence) + reader.finish())
        self.assertEqual(tuple(quotes.folded_prose(sentences)), (
            "Fictitious lanterns glow. Imaginary ferries wait. The register says",
            "and",
            "after dusk.",
        ))

    def test_recorded_cases_match_the_whole_entry_tuple(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(quotes.QUOTE_RULE, fixture["version"])
        self.assertEqual(quotes.BRACKET_GAP_LIMIT, fixture["bracket_gap_limit"])
        base = fictitious_hit()

        for case in fixture["cases"]:
            evidence = {}
            for key, source in case["spans"].items():
                number = int(key)
                chunk_id, doc_id = f"fixture-chunk-{number}", f"fixture-document-{number}"
                span = None
                if source is not None:
                    start, text = source["start"], source["text"]
                    span = CanonicalSpan(chunk_id, doc_id, start, start + len(text), text)
                evidence[number] = replace(base, number=number, chunk_id=chunk_id, doc_id=doc_id, span=span)
            expected = tuple(
                quotes.QuotationEntry(**{
                    **entry, "tag_numbers": tuple(entry["tag_numbers"]),
                    "matched_ranges": tuple(tuple(bounds) for bounds in entry["matched_ranges"]),
                    "alteration_spans": tuple(tuple(bounds) for bounds in entry.get("alteration_spans", ())),
                })
                for entry in case["entries"]
            )
            sentence = case["sentence"]
            for chunks in ((sentence,), tuple(sentence)):
                with self.subTest(case=case["name"], chunks=len(chunks)):
                    reader = TagReader(evidence.values())
                    pieces = tuple(chain.from_iterable(reader.feed(chunk) for chunk in chunks)) + reader.finish()
                    entries = quotes.read_quotations(pieces, evidence)
                    self.assertEqual(entries, expected)
                    for entry in entries:
                        representation = repr(entry)
                        quoted = sentence[entry.start:entry.end].strip('"“”')
                        if quoted:
                            self.assertNotIn(quoted, representation)
                        for hit in evidence.values():
                            if hit.span is not None:
                                self.assertNotIn(hit.span.text, representation)

    def test_typed_gap_spans_agree_with_pattern_gap_count_and_kind(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            for entry in case["entries"]:
                if entry["verdict"] != "passed":
                    continue
                with self.subTest(case=case["name"], ordinal=entry["ordinal"]):
                    interior = case["sentence"][entry["start"] + 1:entry["end"] - 1]
                    cut = quotes._cut_bare_markers(interior)
                    kinds = tuple(kind for kind, _ in quotes._gap_spans(cut.text))
                    # Keep edge gaps in the pattern by giving them literal pieces on both sides.
                    pattern = quotes._pattern(f"Fictitious {cut.text} lantern")
                    self.assertEqual(kinds, pattern.gaps)

    def test_folded_quotation_pieces_read_failed_quotations_as_shown(self) -> None:
        hit = fictitious_hit()
        passage = "Fictitious lantern above the imaginary pier stayed lit"
        hit = replace(hit, span=CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(passage), passage))

        for interior, expected in (
            ("Fictitious lantern [3] stayed lit", ("Fictitious lantern stayed lit",)),
            ("[3]", ()),
        ):
            with self.subTest(interior=interior):
                reader = TagReader((hit,))
                pieces = reader.feed(f'The panel wrote "{interior}" [SRC:1].') + reader.finish()
                entry, = quotes.read_quotations(pieces, {hit.number: hit})
                self.assertEqual(entry.verdict, "failed")
                self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), expected)

    def test_unclosed_quotation_keeps_the_last_letter(self) -> None:
        hit = fictitious_hit()
        reader = TagReader((hit,))
        pieces = reader.feed("[SRC:1] “Fictitious lanterns glow") + reader.finish()
        entry, = quotes.read_quotations(pieces, {hit.number: hit})
        self.assertEqual(entry.reason, "unclosed")
        self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), ("Fictitious lanterns glow",))

    def test_stray_closing_mark_takes_the_words_since_the_last_closed_pair(self) -> None:
        hit = fictitious_hit()
        for sentence, index, expected in (
            ("Fictitious lanterns glow” [SRC:1].", 0, ("Fictitious lanterns glow",)),
            ("Fictitious lanterns glow” and “Paper beacons shine” [SRC:1].", 0, ("Fictitious lanterns glow",)),
            ("“Paper beacons shine” while fictitious lanterns glow” [SRC:1].", 1, ("while fictitious lanterns glow",)),
            ("“Paper beacons shine”” [SRC:1].", 1, ()),
        ):
            with self.subTest(sentence=sentence):
                reader = TagReader((hit,))
                pieces = reader.feed(sentence) + reader.finish()
                entry = quotes.read_quotations(pieces, {hit.number: hit})[index]
                self.assertEqual(entry.reason, "unclosed")
                self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), expected)

    def test_tag_inside_a_quotation_folds_to_one_space(self) -> None:
        hit = fictitious_hit()
        reader = TagReader((hit,))
        pieces = reader.feed("“Fictitious[SRC:1]lanterns glow”") + reader.finish()
        entry, = quotes.read_quotations(pieces, {hit.number: hit})
        self.assertEqual(entry.reason, "tag_in_quotation")
        self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), ("Fictitious lanterns glow",))

    def test_failed_quotation_trims_the_space_before_the_terminal_mark(self) -> None:
        hit = fictitious_hit()
        passage = "Imaginary ferries wait"
        hit = replace(hit, span=CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(passage), passage))
        reader = TagReader((hit,))
        pieces = reader.feed("“Fictitious lanterns glow .” [SRC:1].") + reader.finish()
        entry, = quotes.read_quotations(pieces, {hit.number: hit})
        self.assertEqual(entry.reason, "not_in_passage")
        self.assertEqual(quotes.folded_quotation_pieces(pieces, entry), ("Fictitious lanterns glow",))

    def test_quotes_imports_only_the_standard_library_and_citation(self) -> None:
        source = Path(quotes.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                with self.subTest(module=module):
                    self.assertTrue(module == "gideon.turn.citation" or module.partition(".")[0] in sys.stdlib_module_names)
