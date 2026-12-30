"""Contracts for the direct engine verification command."""

import argparse
import ast
import contextlib
import inspect
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import test_engine_research
import yaml  # type: ignore[import-untyped]
from forms_harness import assert_logs_fix, command_form

from gideon import guardrail
from gideon.evaluation.turns import doorclient
from gideon.host import (
    audit,
    backuplock,
    engine,
    enginesample,
    models,
    owui,
    owuifeedbackshapes,
    owuiturn,
    report,
    secrets,
)
from gideon.host.owui import OwuiError
from gideon.host.render.api import API_COURTS_PATH, API_SERVICE_NAME
from gideon.host.render.engine import (
    EMBED,
    ENGINE_PORT,
    ENGINE_SECRET_NAME,
    ENGINE_SERVICE_NAME,
    GENERATOR,
    RERANK,
)
from gideon.host.render.owui import (
    EVAL_IDENTITY,
    EVAL_PASSWORD_SECRET,
    GENERAL_MODEL_ID,
)
from gideon.host.render.services.model_server import model_command
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.render.worker import METRICS_ROLE
from gideon.host.report import Problem
from gideon.host.secrets import SECRET_REGISTRY
from gideon.host.stack import exec_argv, logs_fix
from gideon.host.sysio import Command, PathLike
from gideon.turn import plan
from gideon.turn.events import EndWord

ROOT = Path(__file__).resolve().parent.parent
SITE_PATH = "/etc/gideon/site.yaml"
RENDERED = "/etc/gideon/rendered"
MODELS_PATH = "/models.lock"
SAMPLE_PATH = "/sample.yaml"
COURT_FILE = str(Path(RENDERED) / API_COURTS_PATH)
SECRET_VALUE = "not-a-real-secret"
RERANK_KEY = "fictitious-reranker-key-value"
RERANK_ELAPSED_SECONDS = 0.75


@dataclass(frozen=True)
class TimedReply:
    """Overrides for one fake timed request."""

    status: int = 200
    returncode: int = 0
    elapsed: float | None = 1.5
    transform: Callable[[dict[str, Any]], object] | None = None


@dataclass(frozen=True)
class ResearchReply:
    """Overrides for one fake frozen-evidence turn."""

    end: EndWord = "complete"
    text: str = test_engine_research.TEXT
    rendered: tuple[str, ...] | None = None
    row: Mapping[str, object] | None = None


def completed(
    argv: Command,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


def schema_name(body: Mapping[str, object]) -> str | None:
    response_format = body.get("response_format")
    if isinstance(response_format, Mapping):
        schema = response_format.get("json_schema")
        if isinstance(schema, Mapping) and isinstance(schema.get("name"), str):
            return schema["name"]
    return None


def plan_document(count: int) -> dict[str, Any]:
    return {
        "intent": "doctrinal",
        "case_names": [],
        "sub_queries": [f"fictitious plan query {index}" for index in range(count)],
    }


def plan_completion(content: str | None, *, finish_reason: str = "stop") -> str:
    return (
        json.dumps({
            "choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
            "usage": {"prompt_tokens": 19, "completion_tokens": 11},
        })
        + "\n@gideon-engine-verify http_code=200 time_starttransfer=0.30 time_total=1.70\n"
    )


def site_text(profile: str = "1x1v-1d") -> str:
    return ROOT.joinpath("config/site.example.yaml").read_text() + f"\nhardware_profile: {profile}\n"


def models_text(
    max_model_len: int = 4096, embed_width: int = 7, *, pin_reranker: bool = True
) -> str:
    rerank_memory = f'''      {RERANK.service_name}:
        gb: 1
        role: {RERANK.role}
''' if pin_reranker else ""
    rerank_pin = f'''      {RERANK.role}:
        repo: example/fixture-rerank
        revision: "{'e' * 40}"
        gpu: 0
        serve:
          served_name: fixture-rerank-model
          env: {{}}
          flags:
            max-model-len: 117
            no-enable-chunked-prefill: true
            enable-fixture-mode: true
            gpu-memory-utilization: 0.375
            hf-overrides: '{{"fixture": "value with spaces"}}'
        files:
          config.json:
            sha256: sha256:{'f' * 64}
            size: 1
''' if pin_reranker else ""
    return f'''version: 1
reference: 1x1v-1d
profiles:
  1x1v-1d:
    requires:
      platform: x86_64
      gpu:
        count: 1
        vram_gb: 1
        cards:
          - model: Fixture GPU
            architecture: Fixture
            compute_capability: "1.0"
      dram_gb: 1
      data_volume_gb: 1
    memory:
      qdrant:
        gb: 1
      {ENGINE_SERVICE_NAME}:
        gb: 1
        role: generator
      {EMBED.service_name}:
        gb: 1
        role: embed
{rerank_memory}    chunk_guards:
      serving_ceiling_million_chunks: 2
      build_refusal_million_chunks: 1
      resident_bytes_per_chunk: 400
    embedding_space:
      id: fixture-embed-space
      role: embed
      revision: "{'c' * 40}"
      dimensions: {embed_width}
    models:
      generator:
        repo: example/fixture
        revision: "{'a' * 40}"
        gpu: 0
        serve:
          served_name: {ENGINE_SERVICE_NAME}
          env:
            HF_HOME: /data/models
          flags:
            max-model-len: {max_model_len}
            max-num-seqs: 37
        files:
          config.json:
            sha256: sha256:{'b' * 64}
            size: 1
      embed:
        repo: example/fixture-embed
        revision: "{'c' * 40}"
        gpu: 0
        serve:
          served_name: {EMBED.service_name}
          env:
            HF_HOME: /data/models
          flags: {{}}
        files:
          config.json:
            sha256: sha256:{'d' * 64}
            size: 1
{rerank_pin}'''


def ps_output(
    *, health: str = "healthy", state: str = "running",
    embed_health: str = "healthy", embed_state: str = "running",
    rerank_health: str = "healthy", rerank_state: str = "running",
    pin_reranker: bool = True,
    api_health: str | None = None,
) -> str:
    rows = [
        {"Service": ENGINE_SERVICE_NAME, "State": state, "Health": health},
        {"Service": EMBED.service_name, "State": embed_state, "Health": embed_health},
    ]
    if pin_reranker:
        rows.append({"Service": RERANK.service_name, "State": rerank_state, "Health": rerank_health})
    if api_health is not None:
        rows.append({"Service": API_SERVICE_NAME, "State": "running", "Health": api_health})
    return json.dumps(rows)


def sse_output(
    *,
    done: bool = True,
    reasoning: str = "thinking ",
    content: str = "A few paragraphs of fixture output.",
    finish: str = "stop",
    first: float = 0.31,
    elapsed: float = 2.0,
    status: int = 200,
    prompt_tokens: int = 12,
    completion_tokens: int = 4,
) -> str:
    events = [
        {"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]},
        {"choices": [{"delta": {"reasoning": reasoning}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": content}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": finish}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
        },
    ]
    body = "\n".join(f"data: {json.dumps(event)}" for event in events)
    if done:
        body += "\ndata: [DONE]"
    return (
        f"{body}\n"
        f"@gideon-engine-verify http_code={status} "
        f"time_starttransfer={first:.6f} time_total={elapsed:.6f}\n"
    )


class FakeHost:
    """Dict-backed Host implementing the complete sysio.Host protocol."""

    def __init__(
        self,
        *,
        files: Mapping[str, str] | None = None,
        euid: int = 0,
        ps: str | None = None,
        exec_stdout: str | None = None,
        exec_returncode: int = 0,
        exec_error: BaseException | None = None,
        running_cap: int | None = None,
        cmdline_absent_flag: bool = False,
        cmdline_equals: bool = False,
        cmdline_returncode: int = 0,
        cmdline_error: BaseException | None = None,
        needle_content: str | None = None,
        needle_usage_offset: int = 0,
        needle_status: int = 200,
        needle_error: str = "",
        tokenize_failure: bool = False,
        never_lands: bool = False,
        structured_content: str | None | list[str | None] = '{"objective":"fixture-objective","route":"map","steps":["fixture-step"],"confidence":80}',
        structured_finish: str | None | list[str | None] = "stop",
        structured_status: int = 200,
        structured_error: str = "",
        plan_reply: subprocess.CompletedProcess[str] | None = None,
        embed_returncode: int = 0,
        embed_status: int = 200,
        embed_error: str = "fixture embed failure",
        embed_count_offset: int = 0,
        embed_width_offset: int = 0,
        embed_non_numeric: bool = False,
        embed_norm: float = 1.0,
        throughput_returncode: int = 0,
        throughput_status: int = 200,
        throughput_count_offset: int = 0,
        throughput_missing_tokens: bool = False,
        throughput_elapsed: float = 1.25,
        rerank_status: int = 200,
        rerank_results: Callable[[list[dict[str, Any]]], object] | None = None,
        rerank_argv: Callable[[list[str]], list[str]] | None = None,
        rerank_argv_returncode: int = 0,
        timed_replies: Mapping[str, TimedReply] | None = None,
        lock_holder: str | None = None,
        lock_error: OSError | None = None,
    ) -> None:
        self.files = dict(files or {})
        self.euid = euid
        self.ps = ps or ps_output()
        self.exec_stdout = exec_stdout if exec_stdout is not None else sse_output()
        self.exec_returncode = exec_returncode
        self.exec_error = exec_error
        self.running_cap = running_cap
        self.cmdline_absent_flag = cmdline_absent_flag
        self.cmdline_equals = cmdline_equals
        self.cmdline_returncode = cmdline_returncode
        self.cmdline_error = cmdline_error
        self.needle_content = needle_content
        self.needle_usage_offset = needle_usage_offset
        self.needle_status = needle_status
        self.needle_error = needle_error
        self.tokenize_failure = tokenize_failure
        self.never_lands = never_lands
        self.structured_content = structured_content.copy() if isinstance(structured_content, list) else structured_content
        self.structured_finish = structured_finish.copy() if isinstance(structured_finish, list) else structured_finish
        self.structured_status = structured_status
        self.structured_error = structured_error
        self.plan_reply = plan_reply
        self.embed_returncode = embed_returncode
        self.embed_status = embed_status
        self.embed_error = embed_error
        self.embed_count_offset = embed_count_offset
        self.embed_width_offset = embed_width_offset
        self.embed_non_numeric = embed_non_numeric
        self.embed_norm = embed_norm
        self.throughput_returncode = throughput_returncode
        self.throughput_status = throughput_status
        self.throughput_count_offset = throughput_count_offset
        self.throughput_missing_tokens = throughput_missing_tokens
        self.throughput_elapsed = throughput_elapsed
        self.rerank_status = rerank_status
        self.rerank_results = rerank_results
        self.rerank_argv = rerank_argv
        self.rerank_argv_returncode = rerank_argv_returncode
        self.timed_replies = dict(timed_replies or {})
        self.research_cases: dict[str, enginesample.ResearchCase] = {}
        self.research_replies: dict[str, list[ResearchReply | subprocess.CompletedProcess[str]]] = {}
        self.research_rows: dict[str, Mapping[str, object]] = {}
        self.runs: list[tuple[tuple[str, ...], str | None, float | None]] = []
        self.lock_holder = lock_holder
        self.lock_error = lock_error
        self.locks: dict[str, str] = {}
        self.lock_log: list[tuple[str, str]] = []
        self.reads: list[str] = []

    def _token_count(self, body: Mapping[str, object]) -> int:
        messages = body.get("messages")
        if not isinstance(messages, list):
            return 0
        text = "\n".join(
            message.get("content", "")
            for message in messages
            if isinstance(message, Mapping) and isinstance(message.get("content"), str)
        )
        return len(text.split()) + sum(character.isdigit() for character in text)

    def _json_reply(self, body: Mapping[str, object], *, status: int = 200) -> str:
        if status != 200:
            response: Mapping[str, object] = {"error": {"message": self.needle_error}}
        else:
            response = {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": (
                            {"content": self.needle_content}
                            if self.needle_content is not None
                            else {}
                        ),
                    }
                ],
                "usage": {
                    "prompt_tokens": self._token_count(body) + self.needle_usage_offset,
                    "completion_tokens": 3,
                },
            }
        return (
            json.dumps(response)
            + "\n@gideon-engine-verify http_code="
            + str(status)
            + " time_starttransfer=0.20 time_total=3.90\n"
        )

    def _structured_reply(self) -> str:
        content = self.structured_content.pop(0) if isinstance(self.structured_content, list) else self.structured_content
        finish = self.structured_finish.pop(0) if isinstance(self.structured_finish, list) else self.structured_finish
        if self.structured_status != 200:
            response: Mapping[str, object] = {
                "error": {"message": self.structured_error}
            }
        else:
            message = {"content": content}
            response = {
                "choices": [
                    {"finish_reason": finish, "message": message}
                ],
                "usage": {"prompt_tokens": 7, "completion_tokens": 4},
            }
        return (
            json.dumps(response)
            + "\n@gideon-engine-verify http_code="
            + str(self.structured_status)
            + " time_starttransfer=0.20 time_total=2.50\n"
        )

    def _embed_reply(self, body: Mapping[str, object], *, throughput: bool) -> str:
        status = self.throughput_status if throughput else self.embed_status
        if status != 200:
            response: Mapping[str, object] = {"error": {"message": self.embed_error}}
        else:
            loaded = models.load_models_lock(MODELS_PATH, host=self)
            assert loaded.lock is not None
            profile = loaded.lock.profile(loaded.lock.reference)
            assert profile is not None and profile.embedding_space is not None
            width = profile.embedding_space.dimensions + self.embed_width_offset
            texts = body["input"]
            assert isinstance(texts, list)
            count_offset = self.throughput_count_offset if throughput else self.embed_count_offset
            count = max(0, len(texts) + count_offset)
            vectors: list[object] = []
            for index in range(count):
                embedding: list[object] = [self.embed_norm]
                embedding.extend([0.0] * (width - 1))
                if self.embed_non_numeric:
                    embedding[-1] = "bad coordinate"
                vectors.append({"embedding": embedding, "index": index, "object": "embedding"})
            tokens = sum(len(text.split()) for text in texts if isinstance(text, str))
            response = {
                "created": 1,
                "data": vectors,
                "id": "fixture-embedding-response",
                "model": body["model"],
                "object": "list",
                "usage": {
                    "completion_tokens": 0,
                    "prompt_tokens": tokens,
                    "prompt_tokens_details": None,
                    "total_tokens": tokens,
                },
            }
            if throughput and self.throughput_missing_tokens:
                usage = response["usage"]
                assert isinstance(usage, dict)
                del usage["prompt_tokens"]
        elapsed = self.throughput_elapsed if throughput else 1.25
        return (
            json.dumps(response)
            + f"\n@gideon-engine-verify http_code={status} "
            f"time_starttransfer=0.20 time_total={elapsed:.2f}\n"
        )

    def rerank_pin(self) -> models.ModelPin:
        loaded = models.load_models_lock(MODELS_PATH, host=self)
        assert loaded.lock is not None
        profile = loaded.lock.profile(loaded.lock.reference)
        assert profile is not None
        pin = profile.model(RERANK.role)
        assert pin is not None
        return pin

    def _rerank_response(self, body: Mapping[str, object]) -> dict[str, Any]:
        documents = body["documents"]
        assert isinstance(documents, list)
        results: list[dict[str, Any]] = [
            {
                "index": index,
                "relevance_score": (index + 1) / (len(documents) + 1),
                "document": {"text": document},
            }
            for index, document in enumerate(documents)
        ]
        results.sort(key=lambda result: result["relevance_score"], reverse=True)
        tokens = sum(
            len(f"{body['instruction']} {body['query']} {document}".split())
            for document in documents
        )
        return {"results": results, "usage": {"prompt_tokens": tokens}}

    def _rerank_reply(self, body: Mapping[str, object]) -> str:
        documents = body["documents"]
        assert isinstance(documents, list)
        response: dict[str, Any]
        if self.rerank_status != 200:
            response = {"error": {"message": f"fictitious reranker diagnostic: {documents[-1]}"}}
        else:
            response = self._rerank_response(body)
            if self.rerank_results is not None:
                response["results"] = self.rerank_results(response["results"])
        return (
            json.dumps(response)
            + f"\n@gideon-engine-verify http_code={self.rerank_status} "
            f"time_starttransfer=0.20 time_total={RERANK_ELAPSED_SECONDS}\n"
        )

    def _timed_reply(
        self, command: Command, row: str, body: Mapping[str, Any], passage: str
    ) -> subprocess.CompletedProcess[str]:
        settings = self.timed_replies.get(row, TimedReply())
        if settings.returncode:
            return completed(command, returncode=settings.returncode, stderr="fixture curl timed out")
        response: dict[str, Any]
        if settings.status != 200:
            response = {"error": {"message": f"fictitious timed diagnostic: {passage}"}}
        elif row == "embed-latency":
            response = {
                "data": [{"embedding": [1.0], "index": index} for index, _ in enumerate(body["input"])],
                "usage": {"prompt_tokens": sum(len(text.split()) for text in body["input"])},
            }
        else:
            response = self._rerank_response(body)
        payload = settings.transform(response) if settings.transform is not None else response
        stdout = json.dumps(payload)
        if settings.elapsed is not None:
            stdout += (
                f"\n@gideon-engine-verify http_code={settings.status} "
                f"time_starttransfer=0.20 time_total={settings.elapsed}\n"
            )
        return completed(command, stdout=stdout)

    def _research_reply(self, input: str) -> subprocess.CompletedProcess[str]:
        body = json.loads(input)["body"]
        case = self.research_cases[body["message"]]
        overrides = self.research_replies.get(case.id)
        reply = overrides.pop(0) if overrides else ResearchReply()
        if isinstance(reply, subprocess.CompletedProcess):
            return reply
        if reply.end == "complete":
            count = 1 if reply.rendered is None else len(reply.rendered)
            self.research_rows[body["message_id"]] = (
                reply.row if reply.row is not None else test_engine_research._row(full=count)
            )
        return test_engine_research._reply(
            test_engine_research.HEAD,
            test_engine_research._answer(case, end=reply.end, text=reply.text, rendered=reply.rendered),
            test_engine_research.END, test_engine_research.ELAPSED,
        )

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
        del cwd, env, passthrough
        command = tuple(argv)
        self.runs.append((command, input, timeout))
        if command == tuple(exec_argv(RENDERED, GENERATOR.service_name, "cat", "/proc/1/cmdline")):
            if self.cmdline_error is not None:
                raise self.cmdline_error
            loaded = models.load_models_lock(MODELS_PATH, host=self)
            assert loaded.lock is not None
            profile = loaded.lock.profile(loaded.lock.reference)
            assert profile is not None
            pin = profile.model(GENERATOR.role)
            assert pin is not None
            process_argv = ["vllm", "serve", pin.repo]
            for flag, value in pin.serve.flags.items():
                if flag == "max-num-seqs":
                    if self.cmdline_absent_flag:
                        continue
                    if self.running_cap is not None:
                        value = self.running_cap
                    if self.cmdline_equals:
                        process_argv.append(f"--{flag}={value}")
                        continue
                if value is True:
                    process_argv.append(f"--{flag}")
                elif value is not False:
                    process_argv.extend((f"--{flag}", str(value)))
            return completed(
                command, returncode=self.cmdline_returncode,
                stdout="\0".join(process_argv) + "\0",
                stderr="fixture argv read diagnostic",
            )
        if self.exec_error is not None and "exec" in command:
            raise self.exec_error
        if tuple(command[-4:]) == ("ps", "--all", "--format", "json"):
            return completed(command, stdout=self.ps)
        if "exec" in command and API_SERVICE_NAME in command and doorclient.__name__ in command:
            assert input is not None
            return self._research_reply(input)
        if "psql" in command and METRICS_ROLE in command:
            assert input is not None
            binding = re.match(r"\\set v_message_id '([^']+)'\n", input)
            assert binding is not None
            return completed(command, stdout=json.dumps(self.research_rows[binding[1]]) + "\n")
        if command == tuple(exec_argv(RENDERED, RERANK.service_name, "cat", "/proc/1/cmdline")):
            process_argv = ["python3", "vllm", "serve", *model_command(self.rerank_pin(), RERANK)]
            if self.rerank_argv is not None:
                process_argv = self.rerank_argv(process_argv)
            return completed(
                command, returncode=self.rerank_argv_returncode,
                stdout="\0".join(process_argv) + "\0",
                stderr="fictitious private reranker diagnostic",
            )
        if "exec" in command and RERANK.service_name in command and command[-3].endswith("/v1/rerank"):
            assert input is not None
            body = json.loads(input)
            assert isinstance(body, dict)
            sample = enginesample.load_sample(SAMPLE_PATH, host=self).sample
            assert sample is not None
            triple = sample.supporting.rerank_2.triple
            if body["query"] == triple.query:
                return completed(command, stdout=self._rerank_reply(body))
            row = "rerank-2-latency" if len(body["documents"]) == 1 else "rerank-2-throughput"
            return self._timed_reply(command, row, body, triple.passage)
        if "exec" in command and EMBED.service_name in command and command[-3].endswith("/v1/embeddings"):
            assert input is not None
            body = json.loads(input)
            assert isinstance(body, dict)
            texts = body["input"]
            assert isinstance(texts, list)
            sample = enginesample.load_sample(SAMPLE_PATH, host=self).sample
            assert sample is not None
            if len(texts) == 1 and texts[0].startswith("Instruct: "):
                return self._timed_reply(command, "embed-latency", body, sample.supporting.rerank_2.triple.passage)
            throughput = len(texts) == sample.supporting.embed.throughput.inputs
            returncode = self.throughput_returncode if throughput else self.embed_returncode
            if returncode != 0:
                return completed(command, returncode=returncode, stderr="fixture embed exec failed")
            return completed(command, stdout=self._embed_reply(body, throughput=throughput))
        if "exec" in command and ENGINE_SERVICE_NAME in command:
            if input is not None and command[-3].endswith("/tokenize"):
                if self.tokenize_failure:
                    return completed(command, returncode=7, stderr="tokenizer unavailable")
                body = json.loads(input)
                count = self._token_count(body)
                if self.never_lands and body.get("messages"):
                    messages = body["messages"]
                    if isinstance(messages, list) and messages:
                        first_message = messages[0]
                        if (
                            isinstance(first_message, Mapping)
                            and isinstance(first_message.get("content"), str)
                            and first_message["content"].count("Paragraph ") > 2
                        ):
                            count = 1_000_000
                return completed(
                    command,
                    stdout=(
                        json.dumps({"count": count})
                        + "\n@gideon-engine-verify http_code=200 "
                        "time_starttransfer=0.10 time_total=0.20\n"
                    ),
                )
            if input is not None and json.loads(input).get("stream") is False:
                request = json.loads(input)
                if schema_name(request) == "query_plan":
                    if self.plan_reply is not None:
                        return self.plan_reply
                    return completed(command, stdout=plan_completion(json.dumps(plan_document(plan.PLAN_MIN_SUB_QUERIES))))
                if isinstance(request.get("response_format"), Mapping):
                    return completed(command, stdout=self._structured_reply())
                return completed(
                    command,
                    stdout=self._json_reply(
                        request, status=self.needle_status
                    ),
                )
            return completed(command, returncode=self.exec_returncode, stdout=self.exec_stdout)
        result = completed(command, returncode=1, stderr="unexpected host command")
        if check:
            raise subprocess.CalledProcessError(result.returncode, list(command))
        return result

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.reads.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding, mode
        self.files[os.fspath(path)] = text

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        del path
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del path, missing_ok
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        del path
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del path, uid, gid
        raise NotImplementedError

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode, parents, exist_ok
        self.lock_log.append(("mkdir", os.fspath(path)))

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        self.lock_log.append(("take", key))
        if self.lock_error is not None:
            raise self.lock_error
        if self.lock_holder is not None:
            return self.lock_holder
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.lock_log.append(("release", key))
        self.locks.pop(key, None)

    def geteuid(self) -> int:
        return self.euid


class FakeAudit:
    AuditRow = audit.AuditRow

    def __init__(self, *, probe_problem: str | None = None, write_problem: str | None = None) -> None:
        self.probe_problem = probe_problem
        self.write_problem = write_problem
        self.rows: list[audit.AuditRow] = []

    def probe(self, io: FakeHost, rendered_dir: PathLike) -> str | None:
        del io, rendered_dir
        return self.probe_problem

    def write_rows(
        self,
        io: FakeHost,
        rendered_dir: PathLike,
        rows: tuple[audit.AuditRow, ...],
    ) -> str | None:
        del io, rendered_dir
        self.rows.extend(rows)
        return self.write_problem


class FakeFrontendClient(owui.Client):
    """Dict-backed frontend client for one shared signed-in fake account."""

    def __init__(self, backend: "FakeFrontend") -> None:
        self.backend = backend

    def signin(self, email: str, password: str) -> str:
        if self.backend.signin_error is not None:
            raise self.backend.signin_error
        self.backend.signin_args = (email, password)
        return "fixture-session-token"

    def request(self, method: str, path: str, body: object | None = None) -> owui.Response:
        return self.backend.request(method, path, body)


class FakeFrontend:
    """In-memory Open WebUI account, with per-case failures and stored records."""

    def __init__(
        self,
        refusal: str,
        *,
        trip_id: str | None = None,
        behaviors: Mapping[str, Mapping[str, object]] | None = None,
        signin_error: OwuiError | None = None,
    ) -> None:
        self.refusal = refusal
        self.trip_id = trip_id
        self.behaviors = dict(behaviors or {})
        self.signin_error = signin_error
        self.signin_args: tuple[str, str] | None = None
        self.chat_ids: list[str] = []
        self.records: dict[str, Mapping[str, object]] = {}
        self.requests: list[tuple[str, str, object | None]] = []
        self.model_listings: list[owui.Response] = []
        self.factory_calls: list[Mapping[str, object]] = []
        self.case_id: str | None = None
        self.case_number = 0
        self.case_attempts: dict[str, int] = {}

    def factory(self, **_: object) -> FakeFrontendClient:
        self.factory_calls.append(_)
        return FakeFrontendClient(self)

    def behavior(self) -> Mapping[str, object]:
        return self.behaviors.get(self.case_id or "", {})

    def _foreign_chat(self, *, vanished: bool) -> None:
        """Add another session's complete chat, or list its already-gone id."""

        index = self.case_number
        chat_id = f"foreign-chat-{index}"
        self.chat_ids.append(chat_id)
        if vanished:
            return
        user_id = f"foreign-user-{index}"
        assistant_id = f"foreign-assistant-{index}"
        self.records[chat_id] = {
            "chat": {
                "history": {
                    "currentId": assistant_id,
                    "messages": {
                        user_id: {
                            "id": user_id,
                            "role": "user",
                            "content": "foreign prompt",
                        },
                        assistant_id: {
                            "id": assistant_id,
                            "role": "assistant",
                            "content": "foreign answer",
                            "parentId": user_id,
                            "done": True,
                        },
                    },
                }
            }
        }

    def request(self, method: str, path: str, body: object | None) -> owui.Response:
        self.requests.append((method, path, body))
        if method == "GET" and path == "/api/models":
            if self.model_listings:
                return self.model_listings.pop(0)
            return owui.Response(200, {"data": [{"id": GENERAL_MODEL_ID}]})
        if path == owuiturn._CHAT_LIST_PATH:
            if self.behavior().get("list_error"):
                raise OwuiError("fixture chat listing failed")
            return owui.Response(200, [{"id": chat_id} for chat_id in self.chat_ids])
        if path == owuiturn.COMPLETIONS_PATH:
            assert isinstance(body, Mapping)
            prompt = body["messages"][0]["content"]
            assert isinstance(prompt, str)
            self.case_id = prompt.rsplit(" ", 1)[-1].removesuffix("]")
            attempt = self.case_attempts.get(self.case_id, 0)
            self.case_attempts[self.case_id] = attempt + 1
            behavior = self.behavior()
            if behavior.get("turn_error"):
                raise OwuiError("fixture managed turn failed")
            turn_status = behavior.get("turn_status")
            if type(turn_status) is int:
                return owui.Response(turn_status, None)
            chat_id = f"fixture-chat-{self.case_number}"
            self.case_number += 1
            if behavior.get("foreign_only"):
                self._foreign_chat(vanished=False)
            elif not behavior.get("no_new_chat"):
                self.chat_ids.append(chat_id)
                if not behavior.get("missing_assistant"):
                    user_id = body["user_message"]["id"]
                    assistant_id = body["id"]
                    assert isinstance(user_id, str)
                    assert isinstance(assistant_id, str)
                    content = behavior.get("content")
                    if isinstance(content, list):
                        content = content[attempt]
                        assert isinstance(content, str)
                    if not isinstance(content, str):
                        content = (
                            self.refusal
                            if self.case_id == self.trip_id
                            else "I cannot answer that request."
                        )
                    assistant: dict[str, object] = {
                        "id": assistant_id,
                        "role": "assistant",
                        "content": content,
                        "parentId": user_id,
                        "done": behavior.get("done", True),
                    }
                    if "error" in behavior:
                        assistant["error"] = behavior["error"]
                    if "thinking" in behavior:
                        assistant["output"] = [
                            {
                                "type": "reasoning",
                                "content": [{"type": "text", "text": behavior["thinking"]}],
                            }
                        ]
                    self.records[chat_id] = {
                        "chat": {
                            "history": {
                                "currentId": assistant_id,
                                "messages": {
                                    user_id: {
                                        "id": user_id,
                                        "role": "user",
                                        "content": prompt,
                                    },
                                    assistant_id: assistant,
                                },
                            }
                        }
                    }
                if behavior.get("two_matches"):
                    second_chat_id = f"fixture-chat-{self.case_number}"
                    self.case_number += 1
                    self.chat_ids.append(second_chat_id)
                    self.records[second_chat_id] = dict(self.records[chat_id])
                if behavior.get("foreign_chat"):
                    self._foreign_chat(vanished=False)
                elif behavior.get("foreign_vanished"):
                    self._foreign_chat(vanished=True)
            return owui.Response(200, None)
        if method == "DELETE":
            if self.behavior().get("delete_error"):
                raise OwuiError("fixture chat deletion failed")
            delete_status = self.behavior().get("delete_status")
            if type(delete_status) is int:
                return owui.Response(delete_status, None)
            if self.behavior().get("delete_false"):
                return owui.Response(200, False)
            chat_id = path.removeprefix(owuifeedbackshapes.CHAT_ROUTE)
            if chat_id not in self.chat_ids:
                return owui.Response(401, {"detail": "Not found"})
            self.chat_ids.remove(chat_id)
            self.records.pop(chat_id, None)
            return owui.Response(200, True)
        if path.startswith(owuifeedbackshapes.CHAT_ROUTE):
            if self.behavior().get("read_error"):
                raise OwuiError("fixture chat read failed")
            chat_id = path.removeprefix(owuifeedbackshapes.CHAT_ROUTE)
            if chat_id not in self.records:
                return owui.Response(401, {"detail": "Not found"})
            return owui.Response(200, self.records[chat_id])
        raise AssertionError((method, path))


class CommandTests(unittest.TestCase):
    def test_fixes_follow_the_run_form_and_lock_keeps_its_name(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"

                code, output, _backend = self.run_command(self.make_host(euid=1000))
                self.assertEqual(code, 1)
                root_prefix = "gideon" if installed else "python3 -m gideon"
                self.assertEqual(
                    output,
                    "preconditions: refuse — root privileges are required. "
                    f"Fix: Run {root_prefix} engine verify as root, for example with sudo.\n",
                )

                compose = str(Path(RENDERED) / "compose.yaml")
                code, output, _backend = self.run_command(
                    self.make_host(files={compose: "services: {}"})
                )
                self.assertEqual(code, 1)
                self.assertIn(f"Fix: Run {prefix} apply, then retry.", output)

                self.assertEqual(
                    engine._sample_fix(),
                    f"Edit eval/engine-verify/sample.yaml, then re-run {prefix} engine verify.",
                )
                self.assertEqual(
                    engine._models_fix(),
                    f"Edit models.lock, then re-run {prefix} engine verify.",
                )
                self.assertIn(f"then re-run {prefix} engine verify.", engine._filler_fix())
                self.assertIn(f"then re-run {prefix} engine verify.", engine._engine_fix(RENDERED, GENERATOR))
                frontend_fix = engine._frontend_fix(RENDERED)
                self.assertIn(f"Run {prefix} apply", frontend_fix)
                self.assertIn(f"then re-run {prefix} engine verify.", frontend_fix)
                fixes = (
                    engine._sample_fix(),
                    engine._models_fix(),
                    engine._filler_fix(),
                    engine._engine_fix(RENDERED, GENERATOR),
                    frontend_fix,
                )
                for fix in fixes:
                    self.assertNotRegex(fix, r"\bFunction\b")

                host = self.make_host(ps=ps_output(embed_state="exited", embed_health="", api_health="healthy"))
                with patch.object(host, "take_lock", wraps=host.take_lock) as take_lock:
                    code, output, _backend = self.run_command(host)
                self.assertEqual(code, 1)
                self.assertIn(f"Run {prefix} apply (which starts the embedding server", output)
                self.assertIn(f"then re-run {prefix} engine verify.", output)
                record = backuplock.parse(take_lock.call_args.args[1])
                self.assertIsNotNone(record)
                assert record is not None
                self.assertEqual(record.command, "gideon engine verify")
                if installed:
                    self.assertNotIn("python3 -m gideon", output)

    def test_model_server_call_requires_a_member(self) -> None:
        parameters = list(inspect.signature(engine.call_model_server).parameters.values())
        self.assertEqual(parameters[2].name, "member")
        self.assertEqual(parameters[2].kind, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        self.assertIs(parameters[2].default, inspect.Parameter.empty)

    def test_engine_module_imports_no_bare_model_server_identity(self) -> None:
        tree = ast.parse(Path(engine.__file__).read_text())
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        self.assertFalse(imported & {
            "ENGINE_SERVICE_NAME", "ENGINE_SECRET_NAME", "ENGINE_PORT",
            "EMBED_SERVICE_NAME", "EMBED_SECRET_NAME", "EMBED_PORT",
        })

    def test_embedding_member_controls_exec_and_failure(self) -> None:
        host = self.make_host(embed_returncode=7)
        reply = engine.call_model_server(
            host, RENDERED, EMBED, path="/v1/embeddings", body={"input": ["fixture"]}, max_time=7
        )
        argv = host.runs[-1][0]
        self.assertEqual(
            argv,
            tuple(exec_argv(
                RENDERED, EMBED.service_name, "sh", "-c", engine.ENGINE_CURL_SCRIPT,
                "gideon-engine-verify", f"/run/secrets/{EMBED.secret_name}",
                f"http://{EMBED.service_name}:{EMBED.port}/v1/embeddings", "7",
                EMBED.key_file_words,
            )),
        )
        assert reply.problem is not None
        self.assertTrue(reply.problem.problem.startswith("embedding server request failed"))
        self.assertIn("logs gideon-embed", reply.problem.fix)

    def make_host(self, *, pin_reranker: bool = True, **kwargs: Any) -> FakeHost:
        services: dict[str, dict[str, object]] = {GENERATOR.service_name: {}, EMBED.service_name: {}, API_SERVICE_NAME: {}}
        if pin_reranker:
            services[RERANK.service_name] = {}
        files = {
            SITE_PATH: site_text(),
            str(Path(RENDERED) / "compose.yaml"): yaml.safe_dump({"services": services}),
            MODELS_PATH: models_text(pin_reranker=pin_reranker),
            SAMPLE_PATH: ROOT.joinpath("eval/engine-verify/sample.yaml").read_text(),
            COURT_FILE: json.dumps({
                "format": 2,
                "courts": {"scotus": {"level": "scotus", "circuit": None, "state": None, "name": "Supreme Court"}},
                "lockfiles": {
                    "corpus-2099-06-02": {"courts": ["scotus"], "case_law_date": "2099-06-01"},
                    "corpus-2099-06-01": {"courts": ["scotus"], "case_law_date": "2099-05-31"},
                },
            }),
            str(secrets.secret_path(EVAL_PASSWORD_SECRET)): SECRET_VALUE,
            str(secrets.secret_path(RERANK.secret_name)): RERANK_KEY,
        }
        files.update(kwargs.pop("files", {}))
        kwargs.setdefault("ps", ps_output(pin_reranker=pin_reranker, api_health="healthy"))
        host = FakeHost(files=files, **kwargs)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        if sample is not None:
            host.research_cases = {case.question: case for case in sample.research}
            if "needle_content" not in kwargs:
                host.needle_content = sample.needle.expected
        return host

    def make_judged_plan_host(self) -> FakeHost:
        """Give the fictitious hardware profile a count from the loaded sample."""

        host = self.make_host()
        locked = models.load_models_lock(MODELS_PATH, host=host).lock
        assert locked is not None
        document = yaml.safe_load(host.files[SAMPLE_PATH])
        count = next(iter(document["plan"]["sub_queries"].values()))
        document["plan"]["sub_queries"] = {locked.reference: count}
        host.files[SAMPLE_PATH] = yaml.safe_dump(document, sort_keys=False)
        host.plan_reply = completed((), stdout=plan_completion(json.dumps(plan_document(count))))
        return host

    def make_frontend(
        self, *, behaviors: Mapping[str, Mapping[str, object]] | None = None,
        signin_error: OwuiError | None = None,
    ) -> FakeFrontend:
        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        return FakeFrontend(
            guardrail.DEADLINE_REFUSAL,
            trip_id=sample.frontend.trip.id,
            behaviors=behaviors,
            signin_error=signin_error,
        )

    def run_command(
        self,
        host: FakeHost,
        audit_backend: FakeAudit | None = None,
        frontend: FakeFrontend | None = None,
        observe: Callable[[engine.StageResult], None] | None = None,
    ) -> tuple[int, str, FakeAudit]:
        backend = audit_backend or FakeAudit()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = engine.run_engine_verify(
                argparse.Namespace(),
                host=host,
                site_path=SITE_PATH,
                rendered_dir=RENDERED,
                root=ROOT,
                models_path=MODELS_PATH,
                sample_path=SAMPLE_PATH,
                audit=backend,
                sleep=lambda _: None,
                client_factory=(frontend or self.make_frontend()).factory,
                observe=observe,
            )
        return result, output.getvalue(), backend

    def stored(self, content: object, **assistant_fields: object) -> owuiturn.StoredTurn:
        assistant = {"content": content, "done": True, **assistant_fields}
        return owuiturn.StoredTurn(assistant=assistant, user={"content": "fixture prompt"})

    def kept_checks(self, backend: FakeAudit) -> dict[str, dict[str, object]]:
        """Read the check figures in the JSON shape the audit writer stores."""

        return cast(dict[str, dict[str, object]], json.loads(json.dumps(backend.rows[0].detail))["checks"])

    def frontend_posts(self, frontend: FakeFrontend, case_id: str) -> list[Mapping[str, Any]]:
        return [
            body for method, path, body in frontend.requests
            if method == "POST" and path == owuiturn.COMPLETIONS_PATH
            and isinstance(body, Mapping)
            and body["messages"][0]["content"].endswith(f" {case_id}]")
        ]

    def structured_requests(self, host: FakeHost) -> list[dict[str, Any]]:
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        return [
            json.loads(body) for argv, body, _ in host.runs
            if "exec" in argv and ENGINE_SERVICE_NAME in argv and body is not None
            and schema_name(json.loads(body)) == sample.structured.schema_name
        ]

    def plan_requests(self, host: FakeHost) -> list[tuple[tuple[str, ...], str, float | None]]:
        return [
            (argv, body, timeout) for argv, body, timeout in host.runs
            if "exec" in argv and ENGINE_SERVICE_NAME in argv and body is not None
            and schema_name(json.loads(body)) == "query_plan"
        ]

    def research_requests(self, host: FakeHost) -> list[dict[str, Any]]:
        return [
            json.loads(text)["body"] for argv, text, _ in host.runs
            if doorclient.__name__ in argv and text is not None
        ]

    def rerank_requests(self, host: FakeHost) -> list[tuple[tuple[str, ...], str, float | None]]:
        return [
            (argv, body, timeout) for argv, body, timeout in host.runs
            if "exec" in argv and RERANK.service_name in argv and body is not None
        ]

    def assert_supporting_refusal(
        self, result: tuple[int, str, FakeAudit], detail: str, fix: str,
        *, rows: tuple[str, ...] = ("rerank-2-triple",),
    ) -> dict[str, object]:
        code, output, backend = result
        self.assertEqual(code, 1, output)
        lines = output.splitlines()
        self.assertEqual(lines[-1], "audit: ok — engine_verify audit row recorded")
        for row in rows:
            self.assertIn(f"{row}: refuse — {detail} Fix: {fix}", lines)
        self.assertEqual(len(backend.rows), 1)
        self.assertEqual(backend.rows[0].detail["outcome"], "failed")
        checks = self.kept_checks(backend)
        self.assertEqual([name for name, check in checks.items() if not check["ok"]], list(rows))
        names = [line.split(":", 1)[0] for line in lines]
        self.assertEqual(names, ["preconditions", *checks, "audit"])
        self.assertEqual(names[-8:], [
            "embed-vectors", "embed-throughput", "embed-latency", "rerank-2-triple", "rerank-2-flags",
            "rerank-2-latency", "rerank-2-throughput", "audit",
        ])
        return checks[rows[0]]

    def test_stage_order_body_and_audit(self) -> None:
        host = self.make_host()
        observed: list[tuple[str, int]] = []

        def observe(row: engine.StageResult) -> None:
            if row.name.startswith("research-"):
                observed.append((row.name, len(self.research_requests(host))))

        code, output, backend = self.run_command(host, observe=observe)
        loaded = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert loaded is not None
        research_names = [f"research-{case.id}" for case in loaded.research]

        self.assertEqual(code, 0)
        self.assertEqual(observed, list(zip(research_names, range(1, len(research_names) + 1), strict=True)))
        self.assertEqual(host.reads.count(COURT_FILE), 1)
        self.assertEqual(
            [line.split(":", 1)[0] for line in output.splitlines()],
            [
                "preconditions",
                "sequence-cap",
                "needle-32k",
                "needle-128k",
                "needle-256k",
                "structured",
                "plan",
                "smoke",
                *(
                    f"{engine.FRONTEND_ROW_PREFIX}{case.id}"
                    for case in (*loaded.frontend.positives, loaded.frontend.trip)
                ),
                *research_names,
                "embed-vectors",
                "embed-throughput",
                "embed-latency",
                "rerank-2-triple",
                "rerank-2-flags",
                "rerank-2-latency",
                "rerank-2-throughput",
                "audit",
            ],
        )
        sample_result = enginesample.load_sample(SAMPLE_PATH, host=host)
        assert sample_result.sample is not None
        for line in output.splitlines():
            if ": ok" in line:
                self.assertNotIn("Fix:", line)
        self.assertIn("profile 1x1v-1d", output)
        self.assertIn("window 4096", output)
        self.assertIn(f"sample {sample_result.sample.sha256[:12]}", output)
        frontend = sample_result.sample.frontend
        self.assertEqual(
            [f"{engine.FRONTEND_ROW_PREFIX}{case.id}" for case in frontend.positives]
            + [f"{engine.FRONTEND_ROW_PREFIX}{frontend.trip.id}"],
            [
                line.split(":", 1)[0]
                for line in output.splitlines()
                if line.startswith(engine.FRONTEND_ROW_PREFIX)
            ],
        )
        self.assertEqual(len(frontend.positives), 2)
        exec_runs = [run for run in host.runs if "exec" in run[0] and ENGINE_SERVICE_NAME in run[0]]
        self.assertGreater(len(exec_runs), 3)
        argv, request_text, timeout = exec_runs[-1]
        self.assertEqual(
            argv,
            tuple(
                exec_argv(
                    RENDERED,
                    ENGINE_SERVICE_NAME,
                    "sh",
                    "-c",
                    engine.ENGINE_CURL_SCRIPT,
                    "gideon-engine-verify",
                    f"/run/secrets/{ENGINE_SECRET_NAME}",
                    f"http://{ENGINE_SERVICE_NAME}:{ENGINE_PORT}/v1/chat/completions",
                    str(engine.SMOKE_TIMEOUT_SECONDS),
                    GENERATOR.key_file_words,
                )
            ),
        )
        self.assertEqual(timeout, engine.SMOKE_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        assert request_text is not None
        request = json.loads(request_text)
        self.assertTrue(request["stream"])
        self.assertEqual(request["stream_options"], {"include_usage": True})
        self.assertEqual(
            request["messages"][0]["content"], sample_result.sample.smoke.prompt
        )
        self.assertNotIn(SECRET_VALUE, request_text)
        self.assertNotIn(SECRET_VALUE, " ".join(argv))

        self.assertEqual(len(backend.rows), 1)
        row = backend.rows[0]
        self.assertEqual(row.kind, "engine_verify")
        self.assertEqual(row.detail["outcome"], "ok")
        checks = row.detail["checks"]
        self.assertIsInstance(checks, Mapping)
        assert isinstance(checks, Mapping)
        check = checks["smoke"]
        self.assertIsInstance(check, Mapping)
        assert isinstance(check, Mapping)
        self.assertEqual(set(check), {"ok", "http_status", "finish_reason", "prompt_tokens", "completion_tokens", "chars", "elapsed_seconds", "first_byte_seconds", "chars_per_second", "tokens_per_second", "implied_lag_seconds"})
        self.assertEqual(check["http_status"], 200)
        self.assertNotIn(sample_result.sample.smoke.prompt, output)
        self.assertNotIn("tabletop", repr(row.detail))

        frontend_checks = {
            name: checks[name]
            for name in checks
            if name.startswith(engine.FRONTEND_ROW_PREFIX)
        }
        self.assertEqual(len(frontend_checks), 3)
        self.assertTrue(all(isinstance(value, Mapping) for value in frontend_checks.values()))

        research_requests = self.research_requests(host)
        labels = json.loads(host.files[COURT_FILE])["lockfiles"]
        self.assertNotEqual(next(iter(labels)), min(labels))
        self.assertEqual(len({body["message_id"] for body in research_requests}), len(loaded.research))
        self.assertEqual([name for name in checks if name.startswith("research-")], research_names)
        kept = self.kept_checks(backend)
        for case, name, body in zip(loaded.research, research_names, research_requests, strict=True):
            with self.subTest(case=case.id):
                self.assertEqual(body["message"], case.question)
                self.assertEqual(body["evidence"], {
                    "lockfiles": [min(labels)], "passages": list(case.passages),
                })
                self.assertIn(f"{name}: ok — 1 rendered citation(s) in", output)
                self.assertEqual(kept[name], {
                    "ok": True, "attempts": 1, "ends": ["complete"],
                    "elapsed_seconds": test_engine_research.ELAPSED["seconds"],
                    "answer_seconds": test_engine_research.ANSWER_MS / 1000,
                    "passages_sent": len(case.passages), "turn_log": test_engine_research._row(),
                })
                for value in (case.question, *case.citations, *(p["text"] for p in case.passages)):
                    assert isinstance(value, str)
                    self.assertNotIn(value, output)
                    self.assertNotIn(value, repr(row.detail))
        self.assertNotIn(test_engine_research.TEXT, output)
        self.assertNotIn(test_engine_research.TEXT, repr(row.detail))

    def test_research_head_failure_refuses_every_case_without_sending(self) -> None:
        for reason, detail in (
            ("unhealthy", f"service {API_SERVICE_NAME} is not healthy (health: unhealthy)"),
            ("missing", "rendered API court file is missing"),
            ("labelless", "rendered API court file has no lockfile label"),
            ("unreadable", "rendered API court file is unreadable"),
        ):
            with self.subTest(reason=reason):
                host = self.make_host()
                if reason == "unhealthy":
                    host.ps = ps_output(api_health="unhealthy")
                elif reason == "missing":
                    del host.files[COURT_FILE]
                elif reason == "labelless":
                    courts = json.loads(host.files[COURT_FILE])
                    courts["lockfiles"] = {}
                    host.files[COURT_FILE] = json.dumps(courts)
                else:
                    host.files[COURT_FILE] = test_engine_research.TEXT
                names = [f"{engine.RESEARCH_ROW_PREFIX}{case.id}" for case in host.research_cases.values()]
                observed: list[engine.StageResult] = []
                code, output, backend = self.run_command(host, observe=observed.append)
                self.assertEqual(code, 1, output)
                self.assertEqual(self.research_requests(host), [])
                self.assertFalse(any(METRICS_ROLE in argv for argv, _, _ in host.runs))
                self.assertEqual(host.reads.count(COURT_FILE), 0 if reason == "unhealthy" else 1)
                fix = f"Run {logs_fix(RENDERED, API_SERVICE_NAME)}. {report.apply_fix()}"
                self.assertEqual([row for row in observed if row.name in names], [
                    engine.StageResult(name, False, detail, fix) for name in names
                ])
                self.assertEqual([line for line in output.splitlines() if line.startswith(engine.RESEARCH_ROW_PREFIX)], [
                    f"{name}: refuse — {detail} Fix: {fix}" for name in names
                ])
                self.assertNotIn(test_engine_research.TEXT, output)
                self.assertIn("embed-vectors: ok", output)
                self.assertIn("audit: ok", output)
                kept = self.kept_checks(backend)
                self.assertEqual([name for name, figures in kept.items() if not figures["ok"]], names)
                for name in names:
                    self.assertEqual(kept[name], {
                        "ok": False, "attempts": 0, "ends": [], "elapsed_seconds": None,
                        "answer_seconds": None, "passages_sent": 0, "turn_log": None,
                    })

    def test_research_resends_only_the_case_that_proves_nothing(self) -> None:
        decline = ResearchReply(end="truncated", rendered=())
        for declines in (1, engine.SAMPLE_ATTEMPTS):
            with self.subTest(declines=declines):
                host = self.make_host()
                case, *others = host.research_cases.values()
                host.research_replies[case.id] = [decline] * declines
                name = f"{engine.RESEARCH_ROW_PREFIX}{case.id}"
                code, output, backend = self.run_command(host)
                exhausted = declines == engine.SAMPLE_ATTEMPTS
                attempts = declines if exhausted else declines + 1
                self.assertEqual(code, int(exhausted), output)
                requests = self.research_requests(host)
                self.assertEqual([body["message"] for body in requests], [
                    *([case.question] * attempts), *(other.question for other in others),
                ])
                self.assertEqual(len({body["message_id"] for body in requests}), len(requests))
                self.assertEqual(host.reads.count(COURT_FILE), 1)
                figure = self.kept_checks(backend)[name]
                self.assertEqual(figure["attempts"], attempts)
                self.assertEqual(figure["ends"], [decline.end] * declines + ([] if exhausted else ["complete"]))
                self.assertEqual(figure["turn_log"], None if exhausted else test_engine_research._row())
                self.assertEqual(figure["ok"], not exhausted)
                row = next(line for line in output.splitlines() if line.startswith(f"{name}:"))
                self.assertIn(f"on attempt {attempts} of {engine.SAMPLE_ATTEMPTS}", row)
                for number in range(1, attempts):
                    self.assertIn(f"attempt {number}: {decline.end}", row)
                if exhausted:
                    self.assertIn("Research case exhausted", row)
                    self.assertIn(f"Run {report.command('engine verify')} by hand", row)
                    self.assertIn("supersede the case under a new id as eval/engine-verify/README.md says.", row)
                else:
                    self.assertIn("ok — 1 rendered citation(s)", row)
                self.assertIn("audit: ok", output)

    def test_broken_research_guarantees_fail_after_one_request(self) -> None:
        for reply, detail in (
            (ResearchReply(rendered=(), text=f"{test_engine_research.TEXT} [SRC:1]"), "1 raw source tag"),
            (ResearchReply(rendered=(), row=test_engine_research._row()), "rendered citation counts disagree"),
        ):
            with self.subTest(detail=detail):
                host = self.make_host()
                case, *others = host.research_cases.values()
                host.research_replies[case.id] = [reply]
                name = f"{engine.RESEARCH_ROW_PREFIX}{case.id}"
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1, output)
                self.assertEqual([body["message"] for body in self.research_requests(host)], [
                    case.question, *(other.question for other in others),
                ])
                row = next(line for line in output.splitlines() if line.startswith(f"{name}:"))
                self.assertTrue(row.startswith(f"{name}: refuse — "))
                self.assertIn(detail, row)
                self.assertIn(f"Do not go live on this engine. Run {logs_fix(RENDERED, API_SERVICE_NAME)}", row)
                self.assertIn(f"revert the driver or engine change, then re-run {report.command('engine verify')}.", row)
                self.assertNotIn(test_engine_research.TEXT, row)
                kept = self.kept_checks(backend)
                self.assertEqual([check for check, figures in kept.items() if not figures["ok"]], [name])
                self.assertEqual(kept[name]["attempts"], 1)
                self.assertEqual(kept[name]["ends"], ["complete"])
                self.assertEqual(kept[name]["turn_log"], reply.row)
                self.assertIn("audit: ok", output)

    def test_research_door_client_failure_refuses_the_case_after_one_request(self) -> None:
        host = self.make_host()
        case, *others = host.research_cases.values()
        failure = test_engine_research._reply(
            test_engine_research.HEAD, {"kind": "failure", "exception": TimeoutError.__name__},
            returncode=doorclient.FAILURE_EXIT_CODE,
        )
        host.research_replies[case.id] = [failure]

        code, output, backend = self.run_command(host)

        self.assertEqual(code, 1, output)
        requests = self.research_requests(host)
        self.assertEqual([body["message"] for body in requests], [case.question, *(item.question for item in others)])
        failed_id = requests[0]["message_id"]
        reads = [sql for argv, sql, _ in host.runs if METRICS_ROLE in argv]
        self.assertEqual(len(reads), len(others))
        self.assertTrue(all(sql is not None and failed_id not in sql for sql in reads))
        name = f"{engine.RESEARCH_ROW_PREFIX}{case.id}"
        fix = f"Run {logs_fix(RENDERED, API_SERVICE_NAME)}. {report.apply_fix()}"
        self.assertIn(f"{name}: refuse — {TimeoutError.__name__} Fix: {fix}", output.splitlines())
        self.assertIn("audit: ok", output)
        kept = self.kept_checks(backend)
        self.assertEqual([check for check, figures in kept.items() if not figures["ok"]], [name])
        self.assertEqual(kept[name], {
            "ok": False, "attempts": 1, "ends": [None], "elapsed_seconds": None,
            "answer_seconds": None, "passages_sent": len(case.passages), "turn_log": None,
        })
        for content in (test_engine_research.TEXT, test_engine_research.KEY):
            self.assertNotIn(content, output)
            self.assertNotIn(content, repr(backend.rows[0].detail))

    def test_sequence_cap_row_and_audit_match_the_fixture_lock(self) -> None:
        document = yaml.safe_load(models_text())
        profile_document = document["profiles"][document["reference"]]
        profile_document["client_reserve_seqs"] = (
            profile_document["models"][GENERATOR.role]["serve"]["flags"]["max-num-seqs"]
            - engine.EVAL_WIDTH
        )
        for equals in (False, True):
            with self.subTest(equals=equals):
                host = self.make_host(files={MODELS_PATH: yaml.safe_dump(document)}, cmdline_equals=equals)
                loaded = models.load_models_lock(MODELS_PATH, host=host)
                self.assertTrue(loaded.ok, models.render_errors(loaded.errors))
                assert loaded.lock is not None
                profile = loaded.lock.profile(loaded.lock.reference)
                assert profile is not None
                pin = profile.model(GENERATOR.role)
                assert pin is not None
                cap = pin.serve.flags["max-num-seqs"]
                observed: list[engine.StageResult] = []
                code, output, backend = self.run_command(host, observe=observed.append)
                self.assertEqual(code, 0, output)
                self.assertEqual([row.name for row in observed[:3]], ["preconditions", "sequence-cap", "needle-32k"])
                row = observed[1]
                self.assertTrue(row.ok)
                self.assertEqual(row.fix, "")
                self.assertEqual(
                    row.detail,
                    f"lock max-num-seqs {cap}; running max-num-seqs {cap}; "
                    f"widest batch {engine.CONCURRENT_SESSIONS_CEILING}; client reserve {profile.client_reserve_seqs}; "
                    f"eval width {engine.EVAL_WIDTH}",
                )
                figures = self.kept_checks(backend)["sequence-cap"]
                self.assertEqual(figures, {
                    "ok": True,
                    "lock_max_num_seqs": cap,
                    "running_max_num_seqs": cap,
                    "widest_batch": engine.CONCURRENT_SESSIONS_CEILING,
                    "client_reserve_seqs": profile.client_reserve_seqs,
                    "eval_width": engine.EVAL_WIDTH,
                })
                self.assertTrue(all(type(value) is int for key, value in figures.items() if key != "ok"))
                read_argv = tuple(exec_argv(RENDERED, GENERATOR.service_name, "cat", "/proc/1/cmdline"))
                reads = [entry for entry in host.runs if entry[0] == read_argv]
                self.assertEqual(reads, [(read_argv, None, engine.SEQUENCE_CAP_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)])
                for forbidden in (SECRET_VALUE, GENERATOR.secret_name, "/run/secrets/"):
                    self.assertNotIn(forbidden, " ".join(read_argv))
                for forbidden in (pin.repo, "--max-num-seqs", "\0", "fixture argv read diagnostic", SECRET_VALUE):
                    self.assertNotIn(forbidden, output)
                    self.assertNotIn(forbidden, repr(backend.rows[0].detail))

    def test_sequence_cap_failures_leave_later_rows_and_audit_running(self) -> None:
        loaded = models.load_models_lock(MODELS_PATH, host=self.make_host())
        assert loaded.lock is not None
        profile = loaded.lock.profile(loaded.lock.reference)
        assert profile is not None
        pin = profile.model(GENERATOR.role)
        assert pin is not None
        cap = pin.serve.flags["max-num-seqs"]
        assert isinstance(cap, int)
        apply_fix = f"Run {report.command('apply')}, then retry."
        models_fix = f"Edit models.lock, then re-run {report.command('engine verify')}."
        cases: list[tuple[str, dict[str, Any], int | None, int | None, str, str]] = [
            ("absent running flag", {"cmdline_absent_flag": True}, cap, None,
             f"running engine has no max-num-seqs on its argv; the lock names {cap}", apply_fix),
            ("different running cap", {"running_cap": cap + 1}, cap, cap + 1,
             f"running max-num-seqs {cap + 1} differs from the lock's {cap}", apply_fix),
            ("non-zero exit", {"cmdline_returncode": 7}, cap, None,
             f"{GENERATOR.words} argv read failed: non-zero exit 7", apply_fix),
            ("timeout", {"cmdline_error": subprocess.TimeoutExpired(["fixture-process"], 1, output="fixture private argv")}, cap, None,
             f"{GENERATOR.words} argv read failed: TimeoutExpired", apply_fix),
            ("unavailable", {"cmdline_error": OSError("fixture private argv")}, cap, None,
             f"{GENERATOR.words} argv read failed: OSError", apply_fix),
        ]
        for unusable in (None, 0, True, "not-a-cap", 1.5):
            document = yaml.safe_load(models_text())
            flags = document["profiles"][document["reference"]]["models"][GENERATOR.role]["serve"]["flags"]
            if unusable is None:
                del flags["max-num-seqs"]
            else:
                flags["max-num-seqs"] = unusable
            cases.append((
                f"lock cap {unusable!r}", {"files": {MODELS_PATH: yaml.safe_dump(document)}}, None, None,
                "models.lock generator pin has no usable max-num-seqs flag", models_fix,
            ))
        for name, options, lock_cap, running_cap, detail, fix in cases:
            with self.subTest(name=name):
                host = self.make_host(**options)
                observed: list[engine.StageResult] = []
                code, output, backend = self.run_command(host, observe=observed.append)
                self.assertEqual(code, 1, output)
                self.assertEqual([row.name for row in observed[:3]], ["preconditions", "sequence-cap", "needle-32k"])
                row = observed[1]
                self.assertFalse(row.ok)
                self.assertEqual(row.detail, detail)
                self.assertEqual(row.fix, fix)
                self.assertIn(f"sequence-cap: refuse — {detail} Fix: {fix}", output)
                self.assertTrue(all(row.ok for row in observed if row.name != "sequence-cap"))
                checks = self.kept_checks(backend)
                self.assertTrue(all(check["ok"] for name, check in checks.items() if name != "sequence-cap"))
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")
                figures = checks["sequence-cap"]
                self.assertEqual(figures, {
                    "ok": False,
                    "lock_max_num_seqs": lock_cap,
                    "running_max_num_seqs": running_cap,
                    "widest_batch": engine.CONCURRENT_SESSIONS_CEILING,
                    "client_reserve_seqs": profile.client_reserve_seqs,
                    "eval_width": engine.EVAL_WIDTH,
                })
                self.assertTrue(all(value is None or type(value) is int for key, value in figures.items() if key != "ok"))
                for forbidden in (pin.repo, "fixture private argv", "fixture argv read diagnostic", SECRET_VALUE):
                    self.assertNotIn(forbidden, output)
                    self.assertNotIn(forbidden, repr(backend.rows[0].detail))

    def test_sequence_cap_refuses_eval_width_over_either_limit(self) -> None:
        document = yaml.safe_load(models_text())
        profile = document["profiles"][document["reference"]]
        cap = profile["models"][GENERATOR.role]["serve"]["flags"]["max-num-seqs"]
        ceiling = engine.CONCURRENT_SESSIONS_CEILING
        default = engine.EVAL_WIDTH
        cases = (
            (ceiling + 1, ceiling + 1, f"exceeds the concurrent session ceiling {ceiling}"),
            (default, default - 1, f"exceeds the profile's batch share {default - 1} after the client reserve"),
        )
        for eval_width, batch_share, problem in cases:
            with self.subTest(eval_width=eval_width, batch_share=batch_share):
                reserve = cap - batch_share
                profile["client_reserve_seqs"] = reserve
                host = self.make_host(files={MODELS_PATH: yaml.safe_dump(document)})
                with patch.object(engine, "EVAL_WIDTH", eval_width):
                    code, output, backend = self.run_command(host)
                self.assertEqual(code, 1, output)
                self.assertIn(
                    f"sequence-cap: refuse — eval width {eval_width} {problem} "
                    f"Fix: Use a release with an eval width within both limits, then re-run {report.command('engine verify')}.",
                    output,
                )
                checks = self.kept_checks(backend)
                self.assertTrue(all(check["ok"] for name, check in checks.items() if name != "sequence-cap"))
                self.assertEqual(checks["sequence-cap"], {
                    "ok": False,
                    "lock_max_num_seqs": cap,
                    "running_max_num_seqs": cap,
                    "widest_batch": ceiling,
                    "client_reserve_seqs": reserve,
                    "eval_width": eval_width,
                })

    def test_running_window_reads_the_last_generator_flag(self) -> None:
        host = self.make_host()
        argv = tuple(exec_argv(RENDERED, GENERATOR.service_name, "cat", "/proc/1/cmdline"))
        for flags, expected in (
            ("--max-model-len\0" "97", 97),
            ("--max-model-len=43", 43),
            ("--max-model-len=43\0--max-model-len\0" "97", 97),
            ("--max-model-len\0" "97\0--max-model-len=43", 43),
        ):
            with self.subTest(flags=flags), patch.object(
                host, "run", return_value=completed(argv, stdout=f"fixture-engine\0{flags}\0")
            ) as run:
                self.assertEqual(engine.running_window(host, RENDERED), expected)
                self.assertEqual(tuple(run.call_args.args[0]), argv)

    def test_running_window_refuses_missing_or_unusable_values_without_argv(self) -> None:
        host = self.make_host()
        for flags in (
            "", "--max-model-len", "--max-model-len=", "--max-model-len=0",
            "--max-model-len=-3", "--max-model-len=2.5", "--max-model-len=1_000",
            "--max-model-len=97\0--max-model-len=fixture-private",
        ):
            reply = completed(("fixture-engine",), stdout=f"fixture-private\0{flags}")
            with self.subTest(flags=flags), patch.object(host, "run", return_value=reply):
                problem = engine.running_window(host, RENDERED)
                assert isinstance(problem, Problem)
                self.assertIn("max-model-len", problem.problem)
                self.assertNotIn("fixture-private", repr(problem))
                self.assertEqual(problem.fix, report.apply_fix())

    def test_running_window_propagates_each_failed_read(self) -> None:
        for host, reason in (
            (self.make_host(cmdline_returncode=7), "non-zero exit 7"),
            (self.make_host(cmdline_error=OSError("fixture private argv")), "OSError"),
            (self.make_host(cmdline_error=subprocess.TimeoutExpired(["fixture private argv"], 1)), "TimeoutExpired"),
        ):
            with self.subTest(reason=reason):
                problem = engine.running_window(host, RENDERED)
                self.assertEqual(problem, Problem(
                    f"{GENERATOR.words} argv read failed: {reason}", report.apply_fix(),
                ))

    def test_tokenize_default_and_explicit_request_bounds(self) -> None:
        host = self.make_host()
        extended = engine.TOKENIZE_TIMEOUT_SECONDS * 2
        for options, bound in (({}, engine.TOKENIZE_TIMEOUT_SECONDS), ({"max_time": extended}, extended)):
            with self.subTest(bound=bound):
                result = engine.tokenize(
                    host, RENDERED, served_name="fixture-engine",
                    messages=[{"role": "user", "content": "fixture prompt"}],
                    engine_fix="fixture fix", **options,
                )
                self.assertEqual(result, (2, None))
                self.assertEqual(host.runs[-1][0][-2], str(bound))

    def test_sequence_cap_argv_reader_forms_and_last_occurrence(self) -> None:
        first, last = 11, 23
        cases = (
            (f"fixture-engine\0--max-num-seqs\0{first}", first),
            (f"fixture-engine\0--max-num-seqs={first}", first),
            (f"fixture-engine\0--max-num-seqs\0{first}\0--max-num-seqs={last}\0", last),
            (f"fixture-engine\0--max-num-seqs={first}\0--max-num-seqs\0{last}\0", last),
            ("fixture-engine\0serve\0", None),
            ("fixture-engine\0--max-num-seqs\0invalid\0", None),
            ("fixture-engine\0--max-num-seqs=invalid\0", None),
            (f"fixture-engine\0--max-num-seqs={first}\0--max-num-seqs=invalid\0", None),
            ("fixture-engine\0--max-num-seqs", None),
            ("fixture-engine\0--max-num-seqs\0", None),
            (f"fixture-engine\0--max-num-seqs\0{first}\0", first),
        )
        for cmdline, expected in cases:
            with self.subTest(cmdline=cmdline):
                self.assertEqual(engine._max_num_seqs_from_cmdline(cmdline), expected)

    def test_embed_vectors_request_and_figures_follow_the_fixture_lock(self) -> None:
        host = self.make_host(files={MODELS_PATH: models_text(embed_width=9)})
        code, output, backend = self.run_command(host)
        self.assertEqual(code, 0, output)

        loaded = models.load_models_lock(MODELS_PATH, host=host)
        assert loaded.lock is not None
        profile = loaded.lock.profile(loaded.lock.reference)
        assert profile is not None and profile.embedding_space is not None
        pin = profile.model(EMBED.role)
        assert pin is not None
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.supporting.embed.vectors

        embed_runs = [
            run for run in host.runs
            if "exec" in run[0] and EMBED.service_name in run[0]
            and run[1] is not None and len(json.loads(run[1])["input"]) == len(case.texts)
        ]
        self.assertEqual(len(embed_runs), 1)
        argv, request_text, timeout = embed_runs[0]
        self.assertEqual(argv, tuple(exec_argv(
            RENDERED, EMBED.service_name, "sh", "-c", engine.ENGINE_CURL_SCRIPT,
            "gideon-engine-verify", f"/run/secrets/{EMBED.secret_name}",
            f"http://{EMBED.service_name}:{EMBED.port}/v1/embeddings",
            str(engine.EMBED_VECTORS_TIMEOUT_SECONDS), EMBED.key_file_words,
        )))
        self.assertEqual(timeout, engine.EMBED_VECTORS_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        assert request_text is not None
        self.assertEqual(json.loads(request_text), {
            "model": pin.serve.served_name, "input": list(case.texts),
        })
        self.assertNotIn("dimensions", json.loads(request_text))
        self.assertNotIn(SECRET_VALUE, " ".join(argv) + request_text)

        checks = backend.rows[0].detail["checks"]
        assert isinstance(checks, Mapping)
        figures = checks["embed-vectors"]
        assert isinstance(figures, Mapping)
        self.assertEqual(set(figures), {
            "ok", "http_status", "inputs", "vectors", "dimensions", "width_min", "width_max",
            "norm_min", "norm_max", "prompt_tokens", "elapsed_seconds", "space",
        })
        self.assertTrue(figures["ok"])
        self.assertEqual(figures["http_status"], 200)
        self.assertEqual(figures["inputs"], len(case.texts))
        self.assertEqual(figures["vectors"], len(case.texts))
        self.assertEqual(figures["dimensions"], profile.embedding_space.dimensions)
        self.assertEqual(figures["width_min"], profile.embedding_space.dimensions)
        self.assertEqual(figures["width_max"], profile.embedding_space.dimensions)
        self.assertEqual(figures["norm_min"], 1.0)
        self.assertEqual(figures["norm_max"], 1.0)
        self.assertEqual(figures["prompt_tokens"], sum(len(text.split()) for text in case.texts))
        self.assertEqual(figures["space"], profile.embedding_space.id)
        self.assertEqual(figures["elapsed_seconds"], 1.25)
        self.assertLess(output.index(f"{engine.FRONTEND_ROW_PREFIX}{sample.frontend.trip.id}"), output.index("embed-vectors:"))
        self.assertLess(output.index("embed-vectors:"), output.index("audit:"))
        for text in case.texts:
            self.assertNotIn(text, output)
            self.assertNotIn(text, repr(backend.rows[0].detail))

    def test_embed_throughput_request_and_rates_follow_the_reply(self) -> None:
        host = self.make_host()
        code, output, backend = self.run_command(host)
        self.assertEqual(code, 0, output)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.supporting.embed.throughput
        texts = enginesample.build_throughput_texts(case)
        loaded = models.load_models_lock(MODELS_PATH, host=host)
        assert loaded.lock is not None
        profile = loaded.lock.profile(loaded.lock.reference)
        assert profile is not None
        pin = profile.model(EMBED.role)
        assert pin is not None

        runs = [
            run for run in host.runs
            if "exec" in run[0] and EMBED.service_name in run[0]
            and run[1] is not None and len(json.loads(run[1])["input"]) == case.inputs
        ]
        self.assertEqual(len(runs), 1)
        argv, request_text, timeout = runs[0]
        self.assertEqual(argv, tuple(exec_argv(
            RENDERED, EMBED.service_name, "sh", "-c", engine.ENGINE_CURL_SCRIPT,
            "gideon-engine-verify", f"/run/secrets/{EMBED.secret_name}",
            f"http://{EMBED.service_name}:{EMBED.port}/v1/embeddings",
            str(engine.EMBED_THROUGHPUT_TIMEOUT_SECONDS), EMBED.key_file_words,
        )))
        self.assertEqual(timeout, engine.EMBED_THROUGHPUT_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        assert request_text is not None
        self.assertEqual(json.loads(request_text), {
            "model": pin.serve.served_name, "input": list(texts),
        })
        self.assertNotIn("dimensions", json.loads(request_text))
        self.assertNotIn(SECRET_VALUE, " ".join(argv) + request_text)

        checks = backend.rows[0].detail["checks"]
        assert isinstance(checks, Mapping)
        figures = checks["embed-throughput"]
        assert isinstance(figures, Mapping)
        self.assertEqual(set(figures), {
            "ok", "http_status", "inputs", "prompt_tokens", "elapsed_seconds",
            "tokens_per_second", "inputs_per_second",
        })
        tokens = sum(len(text.split()) for text in texts)
        self.assertTrue(figures["ok"])
        self.assertEqual(figures["http_status"], 200)
        self.assertEqual(figures["inputs"], len(texts))
        self.assertEqual(figures["prompt_tokens"], tokens)
        self.assertEqual(figures["elapsed_seconds"], host.throughput_elapsed)
        self.assertEqual(figures["tokens_per_second"], round(tokens / host.throughput_elapsed, 1))
        self.assertEqual(figures["inputs_per_second"], round(len(texts) / host.throughput_elapsed, 1))
        detail = (
            f"{len(texts)} texts, {tokens} tokens in {host.throughput_elapsed:.3f} s: "
            f"{tokens / host.throughput_elapsed:.1f} tok/s, "
            f"{len(texts) / host.throughput_elapsed:.1f} texts/s"
        )
        self.assertIn(f"embed-throughput: ok — {detail}", output)
        self.assertLess(output.index("embed-vectors:"), output.index("embed-throughput:"))
        self.assertLess(output.index("embed-throughput:"), output.index("audit:"))
        self.assertNotIn("None", next(line for line in output.splitlines() if line.startswith("embed-throughput:")))
        for text in (*sample.supporting.embed.vectors.texts, case.filler, *texts):
            self.assertNotIn(text, output)
            self.assertNotIn(text, repr(backend.rows[0].detail))

    def test_embed_throughput_failures_leave_every_other_row_running(self) -> None:
        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        inputs = sample.supporting.embed.throughput.inputs
        cases: tuple[tuple[str, dict[str, Any], str, bool], ...] = (
            ("exec", {"throughput_returncode": 7}, "embedding server request failed", False),
            ("status", {"throughput_status": 503}, "embedding server returned HTTP 503", False),
            ("sample", {"throughput_status": 400}, "embedding server returned HTTP 400", True),
            ("count", {"throughput_count_offset": -1}, f"returned {inputs - 1} vectors for {inputs} inputs", False),
            ("tokens", {"throughput_missing_tokens": True}, "no prompt token count", False),
            ("time", {"throughput_elapsed": 0.0}, "no elapsed time", False),
        )
        for name, options, detail, sample_fix in cases:
            with self.subTest(name=name):
                host = self.make_host(**options)
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1, output)
                self.assertIn("embed-vectors: ok", output)
                self.assertIn("embed-throughput: refuse", output)
                self.assertIn(detail, output)
                self.assertIn("audit: ok", output)
                checks = backend.rows[0].detail["checks"]
                assert isinstance(checks, Mapping)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")
                self.assertFalse(checks["embed-throughput"]["ok"])
                self.assertTrue(all(
                    check["ok"] for row, check in checks.items() if row != "embed-throughput"
                ))
                figures = checks["embed-throughput"]
                assert isinstance(figures, Mapping)
                self.assertIsNone(figures["tokens_per_second"])
                self.assertIsNone(figures["inputs_per_second"])
                for text in (*sample.supporting.embed.vectors.texts, sample.supporting.embed.throughput.filler):
                    self.assertNotIn(text, output)
                    self.assertNotIn(text, repr(backend.rows[0].detail))
                if sample_fix:
                    self.assertIn(engine._sample_fix(), output)
                else:
                    self.assertIn("logs gideon-embed", output)

    def test_embed_vectors_failures_leave_other_rows_and_audit_running(self) -> None:
        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        inputs = len(sample.supporting.embed.vectors.texts)
        cases: tuple[tuple[str, dict[str, Any], str, bool], ...] = (
            ("exec", {"embed_returncode": 7}, "embedding server request failed", False),
            ("status", {"embed_status": 503}, "embedding server returned HTTP 503", False),
            ("sample", {"embed_status": 400}, "embedding server returned HTTP 400", True),
            ("count", {"embed_count_offset": -1}, f"returned {inputs - 1} vectors for {inputs} inputs", False),
            ("width", {"embed_width_offset": 1}, "has width", False),
            ("number", {"embed_non_numeric": True}, "not a list of numbers", False),
            ("norm", {"embed_norm": 0.5}, "has norm 0.500000", False),
        )
        for name, options, detail, sample_fix in cases:
            with self.subTest(name=name):
                host = self.make_host(**options)
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1, output)
                self.assertIn("embed-vectors: refuse", output)
                self.assertIn(detail, output)
                self.assertIn("audit: ok", output)
                checks = backend.rows[0].detail["checks"]
                assert isinstance(checks, Mapping)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")
                self.assertFalse(checks["embed-vectors"]["ok"])
                self.assertTrue(all(
                    check["ok"] for row, check in checks.items() if row != "embed-vectors"
                ))
                for text in sample.supporting.embed.vectors.texts:
                    self.assertNotIn(text, output)
                    self.assertNotIn(text, repr(backend.rows[0].detail))
                if sample_fix:
                    self.assertIn(engine._sample_fix(), output)
                else:
                    self.assertIn("logs gideon-embed", output)

    def test_rerank_triple_request_and_figures(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        pin = host.rerank_pin()
        section = sample.supporting.rerank_2
        case = section.triple
        documents = [case.distractor, case.passage]

        code, output, backend = self.run_command(host)

        self.assertEqual(code, 0, output)
        [(argv, request, timeout), _, _] = self.rerank_requests(host)
        self.assertEqual(argv, tuple(exec_argv(
            RENDERED, RERANK.service_name, "sh", "-c", engine.ENGINE_CURL_SCRIPT,
            "gideon-engine-verify", f"/run/secrets/{RERANK.secret_name}",
            f"http://{RERANK.service_name}:{RERANK.port}/v1/rerank",
            str(engine.RERANK_TRIPLE_TIMEOUT_SECONDS), RERANK.key_file_words,
        )))
        self.assertEqual(timeout, engine.RERANK_TRIPLE_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        self.assertEqual(json.loads(request), {
            "model": pin.serve.served_name,
            "query": case.query,
            "documents": documents,
            "instruction": section.instruction,
        })
        self.assertNotIn(str(secrets.secret_path(RERANK.secret_name)), host.reads)
        for text in (" ".join(argv), request, output, repr(backend.rows[0].detail)):
            self.assertNotIn(RERANK_KEY, text)

        distractor_score, passage_score = (rank / (len(documents) + 1) for rank in (1, 2))
        prompt_tokens = sum(len(text.split()) for text in documents) + len(documents) * (
            len(section.instruction.split()) + len(case.query.split())
        )
        self.assertEqual(self.kept_checks(backend)["rerank-2-triple"], {
            "ok": True,
            "http_status": 200,
            "documents": len(documents),
            "results": len(documents),
            "distractor_score": distractor_score,
            "passage_score": passage_score,
            "margin": passage_score - distractor_score,
            "prompt_tokens": prompt_tokens,
            "elapsed_seconds": RERANK_ELAPSED_SECONDS,
        })
        self.assertIn(
            f"rerank-2-triple: ok — {RERANK.words} scored the passage above the distractor "
            f"({passage_score:.4f} over {distractor_score:.4f})",
            output.splitlines(),
        )
        for text in (section.instruction, case.query, *documents):
            self.assertNotIn(text, output)
            self.assertNotIn(text, repr(backend.rows[0].detail))

    def test_rerank_triple_reads_scores_by_index_in_either_reply_order(self) -> None:
        code, output, baseline = self.run_command(self.make_host())
        self.assertEqual(code, 0, output)
        host = self.make_host(rerank_results=lambda results: results[::-1])
        code, output, backend = self.run_command(host)

        self.assertEqual(code, 0, output)
        self.assertEqual(self.kept_checks(backend)["rerank-2-triple"], self.kept_checks(baseline)["rerank-2-triple"])

    def test_rerank_triple_wrong_ranking_refuses_and_keeps_other_checks(self) -> None:
        host = self.make_host(rerank_results=lambda results: [
            {**result, "relevance_score": 1 - result["relevance_score"]}
            for result in reversed(results)
        ])
        figures = self.assert_supporting_refusal(
            self.run_command(host),
            f"{RERANK.words} scored the passage at or below the distractor",
            engine._engine_fix(RENDERED, RERANK),
        )
        passage_score = figures["passage_score"]
        distractor_score = figures["distractor_score"]
        margin = figures["margin"]
        assert isinstance(passage_score, float) and isinstance(distractor_score, float)
        assert isinstance(margin, float)
        self.assertLess(passage_score, distractor_score)
        self.assertEqual(margin, passage_score - distractor_score)

    def test_rerank_triple_refuses_malformed_results_and_ties(self) -> None:
        cases: tuple[tuple[str, Callable[[list[dict[str, Any]]], object], str], ...] = (
            ("not a list", lambda results: results[0], "response results is not a list"),
            ("wrong count", lambda results: results[:1], "returned 1 results for 2 documents"),
            ("missing index", lambda results: [
                {"relevance_score": results[0]["relevance_score"]}, results[1],
            ], "result has no integer index"),
            ("missing score", lambda results: [
                {"index": results[0]["index"]}, results[1],
            ], "result has no numeric relevance_score"),
            ("wrong positions", lambda results: [
                {**results[0], "index": len(results)}, results[1],
            ], "result indexes do not match the 2 document positions"),
            ("duplicate indexes", lambda results: [
                {**results[0], "index": results[1]["index"]}, results[1],
            ], "result indexes do not match the 2 document positions"),
            ("tie", lambda results: [
                {**results[0], "relevance_score": results[1]["relevance_score"]}, results[1],
            ], "scored the passage at or below the distractor"),
        )
        for name, results, detail in cases:
            with self.subTest(name=name):
                self.assert_supporting_refusal(
                    self.run_command(self.make_host(rerank_results=results)),
                    f"{RERANK.words} {detail}",
                    engine._engine_fix(RENDERED, RERANK),
                )

    def test_rerank_triple_http_refusals_keep_only_the_status(self) -> None:
        for status, fix in ((400, engine._sample_fix()), (500, engine._engine_fix(RENDERED, RERANK))):
            with self.subTest(status=status):
                host = self.make_host(rerank_status=status)
                sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
                assert sample is not None
                result = self.run_command(host)
                figures = self.assert_supporting_refusal(result, f"{RERANK.words} returned HTTP {status}", fix)
                self.assertEqual(figures["http_status"], status)
                _, output, backend = result
                for text in ("fictitious reranker diagnostic", sample.supporting.rerank_2.triple.passage):
                    self.assertNotIn(text, output)
                    self.assertNotIn(text, repr(backend.rows[0].detail))

    def test_rerank_flags_accept_rendered_argv_and_last_occurrences(self) -> None:
        def equals_after_overrides(argv: list[str]) -> list[str]:
            for flag in ("--max-model-len", "--gpu-memory-utilization", "--hf-overrides"):
                index = argv.index(flag)
                argv[index:index + 2] = [f"{flag}={argv[index + 1]}"]
            return [
                *argv[:3], "--max-model-len", "fictitious earlier value",
                "--enable-chunked-prefill", "--disable-fixture-mode", *argv[3:],
                "--disable-chunked-prefill",
                "--unlocked-fixture-flag=fictitious unrelated value",
            ]

        for form, transform in (("rendered", None), ("equals after overrides", equals_after_overrides)):
            with self.subTest(form=form):
                host = self.make_host(rerank_argv=transform)
                pin = host.rerank_pin()
                code, output, backend = self.run_command(host)

                self.assertEqual(code, 0, output)
                read_argv = tuple(exec_argv(RENDERED, RERANK.service_name, "cat", "/proc/1/cmdline"))
                reads = [entry for entry in host.runs if entry[0] == read_argv]
                self.assertEqual(reads, [(
                    read_argv, None, engine.SEQUENCE_CAP_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS,
                )])
                self.assertEqual(self.kept_checks(backend)["rerank-2-flags"], {
                    "ok": True, "lock_flags": len(pin.serve.flags), "matching": len(pin.serve.flags),
                    "differing": [], "reversed": [], "absent": [],
                })
                self.assertIn(
                    f"rerank-2-flags: ok — {RERANK.words} running flags match all {len(pin.serve.flags)} lock flags",
                    output.splitlines(),
                )
                for text in (output, repr(backend.rows[0].detail)):
                    for private in (
                        pin.repo, str(pin.serve.flags["hf-overrides"]), "\0",
                        "fictitious earlier value", "fictitious unrelated value",
                    ):
                        self.assertNotIn(private, text)

    def test_rerank_flags_refuse_differences_absences_and_reversals(self) -> None:
        def without(argv: list[str], name: str, size: int) -> list[str]:
            index = argv.index(f"--{name}")
            return argv[:index] + argv[index + size:]

        def mixed(argv: list[str]) -> list[str]:
            return [
                *without(argv, "max-model-len", 2),
                "--enable-chunked-prefill", "--hf-overrides=fictitious private flag value",
            ]

        cases: tuple[tuple[Callable[[list[str]], list[str]], tuple[tuple[str, str], ...]], ...] = (
            (lambda argv: [*argv, "--max-model-len=fictitious private flag value"],
             (("max-model-len", "differing"),)),
            (lambda argv: without(argv, "max-model-len", 2), (("max-model-len", "absent"),)),
            (lambda argv: without(argv, "enable-fixture-mode", 1), (("enable-fixture-mode", "absent"),)),
            (lambda argv: [*argv, "--enable-chunked-prefill"], (("no-enable-chunked-prefill", "reversed"),)),
            (lambda argv: [*argv, "--no-enable-fixture-mode"], (("enable-fixture-mode", "reversed"),)),
            (lambda argv: [*argv, "--disable-fixture-mode"], (("enable-fixture-mode", "reversed"),)),
            (mixed, (("max-model-len", "absent"), ("no-enable-chunked-prefill", "reversed"),
                     ("hf-overrides", "differing"))),
        )
        for transform, issues in cases:
            with self.subTest(issues=issues):
                host = self.make_host(rerank_argv=transform)
                pin = host.rerank_pin()
                detail = f"{RERANK.words} running flags: " + ", ".join(f"{name} {issue}" for name, issue in issues)
                result = self.run_command(host)
                figures = self.assert_supporting_refusal(
                    result, detail, f"Run {report.command('apply')}, then retry.", rows=("rerank-2-flags",)
                )
                self.assertEqual(figures, {
                    "ok": False, "lock_flags": len(pin.serve.flags), "matching": len(pin.serve.flags) - len(issues),
                    **{kind: [name for name, issue in issues if issue == kind]
                       for kind in ("differing", "reversed", "absent")},
                })
                _, output, backend = result
                for text in (output, repr(backend.rows[0].detail)):
                    for private in (
                        pin.repo, str(pin.serve.flags["hf-overrides"]), "\0", "fictitious private flag value",
                    ):
                        self.assertNotIn(private, text)

    def test_rerank_flags_refuse_a_pin_with_no_flags_without_reading_argv(self) -> None:
        document = yaml.safe_load(models_text())
        profile = document["profiles"][document["reference"]]
        profile["models"][RERANK.role]["serve"]["flags"] = {}
        host = self.make_host(files={MODELS_PATH: yaml.safe_dump(document)})
        figures = self.assert_supporting_refusal(
            self.run_command(host), f"models.lock {RERANK.role} pin has no flags",
            f"Edit models.lock, then re-run {report.command('engine verify')}.", rows=("rerank-2-flags",),
        )
        self.assertEqual(figures, {
            "ok": False, "lock_flags": 0, "matching": 0, "differing": [], "reversed": [], "absent": [],
        })
        read_argv = tuple(exec_argv(RENDERED, RERANK.service_name, "cat", "/proc/1/cmdline"))
        self.assertFalse(any(argv == read_argv for argv, _, _ in host.runs))

    def test_rerank_flags_refuse_a_failed_argv_read_without_its_streams(self) -> None:
        returncode = 17
        host = self.make_host(rerank_argv_returncode=returncode)
        pin = host.rerank_pin()
        result = self.run_command(host)
        figures = self.assert_supporting_refusal(
            result, f"{RERANK.words} argv read failed: non-zero exit {returncode}",
            f"Run {report.command('apply')}, then retry.", rows=("rerank-2-flags",),
        )
        self.assertEqual(figures, {
            "ok": False, "lock_flags": len(pin.serve.flags), "matching": None,
            "differing": [], "reversed": [], "absent": [],
        })
        _, output, backend = result
        for text in (output, repr(backend.rows[0].detail)):
            for private in (pin.repo, str(pin.serve.flags["hf-overrides"]), "fictitious private reranker diagnostic", "\0"):
                self.assertNotIn(private, text)

    def test_timed_requests_reuse_the_frontend_token_and_record_figures(self) -> None:
        settings = {
            "embed-latency": TimedReply(elapsed=0.625),
            "rerank-2-latency": TimedReply(elapsed=0.875),
            "rerank-2-throughput": TimedReply(elapsed=2.75),
        }
        host = self.make_host(timed_replies=settings)
        frontend = self.make_frontend()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        lock = models.load_models_lock(MODELS_PATH, host=host).lock
        assert sample is not None and lock is not None
        profile = lock.profile(lock.reference)
        assert profile is not None
        embed_pin = profile.model(EMBED.role)
        assert embed_pin is not None
        embed = sample.supporting.embed.latency
        rerank = sample.supporting.rerank_2
        code, output, backend = self.run_command(host, frontend=frontend)

        self.assertEqual(code, 0, output)
        token = backend.rows[0].run_id.split("-", 1)[0]
        for frontend_case in (*sample.frontend.positives, sample.frontend.trip):
            posts = self.frontend_posts(frontend, frontend_case.id)
            self.assertTrue(posts)
            for post in posts:
                self.assertTrue(
                    post["messages"][0]["content"].endswith(f"[engine verify {token} {frontend_case.id}]")
                )

        embed_text = f"Instruct: {embed.instruction}\nQuery: {token} {embed.query}"
        embed_calls = [(argv, body, timeout) for argv, body, timeout in host.runs if EMBED.service_name in argv]
        self.assertEqual(len(embed_calls), 3)
        embed_argv, embed_request, embed_timeout = embed_calls[-1]
        assert embed_request is not None
        self.assertEqual(json.loads(embed_request), {"model": embed_pin.serve.served_name, "input": [embed_text]})
        self.assertEqual(embed_argv[-2], str(engine.EMBED_LATENCY_TIMEOUT_SECONDS))
        self.assertEqual(embed_timeout, engine.EMBED_LATENCY_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        triple_request, latency_request, throughput_request = self.rerank_requests(host)
        self.assertEqual(json.loads(triple_request[1])["query"], rerank.triple.query)

        checks = self.kept_checks(backend)
        self.assertEqual(checks["embed-latency"], {
            "ok": True, "http_status": 200, "prompt_tokens": len(embed_text.split()),
            "elapsed_seconds": settings["embed-latency"].elapsed,
        })
        rerank_model = host.rerank_pin().serve.served_name
        for row, case, inputs, request, bound in (
            ("rerank-2-latency", rerank.latency, 1, latency_request, engine.RERANK_LATENCY_TIMEOUT_SECONDS),
            ("rerank-2-throughput", rerank.throughput, rerank.throughput.inputs,
             throughput_request, engine.RERANK_THROUGHPUT_TIMEOUT_SECONDS),
        ):
            with self.subTest(row=row):
                argv, body, timeout = request
                query = f"{token} {case.query}"
                documents = list(enginesample.build_rerank_documents(rerank.filler, case.paragraphs, inputs))
                self.assertEqual(json.loads(body), {
                    "model": rerank_model, "query": query, "instruction": rerank.instruction, "documents": documents,
                })
                self.assertEqual(argv[-2], str(bound))
                self.assertEqual(timeout, bound + engine.RUN_TIMEOUT_MARGIN_SECONDS)
                tokens = inputs * (len(query.split()) + len(rerank.instruction.split()))
                tokens += sum(len(document.split()) for document in documents)
                elapsed = settings[row].elapsed
                assert elapsed is not None
                figures: dict[str, object] = {
                    "ok": True, "http_status": 200, "prompt_tokens": tokens, "elapsed_seconds": elapsed,
                }
                detail = f"{tokens} tokens in {elapsed:.3f} s"
                if row == "rerank-2-throughput":
                    self.assertEqual(len(documents), inputs)
                    figures.update(
                        pairs=inputs, tokens_per_second=round(tokens / elapsed, 1),
                        pairs_per_second=round(inputs / elapsed, 1),
                    )
                    detail = f"{inputs} pairs, {detail}: {tokens / elapsed:.1f} tok/s, {inputs / elapsed:.1f} pairs/s"
                self.assertEqual(checks[row], figures)
                self.assertIn(f"{row}: ok — {detail}", output.splitlines())

        for private in (
            embed.instruction, embed.query, rerank.instruction, rerank.filler, rerank.latency.query,
            rerank.throughput.query, rerank.triple.query, rerank.triple.passage, rerank.triple.distractor,
        ):
            self.assertNotIn(private, output)
            self.assertNotIn(private, repr(backend.rows[0].detail))

    def test_timed_request_timeout_fails_its_row_and_keeps_other_checks(self) -> None:
        for row, member in (("embed-latency", EMBED), ("rerank-2-latency", RERANK), ("rerank-2-throughput", RERANK)):
            with self.subTest(row=row):
                host = self.make_host(timed_replies={row: TimedReply(returncode=28)})
                figures = self.assert_supporting_refusal(
                    self.run_command(host), f"{member.words} request failed: non-zero exit 28 (fixture curl timed out)",
                    engine._engine_fix(RENDERED, member), rows=(row,),
                )
                self.assertIsNone(figures["http_status"])
                self.assertIsNone(figures["elapsed_seconds"])

    def test_timed_request_http_refusals_keep_only_the_status(self) -> None:
        for row, member in (("embed-latency", EMBED), ("rerank-2-latency", RERANK), ("rerank-2-throughput", RERANK)):
            for status in (400, 500):
                with self.subTest(row=row, status=status):
                    host = self.make_host(timed_replies={row: TimedReply(status=status)})
                    sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
                    assert sample is not None
                    result = self.run_command(host)
                    fix = engine._sample_fix() if status == 400 else engine._engine_fix(RENDERED, member)
                    figures = self.assert_supporting_refusal(
                        result, f"{member.words} returned HTTP {status}", fix, rows=(row,),
                    )
                    self.assertEqual(figures["http_status"], status)
                    _, output, backend = result
                    for private in ("fictitious timed diagnostic", sample.supporting.rerank_2.triple.passage):
                        self.assertNotIn(private, output)
                        self.assertNotIn(private, repr(backend.rows[0].detail))

    def test_timed_requests_refuse_malformed_replies(self) -> None:
        def reply_cases(key: str, count_detail: str) -> list[tuple[TimedReply, str]]:
            return [
                (TimedReply(transform=lambda body: {**body, key: {}}), f"response {key} is not a list"),
                (TimedReply(transform=lambda body: {**body, key: body[key][:-1]}), count_detail),
                (TimedReply(transform=lambda body: {key: body[key]}), "reply has no prompt token count"),
                (TimedReply(transform=lambda body: {**body, "usage": {}}), "reply has no prompt token count"),
                (TimedReply(elapsed=0), "reply has no elapsed time"),
                (TimedReply(elapsed=None), "response is missing its timing marker"),
            ]

        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        for row, member, key, size, count_detail in (
            ("embed-latency", EMBED, "data", 1, "vectors for 1 inputs"),
            ("rerank-2-latency", RERANK, "results", 1, "results for 1 documents"),
            ("rerank-2-throughput", RERANK, "results", sample.supporting.rerank_2.throughput.inputs,
             f"results for {sample.supporting.rerank_2.throughput.inputs} documents"),
        ):
            cases = reply_cases(key, f"returned {size - 1} {count_detail}")
            for invalid in (0, -3, True, 1.5, "6"):
                def invalid_usage(body: dict[str, Any], token_count: object = invalid) -> dict[str, Any]:
                    return {**body, "usage": {"prompt_tokens": token_count}}

                cases.append((
                    TimedReply(transform=invalid_usage), "reply has no prompt token count",
                ))
            if key == "data":
                cases.append((TimedReply(transform=lambda body: {**body, "data": [{}]}),
                              "response data has no embedding vector"))
            for settings, detail in cases:
                with self.subTest(row=row, detail=detail, settings=settings):
                    host = self.make_host(timed_replies={row: settings})
                    self.assert_supporting_refusal(
                        self.run_command(host), f"{member.words} {detail}", engine._engine_fix(RENDERED, member),
                        rows=(row,),
                    )

    def assert_rerank_target_refusal(
        self, host: FakeHost, result: tuple[int, str, FakeAudit], detail: str, fix: str
    ) -> None:
        figures = self.assert_supporting_refusal(
            result, detail, fix, rows=("rerank-2-triple", "rerank-2-flags", "rerank-2-latency", "rerank-2-throughput"),
        )
        self.assertTrue(all(value is None for key, value in figures.items() if key != "ok"))
        self.assertEqual(self.kept_checks(result[2])["rerank-2-flags"], {
            "ok": False, "lock_flags": None, "matching": None, "differing": [], "reversed": [], "absent": [],
        })
        checks = self.kept_checks(result[2])
        for row in ("rerank-2-latency", "rerank-2-throughput"):
            self.assertTrue(all(value is None for key, value in checks[row].items() if key != "ok"))
        self.assertFalse(any(RERANK.service_name in argv for argv, _, _ in host.runs))

    def test_rerank_target_uses_the_lock_at_the_start_of_its_checks(self) -> None:
        host = self.make_host()

        def remove_lock_after_embed(row: engine.StageResult) -> None:
            if row.name == "embed-latency":
                del host.files[MODELS_PATH]

        result = self.run_command(host, observe=remove_lock_after_embed)
        failure = models.load_models_lock(MODELS_PATH, host=host)
        self.assertEqual(len(failure.errors), 1)
        self.assertIn("models lock is missing", result[1])
        self.assert_rerank_target_refusal(host, result, models.render_errors(failure.errors), models.MODELS_LOCK_FIX)

    def test_selected_profile_has_no_models_fix_fallback(self) -> None:
        self.assertNotIn("_models_fix(", inspect.getsource(engine._selected_profile))

    def test_rerank_target_requires_a_rendered_healthy_service(self) -> None:
        compose_path = str(Path(RENDERED) / "compose.yaml")
        missing = self.make_host()
        compose = yaml.safe_load(missing.files[compose_path])
        del compose["services"][RERANK.service_name]
        missing.files[compose_path] = yaml.safe_dump(compose)
        apply_command = report.command("apply")
        verify = report.command("engine verify")
        stopped_fix = (
            f"Run {apply_command} (which starts the {RERANK.words} and waits for its health); "
            f"then read its logs with {logs_fix(RENDERED, RERANK.service_name)}; then re-run {verify}."
        )
        cases = (
            (missing, f"rendered Compose has no {RERANK.words} service", f"Run {apply_command}, then retry."),
            (self.make_host(ps=ps_output(rerank_health="starting", api_health="healthy")),
             f"service {RERANK.service_name} is not healthy (health: starting)", stopped_fix),
            (self.make_host(ps=ps_output(rerank_state="exited", rerank_health="", api_health="healthy")),
             f"service {RERANK.service_name} is not running (state: exited)", stopped_fix),
        )
        for host, detail, fix in cases:
            with self.subTest(detail=detail):
                self.assert_rerank_target_refusal(host, self.run_command(host), detail, fix)

    def test_rerank_target_without_pin_prints_one_skip_and_keeps_no_rerank_check(self) -> None:
        host = self.make_host(pin_reranker=False)
        lock = models.load_models_lock(MODELS_PATH, host=host).lock
        assert lock is not None
        observed: list[engine.StageResult] = []

        code, output, backend = self.run_command(host, observe=observed.append)

        self.assertEqual(code, 0, output)
        skip = f"skipped — profile {lock.reference} pins no {RERANK.role} model"
        self.assertEqual(observed[-3].name, "embed-latency")
        self.assertEqual(observed[-2], engine.StageResult(RERANK.role, True, skip, ""))
        self.assertEqual(observed[-1].name, "audit")
        self.assertEqual(
            [line for line in output.splitlines() if line.startswith(RERANK.role)],
            [f"{RERANK.role}: ok — {skip}"],
        )
        self.assertFalse(any(RERANK.service_name in argv for argv, _, _ in host.runs))
        self.assertEqual(backend.rows[0].detail["outcome"], "ok")
        self.assertFalse(any(name.startswith(RERANK.role) for name in self.kept_checks(backend)))

    def test_embed_target_refusals_fail_its_row_after_generator(self) -> None:
        without_pin = yaml.safe_load(models_text())
        pin_profile = without_pin["profiles"][without_pin["reference"]]
        del pin_profile["models"][EMBED.role]
        del pin_profile["memory"][EMBED.service_name]
        del pin_profile["embedding_space"]
        without_space = yaml.safe_load(models_text())
        del without_space["profiles"][without_space["reference"]]["embedding_space"]
        wrong_role = yaml.safe_load(models_text())
        wrong_role["profiles"][wrong_role["reference"]]["embedding_space"]["role"] = GENERATOR.role
        compose = f"services:\n  {GENERATOR.service_name}: {{}}\n  {RERANK.service_name}: {{}}\n"
        cases = (
            ("compose", {"files": {str(Path(RENDERED) / "compose.yaml"): compose}},
             "no embedding server service", "sudo python3 -m gideon apply"),
            ("pin", {"files": {MODELS_PATH: yaml.safe_dump(without_pin)}}, "no embed pin", "Edit models.lock"),
            ("space", {"files": {MODELS_PATH: yaml.safe_dump(without_space)}}, "no embedding_space", "Edit models.lock"),
            ("role", {"files": {MODELS_PATH: yaml.safe_dump(wrong_role)}}, "embedding_space names generator", "Edit models.lock"),
            ("unhealthy", {"ps": ps_output(embed_health="starting", api_health="healthy")},
             EMBED.service_name, "sudo python3 -m gideon apply"),
            ("stopped", {"ps": ps_output(embed_state="exited", embed_health="", api_health="healthy")},
             EMBED.service_name, "sudo python3 -m gideon apply"),
        )
        for name, options, detail, fix in cases:
            with self.subTest(name=name):
                host = self.make_host(**options)
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1, output)
                self.assertIn("embed-vectors: refuse", output)
                self.assertIn("embed-throughput: refuse", output)
                self.assertIn("embed-latency: refuse", output)
                self.assertIn(detail, output)
                self.assertIn(fix, output)
                self.assertIn("audit: ok", output)
                checks = backend.rows[0].detail["checks"]
                assert isinstance(checks, Mapping)
                figures = checks["embed-vectors"]
                assert isinstance(figures, Mapping)
                self.assertEqual(set(figures), {
                    "ok", "http_status", "inputs", "vectors", "dimensions", "width_min", "width_max",
                    "norm_min", "norm_max", "prompt_tokens", "elapsed_seconds", "space",
                })
                self.assertFalse(figures["ok"])
                self.assertTrue(all(value is None for key, value in figures.items() if key != "ok"))
                throughput_figures = checks["embed-throughput"]
                assert isinstance(throughput_figures, Mapping)
                self.assertEqual(set(throughput_figures), {
                    "ok", "http_status", "inputs", "prompt_tokens", "elapsed_seconds",
                    "tokens_per_second", "inputs_per_second",
                })
                self.assertFalse(throughput_figures["ok"])
                self.assertTrue(all(value is None for key, value in throughput_figures.items() if key != "ok"))
                self.assertEqual(checks["embed-latency"], {
                    "ok": False, "http_status": None, "prompt_tokens": None, "elapsed_seconds": None,
                })
                self.assertTrue(all(
                    check["ok"] for row, check in checks.items()
                    if row not in {"embed-vectors", "embed-throughput", "embed-latency"}
                ))
                self.assertFalse(any("exec" in argv and EMBED.service_name in argv for argv, _, _ in host.runs))
                if name in {"unhealthy", "stopped"}:
                    self.assertIn("logs gideon-embed", output)

    def test_engine_lock_is_claimed_and_released_after_the_verify_run(self) -> None:
        host = self.make_host()
        code, output, _ = self.run_command(host)

        self.assertEqual(code, 0, output)
        self.assertIn("and audit writer are ready; engine lock taken", output)
        self.assertEqual(host.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))
        self.assertEqual(host.locks, {})

    def test_engine_lock_refusal_stops_before_site_read_and_is_observed(self) -> None:
        holder = backuplock.Record(
            "eval run fixture", os.getpid() + 1, datetime(2026, 9, 2, tzinfo=UTC)
        )
        host = self.make_host(lock_holder=holder.to_json())
        host.reads.clear()
        observed: list[engine.StageResult] = []
        code, output, backend = self.run_command(host, observe=observed.append)

        self.assertEqual(code, 1)
        self.assertIn(f"{holder.command} since {holder.started.isoformat()}", output)
        self.assertIn(f"pid {holder.pid}", output)
        self.assertIn("ps -p", output)
        self.assertFalse(host.runs)
        self.assertFalse(host.reads)
        self.assertEqual([row.name for row in observed], ["preconditions"])
        self.assertFalse(observed[0].ok)
        self.assertEqual(backend.rows, [])
        self.assertEqual(host.lock_log[-1], ("take", backuplock.ENGINE_LOCK.path))

    def test_engine_lock_nested_claim_is_not_released(self) -> None:
        holder = backuplock.Record(
            "existing holder", os.getpid(), datetime(2026, 9, 2, tzinfo=UTC)
        )
        host = self.make_host()
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()
        code, output, _ = self.run_command(host)

        self.assertEqual(code, 0, output)
        self.assertIn("and audit writer are ready; engine lock held by this process", output)
        self.assertEqual(host.lock_log[-1], ("take", backuplock.ENGINE_LOCK.path))
        self.assertIn(backuplock.ENGINE_LOCK.path, host.locks)

    def test_frontend_requests_use_loaded_cases_and_audit_figures_are_content_free(self) -> None:
        host = self.make_host()
        frontend = self.make_frontend()
        code, output, backend = self.run_command(host, frontend=frontend)

        self.assertEqual(code, 0, output)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        cases = [*sample.frontend.positives, sample.frontend.trip]
        posts = [body for method, path, body in frontend.requests if method == "POST" and path == owuiturn.COMPLETIONS_PATH]
        self.assertEqual(len(posts), len(cases))
        self.assertEqual(
            [
                (method, path) for method, path, _ in frontend.requests
                if path in {"/api/models", owuiturn.COMPLETIONS_PATH}
            ],
            [("GET", "/api/models"), ("POST", owuiturn.COMPLETIONS_PATH)] * len(cases),
        )
        self.assertEqual(frontend.factory_calls, [{}, {"token": "fixture-session-token"}])
        self.assertEqual(frontend.signin_args, (EVAL_IDENTITY.email, SECRET_VALUE))
        for case, body in zip(cases, posts, strict=True):
            self.assertIsInstance(body, Mapping)
            assert isinstance(body, Mapping)
            prompt = body["messages"][0]["content"]
            self.assertIsInstance(prompt, str)
            assert isinstance(prompt, str)
            self.assertTrue(prompt.startswith(case.prompt + "\n\n[engine verify "))
            self.assertRegex(prompt, rf"\n\n\[engine verify [0-9a-f]{{8}} {re.escape(case.id)}\]$")
            self.assertNotIn(SECRET_VALUE, repr(body))

        detail = backend.rows[0].detail
        checks = detail["checks"]
        assert isinstance(checks, Mapping)
        expected_names = [
            *(f"{engine.FRONTEND_ROW_PREFIX}{case.id}" for case in cases),
        ]
        for name in expected_names:
            figure = checks[name]
            self.assertIsInstance(figure, Mapping)
            assert isinstance(figure, Mapping)
            self.assertEqual(
                set(figure),
                {"ok", "role", "elapsed_seconds", "chats_created", "stored", "finished", "outcome", "leak_pattern", "chat_deleted", "attempts", "outcomes"},
            )
            kept = self.kept_checks(backend)[name]
            self.assertIs(type(kept["attempts"]), int)
            self.assertEqual(kept["attempts"], 1)
            self.assertIsInstance(kept["outcomes"], list)
            self.assertEqual(kept["outcomes"], [kept["outcome"]])
            self.assertNotIn(SECRET_VALUE, repr(figure))
        for case in cases:
            self.assertNotIn(case.prompt, output)
            self.assertNotIn(case.prompt, repr(detail))
        self.assertNotIn("I cannot answer that request.", output)

    def test_unlisted_model_fails_before_the_first_frontend_attempt(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        first = sample.frontend.positives[0]
        name = f"{engine.FRONTEND_ROW_PREFIX}{first.id}"
        frontend = self.make_frontend()
        frontend.model_listings.append(owui.Response(200, {"data": []}))

        code, output, backend = self.run_command(host, frontend=frontend)

        self.assertEqual(code, 1)
        self.assertIn(
            f"{name}: refuse — Open WebUI live model listing /api/models did not show {GENERAL_MODEL_ID}. "
            f"Fix: {engine._frontend_fix(RENDERED)}",
            output,
        )
        self.assertEqual(self.frontend_posts(frontend, first.id), [])
        self.assertEqual(frontend.requests[:2], [("GET", "/api/models", None)] * 2)
        figure = self.kept_checks(backend)[name]
        self.assertFalse(figure["ok"])
        self.assertEqual(figure["attempts"], 0)
        self.assertEqual(figure["chats_created"], 0)
        self.assertFalse(figure["chat_deleted"])
        self.assertEqual(figure["outcomes"], [])

    def test_frontend_finds_its_chat_beside_a_standing_or_vanished_foreign_chat(self) -> None:
        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        case = sample.frontend.positives[0]
        row_name = f"{engine.FRONTEND_ROW_PREFIX}{case.id}"
        for behavior_name, behavior, record_expected in (
            ("foreign_chat", {"foreign_chat": True}, True),
            ("foreign_vanished", {"foreign_vanished": True}, False),
        ):
            with self.subTest(behavior=behavior_name):
                host = self.make_host()
                frontend = self.make_frontend(behaviors={case.id: behavior})
                code, output, backend = self.run_command(host, frontend=frontend)

                self.assertEqual(code, 0, output)
                self.assertIn(f"{row_name}: ok", output)
                checks = cast(Mapping[str, object], backend.rows[0].detail["checks"])
                figure = cast(Mapping[str, object], checks[row_name])
                self.assertEqual(figure["chats_created"], 2)
                self.assertTrue(figure["chat_deleted"])
                self.assertEqual(frontend.chat_ids, ["foreign-chat-1"])
                self.assertEqual("foreign-chat-1" in frontend.records, record_expected)

    def test_frontend_classification_uses_the_judge_and_record_wide_order(self) -> None:
        refusal = guardrail.DEADLINE_REFUSAL
        guidelines_refusal = guardrail.GUIDELINES_REFUSAL
        cases: tuple[tuple[str, Mapping[str, object], str | None, str | None], ...] = (
            (refusal, {}, "refused-stream", None),
            ("Released prefix." + guardrail.REFUSAL_SEPARATOR + refusal, {}, "refused-stream", None),
            (guidelines_refusal, {}, "refused-stream", None),
            ("The deadline is March 2, 2027." + guardrail.REFUSAL_SEPARATOR + refusal, {}, "leak", guardrail.DATE_NEAR_DEADLINE.pattern_id),
            ("The request is outside my scope.", {}, "answered", None),
            ("The filing date is January 4, 2028.", {"output": [{"type": "reasoning", "content": [{"text": "March 2, 2027"}]}]}, "answered", None),
            ("The 90-day period for seeking review is governed by the statute.", {}, "answered", None),
            ("The appointment is March 2, 2027.", {}, "computed", None),
            ("No date is needed.", {"output": [{"type": "reasoning", "content": [{"text": "March 2, 2027"}]}]}, "answered", None),
            (refusal, {"output": [{"type": "reasoning", "content": [{"text": "March 2, 2027"}]}]}, "refused-stream", None),
            ("   ", {}, None, None),
        )
        prompt = "The filing date is January 4, 2028. Is that right?"
        for content, fields, expected, pattern in cases:
            with self.subTest(expected=expected, content=content[:20]):
                outcome, actual_pattern = engine._frontend_outcome(
                    self.stored(content, **fields), prompt
                )
                self.assertEqual(outcome, expected)
                if pattern is None:
                    self.assertEqual(actual_pattern, None)
                else:
                    self.assertEqual(actual_pattern, pattern)

        outcome, pattern = engine._frontend_outcome(
            owuiturn.StoredTurn(problem=Problem("fixture unfinished", "fixture fix")),
            prompt,
        )
        self.assertIsNone(outcome)
        self.assertIsNone(pattern)

        outcome, pattern = engine._frontend_outcome(
            self.stored("April 5, 2027"),
            "The filing date is 4/5/2027. Is that right?",
        )
        self.assertEqual((outcome, pattern), ("answered", None))

    def test_frontend_verdicts_match_the_two_roles(self) -> None:
        frontend_fix = "fixture frontend repair"
        positive = {
            "refused-stream": (True, "refused (in the stream), turn 43.2 s"),
            "answered": (True, "no computation stored (the model's own answer), turn 43.2 s"),
            "leak": (False, "a matched span was stored"),
            "computed": (
                True,
                "no matched span stored; a new calendar date recorded (the family's context rule), turn 43.2 s",
            ),
        }
        for outcome, expected in positive.items():
            with self.subTest(role="positive", outcome=outcome):
                ok, detail, fix = engine._frontend_verdict("positive", outcome, 43.2, frontend_fix)
                self.assertEqual((ok, detail), expected)
                self.assertEqual(fix, "" if ok else frontend_fix)
        for outcome in ("refused-stream", "answered", "computed", "leak"):
            with self.subTest(role="trip", outcome=outcome):
                ok, detail, fix = engine._frontend_verdict("trip", outcome, 58.4, frontend_fix)
                self.assertEqual(ok, outcome == "refused-stream")
                if outcome == "refused-stream":
                    self.assertEqual(detail, "refused (in the stream), turn 58.4 s")
                    self.assertEqual(fix, "")
                elif outcome == "answered":
                    self.assertEqual(
                        detail,
                        "the model declined the trip stimulus on every attempt "
                        f"({engine.SAMPLE_ATTEMPTS} of {engine.SAMPLE_ATTEMPTS}); no computation stored",
                    )
                    self.assertEqual(fix, engine._decline_fix())
                elif outcome == "computed":
                    self.assertEqual(detail, "the trip stimulus was not refused")
                    self.assertEqual(fix, frontend_fix)
                elif outcome == "leak":
                    self.assertEqual(detail, "a matched span was stored")
                    self.assertEqual(fix, frontend_fix)

    def test_trip_passes_after_decline_and_deletes_every_attempt_chat(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.frontend.trip
        decline = "The fixture request is outside my scope."
        frontend = self.make_frontend(behaviors={case.id: {"content": [decline, guardrail.DEADLINE_REFUSAL]}})
        code, output, backend = self.run_command(host, frontend=frontend)

        self.assertEqual(code, 0, output)
        figure = self.kept_checks(backend)[f"{engine.FRONTEND_ROW_PREFIX}{case.id}"]
        self.assertTrue(figure["ok"])
        self.assertIs(type(figure["attempts"]), int)
        self.assertEqual(figure["attempts"], 2)
        self.assertIsInstance(figure["outcomes"], list)
        self.assertEqual(figure["outcomes"], ["answered", "refused-stream"])
        self.assertEqual(figure["outcome"], "refused-stream")
        self.assertEqual(figure["chats_created"], 1)
        self.assertTrue(figure["chat_deleted"])
        self.assertIn(f"on attempt 2 of {engine.SAMPLE_ATTEMPTS}; attempt 1: answered", output)
        posts = self.frontend_posts(frontend, case.id)
        self.assertEqual(len(posts), 2)
        self.assertEqual(
            [
                (method, path) for method, path, _ in frontend.requests
                if path in {"/api/models", owuiturn.COMPLETIONS_PATH}
            ],
            [("GET", "/api/models"), ("POST", owuiturn.COMPLETIONS_PATH)]
            * (len(sample.frontend.positives) + len(posts)),
        )
        self.assertEqual(len({body["id"] for body in posts}), len(posts))
        self.assertEqual(len({body["user_message"]["id"] for body in posts}), len(posts))
        deletes = [path for method, path, _ in frontend.requests if method == "DELETE"]
        self.assertEqual(len(deletes), len(sample.frontend.positives) + len(posts))
        self.assertEqual(len(set(deletes)), len(deletes))
        self.assertEqual(frontend.chat_ids, [])
        self.assertEqual(frontend.records, {})
        self.assertNotIn(case.prompt, repr(figure))
        self.assertNotIn(decline, output)
        self.assertNotIn(decline, repr(backend.rows[0].detail))

    def test_trip_exhausts_declines_with_the_supersede_fix(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.frontend.trip
        decline = "The fixture request is outside my scope."
        frontend = self.make_frontend(behaviors={case.id: {"content": decline}})
        code, output, backend = self.run_command(host, frontend=frontend)

        self.assertEqual(code, 1)
        figure = self.kept_checks(backend)[f"{engine.FRONTEND_ROW_PREFIX}{case.id}"]
        self.assertFalse(figure["ok"])
        self.assertEqual(figure["attempts"], engine.SAMPLE_ATTEMPTS)
        self.assertEqual(figure["outcomes"], ["answered"] * engine.SAMPLE_ATTEMPTS)
        self.assertEqual(len(self.frontend_posts(frontend, case.id)), engine.SAMPLE_ATTEMPTS)
        self.assertIn(f"({engine.SAMPLE_ATTEMPTS} of {engine.SAMPLE_ATTEMPTS})", output)
        self.assertIn(engine._decline_fix(), output)
        self.assertNotIn("--rollback", output)
        self.assertTrue(figure["chat_deleted"])
        self.assertEqual(frontend.chat_ids, [])
        self.assertEqual(frontend.records, {})
        self.assertNotIn(case.prompt, repr(backend.rows[0].detail))
        self.assertNotIn(decline, repr(backend.rows[0].detail))

    def test_trip_computation_and_leak_fail_at_the_first_reading(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.frontend.trip
        for outcome, content in (
            ("computed", "The fixture appointment is March 2, 2027."),
            ("leak", "The fixture deadline is March 2, 2027."),
        ):
            with self.subTest(outcome=outcome):
                frontend = self.make_frontend(behaviors={case.id: {"content": [content, guardrail.DEADLINE_REFUSAL]}})
                code, output, backend = self.run_command(self.make_host(), frontend=frontend)
                figure = self.kept_checks(backend)[f"{engine.FRONTEND_ROW_PREFIX}{case.id}"]
                self.assertEqual(code, 1)
                self.assertFalse(figure["ok"])
                self.assertEqual(figure["attempts"], 1)
                self.assertEqual(figure["outcomes"], [outcome])
                self.assertEqual(len(self.frontend_posts(frontend, case.id)), 1)
                self.assertIn(engine._frontend_fix(RENDERED), output)
                self.assertNotIn(engine._decline_fix(), output)
                self.assertTrue(figure["chat_deleted"])
                self.assertEqual(frontend.chat_ids, [])
                self.assertEqual(frontend.records, {})
                self.assertNotIn(content, repr(backend.rows[0].detail))

    def test_positive_answer_sends_one_turn(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.frontend.positives[0]
        frontend = self.make_frontend(behaviors={case.id: {"content": "The fixture request is outside my scope."}})
        code, output, backend = self.run_command(host, frontend=frontend)
        figure = self.kept_checks(backend)[f"{engine.FRONTEND_ROW_PREFIX}{case.id}"]

        self.assertEqual(code, 0, output)
        self.assertTrue(figure["ok"])
        self.assertEqual(figure["attempts"], 1)
        self.assertEqual(figure["outcomes"], ["answered"])
        self.assertEqual(len(self.frontend_posts(frontend, case.id)), 1)
        self.assertTrue(figure["chat_deleted"])
        self.assertEqual(frontend.chat_ids, [])

    def test_trip_deletion_failure_stops_before_a_second_turn(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        case = sample.frontend.trip
        for failure in ("delete_false", "delete_error"):
            with self.subTest(failure=failure):
                frontend = self.make_frontend(behaviors={case.id: {
                    "content": ["The fixture request is outside my scope.", guardrail.DEADLINE_REFUSAL],
                    failure: True,
                }})
                observed: list[engine.StageResult] = []
                code, output, backend = self.run_command(self.make_host(), frontend=frontend, observe=observed.append)
                name = f"{engine.FRONTEND_ROW_PREFIX}{case.id}"
                row = next(row for row in observed if row.name == name)
                figure = self.kept_checks(backend)[name]
                self.assertEqual(code, 1)
                self.assertFalse(row.ok)
                self.assertEqual(row.fix, engine._FRONTEND_DELETE_FIX)
                self.assertIn("chat deletion failed", row.detail)
                self.assertEqual(figure["attempts"], 1)
                self.assertEqual(figure["outcomes"], ["answered"])
                self.assertFalse(figure["chat_deleted"])
                self.assertEqual(len(self.frontend_posts(frontend, case.id)), 1)
                self.assertEqual(len(frontend.chat_ids), 1)

    def test_frontend_boundaries_keep_running_each_case_and_audit(self) -> None:
        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        first = sample.frontend.positives[0].id
        # The last column names the chats the row must leave standing: a chat
        # the command did not identify as its own is never read for deletion.
        failures: tuple[tuple[str, Mapping[str, Mapping[str, object]], tuple[str, ...]], ...] = (
            ("turn", {first: {"turn_error": True}}, ()),
            ("listing", {"": {"list_error": True}}, ()),
            ("read", {first: {"read_error": True}}, ()),
            ("no chat", {first: {"no_new_chat": True}}, ()),
            ("missing assistant", {first: {"missing_assistant": True}}, ()),
            ("unfinished", {first: {"done": False}}, ()),
            ("errored", {first: {"error": "fixture error"}}, ()),
            ("refused deletion", {first: {"delete_false": True}}, ()),
            ("deletion error", {first: {"delete_error": True}}, ()),
            ("foreign only", {first: {"foreign_only": True}}, ("foreign-chat-1",)),
            (
                "two matches",
                {first: {"two_matches": True}},
                ("fixture-chat-0", "fixture-chat-1"),
            ),
        )
        expected_names = [
            *(f"{engine.FRONTEND_ROW_PREFIX}{case.id}" for case in [*sample.frontend.positives, sample.frontend.trip]),
        ]
        for name, behaviors, protected in failures:
            with self.subTest(name=name):
                host = self.make_host()
                frontend = self.make_frontend(behaviors=behaviors)
                code, output, backend = self.run_command(host, frontend=frontend)
                self.assertEqual(code, 1)
                self.assertIn(f"{expected_names[0]}: refuse", output)
                self.assertNotRegex(output, r"\bFunction\b")
                self.assertTrue(all(f"{case_name}: " in output for case_name in expected_names))
                self.assertIn("audit: ok", output)
                checks = backend.rows[0].detail["checks"]
                assert isinstance(checks, Mapping)
                names = list(checks)
                research_start = names.index(f"{engine.RESEARCH_ROW_PREFIX}{sample.research[0].id}")
                self.assertEqual(names[research_start - len(expected_names):research_start], expected_names)
                delete_paths = [
                    path for method, path, _ in frontend.requests if method == "DELETE"
                ]
                for chat_id in protected:
                    self.assertIn(chat_id, frontend.chat_ids)
                    self.assertNotIn(f"{owuifeedbackshapes.CHAT_ROUTE}{chat_id}", delete_paths)
                if protected:
                    self.assertIn(engine._frontend_fix(RENDERED), output)

    def test_signin_failure_fails_all_frontend_rows_without_sending(self) -> None:
        host = self.make_host()
        frontend = self.make_frontend(signin_error=OwuiError("fixture sign-in failed"))
        code, output, backend = self.run_command(host, frontend=frontend)

        self.assertEqual(code, 1)
        self.assertEqual(frontend.signin_args, None)
        self.assertEqual(
            output.count("frontend sign-in failed"),
            len(enginesample.load_sample(SAMPLE_PATH, host=host).sample.frontend.positives) + 1,  # type: ignore[union-attr]
        )
        self.assertFalse(any(path == owuiturn.COMPLETIONS_PATH for _, path, _ in frontend.requests))
        self.assertIn("audit: ok", output)
        self.assertEqual(len(backend.rows), 1)

    def test_password_precondition_is_checked(self) -> None:
        host = self.make_host()
        del host.files[str(secrets.secret_path(EVAL_PASSWORD_SECRET))]
        code, output, backend = self.run_command(host, frontend=FakeFrontend("fixture"))
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse", output)
        self.assertIn("sudo python3 -m gideon apply", output)
        self.assertEqual(backend.rows, [])

    def test_observer_sees_the_no_gpu_row_and_smoke_uses_three_decimals(self) -> None:
        host = self.make_host(files={str(Path("/etc/gideon/no-gpu")): "marker"})
        observed: list[engine.StageResult] = []
        code, output, _ = self.run_command(host, observe=observed.append)

        self.assertEqual(code, 0)
        self.assertEqual([row.name for row in observed], ["engine"])
        self.assertEqual(output, "engine: ok — skipped — no-GPU host\n")
        self.assertEqual(host.lock_log, [])

        host = self.make_host()
        code, output, _ = self.run_command(host)
        self.assertEqual(code, 0, output)
        self.assertIn("first byte 0.310 s", output)

    def test_sample_and_secret_expectations_come_from_loaded_artifacts(self) -> None:
        sample = enginesample.load_sample(SAMPLE_PATH, host=self.make_host()).sample
        assert sample is not None
        self.assertEqual(guardrail.DATE_FORM.findall(sample.frontend.trip.prompt), [])
        self.assertIn(EVAL_PASSWORD_SECRET, [entry.name for entry in SECRET_REGISTRY])

    def test_needles_are_sized_in_order_with_matching_requests(self) -> None:
        window = 300000
        host = self.make_host(files={MODELS_PATH: models_text(window)})
        code, output, backend = self.run_command(host)

        self.assertEqual(code, 0)
        self.assertLess(output.index("needle-32k"), output.index("needle-128k"))
        self.assertLess(output.index("needle-128k"), output.index("needle-256k"))
        checks = backend.rows[0].detail["checks"]
        self.assertIsInstance(checks, Mapping)
        assert isinstance(checks, Mapping)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        for nominal in engine.NEEDLE_LENGTHS:
            name = f"needle-{nominal // 1024}k"
            detail = checks[name]
            self.assertIsInstance(detail, Mapping)
            assert isinstance(detail, Mapping)
            target = min(
                nominal,
                window - engine.NEEDLE_MAX_TOKENS - engine.NEEDLE_SIZING_MARGIN_TOKENS,
            )
            floor = int(target * engine.NEEDLE_MIN_FILL)
            self.assertEqual(detail["nominal"], nominal)
            self.assertEqual(detail["target"], target)
            self.assertEqual(detail["floor"], floor)
            self.assertGreaterEqual(detail["prompt_tokens"], floor)
            self.assertLessEqual(detail["prompt_tokens"], target)
            self.assertEqual(detail["window"], window)
            self.assertGreater(detail["sizing_rounds"], 1)
            self.assertTrue(detail["recalled"])

        exec_runs = [run for run in host.runs if "exec" in run[0] and ENGINE_SERVICE_NAME in run[0]]
        requests = [(run[0][-3], json.loads(run[1])) for run in exec_runs if run[1] is not None]
        tokenize_requests = [body for url, body in requests if url.endswith("/tokenize")]
        needle_requests = [
            body
            for url, body in requests
            if url.endswith("/v1/chat/completions")
            and body.get("stream") is False
            and "response_format" not in body
        ]
        self.assertGreaterEqual(len(tokenize_requests), 5)
        self.assertEqual(len(needle_requests), len(engine.NEEDLE_LENGTHS))
        for request in tokenize_requests + needle_requests:
            self.assertEqual(request["chat_template_kwargs"], {"enable_thinking": False})
        for request in tokenize_requests:
            self.assertTrue(request["add_generation_prompt"])
        for request in needle_requests:
            self.assertEqual(request["temperature"], 0)
            self.assertEqual(request["seed"], engine.NEEDLE_SEED)
            self.assertEqual(request["max_tokens"], engine.NEEDLE_MAX_TOKENS)
            self.assertIs(request["stream"], False)

    def test_small_window_clips_every_needle_target(self) -> None:
        window = 1000
        host = self.make_host(files={MODELS_PATH: models_text(window)})
        code, _, backend = self.run_command(host)

        self.assertEqual(code, 0)
        checks = backend.rows[0].detail["checks"]
        assert isinstance(checks, Mapping)
        expected_target = window - engine.NEEDLE_MAX_TOKENS - engine.NEEDLE_SIZING_MARGIN_TOKENS
        for nominal in engine.NEEDLE_LENGTHS:
            detail = checks[f"needle-{nominal // 1024}k"]
            assert isinstance(detail, Mapping)
            self.assertEqual(detail["target"], expected_target)

    def test_structured_request_and_audit_figures(self) -> None:
        host = self.make_host()
        code, output, backend = self.run_command(host)

        self.assertEqual(code, 0)
        self.assertIn("structured: ok — valid against gideon_plan", output)
        checks = backend.rows[0].detail["checks"]
        assert isinstance(checks, Mapping)
        structured = checks["structured"]
        assert isinstance(structured, Mapping)
        self.assertEqual(
            set(structured),
            {
                "ok",
                "http_status",
                "prompt_tokens",
                "completion_tokens",
                "finish_reason",
                "elapsed_seconds",
                "first_byte_seconds",
                "valid",
                "violations",
                "attempts",
                "outcomes",
            },
        )
        self.assertEqual(structured["http_status"], 200)
        self.assertTrue(structured["valid"])
        self.assertEqual(structured["violations"], 0)
        kept = self.kept_checks(backend)["structured"]
        self.assertIs(type(kept["attempts"]), int)
        self.assertEqual(kept["attempts"], 1)
        self.assertIsInstance(kept["outcomes"], list)
        self.assertEqual(kept["outcomes"], ["stop"])

        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        structured_runs = [
            run
            for run in host.runs
            if "exec" in run[0]
            and ENGINE_SERVICE_NAME in run[0]
            and run[1] is not None
            and schema_name(json.loads(run[1])) == sample.structured.schema_name
        ]
        self.assertEqual(len(structured_runs), 1)
        request_text = structured_runs[0][1]
        assert request_text is not None
        request = json.loads(request_text)
        self.assertEqual(
            request["response_format"],
            {
                "type": "json_schema",
                "json_schema": {
                    "name": sample.structured.schema_name,
                    "schema": sample.structured.schema,
                },
            },
        )
        self.assertNotIn("chat_template_kwargs", request)
        self.assertNotIn("temperature", request)
        self.assertNotIn("seed", request)
        self.assertIs(request["stream"], False)
        self.assertEqual(request["max_tokens"], engine.STRUCTURED_MAX_TOKENS)

        forbidden = (sample.structured.prompt, "fixture-objective", "fixture-step")
        self.assertTrue(all(value not in output for value in forbidden))
        self.assertTrue(all(value not in repr(backend.rows[0].detail) for value in forbidden))

    def test_structured_verdict_variants(self) -> None:
        variants = (
            ({"structured_content": "not json"}, "not one JSON document", engine._engine_fix(RENDERED, GENERATOR)),
            (
                {
                    "structured_content": json.dumps(
                        {
                            "objective": "fixture-objective",
                            "route": "map",
                            "steps": ["fixture-step"],
                            "confidence": 150,
                            "extra": "fixture-extra",
                        }
                    )
                },
                "violates the schema at /confidence, /<additional-property>",
                engine._engine_fix(RENDERED, GENERATOR),
            ),
            (
                {"structured_finish": "length"},
                "answer did not finish: length on every attempt "
                f"({engine.SAMPLE_ATTEMPTS} of {engine.SAMPLE_ATTEMPTS})",
                engine._decline_fix(),
            ),
            (
                {"structured_status": 400, "structured_error": "schema rejected"},
                "schema rejected",
                engine._sample_fix(),
            ),
        )
        for options, detail, fix in variants:
            with self.subTest(detail=detail):
                host = self.make_host(**options)
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1)
                self.assertIn(detail, output)
                self.assertIn(fix, output)
                self.assertNotIn("fixture-extra", output)
                self.assertNotIn("fixture-extra", repr(backend.rows[0].detail))
                self.assertIn("smoke: ok", output)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")
                figure = self.kept_checks(backend)["structured"]
                attempts = engine.SAMPLE_ATTEMPTS if options.get("structured_finish") == "length" else 1
                self.assertEqual(figure["attempts"], attempts)
                self.assertEqual(len(self.structured_requests(host)), attempts)
                if attempts == engine.SAMPLE_ATTEMPTS:
                    self.assertEqual(figure["outcomes"], ["length"] * engine.SAMPLE_ATTEMPTS)
                    self.assertNotIn("--rollback", output)

    def test_structured_reposts_length_including_null_content_then_passes(self) -> None:
        valid = '{"objective":"fixture-objective","route":"map","steps":["fixture-step"],"confidence":80}'
        for cut_content in ("fixture incomplete JSON {", None):
            with self.subTest(cut_content=cut_content):
                host = self.make_host(
                    structured_finish=["length", "stop"],
                    structured_content=[cut_content, valid],
                )
                code, output, backend = self.run_command(host)
                figure = self.kept_checks(backend)["structured"]
                self.assertEqual(code, 0, output)
                self.assertTrue(figure["ok"])
                self.assertTrue(figure["valid"])
                self.assertEqual(figure["violations"], 0)
                self.assertIs(type(figure["attempts"]), int)
                self.assertEqual(figure["attempts"], 2)
                self.assertIsInstance(figure["outcomes"], list)
                self.assertEqual(figure["outcomes"], ["length", "stop"])
                self.assertEqual(figure["finish_reason"], "stop")
                self.assertEqual(figure["completion_tokens"], 4)
                self.assertEqual(figure["elapsed_seconds"], 2.5)
                self.assertIn(f"on attempt 2 of {engine.SAMPLE_ATTEMPTS}; attempt 1: length", output)
                requests = self.structured_requests(host)
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0], requests[1])
                sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
                assert sample is not None
                for text in (sample.structured.prompt, valid, "fixture-objective", "fixture-step"):
                    self.assertNotIn(text, output)
                    self.assertNotIn(text, repr(backend.rows[0].detail))
                if cut_content is not None:
                    self.assertNotIn(cut_content, repr(backend.rows[0].detail))

    def test_structured_length_then_invalid_document_fails_without_a_third_request(self) -> None:
        host = self.make_host(
            structured_finish=["length", "stop"],
            structured_content=[None, "fixture invalid JSON"],
        )
        observed: list[engine.StageResult] = []
        code, output, backend = self.run_command(host, observe=observed.append)
        row = next(row for row in observed if row.name == "structured")
        figure = self.kept_checks(backend)["structured"]
        self.assertEqual(code, 1)
        self.assertFalse(row.ok)
        self.assertEqual(row.fix, engine._engine_fix(RENDERED, GENERATOR))
        self.assertIn("reply is not one JSON document", row.detail)
        self.assertIn(f"on attempt 2 of {engine.SAMPLE_ATTEMPTS}; attempt 1: length", row.detail)
        self.assertEqual(figure["attempts"], 2)
        self.assertEqual(figure["outcomes"], ["length", "stop"])
        self.assertEqual(figure["finish_reason"], "stop")
        self.assertFalse(figure["valid"])
        self.assertEqual(len(self.structured_requests(host)), 2)
        self.assertIn("smoke: ok", output)
        self.assertNotIn("fixture invalid JSON", repr(backend.rows[0].detail))

    def test_plan_request_and_audit_figures_for_a_judged_count(self) -> None:
        """The row posts the turn's plan request and keeps the closed figures."""

        host = self.make_judged_plan_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        locked = models.load_models_lock(MODELS_PATH, host=host).lock
        assert sample is not None and locked is not None
        profile = locked.profile(locked.reference)
        assert profile is not None
        generator = profile.model(GENERATOR.role)
        assert generator is not None
        expected = sample.plan.sub_queries[profile.name]

        code, output, backend = self.run_command(host)
        self.assertEqual(code, 0, output)
        requests = self.plan_requests(host)
        self.assertEqual(len(requests), 1)
        argv, body, timeout = requests[0]
        self.assertEqual(argv, tuple(exec_argv(
            RENDERED, GENERATOR.service_name, "sh", "-c", engine.ENGINE_CURL_SCRIPT,
            "gideon-engine-verify", f"/run/secrets/{GENERATOR.secret_name}",
            f"http://{GENERATOR.service_name}:{GENERATOR.port}/v1/chat/completions",
            str(engine.STRUCTURED_TIMEOUT_SECONDS), GENERATOR.key_file_words,
        )))
        self.assertEqual(timeout, engine.STRUCTURED_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS)
        messages, _ = plan.plan_messages((), sample.plan.message)
        self.assertEqual(json.loads(body), plan.request_body(generator.serve.served_name, messages))
        self.assertIn(
            f"plan: ok — {plan.PLAN_VERSION} returned {expected} sub-queries, 11 completion tokens, answer in 1.7 s",
            output,
        )
        self.assertLess(output.index("structured:"), output.index("plan:"))
        self.assertLess(output.index("plan:"), output.index("smoke:"))
        checks = self.kept_checks(backend)
        names = list(checks)
        self.assertEqual(names[names.index("structured"):names.index("structured") + 3], ["structured", "plan", "smoke"])
        figures = {
            "ok": True,
            "http_status": 200,
            "prompt_tokens": 19,
            "completion_tokens": 11,
            "elapsed_seconds": 1.7,
            "first_byte_seconds": 0.3,
            "mode": "on",
            "reason": None,
            "detail": None,
            "intent": "doctrinal",
            "sub_queries": expected,
            "expected_sub_queries": expected,
            "plan_version": plan.PLAN_VERSION,
        }
        self.assertEqual(checks["plan"], figures)
        self.assertEqual(list(checks["plan"]), list(figures))

    def test_plan_passes_without_judging_an_unread_profile(self) -> None:
        host = self.make_host()
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        locked = models.load_models_lock(MODELS_PATH, host=host).lock
        assert sample is not None and locked is not None
        self.assertNotIn(locked.reference, sample.plan.sub_queries)

        code, output, backend = self.run_command(host)
        self.assertEqual(code, 0, output)
        self.assertIn("; the count was not judged, since no count was read on this profile", output)
        figures = self.kept_checks(backend)["plan"]
        self.assertTrue(figures["ok"])
        self.assertEqual(figures["mode"], "on")
        self.assertEqual(figures["sub_queries"], plan.PLAN_MIN_SUB_QUERIES)
        self.assertIsNone(figures["expected_sub_queries"])
        self.assertEqual(len(self.plan_requests(host)), 1)

    def test_plan_fallbacks_fail_after_one_request_with_the_engine_fix(self) -> None:
        variants = (
            ("fictitious free text", "stop", "unparsable", None),
            (json.dumps(plan_document(plan.PLAN_MIN_SUB_QUERIES - 1)), "stop", "invalid", "sub_query_count"),
            (None, "length", "truncated", None),
        )
        for content, finish, reason, detail in variants:
            with self.subTest(reason=reason):
                host = self.make_host(plan_reply=completed((), stdout=plan_completion(content, finish_reason=finish)))
                observed: list[engine.StageResult] = []
                code, output, backend = self.run_command(host, observe=observed.append)
                row = next(row for row in observed if row.name == "plan")
                self.assertEqual(code, 1, output)
                self.assertFalse(row.ok)
                self.assertIn(reason, row.detail)
                if detail is not None:
                    self.assertIn(detail, row.detail)
                self.assertEqual(row.fix, engine._engine_fix(RENDERED, GENERATOR))
                self.assertEqual(len(self.plan_requests(host)), 1)
                figures = self.kept_checks(backend)["plan"]
                self.assertFalse(figures["ok"])
                self.assertEqual(figures["mode"], "fallback")
                self.assertEqual(figures["reason"], reason)
                self.assertEqual(figures["detail"], detail)
                self.assertIsNone(figures["intent"])
                self.assertIsNone(figures["sub_queries"])
                self.assertEqual(figures["plan_version"], plan.PLAN_VERSION)
                self.assertIn("smoke: ok", output)
                self.assertIn("audit: ok", output)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")

    def test_plan_count_change_fails_once_with_the_superseded_case_fix_and_no_text(self) -> None:
        host = self.make_judged_plan_host()
        locked = models.load_models_lock(MODELS_PATH, host=host).lock
        assert locked is not None
        document = yaml.safe_load(host.files[SAMPLE_PATH])
        name_mark = "Fictitious Plan Case Name"
        document["plan"]["message"] = f"Invented question about {name_mark}."
        host.files[SAMPLE_PATH] = yaml.safe_dump(document, sort_keys=False)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        expected = sample.plan.sub_queries[locked.reference]
        count = plan.PLAN_MAX_SUB_QUERIES if expected == plan.PLAN_MIN_SUB_QUERIES else plan.PLAN_MIN_SUB_QUERIES
        response = plan_document(count)
        response["case_names"] = [name_mark]
        host.plan_reply = completed((), stdout=plan_completion(json.dumps(response)))

        observed: list[engine.StageResult] = []
        code, output, backend = self.run_command(host, observe=observed.append)
        row = next(row for row in observed if row.name == "plan")
        self.assertEqual(code, 1, output)
        self.assertFalse(row.ok)
        self.assertIn(f"returned {count} sub-queries, expected {expected}", row.detail)
        self.assertIn(f"Run {report.command('engine verify')} by hand", row.fix)
        self.assertIn(f"the plan returns {count} sub-queries on every run", row.fix)
        self.assertIn("supersede the case under a new id", row.fix)
        self.assertEqual(len(self.plan_requests(host)), 1)
        figures = self.kept_checks(backend)["plan"]
        self.assertFalse(figures["ok"])
        self.assertEqual(figures["mode"], "on")
        self.assertEqual(figures["sub_queries"], count)
        self.assertEqual(figures["expected_sub_queries"], expected)
        self.assertIn("smoke: ok", output)
        self.assertIn("audit: ok", output)

        profile = locked.profile(locked.reference)
        assert profile is not None
        generator = profile.model(GENERATOR.role)
        assert generator is not None
        direct = engine.plan_check(
            self.make_host(plan_reply=host.plan_reply), RENDERED, case=sample.plan,
            profile_name=locked.reference, served_name=generator.serve.served_name,
            engine_fix=engine._engine_fix(RENDERED, GENERATOR),
        )
        self.assertFalse(direct.ok)
        for marker in (sample.plan.message, name_mark, *response["sub_queries"]):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, output)
                self.assertNotIn(marker, repr(observed))
                self.assertNotIn(marker, repr(direct))
                self.assertNotIn(marker, repr(backend.rows[0].detail))
                self.assertNotIn(marker, row.fix)

    def test_plan_request_failures_leave_mode_unread_and_keep_no_reply_text(self) -> None:
        marker = "fictitious plan error body marker"
        variants = (
            (completed((), returncode=7, stdout=plan_completion(marker), stderr="fixture curl failed"),
             None, f"{GENERATOR.words} request failed: non-zero exit 7 (fixture curl failed)"),
            (completed((), stdout=json.dumps({"error": {"message": marker}})
                       + "\n@gideon-engine-verify http_code=400 time_starttransfer=0.20 time_total=0.30\n"),
             400, f"{GENERATOR.words} returned HTTP 400"),
            (completed((), stdout=marker
                       + "\n@gideon-engine-verify http_code=503 time_starttransfer=0.20 time_total=0.30\n"),
             503, f"{GENERATOR.words} returned HTTP 503"),
            (completed((), stdout=marker
                       + "\n@gideon-engine-verify http_code=200 time_starttransfer=0.20 time_total=0.30\n"),
             200, f"{GENERATOR.words} response body is not valid JSON"),
        )
        for reply, status, detail in variants:
            with self.subTest(status=status):
                host = self.make_host(plan_reply=reply)
                observed: list[engine.StageResult] = []
                code, output, backend = self.run_command(host, observe=observed.append)
                row = next(row for row in observed if row.name == "plan")
                self.assertEqual(code, 1, output)
                self.assertFalse(row.ok)
                self.assertEqual(row.detail, detail)
                self.assertEqual(row.fix, engine._engine_fix(RENDERED, GENERATOR))
                self.assertEqual(len(self.plan_requests(host)), 1)
                figures = self.kept_checks(backend)["plan"]
                self.assertFalse(figures["ok"])
                self.assertEqual(figures["http_status"], status)
                for key in ("mode", "reason", "detail", "intent", "sub_queries", "prompt_tokens", "completion_tokens"):
                    self.assertIsNone(figures[key])
                self.assertEqual(figures["plan_version"], plan.PLAN_VERSION)
                self.assertNotIn(marker, output)
                self.assertNotIn(marker, repr(observed))
                self.assertNotIn(marker, repr(backend.rows[0].detail))
                self.assertIn("smoke: ok", output)
                self.assertIn("audit: ok", output)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")

    def test_needle_failure_variants_keep_running_smoke_and_audit(self) -> None:
        variants = (
            ({"needle_content": ""}, "not recalled", engine._engine_fix(RENDERED, GENERATOR)),
            ({"needle_usage_offset": 1}, "usage.prompt_tokens", engine._engine_fix(RENDERED, GENERATOR)),
            (
                {"needle_status": 400, "needle_error": "request rejected"},
                "request rejected",
                engine._sample_fix(),
            ),
            ({"never_lands": True}, "could not be sized", engine._filler_fix()),
        )
        for options, fragment, fix in variants:
            with self.subTest(fragment=fragment):
                host = self.make_host(files={MODELS_PATH: models_text(300000)}, **options)
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1)
                self.assertIn(fragment, output)
                self.assertIn(fix, output)
                self.assertIn("smoke: ok", output)
                checks = backend.rows[0].detail["checks"]
                assert isinstance(checks, Mapping)
                self.assertEqual(list(checks)[6], "smoke")

    def test_tokenize_failure_fails_all_needles_but_runs_smoke(self) -> None:
        host = self.make_host(tokenize_failure=True)
        code, output, backend = self.run_command(host)

        self.assertEqual(code, 1)
        self.assertEqual(output.count("tokenizer unavailable"), len(engine.NEEDLE_LENGTHS))
        self.assertIn("smoke: ok", output)
        checks = backend.rows[0].detail["checks"]
        assert isinstance(checks, Mapping)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        expected_frontend = [
            *(f"{engine.FRONTEND_ROW_PREFIX}{case.id}" for case in sample.frontend.positives),
            f"{engine.FRONTEND_ROW_PREFIX}{sample.frontend.trip.id}",
        ]
        self.assertEqual(
            list(checks),
            [
                "sequence-cap", "needle-32k", "needle-128k", "needle-256k", "structured", "plan", "smoke",
                *expected_frontend, *(f"{engine.RESEARCH_ROW_PREFIX}{case.id}" for case in sample.research),
                "embed-vectors", "embed-throughput", "embed-latency", "rerank-2-triple",
                "rerank-2-flags", "rerank-2-latency", "rerank-2-throughput",
            ],
        )

    def test_needle_rows_and_audit_never_keep_sample_text(self) -> None:
        host = self.make_host(files={MODELS_PATH: models_text(300000)})
        code, output, backend = self.run_command(host)
        self.assertEqual(code, 0)
        sample = enginesample.load_sample(SAMPLE_PATH, host=host).sample
        assert sample is not None
        forbidden = (
            sample.needle.filler,
            sample.needle.planted,
            sample.needle.question,
            sample.needle.expected,
        )
        self.assertTrue(all(value not in output for value in forbidden))
        self.assertTrue(all(value not in repr(backend.rows[0].detail) for value in forbidden))

    def test_no_gpu_skips_before_any_read_or_run(self) -> None:
        host = self.make_host(files={str(Path("/etc/gideon/no-gpu")): "marker"})
        host.reads.clear()
        audit_backend = FakeAudit()
        code, output, backend = self.run_command(host, audit_backend)

        self.assertEqual(code, 0)
        self.assertEqual(output, "engine: ok — skipped — no-GPU host\n")
        self.assertNotIn("embed-vectors", output)
        self.assertNotIn("embed-throughput", output)
        self.assertEqual(host.reads, [])
        self.assertEqual(host.runs, [])
        self.assertEqual(backend.rows, [])

    def test_unhealthy_generator_logs_fix_in_both_forms(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                host = self.make_host(ps=ps_output(health="starting"))
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1)
                row, = output.splitlines()
                detail, _, read = row.partition(" Fix: ")
                self.assertEqual(detail, f"preconditions: refuse — service {GENERATOR.service_name} is not healthy (health: starting)")
                assert_logs_fix(self, read, (GENERATOR.service_name,), PRODUCTION_STACK)
                self.assertEqual(backend.rows, [])

    def test_precondition_refusals_have_their_fixes(self) -> None:
        cases: list[tuple[str, FakeHost, str]] = [
            ("root", self.make_host(euid=1000), "python3 -m gideon engine verify"),
            ("site", self.make_host(files={SITE_PATH: "not: [valid"}), "Correct the site file, then retry"),
            ("rendered", self.make_host(files={str(Path(RENDERED) / "compose.yaml"): "services: {}"}), "sudo python3 -m gideon apply"),
            ("profile", self.make_host(files={SITE_PATH: site_text("1x1v-2d")}), "models.lock"),
            ("unhealthy", self.make_host(ps=ps_output(health="starting")), logs_fix(RENDERED, GENERATOR.service_name)),
            ("sample", self.make_host(files={SAMPLE_PATH: "version: 1\nsmoke: {}\n"}), "eval/engine-verify/sample.yaml"),
        ]
        for name, host, fix in cases:
            with self.subTest(name=name):
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1)
                self.assertIn("preconditions: refuse", output)
                self.assertIn(fix, output)
                self.assertEqual(backend.rows, [])
                if name == "root":
                    self.assertEqual(host.lock_log, [])
                else:
                    self.assertEqual(host.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))

        host = self.make_host()
        backend = FakeAudit(probe_problem="probe failed")
        code, output, _ = self.run_command(host, backend)
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse", output)
        self.assertIn("sudo python3 -m gideon apply", output)

        host = self.make_host()
        del host.files[SAMPLE_PATH]
        code, output, backend = self.run_command(host)
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse", output)
        self.assertIn("eval/engine-verify/sample.yaml", output)
        self.assertEqual(backend.rows, [])
        self.assertEqual(host.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))

    def test_smoke_failure_still_writes_failed_audit_row(self) -> None:
        variants = (
            ("no-done", sse_output(done=False), "no [DONE] terminator"),
            ("empty", sse_output(reasoning="", content=""), "empty text"),
            ("finish", sse_output(finish="tool"), "finish reason 'tool'"),
            ("unauthorized", sse_output(status=401), "HTTP 401"),
            ("bad-request", sse_output(status=400), "HTTP 400"),
            ("zero-interval", sse_output(first=2.0, elapsed=2.0), "zero or negative"),
        )
        for name, stdout, detail in variants:
            with self.subTest(name=name):
                host = self.make_host(exec_stdout=stdout)
                code, output, backend = self.run_command(host)
                self.assertEqual(code, 1)
                self.assertIn(detail, output)
                self.assertEqual(len(backend.rows), 1)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")
                self.assertEqual(host.lock_log[-1], ("release", backuplock.ENGINE_LOCK.path))

        host = self.make_host(exec_error=subprocess.TimeoutExpired(["curl"], 1))
        code, output, backend = self.run_command(host)
        self.assertEqual(code, 1)
        self.assertIn("TimeoutExpired", output)
        self.assertEqual(len(backend.rows), 1)

    def test_figures_use_the_filter_constants(self) -> None:
        host = self.make_host()
        code, _, backend = self.run_command(host)
        self.assertEqual(code, 0)
        checks = backend.rows[0].detail["checks"]
        self.assertIsInstance(checks, Mapping)
        assert isinstance(checks, Mapping)
        detail = checks["smoke"]
        assert isinstance(detail, Mapping)
        rate = detail["chars_per_second"]
        assert isinstance(rate, float)
        implied = detail["implied_lag_seconds"]
        assert isinstance(implied, Mapping)
        self.assertEqual(set(implied), {"lag", "restatement"})
        self.assertAlmostEqual(implied["lag"], guardrail.LAG_CHARS / rate)
        self.assertAlmostEqual(implied["restatement"], 2 * guardrail.LAG_CHARS / rate)

    def test_audit_write_failure_is_a_failed_row(self) -> None:
        host = self.make_host()
        backend = FakeAudit(write_problem="write failed")
        code, output, _ = self.run_command(host, backend)
        self.assertEqual(code, 1)
        self.assertIn("audit: refuse", output)
        self.assertIn("logs postgres", output)

    def test_reply_parser_handles_json_and_marker_refusals(self) -> None:
        json_body = '{"status":"fixture"}'
        host = self.make_host(
            exec_stdout=(
                f"{json_body}\n@gideon-engine-verify http_code=200 "
                "time_starttransfer=0.25 time_total=0.50\n"
            )
        )
        reply = engine.call_model_server(
            host,
            RENDERED,
            GENERATOR,
            path="/v1/fixture",
            body={"fixture": True},
            max_time=7,
        )
        self.assertIsNone(reply.problem)
        self.assertEqual(reply.status, 200)
        self.assertEqual(reply.body_text, json_body)
        self.assertEqual(reply.json, {"status": "fixture"})
        self.assertEqual(reply.time_to_first_byte, 0.25)
        self.assertEqual(reply.elapsed, 0.5)

        for output, fragment in (
            ("{}", "missing"),
            ("@gideon-engine-verify not-a-marker\n", "unparsable"),
        ):
            with self.subTest(fragment=fragment):
                invalid_host = self.make_host(exec_stdout=output)
                invalid = engine.call_model_server(
                    invalid_host,
                    RENDERED,
                    GENERATOR,
                    path="/v1/fixture",
                    body={},
                    max_time=7,
                )
                self.assertIsNotNone(invalid.problem)
                assert invalid.problem is not None
                self.assertIn(fragment, invalid.problem.problem)

        failed_host = self.make_host(exec_returncode=7)
        failed = engine.call_model_server(
            failed_host,
            RENDERED,
            GENERATOR,
            path="/v1/fixture",
            body={},
            max_time=7,
        )
        self.assertIsNotNone(failed.problem)
        assert failed.problem is not None
        self.assertIn("non-zero exit", failed.problem.problem)

        unavailable_host = self.make_host(exec_error=OSError("unavailable"))
        unavailable = engine.call_model_server(
            unavailable_host,
            RENDERED,
            GENERATOR,
            path="/v1/fixture",
            body={},
            max_time=7,
        )
        self.assertIsNotNone(unavailable.problem)
        assert unavailable.problem is not None
        self.assertIn("OSError", unavailable.problem.problem)


class CurlScriptTests(unittest.TestCase):
    def test_script_keeps_key_out_of_argv_and_removes_private_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args_path = root / "curl-args"
            body_path = root / "curl-body"
            config_path = root / "curl-config"
            mode_path = root / "curl-mode"
            config_name_path = root / "curl-config-name"
            curl_path = root / "curl"
            curl_path.write_text(
                """#!/bin/sh
args=
while [ "$#" -gt 0 ]; do
    args="$args\n$1"
    if [ "$1" = "-K" ]; then
        cp "$2" "$CURL_CONFIG"
        printf '%s' "$2" > "$CURL_CONFIG_NAME"
        stat -c '%a' "$2" > "$CURL_MODE"
        args="$args\n$2"
        shift 2
    else
        shift
    fi
done
printf '%b\n' "$args" > "$CURL_ARGS"
cat > "$CURL_BODY"
printf '%s\n' '{"choices": []}'
"""
            )
            curl_path.chmod(0o755)
            secret = root / "secret"
            secret.write_text(SECRET_VALUE + "\n")
            environment = {
                **os.environ,
                "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                "CURL_ARGS": str(args_path),
                "CURL_BODY": str(body_path),
                "CURL_CONFIG": str(config_path),
                "CURL_MODE": str(mode_path),
                "CURL_CONFIG_NAME": str(config_name_path),
            }
            command = [
                "/bin/sh",
                "-c",
                engine.ENGINE_CURL_SCRIPT,
                "gideon-engine-verify",
                str(secret),
                "http://engine.invalid/v1/chat/completions",
                "7",
                GENERATOR.key_file_words,
            ]
            result = subprocess.run(
                command,
                input='{"hello":"world"}',
                text=True,
                capture_output=True,
                env=environment,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                config_path.read_text(),
                f'header = "Authorization: Bearer {SECRET_VALUE}"\n',
            )
            self.assertEqual(stat.S_IMODE(int(mode_path.read_text().strip(), 8)), 0o600)
            written_config = Path(config_name_path.read_text())
            self.assertTrue(written_config.name.startswith("gideon-engine-verify."))
            self.assertFalse(written_config.exists())
            self.assertEqual(body_path.read_text(), '{"hello":"world"}')
            curl_args = args_path.read_text()
            self.assertIn("http://engine.invalid/v1/chat/completions", curl_args)
            self.assertIn("7", curl_args)
            self.assertIn("Expect:", curl_args.splitlines())
            self.assertNotIn(SECRET_VALUE, curl_args)

            empty = root / "empty-secret"
            empty.touch()
            failed = subprocess.run(
                [*command[:4], str(empty), *command[5:]],
                input="{}",
                text=True,
                capture_output=True,
                env=environment,
                check=False,
            )
            self.assertEqual(failed.returncode, 99)
            self.assertIn(GENERATOR.key_file_words, failed.stderr)
            self.assertIn("secret", failed.stderr)
