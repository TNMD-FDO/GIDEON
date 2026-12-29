"""The frontend feedback boundary and office rating summary."""

import ast
import json
import re
import subprocess
import unittest
from collections.abc import Iterable
from dataclasses import FrozenInstanceError, asdict, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, get_args
from unittest.mock import Mock, patch

from gideon.evaluation.record import METRICS_ROLE, reader_logs_fix
from gideon.guardrail.families import REFUSAL_BY_FAMILY
from gideon.host import owui, owuifeedbackshapes, retention, secrets
from gideon.host.owuifeedbackshapes import FEEDBACK_IDS_ROUTE, FEEDBACK_LIST_ROUTE
from gideon.host.render.owui import ALLOWED_ENDPOINTS, GENERAL_MODEL_ID, LEGAL_PIPE_ID
from gideon.host.report import Problem
from gideon.host.sysio import Command, Host, PathLike
from gideon.improvement import owuifeedback, ratings, turnjoin
from gideon.improvement.feedback import (
    DOWN_REASONS,
    NO_REASON,
    DownReason,
    FeedbackReading,
    FeedbackRecord,
    Rating,
    SectionRatings,
)
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    TIME_FORMAT,
    Context,
    feedback,
    guardrail,
    once,
    read_rows,
)
from gideon.improvement.triggers import TriggerRegistry

ROOT = Path(__file__).resolve().parent.parent
PAGE_PATH = ROOT / "tests/fixtures/frontend/feedback-list.json"
SITE_PATH = Path("/tmp/fictional-feedback/site.yaml")
SITE_TEXT = (ROOT / "config/site.example.yaml").read_text(encoding="utf-8")
SENTINEL = "FICTIONAL_FEEDBACK_SENTINEL_7Q"


class FakeHost:
    """A dict-backed host for feedback files and metrics-role reads."""

    def __init__(self, *, include_site: bool = True, secret: str | None = "fictional-key") -> None:
        self.files = {}
        if include_site:
            self.files[str(SITE_PATH)] = SITE_TEXT
        if secret is not None:
            self.files[str(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET))] = secret
        self.unreadable: set[str] = set()
        self.reads: list[str] = []
        self.run_calls: list[tuple[tuple[str, ...], str]] = []
        self.kept_stdout = ""
        self.turn_log_stdout = ""
        self.turn_log_returncode = 0
        self.euid = 0

    def geteuid(self) -> int:
        return self.euid

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = str(path)
        self.reads.append(key)
        if key in self.unreadable:
            raise PermissionError("fictional unreadable secret")
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def run(self, argv: Command, *, input: str) -> subprocess.CompletedProcess[str]:
        self.run_calls.append((tuple(argv), input))
        if "FROM public.turn_log" in input:
            return subprocess.CompletedProcess(argv, self.turn_log_returncode, self.turn_log_stdout, SENTINEL)
        if "FROM kept_turns" in input:
            return subprocess.CompletedProcess(argv, 0, self.kept_stdout, "")
        raise AssertionError(f"unexpected command: {argv}")


class FakeClient:
    def __init__(self, pages: list[owui.Response]) -> None:
        self.pages = pages
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path: str, **kwargs: object) -> owui.Response:
        del kwargs
        self.calls.append((method, path))
        if len(self.calls) <= len(self.pages):
            return self.pages[len(self.calls) - 1]
        return self.pages[-1]


def _page() -> dict[str, object]:
    return json.loads(PAGE_PATH.read_text(encoding="utf-8"))


def _rated_item(model: str, identifier: str, rating: int, created_at: int) -> dict[str, object]:
    return {
        "id": identifier,
        "type": owuifeedbackshapes.RATING_TYPE,
        "data": {"rating": rating, "model_id": model},
        "meta": {"chat_id": "fictional-chat", "message_id": "fictional-message"},
        "created_at": created_at,
    }


def _response(body: object, status: int = 200) -> owui.Response:
    return owui.Response(status, body)


def _reader(
    pages: list[owui.Response],
    *,
    include_site: bool = True,
    secret: str | None = "fictional-key",
) -> tuple[FakeHost, FakeClient, FeedbackReading | Problem]:
    host = FakeHost(include_site=include_site, secret=secret)
    client = FakeClient(pages)
    result = owuifeedback.read(
        cast(Host, host),
        SITE_PATH,
        lambda **kwargs: cast(owui.Client, _check_factory(client, kwargs)),
    )
    return host, client, result


def _check_factory(client: FakeClient, kwargs: dict[str, object]) -> FakeClient:
    if kwargs.get("api_key") != "fictional-key":
        raise AssertionError("the adapter did not pass its fake key")
    return client


def _admitted(path: str, endpoint: str) -> bool:
    return path == endpoint or path.startswith(endpoint + "/")


class FeedbackShapes(unittest.TestCase):
    def test_evaluations_routes_are_spelled_only_in_the_shapes_module(self) -> None:
        modules = {
            path.relative_to(ROOT).as_posix()
            for path in (ROOT / "gideon").rglob("*.py")
            if "/api/v1/evaluations" in path.read_text(encoding="utf-8")
        }
        self.assertEqual(modules, {"gideon/host/owuifeedbackshapes.py"})

    def test_chat_path_quotes_the_id_as_one_segment(self) -> None:
        self.assertEqual(owuifeedbackshapes.chat_path("fictional/chat%2F"), "/api/v1/chats/fictional%2Fchat%252F")

    def test_page_path_and_envelope(self) -> None:
        self.assertEqual(owuifeedbackshapes.page_path(7), f"{FEEDBACK_LIST_ROUTE}?page=7")
        page = _page()
        self.assertEqual(owuifeedbackshapes.read_envelope(page), (page["items"], page["total"]))
        invalid_bodies: tuple[object, ...] = (
            {"total": 1}, {"items": []}, {"items": [], "total": True},
        )
        for body in invalid_bodies:
            with self.subTest(body=body):
                self.assertIsNone(owuifeedbackshapes.read_envelope(body))

    def test_feedback_ids_route_and_rows(self) -> None:
        self.assertEqual(FEEDBACK_IDS_ROUTE, "/api/v1/evaluations/feedbacks/all/ids")
        self.assertFalse(any(_admitted(FEEDBACK_IDS_ROUTE, endpoint) for endpoint in ALLOWED_ENDPOINTS))
        row = {"id": "fictional-rating", "user_id": "fictional-user", "created_at": 10, "updated_at": 12}
        self.assertEqual(owuifeedbackshapes.read_ids([row]), [row])
        self.assertEqual(owuifeedbackshapes.read_ids([]), [])
        for body in (None, False, 1, 1.5, "fictional", row, (row,)):
            with self.subTest(body=body):
                self.assertIsNone(owuifeedbackshapes.read_ids(body))
        self.assertEqual(owuifeedbackshapes.read_listed_item(row), owuifeedbackshapes.ListedItem(**row))
        record = {**row, "meta": {"chat_id": "fictional-chat"}, "data": {"model_id": "fictional-model"}}
        self.assertEqual(
            owuifeedbackshapes.read_listed_item(record),
            owuifeedbackshapes.ListedItem(**row, chat_id="fictional-chat", model_id="fictional-model"),
        )

    def test_listed_item_reads_raw_fields_without_exposing_them_in_repr(self) -> None:
        items = _page()["items"]
        assert isinstance(items, list)
        item = items[0]
        listed = owuifeedbackshapes.read_listed_item(item)
        self.assertEqual(
            listed,
            owuifeedbackshapes.ListedItem(
                type=item["type"],
                id=item["id"],
                user_id=item["user_id"],
                created_at=item["created_at"],
                updated_at=item["updated_at"],
                rating=item["data"]["rating"],
                reason=item["data"]["reason"],
                model_id=item["data"]["model_id"],
                chat_id=item["meta"]["chat_id"],
                message_id=item["meta"]["message_id"],
            ),
        )
        self.assertEqual(listed.reason, SENTINEL)
        self.assertEqual(repr(listed), type(listed).__name__)
        self.assertNotIn(SENTINEL, repr(listed))
        with self.assertRaises(FrozenInstanceError):
            listed.reason = "fictional replacement"  # type: ignore[misc]
        self.assertFalse(hasattr(listed, "__dict__"))

        self.assertEqual(
            owuifeedbackshapes.read_listed_item({**item, "data": "fictional data"}),
            replace(listed, rating=None, reason=None, model_id=None),
        )
        self.assertEqual(
            owuifeedbackshapes.read_listed_item({**item, "meta": "fictional meta"}),
            replace(listed, chat_id=None, message_id=None),
        )
        self.assertEqual(
            owuifeedbackshapes.read_listed_item("fictional item"),
            owuifeedbackshapes.ListedItem(),
        )

    def test_seam_vocabulary_matches_the_shapes_without_importing_them(self) -> None:
        self.assertEqual(tuple(owuifeedbackshapes.RATING_VALUES.values()), get_args(Rating.__value__))
        self.assertEqual(owuifeedbackshapes.DOWN_REASONS, DOWN_REASONS)
        self.assertEqual(owuifeedbackshapes.DOWN_REASONS, get_args(DownReason.__value__))

        source = ROOT / "gideon/improvement/feedback.py"
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn("owuifeedbackshapes", (node.module or "").split("."))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for imported in node.names:
                    self.assertNotIn("owuifeedbackshapes", imported.name.split("."))


class FeedbackBoundary(unittest.TestCase):
    def test_record_is_six_field_frozen_slotted_and_excludes_frontend_text(self) -> None:
        self.assertEqual(
            tuple(field.name for field in fields(FeedbackRecord)),
            ("rating", "chat_id", "message_id", "model_id", "created_at", "reason"),
        )
        self.assertEqual(
            FeedbackRecord.__slots__,
            ("rating", "chat_id", "message_id", "model_id", "created_at", "reason"),
        )
        record = FeedbackRecord("up", "fictional-chat", "fictional-message", "fictional-model", 7)
        self.assertIsNone(record.reason)
        with self.assertRaises(FrozenInstanceError):
            record.rating = "down"  # type: ignore[misc]
        with self.assertRaises((AttributeError, TypeError)):
            record.extra = SENTINEL  # type: ignore[attr-defined]

        page = _page()
        decoded = owuifeedback.decode_page(page)
        self.assertIsInstance(decoded, FeedbackReading)
        assert isinstance(decoded, FeedbackReading)
        items = page["items"]
        assert isinstance(items, list)
        self.assertEqual(len(decoded.records), len(items))
        for value in decoded.records:
            self.assertNotIn(SENTINEL, repr(value))
            self.assertNotIn(SENTINEL, str(value))
            self.assertNotIn(SENTINEL, repr(asdict(value)))
        self.assertNotIn(SENTINEL, repr(decoded))
        self.assertNotIn(SENTINEL, str(decoded))
        self.assertNotIn(SENTINEL, repr(asdict(decoded)))

    def test_bad_items_are_skipped_and_counted(self) -> None:
        valid = cast(list[dict[str, object]], _page()["items"])[0]
        cases = ("string rating", "boolean rating", "missing id", "another type", "non-integer time")
        for case in cases:
            with self.subTest(case=case):
                item = json.loads(json.dumps(valid))
                if case == "string rating":
                    item["data"]["rating"] = "-1"
                elif case == "boolean rating":
                    item["data"]["rating"] = True
                elif case == "missing id":
                    del item["meta"]["message_id"]
                elif case == "another type":
                    item["type"] = "comment"
                else:
                    item["created_at"] = 1.5
                reading = owuifeedback.decode_items([item])
                self.assertEqual(reading.records, ())
                self.assertEqual(reading.skipped, 1)

    def test_missing_required_fields_skip_but_missing_reason_does_not(self) -> None:
        for group, field in (
            ("data", "rating"),
            ("data", "model_id"),
            ("meta", "chat_id"),
            ("meta", "message_id"),
            (None, "created_at"),
        ):
            with self.subTest(field=field):
                item = _rated_item("fictional-model", "fictional-rating", -1, 7)
                container = item if group is None else cast(dict[str, object], item[group])
                del container[field]
                self.assertEqual(owuifeedback.decode_items([item]), FeedbackReading((), 1))

        bare_thumb = _rated_item("fictional-model", "fictional-rating", -1, 7)
        self.assertEqual(
            owuifeedback.decode_items([bare_thumb]),
            FeedbackReading((
                FeedbackRecord("down", "fictional-chat", "fictional-message", "fictional-model", 7),
            ), 0),
        )

    def test_rating_mapping_and_page_shape(self) -> None:
        self.assertEqual(owuifeedbackshapes.RATING_VALUES, {1: "up", -1: "down"})
        self.assertEqual(owuifeedback.decode_rating(1), "up")
        self.assertEqual(owuifeedback.decode_rating(-1), "down")
        for invalid in (True, False, 0, 2, "1", None):
            with self.subTest(rating=invalid):
                self.assertIsNone(owuifeedback.decode_rating(invalid))
        page = _page()
        reading = owuifeedback.decode_page(page)
        self.assertIsInstance(reading, FeedbackReading)
        assert isinstance(reading, FeedbackReading)
        self.assertEqual(reading.skipped, 0)
        items = page["items"]
        assert isinstance(items, list)
        for item, record in zip(items, reading.records, strict=True):
            with self.subTest(item=item["id"]):
                data = item["data"]
                self.assertEqual(record.model_id, data["model_id"])
                self.assertEqual(record.rating, owuifeedbackshapes.RATING_VALUES[data["rating"]])
                if item["id"].startswith("fictional-listed-"):
                    self.assertEqual(record.reason, data["reason"])
                else:
                    self.assertIsNone(record.reason)
        self.assertEqual(FEEDBACK_LIST_ROUTE, "/api/v1/evaluations/feedbacks/list")
        self.assertIn(FEEDBACK_LIST_ROUTE, ALLOWED_ENDPOINTS)
        self.assertTrue(any(_admitted(FEEDBACK_LIST_ROUTE, endpoint) for endpoint in ALLOWED_ENDPOINTS))
        self.assertFalse(any(
            _admitted("/api/v1/evaluations/feedbacks/all/export", endpoint)
            for endpoint in ALLOWED_ENDPOINTS
        ))

    def test_reason_vocabulary_and_decoder(self) -> None:
        items = _page()["items"]
        assert isinstance(items, list)
        # The fixture lists the eight down reasons in frontend order.
        listed = tuple(
            item["data"]["reason"] for item in items if item["id"].startswith("fictional-listed-")
        )
        self.assertEqual(
            DOWN_REASONS,
            (
                "dont_like_the_style", "too_verbose", "not_helpful", "not_factually_correct",
                "didnt_fully_follow_instructions", "refused_when_it_shouldnt_have", "being_lazy", "other",
            ),
        )
        self.assertEqual(DOWN_REASONS, listed)
        reading = owuifeedback.decode_page(_page())
        assert isinstance(reading, FeedbackReading)
        self.assertNotIn(SENTINEL, repr(reading))
        self.assertEqual(NO_REASON, "none")
        for reason in listed:
            with self.subTest(reason=reason):
                self.assertEqual(owuifeedback.decode_reason("down", reason), reason)
                self.assertIsNone(owuifeedback.decode_reason("up", reason))

        up_reason = next(
            item["data"]["reason"] for item in items if item["id"] == "fictional-flipped-rating"
        )
        invalid_reasons: tuple[object, ...] = (
            None, True, False, 1, 1.5, [], {}, "", NO_REASON, up_reason, SENTINEL,
            listed[0].upper(), f" {listed[0]} ",
        )
        for invalid in invalid_reasons:
            with self.subTest(invalid=invalid):
                self.assertIsNone(owuifeedback.decode_reason("down", invalid))

    def test_walk_reads_two_pages_honours_total_and_drops_repeated_ids(self) -> None:
        source = _page()
        items = cast(list[dict[str, object]], source["items"])
        first = {"items": [items[0]], "total": 2}
        second = {"items": [items[0], items[1]], "total": 2}
        _, client, result = _reader([_response(first), _response(second)])
        self.assertIsInstance(result, FeedbackReading)
        assert isinstance(result, FeedbackReading)
        self.assertEqual(len(result.records), 2)
        self.assertEqual(client.calls, [("GET", f"{FEEDBACK_LIST_ROUTE}?page=1"), ("GET", f"{FEEDBACK_LIST_ROUTE}?page=2")])

    def test_malformed_rating_ids_are_never_quoted_and_other_models_are_filtered_first(self) -> None:
        malformed = f"{SENTINEL}.example"
        for field in ("chat_id", "message_id", "model_id"):
            item = _rated_item(LEGAL_PIPE_ID, "fictional-rating", -1, 10)
            target = "data" if field == "model_id" else "meta"
            cast(dict[str, object], item[target])[field] = malformed
            for model in (LEGAL_PIPE_ID, None):
                with self.subTest(field=field, model=model):
                    reading = owuifeedback.decode_items([item], model_id=model)
                    skipped = 0 if field == "model_id" and model is not None else 1
                    self.assertEqual(reading, FeedbackReading((), skipped))
                    self.assertNotIn(SENTINEL, repr(reading))

    def test_a_browser_word_can_match_the_message_id_shape(self) -> None:
        item = _rated_item(LEGAL_PIPE_ID, "fictional-rating", -1, 10)
        cast(dict[str, object], item["meta"])["message_id"] = "FictionalSurname"
        for model in (LEGAL_PIPE_ID, None):
            with self.subTest(model=model):
                reading = owuifeedback.decode_items([item], model_id=model)
                self.assertEqual(reading.skipped, 0)
                self.assertEqual(tuple(record.message_id for record in reading.records), ("FictionalSurname",))

    def test_loaded_read_counts_only_legal_and_unidentified_rows_on_a_mixed_page(self) -> None:
        unidentified = _rated_item("fictional-model", "fictional-unidentified", 1, 9)
        del cast(dict[str, object], unidentified["data"])["model_id"]
        items = [
            _rated_item(LEGAL_PIPE_ID, "fictional-legal-up", 1, 5),
            _rated_item(GENERAL_MODEL_ID, "fictional-general-up", 1, 6),
            _rated_item(LEGAL_PIPE_ID, "fictional-legal-unreadable", 0, 7),
            _rated_item(GENERAL_MODEL_ID, "fictional-general-unreadable", 0, 8),
            unidentified,
            _rated_item(LEGAL_PIPE_ID, "fictional-legal-down", -1, 10),
        ]
        client = FakeClient([_response({"items": items, "total": len(items)})])
        host = cast(Host, FakeHost())
        config = owuifeedback.load_config(host, SITE_PATH)
        assert not isinstance(config, Problem)
        reading = owuifeedback.read_loaded(
            host, config, lambda **kwargs: cast(owui.Client, _check_factory(client, kwargs)),
            model_id=LEGAL_PIPE_ID,
        )
        self.assertEqual(reading, FeedbackReading((
            FeedbackRecord("up", "fictional-chat", "fictional-message", LEGAL_PIPE_ID, 5),
            FeedbackRecord("down", "fictional-chat", "fictional-message", LEGAL_PIPE_ID, 10),
        ), skipped=2))
        self.assertEqual(client.calls, [("GET", owuifeedbackshapes.page_path(1))])

    def test_empty_page_ends_walk_even_below_total(self) -> None:
        _, client, result = _reader([_response({"items": [], "total": 9})])
        self.assertEqual(result, FeedbackReading((), 0))
        self.assertEqual(len(client.calls), 1)

    def test_page_bound_refuses_with_read_count(self) -> None:
        class GrowingClient:
            def __init__(self) -> None:
                self.calls = 0

            def request(self, method: str, path: str, **kwargs: object) -> owui.Response:
                del method, path, kwargs
                self.calls += 1
                item = _rated_item(
                    "fictional-model", f"fictional-id-{self.calls}", 1, self.calls
                )
                return owui.Response(
                    200,
                    {"items": [item], "total": owuifeedback.FEEDBACK_PAGE_LIMIT + 1},
                )

        host = FakeHost()
        client = GrowingClient()

        def factory(**kwargs: object) -> owui.Client:
            if kwargs.get("api_key") != "fictional-key":
                raise AssertionError("the adapter did not pass its fake key")
            return cast(owui.Client, client)

        result = owuifeedback.read(
            cast(Host, host),
            SITE_PATH,
            factory,
        )
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn(str(owuifeedback.FEEDBACK_PAGE_LIMIT), result.problem)
        self.assertIn(f"{owuifeedback.FEEDBACK_PAGE_LIMIT} items read", result.problem)
        self.assertEqual(client.calls, owuifeedback.FEEDBACK_PAGE_LIMIT)
        self.assertIn("FEEDBACK_PAGE_LIMIT", result.fix)

    def test_every_read_refusal_has_its_fix_and_never_quotes_a_body(self) -> None:
        cases: list[tuple[str, FeedbackReading | Problem, str, str]] = []
        host = FakeHost(include_site=False)
        cases.append(("site", owuifeedback.read(cast(Host, host), SITE_PATH), "site file", "Correct the site file"))

        missing = FakeHost(secret=None)
        cases.append(("missing key", owuifeedback.read(cast(Host, missing), SITE_PATH), "missing", "apply"))

        unreadable = FakeHost()
        unreadable.unreadable.add(str(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET)))
        cases.append(("unreadable key", owuifeedback.read(cast(Host, unreadable), SITE_PATH), "unreadable", "Correct the secret file"))

        unprivileged = FakeHost()
        unprivileged.euid = 1000
        unprivileged.unreadable.add(str(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET)))
        cases.append(("key unreadable without root", owuifeedback.read(cast(Host, unprivileged), SITE_PATH), "unreadable", "as root"))

        class FailingClient:
            def request(self, method: str, path: str, **kwargs: object) -> owui.Response:
                del method, path, kwargs
                raise owui.OwuiError("fictional frontend refusal", "Fix the fictional frontend.")

        cases.append(("OwuiError", owuifeedback.read(
            cast(Host, FakeHost()), SITE_PATH,
            lambda **kwargs: cast(owui.Client, FailingClient()),
        ), "frontend refusal", "fictional frontend"))
        cases.append(("non-2xx", _reader([_response("FICTIONAL_BODY_SENTINEL", 503)])[2], "HTTP 503", "availability"))
        cases.append(("bad shape", _reader([_response({"items": [], "body": "FICTIONAL_BODY_SENTINEL"})])[2], FEEDBACK_LIST_ROUTE, "pinned frontend"))

        for name, result, expected_problem, expected_fix in cases:
            with self.subTest(name=name):
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn(expected_problem, result.problem)
                self.assertIn(expected_fix, result.fix)
                self.assertNotIn("FICTIONAL_BODY_SENTINEL", result.problem)
                self.assertNotIn("FICTIONAL_BODY_SENTINEL", result.fix)


class FeedbackSectionCase(unittest.TestCase):
    def test_kept_window_edge_details_and_unreadable_count(self) -> None:
        now = 50 * 24 * 60 * 60
        edge = now - FEEDBACK_WINDOW_DAYS * 24 * 60 * 60
        reading = SectionRatings(
            (
                FeedbackRecord("up", "chat-z", "message-z", LEGAL_PIPE_ID, edge),
                FeedbackRecord("down", "chat-a", "message-a", LEGAL_PIPE_ID, now - 10),
                FeedbackRecord("up", "chat-b", "message-b", LEGAL_PIPE_ID, now - 2),
                FeedbackRecord("down", "chat-old", "message-old", LEGAL_PIPE_ID, edge - 1),
            ),
            skipped=1,
            read=5,
            source="kept",
            days=FEEDBACK_WINDOW_DAYS,
        )
        section = feedback.FEEDBACK_SECTION
        context = _context(reading, now)
        report = section.render(context)
        self.assertNotIsInstance(report, Problem)
        assert not isinstance(report, Problem)
        self.assertEqual(section.name, "feedback")
        self.assertEqual(section.scope, "office")
        self.assertEqual(report.detail, f"3 ratings in the last {FEEDBACK_WINDOW_DAYS} days from kept turns, 5 read, 1 unreadable")
        self.assertEqual(tuple(row.name for row in report.rows), (LEGAL_PIPE_ID,))
        self.assertEqual(report.rows[0].state, "rated")
        self.assertEqual(
            report.rows[0].detail, "up 2, down 1 [none 1; refused 0, unjoined 1], newest 1970-02-19T23:59:58Z",
        )

    def test_down_reasons_are_counted_and_rendered_in_frontend_order(self) -> None:
        page = owuifeedback.decode_page(_page())
        assert isinstance(page, FeedbackReading)
        now = max(record.created_at for record in page.records)
        # Put reasons in reverse order and repeat one to exercise its count.
        repeated = next(record for record in page.records if record.reason == DOWN_REASONS[0])
        records = tuple(
            replace(record, model_id=LEGAL_PIPE_ID) for record in (*reversed(page.records), repeated)
            if record.model_id == repeated.model_id
        )
        reading = SectionRatings(records, page.skipped, len(records) + page.skipped, "listed", FEEDBACK_WINDOW_DAYS)
        summary = feedback.summarise(reading, {}, now)[LEGAL_PIPE_ID]

        counts = dict.fromkeys((*DOWN_REASONS, NO_REASON), 1)
        counts[DOWN_REASONS[0]] = 2
        counts[NO_REASON] = 3
        self.assertEqual(dict(summary.down_by_reason), counts)
        self.assertEqual(sum(count for _, count in summary.down_by_reason), summary.down)

        report = feedback.FEEDBACK_SECTION.render(_context(reading, now))
        assert not isinstance(report, Problem)
        row = next(row for row in report.rows if row.name == LEGAL_PIPE_ID)
        reason_detail = ", ".join(f"{reason} {count}" for reason, count in counts.items())
        newest = max(record.created_at for record in records)
        stamp = datetime.fromtimestamp(newest, UTC).strftime(TIME_FORMAT)
        self.assertEqual(
            row.detail, f"up 0, down {summary.down} [{reason_detail}; refused 0, unjoined {summary.down}], newest {stamp}",
        )
        self.assertNotIn(SENTINEL, repr(report))

    def test_refusals_join_down_ratings_from_both_sources_using_only_logged_fields(self) -> None:
        now = 2_000_000_000
        first, second = sorted(REFUSAL_BY_FAMILY)[:2]
        invented = "fictionalfamily"
        self.assertNotIn(invented, REFUSAL_BY_FAMILY)
        base = FeedbackRecord("down", "fictional-chat", "message-z", LEGAL_PIPE_ID, now, "other")
        down_records = (base, *(
            replace(base, message_id=f"message-{name}")
            for name in ("a", "absent", "mismatch", "no-family", "complete", "unlisted")
        ))
        up = replace(base, rating="up", message_id="message-up", reason=None)
        old = replace(base, message_id="message-old", created_at=now - (FEEDBACK_WINDOW_DAYS + 1) * 86_400)
        tripped = turnjoin.TRIPPED_OUTCOME
        turn_rows: dict[str, dict[str, object]] = {
            message_id: {
                "message_id": message_id, "chat_id": chat_id, "outcome": outcome, "trip_family": family,
                "chunk_ids": [], "answer": SENTINEL,
            }
            for message_id, chat_id, outcome, family in (
                ("message-z", base.chat_id, tripped, second),
                ("message-a", base.chat_id, tripped, first),
                ("message-mismatch", "fictional-other-chat", tripped, second),
                ("message-no-family", base.chat_id, tripped, None),
                ("message-unlisted", base.chat_id, tripped, invented),
                ("message-complete", base.chat_id, "complete", second),
                (up.message_id, base.chat_id, tripped, second),
                (old.message_id, base.chat_id, tripped, second),
            )
        }
        read_records = turnjoin.read_records
        turn_records: dict[str, turnjoin.TurnRecord] | Problem

        def capture_records(
            host: Host, rendered_dir: PathLike, message_ids: Iterable[str],
        ) -> dict[str, turnjoin.TurnRecord] | Problem:
            nonlocal turn_records
            turn_records = read_records(host, rendered_dir, message_ids)
            return turn_records

        for kept in (False, True):
            with self.subTest(kept=kept):
                host = FakeHost()
                records = (*down_records, up, old)
                if not kept:
                    records = (*records, replace(base, message_id="message.1"))
                else:
                    host.files[str(SITE_PATH)] = f"{SITE_TEXT.rstrip()}\nretention:\n  kept_turns: 1y\n"
                host.kept_stdout = "\n".join(
                    f"{r.rating}|{r.chat_id}|{r.message_id}|{r.model_id}|{r.created_at}|{r.reason or ''}"
                    for r in records
                )
                host.turn_log_stdout = "\n".join(
                    json.dumps(turn_rows[r.message_id]) for r in down_records if r.message_id in turn_rows
                )
                items = [
                    {
                        "id": f"fictional-rating-{index}", "type": owuifeedbackshapes.RATING_TYPE,
                        "data": {"rating": 1 if r.rating == "up" else -1, "model_id": r.model_id, "reason": r.reason},
                        "meta": {"chat_id": r.chat_id, "message_id": r.message_id, "question": SENTINEL},
                        "created_at": r.created_at,
                    }
                    for index, r in enumerate(records)
                ]
                client = FakeClient([_response({"items": items, "total": len(items)})])
                context = _context(SectionRatings((), 0, 0, "listed", FEEDBACK_WINDOW_DAYS), now, host)
                source = ratings.source(
                    context.host, SITE_PATH, context.query, context.now,
                    Mock(return_value=cast(owui.Client, client)),
                )
                read = once(source.read)
                reading = read()
                assert not isinstance(reading, Problem)
                self.assertEqual(reading.source, "kept" if kept else "listed")
                turn_records = {}
                with patch.object(turnjoin, "read_records", capture_records):
                    report = feedback.FEEDBACK_SECTION.render(replace(context, feedback=read))
                assert not isinstance(report, Problem)
                assert not isinstance(turn_records, Problem)
                summary = feedback.summarise(reading, turn_records, now)[LEGAL_PIPE_ID]
                self.assertEqual(reading.skipped, 0 if kept else 1)
                downs, unjoined = 7, 2
                self.assertEqual((summary.up, summary.down, summary.unjoined), (1, downs, unjoined))
                self.assertEqual(summary.refused_by_family, ((first, 1), (second, 1), ("unnamed", 1), ("unlisted", 1)))
                (row,) = report.rows
                self.assertNotIn(invented, row.detail)
                self.assertEqual(
                    row.detail,
                    f"up 1, down {downs} [other {downs}; refused 4 ({first} 1, {second} 1, unnamed 1, unlisted 1), "
                    f"unjoined {unjoined}], newest 2033-05-18T03:33:20Z",
                )
                self.assertEqual(len(host.run_calls), 2 if kept else 1)
                for argv, sql in host.run_calls:
                    self.assertEqual(argv[argv.index("-U") + 1], METRICS_ROLE)
                    self.assertNotRegex(sql, r"\b(question|answer)\b")
                script = host.run_calls[-1][1]
                self.assertIn("FROM public.turn_log", script)
                (bound_ids,) = re.findall(r"(?m)^\\set v_ids '([^']+)'$", script)
                self.assertEqual(json.loads(bound_ids), sorted(r.message_id for r in down_records))
                if kept:
                    kept_sql = host.run_calls[0][1]
                    keywords = {"select", "from", "where", "or", "is", "null", "order", "by", "kept_turns"}
                    columns = set(re.findall(r"\b[a-z_]+\b", kept_sql.lower())) - keywords
                    migration = (ROOT / "migrations/0052_kept_turns_metrics_columns.sql").read_text(encoding="utf-8")
                    grant = re.search(rf"GRANT SELECT \(([^)]+)\)\s+ON TABLE kept_turns TO {METRICS_ROLE};", migration)
                    assert grant is not None
                    self.assertLessEqual(columns, {column.strip() for column in grant[1].split(",")})
                for value in (reading, turn_records, summary, report):
                    self.assertNotIn(SENTINEL, repr(value))

    def test_zero_refused_and_unjoined_counts_include_a_joined_non_refusal(self) -> None:
        host = FakeHost()
        host.turn_log_stdout = json.dumps(asdict(turnjoin.TurnRecord("fictional-message", None, "complete", None, ())))
        record = FeedbackRecord("down", "fictional-chat", "fictional-message", LEGAL_PIPE_ID, 7)
        reading = SectionRatings((record,), 0, 1, "listed", FEEDBACK_WINDOW_DAYS)
        report = feedback.FEEDBACK_SECTION.render(_context(reading, 7, host))
        assert not isinstance(report, Problem)
        self.assertEqual(
            report.rows[0].detail, "up 0, down 1 [none 1; refused 0, unjoined 0], newest 1970-01-01T00:00:07Z",
        )

    def test_up_only_window_has_no_down_detail_or_join_read(self) -> None:
        host = FakeHost()
        up = FeedbackRecord("up", "fictional-chat", "fictional-up", LEGAL_PIPE_ID, 7)
        old = replace(up, rating="down", message_id="fictional-old", created_at=-FEEDBACK_WINDOW_DAYS * 86_400)
        reading = SectionRatings((up, old), 0, 2, "listed", FEEDBACK_WINDOW_DAYS)
        report = feedback.FEEDBACK_SECTION.render(_context(reading, 7, host))
        assert not isinstance(report, Problem)
        self.assertEqual(report.rows[0].detail, "up 1, down 0, newest 1970-01-01T00:00:07Z")
        self.assertEqual(host.run_calls, [])

    def test_failed_or_unreadable_join_is_the_section_refusal(self) -> None:
        record = FeedbackRecord("down", "fictional-chat", "fictional-message", LEGAL_PIPE_ID, 7)
        reading = SectionRatings((record,), 0, 1, "listed", FEEDBACK_WINDOW_DAYS)
        for code, message in ((7, "metrics reader failed with exit code 7"), (0, "metrics reader returned 1 unreadable turn record rows")):
            with self.subTest(code=code):
                host = FakeHost()
                host.turn_log_returncode = code
                host.turn_log_stdout = SENTINEL
                context = _context(reading, 7, host)
                result = feedback.FEEDBACK_SECTION.render(context)
                self.assertEqual(result, Problem(message, reader_logs_fix(context.rendered_dir)))
                self.assertNotIn(SENTINEL, repr(result))
                self.assertEqual(len(host.run_calls), 1)

    def test_empty_reading_and_problem_passthrough(self) -> None:
        reading = SectionRatings((), 0, 0, "listed", FEEDBACK_WINDOW_DAYS)
        empty = feedback.FEEDBACK_SECTION.render(_context(reading, 7))
        self.assertNotIsInstance(empty, Problem)
        assert not isinstance(empty, Problem)
        self.assertEqual(empty.detail, f"0 ratings in the last {FEEDBACK_WINDOW_DAYS} days from frontend rows, 0 read")
        self.assertEqual(empty.rows, ())
        problem = Problem("fictional feedback unavailable", "Fix the fictional source.")
        self.assertEqual(feedback.FEEDBACK_SECTION.render(_context(problem, 7)), problem)

    def test_both_listed_headers_and_cutoffs_follow_chat_retention(self) -> None:
        now = 2_000_000_000
        items = [
            _rated_item(LEGAL_PIPE_ID, "fictional-recent-legal", -1, now - 1),
            _rated_item(LEGAL_PIPE_ID, "fictional-older-legal", -1, now - 8 * 24 * 60 * 60),
            _rated_item(GENERAL_MODEL_ID, "fictional-recent-general", -1, now - 2),
        ]
        trip_lines = ("fictional-family|fictional-pattern|fictional-chat|1",)

        def query(sql: str) -> tuple[str, ...]:
            self.assertEqual(sql, guardrail.statement(now))
            return trip_lines

        for chats, days, count in (("7d", retention.RETENTION_DAYS["7d"], 1), ("90d", FEEDBACK_WINDOW_DAYS, 2)):
            with self.subTest(chats=chats):
                fake_host = FakeHost()
                fake_host.files[str(SITE_PATH)] = f"{SITE_TEXT.rstrip()}\nretention:\n  chats: {chats}\n"
                host = cast(Host, fake_host)
                client = FakeClient([_response({"items": items, "total": len(items)})])
                reading = ratings.source(
                    host, SITE_PATH, query, lambda: now,
                    Mock(return_value=cast(owui.Client, client)),
                ).read()
                context = replace(_context(reading, now, fake_host), query=query)
                feedback_report = feedback.FEEDBACK_SECTION.render(context)
                guardrail_report = guardrail.GUARDRAIL_SECTION.render(context)
                assert not isinstance(feedback_report, Problem)
                assert not isinstance(guardrail_report, Problem)
                self.assertEqual(feedback_report.detail, f"{count} ratings in the last {days} days from frontend rows, 2 read")
                self.assertEqual(tuple(row.name for row in feedback_report.rows), (LEGAL_PIPE_ID,))
                self.assertEqual(
                    guardrail_report.detail,
                    f"1 trips in the last {FEEDBACK_WINDOW_DAYS} days, {count} rated down in tripped chats, "
                    "0 rated down in other chats, 0 trips without a chat id; "
                    f"down ratings from frontend rows over the last {days} days",
                )
                self.assertEqual(tuple(row.name for row in guardrail_report.rows), ("fictional-pattern",) + ("fictional-chat",) * count)


def _context(reading: SectionRatings | Problem, now: float, host: FakeHost | None = None) -> Context:
    seam = cast(Host, FakeHost() if host is None else host)
    rendered_dir = Path("/tmp/fictional-rendered")
    return Context(
        host=seam,
        checkout_root=ROOT,
        rendered_dir=rendered_dir,
        registry=cast(TriggerRegistry, None),
        build_box=False,
        query=lambda sql: read_rows(seam, rendered_dir, sql),
        feedback=lambda: reading,
        candidates=dict,
        kept_turns=lambda: "off",
        now=lambda: now,
    )


class SharedRead(unittest.TestCase):
    def test_first_result_and_problem_are_cached_for_later_calls(self) -> None:
        results: tuple[SectionRatings | Problem, ...] = (
            SectionRatings((), 0, 0, "listed", FEEDBACK_WINDOW_DAYS),
            Problem("fictional read refusal", "Fix the fictional source."),
        )
        for result in results:
            with self.subTest(problem=isinstance(result, Problem)):
                calls = 0

                def read(captured: SectionRatings | Problem = result) -> SectionRatings | Problem:
                    nonlocal calls
                    calls += 1
                    return captured

                shared = once(read)
                self.assertIs(shared(), result)
                self.assertIs(shared(), result)
                self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
