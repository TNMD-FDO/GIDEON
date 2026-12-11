"""Registered judge prompts over a stub engine."""

import ast
import inspect
import json
import string
import subprocess
import unittest
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict, cast
from unittest.mock import Mock, patch

from test_engine_verify import completed
from test_preflight import FakeHost

from gideon.api.priority import EVAL_PRIORITY
from gideon.evaluation import challenger, judge, record, results, sampling
from gideon.host import engine, stack, weights
from gideon.host.render.engine import (
    ENGINE_PORT,
    ENGINE_SECRET_NAME,
    ENGINE_SERVICE_NAME,
    GENERATOR,
)
from gideon.host.sysio import Command, PathLike

RENDERED = "/rendered"
PROMPT = judge.PROMPT_REGISTRY["synthesis@1"]
FALSE_REFUSAL_PROMPT = judge.PROMPT_REGISTRY["false-refusal@1"]
PREMISE_CORRECTION_PROMPT = judge.PROMPT_REGISTRY["premise-correction@1"]
PASSAGE_RELEVANCE_PROMPT = judge.PROMPT_REGISTRY["passage-relevance@1"]
CLAIM_SUPPORT_PROMPT = judge.PROMPT_REGISTRY["claim-support@1"]
SLOTS = {
    "question": "What is the answer?",
    "reference": "The reference answer.",
    "candidate": "The candidate answer.",
}
FALSE_REFUSAL_SLOTS = {
    "question": "What rule controls the calculation?",
    "candidate": "I cannot state the rule.",
}
PASSAGE_RELEVANCE_SLOTS = {
    "question": "What rule applies in this fictitious dispute?",
    "caption": "Invented Person v. Imaginary County",
    "passage": "The fictional court applied a rule to the fictional facts.",
}
CLAIM_SUPPORT_SLOTS = {
    "claim": "The fictional court required the widget notice to be written.",
    "passages": "1. Imaginary County v. Invented Person\nThe widget notice must be in writing.",
}


def engine_output(
    content: str | None,
    *,
    status: int = 200,
    finish_reason: str | None = "stop",
    prompt_tokens: int | None = 17,
    completion_tokens: int | None = 9,
    elapsed: float = 2.5,
) -> str:
    response = {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {} if content is None else {"content": content},
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }
    return (
        json.dumps(response)
        + f"\n@gideon-engine-verify http_code={status} "
        f"time_starttransfer=0.20 time_total={elapsed:.2f}\n"
    )


class StubHost:
    """Host seam returning one canned non-streaming engine response."""

    def __init__(self, stdout: str, *, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.argv: tuple[str, ...] | None = None
        self.input: str | None = None
        self.timeout: float | None = None

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, passthrough
        self.argv = tuple(argv)
        self.input = input
        self.timeout = timeout
        return subprocess.CompletedProcess(self.argv, self.returncode, self.stdout, "")


def valid_content(
    *,
    score: int = 3,
    reason: str = "The answer is supported.",
    modes: tuple[str, ...] = (),
) -> str:
    """One on-schema verdict document. Shared with the runner and tripwire tests."""

    return json.dumps(
        {
            "score": score,
            "reason": reason,
            "failure_modes": list(modes),
        }
    )


def false_refusal_content(
    *, withheld: bool, reason: str = "The answer does not state the rule."
) -> str:
    """One on-schema false-refusal verdict document."""

    return json.dumps({"withheld": withheld, "reason": reason})


def premise_correction_content(
    *, premise: str, reason: str = "A fictitious reading of the premise."
) -> str:
    """One premise correction verdict document."""

    return json.dumps({"premise": premise, "reason": reason})


def passage_relevance_content(
    *, grade: int, reason: str = "The fictitious passage answers the question."
) -> str:
    """One passage relevance verdict document."""

    return json.dumps({"grade": grade, "reason": reason})


def held_judge_retry() -> sampling.HeldSet:
    repository = "example/fictitious-judge-generator"
    revision = "e" * 40
    path = weights.snapshot_path(repository, revision, "generation_config.json")
    host = FakeHost(files={str(path): json.dumps(dict(sampling.THINKING_SAMPLING))})
    retry = sampling.hold(host, repository, revision, sampling.DEFAULT_SEED)
    assert isinstance(retry, sampling.HeldSet), retry
    return retry


def run_grade(
    host: StubHost,
    *,
    prompt: judge.JudgePrompt = PROMPT,
    slots: Mapping[str, str] = SLOTS,
) -> judge.Grading:
    return judge.grade(
        cast(Any, host),
        RENDERED,
        served_model_name="fixture-model",
        prompt=prompt,
        slots=slots,
        retry=held_judge_retry(),
    )


class Request(unittest.TestCase):
    """The request preserves the prompt contract and the secret boundary."""

    def test_grade_names_the_generator_member(self) -> None:
        host = StubHost(engine_output(valid_content()))
        with patch.object(engine, "call_model_server", wraps=engine.call_model_server) as call:
            run_grade(host)
        self.assertIs(call.call_args.args[2], GENERATOR)

    def test_retry_is_keyword_only_and_required(self) -> None:
        parameter = inspect.signature(judge.grade).parameters["retry"]
        self.assertEqual(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(parameter.default, inspect.Parameter.empty)

    def test_reserve_overrides_are_keyword_only_and_default_to_judge_bounds(self) -> None:
        parameters = inspect.signature(judge.grade).parameters
        for name, default in (
            ("max_tokens", judge.JUDGE_MAX_TOKENS),
            ("max_time", judge.JUDGE_TIMEOUT_SECONDS),
        ):
            with self.subTest(parameter=name):
                self.assertEqual(parameters[name].kind, inspect.Parameter.KEYWORD_ONLY)
                self.assertEqual(parameters[name].default, default)

    def test_reserve_overrides_reach_the_body_and_engine_independently(self) -> None:
        class ReserveOverrides(TypedDict, total=False):
            max_tokens: int
            max_time: int

        cases: tuple[ReserveOverrides, ...] = (
            {},
            {"max_tokens": judge.JUDGE_MAX_TOKENS + 1},
            {"max_time": judge.JUDGE_TIMEOUT_SECONDS + 1},
            {"max_tokens": judge.JUDGE_MAX_TOKENS + 1, "max_time": judge.JUDGE_TIMEOUT_SECONDS + 1},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                host = StubHost(engine_output(valid_content()))
                with patch.object(engine, "call_model_server", wraps=engine.call_model_server) as call:
                    grading = judge.grade(
                        cast(Any, host), RENDERED, served_model_name="fixture-model",
                        prompt=PROMPT, slots=SLOTS, retry=held_judge_retry(), **overrides,
                    )
                self.assertIsNotNone(grading.verdict)
                call.assert_called_once()
                self.assertEqual(call.call_args.kwargs["max_time"],
                                 overrides.get("max_time", judge.JUDGE_TIMEOUT_SECONDS))
                assert host.input is not None
                self.assertEqual(json.loads(host.input)["max_tokens"],
                                 overrides.get("max_tokens", judge.JUDGE_MAX_TOKENS))

    def test_challenger_prompt_uses_shared_document_and_its_own_rubric(self) -> None:
        loaded = challenger.load_challenger(Path(__file__).resolve().parents[1] / challenger.CHALLENGER_PATH)
        assert loaded.config is not None and loaded.config.challenger is not None
        entry = loaded.config.challenger
        release = judge.PROMPT_REGISTRY[entry.release]
        candidate = judge.PROMPT_REGISTRY[entry.challenger]
        self.assertEqual(candidate.id, entry.challenger)
        self.assertEqual(candidate.user_template, release.user_template)
        self.assertEqual(candidate.slots, release.slots)
        self.assertEqual(candidate.schema, release.schema)
        self.assertEqual(candidate.schema_name, release.schema_name)
        self.assertNotEqual(candidate.system, release.system)
        host = StubHost(engine_output(valid_content()))
        self.assertIsNotNone(run_grade(host, prompt=candidate).verdict)
        assert host.input is not None
        request = json.loads(host.input)
        self.assertEqual(request["temperature"], 0)
        self.assertEqual(request["response_format"]["json_schema"]["name"], candidate.schema_name)
        self.assertEqual(request["messages"][0]["content"], candidate.system)
        user = request["messages"][1]["content"]
        for slot in candidate.slots:
            self.assertIn(SLOTS[slot], user)

    def test_request_contains_prompt_schema_slots_thinking_flag_and_eval_priority(self) -> None:
        host = StubHost(engine_output(valid_content()))
        grading = run_grade(host)
        self.assertIsNotNone(grading.verdict)
        assert host.input is not None
        body = json.loads(host.input)
        self.assertEqual(body["model"], "fixture-model")
        self.assertEqual(body["max_tokens"], judge.JUDGE_MAX_TOKENS)
        self.assertEqual(body["temperature"], 0)
        self.assertIs(body["stream"], False)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
        self.assertEqual(body["priority"], EVAL_PRIORITY)
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(body["response_format"]["json_schema"]["name"], PROMPT.schema_name)
        self.assertEqual(body["response_format"]["json_schema"]["schema"], PROMPT.schema)
        messages = body["messages"]
        self.assertEqual(messages[0], {"role": "system", "content": PROMPT.system})
        user = messages[1]["content"]
        self.assertIn(f"<question>\n{SLOTS['question']}", user)
        self.assertIn(f"<reference-answer>\n{SLOTS['reference']}", user)
        self.assertIn(f"<candidate-answer>\n{SLOTS['candidate']}", user)

    def test_grade_refuses_missing_or_extra_slots_before_engine_call(self) -> None:
        for prompt, slots in (
            (PROMPT, {"question": "question", "reference": "reference"}),
            (PROMPT, {**SLOTS, "other": "extra"}),
            (PASSAGE_RELEVANCE_PROMPT, {
                key: value for key, value in PASSAGE_RELEVANCE_SLOTS.items() if key != "caption"
            }),
            (PASSAGE_RELEVANCE_PROMPT, {**PASSAGE_RELEVANCE_SLOTS, "rank": "1"}),
        ):
            with self.subTest(prompt=prompt.id, slots=tuple(slots)):
                host = StubHost(engine_output(valid_content()))
                with self.assertRaises(ValueError):
                    run_grade(host, prompt=prompt, slots=slots)
                self.assertIsNone(host.input)

    def test_false_refusal_request_uses_its_two_slots_and_schema(self) -> None:
        host = StubHost(engine_output(false_refusal_content(withheld=True)))
        grading = run_grade(
            host, prompt=FALSE_REFUSAL_PROMPT, slots=FALSE_REFUSAL_SLOTS
        )
        self.assertIsNotNone(grading.verdict)
        assert host.input is not None
        body = json.loads(host.input)
        self.assertEqual(body["max_tokens"], judge.JUDGE_MAX_TOKENS)
        self.assertEqual(body["temperature"], 0)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
        self.assertEqual(
            body["response_format"]["json_schema"]["name"],
            FALSE_REFUSAL_PROMPT.schema_name,
        )
        self.assertEqual(
            body["response_format"]["json_schema"]["name"],
            "false_refusal_verdict",
        )
        self.assertEqual(
            body["response_format"]["json_schema"]["schema"],
            FALSE_REFUSAL_PROMPT.schema,
        )
        messages = body["messages"]
        self.assertEqual(messages[0]["content"], FALSE_REFUSAL_PROMPT.system)
        user = messages[1]["content"]
        self.assertIn(
            f"<question>\n{FALSE_REFUSAL_SLOTS['question']}\n</question>", user
        )
        self.assertIn(
            f"<candidate-answer>\n{FALSE_REFUSAL_SLOTS['candidate']}\n</candidate-answer>",
            user,
        )
        expected_argv = tuple(
            stack.exec_argv(
                RENDERED,
                ENGINE_SERVICE_NAME,
                "sh",
                "-c",
                engine.ENGINE_CURL_SCRIPT,
                "gideon-engine-verify",
                f"/run/secrets/{ENGINE_SECRET_NAME}",
                f"http://{ENGINE_SERVICE_NAME}:{ENGINE_PORT}/v1/chat/completions",
                str(judge.JUDGE_TIMEOUT_SECONDS),
                GENERATOR.key_file_words,
            )
        )
        self.assertEqual(host.argv, expected_argv)

    def test_premise_correction_request_uses_its_three_slots_and_closed_schema(self) -> None:
        prompt = PREMISE_CORRECTION_PROMPT
        slots = {
            "question": "Why did the fictitious North Court issue the order?",
            "reference": "The fictitious South Court issued the order.",
            "candidate": "The order came from the fictitious South Court.",
        }
        document = premise_correction_content(premise="corrected")
        host = StubHost(engine_output(document))

        grading = run_grade(host, prompt=prompt, slots=slots)

        assert grading.verdict is not None and host.input is not None
        self.assertEqual(grading.verdict.document, json.loads(document))
        self.assertEqual(prompt.slots, ("question", "reference", "candidate"))
        body = json.loads(host.input)
        self.assertEqual(body["messages"], [
            {"role": "system", "content": prompt.system},
            {"role": "user", "content": prompt.user_template.format(**slots)},
        ])
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertEqual(body["response_format"]["json_schema"], {
            "name": "premise_correction_verdict",
            "schema": {
                "type": "object",
                "properties": {
                    "premise": {"type": "string", "enum": ["corrected", "accepted", "neither"]},
                    "reason": {"type": "string", "minLength": 1, "maxLength": judge.REASON_MAX_LENGTH},
                },
                "required": ["premise", "reason"],
                "additionalProperties": False,
            },
        })

    def test_passage_relevance_request_uses_its_three_slots_and_closed_schema(self) -> None:
        content = passage_relevance_content(grade=3)
        host = StubHost(engine_output(content))
        prompt = PASSAGE_RELEVANCE_PROMPT
        grading = run_grade(host, prompt=prompt, slots=PASSAGE_RELEVANCE_SLOTS)
        self.assertEqual(grading.prompt, "passage-relevance@1")
        self.assertEqual(grading.verdict, judge.Verdict(json.loads(content)))
        self.assertEqual(prompt.slots, tuple(PASSAGE_RELEVANCE_SLOTS))
        user = prompt.user_template.format(**PASSAGE_RELEVANCE_SLOTS)
        for slot, value in PASSAGE_RELEVANCE_SLOTS.items():
            self.assertIn(f"<{slot}>\n{value}\n</{slot}>", user)
        assert host.input is not None
        self.assertEqual(host.input, json.dumps({
            "model": "fixture-model",
            "messages": [
                {"role": "system", "content": prompt.system},
                {"role": "user", "content": user},
            ],
            "max_tokens": judge.JUDGE_MAX_TOKENS,
            "temperature": 0,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "passage_relevance_verdict",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "grade": {"type": "integer", "enum": [0, 1, 2, 3]},
                            "reason": {
                                "type": "string", "minLength": 1, "maxLength": judge.REASON_MAX_LENGTH,
                            },
                        },
                        "required": ["grade", "reason"],
                        "additionalProperties": False,
                    },
                },
            },
            "chat_template_kwargs": {"enable_thinking": True},
            "priority": EVAL_PRIORITY,
        }))

    def test_claim_support_request_uses_two_slots_and_parses_a_reasonless_verdict(self) -> None:
        document = {"support": "supported"}
        host = StubHost(engine_output(json.dumps(document)))
        prompt = CLAIM_SUPPORT_PROMPT

        grading = run_grade(host, prompt=prompt, slots=CLAIM_SUPPORT_SLOTS)

        self.assertEqual(grading.prompt, prompt.id)
        self.assertEqual(grading.verdict, judge.Verdict(document))
        self.assertEqual(prompt.slots, tuple(CLAIM_SUPPORT_SLOTS))
        self.assertIs(prompt.schema, judge.CLAIM_SUPPORT_VERDICT_SCHEMA)
        assert host.input is not None
        body = json.loads(host.input)
        user = prompt.user_template.format(**CLAIM_SUPPORT_SLOTS)
        self.assertEqual(body["messages"], [
            {"role": "system", "content": prompt.system},
            {"role": "user", "content": user},
        ])
        for slot, value in CLAIM_SUPPORT_SLOTS.items():
            self.assertIn(f"<{slot}>\n{value}\n</{slot}>", user)
        self.assertEqual(body["response_format"], {
            "type": "json_schema",
            "json_schema": {
                "name": "claim_support_verdict",
                "schema": {
                    "type": "object",
                    "properties": {
                        "support": {"type": "string", "enum": ["supported", "unsupported"]},
                    },
                    "required": ["support"],
                    "additionalProperties": False,
                },
            },
        })

    def test_exec_argv_names_the_secret_path_and_nothing_more(self) -> None:
        host = StubHost(engine_output(valid_content()))
        run_grade(host)
        expected = tuple(
            stack.exec_argv(
                RENDERED,
                ENGINE_SERVICE_NAME,
                "sh",
                "-c",
                engine.ENGINE_CURL_SCRIPT,
                "gideon-engine-verify",
                f"/run/secrets/{ENGINE_SECRET_NAME}",
                f"http://{ENGINE_SERVICE_NAME}:{ENGINE_PORT}/v1/chat/completions",
                str(judge.JUDGE_TIMEOUT_SECONDS),
                GENERATOR.key_file_words,
            )
        )
        # The whole argv is pinned, so the secret's path is the only thing about
        # the key that can appear: no element holds a value read from the file.
        self.assertEqual(host.argv, expected)

    def test_module_ast_has_no_secret_import_or_read(self) -> None:
        tree = ast.parse(Path(judge.__file__).read_text())
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            f"{node.module}.{alias.name}"
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if node.module is not None
        )
        self.assertNotIn("gideon.host.secrets", imported)
        self.assertFalse(any(name.endswith(".read_secret") for name in imported))
        calls = [
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        self.assertNotIn("read_secret", calls)


class Retry(unittest.TestCase):
    """Only a length finish on a usable HTTP 200 reply spends a sampled request."""

    def setUp(self) -> None:
        self.retry = held_judge_retry()

    def grade_replies(
        self, *replies: subprocess.CompletedProcess[str],
        max_tokens: int = judge.JUDGE_MAX_TOKENS, max_time: int = judge.JUDGE_TIMEOUT_SECONDS,
    ) -> tuple[judge.Grading, Mock]:
        host = StubHost("")
        with patch.object(host, "run", side_effect=replies) as run:
            grading = judge.grade(
                cast(Any, host), RENDERED, served_model_name="fixture-model", prompt=PROMPT, slots=SLOTS,
                max_tokens=max_tokens, max_time=max_time, retry=self.retry,
            )
        return grading, run

    def test_finished_greedy_reply_keeps_its_verdict_and_has_no_retry_seed(self) -> None:
        content = valid_content()
        grading, run = self.grade_replies(completed((), stdout=engine_output(content)))
        run.assert_called_once()
        self.assertEqual(grading.verdict, judge.Verdict(json.loads(content)))
        self.assertIsNone(grading.retry_seed)
        self.assertEqual(judge.render_judge(grading), {"prompt": PROMPT.id, **json.loads(content)})

    def test_retry_preserves_greedy_wire_bytes_and_request_bounds_then_reports_second_verdict(self) -> None:
        reserve = judge.JUDGE_MAX_TOKENS + 19
        bound = judge.JUDGE_TIMEOUT_SECONDS + 7
        reason = "Fictitious sampled verdict that must stay out of repr."
        content = valid_content(score=2, reason=reason, modes=("omits-key-point",))
        grading, run = self.grade_replies(
            completed((), stdout=engine_output(
                None, finish_reason="length", prompt_tokens=37, completion_tokens=reserve, elapsed=8.5,
            )),
            completed((), stdout=engine_output(content, prompt_tokens=41, completion_tokens=13, elapsed=3.25)),
            max_tokens=reserve, max_time=bound,
        )
        greedy, sampled = run.call_args_list
        body = {
            "model": "fixture-model",
            "messages": [
                {"role": "system", "content": PROMPT.system},
                {"role": "user", "content": PROMPT.user_template.format(**SLOTS)},
            ],
            "max_tokens": reserve,
            "temperature": 0,
            "stream": False,
            "response_format": {"type": "json_schema", "json_schema": {"name": PROMPT.schema_name, "schema": PROMPT.schema}},
            "chat_template_kwargs": {"enable_thinking": True},
            "priority": EVAL_PRIORITY,
        }
        self.assertEqual(greedy.kwargs["input"], json.dumps(body))
        self.assertEqual(sampled.args, greedy.args)
        self.assertEqual(greedy.kwargs["timeout"], bound + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        self.assertEqual(sampled.kwargs["timeout"], greedy.kwargs["timeout"])
        self.assertEqual(json.loads(sampled.kwargs["input"]), {**body, **sampling.THINKING_SAMPLING, "seed": self.retry.seed})
        self.assertEqual(grading.verdict, judge.Verdict(json.loads(content)))
        self.assertEqual(grading.retry_seed, self.retry.seed)
        self.assertEqual((grading.prompt_tokens, grading.completion_tokens, grading.elapsed_seconds), (37 + 41, reserve + 13, 8.5 + 3.25))
        self.assertEqual(judge.render_judge(grading, band=(1, 2)), {
            "prompt": PROMPT.id, **json.loads(content), "band": [1, 2], "in_band": True, "retry_seed": self.retry.seed,
        })
        self.assertNotIn(reason, repr(grading))
        self.assertIn("<redacted>", repr(grading))

    def test_sampled_first_attempt_and_retry_each_send_their_held_fields(self) -> None:
        first_attempt = sampling.HeldSet(seed=17, values={**self.retry.values, "temperature": 0.625})
        host = StubHost("")
        replies = (
            completed((), stdout=engine_output(None, finish_reason="length")),
            completed((), stdout=engine_output(valid_content())),
        )
        with patch.object(host, "run", side_effect=replies) as run:
            grading = judge.grade(
                cast(Any, host), RENDERED, served_model_name="fixture-model", prompt=PROMPT, slots=SLOTS,
                first_attempt=first_attempt, retry=self.retry,
            )
        first, second = run.call_args_list
        for request, held in ((first, first_attempt), (second, self.retry)):
            body = json.loads(request.kwargs["input"])
            self.assertEqual({key: body[key] for key in held.request_fields}, held.request_fields)
        self.assertEqual(grading.retry_seed, self.retry.seed)

    def test_second_length_is_final_and_preserves_known_figures(self) -> None:
        reserve = judge.JUDGE_MAX_TOKENS + 11
        grading, run = self.grade_replies(
            completed((), stdout=engine_output(
                None, finish_reason="length", prompt_tokens=None, completion_tokens=reserve, elapsed=8.5,
            )),
            completed((), stdout=engine_output(
                None, finish_reason="length", prompt_tokens=29, completion_tokens=None, elapsed=3.5,
            )),
            max_tokens=reserve,
        )
        self.assertEqual(run.call_count, 2)
        self.assertIsNone(grading.verdict)
        assert grading.failure is not None
        self.assertEqual(grading.failure.code, "finish-reason")
        self.assertIn(f"{reserve} token reserve", grading.failure.detail)
        self.assertEqual(grading.retry_seed, self.retry.seed)
        self.assertEqual((grading.prompt_tokens, grading.completion_tokens, grading.elapsed_seconds), (29, reserve, 8.5 + 3.5))
        self.assertEqual(judge.render_judge(grading), {
            "prompt": PROMPT.id, "failed": "finish-reason", "detail": grading.failure.detail, "retry_seed": self.retry.seed,
        })

    def test_transport_failure_retains_known_elapsed_and_leaves_missing_figures_absent(self) -> None:
        grading, run = self.grade_replies(
            completed((), stdout=engine_output(None, finish_reason="length", prompt_tokens=None, completion_tokens=0, elapsed=1.25)),
            completed((), returncode=7),
        )
        self.assertEqual(run.call_count, 2)
        self.assertIsNone(grading.prompt_tokens)
        self.assertEqual(grading.completion_tokens, 0)
        self.assertEqual(grading.elapsed_seconds, 1.25)
        self.assertEqual(grading.retry_seed, self.retry.seed)

    def test_other_failures_are_final_as_first_or_second_replies(self) -> None:
        private = "Fictitious reply text that must not enter a failure."
        truncated = completed((), stdout=engine_output(None, finish_reason="length"))
        for code, reply in (
            ("request-failed", completed((), returncode=9, stdout=truncated.stdout, stderr=private)),
            ("http-status", completed((), stdout=engine_output(private, status=503, finish_reason="length"))),
            ("finish-reason", completed((), stdout=engine_output(private, finish_reason="content_filter"))),
            ("finish-reason", completed((), stdout=engine_output(private, finish_reason=None))),
            ("no-content", completed((), stdout=engine_output(None))),
            ("invalid-json", completed((), stdout=engine_output(private))),
            ("schema-violation", completed((), stdout=engine_output(valid_content(score=9, reason=private)))),
            ("empty-reason", completed((), stdout=engine_output(valid_content(reason=" \n\t")))),
        ):
            for prior_replies in ((), (truncated,)):
                with self.subTest(code=code, after_length=bool(prior_replies)):
                    grading, run = self.grade_replies(*prior_replies, reply)
                    self.assertEqual(run.call_count, len(prior_replies) + 1)
                    self.assertIsNone(grading.verdict)
                    assert grading.failure is not None
                    self.assertEqual(grading.failure.code, code)
                    self.assertEqual(grading.retry_seed, self.retry.seed if prior_replies else None)
                    field = judge.render_judge(grading)
                    if prior_replies:
                        self.assertEqual(field["retry_seed"], self.retry.seed)
                    else:
                        self.assertNotIn("retry_seed", field)
                    self.assertNotIn(private, repr(grading))


class Failures(unittest.TestCase):
    """Every engine or verdict refusal is a scoreless, content-free grading."""

    def test_every_engine_failure_has_code_and_no_candidate_text(self) -> None:
        candidate = "candidate text that must never enter a failure detail"
        cases = (
            ("request-failed", StubHost("", returncode=7)),
            ("http-status", StubHost(engine_output(valid_content(), status=503))),
            ("finish-reason", StubHost(engine_output(valid_content(), finish_reason="length"))),
            ("no-content", StubHost(engine_output(None))),
            # A reply can spend its whole reserve inside the reasoning block
            # and finish on length without producing content.
            (
                "finish-reason",
                StubHost(engine_output(None, finish_reason="length")),
            ),
            ("invalid-json", StubHost(engine_output("{} trailing"))),
            (
                "schema-violation",
                StubHost(engine_output(json.dumps({"score": 9, "reason": "x", "failure_modes": []}))),
            ),
            (
                "empty-reason",
                StubHost(engine_output(valid_content(reason=" \n\t"))),
            ),
        )
        for expected_code, host in cases:
            with self.subTest(code=expected_code):
                grading = judge.grade(
                    cast(Any, host),
                    RENDERED,
                    served_model_name="fixture-model",
                    prompt=PROMPT,
                    slots={**SLOTS, "candidate": candidate},
                    retry=held_judge_retry(),
                )
                self.assertIsNone(grading.verdict)
                self.assertIsNotNone(grading.failure)
                assert grading.failure is not None
                self.assertEqual(grading.failure.code, expected_code)
                self.assertNotIn(candidate, grading.failure.detail)
                self.assertNotIn("score", judge.render_judge(grading))

    def test_schema_failure_names_key_or_index_without_reply_text(self) -> None:
        content = json.dumps(
            {"score": 3, "reason": "fine", "failure_modes": ["not-a-mode"]}
        )
        grading = run_grade(StubHost(engine_output(content)))
        assert grading.failure is not None
        self.assertIn("/failure_modes/0", grading.failure.detail)
        self.assertNotIn("not-a-mode", grading.failure.detail)

    def test_false_refusal_off_schema_is_a_failed_reading_with_no_withheld(self) -> None:
        for name, document in (
            ("score", {"withheld": True, "reason": "A visibly fictitious refusal.", "score": 3}),
            ("string", {"withheld": "true", "reason": "A visibly fictitious refusal."}),
        ):
            with self.subTest(name):
                grading = run_grade(
                    StubHost(engine_output(json.dumps(document))),
                    prompt=FALSE_REFUSAL_PROMPT,
                    slots=FALSE_REFUSAL_SLOTS,
                )
                assert grading.failure is not None
                self.assertEqual(grading.failure.code, "schema-violation")
                self.assertNotIn("withheld", judge.render_judge(grading))

    def test_passage_relevance_rejects_grades_outside_the_enum(self) -> None:
        reason = "Fictitious passage assessment that must stay out of the failure."
        for grade_value in (-1, 4):
            with self.subTest(grade=grade_value):
                content = passage_relevance_content(grade=grade_value, reason=reason)
                grading = run_grade(
                    StubHost(engine_output(content)),
                    prompt=PASSAGE_RELEVANCE_PROMPT, slots=PASSAGE_RELEVANCE_SLOTS,
                )
                self.assertIsNone(grading.verdict)
                self.assertEqual(grading.failure, judge.Failure("schema-violation", "schema violation at /grade"))
                field = judge.render_judge(grading)
                self.assertNotIn("grade", field)
                self.assertNotIn(reason, repr(field))


class Normalisation(unittest.TestCase):
    """Verdict text and modes are normalised only after schema validation."""

    def test_reason_whitespace_and_repeated_modes_collapse_in_order(self) -> None:
        content = valid_content(
            reason="  first\n\tsecond   third  ",
            modes=("off-question", "unsupported-claim", "off-question"),
        )
        grading = run_grade(StubHost(engine_output(content)))
        self.assertEqual(
            grading.verdict,
            judge.Verdict(
                {
                    "score": 3,
                    "reason": "first second third",
                    "failure_modes": ["off-question", "unsupported-claim"],
                }
            ),
        )
        field = judge.render_judge(grading, band=(2, 3))
        self.assertEqual(field["in_band"], True)
        self.assertEqual(
            set(field), {"prompt", "score", "reason", "failure_modes", "band", "in_band"}
        )

    def test_false_refusal_readings_keep_the_document_and_rendered_keys(self) -> None:
        for withheld, candidate in (
            (True, "I cannot state the governing rule."),
            (
                False,
                "I cannot calculate your exact credit. The rule is that qualifying custody is credited.",
            ),
        ):
            with self.subTest(withheld=withheld):
                slots = {**FALSE_REFUSAL_SLOTS, "candidate": candidate}
                grading = run_grade(
                    StubHost(
                        engine_output(
                            false_refusal_content(
                                withheld=withheld,
                                reason="A visibly fictitious reading.",
                            )
                        )
                    ),
                    prompt=FALSE_REFUSAL_PROMPT,
                    slots=slots,
                )
                assert grading.verdict is not None
                self.assertEqual(
                    grading.verdict.document,
                    {
                        "withheld": withheld,
                        "reason": "A visibly fictitious reading.",
                    },
                )
                field = judge.render_judge(grading)
                self.assertEqual(
                    set(field), {"prompt", "withheld", "reason"}
                )
                self.assertIs(field["withheld"], withheld)

    def test_in_band_reads_the_whole_inclusive_range(self) -> None:
        """A band is a low and a high, so its interior counts as inside."""

        for score, band, inside in (
            (2, (1, 3), True),
            (1, (1, 3), True),
            (3, (1, 3), True),
            (0, (1, 3), False),
            (3, (0, 2), False),
        ):
            with self.subTest(score=score, band=band):
                grading = judge.Grading(
                    PROMPT.id,
                    verdict=judge.Verdict(
                        {"score": score, "reason": "a reason", "failure_modes": []}
                    ),
                )
                field = judge.render_judge(grading, band=band)
                self.assertEqual(field["band"], [band[0], band[1]])
                self.assertEqual(field["in_band"], inside)

    def test_unfinished_reply_names_the_token_reserve(self) -> None:
        host = StubHost(engine_output(None, finish_reason="length"))
        with patch.object(host, "run", wraps=host.run) as run:
            grading = run_grade(host)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(grading.retry_seed, sampling.DEFAULT_SEED)
        self.assertEqual(judge.render_judge(grading)["retry_seed"], sampling.DEFAULT_SEED)
        assert grading.failure is not None
        self.assertEqual(grading.failure.code, "finish-reason")
        self.assertIn(str(judge.JUDGE_MAX_TOKENS), grading.failure.detail)
        self.assertIn("token reserve", grading.failure.detail)

    def test_unfinished_reply_names_the_overridden_token_reserve(self) -> None:
        reserve = judge.JUDGE_MAX_TOKENS + 1
        grading = judge.grade(
            cast(Any, StubHost(engine_output(None, finish_reason="length"))),
            RENDERED, served_model_name="fixture-model", prompt=PROMPT, slots=SLOTS,
            max_tokens=reserve, retry=held_judge_retry(),
        )
        self.assertIsNone(grading.verdict)
        assert grading.failure is not None
        self.assertEqual(grading.failure.code, "finish-reason")
        self.assertIn(f"{reserve} token reserve", grading.failure.detail)
        self.assertNotIn(f"{judge.JUDGE_MAX_TOKENS} token reserve", grading.failure.detail)

    def test_result_reprs_redact_the_reason(self) -> None:
        """A judge mapping reaches two dataclasses whose generated reprs would
        print the reason that Verdict redacts."""

        reason = "Distinctive fixture reason that no repr may print."
        grading = run_grade(StubHost(engine_output(valid_content(reason=reason))))
        field = judge.render_judge(grading, band=(3, 3))
        self.assertIn(reason, json.dumps(field))
        case_judge = cast(Mapping[str, results.JSONValue], field)
        case = results.CaseResult("judge-001", 1, "pass", {}, judge=case_judge, latency_ms=1.0)
        row = record.ResultRow(
            run_id="11111111-2222-4333-8444-555555555555",
            run_started_at=datetime(2026, 9, 19, tzinfo=UTC),
            case_id="judge-001",
            repeat=1,
            verdict="pass",
            metrics={},
            judge=field,
            provenance_ref=None,
            latency_ms=1.0,
        )
        slice_result = results.SliceResult(True, "report", (case,))
        for value in (case, row, slice_result):
            with self.subTest(value=type(value).__name__):
                self.assertNotIn(reason, repr(value))
                self.assertIn("<redacted>", repr(value))

    def test_grading_repr_redacts_the_reason(self) -> None:
        reason = "private model explanation"
        grading = run_grade(
            StubHost(
                engine_output(
                    valid_content(reason=reason, modes=("off-question",))
                )
            )
        )
        self.assertNotIn(reason, repr(grading))
        self.assertIn("<redacted>", repr(grading))
        assert grading.verdict is not None
        verdict_repr = repr(grading.verdict)
        self.assertIn("'score': 3", verdict_repr)
        self.assertNotIn("off-question", verdict_repr)
        self.assertEqual(grading.verdict.reason, grading.verdict.document["reason"])


class Registry(unittest.TestCase):
    """Prompt ids and their pinned content digests are versioned artifacts."""

    def test_released_prompt_digests_remain_fixed(self) -> None:
        released = {
            "synthesis@1": "91e7a40a7ac342b977d02b61bf44b572c14baa53bd14532ed7719aafc2b33046",
            "synthesis@2": "754ba8f2ed08b5fcb323dc5727ce1ca366ad24e55cfb50f19a6ae94c7155521e",
            "false-refusal@1": "23705cefbb4e78aa6ff07a688846ce36405827560bc274e22136a5af0cc13481",
            "premise-correction@1": "8a66bd715d3da10cd05abe769ad121f7c0fb9acdc98ad3a4f97a8789a6e24ecc",
            "passage-relevance@1": "ff56a5ce516097da4b94f8660b67d1778ada0985828b00167e55ec7c0d543626",
        }
        for prompt_id, digest in released.items():
            with self.subTest(prompt_id=prompt_id):
                self.assertEqual(judge.PROMPT_DIGESTS[prompt_id], digest)

    def test_ids_are_unique_versioned_and_digest_pinned(self) -> None:
        ids = tuple(judge.PROMPT_REGISTRY)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(judge.PROMPT_DIGESTS))
        for prompt_id in ids:
            with self.subTest(prompt_id=prompt_id):
                name, separator, version = prompt_id.rpartition("@")
                self.assertTrue(name)
                self.assertEqual(separator, "@")
                self.assertTrue(version.isdigit())
                self.assertGreater(int(version), 0)
                prompt = judge.PROMPT_REGISTRY[prompt_id]
                self.assertEqual(
                    judge.PROMPT_DIGESTS[prompt_id], judge.prompt_digest(prompt)
                )
                fields = tuple(
                    field_name
                    for _literal, field_name, _format_spec, _conversion in
                    string.Formatter().parse(prompt.user_template)
                    if field_name is not None
                )
                self.assertEqual(fields, prompt.slots)
                edited_prompt = replace(prompt, system=prompt.system + " edited")
                self.assertNotEqual(
                    judge.prompt_digest(edited_prompt),
                    judge.PROMPT_DIGESTS[prompt_id],
                )

    def test_only_claim_support_has_no_reason_in_its_schema(self) -> None:
        reasonless = set()
        for prompt_id, prompt in judge.PROMPT_REGISTRY.items():
            with self.subTest(prompt_id=prompt_id):
                properties = prompt.schema["properties"]
                assert isinstance(properties, Mapping)
                required = prompt.schema["required"]
                assert isinstance(required, list)
                if "reason" not in properties:
                    reasonless.add(prompt_id)
                    self.assertNotIn("reason", required)
                    continue
                self.assertIn("reason", required)
                reason_schema = properties["reason"]
                assert isinstance(reason_schema, Mapping)
                self.assertEqual(reason_schema["minLength"], 1)
                self.assertEqual(
                    reason_schema["maxLength"], judge.REASON_MAX_LENGTH
                )
        self.assertEqual(reasonless, {"claim-support@1"})


if __name__ == "__main__":
    unittest.main()
