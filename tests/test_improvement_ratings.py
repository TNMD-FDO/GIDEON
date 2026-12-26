"""Choose one source for Legal's ratings and report the window it can cover."""

import unittest
from typing import cast
from unittest.mock import Mock

from test_improvement_feedback import (
    SITE_PATH,
    SITE_TEXT,
    FakeClient,
    FakeHost,
    _rated_item,
    _response,
)
from test_keptturns import CaptureHost, _capture, read_lines

from gideon.host import owui, owuifeedbackshapes, retention, secrets, site
from gideon.host.render.owui import GENERAL_MODEL_ID, LEGAL_PIPE_ID
from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.improvement import keptfeedback, owuifeedback, ratings, sections
from gideon.improvement.feedback import FeedbackRecord, SectionRatings
from gideon.turn.answer import LEGAL_BRANCH

KEPT_TURNS_FIELD = next(field for field in site.FIELD_REGISTRY if field.path == "retention.kept_turns")
CHATS_FIELD = next(field for field in site.FIELD_REGISTRY if field.path == "retention.chats")
KEPT_INTERVALS = KEPT_TURNS_FIELD.allowed_values[1:]
KEPT_SITE_TEXT = (
    f"{SITE_TEXT.rstrip()}\nretention:\n"
    f"  kept_turns: {KEPT_INTERVALS[0]}\n  chats: {CHATS_FIELD.allowed_values[0]}\n"
)
NOW = 4_073_558_400.5


class RatingsRule(unittest.TestCase):
    def test_off_matches_the_site_default_and_first_allowed_value(self) -> None:
        self.assertEqual(site.KEPT_TURNS_OFF, KEPT_TURNS_FIELD.default)
        self.assertEqual(site.KEPT_TURNS_OFF, KEPT_TURNS_FIELD.allowed_values[0])

    def test_off_limits_the_listed_window_to_chat_retention_at_every_value(self) -> None:
        for chats in CHATS_FIELD.allowed_values:
            with self.subTest(chats=chats):
                covered_days = retention.RETENTION_DAYS[chats]
                days = min(sections.FEEDBACK_WINDOW_DAYS, covered_days)
                self.assertEqual(ratings.rule(KEPT_TURNS_FIELD.allowed_values[0], chats), ("listed", days, covered_days))

    def test_every_kept_interval_covers_the_shared_window_at_any_chat_retention(self) -> None:
        for kept_turns in KEPT_INTERVALS:
            self.assertGreaterEqual(retention.RETENTION_DAYS[kept_turns], sections.FEEDBACK_WINDOW_DAYS)
            for chats in CHATS_FIELD.allowed_values:
                with self.subTest(kept_turns=kept_turns, chats=chats):
                    self.assertEqual(ratings.rule(kept_turns, chats), (
                        "kept", sections.FEEDBACK_WINDOW_DAYS, retention.RETENTION_DAYS[kept_turns],
                    ))


class RatingsSource(unittest.TestCase):
    def test_binding_is_lazy_and_off_reads_legal_ratings_from_one_site_load(self) -> None:
        chats = min(CHATS_FIELD.allowed_values, key=retention.RETENTION_DAYS.__getitem__)
        host = FakeHost()
        host.files[str(SITE_PATH)] = f"{SITE_TEXT.rstrip()}\nretention:\n  chats: {chats}\n"
        items = [
            _rated_item(LEGAL_PIPE_ID, "fictional-legal-rating", 1, int(NOW)),
            _rated_item(GENERAL_MODEL_ID, "fictional-general-rating", -1, int(NOW)),
            _rated_item(LEGAL_PIPE_ID, "fictional-malformed-rating", 0, int(NOW)),
        ]
        client = FakeClient([_response({"items": items, "total": len(items)})])
        factory = Mock(return_value=cast(owui.Client, client))
        query = Mock(return_value=())
        now = Mock(return_value=NOW)

        source = ratings.source(cast(Host, host), SITE_PATH, query, now, factory)
        self.assertEqual(host.reads, [])
        self.assertEqual(client.calls, [])
        factory.assert_not_called()
        query.assert_not_called()
        now.assert_not_called()

        self.assertEqual(source.read(), SectionRatings(
            (FeedbackRecord("up", "fictional-chat", "fictional-message", LEGAL_PIPE_ID, int(NOW)),),
            skipped=1, read=2, source="listed", days=retention.RETENTION_DAYS[chats],
            covered_days=retention.RETENTION_DAYS[chats],
        ))
        self.assertEqual(host.reads, [str(SITE_PATH), str(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET))])
        self.assertEqual(client.calls, [("GET", owuifeedbackshapes.page_path(1))])
        factory.assert_called_once_with(api_key="fictional-key")
        query.assert_not_called()
        now.assert_not_called()

    def test_kept_read_counts_only_legal_records_and_unreadable_rows(self) -> None:
        host = FakeHost(secret=None)
        host.files[str(SITE_PATH)] = KEPT_SITE_TEXT
        factory = Mock()
        now = Mock(return_value=NOW)
        edge = int(sections.window_cutoff(NOW))
        self.assertLess(edge, sections.window_cutoff(NOW))
        old = edge - 1
        query = Mock(return_value=(
            f"down|fictional-chat|fictional-old-message|{LEGAL_PIPE_ID}|{old}|",
            f"down|fictional-chat|fictional-edge-message|{LEGAL_PIPE_ID}|{edge}|",
            f"up|fictional-chat|fictional-message|{LEGAL_PIPE_ID}|{int(NOW)}|",
            f"up|fictional-chat|fictional-general-message|{GENERAL_MODEL_ID}|{int(NOW)}|",
            f"down|fictional-chat|fictional-null-time|{LEGAL_PIPE_ID}||",
        ))
        source = ratings.source(cast(Host, host), SITE_PATH, query, now, factory)

        self.assertEqual(source.read(), SectionRatings(
            (
                FeedbackRecord("down", "fictional-chat", "fictional-old-message", LEGAL_PIPE_ID, old),
                FeedbackRecord("down", "fictional-chat", "fictional-edge-message", LEGAL_PIPE_ID, edge),
                FeedbackRecord("up", "fictional-chat", "fictional-message", LEGAL_PIPE_ID, int(NOW)),
            ),
            skipped=1, read=3, source="kept", days=sections.FEEDBACK_WINDOW_DAYS,
            covered_days=retention.RETENTION_DAYS[KEPT_INTERVALS[0]],
        ))
        self.assertEqual(host.reads, [str(SITE_PATH)])
        now.assert_called_once_with()
        query.assert_called_once_with(keptfeedback.statement(NOW, retention.RETENTION_DAYS[KEPT_INTERVALS[0]]))
        factory.assert_not_called()

    def test_missing_site_keeps_the_refusal_and_fix_for_root_and_other_users(self) -> None:
        for euid, fix in ((0, "Correct the site file, then retry."), (1000, sections.read_fix())):
            with self.subTest(euid=euid):
                host = FakeHost(include_site=False)
                host.euid = euid
                factory = Mock()
                query = Mock()
                source = ratings.source(cast(Host, host), SITE_PATH, query, Mock(return_value=NOW), factory)
                self.assertEqual(source.read(), Problem(
                    f"site file is missing: {SITE_PATH} Fix: Create {SITE_PATH} from config/site.example.yaml.",
                    fix,
                ))
                self.assertEqual(host.reads, [str(SITE_PATH)])
                factory.assert_not_called()
                query.assert_not_called()

    def test_kept_adapter_problem_is_returned_as_is(self) -> None:
        problem = Problem("Fictional ratings read failed.", "Retry the fictional read.")
        host = FakeHost(secret=None)
        host.files[str(SITE_PATH)] = KEPT_SITE_TEXT
        source = ratings.source(cast(Host, host), SITE_PATH, Mock(return_value=problem), lambda: NOW)
        self.assertIs(source.read(), problem)

    def test_legal_model_matches_the_trip_branch_and_the_capture_query(self) -> None:
        self.assertEqual(LEGAL_PIPE_ID, LEGAL_BRANCH)
        host = CaptureHost(read_lines())
        self.assertIsNone(_capture(host).problem)
        self.assertEqual(host.calls[0][1], owuifeedbackshapes.capture_statement(LEGAL_PIPE_ID))


class KeepingReader(unittest.TestCase):
    def test_binding_is_lazy_and_reads_every_allowed_value(self) -> None:
        for value in KEPT_TURNS_FIELD.allowed_values:
            with self.subTest(value=value):
                host = FakeHost(secret=None)
                host.files[str(SITE_PATH)] = f"{SITE_TEXT.rstrip()}\nretention:\n  kept_turns: {value}\n"
                read = ratings.keeping(cast(Host, host), SITE_PATH)
                self.assertEqual(host.reads, [])
                self.assertEqual(read(), value)
                self.assertEqual(host.reads, [str(SITE_PATH)])

    def test_missing_setting_reads_the_site_default(self) -> None:
        host = FakeHost(secret=None)
        read = ratings.keeping(cast(Host, host), SITE_PATH)
        self.assertEqual(read(), KEPT_TURNS_FIELD.default)
        self.assertEqual(host.reads, [str(SITE_PATH)])

    def test_missing_site_keeps_the_refusal_and_fix_for_root_and_other_users(self) -> None:
        for euid, fix in ((0, "Correct the site file, then retry."), (1000, sections.read_fix())):
            with self.subTest(euid=euid):
                host = FakeHost(include_site=False)
                host.euid = euid
                read = ratings.keeping(cast(Host, host), SITE_PATH)
                self.assertEqual(read(), Problem(
                    f"site file is missing: {SITE_PATH} Fix: Create {SITE_PATH} from config/site.example.yaml.",
                    fix,
                ))
                self.assertEqual(host.reads, [str(SITE_PATH)])
