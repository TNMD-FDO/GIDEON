"""Stream uploads to the store and reply when their document is ready."""

import codecs
import json
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Final
from urllib.parse import unquote_to_bytes

import anyio
from psycopg import AsyncConnection
from starlette.requests import ClientDisconnect, Request
from starlette.responses import PlainTextResponse
from starlette.types import Message, Receive, Scope, Send

import gideon.host.cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse.allowlist import accepted_sentence
from gideon.turn.generation import Connect

from .relay import run_with_disconnect
from .settings import Settings

PROCESS_PATH: Final = "/process"
# E74 starting value: the time allowed for a file to become ready.
DEADLINE_SECONDS: Final = 30 * 60
# E75 starting value: the maximum number of original bytes read per upload,
# using the frontend's megabyte unit.
SIZE_LIMIT_BYTES: Final = 200 * 1024 * 1024
# E73 starting value: the parse service's page ceiling, named in the hook's reply.
# Restated here because the hook does not import the parse limits; a test holds the two equal.
PAGES: Final = 2_000
# exempt: one database state read per second while the request waits.
POLL_SECONDS: Final = 1.0

TOO_LARGE_TEXT: Final = f"This file is larger than GIDEON accepts ({SIZE_LIMIT_BYTES // (1024 * 1024)} MB)."
UNDECODABLE_TEXT: Final = "GIDEON could not read this file as text."
EMPTY_TEXT: Final = "This file holds no text."
PAGES_TEXT: Final = (
    f"This file has more pages than GIDEON reads in one file ({PAGES:,}). "
    "Split it into smaller files and upload them."
)
# A damaged PDF and a damaged zip share one reason, so the hook answers both with one text.
DAMAGED_TEXT: Final = (
    "This file is damaged, so GIDEON cannot read it. It may be an incomplete copy of the original."
)
SPLIT_TEXT: Final = (
    "This is one part of a zip archive that was split into parts. "
    "Join the parts with the program that made them, then upload the whole archive."
)
MEMBERS_TEXT: Final = "This zip archive holds more files than GIDEON reads from one archive."
BOUND_TEXT: Final = "This file is too large or too complex for GIDEON to read."
UNPARSEABLE_TEXT: Final = "GIDEON could not read this file."
TYPE_REFUSAL_TEXTS: Final = MappingProxyType({
    "media": (
        "This is an audio or video file, which GIDEON does not read. "
        "Its transcript can be uploaded instead, as a Word, text, or captions (.srt) file. "
        f"{accepted_sentence()}"
    ),
    "case-file": (
        "This is a phone extraction report, which GIDEON does not read in this release. "
        f"{accepted_sentence()}"
    ),
    "database": f"This is a database file, which GIDEON does not read. {accepted_sentence()}",
    "disk-image": f"This is a disk image, which GIDEON does not read. {accepted_sentence()}",
    "program": f"This is a program or a system file, which GIDEON does not read. {accepted_sentence()}",
    "unlisted": f"GIDEON does not read this type of file in this release. {accepted_sentence()}",
    "encrypted": f"This file is encrypted, so GIDEON cannot read it. {accepted_sentence()}",
    "zeros": (
        "This file holds only zero bytes, so there is nothing in it to read. "
        "It may be an incomplete copy of the original."
    ),
})
# The parse limits module is outside the API's declared sources, so the hook carries
# the same bound vocabulary here, held equal by test.
BOUND_REASONS: Final = frozenset({
    "memory", "cpu", "wall", "written", "scratch", "processes", "pages", "nesting", "members",
})
DEADLINE_TEXT: Final = (
    f"GIDEON did not finish reading this file in {DEADLINE_SECONDS // 60} minutes. Upload it again to retry."
)
INTERRUPTED_TEXT: Final = "GIDEON could not finish reading this file. Upload it again to retry."
ROOM_TEXT: Final = (
    "GIDEON has no room for more files right now. The files already in GIDEON can still be searched. "
    "Ask your CSA to free room."
)
UNAVAILABLE_TEXT: Final = "GIDEON could not store this file."

OPEN_SQL: Final = "SELECT * FROM public.upload_open(%s, %s)"
OPEN_FILE_SQL: Final = "SELECT * FROM public.upload_open_file(%s, %s, %s, %s)"
STATE_SQL: Final = "SELECT * FROM public.upload_state(%s)"
EXPIRE_SQL: Final = "SELECT * FROM public.upload_expire(%s)"
_LOG = logging.getLogger(__name__)
_HASH = re.compile(r"[0-9a-f]{64}")
_FILENAME_HEADER: Final = b"x-filename"
_FILE_ID = re.compile(rb"([0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})[_.]?")


# exempt: the pinned frontend's file name limit, shared with the owui_files check.
FILE_NAME_LIMIT: Final = 255
# UUID and separator, then up to four UTF-8 bytes per character, each percent-encoded.
_HEADER_LIMIT: Final = 37 + FILE_NAME_LIMIT * 4 * 3


def _file_id(headers: Iterable[tuple[bytes, bytes]]) -> tuple[str | None, str | None]:
    """Read the frontend UUID even when its optional name is unusable."""
    header = None
    for name, value in headers:
        if name.lower() == _FILENAME_HEADER:
            if header is not None:
                return None, None
            header = value
    if header is None or (match := _FILE_ID.fullmatch(header[:37])) is None:
        return None, None
    file_id = match[1].decode("ascii")
    if len(header) > _HEADER_LIMIT or header[36:37] != b"_":
        return file_id, None
    try:
        decoded = unquote_to_bytes(header[37:]).decode("utf-8")
    except UnicodeDecodeError:
        return file_id, None
    if any(unicodedata.category(char) == "Cc" for char in decoded):
        return file_id, None
    filename = unicodedata.normalize("NFC", decoded).strip()
    if not filename or len(filename) > FILE_NAME_LIMIT:
        return file_id, None
    return file_id, filename


class ProcessFailure(Exception):
    """A refusal carrying only a reason word."""


@dataclass(frozen=True, slots=True)
class _DocumentState:
    status: str
    reason: str | None
    canonical: str | None


def _document_state(status: object, reason: object, canonical: object) -> _DocumentState:
    if status in ("opened", "processing") and reason is None and canonical is None:
        return _DocumentState("processing", None, None)
    if status == "ready" and reason is None and isinstance(canonical, str) and _HASH.fullmatch(canonical):
        return _DocumentState("ready", None, canonical)
    if status == "failed" and isinstance(reason, str) and reason and canonical is None:
        return _DocumentState("failed", reason, None)
    raise ProcessFailure("record")


def _record_time(value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ProcessFailure("record")
    return value


async def _row(
    connection: AsyncConnection[tuple[object, ...]], statement: str, parameters: tuple[object, ...],
) -> tuple[object, ...]:
    async with connection.cursor() as cursor:
        await cursor.execute(statement, parameters)
        row = await cursor.fetchone()
    if row is None:
        raise ProcessFailure("record")
    return row


async def _state(
    connection: AsyncConnection[tuple[object, ...]], statement: str, doc_id: str,
) -> tuple[_DocumentState, datetime]:
    status, reason, canonical, checked_at = await _row(connection, statement, (doc_id,))
    if status == "opened":
        raise ProcessFailure("record")
    return _document_state(status, reason, canonical), _record_time(checked_at)


async def _store_body(request: Request, root: Path) -> str | Problem:
    disconnected = False
    async with aclosing(request.stream()) as body:
        async def next_piece() -> bytes | None:
            nonlocal disconnected
            try:
                return await anext(body, None)
            except ClientDisconnect:
                disconnected = True
                raise

        def pieces() -> Iterator[bytes]:
            while (piece := anyio.from_thread.run(next_piece)) is not None:
                yield piece

        stored = await anyio.to_thread.run_sync(
            partial(gideon.host.cas.put_stream, RealHost(), pieces(), SIZE_LIMIT_BYTES, root=root),
        )
    if disconnected:
        raise ClientDisconnect
    return stored


def _failed_response(reason: str | None) -> PlainTextResponse:
    if reason == "undecodable":
        return PlainTextResponse(UNDECODABLE_TEXT, status_code=422)
    if reason == "empty":
        return PlainTextResponse(EMPTY_TEXT, status_code=422)
    if reason is not None and reason in TYPE_REFUSAL_TEXTS:
        return PlainTextResponse(TYPE_REFUSAL_TEXTS[reason], status_code=422)
    if reason == "pages":
        return PlainTextResponse(PAGES_TEXT, status_code=422)
    if reason == "damaged":
        return PlainTextResponse(DAMAGED_TEXT, status_code=422)
    if reason == "split":
        return PlainTextResponse(SPLIT_TEXT, status_code=422)
    if reason == "members":
        return PlainTextResponse(MEMBERS_TEXT, status_code=422)
    if reason in BOUND_REASONS:
        return PlainTextResponse(BOUND_TEXT, status_code=422)
    if reason == "unparseable":
        return PlainTextResponse(UNPARSEABLE_TEXT, status_code=422)
    if reason == "deadline":
        return PlainTextResponse(DEADLINE_TEXT, status_code=504)
    if reason == "room":
        return PlainTextResponse(ROOM_TEXT, status_code=507)
    return PlainTextResponse(INTERRUPTED_TEXT, status_code=500)


async def _send_text(root: Path, name: str, send: Send) -> None:
    """Stream a JSON string, withholding its closing delimiter until verification."""

    pieces = gideon.host.cas.get_stream(RealHost(), name, root=root)
    decoder = codecs.getincrementaldecoder("utf-8")()
    started = False
    try:
        while True:
            piece = await anyio.to_thread.run_sync(next, pieces, None)
            if isinstance(piece, Problem):
                raise ProcessFailure("store")
            text = decoder.decode(piece or b"", final=piece is None)
            if text:
                encoded = json.dumps(text, ensure_ascii=False)[1:-1].encode("utf-8")
                if not started:
                    await send({"type": "http.response.start", "status": 200,
                                "headers": [(b"content-type", b"application/json")]})
                    started = True
                    encoded = b'{"page_content":"' + encoded
                await send({"type": "http.response.body", "body": encoded, "more_body": True})
            if piece is None:
                break
        if not started:
            raise ProcessFailure("empty")
        await send({"type": "http.response.body", "body": b'","metadata":{}}', "more_body": False})
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(pieces.close)


def _log_exception(error: BaseException) -> None:
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            _log_exception(child)
    else:
        _LOG.warning("%s", type(error).__name__)


class ProcessEndpoint:
    """The extraction hook's streamed store, guarded record, and response."""

    def __init__(
        self, settings: Settings, *, connect: Connect | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._settings = settings
        self._connect = AsyncConnection.connect if connect is None else connect
        self._sleep = anyio.sleep if sleep is None else sleep

    async def _document(self, sha256: str, file_id: str | None, filename: str | None) -> _DocumentState:
        record = self._settings.upload_record
        if record is None:
            raise ProcessFailure("settings")
        password = (await anyio.to_thread.run_sync(
            partial(record.password_file.read_text, encoding="utf-8"),
        )).strip()
        if not password:
            raise ProcessFailure("record")
        connection = await self._connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        try:
            if file_id is None:
                row = await _row(connection, OPEN_SQL, (sha256, DEADLINE_SECONDS))
            else:
                row = await _row(connection, OPEN_FILE_SQL, (sha256, DEADLINE_SECONDS, file_id, filename))
            doc_id, status, reason, canonical, deadline = row
            if not isinstance(doc_id, str) or _HASH.fullmatch(doc_id) is None:
                raise ProcessFailure("record")
            state = _document_state(status, reason, canonical)
            if state.status != "processing":
                return state
            joined_deadline = _record_time(deadline)
            while True:
                state, checked_at = await _state(connection, STATE_SQL, doc_id)
                if state.status != "processing":
                    return state
                remaining = (joined_deadline - checked_at).total_seconds()
                if remaining <= 0:
                    state, _ = await _state(connection, EXPIRE_SQL, doc_id)
                    if state.status == "processing":
                        # A newer attempt has a later deadline. This request's wait is over.
                        return _DocumentState("failed", "deadline", None)
                    return state
                await self._sleep(min(POLL_SECONDS, remaining))
        finally:
            with anyio.CancelScope(shield=True):
                await connection.close()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def capture(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            root = self._settings.upload_store_root
            if root is None:
                raise ProcessFailure("settings")
            file_id, filename = _file_id(scope.get("headers", ()))
            stored = await _store_body(Request(scope, receive), root)
            if isinstance(stored, gideon.host.cas.SizeLimitExceeded):
                await PlainTextResponse(TOO_LARGE_TEXT, status_code=413)(scope, receive, capture)
                return
            if isinstance(stored, Problem):
                raise ProcessFailure("store")

            async def work() -> None:
                state = await self._document(stored, file_id, filename)
                if state.canonical is not None:
                    await _send_text(root, state.canonical, capture)
                else:
                    await _failed_response(state.reason)(scope, receive, capture)

            await run_with_disconnect(work, receive)
        except ClientDisconnect:
            return
        except Exception as error:  # noqa: BLE001 - unexpected failures disclose the exception class alone.
            _log_exception(error)
            if started:
                # An incomplete JSON body must be a transport failure; no closing delimiter is sent.
                raise ProcessFailure("response") from None
            try:
                await PlainTextResponse(UNAVAILABLE_TEXT, status_code=503)(scope, receive, capture)
            except Exception as error:  # noqa: BLE001 - a failed refusal send must also be content-free.
                _log_exception(error)
                raise ProcessFailure("response") from None
