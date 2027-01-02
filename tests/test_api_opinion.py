"""Exercise session admission and the opinion route through the service's ASGI boundary."""

import asyncio
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import test_api_service
from psycopg import OperationalError
from test_turn_canonical import FICTITIOUS_PIPELINE
from test_turn_frontend import TOKEN, USER_ID
from test_turn_generation import record_with_rows

from gideon.api import opinion, opinionpage, opinionread
from gideon.api.app import create_app
from gideon.host.cas import object_path
from gideon.turn import caller, frontend

_ID = sha256(b"fictitious passage id").hexdigest()
_ENTRY = opinion.OPINION_PREFIX + _ID
_PAGE = _ENTRY + opinion.TEXT_SUFFIX
_COOKIE = f"{frontend.SESSION_COOKIE}={TOKEN}"
_PLANTED = "fixture-private-request"
_PASSAGE = "Fictitious passage <one>."
_TEXT = f"Fixture heading.\n{_PASSAGE}\nEnd of text."


class OpinionRoute(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = test_api_service.ApiService().settings()
        password = root / "password"
        password.write_text("fixture-reader-password", encoding="utf-8")
        self.settings = replace(
            settings, corpus_record=replace(settings.corpus_record, password_file=password), cas_root=root / "cas",
        )
        self.session = AsyncMock(return_value=httpx.Response(200, json={"id": USER_ID, "role": "user"}))
        self.connect = AsyncMock()
        self.now = 0.0
        app = create_app(
            self.settings, frontend_transport=httpx.MockTransport(self.session),
            record_connect=self.connect, turn_clock=lambda: self.now,
        )
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid",
        ))

    async def request(
        self, path: str, status: int, *, method: str = "GET", cookie: str | None = _COOKIE,
    ) -> httpx.Response:
        headers = {"cookie": cookie} if cookie is not None else {}
        with self.assertLogs("gideon.api.request", level="INFO") as log:
            response = await self.client.request(method, path, headers=headers)
        self.assertEqual(response.status_code, status)
        for key, value in opinionpage.HEADERS.items():
            self.assertEqual(response.headers[key], value)
        line, = log.output
        self.assertIn(f"{method} {opinion.OPINION_ROUTE} {status}", line)
        self.assertNotIn(_ID, line)
        for secret in (TOKEN, _PLANTED, _PASSAGE, USER_ID):
            self.assertNotIn(secret, line)
            self.assertNotIn(secret, response.headers.get("location", ""))
        if status != 200:
            self.assertNotIn(_PASSAGE, response.text)
        if status != 303:
            self.assertNotIn("location", response.headers)
        if method == "HEAD":
            self.assertEqual(response.content, b"")
        return response

    async def test_entry_replaces_the_fragment_and_verifies_only_the_session_cookie(self) -> None:
        for method in ("GET", "HEAD"):
            response = await self.request(f"{_ENTRY}?{_PLANTED}#other", 303, method=method, cookie=f"x=y; {_COOKIE}")
            self.assertEqual(response.headers["location"], f"{_PAGE}#passage")
        self.assertEqual(self.session.await_count, 2)
        assert self.session.await_args is not None
        request = self.session.await_args.args[0]
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertNotIn("cookie", request.headers)
        self.connect.assert_not_awaited()

    async def test_whole_page_and_head_both_recheck_the_session(self) -> None:
        digest = sha256(_TEXT.encode()).hexdigest()
        path = object_path(digest, self.settings.cas_root)
        path.parent.mkdir(parents=True)
        path.write_bytes(_TEXT.encode())
        start = _TEXT.index(_PASSAGE)
        chunk = (
            _ID, "fixture-doc", FICTITIOUS_PIPELINE, "fixture-section", "majority", start, start + len(_PASSAGE),
            sha256(_PASSAGE.encode()).hexdigest(), digest,
        )
        header = (
            "fixture-doc", "Fixture v. Example", "fixturecircuit", date(2099, 1, 1), False, None, "published",
            ["999 F.3d 100"], 1, None, None, None, None,
        )
        self.connect.side_effect = [record_with_rows([row])[0] for row in (chunk, header, chunk, header)]
        response = await self.request(f"{_PAGE}?{_PLANTED}", 200)
        self.assertIn("<title>Fixture v. Example,", response.text)
        self.assertIn('<mark id="passage">Fictitious passage &lt;one&gt;.</mark>', response.text)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        head = await self.request(_PAGE, 200, method="HEAD")
        self.assertEqual(head.headers["content-length"], str(len(response.content)))
        self.assertEqual(self.session.await_count, 2)
        self.assertEqual(self.connect.await_count, 4)

    async def test_missing_or_malformed_first_cookie_goes_to_sign_in_without_a_lookup(self) -> None:
        for cookie in (None, "other=value", "token=", "token=not/a/session", f"token=; {_COOKIE}", f"token=bad!; {_COOKIE}"):
            with self.subTest(cookie=cookie):
                response = await self.request(f"{_PAGE}?{_PLANTED}", 303, cookie=cookie)
                self.assertEqual(response.headers["location"], frontend.sign_in_address(_ENTRY))
        self.session.assert_not_awaited()
        self.connect.assert_not_awaited()

    async def test_only_the_first_session_cookie_is_verified(self) -> None:
        for headers in (
            [("Cookie", f"{_COOKIE}; token=second")],
            [("Cookie", _COOKIE), ("Cookie", "token=second")],
        ):
            self.session.reset_mock()
            response = await self.client.get(_ENTRY, headers=headers)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], f"{_PAGE}#passage")
            self.session.assert_awaited_once()
            assert self.session.await_args is not None
            self.assertEqual(self.session.await_args.args[0].headers["authorization"], f"Bearer {TOKEN}")
        self.connect.assert_not_awaited()

    async def test_sign_in_returns_only_to_the_validated_entry_or_root(self) -> None:
        for path, target in ((_ENTRY, _ENTRY), (_PAGE, _ENTRY), (f"{_PAGE}/{_PLANTED}", "/"), ("/o/", "/")):
            with self.subTest(path=path):
                response = await self.request(f"{path}?{_PLANTED}", 303, cookie=None)
                self.assertEqual(response.headers["location"], frontend.sign_in_address(target))
        self.session.assert_not_awaited()
        self.connect.assert_not_awaited()

    async def test_frontend_reply_controls_admission_before_any_record_read(self) -> None:
        for reply, status in (
            (httpx.Response(401), 303),
            (httpx.Response(403), 403),
            (httpx.Response(200, json={"role": "pending", "id": USER_ID}), 403),
            (httpx.Response(200, content=b"unreadable"), 403),
            (httpx.Response(500, text=_PLANTED), 503),
            (httpx.Response(502), 503),
            (httpx.ConnectError(_PLANTED), 503),
        ):
            with self.subTest(reply=type(reply).__name__, status=status):
                self.session.side_effect = [reply]
                response = await self.request(_PAGE, status)
                if status == 303:
                    self.assertEqual(response.headers["location"], frontend.sign_in_address(_ENTRY))
                elif status == 403:
                    self.assertEqual(response.text, opinionpage.not_permitted_page())
                else:
                    self.assertEqual(response.text, opinionpage.unavailable_page())
        self.connect.assert_not_awaited()

    async def test_deadline_and_late_success_both_refuse(self) -> None:
        async def stall(request: httpx.Request) -> httpx.Response:
            await asyncio.Future[None]()
            raise AssertionError("The deadline must cancel a stalled session read.")

        self.session.side_effect = stall
        with patch.object(caller, "ADMISSION_TIMEOUT_SECONDS", 0):
            response = await self.request(_PAGE, 503)
            self.assertEqual(response.text, opinionpage.unavailable_page())

        async def late(request: httpx.Request) -> httpx.Response:
            self.now += caller.ADMISSION_TIMEOUT_SECONDS
            return httpx.Response(200, json={"id": USER_ID, "role": "admin"})

        self.session.side_effect = late
        await self.request(_PAGE, 503)
        self.connect.assert_not_awaited()

    async def test_router_leaves_methods_and_bad_addresses_to_the_endpoint(self) -> None:
        for query in ("", f"?secret={_PLANTED}"):
            for method, path, status in (
                ("POST", _ENTRY, 405), ("OPTIONS", _PAGE, 405),
                ("GET", _ENTRY + "/", 404), ("GET", _PAGE + "/" + _PLANTED, 404),
                ("GET", "/o/", 404), ("GET", _ENTRY.upper().replace("/O/", "/o/"), 404),
                ("GET", _ENTRY[:-1], 404), ("GET", _ENTRY + "%0A" + _PLANTED, 404),
            ):
                with self.subTest(method=method, path=path, query=query):
                    self.session.reset_mock()
                    response = await self.request(path + query, status, method=method)
                    if status == 405:
                        self.assertEqual(response.headers["allow"], "GET, HEAD")
                        self.session.assert_not_awaited()
                    else:
                        self.assertEqual(response.text, opinionpage.not_found_page())
                        self.session.assert_awaited_once()
        self.connect.assert_not_awaited()

    async def test_decoded_path_and_real_query_choose_the_redirect_independently(self) -> None:
        encoded = f"/o/%{ord(_ID[0]):02X}{_ID[1:]}"
        for path in (encoded, f"{_ENTRY}?{_PLANTED}"):
            response = await self.request(path, 303)
            self.assertEqual(response.headers["location"], f"{_PAGE}#passage")
        for path in (encoded.replace("%", "%25"), f"{_ENTRY}%3F{_PLANTED}"):
            response = await self.request(path, 404)
            self.assertEqual(response.text, opinionpage.not_found_page())
        self.connect.assert_not_awaited()

    async def test_matter_and_unknown_have_the_same_response(self) -> None:
        self.connect.side_effect = [record_with_rows([])[0] for _ in range(2)]
        for category in ("matter", "unknown"):
            passage_id = sha256(category.encode()).hexdigest()
            response = await self.request(f"/o/{passage_id}/text", 404)
            self.assertEqual(response.content, opinionpage.not_found_page().encode())

    async def test_all_read_refusals_keep_diagnostics_out_of_the_page_and_log(self) -> None:
        for failure, status, page in (
            (opinionread.OpinionReadFailure("invalid"), 500, opinionpage.not_shown_page),
            (opinionread.OpinionReadFailure("timeout"), 503, opinionpage.unavailable_page),
            (opinionread.OpinionReadFailure("unavailable"), 503, opinionpage.unavailable_page),
            (RuntimeError(_TEXT), 500, opinionpage.not_shown_page),
        ):
            with self.subTest(failure=failure):
                self.connect.side_effect = failure
                with self.assertLogs("gideon.api.opinion", level="WARNING") as captured:
                    response = await self.request(_PAGE, status)
                self.assertEqual(response.text, page())
                self.assertEqual([row.getMessage() for row in captured.records], [type(failure).__name__])
        self.connect.side_effect = OperationalError(_TEXT)
        with self.assertLogs("gideon.api.opinion", level="WARNING") as captured:
            await self.request(_PAGE, 503, method="HEAD")
        self.assertNotIn(_TEXT, repr(captured.output))
        self.assertEqual([row.getMessage() for row in captured.records], ["OpinionReadFailure"])
        self.connect.side_effect = RuntimeError(_TEXT)
        with self.assertLogs("gideon.api.opinion", level="WARNING") as captured:
            await self.request(_PAGE, 500, method="HEAD")
        self.assertEqual([row.getMessage() for row in captured.records], ["RuntimeError"])
