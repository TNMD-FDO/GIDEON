"""Grafana's ingress client and bounded readiness probe."""

import base64
import http.client
import http.server
import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, cast
from unittest.mock import Mock, patch

from gideon.host import grafana, report, secrets
from gideon.host.grafana import (
    Alert,
    Client,
    GrafanaError,
    Receiver,
    Response,
    SniHTTPSConnection,
    wait_ready,
)
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.sysio import Host, PathLike


def canned_grafana_connection(status: int, body: object) -> Mock:
    """Supply one HTTP reply to a real Grafana client."""

    connection = Mock()
    response = connection.getresponse.return_value
    response.status = status
    response.read.return_value = json.dumps(body).encode()
    return connection


class BrowserSessions(unittest.TestCase):
    def setUp(self) -> None:
        self.client = Mock(spec=Client)
        self.factory = Mock(return_value=self.client)
        self.admin = grafana.Administrator[Client]("example", "example-password", self.factory)

    def test_cookie_identifies_the_callers_token_among_new_sessions(self) -> None:
        login = canned_grafana_connection(200, {"message": "Logged in"})
        login.getresponse.return_value.getheaders.return_value = [
            ("Set-Cookie", "other=ignore; Path=/"),
            ("Set-Cookie", "grafana_session=example-token; Path=/grafana/; Secure; HttpOnly"),
        ]
        listing = canned_grafana_connection(200, [
            {"id": 35, "isActive": False}, {"id": 36, "isActive": True},
            {"id": 37, "isActive": False},
        ])
        self.factory.return_value = Client("http://127.0.0.1/grafana")
        with patch.object(Client, "_connection", side_effect=[login, listing]):
            session = grafana.sign_in(self.admin)
        self.factory.assert_called_once_with()
        self.assertEqual(session.token_id, 36)
        self.assertEqual(session.cookie, "example-token")
        self.assertNotIn(session.cookie, repr(session))
        self.assertEqual(login.request.call_args.args, ("POST", "/grafana/login"))
        self.assertEqual(json.loads(login.request.call_args.kwargs["body"]),
                         {"user": self.admin.user, "password": self.admin.password})
        self.assertEqual(listing.request.call_args.args, ("GET", "/grafana/api/user/auth-tokens"))
        self.assertEqual(listing.request.call_args.kwargs["headers"]["Cookie"], "grafana_session=example-token")
        self.assertNotIn("Authorization", listing.request.call_args.kwargs["headers"])

    def test_no_unique_active_id_logs_out_by_cookie(self) -> None:
        active = {"id": 36, "isActive": True}
        for listing in (Response(200, []), Response(200, [{"id": 37, "isActive": False}]),
                        Response(200, [active, {**active, "id": 37}]),
                        Response(500), Response(200, [{"isActive": True}])):
            with self.subTest(listing=listing):
                self.client.request.side_effect = [Response(200, {}, "example"), listing, Response(302)]
                with self.assertRaises(GrafanaError):
                    grafana.sign_in(self.admin)
                self.client.request.assert_called_with("GET", "/logout", headers={"Cookie": "grafana_session=example"})

    @patch("gideon.host.grafana.time.sleep")
    def test_known_refusals_do_not_retry(self, sleep: Mock) -> None:
        for reason, fix in (
            ("password-auth.invalid", grafana.administrator_rotation_route()),
            ("password-auth.failed", grafana.administrator_rotation_route()),
            ("password-auth.empty", grafana.administrator_rotation_route()),
            ("login-attempt.blocked", "five minutes"),
        ):
            with self.subTest(reason=reason):
                self.client.request.reset_mock()
                self.client.request.return_value = Response(401, {"messageId": reason})
                with self.assertRaises(GrafanaError) as caught:
                    grafana.sign_in(self.admin)
                self.assertIn(fix, caught.exception.fix)
                self.client.request.assert_called_once()
                sleep.assert_not_called()

    @patch("gideon.host.grafana.time.sleep")
    def test_refused_sign_in_row_carries_no_password(self, sleep: Mock) -> None:
        """The board check prints a refusal's problem and fix as its sign-in row."""

        for replies in (
            [Response(401, {"messageId": "password-auth.invalid"})],
            [Response(401, {"message": "Invalid username or password"})],
            [Response(401, {"messageId": "login-attempt.blocked"})],
            [Response(500, {"message": "example-password"}), Response(503)],
            [GrafanaError("offline"), GrafanaError("offline")],
        ):
            with self.subTest(replies=replies):
                self.client.request.reset_mock()
                self.client.request.side_effect = replies
                with self.assertRaises(GrafanaError) as caught:
                    grafana.sign_in(self.admin)
                for text in (caught.exception.problem, caught.exception.fix,
                             str(caught.exception), repr(caught.exception)):
                    self.assertNotIn(self.admin.password, text)

    @patch("gideon.host.grafana.time.sleep")
    def test_unknown_reply_waits_once_then_succeeds_or_refuses(self, sleep: Mock) -> None:
        self.client.request.side_effect = [
            Response(503), Response(200, {}, "example"), Response(200, [{"id": 42, "isActive": True}]),
        ]
        self.assertEqual(grafana.sign_in(self.admin).attempts, 2)
        sleep.assert_called_once()
        sleep.reset_mock()
        self.client.request.reset_mock()
        self.client.request.side_effect = [GrafanaError("offline"), Response(200, {})]
        with self.assertRaises(GrafanaError):
            grafana.sign_in(self.admin)
        self.assertEqual(self.client.request.call_count, 2)
        sleep.assert_called_once()

    def test_only_the_listing_decides_revocation(self) -> None:
        for revoke, listing, gone in (
            (Response(200), Response(200, [{"id": 37}]), True),
            (Response(404), Response(200, []), True),
            (GrafanaError("lost reply"), Response(200, []), True),
            (Response(200), Response(200, [{"id": 36}]), False),
            (Response(200), Response(500), False),
            (Response(200), Response(200, [{}]), False),
        ):
            with self.subTest(revoke=revoke, listing=listing):
                self.client.request.reset_mock()
                self.client.request.side_effect = [Response(200, {"id": 7}), revoke, listing]
                if gone:
                    grafana.end_session(self.admin, 36)
                else:
                    with self.assertRaises(GrafanaError):
                        grafana.end_session(self.admin, 36)
                self.factory.assert_called_with(credential=(self.admin.user, self.admin.password))
                self.assertEqual(self.client.request.call_args_list[1].args, (
                    "POST", "/api/admin/users/7/revoke-auth-token", {"authTokenId": 36},
                ))
                self.client.request.assert_called_with("GET", "/api/admin/users/7/auth-tokens")


class IngressClientFactory(unittest.TestCase):
    def test_client_timeout_default_and_override(self) -> None:
        hostname = "fictitious-grafana.example.org"
        ca_path = "/fictitious/ca.pem"
        with patch.object(grafana.ssl, "create_default_context"):
            default = Client(f"https://{hostname}")._timeout
            self.assertEqual(grafana.ingress_client_factory(hostname, ca_path=ca_path)()._timeout, default)
            timeout = default / 2
            self.assertEqual(grafana.ingress_client_factory(hostname, ca_path=ca_path, timeout=timeout)()._timeout, timeout)


class _SecretHost:
    """A dict-backed read seam for the administrator's secret alone."""

    def __init__(self, value: str | None = None, failure: OSError | UnicodeDecodeError | None = None) -> None:
        self.files = {} if value is None else {
            str(secrets.secret_path("grafana_admin_password")): value
        }
        self.failure = failure

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        if self.failure is not None:
            raise self.failure
        try:
            return self.files[str(path)]
        except KeyError as exc:
            raise FileNotFoundError(str(path)) from exc


class AdministratorAccess(unittest.TestCase):
    """The break-glass administrator's access, read once, and its secret file's refusals."""

    def test_rotation_route_names_the_administrator_and_command_in_both_forms(self) -> None:
        routes = []
        try:
            for installed in (False, True):
                with self.subTest(installed=installed):
                    report.set_installed_form(installed)
                    route = grafana.administrator_rotation_route()
                    self.assertIn(GRAFANA_ADMIN_USER, route)
                    self.assertIn(str(secrets.secret_path("grafana_admin_password")), route)
                    self.assertIn(report.command("secrets rotate grafana_admin_password"), route)
                    self.assertIn("Grafana's own CLI inside the container", route)
                    self.assertIn("needing no old value", route)
                    self.assertIn("in place and verifies the sign-in", route)
                    self.assertNotIn("/api/", route)
                    if installed:
                        self.assertNotIn("python3 -m gideon", route)
                    routes.append(route)
        finally:
            report.set_installed_form(False)
        self.assertNotEqual(routes[0], routes[1])

    def test_available_secret_opens_injected_client_without_exposing_password(self) -> None:
        password = "fictitious-grafana-password"
        host = _SecretHost(password + "\n")
        calls: list[tuple[str, str] | None] = []
        client = object()

        def factory(*, credential: tuple[str, str] | None = None) -> object:
            calls.append(credential)
            return client

        admin = grafana.administrator(cast(Host, host), "grafana.example.org", client_factory=factory)
        self.assertIsInstance(admin, grafana.Administrator)
        assert isinstance(admin, grafana.Administrator)
        self.assertEqual(admin.user, GRAFANA_ADMIN_USER)
        self.assertIs(admin.client(), client)
        self.assertEqual(calls, [(GRAFANA_ADMIN_USER, password)])
        self.assertNotIn(password, repr(admin))
        self.assertNotIn(password, str(admin))

    def test_default_client_is_constructed_without_connecting(self) -> None:
        with (
            patch.object(grafana.ssl, "create_default_context") as context,
            patch.object(grafana.Client, "_connection", side_effect=AssertionError("connection opened")) as connection,
        ):
            admin = grafana.administrator(cast(Host, _SecretHost("fictitious-password")), "grafana.example.org")
            self.assertIsInstance(admin, grafana.Administrator)
            assert isinstance(admin, grafana.Administrator)
            self.assertIsInstance(admin.client(), grafana.Client)
        context.assert_called_once()
        connection.assert_not_called()

    def test_missing_secret_names_rewrite_and_first_apply_in_both_command_forms(self) -> None:
        path = secrets.secret_path("grafana_admin_password")
        for installed in (False, True):
            with self.subTest(installed=installed):
                try:
                    report.set_installed_form(installed)
                    result = grafana.administrator(cast(Host, _SecretHost()), "grafana.example.org")
                    self.assertIsInstance(result, report.Problem)
                    assert isinstance(result, report.Problem)
                    self.assertEqual(result.problem, f"Secret file is missing: {path}.")
                    self.assertIn(f"Rewrite {path} in place from the office password manager", result.fix)
                    self.assertIn(report.command("apply"), result.fix)
                    self.assertIn("before its first", result.fix)
                finally:
                    report.set_installed_form(False)

    def test_unreadable_secret_keeps_reader_problem_and_names_rewrite(self) -> None:
        path = secrets.secret_path("grafana_admin_password")
        cases = (
            (OSError("fictitious read failure"), "Secret file is unreadable:"),
            (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "Secret file is not valid UTF-8:"),
        )
        for failure, problem in cases:
            with self.subTest(problem=problem):
                result = grafana.administrator(cast(Host, _SecretHost(failure=failure)), "grafana.example.org")
                self.assertIsInstance(result, report.Problem)
                assert isinstance(result, report.Problem)
                self.assertIn(f"{problem} {path}", result.problem)
                self.assertIn(f"Rewrite {path} in place from the office password manager", result.fix)
                self.assertNotIn("apply", result.fix)

    def test_empty_and_whitespace_only_secret_refuse_before_client(self) -> None:
        path = secrets.secret_path("grafana_admin_password")
        for value in ("", " \t \n"):
            with self.subTest(value=value):
                result = grafana.administrator(cast(Host, _SecretHost(value)), "grafana.example.org")
                self.assertIsInstance(result, report.Problem)
                assert isinstance(result, report.Problem)
                self.assertEqual(result.problem, f"Secret file is empty: {path}.")
                self.assertEqual(
                    result.fix,
                    f"Rewrite {path} in place from the office password manager, then retry.",
                )


class _Handler(http.server.BaseHTTPRequestHandler):
    silence_collection_path: ClassVar[str] = "/grafana/api/alertmanager/grafana/api/v2/silences"
    silence_prefix: ClassVar[str] = "/grafana/api/alertmanager/grafana/api/v2/silence/"
    failure: ClassVar[tuple[int, bytes] | None] = None
    alert_status: ClassVar[int] = 200
    alert_body: ClassVar[object] = []
    alert_headers: ClassVar[dict[str, str]] = {}
    alert_path: ClassVar[str] = ""
    post_body: ClassVar[dict[str, Any] | None] = None
    post_headers: ClassVar[dict[str, str]] = {}
    post_path: ClassVar[str] = ""
    post_method: ClassVar[str] = ""
    post_response: ClassVar[dict[str, Any]] = {"status": "success", "duration": "1ms"}
    silence_response: ClassVar[tuple[int, bytes] | None] = (202, b'{"silenceID":"fictitious-silence-id"}')
    listed_silences: ClassVar[list[object]] = []
    list_silences_request: ClassVar[tuple[str, str] | None] = None
    expire_silence_request: ClassVar[tuple[str, str] | None] = None

    def _reply(self, status: int, payload: bytes) -> None:
        if self.failure is not None:
            status, payload = self.failure
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        if self.path == "/grafana/api/alertmanager/grafana/api/v2/alerts":
            self.__class__.alert_headers = dict(self.headers.items())
            self.__class__.alert_path = self.path
            self._reply(self.alert_status, json.dumps(self.alert_body).encode())
        elif self.path == self.silence_collection_path:
            self.__class__.list_silences_request = self.command, self.path
            self._reply(200, json.dumps(self.listed_silences).encode())
        elif self.path == "/grafana/api/health":
            self._reply(200, b'{"database": "ok"}')
        elif self.path == "/grafana/apis/notifications.alerting.grafana.app/v1beta1/namespaces/default/receivers":
            self._reply(
                200,
                json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {"name": "slack-receiver"},
                                "spec": {
                                    "title": "other",
                                    "integrations": [
                                        {
                                            "uid": "slack",
                                            "type": "slack",
                                            "version": "1",
                                            "disableResolveMessage": False,
                                            "settings": {},
                                            "secureFields": {},
                                        }
                                    ],
                                },
                            },
                            {
                                "metadata": {"name": "page-email"},
                                "spec": {
                                    "title": "page",
                                    "integrations": [
                                        {
                                            "uid": "page-email",
                                            "type": "email",
                                            "version": "1",
                                            "disableResolveMessage": True,
                                            "settings": {
                                                "addresses": "alerts@example.invalid",
                                                "singleEmail": True,
                                            },
                                            "secureFields": {"password": True},
                                        }
                                    ],
                                },
                            },
                        ]
                    }
                ).encode(),
            )
        elif self.path == "/grafana/echo":
            self._reply(
                200,
                json.dumps(
                    {
                        "authorization": self.headers.get("Authorization"),
                        "host": self.headers.get("Host"),
                    }
                ).encode(),
            )
        else:
            self._reply(503, b'{"message": "not ready"}')

    def do_POST(self) -> None:
        receiver_path = "/grafana/apis/notifications.alerting.grafana.app/v1beta1/namespaces/default/receivers/page-email/test"
        if self.path not in (self.silence_collection_path, receiver_path):
            self._reply(404, b'{"message":"not found"}')
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        self.__class__.post_body = json.loads(raw.decode())
        self.__class__.post_headers = dict(self.headers.items())
        self.__class__.post_path = self.path
        self.__class__.post_method = self.command
        if self.path == self.silence_collection_path:
            if self.silence_response is not None:
                self._reply(*self.silence_response)
        else:
            self._reply(200, json.dumps(self.post_response).encode())

    def do_DELETE(self) -> None:
        if self.path.startswith(self.silence_prefix):
            self.__class__.expire_silence_request = self.command, self.path
            self._reply(200, b"")
        else:
            self._reply(404, b'{"message":"not found"}')

    def log_message(self, format: str, *args: object) -> None:
        return


class ClientOverLoopback(unittest.TestCase):
    server: http.server.HTTPServer
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def client(self, **kwargs: Any) -> Client:
        return Client(
            f"http://127.0.0.1:{self.server.server_port}/grafana",
            **kwargs,
        )

    def test_health_path_and_basic_credentials_are_sent(self) -> None:
        password = "not-in-error"
        response = self.client(
            server_hostname="grafana.example.invalid",
            credential=("grafana-admin", password),
        ).request("GET", "/echo")
        assert isinstance(response.body, dict)
        self.assertEqual(response.body["host"], "grafana.example.invalid")
        self.assertEqual(
            response.body["authorization"],
            "Basic "
            + base64.b64encode(f"grafana-admin:{password}".encode()).decode(),
        )
        self.assertNotIn(password, repr(response))
        self.assertTrue(
            wait_ready(self.client(), attempts=1, sleep=lambda _: None).ok
        )

    def test_receiver_lookup_and_test_echo_the_stored_integration(self) -> None:
        client = self.client(credential=("grafana-admin", "password"))
        receiver = client.get_receiver("page")
        self.assertIsNotNone(receiver)
        assert receiver is not None
        self.assertIsInstance(receiver, Receiver)
        self.assertEqual(receiver.uid, "page-email")
        integration = receiver.integrations[0]
        result = client.test_receiver(
            receiver, integration, recipients=("alerts@example.invalid",)
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(_Handler.post_headers["Request-Timeout"], "30")
        assert _Handler.post_body is not None
        self.assertEqual(
            _Handler.post_body["integration"], integration
        )
        self.assertEqual(_Handler.post_body["alert"]["labels"]["alertname"], "GideonAlertsTest")
        self.assertEqual(
            _Handler.post_path,
            "/grafana/apis/notifications.alerting.grafana.app/v1beta1/namespaces/default/receivers/page-email/test",
        )

    def test_get_alerts_path_credentials_and_alert_fields(self) -> None:
        _Handler.alert_body = [
            {
                "labels": {"alertname": "One", "class": "page"},
                "annotations": {"summary": "First", "runbook": "#one"},
                "startsAt": "2099-01-02T03:04:05Z",
                "status": {"state": "active", "silencedBy": []},
            },
            {
                "labels": {"alertname": "Two"},
                "annotations": {},
                "startsAt": "2099-01-02T03:04:06Z",
                "status": {"state": "suppressed", "silencedBy": ["silence-id"]},
            },
        ]
        _Handler.alert_status = 200
        password = "alert-password"
        alerts = self.client(credential=("grafana-admin", password)).get_alerts()
        self.assertEqual(_Handler.alert_path, "/grafana/api/alertmanager/grafana/api/v2/alerts")
        self.assertEqual(
            _Handler.alert_headers["Authorization"],
            "Basic " + base64.b64encode(f"grafana-admin:{password}".encode()).decode(),
        )
        self.assertEqual(len(alerts), 2)
        self.assertIsInstance(alerts[0], Alert)
        self.assertEqual(alerts[0].labels["alertname"], "One")
        self.assertEqual(alerts[0].annotations["summary"], "First")
        self.assertEqual(alerts[0].starts_at, "2099-01-02T03:04:05Z")
        self.assertEqual(alerts[0].state, "active")
        self.assertFalse(alerts[0].silenced)
        self.assertTrue(alerts[1].silenced)

    def test_get_alerts_refuses_non_list_body_without_body_text(self) -> None:
        _Handler.alert_body = {"private": "response detail"}
        _Handler.alert_status = 200
        try:
            with self.assertRaises(GrafanaError) as ctx:
                self.client().get_alerts()
            self.assertIn("alert list", ctx.exception.problem)
            self.assertIn("apply", ctx.exception.fix)
            self.assertNotIn("response detail", str(ctx.exception))
        finally:
            _Handler.alert_body = []

    def test_get_alerts_refuses_non_success_status_without_body_text(self) -> None:
        _Handler.alert_body = {"private": "response detail"}
        _Handler.alert_status = 503
        try:
            with self.assertRaises(GrafanaError) as ctx:
                self.client().get_alerts()
            self.assertIn("503", ctx.exception.problem)
            self.assertIn("apply", ctx.exception.fix)
            self.assertNotIn("response detail", str(ctx.exception))
        finally:
            _Handler.alert_body = []
            _Handler.alert_status = 200

    def create_fictitious_silence(self, client: Client) -> str:
        zone = timezone(timedelta(hours=-6))
        return client.create_silence(
            "Fictitious alert rule",
            datetime(2099, 1, 2, 17, 45, tzinfo=zone),
            datetime(2099, 1, 2, 18, 15, tzinfo=zone),
            "Fictitious window comment",
            "Fictitious silence creator",
        )

    def test_create_silence_posts_exact_body_and_returns_accepted_id(self) -> None:
        self.assertEqual(self.create_fictitious_silence(self.client()), "fictitious-silence-id")
        self.assertEqual(_Handler.post_path, "/grafana/api/alertmanager/grafana/api/v2/silences")
        self.assertEqual(_Handler.post_method, "POST")
        self.assertEqual(_Handler.post_headers["Content-Type"], "application/json")
        self.assertEqual(_Handler.post_body, {
            "matchers": [{"name": "alertname", "value": "Fictitious alert rule", "isRegex": False, "isEqual": True}],
            "startsAt": "2099-01-02T23:45:00+00:00",
            "endsAt": "2099-01-03T00:15:00+00:00",
            "comment": "Fictitious window comment",
            "createdBy": "Fictitious silence creator",
        })

    def test_create_silence_reports_only_status_for_a_rejection(self) -> None:
        payload = b'{"message":"fictitious response detail"}'
        for status in (400, 401, 403, 429):
            with self.subTest(status=status), patch.object(_Handler, "silence_response", (status, payload)):
                with self.assertRaises(GrafanaError) as caught:
                    self.create_fictitious_silence(self.client())
                self.assertIs(type(caught.exception), GrafanaError)
                self.assertEqual(str(caught.exception), f"Grafana silence creation returned HTTP {status}.")
                self.assertNotIn("fictitious response detail", caught.exception.fix)

    def test_create_silence_is_unconfirmed_without_an_answer(self) -> None:
        with (
            patch.object(_Handler, "silence_response", None),
            self.assertRaises(grafana.SilenceCreationUnconfirmed) as caught,
        ):
            self.create_fictitious_silence(self.client())
        self.assertEqual(str(caught.exception), "Grafana silence creation received no HTTP response.")

    def test_create_silence_is_unconfirmed_for_unreadable_ids_and_server_errors(self) -> None:
        cases = (
            (202, b'{"message":"fictitious response detail"}'),
            (202, b'{"silenceID":42,"message":"fictitious response detail"}'),
            (202, b'{"silenceID":"","message":"fictitious response detail"}'),
            (202, b'["fictitious response detail"]'),
            (202, b'fictitious response detail'),
            (202, b'\xff fictitious response detail'),
            (204, b''),
            (500, b'{"message":"fictitious response detail"}'),
            (502, b'fictitious response detail'),
            (503, b'{"silenceID":"fictitious response detail"}'),
            (599, b''),
        )
        for status, payload in cases:
            with self.subTest(status=status, payload=payload), patch.object(_Handler, "silence_response", (status, payload)):
                with self.assertRaises(grafana.SilenceCreationUnconfirmed) as caught:
                    self.create_fictitious_silence(self.client())
                error = caught.exception
                self.assertIsInstance(error, GrafanaError)
                self.assertEqual(str(error), f"Grafana silence creation could not be confirmed (HTTP {status}).")
                self.assertNotIn("fictitious response detail", error.fix)

    def test_get_silences_reads_the_fields_and_skips_malformed_items(self) -> None:
        starts_at, ends_at = "2099-01-02T03:04:05Z", "2099-01-02T04:04:05Z"
        active_id, hand_made_id = "fictitious-active-silence", "fictitious-hand-made-silence"
        active_comment, hand_made_comment = "Fictitious planned work", "Fictitious hand-made silence"
        alertname = "Fictitious rule"
        first = {
            "id": active_id,
            "status": {"state": "active"},
            "comment": active_comment,
            "matchers": [
                {"name": "alertname", "value": "Fictitious pattern.*", "isRegex": True, "isEqual": True},
                {"name": "alertname", "value": alertname, "isRegex": False, "isEqual": True},
            ],
            "startsAt": starts_at,
            "endsAt": ends_at,
        }
        second = {
            **first,
            "id": hand_made_id,
            "status": {"state": "pending"},
            "comment": hand_made_comment,
            "matchers": [
                {"name": "job", "value": "fictitious-job", "isRegex": False},
                {"name": "alertname", "value": "Another fictitious rule", "isRegex": False, "isEqual": False},
            ],
        }
        malformed = {**first, "id": "fictitious-malformed-silence", "status": "active"}
        with patch.object(_Handler, "listed_silences", [first, malformed, second]):
            silences = self.client().get_silences()
        self.assertEqual(_Handler.list_silences_request, ("GET", _Handler.silence_collection_path))
        self.assertEqual(silences, (
            grafana.Silence(active_id, "active", active_comment, alertname, starts_at, ends_at),
            grafana.Silence(hand_made_id, "pending", hand_made_comment, "", starts_at, ends_at),
        ))

    def test_get_silences_refuses_non_list_bodies_without_body_text(self) -> None:
        for payload in (b'{"message":"fictitious response detail"}', b'fictitious response detail'):
            with self.subTest(payload=payload), patch.object(_Handler, "failure", (200, payload)):
                with self.assertRaises(GrafanaError) as caught:
                    self.client().get_silences()
                self.assertEqual(str(caught.exception), "Grafana returned an invalid silence list.")
                self.assertNotIn("fictitious response detail", caught.exception.fix)

    def test_expire_silence_deletes_the_percent_quoted_id(self) -> None:
        self.client().expire_silence("fictitious id/?#%")
        self.assertEqual(_Handler.expire_silence_request, (
            "DELETE", f"{_Handler.silence_prefix}fictitious%20id%2F%3F%23%25",
        ))

    def test_silence_lookup_and_expiry_refuse_failed_statuses_with_only_the_status(self) -> None:
        client = self.client()
        operations = (
            ("lookup", client.get_silences),
            ("expiry", lambda: client.expire_silence("fictitious-silence")),
        )
        private = "fictitious response detail"
        payload = json.dumps({"message": private}).encode()
        for status in (302, 400, 401, 403, 404, 502):
            with patch.object(_Handler, "failure", (status, payload)):
                for operation, call in operations:
                    with self.subTest(status=status, operation=operation):
                        with self.assertRaises(GrafanaError) as caught:
                            call()
                        self.assertIs(type(caught.exception), GrafanaError)
                        self.assertEqual(str(caught.exception), f"Grafana silence {operation} returned HTTP {status}.")
                        self.assertNotIn(private, caught.exception.fix)

    def test_credentialed_refusals_share_the_rotation_fix(self) -> None:
        self.addCleanup(report.set_installed_form, False)
        private = "fictitious response detail"
        payload = json.dumps({"message": private}).encode()
        fallback = "Inspect the fictitious Grafana logs."
        receiver = Receiver("page-email", "page", ())
        client = self.client(credential=(GRAFANA_ADMIN_USER, "fictitious-password"))
        operations = (
            ("alerts", client.get_alerts),
            ("receiver lookup", lambda: client.get_receiver("page")),
            ("receiver test", lambda: client.test_receiver(receiver, {"version": "1"})),
            ("list silences", client.get_silences),
            ("create silence", lambda: self.create_fictitious_silence(client)),
            ("expire silence", lambda: client.expire_silence("fictitious-silence")),
            ("request", lambda: client.request("GET", "/echo")),
        )
        for installed in (False, True):
            report.set_installed_form(installed)
            for status in (401, 403):
                with patch.object(_Handler, "failure", (status, payload)):
                    for operation, call in operations:
                        with self.subTest(installed=installed, status=status, operation=operation):
                            with self.assertRaises(grafana.SignInRefused) as caught:
                                call()
                            error = caught.exception
                            route = grafana.administrator_rotation_route()
                            self.assertEqual(
                                error.problem, f"Grafana refused the sign-in as {GRAFANA_ADMIN_USER}."
                            )
                            self.assertEqual(error.fix, route)
                            self.assertEqual(grafana.failure_fix(error, fallback), route)
                            self.assertNotIn(private, error.problem + error.fix)

    def test_other_status_and_credential_combinations_return_responses(self) -> None:
        credential = (GRAFANA_ADMIN_USER, "fictitious-password")
        body = {"message": "Fictitious HTTP failure."}
        payload = json.dumps(body).encode()
        for status, access in ((401, None), (403, None), (500, None), (500, credential)):
            with (
                self.subTest(status=status, credentialed=access is not None),
                patch.object(_Handler, "failure", (status, payload)),
            ):
                response = self.client(credential=access).request("GET", "/echo")
                self.assertEqual(response, Response(status, body))

    def test_failed_receiver_status_redacts_addresses_and_extracts_smtp_code(self) -> None:
        _Handler.post_response = {
            "status": "failure",
            "duration": "1ms",
            "error": "smtp returned 550 for alerts@example.invalid",
        }
        try:
            receiver = self.client().get_receiver("page")
            assert receiver is not None
            result = self.client().test_receiver(
                receiver,
                receiver.integrations[0],
                recipients=("alerts@example.invalid",),
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.smtp_code, 550)
            self.assertNotIn("alerts@example.invalid", result.problem or "")
            self.assertIn("<recipient>", result.problem or "")
            self.assertIn("/etc/gideon/secrets/smtp_password", result.fix)
        finally:
            _Handler.post_response = {"status": "success", "duration": "1ms"}

    def test_integration_without_version_refuses_apply(self) -> None:
        receiver = Receiver("page-email", "page", ())
        with self.assertRaises(GrafanaError) as ctx:
            self.client().test_receiver(
                receiver,
                {"uid": "page-email", "type": "email"},
            )
        self.assertIn("no version", ctx.exception.problem)
        self.assertIn("apply", ctx.exception.fix)

    def test_credentials_never_enter_an_error_or_client_repr(self) -> None:
        password = "private-grafana-password"
        client = Client(
            "http://127.0.0.1:1/grafana",
            credential=("grafana-admin", password),
        )
        with self.assertRaises(GrafanaError) as ctx:
            client.request("GET", "/api/health")
        self.assertNotIn(password, repr(client))
        self.assertNotIn(password, str(ctx.exception))
        self.assertNotIn(password, repr(ctx.exception))

    def test_sni_connection_uses_the_site_hostname(self) -> None:
        class Context:
            def __init__(self) -> None:
                self.server_hostname: str | None = None

            def wrap_socket(self, sock: object, *, server_hostname: str) -> object:
                self.server_hostname = server_hostname
                return sock

        context = Context()
        connection = SniHTTPSConnection(
            "127.0.0.1",
            443,
            context=context,  # type: ignore[arg-type]
            server_hostname="grafana.example.invalid",
            timeout=1,
        )
        connection.sock = object()
        with patch.object(http.client.HTTPConnection, "connect"):
            connection.connect()
        self.assertEqual(context.server_hostname, "grafana.example.invalid")


class AlertList(unittest.TestCase):
    """A partial alert list cannot establish how many pages are firing."""

    def test_get_alerts_requires_a_classifiable_entry_even_after_a_valid_one(self) -> None:
        client = grafana.Client("http://127.0.0.1/grafana")
        valid = {"labels": {}, "annotations": {}, "status": {"state": "active"}}
        for entry in (
            "private", {}, {"labels": {"class": "page"}, "annotations": {}},
            {**valid, "labels": []}, {**valid, "annotations": None},
            {**valid, "status": {}}, {**valid, "status": {"state": 42}},
        ):
            connection = canned_grafana_connection(200, [valid, entry])
            with self.subTest(entry=entry), patch.object(client, "_connection", return_value=connection):
                with self.assertRaises(GrafanaError) as caught:
                    client.get_alerts()
                self.assertEqual(caught.exception.problem, "Grafana returned an invalid alert list.")
                self.assertIn("apply", caught.exception.fix)
        with patch.object(client, "_connection", return_value=canned_grafana_connection(200, [])):
            self.assertEqual(client.get_alerts(), ())


class SignIn(unittest.TestCase):
    """One credential check over a fake HTTP transport, with no body text returned."""

    def check_sign_in(self, status: int) -> str | None:
        password = "fictitious-sign-in-password"
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = status
        response.read.return_value = json.dumps({"private": password}).encode()
        client = Client(
            "http://127.0.0.1/grafana",
            credential=(GRAFANA_ADMIN_USER, password),
        )
        with patch.object(client, "_connection", return_value=connection):
            problem = grafana.verify_sign_in(client)
        connection.request.assert_called_once_with(
            "GET",
            "/grafana/api/user",
            body=None,
            headers={
                "Accept": "application/json",
                "Authorization": "Basic " + base64.b64encode(
                    f"{GRAFANA_ADMIN_USER}:{password}".encode()
                ).decode(),
            },
        )
        connection.close.assert_called_once_with()
        self.assertNotIn(password, problem or "")
        return problem

    def test_success_statuses_accept_the_credential(self) -> None:
        for status in (200, 204, 299):
            with self.subTest(status=status):
                self.assertIsNone(self.check_sign_in(status))

    def test_failure_statuses_name_the_problem_without_body_text(self) -> None:
        for status in (401, 403, 500, 302):
            with self.subTest(status=status):
                problem = self.check_sign_in(status)
                if status in (401, 403):
                    self.assertEqual(problem, f"Grafana refused the sign-in as {GRAFANA_ADMIN_USER}.")
                else:
                    self.assertEqual(problem, f"Grafana sign-in returned HTTP {status}.")

    def test_returned_refusal_status_uses_the_same_sign_in_problem(self) -> None:
        client = Client("http://127.0.0.1/grafana")
        for status in (401, 403):
            with (
                self.subTest(status=status),
                patch.object(client, "request", return_value=Response(status, "fictitious detail")),
            ):
                self.assertEqual(
                    grafana.verify_sign_in(client), f"Grafana refused the sign-in as {GRAFANA_ADMIN_USER}."
                )

    def test_grafana_error_returns_its_problem(self) -> None:
        client = Client("http://127.0.0.1/grafana")
        failure = GrafanaError("Fictitious Grafana transport failure.")
        with patch.object(client, "request", side_effect=failure) as request:
            problem = grafana.verify_sign_in(client)
        self.assertEqual(problem, failure.problem)
        request.assert_called_once_with("GET", "/api/user")


class FailureFix(unittest.TestCase):
    def test_other_grafana_errors_use_the_callers_fallback(self) -> None:
        error = GrafanaError("Fictitious Grafana failure.", "Repair the fictitious receiver.")
        fallback = "Inspect the fictitious Grafana logs."
        self.assertEqual(grafana.failure_fix(error, fallback), fallback)


class WaitReady(unittest.TestCase):
    def test_wait_is_bounded_and_sleep_is_injectable(self) -> None:
        class Down:
            def request(self, method: str, path: str) -> Response:
                return Response(503)

        slept: list[float] = []
        result = wait_ready(Down(), attempts=3, sleep=slept.append)  # type: ignore[arg-type]
        self.assertFalse(result.ok)
        self.assertEqual(len(slept), 2)
        self.assertIn("503", result.problem or "")

    def test_transport_failure_is_fix_bearing(self) -> None:
        class Down:
            def request(self, method: str, path: str) -> Response:
                raise GrafanaError("Grafana request failed for /api/health.")

        result = wait_ready(Down(), attempts=2, sleep=lambda _: None)  # type: ignore[arg-type]
        self.assertFalse(result.ok)
        self.assertIn("then retry", result.fix)


if __name__ == "__main__":
    unittest.main()
