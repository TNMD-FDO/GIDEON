"""The stdlib Grafana client and administrator access through the HTTPS ingress."""

import base64
import http.client
import json
import os
import re
import ssl
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.cookies import CookieError, SimpleCookie
from typing import Final, overload
from urllib.parse import quote, urlsplit

from gideon.host import report, secrets, stack, tls
from gideon.host.ingress import SniHTTPSConnection
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.sysio import Host, PathLike

_DEFAULT_TIMEOUT: Final[float] = 15.0
_READY_SLEEP_SECONDS: Final[float] = 5.0
_RETRY_FIX: Final[str] = "Check Grafana availability, then retry."
_HEALTH_PATH: Final[str] = "/api/health"
_USER_PATH: Final[str] = "/api/user"
_ADMIN_SECRET: Final[str] = "grafana_admin_password"
_SIGN_IN_REFUSED_STATUSES: Final[frozenset[int]] = frozenset({401, 403})
_SIGN_IN_REFUSED_PROBLEM: Final[str] = f"Grafana refused the sign-in as {GRAFANA_ADMIN_USER}."
_RECEIVERS_NAMESPACE: Final[str] = "default"
_RECEIVERS_PATH: Final[str] = (
    "/apis/notifications.alerting.grafana.app/v1beta1/"
    f"namespaces/{_RECEIVERS_NAMESPACE}/receivers"
)
_ALERTS_PATH: Final[str] = "/api/alertmanager/grafana/api/v2/alerts"
_SILENCES_PATH: Final[str] = "/api/alertmanager/grafana/api/v2/silences"
_SILENCE_PREFIX: Final[str] = "/api/alertmanager/grafana/api/v2/silence/"
_SMTP_CODE = re.compile(r"(?<!\d)(?:[245]\d{2})(?!\d)")


def _apply_fix() -> str:
    return report.apply_fix()


def _administrator_secret_fix(*, missing: bool) -> str:
    fix = (
        f"Rewrite {secrets.secret_path(_ADMIN_SECRET)} in place from the office "
        "password manager, then retry."
    )
    if missing:
        fix += f" A box before its first {report.command('apply')} gets it from that run."
    return fix


def administrator_rotation_route() -> str:
    """Build the fix printed for a refused administrator sign-in."""

    return (
        f"Run {report.command('secrets rotate grafana_admin_password')}, which resets "
        f"Grafana's stored password for {GRAFANA_ADMIN_USER} through Grafana's own CLI "
        "inside the container, needing no old value, then rewrites "
        f"{secrets.secret_path(_ADMIN_SECRET)} in place and verifies the sign-in."
    )


class GrafanaError(Exception):
    """A safe, fix-bearing Grafana failure."""

    def __init__(self, problem: str, fix: str = _RETRY_FIX, *, status: int | None = None) -> None:
        super().__init__(problem)
        self.problem = problem
        self.fix = fix
        self.status = status


class SignInRefused(GrafanaError):
    """Grafana refused a request carrying the administrator's credential."""

    def __init__(self) -> None:
        super().__init__(_SIGN_IN_REFUSED_PROBLEM, administrator_rotation_route())


class SilenceCreationUnconfirmed(GrafanaError):
    """Grafana may have created the silence without returning a usable confirmation."""


def failure_fix(error: GrafanaError, fallback: str) -> str:
    """Choose the rotation fix for a refused sign-in or the caller's fallback."""

    return error.fix if isinstance(error, SignInRefused) else fallback


@dataclass(frozen=True, slots=True)
class Response:
    """An HTTP response whose body is excluded from repr output."""

    status: int
    body: object | None = field(default=None, repr=False)
    session_cookie: str | None = field(default=None, repr=False)


SESSION_COOKIE: Final = "grafana_session"


def _login_cookie(response: http.client.HTTPResponse) -> str | None:
    for name, value in response.getheaders():
        if name.lower() != "set-cookie":
            continue
        cookies = SimpleCookie()
        try:
            cookies.load(value)
        except CookieError:
            continue
        cookie = cookies.get(SESSION_COOKIE)
        if cookie and re.fullmatch(r"[A-Za-z0-9._~-]+", cookie.value):
            return cookie.value
    return None


@dataclass(frozen=True, slots=True)
class Receiver:
    """A Grafana notification receiver and its stored integrations."""

    uid: str
    title: str
    integrations: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class Alert:
    """One alert instance reported by Grafana's Alertmanager API."""

    labels: Mapping[str, str]
    annotations: Mapping[str, str]
    starts_at: str
    state: str
    silenced: bool


@dataclass(frozen=True, slots=True)
class Silence:
    """One silence reported by Grafana's Alertmanager API."""

    id: str
    state: str
    comment: str
    alertname: str
    starts_at: str
    ends_at: str


def _string_pairs(mapping: Mapping[object, object]) -> dict[str, str]:
    return {key: value for key, value in mapping.items() if isinstance(key, str) and isinstance(value, str)}


class Client:
    """A small JSON client for Grafana's API through the ingress."""

    def __init__(
        self,
        base_url: str,
        *,
        ca_path: PathLike | None = None,
        server_hostname: str | None = None,
        credential: tuple[str, str] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        try:
            parsed = urlsplit(base_url)
            port = parsed.port
        except ValueError as exc:
            raise GrafanaError(
                "Grafana base URL is invalid.",
                "Correct the Grafana URL, then retry.",
            ) from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise GrafanaError(
                "Grafana base URL is invalid.",
                "Use an http:// or https:// Grafana URL, then retry.",
            )
        if parsed.username is not None or parsed.password is not None:
            raise GrafanaError(
                "Grafana base URL must not contain credentials.",
                "Remove credentials from the Grafana URL, then retry.",
            )
        if parsed.query or parsed.fragment:
            raise GrafanaError(
                "Grafana base URL must not contain a query or fragment.",
                "Use only the Grafana origin and path, then retry.",
            )
        if timeout <= 0:
            raise GrafanaError(
                "Grafana timeout must be positive.",
                "Set a positive Grafana timeout, then retry.",
            )
        if credential is not None and len(credential) != 2:
            raise GrafanaError(
                "Grafana basic authentication is invalid.",
                "Correct the Grafana administrator credential, then retry.",
            )

        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = port or (443 if parsed.scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._timeout = timeout
        self._credential = credential
        self._context: ssl.SSLContext | None = None
        self._server_hostname = server_hostname
        if self._scheme == "https":
            try:
                self._context = ssl.create_default_context(
                    cafile=os.fspath(ca_path) if ca_path is not None else None
                )
            except OSError as exc:
                raise GrafanaError(
                    "Grafana CA file is unreadable.",
                    "Correct the Grafana CA file, then retry.",
                ) from exc
            self._server_hostname = server_hostname or self._host

    def _target_path(self, path: str) -> str:
        if not path.startswith("/") or "\r" in path or "\n" in path:
            raise GrafanaError(
                "Grafana request path is invalid.",
                "Correct the Grafana health path, then retry.",
            )
        return f"{self._base_path}{path}" or "/"

    def _connection(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            if self._context is None or self._server_hostname is None:
                raise GrafanaError(
                    "Grafana HTTPS is not configured.",
                    "Correct the Grafana TLS settings, then retry.",
                )
            return SniHTTPSConnection(
                self._host,
                self._port,
                context=self._context,
                server_hostname=self._server_hostname,
                timeout=self._timeout,
            )
        return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)

    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Response:
        """Send a JSON request, raising SignInRefused for a credentialed 401 or 403.

        Return all other HTTP status failures as responses.
        """

        request_headers = {"Accept": "application/json"}
        if headers is not None:
            request_headers.update(headers)
        if self._server_hostname is not None:
            request_headers["Host"] = self._server_hostname
        if self._credential is not None:
            username, password = self._credential
            value = base64.b64encode(f"{username}:{password}".encode())
            request_headers["Authorization"] = f"Basic {value.decode('ascii')}"
        payload: bytes | None = None
        if body is not None:
            try:
                payload = json.dumps(body).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise GrafanaError(
                    "Grafana request body is not valid JSON.",
                    "Correct the Grafana request, then retry.",
                ) from exc
            request_headers.setdefault("Content-Type", "application/json")
        target = self._target_path(path)
        connection = self._connection()
        response: http.client.HTTPResponse | None = None
        try:
            connection.request(method, target, body=payload, headers=request_headers)
            response = connection.getresponse()
            if self._credential is not None and response.status in _SIGN_IN_REFUSED_STATUSES:
                response.close()
                raise SignInRefused()
            cookie = _login_cookie(response) if path == "/login" and response.status == 200 else None
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            status = response.status if response is not None else None
            raise GrafanaError(f"Grafana request failed for {path}.", status=status) from exc
        finally:
            connection.close()

        status = response.status
        if not raw:
            return Response(status, session_cookie=cookie)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            if 200 <= status < 300:
                raise GrafanaError(f"Grafana returned invalid JSON for {path}.", status=status) from exc
            return Response(status)
        return Response(status, parsed, cookie)

    def get_receiver(self, title: str) -> Receiver | None:
        """Read one provisioned receiver by its display title."""

        response = self.request("GET", _RECEIVERS_PATH)
        if not 200 <= response.status < 300:
            raise GrafanaError(
                f"Grafana receiver lookup returned HTTP {response.status}.",
                _apply_fix(),
            )
        if not isinstance(response.body, Mapping):
            return None
        items = response.body.get("items")
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, Mapping):
                continue
            metadata = item.get("metadata")
            spec = item.get("spec")
            if not isinstance(metadata, Mapping) or not isinstance(spec, Mapping):
                continue
            uid = metadata.get("name")
            receiver_title = spec.get("title")
            integrations = spec.get("integrations")
            if not isinstance(uid, str) or not isinstance(receiver_title, str):
                continue
            if receiver_title != title or not isinstance(integrations, list):
                continue
            stored = tuple(
                integration
                for integration in integrations
                if isinstance(integration, Mapping)
            )
            return Receiver(uid, receiver_title, stored)
        return None

    def get_alerts(self) -> tuple[Alert, ...]:
        """Read the alert instances currently held by Grafana's Alertmanager."""

        response = self.request("GET", _ALERTS_PATH)
        if not 200 <= response.status < 300:
            raise GrafanaError(
                f"Grafana alert lookup returned HTTP {response.status}.",
                _apply_fix(),
            )
        invalid = GrafanaError("Grafana returned an invalid alert list.", _apply_fix())
        if not isinstance(response.body, list):
            raise invalid

        alerts: list[Alert] = []
        for item in response.body:
            if not isinstance(item, Mapping):
                raise invalid
            labels = item.get("labels")
            annotations = item.get("annotations")
            starts_at = item.get("startsAt")
            status = item.get("status")
            if (
                not isinstance(labels, Mapping)
                or not isinstance(annotations, Mapping)
                or not isinstance(status, Mapping)
            ):
                raise invalid
            state = status.get("state")
            if not isinstance(state, str):
                raise invalid
            silenced_by = status.get("silencedBy")
            alerts.append(
                Alert(
                    _string_pairs(labels),
                    _string_pairs(annotations),
                    starts_at if isinstance(starts_at, str) else "",
                    state,
                    isinstance(silenced_by, list) and bool(silenced_by),
                )
            )
        return tuple(alerts)

    def _silence_response(self, method: str, path: str) -> Response:
        """Preserve the HTTP status when the silence response body is unreadable."""

        try:
            return self.request(method, path)
        except SignInRefused:
            raise
        except GrafanaError as error:
            if error.status is None:
                raise
            return Response(error.status)

    def get_silences(self) -> tuple[Silence, ...]:
        """Read the silences Grafana holds, including those that have expired."""

        response = self._silence_response("GET", _SILENCES_PATH)
        status = response.status
        if not 200 <= status < 300:
            raise GrafanaError(f"Grafana silence lookup returned HTTP {status}.", _apply_fix(), status=status)
        if not isinstance(response.body, list):
            raise GrafanaError("Grafana returned an invalid silence list.", _apply_fix(), status=status)

        silences: list[Silence] = []
        for item in response.body:
            if not isinstance(item, Mapping):
                continue
            silence_id = item.get("id")
            comment = item.get("comment")
            starts_at = item.get("startsAt")
            ends_at = item.get("endsAt")
            matchers = item.get("matchers")
            silence_status = item.get("status")
            state = silence_status.get("state") if isinstance(silence_status, Mapping) else None
            if (
                not isinstance(silence_id, str) or not silence_id.strip()
                or not isinstance(state, str) or not isinstance(comment, str)
                or not isinstance(starts_at, str) or not isinstance(ends_at, str)
                or not isinstance(matchers, list)
            ):
                continue
            alertname = next((
                value for matcher in matchers
                if isinstance(matcher, Mapping)
                and matcher.get("name") == "alertname"
                and matcher.get("isRegex") is False
                and matcher.get("isEqual", True) is True
                and isinstance(value := matcher.get("value"), str)
            ), "")
            silences.append(Silence(silence_id, state, comment, alertname, starts_at, ends_at))
        return tuple(silences)

    def create_silence(
        self,
        alertname: str,
        starts_at: datetime,
        ends_at: datetime,
        comment: str,
        created_by: str,
    ) -> str:
        """Create an equality silence for one alert name and return the confirmed id."""

        if starts_at.utcoffset() is None or ends_at.utcoffset() is None:
            raise GrafanaError(
                "Grafana silence times need a timezone.",
                "Supply a timezone for both silence times.",
            )
        body = {
            "matchers": [{"name": "alertname", "value": alertname, "isRegex": False, "isEqual": True}],
            "startsAt": starts_at.astimezone(UTC).isoformat(),
            "endsAt": ends_at.astimezone(UTC).isoformat(),
            "comment": comment,
            "createdBy": created_by,
        }
        try:
            response = self.request("POST", _SILENCES_PATH, body)
        except SignInRefused:
            raise
        except GrafanaError as exc:
            if exc.status is None:
                raise SilenceCreationUnconfirmed("Grafana silence creation received no HTTP response.") from None
            response = Response(exc.status)

        status = response.status
        if 200 <= status < 300 and isinstance(response.body, Mapping):
            silence_id = response.body.get("silenceID")
            if isinstance(silence_id, str) and silence_id.strip():
                return silence_id
        if 200 <= status < 300 or 500 <= status < 600:
            raise SilenceCreationUnconfirmed(
                f"Grafana silence creation could not be confirmed (HTTP {status}).", status=status,
            )
        raise GrafanaError(f"Grafana silence creation returned HTTP {status}.", status=status)

    def expire_silence(self, silence_id: str) -> None:
        """Expire the identified silence in Grafana."""

        path = f"{_SILENCE_PREFIX}{quote(silence_id, safe='')}"
        status = self._silence_response("DELETE", path).status
        if not 200 <= status < 300:
            raise GrafanaError(f"Grafana silence expiry returned HTTP {status}.", status=status)

    @staticmethod
    def _redact_recipients(text: str, recipients: Sequence[str]) -> str:
        redacted = text
        for recipient in recipients:
            if recipient:
                redacted = redacted.replace(recipient, "<recipient>")
        return redacted

    def test_receiver(
        self,
        receiver: Receiver,
        integration: Mapping[str, object],
        *,
        recipients: Sequence[str] = (),
    ) -> "TestResult":
        """Ask Grafana to exercise one stored receiver integration."""

        if not isinstance(integration.get("version"), str):
            raise GrafanaError(
                "Grafana receiver integration has no version.",
                _apply_fix(),
            )
        settings = integration.get("settings", {})
        if not isinstance(settings, Mapping):
            settings = {}
        secure_fields = integration.get("secureFields", {})
        if not isinstance(secure_fields, Mapping):
            secure_fields = {}
        config = {
            "uid": str(integration.get("uid", "")),
            "type": str(integration.get("type", "")),
            "version": integration["version"],
            "disableResolveMessage": integration.get("disableResolveMessage", False),
            "settings": dict(settings),
            "secureFields": dict(secure_fields),
        }
        body = {
            "integration": config,
            "alert": {
                "labels": {"alertname": "GideonAlertsTest", "class": "page"},
                "annotations": {"summary": "gideon alerts test"},
            },
        }
        response = self.request(
            "POST",
            f"{_RECEIVERS_PATH}/{quote(receiver.uid, safe='')}/test",
            body,
            headers={"Request-Timeout": "30"},
        )
        status: str | None = None
        error: str | None = None
        if isinstance(response.body, Mapping):
            value = response.body.get("status")
            if isinstance(value, str):
                status = value
            for key in ("error", "message"):
                value = response.body.get(key)
                if isinstance(value, str) and value:
                    error = value
                    break
        error_text = self._redact_recipients(
            error or "Grafana receiver test failed.",
            recipients,
        )
        smtp_match = _SMTP_CODE.search(error_text)
        smtp_code = None if smtp_match is None else int(smtp_match.group(0))
        ok = 200 <= response.status < 300 and status == "success"
        return TestResult(
            ok=ok,
            status_code=response.status,
            problem=None if ok else error_text,
            fix=(
                ""
                if ok
                else f"Run {report.command('preflight')}, then correct /etc/gideon/secrets/smtp_password."
            ),
            smtp_code=smtp_code,
        )


@dataclass(frozen=True, slots=True)
class TestResult:
    """The bounded result of a Grafana receiver test."""

    ok: bool
    status_code: int
    problem: str | None = None
    fix: str = ""
    smtp_code: int | None = None


@dataclass(frozen=True, slots=True)
class ReadyResult:
    """The bounded Grafana readiness result."""

    ok: bool
    problem: str | None = None
    fix: str = ""


@dataclass(frozen=True, slots=True)
class Administrator[T]:
    """Grafana access with the password withheld from repr; the bare factory probes readiness."""

    user: str
    password: str = field(repr=False)
    factory: Callable[..., T]

    def client(self) -> T:
        """Open a client with the administrator's credential."""

        return self.factory(credential=(self.user, self.password))


def verify_sign_in(client: Client) -> str | None:
    """Check the administrator's sign-in once without returning response body text."""

    try:
        response = client.request("GET", _USER_PATH)
    except GrafanaError as exc:
        return exc.problem
    if 200 <= response.status < 300:
        return None
    if response.status in _SIGN_IN_REFUSED_STATUSES:
        return _SIGN_IN_REFUSED_PROBLEM
    return f"Grafana sign-in returned HTTP {response.status}."


def wait_ready(
    client: Client,
    *,
    attempts: int,
    sleep: Callable[[float], None],
) -> ReadyResult:
    """Poll Grafana's health endpoint without escaping startup failures."""

    if attempts <= 0:
        return ReadyResult(
            False,
            "Grafana readiness was not attempted.",
            _RETRY_FIX,
        )
    last_problem = "Grafana is not ready."
    last_fix = _RETRY_FIX
    for attempt in range(attempts):
        try:
            response = client.request("GET", _HEALTH_PATH)
            if 200 <= response.status < 300:
                return ReadyResult(True)
            last_problem = f"Grafana health endpoint returned HTTP {response.status}."
            last_fix = _RETRY_FIX
        except (GrafanaError, OSError, http.client.HTTPException) as exc:
            if isinstance(exc, GrafanaError):
                last_problem, last_fix = exc.problem, exc.fix
            else:
                last_problem = "Grafana readiness request failed."
                last_fix = _RETRY_FIX
        if attempt + 1 < attempts:
            sleep(_READY_SLEEP_SECONDS)
    return ReadyResult(False, last_problem, last_fix)


def ingress_client_factory(
    hostname: str, *, ca_path: PathLike, timeout: float = _DEFAULT_TIMEOUT,
) -> Callable[..., Client]:
    """Build clients that reach Grafana through Caddy on loopback."""

    def factory(*, credential: tuple[str, str] | None = None) -> Client:
        return Client(
            "https://127.0.0.1:443/grafana",
            ca_path=ca_path,
            server_hostname=hostname,
            credential=credential,
            timeout=timeout,
        )

    return factory


@overload
def administrator[T](
    host: Host, hostname: str, *, client_factory: Callable[..., T]
) -> Administrator[T] | report.Problem: ...


@overload
def administrator(
    host: Host, hostname: str, *, client_factory: None = None
) -> Administrator[Client] | report.Problem: ...


def administrator[T](
    host: Host, hostname: str, *, client_factory: Callable[..., T] | None = None
) -> Administrator[T] | Administrator[Client] | report.Problem:
    """Read the break-glass administrator's access once without opening a client."""

    secret = secrets.read_secret(host, _ADMIN_SECRET)
    if secret.problem is not None:
        return report.Problem(
            secret.problem, _administrator_secret_fix(missing=secret.missing)
        )
    if secret.value is None or not secret.value.strip():
        return report.Problem(
            f"Secret file is empty: {secrets.secret_path(_ADMIN_SECRET)}.",
            _administrator_secret_fix(missing=False),
        )
    if client_factory is None:
        return Administrator(
            GRAFANA_ADMIN_USER,
            secret.value,
            ingress_client_factory(hostname, ca_path=tls.CA_PATH),
        )
    return Administrator(GRAFANA_ADMIN_USER, secret.value, client_factory)


@dataclass(frozen=True, slots=True)
class BrowserSession:
    """One login, identified by Grafana's active token for the cookie."""

    token_id: int
    cookie: str = field(repr=False)
    attempts: int


def _positive_id(body: object) -> int:
    value = body.get("id") if isinstance(body, dict) else None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise GrafanaError("Grafana returned an invalid session or user id.")
    return value


def _tokens(response: Response) -> list[dict[str, object]]:
    if response.status != 200 or not isinstance(response.body, list):
        raise GrafanaError("Grafana could not list the administrator sessions.")
    for token in response.body:
        _positive_id(token)
    return response.body


def sign_in(admin: Administrator[Client]) -> BrowserSession:
    """Identify the new session with its own cookie before sharing it."""

    client = admin.factory()
    for attempt in (1, 2):
        if attempt == 2:
            time.sleep(15)
        try:
            response = client.request("POST", "/login", {"user": admin.user, "password": admin.password})
        except GrafanaError:
            continue
        if response.status == 200 and response.session_cookie:
            break
        body = response.body if isinstance(response.body, dict) else {}
        message_id = body.get("messageId")
        if message_id in ("password-auth.empty", "password-auth.failed", "password-auth.invalid") or (
            body.get("message") == "Invalid username or password"
        ):
            raise GrafanaError(
                "Grafana refused the break-glass sign-in",
                f"{_administrator_secret_fix(missing=False)} {administrator_rotation_route()}",
            )
        if message_id == "login-attempt.blocked" or body.get("message") == (
            "You have exceeded the number of login attempts for this user. Please try again later."
        ):
            raise GrafanaError(
                "Grafana locked the break-glass sign-in",
                "Wait five minutes for Grafana's login lockout, then rerun the board check.",
            )
    else:
        raise GrafanaError(
            "Grafana sign-in did not finish twice",
            "Wait about a minute after Grafana starts, then retry. "
            f"Run {stack.production_logs_fix('grafana')}. Check the POST /login line."
        )

    cookie = response.session_cookie
    headers = {"Cookie": f"{SESSION_COOKIE}={cookie}"}
    try:
        tokens = _tokens(client.request("GET", "/api/user/auth-tokens", headers=headers))
        active = [_positive_id(token) for token in tokens if token.get("isActive") is True]
        if len(active) != 1:
            raise GrafanaError("Grafana did not identify exactly one active session.")
        return BrowserSession(active[0], cookie, attempt)
    except GrafanaError:
        logout = client.request("GET", "/logout", headers=headers)
        if logout.status not in (302, 303):
            raise GrafanaError("Grafana could not sign out the unidentified session.") from None
        raise


def end_session(admin: Administrator[Client], token_id: int) -> None:
    """Only a successful listing without this id confirms revocation."""

    client = admin.client()
    user = client.request("GET", _USER_PATH)
    if user.status != 200:
        raise GrafanaError("Grafana could not identify the administrator.")
    path = f"/api/admin/users/{_positive_id(user.body)}"
    # A lost reply can still mean that Grafana revoked the token.
    with suppress(GrafanaError):
        client.request("POST", f"{path}/revoke-auth-token", {"authTokenId": token_id})
    tokens = _tokens(client.request("GET", f"{path}/auth-tokens"))
    if any(token["id"] == token_id for token in tokens):
        raise GrafanaError("Grafana still lists the browser session.")
