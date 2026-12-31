"""The pure ASGI bearer-key middleware for the service routes."""

import json
import secrets
from collections.abc import Iterable, Mapping, Set

from starlette.types import ASGIApp, Receive, Scope, Send

from .errors import error_body

_UNAUTHORIZED_BODY = json.dumps(
    error_body(
        "Incorrect API key provided.",
        error_type="invalid_request_error",
        code="invalid_api_key",
    ),
    separators=(",", ":"),
).encode("utf-8")


class BearerAuthMiddleware:
    """Require a bearer key except on open paths and routes that verify the frontend session."""

    def __init__(
        self, app: ASGIApp, key: str, open_paths: Set[str], path_keys: Mapping[str, str],
        session_prefixes: Set[str],
    ) -> None:
        self.app = app
        # The header arrives as bytes and is compared as bytes: a non-ASCII
        # token would make a string comparison raise rather than refuse.
        self.key = key.encode("utf-8")
        self.path_keys = {path: value.encode("utf-8") for path, value in path_keys.items()}
        self.open_paths = open_paths
        if any(not prefix.endswith("/") for prefix in session_prefixes):
            raise ValueError("Session prefixes must end in a slash.")
        self.session_prefixes = tuple(session_prefixes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path in self.open_paths or path.startswith(self.session_prefixes):
            await self.app(scope, receive, send)
            return
        presented = self._authorization_value(scope.get("headers", ()))
        expected = self.path_keys.get(path, self.key)
        if presented is None or not secrets.compare_digest(presented, expected):
            await self._refuse(send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _authorization_value(headers: Iterable[tuple[bytes, bytes]]) -> bytes | None:
        for name, value in headers:
            if name.lower() != b"authorization":
                continue
            scheme, separator, token = value.partition(b" ")
            if separator != b" " or scheme.lower() != b"bearer" or not token:
                return None
            return token
        return None

    @staticmethod
    async def _refuse(send: Send) -> None:
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode("ascii")),
            (b"www-authenticate", b"Bearer"),
        ]
        await send({"type": "http.response.start", "status": 401, "headers": headers})
        await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})
