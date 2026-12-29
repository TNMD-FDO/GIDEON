"""The stdlib Open WebUI client and its idempotent bootstrap.

The frontend is reached over the network, so this module deliberately does
not use the host-I/O seam for HTTP.  Secret files and the manifest still go
through :class:`gideon.host.sysio.Host`; credentials never appear in command
arguments, diagnostics, or object representations.  Apply, users reconcile,
and the turn harness are its callers; slice 2's eval command will use the same
streaming path.  Every failure is an ``OwuiError``; the client's own bound
expiring on a request's send or read, or on a stream's deadline, is its
subclass ``OwuiTimeout``, while a connection that cannot be set up, a connect
timeout included, is the plain class.
"""

import contextlib
import http.client
import json
import os
import socket
import ssl
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Final, cast
from urllib.parse import quote, urlsplit

import yaml  # type: ignore[import-untyped]

from gideon.host import stack
from gideon.host.announcements import ID_PATTERN, Announcement
from gideon.host.ingress import SniHTTPSConnection
from gideon.host.render.owui import (
    BANNER_TIMESTAMP,
    BANNERS_ROUTE,
    BREAK_GLASS,
    EVAL_IDENTITY,
    EVAL_PASSWORD_SECRET,
    GENERAL_MODEL_ID,
    LEGAL_PIPE_ID,
    model_read_grant,
)
from gideon.host.secrets import SecretReadResult, read_secret, secret_path, write_secret
from gideon.host.sysio import Host, PathLike

_DEFAULT_TIMEOUT: Final[float] = 15.0
_READY_SLEEP_SECONDS: Final[float] = 5.0
# exempt: operational starting bounds on a converge's wait, no product figure.
_LIVE_MODELS_DEADLINE_SECONDS: Final[float] = 60.0
# Keep the spacing above the frontend's one-second discovery cache.
_LIVE_MODELS_SLEEP_SECONDS: Final[float] = 2.0
_RETRY_FIX: Final[str] = "Check Open WebUI availability, then retry."
_VALID_ROLES: Final[frozenset[str]] = frozenset({"admin", "user", "pending"})
_FUNCTIONS_PATH: Final[str] = "/api/v1/functions/"
# The bare /api/v1/models/ path is served by the single-page app; the JSON
# listing is /list, paginated like knowledge. General's baseless record is
# listed by /base, unpaged and admin-only; the removal report and read-back
# therefore need both endpoints.
_MODELS_PATH: Final[str] = "/api/v1/models/list"
_BASE_MODELS_PATH: Final[str] = "/api/v1/models/base"
# The live listing every signed-in caller sees.  The frontend's chat route reads
# a per-worker model cache that only this listing refreshes — a browser hits it
# on every page load, an API-path caller never — so a record the sync pushed is
# live for every path only after one read of it; before that read, an API-path
# managed turn still sees the stale record.
_LIVE_MODELS_PATH: Final[str] = "/api/models"
_EVAL_API_KEY_SECRET: Final[str] = "gideon_eval_api_key"
_KNOWLEDGE_PATH: Final[str] = "/api/v1/knowledge/"
_SESSION_USER_PATH: Final = "/api/v1/auths/"
# The frontend's access-prohibited detail for a verified user with no read access,
# read at the pinned tag; a pending account answers the same, so the session read decides.
_ACCESS_PROHIBITED: Final = (
    "You do not have permission to access this resource. Please contact your administrator for assistance."
)
_MANIFEST_FIX: Final[str] = "Correct /etc/gideon/rendered/open-webui/manifest.yaml, then retry."


class OwuiError(Exception):
    """A safe, fix-bearing Open WebUI failure."""

    def __init__(self, problem: str, fix: str = _RETRY_FIX) -> None:
        super().__init__(problem)
        self.problem = problem
        self.fix = fix


class OwuiTimeout(OwuiError):
    """The client's request or stream bound expired."""


class _RequestNotSent(OwuiError):
    """Preparing the request or establishing its connection failed before sending it."""


class BannerReadbackMismatch(OwuiError):
    """The stored banner list differs from the list just posted."""


@dataclass(frozen=True, slots=True)
class Response:
    """An HTTP response; the body is excluded from ``repr`` because it can contain a token."""

    status: int
    body: object | None = field(default=None, repr=False)
    media_type: str = field(default="", repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class User:
    """The user fields needed by desired-state reconciliation."""

    id: str
    email: str
    name: str
    role: str


@dataclass(frozen=True, slots=True)
class Group:
    """The group fields exposed by the Open WebUI group API."""

    id: str
    name: str
    permissions: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class Knowledge:
    """A knowledge base and its owner."""

    id: str
    name: str
    user_id: str


class Client:
    """A small JSON client for the Open WebUI API."""

    def __init__(
        self,
        base_url: str,
        *,
        ca_path: PathLike | None = None,
        server_hostname: str | None = None,
        api_key: str | None = None,
        token: str | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        try:
            parsed = urlsplit(base_url)
            port = parsed.port
        except ValueError as exc:
            raise OwuiError(
                "Open WebUI base URL is invalid.",
                "Correct the Open WebUI URL, then retry.",
            ) from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise OwuiError(
                "Open WebUI base URL is invalid.",
                "Use an http:// or https:// Open WebUI URL, then retry.",
            )
        if parsed.username is not None or parsed.password is not None:
            raise OwuiError(
                "Open WebUI base URL must not contain credentials.",
                "Remove credentials from the Open WebUI URL, then retry.",
            )
        if parsed.query or parsed.fragment:
            raise OwuiError(
                "Open WebUI base URL must not contain a query or fragment.",
                "Use only the Open WebUI origin, then retry.",
            )
        if timeout <= 0:
            raise OwuiError(
                "Open WebUI timeout must be positive.",
                "Set a positive Open WebUI timeout, then retry.",
            )

        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = port or (443 if parsed.scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._timeout = timeout
        self._api_key = api_key
        self._token = token
        self._context: ssl.SSLContext | None = None
        # Caddy routes by the HTTP Host header as well as by SNI; the ingress
        # is dialled on loopback, so both must carry the site hostname.
        self._server_hostname: str | None = server_hostname
        if self._scheme == "https":
            try:
                self._context = ssl.create_default_context(
                    cafile=os.fspath(ca_path) if ca_path is not None else None
                )
            except OSError as exc:
                raise OwuiError(
                    "Open WebUI CA file is unreadable.",
                    "Correct the Open WebUI CA file, then retry.",
                ) from exc
            self._server_hostname = server_hostname or self._host

    def _target_path(self, path: str) -> str:
        if not path.startswith("/") or "\r" in path or "\n" in path:
            raise OwuiError(
                "Open WebUI request path is invalid.",
                "Correct the requested endpoint, then retry.",
            )
        return f"{self._base_path}{path}" or "/"

    def _connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            if self._context is None or self._server_hostname is None:
                raise OwuiError(
                    "Open WebUI HTTPS is not configured.",
                    "Correct the Open WebUI TLS settings, then retry.",
                )
            return SniHTTPSConnection(
                self._host,
                self._port,
                context=self._context,
                server_hostname=self._server_hostname,
                timeout=self._timeout,
            )
        return http.client.HTTPConnection(
            self._host, self._port, timeout=self._timeout
        )

    def _prepare(
        self, path: str, body: object | None, accept: str
    ) -> tuple[bytes | None, dict[str, str], str]:
        """One request's parts: the JSON body, the headers (Host, the credential), the target."""

        try:
            encoded = None if body is None else json.dumps(body).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise OwuiError(
                f"Open WebUI request body for {path} is not valid JSON.",
                "Correct the Open WebUI request data, then retry.",
            ) from exc
        headers = {"Accept": accept, "Content-Type": "application/json"}
        if self._server_hostname is not None:
            headers["Host"] = self._server_hostname
        credential = self._api_key if self._api_key is not None else self._token
        if credential is not None:
            headers["Authorization"] = f"Bearer {credential}"
        return encoded, headers, self._target_path(path)

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        """Send one JSON request and return its status without raising for HTTP errors."""

        connection: http.client.HTTPConnection | None = None
        try:
            encoded, headers, target = self._prepare(path, body, "application/json")
            connection = self._connection()
            connection.connect()
        except OwuiError as exc:
            raise _RequestNotSent(exc.problem, exc.fix) from exc
        except OSError as exc:
            if connection is not None:
                with contextlib.suppress(OSError):
                    connection.close()
            raise _RequestNotSent(
                f"Open WebUI request failed for {path}.",
                _RETRY_FIX,
            ) from exc
        try:
            connection.request(method, target, body=encoded, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
            media_type = (response.getheader("Content-Type") or "").partition(";")[0].strip().casefold()
        except TimeoutError as exc:
            raise OwuiTimeout(
                f"Open WebUI request for {path} timed out after {self._timeout:g} seconds.",
                _RETRY_FIX,
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise OwuiError(
                f"Open WebUI request failed for {path}.",
                _RETRY_FIX,
            ) from exc
        finally:
            with contextlib.suppress(OSError):
                connection.close()

        if not raw:
            return Response(status)
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OwuiError(
                f"Open WebUI returned invalid JSON for {path}.",
                _RETRY_FIX,
            ) from exc
        return Response(status, decoded, media_type)

    def stream(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        deadline: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> Iterator[str]:
        """Yield each SSE ``data:`` payload until ``[DONE]``, which is required.

        A body that ends first, a non-event-stream content type, or a failed
        read is a refusal, so a partial stream is never taken for a whole one.
        *deadline* (a monotonic instant) bounds every read: the time remaining,
        never above the client's timeout, is the socket timeout for that read.
        The connection is closed when iteration ends, early or not.
        """

        encoded, headers, target = self._prepare(path, body, "text/event-stream")
        connection: http.client.HTTPConnection | None = None
        try:
            try:
                connection = self._connection()
                connection.connect()
            except OwuiError:
                raise
            except OSError as exc:
                raise OwuiError(
                    f"Open WebUI request failed for {path}.",
                    _RETRY_FIX,
                ) from exc

            try:
                connection.request(method, target, body=encoded, headers=headers)
                self._arm_deadline(connection.sock, deadline, monotonic)
                response = connection.getresponse()
                if response.status < 200 or response.status >= 300:
                    self._arm_deadline(_response_socket(response, connection), deadline, monotonic)
                    response.read()
                    raise OwuiError(
                        f"Open WebUI {path} returned HTTP {response.status}.",
                        _RETRY_FIX,
                    )
                content_type = response.getheader("Content-Type") or ""
                media_type = content_type.partition(";")[0].strip().casefold()
                if media_type != "text/event-stream":
                    raise OwuiError(
                        f"Open WebUI stream for {path} returned an invalid content type.",
                        _RETRY_FIX,
                    )
                while True:
                    self._arm_deadline(_response_socket(response, connection), deadline, monotonic)
                    line = response.readline()
                    if not line:
                        raise OwuiError(
                            f"Open WebUI stream for {path} ended before [DONE].",
                            _RETRY_FIX,
                        )
                    try:
                        text = line.decode("utf-8").rstrip("\r\n")
                    except UnicodeDecodeError as exc:
                        raise OwuiError(
                            f"Open WebUI stream for {path} could not be decoded.",
                            _RETRY_FIX,
                        ) from exc
                    if not text or text.startswith(":") or not text.startswith("data:"):
                        continue
                    payload = text.removeprefix("data:").removeprefix(" ")
                    if payload == "[DONE]":
                        return
                    yield payload
            except OwuiError:
                raise
            except TimeoutError as exc:
                raise OwuiTimeout(
                    f"Open WebUI stream for {path} timed out.",
                    _RETRY_FIX,
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                raise OwuiError(
                    f"Open WebUI stream request failed for {path}.",
                    _RETRY_FIX,
                ) from exc
        finally:
            if connection is not None:
                with contextlib.suppress(OSError):
                    connection.close()

    def _arm_deadline(
        self, sock: socket.socket | None, deadline: float | None, monotonic: Callable[[], float]
    ) -> None:
        """Bound the next read by *deadline*: the time remaining, never above the client's timeout."""

        if deadline is None:
            return
        remaining = min(self._timeout, deadline - monotonic())
        if remaining <= 0:
            raise OwuiTimeout("Open WebUI stream timed out.", _RETRY_FIX)
        if sock is None:
            raise OwuiError("Open WebUI stream socket is unavailable.", _RETRY_FIX)
        sock.settimeout(remaining)

    def _checked(self, method: str, path: str, body: object | None = None) -> object | None:
        response = self.request(method, path, body)
        return _require_success(response, path)

    def ready(self) -> bool:
        """Return the frontend readiness flag."""

        body = _as_mapping(self._checked("GET", "/ready"), "/ready")
        status = body.get("status")
        if not isinstance(status, bool):
            raise _invalid_response("/ready")
        return status

    def signin(self, email: str, password: str) -> str:
        """Sign in and return the session token without retaining the password."""

        body = _as_mapping(
            self._checked(
                "POST", "/api/v1/auths/signin", {"email": email, "password": password}
            ),
            "/api/v1/auths/signin",
        )
        token = _required_text(body, "token", "/api/v1/auths/signin")
        return token

    def signin_ldap(self, account: str, password: str) -> str:
        """Sign in with the directory account and return its session token."""

        path = "/api/v1/auths/ldap"
        body = _as_mapping(
            self._checked("POST", path, {"user": account, "password": password}), path
        )
        token = _required_text(body, "token", path)
        if not token:
            raise _invalid_response(path)
        return token

    def mint_api_key(self) -> str:
        """Mint an API key using the session credential on this client."""

        if self._api_key is None and self._token is None:
            raise OwuiError(
                "Open WebUI API-key minting requires a session.",
                "Sign in to Open WebUI, then retry.",
            )
        body = _as_mapping(
            self._checked("POST", "/api/v1/auths/api_key"),
            "/api/v1/auths/api_key",
        )
        return _required_text(body, "api_key", "/api/v1/auths/api_key")

    def users_all(self) -> tuple[User, ...]:
        path = "/api/v1/users/all"

        def reading() -> Iterator[tuple[object, list[User]]]:
            body = _as_mapping(self._checked("GET", path), path)
            values = _as_list(body.get("users"), path)
            yield body.get("total"), [_user(value, path) for value in values]

        return _whole_listing(path, reading)

    def update_role(self, user_id: str, role: str) -> User:
        _validate_role(role)
        path = f"/api/v1/users/{user_id}/update"
        return _user(
            _as_mapping(self._checked("POST", path, {"role": role}), path), path
        )

    def add_user(self, name: str, email: str, password: str, role: str) -> User:
        _validate_role(role)
        path = "/api/v1/auths/add"
        return _user(
            _as_mapping(
                self._checked(
                    "POST",
                    path,
                    {"name": name, "email": email, "password": password, "role": role},
                ),
                path,
            ),
            path,
        )

    def groups(self) -> tuple[Group, ...]:
        path = "/api/v1/groups/"
        values = _as_list(self._checked("GET", path), path)
        return tuple(_group(value, path) for value in values)

    def group_members(self, group_id: str) -> tuple[str, ...]:
        path = f"/api/v1/groups/id/{group_id}/users"
        values = _as_list(self._checked("POST", path), path)
        member_ids: list[str] = []
        for value in values:
            member = _as_mapping(value, path)
            member_ids.append(_required_text(member, "id", path))
        return tuple(member_ids)

    def create_group(
        self, name: str, permissions: Mapping[str, object]
    ) -> Group:
        path = "/api/v1/groups/create"
        return _group(
            _as_mapping(
                self._checked(
                    "POST",
                    path,
                    {"name": name, "description": "", "permissions": permissions},
                ),
                path,
            ),
            path,
        )

    def update_group(
        self, group_id: str, name: str, permissions: Mapping[str, object]
    ) -> Group:
        path = f"/api/v1/groups/id/{group_id}/update"
        return _group(
            _as_mapping(
                self._checked(
                    "POST",
                    path,
                    {"name": name, "description": "", "permissions": permissions},
                ),
                path,
            ),
            path,
        )

    def delete_group(self, group_id: str) -> None:
        path = f"/api/v1/groups/id/{group_id}/delete"
        self._checked("DELETE", path)

    def add_group_users(self, group_id: str, ids: Sequence[str]) -> Group:
        path = f"/api/v1/groups/id/{group_id}/users/add"
        return _group(
            _as_mapping(
                self._checked("POST", path, {"user_ids": list(ids)}), path
            ),
            path,
        )

    def remove_group_users(self, group_id: str, ids: Sequence[str]) -> Group:
        path = f"/api/v1/groups/id/{group_id}/users/remove"
        return _group(
            _as_mapping(
                self._checked("POST", path, {"user_ids": list(ids)}), path
            ),
            path,
        )

    def functions_sync(self, functions: Sequence[Mapping[str, object]]) -> None:
        path = "/api/v1/functions/sync"
        self._checked("POST", path, {"functions": list(functions)})

    def function_by_id(self, identifier: str) -> Mapping[str, object] | None:
        """Return one Function row, or None when the row endpoint is empty."""

        path = f"/api/v1/functions/id/{quote(identifier, safe='')}"
        value = self._checked("GET", path)
        if value is None:
            return None
        return _as_mapping(value, path)

    def function_valves(self, identifier: str) -> Mapping[str, object]:
        """Return one Function's valves, treating an empty response as no valves."""

        path = f"/api/v1/functions/id/{quote(identifier, safe='')}/valves"
        value = self._checked("GET", path)
        if value is None:
            return {}
        return _as_mapping(value, path)

    def models_sync(self, models: Sequence[Mapping[str, object]]) -> None:
        path = "/api/v1/models/sync"
        self._checked("POST", path, {"models": list(models)})

    def models_access_update(
        self, model_id: str, name: str | None, access_grants: Sequence[Mapping[str, object]]
    ) -> None:
        """Replace one model record's grants whole; the listing, not the answer, is the proof."""

        path = "/api/v1/models/model/access/update"
        self._checked("POST", path, {"id": model_id, "name": name, "access_grants": list(access_grants)})

    def banners(self) -> list[Mapping[str, object]]:
        """Read the frontend's banner list in display order."""

        return _banner_rows(self._checked("GET", BANNERS_ROUTE))

    def set_banners(self, banners: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
        """Replace the whole banner list and return the server's response."""

        return _banner_rows(
            self._checked("POST", BANNERS_ROUTE, {"banners": [dict(row) for row in banners]})
        )

    def paged_items(self, path: str) -> tuple[Mapping[str, object], ...]:
        """Every item of a ``{items, total}`` listing, walking pages until one is empty."""

        items: list[Mapping[str, object]] = []
        page = 1
        while True:
            body = _as_mapping(self._checked("GET", f"{path}?page={page}"), path)
            page_items = _as_list(body.get("items"), path)
            if not page_items:
                return tuple(items)
            items.extend(_as_mapping(value, path) for value in page_items)
            page += 1

    def knowledge_all(self) -> tuple[Knowledge, ...]:
        return _whole_listing(_KNOWLEDGE_PATH, self._knowledge_pages)

    def session_user(self) -> User:
        """Read the identity and role of the caller without retaining the echoed token."""

        response = self.request("GET", _SESSION_USER_PATH)
        if response.status != 200 or response.media_type != "application/json":
            raise _invalid_response(_SESSION_USER_PATH)
        return _user(response.body, _SESSION_USER_PATH)

    def knowledge_read(self, knowledge_id: str) -> bool:
        """Read one id directly. A prohibited reply needs a verified session on both sides."""

        if not knowledge_id or knowledge_id in (".", ".."):
            raise _invalid_response(_KNOWLEDGE_PATH)
        response = self.request("GET", _KNOWLEDGE_PATH + quote(knowledge_id, safe=""))
        body = _as_mapping(response.body, _KNOWLEDGE_PATH)
        if response.status == 200 and response.media_type == "application/json" and body.get("id") == knowledge_id:
            return True
        if response.status == 401 and body.get("detail") == _ACCESS_PROHIBITED:
            return False
        raise _invalid_response(_KNOWLEDGE_PATH)

    def _knowledge_pages(self) -> Iterator[tuple[object, list[Knowledge]]]:
        page = 1
        while True:
            body = _as_mapping(self._checked("GET", f"{_KNOWLEDGE_PATH}?page={page}"), _KNOWLEDGE_PATH)
            items = _as_list(body.get("items"), _KNOWLEDGE_PATH)
            rows = []
            for value in items:
                item = _as_mapping(value, _KNOWLEDGE_PATH)
                rows.append(Knowledge(
                    id=_required_text(item, "id", _KNOWLEDGE_PATH),
                    name=_required_text(item, "name", _KNOWLEDGE_PATH),
                    user_id=_required_text(item, "user_id", _KNOWLEDGE_PATH),
                ))
            yield body.get("total"), rows
            if not items:
                return
            page += 1


def _whole_listing[T: (User, Knowledge)](
    path: str, read: Callable[[], Iterator[tuple[object, list[T]]]],
) -> tuple[T, ...]:
    """A moving listing can repeat a row. Retry one inconsistent reading from the start."""

    for _ in range(2):
        distinct: dict[str, T] = {}
        issue = ""
        total: int | None = None
        for reported, rows in read():
            if type(reported) is not int or reported < 0:
                issue = "a page lacks a valid total"
                total = None
            elif total is not None and reported != total:
                # A row removed or added mid-walk shifts later pages, so the
                # walk can miss a row while its count still meets the last total.
                issue = "the total moved during the walk"
                total = reported
            else:
                total = reported
            for row in rows:
                if distinct.setdefault(row.id, row) != row:
                    issue = "repeated rows disagree"
        if not issue and len(distinct) == total:
            return tuple(distinct.values())

    expected = total if total is not None else "unavailable"
    raise OwuiError(
        f"Open WebUI {path} listing: {len(distinct)} distinct ids, reported total {expected} "
        f"({issue or 'counts disagree'}).",
    )


def _response_socket(
    response: http.client.HTTPResponse, connection: http.client.HTTPConnection
) -> socket.socket | None:
    """The socket a response reads from.

    The connection keeps it while the response may be followed by another;
    on a closing response ``http.client`` drops its reference and only the
    response's file object still holds the socket.
    """

    if connection.sock is not None:
        return connection.sock
    raw = getattr(response.fp, "raw", None)
    sock = getattr(raw, "_sock", None) or getattr(response.fp, "_sock", None)
    return cast(socket.socket | None, sock)


@dataclass(frozen=True, slots=True)
class ReadyResult:
    """The bounded readiness probe result."""

    ok: bool
    problem: str | None = None
    fix: str = ""


def wait_ready(
    client: Client,
    *,
    attempts: int,
    sleep: Callable[[float], None],
) -> ReadyResult:
    """Poll ``/ready`` without allowing startup failures to escape as tracebacks."""

    if attempts <= 0:
        return ReadyResult(
            False,
            "Open WebUI readiness was not attempted.",
            _RETRY_FIX,
        )
    last_problem = "Open WebUI is not ready."
    last_fix = _RETRY_FIX
    for attempt in range(attempts):
        try:
            path = "/ready"
            response = client.request("GET", path)
            body = _as_mapping(_require_success(response, path), path)
            status = body.get("status")
            if not isinstance(status, bool):
                raise _invalid_response(path)
            if status:
                return ReadyResult(True)
        except (OwuiError, OSError, http.client.HTTPException) as exc:
            if isinstance(exc, OwuiError):
                last_problem, last_fix = exc.problem, exc.fix
            else:
                last_problem = "Open WebUI readiness request failed."
                last_fix = _RETRY_FIX
        if attempt + 1 < attempts:
            sleep(_READY_SLEEP_SECONDS)
    return ReadyResult(False, last_problem, last_fix)


def load_manifest(io: Host, path: PathLike) -> Mapping[str, object]:
    """Read and parse a rendered Open WebUI manifest through the host seam."""

    try:
        text = io.read_text(path)
        document = yaml.safe_load(text)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(
            f"Open WebUI manifest is unreadable: {path}."
        ) from exc
    if not isinstance(document, Mapping) or any(
        not isinstance(key, str) for key in document
    ):
        raise ValueError(f"Open WebUI manifest must be a mapping: {path}.")
    return cast(Mapping[str, object], document)


@dataclass(frozen=True, slots=True)
class BootstrapReport:
    """The idempotent frontend desired-state changes and any refusal."""

    created_groups: tuple[str, ...] = ()
    updated_groups: tuple[str, ...] = ()
    removed_groups: tuple[str, ...] = ()
    removed_functions: tuple[str, ...] = ()
    removed_models: tuple[str, ...] = ()
    minted: tuple[str, ...] = ()
    problem: str | None = None
    fix: str = ""
    added_banners: tuple[str, ...] = ()
    removed_banners: tuple[str, ...] = ()
    replaced_banners: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.problem is None


@dataclass(frozen=True, slots=True)
class _DesiredGroup:
    name: str
    membership: str
    members: tuple[str, ...]
    permissions: Mapping[str, object]


def _validate_role(role: str) -> None:
    """The server stores any role string; only these three mean anything to it."""

    if role not in _VALID_ROLES:
        raise OwuiError(
            "Open WebUI role is invalid.",
            "Use admin, user, or pending as the role, then retry.",
        )


def _invalid_response(path: str) -> OwuiError:
    return OwuiError(f"Open WebUI returned an invalid response for {path}.")


def _require_success(response: Response, path: str) -> object | None:
    if response.status < 200 or response.status >= 300:
        raise OwuiError(f"Open WebUI {path} returned HTTP {response.status}.")
    return response.body


def _as_mapping(value: object | None, path: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(
        not isinstance(key, str) for key in value
    ):
        raise _invalid_response(path)
    return cast(Mapping[str, object], value)


def _as_list(value: object | None, path: str) -> list[object]:
    if not isinstance(value, list):
        raise _invalid_response(path)
    return value


def _banner_rows(value: object | None) -> list[Mapping[str, object]]:
    return [_as_mapping(row, BANNERS_ROUTE) for row in _as_list(value, BANNERS_ROUTE)]


def _required_text(value: Mapping[str, object], key: str, path: str) -> str:
    result = value.get(key)
    if not isinstance(result, str):
        raise _invalid_response(path)
    return result


def _user(value: object, path: str) -> User:
    item = _as_mapping(value, path)
    return User(
        id=_required_text(item, "id", path),
        email=_required_text(item, "email", path),
        name=_required_text(item, "name", path),
        role=_required_text(item, "role", path),
    )


def _group(value: object, path: str) -> Group:
    item = _as_mapping(value, path)
    permissions = item.get("permissions", {})
    permissions_mapping = _as_mapping(permissions, path)
    return Group(
        id=_required_text(item, "id", path),
        name=_required_text(item, "name", path),
        permissions=dict(permissions_mapping),
    )


def _logs_fix(rendered_dir: PathLike) -> str:
    return stack.logs_fix(rendered_dir, "open-webui")


def loopback_client_factory(
    base_url: str,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> Callable[..., Client]:
    """A plain-HTTP factory for a frontend published on loopback, with no ingress.

    The ``gideon-ci`` sibling's frontend has no Caddy and no certificate: its
    tool and the turn harness under ``--stack ci`` reach it at *base_url*.
    """

    def factory(*, api_key: str | None = None, token: str | None = None) -> Client:
        return Client(base_url, api_key=api_key, token=token, timeout=timeout)

    return factory


def ingress_client_factory(
    hostname: str,
    *,
    ca_path: PathLike | None,
    timeout: float = _DEFAULT_TIMEOUT,
) -> Callable[..., Client]:
    """The production factory: the ingress on loopback, SNI and verification for *hostname*.

    Apply and reconcile reach the frontend the way users do — through Caddy
    with the office CA — so a working sign-in and a working push share a path.
    """

    def factory(*, api_key: str | None = None, token: str | None = None) -> Client:
        return Client(
            "https://127.0.0.1:443",
            ca_path=ca_path,
            server_hostname=hostname,
            api_key=api_key,
            token=token,
            timeout=timeout,
        )

    return factory


def _secret_failure(result: SecretReadResult, name: str) -> OwuiError:
    return OwuiError(
        result.problem or f"Secret file is unavailable: {secret_path(name)}.",
        result.fix or f"Correct {secret_path(name)}, then retry.",
    )


def _manifest_groups(manifest: Mapping[str, object]) -> tuple[_DesiredGroup, ...]:
    raw_groups = manifest.get("groups")
    if not isinstance(raw_groups, list):
        raise OwuiError(
            "Open WebUI manifest groups are invalid.",
            _MANIFEST_FIX,
        )
    groups: list[_DesiredGroup] = []
    names: set[str] = set()
    for raw_group in raw_groups:
        group = _as_mapping(raw_group, "/etc/gideon/rendered/open-webui/manifest.yaml")
        name = group.get("name")
        membership = group.get("membership")
        permissions = group.get("permissions")
        members = group.get("members", [])
        if (
            not isinstance(name, str)
            or not isinstance(membership, str)
            or not isinstance(permissions, Mapping)
            or not isinstance(members, list)
            or any(not isinstance(member, str) for member in members)
            or name in names
        ):
            raise OwuiError(
                "Open WebUI manifest groups are invalid.",
                _MANIFEST_FIX,
            )
        names.add(name)
        groups.append(
            _DesiredGroup(
                name=name,
                membership=membership,
                members=tuple(cast(list[str], members)),
                permissions=cast(Mapping[str, object], permissions),
            )
        )
    return tuple(groups)


def _manifest_payload(
    manifest: Mapping[str, object], key: str
) -> tuple[Mapping[str, object], ...]:
    value = manifest.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise OwuiError(
            f"Open WebUI manifest {key} are invalid.",
            _MANIFEST_FIX,
        )
    return tuple(cast(Mapping[str, object], item) for item in value)


def _model_label(model: Mapping[str, object]) -> str:
    identifier = model.get("id")
    return identifier if isinstance(identifier, str) else "unknown"


def _is_named_grant(grant: object) -> bool:
    """A grant that names a group instead of carrying the group's id."""

    return (
        isinstance(grant, Mapping)
        and "principal_id" not in grant
        and grant.get("principal_type") == "group"
    )


def _named_grants(model: Mapping[str, object]) -> list[Mapping[str, object]]:
    grants = model.get("access_grants")
    if not isinstance(grants, list):
        return []
    return [cast(Mapping[str, object], grant) for grant in grants if _is_named_grant(grant)]


_WIRE_GRANT_TEXT_FIELDS: Final = (
    "id", "resource_type", "resource_id", "principal_type", "principal_id", "permission",
)


def _is_wire_grant(grant: object) -> bool:
    """A grant in the sync route's own form, which has a default for none of its fields."""

    if not isinstance(grant, Mapping):
        return False
    created_at = grant.get("created_at")
    return (
        all(isinstance(grant.get(key), str) for key in _WIRE_GRANT_TEXT_FIELDS)
        and isinstance(created_at, int)
        and not isinstance(created_at, bool)
    )


def _check_grant_shapes(models: Sequence[Mapping[str, object]]) -> None:
    """Check named and resolved grants before either writer reads its key."""

    for model in models:
        field = f"Model {_model_label(model)} field access_grants"
        grants = model.get("access_grants")
        if not isinstance(grants, list):
            raise OwuiError(f"{field} must be a list.", _MANIFEST_FIX)
        for grant in grants:
            if _is_named_grant(grant):
                if not isinstance(grant.get("group"), str):
                    raise OwuiError(f"{field} names an unknown group.", _MANIFEST_FIX)
                if grant.get("permission") != "read":
                    raise OwuiError(f"{field} requires read for a group name.", _MANIFEST_FIX)
            elif not _is_wire_grant(grant):
                raise OwuiError(f"{field} holds an invalid grant.", _MANIFEST_FIX)


def _check_named_grants(
    models: Sequence[Mapping[str, object]],
    group_names: Collection[str],
    *,
    missing_group_fix: str = _MANIFEST_FIX,
) -> None:
    """Refuse a named grant before any request, so no group changes first.

    A grant names a group by its manifest name because the frontend assigns
    group ids; a name the manifest's groups do not hold would otherwise be
    found only after the groups had converged, the omitted one deleted.
    A caller checking against the frontend's own groups passes its fix for
    a name they lack.
    """

    for model in models:
        label = _model_label(model)
        for grant in _named_grants(model):
            if grant["group"] not in group_names:
                raise OwuiError(f"Model {label} field access_grants names an unknown group.", missing_group_fix)


def _resolve_model_grants(
    model: Mapping[str, object], groups_by_name: Mapping[str, Group]
) -> Mapping[str, object]:
    """Resolve checked group names to the frontend's current group ids."""

    if not _named_grants(model):
        return model
    label = _model_label(model)
    resolved: list[object] = []
    for grant in cast(list[object], model["access_grants"]):
        if not _is_named_grant(grant):
            resolved.append(grant)
            continue
        name = cast(Mapping[str, object], grant).get("group")
        group = groups_by_name.get(name) if isinstance(name, str) else None
        if group is None:
            raise OwuiError(f"Model {label} field access_grants names an unknown group.", _MANIFEST_FIX)
        resolved.append(model_read_grant(label, principal_type="group", principal_id=group.id))
    return {**model, "access_grants": resolved}


def _permissions_match(
    desired: Mapping[str, object], observed: Mapping[str, object]
) -> bool:
    for key, wanted in desired.items():
        if key not in observed:
            return False
        actual = observed[key]
        if isinstance(wanted, Mapping):
            if not isinstance(actual, Mapping) or not _permissions_match(
                cast(Mapping[str, object], wanted), cast(Mapping[str, object], actual)
            ):
                return False
        elif actual != wanted:
            return False
    return True


def _payload_ids(payload: Sequence[Mapping[str, object]], key: str) -> frozenset[str]:
    identifiers: set[str] = set()
    for item in payload:
        identifier = item.get("id")
        if identifier is not None:
            if not isinstance(identifier, str):
                raise OwuiError(
                    f"Open WebUI manifest {key} has an invalid id.",
                    _MANIFEST_FIX,
                )
            identifiers.add(identifier)
    return frozenset(identifiers)


def has_legal_record(manifest: Mapping[str, object]) -> bool:
    """Check a loaded manifest's model ids for the Legal record."""

    return LEGAL_PIPE_ID in _payload_ids(_manifest_payload(manifest, "models"), "models")


def _listed_rows(client: Client, path: str, *, paged: bool) -> tuple[Mapping[str, object], ...]:
    """The rows the server currently holds at a plain-list or paged listing, each carrying an id."""

    if paged:
        items = client.paged_items(path)
    else:
        values = _as_list(_require_success(client.request("GET", path), path), path)
        items = tuple(_as_mapping(value, path) for value in values)
    for item in items:
        _required_text(item, "id", path)
    return items


def _ids(rows: Sequence[Mapping[str, object]], path: str) -> tuple[str, ...]:
    return tuple(_required_text(row, "id", path) for row in rows)


def _listed_models(client: Client) -> tuple[Mapping[str, object], ...]:
    """Every model row the server holds, including General's baseless row."""

    return (
        *_listed_rows(client, _MODELS_PATH, paged=True),
        *_listed_rows(client, _BASE_MODELS_PATH, paged=False),
    )


def _live_model_entries(client: Client) -> Iterator[tuple[str, Mapping[str, object]]]:
    """Read the signed-in listing and yield each entry with its validated id."""

    path = _LIVE_MODELS_PATH
    body = _as_mapping(_require_success(client.request("GET", path), path), path)
    for value in _as_list(body.get("data"), path):
        entry = _as_mapping(value, path)
        yield _required_text(entry, "id", path), entry


def list_live_model_ids(client: Client) -> tuple[str, ...]:
    """The ids in the live listing visible to this signed-in client."""

    return tuple(identifier for identifier, _ in _live_model_entries(client))


def _surfaced_action_ids(actions: object) -> list[str] | None:
    """Read the surfaced Action ids in sorted order, or None for a malformed list."""

    if actions is None:
        return []
    if not isinstance(actions, list):
        return None
    ids: list[str] = []
    for action in actions:
        if not isinstance(action, Mapping) or not isinstance(identifier := action.get("id"), str):
            return None
        ids.append(identifier)
    return sorted(ids)


def _live_attachment_difference(
    desired: Mapping[str, object], live: Mapping[str, object]
) -> str | None:
    """Name a live attachment field that differs from the manifest, or return None.

    The attachment keys are under ``info.meta``. The frontend silently drops
    an inactive Action or one that failed to load from the surfaced ``actions``
    list even after its row syncs. This read catches that difference.
    """

    identifier = desired.get("id")
    label = identifier if isinstance(identifier, str) else "unknown"
    desired_meta = desired.get("meta")
    meta: Mapping[str, object] = desired_meta if isinstance(desired_meta, Mapping) else {}
    info = live.get("info")
    live_meta = info.get("meta") if isinstance(info, Mapping) else None
    for key in ("filterIds", "actionIds"):
        observed = live_meta.get(key) if isinstance(live_meta, Mapping) else None
        if (meta.get(key) or None) != (observed or None):
            return f"model {label} live entry field meta.{key} differs."

    wanted_actions = meta.get("actionIds") or []
    if (
        not isinstance(wanted_actions, list)
        or any(not isinstance(action_id, str) for action_id in wanted_actions)
        or sorted(wanted_actions) != _surfaced_action_ids(live.get("actions"))
    ):
        return f"model {label} live entry field actions differs."
    return None


def _refresh_live_models(client: Client, desired_by_id: Mapping[str, Mapping[str, object]]) -> None:
    """Read the live model listing so the frontend's cache holds the pushed records.

    Every manifest model the listing shows is held to its attachments; a
    model the listing omits — General until its service's model listing
    answers — is verify's concern, not this read's.
    """

    for identifier, entry in _live_model_entries(client):
        desired = desired_by_id.get(identifier)
        if desired is None:
            continue
        difference = _live_attachment_difference(desired, entry)
        if difference is not None:
            raise OwuiError(f"Open WebUI live model listing: {difference}")


def _read_back(kind: str, listed: Sequence[str], desired: frozenset[str]) -> None:
    """Refuse unless a sync's read-back holds exactly the manifest's ids.

    The sync route can swallow a persistence failure and still answer HTTP 200
    with an empty list. The listing after the push, never the status, is the
    proof.
    """

    differing = sorted(desired.symmetric_difference(listed))
    if differing:
        raise OwuiError(f"Open WebUI {kind} sync read-back differs by id: {differing[0]}.")


def _grant_triples(value: object) -> frozenset[tuple[str, str, str]] | None:
    """A grant list as its (principal_type, principal_id, permission) triples; None if malformed."""

    if not isinstance(value, list):
        return None
    triples: set[tuple[str, str, str]] = set()
    for entry in value:
        if not isinstance(entry, Mapping):
            return None
        triple = tuple(entry.get(key) for key in ("principal_type", "principal_id", "permission"))
        if not all(isinstance(part, str) for part in triple):
            return None
        triples.add(cast(tuple[str, str, str], triple))
    return frozenset(triples)


def _model_difference(
    desired: Mapping[str, object], observed: Mapping[str, object]
) -> str | None:
    """The first manifest-owned field of a model row that differs from its manifest entry, or None.

    Whole-mapping equality for ``params`` and ``meta.capabilities``; every
    other ``meta`` key equal where the manifest carries it and absent or null
    where it does not (the pinned row model materializes its declared keys as
    null); grants as triples; the server-owned ``user_id``, ``updated_at``,
    and ``created_at`` never compared.  Names the field, never a value.
    """

    identifier = desired.get("id")
    label = identifier if isinstance(identifier, str) else "unknown"
    for key in ("id", "name", "base_model_id", "is_active"):
        if key not in observed or desired.get(key) != observed[key]:
            return f"model {label} field {key} differs."

    desired_params = desired.get("params")
    observed_params = observed.get("params")
    if (
        not isinstance(desired_params, Mapping)
        or not isinstance(observed_params, Mapping)
        or desired_params != observed_params
    ):
        return f"model {label} field params differs."

    desired_meta = desired.get("meta")
    observed_meta = observed.get("meta")
    if not isinstance(desired_meta, Mapping) or not isinstance(observed_meta, Mapping):
        return f"model {label} field meta differs."
    desired_capabilities = desired_meta.get("capabilities")
    observed_capabilities = observed_meta.get("capabilities")
    if (
        not isinstance(desired_capabilities, Mapping)
        or not isinstance(observed_capabilities, Mapping)
        or desired_capabilities != observed_capabilities
    ):
        return f"model {label} field meta.capabilities differs."
    for key, wanted in desired_meta.items():
        if key != "capabilities" and (key not in observed_meta or observed_meta[key] != wanted):
            return f"model {label} field meta.{key} differs."
    for key, actual in observed_meta.items():
        if key not in desired_meta and actual is not None:
            return f"model {label} field meta.{key} differs."
    desired_grants = _grant_triples(desired.get("access_grants"))
    observed_grants = _grant_triples(observed.get("access_grants"))
    if desired_grants is None or observed_grants is None or desired_grants != observed_grants:
        return f"model {label} field access_grants differs."
    return None


class ModelWriteState(Enum):
    """How far a model records push reached."""

    NOT_WRITTEN = "not written"
    UNCONFIRMED = "unconfirmed"
    WRITTEN = "written"


@dataclass(frozen=True, slots=True)
class CoverageSync:
    """The outcome of syncing model records for Legal's coverage line."""

    has_legal: bool
    state: ModelWriteState = ModelWriteState.NOT_WRITTEN
    removed_models: tuple[str, ...] = ()
    problem: str | None = None
    fix: str = ""

    @property
    def ok(self) -> bool:
        return self.problem is None


class _ModelPushError(OwuiError):
    """A model records failure with its step, write state, and planned removals."""

    def __init__(
        self, error: OwuiError, step: str, state: ModelWriteState, removed_models: tuple[str, ...],
    ) -> None:
        super().__init__(error.problem, error.fix)
        self.step = step
        self.state = state
        self.removed_models = removed_models


def _push_models(
    client: Client, models: Sequence[Mapping[str, object]], legal_coverage: str | None,
) -> tuple[str, ...]:
    """Sync model records and check their ids before writing grants through the access route.

    Read the grants back with the other fields, then refresh the live listing.
    """

    step = "models sync"
    state = ModelWriteState.NOT_WRITTEN
    removed: tuple[str, ...] = ()
    try:
        if legal_coverage is not None:
            composed = list(models)
            for index, model in enumerate(models):
                if model.get("id") != LEGAL_PIPE_ID:
                    continue
                meta = model.get("meta")
                description = meta.get("description") if isinstance(meta, Mapping) else None
                if not isinstance(meta, Mapping) or not isinstance(description, str):
                    raise OwuiError(f"Model {LEGAL_PIPE_ID} field meta.description must be text.", _MANIFEST_FIX)
                composed[index] = {**model, "meta": {**meta, "description": f"{description} {legal_coverage}"}}
            models = composed

        step = "resource listings"
        listed_ids = _ids(_listed_models(client), _MODELS_PATH)
        model_ids = _payload_ids(models, "models")
        removed = tuple(identifier for identifier in listed_ids if identifier not in model_ids)
        desired_by_id = {
            identifier: item for item in models if isinstance(identifier := item.get("id"), str)
        }

        step = "models sync"
        # A transport failure during or after sending can leave a write behind.
        state = ModelWriteState.UNCONFIRMED
        try:
            client.models_sync(models)
        except _RequestNotSent:
            state = ModelWriteState.NOT_WRITTEN
            raise
        _read_back("models", _ids(_listed_models(client), _MODELS_PATH), model_ids)

        step = "models access"
        for model_id, model in desired_by_id.items():
            name = model.get("name")
            client.models_access_update(
                model_id,
                name if isinstance(name, str) else None,
                cast(list[Mapping[str, object]], model["access_grants"]),
            )

        step = "models sync"
        observed_models = _listed_models(client)
        _read_back("models", _ids(observed_models, _MODELS_PATH), model_ids)
        for model_row in observed_models:
            difference = _model_difference(
                desired_by_id[_required_text(model_row, "id", _MODELS_PATH)], model_row
            )
            if difference is not None:
                raise OwuiError(f"Open WebUI models sync read-back: {difference}")

        step = "models refresh"
        state = ModelWriteState.WRITTEN
        _refresh_live_models(client, desired_by_id)
    except OwuiError as exc:
        raise _ModelPushError(exc, step, state, removed) from exc
    return removed


def _function_difference(
    desired: Mapping[str, object],
    observed: Mapping[str, object],
    observed_valves: Mapping[str, object],
) -> str | None:
    """Return the first manifest-owned Function field that differs, or None.

    The row read-back overwrites ``user_id`` and ``updated_at`` but preserves
    the manifest's other fields; ``created_at`` is also deliberately outside
    this comparison.  The valves endpoint returns an empty mapping when the
    stored value is absent.  Content is compared byte-for-byte, but the
    diagnostic names only the field so source text never enters a refusal.
    """

    identifier = desired.get("id")
    label = identifier if isinstance(identifier, str) else "unknown"
    for key in ("content", "name", "type", "is_active", "is_global"):
        if key not in observed or desired.get(key) != observed[key]:
            return f"function {label} field {key} differs."

    desired_meta = desired.get("meta")
    observed_meta = observed.get("meta")
    if not isinstance(desired_meta, Mapping) or not isinstance(observed_meta, Mapping):
        return f"function {label} field meta differs."
    for key, wanted in desired_meta.items():
        if key not in observed_meta or observed_meta[key] != wanted:
            return f"function {label} field meta.{key} differs."

    desired_valves = desired.get("valves")
    if desired_valves is None or desired_valves == {}:
        desired_valves = {}
    if not isinstance(desired_valves, Mapping) or desired_valves != observed_valves:
        return f"function {label} field valves differs."
    return None


@dataclass(frozen=True, slots=True)
class BannerSync:
    """The ids changed by reconciling the banner list."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    replaced: tuple[str, ...] = ()


def _compare_banners(
    desired: Mapping[str, Mapping[str, object]], observed: Sequence[Mapping[str, object]]
) -> tuple[BannerSync, dict[str, tuple[str, ...]]]:
    """Compare the ordered list and name each differing field by id."""

    # The frontend accepts any string as an id, so a hand-added banner's id may
    # be a person's text; one outside the announcement grammar is reported by a
    # placeholder. No desired id can take that shape, so the grouping is safe.
    observed_by_id: dict[str, list[Mapping[str, object]]] = {}
    for row in observed:
        identifier = row.get("id")
        if not isinstance(identifier, str):
            label = "(no id)"
        elif ID_PATTERN.fullmatch(identifier):
            label = identifier
        else:
            label = "(malformed id)"
        observed_by_id.setdefault(label, []).append(row)

    # Position is judged among the ids both lists hold, so an addition or a
    # removal does not report every later banner as replaced.
    desired_order = [identifier for identifier in desired if identifier in observed_by_id]
    observed_order = [identifier for identifier in observed_by_id if identifier in desired]
    added: list[str] = []
    replaced: list[str] = []
    differences: dict[str, tuple[str, ...]] = {}
    for identifier, row in desired.items():
        observed_rows = observed_by_id.get(identifier)
        if observed_rows is None:
            added.append(identifier)
            differences[identifier] = ("id",)
            continue
        actual = observed_rows[0]
        fields = tuple(
            key
            for key, wanted in row.items()
            if type(actual.get(key)) is not type(wanted) or actual.get(key) != wanted
        )
        if len(observed_rows) > 1:
            fields = ("id", *fields)
        if desired_order.index(identifier) != observed_order.index(identifier):
            fields += ("position",)
        if fields:
            replaced.append(identifier)
            differences[identifier] = fields

    removed = tuple(identifier for identifier in observed_by_id if identifier not in desired)
    differences.update(dict.fromkeys(removed, ("id",)))
    return BannerSync(tuple(added), removed, tuple(replaced)), differences


def sync_banners(client: Client, announcements: Sequence[Announcement]) -> BannerSync:
    """Set the banner list when it differs and report the verified changes by id."""

    desired: dict[str, Mapping[str, object]] = {}
    for announcement in announcements:
        if announcement.id in desired:
            raise ValueError(f"Announcement id {announcement.id!r} must be unique in the set.")
        desired[announcement.id] = {
            "id": announcement.id,
            "type": announcement.level,
            "content": announcement.text,
            "dismissible": announcement.dismissible,
            "timestamp": BANNER_TIMESTAMP,
        }

    changes, differences = _compare_banners(desired, client.banners())
    if not differences:
        return changes
    client.set_banners(list(desired.values()))
    # Read the list again to verify the stored state after an acknowledged write.
    _, differences = _compare_banners(desired, client.banners())
    if differences:
        detail = ", ".join(
            f"{identifier!r} ({', '.join(fields)})" for identifier, fields in differences.items()
        )
        raise BannerReadbackMismatch(f"Open WebUI banners sync read-back differs for {detail}.")
    return changes


def _failure(
    report: BootstrapReport, step: str, error: OwuiError, rendered_dir: PathLike
) -> BootstrapReport:
    return replace(
        report,
        problem=f"{step}: {error.problem}",
        fix=_logs_fix(rendered_dir),
    )


def _secret_refusal(
    report: BootstrapReport, step: str, name: str, result: SecretReadResult
) -> BootstrapReport:
    error = _secret_failure(result, name)
    return replace(report, problem=f"{step}: {error.problem}", fix=error.fix)


def _mint_key(
    io: Host,
    client_factory: Callable[..., Client],
    *,
    email: str,
    password_secret: str,
    key_secret: str,
) -> str | OwuiError:
    """Sign in as one identity, mint its API key, and persist it at mode 0440.

    Minting overwrites any key the account held (each account has one), which is
    the intended outcome when the file is gone: the lost key stops working.
    """

    password = read_secret(io, password_secret)
    if not password.ok or password.value is None:
        return _secret_failure(password, password_secret)
    try:
        token = client_factory().signin(email, password.value)
        key = client_factory(token=token).mint_api_key()
    except OwuiError as exc:
        return exc
    problem = write_secret(io, key_secret, key)
    if problem is not None:
        return OwuiError(problem, f"Correct ownership and mode for {secret_path(key_secret)}, then retry.")
    return key


def _ensure_key(
    io: Host,
    client_factory: Callable[..., Client],
    report: BootstrapReport,
    *,
    step: str,
    email: str,
    password_secret: str,
    key_secret: str,
    rendered_dir: PathLike,
) -> tuple[str | None, BootstrapReport]:
    """The identity's API key, minting it only when its secret file is absent."""

    existing = read_secret(io, key_secret)
    if existing.ok and existing.value is not None:
        return existing.value, report
    if not existing.missing:
        return None, _secret_refusal(report, step, key_secret, existing)
    minted = _mint_key(
        io, client_factory, email=email, password_secret=password_secret, key_secret=key_secret
    )
    if isinstance(minted, OwuiError):
        return None, replace(report, problem=f"{step}: {minted.problem}", fix=minted.fix or _logs_fix(rendered_dir))
    return minted, replace(report, minted=report.minted + (key_secret,))


@dataclass(frozen=True, slots=True)
class LiveModelsResult:
    """The outcome of checking for General in the live model listing."""

    required: bool
    ok: bool
    model_id: str | None = None
    readings: int = 0
    problem: str | None = None
    fix: str = ""

    def success_clause(self) -> str:
        """The verify row's clause for a required listing that passed."""

        if not self.ok or not self.required:
            return ""
        return f", {self.model_id} appeared in the Open WebUI live model listing on reading {self.readings}"


def verify_live_models(
    io: Host,
    client_factory: Callable[..., Client],
    manifest: Mapping[str, object],
    *,
    sleep: Callable[[float], None],
    missing_key_fix: str,
    clock: Callable[[], float] = time.monotonic,
) -> LiveModelsResult:
    """If the manifest has General, wait for the eval identity's listing to show it."""

    try:
        models = _manifest_payload(manifest, "models")
        model_ids = _payload_ids(models, "models")
    except OwuiError as exc:
        return LiveModelsResult(False, False, problem=f"manifest: {exc.problem}", fix=exc.fix)
    if GENERAL_MODEL_ID not in model_ids:
        return LiveModelsResult(False, True)

    result = LiveModelsResult(True, False, GENERAL_MODEL_ID)
    secret = read_secret(io, _EVAL_API_KEY_SECRET)
    if secret.missing:
        return replace(result, problem=secret.problem, fix=missing_key_fix)
    key = secret.value
    # A minted bearer key must fit on one header line.
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        error = _secret_failure(secret, _EVAL_API_KEY_SECRET)
        return replace(result, problem=error.problem, fix=error.fix)

    client = client_factory(api_key=key)
    deadline = clock() + _LIVE_MODELS_DEADLINE_SECONDS
    readings = 0
    last_problem = None
    while True:
        readings += 1
        try:
            listed_ids = list_live_model_ids(client)
        except OwuiError as exc:
            last_problem = exc.problem
        except (OSError, http.client.HTTPException):
            last_problem = f"Open WebUI request failed for {_LIVE_MODELS_PATH}."
        else:
            if GENERAL_MODEL_ID in listed_ids:
                return replace(result, ok=True, readings=readings)
            last_problem = None

        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(_LIVE_MODELS_SLEEP_SECONDS, remaining))
        if clock() >= deadline:
            break

    reading_word = "reading" if readings == 1 else "readings"
    problem = (
        f"Open WebUI live model listing {_LIVE_MODELS_PATH} did not show "
        f"{GENERAL_MODEL_ID} after {readings} {reading_word}."
    )
    if last_problem:
        problem = f"{problem} {last_problem}"
    return replace(result, readings=readings, problem=problem)


def bootstrap(
    io: Host,
    client_factory: Callable[..., Client],
    manifest: Mapping[str, object],
    *,
    rendered_dir: PathLike,
    announcements: Sequence[Announcement] | None = None,
    legal_coverage: str | None = None,
) -> BootstrapReport:
    """Push the rendered manifest and machine identities into Open WebUI.

    Order matters and is fixed: a model grant naming a group checked against
    the manifest's groups before any request, the admin key (so everything
    else can be called), groups, those names resolved to the converged ids,
    identities, manifest-owned memberships, the eval key, then the desired-state
    syncs. The eval identity needs its group membership to mint its key.
    Function rows are read back by id and valves after the Functions sync.
    After the model sync and id check, the access route writes each model's
    grants. The listing reads them back with the other fields, followed by
    the live model listing so the frontend's per-worker cache
    holds the pushed records for the next turn on any path. ``legal_coverage``
    appends the corpus coverage sentence to Legal's manifest description.
    ``None`` leaves that description as rendered. Banner sync runs
    last when the caller supplies an announcement set. ``None`` skips banner
    requests for callers outside the user-facing stack. A second run reports
    nothing changed.
    """

    report = BootstrapReport()
    try:
        desired_groups = _manifest_groups(manifest)
        functions = _manifest_payload(manifest, "functions")
        models = _manifest_payload(manifest, "models")
        _check_grant_shapes(models)
        desired_by_name = {group.name: group for group in desired_groups}
        _check_named_grants(models, desired_by_name)
    except OwuiError as exc:
        return replace(report, problem=f"manifest: {exc.problem}", fix=exc.fix)

    admin_key, report = _ensure_key(
        io,
        client_factory,
        report,
        step="admin API key",
        email=BREAK_GLASS.email,
        password_secret="gideon_admin_password",
        key_secret="gideon_admin_api_key",
        rendered_dir=rendered_dir,
    )
    if admin_key is None:
        return report
    try:
        client = client_factory(api_key=admin_key)
        users = list(client.users_all())
        observed_groups = client.groups()
    except OwuiError as exc:
        return _failure(report, "groups", exc, rendered_dir)

    # Groups: create or converge permissions; remove what the manifest omits.
    groups_by_name = {group.name: group for group in observed_groups}
    for desired in desired_groups:
        observed = groups_by_name.get(desired.name)
        try:
            if observed is None:
                groups_by_name[desired.name] = client.create_group(desired.name, desired.permissions)
                report = replace(report, created_groups=report.created_groups + (desired.name,))
            elif not _permissions_match(desired.permissions, observed.permissions):
                groups_by_name[desired.name] = client.update_group(
                    observed.id, desired.name, desired.permissions
                )
                report = replace(report, updated_groups=report.updated_groups + (desired.name,))
        except OwuiError as exc:
            return _failure(report, f"group {desired.name}", exc, rendered_dir)
    for observed in observed_groups:
        if observed.name in desired_by_name:
            continue
        try:
            client.delete_group(observed.id)
        except OwuiError as exc:
            return _failure(report, f"remove group {observed.name}", exc, rendered_dir)
        groups_by_name.pop(observed.name, None)
        report = replace(report, removed_groups=report.removed_groups + (observed.name,))

    try:
        models = tuple(_resolve_model_grants(model, groups_by_name) for model in models)
    except OwuiError as exc:
        return replace(report, problem=f"manifest: {exc.problem}", fix=exc.fix)

    # Identities: the eval account exists with role user (the break-glass admin
    # is seeded by the frontend itself at first boot).
    eval_user = next(
        (user for user in users if user.email.casefold() == EVAL_IDENTITY.email.casefold()), None
    )
    try:
        if eval_user is None:
            eval_password = read_secret(io, EVAL_PASSWORD_SECRET)
            if not eval_password.ok or eval_password.value is None:
                return _secret_refusal(report, "evaluation identity", EVAL_PASSWORD_SECRET, eval_password)
            eval_user = client.add_user(
                EVAL_IDENTITY.username, EVAL_IDENTITY.email, eval_password.value, EVAL_IDENTITY.role
            )
            users.append(eval_user)
        elif eval_user.role != EVAL_IDENTITY.role:
            client.update_role(eval_user.id, EVAL_IDENTITY.role)
    except OwuiError as exc:
        return _failure(report, "evaluation identity", exc, rendered_dir)

    # Memberships: only manifest-owned groups; LDAP-owned ones belong to sign-in sync.
    user_ids_by_name = {user.name: user.id for user in users}
    for desired in desired_groups:
        if desired.membership != "manifest":
            continue
        group = groups_by_name[desired.name]
        missing = [member for member in desired.members if member not in user_ids_by_name]
        if missing:
            return replace(
                report,
                problem=f"group {desired.name}: manifest member(s) not found: {', '.join(missing)}.",
                fix=_MANIFEST_FIX,
            )
        desired_ids = {user_ids_by_name[member] for member in desired.members}
        try:
            observed_ids = set(client.group_members(group.id))
            if desired_ids - observed_ids:
                client.add_group_users(group.id, sorted(desired_ids - observed_ids))
            if observed_ids - desired_ids:
                client.remove_group_users(group.id, sorted(observed_ids - desired_ids))
        except OwuiError as exc:
            return _failure(report, f"membership {desired.name}", exc, rendered_dir)

    # The eval key needs its group's api_keys permission, hence after memberships.
    eval_key, report = _ensure_key(
        io,
        client_factory,
        report,
        step="evaluation API key",
        email=EVAL_IDENTITY.email,
        password_secret=EVAL_PASSWORD_SECRET,
        key_secret=_EVAL_API_KEY_SECRET,
        rendered_dir=rendered_dir,
    )
    if eval_key is None:
        return report

    # List Functions for the removal report, then push and read them back.
    try:
        listed_function_ids = _ids(_listed_rows(client, _FUNCTIONS_PATH, paged=False), _FUNCTIONS_PATH)
        function_ids = _payload_ids(functions, "functions")
    except OwuiError as exc:
        return _failure(report, "resource listings", exc, rendered_dir)
    report = replace(
        report,
        removed_functions=tuple(identifier for identifier in listed_function_ids if identifier not in function_ids),
    )
    try:
        client.functions_sync(functions)
        _read_back("functions", _ids(_listed_rows(client, _FUNCTIONS_PATH, paged=False), _FUNCTIONS_PATH), function_ids)
        for desired_function in functions:
            identifier = _required_text(desired_function, "id", "functions")
            observed_function = client.function_by_id(identifier)
            difference: str | None
            if observed_function is None:
                difference = f"function {identifier} row missing."
            else:
                difference = _function_difference(
                    desired_function,
                    observed_function,
                    client.function_valves(identifier),
                )
            if difference is not None:
                raise OwuiError(f"Open WebUI functions sync read-back: {difference}")
    except OwuiError as exc:
        return _failure(report, "functions sync", exc, rendered_dir)
    try:
        removed_models = _push_models(client, models, legal_coverage)
    except _ModelPushError as exc:
        return _failure(replace(report, removed_models=exc.removed_models), exc.step, exc, rendered_dir)
    report = replace(report, removed_models=removed_models)
    if announcements is not None:
        try:
            banners = sync_banners(client, announcements)
        except (OwuiError, ValueError) as exc:
            return _failure(report, "banners sync", OwuiError(str(exc)), rendered_dir)
        report = replace(
            report,
            added_banners=banners.added,
            removed_banners=banners.removed,
            replaced_banners=banners.replaced,
        )
    return report


def sync_legal_coverage(
    io: Host,
    client_factory: Callable[..., Client],
    manifest: Mapping[str, object],
    *,
    rendered_dir: PathLike,
    legal_coverage: str | None,
    missing_key_fix: str,
    missing_group_fix: str,
) -> CoverageSync:
    """Sync the manifest's whole model list under the caller's model-records lock.

    Bootstrap checks named grants against the manifest groups it converges.
    This entry checks the groups already held by the frontend and resolves
    grants against their ids. It uses the existing admin key. After the model
    sync it writes grants through the access route and reads them back with
    the other model fields.
    """

    try:
        models = _manifest_payload(manifest, "models")
        has_legal = LEGAL_PIPE_ID in _payload_ids(models, "models")
    except OwuiError as exc:
        return CoverageSync(has_legal=False, problem=exc.problem, fix=exc.fix)
    result = CoverageSync(has_legal=has_legal)
    if not has_legal:
        return result
    try:
        _check_grant_shapes(models)
    except OwuiError as exc:
        return replace(result, problem=exc.problem, fix=exc.fix)

    key_name = "gideon_admin_api_key"
    key = read_secret(io, key_name)
    if not key.ok or key.value is None:
        error = _secret_failure(key, key_name)
        return replace(result, problem=error.problem, fix=missing_key_fix if key.missing else error.fix)

    try:
        client = client_factory(api_key=key.value)
    except OwuiError as exc:
        # A client that cannot be built (the office CA unreadable) carries its own repair.
        return replace(result, problem=f"client: {exc.problem}", fix=exc.fix or _logs_fix(rendered_dir))
    try:
        groups_by_name = {group.name: group for group in client.groups()}
    except OwuiError as exc:
        return replace(result, problem=f"groups: {exc.problem}", fix=_logs_fix(rendered_dir))

    try:
        _check_named_grants(models, groups_by_name, missing_group_fix=missing_group_fix)
        models = tuple(_resolve_model_grants(model, groups_by_name) for model in models)
    except OwuiError as exc:
        return replace(result, problem=exc.problem, fix=exc.fix)

    try:
        removed_models = _push_models(client, models, legal_coverage)
    except _ModelPushError as exc:
        return replace(
            result,
            state=exc.state,
            removed_models=exc.removed_models if exc.state is ModelWriteState.WRITTEN else (),
            problem=f"{exc.step}: {exc.problem}",
            fix=exc.fix if exc.fix == _MANIFEST_FIX else _logs_fix(rendered_dir),
        )
    return replace(result, state=ModelWriteState.WRITTEN, removed_models=removed_models)
