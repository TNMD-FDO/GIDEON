"""Standard-library HTTP stub for the frontend and search contracts.

Compose healthchecks consume ``/health``; the frontend consumes ``/v1/models``
and ``/v1/chat/completions``; SearXNG consumes
``/json`` through its JSON engine, ``/search`` through the shipped Bing module,
and ``/brave/search`` through the shipped Brave module; the frontend's failure
path uses ``/searxng/search``, and its loader
consumes ``/page/<n>``. The Legal Pipe consumes ``POST /turn`` and the
frontend's extraction loader consumes ``PUT /process``. Every request is
logged without its query string before the first response byte.

Stage one turn by writing ``scripts/next.json`` with a unique ``name`` and
``expect`` fields for ``email``, ``user_id``, ``chat_id``, ``message_id``,
``parent_message_id``, ``kb_ids``, ``file_ids``, ``history``, ``message``, and
``form_request``. Set ``parent_message_id``, ``kb_ids``, ``file_ids``, or ``form_request``
to null to require that field's absence. Give the script either a list of SSE strings
in ``groups`` or a ``refusal``
with a ``status`` and JSON ``body``. A gate named ``<name>.<number>.gate`` in
``scripts`` releases each group, numbered from one. The stub writes the
boolean request verdicts to ``verdicts/<name>.json`` before responding.
Set ``chat_id`` to null when the frontend assigns the id. The stub then writes
``received_chat_id`` in place of the ``chat_id`` verdict, with the list of chat
header values in request order or an empty list if the header is absent. The
values are chat ids only. The stream closes when its groups finish or a gate
times out. Script selection uses the staged file, so an incorrect request id
can be recorded.

Stage extraction replies in ``scripts/process.json`` with a ``status`` and
either ``text`` for a 200 or a plain-text ``body`` for a 4xx or 5xx refusal.
Without a script the stub returns one fixed sentence. The route requires the
bearer from ``STUB_EXTRACTION_KEY``. Each call writes a separate
``verdicts/process-<id>.json`` recording ``key_matched``, ``content_type``,
``byte_count``, ``sha256``, ``status``, ``file_id``, ``boundary``, and ``name_matched`` before responding.
Only a UUID-shaped prefix of X-Filename survives, or null, and the next
character's class (underscore, dot, end, or other). ``name_matched`` says whether
the header's percent-decoded remainder after an underscore equals the synthetic
name staged in ``scripts/process-name.txt``, false with none staged; the name
itself is compared in memory and never written.
"""

import hashlib
import json
import os
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote_to_bytes, urlsplit

PORT = 8000
# The origin the result pages are linked under: the frontend's loader validates
# a result URL with a library that rejects a hostname without a dot, so the
# pages use the stub's dotted Compose alias (declared in compose.yaml), while
# the engine and SearXNG reach the same server as "stub".
PAGE_ORIGIN = "http://stub.sentinel.test:8000"
MODE = os.environ.get("STUB_MODE", "ok")
SENTINEL = os.environ.get("STUB_SENTINEL", "stub-sentinel")
MODEL_ID = os.environ.get("STUB_MODEL_ID", "stub-model")
API_KEY = os.environ.get("STUB_API_KEY", "")
EXTRACTION_KEY = os.environ.get("STUB_EXTRACTION_KEY", "")
TURN_DIR = Path(os.environ.get("STUB_TURN_DIR", "/stub/turns"))
TURN_GATE_TIMEOUT = 60.0
_TURN_HEADERS = {
    "email": "X-OpenWebUI-User-Email",
    "user_id": "X-OpenWebUI-User-Id",
    "chat_id": "X-OpenWebUI-Chat-Id",
}
_STREAM_SENTENCE = "Stub completion."
_PROCESS_SENTENCE = "Stub extracted text."
_NOT_FOUND = b"not found\n"


def _route_and_query(path: str) -> tuple[str, dict[str, str]]:
    """Split a request target into its path and its first value per query name."""

    parts = urlsplit(path)
    query = parse_qs(parts.query, keep_blank_values=True)
    return parts.path, {name: values[0] for name, values in query.items()}


def _await_gate(path: Path) -> bool:
    deadline = time.monotonic() + TURN_GATE_TIMEOUT
    while not path.is_file():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def _process_filename(value: str) -> tuple[str | None, str]:
    prefix = value[:36]
    boundary = {"_": "underscore", ".": "dot", "": "end"}.get(value[36:37], "other")
    try:
        parsed = uuid.UUID(prefix)
    except ValueError:
        return None, boundary
    return prefix if str(parsed) == prefix.lower() else None, boundary


def _process_reply() -> tuple[int, bytes, str]:
    """Read the staged extraction reply, or use the fixed successful reply."""

    try:
        try:
            script = json.loads((TURN_DIR / "scripts" / "process.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            script = {"status": 200, "text": _PROCESS_SENTENCE}
        status = script["status"]
        if type(status) is not int or (status != 200 and not 400 <= status <= 599):
            raise ValueError("Invalid extraction status.")
        text = script["text" if status == 200 else "body"]
        if not isinstance(text, str):
            raise ValueError("Invalid extraction reply text.")
        if status == 200:
            body = json.dumps({"page_content": text, "metadata": {}}, separators=(",", ":")).encode()
            return status, body, "application/json"
        return status, text.encode(), "text/plain; charset=utf-8"
    except (OSError, ValueError, TypeError, KeyError):
        return 500, b"unreadable process script\n", "text/plain; charset=utf-8"


def _process_name_matched(header: str, boundary: str) -> bool:
    """Compare the header's name with the staged synthetic upload name."""

    if boundary != "underscore":
        return False
    try:
        expected = (TURN_DIR / "scripts" / "process-name.txt").read_bytes()
    except OSError:
        return False
    return unquote_to_bytes(header[37:]) == expected


class StubHandler(BaseHTTPRequestHandler):
    """Serve the scripted turn, extraction, engine, SearXNG, and page endpoints."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        """Suppress BaseHTTPRequestHandler's default request logging."""

        del format, args

    def _log_request(self, route: str, query: dict[str, str], status: int) -> None:
        marker = "yes" if query.get("q") == SENTINEL else "no"
        sys.stdout.write(f"{self.command} {route} status={status} sentinel={marker}\n")
        sys.stdout.flush()

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_logged(
        self, route: str, query: dict[str, str], status: int, body: bytes, content_type: str
    ) -> None:
        self._log_request(route, query, status)
        self._send(status, body, content_type)

    def _completion_event(self, event: dict[str, object]) -> bytes:
        return b"data: " + json.dumps(event, separators=(",", ":")).encode() + b"\n\n"

    def _start_stream(self, route: str, query: dict[str, str]) -> None:
        self._log_request(route, query, 200)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def _stream_completion(self, route: str, query: dict[str, str]) -> None:
        created = int(time.time())
        self._start_stream(route, query)
        for event in (
            {
                "id": "chatcmpl-stub",
                "object": "chat.completion.chunk",
                "created": created,
                "model": MODEL_ID,
                "choices": [
                    {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}
                ],
            },
            {
                "id": "chatcmpl-stub",
                "object": "chat.completion.chunk",
                "created": created,
                "model": MODEL_ID,
                "choices": [
                    {"index": 0, "delta": {"content": _STREAM_SENTENCE}, "finish_reason": None}
                ],
            },
            {
                "id": "chatcmpl-stub",
                "object": "chat.completion.chunk",
                "created": created,
                "model": MODEL_ID,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ):
            self.wfile.write(self._completion_event(event))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _scripted_turn(self, route: str, query: dict[str, str], body: dict[str, object]) -> None:
        scripts = TURN_DIR / "scripts"
        try:
            script = json.loads((scripts / "next.json").read_text(encoding="utf-8"))
            name = script["name"]
            expected = script["expect"]
            if not isinstance(name, str) or not name.isascii() or not name.replace("-", "").isalnum():
                raise ValueError("Invalid turn name.")
            verdicts: dict[str, bool | list[str]] = {}
            for field, header in _TURN_HEADERS.items():
                expected_value = expected[field]
                received = self.headers.get_all(header)
                if field == "chat_id" and expected_value is None:
                    verdicts["received_chat_id"] = received or []
                else:
                    verdicts[field] = received == [expected_value]
            verdicts["message_id"] = body.get("message_id") == expected["message_id"]
            for field in ("parent_message_id", "kb_ids", "file_ids"):
                expected_value = expected[field]
                verdicts[field] = field not in body if expected_value is None else body.get(field) == expected_value
            verdicts["history"] = body.get("history") == expected["history"]
            if "message" in expected:
                verdicts["message"] = body.get("message") == expected["message"]
            if "form_request" in expected:
                change = expected["form_request"]
                verdicts["form_request"] = (
                    "form_request" not in body if change is None else body.get("form_request") == change
                )
            if "refusal" in script:
                refusal = script["refusal"]
                status = refusal["status"]
                if type(status) is not int or not 400 <= status <= 599:
                    raise ValueError("Invalid refusal status.")
                response = json.dumps(refusal["body"], separators=(",", ":")).encode()
                groups = []
            else:
                status, response = 200, b""
                raw_groups = script["groups"]
                if not isinstance(raw_groups, list) or any(not isinstance(group, str) for group in raw_groups):
                    raise ValueError("Invalid event groups.")
                groups = [group.encode() for group in raw_groups]
            verdict = TURN_DIR / "verdicts" / f"{name}.json"
            temporary = verdict.with_suffix(".tmp")
            temporary.write_text(json.dumps(verdicts) + "\n", encoding="utf-8")
            temporary.replace(verdict)
        except (OSError, ValueError, TypeError, KeyError):
            self._send_logged(route, query, 500, b"unreadable turn script\n", "text/plain; charset=utf-8")
            return

        if status != 200:
            self._send_logged(route, query, status, response, "application/json")
            return

        self._start_stream(route, query)
        try:
            for number, group in enumerate(groups, 1):
                if not _await_gate(scripts / f"{name}.{number}.gate"):
                    return
                self.wfile.write(group)
                self.wfile.flush()
        except ConnectionError:
            return

    def do_GET(self) -> None:
        route, query = _route_and_query(self.path)
        if route == "/health":
            self._send_logged(route, query, 200, b"ok\n", "text/plain; charset=utf-8")
        elif route == "/v1/models":
            body = json.dumps(
                {
                    "object": "list",
                    "data": [{"id": MODEL_ID, "object": "model", "owned_by": "stub"}],
                },
                separators=(",", ":"),
            ).encode()
            self._send_logged(route, query, 200, body, "application/json")
        elif route == "/json":
            body = json.dumps(
                [
                    {
                        "url": f"{PAGE_ORIGIN}/page/{number}",
                        "title": f"Stub page {number}",
                        "content": f"Stub page {number} content.",
                    }
                    for number in range(1, 4)
                ],
                separators=(",", ":"),
            ).encode()
            self._send_logged(route, query, 200, body, "application/json")
        elif route == "/search":
            if MODE == "engine-error":
                self._send_logged(
                    route, query, 500, b"stub engine error\n", "text/plain; charset=utf-8"
                )
            else:
                self._send_logged(
                    route,
                    query,
                    200,
                    b"<html><body></body></html>",
                    "text/html; charset=utf-8",
                )
        elif route == "/brave/search" and MODE == "brave-error":
            # The bare query is an invalid first array token, so Brave's
            # parser raises with its response excerpt containing the sentinel.
            body = (
                f"<script>kit.start(app, element, {{data: [{query.get('q', '')}]}})</script>"
            ).encode()
            self._send_logged(route, query, 200, body, "text/html; charset=utf-8")
        elif route == "/searxng/search":
            self._send_logged(
                route, query, 500, b"stub SearXNG failure\n", "text/plain; charset=utf-8"
            )
        elif route.startswith("/page/") and route != "/page/":
            page = route.removeprefix("/page/")
            body = (
                f"<html><head><title>Stub page {page}</title></head>"
                f"<body><p>Stub page {page}.</p></body></html>"
            ).encode()
            self._send_logged(route, query, 200, body, "text/html; charset=utf-8")
        else:
            self._send_logged(route, query, 404, _NOT_FOUND, "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        route, query = _route_and_query(self.path)
        if route == "/turn" and (not API_KEY or self.headers.get_all("Authorization") != [f"Bearer {API_KEY}"]):
            self.close_connection = True
            self._send_logged(route, query, 401, b"unauthorized\n", "text/plain; charset=utf-8")
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length)
        try:
            body = json.loads(raw_body)
        except json.JSONDecodeError:
            self._send_logged(
                route, query, 400, b"invalid JSON\n", "text/plain; charset=utf-8"
            )
            return
        if route == "/turn" and isinstance(body, dict):
            self._scripted_turn(route, query, body)
            return
        if route != "/v1/chat/completions" or not isinstance(body, dict):
            self._send_logged(route, query, 404, _NOT_FOUND, "text/plain; charset=utf-8")
            return
        if body.get("stream") is True:
            self._stream_completion(route, query)
            return
        response = {
            "id": "chatcmpl-stub",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": MODEL_ID,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"queries": [SENTINEL]}, separators=(",", ":")),
                    },
                    "finish_reason": "stop",
                }
            ],
        }
        self._send_logged(
            route,
            query,
            200,
            json.dumps(response, separators=(",", ":")).encode(),
            "application/json",
        )

    def do_PUT(self) -> None:
        route, query = _route_and_query(self.path)
        if route != "/process":
            self.close_connection = True
            self._send_logged(route, query, 404, _NOT_FOUND, "text/plain; charset=utf-8")
            return

        key_matched = bool(EXTRACTION_KEY) and self.headers.get_all("Authorization") == [
            f"Bearer {EXTRACTION_KEY}"
        ]
        # Even a refused key gets a record of the bytes received.
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length)
        if key_matched:
            status, response, content_type = _process_reply()
        else:
            status, response, content_type = 401, b"unauthorized\n", "text/plain; charset=utf-8"

        filename = self.headers.get("X-Filename", "")
        file_id, boundary = _process_filename(filename)
        record = {
            "key_matched": key_matched,
            "file_id": file_id,
            "boundary": boundary,
            "name_matched": _process_name_matched(filename, boundary),
            "content_type": self.headers.get("Content-Type"),
            "byte_count": len(raw_body),
            "sha256": hashlib.sha256(raw_body).hexdigest(),
            "status": status,
        }
        verdict = TURN_DIR / "verdicts" / f"process-{uuid.uuid4().hex}.json"
        temporary = verdict.with_suffix(".tmp")
        try:
            verdict.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(record) + "\n", encoding="utf-8")
            temporary.replace(verdict)
        except OSError:
            self._send_logged(route, query, 500, b"unwritable process record\n", "text/plain; charset=utf-8")
            return
        self._send_logged(route, query, status, response, content_type)


def main() -> None:
    """Run the stub on its fixed container port."""

    server = ThreadingHTTPServer(("0.0.0.0", PORT), StubHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
