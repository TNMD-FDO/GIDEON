"""The Legal answer and repair instructions, evidence headings, and message order."""

import json
import unittest
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import fields, replace
from string import Formatter
from types import MappingProxyType
from typing import Any, cast, get_args
from unittest.mock import patch

from test_turn_citation import fictitious_hit
from test_turn_history import FIXTURE, fixture_findings
from test_turn_hold import PARAGRAPH_CONFIG, citation_inputs

from gideon.extraction.contract import OBJECT_TYPES
from gideon.turn import freeform, links, prompt, research
from gideon.turn.citation import CanonicalSpan, TagReader, TextPiece
from gideon.turn.details import FigureType
from gideon.turn.history import USER_ROLE, HistoryEntry, prior_turn_messages
from gideon.turn.hold import (
    CHECKS,
    CheckedSentence,
    CheckFailure,
    ParagraphHold,
    Position,
    Sentence,
)
from gideon.turn.kinds import DetailType
from gideon.turn.matterlegs import UPLOAD_SECTION_TYPES
from gideon.turn.prompt import (
    LEGAL_INSTRUCTION_3,
    OBJECT_LABELS,
    SECTION_LABELS,
    THIN_SUPPORT,
    TIER_LABELS,
    UPLOAD_SECTION_LABELS,
    EvidenceHit,
    Instruction,
    ObjectReference,
    OutOfCorpusCourt,
    OutOfCorpusObject,
    PromptProvenance,
    attribution_heading,
    legal_messages,
    legal_system,
    repair_messages,
    stated_scope_line,
)
from gideon.turn.tier import AUTHORITY_TIERS, AuthorityTier
from gideon.worker.sections import SECTION_TYPES

RELEASE = prompt.instruction_for(research.RESEARCH_CONFIG[research.INSTRUCTION])


def _placeholders(template: str) -> list[str]:
    return [name for _, name, _, _ in Formatter().parse(template) if name is not None]


def _fixture_wording(version: Instruction) -> dict[str, Any]:
    """Replace every literal while preserving the inputs to each template."""
    changes: dict[str, Any] = {}
    for item in fields(version):
        value = getattr(version, item.name)
        label = f"Fictitious {item.name}"
        if item.name == "id":
            changes[item.name] = "legal-instruction-fictitious@1"
        elif isinstance(value, str):
            slots = ["{" + key + "}" for key in _placeholders(value)]
            changes[item.name] = " ".join([label, *slots])
        elif isinstance(value, tuple):
            changes[item.name] = tuple(f"{label} {index}" for index in range(len(value)))
        elif isinstance(value, Mapping):
            changes[item.name] = MappingProxyType({key: f"{label} {key}" for key in value})
        else:
            raise TypeError(item.name)
    return changes


@contextmanager
def fictitious_instruction() -> Iterator[Instruction]:
    """Register a distinct wording for one test's eval turns."""
    version = replace(LEGAL_INSTRUCTION_3, **_fixture_wording(LEGAL_INSTRUCTION_3))
    with (
        patch.object(research, "INSTRUCTION_IDS", (*research.INSTRUCTION_IDS, version.id)),
        patch.object(prompt, "INSTRUCTIONS", MappingProxyType({**prompt.INSTRUCTIONS, version.id: version})),
    ):
        yield version


class InstructionRegistry(unittest.TestCase):
    def test_cannot_tell_adds_only_one_part_after_treatment(self) -> None:
        candidate = prompt.LEGAL_INSTRUCTION_CANNOT_TELL_2
        self.assertNotEqual(candidate.id, LEGAL_INSTRUCTION_3.id)
        parts = list(candidate.system_parts)
        paragraph = parts.index(prompt.CANNOT_TELL_INSTRUCTION)
        self.assertEqual(paragraph, parts.index(prompt.TREATMENT_INSTRUCTION) + 1)
        parts.pop(paragraph)
        self.assertEqual(replace(candidate, id=LEGAL_INSTRUCTION_3.id, system_parts=tuple(parts)), LEGAL_INSTRUCTION_3)

    def test_answer_first_adds_only_one_part_after_sentence_kinds(self) -> None:
        candidate = prompt.LEGAL_INSTRUCTION_ANSWER_FIRST_1
        self.assertNotEqual(candidate.id, RELEASE.id)
        parts = list(candidate.system_parts)
        paragraph = parts.index(prompt.ANSWER_FIRST_INSTRUCTION)
        self.assertEqual(paragraph, parts.index(prompt.SENTENCE_KINDS) + 1)
        self.assertEqual(
            parts.pop(paragraph),
            "Your readers are attorneys, investigators, paralegals, and support staff. Answer what was asked first, "
            "then support it in the order of your reasoning, apply it to their facts when they give some, and say what "
            "the passages leave open. A conclusion you draw from several passages is analysis, never tagged to one of them.",
        )
        self.assertEqual(replace(candidate, id=RELEASE.id, system_parts=tuple(parts)), RELEASE)

    def test_registered_versions_have_matching_ids_and_pinned_digests(self) -> None:
        self.assertCountEqual(prompt.INSTRUCTIONS, research.INSTRUCTION_IDS)
        self.assertEqual(prompt.INSTRUCTION_DIGESTS.keys(), prompt.INSTRUCTIONS.keys())
        self.assertIs(RELEASE, prompt.LEGAL_INSTRUCTION_CANNOT_TELL_2)
        for version_id, version in prompt.INSTRUCTIONS.items():
            with self.subTest(version_id=version_id):
                self.assertIsNotNone(research.INSTRUCTION_PATTERN.fullmatch(version_id))
                self.assertEqual(version.id, version_id)
                self.assertIs(prompt.instruction_for(version_id), version)
                self.assertEqual(prompt.instruction_digest(version), prompt.INSTRUCTION_DIGESTS[version_id])

    def test_digest_changes_with_each_field(self) -> None:
        for version_id, version in prompt.INSTRUCTIONS.items():
            changes = _fixture_wording(version)
            for item in fields(version):
                with self.subTest(version_id=version_id, field=item.name):
                    changed = replace(version, **{item.name: changes[item.name]})
                    self.assertNotEqual(prompt.instruction_digest(changed), prompt.INSTRUCTION_DIGESTS[version_id])

    def test_every_version_labels_the_same_tiers_sections_and_objects(self) -> None:
        for version_id, version in prompt.INSTRUCTIONS.items():
            with self.subTest(version_id=version_id):
                self.assertEqual(version.tier_labels.keys(), TIER_LABELS.keys())
                self.assertEqual(version.section_labels.keys(), SECTION_LABELS.keys())
                self.assertEqual(version.upload_section_labels.keys(), UPLOAD_SECTION_LABELS.keys())
                self.assertEqual(version.object_labels.keys(), OBJECT_LABELS.keys())

    def test_instruction_templates_take_exactly_the_values_supplied_by_the_builders(self) -> None:
        expected = {
            "scope_line": ("lockfiles",),
            "out_of_corpus_court_line": ("name",),
            "unsearched_object_line": ("label", "number"),
            "unseated_object_line": ("label", "number"),
            "stated_scope_line": ("named", "search"),
            "searched_courts_line": ("searched",),
            "carried_passage_line": ("number",),
            "carried_passages_line": ("first", "last"),
            "heading": ("name", "tier", "section"),
            "court_year": ("court_year",),
            "treatment_signal": ("treatment",),
            "out_of_corpus_object_line": ("label", "number", "status"),
            "repair_entry": ("position", "text"),
        }
        for version_id, version in prompt.INSTRUCTIONS.items():
            for name, keys in expected.items():
                with self.subTest(version_id=version_id, template=name):
                    self.assertCountEqual(_placeholders(getattr(version, name)), keys)

    def test_lookup_refuses_unknown_ids_and_non_strings(self) -> None:
        invalid: tuple[object, ...] = ("legal-instruction-fictitious@1", None, True, 1, [])
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                prompt.instruction_for(value)


class LegalPrompt(unittest.TestCase):
    def setUp(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.history = tuple(HistoryEntry(**entry) for entry in fixture["history"])
        self.matter_headings: list[tuple[str | None, str, str]] = fixture["matter_headings"]
        self.hits = tuple(EvidenceHit(**hit) for hit in fixture["hits"])
        self.question: str = fixture["question"]
        self.name_only: str = fixture["name_only"]
        self.recorded: list[dict[str, str]] = fixture["messages"]
        self.stated_scope = fixture["stated_scope"]
        self.carried_cases = fixture["carried_cases"]
        provenance = fixture["provenance"]
        self.provenance = PromptProvenance(
            lockfiles=tuple(provenance["lockfiles"]),
            plan_mode=provenance["plan_mode"],
            filter_lines=tuple(provenance["filter_lines"]),
            out_of_corpus_objects=tuple(OutOfCorpusObject(**obj) for obj in provenance["out_of_corpus_objects"]),
            out_of_corpus_courts=tuple(OutOfCorpusCourt(**court) for court in provenance["out_of_corpus_courts"]),
        )

    def user_content(self, hits: Sequence[EvidenceHit], provenance: PromptProvenance) -> str:
        return legal_messages(
            self.question, hits, provenance, version=RELEASE, support_level="ok")[-1]["content"]

    def test_recorded_messages_keep_history_and_evidence_in_order(self) -> None:
        user, answer, follow_up = self.history
        findings = fixture_findings(answer.text)
        earlier = prior_turn_messages(self.history, {1: findings})
        built = legal_messages(
            self.question, self.hits, self.provenance, version=RELEASE, support_level="ok", prior_messages=earlier,
        )
        self.assertEqual(built, self.recorded)
        self.assertEqual(built[0], {"role": "system", "content": legal_system("ok", version=RELEASE)})
        self.assertEqual(built[1:-1], [
            {"role": "user", "content": user.text},
            {"role": "assistant", "content": self.name_only},
            {"role": "user", "content": follow_up.text},
        ])
        self.assertNotIn(answer.text[findings[0].start:findings[0].end], built[2]["content"])
        self.assertEqual(built[-1]["role"], "user")
        evidence, provenance, question = built[-1]["content"].rsplit("\n\n", 2)
        heading, *passages = evidence.split("\n\n")
        self.assertEqual(heading, "Evidence")
        for hit, passage in zip(self.hits, passages, strict=True):
            header, text = passage.split("\n", 1)
            tag = f"[SRC:{hit.number}] "
            self.assertTrue(header.startswith(f"{tag}{hit.case_name}"))
            name, tier, section, *treatment = header.removeprefix(tag).split(" | ")
            self.assertEqual(attribution_heading(hit, version=RELEASE), " | ".join((name, tier, section)))
            self.assertEqual((tier, section), (TIER_LABELS[hit.authority_tier], SECTION_LABELS[hit.section_type]))
            self.assertEqual(treatment, (
                [f"Treatment signal: {hit.risk_state} {hit.risk_parenthetical}"] if hit.risk_state is not None else []
            ))
            self.assertEqual(text, hit.text)
        provenance_lines = provenance.splitlines()
        self.assertEqual(provenance_lines[0], "Retrieval provenance")
        self.assertIn(", ".join(self.provenance.lockfiles), provenance_lines[1])
        self.assertIn("The question was searched as written.", provenance_lines[2])
        self.assertEqual(question, f"Question\n{self.question}")

    def test_consecutive_user_messages_keep_their_order_before_evidence(self) -> None:
        earlier = prior_turn_messages((self.history[0], self.history[-1]), {})
        built = legal_messages(
            self.question, self.hits, self.provenance, version=RELEASE, support_level="ok", prior_messages=earlier,
        )
        self.assertEqual(built, [self.recorded[0], self.recorded[1], self.recorded[-2], self.recorded[-1]])

    def test_carried_cases_add_the_mark_after_treatment_and_the_recorded_line(self) -> None:
        old_evidence, old_provenance, question = self.recorded[-1]["content"].rsplit("\n\n", 2)
        title, *passages = old_evidence.split("\n\n")
        for name, case in self.carried_cases.items():
            with self.subTest(name=name):
                numbers = tuple(case["numbers"])
                hits = tuple(replace(
                    hit, carried=hit.number in numbers,
                    risk_state=None if hit.number in case["without_treatment"] else hit.risk_state,
                    risk_parenthetical=None if hit.number in case["without_treatment"] else hit.risk_parenthetical,
                ) for hit in self.hits)
                expected = [title]
                for hit, passage in zip(hits, passages, strict=True):
                    heading, text = passage.split("\n", 1)
                    if hit.number in case["without_treatment"]:
                        heading = heading.split(" | Treatment signal:", 1)[0]
                    if hit.carried:
                        heading += " | Cited earlier in this conversation"
                    expected.append(f"{heading}\n{text}")
                    self.assertEqual(
                        attribution_heading(hit, version=RELEASE),
                        attribution_heading(self.hits[hit.number - 1], version=RELEASE),
                    )
                provenance = replace(self.provenance, carried_numbers=numbers)
                self.assertEqual(self.user_content(hits, provenance), "\n\n".join((
                    "\n\n".join(expected), old_provenance + "\n" + case["line"], question,
                )))

    def test_cited_case_mark_and_lines_precede_the_carry(self) -> None:
        evidence, provenance, question = self.recorded[-1]["content"].rsplit("\n\n", 2)
        title, *passages = evidence.split("\n\n")
        for numbers, line in (
            ((1,), "Passage 1 is from a case cited earlier in this conversation, found by searching that case for "
                   "this question. Use it only where the question concerns it."),
            ((1, 2), "Passages 1 to 2 are from cases cited earlier in this conversation, found by searching those cases "
                     "for this question. Use them only where the question concerns them."),
        ):
            with self.subTest(numbers=numbers):
                carried = len(numbers) + 1
                hits = tuple(replace(hit, cited_case=hit.number in numbers, carried=hit.number == carried) for hit in self.hits)
                expected = [title]
                for hit, passage in zip(hits, passages, strict=True):
                    heading, text = passage.split("\n", 1)
                    if hit.cited_case:
                        heading += " | From a case cited earlier in this conversation"
                    if hit.carried:
                        heading += " | Cited earlier in this conversation"
                    expected.append(f"{heading}\n{text}")
                carried_line = (f"Passage {carried} was cited earlier in this conversation and is not among those "
                                "selected for this question. Use it only where the question concerns it.")
                self.assertEqual(self.user_content(hits, replace(
                    self.provenance, cited_case_numbers=numbers, carried_numbers=(carried,),
                )), "\n\n".join(("\n\n".join(expected), "\n".join((provenance, line, carried_line)), question)))

    def test_stated_scope_adds_only_the_recorded_filter_line(self) -> None:
        scope = self.stated_scope
        named = scope["named_courts"]
        filter_line = stated_scope_line(named, scope["searched_courts"], version=RELEASE)
        earlier = prior_turn_messages(self.history, {1: fixture_findings(self.history[1].text)})
        for lines, expected in (
            ((), self.recorded),
            ((filter_line,), [*self.recorded[:-1], scope["last_message"]]),
        ):
            with self.subTest(scoped=bool(lines)):
                built = legal_messages(
                    self.question, self.hits, replace(self.provenance, filter_lines=lines),
                    version=RELEASE, support_level="ok", prior_messages=earlier,
                )
                self.assertEqual(built, expected)
        self.assertEqual(
            stated_scope_line(named, (), version=RELEASE),
            f"The courts named in the question were {', '.join(named)}. No named court is in GIDEON's corpus.",
        )

    def test_form_request_is_the_last_block_of_the_same_user_message(self) -> None:
        earlier = prior_turn_messages(self.history, {1: fixture_findings(self.history[1].text)})
        words = "Fictitious shorter version.\nKeep the fictitious headings."
        messages = legal_messages(
            self.question, self.hits, self.provenance, version=RELEASE, support_level="ok", prior_messages=earlier,
            form_request=words,
        )
        last = self.recorded[-1]
        self.assertEqual(messages, [*self.recorded[:-1], {**last, "content": last["content"] + "\n\n" + words}])
        repaired = repair_messages(messages, "Fictitious draft.", (), version=RELEASE)
        self.assertEqual(repaired[:-2], messages)
        self.assertEqual(sum(message["content"].count(words) for message in repaired), 1)

    def test_recorded_repair_messages_keep_name_only_history_and_raw_tags(self) -> None:
        fixture = json.loads(FIXTURE.with_name("repair-prompt.json").read_text(encoding="utf-8"))
        earlier = prior_turn_messages(self.history, {1: fixture_findings(self.history[1].text)})
        attempt = legal_messages(
            self.question, self.hits, self.provenance, version=RELEASE, support_level="ok", prior_messages=earlier,
        )
        for name, case in (("tags and user facts", fixture), ("quotations", fixture["quotations"]), ("details", fixture["details"])):
            with self.subTest(case=name):
                spans: dict[str, str] = case.get("spans", {})
                hits = []
                for evidence in self.hits:
                    chunk_id, doc_id = f"fixture-chunk-{evidence.number}", f"fixture-doc-{evidence.number}"
                    text = spans.get(str(evidence.number))
                    span = None if text is None else CanonicalSpan(chunk_id, doc_id, 0, len(text), text)
                    hits.append(replace(fictitious_hit(), number=evidence.number, chunk_id=chunk_id, doc_id=doc_id, span=span))
                answer: str = case["answer"]
                reader = TagReader(hits)
                hold = ParagraphHold[object](hits, PARAGRAPH_CONFIG, **citation_inputs(
                    messages=(self.question, *(entry.text for entry in self.history if entry.role == USER_ROLE)),
                    hits=tuple((hit, ()) for hit in hits),
                ))
                hold.feed(reader.feed(answer) + reader.finish())
                hold.finish()

                self.assertEqual(
                    repair_messages(attempt, answer, hold.held_sentences, version=RELEASE),
                    self.recorded + case["added_messages"],
                )
                if case is fixture:
                    self.assertCountEqual(
                        [failure.reason for held in hold.held_sentences for failure in held.failures.get("user_fact", ())],
                        get_args(DetailType),
                    )
                    self.assertEqual(
                        [(held.sentence.text, failure.reason) for held in hold.held_sentences
                         for failure in held.failures.get("details", ())],
                        [(answer.splitlines()[-1], "number")],
                    )
                elif name == "details":
                    self.assertCountEqual(case["reasons"], get_args(FigureType))
                    self.assertEqual([failure.reason for held in hold.held_sentences for failure in held.failures["details"]],
                                     case["reasons"])
        self.assertEqual(attempt, self.recorded)

    def test_recorded_repair_messages_cover_the_reason_vocabularies(self) -> None:
        fixture = json.loads(FIXTURE.with_name("repair-prompt.json").read_text(encoding="utf-8"))
        for name, check, vocabulary in (
            ("free_citations", "free_citation", freeform.FreeCitationReason),
            ("nested_citations", "nested_citation", freeform.NestedCitationReason),
            ("web_links", "web_link", links.LinkReason),
        ):
            with self.subTest(check=check):
                record = fixture[name]
                self.assertCountEqual(record["reasons"], get_args(vocabulary))
                reader = TagReader((fictitious_hit(),))
                lines = zip(record["answer"].splitlines(), record["reasons"], strict=True)
                held = tuple(
                    CheckedSentence(
                        Sentence(Position(1, position), reader.feed(text) + reader.finish()),
                        {check: (CheckFailure(reason, ()),)},
                        "source_claim" if "[SRC:" in text else "analysis", (), "repair", False, False, None,
                        reading=freeform.SentenceReading(),
                    )
                    for position, (text, reason) in enumerate(lines, 1)
                )

                self.assertEqual(
                    repair_messages(self.recorded, record["answer"], held, version=RELEASE),
                    self.recorded + record["added_messages"],
                )

    def test_every_check_reason_has_a_repair_line(self) -> None:
        # A held sentence carries every check's failures into the repair, a removing check's included.
        sentence = Sentence(Position(1, 1), (TextPiece("Fictitious lantern sentence."),))
        for check in CHECKS:
            for reason in check.reasons:
                with self.subTest(check=check.id, reason=reason):
                    held = CheckedSentence(
                        sentence, {check.id: (CheckFailure(reason, ()),)}, "analysis", (),
                        "repair", False, False, None, reading=freeform.SentenceReading(),
                    )
                    self.assertEqual(
                        len(repair_messages(self.recorded, sentence.text, (held,), version=RELEASE)),
                        len(self.recorded) + 2,
                    )

    def test_unsupported_repair_reason_raises_without_model_text(self) -> None:
        sentinel = "Fictitious private repair detail"
        sentence = Sentence(Position(1, 1), (TextPiece(sentinel),))
        for check, reason in ((CHECKS[0].id, sentinel), (sentinel, "malformed")):
            held = CheckedSentence(
                sentence, {check: (CheckFailure(reason, ()),)}, "source_claim", (),
                "repair", False, False, None, reading=freeform.SentenceReading(),
            )
            with self.subTest(check=check, reason=reason):
                with self.assertRaisesRegex(ValueError, "unsupported repair reason at entry 1") as refused:
                    repair_messages(self.recorded, sentinel, (held,), version=RELEASE)
                self.assertNotIn(sentinel, str(refused.exception))

    def test_cannot_tell_paragraph_reaches_only_the_candidate_system_message(self) -> None:
        for level in ("ok", "thin"):
            with self.subTest(level=level):
                candidate = legal_system(level, version=prompt.LEGAL_INSTRUCTION_CANNOT_TELL_2)
                self.assertIn(prompt.CANNOT_TELL_INSTRUCTION, candidate)
                self.assertNotIn(prompt.CANNOT_TELL_INSTRUCTION, legal_system(level, version=LEGAL_INSTRUCTION_3))

    def test_answer_first_reaches_only_the_candidate_system_and_repair_messages(self) -> None:
        candidate = prompt.LEGAL_INSTRUCTION_ANSWER_FIRST_1
        for level in ("ok", "thin"):
            with self.subTest(level=level):
                messages = legal_messages(
                    self.question, self.hits, self.provenance, version=candidate, support_level=level,
                )
                self.assertIn(prompt.ANSWER_FIRST_INSTRUCTION, messages[0]["content"])
                repaired = repair_messages(messages, "Fictitious draft.", (), version=candidate)
                self.assertEqual(repaired[0], messages[0])
                for version in (RELEASE, LEGAL_INSTRUCTION_3):
                    self.assertNotIn(prompt.ANSWER_FIRST_INSTRUCTION, legal_system(level, version=version))

    def test_thin_instruction_follows_the_common_system_prefix(self) -> None:
        common = self.recorded[0]["content"]
        self.assertEqual(legal_system("ok", version=RELEASE), common)
        self.assertEqual(legal_system("thin", version=RELEASE), f"{common}\n\n{THIN_SUPPORT}")
        with self.assertRaisesRegex(ValueError, "support level"):
            legal_system("none", version=RELEASE)

    def test_matter_headings_show_only_the_name_tier_and_known_upload_section(self) -> None:
        self.assertEqual(RELEASE.upload_section_labels.keys(), UPLOAD_SECTION_TYPES)
        with fictitious_instruction() as version:
            for section, label in version.upload_section_labels.items():
                hit = replace(self.hits[0], case_name=None, authority_tier="matter", section_type=section)
                expected = f"{version.tier_labels['matter']} | {label}"
                self.assertEqual(attribution_heading(hit, version=version), expected)
        for name, section, expected in self.matter_headings:
            with self.subTest(name=name, section=section):
                hit = EvidenceHit(1, name, None, None, "matter", section, "Fictitious passage.")
                self.assertEqual(attribution_heading(hit, version=RELEASE), expected)
                self.assertEqual(self.user_content((hit,), self.provenance).splitlines()[2], f"[SRC:1] {expected}")
                if name:
                    self.assertNotIn(name, repr(hit))
        with self.assertRaisesRegex(ValueError, "unsupported section type"):
            attribution_heading(replace(self.hits[0], authority_tier="matter", section_type="majority"), version=RELEASE)

    def test_every_worker_section_and_authority_tier_has_a_heading_label(self) -> None:
        self.assertEqual(SECTION_LABELS.keys(), set(SECTION_TYPES))
        self.assertEqual(TIER_LABELS.keys(), set(AUTHORITY_TIERS))
        base = self.hits[0]
        for section in SECTION_TYPES:
            with self.subTest(section=section):
                hit = replace(base, section_type=section)
                header = self.user_content((hit,), self.provenance).splitlines()[2]
                self.assertTrue(header.endswith(f" | {SECTION_LABELS[section]}"))
        for tier in AUTHORITY_TIERS:
            with self.subTest(tier=tier):
                hit = replace(base, authority_tier=cast(AuthorityTier, tier),
                              section_type="heading" if tier == "matter" else base.section_type)
                header = self.user_content((hit,), self.provenance).splitlines()[2]
                self.assertIn(f" | {TIER_LABELS[tier]} | ", header)

    def test_name_only_heading_and_optional_metadata_leave_passage_text_whole(self) -> None:
        text = "Fictitious Harbor Caption, 777 F.3d 901, No. 99-901\nA passage can contain [SRC:99]."
        base = replace(self.hits[0], text=text)
        for name, court, year, heading_name in (
            (base.case_name, base.court, base.year, f"{base.case_name} ({base.court} {base.year})"),
            (base.case_name, base.court, None, f"{base.case_name} ({base.court})"),
            (base.case_name, None, base.year, f"{base.case_name} ({base.year})"),
            (None, None, None, "Case name unavailable"),
        ):
            with self.subTest(name=name, court=court, year=year):
                hit = replace(base, case_name=name, court=court, year=year)
                content = self.user_content((hit,), self.provenance)
                header, body = content.split("\n\n")[1].split("\n", 1)
                self.assertEqual(
                    header, f"[SRC:{hit.number}] {heading_name} | {TIER_LABELS[hit.authority_tier]} | "
                    f"{SECTION_LABELS[hit.section_type]}",
                )
                self.assertNotIn("Fictitious Harbor Caption", header)
                self.assertNotIn("777 F.3d 901", header)
                self.assertNotIn("No. 99-901", header)
                self.assertEqual(body, text)

    def test_attribution_heading_refuses_unknown_tier_and_section(self) -> None:
        hit = self.hits[0]
        with self.assertRaisesRegex(ValueError, f"unsupported authority tier at evidence position {hit.number}"):
            attribution_heading(replace(hit, authority_tier=cast(AuthorityTier, "fictitious-tier")), version=RELEASE)
        with self.assertRaisesRegex(ValueError, f"unsupported section type at evidence position {hit.number}"):
            attribution_heading(replace(hit, section_type="fictitious-section"), version=RELEASE)

    def test_provenance_stands_with_empty_evidence_and_no_missing_objects(self) -> None:
        filters = ("Scope includes the fictitious harbor courts.", "The district court filter was applied.")
        provenance = replace(
            self.provenance, filter_lines=filters, out_of_corpus_objects=(), out_of_corpus_courts=(),
        )
        built = legal_messages(self.question, (), provenance, version=RELEASE, support_level="ok")
        self.assertEqual([message["role"] for message in built], ["system", "user"])
        block, question = built[-1]["content"].split("\n\n")
        title, scope, plan_mode, *filter_lines = block.splitlines()
        self.assertEqual(title, "Retrieval provenance")
        self.assertIn(", ".join(provenance.lockfiles), scope)
        self.assertIn("mode was off", plan_mode)
        self.assertEqual(tuple(filter_lines), filters)
        self.assertEqual(question, f"Question\n{self.question}")

    def test_each_plan_mode_reports_how_the_question_was_searched(self) -> None:
        _, recorded_provenance, _ = self.recorded[-1]["content"].rsplit("\n\n", 2)
        recorded_line = recorded_provenance.splitlines()[2]
        lines = {
            mode: self.user_content((), replace(self.provenance, plan_mode=mode)).splitlines()[2]
            for mode in ("off", "on", "fallback")
        }
        self.assertEqual(lines[self.provenance.plan_mode], recorded_line)
        self.assertEqual(len(set(lines.values())), len(lines))
        for mode in ("off", "fallback"):
            with self.subTest(mode=mode):
                self.assertTrue(lines[mode].endswith(" The question was searched as written."))
        self.assertFalse(lines["on"].endswith(" The question was searched as written."))
        self.assertIn("search queries written from it", lines["on"])

    def test_object_wording_follows_type_resolution_and_citing_evidence(self) -> None:
        self.assertEqual(OBJECT_LABELS.keys(), set(OBJECT_TYPES))
        for object_type in OBJECT_TYPES:
            for resolved, phrase in (
                ("unresolved", "is not in GIDEON's corpus"),
                ("unresolved_in_scope", "was not found in the courts searched"),
            ):
                for cites in (True, False):
                    with self.subTest(object_type=object_type, resolved=resolved, cites=cites):
                        entry = OutOfCorpusObject(0, object_type, resolved, cites)
                        provenance = replace(self.provenance, out_of_corpus_objects=(entry,), out_of_corpus_courts=())
                        block, _ = self.user_content((), provenance).split("\n\n")
                        line = block.splitlines()[-1]
                        self.assertTrue(line.startswith(f"The {OBJECT_LABELS[object_type]}"))
                        self.assertIn(f"object {entry.index + 1}", line)
                        self.assertIn(phrase, line)
                        self.assertEqual("GIDEON's corpus" in line, resolved == "unresolved")
                        self.assertEqual("passage in the evidence cites it" in line, cites)

    def test_named_court_follows_object_lines_and_uses_its_display_name(self) -> None:
        court, = self.provenance.out_of_corpus_courts
        filter_line = "The fictitious named courts were searched."
        provenance = replace(self.provenance, filter_lines=(filter_line,))
        _, block, _ = self.user_content(self.hits, provenance).rsplit("\n\n", 2)
        lines = block.splitlines()
        self.assertEqual(lines[3], filter_line)
        for line, entry in zip(lines[4:-1], provenance.out_of_corpus_objects, strict=True):
            self.assertIn(f"object {entry.index + 1}", line)
        self.assertEqual(lines[-1], f"The court you named, {court.name}, is outside GIDEON's corpus.")
        self.assertNotIn(court.court_id, lines[-1])
        self.assertNotIn("777 U.S. 901", block)
        self.assertNotIn("§ 79-42-900", block)

    def test_unsearched_and_unseated_reference_lines_follow_out_of_corpus_lines(self) -> None:
        provenance = replace(
            self.provenance,
            unsearched_objects=(ObjectReference(6, "statute"), ObjectReference(9, "court_rule")),
            unseated_objects=(ObjectReference(1, "case_cite"),),
        )
        _, original, _ = self.user_content(self.hits, self.provenance).rsplit("\n\n", 2)
        _, rendered, _ = self.user_content(self.hits, provenance).rsplit("\n\n", 2)
        self.assertEqual(rendered.splitlines(), [
            *original.splitlines(),
            "The statute identified as object 7 in the question was not searched for by name, "
            "because the question names more references than Legal searches for by name.",
            "The court rule identified as object 10 in the question was not searched for by name, "
            "because the question names more references than Legal searches for by name.",
            "Passages were found for the case citation identified as object 2 in the question, but none fit in the evidence.",
        ])

    def test_invalid_inputs_raise_without_prompt_text(self) -> None:
        sentinel = "Fictitious private prompt text"
        case_name = "Fictitious Moonbell v. Cobalt Harbor"
        treatment = "(overruled — see Fictitious Sandbar, 1st Cir. 2098)"
        hit = replace(self.hits[0], case_name=case_name, text=sentinel, risk_state="negative", risk_parenthetical=treatment)
        self.assertNotIn(case_name, repr(hit))
        self.assertNotIn(sentinel, repr(hit))
        self.assertNotIn(treatment, repr(hit))
        entry = self.provenance.out_of_corpus_objects[0]
        for hits, provenance, error in (
            ((replace(hit, authority_tier=cast(AuthorityTier, sentinel)),), self.provenance, "authority tier"),
            ((replace(hit, section_type=sentinel),), self.provenance, "section type"),
            ((replace(hit, number=2),), self.provenance, "evidence number"),
            ((), replace(self.provenance, plan_mode=sentinel), "plan mode"),
            ((), replace(self.provenance, out_of_corpus_objects=(replace(entry, object_type=sentinel),)), "object type"),
            ((), replace(self.provenance, out_of_corpus_objects=(replace(entry, resolved=sentinel),)), "resolved word"),
            ((), replace(self.provenance, unsearched_objects=(ObjectReference(5, sentinel),)), "unsearched object type"),
            ((), replace(self.provenance, unseated_objects=(ObjectReference(1, sentinel),)), "unseated object type"),
        ):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error) as refused:
                    legal_messages(sentinel, hits, provenance, version=RELEASE, support_level="ok")
                self.assertNotIn(sentinel, str(refused.exception))

    def test_unsupported_evidence_order_is_refused(self) -> None:
        with (
            patch.object(research, "RESEARCH_CONFIG", {**research.RESEARCH_CONFIG, "evidence_order": "fixture order"}),
            self.assertRaisesRegex(ValueError, "evidence_order"),
        ):
            self.user_content(self.hits, self.provenance)
