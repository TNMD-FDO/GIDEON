"""The recorded sentence kind rule and the classifier's content-free representations."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_turn_citation import fictitious_hit

from gideon.turn import details
from gideon.turn.citation import TagReader, TextPiece
from gideon.turn.freeform import Finding, SentenceReading, build_citation_evidence
from gideon.turn.history import USER_ROLE, HistoryEntry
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
                    result = classify_sentence(pieces, quote_open, user_details, case_names, reading=reading)
                    self.assertEqual(result.kind, sentence["kind"])
                    self.assertEqual(result.matched_spans, tuple(map(tuple, sentence["matched_spans"])))
                    self.assertEqual(result.unmatched_types, tuple(sentence["unmatched_types"]))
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
