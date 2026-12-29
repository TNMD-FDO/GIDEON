"""The Open WebUI client, readiness and listing checks, and desired-state syncs."""

import contextlib
import http.server
import json
import os
import subprocess
import threading
import time
import unittest
from collections.abc import Callable, Generator, Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest.mock import call, patch
from urllib.parse import unquote

import yaml  # type: ignore[import-untyped]

from gideon.host.announcements import Announcement
from gideon.host.owui import (
    BannerReadbackMismatch,
    BannerSync,
    BootstrapReport,
    Client,
    CoverageSync,
    Knowledge,
    LiveModelsResult,
    ModelWriteState,
    OwuiError,
    OwuiTimeout,
    Response,
    User,
    _RequestNotSent,
    bootstrap,
    ingress_client_factory,
    list_live_model_ids,
    load_manifest,
    sync_banners,
    sync_legal_coverage,
    verify_live_models,
    wait_ready,
)
from gideon.host.render.owui import (
    BANNER_TIMESTAMP,
    BANNERS_ROUTE,
    BREAK_GLASS,
    EVAL_IDENTITY,
    GENERAL_MODEL_ID,
    LEGAL_COPY_ID,
    LEGAL_PIPE_ID,
    SERVICE_GROUP,
)
from gideon.host.secrets import SECRETS_DIR
from gideon.host.sysio import Command, PathLike

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = ROOT / "tests/fixtures/render/example/open-webui/manifest.yaml"
RENDERED = "/etc/gideon/rendered"
ADMIN_PASSWORD = "admin-pw"
EVAL_PASSWORD = "eval-pw"
ADMIN_KEY = "sk-admin-secret"
EVAL_KEY = "sk-eval-secret"
# What marks a request as the browser's to the frontend's sign-in routes.
_BROWSER_HEADERS = ("Sec-Fetch-Site", "Sec-Fetch-Mode", "Origin", "Referer", "X-WebUI-Client")
_BROWSER_COOKIES = ("token", "refresh_token", "mfa_challenge")
FUNCTION_ID = "fixture-function"
_CAFE = Announcement("moon-cafe", "info", "The moon cafe will close at dusk.", True)
_BAKERY = Announcement("moon-bakery", "warning", "The moon bakery is out of craters.", False)
_STRAY = Announcement("moon-arcade", "success", "The moon arcade has reopened.", True)
_EDITED_TEXT = "The moon cafe will close at dawn."
_COVERAGE = "Covers: Fictitious Harbor Court. Case law as of February 3, 2099."


def live_model_actions(
    model: Mapping[str, object], functions: Sequence[Mapping[str, object]],
) -> list[dict[str, str]]:
    """Surface attached ids for the fake frontend's active Action rows."""

    meta = model.get("meta")
    attached = meta.get("actionIds") if isinstance(meta, Mapping) else None
    if not isinstance(attached, list):
        return []
    active = {
        identifier for row in functions
        if row.get("type") == "action" and row.get("is_active") is True and isinstance(identifier := row.get("id"), str)
    }
    return [{"id": identifier} for identifier in sorted(active.intersection(attached))]


def fixture_function() -> dict[str, object]:
    """A fictitious Function row for the sync read-back checks."""

    return {
        "id": FUNCTION_ID,
        "name": "Fixture Function",
        "type": "filter",
        "content": "class Filter: pass",
        "meta": {"description": "Fixture description"},
        "valves": {},
        "is_active": True,
        "is_global": True,
    }


def banner_row(announcement: Announcement) -> dict[str, object]:
    return {
        "id": announcement.id,
        "type": announcement.level,
        "content": announcement.text,
        "dismissible": announcement.dismissible,
        "timestamp": BANNER_TIMESTAMP,
    }


class FakeHost:
    def __init__(self, files: Mapping[str, str]) -> None:
        self.files = dict(files)
        self.modes: dict[str, int] = {}
        self.owners: dict[str, tuple[int, int]] = {}

    def run(self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        # Minting a key writes a secret, which resolves the service group.
        if tuple(argv) == ("getent", "group", "gideon"):
            return subprocess.CompletedProcess(list(argv), 0, "gideon:x:4242:\n", "")
        raise NotImplementedError

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        self.files[os.fspath(path)] = text
        self.modes[os.fspath(path)] = mode

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.owners[os.fspath(path)] = (uid, gid)

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        raise NotImplementedError

    def geteuid(self) -> int:
        return 0


class Frontend:
    """An in-memory Open WebUI over the routes bootstrap uses."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {
            "u-admin": {"id": "u-admin", "email": BREAK_GLASS.email, "name": BREAK_GLASS.username, "role": "admin", "username": None},
        }
        self.passwords = {BREAK_GLASS.email: ADMIN_PASSWORD}
        self.keys: dict[str, str] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        self.members: dict[str, set[str]] = {}
        self.functions: list[dict[str, Any]] = []
        self.models: list[dict[str, Any]] = []
        self.banners: list[dict[str, object]] = []
        self.calls: list[tuple[str, str]] = []
        self.next_id = 0
        self.swallow_sync = False
        self.swallow_access = False
        self.swallow_banner_set = False
        # The live listing built from a stale cache: General carries a stray attachment.
        self.stale_live_models = False

    def fresh_id(self, prefix: str) -> str:
        self.next_id += 1
        return f"{prefix}-{self.next_id}"

    def user_for(self, credential: str | None) -> dict[str, Any] | None:
        if credential is None:
            return None
        if credential.startswith("sk-"):
            for user_id, key in self.keys.items():
                if key == credential:
                    return self.users[user_id]
            return None
        if credential.startswith("token:"):
            return self.users.get(credential.partition(":")[2])
        return None

    def handle(self, method: str, path: str, body: object | None, credential: str | None) -> Response:
        self.calls.append((method, path))
        route = path.split("?")[0]
        if route == "/ready":
            return Response(200, {"status": True})
        if route == "/api/v1/auths/signin":
            assert isinstance(body, Mapping)
            for candidate in self.users.values():
                if candidate["email"] == body["email"] and self.passwords.get(candidate["email"]) == body["password"]:
                    return Response(200, {"token": f"token:{candidate['id']}", "token_type": "Bearer", **candidate})
            return Response(400, {"detail": "invalid credentials"})
        user = self.user_for(credential)
        if user is None:
            return Response(401, {"detail": "unauthorized"})
        if route == "/api/v1/auths/api_key":
            if user["role"] != "admin" and not any(
                self.groups[group_id]["permissions"].get("features", {}).get("api_keys") for group_id in self.members if user["id"] in self.members[group_id]
            ):
                return Response(403, {"detail": "api keys are not permitted"})
            key = f"sk-{user['id']}-{self.fresh_id('k')}"
            self.keys[user["id"]] = key
            return Response(200, {"api_key": key})
        if (method, route) == ("GET", BANNERS_ROUTE) and user["role"] in {"admin", "user"}:
            return Response(200, list(self.banners))
        if (method, route) == ("GET", "/api/models") and user["role"] in {"admin", "user"}:
            return self.live_models()
        if user["role"] != "admin":
            return Response(401, {"detail": "admin required"})
        if (method, route) == ("POST", BANNERS_ROUTE):
            assert isinstance(body, Mapping)
            assert isinstance(body["banners"], list)
            banners = [{"title": None, **row} for row in body["banners"]]
            if not self.swallow_banner_set:
                self.banners = banners
            return Response(200, banners)
        if route == "/api/v1/users/all":
            return Response(200, {"users": list(self.users.values()), "total": len(self.users)})
        if route == "/api/v1/auths/add":
            assert isinstance(body, Mapping)
            user_id = self.fresh_id("u")
            self.users[user_id] = {"id": user_id, "email": body["email"], "name": body["name"], "role": body["role"], "username": None}
            self.passwords[body["email"]] = body["password"]
            return Response(200, {**self.users[user_id], "token": "unused", "token_type": "Bearer"})
        if route.startswith("/api/v1/users/") and route.endswith("/update"):
            assert isinstance(body, Mapping)
            user_id = route.split("/")[4]
            self.users[user_id]["role"] = body["role"]
            return Response(200, self.users[user_id])
        if route == "/api/v1/groups/":
            return Response(200, [{**group, "member_count": len(self.members[group["id"]])} for group in self.groups.values()])
        if route == "/api/v1/groups/create":
            assert isinstance(body, Mapping)
            group_id = self.fresh_id("g")
            self.groups[group_id] = {"id": group_id, "name": body["name"], "description": body["description"], "permissions": body["permissions"]}
            self.members[group_id] = set()
            return Response(200, self.groups[group_id])
        if route.startswith("/api/v1/groups/id/"):
            parts = route.split("/")
            group_id, action = parts[5], "/".join(parts[6:])
            if group_id not in self.groups:
                return Response(404, {"detail": "not found"})
            if action == "update":
                assert isinstance(body, Mapping)
                self.groups[group_id].update(name=body["name"], permissions=body["permissions"])
                return Response(200, self.groups[group_id])
            if action == "users":
                return Response(200, [self.users[user_id] for user_id in sorted(self.members[group_id])])
            if action == "users/add":
                assert isinstance(body, Mapping)
                self.members[group_id].update(body["user_ids"])
                return Response(200, self.groups[group_id])
            if action == "users/remove":
                assert isinstance(body, Mapping)
                self.members[group_id].difference_update(body["user_ids"])
                return Response(200, self.groups[group_id])
            if action == "delete":
                del self.groups[group_id]
                del self.members[group_id]
                return Response(200, True)
        if route == "/api/v1/functions/":
            return Response(200, list(self.functions))
        if route.startswith("/api/v1/functions/id/"):
            parts = route.split("/")
            identifier = unquote(parts[5])
            function = next((item for item in self.functions if item.get("id") == identifier), None)
            if len(parts) == 7 and parts[6] == "valves":
                return Response(200, (function or {}).get("valves") or {})
            return Response(200, function)
        # The pinned frontend separates preset and base rows: `/list` is the
        # paged preset route and `/base` is the unpaged base route.
        if route == "/api/v1/models/base":
            return Response(200, [model for model in self.models if model.get("base_model_id") is None])
        if route == "/api/v1/functions/sync":
            assert isinstance(body, Mapping)
            if self.swallow_sync:
                return Response(200, [])
            self.functions = list(body["functions"])
            return Response(200, self.functions)
        if route == "/api/v1/models/list":
            page = int(path.partition("page=")[2] or 1)
            presets = [model for model in self.models if model.get("base_model_id") is not None]
            return Response(200, {"items": presets if page == 1 else [], "total": len(presets)})
        if route == "/api/v1/models/sync":
            assert isinstance(body, Mapping)
            if self.swallow_sync:
                return Response(200, [])
            held = {row["id"]: row for row in self.models}
            self.models = [
                {**row, "access_grants": held[row["id"]].get("access_grants", [])}
                if row["id"] in held else row
                for row in deepcopy(body["models"])
            ]
            return Response(200, self.models)
        if (method, route) == ("POST", "/api/v1/models/model/access/update"):
            assert isinstance(body, Mapping)
            model_id = body["id"]
            record = next((row for row in self.models if row["id"] == model_id), None)
            if record is None:
                record = {
                    "id": model_id, "name": body.get("name") or model_id,
                    "meta": {}, "params": {}, "base_model_id": None, "is_active": True,
                }
                if not self.swallow_access:
                    self.models.append(record)
            if not self.swallow_access:
                record["access_grants"] = deepcopy(body["access_grants"])
            return Response(200, record)
        if route == "/api/v1/knowledge/":
            return Response(200, {"items": [], "total": 0})
        return Response(200, "<!doctype html>")

    def live_models(self) -> Response:
        # The merged listing puts the record under `info` without its
        # params, and derives the preset flag from the base id.
        entries: list[dict[str, Any]] = []
        for model in self.models:
            info = {key: value for key, value in model.items() if key != "params"}
            if self.stale_live_models and model["id"] == GENERAL_MODEL_ID and isinstance(info.get("meta"), dict):
                info["meta"] = {
                    **info["meta"],
                    "filterIds": ["stale-filter"],
                }
            entries.append(
                {
                    "id": model["id"],
                    "name": model.get("name"),
                    "object": "model",
                    "preset": model.get("base_model_id") is not None,
                    "info": info,
                    "actions": live_model_actions(info, self.functions),
                }
            )
        return Response(200, {"data": entries})


class FakeClient(Client):
    """The real client with its transport replaced by the in-memory frontend."""

    def __init__(self, frontend: Frontend, *, api_key: str | None = None, token: str | None = None) -> None:
        super().__init__("http://fake", api_key=api_key, token=token)
        self.frontend = frontend

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        credential = self._api_key if self._api_key is not None else self._token
        return self.frontend.handle(method, path, body, credential)


def factory_for(frontend: Frontend):
    def factory(*, api_key: str | None = None, token: str | None = None) -> Client:
        return FakeClient(frontend, api_key=api_key, token=token)

    return factory


def manifest() -> Mapping[str, object]:
    return yaml.safe_load(MANIFEST_PATH.read_text())


def secrets(*, admin_key: bool = False, eval_key: bool = False) -> dict[str, str]:
    files = {
        f"{SECRETS_DIR}/gideon_admin_password": ADMIN_PASSWORD + "\n",
        f"{SECRETS_DIR}/gideon_eval_password": EVAL_PASSWORD + "\n",
    }
    if admin_key:
        files[f"{SECRETS_DIR}/gideon_admin_api_key"] = ADMIN_KEY + "\n"
    if eval_key:
        files[f"{SECRETS_DIR}/gideon_eval_api_key"] = EVAL_KEY + "\n"
    return files


class _Handler(http.server.BaseHTTPRequestHandler):
    ldap_headers: ClassVar[set[str]] = set()
    ldap_cookies: ClassVar[set[str]] = set()
    ldap_reply: ClassVar[Response] = Response(200, {"token": "directory-session"})
    stream_headers: ClassVar[dict[str, str | None]] = {}

    def _reply(self, status: int, payload: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError):
            self.wfile.write(payload)

    def _sse(self, payload: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
            self.wfile.flush()
        except BrokenPipeError:
            pass

    def do_GET(self) -> None:
        if self.path == "/ready":
            self._reply(200, b'{"status": true}')
        elif self.path == "/echo-auth":
            self._reply(200, json.dumps({"authorization": self.headers.get("Authorization")}).encode())
        elif self.path == "/echo-host":
            self._reply(200, json.dumps({"host": self.headers.get("Host")}).encode())
        elif self.path == "/html":
            self._reply(200, b"<!doctype html>", "text/html")
        elif self.path == "/empty":
            self._reply(204, b"")
        elif self.path == "/sse":
            _Handler.stream_headers = {
                "authorization": self.headers.get("Authorization"),
                "host": self.headers.get("Host"),
            }
            self._sse(
                b"data: first\n\n: ignored\n\n\n"
                b"data: second\n\n"
                b"data: third\n\n"
                b"data: [DONE]\n\n"
            )
        elif self.path == "/sse-truncated":
            self._sse(b"data: first\n\ndata: second\n\n")
        elif self.path == "/sse-json":
            self._reply(200, b'{"answer": "json"}')
        elif self.path == "/sse-error":
            self._reply(400, b"body must not appear in the error", "text/plain")
        elif self.path == "/slow":
            time.sleep(1.0)
            self._reply(200, b'{"slow": true}')
        elif self.path == "/sse-stalled":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                self.wfile.write(b"data: first\n\n")
                self.wfile.flush()
                time.sleep(1.0)
                self.wfile.write(b"data: second\n\ndata: [DONE]\n\n")
                self.wfile.flush()
            except BrokenPipeError:
                pass
        else:
            self._reply(404, b'{"detail": "not found"}')

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else None
        if self.path == "/api/v1/auths/ldap":
            _Handler.ldap_headers = {name.lower() for name in self.headers}
            _Handler.ldap_cookies = {
                cookie.partition("=")[0].strip()
                for header in self.headers.get_all("Cookie", [])
                for cookie in header.split(";")
            }
            if body != {"user": "moon-reader", "password": EVAL_PASSWORD}:
                self._reply(400, b"{}")
                return
            reply = _Handler.ldap_reply
            self._reply(reply.status, json.dumps(reply.body).encode())
            return
        self._reply(200, json.dumps({"echo": body, "content_type": self.headers.get("Content-Type")}).encode())

    def log_message(self, format: str, *args: object) -> None:
        return


class ClientOverLoopback(unittest.TestCase):
    server: http.server.HTTPServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def client(self, **kwargs: Any) -> Client:
        return Client(f"http://127.0.0.1:{self.server.server_port}", **kwargs)

    def test_json_round_trip_and_bearer_header(self) -> None:
        response = self.client(api_key="sk-1").request("POST", "/anything", {"a": 1})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, {"echo": {"a": 1}, "content_type": "application/json"})
        self.assertEqual(self.client(api_key="sk-1", token="t").request("GET", "/echo-auth").body, {"authorization": "Bearer sk-1"})
        self.assertEqual(self.client(token="t").request("GET", "/echo-auth").body, {"authorization": "Bearer t"})
        self.assertEqual(self.client().request("GET", "/echo-auth").body, {"authorization": None})

    def test_signin_ldap_posts_directory_credentials_without_browser_markers(self) -> None:
        client = self.client()
        token = client.signin_ldap("moon-reader", EVAL_PASSWORD)
        self.assertEqual(token, "directory-session")
        for name in (*_BROWSER_HEADERS, "Authorization"):
            self.assertNotIn(name.lower(), _Handler.ldap_headers)
        self.assertTrue(_Handler.ldap_cookies.isdisjoint(_BROWSER_COOKIES))
        self.assertNotIn(EVAL_PASSWORD, repr(client))
        self.assertNotIn(token, repr(client))

    def test_signin_ldap_refusal_omits_reply_detail_and_password(self) -> None:
        reply = Response(422, {"detail": "rejected input", "input": EVAL_PASSWORD})
        with patch.object(_Handler, "ldap_reply", reply), self.assertRaises(OwuiError) as ctx:
            self.client().signin_ldap("moon-reader", EVAL_PASSWORD)
        self.assertEqual(ctx.exception.problem, "Open WebUI /api/v1/auths/ldap returned HTTP 422.")
        for private in ("rejected input", EVAL_PASSWORD):
            self.assertNotIn(private, str(ctx.exception))
            self.assertNotIn(private, repr(ctx.exception))

    def test_signin_ldap_requires_a_nonempty_string_token(self) -> None:
        for body in ({}, {"token": 42}, {"token": ""}):
            with self.subTest(body=body), patch.object(_Handler, "ldap_reply", Response(200, body)):
                with self.assertRaises(OwuiError) as ctx:
                    self.client().signin_ldap("moon-reader", EVAL_PASSWORD)
                self.assertEqual(
                    ctx.exception.problem,
                    "Open WebUI returned an invalid response for /api/v1/auths/ldap.",
                )

    def test_host_header_carries_the_site_hostname_the_ingress_routes_by(self) -> None:
        self.assertEqual(self.client(server_hostname="gideon.example.org").request("GET", "/echo-host").body, {"host": "gideon.example.org"})
        self.assertEqual(self.client().request("GET", "/echo-host").body, {"host": f"127.0.0.1:{self.server.server_port}"})

    def test_non_2xx_and_empty_bodies_do_not_raise(self) -> None:
        self.assertEqual(self.client().request("GET", "/missing").status, 404)
        self.assertEqual(self.client().request("GET", "/empty"), Response(204))

    def test_html_where_json_was_expected_is_a_refusal_naming_the_path(self) -> None:
        with self.assertRaises(OwuiError) as ctx:
            self.client().request("GET", "/html")
        self.assertIn("/html", ctx.exception.problem)

    def test_ready_and_wait_ready(self) -> None:
        self.assertTrue(self.client().ready())
        self.assertTrue(wait_ready(self.client(), attempts=1, sleep=lambda _: None).ok)

    def test_connection_refused_is_a_fix_bearing_error(self) -> None:
        with self.assertRaises(OwuiError) as ctx:
            Client("http://127.0.0.1:1").request("GET", "/ready")
        self.assertIn("then retry", ctx.exception.fix)

    def test_request_timeout_names_path_and_client_bound(self) -> None:
        with self.assertRaises(OwuiTimeout) as ctx:
            self.client(timeout=0.05).request("GET", "/slow")
        self.assertIn("/slow", ctx.exception.problem)
        self.assertIn("0.05 seconds", ctx.exception.problem)

    def test_credentials_never_enter_the_response_repr(self) -> None:
        response = self.client(token="t").request("GET", "/echo-auth")
        self.assertNotIn("Bearer", repr(response))

    def test_stream_yields_data_payloads_in_order_and_stops_at_done(self) -> None:
        payloads = list(
            self.client(token="stream-token", server_hostname="gideon.example").stream(
                "GET", "/sse"
            )
        )
        self.assertEqual(payloads, ["first", "second", "third"])
        self.assertEqual(
            _Handler.stream_headers,
            {"authorization": "Bearer stream-token", "host": "gideon.example"},
        )

    def test_stream_requires_done_after_a_truncated_body(self) -> None:
        with self.assertRaises(OwuiError) as ctx:
            list(self.client().stream("GET", "/sse-truncated"))
        self.assertIn("before [DONE]", ctx.exception.problem)
        self.assertIn("then retry", ctx.exception.fix)

    def test_stream_requires_event_stream_content_type(self) -> None:
        with self.assertRaises(OwuiError) as ctx:
            list(self.client().stream("GET", "/sse-json"))
        self.assertIn("content type", ctx.exception.problem)
        self.assertIn("then retry", ctx.exception.fix)

    def test_stream_non_200_reports_status_without_body_text(self) -> None:
        with self.assertRaises(OwuiError) as ctx:
            list(self.client().stream("GET", "/sse-error"))
        self.assertIn("HTTP 400", ctx.exception.problem)
        self.assertNotIn("body must not appear", str(ctx.exception))

    def test_stream_deadline_applies_to_each_read(self) -> None:
        with self.assertRaises(OwuiTimeout) as ctx:
            list(
                self.client(timeout=2.0).stream(
                    "GET",
                    "/sse-stalled",
                    deadline=time.monotonic() + 0.1,
                )
            )
        self.assertIn("timed out", ctx.exception.problem)
        self.assertIn("then retry", ctx.exception.fix)

    def test_stream_deadline_already_expired_before_first_read(self) -> None:
        with self.assertRaises(OwuiTimeout) as ctx:
            list(
                self.client().stream(
                    "GET", "/sse", deadline=10.0, monotonic=lambda: 11.0
                )
            )
        self.assertIn("timed out", ctx.exception.problem)

    def test_stream_consumer_can_stop_early(self) -> None:
        stream = cast(Generator[str, None, None], self.client().stream("GET", "/sse"))
        self.assertEqual(next(stream), "first")
        stream.close()

    def test_client_timeout_bounds_a_slow_response(self) -> None:
        self.assertEqual(self.client(timeout=2.0).request("GET", "/slow").status, 200)
        with self.assertRaises(OwuiError) as ctx:
            self.client(timeout=0.05).request("GET", "/slow")
        self.assertIn("then retry", ctx.exception.fix)

    def test_factory_passes_its_timeout_to_every_client(self) -> None:
        """A turn runs for minutes; apply's default stays the factory's when the keyword is absent."""

        given = ingress_client_factory("gideon.example", ca_path=None, timeout=2.0)(token="t")
        default = ingress_client_factory("gideon.example", ca_path=None)(token="t")
        self.assertEqual(given._timeout, 2.0)
        self.assertEqual(default._timeout, Client("http://fake")._timeout)


class ConnectTimeout(unittest.TestCase):
    def test_connect_timeout_is_a_plain_error_for_requests_and_streams(self) -> None:
        for method in ("request", "stream"):
            with self.subTest(method=method):
                client = Client("http://frontend.invalid", timeout=0.01)
                with (
                    patch("http.client.HTTPConnection.connect", side_effect=TimeoutError),
                    self.assertRaises(OwuiError) as ctx,
                ):
                    if method == "request":
                        client.request("GET", "/ready")
                    else:
                        list(client.stream("GET", "/sse"))
                self.assertNotIsInstance(ctx.exception, OwuiTimeout)


class ClientConstruction(unittest.TestCase):
    def test_invalid_urls_refuse(self) -> None:
        for url in ("ftp://x", "http://", "http://user:pw@host", "http://host/?q=1", "http://host:99999"):
            with self.subTest(url=url), self.assertRaises(OwuiError):
                Client(url)

    def test_role_values_are_validated_client_side(self) -> None:
        client = FakeClient(Frontend(), api_key=ADMIN_KEY)
        with self.assertRaises(OwuiError):
            client.update_role("u-admin", "superuser")


class BrowserReadOracle(unittest.TestCase):
    def setUp(self) -> None:
        self.client = Client("http://fake", token="example-session")
        transport = patch.object(self.client, "request")
        self.request = transport.start()
        self.addCleanup(transport.stop)

    def test_direct_read_permits_only_json_identifying_the_requested_base(self) -> None:
        self.request.return_value = Response(200, {"id": "example id", "name": "private"}, "application/json")
        self.assertTrue(self.client.knowledge_read("example id"))
        self.request.assert_called_once_with("GET", "/api/v1/knowledge/example%20id")
        for reply in (
            Response(200, {"id": "other"}, "application/json"),
            Response(200, {"id": "private"}, "text/html"),
            Response(200, {"id": "private"}),
            Response(200, [], "application/json"),
            Response(200, {"items": []}, "application/json"),
            Response(404, {"detail": "private"}),
            Response(401, {"detail": "401 Unauthorized"}),
            Response(401, {"detail": "Not authenticated"}),
            Response(403, {"detail": "private"}),
        ):
            with self.subTest(reply=reply):
                self.request.return_value = reply
                with self.assertRaises(OwuiError) as caught:
                    self.client.knowledge_read("private")
                self.assertNotIn("private", str(caught.exception))

    def test_direct_read_recognizes_only_the_pinned_prohibition(self) -> None:
        detail = "You do not have permission to access this resource. Please contact your administrator for assistance."
        self.request.return_value = Response(401, {"detail": detail}, "application/json")
        self.assertFalse(self.client.knowledge_read("example"))
        for status, message in ((401, detail + " "), (404, detail), (500, detail)):
            self.request.return_value = Response(status, {"detail": message}, "application/json")
            with self.assertRaises(OwuiError):
                self.client.knowledge_read("example")

    def test_session_user_excludes_echoed_token_and_refuses_invalid_sessions(self) -> None:
        user = {"id": "one", "name": "Example", "role": "user", "email": "sample@example.test"}
        self.request.return_value = Response(200, {**user, "token": "private"}, "application/json")
        self.assertEqual(self.client.session_user(), User(**user))
        self.request.assert_called_once_with("GET", "/api/v1/auths/")
        for answer in (Response(401, user), Response(200, user, "text/html"), Response(200, {}, "application/json")):
            with self.subTest(answer=answer):
                self.request.return_value = answer
                with self.assertRaises(OwuiError):
                    self.client.session_user()


class WholeListings(unittest.TestCase):
    USER = {"id": "fictional-user", "name": "Sample", "email": "sample@example.test", "role": "user"}
    KB = {"id": "fictional-kb", "name": "Example", "user_id": USER["id"]}
    USERS = "/api/v1/users/all"
    FIRST = "/api/v1/knowledge/?page=1"
    SECOND = "/api/v1/knowledge/?page=2"
    THIRD = "/api/v1/knowledge/?page=3"

    def setUp(self) -> None:
        self.client = Client("http://fake")
        transport = patch.object(self.client, "request")
        self.request = transport.start()
        self.addCleanup(transport.stop)

    def replies(self, *pages: object) -> None:
        self.request.reset_mock()
        self.request.side_effect = [Response(200, page) for page in pages]

    def assert_reads(self, *paths: str) -> None:
        self.assertEqual(self.request.call_args_list, [call("GET", path, None) for path in paths])

    def assert_refusal(self, read: Callable[[], object], count: int, total: int | None) -> None:
        with self.assertRaises(OwuiError) as caught:
            read()
        error = caught.exception
        self.assertIn(f"{count} distinct ids", error.problem)
        self.assertIn(f"reported total {total if total is not None else 'unavailable'}", error.problem)
        self.assertIn("Open WebUI", error.fix)
        for private in (self.USER["id"], self.USER["name"], self.USER["email"], self.KB["id"], self.KB["name"]):
            self.assertNotIn(private, error.problem + error.fix)

    def test_whole_user_list_returns_each_agreeing_id_once(self) -> None:
        self.replies({"users": [self.USER, {**self.USER, "ignored": True}], "total": 1})
        self.assertEqual(self.client.users_all(), (User(**self.USER),))
        self.assert_reads(self.USERS)

    def test_short_user_list_is_whole_on_the_second_read(self) -> None:
        other = {**self.USER, "id": "fixture-other"}
        self.replies({"users": [self.USER], "total": 2}, {"users": [self.USER, other], "total": 2})
        self.assertEqual(self.client.users_all(), (User(**self.USER), User(**other)))
        self.assert_reads(self.USERS, self.USERS)

    def test_short_user_list_twice_refuses_with_counts_alone(self) -> None:
        short = {"users": [self.USER, self.USER], "total": 2}
        self.replies(short, short)
        self.assert_refusal(self.client.users_all, 1, 2)
        self.assert_reads(self.USERS, self.USERS)

    def test_users_without_a_total_are_refused(self) -> None:
        page = {"users": [self.USER]}
        self.replies(page, page)
        self.assert_refusal(self.client.users_all, 1, None)
        self.assert_reads(self.USERS, self.USERS)

    def test_repeated_user_with_a_different_role_address_or_name_is_refused(self) -> None:
        for change in ({"role": "pending"}, {"email": "other@example.test"}, {"name": "Other"}):
            with self.subTest(change=change):
                page = {"users": [self.USER, {**self.USER, **change}], "total": 1}
                self.replies(page, page)
                self.assert_refusal(self.client.users_all, 1, 1)
                self.assert_reads(self.USERS, self.USERS)

    def test_whole_knowledge_list_matches_every_pages_total(self) -> None:
        other = {**self.KB, "id": "another-kb"}
        self.replies({"items": [self.KB], "total": 2}, {"items": [other], "total": 2}, {"items": [], "total": 2})
        self.assertEqual(self.client.knowledge_all(), (Knowledge(**self.KB), Knowledge(**other)))
        self.assert_reads(self.FIRST, self.SECOND, self.THIRD)

    def test_knowledge_list_that_shrinks_mid_walk_is_read_again(self) -> None:
        # A row deleted after page one shifts a surviving row onto it, so the
        # walk's distinct ids meet the shrunken last total while one is missed.
        deleted = {**self.KB, "id": "deleted-kb"}
        survivor = {**self.KB, "id": "survivor-kb"}
        self.replies(
            {"items": [self.KB, deleted], "total": 3}, {"items": [], "total": 2},
            {"items": [self.KB, survivor], "total": 2}, {"items": [], "total": 2},
        )
        self.assertEqual(self.client.knowledge_all(), (Knowledge(**self.KB), Knowledge(**survivor)))
        self.assert_reads(self.FIRST, self.SECOND, self.FIRST, self.SECOND)

    def test_knowledge_list_whose_total_moves_twice_is_refused(self) -> None:
        pages = ({"items": [self.KB, {**self.KB, "id": "deleted-kb"}], "total": 3}, {"items": [], "total": 2})
        self.replies(*pages, *pages)
        with self.assertRaises(OwuiError) as caught:
            self.client.knowledge_all()
        self.assertIn("the total moved during the walk", caught.exception.problem)
        self.assert_reads(self.FIRST, self.SECOND, self.FIRST, self.SECOND)

    def test_short_knowledge_list_is_whole_on_a_fresh_walk(self) -> None:
        other = {**self.KB, "id": "replacement-kb"}
        self.replies(
            {"items": [self.KB], "total": 1}, {"items": [], "total": 2},
            {"items": [other], "total": 1}, {"items": [], "total": 1},
        )
        self.assertEqual(self.client.knowledge_all(), (Knowledge(**other),))
        self.assert_reads(self.FIRST, self.SECOND, self.FIRST, self.SECOND)

    def test_short_knowledge_list_twice_refuses_with_counts_alone(self) -> None:
        pages = ({"items": [self.KB], "total": 1}, {"items": [], "total": 3})
        self.replies(*pages, *pages)
        self.assert_refusal(self.client.knowledge_all, 1, 3)
        self.assert_reads(self.FIRST, self.SECOND, self.FIRST, self.SECOND)

    def test_knowledge_without_a_total_on_any_page_is_refused(self) -> None:
        for missing in (0, 1):
            with self.subTest(missing=missing):
                pages = [{"items": [self.KB], "total": 1}, {"items": [], "total": 1}]
                del pages[missing]["total"]
                self.replies(*pages, *pages)
                self.assert_refusal(self.client.knowledge_all, 1, 1 if missing == 0 else None)
                self.assert_reads(self.FIRST, self.SECOND, self.FIRST, self.SECOND)

    def test_empty_first_page_with_zero_total_is_whole(self) -> None:
        self.replies({"items": [], "total": 0})
        self.assertEqual(self.client.knowledge_all(), ())
        self.assert_reads(self.FIRST)

    def test_empty_first_page_with_positive_total_is_retried_then_refused(self) -> None:
        empty = {"items": [], "total": 1}
        self.replies(empty, empty)
        self.assert_refusal(self.client.knowledge_all, 0, 1)
        self.assert_reads(self.FIRST, self.FIRST)

    def test_repeated_knowledge_across_pages_with_the_same_owner_is_returned_once(self) -> None:
        page = {"items": [self.KB], "total": 1}
        self.replies(page, page, {"items": [], "total": 1})
        self.assertEqual(self.client.knowledge_all(), (Knowledge(**self.KB),))
        self.assert_reads(self.FIRST, self.SECOND, self.THIRD)

    def test_repeated_knowledge_with_a_different_owner_is_retried_then_refused(self) -> None:
        pages = (
            {"items": [self.KB], "total": 1},
            {"items": [{**self.KB, "user_id": "other-owner"}], "total": 1},
            {"items": [], "total": 1},
        )
        self.replies(*pages, *pages)
        self.assert_refusal(self.client.knowledge_all, 1, 1)
        self.assert_reads(self.FIRST, self.SECOND, self.THIRD, self.FIRST, self.SECOND, self.THIRD)

    def test_non_integer_totals_are_refused_without_echoing_the_value(self) -> None:
        for total in (True, 1.0, self.USER["id"], -1):
            with self.subTest(total=total):
                page = {"users": [self.USER], "total": total}
                self.replies(page, page)
                self.assert_refusal(self.client.users_all, 1, None)
                self.assert_reads(self.USERS, self.USERS)


class WaitReady(unittest.TestCase):
    def test_polls_until_ready_with_the_injected_sleep(self) -> None:
        answers = iter([Response(503), Response(200, {"status": False}), Response(200, {"status": True})])

        class Flaky:
            def request(self, method: str, path: str, body: object | None = None) -> Response:
                return next(answers)

        slept: list[float] = []
        result = wait_ready(Flaky(), attempts=5, sleep=slept.append)  # type: ignore[arg-type]
        self.assertTrue(result.ok)
        self.assertEqual(len(slept), 2)

    def test_gives_up_with_the_last_problem(self) -> None:
        class Down:
            def request(self, method: str, path: str, body: object | None = None) -> Response:
                raise OwuiError("Open WebUI request failed for /ready.")

        result = wait_ready(Down(), attempts=2, sleep=lambda _: None)  # type: ignore[arg-type]
        self.assertFalse(result.ok)
        self.assertIn("/ready", result.problem or "")


class LiveModels(unittest.TestCase):
    """Verify the live listing visible to the evaluation identity."""

    def setUp(self) -> None:
        self.frontend = Frontend()
        self.frontend.users["u-eval"] = {"id": "u-eval", "email": EVAL_IDENTITY.email, "role": "user"}
        self.frontend.keys.update({"u-admin": ADMIN_KEY, "u-eval": EVAL_KEY})
        self.host = FakeHost(secrets(admin_key=True, eval_key=True))
        self.manifest = manifest()
        models = self.manifest["models"]
        assert isinstance(models, list)
        self.frontend.models = models
        self.legal_only = [model for model in models if model["id"] == LEGAL_PIPE_ID]
        self.key_path = SECRETS_DIR / "gideon_eval_api_key"
        self.missing_key_fix = "Run the fixture's converge to mint the key."
        self.now = 0.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def verify(self, desired: Mapping[str, object]) -> LiveModelsResult:
        return verify_live_models(
            self.host, factory_for(self.frontend), desired,
            sleep=self.sleep, missing_key_fix=self.missing_key_fix, clock=lambda: self.now,
        )

    def test_public_read_returns_the_signed_in_listing_ids(self) -> None:
        client = FakeClient(self.frontend, token="token:u-eval")
        self.assertEqual(
            list_live_model_ids(client), tuple(model["id"] for model in self.frontend.models),
        )
        self.assertEqual(self.frontend.calls, [("GET", "/api/models")])

    def test_public_read_refuses_malformed_listings(self) -> None:
        client = FakeClient(self.frontend, api_key=EVAL_KEY)
        bodies: tuple[object, ...] = ([], {}, {"data": {}}, {"data": [None]}, {"data": [{"id": 123}]})
        for body in bodies:
            with (
                self.subTest(body=body),
                patch.object(self.frontend, "live_models", return_value=Response(200, body)),
                self.assertRaisesRegex(OwuiError, "invalid response for /api/models"),
            ):
                list_live_model_ids(client)

    def test_retries_a_legal_only_listing_with_the_eval_key(self) -> None:
        full = self.frontend.live_models()
        self.frontend.models = self.legal_only
        absent = self.frontend.live_models()
        with (
            patch.object(self.frontend, "live_models", side_effect=(absent, full)),
            patch.object(self.frontend, "handle", wraps=self.frontend.handle) as handle,
            patch.object(self.host, "read_text", wraps=self.host.read_text) as read,
        ):
            result = self.verify(self.manifest)
        self.assertEqual(result, LiveModelsResult(True, True, GENERAL_MODEL_ID, 2))
        self.assertEqual(self.sleeps, [2.0])
        read.assert_called_once_with(self.key_path)
        self.assertEqual(
            [call.args for call in handle.call_args_list], [("GET", "/api/models", None, EVAL_KEY)] * 2,
        )

    def test_retries_a_failed_request(self) -> None:
        full = self.frontend.live_models()
        with patch.object(self.frontend, "live_models", side_effect=(Response(503), full)):
            result = self.verify(self.manifest)
        self.assertEqual(result, LiveModelsResult(True, True, GENERAL_MODEL_ID, 2))
        self.assertEqual(self.sleeps, [2.0])

    def test_absent_id_exhausts_the_deadline_with_a_short_last_sleep(self) -> None:
        self.frontend.models = self.legal_only
        absent = self.frontend.live_models()
        starts: list[float] = []

        def listing() -> Response:
            starts.append(self.now)
            if len(starts) == 1:
                self.now += 1.0
            return absent

        with patch.object(self.frontend, "live_models", side_effect=listing):
            result = self.verify(self.manifest)
        self.assertTrue(result.required)
        self.assertFalse(result.ok)
        self.assertEqual(result.model_id, GENERAL_MODEL_ID)
        self.assertEqual(starts, [0.0, *range(3, 60, 2)])
        self.assertEqual(result.readings, len(starts))
        self.assertEqual(self.sleeps, [2.0] * (result.readings - 1) + [1.0])
        self.assertEqual(self.now, 60.0)
        self.assertEqual(
            result.problem,
            f"Open WebUI live model listing /api/models did not show {GENERAL_MODEL_ID} after {len(starts)} readings.",
        )
        self.assertEqual(result.fix, "")

    def test_an_in_flight_request_can_finish_past_the_deadline(self) -> None:
        def failed_listing() -> Response:
            self.now += 61.0
            return Response(503, {"detail": f"Fictitious error echoing {EVAL_KEY} and {ADMIN_KEY}"})

        with patch.object(self.frontend, "live_models", side_effect=failed_listing):
            result = self.verify(self.manifest)
        self.assertTrue(result.required)
        self.assertFalse(result.ok)
        self.assertEqual(result.readings, 1)
        self.assertEqual(self.frontend.calls, [("GET", "/api/models")])
        self.assertEqual(self.sleeps, [])
        self.assertIn(f"{GENERAL_MODEL_ID} after 1 reading.", result.problem or "")
        self.assertIn("/api/models returned HTTP 503", result.problem or "")
        self.assertEqual(result.fix, "")
        for key in (EVAL_KEY, ADMIN_KEY):
            self.assertNotIn(key, result.problem or "")
            self.assertNotIn(key, repr(result))

    def test_manifest_without_general_skips_the_secret_and_listing(self) -> None:
        manifests: tuple[Mapping[str, object], ...] = ({}, {"models": []}, {"models": self.legal_only})
        for desired in manifests:
            with self.subTest(desired=desired), patch.object(self.host, "read_text") as read:
                self.assertEqual(self.verify(desired), LiveModelsResult(False, True))
                read.assert_not_called()
        self.assertEqual(self.frontend.calls, [])
        self.assertEqual(self.sleeps, [])

    def test_malformed_manifest_refuses_in_bootstraps_wording(self) -> None:
        for models, detail in ((None, "models are invalid"), ([{"id": 123}], "models has an invalid id")):
            with self.subTest(models=models), patch.object(self.host, "read_text") as read:
                result = self.verify({"models": models})
                self.assertFalse(result.ok)
                self.assertEqual(result.problem, f"manifest: Open WebUI manifest {detail}.")
                self.assertIn("manifest.yaml", result.fix)
                read.assert_not_called()
        self.assertEqual(self.frontend.calls, [])

    def test_missing_key_refuses_with_the_callers_fix(self) -> None:
        del self.host.files[str(self.key_path)]
        result = self.verify(self.manifest)
        self.assertEqual(result, LiveModelsResult(
            True, False, GENERAL_MODEL_ID, problem=f"Secret file is missing: {self.key_path}.",
            fix=self.missing_key_fix,
        ))
        self.assertEqual(self.frontend.calls, [])
        self.assertEqual(self.sleeps, [])

    def test_unreadable_or_malformed_key_preserves_the_secret_refusal(self) -> None:
        for error, detail in (
            (PermissionError("access denied"), f"Secret file is unreadable: {self.key_path} (access denied)."),
            (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), f"Secret file is not valid UTF-8: {self.key_path}."),
        ):
            with self.subTest(error=error), patch.object(self.host, "read_text", side_effect=error):
                result = self.verify(self.manifest)
                self.assertEqual(result, LiveModelsResult(
                    True, False, GENERAL_MODEL_ID, problem=detail, fix="Correct the secret file, then retry.",
                ))
        self.assertEqual(self.frontend.calls, [])
        self.assertEqual(self.sleeps, [])

    def test_malformed_key_content_refuses_before_any_request(self) -> None:
        for content in ("\n", f"{EVAL_KEY}\nunexpected second line\n"):
            with self.subTest(content=content):
                self.host.files[str(self.key_path)] = content
                result = self.verify(self.manifest)
                self.assertFalse(result.ok)
                self.assertIn(str(self.key_path), result.problem or "")
                self.assertEqual(result.fix, f"Correct {self.key_path}, then retry.")
                self.assertNotIn(EVAL_KEY, repr(result))
        self.assertEqual(self.frontend.calls, [])
        self.assertEqual(self.sleeps, [])


class Banners(unittest.TestCase):
    def setUp(self) -> None:
        self.frontend = Frontend()
        self.frontend.keys["u-admin"] = ADMIN_KEY
        self.client = FakeClient(self.frontend, api_key=ADMIN_KEY)

    def test_banner_requests_round_trip_the_list(self) -> None:
        row = banner_row(_CAFE)
        stored = [{"title": None, **row}]
        self.assertEqual(self.client.set_banners((row,)), stored)
        self.assertEqual(self.client.banners(), stored)
        self.assertEqual(self.frontend.calls, [("POST", BANNERS_ROUTE), ("GET", BANNERS_ROUTE)])

    def test_malformed_banner_responses_refuse_without_echoing_the_body(self) -> None:
        for operation in (self.client.banners, lambda: self.client.set_banners(())):
            for payload in ({"detail": _EDITED_TEXT}, [_EDITED_TEXT]):
                with self.subTest(operation=operation, payload=payload):
                    with (
                        patch.object(self.client, "request", return_value=Response(200, payload)),
                        self.assertRaisesRegex(OwuiError, "invalid response") as raised,
                    ):
                        operation()
                    self.assertIn(BANNERS_ROUTE, raised.exception.problem)
                    self.assertNotIn(_EDITED_TEXT, raised.exception.problem)

    def test_matching_list_only_reads(self) -> None:
        self.frontend.banners = [{**banner_row(_CAFE), "title": "Moon cafe notice"}]
        self.assertEqual(sync_banners(self.client, (_CAFE,)), BannerSync())
        self.assertEqual(self.frontend.calls, [("GET", BANNERS_ROUTE)])

    def test_adds_a_missing_banner_and_posts_only_the_five_fields(self) -> None:
        row = banner_row(_CAFE)
        with patch.object(self.client, "request", wraps=self.client.request) as request:
            self.assertEqual(sync_banners(self.client, (_CAFE,)), BannerSync(added=(_CAFE.id,)))
        request.assert_any_call("POST", BANNERS_ROUTE, {"banners": [row]})
        self.assertEqual(self.frontend.banners, [{"title": None, **row}])
        self.assertEqual(
            self.frontend.calls,
            [("GET", BANNERS_ROUTE), ("POST", BANNERS_ROUTE), ("GET", BANNERS_ROUTE)],
        )

    def test_removes_stray_and_unidentified_banners(self) -> None:
        private_id = "Call the moon clinic\nabout the crater"
        for bad_id, label in (
            ({}, "(no id)"),
            ({"id": 3}, "(no id)"),
            ({"id": private_id}, "(malformed id)"),
            ({"id": "Moon-Arcade"}, "(malformed id)"),
        ):
            with self.subTest(bad_id=bad_id):
                self.frontend.banners = [banner_row(_STRAY), {"content": _EDITED_TEXT, **bad_id}]
                changes = sync_banners(self.client, ())
                self.assertEqual(changes, BannerSync(removed=(_STRAY.id, label)))
                self.assertNotIn(private_id, repr(changes))
                self.assertEqual(self.frontend.banners, [])

    def test_a_malformed_id_reaches_no_read_back_refusal(self) -> None:
        private_id = "Call the moon clinic\nabout the crater"
        self.frontend.banners = [{**banner_row(_CAFE), "id": private_id}]
        self.frontend.swallow_banner_set = True
        with self.assertRaisesRegex(OwuiError, "'\\(malformed id\\)' \\(id\\)") as raised:
            sync_banners(self.client, ())
        self.assertNotIn("moon clinic", str(raised.exception))

    def test_replaces_an_edited_banner(self) -> None:
        self.frontend.banners = [{**banner_row(_CAFE), "content": _EDITED_TEXT}]
        self.assertEqual(sync_banners(self.client, (_CAFE,)), BannerSync(replaced=(_CAFE.id,)))
        self.assertEqual(self.frontend.banners[0]["content"], _CAFE.text)

    def test_an_addition_in_front_leaves_later_banners_unreplaced(self) -> None:
        self.frontend.banners = [banner_row(_CAFE)]
        self.assertEqual(
            sync_banners(self.client, (_BAKERY, _CAFE)), BannerSync(added=(_BAKERY.id,))
        )
        self.assertEqual([row["id"] for row in self.frontend.banners], [_BAKERY.id, _CAFE.id])

    def test_reordering_reports_the_moved_ids_as_replaced(self) -> None:
        self.frontend.banners = [banner_row(_BAKERY), banner_row(_CAFE)]
        self.assertEqual(
            sync_banners(self.client, (_CAFE, _BAKERY)), BannerSync(replaced=(_CAFE.id, _BAKERY.id))
        )
        self.assertEqual([row["id"] for row in self.frontend.banners], [_CAFE.id, _BAKERY.id])

    def test_swallowed_set_read_back_names_the_ids_and_fields_without_values(self) -> None:
        self.frontend.banners = [
            banner_row(_STRAY),
            {
                **banner_row(_CAFE),
                "type": _BAKERY.level,
                "content": _EDITED_TEXT,
                "dismissible": _BAKERY.dismissible,
                "timestamp": BANNER_TIMESTAMP + 1,
            },
            {"content": _EDITED_TEXT},
        ]
        self.frontend.swallow_banner_set = True
        with self.assertRaisesRegex(OwuiError, "read-back differs") as raised:
            sync_banners(self.client, (_CAFE, _BAKERY))
        self.assertIsInstance(raised.exception, BannerReadbackMismatch)
        self.assertEqual(
            self.frontend.calls,
            [("GET", BANNERS_ROUTE), ("POST", BANNERS_ROUTE), ("GET", BANNERS_ROUTE)],
        )
        problem = raised.exception.problem
        self.assertIn(f"{_CAFE.id!r} (type, content, dismissible, timestamp)", problem)
        for identifier in (_BAKERY.id, _STRAY.id, "(no id)"):
            self.assertIn(f"{identifier!r} (id)", problem)
        for text in (_CAFE.text, _BAKERY.text, _STRAY.text, _EDITED_TEXT):
            self.assertNotIn(text, str(raised.exception))
            self.assertNotIn(text, raised.exception.fix)

    def test_duplicate_ids_refuse_before_any_request(self) -> None:
        duplicate = Announcement(_CAFE.id, _CAFE.level, _EDITED_TEXT, _CAFE.dismissible)
        with self.assertRaisesRegex(ValueError, "must be unique") as raised:
            sync_banners(self.client, (_CAFE, duplicate))
        self.assertEqual(self.frontend.calls, [])
        self.assertIn(_CAFE.id, str(raised.exception))
        self.assertNotIn(_CAFE.text, str(raised.exception))
        self.assertNotIn(duplicate.text, str(raised.exception))


class Bootstrap(unittest.TestCase):
    def run_bootstrap(self, frontend: Frontend, host: FakeHost):
        return bootstrap(host, factory_for(frontend), manifest(), rendered_dir=RENDERED)

    def _assert_models_match_manifest(self, frontend: Frontend, *, legal_coverage: str | None = None) -> None:
        models = manifest()["models"]
        assert isinstance(models, list)
        general, legal = models
        group_ids = {group["name"]: group["id"] for group in frontend.groups.values()}
        grant_form, = general["access_grants"]
        legal_grants = [
            {
                **grant_form,
                "resource_id": legal["id"],
                "principal_type": grant["principal_type"],
                "principal_id": group_ids[grant["group"]],
                "permission": grant["permission"],
            }
            for grant in legal["access_grants"]
        ]
        expected_legal = {**legal, "access_grants": legal_grants}
        if legal_coverage is not None:
            meta = legal["meta"]
            expected_legal["meta"] = {**meta, "description": f"{meta['description']} {legal_coverage}"}
        self.assertEqual(frontend.models, [general, expected_legal])

    def test_first_run_converges_everything_and_mints_both_keys(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report.created_groups, ("GIDEON-Users", "GIDEON-Admins", SERVICE_GROUP))
        self.assertEqual(report.minted, ("gideon_admin_api_key", "gideon_eval_api_key"))
        for name in report.minted:
            path = f"{SECRETS_DIR}/{name}"
            self.assertEqual(host.modes[path], 0o440)
            self.assertTrue(host.files[path].startswith("sk-"))
        names = {group["name"]: group for group in frontend.groups.values()}
        self.assertTrue(names[SERVICE_GROUP]["permissions"]["features"]["api_keys"])
        self.assertFalse(names["GIDEON-Users"]["permissions"]["features"]["api_keys"])
        eval_user = next(user for user in frontend.users.values() if user["email"] == EVAL_IDENTITY.email)
        self.assertEqual(eval_user["role"], "user")
        service_id = names[SERVICE_GROUP]["id"]
        self.assertEqual(frontend.members[service_id], {eval_user["id"]})
        # Only the eval identity holds a key besides the admin, and it was minted after its membership.
        self.assertEqual(set(frontend.keys), {"u-admin", eval_user["id"]})
        add_index = frontend.calls.index(("POST", f"/api/v1/groups/id/{service_id}/users/add"))
        mint_indexes = [index for index, call in enumerate(frontend.calls) if call == ("POST", "/api/v1/auths/api_key")]
        self.assertLess(add_index, mint_indexes[-1])
        self._assert_models_match_manifest(frontend)

    def test_access_writes_follow_the_sync_id_check_and_precede_field_read_back(self) -> None:
        frontend = Frontend()
        handle = frontend.handle
        synced: list[dict[str, Any]] = []
        writes: list[object] = []
        access = ("POST", "/api/v1/models/model/access/update")

        def capture(method: str, path: str, body: object | None, credential: str | None) -> Response:
            if path == "/api/v1/models/sync":
                assert isinstance(body, Mapping)
                synced.extend(deepcopy(body["models"]))
            if (method, path) == access:
                writes.append(deepcopy(body))
            return handle(method, path, body, credential)

        with patch.object(frontend, "handle", side_effect=capture):
            report = self.run_bootstrap(frontend, FakeHost(secrets()))
        self.assertTrue(report.ok, report.problem)
        self._assert_models_match_manifest(frontend)
        self.assertEqual(synced, frontend.models)
        self.assertEqual(writes, [
            {key: model[key] for key in ("id", "name", "access_grants")} for model in synced
        ])
        listing = [("GET", "/api/v1/models/list?page=1"), ("GET", "/api/v1/models/base")]
        sync = ("POST", "/api/v1/models/sync")
        self.assertEqual(frontend.calls[frontend.calls.index(sync):], [
            sync, *listing, *([access] * len(synced)), *listing, ("GET", "/api/models"),
        ])

    def test_bootstrap_replaces_a_legal_groups_old_id_in_the_grants(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        legal = next(row for row in frontend.models if row["id"] == LEGAL_PIPE_ID)
        old_id = legal["access_grants"][0]["principal_id"]
        new_id = frontend.fresh_id("group")
        frontend.groups[new_id] = {**frontend.groups.pop(old_id), "id": new_id}
        frontend.members[new_id] = frontend.members.pop(old_id)

        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self._assert_models_match_manifest(frontend)

    def test_bootstrap_restores_grants_cleared_by_hand(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        for row in frontend.models:
            row["access_grants"] = []

        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self._assert_models_match_manifest(frontend)

    def test_second_run_reports_nothing(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report, type(report)())
        self._assert_models_match_manifest(frontend)

    def test_legal_coverage_appends_to_the_manifest_description_on_each_run(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        desired = manifest()
        original = deepcopy(desired)

        first = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED, legal_coverage=_COVERAGE)
        self.assertTrue(first.ok, first.problem)
        self._assert_models_match_manifest(frontend, legal_coverage=_COVERAGE)

        second = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED, legal_coverage=_COVERAGE)
        self.assertEqual(second, type(second)())
        self._assert_models_match_manifest(frontend, legal_coverage=_COVERAGE)
        self.assertEqual(desired, original)

        cleared = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertTrue(cleared.ok, cleared.problem)
        self._assert_models_match_manifest(frontend)

    def test_legal_coverage_restores_a_hand_edited_description(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        desired = manifest()
        first = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED, legal_coverage=_COVERAGE)
        self.assertTrue(first.ok, first.problem)
        legal = next(model for model in frontend.models if model["id"] == LEGAL_PIPE_ID)
        legal["meta"]["description"] = "Fictitious hand-edited Legal description."

        corrected = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED, legal_coverage=_COVERAGE)
        self.assertTrue(corrected.ok, corrected.problem)
        self._assert_models_match_manifest(frontend, legal_coverage=_COVERAGE)

    def test_stale_legal_coverage_read_back_names_the_description_field(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        frontend.swallow_sync = True

        refused = bootstrap(host, factory_for(frontend), manifest(), rendered_dir=RENDERED, legal_coverage=_COVERAGE)
        self.assertFalse(refused.ok)
        self.assertEqual(
            refused.problem,
            f"models sync: Open WebUI models sync read-back: model {LEGAL_PIPE_ID} field meta.description differs.",
        )
        self.assertIn("logs open-webui", refused.fix)
        self._assert_models_match_manifest(frontend)

    def test_group_grant_already_in_wire_form_passes_through(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        group_id = next(group["id"] for group in frontend.groups.values() if group["name"] == SERVICE_GROUP)
        desired = manifest()
        models = desired["models"]
        assert isinstance(models, list)
        general = next(model for model in models if model["id"] == GENERAL_MODEL_ID)
        public_grant, = general["access_grants"]
        wire_grant = {
            **public_grant,
            "id": "fictitious-existing-grant-id",
            "principal_type": "group",
            "principal_id": group_id,
        }
        general["access_grants"].append(wire_grant)
        expected = deepcopy(general)
        report = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertTrue(report.ok, report.problem)
        stored = next(model for model in frontend.models if model["id"] == GENERAL_MODEL_ID)
        self.assertEqual(stored, expected)

    def test_group_outside_manifest_refuses_before_any_request(self) -> None:
        unknown_group = "Fictitious Unmanaged Group"
        for already_present in (False, True):
            with self.subTest(already_present=already_present):
                frontend = Frontend()
                if already_present:
                    group_id = frontend.fresh_id("g")
                    frontend.groups[group_id] = {"id": group_id, "name": unknown_group, "permissions": {}}
                    frontend.members[group_id] = set()
                desired = manifest()
                models = desired["models"]
                assert isinstance(models, list)
                legal = next(model for model in models if model["id"] == LEGAL_PIPE_ID)
                legal["access_grants"][0]["group"] = unknown_group
                report = bootstrap(FakeHost(secrets()), factory_for(frontend), desired, rendered_dir=RENDERED)
                self.assertFalse(report.ok)
                self.assertEqual(
                    report.problem,
                    f"manifest: Model {LEGAL_PIPE_ID} field access_grants names an unknown group.",
                )
                self.assertEqual(report.fix, f"Correct {RENDERED}/open-webui/manifest.yaml, then retry.")
                # Checked before the admin key, so no group is created or deleted
                # and a live group outside the manifest is still there.
                self.assertEqual(frontend.calls, [])
                self.assertEqual(
                    [group["name"] for group in frontend.groups.values()],
                    [unknown_group] if already_present else [],
                )

    def test_group_form_grant_with_a_non_text_name_refuses_before_any_request(self) -> None:
        frontend = Frontend()
        desired = manifest()
        models = desired["models"]
        assert isinstance(models, list)
        legal = next(model for model in models if model["id"] == LEGAL_PIPE_ID)
        legal["access_grants"][0]["group"] = [legal["access_grants"][0]["group"]]
        report = bootstrap(FakeHost(secrets()), factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertFalse(report.ok)
        self.assertEqual(
            report.problem,
            f"manifest: Model {LEGAL_PIPE_ID} field access_grants names an unknown group.",
        )
        self.assertEqual(frontend.calls, [])

    def test_group_form_grant_with_another_permission_refuses_before_any_request(self) -> None:
        frontend = Frontend()
        desired = manifest()
        models = desired["models"]
        assert isinstance(models, list)
        legal = next(model for model in models if model["id"] == LEGAL_PIPE_ID)
        legal["access_grants"][1]["permission"] = "write"
        report = bootstrap(FakeHost(secrets()), factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertFalse(report.ok)
        self.assertEqual(
            report.problem,
            f"manifest: Model {LEGAL_PIPE_ID} field access_grants requires read for a group name.",
        )
        self.assertEqual(frontend.calls, [])

    def test_bootstrap_without_a_set_leaves_banners_unread_and_untouched(self) -> None:
        frontend = Frontend()
        row = banner_row(_STRAY)
        frontend.banners = [row]
        report = self.run_bootstrap(frontend, FakeHost(secrets()))
        self.assertTrue(report.ok, report.problem)
        self.assertNotIn(BANNERS_ROUTE, [path for _, path in frontend.calls])
        self.assertEqual(frontend.banners, [row])
        self.assertEqual(
            (report.added_banners, report.removed_banners, report.replaced_banners), ((), (), ())
        )

    def test_bootstrap_syncs_banners_after_refresh_and_reports_all_changes(self) -> None:
        frontend = Frontend()
        frontend.banners = [{**banner_row(_CAFE), "content": _EDITED_TEXT}, banner_row(_STRAY)]
        host = FakeHost(secrets())
        report = bootstrap(
            host, factory_for(frontend), manifest(), rendered_dir=RENDERED, announcements=(_CAFE, _BAKERY)
        )
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report.added_banners, (_BAKERY.id,))
        self.assertEqual(report.removed_banners, (_STRAY.id,))
        self.assertEqual(report.replaced_banners, (_CAFE.id,))
        self.assertEqual(
            frontend.calls[-4:],
            [("GET", "/api/models"), ("GET", BANNERS_ROUTE), ("POST", BANNERS_ROUTE), ("GET", BANNERS_ROUTE)],
        )

        cleared = bootstrap(host, factory_for(frontend), manifest(), rendered_dir=RENDERED, announcements=())
        self.assertTrue(cleared.ok, cleared.problem)
        self.assertEqual(cleared.removed_banners, (_CAFE.id, _BAKERY.id))
        self.assertEqual(frontend.banners, [])

    def test_bootstrap_reports_banner_sync_refusal_with_its_logs_fix(self) -> None:
        frontend = Frontend()
        frontend.banners = [{**banner_row(_CAFE), "content": _EDITED_TEXT}]
        frontend.swallow_banner_set = True
        report = bootstrap(
            FakeHost(secrets()),
            factory_for(frontend),
            manifest(),
            rendered_dir=RENDERED,
            announcements=(_CAFE,),
        )
        self.assertFalse(report.ok)
        problem = report.problem or ""
        self.assertTrue(problem.startswith("banners sync:"), problem)
        self.assertIn(_CAFE.id, problem)
        self.assertIn("content", problem)
        self.assertIn("logs open-webui", report.fix)
        for text in (_CAFE.text, _EDITED_TEXT):
            self.assertNotIn(text, repr(report))

    def test_hand_added_function_and_stray_group_are_removed_by_id(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        self.run_bootstrap(frontend, host)
        frontend.functions.append({"id": "hand_added", "type": "filter"})
        frontend.models.append({"id": "stray_model", "base_model_id": "fixture-parent"})
        frontend.models.append({"id": "stray_base"})
        stray = frontend.fresh_id("g")
        frontend.groups[stray] = {"id": stray, "name": "stray", "description": "", "permissions": {}}
        frontend.members[stray] = set()
        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report.removed_functions, ("hand_added",))
        self.assertEqual(report.removed_models, ("stray_model", "stray_base"))
        self.assertEqual(report.removed_groups, ("stray",))
        self.assertEqual(frontend.functions, manifest()["functions"])
        self._assert_models_match_manifest(frontend)

    def _assert_swallowed_model_correction_refuses(
        self,
        mutate: Callable[[dict[str, Any]], None],
        field: str,
        model_id: str = GENERAL_MODEL_ID,
    ) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        mutate(next(model for model in frontend.models if model["id"] == model_id))
        frontend.swallow_sync = True
        frontend.swallow_access = field == "access_grants"
        report = self.run_bootstrap(frontend, host)
        self.assertFalse(report.ok)
        self.assertIn("models sync", report.problem or "")
        self.assertIn(model_id, report.problem or "")
        self.assertIn(field, report.problem or "")
        self.assertIn("logs open-webui", report.fix)

    def test_swallowed_model_sync_with_missing_row_refuses(self) -> None:
        frontend = Frontend()
        frontend.swallow_sync = True
        desired = dict(manifest())
        desired["functions"] = []
        report = bootstrap(FakeHost(secrets()), factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertFalse(report.ok)
        self.assertIn("models sync", report.problem or "")
        self.assertIn("read-back differs by id", report.problem or "")
        self.assertIn(GENERAL_MODEL_ID, report.problem or "")
        self.assertIn("logs open-webui", report.fix)
        self.assertEqual(frontend.models, [])

    def test_swallowed_model_sync_with_stale_builtin_tools_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            meta = model["meta"]
            assert isinstance(meta, dict)
            capabilities = meta["capabilities"]
            assert isinstance(capabilities, dict)
            capabilities["builtin_tools"] = True

        self._assert_swallowed_model_correction_refuses(mutate, "meta.capabilities")

    def test_swallowed_model_sync_with_stale_params_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            model["params"] = {"temperature": 0.1}

        self._assert_swallowed_model_correction_refuses(mutate, "params")

    def test_swallowed_model_sync_with_extra_capability_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            meta = model["meta"]
            assert isinstance(meta, dict)
            capabilities = meta["capabilities"]
            assert isinstance(capabilities, dict)
            capabilities["usage"] = True

        self._assert_swallowed_model_correction_refuses(mutate, "meta.capabilities")

    def test_swallowed_model_sync_with_non_null_extra_meta_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            meta = model["meta"]
            assert isinstance(meta, dict)
            meta["description"] = "hand-edited"

        self._assert_swallowed_model_correction_refuses(mutate, "meta.description")

    def test_swallowed_general_sync_with_changed_prompt_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            params = model["params"]
            assert isinstance(params, dict)
            params["system"] = "hand-edited"

        self._assert_swallowed_model_correction_refuses(mutate, "params")

    def test_swallowed_general_sync_with_dropped_mode_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            params = model["params"]
            assert isinstance(params, dict)
            del params["function_calling"]

        self._assert_swallowed_model_correction_refuses(mutate, "params")

    def test_swallowed_general_sync_with_changed_description_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            meta = model["meta"]
            assert isinstance(meta, dict)
            meta["description"] = "hand-edited"

        self._assert_swallowed_model_correction_refuses(mutate, "meta.description")

    def test_swallowed_general_sync_with_changed_suggestion_prompts_refuses(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        self.run_bootstrap(frontend, host)
        suggestion_text = "Fictitious suggestion text used only by this test."
        general = next(model for model in frontend.models if model["id"] == GENERAL_MODEL_ID)
        meta = general["meta"]
        assert isinstance(meta, dict)
        meta["suggestion_prompts"] = [{"title": suggestion_text, "content": suggestion_text}]
        frontend.swallow_sync = True
        report = self.run_bootstrap(frontend, host)
        self.assertFalse(report.ok)
        problem = report.problem or ""
        self.assertIn("models sync", problem)
        self.assertIn(GENERAL_MODEL_ID, problem)
        self.assertIn("meta.suggestion_prompts", problem)
        self.assertNotIn(suggestion_text, problem)
        self.assertIn("logs open-webui", report.fix)

    def test_swallowed_general_sync_with_stray_filter_id_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            meta = model["meta"]
            assert isinstance(meta, dict)
            meta["filterIds"] = ["hand-added-filter"]

        self._assert_swallowed_model_correction_refuses(mutate, "meta.filterIds")

    def test_live_model_listing_is_read_after_the_models_sync(self) -> None:
        frontend = Frontend()
        report = self.run_bootstrap(frontend, FakeHost(secrets()))
        self.assertTrue(report.ok, report.problem)
        sync_positions = [index for index, call in enumerate(frontend.calls) if call == ("POST", "/api/v1/models/sync")]
        refresh_positions = [index for index, call in enumerate(frontend.calls) if call == ("GET", "/api/models")]
        self.assertEqual(len(refresh_positions), 1)
        self.assertGreater(refresh_positions[0], sync_positions[-1])

    def test_stale_live_listing_refuses_naming_the_attachment(self) -> None:
        frontend = Frontend()
        frontend.stale_live_models = True
        report = self.run_bootstrap(frontend, FakeHost(secrets()))
        self.assertFalse(report.ok)
        problem = report.problem or ""
        self.assertIn("models refresh", problem)
        self.assertIn(GENERAL_MODEL_ID, problem)
        self.assertIn("meta.filterIds", problem)
        self.assertIn("logs open-webui", report.fix)

    def test_stale_live_action_ids_refuse_naming_only_the_meta_field(self) -> None:
        frontend = Frontend()
        live_models = frontend.live_models

        def stale_listing() -> Response:
            listing = live_models()
            assert isinstance(listing.body, dict)
            legal = next(row for row in listing.body["data"] if row["id"] == LEGAL_PIPE_ID)
            info = legal["info"]
            info["meta"] = {**info["meta"], "actionIds": ["fictitious-stale-action"]}
            return listing

        with patch.object(frontend, "live_models", side_effect=stale_listing):
            report = self.run_bootstrap(frontend, FakeHost(secrets()))

        self.assertFalse(report.ok)
        self.assertEqual(
            report.problem,
            f"models refresh: Open WebUI live model listing: model {LEGAL_PIPE_ID} live entry field meta.actionIds differs.",
        )
        self.assertIn("logs open-webui", report.fix)

    def test_inactive_action_missing_from_the_live_listing_refuses_naming_actions(self) -> None:
        frontend = Frontend()
        live_models = frontend.live_models

        def listing_with_inactive_action() -> Response:
            # The Function was active at sync read-back and is inactive when the listing is built.
            copy = next(row for row in frontend.functions if row["id"] == LEGAL_COPY_ID)
            copy["is_active"] = False
            return live_models()

        with patch.object(frontend, "live_models", side_effect=listing_with_inactive_action):
            report = self.run_bootstrap(frontend, FakeHost(secrets()))

        self.assertFalse(report.ok)
        self.assertEqual(
            report.problem,
            f"models refresh: Open WebUI live model listing: model {LEGAL_PIPE_ID} live entry field actions differs.",
        )
        self.assertIn("logs open-webui", report.fix)

    def test_stray_surfaced_action_on_general_refuses_naming_actions(self) -> None:
        frontend = Frontend()
        live_models = frontend.live_models

        def listing_with_stray_action() -> Response:
            listing = live_models()
            assert isinstance(listing.body, dict)
            general = next(row for row in listing.body["data"] if row["id"] == GENERAL_MODEL_ID)
            general["actions"] = [{"id": "fictitious-stray-action"}]
            return listing

        with patch.object(frontend, "live_models", side_effect=listing_with_stray_action):
            report = self.run_bootstrap(frontend, FakeHost(secrets()))

        self.assertFalse(report.ok)
        self.assertEqual(
            report.problem,
            f"models refresh: Open WebUI live model listing: model {GENERAL_MODEL_ID} live entry field actions differs.",
        )
        self.assertIn("logs open-webui", report.fix)

    def test_swallowed_general_sync_with_removed_grant_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            model["access_grants"] = []

        self._assert_swallowed_model_correction_refuses(mutate, "access_grants")

    def test_swallowed_legal_sync_with_removed_group_grant_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            model["access_grants"].pop()

        self._assert_swallowed_model_correction_refuses(mutate, "access_grants", LEGAL_PIPE_ID)

    def test_swallowed_legal_sync_with_wrong_group_id_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            model["access_grants"][0]["principal_id"] = "fictitious-wrong-group-id"

        self._assert_swallowed_model_correction_refuses(mutate, "access_grants", LEGAL_PIPE_ID)

    def test_swallowed_general_sync_with_flipped_capability_refuses(self) -> None:
        def mutate(model: dict[str, Any]) -> None:
            meta = model["meta"]
            assert isinstance(meta, dict)
            capabilities = meta["capabilities"]
            assert isinstance(capabilities, dict)
            capabilities["web_search"] = False

        self._assert_swallowed_model_correction_refuses(mutate, "meta.capabilities")

    def test_swallowed_model_sync_accepts_null_defaulted_meta_fields(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        self.run_bootstrap(frontend, host)
        meta = frontend.models[0]["meta"]
        assert isinstance(meta, dict)
        meta.update(profile_image_url=None, knowledge=None)
        frontend.swallow_sync = True
        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report, type(report)())

    def test_legal_functions_are_synced_and_read_back_before_the_live_model_listing(self) -> None:
        frontend = Frontend()
        report = self.run_bootstrap(frontend, FakeHost(secrets()))
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(frontend.functions, manifest()["functions"])
        expected = [("POST", "/api/v1/functions/sync")]
        for function_id in (LEGAL_PIPE_ID, LEGAL_COPY_ID):
            row_path = f"/api/v1/functions/id/{function_id}"
            expected.extend((("GET", row_path), ("GET", f"{row_path}/valves")))
        expected.append(("GET", "/api/models"))
        self.assertEqual([call for call in frontend.calls if call in expected], expected)

    def test_bootstrap_clears_the_hand_set_legal_look(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)
        function = next(row for row in frontend.functions if row["id"] == LEGAL_PIPE_ID)
        hand_set = {"look": "inline"}
        function["valves"] = hand_set
        client = FakeClient(frontend, api_key=frontend.keys["u-admin"])
        self.assertEqual(client.function_valves(LEGAL_PIPE_ID), hand_set)
        frontend.calls.clear()

        report = self.run_bootstrap(frontend, host)

        self.assertTrue(report.ok, report.problem)
        self.assertIn(("GET", f"/api/v1/functions/id/{LEGAL_PIPE_ID}/valves"), frontend.calls)
        self.assertEqual(client.function_valves(LEGAL_PIPE_ID), {})
        self.assertEqual(frontend.functions, manifest()["functions"])

    def test_stale_legal_function_readback_names_the_field_only(self) -> None:
        for function_id in (LEGAL_PIPE_ID, LEGAL_COPY_ID):
            with self.subTest(function_id=function_id):
                frontend = Frontend()
                host = FakeHost(secrets())
                first = self.run_bootstrap(frontend, host)
                self.assertTrue(first.ok, first.problem)
                function = next(row for row in frontend.functions if row["id"] == function_id)
                function["content"] = "# Fictitious hand-edited Function\n"
                frontend.swallow_sync = True

                report = self.run_bootstrap(frontend, host)
                self.assertFalse(report.ok)
                self.assertEqual(
                    report.problem,
                    f"functions sync: Open WebUI functions sync read-back: function {function_id} field content differs.",
                )
                self.assertIn("logs open-webui", report.fix)

    def test_manifest_without_the_legal_functions_removes_them(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        first = self.run_bootstrap(frontend, host)
        self.assertTrue(first.ok, first.problem)

        desired = {**manifest(), "functions": []}
        models = desired["models"]
        assert isinstance(models, list)
        for model in models:
            model["meta"].pop("actionIds", None)
        report = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report.removed_functions, (LEGAL_PIPE_ID, LEGAL_COPY_ID))
        self.assertEqual(frontend.functions, [])

    def test_swallowed_functions_sync_with_missing_row_refuses(self) -> None:
        frontend = Frontend()
        frontend.swallow_sync = True
        desired = dict(manifest())
        desired["functions"] = [{"id": "desired-function"}]
        report = bootstrap(FakeHost(secrets()), factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertFalse(report.ok)
        self.assertIn("functions sync", report.problem or "")
        self.assertIn("read-back differs by id", report.problem or "")
        self.assertIn("desired-function", report.problem or "")
        self.assertIn("logs open-webui", report.fix)

    def _assert_swallowed_function_correction_refuses(
        self,
        mutate: Callable[[dict[str, Any]], None],
        field: str,
        function_id: str = FUNCTION_ID,
    ) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        desired = dict(manifest())
        functions = desired["functions"]
        assert isinstance(functions, list)
        desired["functions"] = [*functions, fixture_function()]
        first = bootstrap(host, factory_for(frontend), deepcopy(desired), rendered_dir=RENDERED)
        self.assertTrue(first.ok, first.problem)
        function = next(item for item in frontend.functions if item["id"] == function_id)
        original_content = function["content"]
        mutate(function)
        frontend.swallow_sync = True
        report = bootstrap(host, factory_for(frontend), desired, rendered_dir=RENDERED)
        self.assertFalse(report.ok)
        problem = report.problem or ""
        self.assertIn("functions sync", problem)
        self.assertIn(function_id, problem)
        self.assertIn(field, problem)
        self.assertNotIn(str(original_content), problem)
        self.assertIn("logs open-webui", report.fix)

    def test_swallowed_functions_sync_with_stale_content_refuses(self) -> None:
        self._assert_swallowed_function_correction_refuses(
            lambda function: function.update(content="hand-edited content"),
            "content",
        )

    def test_swallowed_functions_sync_with_inactive_row_refuses(self) -> None:
        self._assert_swallowed_function_correction_refuses(
            lambda function: function.update(is_active=False),
            "is_active",
        )

    def test_swallowed_functions_sync_with_non_global_row_refuses(self) -> None:
        self._assert_swallowed_function_correction_refuses(
            lambda function: function.update(is_global=False),
            "is_global",
        )

    def test_swallowed_functions_sync_with_changed_description_refuses(self) -> None:
        def mutate(function: dict[str, Any]) -> None:
            meta = function["meta"]
            assert isinstance(meta, dict)
            meta["description"] = "hand-edited"

        self._assert_swallowed_function_correction_refuses(mutate, "meta.description")

    def test_swallowed_functions_sync_with_changed_type_refuses(self) -> None:
        self._assert_swallowed_function_correction_refuses(
            lambda function: function.update(type="pipe"),
            "type",
        )

    def test_swallowed_functions_sync_with_valves_refuses(self) -> None:
        self._assert_swallowed_function_correction_refuses(
            lambda function: function.update(valves={"unexpected": "value"}),
            "valves",
        )

    def test_ldap_owned_memberships_are_untouched_and_manifest_owned_ones_are_diffed(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        self.run_bootstrap(frontend, host)
        names = {group["name"]: group["id"] for group in frontend.groups.values()}
        frontend.members[names["GIDEON-Users"]].add("u-admin")
        frontend.members[names[SERVICE_GROUP]].add("u-admin")
        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self.assertIn("u-admin", frontend.members[names["GIDEON-Users"]])
        self.assertNotIn("u-admin", frontend.members[names[SERVICE_GROUP]])

    def test_drifted_permissions_are_pushed_back(self) -> None:
        frontend = Frontend()
        host = FakeHost(secrets())
        self.run_bootstrap(frontend, host)
        users_id = next(group["id"] for group in frontend.groups.values() if group["name"] == "GIDEON-Users")
        frontend.groups[users_id]["permissions"]["features"]["api_keys"] = True
        report = self.run_bootstrap(frontend, host)
        self.assertEqual(report.updated_groups, ("GIDEON-Users",))
        self.assertFalse(frontend.groups[users_id]["permissions"]["features"]["api_keys"])

    def test_existing_keys_are_never_reminted(self) -> None:
        frontend = Frontend()
        frontend.keys["u-admin"] = ADMIN_KEY
        host = FakeHost(secrets(admin_key=True))
        report = self.run_bootstrap(frontend, host)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report.minted, ("gideon_eval_api_key",))
        self.assertEqual(host.files[f"{SECRETS_DIR}/gideon_admin_api_key"], ADMIN_KEY + "\n")

    def test_missing_break_glass_password_refuses_with_its_path(self) -> None:
        files = secrets()
        del files[f"{SECRETS_DIR}/gideon_admin_password"]
        report = self.run_bootstrap(Frontend(), FakeHost(files))
        self.assertFalse(report.ok)
        self.assertIn("gideon_admin_password", report.problem or "")
        self.assertNotIn(ADMIN_PASSWORD, report.problem or "")

    def test_server_failure_names_the_step_and_the_logs_fix_without_the_key(self) -> None:
        frontend = Frontend()
        original = frontend.handle

        def failing(method: str, path: str, body: object | None, credential: str | None) -> Response:
            if path == "/api/v1/groups/create":
                return Response(500, {"detail": "boom"})
            return original(method, path, body, credential)

        frontend.handle = failing  # type: ignore[method-assign]
        report = self.run_bootstrap(frontend, FakeHost(secrets()))
        self.assertFalse(report.ok)
        self.assertIn("group GIDEON-Users", report.problem or "")
        self.assertIn("HTTP 500", report.problem or "")
        self.assertIn("logs open-webui", report.fix)
        self.assertNotIn("sk-", report.problem or "")


class InstallCoverage(unittest.TestCase):
    def setUp(self) -> None:
        self.frontend = Frontend()
        self.host = FakeHost(secrets())
        self.make_client = factory_for(self.frontend)
        self.desired = manifest()
        self.missing_key_fix = "Run the fictitious apply command to mint the key."
        self.missing_group_fix = "Run the fictitious apply command to converge the groups."

    def _sync(self, desired: Mapping[str, object]) -> CoverageSync:
        return sync_legal_coverage(
            self.host, self.make_client, desired, rendered_dir=RENDERED, legal_coverage=_COVERAGE,
            missing_key_fix=self.missing_key_fix, missing_group_fix=self.missing_group_fix,
        )

    def _bootstrap(self, *, legal_coverage: str | None = None) -> None:
        result = bootstrap(
            self.host, self.make_client, self.desired, rendered_dir=RENDERED,
            legal_coverage=legal_coverage,
        )
        self.assertTrue(result.ok, result.problem)

    def test_manifest_without_legal_reads_no_secret_and_makes_no_request(self) -> None:
        models = self.desired["models"]
        assert isinstance(models, list)
        desired = {**self.desired, "models": [model for model in models if model["id"] != LEGAL_PIPE_ID]}

        with (
            patch.object(self.host, "read_text", side_effect=AssertionError) as read,
            patch.object(self, "make_client", side_effect=AssertionError) as make,
        ):
            result = self._sync(desired)

        self.assertTrue(result.ok, result.problem)
        self.assertFalse(result.has_legal)
        self.assertIs(result.state, ModelWriteState.NOT_WRITTEN)
        read.assert_not_called()
        make.assert_not_called()
        self.assertEqual(self.frontend.calls, [])

    def test_missing_key_refuses_with_the_callers_fix(self) -> None:
        with patch.object(self, "make_client", side_effect=AssertionError) as make:
            result = self._sync(self.desired)

        self.assertFalse(result.ok)
        self.assertTrue(result.has_legal)
        self.assertIs(result.state, ModelWriteState.NOT_WRITTEN)
        self.assertIn("gideon_admin_api_key", result.problem or "")
        self.assertEqual(result.fix, self.missing_key_fix)
        make.assert_not_called()
        self.assertEqual(self.frontend.calls, [])

    def test_a_client_that_cannot_be_built_keeps_its_own_repair(self) -> None:
        self._bootstrap()
        calls = list(self.frontend.calls)
        refusal = OwuiError("Fictitious office CA is unreadable.", "Restore the fictitious office CA.")
        with patch.object(self, "make_client", side_effect=refusal):
            result = self._sync(self.desired)

        self.assertFalse(result.ok)
        self.assertIs(result.state, ModelWriteState.NOT_WRITTEN)
        self.assertEqual(result.problem, "client: Fictitious office CA is unreadable.")
        self.assertEqual(result.fix, "Restore the fictitious office CA.")
        self.assertEqual(self.frontend.calls, calls)

    def test_missing_frontend_group_refuses_with_the_callers_fix(self) -> None:
        self._bootstrap()
        service_id = next(group_id for group_id, group in self.frontend.groups.items() if group["name"] == SERVICE_GROUP)
        del self.frontend.groups[service_id]
        self.frontend.calls.clear()

        result = self._sync(self.desired)

        self.assertFalse(result.ok)
        self.assertTrue(result.has_legal)
        self.assertIs(result.state, ModelWriteState.NOT_WRITTEN)
        self.assertEqual(result.problem, f"Model {LEGAL_PIPE_ID} field access_grants names an unknown group.")
        self.assertEqual(result.fix, self.missing_group_fix)
        self.assertEqual(self.frontend.calls, [("GET", "/api/v1/groups/")])

    def test_both_writers_refuse_malformed_grants_before_reading_the_key(self) -> None:
        models = self.desired["models"]
        assert isinstance(models, list)
        legal = next(row for row in models if row["id"] == LEGAL_PIPE_ID)
        named = legal["access_grants"][0]
        resolved = next(row for row in models if row["id"] == GENERAL_MODEL_ID)["access_grants"][0]
        fix = f"Correct {RENDERED}/open-webui/manifest.yaml, then retry."
        for case, fields in (
            ("absent", {}),
            ("not a list", {"access_grants": named}),
            ("non-mapping", {"access_grants": ["fictitious-grant"]}),
            ("incomplete", {"access_grants": [{"permission": "fictitious-permission"}]}),
            ("non-text id", {"access_grants": [{**resolved, "principal_id": 123}]}),
            ("triple alone", {"access_grants": [
                {key: resolved[key] for key in ("principal_type", "principal_id", "permission")}
            ]}),
            ("no resource id", {"access_grants": [{k: v for k, v in resolved.items() if k != "resource_id"}]}),
            ("non-integer creation", {"access_grants": [{**resolved, "created_at": True}]}),
            ("missing group", {"access_grants": [{k: v for k, v in named.items() if k != "group"}]}),
            ("non-text group", {"access_grants": [{**named, "group": [named["group"]]}]}),
            ("wrong permission", {"access_grants": [{**named, "permission": "write"}]}),
        ):
            with self.subTest(case=case), patch.object(self.host, "read_text", side_effect=AssertionError):
                legal.pop("access_grants", None)
                legal.update(fields)
                report = bootstrap(self.host, self.make_client, self.desired, rendered_dir=RENDERED)
                self.assertFalse(report.ok)
                self.assertTrue((report.problem or "").startswith(f"manifest: Model {LEGAL_PIPE_ID} field access_grants"))
                self.assertEqual(report.fix, fix)
                self.assertEqual(self.frontend.calls, [])

                result = self._sync(self.desired)
                self.assertFalse(result.ok)
                self.assertTrue(result.has_legal)
                self.assertIs(result.state, ModelWriteState.NOT_WRITTEN)
                self.assertEqual(result.problem, (report.problem or "").removeprefix("manifest: "))
                self.assertEqual(result.fix, fix)
                self.assertEqual(self.frontend.calls, [])

    def test_both_writers_accept_named_and_resolved_grants_on_one_model(self) -> None:
        models = self.desired["models"]
        assert isinstance(models, list)
        legal = next(row for row in models if row["id"] == LEGAL_PIPE_ID)
        general = next(row for row in models if row["id"] == GENERAL_MODEL_ID)
        resolved = {**general["access_grants"][0], "resource_id": legal["id"], "principal_id": "fictitious-reader"}
        legal["access_grants"].append(resolved)
        self._bootstrap()
        result = self._sync(self.desired)
        self.assertTrue(result.ok, result.problem)
        stored = next(row for row in self.frontend.models if row["id"] == legal["id"])
        self.assertIn(resolved, stored["access_grants"])

    def test_install_restores_grants_cleared_by_hand(self) -> None:
        self._bootstrap(legal_coverage=_COVERAGE)
        wanted = deepcopy(self.frontend.models)
        for row in self.frontend.models:
            row["access_grants"] = []

        result = self._sync(self.desired)
        self.assertTrue(result.ok, result.problem)
        self.assertIs(result.state, ModelWriteState.WRITTEN)
        self.assertEqual(self.frontend.models, wanted)

    def test_install_uses_the_bootstrap_model_sequence_and_reports_removed_models(self) -> None:
        self._bootstrap(legal_coverage=_COVERAGE)
        first_model_call = self.frontend.calls.index(("GET", "/api/v1/models/list?page=1"))
        model_calls = self.frontend.calls[first_model_call:]
        wanted = deepcopy(self.frontend.models)
        stray = "fictitious-retired-model"
        self.frontend.models.append({"id": stray, "base_model_id": None})
        self.frontend.calls.clear()
        key_path = Path(SECRETS_DIR) / "gideon_admin_api_key"

        with (
            patch.object(self.host, "read_text", wraps=self.host.read_text) as read,
            patch.object(self, "make_client", wraps=self.make_client) as make,
        ):
            result = self._sync(self.desired)

        self.assertTrue(result.ok, result.problem)
        self.assertTrue(result.has_legal)
        self.assertIs(result.state, ModelWriteState.WRITTEN)
        self.assertEqual(result.removed_models, (stray,))
        self.assertEqual(self.frontend.models, wanted)
        self.assertEqual(self.frontend.calls, [("GET", "/api/v1/groups/"), *model_calls])
        read.assert_called_once_with(key_path)
        make.assert_called_once_with(api_key=self.host.files[str(key_path)].rstrip("\r\n"))

    def test_access_failure_stops_both_writers_without_disclosing_grants(self) -> None:
        self._bootstrap()
        handle = self.frontend.handle
        access = ("POST", "/api/v1/models/model/access/update")
        sync = ("POST", "/api/v1/models/sync")
        standing = [*self.frontend.models, {"id": "fictitious-retired-model", "base_model_id": None}]
        grants = [grant for row in self.frontend.models for grant in row["access_grants"]]
        grant_ids = {grant["id"] for grant in grants}
        principal_ids = {grant["principal_id"] for grant in grants}
        private = "Fictitious private frontend reply."
        for failure, problem in (
            (OwuiError("Fictitious transport failure."), "Fictitious transport failure."),
            (_RequestNotSent("Fictitious connection failure."), "Fictitious connection failure."),
            (Response(403, {"detail": private}), f"Open WebUI {access[1]} returned HTTP 403."),
        ):
            def refuse_access(
                method: str, path: str, body: object | None, credential: str | None,
                *, failure: OwuiError | Response = failure,
            ) -> Response:
                if (method, path) != access:
                    return handle(method, path, body, credential)
                self.frontend.calls.append(access)
                if isinstance(failure, OwuiError):
                    raise failure
                return failure

            for writer in ("bootstrap", "coverage"):
                with self.subTest(writer=writer, problem=problem), patch.object(
                    self.frontend, "handle", side_effect=refuse_access
                ):
                    self.frontend.calls.clear()
                    self.frontend.models = deepcopy(standing)
                    result: BootstrapReport | CoverageSync
                    if writer == "bootstrap":
                        result = bootstrap(self.host, self.make_client, self.desired, rendered_dir=RENDERED)
                    else:
                        result = self._sync(self.desired)
                        self.assertIs(result.state, ModelWriteState.UNCONFIRMED)
                        self.assertEqual(result.removed_models, ())
                    self.assertFalse(result.ok)
                    self.assertEqual(result.problem, f"models access: {problem}")
                    self.assertIn("logs open-webui", result.fix)
                    for value in (private, "access_grants", "principal", *grant_ids, *principal_ids):
                        self.assertNotIn(value, repr(result))
                    self.assertEqual(self.frontend.calls[self.frontend.calls.index(sync):], [
                        sync, ("GET", "/api/v1/models/list?page=1"), ("GET", "/api/v1/models/base"), access,
                    ])

    def test_frontend_failures_report_the_last_confirmed_write_state(self) -> None:
        self._bootstrap()
        handle = self.frontend.handle
        sync_call = ("POST", "/api/v1/models/sync")
        stray = "fictitious-retired-model"
        standing = [*self.frontend.models, {"id": stray, "base_model_id": None}]
        private_detail = "Fictitious private frontend reply."
        for route, after_post, state in (
            ("/api/v1/models/list", False, ModelWriteState.NOT_WRITTEN),
            ("/api/v1/models/list", True, ModelWriteState.UNCONFIRMED),
            ("/api/models", True, ModelWriteState.WRITTEN),
        ):
            def fail_listing(
                method: str, path: str, body: object | None, credential: str | None,
                *, route: str = route, after_post: bool = after_post,
            ) -> Response:
                response = handle(method, path, body, credential)
                if method == "GET" and path.partition("?")[0] == route and (sync_call in self.frontend.calls) == after_post:
                    return Response(503, {"detail": private_detail})
                return response

            with self.subTest(state=state), patch.object(self.frontend, "handle", side_effect=fail_listing):
                self.frontend.calls.clear()
                self.frontend.models = deepcopy(standing)
                result = self._sync(self.desired)

                self.assertFalse(result.ok)
                self.assertTrue(result.has_legal)
                self.assertIs(result.state, state)
                self.assertIn("HTTP 503", result.problem or "")
                self.assertNotIn(private_detail, repr(result))
                self.assertIn("logs open-webui", result.fix)
                self.assertEqual(self.frontend.calls.count(sync_call), int(after_post))
                self.assertEqual(result.removed_models, (stray,) if state is ModelWriteState.WRITTEN else ())
                if after_post:
                    legal = next(model for model in self.frontend.models if model["id"] == LEGAL_PIPE_ID)
                    self.assertTrue(legal["meta"]["description"].endswith(_COVERAGE))
                else:
                    self.assertEqual(self.frontend.models, standing)


class Manifest(unittest.TestCase):
    def test_load_manifest_reads_through_the_seam(self) -> None:
        host = FakeHost({f"{RENDERED}/open-webui/manifest.yaml": MANIFEST_PATH.read_text()})
        document = load_manifest(host, f"{RENDERED}/open-webui/manifest.yaml")
        functions = document["functions"]
        assert isinstance(functions, list)
        self.assertEqual(
            [function["id"] for function in functions],
            [LEGAL_PIPE_ID, LEGAL_COPY_ID],
        )
        groups = document["groups"]
        assert isinstance(groups, list)
        self.assertEqual([group["name"] for group in groups], ["GIDEON-Users", "GIDEON-Admins", SERVICE_GROUP])

    def test_unreadable_manifest_raises_value_error_naming_it(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            load_manifest(FakeHost({}), f"{RENDERED}/open-webui/manifest.yaml")
        self.assertIn("manifest.yaml", str(ctx.exception))
