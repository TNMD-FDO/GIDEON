"""Matter status replies, admission incidents and private record data over ASGI."""

import asyncio
import json
from unittest.mock import AsyncMock

import httpx
from starlette.types import Message, Receive, Scope, Send
from test_turn_endpoint import (
    CHAT_ID,
    TurnEndpointFixture,
    checked_log_fields,
    session_reply,
)
from test_turn_frontend import KB_ID, KNOWLEDGE_ROUTE, SESSION_ROUTE, USER_ID

from gideon.api.app import create_app
from gideon.turn import admission, denial, endpoint, matterstatus

OTHER = "invented-cypress"
TOKEN = "fixture.session.status-invented"
NAME = "Invented cypress ledger.zip"
FIELDS = {"kb_ids": [KB_ID], "session_token": TOKEN}


class MatterStatus(TurnEndpointFixture):
    def setUp(self) -> None:
        super().setUp()
        self.frontend_replies = {
            SESSION_ROUTE: session_reply(TOKEN),
            **{KNOWLEDGE_ROUTE + kb: httpx.Response(200, json={"id": kb}) for kb in (KB_ID, OTHER)},
        }
        self.reader = AsyncMock(side_effect=lambda **_: self.ready.snapshot()[0])

    def status(
        self, fields: object = FIELDS, *, eval_caller: bool = False, private: tuple[str, ...] = (),
    ) -> httpx.Response:
        self.frontend_requests.clear()
        self.trips.clear()
        self.dispatch.reset_mock()
        self.audit_connect.reset_mock()
        self.audit_connection.reset_mock()
        self.reader.reset_mock()
        app = create_app(
            self.settings, frontend_transport=httpx.MockTransport(self.frontend_upstream),
            record_connect=self.reader, audit_connect=self.audit_connect,
        )
        self.order: list[str] = []

        async def observe(scope: Scope, receive: Receive, send: Send) -> None:
            async def observed(message: Message) -> None:
                if message["type"] == "http.response.start":
                    self.order.append("reply")
                await send(message)

            await app(scope, receive, observed)

        async def run() -> httpx.Response:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=observe), base_url="http://fixture-api",
            ) as client:
                return await client.post(
                    matterstatus.STATUS_PATH, headers=self.headers(self.settings, eval_caller=eval_caller),
                    content=fields if isinstance(fields, bytes) else json.dumps(fields).encode(),
                )

        with self.assertLogs(level="DEBUG") as captured:
            response = asyncio.run(run())
        self.turn_logs = [record for record in captured.records if record.name == "gideon.turn"]
        for record in captured.records:
            for secret in (KB_ID, OTHER, NAME, TOKEN, USER_ID, CHAT_ID, *private):
                self.assertNotIn(secret, record.getMessage())
                self.assertNotIn(secret, repr(checked_log_fields(record)))
        self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(self.trips, [])
        self.dispatch.assert_not_called()
        return response

    def test_invalid_shapes_are_rejected_before_admission(self) -> None:
        over = [f"invented-{i}" for i in range(admission._KB_IDS_LIMIT + 1)]
        for fields, word in (
            (b"{", None), ([], None), ({NAME: TOKEN}, None), ({**FIELDS, "message": NAME}, "message"),
            ({}, "kb_ids"), ({"kb_ids": []}, "kb_ids"), ({"kb_ids": KB_ID}, "kb_ids"),
            ({"kb_ids": [KB_ID, 2]}, "kb_ids"), ({"kb_ids": ["bad/id"]}, "kb_ids"), ({"kb_ids": over}, "kb_ids"),
            ({**FIELDS, "session_token": 4}, "session_token"), ({**FIELDS, "session_token": None}, "session_token"),
            (json.dumps(FIELDS).encode().ljust(endpoint._BODY_LIMIT_BYTES + 1), None),
        ):
            with self.subTest(fields=type(fields), word=word):
                response = self.status(fields)
                self.assert_refused(response, 400, "invalid_request", word)
                self.assertNotIn(NAME, response.text)
                self.assertNotIn(TOKEN, response.text)
                self.assertEqual(self.frontend_requests, [])
                self.reader.assert_not_called()
                self.audit_connect.assert_not_called()

    def test_a_body_at_both_bounds_keeps_one_read_per_distinct_grant(self) -> None:
        ids = [f"fixture-grant-{index}" for index in range(admission._KB_IDS_LIMIT)]
        for kb in ids:
            self.frontend_replies[KNOWLEDGE_ROUTE + kb] = httpx.Response(200, json={"id": kb})
        body = json.dumps({**FIELDS, "kb_ids": [*ids, ids[0]]}).encode().ljust(endpoint._BODY_LIMIT_BYTES)
        response = self.status(body, private=tuple(ids))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()["matters"]), set(ids))
        self.assertEqual(self.frontend_requests[0].url.path, SESSION_ROUTE)
        self.assertCountEqual([request.url.path for request in self.frontend_requests[1:]], [KNOWLEDGE_ROUTE + kb for kb in ids])
        self.reader.assert_awaited_once()
        self.audit_connect.assert_not_called()

    def test_no_session_is_one_incident_before_the_reply_even_for_eval(self) -> None:
        self.audit_connection.close.side_effect = lambda: self.order.append("closed")
        response = self.status({"kb_ids": [KB_ID, KB_ID]}, eval_caller=True)
        self.assert_refused(response, 403, "caller_not_admitted")
        self.assertEqual(self.order, ["closed", "reply"])
        row = self.audit_row()
        self.assertEqual((row["kind"], row["user_id"], row["chat_id"]), (denial.DENIAL_KIND, None, CHAT_ID))
        self.assertEqual(row["kb_ids"], [KB_ID])
        self.assertEqual(row["detail"], {"reason": "no_session", "result": "denied", "claim": "eval", "failures": []})
        self.assertEqual(self.frontend_requests, [])
        self.reader.assert_not_called()

    def test_a_denied_id_refuses_the_group_and_records_only_the_failed_check(self) -> None:
        self.audit_connection.close.side_effect = lambda: self.order.append("closed")
        self.frontend_replies[KNOWLEDGE_ROUTE + OTHER] = httpx.Response(403, text=NAME)
        response = self.status({**FIELDS, "kb_ids": [KB_ID, OTHER, KB_ID]})
        self.assert_refused(response, 403, "kb_access_denied", "kb_ids")
        self.assertEqual(self.order, ["closed", "reply"])
        self.assertCountEqual([request.url.path for request in self.frontend_requests], [
            SESSION_ROUTE, KNOWLEDGE_ROUTE + KB_ID, KNOWLEDGE_ROUTE + OTHER,
        ])
        row = self.audit_row()
        self.assertEqual((row["kind"], row["user_id"], row["kb_ids"]), (denial.DENIAL_KIND, USER_ID, [KB_ID, OTHER]))
        self.assertEqual(row["detail"], {
            "reason": "kb_not_readable", "result": "denied", "claim": "user", "failures": [{"kb_id": OTHER, "reply": 403}],
        })
        self.assertNotIn(TOKEN, repr(row))
        self.assertNotIn(NAME, repr(row))
        self.assertNotIn(OTHER, response.text)
        self.reader.assert_not_called()

    def test_a_rejected_session_and_an_unavailable_frontend_keep_their_incident_words(self) -> None:
        for reply, http_status, code, word in (
            (401, 401, "session_not_verified", "session_token"), (503, 503, "frontend_unavailable", "admission"),
        ):
            with self.subTest(reply=reply):
                self.frontend_replies[SESSION_ROUTE] = httpx.Response(reply, text=NAME)
                response = self.status()
                self.assert_refused(response, http_status, code, word)
                self.assertEqual([request.url.path for request in self.frontend_requests], [SESSION_ROUTE])
                row = self.audit_row()
                self.assertEqual(row["kind"], denial.DENIAL_KIND)
                self.assertIsNone(row["user_id"])
                self.assertEqual(row["detail"], {
                    "reason": code, "result": "denied", "claim": "user", "failures": [], "session_reply": reply,
                })
                self.reader.assert_not_called()

    def test_each_matter_has_its_own_name_limit_and_the_union_counts_shared_documents_once(self) -> None:
        cap = matterstatus.STATUS_FAILED_LIMIT
        all_names: list[str] = []
        for key in (KB_ID, OTHER, None):
            for i in range(cap):
                name = f"Invented {key or 'union'} {i:03}.zip"
                all_names.append(name)
                self.ready.failed.append((key, f"{i:064x}", name, True, {"encrypted": 2}))
            self.ready.failed.append((key, None, None, None, {"damaged": 3}))
        failed = 2 * cap + 3
        self.ready.counts = [(KB_ID, 2, 1, failed), (OTHER, 1, 2, failed), (None, 2, 2, failed)]
        response = self.status({**FIELDS, "kb_ids": [OTHER, KB_ID, OTHER]}, private=tuple(all_names))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(set(response.json()), {"matters", "all"})
        self.assertEqual(response.json()["all"], {"ready": 2, "processing": 2, "failed": failed, "total": failed + 4})
        self.assertEqual(set(response.json()["matters"]), {KB_ID, OTHER})
        for kb, ready, processing in ((KB_ID, 2, 1), (OTHER, 1, 2)):
            self.assertEqual(response.json()["matters"][kb], {
                "ready": ready, "processing": processing, "failed": failed, "total": failed + 3,
                "failed_documents": [
                    {"name": f"Invented {kb} {i:03}.zip", "container": True, "reasons": {"encrypted": 2}} for i in range(cap)
                ],
                "failed_more": {"damaged": 3},
            })
        self.assertCountEqual([request.url.path for request in self.frontend_requests], [
            SESSION_ROUTE, KNOWLEDGE_ROUTE + OTHER, KNOWLEDGE_ROUTE + KB_ID,
        ])
        for request in self.frontend_requests:
            self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(self.ready.grants, sorted([KB_ID, OTHER]))
        self.reader.assert_awaited_once()
        self.ready.connections[0].close.assert_awaited_once()
        self.audit_connect.assert_not_called()
        self.assertEqual(self.turn_logs, [])

    def test_a_malformed_permission_reply_grants_no_read(self) -> None:
        self.frontend_replies[KNOWLEDGE_ROUTE + KB_ID] = httpx.Response(200, json={"id": OTHER})
        response = self.status()
        self.assert_refused(response, 403, "kb_access_denied", "kb_ids")
        self.assertEqual(self.audit_row()["detail"]["failures"], [{"kb_id": KB_ID, "reply": "invalid"}])
        self.assertNotIn(KB_ID, response.text)
        self.assertNotIn(OTHER, response.text)
        self.reader.assert_not_called()

    def test_record_failures_have_fixed_bodies_and_no_incident(self) -> None:
        for error, status, code, word in (
            (OSError(NAME), 503, "record_unavailable", "ready_count"),
            (None, 502, "record_reply_invalid", "ready_count"),
            (RuntimeError(NAME), 500, "internal_error", None),
        ):
            with self.subTest(code=code):
                self.ready.counts = []
                self.ready.error = error
                response = self.status()
                self.assert_refused(response, status, code, word)
                self.assertNotIn(NAME, response.text)
                self.assertNotIn(KB_ID, response.text)
                self.assertNotIn(TOKEN, response.text)
                self.audit_connect.assert_not_called()
                self.ready.connections[-1].close.assert_awaited_once()
                if status == 500:
                    self.assertIn("exception=RuntimeError", self.turn_logs[0].getMessage())
                    self.assertNotIn("RuntimeError", response.text)

    def test_a_stalled_connect_expires_under_ready_count(self) -> None:
        cancelled = asyncio.Event()

        async def stall(**_: object) -> None:
            try:
                await asyncio.Future[None]()
            finally:
                cancelled.set()

        self.reader.side_effect = stall
        self.assert_refused(self.status(), 504, "retrieval_timeout", "ready_count")
        self.assertTrue(cancelled.is_set())
        self.reader.assert_awaited_once()
        self.audit_connect.assert_not_called()

    def test_turn_and_status_show_the_same_figures_for_one_matter(self) -> None:
        fields = self.full_matter(only=True)
        self.ready.counts = [(key, 1, 2, 4) for key in (KB_ID, None)]
        self.ready.failed = [
            (key, "f" * 64, NAME, True, {"encrypted": 3, "archive-nesting": 1}) for key in (KB_ID, None)
        ]
        terminal = self.read_events(self.request(
            payload=fields, private_values=(fields["session_token"],), answer_values=(NAME,),
        ))[-1][1]
        part, = (item for item in terminal["parts"] if item["kind"] == "matter_documents")
        response = self.status({"kb_ids": [KB_ID], "session_token": fields["session_token"]}, private=(fields["session_token"],))
        self.assertEqual(response.status_code, 200)
        matter = response.json()["matters"][KB_ID]
        self.assertEqual(response.json()["all"], part["counts"])
        self.assertEqual(matter, {**part["counts"], "failed_documents": part["failed"], "failed_more": part["failed_more"]})
        self.assertEqual(matter["failed_documents"], [
            {"name": NAME, "container": True, "reasons": {"encrypted": 3, "archive-nesting": 1}},
        ])
        self.assertIn(NAME, part["text"])
        self.assertEqual(matter["failed_more"], {})
        self.audit_connect.assert_not_called()

