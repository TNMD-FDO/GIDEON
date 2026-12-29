"""The upstream serving engine client and the pool limits shared by the API's clients."""

import json
import logging
from copy import copy
from dataclasses import dataclass
from typing import Final

import httpx

from gideon import guardrail

from .contextwindow import is_window_refusal
from .priority import apply_priority
from .settings import Settings

_UPSTREAM_LOG = logging.getLogger("gideon.api.upstream")

# exempt: upstream connection bound from the HTTP stack research note and the plan.
UPSTREAM_CONNECT_TIMEOUT_SECONDS: Final[float] = 2.0
# exempt: upstream read bound kept below the frontend's ten-second model-list timeout.
UPSTREAM_READ_TIMEOUT_SECONDS: Final[float] = 5.0
# exempt: rendering a full window can occupy the tokenizer thread for several seconds.
UPSTREAM_COUNT_READ_TIMEOUT_SECONDS: Final[float] = 60.0
# exempt: completion read bound from the host's FRONTEND_TURN_TIMEOUT_SECONDS and the discovery ruling.
UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS: Final[float] = 600.0

# exempt: starting bound below the 5 s default of the pinned vLLM, Qdrant, and uvicorn. Re-read when any of those pins moves.
UPSTREAM_KEEPALIVE_EXPIRY_SECONDS: Final[float] = 2.0
# exempt: restate httpx's default caps because Limits otherwise leaves both uncapped.
UPSTREAM_LIMITS: Final = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=20,
    keepalive_expiry=UPSTREAM_KEEPALIVE_EXPIRY_SECONDS,
)


def _bounds(read: float) -> httpx.Timeout:
    """Bound one request: the shared connect, write, and pool, and its own read."""

    # The model list's bound is the positional default, so it is also httpx's
    # write and pool bound, as it was before the completion had a read bound.
    return httpx.Timeout(
        UPSTREAM_READ_TIMEOUT_SECONDS,
        connect=UPSTREAM_CONNECT_TIMEOUT_SECONDS,
        read=read,
    )


@dataclass(frozen=True, slots=True)
class UpstreamResponse:
    """The upstream status and body, without exposing transport diagnostics."""

    status_code: int
    content: bytes
    content_type: str | None


@dataclass(frozen=True, slots=True)
class TokenCount:
    """A measured prompt and window, a ceiling refusal, or an unavailable count."""

    count: int | None = None
    window: int | None = None
    over: bool = False


@dataclass(slots=True)
class _Window:
    """Source-bound copies share the last window learned from the engine."""

    value: int | None = None


class EngineClient:
    """Call the engine's OpenAI-compatible API under its ``/v1`` base URL."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        # A completion is silent until it is finished, so it keeps the client's
        # connect, write, and pool bounds and lengthens the read bound alone.
        self._completion_timeout = _bounds(UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS)
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {settings.engine_api_key}"},
            timeout=_bounds(UPSTREAM_READ_TIMEOUT_SECONDS),
            limits=UPSTREAM_LIMITS,
            transport=transport,
            trust_env=False,
        )
        self._engine_url = settings.engine_url
        self._window = _Window()
        self._source = guardrail.USER_SOURCE
        self._owns_client = True

    def with_source(self, source: str) -> "EngineClient":
        """Bind a caller's source while sharing the original client's connection pool."""

        bound = copy(self)
        bound._source = source
        bound._owns_client = False
        return bound

    @property
    def window(self) -> int | None:
        """Return the most recent measured window, initially unknown."""

        return self._window.value

    async def count(self, body: bytes) -> TokenCount:
        """Measure the addressed prompt and retain the window from a complete reply."""

        try:
            response = await self._client.post(
                f"{self._engine_url.removesuffix('/v1')}/tokenize",
                content=body,
                headers={"content-type": "application/json"},
                timeout=_bounds(UPSTREAM_COUNT_READ_TIMEOUT_SECONDS),
            )
        except httpx.RequestError as exc:
            _UPSTREAM_LOG.warning("upstream count failed: %s", type(exc).__name__)
            return TokenCount()

        if is_window_refusal(response.status_code, response.content):
            return TokenCount(over=True)
        if response.status_code == 200:
            try:
                reply = json.loads(response.content)
            except (ValueError, RecursionError) as exc:
                _UPSTREAM_LOG.warning("upstream count failed: %s", type(exc).__name__)
                return TokenCount()
            if isinstance(reply, dict):
                count = reply.get("count")
                window = reply.get("max_model_len")
                if type(count) is int and type(window) is int and count >= 0 and window > 0:
                    self._window.value = window
                    return TokenCount(count, window)
        _UPSTREAM_LOG.warning("upstream count failed: %s", response.status_code)
        return TokenCount()

    async def list_models(self) -> UpstreamResponse | None:
        """Return the engine response, or ``None`` for a transport failure."""

        try:
            response = await self._client.get(f"{self._engine_url}/models")
        except httpx.RequestError as exc:
            _UPSTREAM_LOG.warning("upstream model listing request failed: %s", type(exc).__name__)
            return None
        return UpstreamResponse(
            status_code=response.status_code,
            content=response.content,
            content_type=response.headers.get("content-type"),
        )

    async def completion(self, body: bytes, content_type: str | None) -> httpx.Response | None:
        """Open a completion response; the caller owns closing the returned response."""

        headers = {} if content_type is None else {"content-type": content_type}
        request = self._client.build_request(
            "POST",
            f"{self._engine_url}/chat/completions",
            content=apply_priority(body, self._source),
            headers=headers,
            timeout=self._completion_timeout,
        )
        try:
            return await self._client.send(request, stream=True)
        except httpx.RequestError as exc:
            _UPSTREAM_LOG.warning("upstream completion request failed: %s", type(exc).__name__)
            return None

    async def aclose(self) -> None:
        """Close the shared HTTP client if this instance owns it."""

        if self._owns_client:
            await self._client.aclose()
