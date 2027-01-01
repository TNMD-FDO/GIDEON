"""Contracts for drafting expected answers from fictitious graded passages."""

import ast
import hashlib
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from test_index_record import FakeHost
from test_judge import engine_output

from gideon.api.priority import EVAL_PRIORITY
from gideon.evaluation import judge, judgments, sampling, signoff_draft
from gideon.host import engine
from gideon.host.render.engine import GENERATOR
from gideon.host.sysio import Command

QUESTION = "What did the fictitious orchard board decide?"
PASSAGES = (
    ("Invented First Opinion", "The fictitious panel ordered a\nnew hearing."),
    ("Invented Second Opinion", "The fictitious panel required written notice."),
)
ANSWER = "The imagined orchard board must provide notice and hold a new hearing."
MISSING = "The invented record lacks a date."
POINT = {"text": ANSWER, "passage": 2, "quote": "required written notice"}
REPLY = {
    "answered": True, "missing": "",
    "points": [POINT, {"text": "The panel ordered another hearing.", "passage": 1, "quote": "ordered  a\tnew hearing"}],
}
CONTENT = json.dumps(REPLY)
RENDERED = "/tmp/fictitious-signoff-rendered"
MODEL = "fixture-signoff-model"
SECONDS = 7.25


class DraftHost(FakeHost):
    """Answer the token count before the scripted completion or transport failure."""

    count: object = 41
    count_status: int = 200

    def run(self, argv: Command, **kwargs: Any) -> CompletedProcess[str]:
        if any(arg.endswith("/tokenize") for arg in argv):
            self.calls.append((list(argv), kwargs["input"]))
            _, marker = engine_output(None, status=self.count_status).split("\n", 1)
            return CompletedProcess(argv, 0, json.dumps({"count": self.count}) + "\n" + marker, "")
        return super().run(argv, **kwargs)


def _draft(
    host: DraftHost, *, seed: int = sampling.DEFAULT_SEED, window: int = signoff_draft.DRAFT_MAX_TOKENS + 41,
) -> signoff_draft.Drafted | signoff_draft.DraftFailure:
    ticks = iter((100.0, 100.0 + SECONDS))
    return signoff_draft.draft(
        host, RENDERED, served_model_name=MODEL, question=QUESTION, passages=PASSAGES,
        window=window, seed=seed, monotonic=ticks.__next__,
    )


class SignoffPrompt(TestCase):
    """The versioned prompt and structured generator request for an expected-answer sign-off."""

    def test_prompt_id_and_pinned_digest(self) -> None:
        self.assertEqual(tuple(signoff_draft.PROMPTS), ("signoff-draft@1", "signoff-draft@2", "signoff-draft@3"))
        self.assertEqual(
            signoff_draft.PROMPT_DIGESTS,
            {key: judge.prompt_digest(prompt) for key, prompt in signoff_draft.PROMPTS.items()},
        )
        self.assertEqual(signoff_draft.PROMPT_ID, "signoff-draft@3")
        prompt = signoff_draft.PROMPTS[signoff_draft.PROMPT_ID]
        self.assertEqual(prompt.id, signoff_draft.PROMPT_ID)
        self.assertEqual(prompt.slots, ("question", "passages", "count"))

    def test_request_shape_and_valid_reply(self) -> None:
        host = DraftHost(stdout=engine_output(CONTENT, prompt_tokens=41, completion_tokens=19))
        with patch.object(engine, "call_model_server", wraps=engine.call_model_server) as call:
            result = _draft(host)
        self.assertEqual(call.call_args.args, (host, RENDERED, GENERATOR))
        self.assertEqual(call.call_args.kwargs["path"], "/v1/chat/completions")
        self.assertEqual(call.call_args.kwargs["max_time"], signoff_draft.DRAFT_TIMEOUT_SECONDS)
        count_call, completion_call = call.call_args_list
        self.assertEqual(count_call.args, completion_call.args)
        self.assertEqual(count_call.kwargs["path"], "/tokenize")
        self.assertEqual(count_call.kwargs["max_time"], engine.TOKENIZE_TIMEOUT_SECONDS)
        (_, count_payload), (_, payload) = host.calls
        assert count_payload is not None and payload is not None
        prompt = signoff_draft.PROMPTS[signoff_draft.PROMPT_ID]
        shown = json.loads(json.dumps(prompt.schema))
        self.assertCountEqual(shown["required"], ("answered", "missing", "points"))
        self.assertEqual(shown["properties"]["answered"], {"type": "boolean"})
        self.assertEqual(shown["properties"]["missing"], {"type": "string"})
        array = shown["properties"]["points"]
        self.assertEqual((array["minItems"], array["maxItems"]), (1, signoff_draft.POINT_LIMIT))
        item = array["items"]
        self.assertCountEqual(item["required"], ("text", "passage", "quote"))
        for name in ("text", "quote"):
            self.assertEqual(item["properties"][name], {"type": "string", "minLength": 1})
        self.assertEqual(item["properties"]["passage"], {"type": "integer"})
        item["properties"]["passage"]["enum"] = list(range(1, len(PASSAGES) + 1))
        self.assertNotIn("grade", payload.lower())
        sent = json.loads(payload)
        self.assertEqual(json.loads(count_payload), {
            "model": MODEL, "messages": sent["messages"], "add_generation_prompt": True,
            "chat_template_kwargs": {"enable_thinking": True},
        })
        self.assertEqual(sent, {
            "model": MODEL,
            "messages": [
                {"role": "system", "content": prompt.system},
                {"role": "user", "content": prompt.user_template.format(
                    question=QUESTION, passages="1. Invented First Opinion\n"
                    "The fictitious panel ordered a\nnew hearing.\n\n2. Invented Second Opinion\n"
                    "The fictitious panel required written notice.", count=2,
                )},
            ],
            **sampling.THINKING_SAMPLING,
            "seed": sampling.DEFAULT_SEED,
            "stream": False,
            "max_tokens": signoff_draft.DRAFT_MAX_TOKENS,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": prompt.schema_name, "schema": shown},
            },
            "chat_template_kwargs": {"enable_thinking": True},
            "priority": EVAL_PRIORITY,
        })
        self.assertNotEqual(sent["temperature"], 0)
        self.assertIn("numbered 1 to 2", sent["messages"][1]["content"])
        self.assertEqual(result, signoff_draft.Drafted(
            (signoff_draft.Point(ANSWER, 2, "required written notice"),
             signoff_draft.Point("The panel ordered another hearing.", 1, "ordered  a\tnew hearing")),
            True, "", 41, 19, SECONDS,
        ))

    def test_open_reply_keeps_the_point_quote_and_note_out_of_reprs(self) -> None:
        content = json.dumps({**REPLY, "answered": False, "missing": MISSING})
        result = _draft(DraftHost(stdout=engine_output(content)))
        assert isinstance(result, signoff_draft.Drafted)
        self.assertFalse(result.answered)
        self.assertEqual(result.missing, MISSING)
        for private in (ANSWER, MISSING, result.points[0].quote, QUESTION, *PASSAGES[0], *PASSAGES[1]):
            self.assertNotIn(private, repr(result) + repr(result.points))

    def test_explicit_seed_reaches_the_wire(self) -> None:
        host = DraftHost(stdout=engine_output(CONTENT))
        seed = sampling.DEFAULT_SEED + 371
        _draft(host, seed=seed)
        _, (_, payload) = host.calls
        self.assertIsNotNone(payload)
        self.assertEqual(json.loads(payload or "")["seed"], seed)


    def test_frozen_proof_imports_the_sampling_names(self) -> None:
        self.assertIs(signoff_draft.THINKING_SAMPLING, sampling.THINKING_SAMPLING)
        self.assertEqual(signoff_draft.DEFAULT_SEED, sampling.DEFAULT_SEED)
        self.assertIs(signoff_draft.sampling_differences, sampling.sampling_differences)


class PassagePool(TestCase):
    """Coordinates alone determine membership and presentation order."""

    def test_every_grade_and_assessment_contributes_each_coordinate_once(self) -> None:
        digest = hashlib.sha256(b"Imaginary canonical opinion").hexdigest()
        rows = (
            ("example:b", 1, 5, 3, "primary"),
            ("example:a", 2, 7, 1, "primary"),
            ("example:a", 2, 6, 0, "second"),
            ("example:a", 0, 1, 0, "primary"),
            ("example:a", 0, 1, 2, "second"),
            ("example:a", 7, 9, 2, "primary"),
        )
        records = [
            judgments.Judgment("judgments-901", source, digest, start, end, grade,
                               "CHU-attorney-1" if assessment == "primary" else "TRAD-attorney-1", assessment)
            for source, start, end, grade, assessment in rows
        ]
        expected = tuple(
            signoff_draft.Candidate(source, digest, start, end)
            for source, start, end, _, _ in (rows[index] for index in (3, 2, 1, 5, 0))
        )
        self.assertEqual(signoff_draft.pool(records), (expected, len(expected), 0))
        extra = signoff_draft.Candidate("example:c", digest, 3, 7)
        self.assertEqual(signoff_draft.pool(records, [extra, expected[0], extra]), ((*expected, extra), len(expected), 2))
        self.assertEqual(signoff_draft.pool([], [extra]), ((extra,), 0, 1))

    def test_fold_keeps_partial_overlaps_and_distinct_sources_and_hashes(self) -> None:
        digest = hashlib.sha256(b"An invented opinion").hexdigest()
        outer = signoff_draft.Candidate("example:a", digest, 1, 10)
        other_hash = signoff_draft.Candidate("example:a", hashlib.sha256(b"Older draft").hexdigest(), 3, 5)
        overlap = signoff_draft.Candidate("example:a", digest, 7, 13)
        other_source = signoff_draft.Candidate("example:b", digest, 2, 8)
        nested = [signoff_draft.Candidate("example:a", digest, start, end) for start, end in ((1, 8), (2, 6), (5, 10))]
        self.assertEqual(
            signoff_draft.fold([other_source, overlap, *nested, other_hash, outer]),
            (outer, other_hash, overlap, other_source),
        )


class ReplyFailures(TestCase):
    """Every failure carries a closed code and content-free request evidence."""

    def test_only_the_reserve_beyond_the_window_stops_the_completion(self) -> None:
        for excess in (0, 1):
            with self.subTest(excess=excess):
                host = DraftHost(stdout=engine_output(CONTENT))
                count = 73
                host.count = count
                result = _draft(host, window=count + signoff_draft.DRAFT_MAX_TOKENS - excess)
                if excess:
                    assert isinstance(result, signoff_draft.DraftFailure)
                    self.assertEqual((result.code, result.prompt_tokens), ("past-window", count))
                    self.assertEqual(len(host.calls), 1)
                else:
                    self.assertIsInstance(result, signoff_draft.Drafted)
                    self.assertEqual(len(host.calls), 2)

    def test_an_unreadable_count_refuses_without_a_completion_or_private_text(self) -> None:
        for count in (None, True, -1, 1.5, ANSWER):
            with self.subTest(kind=type(count).__name__):
                host = DraftHost(stdout=engine_output(CONTENT))
                host.count = count
                result = _draft(host)
                assert isinstance(result, signoff_draft.DraftFailure)
                self.assertEqual(result.code, "request-failed")
                self.assertEqual(len(host.calls), 1)
                self.assertNotIn(ANSWER, repr(result))

    def test_a_count_status_other_than_200_is_an_http_status_without_a_completion(self) -> None:
        host = DraftHost(stdout=engine_output(CONTENT))
        host.count_status = 503
        result = _draft(host)
        assert isinstance(result, signoff_draft.DraftFailure)
        self.assertEqual((result.code, result.status, result.elapsed_seconds), ("http-status", 503, SECONDS))
        self.assertEqual(len(host.calls), 1)
        self.assertNotIn(ANSWER, repr(result))

    def test_request_failures_use_injected_time(self) -> None:
        cases = (
            ("seam expiry", DraftHost(error=TimeoutExpired(["fictitious-curl"], 20)), "timed-out", "TimeoutExpired"),
            ("curl timeout with diagnostic", DraftHost(code=28, stderr="curl: (28) fictitious time limit"), "timed-out", "non-zero exit 28 (curl: (28) fictitious time limit)"),
            ("curl timeout without diagnostic", DraftHost(code=28), "timed-out", "non-zero exit 28"),
            ("cannot start", DraftHost(error=OSError(ANSWER)), "request-failed", "OSError"),
            ("different exit", DraftHost(code=7, stderr="fictitious transport error"), "request-failed", "non-zero exit 7 (fictitious transport error)"),
        )
        for label, host, code, problem in cases:
            with self.subTest(label=label):
                result = _draft(host)
                assert isinstance(result, signoff_draft.DraftFailure)
                self.assertEqual(result.code, code)
                self.assertEqual(result.elapsed_seconds, SECONDS)
                self.assertEqual(result.problem, f"{GENERATOR.words} request failed: {problem}")
                self.assertEqual((result.status, result.prompt_tokens, result.completion_tokens), (None, None, None))
                self.assertNotIn(ANSWER, repr(result))

    def test_http_error_keeps_status_with_or_without_body_problem(self) -> None:
        _, marker = engine_output(CONTENT, status=503).split("\n", 1)
        for body, has_problem in ((json.dumps({"error": ANSWER}), False), (ANSWER, True)):
            with self.subTest(has_problem=has_problem):
                result = _draft(DraftHost(stdout=f"{body}\n{marker}"))
                assert isinstance(result, signoff_draft.DraftFailure)
                self.assertEqual((result.code, result.status, result.elapsed_seconds), ("http-status", 503, SECONDS))
                if has_problem:
                    self.assertEqual(result.problem, f"{GENERATOR.words} response body is not valid JSON")
                else:
                    self.assertIsNone(result.problem)
                self.assertNotIn(ANSWER, repr(result))

    def test_reserve_exhaustion_keeps_completion_tokens(self) -> None:
        result = _draft(DraftHost(stdout=engine_output(
            None, finish_reason="length", completion_tokens=signoff_draft.DRAFT_MAX_TOKENS,
        )))
        assert isinstance(result, signoff_draft.DraftFailure)
        self.assertEqual(result.code, "truncated")
        self.assertEqual(result.completion_tokens, signoff_draft.DRAFT_MAX_TOKENS)
        self.assertEqual(result.elapsed_seconds, SECONDS)

    def test_schema_range_and_uniqueness_refuse_without_reply_text(self) -> None:
        malformed = (
            ("bad JSON", "off-schema", "{ " + ANSWER),
            ("extra key", "off-schema", json.dumps({**REPLY, "extra": ANSWER})),
            ("empty text", "off-schema", json.dumps({**REPLY, "points": [dict(POINT, text="")]})),
            ("empty quote", "off-schema", json.dumps({**REPLY, "points": [dict(POINT, quote=" ")]})),
            ("no points", "off-schema", json.dumps({**REPLY, "points": []})),
            ("too many points", "off-schema", json.dumps({**REPLY, "points": [POINT] * (signoff_draft.POINT_LIMIT + 1)})),
            ("unexplained gap", "off-schema", json.dumps({**REPLY, "answered": False, "missing": "  "})),
            ("below range", "out-of-range", json.dumps({**REPLY, "points": [dict(POINT, passage=0)]})),
            ("above range", "out-of-range", json.dumps({**REPLY, "points": [dict(POINT, passage=len(PASSAGES) + 1)]})),
            ("wrong passage", "not-in-passage", json.dumps({**REPLY, "points": [dict(POINT, passage=1)]})),
            ("caption only", "not-in-passage", json.dumps({**REPLY, "points": [dict(POINT, quote=PASSAGES[1][0])]})),
        )
        for label, code, content in malformed:
            with self.subTest(label=label):
                result = _draft(DraftHost(stdout=engine_output(content)))
                assert isinstance(result, signoff_draft.DraftFailure)
                self.assertEqual(result.code, code)
                for private in (ANSWER, POINT["quote"], PASSAGES[1][0], QUESTION):
                    self.assertNotIn(private, repr(result))


class Imports(TestCase):
    def test_imports_are_standard_library_or_gideon(self) -> None:
        tree = ast.parse(Path(signoff_draft.__file__).read_text(encoding="utf-8"))
        allowed = sys.stdlib_module_names | {"gideon"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.split(".")[0], allowed)
            if isinstance(node, ast.ImportFrom):
                self.assertIn((node.module or "").split(".")[0], allowed)
