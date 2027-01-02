"""In-process ASGI-level contracts for the streamed and whole completion relay."""

import asyncio
import contextlib
import importlib
import json
import logging
import sys
import tempfile
import threading
import types
import unittest
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import patch

import httpx
from starlette.types import Message, Scope

from gideon import guardrail
from gideon.api import contextwindow, judged, progress, searchturn, stamp, titlecall
from gideon.api.app import create_app
from gideon.api.priority import EVAL_PRIORITY
from gideon.api.relay import UPSTREAM_ERROR
from gideon.api.settings import RecordCoordinates, Settings
from gideon.api.sse import DONE_EVENT
from gideon.api.upstream import (
    UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS,
    UPSTREAM_READ_TIMEOUT_SECONDS,
    EngineClient,
)
from gideon.casecite.found import CaseCiteExtraction
from gideon.host import querytemplate
from gideon.host.render.api import (
    API_CHAT_HEADER,
    API_USER_EMAIL_HEADER,
    API_USER_ID_HEADER,
    API_USER_NAME_HEADER,
    API_USER_ROLE_HEADER,
)
from gideon.turn import recordpool

API_KEY = "fixture-api-key"
ENGINE_KEY = "fixture-engine-key"
ENGINE_URL = "http://fixture-engine/v1"
SOURCE_HEADER = "X-Fixture-Source"
EVAL_IDENTITY = "eval@example.invalid"
INSTRUCTION = "Fictitious General instruction."
MODEL_ID = "fixture-general"
ENGINE_MODEL = "fixture-model"
_ASGI_WAIT_SECONDS = 1.0
# The application task has already finished wherever this bound is used, so a
# message that has not arrived by now never will.
_SILENCE_SECONDS = 0.05
# This fake connect must outlast ASGISession's per-message and application
# bounds. It is finite because a synchronous dispatch freezes the event loop
# until the fake connect returns, so no other timeout can end that wait.
_WRITER_BLOCK_SECONDS = _ASGI_WAIT_SECONDS * 10
_STREAM_ENVELOPE: dict[str, object] = {
    "id": "fixture-stream",
    "object": "chat.completion.chunk",
    "created": 1_700_000_000,
    "model": "fixture-model",
}
_STREAM_CONTENT_DELTAS = (
    "This neutral fixture paragraph explains a fictional record without calculating anything. "
    * 8,
    "This second neutral fixture paragraph keeps the answer descriptive and safe. " * 8,
)
_STREAM_ANSWER = "".join(_STREAM_CONTENT_DELTAS)


def _chunk_event(
    delta: Mapping[str, object], *, finish_reason: str | None = None
) -> bytes:
    event = dict(_STREAM_ENVELOPE)
    event["choices"] = [
        {
            "index": 0,
            "delta": dict(delta),
            "finish_reason": finish_reason,
        }
    ]
    return (
        b"data: "
        + json.dumps(event, separators=(",", ":")).encode("utf-8")
        + b"\n\n"
    )


def _usage_event() -> bytes:
    event = dict(_STREAM_ENVELOPE)
    event["choices"] = []
    event["usage"] = {"prompt_tokens": 3, "completion_tokens": 4}
    return (
        b"data: "
        + json.dumps(event, separators=(",", ":")).encode("utf-8")
        + b"\n\n"
    )


_STREAM_EVENTS = (
    _chunk_event({"role": "assistant"}),
    _chunk_event({"content": _STREAM_CONTENT_DELTAS[0]}),
    _chunk_event({"content": _STREAM_CONTENT_DELTAS[1]}),
    _chunk_event({}, finish_reason="stop"),
    _usage_event(),
    b"data: [DONE]\n\n",
)
_TRIP_PADDING = "Neutral fixture text. " * 20
_TRIP_ANSWER = "The deadline is June 5, 2027."
# The window decides a sentence only once enough text has arrived behind it, so
# the padding after the date is what makes this a trip mid-stream rather than
# one at a finish chunk. The two events after it are the ones the relay must
# never read: on a trip it stops reading and closes the engine.
_TRIP_UNREAD = "This held text must never reach the caller. " * 20
_TRIP_EVENTS = (
    _chunk_event({"role": "assistant"}),
    _chunk_event({"content": _TRIP_PADDING}),
    _chunk_event({"content": _TRIP_ANSWER}),
    _chunk_event({"content": _TRIP_PADDING}),
    _chunk_event({"content": _TRIP_UNREAD}),
    _chunk_event({}, finish_reason="stop"),
)
_TRIP_RELEASED = 4
_TRIP_PROMPT = "Explain a fictitious legal rule."
_TRIP_REQUEST_BODY = json.dumps(
    {
        "stream": True,
        "model": MODEL_ID,
        "messages": [{"role": "user", "content": _TRIP_PROMPT}],
    },
    separators=(",", ":"),
).encode()
_WHOLE_TRIP_REQUEST_BODY = _TRIP_REQUEST_BODY.replace(b'"stream":true', b'"stream":false')
_TRIP_CHOICE = {
    "index": 0,
    "message": {"role": "assistant", "content": _TRIP_ANSWER},
    "finish_reason": "stop",
}
_SENTINEL_HEADERS = {
    API_USER_NAME_HEADER: "sentinel-name-7f3c",
    API_USER_EMAIL_HEADER: "sentinel-email-7f3c@example.invalid",
    API_USER_ROLE_HEADER: "sentinel-role-7f3c",
    API_USER_ID_HEADER: "sentinel-user-id-7f3c",
    API_CHAT_HEADER: "sentinel-chat-id-7f3c",
}


def whole_completion(choices: Sequence[object]) -> bytes:
    """Build a compact fixture body with the choices under test."""

    return json.dumps(
        {
            "id": "fixture-whole",
            "object": "chat.completion",
            "created": 1_700_000_000,
            "model": "fixture-model",
            "choices": choices,
        },
        separators=(",", ":"),
    ).encode()


def _query_prompt(message: str) -> str:
    return querytemplate.TEMPLATE.replace(querytemplate.MESSAGE_VARIABLE, querytemplate.ROLE_PREFIX + message)


def _parse_event(body: bytes) -> dict[str, object] | str:
    payload = body.removeprefix(b"data: ").removesuffix(b"\n\n")
    if payload == DONE_EVENT.encode("utf-8"):
        return DONE_EVENT
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise AssertionError("fixture event is not an object")
    return parsed


def _first_choice(event: Mapping[str, object]) -> Mapping[str, object]:
    choices = event.get("choices")
    if not isinstance(choices, list) or not choices:
        raise AssertionError("fixture event has no choice")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise AssertionError("fixture choice is not an object")
    return choice


def _event_content(event: dict[str, object] | str) -> str:
    if isinstance(event, str):
        return ""
    choices = event.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = _first_choice(event)
    delta = choice.get("delta")
    if not isinstance(delta, Mapping):
        return ""
    content = delta.get("content")
    return content if isinstance(content, str) else ""


def _event_envelope(event: Mapping[str, object]) -> dict[str, object]:
    return {key: value for key, value in event.items() if key != "choices"}


@dataclass(frozen=True, slots=True)
class ASGIResponse:
    """The response status, headers, and collected body bytes."""

    status_code: int
    headers: dict[bytes, bytes]
    body: bytes


class FixtureStream(httpx.AsyncByteStream):
    """Yield a whole fixture body and record the response close."""

    def __init__(self, body: bytes, failure: httpx.HTTPError | None = None) -> None:
        self.body = body
        self.failure = failure
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if self.failure is not None:
            raise self.failure
        yield self.body

    async def aclose(self) -> None:
        self.closed = True


class GatedStream(httpx.AsyncByteStream):
    """Release one upstream chunk at a time and record the response close."""

    def __init__(
        self,
        chunks: tuple[bytes, ...],
        failure: httpx.HTTPError | None = None,
    ) -> None:
        self.chunks = chunks
        self.gates = tuple(asyncio.Event() for _ in chunks)
        self.failure = failure
        self.closed = False

    def release(self, index: int) -> None:
        self.gates[index].set()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, chunk in enumerate(self.chunks):
            await asyncio.wait_for(self.gates[index].wait(), _ASGI_WAIT_SECONDS)
            yield chunk
        if self.failure is not None:
            raise self.failure

    async def aclose(self) -> None:
        self.closed = True


class TripConnection:
    """Record each event under its table without making the API wait for it."""

    def __init__(
        self,
        rows: list[tuple[str, str, str, str, str | None]],
        row_written: threading.Event,
        search_rows: list[tuple[str | None, str | None, str]] | None = None,
    ) -> None:
        self.rows = rows
        self.row_written = row_written
        self.search_rows = search_rows

    def __enter__(self) -> "TripConnection":
        return self

    def __exit__(self, *args: object) -> Literal[False]:
        return False

    def execute(self, statement: str, parameters: object = None) -> None:
        if parameters is None:
            return
        if statement.startswith(f"INSERT INTO {guardrail.GUARDRAIL_TRIPS_TABLE} "):
            if (
                not isinstance(parameters, tuple)
                or len(parameters) != 5
                or not all(
                    isinstance(value, str) or (index == 4 and value is None)
                    for index, value in enumerate(parameters)
                )
            ):
                raise AssertionError("trip parameters are not one content-free row")
            self.rows.append(cast(tuple[str, str, str, str, str | None], parameters))
        elif statement.startswith(f"INSERT INTO {searchturn.SEARCH_TURNS_TABLE} "):
            if (
                not isinstance(parameters, tuple)
                or len(parameters) != 3
                or not all(value is None or isinstance(value, str) for value in parameters[:2])
                or not isinstance(parameters[2], str)
            ):
                raise AssertionError("search parameters are not one content-free row")
            if self.search_rows is None:
                raise AssertionError("search row has no recording table")
            self.search_rows.append(cast(tuple[str | None, str | None, str], parameters))
        else:
            raise AssertionError(f"unexpected event table in {statement}")
        self.row_written.set()


class RecordingThread(threading.Thread):
    """Record every writer thread started by one driver's patched seam."""

    def __init__(
        self,
        threads: list[threading.Thread],
        group: None = None,
        target: Callable[..., object] | None = None,
        name: str | None = None,
        args: tuple[object, ...] = (),
        kwargs: Mapping[str, object] | None = None,
        *,
        daemon: bool | None = None,
    ) -> None:
        self.threads = threads
        super().__init__(
            group=group,
            target=target,
            name=name,
            args=args,
            kwargs=kwargs,
            daemon=daemon,
        )

    def start(self) -> None:
        self.threads.append(self)
        super().start()


@contextlib.contextmanager
def trip_driver(connect: Callable[..., object]) -> Iterator[None]:
    """Install the driver and password file without outliving their patches."""

    # httpx imports httpcore lazily. A first import inside the sys.modules patch
    # would be dropped at its exit while httpx's cached exception map kept the
    # dropped classes, so a later test's httpcore error would escape unmapped.
    importlib.import_module("httpcore")
    with tempfile.TemporaryDirectory() as directory:
        password_path = Path(directory) / "password"
        password_path.write_text("fixture-trip-password\n", encoding="utf-8")
        driver = types.ModuleType(guardrail.TRIP_DRIVER_MODULE)
        driver.connect = connect  # type: ignore[attr-defined]
        threads: list[threading.Thread] = []
        body_failed = True
        with (
            patch.object(guardrail.writer, "TRIP_PASSWORD_PATH", str(password_path)),
            patch.dict(sys.modules, {guardrail.TRIP_DRIVER_MODULE: driver}),
            patch.object(guardrail.writer, "Thread", partial(RecordingThread, threads)),
        ):
            try:
                yield
                body_failed = False
            finally:
                for thread in threads:
                    thread.join(_ASGI_WAIT_SECONDS)
                alive = sum(thread.is_alive() for thread in threads)
                if not body_failed and alive:
                    raise AssertionError(
                        f"{alive} writer thread(s) still alive after "
                        f"{_ASGI_WAIT_SECONDS} seconds"
                    )


class CapturedLogs(logging.Handler):
    """Collect root and relay records at DEBUG without changing production logging."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextlib.contextmanager
def capture_logs() -> Iterator[CapturedLogs]:
    """Capture relay and root records, including DEBUG, for data-discipline checks."""

    handler = CapturedLogs()
    root = logging.getLogger()
    relay = logging.getLogger("gideon.api.relay")
    root_level = root.level
    relay_level = relay.level
    root.addHandler(handler)
    relay.addHandler(handler)
    root.setLevel(logging.DEBUG)
    relay.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        relay.removeHandler(handler)
        root.setLevel(root_level)
        relay.setLevel(relay_level)


def waiting_connect(
    started: threading.Event,
    released: threading.Event,
    finished: threading.Event,
) -> Callable[..., object]:
    """Return a bounded connect released after the answer and before the join."""

    def connect(**kwargs: object) -> TripConnection:
        del kwargs
        started.set()
        released.wait(_WRITER_BLOCK_SECONDS)
        finished.set()
        return TripConnection([], threading.Event())

    return connect


@contextlib.contextmanager
def signal_dispatch(started: threading.Event) -> Iterator[None]:
    """Signal the synchronous dispatch before preserving its daemon behavior."""

    original = guardrail.writer.dispatch_trip_row

    def dispatch(row: guardrail.TripRow) -> None:
        started.set()
        original(row)

    with patch.object(guardrail.writer, "dispatch_trip_row", side_effect=dispatch):
        yield


class PendingEngine:
    """Hold an upstream answer until cancellation and record that cancellation."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.answer = asyncio.Event()
        self.cancelled = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.started.set()
        try:
            await asyncio.wait_for(self.answer.wait(), _ASGI_WAIT_SECONDS)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return httpx.Response(200, content=b"fixture whole answer", request=request)


class ASGISession:
    """Drive one application request with bounded message-by-message waits."""

    def __init__(
        self,
        app: Any,
        method: str,
        path: str,
        body: bytes,
        headers: Mapping[str, str] | Sequence[tuple[str, str]] | None,
        spec_version: str,
    ) -> None:
        self.app = app
        self.incoming: asyncio.Queue[Message] = asyncio.Queue()
        self.incoming.put_nowait(
            {"type": "http.request", "body": body, "more_body": False}
        )
        self.outgoing: asyncio.Queue[Message] = asyncio.Queue()
        header_pairs = (
            headers.items()
            if isinstance(headers, Mapping)
            else () if headers is None else headers
        )
        self.scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec_version},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (name.lower().encode("ascii"), value.encode("utf-8"))
                for name, value in header_pairs
            ],
            "client": ("fixture-client", 1234),
            "server": ("fixture-api", 8000),
        }
        self.application: asyncio.Task[None]
        self.lifespan: Any

    async def __aenter__(self) -> "ASGISession":
        self.lifespan = self.app.router.lifespan_context(self.app)
        await self.lifespan.__aenter__()

        async def receive() -> Message:
            return await asyncio.wait_for(self.incoming.get(), _ASGI_WAIT_SECONDS)

        async def send(message: Message) -> None:
            await self.outgoing.put(message)

        self.application = asyncio.create_task(self.app(self.scope, receive, send))
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        try:
            await self.wait_for_application()
        finally:
            await self.lifespan.__aexit__(exc_type, exc_value, traceback)

    async def next_message(self, bound: float = _ASGI_WAIT_SECONDS) -> Message:
        return await asyncio.wait_for(self.outgoing.get(), bound)

    async def wait_for_application(self) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(self.application), _ASGI_WAIT_SECONDS)
        except TimeoutError:
            self.application.cancel()
            await asyncio.gather(self.application, return_exceptions=True)
            raise

    def disconnect(self) -> None:
        self.incoming.put_nowait({"type": "http.disconnect"})


class ApiCompletions(unittest.TestCase):
    # The header the service is configured to decide on. It is deliberately not
    # one of the five the frontend forwards, so every case here proves the relay
    # reads the configured name; the sentinel case sets it to the email header
    # the render configures in production, where a value is actually read.
    source_header: str = SOURCE_HEADER
    chat_header: str = API_CHAT_HEADER

    def settings(self) -> Settings:
        record = RecordCoordinates(
            "fixture-postgres", 5432, "fixture-db", "fixture-reader", Path("/fixture/reader-password"),
        )
        return Settings(
            ENGINE_URL,
            ENGINE_KEY,
            API_KEY,
            8000,
            self.source_header,
            self.chat_header,
            API_USER_ID_HEADER,
            EVAL_IDENTITY,
            INSTRUCTION,
            MODEL_ID,
            ENGINE_MODEL,
            record=record,
            corpus_record=record,
            cas_root=Path("/fixture/cas"),
            qdrant_url="http://fixture-vector:7001",
            qdrant_key_file=Path("/fixture/qdrant-key"),
            embed_url="http://fixture-embedding:7002",
            embed_key_file=Path("/fixture/embed-key"),
            opensearch_url="http://fixture-lexical:7003",
            opensearch_user="fixture-lexical-reader",
            opensearch_password_file=Path("/fixture/lexical-password"),
            embed_model="fixture-embed",
            embed_repository="fixture-owner/fixture-embed",
            embed_space="fixture-space",
            embed_dimensions=7,
            courts_scotus=("fixturescotus",),
            courts_circuit=("fixturecircuit",),
            courts_districts=("fixturedistrict",),
            courts_states=(),
            courts_file=Path(__file__).with_name("fixtures") / "turn" / "courts.json",
        )

    def request(
        self,
        handler: httpx.MockTransport,
        method: str = "POST",
        path: str = "/v1/chat/completions",
        *,
        body: bytes = b'{"model":"fixture-general","messages":[]}',
        headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        spec_version: str = "2.4",
    ) -> ASGIResponse:
        async def run() -> ASGIResponse:
            # Stubs keep citation adapter startup diagnostics out of the logs counted here.
            app = create_app(
                self.settings(), transport=handler,
                case_extractor=lambda _: CaseCiteExtraction((), ()), citation_finder=lambda _: (),
            )
            async with ASGISession(
                app, method, path, body, headers, spec_version
            ) as session:
                start = await session.next_message()
                response_body = await session.next_message()
                parts = [self.message_body(response_body)]
                while response_body.get("more_body"):
                    response_body = await session.next_message()
                    parts.append(self.message_body(response_body))

            self.assertEqual(start["type"], "http.response.start")
            self.assertEqual(response_body["type"], "http.response.body")
            response_headers = dict(cast(list[tuple[bytes, bytes]], start["headers"]))
            return ASGIResponse(
                status_code=int(start["status"]),
                headers=response_headers,
                body=b"".join(parts),
            )

        return asyncio.run(run())

    async def gated_stream(
        self,
        content_type: str,
        *,
        body: bytes = b'{"model":"fixture-general","stream":true,"prompt":"fixture prompt secret"}',
        chunks: tuple[bytes, ...] = _STREAM_EVENTS,
        failure: httpx.HTTPError | None = None,
    ) -> tuple[Message, list[Message], GatedStream]:
        stream = GatedStream(chunks, failure)

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": content_type},
                stream=stream,
                request=request,
            )

        app = create_app(self.settings(), transport=httpx.MockTransport(engine))
        async with ASGISession(
            app,
            "POST",
            "/v1/chat/completions",
            body,
            {
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": "application/json",
                "X-Fixture-Header": "fixture header secret",
            },
            "2.4",
        ) as session:
            start = await session.next_message()
            bodies: list[Message] = []
            for index in range(len(chunks)):
                stream.release(index)
                bodies.append(await session.next_message())
            bodies.append(await session.next_message())
        return start, bodies, stream

    @staticmethod
    def message_headers(message: Message) -> dict[bytes, bytes]:
        return dict(cast(list[tuple[bytes, bytes]], message["headers"]))

    @staticmethod
    def message_body(message: Message) -> bytes:
        return cast(bytes, message["body"])

    @staticmethod
    def expected_row(
        source: str, chat_id: str | None = None
    ) -> tuple[str, str, str, str, str | None]:
        supplied, confirmation = guardrail.message_context(
            [{"role": "user", "content": _TRIP_PROMPT}], 1
        )
        expected = guardrail.judge_rendered(
            (_TRIP_ANSWER,),
            _TRIP_ANSWER,
            supplied,
            frozenset(confirmation),
        )
        if not isinstance(expected, guardrail.Trip):
            raise AssertionError("fixture answer stopped tripping")
        return (MODEL_ID, expected.family, expected.pattern_id, source, chat_id)

    @staticmethod
    def response_body(messages: Sequence[Message]) -> bytes:
        return b"".join(
            cast(bytes, message["body"])
            for message in messages
            if message["type"] == "http.response.body"
        )

    def whole_trip_response(
        self,
        engine_body: bytes | None = None,
        headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    ) -> ASGIResponse:
        body = whole_completion([_TRIP_CHOICE]) if engine_body is None else engine_body

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=body,
                request=request,
            )

        return self.request(
            httpx.MockTransport(engine),
            body=_WHOLE_TRIP_REQUEST_BODY,
            headers=headers,
        )

    def trip_response_bytes(self, streamed: bool) -> tuple[int, bytes]:
        headers = {
            "Authorization": f"Bearer {API_KEY}",
            SOURCE_HEADER: EVAL_IDENTITY,
        }
        if streamed:
            messages, _ = asyncio.run(self.trip_stream(headers=headers))
            return int(messages[0]["status"]), self.response_body(messages)
        response = self.whole_trip_response(headers=headers)
        return response.status_code, response.body

    @staticmethod
    def recording_connect(
        rows: list[tuple[str, str, str, str, str | None]],
        row_written: threading.Event,
        search_rows: list[tuple[str | None, str | None, str]] | None = None,
    ) -> Callable[..., object]:
        def connect(**kwargs: object) -> TripConnection:
            del kwargs
            return TripConnection(rows, row_written, search_rows)

        return connect

    def window_request(
        self, body: bytes, replies: Sequence[tuple[str, httpx.Response | httpx.RequestError]]
    ) -> ASGIResponse:
        """Serve the expected engine calls in order and check each response closes."""

        pending = iter(replies)
        previous: httpx.Response | None = None

        def engine(request: httpx.Request) -> httpx.Response:
            nonlocal previous
            if previous is not None:
                self.assertTrue(previous.is_closed)
            path, reply = next(pending)
            self.assertEqual(request.url.path, path)
            if isinstance(reply, httpx.RequestError):
                raise reply
            previous = reply
            return reply

        response = self.request(
            httpx.MockTransport(engine), body=body, headers={"Authorization": f"Bearer {API_KEY}"},
        )
        self.assertIsNone(next(pending, None))
        assert previous is not None
        self.assertTrue(previous.is_closed)
        return response

    @staticmethod
    def long_body() -> bytes:
        return json.dumps({
            "model": MODEL_ID,
            "messages": [{"role": "user", "content": "private fixture " + "x" * contextwindow.UNCOUNTED_FLOOR_BYTES}],
        }).encode()

    def title_body(self, *, long: bool = False) -> bytes:
        call = json.loads(self.long_body())
        message = call["messages"][0]
        text = message["content"] if long else "private fixture"
        message["content"] = titlecall.TITLE_TELL + "\nUSER: " + text
        call["stream"] = False
        return json.dumps(call).encode()

    def assert_empty_title(self, response: ASGIResponse) -> None:
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[b"content-type"], b"application/json")
        self.assertEqual(json.loads(response.body)["choices"][0]["message"]["content"], titlecall.EMPTY_TITLE_TEXT)

    def test_title_errors_keep_the_ordinary_warnings_and_answer_an_empty_object(self) -> None:
        completion = "/v1/chat/completions"
        refusal = {"error": {"param": "input_text", "message": "private fixture"}}
        cases: tuple[tuple[str, list[tuple[str, httpx.Response]], list[str]], ...] = (
            ("past window", [("/tokenize", httpx.Response(400, json=refusal))], [contextwindow.REFUSED_LOG_TEXT]),
            ("failed count", [("/tokenize", httpx.Response(500))], ["upstream count failed: 500"]),
            ("unreadable", [(completion, httpx.Response(
                200, stream=FixtureStream(b"", httpx.ReadTimeout("private fixture"))
            ))], ["upstream completion failed: ReadTimeout"]),
            ("counted refusal", [
                ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                (completion, httpx.Response(400, json=refusal)),
            ], [contextwindow.REFUSED_LOG_TEXT]),
            ("retried refusal", [
                (completion, httpx.Response(400, json=refusal)),
                ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                (completion, httpx.Response(400, json=refusal)),
            ], [contextwindow.REFUSED_LOG_TEXT]),
            ("other status", [(completion, httpx.Response(503, content=b"private fixture"))], []),
            ("unjudged", [(completion, httpx.Response(200, content=whole_completion([
                {"message": {"content": 7}},
            ])))], ["completion unjudged: TypeError"]),
        )
        for name, replies, warnings in cases:
            body = self.title_body(long=replies[0][0] == "/tokenize")
            with self.subTest(end=name), self.assertLogs("gideon.api", "INFO") as logs:
                response = self.window_request(body, replies)
            self.assertEqual([r.getMessage() for r in logs.records if r.levelno >= logging.WARNING], warnings)
            for line in logs.output:
                self.assertNotIn("private fixture", line)
                self.assertNotIn(titlecall.TITLE_TELL, line)
            self.assert_empty_title(response)

    def test_title_engine_unreachable_keeps_only_the_exception_class(self) -> None:
        def engine(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/chat/completions")
            raise httpx.ConnectError("private fixture", request=request)

        with self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.request(
                httpx.MockTransport(engine), body=self.title_body(), headers={"Authorization": f"Bearer {API_KEY}"},
            )
        self.assertEqual([r.getMessage() for r in logs.records], ["upstream completion request failed: ConnectError"])
        self.assert_empty_title(response)

    def test_judged_title_is_stamped_on_first_send_and_after_one_window_retry(self) -> None:
        answer = "The invented reporter is 17 F.3d 204."
        completion = whole_completion([{"message": {"role": "assistant", "content": answer}}])
        for retry in (False, True):
            replies = []
            if retry:
                replies.extend([
                    ("/v1/chat/completions", httpx.Response(400, json={"error": {"param": "input_tokens"}})),
                    ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                ])
            replies.append(("/v1/chat/completions", httpx.Response(200, content=completion)))
            with self.subTest(retry=retry), self.assertNoLogs("gideon.api", "WARNING"):
                response = self.window_request(self.title_body(), replies)
            self.assertEqual(response.status_code, 200)
            parsed = json.loads(response.body)
            self.assertEqual(parsed["id"], json.loads(completion)["id"])
            self.assertEqual(parsed["choices"][0]["message"]["content"], answer + stamp.STAMP_TAIL)

    def test_small_and_known_window_requests_skip_tokenization(self) -> None:
        for body, window in ((_WHOLE_TRIP_REQUEST_BODY, None), (self.long_body(), 500_000)):
            with self.subTest(window=window), patch.object(EngineClient, "window", window):
                response = self.window_request(body, [
                    ("/v1/chat/completions", httpx.Response(200, json={"choices": []})),
                ])
                self.assertEqual(response.status_code, 200)

    def test_count_uses_served_model_and_tokenizer_reasoning_but_trip_keeps_general(self) -> None:
        request = json.loads(_WHOLE_TRIP_REQUEST_BODY)
        thought = "private thought " + "x" * contextwindow.UNCOUNTED_FLOOR_BYTES
        request["messages"].insert(0, {
            "role": "assistant", "content": "fixture", "reasoning_content": thought,
        })
        body = json.dumps(request).encode()
        paths: list[str] = []
        window = 50_000

        def engine(call: httpx.Request) -> httpx.Response:
            paths.append(call.url.path)
            parsed = json.loads(call.content)
            self.assertEqual(parsed["model"], ENGINE_MODEL)
            self.assertEqual(parsed["messages"][0]["content"], INSTRUCTION)
            message = parsed["messages"][1]
            if call.url.path == "/tokenize":
                self.assertEqual(message["reasoning"], thought)
                self.assertNotIn("reasoning_content", message)
                return httpx.Response(200, json={
                    "count": contextwindow.warn_threshold(contextwindow.budget(window)), "max_model_len": window,
                })
            self.assertEqual(message["reasoning_content"], thought)
            return httpx.Response(200, content=whole_completion([_TRIP_CHOICE]))

        rows: list[tuple[str, str, str, str, str | None]] = []
        written = threading.Event()
        with trip_driver(self.recording_connect(rows, written)):
            response = self.request(
                httpx.MockTransport(engine), body=body, headers={"Authorization": f"Bearer {API_KEY}"},
            )
            self.assertTrue(written.wait(_ASGI_WAIT_SECONDS))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(paths, ["/tokenize", "/v1/chat/completions"])
        self.assertEqual(rows, [self.expected_row("user")])

    def assert_window_refused(self, response: ASGIResponse, records: list[logging.LogRecord]) -> None:
        self.assertEqual(response.status_code, contextwindow.REFUSAL_STATUS)
        self.assertEqual(json.loads(response.body), contextwindow.REFUSAL_ERROR)
        self.assertEqual([record.getMessage() for record in records], [contextwindow.REFUSED_LOG_TEXT])

    def test_count_over_budget_or_ceiling_refuses_before_completion(self) -> None:
        window = 50_000
        for reply in (
            httpx.Response(200, json={"count": contextwindow.budget(window) + 1, "max_model_len": window}),
            httpx.Response(400, json={"error": {"param": "input_text", "message": "private fixture"}}),
        ):
            with self.subTest(status=reply.status_code), self.assertLogs("gideon.api", "WARNING") as logs:
                response = self.window_request(self.long_body(), [("/tokenize", reply)])
            self.assert_window_refused(response, logs.records)

    def test_unavailable_count_ends_the_request_before_completion(self) -> None:
        for reply in (
            httpx.Response(200, json={"count": "private fixture"}),
            httpx.Response(400, json={"error": {"param": "template", "message": "private fixture"}}),
        ):
            with self.subTest(status=reply.status_code), self.assertLogs("gideon.api", "WARNING") as logs:
                response = self.window_request(self.long_body(), [("/tokenize", reply)])
            self.assertEqual(response.status_code, 502)
            self.assertEqual(json.loads(response.body), UPSTREAM_ERROR)
            self.assertEqual([record.getMessage() for record in logs.records], [
                f"upstream count failed: {reply.status_code}",
            ])

    def test_failed_count_sends_only_a_body_proven_to_fit_by_its_bytes(self) -> None:
        window = 100_000
        body = self.long_body()
        completion = whole_completion([{"message": {"content": "Fixture answer."}}])
        for known, fits in ((window, True), (50_000, False), (None, False)):
            replies = [("/tokenize", httpx.Response(503, content=b"private fixture"))]
            if fits:
                replies.append(("/v1/chat/completions", httpx.Response(200, content=completion)))
            with (
                self.subTest(window=known),
                patch.object(EngineClient, "window", known),
                self.assertLogs("gideon.api", "WARNING") as logs,
            ):
                response = self.window_request(body, replies)
            self.assertEqual([r.getMessage() for r in logs.records], ["upstream count failed: 503"])
            if fits:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.body, completion)
            else:
                self.assertEqual(response.status_code, 502)
                self.assertEqual(json.loads(response.body), UPSTREAM_ERROR)

    def test_failed_count_after_a_window_refusal_cannot_fall_back_again(self) -> None:
        with patch.object(EngineClient, "window", 100_000), self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.window_request(self.long_body(), [
                ("/tokenize", httpx.Response(503)),
                ("/v1/chat/completions", httpx.Response(400, json={"error": {"param": "input_tokens"}})),
                ("/tokenize", httpx.Response(503)),
            ])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.body), UPSTREAM_ERROR)
        self.assertEqual([r.getMessage() for r in logs.records], ["upstream count failed: 503"] * 2)

    def test_uncounted_window_error_forces_one_count_and_one_more_completion(self) -> None:
        completion = b'{"id":"fixture-whole","choices":[]}'
        for status in (200, 400):
            first = FixtureStream(b'{"error":{"param":"input_tokens","message":"private fixture"}}')
            last = FixtureStream(completion if status == 200 else first.body)
            replies = [
                ("/v1/chat/completions", httpx.Response(400, stream=first)),
                ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                ("/v1/chat/completions", httpx.Response(status, stream=last)),
            ]
            with self.subTest(status=status):
                if status == 200:
                    response = self.window_request(_WHOLE_TRIP_REQUEST_BODY, replies)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.body, completion)
                else:
                    with self.assertLogs("gideon.api", "WARNING") as logs:
                        response = self.window_request(_WHOLE_TRIP_REQUEST_BODY, replies)
                    self.assert_window_refused(response, logs.records)
                self.assertTrue(first.closed and last.closed)

    def test_counted_window_error_refuses_without_retry(self) -> None:
        with self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.window_request(self.long_body(), [
                ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                ("/v1/chat/completions", httpx.Response(400, json={"error": {"param": "input_text"}})),
            ])
        self.assert_window_refused(response, logs.records)

    def test_a_long_body_with_no_messages_goes_uncounted_to_the_engine(self) -> None:
        body = json.dumps({
            "model": MODEL_ID, "prompt": "private fixture " + "x" * contextwindow.UNCOUNTED_FLOOR_BYTES,
        }).encode()
        content = b'{"error":{"param":"messages","message":"fixture failure"}}'
        response = self.window_request(body, [
            ("/v1/chat/completions", httpx.Response(400, content=content)),
        ])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.body, content)
        refusal = b'{"error":{"param":"input_text","message":"private fixture"}}'
        with self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.window_request(body, [
                ("/v1/chat/completions", httpx.Response(400, content=refusal)),
                ("/v1/chat/completions", httpx.Response(400, content=refusal)),
            ])
        self.assert_window_refused(response, logs.records)

    def test_other_engine_bad_request_passes_through_whole(self) -> None:
        content = b'{"error": {"param":"messages","message":"fixture failure"}}'
        response = self.window_request(_WHOLE_TRIP_REQUEST_BODY, [
            ("/v1/chat/completions", httpx.Response(400, content=content)),
        ])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.body, content)

    @staticmethod
    def history_body(exchanges: int) -> bytes:
        messages = []
        for index in range(exchanges):
            messages.append({"role": "user", "content": f"private question {index}"})
            messages.append({"role": "assistant", "content": f"private answer {index}"})
        messages.append({"role": "user", "content": "private last question"})
        return json.dumps({"model": MODEL_ID, "messages": messages}).encode()

    def fit_request(
        self,
        body: bytes,
        counts: Sequence[tuple[int, int | httpx.Response]],
        *,
        answer: bytes | None = None,
    ) -> ASGIResponse:
        """Check each kept suffix and reply with a budget offset or an engine error."""

        messages = json.loads(body)["messages"]
        pending = iter(counts)
        completed = False
        window = 50_000

        def engine(request: httpx.Request) -> httpx.Response:
            nonlocal completed
            self.assertFalse(completed)
            parsed = json.loads(request.content)
            self.assertEqual(parsed["model"], ENGINE_MODEL)
            self.assertEqual(parsed["messages"][0], {"role": "system", "content": INSTRUCTION})
            if request.url.path == "/tokenize":
                removed, reply = next(pending)
                self.assertEqual(parsed["messages"][1:], messages[removed:])
                if isinstance(reply, httpx.Response):
                    return reply
                return httpx.Response(200, json={
                    "count": contextwindow.budget(window) + reply, "max_model_len": window,
                })
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertIsNone(next(pending, None))
            self.assertEqual(parsed["messages"][1:], messages[removed_before_send:])
            assert answer is not None
            completed = True
            if parsed.get("stream"):
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=FixtureStream(answer),
                )
            return httpx.Response(200, content=answer)

        removed_before_send = counts[-1][0]
        with patch.object(contextwindow, "UNCOUNTED_FLOOR_BYTES", 0):
            response = self.request(
                httpx.MockTransport(engine), body=body, headers={"Authorization": f"Bearer {API_KEY}"},
            )
        self.assertIsNone(next(pending, None))
        self.assertEqual(completed, answer is not None)
        return response

    def test_whole_warning_starts_one_token_past_the_threshold_before_the_label(self) -> None:
        window = 100_000
        threshold = contextwindow.warn_threshold(contextwindow.budget(window))
        answer = "The invented reporter is 17 F.3d 204."
        completion = whole_completion([{"message": {"content": answer}}])

        def complete(count: int) -> bytes:
            response = self.window_request(self.long_body(), [
                ("/tokenize", httpx.Response(200, json={"count": count, "max_model_len": window})),
                ("/v1/chat/completions", httpx.Response(200, content=completion)),
            ])
            self.assertEqual(response.status_code, 200)
            return response.body

        with patch.object(EngineClient, "window", window):
            with self.assertNoLogs("gideon.api", "WARNING"):
                stamped = whole_completion([{"message": {"content": answer + stamp.STAMP_TAIL}}])
                self.assertEqual(complete(threshold - 1), stamped)
                self.assertEqual(complete(threshold), stamped)
            with self.assertLogs("gideon.api", "WARNING") as logs:
                warned = answer + stamp.STAMP_SEPARATOR + contextwindow.nearing_note() + stamp.STAMP_TAIL
                self.assertEqual(complete(threshold + 1), whole_completion([{"message": {"content": warned}}]))
            self.assertEqual([r.getMessage() for r in logs.records], [contextwindow.NEARING_LOG_TEXT])

    def test_whole_warning_follows_a_refusal(self) -> None:
        rows: list[tuple[str, str, str, str, str | None]] = []
        written = threading.Event()
        with trip_driver(self.recording_connect(rows, written)), self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.fit_request(_WHOLE_TRIP_REQUEST_BODY, [(0, 0)], answer=whole_completion([_TRIP_CHOICE]))
            self.assertTrue(written.wait(_ASGI_WAIT_SECONDS))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.body)["choices"][0]["message"]["content"],
            guardrail.DEADLINE_FAMILY.refusal + stamp.STAMP_SEPARATOR + contextwindow.nearing_note(),
        )
        self.assertEqual([r.getMessage() for r in logs.records], [contextwindow.NEARING_LOG_TEXT])

    def test_nearing_fit_logs_even_when_completion_is_unreachable(self) -> None:
        window = 50_000
        with self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.window_request(self.long_body(), [
                ("/tokenize", httpx.Response(200, json={"count": contextwindow.budget(window), "max_model_len": window})),
                ("/v1/chat/completions", httpx.ConnectError("private fixture")),
            ])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.body), UPSTREAM_ERROR)
        self.assertEqual([r.getMessage() for r in logs.records], [
            contextwindow.NEARING_LOG_TEXT, "upstream completion request failed: ConnectError",
        ])

    def test_fitted_stream_closes_with_the_history_note_before_the_citation_label(self) -> None:
        body = json.loads(self.history_body(1))
        body["stream"] = True
        answer = "The invented reporter is 17 F.3d 204."
        stream = (
            _chunk_event({"content": answer})
            + _chunk_event({}, finish_reason="stop")
            + b"data: [DONE]\n\n"
        )
        cases = (
            ([(0, 0)], contextwindow.nearing_note(), contextwindow.NEARING_LOG_TEXT),
            ([(0, 1), (2, 0)], contextwindow.left_out_note(), contextwindow.HISTORY_LEFT_LOG_TEXT),
        )
        for counts, note, sentence in cases:
            with self.subTest(counts=counts), self.assertLogs("gideon.api", "WARNING") as logs:
                response = self.fit_request(json.dumps(body).encode(), counts, answer=stream)
                self.assertEqual(response.status_code, 200)
                events = [_parse_event(event) for event in response.body.split(b"\n\n") if event]
                self.assertEqual(events[-1], DONE_EVENT)
                self.assertEqual(
                    "".join(_event_content(event) for event in events),
                    answer + stamp.STAMP_SEPARATOR + note + stamp.STAMP_TAIL,
                )
                self.assertEqual([r.getMessage() for r in logs.records], [sentence])

    def test_first_cut_then_exchange_or_ceiling_half_sends_the_recounted_messages(self) -> None:
        body = self.history_body(4)
        answer = "A fictitious answer."
        completion = whole_completion([{"message": {"content": answer}}])
        cases: tuple[list[tuple[int, int | httpx.Response]], ...] = (
            [(0, 1), (2, 0)],
            [(0, 1), (2, 1), (4, -1)],
            [(0, httpx.Response(400, json={"error": {"param": "input_tokens"}})), (4, 0)],
        )
        for counts in cases:
            with self.subTest(counts=counts), self.assertLogs("gideon.api", "WARNING") as logs:
                response = self.fit_request(body, counts, answer=completion)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                json.loads(response.body)["choices"][0]["message"]["content"],
                answer + stamp.STAMP_SEPARATOR + contextwindow.left_out_note(),
            )
            self.assertEqual([r.getMessage() for r in logs.records], [contextwindow.HISTORY_LEFT_LOG_TEXT])

    def test_last_count_decides_with_only_the_instruction_and_turn(self) -> None:
        exchanges = contextwindow.MAX_COUNTS + 2
        body = self.history_body(exchanges)
        over = [(2 * index, 1) for index in range(contextwindow.MAX_COUNTS - 1)]
        for final in (0, 1):
            with self.subTest(final=final), self.assertLogs("gideon.api", "WARNING") as logs:
                response = self.fit_request(
                    body, [*over, (2 * exchanges, final)],
                    answer=whole_completion([]) if final == 0 else None,
                )
            if final == 0:
                self.assertEqual(response.status_code, 200)
                self.assertEqual([r.getMessage() for r in logs.records], [contextwindow.HISTORY_LEFT_LOG_TEXT])
            else:
                self.assert_window_refused(response, logs.records)

    def test_failed_recount_stops_without_a_completion_or_history_log(self) -> None:
        with self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.fit_request(self.history_body(3), [
                (0, 1), (2, httpx.Response(503, content=b"private fixture")),
            ])
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.body), UPSTREAM_ERROR)
        self.assertEqual([r.getMessage() for r in logs.records], ["upstream count failed: 503"])

    def test_the_kept_question_still_supplies_its_figure_after_a_cut(self) -> None:
        prompt = "I count 200 calendar days elapsed before the state filing."
        answer = "I can't confirm that 200 calendar days had elapsed."
        body = json.dumps({"model": MODEL_ID, "messages": [
            {"role": "user", "content": "Explain the rule."},
            {"role": "assistant", "content": "Noted."},
            {"role": "user", "content": prompt},
        ]}).encode()
        completion = whole_completion([{
            **_TRIP_CHOICE, "message": {"role": "assistant", "content": answer},
        }])
        rows: list[tuple[str, str, str, str, str | None]] = []
        written = threading.Event()
        with trip_driver(self.recording_connect(rows, written)):
            fitted = self.fit_request(body, [(0, 1), (2, 0)], answer=completion)
        self.assertEqual(fitted.status_code, 200)
        content = json.loads(fitted.body)["choices"][0]["message"]["content"]
        self.assertTrue(content.startswith(answer + stamp.STAMP_SEPARATOR + contextwindow.left_out_note()))
        self.assertFalse(written.is_set())
        self.assertEqual(rows, [])

    def test_search_query_row_precedes_window_refusal(self) -> None:
        # A streamed turn pasting the opening is no query call, so the window still refuses it.
        body = json.dumps({"model": MODEL_ID, "stream": True, "messages": [
            {"role": "user", "content": searchturn.SEARCH_QUERY_TELL + "\nprivate fixture"},
        ]}).encode()
        rows: list[tuple[str | None, str | None, str]] = []
        written = threading.Event()
        with trip_driver(self.recording_connect([], written, rows)), self.assertLogs("gideon.api", "WARNING") as logs:
            response = self.fit_request(body, [(0, 1)])
            self.assertTrue(written.wait(_ASGI_WAIT_SECONDS))
        self.assert_window_refused(response, logs.records)
        self.assertEqual(rows, [(None, None, guardrail.USER_SOURCE)])

    def test_query_call_the_window_cannot_fit_answers_the_empty_list_after_its_row(self) -> None:
        body = json.dumps({"model": MODEL_ID, "messages": [
            {"role": "user", "content": _query_prompt("Where is Fictitious Ferry?")},
        ]}).encode()
        for end, reply in (("refused", 1), ("unavailable", httpx.Response(503, content=b"private fixture"))):
            with self.subTest(end=end):
                rows: list[tuple[str | None, str | None, str]] = []
                written = threading.Event()
                with capture_logs() as captured, trip_driver(self.recording_connect([], written, rows)):
                    response = self.fit_request(body, [(0, reply)])
                    self.assertTrue(written.wait(_ASGI_WAIT_SECONDS))
                self.assert_query_answer(response, [])
                self.assertEqual(rows, [(None, None, guardrail.USER_SOURCE)])
                self.assertNotIn(contextwindow.REFUSED_LOG_TEXT, [r.getMessage() for r in captured.records])

    def test_query_engine_errors_and_window_retry_keep_one_row_and_no_message_text_in_logs(self) -> None:
        message = "Where is Fictitious Ferry?"
        query = "Fictitious Ferry"
        completion = "/v1/chat/completions"
        refusal = {"error": {"param": "input_tokens", "message": message}}
        answer = whole_completion([{"message": {"role": "assistant", "content": json.dumps({"queries": [query]})}}])
        cases: tuple[tuple[str, list[tuple[str, httpx.Response]], list[str]], ...] = (
            ("counted refusal", [
                ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                (completion, httpx.Response(400, json=refusal)),
            ], []),
            ("uncounted retry", [
                (completion, httpx.Response(400, json=refusal)),
                ("/tokenize", httpx.Response(200, json={"count": 10, "max_model_len": 50_000})),
                (completion, httpx.Response(200, content=answer)),
            ], [query]),
            ("other status", [(completion, httpx.Response(503, content=answer))], []),
        )
        for name, replies, expected in cases:
            rows: list[tuple[str | None, str | None, str]] = []
            written = threading.Event()
            text = message
            if replies[0][0] == "/tokenize":
                text += " " + "x" * contextwindow.UNCOUNTED_FLOOR_BYTES
            prompt = _query_prompt(text)
            body = json.dumps({"model": MODEL_ID, "messages": [{"role": "user", "content": prompt}]}).encode()
            with self.subTest(end=name), capture_logs() as captured, trip_driver(
                self.recording_connect([], written, rows)
            ):
                response = self.window_request(body, replies)
                self.assertTrue(written.wait(_ASGI_WAIT_SECONDS))
                self.assert_query_answer(response, expected)
                self.assertEqual(rows, [(None, None, guardrail.USER_SOURCE)])
                for record in captured.records:
                    line = logging.Formatter().format(record)
                    self.assertNotIn(contextwindow.REFUSED_LOG_TEXT, line)
                    for private in (querytemplate.OPENING, message, query, "private fixture"):
                        self.assertNotIn(private, line)

    def test_ordinary_turn_and_streamed_title_opening_keep_the_window_refusal(self) -> None:
        for opening in ("Ordinary fixture turn", titlecall.TITLE_TELL):
            call = json.loads(self.long_body())
            call["messages"][0]["content"] = opening + "\n" + call["messages"][0]["content"]
            if opening == titlecall.TITLE_TELL:
                call["stream"] = True
            with self.subTest(opening=opening), self.assertLogs("gideon.api", "WARNING") as logs:
                response = self.window_request(json.dumps(call).encode(), [
                    ("/tokenize", httpx.Response(400, json={"error": {"param": "input_text"}})),
                ])
            self.assert_window_refused(response, logs.records)

    def test_streamed_title_opening_keeps_other_engine_errors_whole(self) -> None:
        call = json.loads(self.title_body())
        call["stream"] = True
        error = b'{"error":"fictitious engine failure"}'
        media = "application/problem+json"
        response = self.window_request(json.dumps(call).encode(), [
            ("/v1/chat/completions", httpx.Response(503, content=error, headers={"content-type": media})),
        ])
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers[b"content-type"], media.encode())
        self.assertEqual(response.body, error)

    def test_trip_row_has_branch_family_pattern_and_source_on_both_paths(self) -> None:
        headers = {
            "Authorization": f"Bearer {API_KEY}",
            SOURCE_HEADER: EVAL_IDENTITY,
        }
        for streamed in (True, False):
            with self.subTest(path="stream" if streamed else "whole"):
                rows: list[tuple[str, str, str, str, str | None]] = []
                row_written = threading.Event()
                with trip_driver(self.recording_connect(rows, row_written)):
                    if streamed:
                        messages, _ = asyncio.run(self.trip_stream(headers=headers))
                        status = int(messages[0]["status"])
                    else:
                        response = self.whole_trip_response(headers=headers)
                        status = response.status_code
                    self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))
                self.assertEqual(status, 200)
                self.assertEqual(rows, [self.expected_row("eval")])

    def test_whole_trip_records_once_for_multiple_choices_and_unjudged_tail(self) -> None:
        cases = (
            (
                "two tripping choices",
                [_TRIP_CHOICE, dict(_TRIP_CHOICE, index=1)],
                200,
                False,
            ),
            (
                "trip then unjudgeable choice",
                [_TRIP_CHOICE, {"index": 1}],
                502,
                True,
            ),
        )
        for name, choices, status, unjudged in cases:
            with self.subTest(case=name):
                rows: list[tuple[str, str, str, str, str | None]] = []
                row_written = threading.Event()
                with trip_driver(self.recording_connect(rows, row_written)):
                    response = self.whole_trip_response(
                        whole_completion(choices),
                        headers={
                            "Authorization": f"Bearer {API_KEY}",
                            SOURCE_HEADER: EVAL_IDENTITY,
                        },
                    )
                    self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))
                self.assertEqual(response.status_code, status)
                self.assertEqual(rows, [self.expected_row("eval")])
                if unjudged:
                    self.assertEqual(response.body, json.dumps(judged.UNJUDGED_ERROR, separators=(",", ":")).encode())

    def test_source_header_values_reach_rows_only_as_eval_or_user(self) -> None:
        cases = (
            ("exact", SOURCE_HEADER, (EVAL_IDENTITY,), "eval"),
            ("case-folded", SOURCE_HEADER, (EVAL_IDENTITY.upper(),), "eval"),
            ("padded", SOURCE_HEADER, (f"  {EVAL_IDENTITY}  ",), "eval"),
            ("absent", None, (), "user"),
            ("empty", SOURCE_HEADER, ("",), "user"),
            ("repeated", SOURCE_HEADER, (EVAL_IDENTITY, EVAL_IDENTITY), "user"),
            ("another identity", SOURCE_HEADER, ("other@example.invalid",), "user"),
            ("different header", "X-Other-Header", (EVAL_IDENTITY,), "user"),
        )
        for name, header_name, values, source in cases:
            with self.subTest(case=name):
                request_headers: list[tuple[str, str]] = [
                    ("Authorization", f"Bearer {API_KEY}")
                ]
                if header_name is not None:
                    request_headers.extend((header_name, value) for value in values)
                rows: list[tuple[str, str, str, str, str | None]] = []
                row_written = threading.Event()
                with trip_driver(self.recording_connect(rows, row_written)):
                    response = self.whole_trip_response(headers=request_headers)
                    self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(rows, [self.expected_row(source)])

    def test_absent_and_repeated_chat_headers_write_no_chat_id(self) -> None:
        cases = (
            ("absent", ()),
            (
                "repeated",
                (
                    (API_CHAT_HEADER, "fictional-chat-id-7f3c"),
                    (API_CHAT_HEADER, "fictional-chat-id-7f3c"),
                ),
            ),
        )
        for name, chat_headers in cases:
            with self.subTest(case=name):
                headers = [
                    ("Authorization", f"Bearer {API_KEY}"),
                    (SOURCE_HEADER, EVAL_IDENTITY),
                    *chat_headers,
                ]
                rows: list[tuple[str, str, str, str, str | None]] = []
                row_written = threading.Event()
                with trip_driver(self.recording_connect(rows, row_written)):
                    response = self.whole_trip_response(headers=headers)
                    self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(rows, [self.expected_row("eval")])

    def test_writer_failure_or_waiting_connect_never_changes_the_answer(self) -> None:
        for streamed in (True, False):
            with self.subTest(path="stream" if streamed else "whole"):
                rows: list[tuple[str, str, str, str, str | None]] = []
                row_written = threading.Event()
                with trip_driver(self.recording_connect(rows, row_written)):
                    expected_status, expected_body = self.trip_response_bytes(streamed)

                def raising_connect(**kwargs: object) -> object:
                    del kwargs
                    raise RuntimeError("fixture writer connection refused")

                with trip_driver(raising_connect):
                    status, body = self.trip_response_bytes(streamed)
                self.assertEqual((status, body), (expected_status, expected_body))

                started = threading.Event()
                dispatch_started = threading.Event()
                released = threading.Event()
                finished = threading.Event()

                with signal_dispatch(dispatch_started), trip_driver(
                    waiting_connect(started, released, finished)
                ):
                    try:
                        status, body = self.trip_response_bytes(streamed)
                        self.assertTrue(dispatch_started.wait(_ASGI_WAIT_SECONDS))
                        self.assertTrue(started.wait(_ASGI_WAIT_SECONDS))
                        self.assertFalse(finished.is_set())
                        self.assertEqual((status, body), (expected_status, expected_body))
                    finally:
                        released.set()

    def test_trip_driver_fails_when_writer_outlives_fixture(self) -> None:
        started = threading.Event()
        released = threading.Event()
        finished = threading.Event()

        def blocked_connect(**kwargs: object) -> TripConnection:
            del kwargs
            started.set()
            released.wait(_WRITER_BLOCK_SECONDS)
            finished.set()
            return TripConnection([], threading.Event())

        row = guardrail.TripRow(
            "fixture-branch",
            "fixture-family",
            "fixture-pattern",
            "user",
            None,
        )
        try:
            with self.assertRaisesRegex(
                AssertionError, r"1 writer thread\(s\) still alive after 1.0 seconds"
            ), trip_driver(blocked_connect):
                guardrail.dispatch_trip_row(row)
                self.assertTrue(started.wait(_ASGI_WAIT_SECONDS))
        finally:
            released.set()

        self.assertTrue(finished.wait(_ASGI_WAIT_SECONDS))

    def test_forwarded_header_sentinels_stay_out_of_logs_rows_responses_and_engine(self) -> None:
        calls: list[httpx.Request] = []
        rows: list[tuple[str, str, str, str, str | None]] = []
        search_rows: list[tuple[str | None, str | None, str]] = []
        row_written = threading.Event()

        def engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(200, content=whole_completion([]), request=request)
            if len(calls) == 2:
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    content=whole_completion([_TRIP_CHOICE]),
                    request=request,
                )
            if len(calls) == 3:
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    content=whole_completion([{"index": 0}]),
                    request=request,
                )
            raise httpx.ConnectError("fixture upstream failure", request=request)

        headers = [("Authorization", f"Bearer {API_KEY}"), *_SENTINEL_HEADERS.items()]
        with (
            # The production configuration: the service decides on the email
            # header, so the sentinel under it is a value the relay really reads
            # and the leak paths below are exercised rather than vacuous.
            patch.object(self, "source_header", API_USER_EMAIL_HEADER),
            trip_driver(self.recording_connect(rows, row_written, search_rows)),
            capture_logs() as captured,
        ):
            responses = [
                self.request(httpx.MockTransport(engine), headers=headers),
                self.request(
                    httpx.MockTransport(engine),
                    body=_WHOLE_TRIP_REQUEST_BODY,
                    headers=headers,
                ),
                self.request(
                    httpx.MockTransport(engine),
                    body=_WHOLE_TRIP_REQUEST_BODY,
                    headers=headers,
                ),
                self.request(httpx.MockTransport(engine), headers=headers),
            ]
            self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))

        self.assertEqual([response.status_code for response in responses], [200, 200, 502, 502])
        self.assertEqual(len(rows), 2)
        self.assertEqual(search_rows, [])
        chat_sentinel = _SENTINEL_HEADERS[API_CHAT_HEADER]
        self.assertEqual([row[4] for row in rows], [chat_sentinel, chat_sentinel])
        for header, sentinel in _SENTINEL_HEADERS.items():
            if header == API_CHAT_HEADER:
                continue
            for row in rows:
                self.assertNotIn(sentinel, repr(row))
            for response in responses:
                self.assertNotIn(sentinel.encode(), response.body)
            for request in calls:
                self.assertNotIn(sentinel.encode(), request.content)
                self.assertNotIn(sentinel, "\n".join(request.headers.values()))
            for record in captured.records:
                # getMessage covers the message and its arguments; a record can
                # also carry a traceback, which is where an exception built from
                # a header value would surface.
                self.assertNotIn(sentinel, record.getMessage())
                self.assertNotIn(sentinel, logging.Formatter().format(record))
        for response in responses:
            self.assertNotIn(chat_sentinel.encode(), response.body)
        for request in calls:
            self.assertNotIn(chat_sentinel.encode(), request.content)
            self.assertNotIn(chat_sentinel, "\n".join(request.headers.values()))
        for record in captured.records:
            self.assertNotIn(chat_sentinel, record.getMessage())
            self.assertNotIn(chat_sentinel, logging.Formatter().format(record))

    def test_search_query_task_records_only_bounded_ids_and_source(self) -> None:
        body_sentinel = "sentinel-query-text-7f3c"

        def body(content: str, model: str = MODEL_ID) -> bytes:
            return json.dumps(
                {"model": model, "messages": [{"role": "user", "content": content}]}
            ).encode()

        query_body = body(_query_prompt(body_sentinel))
        chat_body = body("Fictitious chat.\n" + searchturn.SEARCH_QUERY_TELL)
        title_body = body("### Task:\nGenerate a fictional title.")
        refused_body = body(searchturn.SEARCH_QUERY_TELL, "fixture-other-model")
        headers = [("Authorization", f"Bearer {API_KEY}"), *_SENTINEL_HEADERS.items()]
        calls: list[httpx.Request] = []
        trip_rows: list[tuple[str, str, str, str, str | None]] = []
        search_rows: list[tuple[str | None, str | None, str]] = []
        row_written = threading.Event()

        def engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, content=whole_completion([]), request=request)

        def failing_engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            raise httpx.ConnectError("fixture engine failure", request=request)

        with capture_logs() as captured, trip_driver(
            self.recording_connect(trip_rows, row_written, search_rows)
        ), patch.object(self, "source_header", API_USER_EMAIL_HEADER):
            success = self.request(httpx.MockTransport(engine), body=query_body, headers=headers)
            self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))
            self.assertEqual(
                search_rows,
                [
                    (
                        _SENTINEL_HEADERS[API_USER_ID_HEADER],
                        _SENTINEL_HEADERS[API_CHAT_HEADER],
                        guardrail.USER_SOURCE,
                    )
                ],
            )
            row_written.clear()
            failure = self.request(
                httpx.MockTransport(failing_engine), body=query_body, headers=headers
            )
            self.assertTrue(row_written.wait(_ASGI_WAIT_SECONDS))
            self.assertEqual(len(search_rows), 2)
            chat = self.request(httpx.MockTransport(engine), body=chat_body, headers=headers)
            title = self.request(httpx.MockTransport(engine), body=title_body, headers=headers)
            refused = self.request(httpx.MockTransport(engine), body=refused_body, headers=headers)

        self.assertEqual(
            [reply.status_code for reply in (success, failure, chat, title, refused)],
            [200, 200, 200, 200, 404],
        )
        self.assert_query_answer(failure, [])
        self.assertEqual(chat.body, whole_completion([]))
        self.assertEqual(title.body, whole_completion([]))
        self.assertEqual(len(search_rows), 2)
        self.assertEqual(search_rows[0], search_rows[1])
        self.assertEqual(trip_rows, [])
        self.assertEqual(len(calls), 4)
        for row in search_rows:
            self.assertNotIn(body_sentinel, repr(row))
        for record in captured.records:
            formatted = logging.Formatter().format(record)
            self.assertNotIn(body_sentinel, formatted)
            for sentinel in _SENTINEL_HEADERS.values():
                self.assertNotIn(sentinel, formatted)
        for call in calls:
            for sentinel in _SENTINEL_HEADERS.values():
                self.assertNotIn(sentinel.encode(), call.content)
                self.assertNotIn(sentinel, "\n".join(call.headers.values()))

    def assert_query_answer(self, response: ASGIResponse, kept: list[str]) -> None:
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers[b"content-type"], b"application/json")
        body = json.loads(response.body)
        self.assertEqual(body["object"], "chat.completion")
        self.assertEqual(len(body["choices"]), 1)
        choice = body["choices"][0]
        self.assertEqual(choice["index"], 0)
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertEqual(choice["message"]["role"], "assistant")
        self.assertEqual(json.loads(choice["message"]["content"]), {"queries": kept})

    def test_query_answers_use_only_the_framed_message_and_record_each_call_once(self) -> None:
        message = "Where is Fictitious Ferry?"
        earlier_fact = "Moonbrook"
        query = "Fictitious Ferry"
        dropped = f"{query} {earlier_fact}"
        prompt = _query_prompt(message)

        def choice(queries: list[str]) -> dict[str, object]:
            content = json.dumps({"queries": queries})
            return {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}

        checked = whole_completion([choice([query, dropped])])
        # Only the successful stream must close unread. An error body can signal a window refusal.
        error_stream = GatedStream(_STREAM_EVENTS)
        for index in range(len(_STREAM_EVENTS)):
            error_stream.release(index)
        cases: tuple[tuple[str, FixtureStream | GatedStream | None, list[str]], ...] = (
            ("mixed", FixtureStream(checked), [query]),
            ("none pass", FixtureStream(whole_completion([choice([dropped])])), []),
            ("trip", FixtureStream(whole_completion([_TRIP_CHOICE])), []),
            ("later trip", FixtureStream(whole_completion([choice([query]), dict(_TRIP_CHOICE, index=1)])), []),
            ("unjudged", FixtureStream(whole_completion([{"index": 0}])), []),
            ("unreachable", None, []),
            ("non-200", FixtureStream(checked), []),
            ("read failure", FixtureStream(checked, httpx.ReadError(dropped)), []),
            ("event stream", GatedStream(_STREAM_EVENTS), []),
            ("error event stream", error_stream, []),
            ("missing frame", None, []),
        )
        for case, stream, expected in cases:
            with self.subTest(case=case):
                search_rows: list[tuple[str | None, str | None, str]] = []
                trips: list[tuple[str, str, str, str, str | None]] = []
                content = querytemplate.OPENING if case == "missing frame" else prompt
                body = json.dumps({"model": MODEL_ID, "messages": [{"role": "user", "content": content}]}).encode()
                calls: list[httpx.Request] = []

                def engine(
                    request: httpx.Request,
                    reply: FixtureStream | GatedStream | None = stream,
                    observed: list[httpx.Request] = calls,
                    status: int = 503 if case in ("non-200", "error event stream") else 200,
                ) -> httpx.Response:
                    observed.append(request)
                    if reply is None:
                        raise httpx.ConnectError(dropped, request=request)
                    media = "text/event-stream" if isinstance(reply, GatedStream) else "application/json"
                    return httpx.Response(status, headers={"content-type": media}, stream=reply, request=request)

                with capture_logs() as captured, trip_driver(
                    self.recording_connect(trips, threading.Event(), search_rows)
                ):
                    response = self.request(
                        httpx.MockTransport(engine), body=body, headers={"Authorization": f"Bearer {API_KEY}"}
                    )

                self.assert_query_answer(response, expected)
                self.assertEqual(len(calls), 0 if case == "missing frame" else 1)
                self.assertEqual(search_rows, [(None, None, guardrail.USER_SOURCE)])
                if stream is not None:
                    self.assertTrue(stream.closed)
                if case in ("trip", "later trip"):
                    self.assertEqual(trips, [self.expected_row(guardrail.USER_SOURCE)])
                elif case == "unjudged":
                    self.assertEqual(len(trips), 1)
                else:
                    self.assertEqual(trips, [])
                if case in ("mixed", "none pass", "trip", "later trip"):
                    self.assertEqual(json.loads(response.body)["id"], json.loads(checked)["id"])
                if case in ("read failure", "unjudged"):
                    warning = "upstream completion failed" if case == "read failure" else "completion unjudged"
                    self.assertTrue(any(warning in record.getMessage() for record in captured.records))
                for record in captured.records:
                    formatted = logging.Formatter().format(record)
                    for private in (query, message, earlier_fact, _TRIP_ANSWER):
                        self.assertNotIn(private, formatted)

    def test_streamed_turn_pasting_the_opening_keeps_its_stream_and_search_row(self) -> None:
        body = json.dumps({
            "model": MODEL_ID, "stream": True,
            "messages": [{"role": "user", "content": searchturn.SEARCH_QUERY_TELL}],
        }).encode()
        trips: list[tuple[str, str, str, str, str | None]] = []
        search_rows: list[tuple[str | None, str | None, str]] = []
        with trip_driver(self.recording_connect(trips, threading.Event(), search_rows)):
            start, bodies, stream = asyncio.run(self.gated_stream("text/event-stream", body=body))
        self.assertEqual(start["status"], 200)
        self.assertEqual(self.message_headers(start)[b"content-type"], b"text/event-stream")
        events = [_parse_event(self.message_body(part)) for part in bodies[:-1]]
        self.assertEqual("".join(_event_content(event) for event in events), _STREAM_ANSWER)
        self.assertEqual(events[-1], DONE_EVENT)
        self.assertTrue(stream.closed)
        self.assertEqual(search_rows, [(None, None, guardrail.USER_SOURCE)])
        self.assertEqual(trips, [])

    def test_stream_is_relayed_in_order_before_next_upstream_chunk(self) -> None:
        with self.assertLogs("gideon.api.request", level="INFO") as captured:
            start, bodies, stream = asyncio.run(self.gated_stream("text/event-stream"))

        self.assertEqual(start["status"], 200)
        events = [_parse_event(self.message_body(message)) for message in bodies[:-1]]
        self.assertEqual(len(events), len(_STREAM_EVENTS))
        first = events[0]
        self.assertIsInstance(first, dict)
        assert isinstance(first, dict)
        first_choice = _first_choice(first)
        self.assertEqual(first_choice["index"], 0)
        self.assertEqual(first_choice["delta"], {"role": "assistant"})
        self.assertIsNone(first_choice["finish_reason"])
        self.assertEqual(_event_envelope(first), _STREAM_ENVELOPE)
        self.assertEqual(
            "".join(_event_content(event) for event in events), _STREAM_ANSWER
        )
        expected_events = [_parse_event(body) for body in _STREAM_EVENTS]
        for event, expected in zip(events, expected_events, strict=True):
            if isinstance(event, dict):
                self.assertIsInstance(expected, dict)
                assert isinstance(expected, dict)
                self.assertEqual(_event_envelope(event), _event_envelope(expected))
        finish = events[3]
        self.assertIsInstance(finish, dict)
        assert isinstance(finish, dict)
        self.assertEqual(_first_choice(finish)["finish_reason"], "stop")
        usage = events[4]
        self.assertIsInstance(usage, dict)
        assert isinstance(usage, dict)
        self.assertEqual(usage, _parse_event(_STREAM_EVENTS[4]))
        self.assertEqual(events[5], DONE_EVENT)
        self.assertEqual(self.message_body(bodies[-1]), b"")
        self.assertTrue(all(message["more_body"] for message in bodies[:-1]))
        self.assertFalse(bodies[-1]["more_body"])
        self.assertTrue(stream.closed)
        self.assertEqual(len(captured.output), 1)
        self.assertIn("POST /v1/chat/completions 200", captured.output[0])
        for secret in ("fixture prompt secret", "fixture header secret", API_KEY, ENGINE_KEY):
            self.assertNotIn(secret, captured.output[0])

    def test_reasoning_statuses_are_separate_bodies_and_close_before_transport_error(
        self,
    ) -> None:
        failure = httpx.ReadError("fixture mid-stream failure")
        stream = GatedStream(
            (
                _chunk_event({"role": "assistant"}),
                _chunk_event({"reasoning": "private fixture thought"}),
            ),
            failure,
        )

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=stream,
                request=request,
            )

        async def run() -> list[Message]:
            app = create_app(self.settings(), transport=httpx.MockTransport(engine))
            async with ASGISession(
                app,
                "POST",
                "/v1/chat/completions",
                b'{"model":"fixture-general","stream":true,"messages":[]}',
                {"Authorization": f"Bearer {API_KEY}"},
                "2.4",
            ) as session:
                messages = [await session.next_message()]
                stream.release(0)
                messages.append(await session.next_message())
                stream.release(1)
                for _ in range(6):
                    messages.append(await session.next_message())
                return messages

        with self.assertLogs("gideon.api.relay", level="WARNING") as captured:
            messages = asyncio.run(run())

        self.assertEqual(messages[0]["status"], 200)
        self.assertEqual(len(messages), 8)
        self.assertEqual(_parse_event(self.message_body(messages[1])), _parse_event(stream.chunks[0]))
        opening = _parse_event(self.message_body(messages[2]))
        closing = _parse_event(self.message_body(messages[3]))
        for event, done in ((opening, False), (closing, True)):
            self.assertIsInstance(event, dict)
            assert isinstance(event, dict)
            self.assertEqual(
                set(event),
                {"id", "object", "created", "model", "choices", progress.STATUS_EVENT_KEY},
            )
            self.assertEqual(event["choices"], [])
            self.assertEqual(
                {key: event[key] for key in _STREAM_ENVELOPE}, _STREAM_ENVELOPE
            )
            description = progress.read_status_event(event[progress.STATUS_EVENT_KEY])
            self.assertIsInstance(description, str)
            self.assertTrue(progress.is_progress_description(description))
            assert isinstance(description, str)
            self.assertEqual(
                event[progress.STATUS_EVENT_KEY],
                progress.build_status_event(description, done),
            )
        assert isinstance(opening, dict)
        assert isinstance(closing, dict)
        self.assertEqual(
            progress.read_status_event(opening[progress.STATUS_EVENT_KEY]),
            progress.opening_description(),
        )
        for message in messages[1:]:
            body = self.message_body(message)
            for key in progress.REASONING_KEYS:
                self.assertNotIn(f'"{key}"'.encode(), body)
        self.assertEqual(self.message_body(messages[4]), b"\n\n")
        self.assertEqual(_parse_event(self.message_body(messages[5])), UPSTREAM_ERROR)
        self.assertEqual(_parse_event(self.message_body(messages[6])), DONE_EVENT)
        self.assertEqual(self.message_body(messages[7]), b"")
        self.assertTrue(all(message["more_body"] for message in messages[1:7]))
        self.assertFalse(messages[7]["more_body"])
        self.assertTrue(stream.closed)
        self.assertEqual(len(captured.output), 1)
        self.assertIn(type(failure).__name__, captured.output[0])
        self.assertNotIn(str(failure), captured.output[0])

    def test_shaped_stream_keeps_chunk_count_and_stamps_its_last_text(self) -> None:
        answer = (
            "The invented reporter is 17 F.3d 204. " + "neutral fixture context. " * 40
        )
        chunks = (
            _chunk_event({"role": "assistant"}),
            _chunk_event({"content": answer}),
            _chunk_event({}, finish_reason="stop"),
            b"data: [DONE]\n\n",
        )
        start, bodies, stream = asyncio.run(
            self.gated_stream("text/event-stream", chunks=chunks)
        )

        events = [_parse_event(self.message_body(message)) for message in bodies[:-1]]
        self.assertEqual(start["status"], 200)
        self.assertEqual(len(events), len(chunks))
        text_events = [event for event in events if _event_content(event)]
        self.assertTrue(text_events)
        self.assertTrue(_event_content(text_events[-1]).endswith(stamp.STAMP_TAIL))
        self.assertEqual(_event_content(text_events[-1]).count(stamp.CITATION_STAMP), 1)
        self.assertEqual(events[-1], DONE_EVENT)
        self.assertEqual(self.message_body(bodies[-1]), b"")
        self.assertTrue(stream.closed)

    def test_stream_content_type_forms_are_preserved_without_a_length(self) -> None:
        for content_type in (
            "text/event-stream",
            "text/event-stream; charset=utf-8",
            "Text/Event-Stream",
        ):
            with self.subTest(content_type=content_type):
                start, bodies, _ = asyncio.run(self.gated_stream(content_type))

                headers = self.message_headers(start)
                self.assertEqual(headers[b"content-type"], content_type.encode("latin-1"))
                self.assertNotIn(b"content-length", headers)
                self.assertEqual(self.message_body(bodies[-1]), b"")

    def test_non_event_stream_success_is_returned_whole(self) -> None:
        completion = b'{"id":"fixture-whole","choices":[]}'
        stream = FixtureStream(completion)

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=stream,
                request=request,
            )

        with patch.object(recordpool._Connection, "connect", side_effect=AssertionError("General reached Postgres")) as connect:
            response = self.request(
                httpx.MockTransport(engine),
                body=json.dumps({"model": MODEL_ID, "stream": True}).encode(),
                headers={"Authorization": f"Bearer {API_KEY}"},
            )
            connect.assert_not_called()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, completion)
        self.assertEqual(response.headers[b"content-type"], b"application/json")
        self.assertEqual(response.headers[b"content-length"], str(len(completion)).encode())
        self.assertTrue(stream.closed)

    def test_engine_error_is_returned_whole_for_a_stream_request(self) -> None:
        error_body = b'{"error":{"message":"fixture stream refusal"}}'

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"content-type": "application/json"},
                content=error_body,
                request=request,
            )

        response = self.request(
            httpx.MockTransport(engine),
            body=b'{"model":"fixture-general","stream":true}',
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.body, error_body)
        self.assertEqual(response.headers[b"content-type"], b"application/json")

    async def abandon_stream(self, spec_version: str) -> GatedStream:
        stream = GatedStream((_STREAM_EVENTS[0], _STREAM_EVENTS[1]))

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=stream,
                request=request,
            )

        app = create_app(self.settings(), transport=httpx.MockTransport(engine))
        async with ASGISession(
            app,
            "POST",
            "/v1/chat/completions",
            b'{"model":"fixture-general","stream":true,"prompt":"fixture prompt secret"}',
            {
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": "application/json",
                "X-Fixture-Header": "fixture header secret",
            },
            spec_version,
        ) as session:
            await session.next_message()
            stream.release(0)
            first = await session.next_message()
            self.assertEqual(
                _parse_event(self.message_body(first)), _parse_event(_STREAM_EVENTS[0])
            )
            session.disconnect()
            await session.wait_for_application()
            with self.assertRaises(TimeoutError):
                await session.next_message(_SILENCE_SECONDS)
        return stream

    def test_disconnect_mid_stream_closes_upstream_at_both_spec_versions(self) -> None:
        for spec_version in ("2.3", "2.4"):
            with self.subTest(spec_version=spec_version):
                with self.assertLogs("gideon.api.request", level="INFO") as captured:
                    stream = asyncio.run(self.abandon_stream(spec_version))

                self.assertTrue(stream.closed)
                self.assertEqual(len(captured.output), 1)
                self.assertTrue(captured.output[0].endswith(" disconnected"))
                self.assertIn("POST /v1/chat/completions 200", captured.output[0])
                for secret in (
                    "fixture prompt secret",
                    "fixture header secret",
                    API_KEY,
                    ENGINE_KEY,
                ):
                    self.assertNotIn(secret, captured.output[0])

    async def abandon_whole_completion(self) -> PendingEngine:
        pending = PendingEngine()
        app = create_app(self.settings(), transport=httpx.MockTransport(pending))
        async with ASGISession(
            app,
            "POST",
            "/v1/chat/completions",
            b'{"model":"fixture-general","stream":false,"prompt":"fixture prompt secret"}',
            {
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": "application/json",
                "X-Fixture-Header": "fixture header secret",
            },
            "2.4",
        ) as session:
            await asyncio.wait_for(pending.started.wait(), _ASGI_WAIT_SECONDS)
            session.disconnect()
            await session.wait_for_application()
            with self.assertRaises(TimeoutError):
                await session.next_message(_SILENCE_SECONDS)
        return pending

    def test_disconnect_during_whole_completion_cancels_pending_upstream(self) -> None:
        with self.assertLogs("gideon.api.request", level="INFO") as captured:
            pending = asyncio.run(self.abandon_whole_completion())

        self.assertTrue(pending.cancelled)
        self.assertEqual(len(captured.output), 1)
        self.assertIn("POST /v1/chat/completions - ", captured.output[0])
        self.assertTrue(captured.output[0].endswith(" disconnected"))
        for secret in (
            "fixture prompt secret",
            "fixture header secret",
            API_KEY,
            ENGINE_KEY,
        ):
            self.assertNotIn(secret, captured.output[0])

    async def failed_stream(self, chunks: tuple[bytes, ...] = _STREAM_EVENTS[:2]) -> tuple[list[Message], GatedStream, httpx.HTTPError]:
        failure = httpx.ReadError("fixture mid-stream failure")
        stream = GatedStream(chunks, failure)

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream; charset=utf-8"},
                stream=stream,
                request=request,
            )

        app = create_app(self.settings(), transport=httpx.MockTransport(engine))
        async with ASGISession(
            app,
            "POST",
            "/v1/chat/completions",
            b'{"model":"fixture-general","stream":true,"prompt":"fixture prompt secret"}',
            {
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": "application/json",
                "X-Fixture-Header": "fixture header secret",
            },
            "2.4",
        ) as session:
            messages = [await session.next_message()]
            for index in range(len(stream.chunks)):
                stream.release(index)
                messages.append(await session.next_message())
            # The settled tail, the break, the error event, and the end marker.
            for _ in range(4):
                messages.append(await session.next_message())
            messages.append(await session.next_message())
        return messages, stream, failure

    def test_mid_stream_failure_ends_with_fixed_error_events_and_logs_class(self) -> None:
        with self.assertLogs("gideon.api.relay", level="WARNING") as captured:
            messages, stream, failure = asyncio.run(self.failed_stream())

        self.assertEqual(messages[0]["type"], "http.response.start")
        self.assertEqual(
            _parse_event(self.message_body(messages[1])),
            _parse_event(_STREAM_EVENTS[0]),
        )
        released = _parse_event(self.message_body(messages[2]))
        settled_tail = _parse_event(self.message_body(messages[3]))
        self.assertEqual(
            _event_content(released) + _event_content(settled_tail),
            _STREAM_CONTENT_DELTAS[0],
        )
        self.assertEqual(self.message_body(messages[4]), b"\n\n")
        self.assertEqual(_parse_event(self.message_body(messages[5])), UPSTREAM_ERROR)
        self.assertEqual(_parse_event(self.message_body(messages[6])), DONE_EVENT)
        self.assertEqual(self.message_body(messages[7]), b"")
        self.assertTrue(all(message["more_body"] for message in messages[1:7]))
        self.assertFalse(messages[7]["more_body"])
        self.assertTrue(stream.closed)
        self.assertEqual(len(captured.output), 1)
        self.assertIn(type(failure).__name__, captured.output[0])
        self.assertNotIn(str(failure), captured.output[0])
        for secret in (
            "fixture prompt secret",
            "fixture header secret",
            API_KEY,
            ENGINE_KEY,
        ):
            self.assertNotIn(secret, captured.output[0])

    def test_mid_stream_failure_after_shaped_text_sends_label_before_error_events(
        self,
    ) -> None:
        answer = (
            "The invented reporter is 17 F.3d 204. " + "neutral fixture context. " * 40
        )
        chunks = (
            _chunk_event({"role": "assistant"}),
            _chunk_event({"content": answer}),
        )
        with self.assertLogs("gideon.api.relay", level="WARNING"):
            messages, stream, _failure = asyncio.run(self.failed_stream(chunks))

        released = _parse_event(self.message_body(messages[2]))
        settled = _parse_event(self.message_body(messages[3]))
        self.assertEqual(
            _event_content(released) + _event_content(settled),
            answer + stamp.STAMP_TAIL,
        )
        self.assertTrue(_event_content(settled).endswith(stamp.STAMP_TAIL))
        self.assertEqual(self.message_body(messages[4]), b"\n\n")
        self.assertEqual(_parse_event(self.message_body(messages[5])), UPSTREAM_ERROR)
        self.assertEqual(_parse_event(self.message_body(messages[6])), DONE_EVENT)
        self.assertEqual(self.message_body(messages[7]), b"")
        self.assertTrue(stream.closed)

    def test_engine_error_after_shaped_text_sends_label_before_the_error_event(
        self,
    ) -> None:
        answer = (
            "The invented reporter is 17 F.3d 204. " + "neutral fixture context. " * 40
        )
        error_event = b'data: {"error":{"message":"fixture engine error"}}\n\n'
        stream = GatedStream(
            (
                _chunk_event({"role": "assistant"}),
                _chunk_event({"content": answer}),
                error_event,
            )
        )

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=stream,
                request=request,
            )

        async def run() -> tuple[list[Message], GatedStream]:
            app = create_app(self.settings(), transport=httpx.MockTransport(engine))
            async with ASGISession(
                app,
                "POST",
                "/v1/chat/completions",
                b'{"model":"fixture-general","stream":true,"prompt":"fixture prompt secret"}',
                {"Authorization": f"Bearer {API_KEY}"},
                "2.4",
            ) as session:
                messages = [await session.next_message()]
                for index in range(len(stream.chunks)):
                    stream.release(index)
                while messages[-1].get("more_body", True):
                    messages.append(await session.next_message())
            return messages, stream

        messages, stream = asyncio.run(run())
        events = [
            _parse_event(self.message_body(message)) for message in messages[1:-1]
        ]
        self.assertEqual(
            _event_content(events[1]) + _event_content(events[2]),
            answer + stamp.STAMP_TAIL,
        )
        self.assertTrue(_event_content(events[2]).endswith(stamp.STAMP_TAIL))
        self.assertEqual(events[3], {"error": {"message": "fixture engine error"}})
        self.assertEqual(self.message_body(messages[-1]), b"")
        self.assertTrue(stream.closed)

    async def first_event_failure(self) -> tuple[list[Message], GatedStream]:
        stream = GatedStream((b"data: not-json\n\n",))

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=stream,
                request=request,
            )

        app = create_app(self.settings(), transport=httpx.MockTransport(engine))
        async with ASGISession(
            app,
            "POST",
            "/v1/chat/completions",
            b'{"model":"fixture-general","stream":true,"prompt":"fixture prompt secret"}',
            {"Authorization": f"Bearer {API_KEY}"},
            "2.4",
        ) as session:
            messages = [await session.next_message()]
            stream.release(0)
            for _ in range(4):
                messages.append(await session.next_message())
        return messages, stream

    def test_first_event_failure_sends_only_envelope_free_trip_payloads(self) -> None:
        messages, stream = asyncio.run(self.first_event_failure())

        events = [_parse_event(self.message_body(message)) for message in messages[1:4]]
        self.assertEqual(len(events), 3)
        self.assertTrue(stream.closed)
        for event in events[:2]:
            self.assertIsInstance(event, dict)
            assert isinstance(event, dict)
            self.assertEqual(set(event), {"object", "choices"})
            self.assertEqual(event["object"], "chat.completion.chunk")
        self.assertEqual(events[2], DONE_EVENT)
        self.assertEqual(self.message_body(messages[4]), b"")
        self.assertNotIn(
            b"not-json",
            b"".join(
                self.message_body(message)
                for message in messages
                if "body" in message
            ),
        )

    async def trip_stream(
        self,
        *,
        headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    ) -> tuple[list[Message], GatedStream]:
        stream = GatedStream(_TRIP_EVENTS)

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=stream,
                request=request,
            )

        app = create_app(self.settings(), transport=httpx.MockTransport(engine))
        async with ASGISession(
            app,
            "POST",
            "/v1/chat/completions",
            _TRIP_REQUEST_BODY,
            headers
            if headers is not None
            else {"Authorization": f"Bearer {API_KEY}"},
            "2.4",
        ) as session:
            messages = [await session.next_message()]
            for index in range(_TRIP_RELEASED):
                stream.release(index)
            while messages[-1].get("more_body", True):
                messages.append(await session.next_message())
        return messages, stream

    def test_trip_closes_upstream_before_refusal_body_is_sent(self) -> None:
        messages, stream = asyncio.run(self.trip_stream())

        bodies = [self.message_body(message) for message in messages[1:]]
        events = [_parse_event(body) for body in bodies[:-1]]
        # The refusal is the first payload after the close: the last three
        # events are the refusal delta, the finish chunk, and the end marker.
        self.assertTrue(stream.closed)
        self.assertEqual(events[-1], DONE_EVENT)
        finish = events[-2]
        assert isinstance(finish, dict)
        self.assertEqual(_first_choice(finish)["finish_reason"], "stop")
        self.assertEqual(_first_choice(finish)["delta"], {})
        refusal = events[-3]
        assert isinstance(refusal, dict)
        released = "".join(_event_content(event) for event in events[:-3])
        self.assertGreater(len(released), 0)
        self.assertEqual(
            _event_content(refusal),
            guardrail.REFUSAL_SEPARATOR + guardrail.DEADLINE_FAMILY.refusal,
        )
        # The relay stopped reading: the two events the stub still held never
        # reached the caller, and neither did the date the window caught.
        self.assertNotIn(_TRIP_UNREAD, released)
        self.assertNotIn("June 5, 2027", released)
        self.assertEqual(bodies[-1], b"")

    def test_whole_completion_is_returned_intact_with_a_length(self) -> None:
        completion = b'{"id":"fixture-completion","choices":[]}'
        stream = FixtureStream(completion)

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=stream,
                request=request,
            )

        response = self.request(
            httpx.MockTransport(engine),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, completion)
        self.assertEqual(response.headers[b"content-type"], b"application/json")
        self.assertEqual(response.headers[b"content-length"], str(len(completion)).encode())
        self.assertTrue(stream.closed)

    def test_whole_completion_stamps_shaped_and_preserves_free_bytes(self) -> None:
        cases = (
            ("shaped", "The invented reporter is 17 F.3d 204.", True),
            ("free", "A visibly fictitious answer has no citation shape.", False),
        )
        request_body = json.dumps(
            {
                "stream": False,
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": "fixture prompt"}],
            },
            separators=(",", ":"),
        ).encode()
        for name, answer, shaped in cases:
            with self.subTest(case=name):
                engine_body = whole_completion(
                    [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": answer},
                        }
                    ]
                )

                def engine(
                    request: httpx.Request, response_body: bytes = engine_body
                ) -> httpx.Response:
                    return httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        content=response_body,
                        request=request,
                    )

                response = self.request(
                    httpx.MockTransport(engine),
                    body=request_body,
                    headers={"Authorization": f"Bearer {API_KEY}"},
                )
                self.assertEqual(response.status_code, 200)
                parsed = json.loads(response.body)
                actual = parsed["choices"][0]["message"]["content"]
                expected = answer + stamp.STAMP_TAIL if shaped else answer
                self.assertEqual(actual, expected)
                if not shaped:
                    self.assertEqual(response.body, engine_body)

    def test_whole_stamp_does_not_put_answer_or_label_in_logs(self) -> None:
        answer = "The invented reporter is 17 F.3d 204."
        engine_body = whole_completion(
            [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": answer},
                    "finish_reason": "stop",
                }
            ]
        )

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=engine_body,
                request=request,
            )

        with capture_logs() as captured:
            response = self.request(
                httpx.MockTransport(engine),
                body=b'{"model":"fixture-general","stream":false,"messages":[{"role":"user","content":"fixture prompt"}]}',
                headers={"Authorization": f"Bearer {API_KEY}"},
            )

        self.assertEqual(response.status_code, 200)
        for record in captured.records:
            rendered = logging.Formatter().format(record)
            self.assertNotIn(answer, rendered)
            self.assertNotIn(stamp.CITATION_STAMP, rendered)

    def test_completion_forwards_body_content_type_and_only_engine_identity(self) -> None:
        callers_body = b'{"model":"fixture-general","messages":[{"content":"fixture prompt"}]}'
        calls: list[httpx.Request] = []

        def engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, content=b'{"choices":[]}', request=request)

        response = self.request(
            httpx.MockTransport(engine),
            body=callers_body,
            headers={
                "Authorization": f"Bearer {API_KEY}",
                "Content-Type": "application/json; charset=utf-8",
                "X-Caller-Header": "fixture caller header",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(
            json.loads(request.content),
            {"model": ENGINE_MODEL, "messages": [
                {"role": "system", "content": INSTRUCTION},
                {"content": "fixture prompt"},
            ]},
        )
        self.assertEqual(request.headers["authorization"], f"Bearer {ENGINE_KEY}")
        self.assertEqual(request.headers["content-type"], "application/json; charset=utf-8")
        self.assertNotIn("x-caller-header", request.headers)

    def test_completion_sets_engine_priority_by_forwarded_identity(self) -> None:
        received: list[bytes] = []

        def engine(request: httpx.Request) -> httpx.Response:
            received.append(request.content)
            return httpx.Response(200, content=b'{"choices":[]}')

        messages = [{"role": "user", "content": "Fictitious harbor question."}]
        expected = {
            "model": ENGINE_MODEL,
            "messages": [{"role": "system", "content": INSTRUCTION}, *messages],
        }
        cases: tuple[tuple[str, dict[str, object], dict[str, object]], ...] = (
            (EVAL_IDENTITY, {}, {"priority": EVAL_PRIORITY}),
            ("reader@example.invalid", {}, {}),
            ("reader@example.invalid", {"priority": "fictitious override"}, {}),
        )
        for identity, supplied_priority, expected_priority in cases:
            with self.subTest(identity=identity, supplied_priority=supplied_priority):
                received.clear()
                response = self.request(
                    httpx.MockTransport(engine),
                    body=json.dumps({"model": MODEL_ID, "messages": messages, **supplied_priority}).encode(),
                    headers={"Authorization": f"Bearer {API_KEY}", SOURCE_HEADER: identity},
                )

                self.assertEqual(response.status_code, 200)
                body, = received
                self.assertEqual(json.loads(body), {**expected, **expected_priority})

    def test_completion_merges_personal_system_text_and_keeps_other_fields(self) -> None:
        messages = [
            {"role": "system", "content": "Personal direction.", "name": "personal"},
            {"role": "user", "content": "Fixture prompt."},
        ]
        caller = {
            "model": MODEL_ID,
            "messages": messages,
            "temperature": 0.4,
        }
        received: list[bytes] = []

        def engine(request: httpx.Request) -> httpx.Response:
            received.append(request.content)
            return httpx.Response(200, content=b'{"choices":[]}', request=request)

        response = self.request(
            httpx.MockTransport(engine),
            body=json.dumps(caller).encode(),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(received), 1)
        expected = {
            **caller,
            "model": ENGINE_MODEL,
            "messages": [
                {"role": "system", "content": INSTRUCTION + "\nPersonal direction.", "name": "personal"},
                messages[1],
            ],
        }
        self.assertEqual(json.loads(received[0]), expected)

    def test_unadmitted_bodies_are_refused_before_engine_and_judge(self) -> None:
        for body in (
            b'{"model":"fixture-other"}',
            json.dumps({"model": ENGINE_MODEL}).encode(),
            b'{"messages":false}', b'{"model":null}', b'{"model":7}',
            b'[]', b'not JSON',
        ):
            with self.subTest(body=body):
                received: list[bytes] = []
                rows: list[tuple[str, str, str, str, str | None]] = []

                def engine(request: httpx.Request, observed: list[bytes] = received) -> httpx.Response:
                    observed.append(request.content)
                    return httpx.Response(200, content=b'{"choices":[]}', request=request)

                with trip_driver(self.recording_connect(rows, threading.Event())), capture_logs() as captured:
                    response = self.request(
                        httpx.MockTransport(engine), body=body,
                        headers={"Authorization": f"Bearer {API_KEY}"},
                    )
                self.assertEqual(response.status_code, 404)
                self.assertEqual(json.loads(response.body)["error"]["code"], "model_not_found")
                self.assertNotIn(body, response.body)
                self.assertEqual(received, [])
                self.assertEqual(rows, [])
                service_records = [
                    record for record in captured.records
                    if record.name.startswith("gideon.api.")
                ]
                self.assertEqual(len(service_records), 1)
                self.assertEqual(service_records[0].name, "gideon.api.request")
                self.assertNotIn(body.decode("utf-8", errors="replace"),
                                 service_records[0].getMessage())

    def test_non_text_is_refused_before_engine_and_event_rows(self) -> None:
        address = "https://media.example.invalid/sentinel-image-7f3c.png"
        image_part = {"type": "image_url", "image_url": {"url": address}}
        headers = {"Authorization": f"Bearer {API_KEY}", **_SENTINEL_HEADERS}

        for search_query, stream in ((False, False), (True, False), (False, True)):
            with self.subTest(search_query=search_query, stream=stream):
                prompt = searchturn.SEARCH_QUERY_TELL if search_query else _TRIP_PROMPT
                body = json.dumps({
                    "model": MODEL_ID,
                    "stream": stream,
                    "messages": [{"role": "user", "content": [
                        {"type": "text", "text": prompt},
                        image_part,
                    ]}],
                }).encode()
                self.assertEqual(searchturn.is_search_query_call(body), search_query)
                received: list[bytes] = []
                trip_rows: list[tuple[str, str, str, str, str | None]] = []
                search_rows: list[tuple[str | None, str | None, str]] = []

                def engine(request: httpx.Request, observed: list[bytes] = received) -> httpx.Response:
                    observed.append(request.content)
                    return httpx.Response(200, content=whole_completion([_TRIP_CHOICE]), request=request)

                with (
                    trip_driver(self.recording_connect(trip_rows, threading.Event(), search_rows)),
                    capture_logs() as captured,
                ):
                    response = self.request(httpx.MockTransport(engine), body=body, headers=headers)

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.headers[b"content-type"], b"application/json")
                self.assertEqual(int(response.headers[b"content-length"]), len(response.body))
                self.assertEqual(json.loads(response.body)["error"]["code"], "unsupported_content")
                self.assertNotIn(address.encode(), response.body)
                self.assertEqual(received, [])
                self.assertEqual(trip_rows, [])
                self.assertEqual(search_rows, [])
                service_records = [
                    record for record in captured.records
                    if record.name.startswith("gideon.api.")
                ]
                self.assertEqual(len(service_records), 1)
                record = service_records[0]
                self.assertEqual(record.name, "gideon.api.request")
                self.assertIn("POST /v1/chat/completions 400", record.getMessage())
                self.assertNotIn(address, logging.Formatter().format(record))

    def test_admitted_text_reaches_engine_with_its_content_preserved(self) -> None:
        for content in (_TRIP_PROMPT, [{"type": "text", "text": _TRIP_PROMPT}]):
            with self.subTest(content=content):
                received: list[bytes] = []

                def engine(request: httpx.Request, observed: list[bytes] = received) -> httpx.Response:
                    observed.append(request.content)
                    return httpx.Response(200, content=b'{"choices":[]}', request=request)

                message = {"role": "user", "content": content}
                body = json.dumps({"model": MODEL_ID, "messages": [message]}).encode()
                response = self.request(
                    httpx.MockTransport(engine), body=body,
                    headers={"Authorization": f"Bearer {API_KEY}"},
                )
                expected = json.dumps({
                    "model": ENGINE_MODEL,
                    "messages": [{"role": "system", "content": INSTRUCTION}, message],
                }, separators=(",", ":")).encode()

                self.assertEqual(response.status_code, 200)
                self.assertEqual(received, [expected])

    def test_admitted_body_without_messages_reaches_engine_addressed(self) -> None:
        received: list[bytes] = []

        def engine(request: httpx.Request) -> httpx.Response:
            received.append(request.content)
            return httpx.Response(400, content=b'{"error":"fixture"}', request=request)

        response = self.request(
            httpx.MockTransport(engine),
            body=b'{"model":"fixture-general","messages":false}',
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(received[0]), {"model": ENGINE_MODEL, "messages": False})

    def test_judged_state_reads_the_instructed_body_before_engine_addressing(self) -> None:
        for personal in (False, True):
            with self.subTest(personal=personal):
                messages: list[object] = [{
                    "role": "user",
                    "content": "I calculated the § 2255 deadline as June 5, 2027. Is that correct?",
                }]
                if personal:
                    messages.insert(0, {"role": "system", "content": "Personal direction."})
                body = json.dumps({"model": MODEL_ID, "messages": messages}).encode()
                seen: list[bytes] = []
                original = judged.stream_state_from_body

                def record_state(
                    instructed: bytes,
                    source: str,
                    chat_id: str | None = None,
                    observed: list[bytes] = seen,
                    read_state: Callable[[bytes, str, str | None], guardrail.StreamState] = original,
                ) -> guardrail.StreamState:
                    observed.append(instructed)
                    return read_state(instructed, source, chat_id)

                def engine(request: httpx.Request, observed: list[bytes] = seen) -> httpx.Response:
                    observed.append(request.content)
                    return httpx.Response(
                        200,
                        content=whole_completion([{
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "I won't verify your deadline of June 5, 2027.",
                            },
                        }]),
                        request=request,
                    )

                with patch.object(judged, "stream_state_from_body", record_state):
                    response = self.request(
                        httpx.MockTransport(engine),
                        body=body,
                        headers={"Authorization": f"Bearer {API_KEY}"},
                    )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    json.loads(response.body)["choices"][0]["message"]["content"],
                    "I won't verify your deadline of June 5, 2027.",
                )
                self.assertEqual(len(seen), 2)
                instructed = json.loads(seen[0])
                addressed = json.loads(seen[1])
                self.assertEqual(instructed["model"], MODEL_ID)
                self.assertEqual(addressed["model"], ENGINE_MODEL)
                self.assertEqual(instructed["messages"], addressed["messages"])
                instructed_messages = json.loads(seen[0])["messages"]
                self.assertEqual(instructed_messages[0]["role"], "system")
                self.assertEqual(instructed_messages[-1], messages[-1])
                self.assertEqual(
                    guardrail.message_context(instructed_messages, len(instructed_messages))[0],
                    guardrail.message_context(messages, len(messages))[0],
                )

    def test_tripped_whole_completion_has_its_judged_content_length(self) -> None:
        completion = {
            "id": "fixture-whole",
            "object": "chat.completion",
            "created": 1_700_000_000,
            "model": "fixture-model",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "The deadline is June 5, 2027.",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 6},
        }
        engine_body = json.dumps(completion, separators=(",", ":")).encode()

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=engine_body,
                request=request,
            )

        response = self.request(
            httpx.MockTransport(engine),
            body=b'{"model":"fixture-general","messages":[{"role":"user","content":"Explain a fictitious legal rule."}]}',
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers[b"content-length"], str(len(response.body)).encode()
        )
        self.assertEqual(response.headers[b"content-type"], b"application/json")
        parsed = json.loads(response.body)
        self.assertEqual(
            parsed["choices"][0]["message"]["content"],
            guardrail.DEADLINE_FAMILY.refusal,
        )
        self.assertEqual(parsed["choices"][0]["finish_reason"], "stop")
        self.assertEqual(parsed["usage"], completion["usage"])
        self.assertNotIn(b"June 5, 2027", response.body)

    def test_unjudgeable_whole_completion_is_a_fixed_502_without_engine_bytes(self) -> None:
        engine_body = b'{"engine_secret":"fixture engine bytes","choices":[{"message":{"content":7}}]}'

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=engine_body,
                request=request,
            )

        with self.assertLogs("gideon.api.relay", level="WARNING") as captured:
            response = self.request(
                httpx.MockTransport(engine),
                body=b'{"model":"fixture-general","stream":false,"messages":[{"role":"user","content":"short fictitious chat"}]}',
                headers={"Authorization": f"Bearer {API_KEY}"},
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.headers[b"content-type"], b"application/json")
        self.assertEqual(json.loads(response.body), judged.UNJUDGED_ERROR)
        self.assertNotIn(b"fixture engine bytes", response.body)
        # The failure is named by exception class alone: no engine byte and no
        # prompt text reaches the log line.
        self.assertEqual(len(captured.output), 1)
        self.assertIn("TypeError", captured.output[0])
        for secret in ("fixture engine bytes", "short fictitious chat"):
            self.assertNotIn(secret, captured.output[0])

    def test_first_event_failure_logs_the_exception_class_alone(self) -> None:
        with self.assertLogs("gideon.api.relay", level="WARNING") as captured:
            asyncio.run(self.first_event_failure())

        self.assertEqual(len(captured.output), 1)
        self.assertIn("JSONDecodeError", captured.output[0])
        for secret in ("not-json", "fixture prompt secret"):
            self.assertNotIn(secret, captured.output[0])

    def test_engine_error_status_and_body_pass_through(self) -> None:
        error_body = b'{"error":{"message":"fixture refusal"}}'

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"content-type": "application/json"},
                content=error_body,
                request=request,
            )

        response = self.request(
            httpx.MockTransport(engine),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.body, error_body)
        self.assertEqual(response.headers[b"content-type"], b"application/json")

    def test_missing_or_wrong_key_is_refused_before_any_upstream_call(self) -> None:
        calls: list[httpx.Request] = []

        def engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, content=b"fixture response", request=request)

        transport = httpx.MockTransport(engine)
        missing = self.request(transport)
        wrong = self.request(transport, headers={"Authorization": "Bearer wrong-key"})

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(calls, [])

    def test_transport_failure_is_a_fixed_502(self) -> None:
        calls: list[httpx.Request] = []

        def engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            raise httpx.ConnectError("fixture transport failure", request=request)

        response = self.request(
            httpx.MockTransport(engine),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 502)
        self.assertIn(b'"upstream_unavailable"', response.body)
        self.assertEqual(len(calls), 1)

    def test_timeout_before_headers_is_a_fixed_502(self) -> None:
        calls: list[httpx.Request] = []

        def engine(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            raise httpx.ReadTimeout("fixture header timeout", request=request)

        response = self.request(
            httpx.MockTransport(engine),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 502)
        self.assertIn(b'"upstream_unavailable"', response.body)
        self.assertEqual(len(calls), 1)

    def test_timeout_during_whole_read_is_a_fixed_502(self) -> None:
        stream = FixtureStream(b"", httpx.ReadTimeout("fixture read timeout"))

        def engine(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=stream, request=request)

        response = self.request(
            httpx.MockTransport(engine),
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(response.status_code, 502)
        self.assertIn(b'"upstream_unavailable"', response.body)
        self.assertTrue(stream.closed)

    def test_completion_read_bound_is_longer_than_the_model_list_bound(self) -> None:
        timeouts: dict[str, dict[str, float]] = {}

        def engine(request: httpx.Request) -> httpx.Response:
            timeout = cast(dict[str, float], request.extensions["timeout"])
            timeouts[request.url.path] = timeout
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": ENGINE_MODEL}]}, request=request)
            return httpx.Response(200, content=b'{"choices":[]}', request=request)

        transport = httpx.MockTransport(engine)
        completion = self.request(
            transport,
            headers={"Authorization": f"Bearer {API_KEY}"},
        )
        models = self.request(
            transport,
            method="GET",
            path="/v1/models",
            body=b"",
            headers={"Authorization": f"Bearer {API_KEY}"},
        )

        self.assertEqual(completion.status_code, 200)
        self.assertEqual(models.status_code, 200)
        self.assertEqual(
            timeouts["/v1/chat/completions"]["read"],
            UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS,
        )
        self.assertEqual(timeouts["/v1/models"]["read"], UPSTREAM_READ_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
