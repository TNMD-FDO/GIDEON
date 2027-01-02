"""Verify the frontend session before looking up a cited passage or serving its text."""

import asyncio
import logging
import re
import time
from collections.abc import Callable
from functools import partial
from typing import Final, Literal

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import Receive, Scope, Send

from gideon.turn import caller, frontend, scope
from gideon.turn.generation import Connect
from gideon.turn.tier import Jurisdiction

from . import opinionpage, opinionread
from .relay import run_with_disconnect
from .settings import Settings

OPINION_PREFIX: Final = "/o/"
OPINION_ROUTE: Final = OPINION_PREFIX + "{rest:path}"
TEXT_SUFFIX: Final = "/text"
_ADDRESS: Final = re.compile(r"([0-9a-f]{64})(" + TEXT_SUFFIX + ")?")
_LOG = logging.getLogger(__name__)

type Admission = Literal["admitted", "sign_in", "unavailable", "not_permitted"]


def _session_cookie(request: Request) -> str | None:
    # A later cookie must never replace the first session presented by the browser.
    for line in request.headers.getlist("cookie"):
        for pair in line.split(";"):
            name, _, value = pair.lstrip().partition("=")
            if name.strip() == frontend.SESSION_COOKIE:
                return value
    return None


async def _admit(request: Request, clock: Callable[[], float]) -> Admission:
    token = _session_cookie(request)
    if token is None or not frontend.session_token_shaped(token):
        return "sign_in"
    deadline = asyncio.timeout(caller.ADMISSION_TIMEOUT_SECONDS)
    started = clock()
    try:
        async with deadline:
            _, reply = await frontend.read_session(request.app.state.turn_clients.frontend, token)
    except TimeoutError:
        return "unavailable"
    # A transport can swallow cancellation and return a late success.
    if deadline.expired() or clock() - started >= caller.ADMISSION_TIMEOUT_SECONDS or frontend.unavailable(reply):
        return "unavailable"
    if reply == 401:
        return "sign_in"
    return "admitted" if reply == 200 else "not_permitted"


class OpinionEndpoint:
    """Own every method and path below the prefix so refusals carry the page policy too."""

    def __init__(
        self, settings: Settings, *, connect: Connect | None = None, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._read = opinionread.read_opinion if connect is None else partial(opinionread.read_opinion, connect=connect)
        self._jurisdiction = Jurisdiction(
            settings.courts_scotus, settings.courts_circuit, settings.courts_districts, settings.courts_states,
        )
        try:
            self._court_file = scope.read_court_file(settings.courts_file)
        except scope.CourtFileError as exc:
            raise scope.CourtFileError(f"{settings.courts_file}: {exc}") from None

    async def _response(self, request: Request) -> Response:
        if request.method not in ("GET", "HEAD"):
            return Response(status_code=405, headers={"Allow": "GET, HEAD"})
        outcome = await _admit(request, self._clock)
        if outcome == "unavailable":
            return HTMLResponse(opinionpage.unavailable_page(), status_code=503)
        if outcome == "not_permitted":
            return HTMLResponse(opinionpage.not_permitted_page(), status_code=403)

        match = _ADDRESS.fullmatch(request.path_params["rest"])
        entry = OPINION_PREFIX + match[1] if match else "/"
        if outcome == "sign_in":
            return RedirectResponse(frontend.sign_in_address(entry), status_code=303)
        if match is None:
            return HTMLResponse(opinionpage.not_found_page(), status_code=404)
        if not match[2]:
            return RedirectResponse(f"{entry}{TEXT_SUFFIX}#passage", status_code=303)

        value = await self._read(
            self._settings.corpus_record, self._settings.cas_root, self._court_file, self._jurisdiction, match[1],
        )
        if value is None:
            return HTMLResponse(opinionpage.not_found_page(), status_code=404)
        return HTMLResponse(opinionpage.opinion_page(value.citation, value.text, value.start, value.end))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def work() -> None:
            try:
                response = await self._response(Request(scope, receive))
            except Exception as error:  # noqa: BLE001 - even unexpected failures can carry session or document text.
                _LOG.warning("%s", type(error).__name__)
                if isinstance(error, opinionread.OpinionReadFailure) and error.state in ("unavailable", "timeout"):
                    response = HTMLResponse(opinionpage.unavailable_page(), status_code=503)
                else:
                    response = HTMLResponse(opinionpage.not_shown_page(), status_code=500)
            response.headers.update(opinionpage.HEADERS)
            if scope["method"] == "HEAD":
                response.body = b""
            await response(scope, receive, send)

        await run_with_disconnect(work, receive)
