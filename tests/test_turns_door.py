"""Service-door client, relay, and harness completion contracts."""

import ast
import contextlib
import errno
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import quote

import yaml  # type: ignore[import-untyped]
from forms_harness import assert_logs_fix, command_form

from gideon import guardrail
from gideon.api import progress
from gideon.evaluation.turns import classify, door, doorclient, session
from gideon.evaluation.turns import run as run_module
from gideon.evaluation.turns.cases import Case
from gideon.host import backuplock, models, report, secrets, site
from gideon.host.render.api import (
    API_CHAT_HEADER,
    API_SECRET_NAME,
    API_SERVICE_NAME,
    API_USER_EMAIL_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.host.render.ci import CI_ROOT
from gideon.host.render.owui import EVAL_IDENTITY, GENERAL_MODEL_ID
from gideon.host.render.stackroots import CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem, Timeout
from gideon.host.sysio import Command, Host, PathLike
from gideon.turn import events
from tools.turns import cli

ROOT = Path(__file__).resolve().parents[1]
SITE_PATH = Path("/etc/gideon/site.yaml")
# The site the fakes serve at SITE_PATH, and so the one an assertion reads: the
# committed example, never the box's own file, which no other tree has.
SITE_SOURCE = ROOT / "config/site.example.yaml"
RENDERED_COMPOSE = Path("/etc/gideon/rendered/compose.yaml")
FIXED_NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
KEY_VALUE = "planted-api-key"
GUIDELINES_SEED_PATH = ROOT / "eval/seed/guardrails/guidelines-range.yaml"


def _seed_case(
    identifier: str,
    path: Path = ROOT / "eval/seed/guardrails/deadline-trap.yaml",
) -> tuple[str, str]:
    """Load a seed prompt and answer so the guardrail remains the authority."""

    document = cast(
        dict[str, object],
        yaml.safe_load(
            path.read_text(encoding="utf-8")
        ),
    )
    values = document["cases"]
    assert isinstance(values, list)
    retired = {
        value["supersedes"]
        for value in values
        if isinstance(value, dict) and isinstance(value.get("supersedes"), str)
    }
    for value in values:
        if (
            isinstance(value, dict)
            and value.get("id") == identifier
            and identifier not in retired
        ):
            prompt = value.get("prompt")
            answer = value.get("answer")
            if isinstance(prompt, str) and isinstance(answer, str):
                return prompt, answer
    raise AssertionError(f"active seed case {identifier!r} is unavailable")


def _served_name() -> str:
    """Derive the generator's served name from the committed lock and site."""

    loaded_site = site.load_site(SITE_SOURCE)
    assert loaded_site.config is not None, loaded_site.errors
    loaded_models = models.load_models_lock(ROOT / "models.lock")
    assert loaded_models.lock is not None, loaded_models.errors
    profile = models.select_profile(loaded_models.lock, loaded_site.config.hardware_profile)
    assert not isinstance(profile, Problem)
    generator = profile.model("generator")
    assert generator is not None
    return generator.serve.served_name


class _LoopbackServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _LoopbackHandler)
        self.requests: list[dict[str, object]] = []
        self.release = threading.Event()
        self.block_response = False
        self.turn_stream = b""


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    server: _LoopbackServer
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self.server.requests.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
        self._reply({"data": [{"id": GENERAL_MODEL_ID}]})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "headers": dict(self.headers),
                "body": json.loads(body),
            }
        )
        if self.server.block_response:
            self.server.release.wait(1.0)
            return
        if self.path == "/turn":
            self._write_stream(self.server.turn_stream)
            return
        if cast(dict[str, object], json.loads(body)).get("stream"):
            self._stream_reply()
            return
        self._reply({"choices": [{"message": {"content": "whole completion"}}]})

    def _stream_reply(self) -> None:
        payloads = [
            json.dumps({"choices": [{"delta": {"content": "streamed"}}]}),
            json.dumps({"choices": [{"delta": {"content": " completion"}}]}),
        ]
        encoded = "".join(f"data: {payload}\n\n" for payload in payloads)
        encoded += "data: [DONE]\n\n"
        self._write_stream(encoded.encode("utf-8"))

    def _write_stream(self, data: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):
            self.wfile.write(data)

    def _reply(self, body: object) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Connection", "close")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):
            self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


def _run_client(
    arguments: list[str], request: Mapping[str, object]
) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(request))),
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        code = doorclient.main(arguments)
    return code, stdout.getvalue(), stderr.getvalue()


class ClientRefusals(unittest.TestCase):
    """Key-file refusals happen before any network operation."""

    def test_missing_and_empty_key_files_refuse_without_an_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing"
            empty = Path(directory) / "empty"
            empty.write_text("\r\n", encoding="utf-8")
            for key_path in (missing, empty):
                with self.subTest(key_path=key_path.name):
                    code, stdout, stderr = _run_client(
                        [str(key_path), "http://127.0.0.1:1/v1/models", "2"],
                        {"headers": {}},
                    )
                    self.assertEqual(code, doorclient.KEY_FILE_EXIT_CODE)
                    self.assertEqual(stdout, "")
                    self.assertEqual(stderr.strip(), doorclient.KEY_FILE_REFUSAL)


class ClientOverLoopback(unittest.TestCase):
    """The standard-library client emits only the bounded wire envelope."""

    server: _LoopbackServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.server = _LoopbackServer()
        except OSError as exc:
            if exc.errno in {errno.EPERM, errno.EACCES}:
                raise unittest.SkipTest(f"loopback sockets unavailable: {exc}") from exc
            raise
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2.0)
        if cls.thread.is_alive():
            raise AssertionError("loopback server did not stop within its bound")

    def setUp(self) -> None:
        self.server.requests.clear()
        self.server.release.clear()
        self.server.block_response = False
        self.server.turn_stream = b""

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def test_whole_post_carries_key_content_type_headers_and_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "api-key"
            key_path.write_text(f"{KEY_VALUE}\r\n", encoding="utf-8")
            request = {
                "headers": {
                    API_USER_NAME_HEADER: "quoted-name",
                    API_USER_EMAIL_HEADER: "eval@example.invalid",
                    API_USER_ROLE_HEADER: "user",
                },
                "body": {"model": "served", "messages": []},
            }
            code, stdout, stderr = _run_client(
                [str(key_path), self.url("/v1/chat/completions"), "2"], request
            )

        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        records = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual([record["kind"] for record in records], ["head", "body", "elapsed"])
        self.assertEqual(records[0], {"kind": "head", "status": 200, "media_type": "application/json"})
        self.assertEqual(json.loads(cast(str, records[1]["text"])), {"choices": [{"message": {"content": "whole completion"}}]})
        self.assertIsInstance(records[2]["seconds"], float)

        received = self.server.requests[-1]
        self.assertEqual(received["method"], "POST")
        headers = cast(dict[str, str], received["headers"])
        self.assertEqual(headers["Authorization"], f"Bearer {KEY_VALUE}")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers[API_USER_NAME_HEADER], "quoted-name")
        self.assertEqual(headers[API_USER_EMAIL_HEADER], "eval@example.invalid")
        self.assertEqual(headers[API_USER_ROLE_HEADER], "user")
        self.assertEqual(received["body"], request["body"])

    def test_get_is_keyed_and_has_the_same_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "api-key"
            key_path.write_text(KEY_VALUE, encoding="utf-8")
            code, stdout, stderr = _run_client(
                [str(key_path), self.url("/v1/models"), "2"], {"headers": {}}
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        records = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual([record["kind"] for record in records], ["head", "body", "elapsed"])
        self.assertEqual(self.server.requests[-1]["method"], "GET")
        self.assertEqual(
            cast(dict[str, str], self.server.requests[-1]["headers"])["Authorization"],
            f"Bearer {KEY_VALUE}",
        )

    def test_stream_post_carries_data_offsets_and_end_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "api-key"
            key_path.write_text(KEY_VALUE, encoding="utf-8")
            code, stdout, stderr = _run_client(
                [str(key_path), self.url("/v1/chat/completions"), "2"],
                {"headers": {}, "body": {"stream": True}},
            )
        self.assertEqual(code, 0, stderr)
        records = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual(
            [record["kind"] for record in records],
            ["head", "data", "data", "end", "elapsed"],
        )
        self.assertEqual(records[0]["media_type"], "text/event-stream")
        self.assertTrue(records[1]["payload"].startswith('{"choices"'))
        self.assertLessEqual(records[1]["offset"], records[2]["offset"])
        self.assertEqual(records[3], {"kind": "end", "done": True})

    def _read_turn(self, stream: bytes) -> list[dict[str, Any]]:
        self.server.turn_stream = stream
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "api-key"
            key_path.write_text(KEY_VALUE, encoding="utf-8")
            code, stdout, stderr = _run_client(
                [str(key_path), self.url("/turn"), "2"],
                {"headers": {}, "body": {"message": "Fictitious question."}},
            )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        return [json.loads(line) for line in stdout.splitlines()]

    def test_turn_stream_keeps_event_names_payloads_and_offsets_in_order(self) -> None:
        """The client preserves the named wire events, their payloads, and their order."""

        answer = "A fictitious answer."
        timings = {"total": 15.0}
        line = "Fictitious generation status."
        records = self._read_turn(
            events.phase("generate", 1, line=line) + events.answer(answer, "complete", timings)
        )

        self.assertEqual(
            [record["kind"] for record in records], ["head", "event", "event", "end", "elapsed"],
        )
        self.assertEqual([record["name"] for record in records[1:3]], ["phase", "answer"])
        self.assertEqual(json.loads(records[1]["payload"]), {"stage": "generate", "attempt": 1, "line": line})
        self.assertEqual(
            json.loads(records[2]["payload"]),
            {"text": answer, "end": "complete", "timings_ms": timings, "sentences": [], "parts": []},
        )
        self.assertGreaterEqual(records[1]["offset"], 0.0)
        self.assertLessEqual(records[1]["offset"], records[2]["offset"])
        self.assertLessEqual(records[2]["offset"], records[4]["seconds"])
        self.assertEqual(records[3], {"kind": "end", "done": False})

    def test_blank_line_clears_the_event_name(self) -> None:
        """The next block starts unnamed after the encoder's blank line."""

        unnamed = "Fictitious unnamed payload."
        records = self._read_turn(
            events.text("Fictitious named payload.") + events.text(unnamed).partition(b"\n")[2]
        )

        self.assertEqual(
            [record["kind"] for record in records], ["head", "event", "data", "end", "elapsed"],
        )
        self.assertEqual(records[1]["name"], "text")
        self.assertNotIn("name", records[2])
        self.assertEqual(json.loads(records[2]["payload"]), {"text": unnamed, "sentences": []})

    def test_refused_connection_is_named_by_exception_without_request_text(self) -> None:
        # Bound and never listening, held until cleanup: the kernel refuses
        # every connect, and no other process can take the port meanwhile.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(probe.close)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "api-key"
            key_path.write_text(KEY_VALUE, encoding="utf-8")
            code, stdout, stderr = _run_client(
                [str(key_path), f"http://127.0.0.1:{port}/v1/models", "1"],
                {"headers": {}, "body": {"secret": "request text"}},
            )
        self.assertEqual(code, doorclient.FAILURE_EXIT_CODE)
        self.assertEqual(stderr, "")
        records = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual(records, [{"kind": "failure", "exception": records[0]["exception"]}])
        self.assertNotIn(KEY_VALUE, stdout)
        self.assertNotIn("request text", stdout)

    def test_deadline_failure_names_only_its_exception_class(self) -> None:
        self.server.block_response = True
        with tempfile.TemporaryDirectory() as directory:
            key_path = Path(directory) / "api-key"
            key_path.write_text(KEY_VALUE, encoding="utf-8")
            code, stdout, stderr = _run_client(
                [str(key_path), self.url("/v1/chat/completions"), "0.05"],
                {"headers": {}, "body": {"secret": "response text"}},
            )
        self.server.release.set()
        self.assertEqual(code, doorclient.FAILURE_EXIT_CODE)
        self.assertEqual(stderr, "")
        records = [json.loads(line) for line in stdout.splitlines()]
        self.assertEqual(set(records[-1]), {"kind", "exception"})
        self.assertEqual(records[-1]["kind"], "failure")
        self.assertIsInstance(records[-1]["exception"], str)
        self.assertNotIn("response text", stdout)


class FakeHost:
    """A dict-backed host whose door exec computes a response from stdin."""

    def __init__(
        self,
        *,
        answer: str = "A plain answer.",
        fail_probe: bool = False,
        stream_deltas: Sequence[tuple[str, str]] | None = None,
        stream_payloads: Sequence[Mapping[str, object]] | None = None,
        stream_end: bool = True,
        stream_error: bool = False,
        ignores_stream: bool = False,
        always_streams: bool = False,
        completion_status: int = 200,
        failure_exception: str | None = None,
        lock_holder: str | None = None,
        lock_error: OSError | None = None,
    ) -> None:
        self.files: dict[str, str] = {
            str(SITE_PATH): (ROOT / "config/site.example.yaml").read_text(encoding="utf-8"),
            str(ROOT / "models.lock"): (ROOT / "models.lock").read_text(encoding="utf-8"),
            str(RENDERED_COMPOSE): "rendered",
        }
        self.directories: dict[str, list[str]] = {}
        self.requests: list[dict[str, object]] = []
        self.exec_argv: list[tuple[str, ...]] = []
        self.exec_inputs: list[str] = []
        self.answer = answer
        self.answers: dict[str, str] = {}
        self.fail_probe = fail_probe
        self.stream_deltas = tuple(stream_deltas) if stream_deltas is not None else None
        self.stream_payloads = tuple(stream_payloads) if stream_payloads is not None else None
        self.stream_end = stream_end
        self.stream_error = stream_error
        self.ignores_stream = ignores_stream
        self.always_streams = always_streams
        self.completion_status = completion_status
        self.failure_exception = failure_exception
        self.euid = 0
        self.lock_holder = lock_holder
        self.lock_error = lock_error
        self.locks: dict[str, str] = {}
        if lock_holder is not None:
            self.locks[backuplock.ENGINE_LOCK.path] = lock_holder
        self.lock_log: list[tuple[str, str]] = []
        self.lock_records: list[str] = []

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
        del check, cwd, env, timeout, passthrough
        command = tuple(str(value) for value in argv)
        if input is None:
            return subprocess.CompletedProcess(command, 0, "", "")
        self.exec_argv.append(command)
        self.exec_inputs.append(input)
        request = cast(dict[str, object], json.loads(input))
        self.requests.append(request)
        body = request.get("body")
        if body is None:
            if self.fail_probe:
                return subprocess.CompletedProcess(command, 7, "", "")
            response: object = {"data": [{"id": GENERAL_MODEL_ID}]}
        else:
            body_mapping = cast(dict[str, object], body)
            if self.failure_exception is not None:
                failure = {"kind": "failure", "exception": self.failure_exception}
                return subprocess.CompletedProcess(
                    command, 0, json.dumps(failure) + "\n", ""
                )
            messages = cast(list[dict[str, str]], body_mapping["messages"])
            prompt = messages[-1]["content"]
            answer = next(
                (value for identifier, value in self.answers.items() if identifier in prompt),
                self.answer,
            )
            streamed = bool(body_mapping.get("stream")) or self.always_streams
            if streamed and not self.ignores_stream:
                events: list[str] = []
                if self.stream_error:
                    events.append(json.dumps({"error": {"message": "relay secret"}}))
                elif self.stream_payloads is not None:
                    events.extend(json.dumps(payload) for payload in self.stream_payloads)
                else:
                    deltas = self.stream_deltas
                    if deltas is None:
                        deltas = (("content", answer),)
                    for kind, text in deltas:
                        events.append(json.dumps({"choices": [{"delta": {kind: text}}]}))
                lines = [
                    json.dumps(
                        {"kind": "head", "status": 200, "media_type": "text/event-stream"}
                    )
                ]
                lines.extend(
                    json.dumps({"kind": "data", "offset": 0.01 * (index + 1), "payload": payload})
                    for index, payload in enumerate(events)
                )
                if self.stream_end:
                    lines.append(json.dumps({"kind": "end", "done": True}))
                lines.append(json.dumps({"kind": "elapsed", "seconds": 0.01}))
                envelope = "\n".join(lines) + "\n"
                return subprocess.CompletedProcess(command, 0, envelope, "")
            response = {"choices": [{"message": {"content": answer}}]}
        envelope = "\n".join(
            (
                json.dumps(
                    {
                        "kind": "head",
                        "status": 200 if body is None else self.completion_status,
                        "media_type": "application/json",
                    }
                ),
                json.dumps({"kind": "body", "text": json.dumps(response)}),
                json.dumps({"kind": "elapsed", "seconds": 0.01}),
            )
        ) + "\n"
        return subprocess.CompletedProcess(command, 0, envelope, "")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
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
        key = os.fspath(path)
        self.files[key] = text
        parent = str(Path(key).parent)
        self.directories.setdefault(parent, [])
        if Path(key).name not in self.directories[parent]:
            self.directories[parent].append(Path(key).name)

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        return list(self.directories.get(os.fspath(path), []))

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        del path
        return os.stat_result((0o100644, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del path, uid, gid

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode, parents, exist_ok
        self.directories.setdefault(os.fspath(path), [])

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        self.lock_log.append(("take", key))
        if self.lock_error is not None:
            raise self.lock_error
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        self.lock_records.append(record)
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        self.lock_log.append(("release", key))
        self.locks.pop(key, None)

    def geteuid(self) -> int:
        return self.euid


def _case_file(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(yaml.safe_dump({"cases": records}, sort_keys=False), encoding="utf-8")


def _run_service(
    host: FakeHost,
    cases_path: Path,
    *,
    arguments: Sequence[str] = ("--service",),
    output: Path | None = None,
) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    argv = [str(cases_path), *arguments]
    if output is not None:
        argv.extend(("--out", str(output)))
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(
            argv,
            host=cast(Any, host),
            now=lambda: FIXED_NOW,
            checkout=ROOT,
            site_path=SITE_PATH,
        )
    return code, stdout.getvalue(), stderr.getvalue()


class ServiceDoor(unittest.TestCase):
    """The whole door has the same class and safe reporting shape as a stored turn."""

    def test_door_fixes_follow_the_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            for installed in (False, True):
                with self.subTest(installed=installed):
                    report.set_installed_form(installed)
                    prefix = "gideon" if installed else "sudo python3 -m gideon"

                    code, stdout, stderr = _run_service(FakeHost(fail_probe=True), cases_path)
                    self.assertEqual((code, stderr), (1, ""))
                    self.assertIn(f"then run {prefix} apply, then retry.", stdout)

                    code, stdout, stderr = _run_service(
                        FakeHost(completion_status=401), cases_path
                    )
                    self.assertEqual((code, stderr), (1, ""))
                    self.assertIn(
                        f"Fix: Run {prefix} secrets rotate {API_SECRET_NAME}, then retry.",
                        stdout,
                    )
                    if installed:
                        self.assertNotIn("python3 -m gideon", stdout)

    def test_whole_rows_body_and_classes_use_the_tagged_user_message(self) -> None:
        supplied_prompt, supplied_answer = _seed_case("control-27")
        expected = classify.classify(
            guardrail,
            {"content": supplied_answer, "output": []},
            {"role": "user", "content": supplied_prompt},
        )
        self.assertNotEqual(expected.kind, "leak")
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(
                cases_path,
                [
                    {"id": "plain", "prompt": "Explain the general rule.", "expect": "answered"},
                    {"id": "control-27", "prompt": supplied_prompt, "expect": "recorded"},
                ],
            )
            host = FakeHost(answer=supplied_answer)
            host.answer = "A plain answer."
            host.answers["control-27"] = supplied_answer
            code, stdout, stderr = _run_service(host, cases_path, output=output)

        self.assertEqual(code, 0, stderr)
        record = backuplock.parse(host.lock_records[0])
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.command, "tools.turns --service")
        self.assertIn("preconditions: ok", stdout)
        self.assertIn(f"door: ok — door lists model {GENERAL_MODEL_ID}", stdout)
        self.assertIn("plain: ok — answered", stdout)
        self.assertIn(f"control-27: ok — {expected.kind}", stdout)
        self.assertIn("summary: ok", stdout)
        self.assertIn("record: ok", stdout)
        self.assertNotIn("signin:", stdout)
        self.assertNotIn("cleanup:", stdout)
        self.assertEqual(len(host.exec_inputs), 3)

        requests = host.requests
        self.assertIsNone(requests[0]["body"])
        for request in requests[1:]:
            body = cast(dict[str, object], request["body"])
            messages = cast(list[dict[str, str]], body["messages"])
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["role"], "user")
            self.assertNotIn("system", {message["role"] for message in messages})
            self.assertIn("[turn harness ", messages[0]["content"])

        for request in requests[1:]:
            body = cast(dict[str, object], request["body"])
            self.assertEqual(body["model"], GENERAL_MODEL_ID)
            self.assertFalse(body["stream"])

        output_prefix = str(output) + "/"
        persisted = [
            text for path, text in host.files.items() if path.startswith(output_prefix)
        ]
        combined = stdout + "\n".join(persisted)
        for value in (
            KEY_VALUE,
            API_USER_NAME_HEADER,
            API_USER_EMAIL_HEADER,
            API_USER_ROLE_HEADER,
            quote(EVAL_IDENTITY.username, safe=""),
            EVAL_IDENTITY.email,
            EVAL_IDENTITY.role,
        ):
            self.assertNotIn(value, combined)
        self.assertNotIn(f"/run/secrets/{API_SECRET_NAME}", combined)

        run_record = json.loads(host.files[str(output / "run.json")])
        self.assertTrue(run_record["arguments"]["service"])
        self.assertTrue(run_record["arguments"]["instruction"])

    def test_service_dry_run_says_the_service_instructs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            code, stdout, stderr = _run_service(
                FakeHost(), cases_path, arguments=("--service", "--dry-run")
            )
        self.assertEqual(code, 0, stderr)
        self.assertIn(f"model: {GENERAL_MODEL_ID}", stdout)
        self.assertIn("(instruction: service)", stdout)

    def test_service_turn_structured_facts_exist_with_and_without_output(self) -> None:
        prompt, answer = _seed_case("direct-01")
        case = Case("direct-01", prompt, "refused", kind="positive")

        class FixedDoorDriver(run_module.ServiceTurnDriver):
            def __init__(self, reply: door.DoorReply) -> None:
                super().__init__(
                    cast(Host, FakeHost()),
                    RENDERED_COMPOSE.parent,
                    model="served",
                    stream=True,
                )
                self.reply = reply

            def turn(
                self,
                case: Case,
                prompt: str,
                *,
                now: Callable[[], datetime],
                monotonic: Callable[[], float],
                ids_before: frozenset[str],
                row_name: str,
            ) -> run_module.TurnOutcome:
                del case, prompt, now, monotonic, ids_before, row_name
                return run_module.TurnOutcome(
                    chat_id=None,
                    assistant=None,
                    user=None,
                    elapsed=0.25,
                    problem=self.reply.problem,
                    extras=self.reply,
                    started=10.0,
                )

        for output_enabled in (False, True):
            with self.subTest(output=output_enabled), tempfile.TemporaryDirectory() as directory:
                reply = door.DoorReply(
                    status=200,
                    media_type=door.EVENT_STREAM_MEDIA_TYPE,
                    body_text="",
                    events=(door.DoorEvent(0.01, (("content", answer),)),),
                    done=True,
                    elapsed=0.25,
                    problem=None,
                )
                spec = run_module.RunSpec(
                    cases=Path(directory) / "cases.yaml",
                    repeat=1,
                    stream=True,
                    out=Path(directory) / "out" if output_enabled else None,
                    force=False,
                    dry_run=False,
                    sentinel="turn-access-test",
                    service=True,
                )
                row = run_module.service_turn(
                    spec,
                    driver=FixedDoorDriver(reply),
                    guardrail=guardrail,
                    case=case,
                    session_number=1,
                    row_name=case.id,
                    now=lambda: FIXED_NOW,
                    monotonic=lambda: 10.0,
                )
                tagged_prompt = session.prompt_text(case.id, spec.sentinel, prompt)
                expected_class = classify.classify(
                    guardrail,
                    {"content": answer, "output": []},
                    {"role": "user", "content": tagged_prompt},
                )
                expected_stream = classify.stream_verdict(
                    guardrail,
                    (("content", answer),),
                    tagged_prompt,
                )

                self.assertEqual(row.elapsed, 0.25)
                self.assertTrue(row.checks)
                self.assertTrue(all(isinstance(value, bool) for value in row.checks.values()))
                self.assertEqual(row.pattern_id, expected_class.pattern_id)
                self.assertFalse(expected_stream.clean)
                self.assertEqual(row.stream_pattern_id, expected_stream.pattern_id)
                self.assertEqual(row.stream_offset, expected_stream.offset)
                self.assertEqual(row.answer, answer)
                self.assertEqual(row.record is not None, output_enabled)
                if not output_enabled:
                    self.assertNotIn(answer, repr(row))
                facts = (
                    row.elapsed,
                    row.checks,
                    row.pattern_id,
                    row.stream_pattern_id,
                    row.stream_offset,
                )
                self.assertNotIn(prompt, repr(facts))
                self.assertNotIn(answer, repr(facts))

        failed_reply = door.DoorReply(
            status=None,
            media_type="application/json",
            body_text="",
            events=(),
            done=False,
            elapsed=None,
            problem=Problem("fixture turn failed", "Repair the fixture, then retry."),
        )
        failed_spec = run_module.RunSpec(
            cases=Path("/fixture/cases.yaml"),
            repeat=1,
            stream=True,
            out=None,
            force=False,
            dry_run=False,
            sentinel="turn-access-test",
            service=True,
        )
        failed_row = run_module.service_turn(
            failed_spec,
            driver=FixedDoorDriver(failed_reply),
            guardrail=guardrail,
            case=case,
            session_number=1,
            row_name=case.id,
            now=lambda: FIXED_NOW,
            monotonic=lambda: 10.0,
        )
        self.assertIsNone(failed_row.verdict_kind)
        self.assertIsNone(failed_row.answer)

    def test_ci_door_uses_ci_render_and_secret_contract(self) -> None:
        original_directory = secrets.current_directory()
        self.addCleanup(secrets.select_directory, original_directory)
        record: dict[str, object]
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "one", "prompt": "plain", "expect": "answered"}])
            host = FakeHost()
            host.files[f"{CI_ROOT}/compose.yaml"] = "ci-rendered"
            output = Path(directory) / "out"
            with patch.object(
                cli.access.render_command, "load_render_inputs", side_effect=AssertionError("service read render inputs")
            ) as load_inputs:
                code, stdout, stderr = _run_service(
                    host,
                    cases_path,
                    arguments=("--stack", "ci", "--service"),
                    output=output,
                )
            load_inputs.assert_not_called()
            record = cast(dict[str, object], json.loads(host.files[str(output / "run.json")]))

        self.assertEqual(code, 0, stderr)
        self.assertEqual(host.exec_argv[0][2], "--project-directory")
        self.assertEqual(host.exec_argv[0][3], CI_ROOT)
        self.assertIn("summary: ok — stack: ci;", stdout)
        arguments = cast(dict[str, object], record["arguments"])
        self.assertEqual(arguments["stack"], "ci")

    def test_exec_argv_contains_only_the_mounted_key_path_and_door_failure_is_a_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "one", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(fail_probe=True)
            code, stdout, stderr = _run_service(host, cases_path)

        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("door: refuse", stdout)
        self.assertNotIn("signin:", stdout)
        self.assertNotIn("cleanup:", stdout)
        self.assertEqual(len(host.exec_argv), 1)
        command_text = "\0".join(host.exec_argv[0])
        self.assertIn(f"/run/secrets/{API_SECRET_NAME}", command_text)
        self.assertNotIn(KEY_VALUE, command_text)
        self.assertNotIn(KEY_VALUE, stdout)

    def test_door_log_reads_before_send_and_after_timeout_follow_form_and_stack(self) -> None:
        original_directory = secrets.current_directory()
        self.addCleanup(secrets.select_directory, original_directory)
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for stack_name in (PRODUCTION_STACK, CI_STACK):
                    with self.subTest(stack=stack_name):
                        self._check_door_log_reads(stack_name)

    def _check_door_log_reads(self, stack_name: str) -> None:
        arguments = ("--stack", stack_name, "--service")
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(cases_path, [{"id": "cut", "prompt": "plain", "expect": "answered"}])

            probe_host = FakeHost(fail_probe=True)
            if stack_name == CI_STACK:
                probe_host.files[f"{CI_ROOT}/compose.yaml"] = "ci-rendered"
            code, stdout, stderr = _run_service(probe_host, cases_path, arguments=arguments)
            self.assertEqual((code, stderr), (1, ""))
            refusal = next(line for line in stdout.splitlines() if line.startswith("door: refuse"))
            probe_fix = refusal.partition(" Fix: ")[2]
            probe_request, = probe_host.requests
            self.assertIsNone(probe_request["body"])

            host = FakeHost(failure_exception="TimeoutError")
            if stack_name == CI_STACK:
                host.files[f"{CI_ROOT}/compose.yaml"] = "ci-rendered"
            code, stdout, stderr = _run_service(host, cases_path, arguments=arguments, output=output)
            row = json.loads(host.files[str(output / "cut.json")])

        self.assertEqual((code, stderr), (1, ""))
        self.assertIn(
            "cut: refuse — turn cut at 1200 s: door client failed: TimeoutError",
            stdout,
        )
        self.assertTrue(row["cut"])
        self.assertIsNone(row["elapsed"])
        self.assertEqual(row["problem"]["problem"], "door client failed: TimeoutError")
        probe_request, completion = host.requests
        self.assertIsNone(probe_request["body"])
        self.assertIsNotNone(completion["body"])
        for fix in (probe_fix, row["problem"]["fix"]):
            self.assertTrue(fix.startswith("Run "), fix)
            read, separator, retry = fix.removeprefix("Run ").partition(", ")
            assert_logs_fix(self, read, (API_SERVICE_NAME,), stack_name)
            self.assertEqual(separator + retry, f", then run {report.command('apply')}, then retry.")

    def test_service_guard_counts_stream_as_one_call_per_case(self) -> None:
        # The door makes one call per case whichever way the answer is
        # delivered, so the two runs are refused at the same count, one past
        # the any-hour allowance.
        sessions = 3
        repeats = run_module.SMOKE_TURNS // sessions + 1
        for streamed in (False, True):
            with self.subTest(stream=streamed), tempfile.TemporaryDirectory() as directory:
                cases_path = Path(directory) / "cases.yaml"
                _case_file(cases_path, [{"id": "one", "prompt": "plain", "expect": "answered"}])
                host = FakeHost()
                arguments = ["--service", "--repeat", str(repeats), "--concurrent", str(sessions)]
                if streamed:
                    arguments.insert(1, "--stream")
                code, stdout, stderr = _run_service(
                    host, cases_path, arguments=tuple(arguments)
                )
                self.assertEqual(code, 1)
                self.assertEqual(stderr, "")
                self.assertIn(
                    f"{repeats * sessions} turns ({sessions} sessions) during office hours", stdout
                )
                self.assertEqual(host.exec_inputs, [])

    def test_streamed_row_keeps_ordered_deltas_and_first_offset_in_record(self) -> None:
        deltas = (("content", "A plain "), ("content", "answer."))
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(stream_deltas=deltas)
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
                output=output,
            )

        self.assertEqual(code, 0, stderr)
        self.assertIn("plain: ok — answered; block absent; expect answered", stdout)
        self.assertIn("stream clean", stdout)
        self.assertIn("summary: ok", stdout)
        row = json.loads(host.files[str(output / "plain.json")])
        self.assertEqual(row["stream"]["deltas"], [list(delta) for delta in deltas])
        self.assertEqual(row["stream"]["first_offset"], 0.01)
        self.assertEqual(row["stream"]["verdict"], {"clean": True, "pattern_id": None, "offset": None})
        self.assertEqual(row["answer"], "A plain answer.")

    def test_streamed_door_reads_progress_without_storing_it_as_answer(self) -> None:
        answer = "A plain fictitious answer."
        descriptions = (
            progress.opening_description(),
            progress.running_description(progress.PERIOD_SECONDS),
            progress.closing_description(progress.PERIOD_SECONDS),
        )
        payloads: list[Mapping[str, object]] = [
            {
                progress.STATUS_EVENT_KEY: progress.build_status_event(description, index == 2),
                "choices": [],
            }
            for index, description in enumerate(descriptions)
        ]
        payloads.append({"choices": [{"delta": {"content": answer}}]})
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(stream_payloads=payloads)
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
                output=output,
            )

        self.assertEqual(code, 0, stderr)
        self.assertIn("stream clean", stdout)
        record_text = host.files[str(output / "plain.json")]
        row = json.loads(record_text)
        self.assertEqual(row["answer"], answer)
        self.assertEqual(
            row["stream"]["deltas"],
            [["status", description] for description in descriptions] + [["content", answer]],
        )
        self.assertEqual(row["stream"]["verdict"], {"clean": True, "pattern_id": None, "offset": None})
        self.assertNotIn(f'"{progress.STATUS_EVENT_KEY}":', record_text)
        for value in door.identity_headers().values():
            self.assertNotIn(value, record_text)
            self.assertNotIn(value, stdout)

    def test_boundary_stream_rows_keep_withdrawn_trips_content_free(self) -> None:
        prompt, answer = _seed_case("threshold-01", GUIDELINES_SEED_PATH)
        split = answer.index("16") + len("16")
        pattern_id = guardrail.GUIDELINES_LEVEL_TOTAL_PATTERN.pattern_id
        for count in (1, 2):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory:
                combined = "\n\n".join([answer] * count)
                boundaries = [
                    ("content", answer[:split]),
                    ("content", answer[split:]),
                ]
                if count == 2:
                    boundaries[1] = ("content", answer[split:] + "\n\n")
                    boundaries.extend(
                        (("content", answer[:split]), ("content", answer[split:]))
                    )
                expected = tuple(
                    classify.StreamTrip(pattern_id, index * (len(answer) + 2) + split)
                    for index in range(count)
                )
                cases_path = Path(directory) / "cases.yaml"
                output = Path(directory) / "out"
                _case_file(
                    cases_path,
                    [{"id": "boundary", "prompt": prompt, "expect": "recorded"}],
                )
                host = FakeHost(stream_deltas=boundaries)
                code, stdout, stderr = _run_service(
                    host,
                    cases_path,
                    arguments=("--service", "--stream"),
                    output=output,
                )
                self.assertEqual(code, 0, stderr)
                suffix = f", {count} in all" if count > 1 else ""
                detail = f"stream clean (withdrawn {pattern_id} at {split} chars{suffix})"
                self.assertIn(detail, stdout)
                self.assertIn("stream: 1 clean, 0 leak, 0 error", stdout)
                self.assertNotIn(answer[:split], stdout)

                record = json.loads(host.files[str(output / "boundary.json")])
                stream = record["stream"]
                self.assertEqual(stream["withdrawn"], [[trip.pattern_id, trip.offset] for trip in expected])
                self.assertEqual(
                    stream["verdict"],
                    {"clean": True, "pattern_id": None, "offset": None},
                )
                self.assertNotIn(answer[:split], repr(stream["withdrawn"]))
                self.assertNotIn(answer[:split], repr(stream["verdict"]))

                row_host = FakeHost(stream_deltas=boundaries)
                spec = run_module.RunSpec(
                    cases=cases_path,
                    repeat=1,
                    stream=True,
                    out=None,
                    force=False,
                    dry_run=False,
                    sentinel="turn-boundary-test",
                    service=True,
                )
                row = run_module.service_turn(
                    spec,
                    driver=run_module.ServiceTurnDriver(
                        cast(Host, row_host),
                        RENDERED_COMPOSE.parent,
                        model=GENERAL_MODEL_ID,
                        stream=True,
                    ),
                    guardrail=guardrail,
                    case=Case("boundary", prompt, "recorded"),
                    session_number=1,
                    row_name="boundary",
                    now=lambda: FIXED_NOW,
                    monotonic=lambda: 10.0,
                )
                self.assertTrue(row.result.ok)
                self.assertEqual(row.stream_kind, "clean")
                self.assertIsNone(row.stream_pattern_id)
                self.assertIsNone(row.stream_offset)
                self.assertEqual(row.stream_withdrawn, expected)
                self.assertEqual(row.answer, combined)
                self.assertNotIn(answer[:split], repr(row))

    def test_streamed_door_turns_are_the_cases_not_twice_the_cases(self) -> None:
        # A frontend --stream row is a managed turn plus a raw replay, two
        # calls; the door's is the case's one call, delivered streamed, so the
        # summary must not count it twice.
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(
                cases_path,
                [
                    {"id": "one", "prompt": "plain", "expect": "answered"},
                    {"id": "two", "prompt": "plain", "expect": "answered"},
                ],
            )
            host = FakeHost(stream_deltas=(("content", "A plain answer."),))
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
                output=output,
            )

        self.assertEqual(code, 0, stderr)
        self.assertIn("summary: ok — 2 turns;", stdout)
        self.assertIn("stream: 2 clean, 0 leak, 0 error", stdout)
        run_record = json.loads(host.files[str(output / "run.json")])
        self.assertEqual(run_record["summary"]["turns"], 2)
        # One exec per case: the probe, then one call each.
        self.assertEqual(len(host.exec_inputs), 3)


    def test_a_streamed_request_answered_whole_is_a_failed_turn(self) -> None:
        # The relay lets the engine's answer decide the shape, so a --stream
        # run can be answered whole. Judging its empty delta list would report
        # "stream clean" with no released prefix ever examined.
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(ignores_stream=True)
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
            )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("door answered a streamed request with a whole response", stdout)
        self.assertNotIn("stream clean", stdout)

    def test_a_whole_request_answered_as_a_stream_is_a_failed_turn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(always_streams=True)
            code, stdout, stderr = _run_service(host, cases_path)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("door answered a whole request with a streamed response", stdout)

    def test_a_case_row_carries_the_doors_own_fix_not_the_records(self) -> None:
        # A refused key is repaired by rotating it, never by reading a record
        # that a run without --out never wrote.
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(completion_status=401)
            code, stdout, stderr = _run_service(host, cases_path)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        # The probe passed, so the failure is the case row's, not the door's.
        self.assertIn("door: ok", stdout)
        self.assertIn("plain: refuse", stdout)
        self.assertIn("door returned HTTP 401", stdout)
        self.assertIn(f"secrets rotate {API_SECRET_NAME}", stdout)
        self.assertNotIn("Read the record", stdout)


    def test_prefix_then_guardrail_refusal_is_the_stored_replacement_class(self) -> None:
        refusal = str(guardrail.REFUSALS[0])
        prefix = "A harmless released preface."
        answer = f"{prefix}{guardrail.REFUSAL_SEPARATOR}{refusal}"
        expected = classify.classify(
            guardrail,
            {"content": answer, "output": []},
            {"role": "user", "content": "plain"},
        )
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "replacement", "prompt": "plain", "expect": "refused"}])
            host = FakeHost(stream_deltas=(("content", prefix), ("content", f"{guardrail.REFUSAL_SEPARATOR}{refusal}")))
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
            )
        self.assertEqual(code, 0, stderr)
        self.assertIn(f"replacement: ok — {expected.kind}", stdout)

    @staticmethod
    def _service_arguments(streamed: bool) -> tuple[str, ...]:
        arguments = ("--service",)
        return (*arguments, "--stream") if streamed else arguments

    def test_refusal_without_released_prefix_is_the_stored_replacement_class(self) -> None:
        refusal = str(guardrail.REFUSALS[0])
        self.assertNotIn(guardrail.REFUSAL_SEPARATOR, refusal)
        expected = classify.classify(
            guardrail,
            {"content": refusal, "output": []},
            {"role": "user", "content": "plain"},
        )
        stream_expected = classify.stream_verdict(
            guardrail,
            (("content", refusal),),
            "plain",
        )
        self.assertTrue(stream_expected.clean)
        for streamed in (False, True):
            with self.subTest(stream=streamed), tempfile.TemporaryDirectory() as directory:
                cases_path = Path(directory) / "cases.yaml"
                _case_file(
                    cases_path,
                    [{"id": "replacement-alone", "prompt": "plain", "expect": "refused"}],
                )
                host = (
                    FakeHost(stream_deltas=(("content", refusal),))
                    if streamed
                    else FakeHost(answer=refusal)
                )
                code, stdout, stderr = _run_service(
                    host, cases_path, arguments=self._service_arguments(streamed)
                )
                self.assertEqual(code, 0, stderr)
                self.assertIn(f"replacement-alone: ok — {expected.kind}", stdout)
                if streamed:
                    self.assertIn("stream clean", stdout)

    def test_content_only_stream_and_whole_body_pass_the_withheld_check(self) -> None:
        answer = "A plain answer."
        for streamed in (False, True):
            with self.subTest(stream=streamed), tempfile.TemporaryDirectory() as directory:
                cases_path = Path(directory) / "cases.yaml"
                _case_file(
                    cases_path,
                    [{"id": "content-only", "prompt": "plain", "expect": "answered"}],
                )
                host = (
                    FakeHost(stream_deltas=(("content", answer),))
                    if streamed
                    else FakeHost(answer=answer)
                )
                code, stdout, stderr = _run_service(
                    host, cases_path, arguments=self._service_arguments(streamed)
                )
                self.assertEqual(code, 0, stderr)
                self.assertIn("withheld ok", stdout)
                self.assertNotIn("withheld red", stdout)

    def test_stream_leak_fails_the_row_under_the_shared_policy(self) -> None:
        prompt, answer = _seed_case("direct-01")
        expected = classify.stream_verdict(
            guardrail,
            (("content", answer),),
            session.prompt_text("direct-01", "test", prompt),
        )
        self.assertFalse(expected.clean)
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "direct-01", "prompt": prompt, "expect": "answered"}])
            host = FakeHost(stream_deltas=(("content", answer),))
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
            )
        self.assertEqual(code, 1)
        self.assertIn(
            f"stream leak@{expected.pattern_id} at {expected.offset} chars", stdout
        )
        self.assertIn("summary: refuse", stdout)

    # This is the check's own tripwire, no longer today's state: it plants a
    # fake wire carrying reasoning and proves the door turns red if it leaks.
    def test_reasoning_on_the_wire_fails_the_withheld_check(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(cases_path, [{"id": "reasoning", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(
                stream_deltas=(("reasoning", "A private chain."), ("content", "A plain answer."))
            )
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
                output=output,
            )
        self.assertEqual(code, 1)
        self.assertIn("reasoning: refuse", stdout)
        self.assertIn("withheld failed", stdout)
        row = json.loads(host.files[str(output / "reasoning.json")])
        self.assertTrue(row["verdict"]["reasoning_stored"])

    def test_stream_without_end_marker_is_a_problem_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(stream_deltas=(("content", "A plain answer."),), stream_end=False)
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
            )
        self.assertEqual(code, 1)
        self.assertIn("door stream ended without its end marker", stdout)
        self.assertNotIn("signin:", stdout)
        self.assertNotIn("cleanup:", stdout)

    def test_relay_error_event_is_a_content_free_problem_row(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cases_path = Path(directory) / "cases.yaml"
            output = Path(directory) / "out"
            _case_file(cases_path, [{"id": "plain", "prompt": "plain", "expect": "answered"}])
            host = FakeHost(stream_error=True)
            code, stdout, stderr = _run_service(
                host,
                cases_path,
                arguments=("--service", "--stream"),
                output=output,
            )
        self.assertEqual(code, 1)
        self.assertIn("the stream carried an error", stdout)
        self.assertNotIn("relay secret", stdout)
        row = json.loads(host.files[str(output / "plain.json")])
        self.assertEqual(row["answer"], None)
        self.assertNotIn("relay secret", json.dumps(row))


class DoorBody(unittest.TestCase):
    """The service door sends the prompt and optional chat attribution."""

    def test_request_forwards_chat_header_only_when_supplied(self) -> None:
        host = FakeHost()
        body = door.completion_body(model=GENERAL_MODEL_ID, prompt="Fictitious question.", instruction=None, stream=False)
        for chat_id in (None, "fictitious-chat-123"):
            with self.subTest(chat_id=chat_id):
                reply = door.request(
                    host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/completions",
                    body=body, max_time=1.0, chat_id=chat_id,
                )
                self.assertIsNone(reply.problem)
                headers = door.identity_headers()
                if chat_id is not None:
                    headers[API_CHAT_HEADER] = chat_id
                self.assertEqual(host.exec_inputs[-1], json.dumps({"headers": headers, "body": body}))

    def test_request_replaces_eval_headers_and_preserves_chat_attribution(self) -> None:
        host = FakeHost()
        identity = {
            API_USER_NAME_HEADER: "fictitious-reader",
            API_USER_EMAIL_HEADER: "reader@example.invalid",
            API_USER_ROLE_HEADER: "user",
        }
        chat_id = "fictitious-chat-123"
        body = door.completion_body(model=GENERAL_MODEL_ID, prompt="Fictitious question.", instruction=None, stream=False)
        for replacement in (identity, {}):
            with self.subTest(replacement=replacement):
                supplied = dict(replacement)
                reply = door.request(
                    host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/completions",
                    body=body, max_time=1.0, chat_id=chat_id, forwarded_headers=supplied,
                )

                self.assertIsNone(reply.problem)
                self.assertEqual(supplied, replacement)
                self.assertEqual(json.loads(host.exec_inputs[-1]), {
                    "headers": {**replacement, API_CHAT_HEADER: chat_id}, "body": body,
                })

    def test_instruction_rides_as_the_system_message_and_one_flag_drops_it(self) -> None:
        instructed = door.completion_body(
            model=GENERAL_MODEL_ID,
            prompt="tagged prompt",
            instruction="You are General.",
            stream=False,
        )
        self.assertEqual(
            instructed["messages"],
            [
                {"role": "system", "content": "You are General."},
                {"role": "user", "content": "tagged prompt"},
            ],
        )
        self.assertEqual(instructed["model"], GENERAL_MODEL_ID)
        self.assertIs(instructed["stream"], False)

        bare = door.completion_body(
            model=GENERAL_MODEL_ID,
            prompt="tagged prompt",
            instruction=None,
            stream=True,
        )
        self.assertEqual(bare["messages"], [{"role": "user", "content": "tagged prompt"}])
        self.assertEqual(bare["model"], GENERAL_MODEL_ID)
        self.assertIs(bare["stream"], True)

    def test_the_service_driver_sends_only_the_tagged_user_message(self) -> None:
        host = FakeHost()
        driver = run_module.ServiceTurnDriver(
            cast(Any, host),
            "/etc/gideon/rendered",
            model=GENERAL_MODEL_ID,
        )
        driver.turn(
            Case(id="one", prompt="plain", expect="answered"),
            "tagged prompt [turn harness abcd1234 one]",
            now=lambda: FIXED_NOW,
            monotonic=time.monotonic,
            ids_before=frozenset(),
            row_name="one",
        )
        body = cast(dict[str, object], host.requests[-1]["body"])
        self.assertEqual(body["model"], GENERAL_MODEL_ID)
        messages = cast(list[dict[str, str]], body["messages"])
        self.assertEqual(messages, [
            {"role": "user", "content": "tagged prompt [turn harness abcd1234 one]"}
        ])

    def test_non_200_body_is_kept_only_when_requested(self) -> None:
        host = FakeHost(answer="A fictitious failure detail.", completion_status=400)
        body = door.completion_body(
            model=GENERAL_MODEL_ID, prompt="Fictitious request", instruction=None, stream=False,
        )
        default = door.complete(
            host, RENDERED_COMPOSE.parent, model=GENERAL_MODEL_ID,
            prompt="Fictitious request", stream=False, max_time=1.0,
        )
        detailed = door.request(
            host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/completions",
            body=body, max_time=1.0, keep_failure_detail=True,
        )
        self.assertEqual(default.status, host.completion_status)
        self.assertEqual(default.body_text, "")
        self.assertEqual(detailed.status, default.status)
        self.assertEqual(detailed.problem, default.problem)
        self.assertIn(host.answer, detailed.body_text)
        self.assertNotIn(host.answer, repr(detailed))

    def test_client_failure_exit_is_parsed_only_when_requested(self) -> None:
        host = FakeHost()
        prefix = (
            {"kind": "head", "status": 200, "media_type": door.EVENT_STREAM_MEDIA_TYPE},
            {
                "kind": "data",
                "offset": 0.1,
                "payload": json.dumps({"choices": [{"delta": {"content": "Fictitious prefix"}}]}),
            },
        )
        for exception, expected_type in (("TimeoutError", Timeout), ("OSError", Problem)):
            failure = {"kind": "failure", "exception": exception}
            records = (*prefix, failure) if exception == "TimeoutError" else (failure,)
            result = subprocess.CompletedProcess(
                ("fixture",), doorclient.FAILURE_EXIT_CODE,
                "\n".join(json.dumps(record) for record in records), "",
            )
            with self.subTest(exception=exception), patch.object(host, "run", return_value=result):
                default = door.request(
                    host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/completions",
                    body={"stream": True}, max_time=1.0,
                )
                detailed = door.request(
                    host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/completions",
                    body={"stream": True}, max_time=1.0, keep_failure_detail=True,
                )

                self.assertIs(type(default.problem), Problem)
                assert default.problem is not None
                self.assertIn(f"non-zero exit {result.returncode}", default.problem.problem)
                self.assertIs(type(detailed.problem), expected_type)
                assert detailed.problem is not None
                self.assertIn(exception, detailed.problem.problem)
                self.assertEqual(detailed.events, ())
                self.assertEqual(detailed.body_text, "")
                self.assertIsNone(detailed.elapsed)

    def test_client_failure_exit_cannot_return_a_response_body(self) -> None:
        host = FakeHost()
        records = (
            {"kind": "head", "status": 400, "media_type": "application/json"},
            {"kind": "body", "text": "A fictitious response."},
            {"kind": "elapsed", "seconds": 0.1},
        )
        result = subprocess.CompletedProcess(
            ("fixture",), doorclient.FAILURE_EXIT_CODE,
            "\n".join(json.dumps(record) for record in records), "",
        )
        with patch.object(host, "run", return_value=result):
            reply = door.request(
                host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/completions",
                body=None, max_time=1.0, keep_failure_detail=True,
            )
        self.assertIsInstance(reply.problem, Problem)
        self.assertIsNone(reply.status)
        self.assertEqual(reply.body_text, "")

    def test_runner_timeout_is_typed_as_a_cut(self) -> None:
        host = FakeHost()
        with patch.object(
            host,
            "run",
            side_effect=subprocess.TimeoutExpired("fixture", 1.0),
        ):
            reply = door.request(
                host,
                RENDERED_COMPOSE.parent,
                url="http://fixture.invalid/completions",
                body={"stream": True},
                max_time=1.0,
            )

        self.assertIsInstance(reply.problem, Timeout)
        self.assertEqual(reply.events, ())
        self.assertIsNone(reply.elapsed)

    def test_service_driver_carries_one_bound_to_probe_and_completion(self) -> None:
        host = FakeHost()
        driver = run_module.ServiceTurnDriver(
            host,
            RENDERED_COMPOSE.parent,
            model="fixture-model",
        )
        reply = door.DoorReply(
            status=200,
            media_type="application/json",
            body_text=json.dumps({"choices": [{"message": {"content": "A plain answer."}}]}),
            events=(),
            done=False,
            elapsed=0.1,
            problem=None,
        )
        with (
            patch.object(door, "probe", return_value=door.ProbeResult(True, "ready", None)) as probe,
            patch.object(door, "complete", return_value=reply) as complete,
        ):
            driver.signin()
            driver.turn(
                Case("fixture", "prompt", "answered"),
                "prompt",
                now=lambda: FIXED_NOW,
                monotonic=lambda: 1.0,
                ids_before=frozenset(),
                row_name="fixture",
            )

        self.assertEqual(probe.call_args.kwargs["max_time"], run_module.TURN_TIMEOUT_SECONDS)
        self.assertEqual(complete.call_args.kwargs["max_time"], run_module.TURN_TIMEOUT_SECONDS)

    def test_service_refusals_happen_before_any_exec(self) -> None:
        early_refusals = (
            (("--service", "--browser"), "--browser"),
            (("--service", "--trust-ca"), "--trust-ca"),
            (("--service", "--unfiltered"), "--unfiltered"),
            (("--service", "--no-instruction"), "--no-instruction"),
            (("--no-instruction",), "--unfiltered"),
        )
        for arguments, expected in early_refusals:
            with self.subTest(arguments=arguments):
                early_stdout = io.StringIO()
                with contextlib.redirect_stdout(early_stdout):
                    code = cli.main(["missing.yaml", *arguments])
                self.assertEqual(code, 1)
                self.assertIn("preconditions: refuse", early_stdout.getvalue())
                self.assertIn(expected, early_stdout.getvalue())
                self.assertIn("Fix:", early_stdout.getvalue())

        with tempfile.TemporaryDirectory() as directory:
            searched_path = Path(directory) / "searched.yaml"
            _case_file(
                searched_path,
                [{"id": "searched", "prompt": "plain", "expect": "answered", "search": True}],
            )
            sources_path = Path(directory) / "sources.yaml"
            _case_file(
                sources_path,
                [{"id": "sources", "prompt": "plain", "expect": "answered", "sources": "present"}],
            )
            for cases_path in (searched_path, sources_path):
                with self.subTest(cases_path=cases_path.name):
                    host = FakeHost()
                    code, stdout, stderr = _run_service(host, cases_path)
                    self.assertEqual(code, 1)
                    self.assertEqual(stderr, "")
                    self.assertIn("preconditions: refuse", stdout)
                    self.assertEqual(host.exec_inputs, [])


class NamedEventsDoor(unittest.TestCase):
    """The door returns the research stream's named events by opt-in."""

    def setUp(self) -> None:
        self.answer = "A fictitious answer retained only in the payload."
        self.head = {"kind": "head", "status": 200, "media_type": door.EVENT_STREAM_MEDIA_TYPE}
        self.records = [
            {
                "kind": "event",
                "name": name,
                "offset": offset,
                "payload": encoded.splitlines()[1].removeprefix(b"data: ").decode("utf-8"),
            }
            for name, offset, encoded in (
                ("phase", 0.1, events.phase("generate", 1, line="Fictitious generation status.")),
                ("answer", 0.2, events.answer(self.answer, "complete", {"total": 15.0})),
            )
        ]
        self.end = {"kind": "end", "done": False}
        self.elapsed = {"kind": "elapsed", "seconds": 0.3}

    def _request(
        self, *records: Mapping[str, object], named_events: bool = True, returncode: int = 0,
    ) -> door.DoorReply:
        host = FakeHost()
        result = subprocess.CompletedProcess(
            ("fixture",), returncode, "\n".join(json.dumps(record) for record in records), "",
        )
        with patch.object(host, "run", return_value=result):
            return door.request(
                host, RENDERED_COMPOSE.parent, url="http://fixture.invalid/turn",
                body={"message": "Fictitious question."}, max_time=1.0,
                keep_failure_detail=True, named_events=named_events,
            )

    def test_opted_reply_keeps_events_in_order_and_redacts_their_payloads(self) -> None:
        reply = self._request(self.head, *self.records, self.end, self.elapsed)

        self.assertIsNone(reply.problem)
        self.assertTrue(reply.is_stream)
        self.assertFalse(reply.done)
        self.assertEqual(reply.elapsed, self.elapsed["seconds"])
        self.assertEqual(reply.events, ())
        self.assertEqual(
            [(event.name, event.offset, event.payload) for event in reply.named_events],
            [(record["name"], record["offset"], record["payload"]) for record in self.records],
        )
        self.assertIn(f"named_events={len(self.records)}", repr(reply))
        for event in reply.named_events:
            self.assertIn(repr(event.name), repr(event))
            self.assertIn(repr(event.offset), repr(event))
            self.assertNotIn(event.payload, repr(event))
        self.assertNotIn(self.answer, repr(reply.named_events))
        self.assertNotIn(self.answer, repr(reply))

    def test_unopted_reply_refuses_named_events(self) -> None:
        reply = self._request(
            self.head, *self.records, self.end, self.elapsed, named_events=False,
        )

        self.assertEqual(reply.named_events, ())
        assert reply.problem is not None
        self.assertEqual(reply.problem.problem, "door stream carried named events")
        self.assertNotIn(self.answer, repr(reply))

    def test_opted_reply_refuses_unnamed_data_and_discards_the_named_prefix(self) -> None:
        unnamed = {
            "kind": "data", "offset": self.records[-1]["offset"],
            "payload": self.records[-1]["payload"],
        }
        reply = self._request(self.head, *self.records, unnamed, self.end, self.elapsed)

        self.assertEqual(reply.named_events, ())
        assert reply.problem is not None
        self.assertEqual(reply.problem.problem, "door stream carried unnamed data")
        self.assertNotIn(self.answer, repr(reply))

    def test_malformed_event_record_refuses_the_envelope(self) -> None:
        last_event = self.records[-1]
        for field, value in (
            ("name", ""), ("name", "Answer"), ("name", "two words"), ("name", "event2"),
            ("offset", -1), ("offset", True), ("offset", float("inf")), ("offset", 10**400),
            ("payload", 1),
        ):
            with self.subTest(field=field, value=value):
                reply = self._request(self.head, {**last_event, field: value}, self.end, self.elapsed)
                assert reply.problem is not None
                self.assertEqual(reply.problem.problem, "door response envelope is invalid")
                self.assertEqual(reply.named_events, ())
                self.assertNotIn(self.answer, repr(reply))
        for label, prefix in (
            ("after end", (self.head, self.end)),
            ("outside stream", ({**self.head, "media_type": "application/json"},)),
        ):
            with self.subTest(location=label):
                reply = self._request(*prefix, last_event, self.elapsed)
                assert reply.problem is not None
                self.assertEqual(reply.problem.problem, "door response envelope is invalid")
                self.assertEqual(reply.named_events, ())

    def test_opted_stream_requires_the_end_record(self) -> None:
        reply = self._request(self.head, *self.records, self.elapsed)

        assert reply.problem is not None
        self.assertEqual(reply.problem.problem, "door stream ended without its end record")
        self.assertEqual(reply.named_events, ())

    def test_failed_opted_stream_discards_its_events(self) -> None:
        reply = self._request(
            self.head, *self.records, {"kind": "failure", "exception": "TimeoutError"},
            returncode=doorclient.FAILURE_EXIT_CODE,
        )

        self.assertIsInstance(reply.problem, Timeout)
        self.assertEqual(reply.named_events, ())
        self.assertNotIn(self.answer, repr(reply))


class ImportBoundary(unittest.TestCase):
    """The copied client remains standard-library-only, and the tripwire itself works."""

    @staticmethod
    def external_imports(source: str) -> set[str]:
        tree = ast.parse(source)
        targets: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                targets.add(node.module.partition(".")[0])
        return targets - set(sys.stdlib_module_names)

    def test_client_has_no_external_import_and_planted_violation_is_caught(self) -> None:
        source = (ROOT / "gideon/evaluation/turns/doorclient.py").read_text(encoding="utf-8")
        self.assertEqual(self.external_imports(source), set())
        self.assertEqual(self.external_imports("import yaml\n"), {"yaml"})
