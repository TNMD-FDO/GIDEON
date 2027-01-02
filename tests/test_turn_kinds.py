"""The recorded sentence kind rule and the classifier's content-free representations."""

import ast
import json
import sys
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from test_turn_citation import fictitious_hit

from gideon.turn import details, kinds
from gideon.turn.citation import TagReader, TextPiece
from gideon.turn.freeform import Finding, SentenceReading, build_citation_evidence
from gideon.turn.history import ASSISTANT_ROLE, USER_ROLE, HistoryEntry
from gideon.turn.kinds import KIND_RULE, Detail, classify_sentence, read_user_details
from gideon.turn.objects import CitationReading

# exempt: the recorded kind-rule contract.
FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "kind-rule.json"


class KindRule(unittest.TestCase):
    def test_recorded_sentences(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(KIND_RULE, fixture["version"])
        for case in fixture["cases"]:
            case_names = tuple(case["case_names"])
            hits = tuple(
                replace(fictitious_hit(), number=number, case_name=name)
                for number, name in enumerate(case_names, 1)
            )
            history = tuple(HistoryEntry(entry["role"], entry["text"]) for entry in case["history"])
            texts = (case["question"], *(entry.text for entry in history if entry.role == USER_ROLE))
            findings = case.get("message_findings", {})
            messages = (
                (text, tuple(CitationReading(**found) for found in findings.get(str(index), ())))
                for index, text in enumerate(texts)
            )
            user_details = build_citation_evidence(messages, read_user_details(case["question"], history)).user_details
            quote_open = False
            for index, sentence in enumerate(case["sentences"], 1):
                with self.subTest(case=case["name"], sentence=index):
                    reader = TagReader(hits)
                    text = sentence["text"]
                    pieces = reader.feed(text) + reader.finish()
                    reading = SentenceReading(
                        tuple(Finding(**found) for found in sentence.get("citation_findings", ())),
                        tuple(map(tuple, sentence["shielded_spans"])),
                    )
                    if "skipped_spans" in sentence:
                        result = classify_sentence(
                            pieces, quote_open, user_details, case_names, reading=reading,
                            skipped_spans=tuple(map(tuple, sentence["skipped_spans"])),
                        )
                    else:
                        result = classify_sentence(pieces, quote_open, user_details, case_names, reading=reading)
                    self.assertEqual(result.kind, sentence["kind"])
                    self.assertEqual(result.matched_spans, tuple(map(tuple, sentence["matched_spans"])))
                    self.assertEqual(result.unmatched_types, tuple(sentence["unmatched_types"]))
                    self.assertEqual(
                        tuple(dict.fromkeys(detail.type for detail in result.unmatched_details)), tuple(sentence["unmatched_types"]),
                    )
                    self.assertEqual(result.quote_open, sentence["quote_open"])
                    quote_open = result.quote_open

    def test_detail_offsets_across_text_pieces(self) -> None:
        question = "I waited 19 months in the fictitious harbor."
        figure = "19 months"
        prefix = "That delay of "
        pieces = (TextPiece(prefix + "19"), TextPiece(" months might explain it."))
        evidence = build_citation_evidence(((question, ()),), read_user_details(question))
        result = classify_sentence(pieces, False, evidence.user_details, ())
        self.assertEqual(result.kind, "user_fact")
        self.assertEqual(result.matched_spans, ((len(prefix), len(prefix + figure)),))
        self.assertEqual(result.unmatched_details, ())

    def test_a_user_held_citation_fragment_keeps_its_shield_but_trims_its_detail(self) -> None:
        """Only the displayed detail skips the fragment's surrounding whitespace."""
        fragment = "Code Ann. § 79-42-900"
        text = f" {fragment}\t"
        shield = (0, len(text))
        finding = Finding("other_cite", *shield, user_held=True, passes=True, cut=True)
        reading = SentenceReading((finding,), (shield,), cut_citation=True)
        user = read_user_details(f"Does Tenn. {fragment} apply?")

        result = classify_sentence((TextPiece(text),), False, user, (), reading=reading)

        self.assertEqual(result.kind, "user_fact")
        self.assertEqual(result.matched_spans, ((1, 1 + len(fragment)),))
        self.assertEqual(reading.shielded_spans, (shield,))

    def test_unmatched_details_keep_each_span_and_canonical_reading_without_text_in_repr(self) -> None:
        question = "I waited 14 days."
        caption = "Fictitious Quay v. Watch"
        rule = "Rule 77"
        quotation = "Shut the Gate"
        years, months = "729 years", "83 months"
        text = f'After 14 days, {caption} cited {rule} and said "{quotation}" about {years} and {months}.'
        user = build_citation_evidence(((question, ()),), read_user_details(question)).user_details

        def span(value: str) -> tuple[int, int]:
            start = text.index(value)
            return start, start + len(value)

        result = classify_sentence((TextPiece(text),), False, user, ())
        self.assertEqual((result.kind, result.matched_spans), ("user_fact", (span("14 days"),)))
        self.assertEqual(result.unmatched_types, ("case", "citation", "quotation", "figure"))
        self.assertEqual(result.unmatched_details, (
            Detail("case", *span(caption), caption.casefold()),
            Detail("citation", *span(rule), ("bare_rule", rule.casefold())),
            Detail("quotation", *span(quotation), quotation.casefold()),
            kinds.FigureDetail(*span(years), "number", (details.NumberValue(Decimal("729"), "year"),)),
            kinds.FigureDetail(*span(months), "number", (details.NumberValue(Decimal("83"), "month"),)),
        ))
        for value in (text, caption, caption.casefold(), rule, rule.casefold(), quotation, quotation.casefold(), "729", "83"):
            self.assertNotIn(value, repr(result))
        self.assertNotIn("unmatched_details", repr(result))

    def test_classification_reports_only_a_changing_quotation_mark(self) -> None:
        hit = fictitious_hit()
        user = read_user_details("What does the fictitious log say?")
        for text, incoming, outgoing, mark in (
            ('The log says "Amber glows. "Ferry waits." [SRC:1].', False, False, None),
            ('The log says "Amber glows. [SRC:1]', False, True, '"'),
            ('"Ferry waits. [SRC:1]', True, True, None),
            ('Flags fly." Then “Lights dim.” [SRC:1].', True, False, "”"),
            ('Amber” glows. [SRC:1].', False, False, None),
        ):
            with self.subTest(text=text):
                reader = TagReader((hit,))
                result = classify_sentence(reader.feed(text) + reader.finish(), incoming, user, ())
                self.assertEqual((result.kind, result.quote_open, result.quote_mark), ("source_claim", outgoing, mark))
                self.assertEqual(result.unmatched_details, ())

    def test_kind_rule_imports_its_detail_and_quotation_readers(self) -> None:
        allowed = {
            "gideon.extraction.contract", "gideon.extraction.grammar", "gideon.turn", "gideon.turn.citation",
            "gideon.turn.history", "gideon.turn.quotes", "gideon.turn.freeform",
        }
        source = Path(kinds.__file__).read_text(encoding="utf-8")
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
                    self.assertTrue(module in allowed or module.partition(".")[0] in sys.stdlib_module_names)

    def test_unread_user_values_match_no_figure(self) -> None:
        text = "I waited 19 months in the fictitious harbor."
        with patch.object(details, "read_values", wraps=details.read_values) as read:
            user_details = read_user_details(text)
        read.assert_not_called()
        self.assertIsNone(user_details.values)
        result = classify_sentence((TextPiece(text),), False, user_details, ())
        self.assertEqual((result.kind, result.unmatched_types), ("analysis", ("figure",)))

    def test_representations_omit_message_text_and_canonical_forms(self) -> None:
        text = "Fictitious Lantern Watch"
        canonical = text.casefold()
        details = read_user_details(f"I wrote {text!r} and waited 729 years.")
        detail = Detail("quotation", 0, len(text), canonical)
        classification = classify_sentence((TextPiece(f'"{text}".'),), False, details, ())
        for value in (details, detail, classification):
            with self.subTest(record=type(value).__name__):
                self.assertNotIn(text, repr(value))
                self.assertNotIn(canonical, repr(value))
                self.assertNotIn("729", repr(value))
        self.assertNotIn("start", repr(detail))
        self.assertNotIn("end", repr(detail))
        self.assertNotIn("matched_spans", repr(classification))

    def test_user_addresses_are_read_as_typed_from_user_messages_alone(self) -> None:
        question = "My fictitious address is https://lantern.invalid/Entry, please repeat it."
        history = (
            HistoryEntry(USER_ROLE, "The prior fictitious address was (ftp://harbor.invalid/record)."),
            HistoryEntry(ASSISTANT_ROLE, "See https://ledger.invalid."),
            HistoryEntry(USER_ROLE, "I also typed https://lantern.invalid/Entry and https&colon;&sol;&sol;quay.invalid."),
        )
        expected = frozenset({"https://lantern.invalid/Entry", "ftp://harbor.invalid/record"})
        user_details = read_user_details(question, history)
        self.assertEqual(user_details.addresses, expected)
        self.assertEqual(kinds.UserDetails(frozenset(), ()).addresses, frozenset())
        messages = (question, *(entry.text for entry in history if entry.role == USER_ROLE))
        evidence = build_citation_evidence(((message, ()) for message in messages), user_details)
        self.assertEqual(evidence.user_details.addresses, expected)
        for address in expected:
            self.assertNotIn(address, repr(user_details))

    def test_kinds_imports_only_the_standard_library_and_shared_turn_readers(self) -> None:
        allowed = {
            "gideon.extraction.contract", "gideon.extraction.grammar", "gideon.turn.citation",
            "gideon.turn.details", "gideon.turn.freeform", "gideon.turn.history", "gideon.turn.links",
            "gideon.turn.quotes",
        }
        source = Path(kinds.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                modules = ([f"gideon.turn.{alias.name}" for alias in node.names]
                           if node.module == "gideon.turn" else [node.module or ""])
            else:
                continue
            for module in modules:
                with self.subTest(module=module):
                    self.assertTrue(module in allowed or module.partition(".")[0] in sys.stdlib_module_names)
