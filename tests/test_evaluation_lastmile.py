"""Exercise the last-mile definition against encoder-built Legal turns and the Pipe."""

import ast
import asyncio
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
from test_research_door import RENDERED, stream_envelope, turn_pool_reply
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
OTHER_SNAPSHOT = ("corpus-2098-12-31",)
QUESTION = "What did the fictitious court say about paper receipts?"
CHIP_DOCUMENT = "Fictitious chip document with the yellow receipt passage."
PANEL_HEADING = "Fictitious treatment panel heading"
LABEL = "Fictitious party"
CITATION = "Fictitious citation"
PIN_CITE = "Fictitious paper opinion at 12"
CLAIM = "The fictitious court wrote “Keep the yellow receipt.”"
PROSE = "The fictitious clerk stored it in a dry place."
REASONS = tuple(get_args(notice.RemovalReason))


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
    closing_sentence: Literal["scope", "every_instance"] | None = None,
    reasons: Sequence[notice.RemovalReason] = (),
    lockfiles: tuple[str, ...] | None = None,
    prose: str = PROSE,
    pincite: str = PIN_CITE,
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
                payload={**hit, "doc_id": f"fictitious-opinion-{number}", "section_type": "majority"},
                risk_state="negative" if number == 1 else None,
                risk_parenthetical="(overruled by Fictitious Octopus)" if number == 1 else None,
                bare_citation=CITATION,
                treatment_panel={"heading": PANEL_HEADING, "paragraphs": ["Fictitious treatment text."]} if number == 1 else None,
            ))
        text = notice.NOTHING_SURVIVES_NOTICE if end == "unverified" else ""
        if checked:
            text = f"{CLAIM}\n\n{prose}"
            spans.extend((
                {
                    "start": 0, "end": len(CLAIM), "kind": "source_claim", "shown": "sentence", "details": (),
                    "citations": [{
                        "offset": len(CLAIM), "passage": 1, "before": " ", "text": pincite,
                        "form": "full", "bare_text": pincite, "unpinciteable_line": None,
                    }],
                    "quotations": [{"start": CLAIM.index("“"), "end": len(CLAIM), "whole": True}], "reason": None,
                },
                {
                    "start": len(CLAIM) + 2, "end": len(text), "kind": "analysis", "shown": "sentence",
                    "details": (), "citations": [], "quotations": [], "reason": None,
                },
            ))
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
        corpus, lockfiles, checked_text=checked, support_level=support, closing_sentence=closing_sentence,
        refusal=guardrail.refusal_for(family) if family is not None else None,
        truncated=end == "truncated", removal_reasons=reasons,
    )
    return (
        *passages, events.phase("retrieve", retrieval, line="Fictitious retrieval status."), *phases,
        *((events.text(text, spans),) if checked else ()),
        events.answer(text, end, {"total": 10.0}, family=family, sentences=spans, parts=wire_parts(parts)),
    )


def placed(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Number each stored chip's marker by its place, as the Pipe's own turn writes it."""

    marker = re.compile(r" \[[1-9][0-9]*\]$")
    result = []
    for ordinal, entry in enumerate(entries, 1):
        citation, separator, text = entry["document"][0].partition("\n\n")
        result.append({
            **entry,
            "source": {**entry["source"], "name": marker.sub(f" [{ordinal}]", entry["source"]["name"])},
            "document": [marker.sub(f" [{ordinal}]", citation) + separator + text, *entry["document"][1:]],
        })
    return result


def read_door(frames: Sequence[bytes]) -> lastmile.DoorReading:
    host = FakeHost()
    with patch.object(host, "run", return_value=stream_envelope(frames, 1.0)):
        reply = research_door.send_full(host, RENDERED, QUESTION)
    assert isinstance(reply, research_door.FullReply), reply
    return lastmile.read_door(reply)


def render_pipe(
    frames: Sequence[bytes], *, inline: bool = False,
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
                "http://fixture-api/turn", b"{}", {}, emit, streamed=True, look="inline" if inline else "cards",
            )
        assert isinstance(content, str), content
        return content

    return asyncio.run(turn()), sources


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
            ("abstained", notice.scope_notice(CORPUS, ("Fictitious Court of Parchment",))),
            ("complete", notice.empty_result(CORPUS, ())),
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
        self.assertTrue(door.checked)
        self.assertTrue(stored.checked)
        self.assertEqual(row.mode, "parts")
        self.assertEqual(row.shape, (
            "thin-support", "card", "treatment", "prose", "removal-mark", "sources-table", "note", "footer",
        ))
        self.assertEqual(row.compared, ("shape", "source", "reach", "thin-support", "footer", "removals"))
        self.assertIsNone(row.difference)
        self.assertEqual((row.cards, row.prose, row.removal_marks, row.table_rows), (1, 1, 1, 1))
        self.assertEqual((row.treatment_alerts, row.treatment_panels), (1, 1))
        self.assertEqual((row.door_removals, row.stored_removals), (2, 2))
        self.assertEqual((row.shared, row.door_only, row.stored_only, row.reordered), (len(sources), 0, 0, False))

        content, sources = render_pipe(stream(
            support="thin", prose="A different fictitious paragraph.", pincite="Fictitious paper opinion at 37",
        ))
        sources[0]["document"][1] = "A different fictitious treatment document."
        independent = lastmile.compare(door, lastmile.read_stored(content, sources))
        self.assertIsNone(independent.difference)
        self.assertEqual((independent.door_removals, independent.stored_removals, independent.treatment_panels), (2, 0, 1))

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
        inline, sources = render_pipe(frames, inline=True)
        row = lastmile.compare(door, lastmile.read_stored(inline, sources))
        assert row.difference is not None
        self.assertIn(row.difference.kind, ("shape", "footer"))

    def test_source_membership_and_relative_order_are_counted_without_failing(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        first, second = sources
        extra = {**first, "metadata": [{"source": "e" * 64}]}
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

    def test_shared_source_text_differences_name_the_door_passage_number(self) -> None:
        frames = stream()
        door = read_door(frames)
        content, sources = render_pipe(frames)
        first, second = sources
        wrong_cite = {**second, "document": ["Fictitious wrong citation [2]\n\n" + CHIP_DOCUMENT]}
        wrong_name = {**second, "source": {"name": "Wrong fictitious name [2]"}}
        wrong_first = {**first, "source": {"name": "Wrong fictitious name [1]"}}
        for planted, number in (
            ([wrong_cite, first], 2),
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
        malformed = {**second, "metadata": [{}]}
        unrelated = [
            {**source, "metadata": [{"source": str(ordinal) * 64}]}
            for ordinal, source in enumerate(sources, 1)
        ]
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

        # A stored-only entry is still a chip: a name, a citation and passage text, a digest's chunk id.
        stored_only = {**first, "metadata": [{"source": "e" * 64}]}
        citation = first["document"][0].partition("\n\n")[0]
        for broken in (
            {**stored_only, "source": {"name": ""}},
            {**stored_only, "document": [""]},
            {**stored_only, "document": [citation]},
            {**stored_only, "document": [f"{citation}\n\n"]},
            {**stored_only, "metadata": [{"source": "e" * 63}]},
            {**stored_only, "metadata": [{"source": "E" * 64}]},
        ):
            with self.subTest(broken=sorted(broken)):
                self.assert_difference(door, content, [first, second, broken], "source", 3)
        self.assertIsNone(lastmile.compare(door, lastmile.read_stored(content, [first, second, stored_only])).difference)

        # A parts row shares at least one chip, even when the door reply carries none.
        chipless = replace(door, chips=())
        row = self.assert_difference(chipless, content, sources, "source", 1)
        self.assertEqual((row.shared, row.door_only, row.stored_only), (0, 0, 2))

    def test_the_chunk_id_form_is_the_staging_digest(self) -> None:
        # The definition fullmatches the eval set's one SHA-256 home, the staging digest's form.
        self.assertEqual(lastmile.SHA256_PATTERN.pattern + r"\Z", DIGEST_PATTERN.pattern)

    def test_reach_only_removes_each_exact_ending_in_either_direction(self) -> None:
        endings: tuple[Literal["scope", "every_instance"] | None, ...] = (None, "scope", "every_instance")
        for closing_sentence, corpus in product(endings, (CORPUS, EMPTY_CORPUS)):
            with self.subTest(closing_sentence=closing_sentence, court_count=len(corpus.court_names)):
                checked = stream(corpus=corpus, closing_sentence=closing_sentence)
                unchecked = stream("unverified", corpus=corpus)
                for research_frames, pipe_frames in ((checked, unchecked), (unchecked, checked)):
                    door = read_door(research_frames)
                    content, sources = render_pipe(pipe_frames)
                    row = lastmile.compare(door, lastmile.read_stored(content, sources))
                    self.assertEqual(row.mode, "parts")
                    self.assertTrue(row.reach_only)
                    self.assertIsNone(row.difference)
                door = read_door(checked)
                content, sources = render_pipe(unchecked)
                wrong_corpus = SearchedCorpus(("Fictitious Canvas Circuit",), CORPUS.case_law_date)
                wrong, _ = render_pipe(stream("unverified", corpus=wrong_corpus))
                self.assertNotEqual(content, wrong)
                row = self.assert_difference(door, wrong, sources, "reach")
                self.assertFalse(row.reach_only)
                checked_content, _ = render_pipe(checked)
                reach = door.parts["reach"]
                self.assert_difference(
                    read_door(unchecked), checked_content.replace(reach, reach + " Fictitious ending."),
                    sources, "reach",
                )

    def test_checked_footer_and_thin_support_are_exact_in_reach_only_mode(self) -> None:
        unchecked = stream("unverified", support="thin")
        door = read_door(unchecked)
        checked = stream(support="thin", lockfiles=door.lockfiles)
        checked_door = read_door(checked)
        checked_content, sources = render_pipe(checked)
        texts = {
            part.kind: part.text for part in notice.closing_parts(
                CORPUS, door.lockfiles, checked_text=True, support_level=door.support_level,
            )
        }
        self.assertEqual(checked_door.parts["footer"], texts["footer"])
        self.assertIn(PIPE._alert(PIPE._IMPORTANT, texts["footer"]), checked_content)
        self.assertIsNone(lastmile.compare(door, lastmile.read_stored(checked_content, sources)).difference)

        foreign, _ = render_pipe(stream(support="thin", lockfiles=OTHER_SNAPSHOT))
        row = self.assert_difference(door, foreign, sources, "footer")
        self.assertTrue(row.reach_only)

        alert = PIPE._alert(PIPE._WARNING, texts["thin_support"])
        self.assert_difference(door, checked_content.removeprefix(alert + "\n\n"), sources, "thin-support")
        self.assert_difference(
            read_door(stream("unverified", support="ok")), checked_content, sources, "thin-support",
        )
        content, sources = render_pipe(unchecked)
        self.assert_difference(door, alert + "\n\n" + content, sources, "thin-support")
        self.assert_difference(
            door, content.replace("\n>\n", f"\n>\n> {texts['thin_support']}\n>\n", 1), sources, "thin-support",
        )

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
        self.assertFalse(door.checked)
        self.assertFalse(stored.checked)
        self.assertIsNone(row.difference)
        self.assertEqual((row.removal_marks, row.stored_removals), (1, 2))
        self.assert_difference(door, "0 " + content, sources, "reach")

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

                other_reasons = (*reasons, reasons[0])
                other_notice, = (
                    part.text for part in notice.closing_parts(
                        CORPUS, door.lockfiles, checked_text=True, support_level=door.support_level,
                        removal_reasons=other_reasons,
                    ) if part.kind == "removals"
                )
                self.assert_difference(door, content.replace(door.parts["removals"], other_notice), sources, "removals")
                self.assert_difference(door, content.replace(door.parts["removals"], "Legal removed fictitious reasons."), sources, "removals")

    def test_reprs_metrics_and_report_lines_carry_facts_without_text(self) -> None:
        frames = stream(support="thin", reasons=REASONS[:2])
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
                CHIP_DOCUMENT, PANEL_HEADING, CITATION, LABEL, PIN_CITE, PROSE,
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
            {"gideon.evaluation.evalset.SHA256_PATTERN", "gideon.guardrail", "gideon.turn.events", "gideon.turn.notice"},
        )
