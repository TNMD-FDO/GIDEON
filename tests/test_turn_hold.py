"""The recorded sentence rule and the Legal answer's paragraph hold."""

import json
import re
import unittest
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, TypedDict
from unittest.mock import Mock, patch

from test_turn_citation import NO_ANCHOR, fictitious_hit
from test_turn_details import (
    DETAIL_RULE_FIXTURE,
    detail_case_evidence,
    recorded_detail_readings,
)
from test_turn_freeform import _findings, _hits
from test_turn_history import finding_at
from test_turn_legs import turn_fixture

from gideon import guardrail
from gideon.api.sse import EventReassembler
from gideon.casecite.found import FoundCitation
from gideon.turn import (
    citation,
    details,
    events,
    freeform,
    hold,
    kinds,
    lean,
    links,
    notice,
    quotes,
)
from gideon.turn.answer import (
    AnswerMechanics,
    AnswerStep,
    _sentence_payloads,
    stream_state,
)
from gideon.turn.heading import HEADING_RULE
from gideon.turn.history import USER_ROLE, HistoryEntry
from gideon.turn.objects import CitationReading
from gideon.turn.prompt import LEGAL_INSTRUCTION_3, repair_messages
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    PARAPHRASE_PINCITE,
    RELEASE_UNIT,
    RESEARCH_CONFIG,
)

PARAGRAPH_CONFIG = MappingProxyType({**RESEARCH_CONFIG, RELEASE_UNIT: "paragraph"})


def open_screen(screen: Callable[[str, int], object] | None = None) -> hold.OpenScreen:
    """Judge an open form as a fixture screen does, with no range to keep together."""

    return hold.OpenScreen(
        guardrail.LAG_CHARS,
        max(guardrail.RESTATEMENT_LOOKAHEAD_CHARS, guardrail.EXCLUSION_REACH_CHARS, guardrail.EXEMPTION_REACH_CHARS),
        lambda form, judged: () if screen is None or screen(form, judged) is None else None,
    )


def paragraph_screen[T](case: unittest.TestCase, screen: Callable[[str], T]) -> Callable[[str, int], T]:
    def check(text: str, judged: int) -> T:
        case.assertEqual(judged, 0)
        return screen(text)

    return check


FIXTURE = Path(__file__).parent / "fixtures" / "turn" / "sentence-rule.json"
TREATMENT = citation.RiskSignal("negative", "pattern", "overruled", "in_part", "Fictitious Lantern v. Quay", None, None)
DEADLINE_PASSAGE = "The fictitious ledger records March 17, 2042."
TAGGED_DEADLINE = (
    "The fictitious deadline for the violet lantern entry in the imaginary harbor ledger, as published, is "
    "[SRC:1] “March 17, 2042” [SRC:1]."
)
CLEAN_DEADLINE = (
    "The fictitious deadline for the violet lantern entry in the imaginary harbor ledger, as published, is “March 17, 2042”."
)
TAGGED_DATE = TAGGED_DEADLINE.replace("deadline", "date")
CLEAN_DATE = (
    "The fictitious date for the violet lantern entry in the imaginary harbor ledger, as published, is “March 17, 2042”."
)


def composed_text(displayed: hold.Release | hold.HoldResult) -> str:
    return events.compose_inline(displayed.text, _sentence_payloads(displayed.sentences))


def expected_placement(
    offset: int, before: str, hit: citation.CitationHit, *, form: citation.CitationForm,
    pincite: citation.MentionPincite | None = None,
) -> citation.PlacedCitation:
    parts = citation.build_citation_parts(hit, short=form == "short", pincite=pincite)
    word: citation.PinciteWord = "none"
    pages = None
    if pincite is not None and citation.shown_cite(hit) is not None:
        if pincite.state == "unpinciteable":
            word = "unavailable"
        elif pincite.pages:
            pages = pincite.pages
            word = "found"
    return citation.PlacedCitation(
        offset, before, parts.whole, hit.number, form=form, bare_text=parts.bare, unpinciteable_line=parts.line,
        pages=pages, pincite=word, full_bare_text=citation.build_citation_parts(hit, pincite=pincite).bare,
    )


def empty_citation_finder(_: str) -> tuple[FoundCitation, ...]:
    """Supply the adapter's empty reading for fixtures without citation findings."""

    return ()


class _CitationInputs(TypedDict):
    citation_evidence: freeform.CitationEvidence
    finder: freeform.Finder


def citation_inputs(
    *, finder: freeform.Finder = empty_citation_finder,
    messages: Sequence[str] = (), hits: Sequence[tuple[citation.CitationHit, Sequence[freeform.CitedCase]]] = (),
) -> _CitationInputs:
    question, *prior = messages or ("",)
    user_details = kinds.read_user_details(question, (HistoryEntry(USER_ROLE, text) for text in prior))
    evidence = freeform.build_citation_evidence(((message, finder(message)) for message in messages), user_details, hits=hits)
    return {"citation_evidence": evidence, "finder": finder}


class LinkRuleRegression(unittest.TestCase):
    rule_fixtures = ("sentence-rule", "kind-rule", "quote-rule", "freeform-rule", "detail-rule", "lean-rule")

    @staticmethod
    def _strings(value: object) -> Iterator[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from LinkRuleRegression._strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from LinkRuleRegression._strings(item)

    def test_recorded_streams_and_rule_fixtures_contain_no_link_findings(self) -> None:
        from test_turn_answer import recorded_answer

        for name in self.rule_fixtures:
            for case in turn_fixture(f"{name}.json")["cases"]:
                with self.subTest(fixture=name, case=case["name"]):
                    for text in self._strings(case):
                        self.assertEqual(tuple(links.read_links(text)), ())
        for path in sorted(FIXTURE.parent.glob("generator-*.sse")):
            with self.subTest(stream=path.name):
                # The hold receives the joined answer content; reasoning deltas stay in the stream parser.
                text, _ = recorded_answer(EventReassembler().feed(path.read_bytes()))
                self.assertEqual(tuple(links.read_links(text)), ())

    def _without_link_counts(self, report: hold.HoldReport) -> hold.HoldReport:
        self.assertEqual(report.link_rule, links.LINK_RULE)
        if any(check.id == "web_link" for check in hold.CHECKS):
            self.assertEqual(report.checks["web_link"], hold.CheckCounts(0, 0, 0))
            self.assertEqual(report.tallies["web_link"], {"read": 0, "quoted": 0, "user_held": 0, "held": 0})
        else:
            self.assertNotIn("web_link", report.checks)
            self.assertNotIn("web_link", report.tallies)
        return replace(
            report, checks={key: value for key, value in report.checks.items() if key != "web_link"},
            tallies={key: value for key, value in report.tallies.items() if key != "web_link"},
        )

    @staticmethod
    def _rule_input(name: str, case: dict[str, Any]) -> tuple[str, hold.Evidence]:
        base = fictitious_hit()
        if name == "detail-rule":
            return case["line"], detail_case_evidence(case)
        if name == "freeform-rule":
            hits = _hits(case.get("passages", {}))
            messages = tuple((message["text"], _findings(message["findings"])) for message in case["users"])
            question, *prior = [text for text, _ in messages] or [""]
            user = kinds.read_user_details(question, (HistoryEntry(USER_ROLE, text) for text in prior))
            evidence = freeform.build_citation_evidence(messages, user, hits=tuple(
                (hit, tuple(freeform.CitedCase(**record) for record in case.get("cited_cases", {}).get(str(number), ())))
                for number, hit in hits.items()
            ))
            return case["line"], hold.Evidence(hits, evidence, Mock(return_value=_findings(case["findings"])))
        if name == "kind-rule":
            hits = {number: replace(base, number=number, case_name=caption) for number, caption in enumerate(case["case_names"], 1)}
            history = tuple(HistoryEntry(**entry) for entry in case["history"])
            user = kinds.read_user_details(case["question"], history)
            texts = (case["question"], *(entry.text for entry in history if entry.role == USER_ROLE))
            messages = tuple((text, _findings(case.get("message_findings", {}).get(str(index), ())))
                             for index, text in enumerate(texts))
            evidence = freeform.build_citation_evidence(messages, user, hits=tuple((hit, ()) for hit in hits.values()))
            return "\n".join(sentence["text"] for sentence in case["sentences"]), hold.Evidence(hits, evidence, empty_citation_finder)
        if name == "lean-rule":
            draft = "".join(
                ("" if index == 0 else "\n\n" if sentence["opens_paragraph"] else "\n" if sentence["opens_line"] else "")
                + sentence["text"] for index, sentence in enumerate(case["sentences"])
            )
            return draft, hold.Evidence({}, **citation_inputs())

        # Sentence and quotation fixtures both supply canonical spans; quotation spans also have document offsets.
        hits = {}
        spans = case.get("spans", {})
        for number in (1, 2) if name == "sentence-rule" else map(int, spans):
            chunk_id = f"fixture-chunk-{number}"
            source = spans.get(str(number))
            span = None
            if source is not None:
                start, text = (0, source) if isinstance(source, str) else (source["start"], source["text"])
                span = citation.CanonicalSpan(chunk_id, base.doc_id, start, start + len(text), text)
            hits[number] = replace(base, number=number, chunk_id=chunk_id, span=span)

        def finder(text: str) -> tuple[FoundCitation, ...]:
            case_cite = case.get("case_cite")
            return (finding_at(text, case_cite, "full"),) if case_cite and case_cite in text else ()

        return case["text" if name == "sentence-rule" else "sentence"], hold.Evidence(
            hits, **citation_inputs(finder=finder, hits=tuple((hit, ()) for hit in hits.values())),
        )

    def test_rule_fixtures_leave_events_and_reports_equal_without_the_link_check(self) -> None:
        registries = (hold.CHECKS, tuple(check for check in hold.CHECKS if check.id != "web_link"))
        for name in self.rule_fixtures:
            for case in turn_fixture(f"{name}.json")["cases"]:
                for unit in ("paragraph", "sentence"):
                    with self.subTest(fixture=name, case=case["name"], unit=unit):
                        results = []
                        for registry in registries:
                            draft, evidence = self._rule_input(name, case)
                            with patch.object(hold, "CHECKS", registry):
                                reader = citation.TagReader(evidence.hits.values())
                                gate = hold.ParagraphHold[object](
                                    evidence.hits.values(), {**RESEARCH_CONFIG, RELEASE_UNIT: unit},
                                    open_screen=open_screen(), citation_evidence=evidence.citation_evidence, finder=evidence.finder,
                                )
                                released = gate.feed(reader.feed(draft)) + gate.feed(reader.finish()) + gate.finish()
                                final = gate.resolve()
                                assert final is not None
                                snapshots = tuple(
                                    (events.text(release.text, _sentence_payloads(release.sentences)), release.text,
                                     self._without_link_counts(release.report))
                                    for release in released + final.releases
                                )
                                results.append((snapshots, final.text, self._without_link_counts(final.report),
                                                AnswerStep.from_hold(final, finish_reason="stop").answer_event({})))
                        self.assertEqual(results[0], results[1])

    def test_recorded_streams_leave_events_and_reports_equal_without_the_link_check(self) -> None:
        from test_turn_answer import (
            CITATION_HIT,
            QUESTION,
            QUOTED_MARKER_STREAM,
            event_data,
        )

        passage = turn_fixture("passages-mget.json")["docs"][0]["_source"]["text"]
        quoted_hit = replace(CITATION_HIT, span=citation.CanonicalSpan(
            CITATION_HIT.chunk_id, CITATION_HIT.doc_id, 0, len(passage), passage,
        ))
        registries = (hold.CHECKS, tuple(check for check in hold.CHECKS if check.id != "web_link"))
        for path in sorted(FIXTURE.parent.glob("generator-*.sse")):
            hit = quoted_hit if path == QUOTED_MARKER_STREAM else CITATION_HIT
            payloads = EventReassembler().feed(path.read_bytes())
            for unit in ("paragraph", "sentence"):
                with self.subTest(stream=path.name, unit=unit):
                    results = []
                    for registry in registries:
                        with patch.object(hold, "CHECKS", registry):
                            mechanics = AnswerMechanics(stream_state(QUESTION, guardrail.EVAL_SOURCE), (hit,),
                                                        {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, **citation_inputs())
                            steps = [mechanics.process(payload) for payload in payloads]
                            self.assertIsNone(mechanics.failure)
                            terminal, = (step for step in steps if step.outcome != "open")
                            self.assertIsNone(terminal.pending_hold)
                            snapshots = tuple((item.event, self._without_link_counts(item.report), item.is_paragraph)
                                              for step in steps for item in step.events)
                            released = "".join(event_data(item, "text")["text"] for step in steps for item in step.events)
                            report = None if terminal.report is None else self._without_link_counts(terminal.report)
                            results.append((snapshots, released, terminal.answer_event({}), terminal.outcome, terminal.finish_reason, report))
                    self.assertEqual(results[0], results[1])

    def test_link_tally_counts_each_finding_per_sentence_and_uses_quotation_precedence(self) -> None:
        quoted = "https://lantern.invalid/record"
        user = "https://harbor.invalid/record"
        held = "https://quay.invalid/record"
        passage = f"Read {quoted}"
        question = f"I typed {quoted} and {user}."
        base = fictitious_hit()
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        inputs = citation_inputs(messages=(question,), hits=((hit, ()),))
        draft = f"The ledger says “{passage}” [SRC:1] and points to {user}, {held}, {held} and [record](/record).\nRead {user}."
        reader = citation.TagReader((hit,))
        pieces = reader.feed(draft) + reader.finish()
        first, second = hold._classify_rewrite(pieces, hold.Evidence({hit.number: hit}, **inputs), False)
        self.assertEqual(first.tallies["web_link"], {"read": 5, "quoted": 1, "user_held": 1, "held": 3})
        self.assertEqual(second.tallies["web_link"], {"read": 1, "user_held": 1})
        self.assertEqual(first.failures["web_link"], (hold.CheckFailure("address", ()), hold.CheckFailure("construct", ())))
        gate = hold.ParagraphHold[object]((hit,), PARAGRAPH_CONFIG, **inputs)
        gate.feed(pieces)
        gate.finish()
        final = gate.resolve()
        assert final is not None
        self.assertEqual(final.report.tallies["web_link"], {"read": 6, "quoted": 1, "user_held": 2, "held": 3})
        self.assertEqual(final.report.link_rule, links.LINK_RULE)
        self.assertEqual(final.report.checks["web_link"], hold.CheckCounts(1, 0, 1))


class SentenceRule(unittest.TestCase):
    def test_open_headings_have_no_settled_cut(self) -> None:
        for case in turn_fixture("heading-rule.json")["cases"]:
            if case["can_close"]:
                with self.subTest(case=case["name"]):
                    atoms: list[hold._Atom] = list(case["open_text"])
                    self.assertEqual(hold._settled_cut(atoms, len(atoms), closed=False), ())

    def test_recorded_sentences_whole_and_at_every_split(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(hold.SENTENCE_RULE, fixture["version"])
        first_hit = fictitious_hit()
        base_hits = (first_hit, replace(first_hit, number=2, chunk_id="fictitious-beacon"))
        checked: list[tuple[hold.Position, str]] = []

        def finder(text: str) -> tuple[FoundCitation, ...]:
            return (finding_at(text, case_cite, "full"),) if case_cite and case_cite in text else ()

        def record(
            sentence: hold.Sentence, evidence: hold.Evidence, classification: kinds.Classification,
            reading: freeform.SentenceReading,
        ) -> tuple[hold.CheckFailure, ...]:
            self.assertEqual(tuple(evidence.hits.values()), hits)
            checked.append((sentence.position, sentence.text.strip()))
            return ()

        def check_parts(parts: Iterable[str]) -> None:
            checked.clear()
            reader = citation.TagReader(hits)
            paragraph_hold = hold.ParagraphHold[object](
                hits, PARAGRAPH_CONFIG, **citation_inputs(finder=finder, hits=tuple((hit, ()) for hit in hits)),
            )
            for part in parts:
                paragraph_hold.feed(reader.feed(part))
            paragraph_hold.feed(reader.finish())
            paragraph_hold.finish()
            self.assertEqual(checked, expected)
            self.assertEqual(paragraph_hold.report.checks["details"].held, 0)

        with patch.object(hold, "CHECKS", (*hold.CHECKS, hold.Check("fictitious_capture", record, "repair"))):
            for case in fixture["cases"]:
                text = case["text"]
                case_cite: str | None = case.get("case_cite")
                spans: dict[str, str] = case.get("spans", {})
                hits = tuple(
                    replace(hit, span=citation.CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(span), span))
                    if (span := spans.get(str(hit.number))) is not None else hit
                    for hit in base_hits
                )
                expected = [
                    (hold.Position(paragraph, sentence), expected_text)
                    for paragraph, sentences in enumerate(case["paragraphs"], 1)
                    for sentence, expected_text in enumerate(sentences, 1)
                ]
                with patch.object(freeform, "READ_CHAR_LIMIT", case.get("read_char_limit", freeform.READ_CHAR_LIMIT)):
                    for split in range(len(text) + 1):
                        with self.subTest(case=case["name"], split=split):
                            check_parts((text[:split], text[split:]))
                    with self.subTest(case=case["name"], split="every character"):
                        check_parts(text)

    def test_joined_and_replayed_cases_match_at_every_split_under_both_units(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        base = fictitious_hit()

        def drive(parts: Iterable[str], unit: str, hits: tuple[citation.CitationHit, ...], draft: str) -> tuple[hold.HoldResult, str, str]:
            reader = citation.TagReader(hits)
            gate = hold.ParagraphHold[object](
                hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=hold.OpenScreen(0, 0, lambda *_: ()),
                **citation_inputs(hits=tuple((hit, ()) for hit in hits)),
            )
            releases = tuple(release for part in parts for release in gate.feed(reader.feed(part)))
            releases += gate.finish(reader.finish())
            self.assertEqual(gate.model_text(), draft)
            final = gate.resolve()
            assert final is not None
            normalized = replace(final, report=replace(final.report, release_unit="paragraph"), releases=())
            delivered = releases + final.releases
            return normalized, "".join(release.text for release in delivered), "".join(map(composed_text, delivered))

        for case in fixture["cases"]:
            if "joined" not in case:
                continue
            draft = case["text"]
            hits = tuple(
                replace(
                    base, number=int(number), chunk_id=f"fixture-chunk-{number}", doc_id=f"fixture-document-{number}",
                    span=citation.CanonicalSpan(f"fixture-chunk-{number}", f"fixture-document-{number}", 0, len(text), text),
                )
                for number, text in case["spans"].items()
            )

            with patch.object(freeform, "READ_CHAR_LIMIT", case.get("read_char_limit", freeform.READ_CHAR_LIMIT)):
                expected = drive((draft,), "paragraph", hits, draft)
                for split in (*range(len(draft) + 1), "every character"):
                    parts = (draft[:split], draft[split:]) if isinstance(split, int) else tuple(draft)
                    for unit in ("paragraph", "sentence"):
                        with self.subTest(case=case["name"], split=split, unit=unit):
                            self.assertEqual(drive(parts, unit, hits, draft), expected)

    def test_replay_of_many_untagged_openings_yields_each_line_in_order(self) -> None:
        physical = ['"Amber glows.\n'] * 400 + ["Ferry waits [SRC:1].\n"]
        reader = citation.TagReader((fictitious_hit(),))
        lines = hold._LineReader()
        finished = tuple(
            "".join(piece.text for piece in hold._pieces(atoms))
            for atoms in lines.feed(reader.feed("".join(physical)) + reader.finish(), finish=True)
        )
        self.assertEqual(finished, tuple(physical))
        self.assertEqual(lines.atoms, [])


class HeadingHold(unittest.TestCase):
    def finish_at_split(
        self, draft: str, split: int, config: Mapping[str, object],
        *, hits: tuple[citation.CitationHit, ...] | None = None, finder: freeform.Finder = empty_citation_finder,
        messages: Sequence[str] = (),
    ) -> tuple[hold.ParagraphHold[object], tuple[hold.Release, ...]]:
        hits = hits if hits is not None else (fictitious_hit(),)
        reader = citation.TagReader(hits)
        gate = hold.ParagraphHold[object](
            hits, config, open_screen=hold.OpenScreen(0, 0, lambda *_: ()),
            **citation_inputs(finder=finder, messages=messages, hits=tuple((hit, ()) for hit in hits)),
        )
        releases = gate.feed(reader.feed(draft[:split])) + gate.feed(reader.feed(draft[split:]))
        return gate, releases + gate.finish(reader.finish())

    def test_plain_heading_states_at_every_stream_split(self) -> None:
        first = "The fictitious harbor opened."
        first_tagged = first[:-1] + " [SRC:1]."
        body = "The fictitious lantern glows."
        body_tagged = body[:-1] + " [SRC:1]."
        prefix = first_tagged + "\n\n"
        shown_prefix = first + "\n\n"
        unsupported = "The fictitious keeper waited 729 years."
        bold_sentence = "**The fictitious ferry waits.**"
        headings_only = "## Lantern\n\n**Harbor**\n"
        cases = (
            ("**Lantern**\n" + body_tagged + "\n", "**Lantern**\n" + body + "\n", "**Lantern**"),
            ("\n \t**2. Consent**\n\n" + body_tagged + "\n",
             "\n \t**2. Consent**\n\n" + body + "\n", "**2. Consent**"),
            (prefix + "**Lantern**\n" + body_tagged + " The ferry waits.",
             shown_prefix + "**Lantern**\n" + body + " The ferry waits.", "**Lantern**"),
            (prefix + "## 2. Consent\n**Lantern**\n" + body_tagged + "\n",
             shown_prefix + "## 2. Consent\n**Lantern**\n" + body + "\n", "## 2. Consent"),
            (prefix + "**Unused**\n\n" + unsupported + "\n\n## Lantern\n" + body_tagged + "\n",
             shown_prefix + notice.REMOVAL_NOTICE + "\n\n## Lantern\n" + body + "\n", "## Lantern"),
            (prefix + "## Unused\n\n", shown_prefix, None),
            (prefix + bold_sentence + "\n", shown_prefix + bold_sentence + "\n", None),
            (headings_only, headings_only, None),
        )
        hit = fictitious_hit()
        for draft, expected, heading in cases:
            for unit in ("paragraph", "sentence"):
                for split in (*range(len(draft) + 1), "every character"):
                    with self.subTest(draft=draft, unit=unit, split=split):
                        reader = citation.TagReader((hit,))
                        gate = hold.ParagraphHold[object](
                            (hit,), {**RESEARCH_CONFIG, RELEASE_UNIT: unit},
                            open_screen=hold.OpenScreen(0, 0, lambda *_: ()),
                            **citation_inputs(hits=((hit, ()),)),
                        )
                        parts = (draft[:split], draft[split:]) if isinstance(split, int) else tuple(draft)
                        released = ""
                        for part in parts:
                            released += "".join(release.text for release in gate.feed(reader.feed(part)))
                            self.assertTrue(expected.startswith(released))
                            if heading is not None and heading in released:
                                self.assertIn(body, released)
                        released += "".join(release.text for release in gate.finish(reader.finish()))
                        self.assertEqual(gate.held_sentences, ())
                        self.assertEqual(gate.model_text(), draft)
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, expected)
                        self.assertEqual(released + "".join(release.text for release in final.releases), expected)
                        self.assertEqual(final.report.paragraphs_released, len(expected.strip().split("\n\n")))
                        if bold_sentence in draft:
                            self.assertIn(bold_sentence, final.text)

    def test_heading_and_first_shown_sentence_share_each_release_at_every_split_and_lag(self) -> None:
        heading = "## Lantern"
        body = "Amber glows."
        draft = f"Fictitious ferry left [SRC:1].\n{heading}\n\nAmber glows [SRC:1]. More text.\n"
        expected = draft.replace(" [SRC:1]", "")
        hit = fictitious_hit()
        for unit in ("paragraph", "sentence"):
            for lag in range(len(draft) + 1) if unit == "sentence" else (0,):
                for split in range(len(draft) + 1):
                    with self.subTest(unit=unit, lag=lag, split=split):
                        reader = citation.TagReader((hit,))
                        gate = hold.ParagraphHold[object](
                            (hit,), {**RESEARCH_CONFIG, RELEASE_UNIT: unit},
                            open_screen=hold.OpenScreen(lag, 0, lambda *_: ()),
                            **citation_inputs(hits=((hit, ()),)),
                        )
                        releases: list[hold.Release] = []
                        received = 0
                        for typed in (draft[:split], draft):
                            end = max(0, len(typed) - lag)
                            releases.extend(gate.feed(reader.feed(typed[received:end]), ahead=reader.look_ahead(typed[end:])))
                            received = end
                        releases.extend(gate.finish(reader.feed(draft[received:]) + reader.finish()))
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, expected)
                        self.assertEqual("".join(release.text for release in releases), expected)
                        for release in releases:
                            self.assertEqual(heading in release.text, body in release.text)

    def test_deferred_heading_resolution_and_trip_at_every_split(self) -> None:
        opening = "Fictitious ferry left [SRC:1].\n\n"
        dropped_heading = "## Unused\n\n"
        removed_sentence = "The fictitious keeper waited 729 years.\n\n"
        later = "## Harbor\nFictitious harbor opened [SRC:1].\n\n"
        pending = "Fictitious record [SRC:9].\n\n"
        rewrite = "Fictitious record confirmed [SRC:1]."
        clean_rewrite = rewrite.replace(" [SRC:1]", "")
        hit = fictitious_hit()
        for prefix, heading, tail, fails in (
            (opening + dropped_heading + removed_sentence, "## Lantern\n\n", later, False),
            ("", "## Lantern\n\n", "", False),
            (opening, "## 729 days\n\n", later, True),
        ):
            draft = prefix + heading + pending + tail
            clean_prefix, clean_tail = (text.replace(" [SRC:1]", "") for text in (prefix, tail))
            candidate_prefix = clean_prefix.replace(dropped_heading, "")
            clean_prefix = candidate_prefix.replace(removed_sentence, notice.REMOVAL_NOTICE + "\n\n")
            for keep in (True, False):
                baseline: dict[int, hold.HoldResult] = {}
                for unit in ("paragraph", "sentence"):
                    for split in range(len(draft) + 1):
                        with self.subTest(heading=heading, latched=bool(prefix), keep=keep, unit=unit, split=split):
                            screened: list[str] = []

                            def screen(text: str, _: int, *, forms: list[str] = screened) -> None:
                                forms.append(text)

                            def judge(text: str, judged: int) -> tuple[tuple[int, int], ...]:
                                screen(text, judged)
                                return ()

                            reader = citation.TagReader((hit,))
                            gate = hold.ParagraphHold[object](
                                (hit,), {**RESEARCH_CONFIG, RELEASE_UNIT: unit},
                                screen=screen, open_screen=hold.OpenScreen(0, 0, judge),
                                **citation_inputs(hits=((hit, ()),)),
                            )
                            released = ""
                            for part in (draft[:split], draft[split:], None):
                                before = len(screened)
                                arrived = gate.finish(reader.finish()) if part is None else gate.feed(reader.feed(part))
                                released += "".join(release.text for release in arrived)
                                self.assertNotIn(heading.strip(), released)
                                self.assertNotIn(dropped_heading.strip(), released)
                                if arrived:
                                    forms = screened[before:]
                                    removed = released.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE)
                                    self.assertEqual((gate._displayed, gate._displayed_removed), (released, removed))
                                    for form in (released, removed):
                                        self.assertTrue(any(text.startswith(form) for text in forms))
                            expected_release = (
                                clean_prefix + notice.VERIFYING_PLACEHOLDER + "\n\n" + clean_tail if prefix else ""
                            )
                            self.assertEqual(released, expected_release)
                            self.assertEqual(gate.report.headings, hold.HeadingCounts(
                                shown=int(bool(prefix)), dropped=int(bool(prefix) and not fails),
                            ))
                            (held,) = gate.held_sentences
                            self.assertEqual(gate.model_text(), draft)
                            self.assertEqual(gate.model_text({}, screened=True), candidate_prefix + pending + clean_tail)
                            position = held.sentence.position
                            candidate_heading = heading if keep else ""
                            candidate_text = clean_rewrite if keep else ""
                            self.assertEqual(
                                gate.model_text({position: rewrite if keep else ""}, screened=True),
                                candidate_prefix + candidate_heading + candidate_text + "\n\n" + clean_tail,
                            )
                            pieces, accepted = gate.check_rewrite(rewrite, held=held)
                            self.assertTrue(accepted)
                            final = gate.resolve({position: pieces if keep else None})
                            assert final is not None
                            if keep:
                                final_heading = notice.REMOVAL_NOTICE + "\n\n" if fails else heading
                                expected = clean_prefix + final_heading + clean_rewrite + "\n\n" + clean_tail
                            else:
                                expected = clean_prefix + notice.REMOVAL_NOTICE + "\n\n" + clean_tail if prefix else notice.NOTHING_SURVIVES_NOTICE
                            self.assertEqual(final.text, expected)
                            self.assertEqual(final.report.heading_rule, HEADING_RULE)
                            self.assertEqual(final.report.headings, hold.HeadingCounts(
                                shown=int(bool(prefix)) + int(keep and not fails),
                                dropped=int(bool(prefix) and not fails) + int(not keep),
                                removed=int(keep and fails),
                            ))
                            self.assertEqual(screened[-1], final.text)
                            normalized = replace(final, report=replace(final.report, release_unit="paragraph"), releases=())
                            if unit == "paragraph":
                                baseline[split] = normalized
                            else:
                                self.assertEqual(normalized, baseline[split])
                            if not prefix and keep:
                                (release,) = final.releases
                                self.assertEqual(release.text, final.text)
                                self.assertIn(heading + clean_rewrite, release.text)
                            else:
                                self.assertEqual(final.releases, ())
                            tripped = gate.trip("Fictitious refusal.", separator="\n")
                            self.assertEqual(tripped.text, released.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE))
                            self.assertNotIn(heading.strip(), tripped.text)
                            self.assertEqual(tripped.report.headings, hold.HeadingCounts(
                                shown=int(bool(prefix)), dropped=int(bool(prefix) and not fails) + int(bool(prefix)),
                            ))

    def test_heading_runs_and_headings_only_finish_equally_at_every_split(self) -> None:
        opening = "Fictitious ferry left [SRC:1].\n\n"
        dropped = "## Unused parent\n**Unused child**\n\n"
        unsupported = "The fictitious keeper listed 729 lanterns.\n\n"
        first, second = "## Lantern\n\n", "**Harbor**\n\n"
        body = "The fictitious harbor opened [SRC:1].\n\n"
        trailing = "## Unused last\n"
        heading_only = "## Lantern\n**In other words, Harbor**\n"
        heading_only_failed = "## 729 days\n**In other words, Harbor**\n"
        removed = notice.REMOVAL_NOTICE
        expected = opening.replace(" [SRC:1]", "") + removed + "\n\n" + first + second + body.replace(" [SRC:1]", "")
        cases = (
            (opening + dropped + unsupported + first + second + body + trailing, expected, 0, 0),
            (heading_only, heading_only, 1, 0),
            (heading_only_failed, f"{removed}\n{removed}\n", 1, 1),
        )
        for draft, expected, lean_read, lean_removed in cases:
            for split in range(len(draft) + 1):
                results = []
                for unit in ("paragraph", "sentence"):
                    with self.subTest(draft=draft, unit=unit, split=split):
                        gate, releases = self.finish_at_split(draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit})
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, expected)
                        self.assertEqual(gate.held_sentences, ())
                        counts = hold.HeadingCounts(shown=2, dropped=3) if draft.endswith(trailing) else hold.HeadingCounts()
                        self.assertEqual(final.report.headings, counts)
                        self.assertEqual(final.report.heading_rule, HEADING_RULE)
                        delivered = ""
                        for release in releases + final.releases:
                            delivered += release.text
                            self.assertTrue(final.text.startswith(delivered))
                            if first in release.text or second in release.text:
                                self.assertIn(first + second + body.replace(" [SRC:1]", "").rstrip(), release.text)
                        self.assertEqual(delivered, final.text)
                        self.assertEqual(sum(final.report.lean.read.values()), lean_read)
                        self.assertEqual(sum(final.report.lean.removed.values()), lean_removed)
                        results.append(replace(final, report=replace(final.report, release_unit="paragraph"), releases=()))
                self.assertEqual(results[0], results[1])

    def test_lean_reader_keeps_its_list_state_and_passes_headings_at_every_split(self) -> None:
        opening = "Fictitious ferry left [SRC:1].\n\n"
        unsupported = "The fictitious keeper listed 729 lanterns.\n"
        heading = "**In other words, Lantern**\n"
        restatement = "Stated differently, the fictitious ferry waits.\n"
        following = "In other words, the record remains open.\n"
        list_heading = "## Lantern\n"
        items = "- The fictitious ferry waits.\n- The fictitious harbor remains open.\n"
        ordinals = "Second, the fictitious ferry waits.\nThird, the fictitious harbor remains open.\n"
        prior_item = "- The fictitious ferry was docked.\n\n"
        new_list = "The fictitious record remains open.\n- The harbor remains open.\n"
        clean = opening.replace(" [SRC:1]", "")
        cases = (
            (opening + unsupported + heading + restatement + following,
             clean + notice.REMOVAL_NOTICE + "\n" + heading + restatement + following, "restatement", 1),
            (opening + "## 729 days\n" + restatement + following,
             clean + notice.REMOVAL_NOTICE + "\n" + restatement + following, "restatement", 1),
            (opening + list_heading + items, clean + list_heading + items, "list_item", 1),
            (opening + list_heading + ordinals, clean + list_heading + ordinals, "ordinal", 1),
            (opening + prior_item + list_heading + new_list, clean + prior_item + list_heading + new_list, "list_item", 2),
        )
        for draft, expected, shape, count in cases:
            for unit in ("paragraph", "sentence"):
                for split in range(len(draft) + 1):
                    with self.subTest(draft=draft, unit=unit, split=split):
                        gate, releases = self.finish_at_split(draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit})
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, expected)
                        self.assertEqual("".join(release.text for release in releases + final.releases), expected)
                        self.assertEqual(final.report.lean.read, dict.fromkeys(lean.LEAN_SHAPES, 0) | {shape: count})
                        self.assertEqual(final.report.lean.removed, dict.fromkeys(lean.LEAN_SHAPES, 0))

    def test_heading_takes_no_repair_slot_and_only_original_number_is_exempt(self) -> None:
        heading = "## 729 days\n"
        pending = "The fictitious keeper listed 81 lanterns."
        numbered = "**2. Consent**"
        draft = f"{heading}{pending}\n{numbered}\nFictitious harbor opened [SRC:1]."
        for unit in ("paragraph", "sentence"):
            for split in range(len(draft) + 1):
                with self.subTest(unit=unit, split=split):
                    gate, _ = self.finish_at_split(
                        draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit, ANALYSIS_REPAIR: "on"},
                    )
                    (held,) = gate.held_sentences
                    self.assertEqual(held.sentence.text.strip(), pending)
                    self.assertEqual(gate.repairable_sentences, (held,))
                    pieces, accepted = gate.check_rewrite(numbered, held=held)
                    self.assertFalse(accepted)
                    (checked,) = hold._classify_rewrite(pieces, gate._evidence, held.quote_start, analysis_repair=True)
                    self.assertEqual(checked.failures, {"analysis_rule": (hold.CheckFailure("figure", ()),)})
                    control, accepted = gate.check_rewrite("**Consent**", held=held)
                    self.assertTrue(accepted)
                    final = gate.resolve({held.sentence.position: control})
                    assert final is not None
                    self.assertEqual(final.text, f"{notice.REMOVAL_NOTICE}\n**Consent**\n{numbered}\nFictitious harbor opened.")

    def test_heading_over_analysis_does_not_survive_a_failed_only_source_claim(self) -> None:
        heading = "## Lantern\n"
        draft = heading + "The fictitious ferry waits.\n\nThe fictitious harbor opened [SRC:9]."
        for unit in ("paragraph", "sentence"):
            for split in range(len(draft) + 1):
                with self.subTest(unit=unit, split=split):
                    gate, releases = self.finish_at_split(draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit})
                    self.assertEqual(releases, ())
                    self.assertEqual(gate._release_states[hold.Position(1, 1)], "shown")
                    (held,) = gate.held_sentences
                    final = gate.resolve({held.sentence.position: None})
                    assert final is not None
                    self.assertEqual((final.end, final.text, final.releases, final.sentences), (
                        "unverified", notice.NOTHING_SURVIVES_NOTICE, (), (),
                    ))
                    self.assertEqual(final.report.headings, hold.HeadingCounts())
                    self.assertEqual(final.report.sentences_checked, 3)

    def test_names_in_headings_are_held_by_the_cited_passages_at_every_split(self) -> None:
        base = fictitious_hit()
        case = "Fictitious Quay v. Watch"
        section = "18 U.S.C. § 9999(a)"
        reporter = "999 F.3d 246"
        journal = "999 Yale L.J. 246"
        identity = "Id. at 246"
        supra = "Lantern, supra, at 246"
        unrelated = "The fictitious register lists a wooden gate."

        def finder(text: str) -> tuple[FoundCitation, ...]:
            if reporter in text:
                return (finding_at(text, reporter, "full"),)
            if journal in text:
                return (finding_at(text, journal, "full", kind="journal"),)
            if identity in text:
                return (finding_at(text, identity, "id"),)
            if supra in text:
                return (finding_at(text, supra, "supra"),)
            return ()

        cases: tuple[tuple[str, str, str | None, notice.RemovalReason | None, int], ...] = (
            (f"**{case}**", unrelated, case, None, 1),
            (f"**{case}**", f"The register cites {case}.", base.case_name, None, 1),
            (f"**{case}**", unrelated, base.case_name, "case_without_passage", 1),
            (f"**{case}**", f"The register cites {case}tower.", base.case_name, "case_without_passage", 1),
            (f"## {section}", f"The register cites {section}.", base.case_name, None, 1),
            (f"## {section}", unrelated, base.case_name, "cited_without_passage", 1),
            (f"## {section}", f"The register cites {section}.", base.case_name, "cited_without_passage", 2),
            (f"## {journal}", f"The register cites {journal}.", base.case_name, None, 1),
            (f"## {journal}", f"The register cites {journal}.", base.case_name, "citation_written_out", 2),
            ("## 729 days", "The fictitious register records 729 days.", base.case_name, None, 1),
            ("## 729 days", "The fictitious register records 729 months.", base.case_name, "figure_without_passage", 1),
            ("## March 3, 2020", unrelated, base.case_name, None, 1),
            ("## “Amber Glows”", "The fictitious register says amber glows.", base.case_name, None, 1),
            ("## “Amber Glows”", unrelated, base.case_name, "quote_without_passage", 1),
            ("## “Lawful”", "The fictitious search was unlawful.", base.case_name, "quote_without_passage", 1),
            ("## “Lawful”", "The fictitious search was lawful.", base.case_name, None, 1),
            (f"__{case}__", unrelated, base.case_name, "case_without_passage", 1),
            (f"__{case}__", f"The register cites {case}.", base.case_name, None, 1),
            ("__729 days__", "The fictitious register records 729 months.", base.case_name, "figure_without_passage", 1),
            ("## __729 days__", "The fictitious register records 729 days.", base.case_name, None, 1),
            ("## “Officer ___ searched the car”", "Officer ___ searched the car.", base.case_name, None, 1),
            ("## “Officer ___ searched the car”", "Officer searched the car.", base.case_name, "quote_without_passage", 1),
            ("## “Officer ___, who testified”", "Officer ___, who testified.", base.case_name, None, 1),
            ("## “I spoke to Officer ___”", "I spoke to Officer Jones.", base.case_name, "quote_without_passage", 1),
            (f"__Suppression under _{case}_ at trial__", unrelated, base.case_name, "case_without_passage", 1),
            (f"__Suppression under _{case}_ at trial__", f"The register cites {case}.", base.case_name, None, 1),
            (f"## __Application of _{case}___", "The car was blue.", base.case_name, "case_without_passage", 1),
            (f"## __Application of _{case}___", f"The register cites {case}.", base.case_name, None, 1),
            (f"## {reporter}", f"The fictitious register cites {reporter}.", base.case_name, "citation_written_out", 1),
            (f"## {identity}", f"The register cites {identity}.", base.case_name, "citation_written_out", 1),
            (f"## {supra}", f"The register cites {supra}.", base.case_name, "citation_written_out", 1),
            ("## [246]", "The register reads [246].", base.case_name, "citation_written_out", 1),
            (f"## {case} — 729 days", unrelated, case, "figure_without_passage", 1),
            ("## [Ledger](https://lantern.invalid/record) — 729 days", "729 days at https://lantern.invalid/record.",
             base.case_name, "web_address_written", 1),
            ("**2. Consent**", unrelated, base.case_name, None, 1),
            ("## 2. Consent", unrelated, base.case_name, None, 1),
        )
        body = "The fictitious lantern glows."
        tagged = body.replace(".", " [SRC:1].")
        for heading, passage, name, reason, lines in cases:
            hit = replace(base, case_name=name, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
            gap = "\n" * lines
            draft = heading + gap + tagged
            expected_heading = heading if reason is None else notice.REMOVAL_NOTICE
            for unit in ("paragraph", "sentence"):
                for split in range(len(draft) + 1):
                    with self.subTest(heading=heading, passage=passage, reason=reason, unit=unit, split=split):
                        gate, releases = self.finish_at_split(
                            draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, hits=(hit,), finder=finder,
                        )
                        self.assertEqual(gate.held_sentences, ())
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, expected_heading + gap + body)
                        self.assertEqual(final.report.headings, hold.HeadingCounts(shown=int(reason is None), removed=int(reason is not None)))
                        self.assertEqual(final.report.sentences_checked, 2)
                        self.assertEqual("".join(release.text for release in releases + final.releases), final.text)
                        span = final.sentences[0]
                        self.assertEqual((span.shown, span.reason), ("sentence" if reason is None else "removed", reason))
                        if reason is None:
                            self.assertEqual(final.report.entries, ())
                            for release in releases:
                                if heading in release.text:
                                    self.assertIn(body, release.text)
                        else:
                            entry = final.report.entries[0]
                            self.assertEqual(notice.removal_reason(entry.check, entry.reason), reason)

    def test_a_heading_quoting_the_users_redacted_words_stands_at_every_split(self) -> None:
        heading = "## “Officer ___ searched the car”"
        body = "The fictitious register lists a wooden gate."
        draft = heading + "\n" + body.replace(".", " [SRC:1].")
        for message, shown in (
            ("Was it true that Officer ___ searched the car?", True),
            ("Was it true that Officer searched the car?", False),
        ):
            for unit in ("paragraph", "sentence"):
                for split in range(len(draft) + 1):
                    with self.subTest(shown=shown, unit=unit, split=split):
                        gate, releases = self.finish_at_split(
                            draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, messages=(message,),
                        )
                        final = gate.resolve()
                        assert final is not None
                        expected = (heading if shown else notice.REMOVAL_NOTICE) + "\n" + body
                        self.assertEqual(final.text, expected)
                        self.assertEqual(final.report.headings.shown, int(shown))
                        self.assertEqual(final.report.headings.removed, int(not shown))

    def test_heading_waits_for_the_later_passage_and_removed_heading_stays_removed_at_resolution(self) -> None:
        first = fictitious_hit()
        passage = "The fictitious keeper waited 729 days."
        second = replace(
            first, number=2, chunk_id="fictitious-second", span=citation.CanonicalSpan("fictitious-second", first.doc_id, 0, len(passage), passage),
        )
        hits = (first, second)
        heading = "## 729 days\n"
        opening = "The fictitious harbor opened [SRC:1].\n\n"
        support = "The fictitious record confirms the wait [SRC:2].\n"
        held_text = "The fictitious record failed [SRC:9].\n\n"
        later = "## Lantern\nThe fictitious ferry left [SRC:1].\n"
        for accepts in (True, False):
            draft = heading + opening + (support if accepts else held_text + later)
            for unit in ("paragraph", "sentence"):
                for split in range(len(draft) + 1):
                    with self.subTest(accepts=accepts, unit=unit, split=split):
                        gate, releases = self.finish_at_split(draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, hits=hits)
                        streamed = "".join(release.text for release in releases)
                        if accepts:
                            self.assertEqual(gate.held_sentences, ())
                            final = gate.resolve()
                            assert final is not None
                            self.assertEqual(final.text, draft.replace(" [SRC:1]", "").replace(" [SRC:2]", ""))
                            for release in releases:
                                if heading in release.text:
                                    self.assertIn(support.replace(" [SRC:2]", "").strip(), release.text)
                            self.assertFalse(final.report.entries)
                        else:
                            self.assertTrue(streamed.startswith(notice.REMOVAL_NOTICE))
                            self.assertNotIn(heading, streamed)
                            (held,) = gate.held_sentences
                            pieces, accepted = gate.check_rewrite(support.strip(), held=held)
                            self.assertTrue(accepted)
                            final = gate.resolve({held.sentence.position: pieces})
                            assert final is not None
                            self.assertEqual(final.text, notice.REMOVAL_NOTICE + "\n" + opening.replace(" [SRC:1]", "")
                                             + support.replace(" [SRC:2]", "") + "\n" + later.replace(" [SRC:1]", ""))
                            self.assertEqual(final.sentences[0].reason, "figure_without_passage")

    def test_deferred_heading_names_use_the_accepted_rewrite_and_its_paragraph_reach(self) -> None:
        base = fictitious_hit()
        passage = "The fictitious register cites 18 U.S.C. § 9999(a)."
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        heading = "## 18 U.S.C. § 9999(a)\n"
        draft = heading + "The fictitious record failed [SRC:9]."
        rewrite_body = "The fictitious record confirms the rule."
        for rewrite, reason in (
            (rewrite_body.replace(".", " [SRC:1]."), None),
            ("The fictitious register is open.\n\n" + rewrite_body.replace(".", " [SRC:1]."), "cited_without_passage"),
        ):
            for unit in ("paragraph", "sentence"):
                for split in range(len(draft) + 1):
                    with self.subTest(rewrite=rewrite, unit=unit, split=split):
                        gate, releases = self.finish_at_split(draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, hits=(hit,))
                        self.assertEqual(releases, ())
                        (held,) = gate.held_sentences
                        pieces, accepted = gate.check_rewrite(rewrite, held=held)
                        self.assertTrue(accepted)
                        final = gate.resolve({held.sentence.position: pieces})
                        assert final is not None
                        expected = heading if reason is None else notice.REMOVAL_NOTICE + "\n"
                        self.assertEqual(final.text, expected + rewrite.replace(" [SRC:1]", ""))
                        self.assertEqual(final.sentences[0].reason, reason)

    def test_heading_paragraph_support_does_not_cross_a_held_sentence_that_can_split_it(self) -> None:
        base = fictitious_hit()
        passage = "The fictitious register cites 18 U.S.C. § 9999(a)."
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        heading = "## 18 U.S.C. § 9999(a)\n"
        draft = heading + "The fictitious record failed [SRC:9]. The fictitious register is open [SRC:1]."
        rewrite = "The fictitious ferry waits.\n\nThe fictitious record is open [SRC:1]."
        for unit in ("paragraph", "sentence"):
            for split in range(len(draft) + 1):
                with self.subTest(unit=unit, split=split):
                    gate, releases = self.finish_at_split(draft, split, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, hits=(hit,))
                    self.assertNotIn(heading, "".join(release.text for release in releases))
                    (held,) = gate.held_sentences
                    pieces, accepted = gate.check_rewrite(rewrite, held=held)
                    self.assertTrue(accepted)
                    final = gate.resolve({held.sentence.position: pieces})
                    assert final is not None
                    self.assertEqual(final.text, notice.REMOVAL_NOTICE + "\n" + rewrite.replace(" [SRC:1]", "")
                                     + " The fictitious register is open.")
                    self.assertEqual(final.sentences[0].reason, "cited_without_passage")


class DetailHold(unittest.TestCase):
    def test_recorded_detail_readings_and_report_at_every_stream_split(self) -> None:
        fixture = json.loads(DETAIL_RULE_FIXTURE.read_text(encoding="utf-8"))
        detail_check = next(check for check in hold.CHECKS if check.id == "details")
        check_sentence = hold._check_sentence
        checked: list[hold.CheckedSentence] = []

        def capture(
            sentence: hold.Sentence, evidence: hold.Evidence, quote_start: bool, classification: kinds.Classification,
            reading: freeform.SentenceReading, *, analysis_repair: bool = False,
        ) -> hold.CheckedSentence:
            item = check_sentence(sentence, evidence, quote_start, classification, reading, analysis_repair=analysis_repair)
            checked.append(item)
            return item

        for case in fixture["cases"]:
            text = case["line"]
            evidence = detail_case_evidence(case)
            expected_tally = dict.fromkeys(detail_check.tally_words, 0) | case["tally"]
            for split in (*range(len(text) + 1), "every character"):
                with self.subTest(case=case["name"], split=split):
                    parts = (text[:split], text[split:]) if isinstance(split, int) else text
                    checked.clear()
                    reader = citation.TagReader(evidence.hits.values())
                    paragraph_hold = hold.ParagraphHold[object](
                        evidence.hits.values(), PARAGRAPH_CONFIG, citation_evidence=evidence.citation_evidence, finder=evidence.finder,
                    )
                    with patch.object(hold, "_check_sentence", side_effect=capture):
                        for part in parts:
                            paragraph_hold.feed(reader.feed(part))
                        paragraph_hold.feed(reader.finish())
                        paragraph_hold.finish()
                    self.assertEqual(recorded_detail_readings(checked), case["sentences"])
                    final = paragraph_hold.resolve()
                    assert final is not None
                    self.assertEqual(final.report.detail_rule, fixture["version"])
                    self.assertEqual(final.report.equivalence_list, details.EQUIVALENCE_LIST)
                    self.assertEqual(final.report.tallies[detail_check.id], expected_tally)
                    failed = sum("details" in sentence["failures"] for sentence in case["sentences"])
                    self.assertEqual(final.report.checks[detail_check.id], hold.CheckCounts(failed, 0, failed))

    def finish_draft(self, draft: str, *passages: str) -> hold.ParagraphHold[object]:
        base = fictitious_hit()
        hits = tuple(
            replace(base, number=number, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(text), text))
            for number, text in enumerate(passages, 1)
        )
        paragraph_hold = hold.ParagraphHold[object](hits, PARAGRAPH_CONFIG, **citation_inputs(hits=tuple((hit, ()) for hit in hits)))
        reader = citation.TagReader(hits)
        paragraph_hold.feed(reader.feed(draft) + reader.finish())
        paragraph_hold.finish()
        return paragraph_hold

    def test_rewrites_can_drop_or_correct_the_figure(self) -> None:
        draft = "The fictitious sentence was 87 days [SRC:1][SRC:2]. The lantern stayed lit [SRC:1]."
        passages = ("The fictitious sentence was two years.", "The fictitious book recorded the sentence.")
        for rewrite, accepted in (
            ("The fictitious book recorded the sentence [SRC:2].", True),
            ("The fictitious sentence was 2 years [SRC:1].", True),
            ("The fictitious sentence was 87 days [SRC:1].", False),
            ("The fictitious sentence was 24 months [SRC:1].", False),
        ):
            with self.subTest(rewrite=rewrite):
                paragraph_hold = self.finish_draft(draft, *passages)
                pending, = paragraph_hold.held_sentences
                pieces, passes = paragraph_hold.check_rewrite(rewrite, held=pending)
                self.assertEqual(passes, accepted)
                final = paragraph_hold.resolve({pending.sentence.position: pieces} if accepted else None)
                assert final is not None
                self.assertNotIn("87 days", final.text)
                self.assertEqual(final.report.checks["details"], hold.CheckCounts(1, int(accepted), int(not accepted)))
                entry, = final.report.entries
                self.assertEqual((entry.check, entry.reason, entry.tag_numbers), ("details", "number", (1, 2)))

    def test_date_time_and_amount_rewrites_are_checked_against_the_passage(self) -> None:
        for reason, subject, source, equivalent, unsupported, converted in (
            ("date", "The fictitious filing was on", "April 23, 2083", "2083-04-23", "April 25, 2083", "April 30, 2083"),
            ("time", "The fictitious beacon went dark at", "9:05 p.m.", "21:05", "03:47", "09:05"),
            ("amount", "The fictitious lighthouse cost", "$1.5 million", "$1,500,000", "$87349.61", "$2 million"),
        ):
            for rewrite, accepted in (
                ("The fictitious register describes the event", True),
                (f"{subject} {equivalent}", True),
                (f"{subject} {unsupported}", False),
                (f"{subject} {converted}", False),
            ):
                with self.subTest(reason=reason, rewrite=rewrite):
                    paragraph_hold = self.finish_draft(
                        f"The register describes the event [SRC:1]. {subject} {unsupported} [SRC:1].",
                        f"{subject} {source}.",
                    )
                    pending, = paragraph_hold.held_sentences
                    self.assertEqual(pending.sentence.text.strip(), f"{subject} {unsupported} [SRC:1].")
                    pieces, passes = paragraph_hold.check_rewrite(f"{rewrite} [SRC:1].", held=pending)
                    self.assertEqual(passes, accepted)
                    final = paragraph_hold.resolve({pending.sentence.position: pieces} if accepted else None)
                    assert final is not None
                    self.assertNotIn(unsupported, final.text)
                    self.assertEqual(rewrite in final.text, accepted)
                    self.assertEqual(final.report.checks["details"], hold.CheckCounts(1, int(accepted), int(not accepted)))
                    entry, = final.report.entries
                    self.assertEqual((entry.check, entry.reason, entry.tag_numbers), ("details", reason, (1,)))

    def test_a_rewrite_is_removed_when_its_figure_changes_tag_run_on_the_spliced_line(self) -> None:
        paragraph_hold = self.finish_draft(
            "The fictitious wait lasted 87 days [SRC:1]. The lantern stayed lit [SRC:2].",
            "The fictitious wait lasted fourteen days.", "The fictitious lantern stayed lit.",
        )
        pending, = paragraph_hold.held_sentences
        pieces, passes = paragraph_hold.check_rewrite("The register [SRC:1] says the wait lasted 14 days", held=pending)
        self.assertTrue(passes)
        final = paragraph_hold.resolve({pending.sentence.position: pieces})
        assert final is not None
        self.assertEqual(final.report.checks["details"], hold.CheckCounts(1, 0, 1))
        self.assertNotIn("14 days", final.text)

    def test_report_counts_figures_past_the_entry_limit(self) -> None:
        with patch.object(hold, "HOLD_ENTRY_LIMIT", 1):
            paragraph_hold = self.finish_draft(
                "The fictitious wait lasted 49 days [SRC:1]. The lamp flashed 76 times [SRC:1].",
                "The fictitious register described the lantern.",
            )
            final = paragraph_hold.resolve()
        assert final is not None
        self.assertTrue(final.report.entries_truncated)
        self.assertEqual(len(final.report.entries), 1)
        self.assertEqual(final.report.tallies["details"]["unmatched_number"], 2)
        self.assertEqual(final.report.tallies["details"]["sentences_number"], 2)

    def test_unmatched_names_and_number_words_are_counted_without_holding_the_sentence(self) -> None:
        first, second = "Rowan Finch", "Sorrel Quay"
        draft = f"The fictitious clerk saw {first} and {second} with three lanterns"
        paragraph_hold = self.finish_draft(
            f"{draft} [SRC:1].", "The fictitious register describes the lanterns.",
        )
        self.assertEqual(paragraph_hold.held_sentences, ())
        final = paragraph_hold.resolve()
        assert final is not None
        self.assertEqual(final.end, "complete")
        self.assertIn(draft, final.text)
        self.assertEqual(final.report.checks["details"], hold.CheckCounts(0, 0, 0))
        self.assertEqual({word: count for word, count in final.report.tallies["details"].items() if count}, {
            "names_read": 2, "names_unmatched": 2, "sentences_unmatched_name": 1,
            "number_words_read": 1, "number_words_passages_lack": 1, "number_words_all_sources_lack": 1,
        })
        for name in (first, second):
            self.assertNotIn(name, repr(final))


class FreeCitationHold(unittest.TestCase):
    reporter = "999 F.3d 246"
    split_reporter = "999 S. Ct. 246"
    short = "Lantern at 250"
    check = "free_citation"

    def find_citations(self, text: str) -> tuple[CitationReading, ...]:
        return tuple(
            CitationReading(*match.span(), "full", "case", cite, None)
            for cite in (self.reporter, self.split_reporter)
            for match in re.finditer(re.escape(cite), text)
        )

    def finish_draft(
        self, drafts: Iterable[str], hits: Sequence[citation.CitationHit] = (), *,
        finder: freeform.Finder | None = None, question: str = "",
    ) -> tuple[hold.ParagraphHold[object], tuple[hold.Release, ...]]:
        finder = self.find_citations if finder is None else finder
        paragraph_hold = hold.ParagraphHold[object](
            hits, PARAGRAPH_CONFIG, **citation_inputs(finder=finder, messages=(question,) if question else ()),
        )
        reader = citation.TagReader(hits)
        releases = [release for part in drafts for release in paragraph_hold.feed(reader.feed(part))]
        releases.extend(paragraph_hold.feed(reader.finish()))
        releases.extend(paragraph_hold.finish())
        return paragraph_hold, tuple(releases)

    def test_each_phase_one_reason_holds_at_every_stream_split(self) -> None:
        cases: tuple[tuple[freeform.FreeCitationReason, str], ...] = (
            ("reporter_cite", f"See {self.reporter} for the fictitious lantern rule."),
            ("short_form", f"See {self.short} for the fictitious lantern rule."),
            ("bare_marker", "See the fictitious lantern rule [7]."),
            ("rendered_line", f"The fictitious lantern rule applies {notice.UNPINCITEABLE_LINE}."),
            ("unread", "The fictitious lantern rule applies."),
        )
        for reason, draft in cases:
            for split in range(len(draft) + 1):
                with self.subTest(reason=reason, split=split):
                    finder = Mock(side_effect=ValueError(draft)) if reason == "unread" else Mock(wraps=self.find_citations)
                    paragraph_hold, releases = self.finish_draft((draft[:split], draft[split:]), finder=finder)
                    self.assertEqual(releases, ())
                    finder.assert_called_once_with(draft)
                    (pending,) = paragraph_hold.held_sentences
                    self.assertEqual(pending.failures, {self.check: (hold.CheckFailure(reason, ()),)})
                    self.assertEqual(pending.failure_end, "repair")
                    final = paragraph_hold.resolve()
                    assert final is not None
                    self.assertEqual(final.text, notice.REMOVAL_NOTICE)
                    self.assertEqual(final.report.checks[self.check], hold.CheckCounts(1, 0, 1))
                    self.assertEqual(final.report.freeform_rule, freeform.FREEFORM_RULE)
                    self.assertNotIn(draft, repr(final.report))

    def test_passed_quote_and_computed_citations_hold_nothing(self) -> None:
        quoted = f"See {self.reporter} and {self.short} [7] {notice.UNPINCITEABLE_LINE}"
        passage = quoted.replace(" [7]", "")
        hit = fictitious_hit()
        span = citation.CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(passage), passage)
        hit = replace(hit, span=span)
        model = f"The opinion states “{quoted}” [SRC:1].\n\nThe passage agrees [SRC:1]."
        finder = Mock(wraps=self.find_citations)

        paragraph_hold, releases = self.finish_draft((model,), (hit,), finder=finder)

        self.assertEqual(paragraph_hold.held_sentences, ())
        self.assertEqual(paragraph_hold.report.checks[self.check], hold.CheckCounts(0, 0, 0))
        self.assertEqual(paragraph_hold.report.tallies["quote_verbatim"]["passed"], 1)
        self.assertEqual((paragraph_hold.report.citations.full, paragraph_hold.report.citations.short), (1, 1))
        first_claim, second_claim = f"The opinion states “{quoted.replace(' [7]', '')}”", "The passage agrees"
        self.assertEqual([release.text for release in releases], [first_claim + ".\n\n", second_claim + "."])
        for release, expected in (
            (releases[0], expected_placement(len(first_claim), " ", hit, form="full", pincite=NO_ANCHOR)),
            (releases[1], expected_placement(len(second_claim), " ", hit, form="short", pincite=NO_ANCHOR)),
        ):
            (sentence,) = release.sentences
            self.assertEqual(sentence.citations, (expected,))
        self.assertEqual(finder.call_count, 2)
        for call in finder.call_args_list:
            self.assertNotIn(hit.reporter_cites[0], call.args[0])

    def test_quotation_citations_at_every_stream_split(self) -> None:
        lantern = "The fictitious lantern went dark"
        quoted_cite = f"The fictitious clerk cited {self.reporter} when the lantern went dark"
        cases = (
            ("edge alteration", f"[{self.reporter}] {lantern}", lantern, False),
            ("interior alteration", f"The fictitious lantern [{self.reporter}] went dark", lantern, False),
            ("verbatim", quoted_cite, quoted_cite, True),
            (
                "ellipsis", f"The fictitious clerk cited … {self.reporter} when the lantern went dark",
                f"The fictitious clerk cited the harbor decision, {self.reporter} when the lantern went dark", True,
            ),
            (
                "beside an alteration", f"The fictitious clerk cited {self.reporter} [after] the lantern went dark",
                quoted_cite, True,
            ),
        )
        base = fictitious_hit()
        tag = f"[SRC:{base.number}]"
        opening = f"The fictitious register introduces the entry {tag}.\n\n"
        for case, quoted, passage, passes in cases:
            hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
            claim = f"The register reads “{quoted}”"
            draft = f"{opening}{claim} {tag}."
            for split in range(len(draft) + 1):
                with self.subTest(case=case, split=split):
                    paragraph_hold, (_, release) = self.finish_draft((draft[:split], draft[split:]), (hit,))
                    self.assertEqual(release.report.tallies["quote_verbatim"]["passed"], 1)
                    self.assertEqual(release.report.checks[self.check], hold.CheckCounts(int(not passes), 0, 0))
                    if passes:
                        self.assertEqual(paragraph_hold.held_sentences, ())
                        self.assertEqual(release.text, f"{claim}.")
                    else:
                        (pending,) = paragraph_hold.held_sentences
                        self.assertEqual(pending.failures, {self.check: (hold.CheckFailure("reporter_cite", ()),)})
                        self.assertEqual(release.text, notice.VERIFYING_PLACEHOLDER)

    def test_rewrites_must_drop_the_citation_in_a_quotation_alteration(self) -> None:
        passage = "The fictitious lantern went dark"
        altered = f"The fictitious lantern [{self.reporter}] went dark"
        base = fictitious_hit()
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        tag = f"[SRC:{hit.number}]"
        draft = f"The fictitious register opens here {tag}.\n\nThe register reads “{altered}” {tag}."

        for quoted, repaired in ((altered, False), (passage, True)):
            with self.subTest(repaired=repaired):
                paragraph_hold, (opening, _) = self.finish_draft((draft,), (hit,))
                (pending,) = paragraph_hold.held_sentences
                self.assertEqual(pending.failures, {self.check: (hold.CheckFailure("reporter_cite", ()),)})

                claim = f"The clerk confirms “{quoted}”"
                pieces, passes = paragraph_hold.check_rewrite(f"{claim} {tag}.", held=pending)
                self.assertEqual(passes, repaired)
                final = paragraph_hold.resolve({pending.sentence.position: pieces if passes else None})
                assert final is not None
                self.assertEqual(final.text, opening.text + (f"{claim}." if repaired else notice.REMOVAL_NOTICE))
                self.assertEqual(final.report.checks[self.check], hold.CheckCounts(1, int(repaired), int(not repaired)))

    def test_one_line_finding_holds_both_sentences_it_crosses(self) -> None:
        draft = f"See {self.split_reporter} for the fictitious lantern rule."
        finder = Mock(wraps=self.find_citations)

        paragraph_hold, _ = self.finish_draft((draft,), finder=finder)

        finder.assert_called_once_with(draft)
        first, second = paragraph_hold.held_sentences
        self.assertEqual([checked.sentence.position for checked in (first, second)], [hold.Position(1, 1), hold.Position(1, 2)])
        for checked, fragment in ((first, self.split_reporter.rsplit(" ", 1)[0]), (second, " 246")):
            self.assertEqual(checked.failures, {self.check: (hold.CheckFailure("reporter_cite", ()),)})
            (start, end), = checked.reading.shielded_spans
            self.assertEqual(checked.sentence.text[start:end], fragment)

    def test_failures_record_each_reason_once_per_sentence(self) -> None:
        draft = f"The fictitious rule cites {self.reporter} [7] and again {self.reporter} [8]."
        paragraph_hold, _ = self.finish_draft((draft,))
        (pending,) = paragraph_hold.held_sentences
        self.assertEqual(pending.failures[self.check], (
            hold.CheckFailure("reporter_cite", ()), hold.CheckFailure("bare_marker", ()),
        ))

    def test_the_user_citation_is_shown_as_one_user_fact_detail(self) -> None:
        question = f"My fictitious example cites {self.reporter}."
        draft = f"The example cites {self.reporter}."

        paragraph_hold, (release,) = self.finish_draft((draft,), question=question)

        self.assertEqual(paragraph_hold.held_sentences, ())
        self.assertEqual(release.text, draft)
        start = draft.index(self.reporter)
        self.assertEqual(release.sentences, (
            hold.SentenceSpan(0, len(draft), "user_fact", "sentence", ((start, start + len(self.reporter)),)),
        ))

    def test_a_user_statute_cut_across_sentences_marks_both_fragments_at_every_stream_split(self) -> None:
        """The two detail ranges stay inside their sentence spans, as the stream contract requires."""
        cite = "Tenn. Code Ann. § 79-42-900"
        question = f"Does {cite} apply to the fictitious harbor?"
        draft = f"The fictitious rule cites {cite}."

        def finder(text: str) -> tuple[FoundCitation, ...]:
            return (finding_at(text, cite, "full", kind="law"),) if cite in text else ()

        start = draft.index(cite)
        cut = start + len("Tenn.")
        second = draft.index("Code")
        end = start + len(cite)
        for split in range(len(draft) + 1):
            with self.subTest(split=split):
                _, (release,) = self.finish_draft((draft[:split], draft[split:]), finder=finder, question=question)
                self.assertEqual(release.text, draft)
                self.assertEqual(release.sentences, (
                    hold.SentenceSpan(0, cut, "user_fact", "sentence", ((start, cut),)),
                    hold.SentenceSpan(second, len(draft), "user_fact", "sentence", ((second, end),)),
                ))

    def test_an_analysis_sentence_held_for_a_citation_reaches_repair_with_its_detail_failure(self) -> None:
        draft = "The fictitious lantern rule took 14 days [3]."
        paragraph_hold, _ = self.finish_draft((draft,))
        (pending,) = paragraph_hold.held_sentences

        self.assertEqual(pending.kind, "analysis")
        self.assertEqual(pending.failure_end, "repair")
        self.assertEqual(
            {check: [failure.reason for failure in failures] for check, failures in pending.failures.items()},
            {"analysis_rule": ["figure"], "free_citation": ["bare_marker"]},
        )
        messages = [{"role": "system", "content": "Fictitious system."}]
        self.assertEqual(len(repair_messages(messages, draft, (pending,), version=LEGAL_INSTRUCTION_3)), 3)

    def test_an_untagged_exact_object_the_sentence_rule_cuts_holds_every_fragment(self) -> None:
        draft = "The fictitious filing fell under Fed. R. Civ. P. 12."
        paragraph_hold, _ = self.finish_draft((draft,), finder=empty_citation_finder, question="I filed 12 documents.")

        held = paragraph_hold.held_sentences
        self.assertEqual(len(held), 3)
        for pending in held:
            self.assertEqual(pending.kind, "analysis")
            self.assertEqual([failure.reason for failure in pending.failures["free_citation"]], ["exact_object"])
            self.assertNotIn("analysis_rule", pending.failures)

    def test_a_supported_cut_citation_cannot_be_changed_through_a_fragment_held_for_another_reason(self) -> None:
        passage = "The fictitious rule is Fed. R. Civ. P. 12 in full."
        base = fictitious_hit()
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        paragraph_hold = hold.ParagraphHold[object]((hit,), PARAGRAPH_CONFIG, **citation_inputs(hits=((hit, ()),)))
        reader = citation.TagReader((hit,))
        paragraph_hold.feed(reader.feed("The court applied Fed. R. Civ. P. 12 [3] [SRC:1].") + reader.finish())
        paragraph_hold.finish()

        (pending,) = paragraph_hold.held_sentences
        self.assertEqual([failure.reason for failure in pending.failures["free_citation"]], ["bare_marker"])
        self.assertTrue(pending.reading.cut_citation)
        self.assertEqual(paragraph_hold.repairable_sentences, ())
        self.assertFalse(paragraph_hold.check_rewrite("P. 56 [SRC:1].", held=pending)[1])

    def test_a_rewrite_that_completes_a_citation_beside_its_neighbour_is_removed(self) -> None:
        passage = "The fictitious court granted leave."
        question = "I filed 12 documents for the fictitious matter."
        base = fictitious_hit()
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
        paragraph_hold = hold.ParagraphHold[object](
            (hit,), PARAGRAPH_CONFIG, **citation_inputs(messages=(question,), hits=((hit, ()),)),
        )
        reader = citation.TagReader((hit,))
        paragraph_hold.feed(reader.feed("The court applied Fed. R. Civ. P. [12] [SRC:1].") + reader.finish())
        paragraph_hold.finish()

        (pending,) = paragraph_hold.held_sentences
        self.assertEqual([failure.reason for failure in pending.failures["free_citation"]], ["bare_marker"])
        # The rewrite reads clean alone; only the spliced line shows the rule it completes.
        pieces, passes = paragraph_hold.check_rewrite("P. 12 [SRC:1].", held=pending)
        self.assertTrue(passes)
        final = paragraph_hold.resolve({pending.sentence.position: pieces})
        assert final is not None
        self.assertNotIn("P. 12", final.text)
        self.assertEqual(final.report.checks["free_citation"], hold.CheckCounts(1, 0, 1))

    def test_an_untagged_rewrite_that_completes_a_statute_the_user_did_not_type_is_removed(self) -> None:
        question = "I filed 18 motions. Does section 2255 apply?"
        draft = "The motion arises under 18 U.S.C. Section [3]."
        paragraph_hold, _ = self.finish_draft((draft,), finder=empty_citation_finder, question=question)

        (pending,) = paragraph_hold.held_sentences
        self.assertEqual([failure.reason for failure in pending.failures["free_citation"]], ["bare_marker"])
        pieces, passes = paragraph_hold.check_rewrite("section 2255.", held=pending)
        self.assertTrue(passes)
        final = paragraph_hold.resolve({pending.sentence.position: pieces})
        assert final is not None
        self.assertNotIn("2255", final.text)

    def test_a_cut_citation_cannot_return_through_its_fragments_rewrites(self) -> None:
        draft = "The fictitious filing fell under Fed. R. Civ. P. 12."
        paragraph_hold, _ = self.finish_draft((draft,), finder=empty_citation_finder, question="I filed 12 documents.")

        held = paragraph_hold.held_sentences
        ends: dict[hold.Position, tuple[citation.Piece, ...] | None] = {}
        for pending in held:
            self.assertTrue(pending.reading.cut_citation)
            # Each fragment alone reads clean, so only the cut flag keeps the joined citation from returning.
            pieces, passes = paragraph_hold.check_rewrite(pending.sentence.text.strip(), held=pending)
            self.assertFalse(passes)
            ends[pending.sentence.position] = None
        final = paragraph_hold.resolve(ends)
        assert final is not None
        self.assertNotIn("Civ.", final.text)
        self.assertEqual(final.report.checks["free_citation"], hold.CheckCounts(3, 0, 3))

    def test_untagged_exact_objects_stay_with_kind_and_journal_cites_hold_for_repair(self) -> None:
        draft = "The fictitious lantern rule cites 18 U.S.C. § 9999."
        paragraph_hold, (release,) = self.finish_draft((draft,))
        self.assertEqual(paragraph_hold.held_sentences, ())
        self.assertEqual(release.text, notice.REMOVAL_NOTICE)
        self.assertEqual(release.report.checks[self.check], hold.CheckCounts(0, 0, 0))
        (entry,) = release.report.entries
        self.assertEqual((entry.check, entry.reason, entry.end), ("analysis_rule", "citation", "removed"))

        journal = "999 Fictitious Journal 42"
        draft = f"The fictitious rule cites {journal}."
        start = draft.index(journal)
        finder = Mock(side_effect=lambda text: (
            CitationReading(start, start + len(journal), "full", "journal", None, None),
        ) if text == draft else ())
        paragraph_hold, releases = self.finish_draft(
            (draft,), finder=finder, question="I catalogued 999 lanterns and counted 42 dockets.",
        )
        self.assertEqual(releases, ())
        (pending,) = paragraph_hold.held_sentences
        self.assertEqual(pending.kind, "analysis")
        self.assertEqual(pending.failures, {self.check: (hold.CheckFailure("other_cite", ()),)})

    def test_rewrites_follow_the_held_kind_and_still_hold_a_retained_citation(self) -> None:
        hit = fictitious_hit()
        for kind, suffix in (("analysis", ""), ("source_claim", " [SRC:1]")):
            with self.subTest(kind=kind):
                draft = f"The lantern rule relies on {self.reporter}{suffix}."
                finder = Mock(wraps=self.find_citations)
                paragraph_hold, _ = self.finish_draft((draft,), (hit,), finder=finder)
                (pending,) = paragraph_hold.held_sentences
                self.assertEqual(pending.kind, kind)
                self.assertFalse(paragraph_hold.check_rewrite(draft, held=pending)[1])
                rewrite = "The fictitious lantern rule applies."
                pieces, passes = paragraph_hold.check_rewrite(rewrite, held=pending)
                self.assertEqual(passes, kind == "analysis")
                if kind == "source_claim":
                    pieces, passes = paragraph_hold.check_rewrite("The fictitious lantern rule applies [SRC:1].", held=pending)
                    self.assertTrue(passes)
                reads = finder.call_count
                final = paragraph_hold.resolve({pending.sentence.position: pieces})
                assert final is not None
                # Resolution re-reads only the spliced line, once, for a citation the rewrite completes.
                self.assertEqual(finder.call_count, reads + 1)
                self.assertEqual(final.report.checks[self.check], hold.CheckCounts(1, 1, 0))
                self.assertTrue(final.text.startswith(rewrite.removesuffix(".")))

    def test_nested_citations_requires_strict(self) -> None:
        missing = {key: value for key, value in PARAGRAPH_CONFIG.items() if key != "nested_citations"}
        for config in (missing, dict(PARAGRAPH_CONFIG, nested_citations="off"), dict(PARAGRAPH_CONFIG, nested_citations=None)):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "unsupported nested_citations"):
                hold.ParagraphHold((), config, **citation_inputs())


class NestedCitationHold(unittest.TestCase):
    def test_a_tagged_caption_is_held_and_lone_names_are_tallied_and_shown(self) -> None:
        hit = fictitious_hit()
        caption = "Lantern v. Quay"
        cited = freeform.CitedCase("999 F.3d 248", caption)
        paragraph_hold = hold.ParagraphHold[object]((hit,), PARAGRAPH_CONFIG, **citation_inputs(hits=((hit, (cited,)),)))
        reader = citation.TagReader((hit,))
        untagged_caption = f"The reasoning follows {caption}."
        draft = (
            f"The reasoning follows {caption} [SRC:1]. {untagged_caption}\n\n"
            "Lantern confirmed the point [SRC:1]. Lantern and Lantern agree."
        )
        releases = (
            paragraph_hold.feed(reader.feed(draft))
            + paragraph_hold.feed(reader.finish())
            + paragraph_hold.finish()
        )

        (pending,) = paragraph_hold.held_sentences
        self.assertEqual(pending.sentence.text.strip(), f"The reasoning follows {caption} [SRC:1].")
        self.assertEqual(pending.failures, {"nested_citation": (hold.CheckFailure("nested_case", ()),)})
        self.assertEqual(pending.reading.lone_names, 0)
        shown = "".join(release.text for release in releases)
        self.assertIn(notice.REMOVAL_NOTICE, shown)
        self.assertNotIn(untagged_caption, shown)
        self.assertIn("Lantern confirmed the point", shown)
        self.assertIn("Lantern and Lantern agree.", shown)
        self.assertEqual(paragraph_hold.report.tallies["nested_citation"], {"names": 3, "name_sentences": 2})
        final = paragraph_hold.resolve({})
        assert final is not None
        self.assertEqual(final.report.tallies["nested_citation"], {"names": 3, "name_sentences": 2})
        self.assertEqual(final.report.checks["nested_citation"], hold.CheckCounts(1, 0, 1))


class ParagraphHold(unittest.TestCase):
    def setUp(self) -> None:
        self.hit = fictitious_hit()
        self.hits = (self.hit,)
        self.reader = citation.TagReader(self.hits)
        self.hold = hold.ParagraphHold[str](self.hits, PARAGRAPH_CONFIG, **citation_inputs())
        self.full = citation.render_citation(self.hit, pincite=NO_ANCHOR)
        self.short = citation.render_citation(self.hit, short=True)
        self.check = "tag_resolution"

    def feed(self, text: str) -> tuple[hold.Release, ...]:
        return self.hold.feed(self.reader.feed(text))

    def finish(self) -> tuple[hold.Release, ...]:
        return self.hold.feed(self.reader.finish()) + self.hold.finish()

    def rewrite(self, text: str) -> tuple[citation.Piece, ...]:
        reader = citation.TagReader(self.hits)
        return reader.feed(text) + reader.finish()

    def test_latch_releases_waiting_paragraphs_in_order_with_release_snapshots(self) -> None:
        self.assertEqual(self.feed("Fictitious background.\n\n"), ())
        self.assertEqual(self.feed("Withheld [SRC:1][SRC:9][SRC:?].\n\n"), ())
        self.assertEqual(self.hold.report.paragraphs_released, 0)
        self.assertEqual(self.hold.report.sentences_checked, 0)
        self.assertEqual(self.feed("Supported [SRC:1].\n"), ())
        first, second, third = self.feed("\n")
        self.assertEqual(first.text, "Fictitious background.\n\n")
        self.assertEqual(second.text, f"{notice.VERIFYING_PLACEHOLDER}\n\n")
        self.assertEqual(third.text, "Supported.\n\n")
        (placeholder,) = second.sentences
        self.assertEqual((placeholder.shown, placeholder.citations, placeholder.quotations), ("placeholder", (), ()))
        (supported,) = third.sentences
        placed = expected_placement(len("Supported"), " ", self.hit, form="full", pincite=NO_ANCHOR)
        self.assertEqual(supported.citations, (placed,))
        self.assertEqual([release.report.paragraphs_released for release in (first, second, third)], [1, 2, 3])
        self.assertEqual([release.report.sentences_checked for release in (first, second, third)], [1, 2, 3])
        self.assertEqual([release.report.source_claims for release in (first, second, third)], [0, 1, 2])
        self.assertEqual([release.report.source_claims_shown for release in (first, second, third)], [0, 0, 1])
        self.assertEqual(second.report.citations.full, 0)
        self.assertEqual(second.report.citations.resolved, 1)
        self.assertEqual(second.report.citations.pincites, {})
        self.assertEqual(second.report.citations.pincite_basis, {})
        self.assertEqual(second.report.citations.unpinciteable_lines, 0)
        self.assertEqual(second.report.citations.pincite_hits, ())
        self.assertEqual(third.report.citations.full, 1)
        self.assertEqual(third.report.citations.short, 0)
        self.assertEqual(third.report.citations.pincites, {"no_anchor": 1})
        self.assertEqual(third.report.citations.pincite_basis, {"passage": 1})
        self.assertEqual(third.report.citations.unpinciteable_lines, 1)
        self.assertEqual(third.report.citations.pincite_hits, (
            citation.PinciteHitCounts(self.hit.number, self.hit.chunk_id, {"no_anchor": 1}),
        ))
        self.assertEqual(third.report.checks[self.check], hold.CheckCounts(1, 0, 0))
        self.assertEqual(third.report.entries, (
            hold.HoldEntry(hold.Position(2, 1), self.check, "outside_final_set", (1, 9), (self.hit.chunk_id,), None),
            hold.HoldEntry(hold.Position(2, 1), self.check, "malformed", (1, 9), (self.hit.chunk_id,), None),
        ))
        (pending,) = self.hold.held_sentences
        self.assertEqual(pending.failures[self.check], (
            hold.CheckFailure("outside_final_set", (9,)), hold.CheckFailure("malformed", ()),
        ))
        self.assertEqual(self.finish(), ())
        final = self.hold.resolve()
        assert final is not None
        prefix = first.text + f"{notice.REMOVAL_NOTICE}\n\n"
        self.assertEqual(final.text, prefix + third.text)
        self.assertEqual(final.sentences[-1].citations, (replace(placed, offset=len(prefix) + placed.offset),))
        removed = final.sentences[1]
        self.assertEqual((removed.shown, removed.citations, removed.quotations), ("removed", (), ()))
        self.assertEqual(final.end, "complete")
        self.assertEqual(final.releases, ())
        self.assertEqual(final.report.checks[self.check], hold.CheckCounts(1, 0, 1))
        self.assertEqual(final.report.entries, tuple(replace(entry, end="removed") for entry in third.report.entries))
        self.assertEqual(second.report.entries[0].end, None)

    def test_screen_matches_release_trip_and_repaired_text_at_every_split(self) -> None:
        draft = (
            "  [SRC:1][SRC:1] Fictitious opening [SRC:1].\n\n"
            "Withheld [SRC:1][SRC:9][SRC:?].\n\n"
            "Supported [SRC:1].\n\n"
        )
        rewrite = "Earlier rewrite [SRC:1].\n  Later rewrite [SRC:1]."
        opening, support = " Fictitious opening.\n\n", "Supported.\n\n"
        placeholder = f"{opening}{notice.VERIFYING_PLACEHOLDER}\n\n"
        removal = f"{opening}{notice.REMOVAL_NOTICE}\n\n"
        repaired = " Fictitious opening.\n\nEarlier rewrite.\n  Later rewrite.\n\nSupported.\n\n"
        for split in range(len(draft) + 1):
            with self.subTest(split=split):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs())
                first, waiting, last = self.feed(draft[:split]) + self.feed(draft[split:]) + self.finish()
                self.assertEqual(screened, [opening, placeholder, removal, placeholder + support, removal + support])
                self.assertEqual(screened[0], first.text)
                self.assertEqual(screened[1], first.text + waiting.text)
                self.assertEqual(screened[3], first.text + waiting.text + last.text)
                self.assertEqual([cite.offset for cite in first.sentences[0].citations[:2]], [0, 0])
                last_screened_release = screened[-1]

                (held,) = self.hold.held_sentences
                position = held.sentence.position
                self.assertEqual(self.hold.model_text({position: rewrite}, screened=True), repaired)
                pieces, accepted = self.hold.check_rewrite(rewrite, held=held)
                self.assertTrue(accepted)
                final = self.hold.resolve({position: pieces})
                assert final is not None
                self.assertEqual((final.end, final.text), ("complete", repaired))
                self.assertEqual(screened[-1], final.text)

                tripped = self.hold.trip("Fictitious refusal.", separator="\n")
                self.assertEqual(last_screened_release, tripped.text)

    def test_a_mixed_paragraph_finishes_with_a_placeholder_and_settles_without_resolution(self) -> None:
        self.assertEqual(self.feed(" First claim. [SRC:9]  Second claim [SRC:1]. "), ())
        (release,) = self.finish()
        prefix = f" {notice.VERIFYING_PLACEHOLDER}  Second claim"
        self.assertEqual(release.text, prefix + ". ")
        self.assertEqual(release.sentences[-1].citations, (
            expected_placement(len(prefix), " ", self.hit, form="full", pincite=NO_ANCHOR),
        ))
        self.assertEqual(release.report.paragraphs_released, 1)
        self.assertEqual(release.report.sentences_checked, 2)
        self.assertEqual(release.report.source_claims, 2)
        self.assertEqual(release.report.entries[0].end, None)
        self.assertEqual(self.hold.report.checks[self.check], hold.CheckCounts(1, 0, 0))

    def test_first_shown_mention_carries_risk_after_a_withheld_mention(self) -> None:
        hit = replace(self.hit, risk=TREATMENT)
        reader = citation.TagReader((hit,))
        paragraph_hold = hold.ParagraphHold[object]((hit,), PARAGRAPH_CONFIG, **citation_inputs())
        self.assertEqual(paragraph_hold.feed(reader.feed("Fictitious withheld claim [SRC:1][SRC:9].\n\n")), ())
        held, shown, repeated = paragraph_hold.feed(reader.feed(
            "Fictitious shown claim [SRC:1].\n\nFictitious repeated claim [SRC:1].\n\n",
        ))
        self.assertEqual(held.text, notice.VERIFYING_PLACEHOLDER + "\n\n")
        self.assertEqual(held.report.citations.risk, {})
        self.assertEqual([entry.risk for entry in held.report.citations.entries], [None, None])
        full = citation.render_citation(hit, pincite=NO_ANCHOR)
        self.assertIn(citation.render_risk(TREATMENT), full)
        first_claim, second_claim = "Fictitious shown claim", "Fictitious repeated claim"
        short = citation.render_citation(hit, short=True)
        for release, claim, expected in (
            (shown, first_claim, expected_placement(len(first_claim), " ", hit, form="full", pincite=NO_ANCHOR)),
            (repeated, second_claim, expected_placement(len(second_claim), " ", hit, form="short", pincite=NO_ANCHOR)),
        ):
            self.assertEqual(release.text, claim + ".\n\n")
            (sentence,) = release.sentences
            self.assertEqual(sentence.citations, (expected,))
        self.assertEqual(repeated.report.citations.risk, {TREATMENT.state: 1})
        self.assertEqual([entry.risk for entry in repeated.report.citations.entries], [None, None, TREATMENT.state, None])
        self.assertEqual(paragraph_hold.feed(reader.finish()) + paragraph_hold.finish(), ())
        final = paragraph_hold.resolve()
        assert final is not None
        self.assertEqual(final.text, notice.REMOVAL_NOTICE + "\n\n" + shown.text + repeated.text)
        self.assertEqual(composed_text(final), f"{notice.REMOVAL_NOTICE}\n\n{first_claim} {full}.\n\n{second_claim} {short}.\n\n")
        self.assertEqual(final.report.citations, repeated.report.citations)

    def test_untagged_answer_releases_whole_at_finish_with_unfinished_tag_as_typed(self) -> None:
        first = "\n  Fictitious heading\n\n"
        last = "\nStill thinking [SRC:"
        self.assertEqual(self.feed(first), ())
        self.assertEqual(self.feed(last), ())
        (release,) = self.finish()
        self.assertEqual(release.text, first + last)
        self.assertEqual(release.report.paragraphs_released, 2)
        self.assertEqual(release.report.sentences_checked, 2)
        self.assertEqual(release.report.citations.tags, 0)
        self.assertEqual(self.hold.resolve(), hold.HoldResult(first + last, "complete", release.report, sentences=release.sentences))

    def test_all_tagged_sentences_held_returns_the_whole_answer_notice(self) -> None:
        self.assertEqual(self.feed("Fictitious preface.\n\nClaim [SRC:1][SRC:9].\nAnother [SRC:broken]."), ())
        self.assertEqual(self.finish(), ())
        final = self.hold.resolve({hold.Position(2, 2): None})
        assert final is not None
        self.assertEqual(final.text, notice.NOTHING_SURVIVES_NOTICE)
        self.assertEqual(final.end, "unverified")
        self.assertEqual(final.releases, ())
        self.assertEqual(final.sentences, ())
        self.assertEqual(final.report.paragraphs_released, 0)
        self.assertEqual(final.report.sentences_checked, 3)
        self.assertEqual(final.report.source_claims, 2)
        self.assertEqual(final.report.source_claims_shown, 0)
        self.assertEqual(final.report.kinds, {"source_claim": 0, "user_fact": 0, "analysis": 0})
        self.assertEqual(final.report.citations.tags, 3)
        self.assertEqual(final.report.citations.resolved, 1)
        self.assertEqual(final.report.citations.full + final.report.citations.short, 0)
        self.assertEqual(final.report.checks[self.check], hold.CheckCounts(2, 0, 2))
        self.assertEqual([entry.end for entry in final.report.entries], ["removed", "removed"])

    def test_a_checked_rewrite_opens_a_closed_latch_and_other_holds_are_removed(self) -> None:
        self.assertEqual(self.feed("Fictitious preface.\n\nFirst [SRC:9]. Second [SRC:?]."), ())
        self.assertEqual(self.finish(), ())
        final = self.hold.resolve({hold.Position(2, 1): self.rewrite("Corrected claim [SRC:1].")})
        assert final is not None
        self.assertEqual(final.end, "complete")
        first, second = final.releases
        self.assertEqual(first.text, "Fictitious preface.\n\n")
        self.assertEqual(second.text, f"Corrected claim. {notice.REMOVAL_NOTICE}")
        placed = expected_placement(len("Corrected claim"), " ", self.hit, form="full", pincite=NO_ANCHOR)
        self.assertEqual(second.sentences[0].citations, (placed,))
        self.assertEqual(final.text, first.text + second.text)
        self.assertEqual(final.sentences[1].citations, (replace(placed, offset=len(first.text) + placed.offset),))
        self.assertEqual(first.report.source_claims, 0)
        self.assertEqual(second.report, final.report)
        self.assertEqual(final.report.checks[self.check], hold.CheckCounts(2, 1, 1))
        self.assertEqual(final.report.citations.tags, 2)
        self.assertEqual(final.report.citations.full, 1)
        self.assertEqual(final.report.source_claims_shown, 1)

    def test_rewrites_use_full_forms_before_their_place_and_leave_shown_citations_intact(self) -> None:
        hit = replace(self.hit, risk=TREATMENT)
        self.hits = (hit,)
        self.reader = citation.TagReader(self.hits)
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
        full = citation.render_citation(hit, pincite=NO_ANCHOR)
        self.feed("Before [SRC:9]. Shown [SRC:1]. After [SRC:?].")
        (release,) = self.finish()
        final = self.hold.resolve({
            hold.Position(1, 1): self.rewrite("Earlier rewrite [SRC:1]."),
            hold.Position(1, 3): self.rewrite("Later rewrite [SRC:1]."),
        })
        assert final is not None
        self.assertEqual(
            composed_text(release), f"{notice.VERIFYING_PLACEHOLDER} Shown {full}. {notice.VERIFYING_PLACEHOLDER}",
        )
        self.assertEqual(composed_text(final), f"Earlier rewrite {full}. Shown {full}. Later rewrite {self.short}.")
        self.assertEqual(final.releases, ())
        self.assertEqual(final.report.citations.full, 2)
        self.assertEqual(final.report.citations.short, 1)
        self.assertEqual(final.report.citations.tags, release.report.citations.tags)
        self.assertEqual(final.report.citations.risk, {TREATMENT.state: 2})
        original = release.report.citations.entries
        self.assertEqual([entry.risk for entry in original], [None, TREATMENT.state, None])
        # Entries stay one per original tag; the rewrites' displayed risk is in the counts above.
        self.assertEqual(final.report.citations.entries, original)
        self.assertEqual(final.report.checks[self.check], hold.CheckCounts(2, 2, 0))

    def test_rewrite_strips_whitespace_outside_its_leading_and_trailing_citations(self) -> None:
        leading, trailing = "  ", " \t"
        original = "Fictitious held claim [SRC:?]."
        self.assertEqual(self.feed(leading + original + trailing), ())
        self.assertEqual(self.finish(), ())
        (held,) = self.hold.held_sentences
        body = " The fictitious lantern stayed lit"
        before_tail = " \t"
        rewrite = f"\n \t[SRC:1]{body}{before_tail}[SRC:1] \t\n  "
        pieces, accepted = self.hold.check_rewrite(rewrite, held=held)
        self.assertTrue(accepted)

        final = self.hold.resolve({held.sentence.position: pieces})
        assert final is not None
        start, end = len(leading), len(leading + body)
        expected = hold.SentenceSpan(start, end, "source_claim", "sentence", citations=(
            expected_placement(start, "", self.hit, form="full", pincite=NO_ANCHOR),
            expected_placement(end, before_tail, self.hit, form="short", pincite=NO_ANCHOR),
        ))
        self.assertEqual(final.text, leading + body + trailing)
        self.assertEqual(final.sentences, (expected,))
        self.assertEqual(composed_text(final), f"{leading}{self.full}{body}{before_tail}{self.short}{trailing}")

    def test_citation_spans_can_touch_at_a_zero_length_span(self) -> None:
        first = "The fictitious heading."
        tail = " The fictitious clerk entered."
        renderer = citation.CitationRenderer()
        parts = []
        sentences: tuple[tuple[str, kinds.SentenceKind], ...] = (
            (first, "analysis"), ("[SRC:1]", "source_claim"), (f" [SRC:1]{tail}", "source_claim"),
        )
        for text, kind in sentences:
            rendered = renderer.render(self.rewrite(text))
            parts.append(hold._sentence_display(rendered, kind, "sentence", (), ()))
        joined = hold._joined(parts)
        boundary = len(first)
        self.assertEqual(joined.text, first + tail)
        self.assertEqual(joined.sentences, (
            hold.SentenceSpan(0, boundary, "analysis", "sentence"),
            hold.SentenceSpan(boundary, boundary, "source_claim", "sentence", citations=(
                expected_placement(boundary, "", self.hit, form="full"),
            )),
            hold.SentenceSpan(boundary, len(first + tail), "source_claim", "sentence", citations=(
                expected_placement(boundary, " ", self.hit, form="short"),
            )),
        ))

    def test_citation_only_paragraph_is_released_on_resolution(self) -> None:
        self.assertEqual(self.feed("Fictitious held claim [SRC:?]."), ())
        self.assertEqual(self.finish(), ())
        final = self.hold.resolve({hold.Position(1, 1): self.rewrite("[SRC:1]")})
        assert final is not None
        (release,) = final.releases
        self.assertEqual(release.text, "")
        self.assertEqual(composed_text(release), self.full)
        self.assertEqual(release.sentences, final.sentences)

    def test_trip_separates_the_refusal_from_a_citation_only_paragraph(self) -> None:
        refusal, separator = "Fictitious refusal.", "\n\n"
        for trailing in ("", "\n\n"):
            with self.subTest(trailing=trailing):
                paragraph = hold.ParagraphHold[str](self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                (first,) = paragraph.feed(self.rewrite("[SRC:1]" + trailing)) + paragraph.finish()
                self.assertEqual(first.text, trailing)
                self.assertEqual(composed_text(first), self.full + trailing)
                result = paragraph.trip(refusal, separator=separator)
                (release,) = result.releases
                self.assertEqual((result.text, result.refusal), (trailing, refusal))
                self.assertEqual(release.text, separator + refusal)
                self.assertEqual(release.sentences, ())
                self.assertEqual(composed_text(result), self.full + trailing)

    def test_trip_discards_waiting_paragraphs_and_the_unfinished_tail(self) -> None:
        self.assertEqual(self.feed("Fictitious held [SRC:9].\n\nAnother [SRC:1]."), ())
        refusal = "Fictitious refusal."
        result = self.hold.trip(refusal, separator="\n\n")
        self.assertEqual((result.text, result.refusal, result.sentences), ("", refusal, ()))
        (release,) = result.releases
        self.assertEqual((release.text, release.sentences), (refusal, ()))
        self.assertNotIn(refusal, repr(result))
        self.assertEqual(result.end, "tripped")
        self.assertEqual(result.report.paragraphs_released, 0)
        self.assertEqual(result.report.citations.tags, 0)
        self.assertEqual(result.report.sentences_checked, 0)
        self.assertEqual(self.hold.held_sentences, ())

    def test_screen_refusal_preserves_earlier_releases_from_the_same_feed(self) -> None:
        inputs: list[str] = []
        opening = "Fictitious opening [SRC:1].\n\n"
        screened_opening = "Fictitious opening.\n\n"
        attempted = screened_opening + f"{notice.VERIFYING_PLACEHOLDER} Fictitious second claim.\n\n"

        def screen(text: str) -> str | None:
            inputs.append(text)
            return "fixture release refusal" if text == attempted else None

        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screen), **citation_inputs())
        (shown,) = self.feed(opening + "Fictitious failed claim [SRC:?]. Fictitious second claim [SRC:1].\n\n"
                             + "Fictitious later paragraph [SRC:1].\n\n")
        self.assertEqual(inputs, [screened_opening, attempted])
        self.assertEqual(shown.text, "Fictitious opening.\n\n")
        (sentence,) = shown.sentences
        self.assertEqual(sentence.citations, (
            expected_placement(len("Fictitious opening"), " ", self.hit, form="full", pincite=NO_ANCHOR),
        ))
        self.assertEqual(self.hold.refusal, "fixture release refusal")
        self.assertEqual(self.finish(), ())
        tripped = self.hold.trip("Fictitious refusal.", separator="\n")
        self.assertEqual((tripped.text, tripped.refusal), (shown.text, "Fictitious refusal."))
        self.assertEqual(tripped.report.paragraphs_released, 1)

    def test_screen_withholds_a_paragraph_whose_removal_form_it_refuses(self) -> None:
        """A trip shows released placeholders as removal notices, so that form must pass before release."""

        opening = "Fictitious opening [SRC:1].\n\n"
        removed = f"Fictitious opening.\n\n{notice.REMOVAL_NOTICE} Fictitious second claim.\n\n"
        self.hold = hold.ParagraphHold(
            self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, lambda displayed: "fixture removal refusal" if displayed == removed else None),
            **citation_inputs(),
        )
        (shown,) = self.feed(opening + "Fictitious failed claim [SRC:?]. Fictitious second claim [SRC:1].\n\n")
        self.assertEqual(self.hold.refusal, "fixture removal refusal")
        self.assertEqual(self.hold.report.paragraphs_released, 1)
        tripped = self.hold.trip("Fictitious refusal.", separator="\n")
        self.assertEqual((tripped.text, tripped.refusal), (shown.text, "Fictitious refusal."))
        self.assertNotIn(notice.REMOVAL_NOTICE, tripped.text)

    def test_screen_can_refuse_the_whole_untagged_release(self) -> None:
        text = "Fictitious opening.\n\nFictitious ending."
        self.hold = hold.ParagraphHold(
            self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, lambda displayed: "fixture refusal" if displayed == text else None), **citation_inputs(),
        )
        self.assertEqual(self.feed(text), ())
        self.assertEqual(self.finish(), ())
        self.assertEqual(self.hold.refusal, "fixture refusal")
        self.assertEqual(self.hold.report.paragraphs_released, 0)

    def test_screen_refuses_resolution_with_the_rewrite_and_removal_as_displayed(self) -> None:
        inputs: list[str] = []
        opening = "Fictitious opening [SRC:1].\n\n"
        rewrite = "Fictitious checked rewrite [SRC:1]."
        screened_opening = "Fictitious opening.\n\n"
        attempted = screened_opening + f"Fictitious checked rewrite. {notice.REMOVAL_NOTICE}\n"

        def screen(text: str) -> str | None:
            inputs.append(text)
            return "fixture resolution refusal" if text == attempted else None

        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screen), **citation_inputs())
        (first,) = self.feed(opening + "Fictitious first claim [SRC:9]. Fictitious second claim [SRC:?].\n")
        (second,) = self.finish()
        self.assertEqual(self.hold.report, second.report)
        self.assertIsNone(self.hold.resolve({hold.Position(2, 1): self.rewrite(rewrite)}))
        self.assertEqual(inputs, [
            screened_opening,
            screened_opening + f"{notice.VERIFYING_PLACEHOLDER} {notice.VERIFYING_PLACEHOLDER}\n",
            screened_opening + f"{notice.REMOVAL_NOTICE} {notice.REMOVAL_NOTICE}\n",
            attempted,
        ])
        self.assertEqual(self.hold.refusal, "fixture resolution refusal")
        self.assertEqual(self.hold.report, second.report)
        tripped = self.hold.trip("Fictitious refusal.", separator="\n")
        self.assertEqual(
            (tripped.text, tripped.refusal),
            (first.text + second.text.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE), "Fictitious refusal."),
        )

    def test_trip_removes_shown_placeholders_and_discards_the_checked_unreleased_tail(self) -> None:
        (shown,) = self.feed("Shown [SRC:1]. Held [SRC:9].\n\n")
        self.assertEqual(self.feed("Fictitious discarded claim [SRC:1].\n"), ())
        result = self.hold.trip("Fictitious refusal.", separator="\n\n")
        (refusal,) = result.releases
        self.assertEqual(refusal.text, "\n\nFictitious refusal.")
        self.assertEqual(refusal.report, shown.report)
        self.assertEqual(result.text, shown.text.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE))
        self.assertEqual(result.refusal, "Fictitious refusal.")
        self.assertEqual(result.report.paragraphs_released, 1)
        self.assertEqual(result.report.sentences_checked, 2)
        self.assertEqual(result.report.citations.tags, 2)
        self.assertEqual(result.report.checks[self.check], hold.CheckCounts(1, 0, 1))

    def test_separator_runs_survive_trip_and_resolution_once(self) -> None:
        opening = "Fictitious lantern glowed [SRC:1], [SRC:1].\n\n"
        held = "Fictitious claim failed [SRC:1] and [SRC:1][SRC:9].\n\n"
        tail = "Fictitious discarded claim [SRC:1] and [SRC:1].\n\n"
        refusal = "Fictitious refusal."
        expected = citation.SeparatorRunCounts(punctuation=1)
        for end in ("tripped", "complete"):
            with self.subTest(end=end):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(
                    self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, lambda text: refusal if "Fictitious discarded claim" in text else None),
                    **citation_inputs(),
                )
                (released,) = self.feed(opening)
                self.assertEqual(released.text, "Fictitious lantern glowed,.\n\n")
                self.assertEqual(released.report.citations.separator_runs, expected)
                (waiting,) = self.feed(held)
                self.assertEqual(waiting.text, notice.VERIFYING_PLACEHOLDER + "\n\n")
                self.assertEqual(waiting.sentences[0].shown, "placeholder")
                self.assertEqual(waiting.report.citations.separator_runs, expected)

                final: hold.HoldResult | None
                if end == "tripped":
                    self.assertEqual(self.feed(tail), ())
                    self.assertEqual(self.hold.refusal, refusal)
                    final = self.hold.trip(refusal, separator="\n")
                    (refusal_release,) = final.releases
                    self.assertEqual(refusal_release.report.citations.separator_runs, expected)
                else:
                    self.assertEqual(self.finish(), ())
                    final = self.hold.resolve()

                assert final is not None
                self.assertEqual(final.end, end)
                self.assertEqual(final.text, released.text + notice.REMOVAL_NOTICE + "\n\n")
                self.assertEqual(final.sentences[1].shown, "removed")
                self.assertEqual(final.report.citations.separator_runs, expected)

    def test_separator_runs_count_the_delivered_rewrite(self) -> None:
        (released,) = self.feed(
            "Fictitious lantern glowed [SRC:1]; [SRC:1]. "
            "Fictitious claim failed [SRC:1], [SRC:1], [SRC:1][SRC:9].\n\n",
        )
        self.assertEqual(released.text, f"Fictitious lantern glowed;. {notice.VERIFYING_PLACEHOLDER}\n\n")
        self.assertEqual(released.report.citations.separator_runs, citation.SeparatorRunCounts(punctuation=1))
        self.assertEqual(self.finish(), ())
        (held,) = self.hold.held_sentences
        pieces, accepted = self.hold.check_rewrite("Fictitious lantern remained lit [SRC:1] and [SRC:1].", held=held)
        self.assertTrue(accepted)
        final = self.hold.resolve({held.sentence.position: pieces})
        assert final is not None
        self.assertEqual(final.end, "complete")
        self.assertEqual(final.text, "Fictitious lantern glowed;. Fictitious lantern remained lit and.\n\n")
        self.assertEqual(final.report.checks[self.check], hold.CheckCounts(1, 1, 0))
        self.assertEqual(final.report.citations.separator_runs, citation.SeparatorRunCounts(punctuation=1, word=1))

    def test_bounded_entries_preserve_counts_positions_and_redact_original_text(self) -> None:
        limit = hold.HOLD_ENTRY_LIMIT
        sentinel = "Fictitious confidential sentence"
        self.feed(f"{sentinel} [SRC:concealed wording].\n" * (limit + 1))
        self.assertEqual(self.finish(), ())
        final = self.hold.resolve()
        assert final is not None
        self.assertEqual(final.report.sentences_checked, limit + 1)
        self.assertEqual(final.report.checks[self.check], hold.CheckCounts(limit + 1, 0, limit + 1))
        self.assertTrue(final.report.entries_truncated)
        self.assertEqual(
            tuple(entry.position for entry in final.report.entries),
            tuple(hold.Position(1, sentence) for sentence in range(1, limit + 1)),
        )
        for record in (final, final.report, self.hold.held_sentences):
            self.assertNotIn(sentinel, repr(record))
            self.assertNotIn("concealed wording", repr(record))
        for field in ("sentences_checked", "source_claims"):
            with self.assertRaises(FrozenInstanceError):
                setattr(final.report, field, 0)

    def test_unsupported_release_unit_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported release_unit"):
            hold.ParagraphHold(self.hits, dict(PARAGRAPH_CONFIG, release_unit="fictitious_unit"), **citation_inputs())

    def test_lean_report_counts_cascaded_removals_past_the_entry_limit(self) -> None:
        following = hold.HOLD_ENTRY_LIMIT + 1
        draft = (
            "The lantern room is lit [SRC:1].\n\n"
            "The clerk kept a list [SRC:?].\n"
            + "In other words, the clerk wrote a list.\n" * following
            + "1. Check the lantern.\n2. Shut the door.\n"
            "First, lock the door.\nSecond, hang up the key.\n"
            "Put differently, the clerk put the key away [SRC:9].\n"
            "The clerk closed the log.\nThat is, the log was put away.\n\n"
        )
        opening, release = self.feed(draft)
        self.assertEqual(opening.report.lean_rule, lean.LEAN_RULE)
        zeros = dict.fromkeys(lean.LEAN_SHAPES, 0)
        self.assertEqual((opening.report.lean.read, opening.report.lean.removed), (zeros, zeros))
        reads = {"restatement": following + 2, "list_item": 2, "ordinal": 2}
        self.assertEqual((release.report.lean.read, release.report.lean.removed), (reads, zeros))
        self.assertEqual(self.finish(), ())

        final = self.hold.resolve()
        assert final is not None
        report = final.report
        removals = {"restatement": following, "list_item": 2, "ordinal": 2}
        self.assertEqual(report.lean_rule, lean.LEAN_RULE)
        self.assertEqual((report.lean.read, report.lean.removed), (reads, removals))
        self.assertEqual(sum(removals.values()), sum(span.reason == notice.LEANED_ON_REMOVED for span in final.sentences))
        self.assertEqual(report.sentences, hold.CheckCounts(2, 0, 2))
        self.assertEqual(report.entries, tuple(replace(entry, end="removed") for entry in release.report.entries))
        self.assertFalse(report.entries_truncated)
        self.assertEqual(release.report.lean.removed, zeros)
        self.assertIsInstance(report.lean.read, MappingProxyType)
        self.assertIsInstance(report.lean.removed, MappingProxyType)

    def test_analysis_removal_waits_for_the_latch_and_records_one_reason_at_every_split(self) -> None:
        broken = "The fictitious log gave $1,725 and cited Rule 77.\n\n"
        passed = "The passage supports this [SRC:1].\n\n"
        removal = notice.REMOVAL_NOTICE + "\n\n"
        expected_entry = hold.HoldEntry(hold.Position(1, 1), "analysis_rule", "figure", (), (), "removed")
        for offset in range(len(broken) + 1):
            with self.subTest(offset=offset):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs())
                self.assertEqual(self.feed(broken[:offset]) + self.feed(broken[offset:]), ())
                self.assertEqual(screened, [])
                self.assertEqual(self.hold.held_sentences, ())
                self.assertEqual(self.hold.report.checks["analysis_rule"], hold.CheckCounts(0, 0, 0))

                first, second = self.feed(passed)
                self.assertEqual(screened, [removal + "The passage supports this.\n\n"])
                self.assertEqual(first.text, removal)
                self.assertEqual(first.report.entries, (expected_entry,))
                self.assertEqual(first.sentences[0].reason, "figure_without_passage")
                self.assertEqual(first.report.checks["analysis_rule"], hold.CheckCounts(0, 0, 1))
                self.assertEqual(first.report.kind_rule, kinds.KIND_RULE)
                self.assertEqual(first.report.kinds, {"source_claim": 0, "user_fact": 0, "analysis": 1})
                self.assertEqual(second.report.kinds, {"source_claim": 1, "user_fact": 0, "analysis": 1})
                self.assertEqual(self.hold.held_sentences, ())
                self.assertEqual(self.finish(), ())
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual((final.text, final.end, final.report), (first.text + second.text, "complete", second.report))

    def test_untagged_answer_releases_whole_with_its_immediate_removals(self) -> None:
        reasoning = "That might explain the delay.\n\n"
        screened: list[str] = []
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs())
        self.assertEqual(self.feed(reasoning + "There were 19 unused lanterns."), ())
        (release,) = self.finish()
        expected = reasoning + notice.REMOVAL_NOTICE
        self.assertEqual(screened, [expected])
        self.assertEqual(release.text, expected)
        self.assertEqual(release.report.kinds, {"source_claim": 0, "user_fact": 0, "analysis": 2})
        self.assertEqual(self.hold.held_sentences, ())
        self.assertEqual(self.hold.resolve(), hold.HoldResult(expected, "complete", release.report, sentences=release.sentences))

    def test_restatement_is_removed_after_a_removed_sentence_across_a_paragraph_break(self) -> None:
        supported = "The passage describes the lantern [SRC:1].\n\n"
        draft = (
            "The fictitious ledger lists 19 lanterns.\n\n"
            "In other words, the ledger lists lanterns.\n"
            "The lantern was missing [SRC:9].\n" + supported
        )
        removed = notice.REMOVAL_NOTICE
        prefix = f"{removed}\n\n{removed}\n"
        shown = supported.replace(" [SRC:1]", "")
        screened_support = "The passage describes the lantern.\n\n"
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs())
                first, second = self.feed(draft[:offset]) + self.feed(draft[offset:])
                self.assertEqual(first.text, f"{removed}\n\n")
                self.assertEqual(second.text, f"{removed}\n{notice.VERIFYING_PLACEHOLDER}\n{shown}")
                self.assertEqual(screened, [
                    f"{prefix}{notice.VERIFYING_PLACEHOLDER}\n{screened_support}",
                    f"{prefix}{removed}\n{screened_support}",
                ])
                span = second.sentences[0]
                self.assertEqual((span.shown, span.reason, span.citations, span.quotations), (
                    "removed", notice.LEANED_ON_REMOVED, (), (),
                ))
                self.assertEqual(self.finish(), ())
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual(screened[-1], f"{prefix}{removed}\n{screened_support}")
                self.assertEqual((final.end, final.text), ("complete", f"{prefix}{removed}\n{shown}"))
                self.assertEqual(final.sentences[1].reason, notice.LEANED_ON_REMOVED)
                tripped = self.hold.trip("Fictitious refusal.", separator="\n")
                self.assertEqual((tripped.text, tripped.sentences), (final.text, final.sentences))

    def test_restatement_after_a_kept_sentence_is_shown(self) -> None:
        restatement = "That is, the room has light."
        draft = "The lantern room is lit [SRC:1]. " + restatement
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                self.assertEqual(self.feed(draft[:offset]) + self.feed(draft[offset:]), ())
                (release,) = self.finish()
                span = release.sentences[1]
                self.assertEqual(release.text[span.start:span.end], restatement)
                self.assertEqual((span.shown, span.reason), ("sentence", None))

    def test_removed_restatement_keeps_its_own_failure_reason_and_takes_no_repair_slot(self) -> None:
        draft = (
            "The fictitious ledger lists 19 lanterns. "
            "Put differently, the ledger lists lanterns [SRC:9]. "
            "The lantern room is lit [SRC:1]."
        )
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                self.assertEqual(self.feed(draft[:offset]) + self.feed(draft[offset:]), ())
                (release,) = self.finish()
                self.assertEqual(self.hold.held_sentences, ())
                self.assertEqual(self.hold.repairable_sentences, ())
                span = release.sentences[1]
                self.assertEqual((span.shown, span.reason), ("removed", "source_not_found"))
                entry = release.report.entries[1]
                self.assertEqual((entry.position, entry.check, entry.end), (hold.Position(1, 2), self.check, "removed"))
                self.assertEqual(span.reason, notice.removal_reason(entry.check, entry.reason))

    def test_answer_with_only_a_lean_removed_source_claim_resolves_unverified(self) -> None:
        draft = (
            "The fictitious ledger lists 19 lanterns.\n\n"
            "Stated differently, the ledger lists lanterns [SRC:1].\n\n"
        )
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs())
                self.assertEqual(self.feed(draft[:offset]) + self.feed(draft[offset:]), ())
                self.assertEqual(self.finish(), ())
                self.assertEqual(self.hold.held_sentences, ())
                self.assertEqual(screened, [])
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual((final.end, final.text, final.releases, final.sentences), (
                    "unverified", notice.NOTHING_SURVIVES_NOTICE, (), (),
                ))
                self.assertEqual(screened, [notice.NOTHING_SURVIVES_NOTICE])
                self.assertEqual((final.report.source_claims, final.report.source_claims_shown), (1, 0))

    def test_waiting_restatement_chain_follows_the_held_sentence_at_resolution(self) -> None:
        supported = "The lantern room is lit [SRC:1].\n\n"
        restatement = "In other words, the clerk listed the lanterns [SRC:1]."
        follow_on = "That is, the list records the lanterns."
        draft = f"The clerk listed the lanterns [SRC:9].\n{restatement} {follow_on}\n{supported}"
        rewrite = "The clerk kept a list [SRC:1]."
        placeholder, removed = notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE
        pending = f"{placeholder}\n{placeholder} {placeholder}\n"
        gone = f"{removed}\n{removed} {removed}\n"
        shown_support = supported.replace(" [SRC:1]", "")
        screened_support = "The lantern room is lit.\n\n"
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs())
                (release,) = self.feed(draft[:offset]) + self.feed(draft[offset:])
                self.assertEqual(release.text, pending + shown_support)
                self.assertEqual(screened, [pending + screened_support, gone + screened_support])
                for span in release.sentences[1:3]:
                    self.assertEqual((span.shown, span.reason, span.citations, span.quotations), ("placeholder", None, (), ()))
                (held,) = self.hold.held_sentences
                self.assertEqual(self.hold.repairable_sentences, (held,))
                self.assertEqual(held.sentence.position, hold.Position(1, 1))
                self.assertEqual(self.finish(), ())

                final = self.hold.resolve()
                assert final is not None
                self.assertEqual((final.end, final.text), ("complete", gone + shown_support))
                self.assertEqual(screened[-1], gone + screened_support)
                self.assertEqual(tuple((span.shown, span.reason) for span in final.sentences[1:3]), (
                    ("removed", notice.LEANED_ON_REMOVED), ("removed", notice.LEANED_ON_REMOVED),
                ))

                final = self.hold.resolve({held.sentence.position: self.rewrite(rewrite)})
                assert final is not None
                repaired = f"{rewrite}\n{restatement} {follow_on}\n{supported}"
                self.assertEqual((final.end, final.text), ("complete", repaired.replace(" [SRC:1]", "")))
                self.assertEqual(screened[-1], (
                    "The clerk kept a list.\n"
                    "In other words, the clerk listed the lanterns. That is, the list records the lanterns.\n"
                    "The lantern room is lit.\n\n"
                ))
                self.assertEqual(tuple((span.shown, span.reason) for span in final.sentences[1:3]), (
                    ("sentence", None), ("sentence", None),
                ))
                self.assertEqual(final.sentences[1].citations[0].form, "short")

    def test_held_restatement_loses_its_accepted_rewrite_and_keeps_its_own_reason(self) -> None:
        draft = (
            "The fictitious clerk kept a list [SRC:?]. "
            "Put another way, the clerk recorded the lanterns [SRC:9]. "
            "The lantern room is lit [SRC:1]."
        )
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                self.assertEqual(self.feed(draft[:offset]) + self.feed(draft[offset:]), ())
                (release,) = self.finish()
                antecedent, dependent = self.hold.repairable_sentences
                self.assertEqual(release.sentences[1].shown, "placeholder")
                rewrite, accepted = self.hold.check_rewrite("The clerk recorded the lanterns [SRC:1].", held=dependent)
                self.assertTrue(accepted)
                final = self.hold.resolve({antecedent.sentence.position: None, dependent.sentence.position: rewrite})
                assert final is not None
                removed = notice.REMOVAL_NOTICE
                self.assertEqual(final.text, f"{removed} {removed} The lantern room is lit.")
                self.assertEqual((final.sentences[1].shown, final.sentences[1].reason), ("removed", "source_not_found"))
                self.assertEqual(final.report.entries[1].end, "removed")

    def test_waiting_source_claim_releases_only_after_its_antecedent_is_repaired(self) -> None:
        question = "I waited 14 days."
        restatement = "Stated differently, the ledger records the wait [SRC:1]."
        draft = f"I waited 14 days and paid $750.\n\n{restatement}\n\n"
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs(messages=(question,)))
                self.assertEqual(self.feed(draft[:offset]) + self.feed(draft[offset:]), ())
                self.assertEqual(self.finish(), ())
                self.assertEqual(screened, [])
                (held,) = self.hold.repairable_sentences
                self.assertEqual(held.kind, "user_fact")
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual((final.end, final.text, final.releases), ("unverified", notice.NOTHING_SURVIVES_NOTICE, ()))

                final = self.hold.resolve({held.sentence.position: self.rewrite(question)})
                assert final is not None
                screened_answer = f"{question}\n\n{restatement}\n\n"
                self.assertEqual(screened, [
                    notice.NOTHING_SURVIVES_NOTICE, "I waited 14 days.\n\nStated differently, the ledger records the wait.\n\n",
                ])
                self.assertEqual((final.end, final.text), ("complete", screened_answer.replace(" [SRC:1]", "")))
                first, second = final.releases
                self.assertEqual(first.text + second.text, final.text)
                (span,) = second.sentences
                self.assertEqual((span.shown, span.reason, span.citations[0].form), ("sentence", None, "full"))

    def test_trip_removes_a_released_waiting_restatement(self) -> None:
        supported = "The lantern room is lit [SRC:1].\n\n"
        draft = f"{supported}The ledger was misplaced [SRC:?].\nThat is, the clerk lost the ledger.\n\n"
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                first, second = self.feed(draft[:offset]) + self.feed(draft[offset:])
                placeholder = notice.VERIFYING_PLACEHOLDER
                self.assertEqual(second.text, f"{placeholder}\n{placeholder}\n\n")
                tripped = self.hold.trip("Fictitious refusal.", separator="\n")
                removed = notice.REMOVAL_NOTICE
                self.assertEqual(tripped.text, f"{first.text}{removed}\n{removed}\n\n")
                self.assertEqual((tripped.sentences[-1].shown, tripped.sentences[-1].reason), ("removed", notice.LEANED_ON_REMOVED))

    def test_items_are_removed_when_their_lead_in_is_removed_at_release(self) -> None:
        lead = "The fictitious ledger lists 19 lanterns.\n\n"
        supported = "The lantern room is lit [SRC:1].\n\n"
        for items in (("1. Check the lantern.", "2. Shut the door.", "3. Hang up the key."), ("First, check the lantern.",)):
            draft = lead + "\n".join(items) + "\n\n" + supported
            for offset in range(len(draft) + 1):
                with self.subTest(items=items, offset=offset):
                    self.reader = citation.TagReader(self.hits)
                    self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                    first, listing, last = self.feed(draft[:offset]) + self.feed(draft[offset:])
                    removed = notice.REMOVAL_NOTICE
                    self.assertEqual(first.text, f"{removed}\n\n")
                    self.assertEqual(listing.text, "\n".join([removed] * len(items)) + "\n\n")
                    self.assertEqual(tuple((span.shown, span.reason) for span in listing.sentences), (
                        ("removed", notice.LEANED_ON_REMOVED),
                    ) * len(items))
                    self.assertEqual(last.text, supported.replace(" [SRC:1]", ""))
                    self.assertEqual(self.hold.held_sentences, ())
                    self.assertEqual(self.finish(), ())

    def test_items_follow_a_held_lead_in_at_resolution(self) -> None:
        lead = "The clerk listed the lanterns [SRC:9].\n\n"
        supported = "The lantern room is lit [SRC:1].\n\n"
        rewrite = "The clerk kept a list [SRC:1]."
        for item in ("1. Check the lantern.", "First, check the lantern."):
            draft = f"{lead}{item}\n\n{supported}"
            for offset in range(len(draft) + 1):
                with self.subTest(item=item, offset=offset):
                    self.reader = citation.TagReader(self.hits)
                    self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                    first, listing, last = self.feed(draft[:offset]) + self.feed(draft[offset:])
                    self.assertEqual((first.text, listing.text), (f"{notice.VERIFYING_PLACEHOLDER}\n\n",) * 2)
                    (span,) = listing.sentences
                    self.assertEqual((span.shown, span.reason), ("placeholder", None))
                    (held,) = self.hold.repairable_sentences
                    self.assertEqual(held.sentence.position, hold.Position(1, 1))
                    self.assertEqual(self.finish(), ())

                    final = self.hold.resolve()
                    assert final is not None
                    self.assertEqual(final.text, f"{notice.REMOVAL_NOTICE}\n\n" * 2 + last.text)
                    self.assertEqual((final.sentences[1].shown, final.sentences[1].reason), ("removed", notice.LEANED_ON_REMOVED))

                    final = self.hold.resolve({held.sentence.position: self.rewrite(rewrite)})
                    assert final is not None
                    self.assertEqual(final.text, f"{rewrite.replace(' [SRC:1]', '')}\n\n{item}\n\n{last.text}")
                    self.assertEqual((final.sentences[1].shown, final.sentences[1].reason), ("sentence", None))

    def test_second_ordinal_survives_a_removed_follow_on_sentence(self) -> None:
        lead = "The clerk checked the lanterns.\n"
        first = "First, the lanterns were indoors."
        second = "Second, the doors were locked."
        supported = "The passage describes the room [SRC:1].\n\n"
        draft = f"{lead}{first} The ledger lists 19 lanterns.\n{second}\n{supported}"
        expected = f"{lead}{first} {notice.REMOVAL_NOTICE}\n{second}\n" + supported.replace(" [SRC:1]", "")
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                (release,) = self.feed(draft[:offset]) + self.feed(draft[offset:])
                self.assertEqual(release.text, expected)
                follow_on, later = release.sentences[2:4]
                self.assertEqual((follow_on.shown, follow_on.reason), ("removed", "figure_without_passage"))
                self.assertEqual((later.shown, later.reason), ("sentence", None))
                self.assertEqual(self.finish(), ())
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual((final.end, final.text, final.sentences), ("complete", expected, release.sentences))

    def test_list_under_a_kept_lead_in_is_shown_as_checked(self) -> None:
        lead = "The clerk listed the closing tasks [SRC:1].\n\n"
        listing = "1. Check the lantern.\n2. Shut the door.\n\n"
        draft = lead + listing
        expected = lead.replace(" [SRC:1]", "") + listing
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs())
                first, second = self.feed(draft[:offset]) + self.feed(draft[offset:])
                self.assertEqual(first.text + second.text, expected)
                self.assertEqual(tuple((span.shown, span.reason) for span in second.sentences), (("sentence", None),) * 2)
                self.assertEqual(self.hold.held_sentences, ())
                self.assertEqual(self.finish(), ())
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual((final.end, final.text, final.releases), ("complete", expected, ()))

    def test_analysis_repair_on_holds_each_analysis_rule_reason_for_the_release(self) -> None:
        """Hold each analysis-rule break as the placeholder at its paragraph's release under E57."""
        breaks = {
            "figure": "The fictitious log charged $719.",
            "quotation": "The fictitious log quoted “a dusty lantern” from memory.",
            "citation": "The fictitious log cites Rule 77.",
            "case": "Under Fictitious Brass v. Lantern, the watch can end.",
        }
        placeholder = notice.VERIFYING_PLACEHOLDER
        for reason, broken in breaks.items():
            with self.subTest(reason=reason):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, {**PARAGRAPH_CONFIG, ANALYSIS_REPAIR: "on"}, **citation_inputs())
                self.assertEqual(self.feed(broken + "\n\n"), ())
                (pending,) = self.hold.held_sentences
                self.assertEqual(pending.failures, {"analysis_rule": (hold.CheckFailure(reason, ()),)})

                release, supported = self.feed("The passage supports this [SRC:1].\n\n")
                self.assertEqual(release.text, placeholder + "\n\n")
                self.assertEqual(release.sentences, (hold.SentenceSpan(0, len(placeholder), "analysis", "placeholder"),))
                self.assertEqual(release.report.analysis_repair, "on")
                self.assertEqual(release.report.checks["analysis_rule"], hold.CheckCounts(1, 0, 0))
                self.assertEqual(release.report.entries, (
                    hold.HoldEntry(hold.Position(1, 1), "analysis_rule", reason, (), (), None),
                ))
                self.assertEqual(supported.text, "The passage supports this.\n\n")

    def test_analysis_repair_on_releases_an_untagged_answer_at_resolution(self) -> None:
        """Release an untagged answer holding an E57 break at its resolution, by the rewrite checks."""
        broken = "The fictitious log charged $719."
        cases = (
            ("tagged", "The passage describes the charge [SRC:1].", f"The passage describes the charge {self.full}."),
            ("clean untagged", "The fictitious log describes a charge.", "The fictitious log describes a charge."),
            ("empty", "", None),
            ("detail retained", broken, None),
        )
        for label, text, expected in cases:
            with self.subTest(rewrite=label):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, {**PARAGRAPH_CONFIG, ANALYSIS_REPAIR: "on"}, **citation_inputs())
                self.assertEqual(self.feed(broken), ())
                self.assertEqual(self.finish(), ())
                (pending,) = self.hold.held_sentences
                position = pending.sentence.position
                pieces, accepted = self.hold.check_rewrite(text, held=pending)
                self.assertEqual(accepted, expected is not None)
                if not accepted and text:
                    with self.assertRaisesRegex(ValueError, "rewrite that did not pass the gate"):
                        self.hold.resolve({position: pieces})
                    final = self.hold.resolve({position: None})
                else:
                    final = self.hold.resolve({position: pieces})
                assert final is not None
                (release,) = final.releases
                shown = expected if expected is not None else notice.REMOVAL_NOTICE
                self.assertEqual((final.end, composed_text(final), composed_text(release)), ("complete", shown, shown))
                self.assertEqual((final.report.analysis_repair, release.report.analysis_repair), ("on", "on"))
                self.assertEqual(final.report.checks["analysis_rule"], hold.CheckCounts(1, int(accepted), int(not accepted)))
                (entry,) = final.report.entries
                self.assertEqual((entry.reason, entry.end), ("figure", "repaired" if accepted else "removed"))
                (span,) = final.sentences
                self.assertEqual(span.reason, None if accepted else "figure_without_passage")

    def test_analysis_repair_off_removes_the_same_break_at_finish(self) -> None:
        """Keep the at-once removal and the finish's release under E57's off arm."""
        self.hold = hold.ParagraphHold(self.hits, {**PARAGRAPH_CONFIG, ANALYSIS_REPAIR: "off"}, **citation_inputs())
        self.assertEqual(self.feed("The fictitious log charged $719."), ())
        (release,) = self.finish()
        self.assertEqual(self.hold.held_sentences, ())
        self.assertEqual(release.text, notice.REMOVAL_NOTICE)
        self.assertEqual(release.sentences, (hold.SentenceSpan(
            0, len(notice.REMOVAL_NOTICE), "analysis", "removed", reason="figure_without_passage",
        ),))
        self.assertEqual(release.report.analysis_repair, "off")
        self.assertEqual(release.report.checks["analysis_rule"], hold.CheckCounts(0, 0, 1))
        self.assertEqual(release.report.entries, (
            hold.HoldEntry(hold.Position(1, 1), "analysis_rule", "figure", (), (), "removed"),
        ))
        self.assertEqual(self.hold.resolve(), hold.HoldResult(
            release.text, "complete", release.report, sentences=release.sentences,
        ))

    def test_paraphrase_pincite_requires_an_admitted_arm(self) -> None:
        missing = {key: value for key, value in PARAGRAPH_CONFIG.items() if key != PARAPHRASE_PINCITE}
        for config in (missing, {**PARAGRAPH_CONFIG, PARAPHRASE_PINCITE: "fixture-arm"}):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "unsupported paraphrase_pincite"):
                hold.ParagraphHold(self.hits, config, **citation_inputs())

    def test_analysis_repair_requires_an_admitted_arm(self) -> None:
        """Refuse missing and unsupported values of E57's research setting."""
        missing = {key: value for key, value in PARAGRAPH_CONFIG.items() if key != ANALYSIS_REPAIR}
        for config in (missing, {**PARAGRAPH_CONFIG, ANALYSIS_REPAIR: "fixture-arm"}):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "unsupported analysis_repair"):
                hold.ParagraphHold(self.hits, config, **citation_inputs())

    def test_analysis_rule_only_holds_follow_other_holds_in_model_order(self) -> None:
        """Keep a sentence with a citation failure ahead of holds for the analysis rule alone."""
        draft = (
            "The fictitious log charged $719.",
            "The fictitious ledger is open [SRC:?].",
            "The fictitious log quoted “a dusty lantern” from memory.",
            "The fictitious lantern rule took 14 days [3].",
        )
        self.hold = hold.ParagraphHold(self.hits, {**PARAGRAPH_CONFIG, ANALYSIS_REPAIR: "on"}, **citation_inputs())
        self.assertEqual(self.feed("\n".join(draft)), ())
        self.assertEqual(self.finish(), ())
        held = self.hold.held_sentences
        self.assertEqual(tuple(entry.sentence.text.strip() for entry in held), draft)
        first_break, tag_failure, second_break, mixed_failure = held
        self.assertEqual(mixed_failure.failures.keys(), {"analysis_rule", "free_citation"})
        self.assertEqual(self.hold.repairable_sentences, (tag_failure, mixed_failure, first_break, second_break))

    def test_the_users_abbreviated_date_passes_whole_as_one_sentence(self) -> None:
        answer = "The hearing was Jan. 3."
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(answer,)))
        self.assertEqual(self.feed(answer), ())
        (release,) = self.finish()
        self.assertEqual(release.text, answer)
        self.assertEqual(release.report.kinds, {"source_claim": 0, "user_fact": 1, "analysis": 0})
        self.assertEqual(release.report.sentences_checked, 1)
        self.assertEqual(self.hold.held_sentences, ())

    def test_partial_user_fact_is_held_and_can_be_rewritten_with_or_without_a_tag(self) -> None:
        figure = "14 days"
        fact = f"I waited {figure} and paid $750."
        repeated = f"The delay was {figure}.\n\n"
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(f"I waited {figure}.",)))
        self.assertEqual(self.feed(fact + "\n\n" + repeated), ())
        (pending,) = self.hold.held_sentences
        start = fact.index(figure)
        self.assertEqual(pending.kind, "user_fact")
        self.assertEqual(pending.matched_spans, ((start, start + len(figure)),))
        self.assertEqual(pending.failures, {"user_fact": (hold.CheckFailure("figure", ()),)})
        self.assertTrue(self.hold.check_rewrite(repeated, held=pending)[1])

        first, second, third = self.feed("The passage supports this [SRC:1].\n\n")
        self.assertEqual(first.text, notice.VERIFYING_PLACEHOLDER + "\n\n")
        self.assertEqual(second.text, repeated)
        self.assertEqual(third.report.kinds, {"source_claim": 1, "user_fact": 2, "analysis": 0})
        self.assertEqual(third.report.checks["user_fact"], hold.CheckCounts(1, 0, 0))
        self.assertEqual(self.finish(), ())

        removed = self.hold.resolve()
        assert removed is not None
        self.assertEqual(removed.text, notice.REMOVAL_NOTICE + "\n\n" + second.text + third.text)
        self.assertEqual(removed.report.checks["user_fact"], hold.CheckCounts(1, 0, 1))
        self.assertEqual(removed.report.kinds, third.report.kinds)

        rewrite, accepted = self.hold.check_rewrite("That might explain the delay. The passage agrees [SRC:1].", held=pending)
        self.assertTrue(accepted)
        rewritten = self.hold.resolve({pending.sentence.position: rewrite})
        assert rewritten is not None
        self.assertEqual(
            composed_text(rewritten),
            f"That might explain the delay. The passage agrees {self.full}.\n\n" + second.text + composed_text(third),
        )
        self.assertEqual(rewritten.report.kinds, {"source_claim": 2, "user_fact": 1, "analysis": 1})
        self.assertEqual(rewritten.report.checks["user_fact"], hold.CheckCounts(1, 1, 0))

    def test_untagged_answer_with_a_held_user_fact_releases_each_paragraph_at_resolution(self) -> None:
        question = "I waited 14 days."
        opening = "Here is what the fictitious log says.\n\n"
        original = opening + "I waited 14 days and paid $719."
        cases = (
            ("matched detail", question, question),
            ("reasoning alone", "That might explain the delay.", "That might explain the delay."),
            ("resolved tag", "The ledger records the delay [SRC:1].", f"The ledger records the delay {self.full}."),
            ("analysis break", question + " The charge was $695.", None),
            ("failed tag", "The ledger records the delay [SRC:9].", None),
            ("empty text", "", None),
            ("whitespace", " \t\n ", None),
        )
        for label, text, expected in cases:
            with self.subTest(case=label):
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(question,)))
                self.assertEqual(self.feed(original), ())
                self.assertEqual(self.finish(), ())
                (pending,) = self.hold.held_sentences
                position = pending.sentence.position
                pieces, accepted = self.hold.check_rewrite(text, held=pending)
                self.assertEqual(accepted, expected is not None)
                if expected is None and text.strip():
                    with self.assertRaisesRegex(ValueError, "rewrite that did not pass the gate"):
                        self.hold.resolve({position: pieces})
                    final = self.hold.resolve({position: None})
                else:
                    final = self.hold.resolve({position: pieces})
                assert final is not None
                shown = expected if expected is not None else notice.REMOVAL_NOTICE
                self.assertEqual((final.end, composed_text(final)), ("complete", opening + shown))
                self.assertEqual([composed_text(release) for release in final.releases], [opening, shown])
                self.assertEqual(final.report.checks["user_fact"], hold.CheckCounts(1, int(accepted), int(not accepted)))
                (entry,) = final.report.entries
                self.assertEqual(entry.end, "repaired" if accepted else "removed")

    def test_an_untagged_user_fact_rewrite_cannot_save_an_answer_with_only_failed_source_claims(self) -> None:
        question = "I waited 14 days."
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(question,)))
        self.assertEqual(self.feed("The ledger was missing [SRC:9].\n\nI waited 14 days and paid $719."), ())
        self.assertEqual(self.finish(), ())
        claim, fact = self.hold.held_sentences

        pieces, passes = self.hold.check_rewrite(question, held=claim)
        self.assertFalse(passes)
        with self.assertRaisesRegex(ValueError, "rewrite that did not pass the gate"):
            self.hold.resolve({claim.sentence.position: pieces})
        pieces, passes = self.hold.check_rewrite(question, held=fact)
        self.assertTrue(passes)
        final = self.hold.resolve({fact.sentence.position: pieces})
        assert final is not None
        self.assertEqual((final.end, final.text, final.releases, final.sentences), (
            "unverified", notice.NOTHING_SURVIVES_NOTICE, (), (),
        ))
        self.assertIsNone(final.refusal)

    def test_a_trip_keeps_released_removals_and_drops_the_unreleased_paragraph(self) -> None:
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=("I waited 14 days.",)))
        (first,) = self.feed("Supported [SRC:1].\n\n")
        (second,) = self.feed("The log had 19 entries. I waited 14 days and paid $750.\n\n")
        self.assertEqual(second.text, f"{notice.REMOVAL_NOTICE} {notice.VERIFYING_PLACEHOLDER}\n\n")
        self.assertEqual(self.feed("The log had 27 entries.\n"), ())
        tripped = self.hold.trip("Fictitious refusal.", separator="\n")
        self.assertEqual(tripped.text, first.text + f"{notice.REMOVAL_NOTICE} {notice.REMOVAL_NOTICE}\n\n")
        self.assertEqual(tripped.refusal, "Fictitious refusal.")
        self.assertEqual(tripped.report.checks["analysis_rule"], hold.CheckCounts(0, 0, 1))
        self.assertEqual(tripped.report.checks["user_fact"], hold.CheckCounts(1, 0, 1))
        self.assertEqual(tripped.report.kinds, {"source_claim": 1, "user_fact": 1, "analysis": 1})

    def test_invented_quotation_is_removed_across_lines_and_state_resets_at_a_paragraph(self) -> None:
        reasoning = "That might explain the delay."
        removal = notice.REMOVAL_NOTICE
        self.assertEqual(self.feed(
            'The note read “The harbor closed.\nThe beacon stayed lit.” ' + reasoning + "\n\n"
            'The log read "The watch ended.\n\n' + reasoning,
        ), ())
        (release,) = self.finish()
        expected = f'“{removal}\n{removal}” {reasoning}\n\n"{removal}\n\n{reasoning}'
        self.assertEqual(release.text, expected)
        self.assertEqual(release.report.checks["analysis_rule"], hold.CheckCounts(0, 0, 3))
        self.assertEqual(tuple(entry.reason for entry in release.report.entries), ("quotation",) * 3)
        self.assertEqual(self.hold.resolve(), hold.HoldResult(expected, "complete", release.report, sentences=release.sentences))

    def test_held_notice_preserves_opening_and_closing_marks_in_both_screened_forms(self) -> None:
        question = "I waited 14 days. The watch ended. The beacon stayed lit. The passage continued."
        reasoning = "That might explain the delay."
        opening = "The passage says [SRC:1].\n\n"
        screened_opening = "The passage says.\n\n"
        for source, displayed in (
            (
                "After 14 days the note read “The watch ended and the lantern broke.\nThe passage continued.” " + reasoning,
                "“{}\nThe passage continued.” " + reasoning,
            ),
            (
                'The note read "The watch ended.\nThe beacon stayed lit" and I paid $750. ' + reasoning,
                'The note read "The watch ended.\n{}" ' + reasoning,
            ),
            (
                "The failed passage read “The watch ended [SRC:9].\nThe passage continued.” " + reasoning,
                "“{}\nThe passage continued.” " + reasoning,
            ),
        ):
            with self.subTest(source=source):
                screened: list[str] = []
                self.reader = citation.TagReader(self.hits)
                self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screened.append), **citation_inputs(messages=(question,)))
                (first,) = self.feed(opening)
                self.assertEqual(self.feed(source), ())
                (release,) = self.finish()
                (held,) = self.hold.held_sentences
                self.assertEqual(release.text, displayed.format(notice.VERIFYING_PLACEHOLDER))
                self.assertEqual(screened, [
                    screened_opening, screened_opening + displayed.format(notice.VERIFYING_PLACEHOLDER),
                    screened_opening + displayed.format(notice.REMOVAL_NOTICE),
                ])
                self.assertNotIn("quote_mark", repr(held))
                final = self.hold.resolve()
                assert final is not None
                self.assertEqual(screened[-1], screened_opening + displayed.format(notice.REMOVAL_NOTICE))
                self.assertEqual(final.text, first.text + displayed.format(notice.REMOVAL_NOTICE))
                self.assertEqual(final.report.kinds["analysis"], 1)
                tripped = self.hold.trip("Fictitious refusal.", separator="\n")
                self.assertEqual((tripped.text, tripped.refusal), (final.text, "Fictitious refusal."))

    def test_tagged_rewrite_must_preserve_the_held_sentences_quotation_boundary(self) -> None:
        finder = Mock(wraps=empty_citation_finder)
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=("I waited 14 days. The watch ended.",), finder=finder))
        finder.reset_mock()
        self.feed('After 14 days the note said “The lantern broke.\nThe watch ended.”')
        self.finish()
        (held,) = self.hold.held_sentences
        self.assertEqual(finder.call_count, 2)
        finder.reset_mock()
        for text, passes in (
            ("The passage supports this [SRC:1].", False),
            ("The passage supports this [SRC:1].\nThe note said “The watch ended.", True),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.hold.check_rewrite(text, held=held)[1], passes)
        self.assertEqual(finder.call_count, 3)

    def test_a_rewrite_inside_an_open_quotation_reads_the_untagged_part_as_quoted(self) -> None:
        stated = "The watch ended."
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(stated,)))
        self.feed('The note said “The watch ended.\nThe next line [SRC:9].\nThe watch ended.”')
        self.finish()
        (held,) = self.hold.held_sentences
        for text, passes in (
            (stated + " The passage supports this [SRC:1].", True),
            ("The beacon disappeared. The passage supports this [SRC:1].", False),
            ("The passage supports this [SRC:1].”", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.hold.check_rewrite(text, held=held)[1], passes)

    def test_untagged_user_fact_rewrite_keeps_the_closing_quote(self) -> None:
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=("The watch ended.",)))
        self.feed('The note began “The watch ended.\nThe watch ended” and I paid $719. That might help.')
        self.finish()
        (held,) = self.hold.held_sentences
        self.assertEqual(held.kind, "user_fact")
        self.assertFalse(self.hold.check_rewrite("The watch ended.", held=held)[1])
        pieces, passes = self.hold.check_rewrite("The watch ended”.", held=held)
        self.assertTrue(passes)
        final = self.hold.resolve({held.sentence.position: pieces})
        assert final is not None
        self.assertEqual(final.text, 'The note began “The watch ended.\nThe watch ended”. That might help.')
        self.assertTrue(all(not span.quotations for span in final.sentences))

    def test_analysis_marker_accepts_only_on(self) -> None:
        for config in (
            dict(PARAGRAPH_CONFIG, analysis_marker="off"),
            {key: value for key, value in PARAGRAPH_CONFIG.items() if key != "analysis_marker"},
        ):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "unsupported analysis_marker"):
                hold.ParagraphHold(self.hits, config, **citation_inputs())

    def test_release_and_terminal_spans_follow_rendered_text_and_a_two_sentence_rewrite(self) -> None:
        figure = "14 days"
        fact = f"The sign 🪧 confirms {figure}."
        question = f"The log says {figure}."
        self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(question,)))
        source = "The passage agrees."
        rewritten_source = "The next passage agrees."
        placeholder, removed = notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE

        first, second = self.feed(
            f"  The passage agrees [SRC:1].\n\n{fact} After {figure}, I paid $600. I paid a penalty of $900.\n\n",
        )
        self.assertEqual(first.text, f"  {source}\n\n")
        self.assertEqual(second.text, f"{fact} {placeholder} {removed}\n\n")
        self.assertEqual(self.finish(), ())
        (held,) = self.hold.held_sentences
        rewrite, passes = self.hold.check_rewrite(f"\n  The next passage agrees [SRC:1].\n\n  {fact} \n\n", held=held)
        self.assertTrue(passes)
        final = self.hold.resolve({held.sentence.position: rewrite})
        assert final is not None
        self.assertEqual(final.text, f"{first.text}{fact} {rewritten_source}\n\n  {fact} {removed}\n\n")

        source_cite = expected_placement(0, " ", self.hit, form="full", pincite=NO_ANCHOR)
        rewritten_cite = expected_placement(0, " ", self.hit, form="short", pincite=NO_ANCHOR)
        source_span = (source, "source_claim", "sentence", (), source_cite)
        rewritten_span = (rewritten_source, "source_claim", "sentence", (), rewritten_cite)
        fact_span = (fact, "user_fact", "sentence", (figure,), None)
        held_span = (placeholder, "user_fact", "placeholder", (), None)
        analysis_removal = (removed, "analysis", "removed", (), None)
        for rendered, snippets in (
            (first, (source_span,)),
            (second, (fact_span, held_span, analysis_removal)),
            (final, (source_span, fact_span, rewritten_span, fact_span, analysis_removal)),
        ):
            with self.subTest(text=rendered.text):
                self.assertEqual(len(rendered.sentences), len(snippets))
                previous_end = 0
                for span, (snippet, kind, shown, details, cited) in zip(rendered.sentences, snippets, strict=True):
                    start = rendered.text.index(snippet, previous_end)
                    end = start + len(snippet)
                    pairs = []
                    for detail in details:
                        at = rendered.text.index(detail, start, end)
                        pairs.append((at, at + len(detail)))
                    self.assertEqual(
                        (span.start, span.end, span.kind, span.shown, span.details), (start, end, kind, shown, tuple(pairs)),
                    )
                    placements = () if cited is None else (replace(cited, offset=end - 1),)
                    self.assertEqual((span.citations, span.quotations), (placements, ()))
                    self.assertTrue(previous_end <= span.start < span.end <= len(rendered.text))
                    previous_end = end
                self.assertNotIn(fact, repr(rendered))
                self.assertNotIn(figure, repr(rendered.sentences))

        tripped = self.hold.trip("Fictitious refusal.", separator="\n")
        (refusal,) = tripped.releases
        self.assertEqual(refusal.sentences, ())
        pending = tripped.sentences[-2]
        self.assertEqual((pending.kind, pending.shown, pending.details), ("user_fact", "removed", ()))
        self.assertEqual(tripped.text[pending.start:pending.end], removed)
        self.assertLessEqual(tripped.sentences[-1].end, len(tripped.text))

    def test_marker_removal_drops_typed_detail_offsets_in_a_release_and_rewrite(self) -> None:
        figure = "14 days"
        typed = f"The fictitious sign says [7] {figure}."
        stripped = f"The fictitious sign says {figure}."
        later = f"The fictitious log says {figure}."
        # Exercise the display safeguard with check 4's marker prohibition lifted.
        check_without_markers = tuple(check for check in hold.CHECKS if check.id != "free_citation")
        with patch.object(hold, "CHECKS", check_without_markers):
            self.hold = hold.ParagraphHold(self.hits, PARAGRAPH_CONFIG, **citation_inputs(messages=(stripped,)))
            _, released, pending = self.feed(
                f"The log agrees [SRC:1].\n\n{typed} {later}\n\nI waited {figure} and paid $750.\n\n",
            )
            self.assertEqual(self.finish(), ())
            (held,) = self.hold.held_sentences
            rewrite, passes = self.hold.check_rewrite(typed, held=held)
            self.assertTrue(passes)
            final = self.hold.resolve({held.sentence.position: rewrite})
            assert final is not None

        self.assertEqual(pending.text, notice.VERIFYING_PLACEHOLDER + "\n\n")
        self.assertEqual(released.text, f"{stripped} {later}\n\n")
        first, untouched = released.sentences
        self.assertEqual(first, hold.SentenceSpan(0, len(stripped), "user_fact", "sentence"))
        start = released.text.index(figure, untouched.start)
        self.assertEqual(untouched.details, ((start, start + len(figure)),))
        start = final.text.rindex(stripped)
        self.assertEqual(final.sentences[-1], hold.SentenceSpan(start, start + len(stripped), "user_fact", "sentence"))


class SentenceRelease(unittest.TestCase):
    def setUp(self) -> None:
        self.hits = (fictitious_hit(),)
        self.reader = citation.TagReader(self.hits)
        phrase = " about the fictitious record"
        self.following = " Further claim" + phrase * (guardrail.LAG_CHARS // len(phrase) + 1)
        self.hold = hold.ParagraphHold[str](
            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(), **citation_inputs(),
        )

    def feed(self, text: str, *, ahead: str = "") -> tuple[hold.Release, ...]:
        return self.hold.feed(self.reader.feed(text), ahead=self.reader.look_ahead(ahead))

    def drive_with_lag(
        self, gate: hold.ParagraphHold[str], draft: str, split: int, lag: int,
    ) -> tuple[hold.Release, ...]:
        reader = citation.TagReader(self.hits)
        releases: list[hold.Release] = []
        received = 0
        for typed in (draft[:split], draft):
            end = max(0, len(typed) - lag)
            releases.extend(gate.feed(reader.feed(typed[received:end]), ahead=reader.look_ahead(typed[end:])))
            received = end
        releases.extend(gate.finish(reader.feed(draft[received:]) + reader.finish()))
        return tuple(releases)

    def test_settled_sentences_match_the_closing_reads_at_every_split_and_lag(self) -> None:
        words = "The pier opened. The lantern glowed."
        hit = self.hits[0]
        self.hits = (replace(hit, span=citation.CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(words), words)),)
        cite = "999 S. Ct. 246"

        def finder(text: str) -> tuple[FoundCitation, ...]:
            return (finding_at(text, cite, "full"),) if cite in text else ()

        drafts = (
            f'She wrote “{words}” [SRC:1]. Further claim [SRC:1].',
            'She wrote "The pier opened." The lantern glowed." [SRC:1]. Further claim [SRC:1].',
            f"See {cite} [SRC:1]. Further claim [SRC:1].",
            "Held lead-in [SRC:9]:\r\n- The pier opened [SRC:1]. Further claim [SRC:1].",
            "Held [SRC:9]. In other words, the pier opened [SRC:1]. Further claim [SRC:1].",
        )
        inputs = citation_inputs(finder=finder)
        for opening in drafts:
            draft = opening + self.following
            released_before_finish = 0
            for lag in (0, 3, 13):
                for split in range(len(draft) + 1):
                    with self.subTest(draft=draft, lag=lag, split=split):
                        baseline = hold.ParagraphHold[str](self.hits, PARAGRAPH_CONFIG, **inputs)
                        baseline_releases = self.drive_with_lag(baseline, draft, split, lag)
                        expected = baseline.resolve()
                        assert expected is not None
                        gate = hold.ParagraphHold[str](
                            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(), **inputs,
                        )
                        releases = self.drive_with_lag(gate, draft, split, lag)
                        # The finish makes at most one release, so a second one left while the line was open.
                        released_before_finish += len(releases) > 1
                        self.assertIsNone(gate.refusal)
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(replace(final, report=replace(final.report, release_unit="paragraph")), expected)
                        self.assertEqual(
                            "".join(release.text for release in releases + final.releases),
                            "".join(release.text for release in baseline_releases + expected.releases),
                        )
                        self.assertEqual(
                            "".join(composed_text(release) for release in releases + final.releases),
                            "".join(composed_text(release) for release in baseline_releases + expected.releases),
                        )
                        shown = [
                            (release.text[span.start:span.end], tuple(cite.text for cite in span.citations))
                            for release in releases + final.releases for span in release.sentences
                            if span.kind == "source_claim" and span.shown == "sentence"
                        ]
                        self.assertEqual(shown, [
                            (expected.text[span.start:span.end], tuple(cite.text for cite in span.citations))
                            for span in expected.sentences if span.kind == "source_claim" and span.shown == "sentence"
                        ])
                        self.assertEqual(gate.model_text(), draft)
            # A citation the break cuts keeps every sentence of its line until the line closes.
            self.assertEqual(released_before_finish > 0, cite not in draft)

    def test_late_tag_releases_with_the_introduction_once_the_tag_passes(self) -> None:
        intro = "Fictitious background. "
        claim = "The pier opened."
        tag = " [SRC:1]"
        following = self.following
        self.assertEqual(self.hold.feed(self.reader.feed(intro + claim), ahead=self.reader.look_ahead(tag + following)), ())
        self.assertEqual(self.hold.feed(self.reader.feed(tag[:-1]), ahead=self.reader.look_ahead(tag[-1:] + following)), ())
        (release,) = self.hold.feed(self.reader.feed(tag[-1:]), ahead=self.reader.look_ahead(following))
        self.assertEqual(release.text, intro + claim)
        self.assertEqual([span.kind for span in release.sentences], ["analysis", "source_claim"])
        self.assertEqual(release.report.source_claims_shown, 1)
        self.assertEqual(self.hold.held_sentences, ())
        self.assertEqual(self.hold.feed((), ahead=self.reader.look_ahead(following)), ())
        self.hold.finish(self.reader.feed(following) + self.reader.finish())
        self.assertIsNotNone(self.hold.resolve())

    def test_month_abbreviation_and_undecided_double_mark_wait_for_the_line(self) -> None:
        cases = (
            ("The record cites Mar. [SRC:1]", self.following),
            ("The pier opened [SRC:1].", self.following + ' "'),
        )
        for received, ahead in cases:
            with self.subTest(received=received):
                reader = citation.TagReader(self.hits)
                gate = hold.ParagraphHold[str](
                    self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(), **citation_inputs(),
                )
                self.assertEqual(gate.feed(reader.feed(received), ahead=reader.look_ahead(ahead)), ())
                self.assertEqual(gate.report.sentences_checked, 0)
                gate.finish(reader.feed(ahead) + reader.finish())
                self.assertIsNotNone(gate.resolve())

    def test_read_ahead_distinguishes_a_carriage_return_from_a_complete_line(self) -> None:
        draft = "The pier opened [SRC:1].\r"
        for newline in ("", "\n"):
            with self.subTest(newline=newline):
                reader = citation.TagReader(self.hits)
                gate = hold.ParagraphHold[str](
                    self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(), **citation_inputs(),
                )
                following = newline + self.following.lstrip()
                self.assertEqual(gate.feed(reader.feed(draft)), ())
                early = gate.feed((), ahead=reader.look_ahead(following))
                if newline:
                    self.assertEqual(early, ())
                else:
                    (first,) = early
                    self.assertEqual(first.text, "The pier opened.\r")
                releases = early + gate.feed(reader.feed(following)) + gate.finish(reader.finish())
                final = gate.resolve()
                assert final is not None
                self.assertEqual(final.text, "".join(release.text for release in releases))
                self.assertEqual(gate.model_text(), draft + following)

    def test_pending_quotation_caps_early_release_until_the_untagged_close_replays(self) -> None:
        prefix = "The log is open [SRC:1]."
        first = ' The note says “Amber glows.\n'
        later = 'Ferry waits.” Next thought. More thought. Another thought. Final thought.\n'
        draft = prefix + first + later
        screened: list[str] = []

        def judge(text: str, _: int) -> tuple[tuple[int, int], ...]:
            screened.append(text)
            return ()

        results = []
        for unit in ("paragraph", "sentence"):
            reader = citation.TagReader(self.hits)
            gate = hold.ParagraphHold[str](
                self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit},
                open_screen=hold.OpenScreen(len(first) + 2, 0, judge), **citation_inputs(),
            )
            releases: list[hold.Release] = []
            early: list[str] = []
            for index, char in enumerate(draft):
                arrived = gate.feed(reader.feed(char))
                if unit == "sentence" and index < len(draft) - 1 and arrived:
                    self.assertGreaterEqual(index, len(prefix + first))
                    early.extend(release.text for release in arrived)
                    self.assertTrue(screened[-1].startswith(prefix.replace(" [SRC:1]", "") + first))
                releases.extend(arrived)
            if unit == "sentence":
                self.assertEqual("".join(early), prefix.replace(" [SRC:1]", ""))
            releases.extend(gate.finish(reader.finish()))
            final = gate.resolve()
            assert final is not None
            self.assertEqual(gate.model_text(), draft)
            self.assertEqual("".join(release.text for release in (*releases, *final.releases)), final.text)
            results.append(replace(final, report=replace(final.report, release_unit="paragraph"), releases=()))
        self.assertTrue(screened)
        self.assertEqual(results[0], results[1])

    def test_candidates_share_a_read_and_an_unread_candidate_waits_for_its_line(self) -> None:
        first = "The pier opened [SRC:1]. Another claim [SRC:1]."
        following = self.following
        for unread in (False, True):
            with self.subTest(unread=unread):
                reader = citation.TagReader(self.hits)
                finder = Mock(return_value=(), side_effect=ValueError("Fictitious failure") if unread else None)
                gate = hold.ParagraphHold[str](
                    self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(), **citation_inputs(finder=finder),
                )
                releases = gate.feed(reader.feed(first), ahead=reader.look_ahead(following))
                finder.assert_called_once()
                if unread:
                    self.assertEqual(releases, ())
                else:
                    (release,) = releases
                    self.assertEqual(release.report.source_claims_shown, 2)
                finder.side_effect = None
                self.assertEqual(gate.feed((), ahead=reader.look_ahead(following + " grew")), ())
                finder.assert_called_once()
                gate.finish(reader.feed(following + " grew") + reader.finish())
                self.assertEqual(finder.call_count, 2)
                self.assertIsNotNone(gate.resolve())

    def test_early_read_is_kept_and_a_closing_disagreement_preserves_the_release(self) -> None:
        text = "The pier opened [SRC:1]."
        following = self.following
        finder = Mock(return_value=())
        gate = hold.ParagraphHold[str](
            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(), **citation_inputs(finder=finder),
        )
        (first,) = gate.feed(self.reader.feed(text), ahead=self.reader.look_ahead(following))
        self.assertEqual(first.text, "The pier opened.")
        finder.assert_called_once()
        self.assertEqual(gate.feed((), ahead=self.reader.look_ahead(following + " grew")), ())
        finder.assert_called_once()
        finder.side_effect = ValueError("Fictitious finder failure")
        with self.assertRaises(hold.LineReadDisagreement) as refused:
            gate.feed(self.reader.feed(following + " grew.\n"))
        self.assertNotIn(text, repr(refused.exception))
        self.assertEqual(gate.held_sentences, ())
        final = gate.trip("Fictitious refusal.", separator="\n")
        self.assertEqual((final.text, final.sentences), (first.text, first.sentences))
        self.assertEqual(final.releases[0].report, first.report)

    def test_line_outgrowing_the_read_bound_trips_only_the_sentence_arm(self) -> None:
        first = "The pier opened [SRC:1]."
        following = self.following
        tail = following + "x" * freeform.READ_CHAR_LIMIT
        reader = citation.TagReader(self.hits)
        (release,) = self.hold.feed(reader.feed(first), ahead=reader.look_ahead(following))
        self.assertEqual(release.report.source_claims_shown, 1)
        self.assertEqual(self.hold.feed(reader.feed(tail)), ())
        with self.assertRaises(hold.LineReadDisagreement):
            self.hold.finish(reader.finish())
        final = self.hold.trip("Fictitious refusal.", separator="\n")
        self.assertEqual(final.text, release.text)

        paragraph = hold.ParagraphHold[str](self.hits, PARAGRAPH_CONFIG, **citation_inputs())
        reader = citation.TagReader(self.hits)
        self.assertEqual(paragraph.finish(reader.feed(first + tail) + reader.finish()), ())
        self.assertTrue(paragraph.held_sentences)
        self.assertTrue(all(
            any(failure.reason == "unread" for failure in checked.failures.get("free_citation", ()))
            for checked in paragraph.held_sentences
        ))
        self.assertEqual(paragraph.report.source_claims_shown, 0)

    def test_first_release_waits_for_the_claim_and_includes_all_preceding_sentences(self) -> None:
        self.assertEqual(self.feed("Fictitious background.\n\nHeld [SRC:9].\n"), ())
        self.assertEqual(self.feed("Supported [SRC:1]."), ())
        further = "Further claim [SRC:1]."
        (first,) = self.feed(" Another claim [SRC:1].\n", ahead=further + "\n\n" + self.following)
        self.assertEqual(first.text, f"Fictitious background.\n\n{notice.VERIFYING_PLACEHOLDER}\nSupported. Another claim.\n")
        self.assertEqual([span.shown for span in first.sentences], ["sentence", "placeholder", "sentence", "sentence"])
        self.assertEqual([cite.form for span in first.sentences for cite in span.citations], ["full", "short"])
        self.assertEqual(first.report.paragraphs_released, 1)
        self.assertEqual(first.report.sentences_checked, 4)
        self.assertEqual(self.feed(further, ahead="\n\n" + self.following), ())
        (second,) = self.feed("\n", ahead="\n" + self.following)
        self.assertEqual(second.text, "Further claim.\n")
        self.assertEqual(second.report.paragraphs_released, 1)
        (tail,) = self.feed("\n", ahead=self.following)
        self.assertEqual((tail.text, tail.sentences, tail.report.paragraphs_released), ("\n", (), 2))
        (last,) = self.hold.finish(self.reader.feed(self.following) + self.reader.finish())
        final = self.hold.resolve()
        assert final is not None
        self.assertEqual(final.text, (first.text + second.text + tail.text + last.text).replace(
            notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE,
        ))
        self.assertEqual(
            [cite.text for span in final.sentences for cite in span.citations],
            [cite.text for release in (first, second) for span in release.sentences for cite in span.citations],
        )

    def test_finished_answers_reports_and_joined_releases_match_at_every_split(self) -> None:
        drafts = (
            "  Fictitious introduction.\nSupported [SRC:1]. Another claim [SRC:1].\n"
            "Held [SRC:9].\nFurther claim [SRC:1].\n\nEnding [SRC:1].",
            "\r\n[SRC:1]\r\nFictitious claim [SRC:1].\r\n\r\n\r\n",
            "Fictitious introduction.\n\nFictitious conclusion.\n\n",
            "Fictitious introduction.\n\nHeld [SRC:9].",
            "Held [SRC:9].\nSupported [SRC:1].\n\n",
        )
        for draft in drafts:
            for split in range(len(draft) + 1):
                with self.subTest(draft=draft, split=split):
                    results: list[hold.HoldResult] = []
                    joined_texts: list[tuple[str, str]] = []
                    for unit in ("paragraph", "sentence"):
                        reader = citation.TagReader(self.hits)
                        gate = hold.ParagraphHold[str](
                            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(), **citation_inputs(),
                        )
                        releases = (
                            gate.feed(reader.feed(draft[:split])) + gate.feed(reader.feed(draft[split:]))
                            + gate.feed(reader.finish()) + gate.finish()
                        )
                        final = gate.resolve()
                        assert final is not None
                        normalized = replace(
                            final, report=replace(final.report, release_unit="paragraph"),
                            releases=tuple(
                                replace(release, report=replace(release.report, release_unit="paragraph"))
                                for release in final.releases
                            ),
                        )
                        results.append(normalized)
                        joined_texts.append((
                            "".join(release.text for release in releases + final.releases),
                            "".join(composed_text(release) for release in releases + final.releases),
                        ))
                    self.assertEqual(results[0], results[1])
                    self.assertEqual(joined_texts[0], joined_texts[1])

    def test_finish_counts_a_paragraph_whose_last_line_already_left(self) -> None:
        whitespace = " " * guardrail.LAG_CHARS
        (first,) = self.feed("Fictitious claim [SRC:1].\n", ahead=whitespace)
        self.assertEqual(first.report.paragraphs_released, 0)
        (tail,) = self.hold.finish(self.reader.feed(whitespace) + self.reader.finish())
        self.assertEqual((tail.text, tail.sentences), (whitespace, ()))
        self.assertEqual(self.hold.report.paragraphs_released, 1)
        final = self.hold.resolve()
        assert final is not None
        self.assertEqual((final.text, final.sentences, final.report.paragraphs_released), (first.text + whitespace, first.sentences, 1))

    def test_repair_keeps_the_citations_already_released_under_both_units(self) -> None:
        results = []
        for unit in ("paragraph", "sentence"):
            with self.subTest(unit=unit):
                reader = citation.TagReader(self.hits)
                gate = hold.ParagraphHold[str](
                    self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(), **citation_inputs(),
                )
                releases: list[hold.Release] = []
                for line in ("Held [SRC:9].\n", "Supported [SRC:1].\n", "Further claim [SRC:1].\n", "\n", self.following):
                    releases.extend(gate.feed(reader.feed(line)))
                releases.extend(gate.finish())
                (held,) = gate.held_sentences
                pieces, accepted = gate.check_rewrite("Fictitious correction [SRC:1].", held=held)
                self.assertTrue(accepted)
                final = gate.resolve({held.sentence.position: pieces})
                assert final is not None
                shown_cites = [cite.text for release in releases for span in release.sentences for cite in span.citations]
                self.assertEqual([cite.text for span in final.sentences[1:] for cite in span.citations], shown_cites)
                results.append(replace(final, report=replace(final.report, release_unit="paragraph")))
        self.assertEqual(results[0], results[1])

    def test_forms_joined_by_a_removed_tag_or_marker_are_held_at_every_split(self) -> None:
        opening = "Fictitious record [SRC:1]."
        following = self.following + "."
        typed = "https://lantern.invalid/entry"
        cases = (
            ("Read h[SRC:1]ttps://lantern.invalid/entry.", "address", ()),
            ("Read h[1]ttps://lantern.invalid/entry [SRC:1].", "address", ()),
            ("Read [record][SRC:1](//lantern.invalid/entry).", "construct", ()),
            (f"Read {typed} [SRC:1]/more.", "address", (f"My fictitious address is {typed}.",)),
        )
        for pending, reason, messages in cases:
            draft = f"{opening} {pending}{following}"
            for split in range(len(draft) + 1):
                for unit in ("paragraph", "sentence"):
                    with self.subTest(pending=pending, split=split, unit=unit):
                        gate = hold.ParagraphHold[str](
                            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(),
                            **citation_inputs(messages=messages),
                        )
                        releases = self.drive_with_lag(gate, draft, split, 0)
                        self.assertEqual("".join(release.text for release in releases),
                                         f"Fictitious record. {notice.VERIFYING_PLACEHOLDER}{following}")
                        (held,) = gate.repairable_sentences
                        # A marker inside a word also fails the free-form check; the link check's own entry is read.
                        self.assertEqual(held.failures["web_link"], (hold.CheckFailure(reason, ()),))
                        self.assertFalse(gate.check_rewrite(pending, held=held)[1])
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, f"Fictitious record. {notice.REMOVAL_NOTICE}{following}")
                        self.assertEqual(final.sentences[1].reason, "web_address_written")
                        held_count = final.report.tallies["web_link"]["held"]
                        self.assertEqual(held_count, 1)

    def test_bare_addresses_are_held_and_rewrites_rechecked_at_every_split(self) -> None:
        opening = "Fictitious record [SRC:1]."
        pending = "Read https://lantern.invalid and ftp://ledger.invalid."
        following = self.following + "."
        draft = f"{opening} {pending}{following}"
        self.assertEqual(hold.CHECKS[0].id, "web_link")
        for split in range(len(draft) + 1):
            for unit in ("paragraph", "sentence"):
                for rewrite, accepted in (
                    ("The fictitious record is available.", True),
                    ("Read www.harbor.invalid.", False),
                ):
                    with self.subTest(split=split, unit=unit, rewrite=rewrite):
                        gate = hold.ParagraphHold[str](
                            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(), **citation_inputs(),
                        )
                        releases = self.drive_with_lag(gate, draft, split, 0)
                        self.assertEqual("".join(release.text for release in releases),
                                         f"Fictitious record. {notice.VERIFYING_PLACEHOLDER}{following}")
                        (held,) = gate.repairable_sentences
                        self.assertEqual(held.sentence.text.strip(), pending)
                        self.assertEqual(held.failures, {"web_link": (hold.CheckFailure("address", ()),)})
                        pieces, passes = gate.check_rewrite(rewrite, held=held)
                        self.assertEqual(passes, accepted)
                        final = gate.resolve({held.sentence.position: pieces if passes else None})
                        assert final is not None
                        self.assertEqual(final.text,
                                         f"Fictitious record. {rewrite if accepted else notice.REMOVAL_NOTICE}{following}")
                        self.assertEqual(final.sentences[1].reason, None if accepted else "web_address_written")
                        self.assertEqual(final.report.checks["web_link"], hold.CheckCounts(1, int(accepted), int(not accepted)))

    def test_construct_marks_hold_their_sentence_at_every_split(self) -> None:
        opening = "Fictitious record [SRC:1].\n"
        cases = (
            ("[Fictitious record](\n/record)", "[Fictitious record](", "[Lantern]("),
            ("[Fictitious record]:\n/record", "[Fictitious record]:", "[Lantern]:"),
            ("[Fictitious record\nlabel]: /record", "label]: /record", "label]:"),
            ("<div\nSRC=/record>", "SRC=/record>", "SRC="),
            ("| Lantern | [record](/record) |", "| Lantern | [record](/record) |", "| Lantern | [record]("),
            ("The fictitious text is `[record](/record)`.", "The fictitious text is `[record](/record)`.", "`[record](`"),
            ("[The lantern stayed lit. The record](/record)", "The record](/record)", "record]("),
            ("Read [record&rbrack;&lpar;", "Read [record&rbrack;&lpar;", "record］（"),
        )
        for text, pending, still_marked in cases:
            draft = opening + text
            released = draft.replace(" [SRC:1]", "")
            for split in range(len(draft) + 1):
                for unit in ("paragraph", "sentence"):
                    for rewrite, accepted in (("The fictitious record is available.", True), (still_marked, False)):
                        with self.subTest(text=text, split=split, unit=unit, rewrite=rewrite):
                            gate = hold.ParagraphHold[str](
                                self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(), **citation_inputs(),
                            )
                            releases = self.drive_with_lag(gate, draft, split, 0)
                            self.assertEqual("".join(release.text for release in releases),
                                             released.replace(pending, notice.VERIFYING_PLACEHOLDER))
                            (held,) = gate.repairable_sentences
                            self.assertEqual(held.sentence.text.strip(), pending)
                            self.assertEqual(held.failures, {"web_link": (hold.CheckFailure("construct", ()),)})
                            pieces, passes = gate.check_rewrite(rewrite, held=held)
                            self.assertEqual(passes, accepted)
                            final = gate.resolve({held.sentence.position: pieces if passes else None})
                            assert final is not None
                            self.assertEqual(final.text, released.replace(pending, rewrite if accepted else notice.REMOVAL_NOTICE))
                            reasons = [span.reason for span in final.sentences if span.reason is not None]
                            self.assertEqual(reasons, [] if accepted else ["web_address_written"])

    def test_link_passes_and_holds_at_every_split(self) -> None:
        opening = "Fictitious record [SRC:1].\n"
        following = self.following + "."
        base = self.hits[0]
        for case in turn_fixture("link-rule.json")["cases"]:
            if "spans" not in case:
                continue
            passage = case["spans"].get(str(base.number))
            hit = base if passage is None else replace(base, span=citation.CanonicalSpan(
                base.chunk_id, base.doc_id, passage["start"], passage["start"] + len(passage["text"]), passage["text"],
            ))
            self.hits = hits = (hit,)
            inputs = citation_inputs(messages=case["messages"], hits=((hit, ()),))
            line = case["line"]
            expected_quotes = tuple(quotes.QuotationEntry(**{
                **entry, "tag_numbers": tuple(entry["tag_numbers"]),
                "matched_ranges": tuple(map(tuple, entry["matched_ranges"])),
                "alteration_spans": tuple(map(tuple, entry["alteration_spans"])),
            }) for entry in case["quotations"])
            reader = citation.TagReader(hits)
            self.assertEqual(quotes.read_quotations(reader.feed(line) + reader.finish(), {hit.number: hit}), expected_quotes)
            draft = opening + line + following
            shown = opening.replace(" [SRC:1]", "")
            accepted = case["outcome"] == "shown"
            clean_line = line.replace(" [SRC:1]", "")
            for split in range(len(draft) + 1):
                for unit in ("paragraph", "sentence"):
                    with self.subTest(case=case["name"], split=split, unit=unit):
                        gate = hold.ParagraphHold[str](
                            hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(), **inputs,
                        )
                        releases = self.drive_with_lag(gate, draft, split, 0)
                        self.assertEqual("".join(release.text for release in releases),
                                         shown + (clean_line if accepted else notice.VERIFYING_PLACEHOLDER) + following)
                        if accepted:
                            self.assertEqual(gate.held_sentences, ())
                        else:
                            (held,) = gate.repairable_sentences
                            self.assertEqual(held.sentence.text.strip(), line)
                            self.assertEqual(tuple(entry.verdict for entry in held.sentence.quotations),
                                             tuple(entry.verdict for entry in expected_quotes))
                            reasons = dict.fromkeys(entry["reason"] for entry in case["findings"])
                            self.assertEqual(held.failures["web_link"], tuple(hold.CheckFailure(reason, ()) for reason in reasons))
                            self.assertFalse(gate.check_rewrite(line, held=held)[1])
                        final = gate.resolve()
                        assert final is not None
                        self.assertEqual(final.text, shown + (clean_line if accepted else notice.REMOVAL_NOTICE) + following)
                        self.assertEqual(final.sentences[1].reason, None if accepted else "web_address_written")
                        self.assertEqual(final.report.checks["web_link"], hold.CheckCounts(int(not accepted), 0, int(not accepted)))

    def test_rewrites_that_reform_a_construct_across_their_boundary_are_removed(self) -> None:
        draft = "Fictitious record [SRC:1].\nRead https://lantern.invalid. Read https://harbor.invalid."
        for unit in ("paragraph", "sentence"):
            for second, accepted in (("= /record", False), ("The target is /record.", True)):
                with self.subTest(unit=unit, second=second):
                    gate = hold.ParagraphHold[str](
                        self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: unit}, open_screen=open_screen(), **citation_inputs(),
                    )
                    self.drive_with_lag(gate, draft, len(draft), 0)
                    first, neighbour = gate.repairable_sentences
                    first_text = "The fictitious attribute is href"
                    rewrites = {}
                    for held, text in ((first, first_text), (neighbour, second)):
                        pieces, passes = gate.check_rewrite(text, held=held)
                        self.assertTrue(passes)
                        rewrites[held.sentence.position] = pieces
                    final = gate.resolve(rewrites)
                    assert final is not None
                    expected = f"{first_text} {second}" if accepted else f"{notice.REMOVAL_NOTICE} {notice.REMOVAL_NOTICE}"
                    self.assertEqual(final.text, f"Fictitious record.\n{expected}")
                    self.assertEqual(final.report.checks["web_link"], hold.CheckCounts(2, 2 * int(accepted), 2 * int(not accepted)))

    def test_trip_keeps_only_released_sentences_and_tails(self) -> None:
        first_text = "First claim [SRC:1].\n\n"
        second_text = "Another claim [SRC:1]. Held [SRC:9].\n"
        discarded = "Fictitious discarded claim [SRC:1]."

        def screen(text: str, judged: int) -> str | None:
            return "fixture refusal" if discarded.split(" [")[0] in text else None

        for closed in (False, True):
            with self.subTest(closed=closed):
                reader = citation.TagReader(self.hits)
                gate = hold.ParagraphHold[str](
                    self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(screen),
                    screen=screen, **citation_inputs(),
                )
                (first,) = gate.feed(reader.feed(first_text), ahead=reader.look_ahead(second_text + self.following))
                (second,) = gate.feed(reader.feed(second_text), ahead=reader.look_ahead(self.following))
                # The open line is withheld, including when its paragraph closes in a refused feed.
                discarded_tail = self.following + " " + discarded + ("\n\n" if closed else "")
                self.assertEqual(gate.feed(reader.feed(discarded_tail), ahead=reader.look_ahead(self.following if closed else "")), ())
                self.assertEqual(gate.refusal, "fixture refusal" if closed else None)
                final = gate.trip("Fictitious refusal.", separator="\n\n")
                self.assertEqual(final.text, first.text + second.text.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE))
                self.assertEqual(final.report.paragraphs_released, 1)
                self.assertEqual(final.report.sentences_checked, 3)
                self.assertEqual(final.report.citations.tags, 3)
                self.assertEqual(final.report.sentences, hold.CheckCounts(1, 0, 1))
                self.assertEqual(final.releases[0].report, second.report)
                self.assertEqual([cite.form for span in final.sentences for cite in span.citations], ["full", "short"])
                self.assertEqual(final.releases[0].text, "\n\nFictitious refusal.")

    def test_one_feed_reads_all_closed_lines_before_releasing_any_of_them(self) -> None:
        refused = "Fictitious refused claim"

        def screen(text: str, judged: int) -> str | None:
            return "fixture refusal" if refused in text else None

        gate = hold.ParagraphHold[str](
            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(screen),
            screen=screen, **citation_inputs(),
        )
        draft = f"Supported [SRC:1].\n\n{refused} [SRC:1].\n"
        self.assertEqual(gate.feed(self.reader.feed(draft), ahead=self.reader.look_ahead(self.following)), ())
        self.assertEqual(gate.refusal, "fixture refusal")
        final = gate.trip("Fictitious refusal.", separator="\n")
        self.assertEqual((final.text, final.report.sentences_checked), ("", 0))

    def test_first_release_waits_until_the_source_claim_has_its_reach(self) -> None:
        intro = "Fictitious background. "
        claim = "The pier opened [SRC:1]."
        short = self.following[:guardrail.LAG_CHARS - 1]
        self.assertEqual(self.feed(intro + claim, ahead=short), ())
        self.assertEqual(self.hold.report.sentences_checked, 0)
        (first,) = self.feed("", ahead=self.following)
        self.assertEqual(first.text, intro + "The pier opened.")
        self.assertEqual(first.report.source_claims_shown, 1)
        self.assertEqual(len(first.sentences), 2)
        self.hold.finish(self.reader.feed(self.following) + self.reader.finish())
        self.assertIsNotNone(self.hold.resolve())

    def test_open_untagged_answer_projects_no_form_before_a_claim_can_leave(self) -> None:
        sentence = "The fictitious record describes the motion. "
        with patch.object(hold, "_screened_text", wraps=hold._screened_text) as screened:
            for _ in range(20):
                self.assertEqual(self.feed(sentence, ahead=self.following), ())
            screened.assert_not_called()
            (release,) = self.feed("The pier opened [SRC:1].", ahead=self.following)
            screened.assert_called()
        self.assertEqual(release.text, sentence * 20 + "The pier opened.")

    def test_release_waits_past_a_range_the_screen_keeps_together(self) -> None:
        first, second = "The pier opened.", "The lantern glowed."
        kept = (len(first) - 4, len(first) + 4)
        screen = replace(open_screen(), judge=lambda form, judged: (kept,))
        gate = hold.ParagraphHold[str](
            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=screen, **citation_inputs(),
        )
        tagged = [text.replace(".", " [SRC:1].") for text in (first, second)]
        self.assertEqual(gate.feed(self.reader.feed(tagged[0]), ahead=self.reader.look_ahead(self.following)), ())
        (release,) = gate.feed(self.reader.feed(" " + tagged[1]), ahead=self.reader.look_ahead(self.following))
        self.assertEqual(release.text, first + " " + second)
        gate.finish(self.reader.feed(self.following) + self.reader.finish())
        self.assertIsNotNone(gate.resolve())

    def test_a_match_in_text_without_a_state_waits_until_the_line_settles_it(self) -> None:
        refused = "Fictitious refused words"

        def screen(text: str, judged: int) -> str | None:
            return "fixture refusal" if refused in text else None

        for tag in ("[SRC:1]", "[SRC:9]"):
            with self.subTest(tag=tag):
                reader = citation.TagReader(self.hits)
                gate = hold.ParagraphHold[str](
                    self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(screen),
                    screen=screen, **citation_inputs(),
                )
                waiting = refused + self.following
                self.assertEqual(gate.feed(reader.feed("The pier opened [SRC:1].\n"), ahead=reader.look_ahead(waiting)), ())
                self.assertIsNone(gate.refusal)
                releases = gate.feed(reader.feed(f"{waiting} {tag}.\n"), ahead=reader.look_ahead(self.following))
                if tag == "[SRC:1]":
                    self.assertEqual((releases, gate.refusal), ((), "fixture refusal"))
                else:
                    (release,) = releases
                    self.assertEqual(release.text, f"The pier opened.\n{notice.VERIFYING_PLACEHOLDER}\n")
                    self.assertIsNone(gate.refusal)

    def test_reach_counts_the_shorter_of_the_two_display_forms(self) -> None:
        first = "The pier opened [SRC:1].\n"
        held = "Held [SRC:9].\n"
        shorter = min(len(notice.VERIFYING_PLACEHOLDER), len(notice.REMOVAL_NOTICE))
        short = self.following[:guardrail.LAG_CHARS - shorter - len("\n") - 1]
        self.assertEqual(self.feed(first + held, ahead=short), ())
        (release,) = self.feed("", ahead=short + "x")
        self.assertEqual(release.text, "The pier opened.\n")
        self.assertEqual(release.report.source_claims_shown, 1)
        self.hold.finish(self.reader.feed(short + "x") + self.reader.finish())
        self.assertIsNotNone(self.hold.resolve())

    def test_restatement_is_screened_again_when_the_following_text_is_released(self) -> None:
        question = "I calculated the deadline as March 17, 2042."
        supplied, confirmation = guardrail.message_context([{"role": "user", "content": question}], 1)
        phrase = " the fictitious record describes the motion"
        introduction = "The panel reviewed" + phrase * (open_screen().context // len(phrase) + 1) + " [SRC:1].\n\n"
        restatement = "I cannot confirm the deadline of March 17, 2042 [SRC:1]."
        following = self.following + "."
        screens: list[tuple[str, int]] = []

        def screen(text: str, judged: int) -> guardrail.Trip | None:
            screens.append((text, judged))
            floor = guardrail.judge_floor(text, judged)
            verdict = guardrail.judge_rendered(
                (text[floor:],), text[:guardrail.MAX_MATCH_CHARS], supplied, confirmation,
                prefix=True, since=max(0, judged - floor),
            )
            return verdict if isinstance(verdict, guardrail.Trip) else None

        gate = hold.ParagraphHold[guardrail.Trip](
            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(screen),
            screen=screen, **citation_inputs(messages=(question,)),
        )
        (first,) = gate.feed(self.reader.feed(introduction + restatement), ahead=self.reader.look_ahead(following))
        self.assertTrue(first.text.endswith("I cannot confirm the deadline of March 17, 2042."))
        self.assertEqual(screens, [(first.text + following, 0)])
        (last,) = gate.finish(self.reader.feed(following) + self.reader.finish())
        second_form, judged = screens[-1]
        self.assertEqual(second_form, first.text + last.text)
        self.assertEqual(judged, len(first.text) - open_screen().context)
        self.assertGreater(judged, 0)
        match = guardrail.DATE_NEAR_DEADLINE.regex.search(second_form)
        assert match is not None
        self.assertLess(judged, match.end())
        self.assertIsNone(gate.refusal)
        self.assertIsNotNone(gate.resolve())

    def test_resolution_screens_a_repaired_earlier_paragraph_from_zero(self) -> None:
        phrase = " the fictitious record describes the motion"
        claim = "The panel considered" + phrase * (open_screen().context // len(phrase) + 1) + " [SRC:1].\n\n"
        opening = "Fictitious held claim [SRC:9].\n\n" + claim
        screens: list[tuple[str, int]] = []

        def screen(text: str, judged: int) -> None:
            screens.append((text, judged))

        gate = hold.ParagraphHold[str](
            self.hits, {**RESEARCH_CONFIG, RELEASE_UNIT: "sentence"}, open_screen=open_screen(screen),
            screen=screen, **citation_inputs(),
        )
        (first,) = gate.feed(self.reader.feed(opening), ahead=self.reader.look_ahead(self.following))
        self.assertTrue(first.text.startswith(notice.VERIFYING_PLACEHOLDER))
        gate.finish(self.reader.feed(self.following) + self.reader.finish())
        self.assertGreater(screens[-1][1], 0)
        (held,) = gate.held_sentences
        rewrite, checked = gate.check_rewrite("Fictitious corrected claim [SRC:1].", held=held)
        self.assertTrue(checked)
        final = gate.resolve({held.sentence.position: rewrite})
        assert final is not None
        self.assertTrue(final.text.startswith("Fictitious corrected claim.\n\n"))
        self.assertEqual(screens[-1], (final.text, 0))


class QuotationHold(unittest.TestCase):
    def setUp(self) -> None:
        self.pier = "The fictitious pier opened. The lantern stayed lit."
        self.flag = "violet"
        first = fictitious_hit()
        second = replace(first, number=2, chunk_id="fixture-ferry-chunk", doc_id="fixture-ferry-doc")
        self.hits = tuple(
            replace(hit, span=citation.CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(text), text))
            for hit, text in (
                (first, self.pier), (second, f"The imaginary ferry carried a {self.flag} flag."),
            )
        )

    def set_pier_pages(self, *, include_first: bool = True) -> tuple[str, str]:
        first, second = self.hits
        fixture = turn_fixture("pincite-turn.json")
        first_page, second_page = (row[0] for row in fixture["page_rows"])
        boundary = self.pier.index("The lantern")
        rows: tuple[citation.PageRow, ...] = (
            citation.PageRow(first_page, 0, boundary),
            citation.PageRow(second_page, boundary, len(self.pier)),
        )
        if not include_first:
            rows = rows[1:]
        self.hits = (replace(
            first, reporter_cites=tuple(fixture["reporter_cites"]),
            page_facts=citation.PageFacts(rows, 1, int(rows[0].label)),
        ), second)
        return first_page, second_page

    def finish_draft(self, *parts: str) -> tuple[hold.ParagraphHold[object], tuple[hold.Release, ...]]:
        reader = citation.TagReader(self.hits)
        paragraph_hold = hold.ParagraphHold[object](self.hits, PARAGRAPH_CONFIG, **citation_inputs())
        releases = [release for part in parts for release in paragraph_hold.feed(reader.feed(part))]
        releases.extend(paragraph_hold.feed(reader.finish()))
        releases.extend(paragraph_hold.finish())
        return paragraph_hold, tuple(releases)

    def test_whole_quotation_reads_the_recorded_cases(self) -> None:
        path = FIXTURE.with_name("whole-quotation.json")
        for case in json.loads(path.read_text(encoding="utf-8")):
            with self.subTest(words=case["words"]):
                self.assertIs(hold._whole_quotation(case["words"]), case["whole"])

    def test_four_paragraphs_on_one_line_are_one_shown_or_held_sentence(self) -> None:
        fixture = json.loads(FIXTURE.with_name("quote-rule.json").read_text(encoding="utf-8"))
        cases = {case["name"]: case for case in fixture["cases"]}
        base, _ = self.hits
        for name, shown in (
            ("four paragraphs on one line with reopening marks kept", True),
            ("four paragraphs on one line with reopening marks dropped", True),
            ("four paragraphs with a changed word", False),
            ("four paragraphs with a skipped paragraph", False),
            ("four paragraphs with an added paragraph", False),
            ("late close with a changed word", False),
        ):
            with self.subTest(case=name):
                case = cases[name]
                passage = case["spans"]["1"]["text"]
                hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage))
                self.hits = (hit,)
                draft = case["sentence"]
                paragraph_hold, releases = self.finish_draft(draft)
                if shown:
                    self.assertEqual(paragraph_hold.held_sentences, ())
                    release, = releases
                    claim = draft.removesuffix(" [SRC:1].")
                    self.assertEqual(release.text, claim + ".")
                    span, = release.sentences
                    self.assertEqual(span.shown, "sentence")
                    self.assertEqual(span.quotations, (hold.QuotationSpan(claim.index('"'), len(claim), True),))
                    self.assertEqual(span.citations, (expected_placement(len(claim), " ", hit, form="full", pincite=NO_ANCHOR),))
                else:
                    self.assertEqual(releases, ())
                    held, = paragraph_hold.held_sentences
                    self.assertEqual(held.sentence.text.strip(), draft)
                    self.assertEqual(held.failures["quote_verbatim"], (hold.CheckFailure(case["entries"][0]["reason"], (1,), 1),))
                    self.assertEqual(paragraph_hold.repairable_sentences, (held,))
                final = paragraph_hold.resolve()
                assert final is not None
                self.assertEqual(final.report.sentences_checked, 1)
                self.assertEqual(final.report.tallies["quote_verbatim"]["read"], 1)
                self.assertEqual(final.report.tallies["quote_verbatim"]["passed"], int(shown))
                self.assertEqual(final.text, draft.replace(" [SRC:1]", "") if shown else notice.NOTHING_SURVIVES_NOTICE)
                self.assertEqual(final.report.checks["quote_verbatim"], hold.CheckCounts(int(not shown), 0, int(not shown)))

    def test_a_failed_joined_quotation_has_one_repair_slot_and_one_removal(self) -> None:
        passage = '“Amber glows.\n\n“Ferry waits.”'
        opening = "The log is open [SRC:1].\n\n"
        failed = 'The note reads “Amber glows.\n\n“Ferry sinks.” [SRC:1].'
        base, _ = self.hits
        self.hits = (replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(passage), passage)),)
        clean_opening = opening.replace(" [SRC:1]", "")
        for rewrite in ("", 'The note reads “Amber glows.” [SRC:1].', f"The note reads {passage} [SRC:1]."):
            with self.subTest(rewrite=rewrite):
                paragraph, releases = self.finish_draft(opening + failed)
                held, = paragraph.held_sentences
                self.assertEqual(held.sentence.text, failed)
                self.assertEqual(held.failures["quote_verbatim"], (hold.CheckFailure("unclosed", (1,), 1),))
                self.assertEqual(paragraph.repairable_sentences, (held,))
                self.assertEqual("".join(release.text for release in releases), clean_opening + notice.VERIFYING_PLACEHOLDER)
                ends = None
                if rewrite:
                    pieces, passes = paragraph.check_rewrite(rewrite, held=held)
                    self.assertTrue(passes)
                    ends = {held.sentence.position: pieces}
                final = paragraph.resolve(ends)
                assert final is not None
                self.assertEqual(final.text, clean_opening + (rewrite.replace(" [SRC:1]", "") if rewrite else notice.REMOVAL_NOTICE))
                self.assertEqual(len(final.sentences), 2)
                self.assertEqual(final.report.checks["quote_verbatim"], hold.CheckCounts(1, int(bool(rewrite)), int(not rewrite)))

    def test_removed_sentence_uses_the_first_failing_check(self) -> None:
        paragraph, (release,) = self.finish_draft(
            'The pier opened [SRC:1]. The keeper said “The fictitious violet lantern broke” [SRC:?] [SRC:1].',
        )
        (held,) = paragraph.held_sentences
        failing = tuple(check.id for check in hold.CHECKS if check.id in held.failures)
        self.assertEqual(failing, ("tag_resolution", "quote_verbatim"))
        self.assertEqual((release.sentences[-1].shown, release.sentences[-1].reason), ("placeholder", None))
        resolved = paragraph.resolve()
        assert resolved is not None
        span = resolved.sentences[-1]
        self.assertEqual((span.shown, span.reason), ("removed", "source_not_found"))
        first, second = resolved.report.entries
        self.assertEqual((first.check, second.check), failing)
        self.assertEqual(span.reason, notice.removal_reason(first.check, first.reason))

    def test_quotations_map_across_a_removed_tag_and_joined_text(self) -> None:
        lead = "A fictitious heading.\n\n"
        preface = "The fictitious 🪧 points to a register.\n"
        first, second = self.pier.removesuffix(".").split(". ")
        whole, phrase = f"“{first}.”", f"“{second}”"
        claim = f" The keeper wrote {whole} and {phrase}.\n\n"
        paragraph_hold, (heading, release) = self.finish_draft(lead + preface + "[SRC:1]" + claim)
        self.assertEqual((heading.text, release.text), (lead, preface + claim))

        first_start = len(preface) + claim.index(whole)
        second_start = len(preface) + claim.index(phrase)
        quotes = (
            hold.QuotationSpan(first_start, first_start + len(whole), True),
            hold.QuotationSpan(second_start, second_start + len(phrase), False),
        )
        self.assertEqual([span.quotations for span in release.sentences], [(), quotes])
        final = paragraph_hold.resolve()
        assert final is not None
        self.assertEqual(final.text, lead + preface + claim)
        shifted = tuple(replace(quote, start=quote.start + len(lead), end=quote.end + len(lead)) for quote in quotes)
        self.assertEqual([span.quotations for span in final.sentences], [(), (), shifted])
        self.assertEqual(tuple(final.text[quote.start:quote.end] for quote in shifted), (whole, phrase))

    def test_quoted_markers_are_stripped_from_releases_and_rewrites_at_every_split(self) -> None:
        hit, marker_hit = self.hits
        marker = f"[{marker_hit.number}]"
        opening = f"  The register says “The fictitious {marker} pier opened” [SRC:1].\n\n"
        held_text = "The fictitious ledger [8] agrees [SRC:1]."
        model = opening + held_text + "\n\n"
        rewrite = 'The register says “The lantern stayed [9] lit” [SRC:1].'
        first_screen = opening.replace(f" {marker}", "")
        rewrite_screen = rewrite.replace(" [9]", "")
        full = citation.render_citation(hit, pincite=NO_ANCHOR)
        short = citation.render_citation(hit, short=True)
        first_text = first_screen.replace("[SRC:1]", full)
        rewritten = rewrite_screen.replace("[SRC:1]", short)
        first_clean = first_screen.replace(" [SRC:1]", "")
        rewrite_clean = rewrite_screen.replace(" [SRC:1]", "")
        first_span = hold.SentenceSpan(
            2, len(first_clean.rstrip()), "source_claim", "sentence",
            citations=(expected_placement(first_clean.index("”") + 1, " ", hit, form="full", pincite=NO_ANCHOR),),
            quotations=(hold.QuotationSpan(first_clean.index("“"), first_clean.index("”") + 1, False),),
        )
        rewrite_start = len(first_clean)
        rewrite_span = hold.SentenceSpan(
            rewrite_start, rewrite_start + len(rewrite_clean), "source_claim", "sentence",
            citations=(expected_placement(rewrite_start + rewrite_clean.index("”") + 1, " ", hit, form="short", pincite=NO_ANCHOR),),
            quotations=(hold.QuotationSpan(
                rewrite_start + rewrite_clean.index("“"), rewrite_start + rewrite_clean.index("”") + 1, False,
            ),),
        )
        quoted_entry = citation.BareMarkerEntry(1, marker_hit.number, marker_hit.chunk_id)
        typed_entries = (quoted_entry, citation.BareMarkerEntry(2, 8, None))

        for split in range(len(model) + 1):
            with self.subTest(split=split):
                screen = Mock(return_value=None)
                paragraph_hold = hold.ParagraphHold[object](self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, screen), **citation_inputs())
                reader = citation.TagReader(self.hits)
                releases = paragraph_hold.feed(reader.feed(model[:split]))
                releases += paragraph_hold.feed(reader.feed(model[split:]) + reader.finish()) + paragraph_hold.finish()
                first, second = releases
                self.assertEqual((first.text, second.text), (first_clean, notice.VERIFYING_PLACEHOLDER + "\n\n"))
                self.assertEqual(composed_text(first), first_text)
                self.assertEqual(first.sentences, (first_span,))
                first_report, second_report = first.report.citations, second.report.citations
                self.assertEqual((first_report.bare_markers, first_report.bare_markers_removed), (1, 1))
                self.assertEqual(first_report.bare_marker_entries, (quoted_entry,))
                self.assertEqual((second_report.bare_markers, second_report.bare_markers_removed), (2, 1))
                self.assertEqual(second_report.bare_marker_entries, typed_entries)
                (held,) = paragraph_hold.held_sentences
                self.assertEqual(held.sentence.text, held_text + "\n")
                self.assertEqual(held.failures, {"free_citation": (hold.CheckFailure("bare_marker", ()),)})
                self.assertEqual(paragraph_hold.model_text(), model)

                pieces, passes = paragraph_hold.check_rewrite(rewrite, held=held)
                self.assertTrue(passes)
                final = paragraph_hold.resolve({held.sentence.position: pieces})
                assert final is not None
                self.assertEqual(final.text, f"{first_clean}{rewrite_clean}\n\n")
                self.assertEqual(composed_text(final), f"{first_text}{rewritten}\n\n")
                final_report = final.report.citations
                self.assertEqual((final_report.bare_markers, final_report.bare_markers_removed), (2, 2))
                self.assertEqual(final_report.bare_marker_entries, typed_entries)
                self.assertEqual(final.sentences, (first_span, rewrite_span))
                screened_opening = "  The register says “The fictitious pier opened”.\n\n"
                self.assertEqual([call.args[0] for call in screen.call_args_list], [
                    screened_opening,
                    f"{screened_opening}{notice.VERIFYING_PLACEHOLDER}\n\n",
                    f"{screened_opening}{notice.REMOVAL_NOTICE}\n\n",
                    f"{screened_opening}The register says “The lantern stayed lit”.\n\n",
                ])
                self.assertEqual(screen.call_args_list[0].args[0], first.text)
                self.assertEqual(screen.call_args_list[1].args[0], first.text + second.text)
                self.assertEqual(screen.call_args.args[0], final.text)
                tripped = paragraph_hold.trip("Fictitious refusal.", separator="\n")
                self.assertEqual(screen.call_args_list[2].args[0], tripped.text)

    def test_quoted_marker_standing_for_words_holds_under_both_checks_at_every_split(self) -> None:
        opening = "The fictitious register begins here"
        model = f"{opening} [SRC:1].\n\nThe keeper wrote “The lantern [7] lit” [SRC:1]."
        repaired_claim = "The keeper wrote “The lantern stayed lit”"
        prose_rewrite = "The lantern lit when the keeper wrote “The fictitious pier opened” [SRC:1]."
        standalone, _ = self.finish_draft(prose_rewrite)
        self.assertEqual(standalone.held_sentences, ())
        self.assertEqual(standalone.report.tallies["quote_verbatim"]["passed"], 1)

        for split in range(len(model) + 1):
            with self.subTest(split=split):
                paragraph_hold, (first, second) = self.finish_draft(model[:split], model[split:])
                self.assertEqual(first.text, f"{opening}.\n\n")
                self.assertEqual(second.text, notice.VERIFYING_PLACEHOLDER)
                (held,) = paragraph_hold.held_sentences
                self.assertEqual(held.failures, {
                    "quote_verbatim": (hold.CheckFailure("not_in_passage", (1,), 1),),
                    "free_citation": (hold.CheckFailure("bare_marker", ()),),
                })
                report = second.report.citations
                self.assertEqual((report.bare_markers, report.bare_markers_removed), (1, 0))

                self.assertFalse(paragraph_hold.check_rewrite(prose_rewrite, held=held)[1])
                pieces, passes = paragraph_hold.check_rewrite(f"{repaired_claim} [SRC:1].", held=held)
                self.assertTrue(passes)
                final = paragraph_hold.resolve({held.sentence.position: pieces})
                assert final is not None
                self.assertEqual(final.text, f"{first.text}{repaired_claim}.")
                for check in held.failures:
                    self.assertEqual(final.report.checks[check], hold.CheckCounts(1, 1, 0))

    def test_quotation_across_a_passage_marker_releases_the_same_span(self) -> None:
        passage = "The fictitious pier [18] opened."
        hit, _ = self.hits
        self.hits = (replace(hit, span=citation.CanonicalSpan(hit.chunk_id, hit.doc_id, 0, len(passage), passage)),)
        shown_quote = "“The fictitious pier opened”"
        shown = f"The keeper wrote {shown_quote}."
        start = shown.index(shown_quote)
        expected = (hold.QuotationSpan(start, start + len(shown_quote), False),)

        for quoted, markers in (("The fictitious pier opened", 0), ("The fictitious pier [18] opened", 1)):
            with self.subTest(quoted=quoted):
                paragraph_hold, (release,) = self.finish_draft(f"The keeper wrote “{quoted}” [SRC:1].")
                self.assertEqual(paragraph_hold.held_sentences, ())
                self.assertEqual(release.text, shown)
                (sentence,) = release.sentences
                self.assertEqual(sentence.quotations, expected)
                report = release.report.citations
                self.assertEqual((report.bare_markers, report.bare_markers_removed), (markers, markers))

    def test_trip_keeps_the_stripped_release_at_every_split(self) -> None:
        hit, marker_hit = self.hits
        marker = f"[{marker_hit.number}]"
        opening = f"The register says “The fictitious {marker} pier opened” [SRC:1].\n\n"
        model = opening + 'The tail says “The lantern stayed [8] lit” [SRC:1].\n\n'
        full = citation.render_citation(hit, pincite=NO_ANCHOR)
        shown = opening.replace(f" {marker}", "").replace("[SRC:1]", full)
        clean = opening.replace(f" {marker}", "").replace(" [SRC:1]", "")
        refusal = "Fictitious refusal."
        for split in range(len(model) + 1):
            with self.subTest(split=split):
                reader = citation.TagReader(self.hits)
                paragraph_hold = hold.ParagraphHold(
                    self.hits, PARAGRAPH_CONFIG, screen=paragraph_screen(self, lambda text: refusal if "The tail says" in text else None), **citation_inputs(),
                )
                first = paragraph_hold.feed(reader.feed(model[:split]))
                second = paragraph_hold.feed(reader.feed(model[split:]))
                (release,) = first + second
                self.assertEqual((release.text, composed_text(release)), (clean, shown))
                self.assertEqual(paragraph_hold.refusal, refusal)
                tripped = paragraph_hold.trip(refusal, separator="\n")
                self.assertEqual(tripped.end, "tripped")
                self.assertEqual((tripped.text, tripped.refusal), (clean, refusal))
                self.assertEqual(tripped.sentences, release.sentences)
                report = tripped.report.citations
                self.assertEqual((report.bare_markers, report.bare_markers_removed), (1, 1))
                self.assertEqual(report.bare_marker_entries, (citation.BareMarkerEntry(1, marker_hit.number, marker_hit.chunk_id),))
                self.assertEqual(report, release.report.citations)

    def test_screen_refuses_a_stripped_quotation_at_release_and_resolution(self) -> None:
        passage = "In the fictitious lantern case, the total offense level is 23."
        quoted = passage.removesuffix(".").replace("is 23", "is [7] 23")
        typed = f'The register says “{quoted}” [SRC:1].'
        stripped = typed.replace(" [7]", "")
        first, _ = self.hits
        hit = replace(first, span=citation.CanonicalSpan(first.chunk_id, first.doc_id, 0, len(passage), passage))

        def judge(text: str) -> guardrail.Trip | None:
            verdict = guardrail.judge_rendered((text,), text)
            return verdict if isinstance(verdict, guardrail.Trip) else None

        self.assertIsNone(judge(typed))
        expected = judge(stripped)
        self.assertIsNotNone(expected)

        for as_rewrite in (False, True):
            with self.subTest(as_rewrite=as_rewrite):
                screen = Mock(side_effect=judge)
                paragraph_hold = hold.ParagraphHold[guardrail.Trip]((hit,), PARAGRAPH_CONFIG, screen=paragraph_screen(self, screen), **citation_inputs())
                reader = citation.TagReader((hit,))
                draft = "The fictitious lantern log agrees [SRC:?]." if as_rewrite else typed
                self.assertEqual(paragraph_hold.feed(reader.feed(draft) + reader.finish()), ())
                self.assertEqual(paragraph_hold.finish(), ())
                if as_rewrite:
                    (pending,) = paragraph_hold.held_sentences
                    pieces, passed = paragraph_hold.check_rewrite(typed, held=pending)
                    self.assertTrue(passed)
                    self.assertIsNone(paragraph_hold.resolve({pending.sentence.position: pieces}))
                self.assertEqual(paragraph_hold.refusal, expected)
                screen.assert_called_once_with('The register says “In the fictitious lantern case, the total offense level is 23”.')

    def test_clean_deadline_trips_at_release_and_resolution_at_every_split(self) -> None:
        base = self.hits[0]
        span = citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(DEADLINE_PASSAGE), DEADLINE_PASSAGE)
        hit = replace(base, span=span)
        question = "What does the fictitious ledger say?"
        supplied, contexts = guardrail.message_context([{"role": "user", "content": question}], 1)
        deadline = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.DATE_NEAR_DEADLINE.pattern_id)

        def screen(text: str) -> guardrail.Trip | None:
            verdict = guardrail.judge_rendered((text,), text, supplied, contexts)
            return verdict if isinstance(verdict, guardrail.Trip) else None

        def finish(draft: str, split: int) -> tuple[hold.ParagraphHold[guardrail.Trip], tuple[hold.Release, ...]]:
            reader = citation.TagReader((hit,))
            paragraph_hold = hold.ParagraphHold((hit,), PARAGRAPH_CONFIG, screen=paragraph_screen(self, screen), **citation_inputs(messages=(question,)))
            releases = paragraph_hold.feed(reader.feed(draft[:split]))
            releases += paragraph_hold.feed(reader.feed(draft[split:]) + reader.finish()) + paragraph_hold.finish()
            return paragraph_hold, releases

        pending = "The fictitious lantern log agrees [SRC:?]."
        for typed, clean, expected in ((TAGGED_DEADLINE, CLEAN_DEADLINE, deadline), (TAGGED_DATE, CLEAN_DATE, None)):
            self.assertIsNone(guardrail.judge_rendered((typed,), typed, supplied, contexts))
            self.assertEqual(guardrail.judge_rendered((clean,), clean, supplied, contexts), expected)
            draft = typed + "\n\n"
            for split in range(len(draft) + 1):
                with self.subTest(stage="release", deadline=expected is not None, split=split):
                    paragraph_hold, releases = finish(draft, split)
                    self.assertEqual(paragraph_hold.held_sentences, ())
                    self.assertEqual(paragraph_hold.refusal, expected)
                    final = paragraph_hold.resolve()
                    if expected is None:
                        (shown,) = releases
                        self.assertEqual(shown.text, CLEAN_DATE + "\n\n")
                        assert final is not None
                        self.assertEqual((final.end, final.text), ("complete", shown.text))
                    else:
                        self.assertEqual(releases, ())
                        self.assertIsNone(final)

            for split in range(len(pending) + 1):
                with self.subTest(stage="resolution", deadline=expected is not None, split=split):
                    paragraph_hold, releases = finish(pending, split)
                    self.assertEqual(releases, ())
                    self.assertIsNone(paragraph_hold.refusal)
                    (held,) = paragraph_hold.held_sentences
                    pieces, accepted = paragraph_hold.check_rewrite(typed, held=held)
                    self.assertTrue(accepted)
                    final = paragraph_hold.resolve({held.sentence.position: pieces})
                    self.assertEqual(paragraph_hold.refusal, expected)
                    if expected is None:
                        assert final is not None
                        self.assertEqual((final.end, final.text), ("complete", CLEAN_DATE))
                        (shown,) = final.releases
                        self.assertEqual(shown.text, CLEAN_DATE)
                    else:
                        self.assertIsNone(final)

    def test_paraphrase_pincite_arm_follows_the_sentence_and_its_rewrite(self) -> None:
        self.pier = "The fictitious pier opened. The lantern stayed lit until dawn."
        first_page, second_page = self.set_pier_pages()
        base = self.hits[0]
        hit = replace(base, span=citation.CanonicalSpan(base.chunk_id, base.doc_id, 0, len(self.pier), self.pier))
        claim = self.pier.split(". ")[1].removesuffix(".")
        typed = f"{claim} [SRC:1]."
        for arm, expected in (
            ("off", citation.MentionPincite("ranged", None, "passage", f"{first_page}–{second_page[-2:]}")),
            ("on", citation.MentionPincite("pinned", None, "span", second_page)),
        ):
            for rewrite in (False, True):
                with self.subTest(arm=arm, rewrite=rewrite):
                    config = {**PARAGRAPH_CONFIG, PARAPHRASE_PINCITE: arm}
                    gate = hold.ParagraphHold[object]((hit,), config, **citation_inputs())
                    reader = citation.TagReader((hit,))
                    draft = f"{claim} [SRC:1][SRC:?]." if rewrite else typed
                    releases = gate.feed(reader.feed(draft) + reader.finish()) + gate.finish()
                    if rewrite:
                        self.assertEqual(releases, ())
                        (pending,) = gate.held_sentences
                        pieces, passed = gate.check_rewrite(typed, held=pending)
                        self.assertTrue(passed)
                        final = gate.resolve({pending.sentence.position: pieces})
                    else:
                        (release,) = releases
                        self.assertEqual(release.report.paraphrase_pincite, arm)
                        self.assertEqual(release.report.citations.pincite_basis, {expected.basis: 1})
                        final = gate.resolve()
                    assert final is not None
                    self.assertEqual(final.report.paraphrase_pincite, arm)
                    self.assertEqual(final.report.citations.pincite_basis, {expected.basis: 1})
                    self.assertEqual(final.sentences[0].citations, (
                        expected_placement(len(claim), " ", hit, form="full", pincite=expected),
                    ))

    def test_two_quotations_of_one_hit_keep_their_own_pages_and_count_once(self) -> None:
        """Each released quotation keeps its own page through final resolution."""
        first_page, second_page = self.set_pier_pages()
        hit, _ = self.hits
        first_quote, second_quote = self.pier.removesuffix(".").split(". ")
        first_claim = f"The register says “{first_quote}”"
        second_claim = f"It also says “{second_quote}”"
        paragraph_hold, (first, second) = self.finish_draft(f"{first_claim} [SRC:1].\n\n{second_claim} [SRC:1].")
        self.assertEqual((first.text, second.text), (f"{first_claim}.\n\n", f"{second_claim}."))
        first_cite = expected_placement(
            len(first_claim), " ", hit, form="full", pincite=citation.MentionPincite("pinned", None, "quotation", first_page),
        )
        second_cite = expected_placement(
            len(second_claim), " ", hit, form="short", pincite=citation.MentionPincite("pinned", None, "quotation", second_page),
        )
        self.assertEqual(first.sentences[0].citations, (first_cite,))
        self.assertEqual(second.sentences[0].citations, (second_cite,))
        self.assertIn(first_page, first.sentences[0].citations[0].text)
        self.assertIn(second_page, second.sentences[0].citations[0].text)
        self.assertEqual(first.report.citations.pincites, {"pinned": 1})

        final = paragraph_hold.resolve()
        assert final is not None
        self.assertEqual(final.text, first.text + second.text)
        self.assertEqual([span.citations for span in final.sentences], [
            (first_cite,), (replace(second_cite, offset=len(first.text) + second_cite.offset),),
        ])
        self.assertEqual(final.report.citations, second.report.citations)
        counts = final.report.citations
        self.assertEqual((counts.full, counts.short), (1, 1))
        self.assertEqual(counts.pincites, {"pinned": 2})
        self.assertEqual(counts.pincite_basis, {"quotation": 2})
        self.assertEqual(counts.pincite_hits, (citation.PinciteHitCounts(hit.number, hit.chunk_id, {"pinned": 2}),))
        assert hit.page_facts is not None
        for record in (hit, hit.page_facts, *hit.page_facts.rows, first, second, final):
            for label in (first_page, second_page):
                with self.subTest(record=type(record).__name__, label=label):
                    self.assertNotIn(label, repr(record))

    def test_tags_in_one_run_use_quotation_and_passage_bases(self) -> None:
        """Only the tag whose passage supplies the quotation takes its page."""
        page, _ = self.set_pier_pages()
        first, second = self.hits
        assert second.span is not None
        boundary = second.span.text.index(self.flag)
        second = replace(second, reporter_cites=("999 F.4th 73309",), page_facts=citation.PageFacts((
            citation.PageRow("73310", 0, boundary),
            citation.PageRow("73311", boundary, second.span.char_end),
        ), 1, 73310))
        self.hits = (first, second)
        text = f"The register says “{self.pier.split('. ', 1)[0]}”"
        _, (release,) = self.finish_draft(f"{text} [SRC:1] [SRC:2].")
        self.assertEqual(release.text, text + ".")
        (span,) = release.sentences
        self.assertEqual(span.citations, (
            expected_placement(
                len(text), " ", first, form="full", pincite=citation.MentionPincite("pinned", None, "quotation", page),
            ),
            expected_placement(
                len(text), "; ", second, form="full", pincite=citation.MentionPincite("ranged", None, "passage", "73310–11"),
            ),
        ))
        self.assertEqual(release.report.citations.pincite_basis, {"quotation": 1, "passage": 1})
        self.assertEqual(release.report.citations.pincite_hits, (
            citation.PinciteHitCounts(first.number, first.chunk_id, {"pinned": 1}),
            citation.PinciteHitCounts(second.number, second.chunk_id, {"ranged": 1}),
        ))

    def test_uncovered_full_mention_can_be_followed_by_a_paged_short_mention(self) -> None:
        """An uncovered passage leaves the quotation's later page available."""
        _, page = self.set_pier_pages(include_first=False)
        hit, _ = self.hits
        paraphrase = "The register describes the pier"
        quotation = f"It says “{self.pier.split('. ', 1)[1].removesuffix('.')}”"
        _, (release,) = self.finish_draft(f"{paraphrase} [SRC:1]. {quotation} [SRC:1].")
        unavailable = citation.MentionPincite("unpinciteable", "uncovered", "passage", None)
        self.assertEqual(release.text, f"{paraphrase}. {quotation}.")
        self.assertEqual([span.citations for span in release.sentences], [
            (expected_placement(len(paraphrase), " ", hit, form="full", pincite=unavailable),),
            (expected_placement(
                len(f"{paraphrase}. {quotation}"), " ", hit,
                form="short", pincite=citation.MentionPincite("pinned", None, "quotation", page),
            ),),
        ])
        self.assertEqual(composed_text(release).count(notice.UNPINCITEABLE_LINE), 1)
        self.assertEqual(release.report.citations.pincites, {"uncovered": 1, "pinned": 1})
        self.assertEqual(release.report.citations.unpinciteable_lines, 1)

    def test_repaired_quotation_takes_the_rewrites_page(self) -> None:
        """A repaired sentence displays the page of its replacement quotation."""
        first_page, second_page = self.set_pier_pages()
        hit, _ = self.hits
        before, after = self.pier.removesuffix(".").split(". ")
        paragraph_hold, releases = self.finish_draft(f"The register says “{before}” [SRC:1][SRC:?].")
        self.assertEqual(releases, ())

        claim = f"The register says “{after}”"
        reader = citation.TagReader(self.hits)
        pieces = reader.feed(f"{claim} [SRC:1].") + reader.finish()
        final = paragraph_hold.resolve({hold.Position(1, 1): pieces})
        assert final is not None
        self.assertEqual(final.text, claim + ".")
        (span,) = final.sentences
        self.assertEqual(span.citations, (expected_placement(
            len(claim), " ", hit, form="full", pincite=citation.MentionPincite("pinned", None, "quotation", second_page),
        ),))
        self.assertIn(second_page, span.citations[0].text)
        self.assertNotIn(first_page, span.citations[0].text)
        self.assertEqual(final.report.sentences, hold.CheckCounts(1, 1, 0))
        self.assertEqual(final.report.citations.pincite_basis, {"quotation": 1})
        self.assertEqual(final.report.citations.pincite_hits, (
            citation.PinciteHitCounts(hit.number, hit.chunk_id, {"pinned": 1}),
        ))

    def test_a_rewrite_must_keep_the_failed_words_quoted_and_supported(self) -> None:
        first, second = self.hits
        pier_quote = self.pier.split(".", 1)[0]
        first_claim = f"The keeper wrote “{pier_quote}” [SRC:1]"
        last_quote = f"“{self.flag}”"
        draft = f"{first_claim} and used {self.flag} to describe {last_quote} [SRC:1]."
        retagged = draft.removesuffix("[SRC:1].") + "[SRC:2]."
        opening = "The fictitious register begins here"
        rendered_opening = f"{opening} {citation.render_citation(first, pincite=NO_ANCHOR)}. "
        rendered_repair = (
            f"The keeper wrote “{pier_quote}” {citation.render_citation(first, short=True)} and used {self.flag} "
            f"to describe {last_quote} {citation.render_citation(second, pincite=NO_ANCHOR)}."
        )
        position = hold.Position(1, 2)
        entry = hold.HoldEntry(position, "quote_verbatim", "in_other_passage", (1,), (first.chunk_id,), None, ordinal=2)
        tally = {"read": 2, "passed": 1, "in_other_passage": 1}

        for case, rewrite, repaired in (
            ("still unsupported", retagged.replace(last_quote, "“a fictitious violet pennant”"), False),
            ("all marks dropped", draft.replace("“", "").replace("”", ""), False),
            ("only the failed quotation loses its marks", draft.replace(last_quote, self.flag), False),
            ("only the tag changes", retagged, True),
        ):
            with self.subTest(rewrite=case):
                paragraph_hold, (release,) = self.finish_draft(f"{opening} [SRC:1]. {draft}")
                self.assertEqual(composed_text(release), rendered_opening + notice.VERIFYING_PLACEHOLDER)
                self.assertEqual(release.sentences[-1].quotations, ())
                self.assertEqual(release.report.entries, (entry,))
                self.assertEqual(release.report.sentences, hold.CheckCounts(1, 0, 0))
                (held,) = paragraph_hold.held_sentences
                pieces, passes = paragraph_hold.check_rewrite(rewrite, held=held)
                self.assertEqual(passes, repaired)
                final = paragraph_hold.resolve({position: pieces if passes else None})
                assert final is not None
                self.assertEqual(composed_text(final), rendered_opening + (rendered_repair if repaired else notice.REMOVAL_NOTICE))
                if not repaired:
                    self.assertEqual(final.sentences[-1].quotations, ())
                self.assertEqual(final.report.entries, (replace(entry, end="repaired" if repaired else "removed"),))
                counts = hold.CheckCounts(1, int(repaired), int(not repaired))
                self.assertEqual(final.report.sentences, counts)
                self.assertEqual(final.report.checks["quote_verbatim"], counts)
                for report in (release.report, final.report):
                    self.assertEqual({word: count for word, count in report.tallies["quote_verbatim"].items() if count}, tally)
                for record in (held, release, final, final.report):
                    self.assertNotIn(self.flag, repr(record))

    def test_a_multi_sentence_quotation_is_checked_as_one_sentence(self) -> None:
        first, _ = self.hits
        beginning, ending = self.pier.split(". ", 1)
        tail = "The fictitious entry ends here."
        paragraph_hold, (release,) = self.finish_draft(
            f"The keeper wrote “{beginning}.", f" {ending}” [SRC:1] {tail}",
        )
        claim = f"The keeper wrote “{self.pier}”"
        self.assertEqual(release.text, f"{claim} {tail}")
        self.assertEqual(release.sentences[0].citations, (
            expected_placement(len(claim), " ", first, form="full", pincite=NO_ANCHOR),
        ))
        self.assertEqual([span.quotations for span in release.sentences], [
            (hold.QuotationSpan(claim.index("“"), len(claim), True),), (),
        ])
        self.assertEqual(release.report.sentences_checked, 2)
        self.assertEqual(release.report.source_claims_shown, 1)
        self.assertEqual(release.report.entries, ())
        self.assertEqual(
            {word: count for word, count in release.report.tallies["quote_verbatim"].items() if count},
            {"read": 1, "passed": 1},
        )
        self.assertEqual(paragraph_hold.held_sentences, ())

    def test_closing_an_unclosed_quotation_passes_unless_a_later_sentence_read_it_open(self) -> None:
        pier_quote = self.pier.split(".", 1)[0]
        held_claim = f'The keeper wrote "{pier_quote} [SRC:1].'
        rewrite = f'The keeper wrote "{pier_quote}" [SRC:1].'
        later = "The keeper may have erred here."

        for case, draft, repaired in (
            ("the paragraph's last sentence", held_claim, True),
            ("a later sentence read inside the open quotation", f"{held_claim} {later}", False),
            ("a later paragraph", f"{held_claim}\n\n{later}", True),
        ):
            with self.subTest(draft=case):
                paragraph_hold, _ = self.finish_draft(draft)
                held = next(checked for checked in paragraph_hold.held_sentences if "quote_verbatim" in checked.failures)
                self.assertEqual(held.failures["quote_verbatim"][0].reason, "unclosed")
                _, passes = paragraph_hold.check_rewrite(rewrite, held=held)
                self.assertEqual(passes, repaired)

    def test_a_failed_quotation_without_literal_words_still_binds_the_rewrite(self) -> None:
        pier_quote = self.pier.split(".", 1)[0]
        lantern_quote = self.pier.split(". ", 1)[1].removesuffix(".")
        bracketed = f"The keeper wrote “{pier_quote}” and “[a fictitious harbor]” [SRC:1]."
        stray = "The keeper wrote that the fictitious pier closed” [SRC:1]."

        for case, draft, rewrite, repaired in (
            ("bracketed words left as prose", bracketed, f"The keeper wrote “{pier_quote}” and a fictitious harbor [SRC:1].", False),
            ("bracketed quotation dropped", bracketed, f"The keeper wrote “{pier_quote}” [SRC:1].", True),
            ("stray mark's words left as prose", stray,
             f"The keeper wrote that the fictitious pier closed and “{lantern_quote}” [SRC:1].", False),
            ("stray mark's words replaced", stray, f"The keeper wrote that “{pier_quote}” [SRC:1].", True),
            ("bracketed words left as prose between two cited quotations", bracketed,
             f'The keeper wrote "{pier_quote}" [SRC:1] meant a fictitious harbor and ". . . {lantern_quote}" [SRC:1].',
             False),
            ("bracketed words left as prose across a line of the rewrite", bracketed,
             f'In [SRC:1], the keeper wrote "{pier_quote}".\n'
             f'The keeper meant a fictitious harbor and ". . . {lantern_quote}" [SRC:1].',
             False),
            ("bracketed words left as prose broken by a line", bracketed,
             f'The keeper meant a fictitious\nharbor and "{pier_quote}" [SRC:1].', False),
            ("stray mark's words after a passing quotation left as prose",
             f"The keeper wrote “{pier_quote}” and a fictitious harbor” [SRC:1].",
             f"The keeper wrote “{pier_quote}” and a fictitious harbor [SRC:1].", False),
        ):
            with self.subTest(rewrite=case):
                paragraph_hold, _ = self.finish_draft(draft)
                (held,) = paragraph_hold.held_sentences
                self.assertIn("quote_verbatim", held.failures)
                _, passes = paragraph_hold.check_rewrite(rewrite, held=held)
                self.assertEqual(passes, repaired)
