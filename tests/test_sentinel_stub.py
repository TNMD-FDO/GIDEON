"""Hosted-tier contracts for the frontend and search sentinel's stub."""

import ast
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import runpy
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

from gideon.host.render.api import (
    API_CHAT_HEADER,
    API_SOURCE_HEADER,
    API_USER_ID_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.turn import events

ROOT = Path(__file__).resolve().parent.parent
STUB_PATH = ROOT / "tests/contract/sentinel/stub.py"


def load_stub() -> Any:
    spec = importlib.util.spec_from_file_location("search_sentinel_stub", STUB_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


STUB = load_stub()
MODES = ("ok", "engine-error", "brave-error")

RESPONSE_START_MARKER = "<stdout has no getvalue>"


class RecordingStubHandler(STUB.StubHandler):  # type: ignore[name-defined]
    response_start_log: str = RESPONSE_START_MARKER

    def send_response(self, code: int, message: str | None = None) -> None:
        getvalue = getattr(sys.stdout, "getvalue", None)
        type(self).response_start_log = (
            getvalue() if getvalue is not None else RESPONSE_START_MARKER
        )
        super().send_response(code, message)


class StubServerTests(unittest.TestCase):
    server: Any
    thread: threading.Thread
    port: int

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = STUB.ThreadingHTTPServer(("127.0.0.1", 0), RecordingStubHandler)
        cls.port = int(cls.server.server_address[1])
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        STUB.MODE = "ok"
        STUB.SENTINEL = "fixture-sentinel"
        STUB.MODEL_ID = "fixture-model"
        RecordingStubHandler.response_start_log = RESPONSE_START_MARKER

    def request(
        self, method: str, path: str, body: object | None = None
    ) -> tuple[int, dict[str, str], bytes, str]:
        """Return the response and redirected log.

        The log is read the instant the response has been read, which is exact
        because the stub writes the line before its first response byte.
        """

        encoded = None
        headers: dict[str, str] = {}
        if body is not None:
            encoded = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(encoded))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
            connection.request(method, path, body=encoded, headers=headers)
            response = connection.getresponse()
            result = (
                response.status,
                {name.lower(): value for name, value in response.getheaders()},
                response.read(),
            )
            connection.close()
        return (*result, output.getvalue())

    def test_request_line_is_written_before_the_response(self) -> None:
        requests = (
            ("GET", "/health", None),
            ("GET", "/brave/search?q=fixture-sentinel", None),
            (
                "POST",
                "/v1/chat/completions",
                {"model": STUB.MODEL_ID, "stream": True},
            ),
        )
        for mode in MODES:
            STUB.MODE = mode
            for method, path, body in requests:
                with self.subTest(mode=mode, method=method, path=path):
                    _status, _headers, _body, log = self.request(method, path, body)
                    self.assertEqual(RecordingStubHandler.response_start_log, log)
                    self.assertTrue(log.endswith("\n"))

    def test_health_and_models_have_openai_shape_in_all_modes(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                STUB.MODE = mode
                status, _headers, body, _log = self.request("GET", "/health")
                self.assertEqual((status, body), (200, b"ok\n"))
                status, _headers, body, _log = self.request("GET", "/v1/models")
                self.assertEqual(status, 200)
                document = json.loads(body)
                self.assertEqual(document["object"], "list")
                self.assertEqual(document["data"][0]["id"], STUB.MODEL_ID)

    def test_chat_completions_return_the_query_object_in_all_modes(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                STUB.MODE = mode
                status, _headers, body, _log = self.request(
                    "POST",
                    "/v1/chat/completions",
                    {"model": STUB.MODEL_ID, "stream": False},
                )
                self.assertEqual(status, 200)
                message = json.loads(body)["choices"][0]["message"]
                self.assertEqual(
                    json.loads(message["content"]), {"queries": [STUB.SENTINEL]}
                )

    def test_streamed_completion_has_deltas_finish_and_done_in_all_modes(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                STUB.MODE = mode
                status, headers, body, _log = self.request(
                    "POST",
                    "/v1/chat/completions",
                    {"model": STUB.MODEL_ID, "stream": True},
                )
                self.assertEqual(status, 200)
                self.assertTrue(headers["content-type"].startswith("text/event-stream"))
                events = body.decode().split("\n\n")
                self.assertEqual(events[-2], "data: [DONE]")
                chunks = [json.loads(event.removeprefix("data: ")) for event in events[:-2]]
                self.assertEqual(chunks[1]["choices"][0]["delta"]["content"], "Stub completion.")
                self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")

    def test_search_engines_and_pages_have_their_fixed_shapes_in_all_modes(self) -> None:
        for mode in MODES:
            with self.subTest(mode=mode):
                STUB.MODE = mode
                status, _headers, body, _log = self.request("GET", "/json?q=fixture-sentinel")
                self.assertEqual(status, 200)
                results = json.loads(body)
                self.assertEqual(len(results), 3)
                self.assertEqual(
                    [result["url"] for result in results],
                    [f"{STUB.PAGE_ORIGIN}/page/{number}" for number in range(1, 4)],
                )
                self.assertRegex(STUB.PAGE_ORIGIN, r"^http://[a-z]+(\.[a-z]+)+:8000$")
                self.assertNotIn(STUB.SENTINEL.encode(), body)

                status, _headers, body, _log = self.request("GET", "/search?q=fixture-sentinel")
                self.assertEqual(status, 500 if mode == "engine-error" else 200)
                if mode == "engine-error":
                    self.assertEqual(body, b"stub engine error\n")
                else:
                    self.assertEqual(body, b"<html><body></body></html>")

                status, _headers, body, _log = self.request("GET", "/searxng/search")
                self.assertEqual((status, body), (500, b"stub SearXNG failure\n"))
                status, _headers, body, _log = self.request("GET", "/page/2")
                self.assertEqual(status, 200)
                self.assertIn(b"<title>Stub page 2</title>", body)
                self.assertIn(b"<p>Stub page 2.</p>", body)

    def test_brave_error_page_has_the_bare_query_as_its_first_array_token(self) -> None:
        STUB.MODE = "brave-error"
        STUB.SENTINEL = "gideon-sentinel-" + "a" * 12
        for query in (STUB.SENTINEL, "fictitious query"):
            with self.subTest(query=query):
                status, headers, body, log = self.request(
                    "GET", f"/brave/search?q={quote(query, safe='')}"
                )
                self.assertEqual(status, 200)
                self.assertTrue(headers["content-type"].startswith("text/html"))
                text = body.decode()
                self.assertTrue(text.startswith("<script>kit.start(app, element, {data: ["))
                self.assertTrue(text.endswith("]})</script>"))
                array = text.split("data: [", 1)[1].split("]", 1)[0]
                self.assertEqual(array, query)
                self.assertIn(query, array[:40])
                marker = "yes" if query == STUB.SENTINEL else "no"
                self.assertEqual(log.strip(), f"GET /brave/search status=200 sentinel={marker}")
                self.assertNotIn(query, log)
                self.assertNotIn("?", log)
                self.assertEqual(RecordingStubHandler.response_start_log, log)

    def test_brave_route_is_a_logged_404_outside_its_error_mode(self) -> None:
        for mode in MODES:
            if mode == "brave-error":
                continue
            with self.subTest(mode=mode):
                STUB.MODE = mode
                status, _headers, body, log = self.request(
                    "GET", "/brave/search?q=fixture-sentinel"
                )
                self.assertEqual((status, body), (404, b"not found\n"))
                self.assertEqual(log.strip(), "GET /brave/search status=404 sentinel=yes")
                self.assertNotIn(STUB.SENTINEL, log)

    def test_request_line_is_content_free_and_marks_only_matching_q(self) -> None:
        _status, _headers, _body, log = self.request("GET", "/json?q=fixture-sentinel")
        self.assertEqual(log.strip(), "GET /json status=200 sentinel=yes")
        self.assertNotIn("?", log)
        self.assertNotIn(STUB.SENTINEL, log)

        _status, _headers, _body, log = self.request(
            "GET", "/json?q=private%20query"
        )
        self.assertEqual(log.strip(), "GET /json status=200 sentinel=no")
        self.assertNotIn("private query", log)

        _status, _headers, _body, log = self.request(
            "POST",
            "/v1/chat/completions",
            {"messages": [{"content": STUB.SENTINEL}], "stream": False},
        )
        self.assertEqual(log.strip(), "POST /v1/chat/completions status=200 sentinel=no")
        self.assertNotIn(STUB.SENTINEL, log)

    def test_unknown_path_is_a_logged_404(self) -> None:
        status, _headers, body, log = self.request("GET", "/unknown?q=fixture-sentinel")
        self.assertEqual((status, body), (404, b"not found\n"))
        self.assertEqual(log.strip(), "GET /unknown status=404 sentinel=yes")
        self.assertNotIn(STUB.SENTINEL, log)


class TurnRouteTests(unittest.TestCase):
    name = "fictitious-turn"
    key = "fictitious-stub-key"

    def setUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.scripts = directory / "scripts"
        self.scripts.mkdir()
        verdicts = directory / "verdicts"
        verdicts.mkdir()
        self.verdict = verdicts / f"{self.name}.json"
        self.enterContext(patch.multiple(STUB, TURN_DIR=directory, API_KEY=self.key))
        self.history = [{"role": "user", "text": "Fictitious earlier question."}]
        self.expected = {
            "email": "reader@example.invalid",
            "user_id": "fictitious-user",
            "chat_id": "fictitious-chat",
            "message_id": "fictitious-message",
            "parent_message_id": None,
            "kb_ids": None,
            "file_ids": None,
            "history": self.history,
        }
        self.headers = {
            "Authorization": f"Bearer {self.key}",
            API_SOURCE_HEADER: self.expected["email"],
            API_USER_ID_HEADER: self.expected["user_id"],
            API_CHAT_HEADER: self.expected["chat_id"],
        }
        self.body: dict[str, object] = {
            "message": "Fictitious latest question.",
            "message_id": self.expected["message_id"],
            "history": self.history,
            "session_token": "fictitious-session-token",
        }

    def stage(self, **reply: object) -> None:
        document = {"name": self.name, "expect": self.expected, **reply}
        (self.scripts / "next.json").write_text(json.dumps(document), encoding="utf-8")

    def gate(self, number: int) -> Path:
        return self.scripts / f"{self.name}.{number}.gate"

    def handler(self) -> Any:
        """Provide in-memory HTTP streams to the same handler dispatched by the server."""

        handler = object.__new__(STUB.StubHandler)
        body = json.dumps(self.body).encode()
        headers = {**self.headers, "Content-Length": str(len(body))}
        encoded_headers = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        handler.headers = http.client.parse_headers(io.BytesIO((encoded_headers + "\r\n").encode()))
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler.command = "POST"
        handler.path = "/turn"
        handler.request_version = "HTTP/1.1"
        handler.requestline = "POST /turn HTTP/1.1"
        handler.close_connection = False
        return handler

    def post(self, handler: Any) -> tuple[bytes, bytes, str]:
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            handler.do_POST()
        headers, _, body = handler.wfile.getvalue().partition(b"\r\n\r\n")
        return headers, body, log.getvalue()

    def test_wrong_or_missing_bearer_is_refused_before_reading_a_script(self) -> None:
        self.stage(groups=[])
        for bearer in ("Bearer fictitious-wrong-key", None):
            with self.subTest(bearer=bearer):
                handler = self.handler()
                del handler.headers["Authorization"]
                if bearer is not None:
                    handler.headers["Authorization"] = bearer
                headers, body, log = self.post(handler)
                self.assertTrue(headers.startswith(b"HTTP/1.1 401 "))
                self.assertEqual(body, b"unauthorized\n")
                self.assertEqual(log, "POST /turn status=401 sentinel=no\n")
                self.assertFalse(self.verdict.exists())
                self.assertEqual(handler.rfile.tell(), 0)

    def test_each_group_is_held_for_its_gate_and_flushed(self) -> None:
        first = events.text("Fictitious first paragraph.\n\n")
        last = events.answer("Fictitious final answer.", "complete", {})
        self.stage(groups=[first.decode(), last.decode()])
        handler = self.handler()
        flushed: list[bytes] = []
        gates = iter(((1, b""), (2, first)))

        def release_gate(seconds: float) -> None:
            number, sent = next(gates)
            self.assertEqual(handler.wfile.getvalue().partition(b"\r\n\r\n")[2], sent)
            if sent:
                self.assertEqual(flushed[-1], sent)
            self.assertEqual(json.loads(self.verdict.read_text()), dict.fromkeys(self.expected, True))
            self.gate(number).touch()

        def flush() -> None:
            flushed.append(handler.wfile.getvalue().partition(b"\r\n\r\n")[2])

        with patch.object(STUB.time, "sleep", side_effect=release_gate) as sleep, patch.object(handler.wfile, "flush", flush):
            headers, body, _log = self.post(handler)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(flushed, [first, first + last])
        self.assertIn(b"Content-Type: text/event-stream", headers)
        self.assertEqual(body, first + last)

    def test_verdicts_record_only_the_keys_and_request_matches(self) -> None:
        self.stage(expect={**self.expected, "message": self.body["message"], "form_request": None}, groups=[])
        self.headers[API_SOURCE_HEADER] = "different-reader@example.invalid"
        self.body["message_id"] = "fictitious-different-message"
        self.body["history"] = [*self.history, {"role": "assistant", "text": "Fictitious extra text."}]
        headers, body, log = self.post(self.handler())
        self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
        self.assertEqual(body, b"")
        self.assertEqual(log, "POST /turn status=200 sentinel=no\n")
        self.assertEqual(list(self.verdict.parent.iterdir()), [self.verdict])
        self.assertEqual(json.loads(self.verdict.read_text()), {
            "email": False, "user_id": True, "chat_id": True, "message_id": False,
            "parent_message_id": True, "kb_ids": True, "file_ids": True, "history": False,
            "message": True, "form_request": True,
        })

    def test_parent_verdict_distinguishes_absent_null_and_matching_id(self) -> None:
        parent = "fictitious-parent-answer"
        for expected, supplied, verdict in (
            (None, {}, True), (None, {"parent_message_id": None}, False),
            (None, {"parent_message_id": parent}, False), (parent, {}, False),
            (parent, {"parent_message_id": parent}, True), (parent, {"parent_message_id": "fictitious-other"}, False),
        ):
            with self.subTest(expected=expected, supplied=supplied):
                self.stage(expect={**self.expected, "parent_message_id": expected}, groups=[])
                self.body.pop("parent_message_id", None)
                self.body.update(supplied)
                headers, _, _ = self.post(self.handler())
                self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
                self.assertEqual(json.loads(self.verdict.read_text())["parent_message_id"], verdict)

    def test_kb_ids_verdict_requires_absence_or_the_exact_list(self) -> None:
        ids = ["fictitious-b", "fictitious-a"]
        for expected, supplied, verdict in (
            (None, {}, True), (None, {"kb_ids": None}, False), (None, {"kb_ids": []}, False),
            (None, {"kb_ids": ids}, False), (ids, {}, False), (ids, {"kb_ids": ids}, True),
            (ids, {"kb_ids": ids[::-1]}, False),
        ):
            with self.subTest(expected=expected, supplied=supplied):
                self.stage(expect={**self.expected, "kb_ids": expected}, groups=[])
                self.body.pop("kb_ids", None)
                self.body.update(supplied)
                headers, _, _ = self.post(self.handler())
                self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
                self.assertEqual(json.loads(self.verdict.read_text())["kb_ids"], verdict)

    def test_file_ids_verdict_requires_absence_or_the_exact_list(self) -> None:
        ids = ["fictitious-file-b", "fictitious-file-a"]
        for expected, supplied, verdict in (
            (None, {}, True), (None, {"file_ids": None}, False), (None, {"file_ids": []}, False),
            (None, {"file_ids": ids}, False), (ids, {}, False), (ids, {"file_ids": ids}, True),
            (ids, {"file_ids": ids[::-1]}, False),
        ):
            with self.subTest(expected=expected, supplied=supplied):
                self.stage(expect={**self.expected, "file_ids": expected}, groups=[])
                self.body.pop("file_ids", None)
                self.body.update(supplied)
                headers, _, _ = self.post(self.handler())
                self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
                self.assertEqual(json.loads(self.verdict.read_text())["file_ids"], verdict)

    def test_refusal_script_sends_json_before_any_stream(self) -> None:
        refusal = {"error": {"message": "Fictitious refusal."}}
        self.stage(refusal={"status": 403, "body": refusal})
        headers, body, log = self.post(self.handler())
        self.assertTrue(headers.startswith(b"HTTP/1.1 403 "))
        self.assertIn(b"Content-Type: application/json", headers)
        self.assertEqual(json.loads(body), refusal)
        self.assertEqual(log, "POST /turn status=403 sentinel=no\n")
        self.assertEqual(json.loads(self.verdict.read_text()), dict.fromkeys(self.expected, True))

    def test_stream_can_close_after_a_group_without_a_terminal_event(self) -> None:
        partial = events.text("Fictitious partial answer.")
        self.stage(groups=[partial.decode()])
        self.gate(1).touch()
        handler = self.handler()
        headers, body, _log = self.post(handler)
        self.assertIn(b"Connection: close", headers)
        self.assertTrue(handler.close_connection)
        self.assertEqual(body, partial)

    def _assert_received_chat_ids(self, chat_ids: list[str]) -> None:
        self.stage(expect={**self.expected, "chat_id": None}, groups=[])
        handler = self.handler()
        del handler.headers[API_CHAT_HEADER]
        for chat_id in chat_ids:
            handler.headers.add_header(API_CHAT_HEADER, chat_id)

        headers, _body, _log = self.post(handler)
        self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
        self.assertEqual(json.loads(self.verdict.read_text()), {
            "email": True,
            "user_id": True,
            "message_id": True,
            "parent_message_id": True,
            "kb_ids": True,
            "file_ids": True,
            "history": True,
            "received_chat_id": chat_ids,
        })

    def test_null_chat_id_expectation_records_one_header_value(self) -> None:
        self._assert_received_chat_ids(["fictitious-new-chat"])

    def test_null_chat_id_expectation_records_no_values_for_an_absent_header(self) -> None:
        self._assert_received_chat_ids([])

    def test_null_chat_id_expectation_records_repeated_header_values_in_order(self) -> None:
        self._assert_received_chat_ids(["fictitious-second-chat", "fictitious-first-chat"])

    def test_missing_chat_id_expectation_refuses_without_a_verdict(self) -> None:
        del self.expected["chat_id"]
        self.stage(groups=[])

        headers, body, _log = self.post(self.handler())
        self.assertTrue(headers.startswith(b"HTTP/1.1 500 "))
        self.assertEqual(body, b"unreadable turn script\n")
        self.assertEqual(list(self.verdict.parent.iterdir()), [])

    def test_missing_kb_ids_expectation_refuses_without_a_verdict(self) -> None:
        del self.expected["kb_ids"]
        self.stage(groups=[])

        headers, body, _log = self.post(self.handler())
        self.assertTrue(headers.startswith(b"HTTP/1.1 500 "))
        self.assertEqual(body, b"unreadable turn script\n")
        self.assertEqual(list(self.verdict.parent.iterdir()), [])

    def test_missing_file_ids_expectation_refuses_without_a_verdict(self) -> None:
        del self.expected["file_ids"]
        self.stage(groups=[])

        headers, body, _log = self.post(self.handler())
        self.assertTrue(headers.startswith(b"HTTP/1.1 500 "))
        self.assertEqual(body, b"unreadable turn script\n")
        self.assertEqual(list(self.verdict.parent.iterdir()), [])


class ProcessRouteTests(unittest.TestCase):
    key = "fictitious-extraction-key"
    turn_key = "fictitious-turn-key"

    def setUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.scripts = directory / "scripts"
        self.scripts.mkdir()
        self.verdicts = directory / "verdicts"
        self.verdicts.mkdir()
        self.enterContext(patch.multiple(STUB, TURN_DIR=directory, API_KEY=self.turn_key, EXTRACTION_KEY=self.key))
        self.body = b"Fictitious upload bytes.\x00\xff"
        self.headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "audio/wav",
            "X-Filename": "fictitious-upload.wav",
            API_USER_NAME_HEADER: "Fictitious Reader",
            API_SOURCE_HEADER: "fictitious-reader@example.invalid",
            API_USER_ROLE_HEADER: "fictitious-role",
            API_USER_ID_HEADER: "fictitious-reader-id",
        }

    def stage(self, **reply: object) -> None:
        (self.scripts / "process.json").write_text(json.dumps(reply), encoding="utf-8")

    def put(self) -> tuple[bytes, bytes, str, str]:
        handler = object.__new__(RecordingStubHandler)
        headers = {**self.headers, "Content-Length": str(len(self.body))}
        encoded_headers = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        handler.headers = http.client.parse_headers(io.BytesIO((encoded_headers + "\r\n").encode()))
        handler.rfile = io.BytesIO(self.body)
        handler.wfile = io.BytesIO()
        handler.command = "PUT"
        handler.path = "/process"
        handler.request_version = "HTTP/1.1"
        handler.requestline = "PUT /process HTTP/1.1"
        handler.close_connection = False

        before = set(self.verdicts.iterdir())
        at_response: set[Path] = set()
        send = handler.send_response

        def send_response(code: int, message: str | None = None) -> None:
            at_response.update(self.verdicts.iterdir())
            send(code, message)

        log = io.StringIO()
        with contextlib.redirect_stdout(log), patch.object(handler, "send_response", side_effect=send_response):
            handler.do_PUT()
        after = set(self.verdicts.iterdir())
        self.assertEqual(at_response, after)
        self.assertTrue(before <= after)
        self.assertEqual(len(after - before), 1)
        record = (after - before).pop()
        self.assertRegex(record.name, r"^process-[0-9a-f]{32}\.json$")
        self.assertEqual(RecordingStubHandler.response_start_log, log.getvalue())
        response_headers, _, body = handler.wfile.getvalue().partition(b"\r\n\r\n")
        return response_headers, body, log.getvalue(), record.read_text(encoding="utf-8")

    def assert_record(
        self, record: str, status: int, *, key_matched: bool = True,
        file_id: str | None = None, boundary: str = "end", name_matched: bool = False,
    ) -> None:
        self.assertEqual(json.loads(record), {
            "key_matched": key_matched,
            "file_id": file_id,
            "boundary": boundary,
            "name_matched": name_matched,
            "content_type": self.headers.get("Content-Type"),
            "byte_count": len(self.body),
            "sha256": hashlib.sha256(self.body).hexdigest(),
            "status": status,
        })

    def test_filename_records_only_a_uuid_prefix_and_the_boundary_class(self) -> None:
        file_id = "abcdef01-2345-4678-9abc-def012345678"
        marker = "FICTITIOUS_PRIVATE_NAME"
        for filename, expected, boundary in (
            (f"{file_id}_{marker}.txt", file_id, "underscore"),
            (f"{file_id}.{marker}", file_id, "dot"),
            (file_id, file_id, "end"),
            (f"{file_id}-{marker}", file_id, "other"),
            (f"{marker}.txt", None, "end"),
            (f"{marker:0<36}_{marker}", None, "underscore"),
            (None, None, "end"),
        ):
            with self.subTest(filename=filename):
                if filename is None:
                    self.headers.pop("X-Filename")
                else:
                    self.headers["X-Filename"] = filename
                _, _, log, record = self.put()
                self.assert_record(record, 200, file_id=expected, boundary=boundary)
                self.assertNotIn(marker, record + log)

    def test_name_matches_only_the_staged_name_after_an_underscore_boundary(self) -> None:
        file_id = "abcdef01-2345-4678-9abc-def012345678"
        staged = "FICTITIOUS PRIVATE [1] NAME.txt"
        (self.scripts / "process-name.txt").write_text(staged, encoding="utf-8")
        for filename, boundary, matched in (
            (f"{file_id}_{quote(staged)}", "underscore", True),
            (f"{file_id}_{staged}", "underscore", True),
            (f"{file_id}_{quote(staged)}x", "underscore", False),
            (f"{file_id}.{quote(staged)}", "dot", False),
            (f"{file_id}_FICTITIOUS_OTHER_NAME.txt", "underscore", False),
        ):
            with self.subTest(filename=filename):
                self.headers["X-Filename"] = filename
                _, _, log, record = self.put()
                self.assert_record(record, 200, file_id=file_id, boundary=boundary, name_matched=matched)
                self.assertNotIn("FICTITIOUS", record + log)

    def test_extraction_key_is_loaded_from_its_own_environment_name(self) -> None:
        with patch.dict(os.environ, {"STUB_API_KEY": self.turn_key, "STUB_EXTRACTION_KEY": self.key}, clear=True):
            loaded = runpy.run_path(str(STUB_PATH))
        self.assertEqual(loaded["EXTRACTION_KEY"], self.key)
        self.assertEqual(loaded["API_KEY"], self.turn_key)
        with patch.dict(os.environ, {"STUB_API_KEY": self.turn_key}, clear=True):
            loaded = runpy.run_path(str(STUB_PATH))
        self.assertEqual(loaded["EXTRACTION_KEY"], "")

    def test_wrong_missing_turn_or_unset_key_refuses_and_records_the_call(self) -> None:
        # Authentication precedes script selection, even when a script cannot be read.
        (self.scripts / "process.json").write_text("{", encoding="utf-8")
        for configured_key, bearer in (
            (self.key, "Bearer fictitious-wrong-key"),
            (self.key, f"Bearer {self.turn_key}"),
            (self.key, None),
            ("", f"Bearer {self.key}"),
            ("", "Bearer "),
            ("", None),
        ):
            with self.subTest(configured_key=configured_key, bearer=bearer):
                self.headers.pop("Authorization", None)
                if bearer is not None:
                    self.headers["Authorization"] = bearer
                with patch.object(STUB, "EXTRACTION_KEY", configured_key):
                    headers, body, log, record = self.put()
                self.assertTrue(headers.startswith(b"HTTP/1.1 401 "))
                self.assertEqual(body, b"unauthorized\n")
                self.assertEqual(log, "PUT /process status=401 sentinel=no\n")
                self.assert_record(record, 401, key_matched=False)

    def test_default_reply_is_one_fixed_sentence_and_repeated_calls_get_separate_records(self) -> None:
        for _ in range(2):
            headers, body, log, record = self.put()
            self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
            self.assertIn(b"Content-Type: application/json", headers)
            self.assertEqual(json.loads(body), {"page_content": "Stub extracted text.", "metadata": {}})
            self.assertEqual(log, "PUT /process status=200 sentinel=no\n")
            self.assert_record(record, 200)
        self.assertEqual(len(list(self.verdicts.iterdir())), 2)

    def test_staged_success_returns_text_and_records_only_content_free_request_fields(self) -> None:
        text = "Fictitious extracted passage."
        self.stage(status=200, text=text)
        headers, body, log, record = self.put()
        self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
        self.assertIn(b"Content-Type: application/json", headers)
        self.assertEqual(json.loads(body), {"page_content": text, "metadata": {}})
        self.assertEqual(log, "PUT /process status=200 sentinel=no\n")
        self.assert_record(record, 200)
        for name, value in self.headers.items():
            if name != "Content-Type":
                self.assertNotIn(name, record + log)
                self.assertNotIn(value, record + log)
        self.assertNotIn(self.key, record + log)
        self.assertNotIn("Fictitious upload bytes.", record + log)
        self.assertNotIn(text, record + log)

    def test_staged_refusal_returns_its_plain_text_and_status_for_each_call(self) -> None:
        text = "Fictitious media refusal."
        self.stage(status=422, body=text)
        for content_type in ("audio/wav", "video/webm"):
            with self.subTest(content_type=content_type):
                self.headers["Content-Type"] = content_type
                headers, body, log, record = self.put()
                self.assertTrue(headers.startswith(b"HTTP/1.1 422 "))
                self.assertIn(b"Content-Type: text/plain; charset=utf-8", headers)
                self.assertEqual(body, text.encode())
                self.assertEqual(log, "PUT /process status=422 sentinel=no\n")
                self.assert_record(record, 422)

    def test_invalid_script_refuses_with_a_fixed_reply_and_records_the_status(self) -> None:
        self.stage(status=201, text="Fictitious invalid reply.")
        headers, body, log, record = self.put()
        self.assertTrue(headers.startswith(b"HTTP/1.1 500 "))
        self.assertEqual(body, b"unreadable process script\n")
        self.assertEqual(log, "PUT /process status=500 sentinel=no\n")
        self.assert_record(record, 500)


class StandardLibraryOnly(unittest.TestCase):
    def test_stub_imports_only_the_declared_standard_library_modules(self) -> None:
        tree = ast.parse(STUB_PATH.read_text(), filename=str(STUB_PATH))
        allowed = {"hashlib", "http.server", "json", "os", "pathlib", "sys", "time", "urllib.parse", "uuid"}
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = node.module
                self.assertIn(module, {"http.server", "pathlib", "urllib.parse"})
                if module is not None:
                    imports.add(module)
        self.assertEqual(imports, allowed)


if __name__ == "__main__":
    unittest.main()
