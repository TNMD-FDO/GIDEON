"""The judged streamed and whole-response completion relay for the API service."""

import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

import anyio
import httpx
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from gideon import guardrail
from gideon.turn import notice

from . import contextwindow, judged, searchquery, searchturn, titlecall
from .errors import error_body
from .instruction import instruct_completion_body
from .model import (
    MODEL_NOT_FOUND_ERROR,
    MODEL_NOT_FOUND_STATUS,
    TEXT_ONLY_ERROR,
    TEXT_ONLY_STATUS,
    address_completion_body,
    admits_model,
    admits_text,
)
from .settings import Settings
from .sse import DONE_EVENT, EventReassembler, is_event_stream
from .upstream import EngineClient

_RELAY_LOG = logging.getLogger("gideon.api.relay")
UPSTREAM_ERROR = error_body(
    notice.FAILED_TURN,
    error_type="server_error",
    code="upstream_unavailable",
)
_UPSTREAM_ERROR_EVENT = (
    b"data: " + json.dumps(UPSTREAM_ERROR, separators=(",", ":")).encode("utf-8") + b"\n\n"
)
# Two newlines, not one: a failure that cut an event mid-line needs the line
# ended before the blank line that closes the event.
_EVENT_BREAK = b"\n\n"
_STREAM_END = b"data: " + DONE_EVENT.encode("utf-8") + _EVENT_BREAK


async def run_with_disconnect(work: Callable[[], Awaitable[None]], receive: Receive) -> bool:
    """Run *work* beside a receive watch and report whether the caller left."""

    disconnected = False

    async with anyio.create_task_group() as task_group:
        async def run_work() -> None:
            try:
                await work()
            finally:
                task_group.cancel_scope.cancel()

        async def watch_disconnect() -> None:
            nonlocal disconnected
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    disconnected = True
                    task_group.cancel_scope.cancel()
                    return

        task_group.start_soon(run_work)
        task_group.start_soon(watch_disconnect)

    return disconnected


@dataclass(frozen=True, slots=True)
class _Fit:
    """Keep request text out of diagnostics while carrying the fitted bytes."""

    body: bytes = field(repr=False)
    history_left: bool
    counted: bool
    end: Literal["send", "refused", "unavailable"]
    nearing: bool = False


class CompletionRelay:
    """Relay one judged completion response as a stream or after reading it in full.

    For whole completions, the first user message's opening identifies the
    search query and title tasks. The relay returns only checked queries
    and answers title errors with an empty object to keep the frontend from
    using the whole message as a search or title.

    Model admission and then text admission precede the search-query task
    call's row, instruction, fit, and judging. The fit decides whether to warn
    before earlier messages leave the window. The judged state reads the fitted
    body before its model is addressed to the engine, keeping the trip's branch
    on General's id while both see the same messages. After addressing, the
    engine client sets the request's priority from the caller's identity.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def _fit(self, instructed: bytes, engine: EngineClient, *, force_count: bool = False) -> _Fit:
        """Check the instructed request against the served window before judging."""

        # The byte gate comes first, so an ordinary request is never parsed here.
        if not force_count and contextwindow.fits_uncounted(instructed, engine.window):
            return _Fit(instructed, history_left=False, counted=False, end="send")
        if not contextwindow.has_messages(instructed):
            # The engine's own validation answers a body that is not a chat; a
            # second pass reads as counted so the window refusal is not retried.
            return _Fit(instructed, history_left=False, counted=force_count, end="send")

        candidate = instructed
        history_left = False
        estimated = False
        for attempt in range(1, contextwindow.MAX_COUNTS + 1):
            measured = await engine.count(contextwindow.count_body(candidate, self._settings.engine_model))
            if not measured.over:
                if measured.count is None or measured.window is None:
                    if attempt == 1 and not force_count and contextwindow.fits_budget(instructed, engine.window):
                        return _Fit(instructed, history_left=False, counted=False, end="send")
                    return _Fit(candidate, history_left, counted=True, end="unavailable")
                limit = contextwindow.budget(measured.window)
                if measured.count <= limit:
                    if history_left:
                        _RELAY_LOG.warning(contextwindow.HISTORY_LEFT_LOG_TEXT)
                    elif measured.count > contextwindow.warn_threshold(limit):
                        _RELAY_LOG.warning(contextwindow.NEARING_LOG_TEXT)
                        return _Fit(candidate, history_left=False, counted=True, end="send", nearing=True)
                    return _Fit(candidate, history_left, counted=True, end="send")

            if attempt == contextwindow.MAX_COUNTS:
                break
            if attempt == contextwindow.MAX_COUNTS - 1:
                cut = contextwindow.drop_all(candidate)
            elif measured.over:
                cut = contextwindow.halved(candidate)
            elif not estimated:
                assert measured.count is not None
                cut = contextwindow.first_cut(candidate, measured.count, limit)
                estimated = True
            else:
                cut = contextwindow.next_cut(candidate)
            if not cut.history_left:
                break
            candidate = cut.body
            history_left = True
        return _Fit(candidate, history_left, counted=True, end="refused")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        try:
            body = await request.body()
        except ClientDisconnect:
            # No response started, so the log's status stays absent.
            return
        content_type = request.headers.get("content-type")

        async def work() -> None:
            if not admits_model(body, self._settings.model_id):
                await JSONResponse(
                    MODEL_NOT_FOUND_ERROR, status_code=MODEL_NOT_FOUND_STATUS
                )(scope, receive, send)
                return
            if not admits_text(body):
                await JSONResponse(TEXT_ONLY_ERROR, status_code=TEXT_ONLY_STATUS)(
                    scope, receive, send
                )
                return
            source = judged.source_for_header(
                request.headers.getlist(self._settings.source_header), self._settings.eval_identity
            )
            chat_id = judged.id_for_header(request.headers.getlist(self._settings.chat_header))
            user_id = judged.id_for_header(request.headers.getlist(self._settings.user_header))
            if searchturn.is_search_query_call(body):
                searchturn.record_search_turn(user_id, chat_id, source)
            task_text = searchquery.whole_call_text(body)
            query_call = searchquery.is_query_text(task_text)
            title_call = titlecall.is_title_text(task_text)

            async def told_answer() -> bool:
                # A task call the service cannot serve gets an empty result, never an error.
                if query_call:
                    await self._answer_queries([], None, scope, receive, send)
                    return True
                if title_call:
                    await self._answer_title(scope, receive, send)
                    return True
                return False

            async def refuse() -> None:
                if not query_call:
                    # A query call is never refused, so only other bodies log the refusal.
                    _RELAY_LOG.warning(contextwindow.REFUSED_LOG_TEXT)
                if not await told_answer():
                    await JSONResponse(contextwindow.REFUSAL_ERROR, status_code=contextwindow.REFUSAL_STATUS)(
                        scope, receive, send
                    )

            query_message = searchquery.framed_message(body) if query_call else None
            if query_call and query_message is None:
                await self._answer_queries([], None, scope, receive, send)
                return
            instructed = instruct_completion_body(body, self._settings.instruction)
            engine = request.app.state.engine.with_source(source)
            force_count = False
            while True:
                fit = await self._fit(instructed, engine, force_count=force_count)
                if fit.end == "refused":
                    await refuse()
                    return
                if fit.end == "unavailable":
                    if not await told_answer():
                        await JSONResponse(UPSTREAM_ERROR, status_code=502)(scope, receive, send)
                    return
                state = judged.stream_state_from_body(fit.body, source, chat_id)
                addressed = address_completion_body(fit.body, self._settings.engine_model)
                upstream = await engine.completion(addressed, content_type)
                if upstream is None:
                    if not await told_answer():
                        await JSONResponse(UPSTREAM_ERROR, status_code=502)(scope, receive, send)
                    return

                try:
                    upstream_type = upstream.headers.get("content-type")
                    if query_call and upstream.status_code == 200 and is_event_stream(upstream_type):
                        # A stream supplies no whole query list. Error bodies may permit a window retry.
                        await self._answer_queries([], None, scope, receive, send)
                        return
                    if upstream.status_code == 200 and is_event_stream(upstream_type):
                        await self._stream(
                            upstream, upstream_type, state, send, history_left=fit.history_left, nearing=fit.nearing
                        )
                        return
                    try:
                        content = await upstream.aread()
                    except httpx.HTTPError as exc:
                        _RELAY_LOG.warning(
                            "upstream completion failed: %s", type(exc).__name__
                        )
                        if not await told_answer():
                            await JSONResponse(UPSTREAM_ERROR, status_code=502)(scope, receive, send)
                        return
                    if upstream.status_code == 200:
                        judged_content, failure = judged.judge_completion(
                            content, state, history_left=fit.history_left, nearing=fit.nearing
                        )
                        if failure is not None or judged_content is None:
                            _RELAY_LOG.warning("completion unjudged: %s", failure)
                            if not await told_answer():
                                await JSONResponse(
                                    judged.UNJUDGED_ERROR, status_code=502
                                )(scope, receive, send)
                            return
                        if query_message is not None:
                            kept = []
                            if state.trip is None:
                                kept = searchquery.kept_queries(
                                    searchquery.completion_text(judged_content), query_message
                                )
                            await self._answer_queries(kept, judged_content, scope, receive, send)
                            return
                        content = judged_content
                    elif contextwindow.is_window_refusal(upstream.status_code, content):
                        if fit.counted:
                            await refuse()
                            return
                        # A stale or unknown window permits one retry with an exact count.
                        force_count = True
                        continue
                    elif await told_answer():
                        return
                    headers = {} if upstream_type is None else {"content-type": upstream_type}
                    await Response(
                        content=content,
                        status_code=upstream.status_code,
                        headers=headers,
                    )(scope, receive, send)
                    return
                finally:
                    await self._close_upstream(upstream)

        if await run_with_disconnect(work, receive):
            # The work was cancelled where it stood; nothing further is sent.
            return

    async def _answer_title(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Send an empty title object so the frontend shortens the message for display."""

        body = titlecall.answer_body(self._settings.model_id, int(time.time()))
        await Response(content=body, media_type="application/json")(scope, receive, send)

    async def _answer_queries(
        self,
        kept: Sequence[str],
        judged: bytes | None,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Send a checked list as a successful completion so an empty result ends the search."""

        body = searchquery.answer_body(kept, judged, self._settings.model_id, int(time.time()))
        await Response(content=body, media_type="application/json")(scope, receive, send)

    async def _stream(
        self,
        upstream: httpx.Response,
        content_type: str | None,
        state: guardrail.StreamState,
        send: Send,
        *,
        history_left: bool,
        nearing: bool,
    ) -> None:
        """Judge and send an event-stream response one event at a time."""

        headers = [] if content_type is None else [(b"content-type", content_type.encode("latin-1"))]
        await send(
            {
                "type": "http.response.start",
                "status": upstream.status_code,
                "headers": headers,
            }
        )
        reassembler = EventReassembler()
        mechanics = judged.StreamMechanics(state, history_left=history_left, nearing=nearing)
        try:
            async for chunk in upstream.aiter_raw():
                # The reassembler's overrun and any failure of the mechanics
                # enter the error doctrine at one place, so nothing the relay
                # cannot read is ever relayed.
                try:
                    events = reassembler.feed(chunk)
                    for event in events:
                        payloads, tripped = mechanics.process(event)
                        if tripped:
                            await self._close_upstream(upstream)
                            await self._send_payloads(payloads, send)
                            await self._send_final_body(send)
                            self._log_mechanics_failure(mechanics)
                            return
                        await self._send_payloads(payloads, send)
                except Exception as exc:  # noqa: BLE001 - SSEEventTooLargeError among them.
                    await self._fail_closed(upstream, mechanics, send, exc)
                    return
            # A clean end of body the stream never announced: the held tail is
            # settled before the body ends, and a truncated last event is the
            # error path.
            try:
                if reassembler.has_pending_bytes():
                    raise ValueError("incomplete SSE event")
                payloads, tripped = mechanics.finish()
            except Exception as exc:  # noqa: BLE001 - the mechanics fail closed.
                await self._fail_closed(upstream, mechanics, send, exc)
                return
            if tripped:
                await self._close_upstream(upstream)
            await self._send_payloads(payloads, send)
            self._log_mechanics_failure(mechanics)
        except httpx.HTTPError as exc:
            # The tail rides out before the error events, so a failure never
            # overtakes text the window still holds.
            try:
                payloads, tripped = mechanics.finish()
            except Exception as mechanics_exc:  # noqa: BLE001 - the mechanics fail closed.
                await self._fail_closed(upstream, mechanics, send, mechanics_exc)
                return
            if tripped:
                # The tail tripped, so the error events are not sent — but the
                # transport failure that ended the stream is still logged.
                await self._close_upstream(upstream)
                await self._send_payloads(payloads, send)
                await self._send_final_body(send)
                _RELAY_LOG.warning("upstream completion failed: %s", type(exc).__name__)
                self._log_mechanics_failure(mechanics)
                return
            await self._send_payloads(payloads, send)
            await send({"type": "http.response.body", "body": _EVENT_BREAK, "more_body": True})
            await send(
                {
                    "type": "http.response.body",
                    "body": _UPSTREAM_ERROR_EVENT,
                    "more_body": True,
                }
            )
            await send({"type": "http.response.body", "body": _STREAM_END, "more_body": True})
            _RELAY_LOG.warning("upstream completion failed: %s", type(exc).__name__)
        await self._send_final_body(send)

    @staticmethod
    def _log_mechanics_failure(mechanics: judged.StreamMechanics) -> None:
        """Name a failure the mechanics caught themselves, by class alone."""

        if mechanics.failure is not None:
            _RELAY_LOG.warning("judged stream failed: %s", mechanics.failure)

    async def _close_upstream(self, upstream: httpx.Response) -> None:
        """Close an upstream response without allowing cancellation to interrupt it."""

        with anyio.CancelScope(shield=True):
            await upstream.aclose()

    async def _send_payloads(
        self,
        payloads: list[dict[str, object] | str],
        send: Send,
    ) -> None:
        """Send each judged payload as one event-stream body message."""

        for payload in payloads:
            if payload == DONE_EVENT:
                body = _STREAM_END
            else:
                if not isinstance(payload, Mapping):
                    raise TypeError("judged stream payload is not a mapping")
                body = (
                    b"data: "
                    + json.dumps(payload, separators=(",", ":")).encode("utf-8")
                    + _EVENT_BREAK
                )
            await send({"type": "http.response.body", "body": body, "more_body": True})

    async def _send_final_body(self, send: Send) -> None:
        """Close the response body after all judged stream payloads are sent."""

        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _fail_closed(
        self,
        upstream: httpx.Response,
        mechanics: judged.StreamMechanics,
        send: Send,
        error: Exception,
    ) -> None:
        """End a stream the relay could not read as a trip ends it.

        The upstream is closed before anything is sent, as on a judged trip,
        and the failure is named by its exception class alone.
        """

        payloads, _tripped = mechanics.fail_closed()
        await self._close_upstream(upstream)
        await self._send_payloads(payloads, send)
        await self._send_final_body(send)
        _RELAY_LOG.warning("judged stream failed: %s", type(error).__name__)
