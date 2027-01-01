"""Exercise the last-mile definition against encoder-built Legal turns and the Pipe."""

import ast
import asyncio
import json
import re
import sys
import unittest
from collections.abc import Sequence
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any, Literal, get_args
from unittest.mock import patch

import httpx
from legal_pipe_loader import load_pipe
from test_legal_pipe import answer_look_frames
from test_research_door import RENDERED, stream_envelope, turn_pool_reply
from test_turn_legs import turn_fixture
from test_turn_notice import MIXED_FACTS
from test_turns_door import FakeHost

from gideon import guardrail
from gideon.evaluation import lastmile, research_door
from gideon.host.staging import DIGEST_PATTERN
from gideon.turn import events, notice
from gideon.turn.scope import SearchedCorpus

ROOT = Path(__file__).resolve().parents[1]
PIPE = load_pipe(ROOT / "compose/open-webui/functions/legal_pipe.py")
CORPUS = SearchedCorpus(("Fictitious Court of Paper Appeals",), "2099-04-01")
EMPTY_CORPUS = SearchedCorpus((), "")
NO_OVERFLOW = notice.OverflowCounts()
OTHER_SNAPSHOT = ("corpus-2098-12-31",)
QUESTION = "What did the fictitious court say about paper receipts?"
EVERY_INSTANCE_QUESTION = "List every fictitious decision about paper receipts."
CHIP_DOCUMENT = "Fictitious chip document with the yellow receipt passage."
PANEL_HEADING = "Fictitious treatment panel heading"
LABEL = "Fictitious party"
CITATION = "Fictitious citation"
PIN_CITE = "Fictitious paper opinion at 12"
CLAIM = "The fictitious court wrote “Keep the yellow receipt.”"
PROSE = "The fictitious clerk stored it in a dry place."
REASONS = tuple(get_args(notice.RemovalReason))
STATUTE_FACTS = notice.StatuteFacts((notice.StatuteSection("18", "9901A"),), year=2099)


def wire_parts(parts: Sequence[notice.ClosingPart]) -> tuple[events.ClosingPartPayload, ...]:
    payloads: list[events.ClosingPartPayload] = []
    for part in parts:
        payload: events.ClosingPartPayload = {"kind": part.kind, "text": part.text}
        if part.counts:
            payload["reasons"] = [{"reason": reason, "count": count} for reason, count in part.counts]
        payloads.append(payload)
    return tuple(payloads)


def stream(
    end: events.EndWord = "complete", *,
    corpus: SearchedCorpus = CORPUS,
    fixed_text: str | None = None,
    support: Literal["ok", "thin"] = "ok",
    closing_sentence: lastmile.ClosingSentence | None = None,
    cited: bool = True,
    overflow: notice.OverflowCounts = NO_OVERFLOW,
    reasons: Sequence[notice.RemovalReason] = (),
    lockfiles: tuple[str, ...] | None = None,
    prose: str = PROSE,
    pincite: str = PIN_CITE,
    statutes: notice.StatuteFacts | None = None,
) -> tuple[bytes, ...]:
    """Encode the same input for both readers, with two chips on generated turns."""

    retrieval = turn_pool_reply()
    lockfiles = tuple(retrieval["generation"]["lockfiles"]) if lockfiles is None else lockfiles
    retrieval["generation"]["lockfiles"] = list(lockfiles)
    passages: list[bytes] = []
    phases: list[bytes] = []
    spans: list[events.SentencePayload] = []
    family = guardrail.DEADLINE_FAMILY.name if end == "tripped" else None
    checked = fixed_text is None and end in ("complete", "truncated")
    if closing_sentence == "scope":
        retrieval["provenance"]["route"] = "existence"
    if fixed_text is not None:
        retrieval.update(support_level="none", final_set=[])
        if end == "complete":
            retrieval["provenance"]["route"] = "existence"
            retrieval["provenance"]["support"]["exemption"] = "existence"
        text = fixed_text
    else:
        retrieval.update(support_level=support, final_set=retrieval["final_set"][:2])
        phases.append(events.phase("generate", 1, line="Fictitious generation status."))
        for hit in retrieval["final_set"]:
            number = hit["number"]
            passages.append(events.passage(
                number, hit["chunk_id"], hit["pool_rank"],
                name=f"{LABEL} [{number}]", citation=f"{CITATION} [{number}]", document=CHIP_DOCUMENT,
                payload={
                    **hit, "doc_id": f"fictitious-opinion-{number}", "section_type": "majority",
                    "case": str(99000 + number), "writing": "majority",
                },
                risk_state="negative" if number == 1 else None,
                risk_parenthetical="(overruled by Fictitious Octopus)" if number == 1 else None,
                bare_citation=CITATION if number == 1 else "",
                badges=("unpublished", "persuasive") if number == 1 else ("unknown", "fictitious badge"),
                treatment_panel={"heading": PANEL_HEADING, "paragraphs": ["Fictitious treatment text."]} if number == 1 else None,
            ))
        text = notice.NOTHING_SURVIVES_NOTICE if end == "unverified" else ""
        if checked:
            text = f"{CLAIM}\n\n{prose}" if cited else prose
            if cited:
                spans.append({
                    "start": 0, "end": len(CLAIM), "kind": "source_claim", "shown": "sentence", "details": (),
                    "citations": [{
                        "offset": len(CLAIM), "passage": 1, "before": " ", "text": pincite,
                        "form": "full", "bare_text": pincite, "unpinciteable_line": None,
                        "pages": pincite.rsplit(" ", 1)[-1], "pincite": "found", "full_bare_text": pincite,
                    }],
                    "quotations": [{"start": CLAIM.index("“"), "end": len(CLAIM), "whole": True}], "reason": None,
                })
            spans.append({
                "start": len(text) - len(prose), "end": len(text), "kind": "analysis", "shown": "sentence",
                "details": (), "citations": [], "quotations": [], "reason": None,
            })
        if end != "unverified":
            for index, reason in enumerate(reasons):
                text += ("\n\n" if checked and index == 0 else " ") if text else ""
                start = len(text)
                text += notice.REMOVAL_NOTICE
                spans.append({
                    "start": start, "end": len(text), "kind": "source_claim", "shown": "removed",
                    "details": (), "citations": [], "quotations": [], "reason": reason,
                })

    parts = notice.closing_parts(
        corpus, lockfiles, checked_text=checked, cited_text=checked and cited,
        support_level=support, closing_sentence=closing_sentence, overflow=overflow,
        refusal=guardrail.refusal_for(family) if family is not None else None,
        truncated=end == "truncated", removal_reasons=reasons,
        statutes=statutes,
    )
    return (
        *passages, events.phase("retrieve", retrieval, line="Fictitious retrieval status."), *phases,
        *((events.text(text, spans),) if checked else ()),
        events.answer(text, end, {"total": 10.0}, family=family, sentences=spans, parts=wire_parts(parts)),
    )


def placed(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Number each stored chip's marker by its place, as the Pipe's own turn writes it."""

    marker = re.compile(r" \[[1-9][0-9]*\]$")
    name_marker = re.compile(r"\u00a0\[[1-9][0-9]*\]$")
    result = []
    for ordinal, entry in enumerate(entries, 1):
        citation_block, *documents = entry["document"]
        label, citation, notes_and_link = citation_block.split("\n\n", 2)
        result.append({
            **entry,
            "source": {**entry["source"], "name": name_marker.sub(f"\u00a0[{ordinal}]", entry["source"]["name"])},
            "document": ["\n\n".join((label, marker.sub(f" [{ordinal}]", citation), notes_and_link)), *documents],
        })
    return result


def stored_for_chunk(entry: dict[str, Any], chunk_id: str) -> dict[str, Any]:
    """Give a stored-only source its own id in the metadata and opinion link."""
    citation, *documents = entry["document"]
    return {
        **entry,
        "metadata": [item | {"source": chunk_id} for item in entry["metadata"]],
        "document": [citation.replace(entry["metadata"][0]["source"], chunk_id), *documents],
    }


def read_door(frames: Sequence[bytes], prompt: str = QUESTION) -> lastmile.DoorReading:
    host = FakeHost()
    with patch.object(host, "run", return_value=stream_envelope(frames, 1.0)):
        reply = research_door.send_full(host, RENDERED, prompt)
    assert isinstance(reply, research_door.FullReply), reply
    return lastmile.read_door(reply, prompt)


def render_pipe(
    frames: Sequence[bytes], *, look: Literal["lean", "cards", "inline"] = "cards",
) -> tuple[str, list[dict[str, Any]]]:
    """Feed the encoded events through the Pipe's turn and capture its source events."""

    sources: list[dict[str, Any]] = []

    async def emit(event: dict[str, Any]) -> None:
        if event["type"] == "source":
            sources.append(event["data"])

    async def turn() -> str:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"".join(frames)))
        client = httpx.AsyncClient(transport=transport)
        with patch.object(httpx, "AsyncClient", return_value=client):
            content = await PIPE._turn(
                "http://fixture-api/turn", b"{}", {}, emit, streamed=True, look=look,
            )
        assert isinstance(content, str), content
        return content

    return asyncio.run(turn()), sources


def door_for_look(case: dict[str, Any]) -> lastmile.DoorReading:
    """Read the noted answer's parts and build its chips from the passages as sent."""
    answer = case["answer"]
    passages = tuple(research_door.Passage(
        passage["number"], passage["chunk_id"], passage["payload"]["doc_id"], passage["document"],
        name=passage["name"], citation=passage["citation"], bare_citation=passage["bare_citation"],
        badges=tuple(passage["badges"]), risk_parenthetical=passage["risk_parenthetical"],
    ) for passage in case["passages"])
    return lastmile.DoorReading(
        mode="parts", form="noted", end=answer["end"], paragraphs=tuple(answer["text"].split("\n\n")),
        parts={part["kind"]: part["text"] for part in answer["parts"]},
        chips=tuple(map(lastmile._door_chip, passages)), lockfiles=("corpus-2099-04-01",),
        support_level="thin", closing_sentence=None,
    )


class LastMile(unittest.TestCase):
    def assert_difference(
        self, door: lastmile.DoorReading, content: object, sources: object, kind: lastmile.Element, position: int = 1,
    ) -> lastmile.Row:
        row = lastmile.compare(door, lastmile.read_stored(content, sources))
        self.assertEqual(row.difference, lastmile.Difference(kind, position))
        self.assertEqual(row.compared[-1], kind)
        return row

    def test_whole_mode_matches_fixed_pipe_notes_paragraph_for_paragraph(self) -> None:
        cases: tuple[tuple[events.EndWord, str], ...] = (
            ("abstained", notice.abstention_notice(CORPUS, ())),
            ("abstained", notice.abstention_notice(CORPUS, (), facts=MIXED_FACTS)),
            ("abstained", notice.scope_notice(CORPUS, ("Fictitious Court of Parchment",))),
            ("complete", notice.empty_result(CORPUS, ())),
            ("complete", notice.empty_result(CORPUS, (), facts=MIXED_FACTS)),
        )
        for end, text in cases:
            with self.subTest(end=end, notice=text.splitlines()[0]):
                frames = stream(end, fixed_text=text)
                door = read_door(frames)
                content, sources = render_pipe(frames)
                row = lastmile.compare(door, lastmile.read_stored(content, sources))
                self.assertEqual((row.mode, row.end, row.shape), ("whole", end, ("note",)))
                self.assertEqual(row.compared, ("shape", "notice", "source"))
                self.assertIsNone(row.difference)
                self.assertFalse(row.reach_only)
                self.assertEqual(row.statute_alerts, 0)
                self.assertEqual(sources, [])

                # Change a letter in the second paragraph while preserving the alert.
                first, remainder = content.split("\n>\n> ", 1)
                changed = ("z" if remainder[0] != "z" else "x") + remainder[1:]
                self.assert_difference(door, f"{first}\n>\n> {changed}", sources, "notice", 2)
                self.assert_difference(door, content + "\n\nFictitious trailing text.", sources, "shape", 2)
                self.assert_difference(door, content + "\n", sources, "notice", len(door.paragraphs) + 1)
                _, extra_sources = render_pipe(stream())
                self.assert_difference(door, content, extra_sources, "source")
                self.assertIsNone(lastmile.compare(door, lastmile.read_stored(content, None)).difference)

    def test_parts_counts_cards_prose_marks_tables_alerts_and_panels(self) -> None:
        frames = stream(support="thin", reasons=REASONS[:2])
        door = read_door(frames)
        content, sources = render_pipe(frames)
        stored = lastmile.read_stored(content, sources)
        row = lastmile.compare(door, stored)
        self.assertEqual(door.form, "noted")
        self.assertTrue(stored.checked)
        self.assertTrue(stored.cited)
        self.assertEqual(row.mode, "parts")
        self.assertEqual(row.shape, (
            "thin-support", "card", "treatment", "prose", "removal-mark", "sources-table", "note", "footer",
        ))
        self.assertEqual(row.compared, ("shape", "source", "reach", "thin-support", "footer", "removals"))
        self.assertIsNone(row.difference)
        self.assertEqual((row.cards, row.prose, row.removal_marks, row.table_rows), (1, 1, 1, 1))
        self.assertEqual((row.treatment_alerts, row.treatment_panels), (1, 1))
        self.assertEqual(row.statute_alerts, 0)
        self.assertEqual((row.door_removals, row.stored_removals), (2, 2))
        self.assertEqual((row.shared, row.door_only, row.stored_only, row.reordered), (len(sources), 0, 0, False))

        content, sources = render_pipe(stream(
            support="thin", prose="A different fictitious paragraph.", pincite="Fictitious paper opinion at 37",
        ))
        sources[0]["document"][2] = "A different fictitious treatment document."
        independent = lastmile.compare(door, lastmile.read_stored(content, sources))
        self.assertIsNone(independent.difference)
        self.assertEqual((independent.door_removals, independent.stored_removals, independent.treatment_panels), (2, 0, 1))

    def test_stored_labelled_writings_have_the_same_card_and_table_reading(self) -> None:
        case = json.loads((ROOT / "tests/fixtures/turn/answer-looks.json").read_text(encoding="utf-8"))["labelled-writings"]
        stored = lastmile.read_stored(case["cards"]["stored"], None)
        self.assertEqual(tuple(block.kind for block in stored.blocks), ("card", "card", "treatment", "card", "card", "sources-table"))
        self.assertTrue(stored.checked)
        self.assertTrue(stored.cited)
        self.assertEqual(stored.owed_form(None), "noted")
        self.assertEqual(stored.removed_sentences, 0)
        self.assertEqual(stored.blocks[-1].table_rows, len(case["passages"]))

    def test_each_lean_fixture_has_its_own_block_sequence(self) -> None:
        shapes = {
            "addresses": ("thin-support", "card", "prose", "prose", "prose", "prose", "prose", "prose", "prose",
                          "sources-table", "note", "footer"),
            "cited": ("card", "card", "prose", "card", "card", "card", "treatment", "treatment",
                      "sources-table", "note", "unknown"),
            "same-name": ("card", "treatment", "treatment", "sources-table"),
            "shown-names": ("card", "treatment", "sources-table"),
            "thin": ("unknown", "card", "sources-table", "note", "unknown"),
            "refusal": ("card", "unknown", "sources-table", "note"),
            "cut-short": ("card", "unknown", "sources-table", "note", "unknown"),
            "statutes": ("card", "unknown", "statutes", "sources-table", "note", "unknown"),
            "uncited": ("prose",),
            "replaced-abstained": ("note",),
            "replaced-unverified": ("note",),
            "replaced-complete": ("note",),
            "joined-quotation": ("card", "sources-table"),
            "pincite-full-then-short": ("card", "sources-table"),
            "pincite-short-then-full": ("card", "sources-table"),
            "pincite-short-alone-with-page": ("card", "sources-table"),
            "pincite-short-alone-with-none": ("card", "sources-table"),
            "pincite-both-forms-different-pages": ("card", "sources-table"),
            "pincite-docket": ("card", "sources-table"),
            "hyphenated-caption": ("card", "sources-table"),
            "labelled-writings": ("card", "treatment", "sources-table"),
            "three-sources": ("card", "treatment", "sources-table", "note", "footer"),
            "grouped-writings": ("card", "sources-table", "note", "footer"),
            "removed-single": ("card", "sources-table", "note", "footer"),
            "removed-runs": ("card", "card", "card", "card", "card", "sources-table", "note", "footer"),
            "matter-document": ("card", "card", "sources-table"),
            "matter-address": ("card", "sources-table"),
            "matter-facts": ("card", "card", "card", "card", "sources-table"),
            "attachments": ("unknown", "unknown", "card", "sources-table", "note", "unknown"),
            "attachments-replaced": ("note",),
        }

        drawing_shapes = {
            "address-split": ("prose",),
            "shared-box": ("card", "sources-table"),
            "paragraph-split": ("card", "prose", "sources-table"),
            "sentence-split": ("card", "prose", "sources-table"),
            "continued-paragraph": ("prose", "card", "prose", "sources-table"),
            "flagged-source": ("card", "treatment", "sources-table"),
            "placeholder": ("card", "sources-table"),
            "tripped": ("card", "unknown", "sources-table"),
            "citation-only": ("prose", "card", "sources-table"),
            "same-name": ("card", "treatment", "sources-table"),
            "lower-pill": ("card", "treatment", "sources-table"),
            "joined-quotation": ("card", "sources-table"),
            "pincite-full-then-short-split": ("card", "sources-table"),
            "labelled-writings": ("card", "treatment", "sources-table"),
            "three-sources": ("card", "treatment", "sources-table", "note", "footer"),
            "grouped-writings": ("card", "sources-table", "note", "footer"),
            "removed-single": ("card", "sources-table", "note", "footer"),
            "removed-runs": ("card", "card", "card", "card", "card", "sources-table", "note", "footer"),
        }

        def unknown_alerts(content: str) -> tuple[str, ...]:
            return tuple(
                paragraph for paragraph in content.split("\n\n") if paragraph.startswith("> [!")
                and tuple(block.kind for block in lastmile.read_stored(paragraph, None).blocks) == ("unknown",)
            )

        for fixture, expected in (("answer-looks.json", shapes), ("answer-drawings.json", drawing_shapes)):
            cases = turn_fixture(fixture)
            self.assertEqual(set(cases), set(expected))
            for name, case in cases.items():
                with self.subTest(fixture=fixture, case=name):
                    lean_content = case["lean"]["stored"]
                    cards_content = case["cards"]["stored"]
                    lean = lastmile.read_stored(lean_content, None)
                    cards = lastmile.read_stored(cards_content, None)
                    self.assertEqual(tuple(block.kind for block in lean.blocks), expected[name])
                    self.assertEqual(lean.removed_sentences, 0)
                    self.assertEqual((lean.checked, lean.cited), (cards.checked, cards.cited))
                    self.assertEqual(
                        sum(block.table_rows for block in lean.blocks), sum(block.table_rows for block in cards.blocks),
                    )
                    unknown = unknown_alerts(lean_content)
                    self.assertEqual(unknown, unknown_alerts(cards_content))
                    self.assertEqual(len(unknown), expected[name].count("unknown"))

    def test_lean_service_notices_pass_the_released_comparison(self) -> None:
        cases = (
            stream("abstained", fixed_text=notice.abstention_notice(CORPUS, ())),
            stream("complete", fixed_text=notice.empty_result(CORPUS, ())),
            stream("unverified"),
            stream("tripped"),
            stream("truncated", statutes=STATUTE_FACTS),
            stream(),
            stream(cited=False),
            stream(support="thin", closing_sentence="scope"),
        )
        for frames in cases:
            door = read_door(frames)
            with self.subTest(end=door.end, form=door.form, support=door.support_level):
                content, sources = render_pipe(frames, look="lean")
                row = lastmile.compare(door, lastmile.read_stored(content, sources))
                self.assertNotIn("unknown", row.shape)
                self.assertIsNone(row.difference)


    def test_statute_alerts_are_counted_without_comparing_the_two_turns_text(self) -> None:
        other = notice.StatuteFacts((notice.StatuteSection("21", "9902"),), year=2098)
        for door_facts, stored_facts in (
            (STATUTE_FACTS, STATUTE_FACTS), (STATUTE_FACTS, None), (None, STATUTE_FACTS), (STATUTE_FACTS, other),
        ):
            with self.subTest(door_facts=door_facts, stored_facts=stored_facts):
                door = read_door(stream(statutes=door_facts))
                content, sources = render_pipe(stream(statutes=stored_facts))
                stored = lastmile.read_stored(content, sources)
                row = lastmile.compare(door, stored)
                self.assertIsNone(row.difference)
                self.assertEqual(row.compared, ("shape", "source", "reach", "thin-support", "footer", "removals"))
                self.assertIs("statutes" in door.parts, door_facts is not None)
                self.assertEqual(row.statute_alerts, int(stored_facts is not None))
                self.assertEqual(row.metrics()["statute_alerts"], row.statute_alerts)
                expected_shape: tuple[lastmile.BlockKind, ...] = ("card", "treatment", "prose")
                if stored_facts is not None:
                    paragraph = notice.statutes_notice(stored_facts)
                    self.assertIn(PIPE._alert(PIPE._WARNING, paragraph), content)
                    (block,) = (block for block in stored.blocks if block.kind == "statutes")
                    self.assertEqual(block.paragraphs, (paragraph,))
                    self.assertNotIn(paragraph, repr(block))
                    expected_shape += ("statutes",)
                self.assertEqual(row.shape, (*expected_shape, "sources-table", "note", "footer"))
                self.assertEqual(row.treatment_alerts, 1)

    def test_statutes_without_a_card_are_a_shape_difference_at_the_first_bad_block(self) -> None:
        door = read_door(stream(statutes=STATUTE_FACTS))
        cited, _ = render_pipe(stream(statutes=STATUTE_FACTS))
        paragraph = notice.statutes_notice(STATUTE_FACTS)
        alert = PIPE._alert(PIPE._WARNING, paragraph)
        self.assertIn(alert, cited)
        unknown = "> [!TIP]\n> Fictitious unknown alert."

        uncited, sources = render_pipe(stream(cited=False))
        for blocks, position in (
            ((uncited, alert), 2),
            ((uncited, unknown, alert), 2),
            ((uncited, alert, unknown), 2),
        ):
            with self.subTest(blocks=blocks):
                row = self.assert_difference(door, "\n\n".join(blocks), sources, "shape", position)
                self.assertEqual(row.compared, ("shape",))
                self.assertEqual(row.statute_alerts, 1)

        # Corpus notes alone do not supply a card.
        noted_door = read_door(stream(statutes=STATUTE_FACTS, closing_sentence="scope"))
        noted, sources = render_pipe(stream(cited=False, closing_sentence="scope"))
        stored = lastmile.read_stored(noted, sources)
        self.assertEqual(stored.owed_form("scope"), "noted")
        self.assertFalse(stored.cited)
        self.assert_difference(noted_door, f"{noted}\n\n{alert}", sources, "shape", len(stored.blocks) + 1)

    def test_only_a_matching_single_paragraph_warning_is_a_statutes_block(self) -> None:
        frames = stream(statutes=STATUTE_FACTS)
        door = read_door(frames)
        content, sources = render_pipe(frames)
        paragraph = notice.statutes_notice(STATUTE_FACTS)
        alert = PIPE._alert(PIPE._WARNING, paragraph)
        self.assertIn(alert, content)
        near_miss = paragraph.replace("Check the statute's", "Check each statute's")
        self.assertNotEqual(near_miss, paragraph)
        for replacement in (
            PIPE._alert(PIPE._WARNING, near_miss),
            PIPE._alert(PIPE._WARNING, paragraph, "Fictitious extra paragraph."),
            PIPE._alert(PIPE._CAUTION, paragraph),
            paragraph,
        ):
            with self.subTest(replacement=replacement):
                row = self.assert_difference(door, content.replace(alert, replacement), sources, "shape", 4)
                self.assertEqual(row.shape[3], "unknown")
                self.assertEqual(row.statute_alerts, 0)

        frames = stream("unverified")
        content, sources = render_pipe(frames)
        self.assertIn(notice.NOTHING_SURVIVES_NOTICE, content)
        for replacement in (paragraph, f"{notice.NOTHING_SURVIVES_NOTICE}\n>\n> {paragraph}"):
            with self.subTest(note=replacement):
                planted = content.replace(notice.NOTHING_SURVIVES_NOTICE, replacement)
                row = self.assert_difference(read_door(frames), planted, sources, "shape", 1)
                self.assertEqual(row.shape, ("unknown",))

    def test_parts_names_the_first_planted_difference_by_kind_and_position(self) -> None:
        frames = stream(reasons=REASONS[:2])
        door = read_door(frames)
        content, sources = render_pipe(frames)
        footer = "\n\n" + PIPE._alert(PIPE._IMPORTANT, door.parts["footer"])
        note = "\n\n" + PIPE._alert(PIPE._NOTE, door.parts["removals"], door.parts["reach"])
        altered_reach = door.parts["reach"].replace("Paper", "Papar", 1)
        self.assertNotEqual(altered_reach, door.parts["reach"])
        plants: tuple[tuple[lastmile.Element, int, str, list[dict[str, Any]]], ...] = (
            ("footer", 1, content.removesuffix(footer), sources),
            ("reach", 1, content.removesuffix(note + footer), sources),
            ("reach", 1, content.replace(door.parts["reach"], altered_reach), sources),
            ("shape", 2, content.replace("\n\n> [!CAUTION]", "\n\n> [!TIP]\n> Fictitious unknown block.\n\n> [!CAUTION]", 1), []),
            ("removals", 1, content.replace(note, "\n\n" + PIPE._alert(PIPE._NOTE, door.parts["reach"])), sources),
            ("removals", 1, content.replace(note, "\n\n" + PIPE._alert(
                PIPE._NOTE, door.parts["reach"], door.parts["removals"],
            )), sources),
        )
        for kind, position, planted, planted_sources in plants:
            with self.subTest(kind=kind, position=position):
                self.assert_difference(door, planted, planted_sources, kind, position)
        inline, sources = render_pipe(frames, look="inline")
        row = lastmile.compare(door, lastmile.read_stored(inline, sources))
        assert row.difference is not None
        self.assertIn(row.difference.kind, ("shape", "footer"))

    def test_source_membership_and_relative_order_are_counted_without_failing(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        first, second = sources
        extra = stored_for_chunk(first, "e" * 64)
        for planted, counts in (
            ([second, first], (2, 0, 0, True)),
            ([second], (1, 1, 0, False)),
            ([extra, first, second], (2, 0, 1, False)),
            ([second, extra], (1, 1, 1, False)),
            ([second, extra, first], (2, 0, 1, True)),
        ):
            with self.subTest(counts=counts):
                row = lastmile.compare(door, lastmile.read_stored(content, placed(planted)))
                self.assertIsNone(row.difference)
                self.assertEqual((row.shared, row.door_only, row.stored_only, row.reordered), counts)
        # A moved chip keeping its old marker is not the Pipe's own numbering.
        self.assert_difference(door, content, [second, first], "source", 1)
        reordered = placed([second, first])
        reordered[0]["document"][0] = second["document"][0]
        self.assert_difference(door, content, reordered, "source", 2)

    def test_citation_and_notes_line_breaks_and_bracketed_bare_citation_agree(self) -> None:
        first, *remaining = stream("unverified")
        passage = json.loads(first.splitlines()[1].removeprefix(b"data: "))
        passage.update(
            bare_citation="Fictitious Quay,\r\nfictitious folio [1]",
            risk_parenthetical="(overruled by\u2028Fictitious Octopus)",
            badges=[],
        )
        frames = (events.encode("passage", passage), *remaining)
        door = read_door(frames)
        content, sources = render_pipe(frames)
        first_source, second_source = sources
        reordered = placed([second_source, first_source])
        # The final bracketed number belongs to this bare citation's text.
        reordered[1]["document"][0] = first_source["document"][0]
        self.assertIsNone(lastmile.compare(door, lastmile.read_stored(content, reordered)).difference)

    def test_shared_source_text_differences_name_the_door_passage_number(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        first, second = sources
        citation_block, passage_block = second["document"]
        _, citation, notes, _ = citation_block.split("\n\n")
        wrong_cite = {**second, "document": [citation_block.replace(citation, citation + "!"), passage_block]}
        wrong_notes = {**second, "document": [citation_block.replace(notes, "*Fictitious wrong notes*"), passage_block]}
        passage_label, _, _ = passage_block.partition("\n\n")
        wrong_passage = {**second, "document": [citation_block, f"{passage_label}\n\nFictitious wrong passage."]}
        flagged_citation, *other_blocks = first["document"]
        missing_treatment = {**first, "document": [flagged_citation.partition(". Treatment signal ")[0] + "*", *other_blocks]}
        wrong_name = {**second, "source": {"name": "Wrong fictitious name [2]"}}
        wrong_first = {**first, "source": {"name": "Wrong fictitious name [1]"}}
        for planted, number in (
            ([wrong_cite, first], 2),
            ([wrong_notes, first], 2),
            ([wrong_passage, first], 2),
            ([second, missing_treatment], 1),
            ([wrong_name, first], 2),
            ([wrong_name, wrong_first], 1),
        ):
            with self.subTest(number=number):
                self.assert_difference(door, content, placed(planted), "source", number)

    def test_source_validation_precedes_shared_comparison_and_uses_stored_ordinals(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        first, second = sources
        wrong_first = {**first, "source": second["source"]}
        malformed = {**second, "metadata": [{}, second["metadata"][1]]}
        unrelated = [stored_for_chunk(source, str(ordinal) * 64) for ordinal, source in enumerate(sources, 1)]
        for planted, ordinal in (
            ([wrong_first, malformed], 2),
            ([wrong_first, first, malformed], 2),
            ([second, malformed, second], 2),
            ([unrelated[0], unrelated[1], unrelated[0]], 3),
        ):
            with self.subTest(ordinal=ordinal):
                self.assert_difference(door, content, planted, "source", ordinal)
        row = self.assert_difference(door, content, unrelated, "source", 1)
        self.assertEqual((row.shared, row.door_only, row.stored_only, row.reordered), (0, 2, 2, False))
        self.assert_difference(door, content, [], "source", 1)

        # A stored-only chip follows the same rules as a shared chip.
        stored_only = stored_for_chunk(first, "e" * 64)
        citation, passage, panel = stored_only["document"]
        for broken in (
            {**stored_only, "source": {"name": ""}},
            {**stored_only, "document": ["", passage, panel]},
            {**stored_only, "document": [citation, passage, ""]},
            {**stored_only, "metadata": [{"source": "e" * 63} for _ in first["document"]]},
            {**stored_only, "metadata": [{"source": "E" * 64} for _ in first["document"]]},
        ):
            with self.subTest(broken=sorted(broken)):
                self.assert_difference(door, content, [first, second, broken], "source", 3)
        self.assertIsNone(lastmile.compare(door, lastmile.read_stored(content, [first, second, stored_only])).difference)

        # A parts row shares at least one chip, even when the door reply carries none.
        chipless = replace(door, chips=())
        row = self.assert_difference(chipless, content, sources, "source", 1)
        self.assertEqual((row.shared, row.door_only, row.stored_only), (0, 0, 2))

    def test_malformed_source_blocks_and_metadata_use_the_stored_ordinal(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        second, first = placed(sources[::-1])
        citation_block, passage_block, panel = first["document"]
        citation_label, citation, notes, link = citation_block.split("\n\n")
        passage_label, _, text = passage_block.partition("\n\n")
        metadata = first["metadata"]
        another_link = second["document"][0].split("\n\n")[-1]
        other_words = "[Fictitious page](" + link.partition("](")[2]
        matter = [metadata[0], metadata[1] | {"authority_tier": "matter"}, metadata[2]]
        escaped = PIPE._escape_links(link)
        self.assertNotEqual(escaped, link)
        self.assertEqual(lastmile._undo_link_escapes(escaped), link)
        cases = (
            ("another id", {"document": [citation_block.replace(link, another_link), passage_block, panel]}),
            ("other words", {"document": [citation_block.replace(link, other_words), passage_block, panel]}),
            ("matter link", {"metadata": matter}),
            ("fifth paragraph", {"document": [citation_block + "\n\nFictitious extra.", passage_block, panel]}),
            ("escaped link", {"document": [citation_block.replace(link, escaped), passage_block, panel]}),
            ("one document", {"document": [citation_block], "metadata": metadata[:1]}),
            ("four documents", {"document": [*first["document"], panel], "metadata": [*metadata, metadata[2]]}),
            ("wrong citation label", {"document": [f"**Fictitious label**\n\n{citation}\n\n{notes}", passage_block, panel]}),
            ("wrong passage label", {"document": [citation_block, f"**Fictitious label**\n\n{text}", panel]}),
            ("labels alone", {"document": [citation_label, passage_label], "metadata": metadata[:2]}),
            ("empty citation", {"document": [f"{citation_label}\n\n \n\n{notes}", passage_block, panel]}),
            ("empty notes", {"document": [f"{citation_label}\n\n{citation}\n\n", passage_block, panel]}),
            ("empty passage", {"document": [citation_block, f"{passage_label}\n\n", panel]}),
            ("short metadata", {"metadata": metadata[:-1]}),
            ("old shape", {"document": [f"{citation}\n\n{text}", panel], "metadata": metadata[1:]}),
        )
        for label, change in cases:
            with self.subTest(case=label):
                planted = [second, {**first, **change}]
                self.assertIsNone(lastmile.read_stored(content, planted).sources[1])
                self.assert_difference(door, content, planted, "source", 2)
        for index, bad in product((1, 2), ({"source": second["metadata"][0]["source"]}, {}, None)):
            with self.subTest(metadata_index=index, metadata_entry=bad):
                broken = metadata.copy()
                broken[index] = bad
                self.assert_difference(door, content, [second, {**first, "metadata": broken}], "source", 2)

    def test_source_words_and_line_break_pattern_match_the_pipe(self) -> None:
        for name in (
            "_CITATION_LABEL", "_OPINION_PREFIX", "_OPINION_LINK", "_PASSAGE_LABEL",
            "_PUBLISHED", "_UNPUBLISHED", "_UNKNOWN_PUBLICATION",
            "_PERSUASIVE_NOTE", "_SOURCE_TREATMENT_NOTE", "_LINE_BREAK",
        ):
            with self.subTest(name=name):
                self.assertEqual(getattr(lastmile, name), getattr(PIPE, name))
        self.assertEqual(
            lastmile._SOURCE_NAME_ORDINARY,
            {ord(label): chr(ordinary) for ordinary, label in PIPE._SOURCE_NAME_NO_BREAK.items()},
        )

    def test_a_source_name_reads_the_same_in_its_no_break_and_ordinary_forms(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        self.assertTrue(all("\u00a0" in source["source"]["name"] for source in sources))
        ordinary = [
            {**source, "source": {**source["source"], "name": source["source"]["name"].translate(
                lastmile._SOURCE_NAME_ORDINARY,
            )}}
            for source in sources
        ]
        for label, stored_sources in (("no-break", sources), ("ordinary", ordinary)):
            with self.subTest(form=label):
                row = lastmile.compare(door, lastmile.read_stored(content, stored_sources))
                self.assertIsNone(row.difference)
                self.assertEqual((row.shared, row.door_only, row.stored_only), (len(sources), 0, 0))

    def test_link_escape_pairs_read_back_as_typed(self) -> None:
        self.assertEqual(lastmile._LINK_SITE, PIPE._LINK_SITE)
        pairs = turn_fixture("link-escapes.json")
        for name, pair in pairs.items():
            with self.subTest(pair=name):
                self.assertEqual(lastmile._undo_link_escapes(pair["escaped"]), pair["text"])
                stored = lastmile.read_stored(pair["escaped"], None)
                self.assertEqual(stored.content, pair["text"])
                self.assertEqual(stored.blocks, tuple(lastmile._blocks(pair["text"])))
        for name in ("https", "two-backslashes"):
            text = pairs[name]["text"]
            self.assertEqual(lastmile._undo_link_escapes(text), text)

    def test_stored_source_documents_match_the_door_and_expose_a_changed_character(self) -> None:
        case = turn_fixture("answer-looks.json")["addresses"]
        for name, pair in turn_fixture("source-escapes.json").items():
            with self.subTest(case=name):
                turn = case | {"passages": [pair["passage"]]}
                door = door_for_look(turn)
                content, sources = render_pipe(answer_look_frames(turn))
                stored = lastmile.read_stored(content, sources)
                source, = stored.sources
                assert source is not None
                self.assertEqual((source.chip,), door.chips)
                self.assertIsNone(lastmile.compare(door, stored).difference)

                entry, = sources
                citation, passage, *panel = entry["document"]
                if pair["passage"].get("opinion_path") is not None:
                    path = events.opinion_path(pair["passage"]["chunk_id"], pair["passage"]["payload"])
                    self.assertEqual(pair["passage"]["opinion_path"], path)
                    self.assertTrue(citation.endswith("\n\n" + PIPE._OPINION_LINK % path))
                    label, cite, notes, link = citation.split("\n\n")
                    planted = "\n\n".join((label, cite + "!", notes, link))
                    changed_citation = {**entry, "document": [planted, passage, *panel]}
                    self.assertIsNotNone(lastmile.read_stored(content, [changed_citation]).sources[0])
                    self.assert_difference(door, content, [changed_citation], "source", pair["passage"]["number"])
                changed = {**entry, "document": [citation, passage[:-1] + "!", *panel]}
                self.assert_difference(door, content, [changed], "source", pair["passage"]["number"])

    def test_an_address_stored_before_source_escaping_reads_as_typed(self) -> None:
        case = turn_fixture("answer-looks.json")["addresses"]
        with patch.object(PIPE, "_escape_links", side_effect=lambda text: text):
            content, sources = render_pipe(answer_look_frames(case))
        entry, = sources
        passage, = case["passages"]
        self.assertEqual(entry["document"][1], f"**Passage**\n\n{passage['document']}")
        stored = lastmile.read_stored(content, sources)
        source, = stored.sources
        assert source is not None
        self.assertEqual((source.chip,), door_for_look(case).chips)

    def test_addresses_read_as_the_same_baseline_in_both_modes(self) -> None:
        case = turn_fixture("answer-looks.json")["addresses"]
        frames = answer_look_frames(case)
        door = door_for_look(case)
        for look in ("inline", "cards", "lean"):
            with self.subTest(look=look):
                content, sources = render_pipe(frames, look=look)
                self.assertEqual(content, case[look]["stored"])
                stored = lastmile.read_stored(content, sources)
                with (patch.object(PIPE, "_escape_links", side_effect=lambda text: text),
                      patch.object(lastmile, "_undo_link_escapes", side_effect=lambda text: text)):
                    baseline_content, baseline_sources = render_pipe(frames, look=look)
                    baseline = lastmile.read_stored(baseline_content, baseline_sources)
                self.assertNotEqual(content, baseline_content)
                self.assertEqual(stored, baseline)
                modes: tuple[lastmile.Mode, ...] = ("whole", "parts")
                for mode in modes:
                    with self.subTest(mode=mode):
                        comparison = replace(door, mode=mode)
                        row = lastmile.compare(comparison, stored)
                        self.assertEqual(row, lastmile.compare(comparison, baseline))
                        if look != "inline" and mode == "parts":
                            self.assertIsNone(row.difference)
        self.assertEqual(lastmile.DEFINITION_ID, "pipe-last-mile@5")

    def test_the_chunk_id_form_is_the_staging_digest(self) -> None:
        # The definition fullmatches the eval set's one SHA-256 home, the staging digest's form.
        self.assertEqual(lastmile.SHA256_PATTERN.pattern + r"\Z", DIGEST_PATTERN.pattern)

    def test_reach_compares_shared_sentences_across_all_pairs_of_forms(self) -> None:
        for corpus, overflow in product((CORPUS, EMPTY_CORPUS), (
            NO_OVERFLOW,
            notice.OverflowCounts(searched=1, past_cap=2),
            notice.OverflowCounts(searched=3, unseated=2),
            notice.OverflowCounts(searched=3, past_cap=1, unseated=2),
        )):
            frames: dict[lastmile.Form, tuple[bytes, ...]] = {
                "noted": stream(corpus=corpus, overflow=overflow),
                "uncited": stream(cited=False, corpus=corpus, overflow=overflow),
                "unchecked": stream("unverified", corpus=corpus, overflow=overflow),
            }
            doors = {form: read_door(encoded) for form, encoded in frames.items()}
            stored = {form: lastmile.read_stored(*render_pipe(encoded)) for form, encoded in frames.items()}
            for door_form, stored_form in product(frames, repeat=2):
                with self.subTest(door_form=door_form, stored_form=stored_form, corpus=corpus, overflow=overflow):
                    door = doors[door_form]
                    reading = stored[stored_form]
                    self.assertEqual(door.form, door_form)
                    self.assertIs(reading.cited, stored_form == "noted")
                    self.assertIs(reading.checked, stored_form != "unchecked")
                    row = lastmile.compare(door, reading)
                    self.assertEqual(row.mode, "parts")
                    self.assertIsNone(row.difference)
                    self.assertIs(row.reach_only, door_form != stored_form)

    def test_reach_still_compares_searched_courts_and_overflow_when_both_forms_carry_them(self) -> None:
        wrong_corpus = SearchedCorpus(("Fictitious Canvas Circuit",), CORPUS.case_law_date)
        door = read_door(stream())
        wrong_courts, sources = render_pipe(stream("unverified", corpus=wrong_corpus))
        row = self.assert_difference(door, wrong_courts, sources, "reach")
        self.assertTrue(row.reach_only)

        door = read_door(stream(overflow=notice.OverflowCounts(searched=1, past_cap=1)))
        wrong_overflow, sources = render_pipe(stream(cited=False, overflow=notice.OverflowCounts(searched=1, past_cap=2)))
        row = self.assert_difference(door, wrong_overflow, sources, "reach")
        self.assertTrue(row.reach_only)

    def test_noted_reach_requires_the_turns_exact_bound_ending(self) -> None:
        endings: tuple[tuple[lastmile.ClosingSentence | None, str], ...] = (
            (None, QUESTION), ("scope", EVERY_INSTANCE_QUESTION), ("every_instance", EVERY_INSTANCE_QUESTION),
        )
        for (expected, prompt), (stored_ending, _) in product(endings, repeat=2):
            with self.subTest(expected=expected, stored_ending=stored_ending):
                door = read_door(stream("unverified", corpus=EMPTY_CORPUS, closing_sentence=expected), prompt)
                self.assertEqual(door.closing_sentence, expected)
                content, sources = render_pipe(stream(corpus=EMPTY_CORPUS, closing_sentence=stored_ending))
                if expected == stored_ending:
                    row = lastmile.compare(door, lastmile.read_stored(content, sources))
                    self.assertIsNone(row.difference)
                else:
                    row = self.assert_difference(door, content, sources, "reach")
                self.assertTrue(row.reach_only)

    def test_uncited_stored_reply_must_drop_the_notes_without_a_closing_sentence(self) -> None:
        door = read_door(stream(support="thin"))
        content, sources = render_pipe(stream(cited=False, support="thin"))
        noted_reach = PIPE._alert(PIPE._NOTE, door.parts["reach"])
        footer = PIPE._alert(PIPE._IMPORTANT, door.parts["footer"])
        thin = PIPE._alert(PIPE._WARNING, door.parts["thin_support"])
        kept = "\n\n".join((thin, content, noted_reach, footer))
        self.assert_difference(door, kept, sources, "reach")

        searched = notice.searched_sentence(CORPUS.court_names, CORPUS.case_law_date)
        self.assert_difference(door, content + "\n\n" + PIPE._alert(PIPE._NOTE, searched), sources, "reach")

    def test_uncited_stored_reply_must_keep_the_notes_when_the_turn_has_a_closing_sentence(self) -> None:
        endings: tuple[lastmile.ClosingSentence, ...] = ("scope", "every_instance")
        for ending in endings:
            with self.subTest(ending=ending):
                door = read_door(stream(cited=False, closing_sentence=ending, support="thin"), EVERY_INSTANCE_QUESTION)
                self.assertEqual((door.form, door.closing_sentence), ("noted", ending))
                content, sources = render_pipe(stream(cited=False, closing_sentence=ending, support="thin"))
                stored = lastmile.read_stored(content, sources)
                self.assertTrue(stored.checked)
                self.assertFalse(stored.cited)
                self.assertIsNone(lastmile.compare(door, stored).difference)

                bare, sources = render_pipe(stream(cited=False, support="thin"))
                self.assert_difference(door, bare, sources, "reach")

    def test_noted_footer_and_thin_support_are_exact_in_reach_only_mode(self) -> None:
        unchecked = stream("unverified", support="thin")
        door = read_door(unchecked)
        checked = stream(support="thin", lockfiles=door.lockfiles)
        checked_door = read_door(checked)
        checked_content, sources = render_pipe(checked)
        texts = {
            part.kind: part.text for part in notice.closing_parts(
                CORPUS, door.lockfiles, checked_text=True, cited_text=True, support_level=door.support_level,
            )
        }
        self.assertEqual(checked_door.parts["footer"], texts["footer"])
        footer = "\n\n" + PIPE._alert(PIPE._IMPORTANT, texts["footer"])
        self.assertTrue(checked_content.endswith(footer))
        for without_notes in (door, read_door(stream(cited=False, support="thin"))):
            with self.subTest(form=without_notes.form):
                self.assertIsNone(lastmile.compare(without_notes, lastmile.read_stored(checked_content, sources)).difference)
                self.assert_difference(without_notes, checked_content.removesuffix(footer), sources, "footer")

        foreign, _ = render_pipe(stream(support="thin", lockfiles=OTHER_SNAPSHOT))
        row = self.assert_difference(door, foreign, sources, "footer")
        self.assertTrue(row.reach_only)

        alert = PIPE._alert(PIPE._WARNING, texts["thin_support"])
        self.assert_difference(door, checked_content.removeprefix(alert + "\n\n"), sources, "thin-support")
        self.assert_difference(
            read_door(stream("unverified", support="ok")), checked_content, sources, "thin-support",
        )
        alerts: tuple[tuple[lastmile.Element, str, str], ...] = (
            ("thin-support", texts["thin_support"], PIPE._WARNING), ("footer", texts["footer"], PIPE._IMPORTANT),
        )
        for frames in (unchecked, stream(cited=False, support="thin")):
            without_notes = read_door(frames)
            content, sources = render_pipe(frames)
            for kind, text, header in alerts:
                for as_note in (False, True):
                    with self.subTest(form=without_notes.form, kind=kind, as_note=as_note):
                        block = PIPE._alert(PIPE._NOTE if as_note else header, text)
                        self.assert_difference(without_notes, content + "\n\n" + block, sources, kind)

    def test_note_only_reply_accepts_fixed_text_and_rejects_generated_prose(self) -> None:
        frames = stream("unverified", reasons=REASONS[:2])
        door = read_door(frames)
        content, sources = render_pipe(frames)
        row = lastmile.compare(door, lastmile.read_stored(content, sources))
        self.assertEqual((row.mode, row.shape), ("parts", ("note",)))
        self.assertEqual((row.door_removals, row.stored_removals), (2, 0))
        self.assertIsNone(row.difference)
        altered = content.replace(notice.NOTHING_SURVIVES_NOTICE, "Fictitious unverified prose.")
        self.assert_difference(door, altered, sources, "notice")
        # The notice body gone, the reach line alone remaining.
        bodiless = content.replace(f"> {notice.NOTHING_SURVIVES_NOTICE}\n>\n", "")
        self.assertNotIn(notice.NOTHING_SURVIVES_NOTICE, bodiless)
        self.assert_difference(door, bodiless, sources, "notice", 1)

    def test_removal_marks_alone_do_not_make_a_reply_checked(self) -> None:
        frames = stream("tripped", corpus=EMPTY_CORPUS, reasons=REASONS[:2])
        door = read_door(frames)
        content, sources = render_pipe(frames)
        stored = lastmile.read_stored(content, sources)
        row = lastmile.compare(door, stored)
        self.assertEqual(door.form, "unchecked")
        self.assertFalse(stored.checked)
        self.assertIsNone(row.difference)
        self.assertEqual((row.removal_marks, row.stored_removals), (1, 2))

        prose = lastmile.read_stored("0 " + content, sources)
        self.assertTrue(prose.checked)
        self.assertFalse(prose.cited)
        row = lastmile.compare(door, prose)
        self.assertIsNone(row.difference)
        self.assertTrue(row.reach_only)

    def test_refusal_and_cut_short_are_read_as_cards_alerts(self) -> None:
        cases: tuple[tuple[events.EndWord, lastmile.BlockKind], ...] = (
            ("tripped", "refusal"), ("truncated", "cut-short"),
        )
        for end, alert_kind in cases:
            with self.subTest(end=end):
                frames = stream(end)
                door = read_door(frames)
                content, sources = render_pipe(frames)
                row = lastmile.compare(door, lastmile.read_stored(content, sources))
                self.assertIn(alert_kind, row.shape)
                self.assertIsNone(row.difference)

    def test_removal_frames_and_totals_follow_the_service_for_every_reason(self) -> None:
        for reasons in (
            *((reason,) for reason in REASONS),
            *((reason, reason) for reason in REASONS),
            (*reversed(REASONS), REASONS[0]),
        ):
            with self.subTest(reasons=reasons):
                frames = stream(reasons=reasons)
                door = read_door(frames)
                content, sources = render_pipe(frames)
                row = lastmile.compare(door, lastmile.read_stored(content, sources))
                self.assertIsNone(row.difference)
                self.assertEqual((row.door_removals, row.stored_removals, row.removal_marks), (len(reasons), len(reasons), 1))

                lean_content, lean_sources = render_pipe(frames, look="lean")
                lean = lastmile.compare(door, lastmile.read_stored(lean_content, lean_sources))
                self.assertNotIn("unknown", lean.shape)
                self.assertIsNone(lean.difference)
                self.assertIn("removals", lean.compared)
                self.assertEqual((lean.door_removals, lean.stored_removals, lean.removal_marks), (len(reasons), 0, 0))

                other_reasons = (*reasons, reasons[0])
                other_notice, = (
                    part.text for part in notice.closing_parts(
                        CORPUS, door.lockfiles, checked_text=True, cited_text=True, support_level=door.support_level,
                        removal_reasons=other_reasons,
                    ) if part.kind == "removals"
                )
                self.assert_difference(door, content.replace(door.parts["removals"], other_notice), sources, "removals")
                self.assert_difference(door, content.replace(door.parts["removals"], "Legal removed fictitious reasons."), sources, "removals")

    def test_reprs_metrics_and_report_lines_carry_facts_without_text(self) -> None:
        frames = stream(support="thin", reasons=REASONS[:2], statutes=STATUTE_FACTS)
        door = read_door(frames)
        content, sources = render_pipe(frames)
        stored = lastmile.read_stored(content, sources)
        passed = lastmile.compare(door, stored)
        broken = [sources[0], {**sources[1], "source": {"name": "Fictitious changed chip name"}}]
        row = self.assert_difference(door, content, broken, "source", 2)
        changed = lastmile.compare(door, lastmile.read_stored(content, placed(sources[1:])))
        unverified = stream("unverified", support="thin")
        reach = lastmile.compare(read_door(unverified), stored)
        self.assertTrue(reach.reach_only)
        self.assertEqual(row.metrics()["difference"], {"kind": "source", "position": 2})
        self.assertEqual(row.metrics()["compared"], ("shape", "source"))
        lines = lastmile.report_lines({"failed": row, "passed": passed, "reachable": reach, "changed": changed})
        self.assertEqual(lines, (
            "whole 0, parts 4",
            "failed: source at position 2",
            "source sets differed: changed (shared 1, door-only 1, stored-only 0, reordered 0)",
            "reach-only: reachable",
        ))
        for value in (
            door, *door.chips, stored, *stored.sources, *stored.blocks, row, row.difference, row.metrics(),
            passed.metrics(), changed.metrics(), reach.metrics(), lines,
        ):
            for text in (
                CHIP_DOCUMENT, PANEL_HEADING, CITATION, LABEL, PIN_CITE, PROSE, QUESTION,
                *(chip.chunk_id for chip in door.chips), *door.parts.values(),
            ):
                self.assertNotIn(text, repr(value))

    def test_imports_are_standard_library_and_the_shared_modules(self) -> None:
        source = (ROOT / "gideon/evaluation/lastmile.py").read_text(encoding="utf-8")
        imports: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                assert node.module is not None
                if node.module.startswith("gideon"):
                    imports.update(f"{node.module}.{alias.name}" for alias in node.names)
                else:
                    imports.add(node.module)
        self.assertEqual(
            {name for name in imports if name.split(".")[0] not in sys.stdlib_module_names},
            {
                "gideon.evaluation.evalset.SHA256_PATTERN", "gideon.guardrail",
                "gideon.turn.events", "gideon.turn.notice", "gideon.turn.reach",
            },
        )
