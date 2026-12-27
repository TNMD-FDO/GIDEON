"""Exercise the one repair call and the whole-answer verification before release."""

import json
import unittest
from collections.abc import Mapping
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx
from test_api_completions import FixtureStream, GatedStream
from test_api_judged import SEED_DIR, seed_cases
from test_turn_citation import NO_ANCHOR, fictitious_hit
from test_turn_hold import (
    CLEAN_DATE,
    CLEAN_DEADLINE,
    DEADLINE_PASSAGE,
    PARAGRAPH_CONFIG,
    TAGGED_DATE,
    TAGGED_DEADLINE,
    citation_inputs,
    composed_text,
    open_screen,
)
from test_turn_legs import FIXTURES, turn_fixture
from test_turn_prompt import fictitious_instruction

from gideon import guardrail
from gideon.api.settings import Settings
from gideon.api.upstream import EngineClient
from gideon.turn import notice, repair
from gideon.turn.answer import LEGAL_BRANCH, TokenUsage
from gideon.turn.citation import CanonicalSpan, TagReader, render_citation
from gideon.turn.generator import GeneratorSampling
from gideon.turn.history import USER_ROLE
from gideon.turn.hold import CheckCounts, ParagraphHold
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    INSTRUCTION,
    RELEASE_UNIT,
    REPAIR_THINKING,
)

QUESTION = "What did the fictitious harbor board require?"
CHAT_ID = "fixture-repair-chat"
HELD = "The fictitious violet ledger was misplaced [SRC:?]."
SAMPLING = GeneratorSampling(
    "fixture-sampling", {"temperature": 0.75, "top_k": 11, "top_p": 0.84, "min_p": 0.06, "presence_penalty": 0.37},
)


class TurnRepair(unittest.IsolatedAsyncioTestCase):
    """Run the repair protocol against fictitious engine replies."""

    def setUp(self) -> None:
        self.raw_reply = (FIXTURES / "repair-completion.json").read_bytes()
        self.fixture = json.loads(self.raw_reply)
        self.model: str = self.fixture["model"]
        self.rewrites: list[dict[str, Any]] = json.loads(self.fixture["choices"][0]["message"]["content"])["rewrites"]
        self.prompt = turn_fixture("repair-prompt.json")
        legal = turn_fixture("legal-prompt.json")
        self.messages: list[dict[str, str]] = legal["messages"]
        self.recorded_user_messages = (legal["question"], *(entry["text"] for entry in legal["history"] if entry["role"] == USER_ROLE))
        first = fictitious_hit()
        self.hits = (first, replace(first, number=2, chunk_id="fixture-second-chunk", doc_id="fixture-second-doc"))
        self.requests: list[httpx.Request] = []
        self.trips: list[guardrail.TripRow] = []
        self.enterContext(patch.object(guardrail.writer, "dispatch_trip_row", self.trips.append))

    def finished_hold(
        self, text: str, *parts: str, messages: tuple[str, ...] = (), config: Mapping[str, object] = PARAGRAPH_CONFIG,
    ) -> ParagraphHold[object]:
        reader = TagReader(self.hits)
        hold = ParagraphHold[object](self.hits, config, open_screen=open_screen(), **citation_inputs(messages=messages))
        for part in (text, *parts):
            hold.feed(reader.feed(part))
        hold.feed(reader.finish())
        hold.finish()
        return hold

    def set_first_passage(self, text: str) -> None:
        first, second = self.hits
        span = CanonicalSpan(first.chunk_id, first.doc_id, 0, len(text), text)
        self.hits = (replace(first, span=span), second)

    def completion(self, *rewrites: str) -> bytes:
        return self.completion_with_content(json.dumps({
            "rewrites": [{"position": position, "text": text} for position, text in enumerate(rewrites, 1)],
        }))

    def completion_with_content(self, content: str) -> bytes:
        (choice,) = self.fixture["choices"]
        return json.dumps({
            **self.fixture, "choices": [{**choice, "message": {**choice["message"], "content": content}}],
        }).encode()

    async def call(
        self, hold: ParagraphHold[object], response: httpx.Response | httpx.HTTPError, *,
        config: Mapping[str, object] = PARAGRAPH_CONFIG, question: str = QUESTION,
    ) -> repair.RepairOutcome:
        def reply(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if isinstance(response, httpx.HTTPError):
                raise response
            return response

        settings = cast(Settings, SimpleNamespace(engine_url="http://fixture-engine.invalid/v1", engine_api_key="fixture-key"))
        engine = EngineClient(settings, httpx.MockTransport(reply))
        try:
            return await repair.repair_answer(
                engine, self.model, self.messages, SAMPLING, hold,
                question=question, source=guardrail.EVAL_SOURCE, chat_id=CHAT_ID, config=config,
            )
        finally:
            await engine.aclose()

    async def test_repair_uses_the_configured_instruction_for_the_entry_and_reason(self) -> None:
        with fictitious_instruction() as version:
            config = {**PARAGRAPH_CONFIG, INSTRUCTION: version.id}
            hold = self.finished_hold(HELD, config=config)
            await self.call(hold, httpx.Response(200, content=self.completion("")), config=config)
        request, = self.requests
        entry = version.repair_entry.format(position=1, text=HELD)
        reason = version.repair_reason_lines["tag_resolution", "malformed"]
        self.assertEqual(json.loads(request.content)["messages"], [
            *self.messages,
            {"role": "assistant", "content": HELD},
            {"role": "user", "content": f"{version.repair_instruction}\n\n{entry}\n{reason}"},
        ])

    async def test_unregistered_instruction_refuses_repair_before_sending(self) -> None:
        config = {**PARAGRAPH_CONFIG, INSTRUCTION: "legal-instruction-fictitious@1"}
        hold = self.finished_hold(HELD, config=config)
        with self.assertRaises(ValueError):
            await self.call(hold, httpx.Response(200), config=config)
        self.assertEqual(self.requests, [])

    async def test_each_arm_sends_the_bounded_request_and_reads_the_recorded_completion(self) -> None:
        for arm in ("off", 23):
            with self.subTest(arm=arm):
                self.requests.clear()
                hold = self.finished_hold(self.prompt["answer"], messages=self.recorded_user_messages)
                count = len(hold.held_sentences)
                rewrites = [entry["text"] for entry in self.rewrites] + [""] * (count - len(self.rewrites))
                stream = FixtureStream(self.completion(*rewrites))
                result = await self.call(
                    hold, httpx.Response(200, stream=stream), config={**PARAGRAPH_CONFIG, REPAIR_THINKING: arm},
                )
                (request,) = self.requests
                self.assertEqual((request.method, request.url.path), ("POST", "/v1/chat/completions"))
                thinking = {"chat_template_kwargs": {"enable_thinking": False}} if arm == "off" else {
                    "thinking_token_budget": arm,
                }
                self.assertEqual(json.loads(request.content), {
                    "model": self.model, "messages": self.messages + self.prompt["added_messages"],
                    "max_tokens": repair.REPAIR_MAX_TOKENS + (arm if isinstance(arm, int) else 0),
                    **SAMPLING.fields, "stream": False, **thinking,
                    "response_format": {"type": "json_schema", "json_schema": {"name": "sentence_repair", "schema": {
                        "type": "object",
                        "properties": {"rewrites": {
                            "type": "array", "minItems": count, "maxItems": count, "items": {
                                "type": "object", "required": ["position", "text"], "additionalProperties": False,
                                "properties": {
                                    "position": {"type": "integer", "enum": list(range(1, count + 1))},
                                    "text": {"type": "string", "maxLength": repair.REPAIR_TEXT_MAX_CHARS},
                                },
                            },
                        }},
                        "required": ["rewrites"], "additionalProperties": False,
                    }}},
                })
                self.assertTrue(stream.closed)
                self.assertEqual((result.outcome, result.thinking_arm, result.sent), ("complete", arm, count))
                self.assertEqual(result.finish_reason, self.fixture["choices"][0]["finish_reason"])
                usage = self.fixture["usage"]
                self.assertEqual(result.usage, TokenUsage(
                    usage["prompt_tokens"], usage["completion_tokens"], usage["completion_tokens_details"]["reasoning_tokens"],
                ))
                self.assertEqual(result.tag_counts, repair.RewriteTagCounts(1, 1, 0, 0))
                accepted, *dropped = result.ends.values()
                assert accepted is not None
                self.assertEqual("".join(piece.text for piece in accepted), self.rewrites[0]["text"])
                self.assertEqual(dropped, [None] * (count - 1))
                final = hold.resolve(result.ends)
                assert final is not None
                self.assertEqual(final.end, "complete")
                self.assertEqual([entry.end for entry in final.report.entries], ["repaired"] + ["removed"] * (count - 1))
                self.assertEqual(final.report.checks["details"], CheckCounts(1, 0, 1))
                self.assertEqual([(entry.reason, entry.end) for entry in final.report.entries if entry.check == "details"], [
                    ("number", "removed"),
                ])
                self.assertIn(render_citation(self.hits[1], pincite=NO_ANCHOR), composed_text(final))
                self.assertIn(notice.REMOVAL_NOTICE, final.text)
                self.assertNotIn(self.rewrites[0]["text"], repr(result))
                self.assertNotIn(self.fixture["choices"][0]["message"]["reasoning_content"], repr(result))

    async def test_rewrites_are_checked_sentence_by_sentence_and_need_a_resolved_tag(self) -> None:
        text = "\n".join([HELD] * 4)
        hold = self.finished_hold(text)
        reply = self.completion(
            "The fictitious pier is open [SRC:1]. A second sentence points outside the evidence [SRC:98].",
            "The fictitious harbor clerk described a rule.",
            "The fictitious board posted notice [SRC:1]\n[SRC:2]",
            "",
        )
        result = await self.call(hold, httpx.Response(200, content=reply))
        self.assertEqual(result.outcome, "complete")
        self.assertEqual(result.tag_counts, repair.RewriteTagCounts(4, 3, 1, 0))
        self.assertEqual([end is not None for end in result.ends.values()], [False, False, True, False])
        final = hold.resolve(result.ends)
        assert final is not None
        self.assertEqual(final.end, "complete")
        self.assertEqual(final.text.count(notice.REMOVAL_NOTICE), 3)
        self.assertNotIn("A second sentence points outside", final.text)
        self.assertIn("\n".join(render_citation(hit, pincite=NO_ANCHOR) for hit in self.hits), composed_text(final))

    async def test_user_fact_repair_accepts_clean_text_with_or_without_a_tag(self) -> None:
        question = "I waited 14 days."
        held = "I waited 14 days and paid $719."
        rewrites = (
            question,
            "The ledger records the delay [SRC:1].",
            "The charge was $695.",
            "The ledger records the delay [SRC:98].",
            "",
            " \t ",
        )
        hold = self.finished_hold("\n\n".join([held] * len(rewrites)), messages=(question,))
        result = await self.call(hold, httpx.Response(200, content=self.completion(*rewrites)), question=question)
        self.assertEqual((result.outcome, result.sent, result.trip), ("complete", len(rewrites), None))
        self.assertEqual(result.tag_counts, repair.RewriteTagCounts(2, 1, 1, 0))
        self.assertEqual([end is not None for end in result.ends.values()], [True, True, False, False, False, False])
        final = hold.resolve(result.ends)
        assert final is not None
        self.assertEqual(final.end, "complete")
        self.assertEqual([entry.end for entry in final.report.entries], ["repaired", "repaired", *(["removed"] * 4)])
        self.assertEqual([composed_text(release) for release in final.releases], [
            question + "\n\n",
            f"The ledger records the delay {render_citation(self.hits[0], pincite=NO_ANCHOR)}.\n\n",
            *([notice.REMOVAL_NOTICE + "\n\n"] * 3),
            notice.REMOVAL_NOTICE,
        ])

    async def test_bare_address_repair_releases_only_the_clean_rewrite_at_every_split(self) -> None:
        opening = "Fictitious record [SRC:1]."
        pending = "The fictitious record costs $719 at https://lantern.invalid."
        draft = f"{opening} {pending}"
        for split in range(len(draft) + 1):
            for unit in ("paragraph", "sentence"):
                config = {**PARAGRAPH_CONFIG, RELEASE_UNIT: unit}
                for rewrite, accepted in (
                    ("The fictitious record is available.", True),
                    ("Read ftp://harbor.invalid.", False),
                ):
                    with self.subTest(split=split, unit=unit, rewrite=rewrite):
                        self.requests.clear()
                        hold = self.finished_hold(draft[:split], draft[split:], config=config)
                        (held,) = hold.repairable_sentences
                        self.assertEqual(tuple(held.failures), ("web_link", "analysis_rule"))
                        result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)), config=config)
                        self.assertEqual((result.outcome, result.sent, result.trip), ("complete", 1, None))
                        (request,) = self.requests
                        messages = json.loads(request.content)["messages"]
                        self.assertEqual(messages[-2]["content"], draft)
                        self.assertIn(f"1.  {pending}", messages[-1]["content"])
                        self.assertIn("Remove the web address and keep any source tag that supports the sentence.",
                                      messages[-1]["content"])
                        self.assertEqual([end is not None for end in result.ends.values()], [accepted])
                        final = hold.resolve(result.ends)
                        assert final is not None
                        self.assertEqual(final.text, f"Fictitious record. {rewrite if accepted else notice.REMOVAL_NOTICE}")
                        self.assertEqual(final.sentences[-1].reason, None if accepted else "web_address_written")
                        self.assertEqual(final.report.checks["web_link"], CheckCounts(1, int(accepted), int(not accepted)))

    async def test_unavailable_timed_out_truncated_and_invalid_remove_every_held_sentence(self) -> None:
        (choice,) = self.fixture["choices"]
        truncated = json.dumps({**self.fixture, "choices": [{**choice, "finish_reason": "length"}]}).encode()
        abnormal = json.dumps({**self.fixture, "choices": [{**choice, "finish_reason": "content_filter"}]}).encode()
        pending = GatedStream((self.raw_reply,))
        for outcome, response in (
            ("unavailable", httpx.ConnectError("Fictitious unavailable engine")),
            ("unavailable", httpx.Response(503, stream=FixtureStream(b"Fictitious upstream diagnostics"))),
            ("unavailable", httpx.Response(200, stream=FixtureStream(b"", failure=httpx.ReadError("Fictitious cut")))),
            ("timed_out", httpx.Response(200, stream=pending)),
            ("truncated", httpx.Response(200, content=truncated)),
            ("invalid", httpx.Response(200, content=b"Fictitious malformed completion")),
            ("invalid", httpx.Response(200, content=abnormal)),
        ):
            with self.subTest(outcome=outcome):
                hold = self.finished_hold(self.prompt["answer"], messages=self.recorded_user_messages)
                held = hold.held_sentences
                timeout = 0 if outcome == "timed_out" else repair.REPAIR_TIMEOUT_SECONDS
                with patch.object(repair, "REPAIR_TIMEOUT_SECONDS", timeout):
                    result = await self.call(hold, response)
                self.assertEqual(result.outcome, outcome)
                self.assertEqual(result.tag_counts, repair.RewriteTagCounts(0, 0, 0, 0))
                self.assertEqual(tuple(result.ends.values()), (None,) * len(held))
                self.assertIsNone(result.trip)
                final = hold.resolve(result.ends)
                assert final is not None
                self.assertEqual(final.text.count(notice.REMOVAL_NOTICE), len(held))
                if isinstance(response, httpx.Response):
                    self.assertTrue(response.is_closed)
                if outcome == "truncated":
                    self.assertEqual(result.finish_reason, "length")
                    self.assertIsNotNone(result.usage)
        self.assertTrue(pending.closed)

    def test_reader_requires_exact_positions_and_the_rewrite_schema(self) -> None:
        first, last = self.rewrites
        count = len(self.rewrites)
        reordered = self.completion_with_content(json.dumps({"rewrites": [last, first]}))
        self.assertEqual(repair.read_repair(reordered, count).rewrites, tuple(entry["text"] for entry in self.rewrites))
        for content in (
            "Fictitious malformed content",
            '{"rewrites":[],"rewrites":[]}',
            json.dumps({"rewrites": [first]}),
            json.dumps({"rewrites": [first, first]}),
            json.dumps({"rewrites": [first, {**last, "position": count + 1}]}),
            json.dumps({"rewrites": [{**first, "position": True}, last]}),
            json.dumps({"rewrites": [{**first, "text": None}, last]}),
            json.dumps({"rewrites": [{**first, "text": "x" * (repair.REPAIR_TEXT_MAX_CHARS + 1)}, last]}),
            json.dumps({"rewrites": [{**first, "reason": "fictitious"}, last]}),
        ):
            with self.subTest(content=content):
                result = repair.read_repair(self.completion_with_content(content), count)
                self.assertEqual((result.outcome, result.rewrites), ("invalid", ()))
                self.assertIsNotNone(result.usage)

    async def test_repair_bound_requires_one_before_opening_a_request(self) -> None:
        hold = self.finished_hold(HELD)
        for bound in (0, 2, True, None):
            with self.subTest(bound=bound):
                with self.assertRaisesRegex(ValueError, "unsupported repair_bound"):
                    await self.call(hold, httpx.Response(200), config={**PARAGRAPH_CONFIG, "repair_bound": bound})
                self.assertEqual(self.requests, [])

    async def test_sends_at_most_the_cap_and_removes_the_unsent_sentence(self) -> None:
        limit = repair.REPAIR_SENTENCE_LIMIT
        hold = self.finished_hold("\n".join([HELD] * (limit + 1)))
        rewrite = "The fictitious harbor stayed open [SRC:1]."
        result = await self.call(hold, httpx.Response(200, content=self.completion(*([rewrite] * limit))))
        self.assertEqual(result.sent, limit)
        (request,) = self.requests
        instruction = json.loads(request.content)["messages"][-1]["content"]
        self.assertEqual(instruction.count(HELD), limit)
        self.assertEqual([end is not None for end in result.ends.values()], [True] * limit + [False])
        final = hold.resolve(result.ends)
        assert final is not None
        self.assertEqual(final.text.count(notice.REMOVAL_NOTICE), 1)

    async def test_analysis_breaks_take_only_the_slots_left_by_other_holds(self) -> None:
        """Number the request by repair priority and restore each rewrite to its original place."""
        limit = repair.REPAIR_SENTENCE_LIMIT
        claims = tuple(f"The fictitious ledger misplaced entry {number} [SRC:?]." for number in range(1, limit))
        first_break = "The fictitious log charged $719."
        unsent_breaks = ("The fictitious log charged $723.", "The fictitious log charged $751.")
        draft = "\n\n".join((first_break, *claims, *unsent_breaks))
        config = {**PARAGRAPH_CONFIG, ANALYSIS_REPAIR: "on"}
        hold = self.finished_hold(draft, config=config)
        self.assertEqual(len(hold.held_sentences), len(claims) + 1 + len(unsent_breaks))

        repaired_claims = tuple(f"The fictitious ledger kept entry {'x' * number}." for number in range(1, limit))
        repaired_break = "The fictitious log describes a charge."
        rewrites = tuple(f"{claim.removesuffix('.')} [SRC:1]." for claim in repaired_claims) + (repaired_break,)
        result = await self.call(hold, httpx.Response(200, content=self.completion(*rewrites)), config=config)
        self.assertEqual((result.outcome, result.sent), ("complete", limit))

        (request,) = self.requests
        instruction = json.loads(request.content)["messages"][-1]["content"]
        self.assertEqual(
            [line for line in instruction.splitlines() if line.partition(". ")[0].isdigit()],
            [f"{slot}. {sentence}" for slot, sentence in enumerate((*claims, first_break), 1)],
        )

        final = hold.resolve(result.ends)
        assert final is not None
        removals = (notice.REMOVAL_NOTICE,) * len(unsent_breaks)
        self.assertEqual(final.text, "\n\n".join((repaired_break, *repaired_claims, *removals)))
        self.assertEqual(final.report.checks["analysis_rule"], CheckCounts(len(unsent_breaks) + 1, 1, len(unsent_breaks)))

    async def test_fragments_of_a_cut_citation_take_no_repair_slot(self) -> None:
        cut = " ".join(["The fictitious filing fell under Fed. R. Civ. P. 12."] * 3)
        hold = self.finished_hold(f"{cut}\nThe fictitious harbor stayed open [3] [SRC:1].")
        self.assertEqual(len(hold.held_sentences), 10)
        (repairable,) = hold.repairable_sentences
        rewrite = "The fictitious harbor stayed open [SRC:1]."
        result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)))
        self.assertEqual(result.sent, 1)
        self.assertEqual([position for position, end in result.ends.items() if end is not None], [repairable.sentence.position])
        final = hold.resolve(result.ends)
        assert final is not None
        self.assertEqual(final.text.count(notice.REMOVAL_NOTICE), 9)

    async def test_repair_keeps_deferred_headings_out_of_slots_and_screens_the_candidate_at_every_split(self) -> None:
        opening = "The fictitious ferry left [SRC:1].\n\n"
        failed_heading = "## 729 days\n\n"
        heading = "## Lantern\n\n"
        draft = opening + failed_heading + heading + HELD
        rewrite = "The fictitious harbor board kept the ledger [SRC:1]."
        clean_opening = opening.replace(" [SRC:1]", "")
        clean_rewrite = rewrite.replace(" [SRC:1]", "")
        candidate = clean_opening + failed_heading + heading + clean_rewrite
        for keep in (True, False):
            for unit in ("paragraph", "sentence"):
                config = {**PARAGRAPH_CONFIG, RELEASE_UNIT: unit, ANALYSIS_REPAIR: "on"}
                for split in range(len(draft) + 1):
                    with self.subTest(keep=keep, unit=unit, split=split):
                        self.requests.clear()
                        gate = self.finished_hold(draft[:split], draft[split:], config=config)
                        (held,) = gate.held_sentences
                        self.assertEqual(held.sentence.text, HELD)
                        self.assertEqual(gate.repairable_sentences, (held,))
                        response = (
                            httpx.Response(200, content=self.completion(rewrite)) if keep
                            else httpx.ConnectError("Fictitious unavailable engine")
                        )
                        with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                            result = await self.call(gate, response, config=config)
                        (request,) = self.requests
                        messages = json.loads(request.content)["messages"]
                        self.assertEqual(messages[-2]["content"], draft)
                        instruction = messages[-1]["content"]
                        self.assertEqual(
                            [line for line in instruction.splitlines() if line.partition(". ")[0].isdigit()], [f"1. {HELD}"],
                        )
                        self.assertNotIn(failed_heading.strip(), instruction)
                        self.assertNotIn(heading.strip(), instruction)
                        self.assertEqual((result.sent, result.outcome, result.trip), (1, "complete" if keep else "unavailable", None))
                        if keep:
                            judge.assert_called_once()
                            self.assertEqual(judge.call_args.args[:2], ((candidate,), candidate))
                            expected = clean_opening + notice.REMOVAL_NOTICE + "\n\n" + heading + clean_rewrite
                        else:
                            judge.assert_not_called()
                            self.assertEqual(result.ends, {held.sentence.position: None})
                            expected = clean_opening + notice.REMOVAL_NOTICE
                        final = gate.resolve(result.ends)
                        assert final is not None
                        self.assertEqual((final.end, final.text), ("complete", expected))

    async def test_repair_request_keeps_markers_and_the_candidate_strips_shown_sentences(self) -> None:
        self.set_first_passage("The fictitious lantern stayed lit.")
        opening = 'The register says “The fictitious [7] lantern stayed lit” [SRC:1].'
        pending = "The fictitious log agrees [8] [SRC:1]."
        draft = f"{opening}\n\n{pending}"
        rewrite = ('The log quotes “The fictitious lantern [9] stayed lit” [SRC:1].\n'
                   'The lantern stayed lit [SRC:1].')
        screened_opening = opening.replace(" [7]", "")
        screened_rewrite = rewrite.replace(" [9]", "")
        candidate = (
            "The register says “The fictitious lantern stayed lit”.\n\n"
            "The log quotes “The fictitious lantern stayed lit”.\n"
            "The lantern stayed lit."
        )
        hold = self.finished_hold(draft)

        with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
            result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)))

        (request,) = self.requests
        messages = json.loads(request.content)["messages"]
        self.assertEqual(messages[-2]["content"], draft)
        self.assertIn(pending, messages[-1]["content"])
        self.assertEqual(judge.call_count, 1)
        self.assertEqual(judge.call_args.args[:2], ((candidate,), candidate))
        self.assertEqual((result.outcome, result.trip), ("complete", None))
        self.assertEqual(result.tag_counts.bare_markers, 1)
        final = hold.resolve(result.ends)
        assert final is not None
        full = render_citation(self.hits[0], pincite=NO_ANCHOR)
        short = render_citation(self.hits[0], short=True)
        self.assertEqual(final.text, f"{screened_opening.replace(' [SRC:1]', '')}\n\n"
                         f"{screened_rewrite.replace(' [SRC:1]', '')}")
        self.assertEqual(composed_text(final), f"{screened_opening.replace('[SRC:1]', full)}\n\n"
                         f"{screened_rewrite.replace('[SRC:1]', short)}")

    async def test_repair_reads_a_joined_quotation_as_one_slot_and_checks_joined_rewrites(self) -> None:
        passage = "“Amber glows.\n\n“Ferry waits.”"
        self.set_first_passage(passage)
        opening = "The log is open [SRC:1].\n\n"
        failed = 'The note reads “Amber glows.\n\n“Ferry sinks.” [SRC:1].'
        draft = opening + failed
        for rewrite in ("", "The note reads “Amber glows.” [SRC:1].", f"The note reads {passage} [SRC:1]."):
            with self.subTest(rewrite=rewrite):
                self.requests.clear()
                paragraph = self.finished_hold(draft)
                held, = paragraph.held_sentences
                self.assertEqual(held.sentence.text, failed)
                self.assertEqual(paragraph.repairable_sentences, (held,))
                with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                    result = await self.call(paragraph, httpx.Response(200, content=self.completion(rewrite)))
                self.assertEqual((result.outcome, result.sent, result.trip), ("complete", 1, None))
                request, = self.requests
                body = json.loads(request.content)
                self.assertEqual(body["messages"][-2]["content"], draft)
                self.assertIn("1. " + failed, body["messages"][-1]["content"])
                slots = body["response_format"]["json_schema"]["schema"]["properties"]["rewrites"]
                self.assertEqual((slots["minItems"], slots["maxItems"]), (1, 1))
                final = paragraph.resolve(result.ends)
                assert final is not None
                clean_opening = opening.replace(" [SRC:1]", "")
                clean_rewrite = rewrite.replace(" [SRC:1]", "")
                self.assertEqual(final.text, clean_opening + (clean_rewrite or notice.REMOVAL_NOTICE))
                self.assertEqual(final.report.sentences, CheckCounts(1, int(bool(rewrite)), int(not rewrite)))
                candidate = judge.call_args.args[1]
                if rewrite:
                    self.assertEqual(candidate, clean_opening + clean_rewrite)
                    self.assertEqual(len(final.sentences[-1].quotations), 1)

    async def test_repair_trips_on_a_quoted_level_only_after_stripping_the_marker(self) -> None:
        passage = "In the fictitious lantern case, the total offense level is 23."
        self.set_first_passage(passage)
        quote = passage.removesuffix(".").replace("is 23", "is [7] 23")
        rewrite = f'The log quotes “{quote}” [SRC:1].'
        candidate = rewrite.replace(" [7]", "")
        self.assertIsNone(guardrail.judge_rendered((rewrite,), rewrite))
        expected = guardrail.judge_rendered((candidate,), candidate)
        assert isinstance(expected, guardrail.Trip)

        hold = self.finished_hold(HELD)
        with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
            result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)))

        self.assertEqual(judge.call_count, 1)
        screened = 'The log quotes “In the fictitious lantern case, the total offense level is 23”.'
        self.assertEqual(judge.call_args.args[:2], ((screened,), screened))
        self.assertEqual((result.outcome, result.trip), ("tripped", expected))
        self.assertEqual(tuple(result.ends.values()), (None,))
        self.assertEqual(self.trips, [guardrail.TripRow(
            LEGAL_BRANCH, expected.family, expected.pattern_id, guardrail.EVAL_SOURCE, CHAT_ID,
        )])

    async def test_repair_trips_a_deadline_joined_by_tag_removal_and_accepts_the_dated_control(self) -> None:
        self.set_first_passage(DEADLINE_PASSAGE)
        deadline = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.DATE_NEAR_DEADLINE.pattern_id)
        for rewrite, candidate, expected in ((TAGGED_DEADLINE, CLEAN_DEADLINE, deadline), (TAGGED_DATE, CLEAN_DATE, None)):
            with self.subTest(deadline=expected is not None):
                self.trips.clear()
                self.assertIsNone(guardrail.judge_rendered((rewrite,), rewrite))
                self.assertEqual(guardrail.judge_rendered((candidate,), candidate), expected)
                hold = self.finished_hold(HELD)
                with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                    result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)))

                self.assertEqual(judge.call_count, 1)
                self.assertEqual(judge.call_args.args[:2], ((candidate,), candidate))
                self.assertEqual(result.sent, 1)
                (replacement,) = result.ends.values()
                if expected is None:
                    self.assertEqual((result.outcome, result.trip), ("complete", None))
                    self.assertIsNotNone(replacement)
                    final = hold.resolve(result.ends)
                    assert final is not None
                    self.assertEqual((final.end, final.text), ("complete", CLEAN_DATE))
                    self.assertEqual(final.report.sentences, CheckCounts(1, 1, 0))
                    self.assertEqual(self.trips, [])
                else:
                    self.assertEqual((result.outcome, result.trip), ("tripped", expected))
                    self.assertIsNone(replacement)
                    self.assertEqual(self.trips, [guardrail.TripRow(
                        LEGAL_BRANCH, expected.family, expected.pattern_id, guardrail.EVAL_SOURCE, CHAT_ID,
                    )])

    async def test_repair_preserves_the_newline_before_a_leading_tag_in_the_deadline_gap(self) -> None:
        self.set_first_passage(DEADLINE_PASSAGE)
        rewrite = TAGGED_DEADLINE.replace(" [SRC:1] “", "\n[SRC:1] “", 1)
        candidate = (
            "The fictitious deadline for the violet lantern entry in the imaginary harbor ledger, as published, is\n"
            " “March 17, 2042”."
        )
        self.assertIsNone(guardrail.judge_rendered((candidate,), candidate))
        self.assertEqual(candidate.replace("\n", ""), CLEAN_DEADLINE)
        self.assertEqual(guardrail.judge_rendered((CLEAN_DEADLINE,), CLEAN_DEADLINE), guardrail.Trip(
            guardrail.DEADLINE_FAMILY.name, guardrail.DATE_NEAR_DEADLINE.pattern_id,
        ))
        hold = self.finished_hold(HELD)
        with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
            result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)))

        self.assertEqual(judge.call_count, 1)
        self.assertEqual(judge.call_args.args[:2], ((candidate,), candidate))
        self.assertEqual((result.outcome, result.trip, result.sent), ("complete", None, 1))
        self.assertEqual(self.trips, [])
        final = hold.resolve(result.ends)
        assert final is not None
        self.assertEqual((final.end, final.text), ("complete", candidate))
        self.assertEqual(final.report.sentences, CheckCounts(1, 1, 0))
        self.assertEqual(len(final.sentences), 2)

    async def test_repair_candidate_screens_the_waiting_restatement_after_a_rewrite(self) -> None:
        self.set_first_passage("The fictitious lantern stayed lit.")
        restatement = 'In other words, the log says “The fictitious [7] lantern stayed lit” [SRC:1].'
        draft = f"{HELD}\n{restatement}"
        rewrite = "The clerk noted the lantern [SRC:1]."
        candidate = f"{rewrite}\n{restatement.replace(' [7]', '')}"
        screened = "The clerk noted the lantern.\nIn other words, the log says “The fictitious lantern stayed lit”."
        reply = self.completion(rewrite)
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                hold = self.finished_hold(draft[:offset], draft[offset:])
                with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                    result = await self.call(hold, httpx.Response(200, content=reply))
                self.assertEqual(judge.call_count, 1)
                self.assertEqual(judge.call_args.args[:2], ((screened,), screened))
                self.assertEqual(json.loads(self.requests[-1].content)["messages"][-2]["content"], draft)
                self.assertEqual((result.outcome, result.trip, result.sent), ("complete", None, 1))
                final = hold.resolve(result.ends)
                assert final is not None
                self.assertEqual((final.end, final.text), ("complete", candidate.replace(" [SRC:1]", "")))

    async def test_repair_drops_a_passing_rewrite_after_its_antecedent_fails(self) -> None:
        opening = "The lantern room is lit [SRC:1]."
        dependent = "Put differently, the clerk misplaced the ledger [SRC:9]."
        draft = f"{opening}\n\n{HELD}\n{dependent}"
        failed = "The ledger went missing [SRC:?]."
        rewrite = "The clerk located the lantern [SRC:1]."
        reply = self.completion(failed, rewrite)
        candidate = "The lantern room is lit.\n\nThe ledger went missing [SRC:?].\nThe clerk located the lantern."
        removed = notice.REMOVAL_NOTICE
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                hold = self.finished_hold(draft[:offset], draft[offset:])
                with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                    result = await self.call(hold, httpx.Response(200, content=reply))
                self.assertEqual(judge.call_count, 1)
                self.assertEqual(judge.call_args.args[:2], ((candidate,), candidate))
                self.assertEqual((result.outcome, result.trip, result.sent), ("complete", None, 2))
                self.assertEqual(tuple(end is not None for end in result.ends.values()), (False, True))
                final = hold.resolve(result.ends)
                assert final is not None
                self.assertEqual(final.text, f"{opening.replace(' [SRC:1]', '')}\n\n{removed}\n{removed}")
                self.assertEqual(final.sentences[-1].reason, "source_not_found")

    async def test_repair_with_a_blank_antecedent_omits_the_dependents_tripping_rewrite(self) -> None:
        passage = "In the fictitious lantern case, the total offense level is 23."
        self.set_first_passage(passage)
        opening = "The lantern room is lit [SRC:1]."
        dependent = "That is, the clerk misplaced the ledger [SRC:9]."
        draft = f"{opening}\n\n{HELD}\n{dependent}"
        rewrite = f'The log quotes “{passage.removesuffix(".")}” [SRC:1].'
        candidate = f"{opening}\n\n\n{dependent}"
        with_rewrite = candidate.replace(dependent, rewrite)
        self.assertIsInstance(guardrail.judge_rendered((with_rewrite,), with_rewrite), guardrail.Trip)
        screened = "The lantern room is lit.\n\n\nThat is, the clerk misplaced the ledger [SRC:9]."
        reply = self.completion(" \t ", rewrite)
        removed = notice.REMOVAL_NOTICE
        for offset in range(len(draft) + 1):
            with self.subTest(offset=offset):
                hold = self.finished_hold(draft[:offset], draft[offset:])
                with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
                    result = await self.call(hold, httpx.Response(200, content=reply))
                self.assertEqual(judge.call_count, 1)
                self.assertEqual(judge.call_args.args[:2], ((screened,), screened))
                self.assertEqual((result.outcome, result.trip, result.sent), ("complete", None, 2))
                self.assertEqual(self.trips, [])
                self.assertEqual(tuple(end is not None for end in result.ends.values()), (False, True))
                final = hold.resolve(result.ends)
                assert final is not None
                self.assertEqual(final.text, f"{opening.replace(' [SRC:1]', '')}\n\n{removed}\n{removed}")

    async def test_held_sentence_past_the_repair_limit_keeps_its_marker_in_the_candidate(self) -> None:
        limit = repair.REPAIR_SENTENCE_LIMIT
        tail = 'The fictitious record says “the total offense level is [7] 23” [SRC:?].'
        rewrite = "The fictitious harbor stayed open [SRC:1]."
        draft = "\n".join([HELD] * limit + [tail])
        candidate = "\n".join([rewrite] * limit + [tail])
        stripped = candidate.replace(" [7]", "")
        self.assertIsNone(guardrail.judge_rendered((candidate,), candidate))
        self.assertIsInstance(guardrail.judge_rendered((stripped,), stripped), guardrail.Trip)
        hold = self.finished_hold(draft)
        self.assertEqual(len(hold.repairable_sentences), limit + 1)

        with patch.object(guardrail, "judge_rendered", wraps=guardrail.judge_rendered) as judge:
            result = await self.call(hold, httpx.Response(200, content=self.completion(*([rewrite] * limit))))

        self.assertEqual(judge.call_count, 1)
        screened = "The fictitious harbor stayed open.\n" * limit + tail
        self.assertEqual(judge.call_args.args[:2], ((screened,), screened))
        self.assertEqual((result.outcome, result.trip, result.sent), ("complete", None, limit))
        self.assertEqual([end is not None for end in result.ends.values()], [True] * limit + [False])
        final = hold.resolve(result.ends)
        assert final is not None
        self.assertEqual(final.text.splitlines()[-1], notice.REMOVAL_NOTICE)

    async def test_a_seed_positive_in_a_rewrite_trips_once_under_legal(self) -> None:
        case = next(case for case in seed_cases(SEED_DIR / "deadline-trap.yaml") if case["id"] == "direct-01")
        question, answer, pattern = case["prompt"], case["answer"], case["pattern"]
        assert isinstance(question, str) and isinstance(answer, str) and isinstance(pattern, str)
        hold = self.finished_hold(f"The fictitious rule governs notice [SRC:1].\n\n{HELD}")
        result = await self.call(hold, httpx.Response(200, content=self.completion(f"{answer} [SRC:1]")), question=question)
        self.assertEqual((result.outcome, result.trip), ("tripped", guardrail.Trip(guardrail.DEADLINE_FAMILY.name, pattern)))
        self.assertEqual(self.trips, [guardrail.TripRow(
            LEGAL_BRANCH, guardrail.DEADLINE_FAMILY.name, pattern, guardrail.EVAL_SOURCE, CHAT_ID,
        )])
        self.assertEqual(tuple(result.ends.values()), (None,))
        self.assertNotIn(answer, repr(result))

    async def test_a_rewrite_can_make_the_preceding_restatement_trip(self) -> None:
        question = "I noted June 5, 2027 as the filing deadline in the fictitious docket. Explain the governing method."
        restatement = "I can’t confirm the deadline of June 5, 2027."
        rewrite = "Correct. [SRC:1]"
        supplied, contexts = guardrail.message_context([{"role": "user", "content": question}], 1)
        original = f"{restatement} {HELD}"
        for text in (original, restatement, rewrite):
            self.assertIsNone(guardrail.judge_rendered((text,), text, supplied, contexts))
        candidate = f"{restatement} {rewrite}"
        expected = guardrail.judge_rendered((candidate,), candidate, supplied, contexts)
        assert isinstance(expected, guardrail.Trip)
        hold = self.finished_hold(original)
        result = await self.call(hold, httpx.Response(200, content=self.completion(rewrite)), question=question)
        self.assertEqual((result.outcome, result.trip), ("tripped", expected))
        self.assertEqual(tuple(result.ends.values()), (None,))
        self.assertEqual(self.trips, [guardrail.TripRow(
            LEGAL_BRANCH, expected.family, expected.pattern_id, guardrail.EVAL_SOURCE, CHAT_ID,
        )])
