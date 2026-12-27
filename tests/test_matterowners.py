"""Matter ownership at the reconcile's psql boundary, with invented ids and dates."""

import json
import subprocess
import unittest
from dataclasses import FrozenInstanceError, asdict
from datetime import UTC, datetime
from unittest.mock import Mock

from test_stores import FakeHost

import gideon
from gideon.host import audit, keptturns, matterowners, report, stack, stores
from gideon.host.matterowners import Event, Owner
from gideon.host.report import Problem

RENDERED = "/fictional/rendered"
RUN_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OWNERS = (Owner("fictional_matter", "fictional-departure", True), Owner("other_kb", "other_owner", False))
SINCE = datetime(2035, 1, 10, 8, 0, 5, tzinfo=UTC)
EXPIRY = datetime(2035, 4, 10, 8, 0, 5, tzinfo=UTC)
SINCE_TEXT = "2035-01-10T08:00:05Z"
EXPIRY_TEXT = "2035-04-10T08:00:05Z"
LOGS = f"Run {stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE)}, then retry."
PRIVATE = "Fictitious private diagnostic"


def host_for(stdout: str = "", *, code: int = 0, stderr: str = "") -> FakeHost:
    return FakeHost(Mock(return_value=subprocess.CompletedProcess([], code, stdout, stderr)), {})


class Readings(unittest.TestCase):
    def test_both_ids_must_be_frontend_ids(self) -> None:
        for invalid in ("", "session:chat", "invented name", "a'b", "kb\n", "x" * 129, "a\\b", "kb|id"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    Owner(invalid, "owner", True)
                with self.assertRaises(ValueError):
                    Owner("matter", invalid, False)
        with self.assertRaises(ValueError):
            Owner("matter", "owner", PRIVATE)  # type: ignore[arg-type]

    def test_frozen_readings_and_events_have_only_their_public_fields(self) -> None:
        owner = OWNERS[0]
        event = Event(owner.kb_id, "matter_unowned", SINCE, EXPIRY)
        for value, field in ((owner, "owner_user_id"), (event, "event")):
            with self.assertRaises(FrozenInstanceError):
                setattr(value, field, PRIVATE)
        self.assertEqual(asdict(owner), {
            "kb_id": owner.kb_id, "owner_user_id": owner.owner_user_id, "unowned": True,
        })
        self.assertEqual(asdict(event), {
            "kb_id": owner.kb_id, "event": "matter_unowned", "unowned_since": SINCE, "expires_at": EXPIRY,
        })
        self.assertEqual(repr(owner), f"Owner(kb_id={owner.kb_id!r}, owner_user_id={owner.owner_user_id!r}, unowned=True)")
        self.assertEqual(
            repr(event),
            f"Event(kb_id={owner.kb_id!r}, event='matter_unowned', unowned_since={SINCE!r}, expires_at={EXPIRY!r})",
        )
        with self.assertRaises(ValueError):
            Event(owner.kb_id, PRIVATE, SINCE, EXPIRY)


class Record(unittest.TestCase):
    def test_a_run_id_cannot_add_a_psql_line(self) -> None:
        host = host_for()
        result = matterowners.record(host, RENDERED, f"{RUN_ID}\n{PRIVATE}", OWNERS)
        self.assertIsInstance(result, Problem)
        self.assertNotIn(PRIVATE, repr(result))
        self.assertEqual(host.calls, [])

    def test_one_socket_child_binds_the_whole_list_and_passes_run_release_and_days(self) -> None:
        self.assertIn(stores.RoleSpec(matterowners.OWNERS_ROLE), stores.ROLE_SPECS)
        host = host_for()
        self.assertEqual(matterowners.record(host, RENDERED, RUN_ID, OWNERS), ())
        (argv, script), = host.calls
        self.assertEqual(argv, tuple(keptturns.psql_argv(
            RENDERED, matterowners.OWNERS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
        )))
        assert script is not None
        statement, bound = script.split("\\bind '")
        self.assertTrue(bound.endswith("'\n\\g\n"))
        self.assertEqual(json.loads(bound.removesuffix("'\n\\g\n")), [asdict(owner) for owner in OWNERS])
        for value in (RUN_ID, *(item for owner in OWNERS for item in (owner.kb_id, owner.owner_user_id))):
            self.assertNotIn(value, " ".join(argv))
        for owner in OWNERS:
            self.assertNotIn(owner.kb_id, statement)
            self.assertNotIn(owner.owner_user_id, statement)
        self.assertIn(audit.set_variable("v_run_id", RUN_ID), statement)
        self.assertIn(audit.set_variable("v_release", gideon.__version__), statement)
        self.assertIn(audit.set_variable("v_days", str(matterowners.UNOWNED_MATTER_DAYS)), statement)
        self.assertIn(
            "FROM public.matter_owners_record(:'v_run_id'::uuid, :'v_release', $1::jsonb, :'v_days'::integer)\n",
            statement,
        )
        self.assertNotIn(";", statement)

    def test_changes_keep_their_order_and_the_ended_marks_dates(self) -> None:
        host = host_for(
            f"fictional_matter|matter_owner_changed||\n"
            f"fictional_matter|matter_unowned|{SINCE_TEXT}|{EXPIRY_TEXT}\n"
            f"other_kb|matter_owner_changed|{SINCE_TEXT}|{EXPIRY_TEXT}\n"
            f"other_kb|matter_unowned_ended|{SINCE_TEXT}|{EXPIRY_TEXT}\n"
        )
        events = matterowners.record(host, RENDERED, RUN_ID, OWNERS)
        self.assertEqual(events, (
            Event("fictional_matter", "matter_owner_changed", None, None),
            Event("fictional_matter", "matter_unowned", SINCE, EXPIRY),
            Event("other_kb", "matter_owner_changed", SINCE, EXPIRY),
            Event("other_kb", "matter_unowned_ended", SINCE, EXPIRY),
        ))
        assert not isinstance(events, Problem)
        dates = f"unowned_since={SINCE_TEXT} expires_at={EXPIRY_TEXT}"
        self.assertEqual([matterowners.event_line(event) for event in events], [
            "matter_owner_changed fictional_matter",
            f"matter_unowned fictional_matter {dates}",
            f"matter_owner_changed other_kb {dates}",
            f"matter_unowned_ended other_kb {dates}",
        ])

    def test_one_bad_row_refuses_the_entire_reply_without_echoing_it(self) -> None:
        for row in (
            "", "other_kb|matter_owner_changed", "other_kb|matter_owner_changed|||extra",
            f"other_kb|{PRIVATE}||", "|matter_owner_changed||", "bad id|matter_owner_changed||",
            "other_kb|matter_unowned||", "other_kb|matter_unowned_ended||",
            f"other_kb|matter_unowned|{SINCE_TEXT}|", f"other_kb|matter_unowned_ended||{EXPIRY_TEXT}",
            f"other_kb|matter_owner_changed|{SINCE_TEXT}|", f"other_kb|matter_owner_changed||{EXPIRY_TEXT}",
            f"other_kb|matter_unowned|2035-02-30T08:00:05Z|{EXPIRY_TEXT}",
            f"other_kb|matter_unowned_ended|{SINCE_TEXT}|{PRIVATE}",
            f"other_kb|matter_owner_changed|2035-01-10|{EXPIRY_TEXT}",
            f"other_kb|matter_unowned|2035-1-10T08:00:05Z|{EXPIRY_TEXT}",
        ):
            with self.subTest(row=row):
                host = host_for(f"fictional_matter|matter_owner_changed||\n{row}\n")
                result = matterowners.record(host, RENDERED, RUN_ID, OWNERS)
                assert isinstance(result, Problem)
                self.assertEqual(result.fix, LOGS)
                self.assertNotIn(PRIVATE, repr(result))
                self.assertNotIn("fictional_matter", repr(result))

    def test_failure_discards_stdout_and_exposes_only_exit_code_and_sqlstate(self) -> None:
        for state, fix in (("42883", report.apply_fix()), ("42P01", report.apply_fix()), ("22023", LOGS), ("", LOGS)):
            with self.subTest(state=state):
                stderr = f"psql:<stdin>:8: ERROR:  {state}\n{PRIVATE}" if state else f"{PRIVATE} 42883"
                host = host_for(PRIVATE, code=3, stderr=stderr)
                result = matterowners.record(host, RENDERED, RUN_ID, OWNERS)
                assert isinstance(result, Problem)
                self.assertEqual(result.fix, fix)
                self.assertIn("exit code 3", result.problem)
                self.assertNotIn(PRIVATE, repr(result))
                if state:
                    self.assertIn(f"SQLSTATE {state}", result.problem)
                else:
                    self.assertNotIn("42883", result.problem)
                self.assertEqual(len(host.calls), 1)

    def test_child_that_cannot_run_refuses_once_with_the_logs_fix(self) -> None:
        for error in (OSError(PRIVATE), subprocess.SubprocessError(PRIVATE), UnicodeError(PRIVATE)):
            with self.subTest(error=type(error)):
                host = FakeHost(Mock(side_effect=error), {})
                result = matterowners.record(host, RENDERED, RUN_ID, ())
                assert isinstance(result, Problem)
                self.assertEqual(result.fix, LOGS)
                self.assertNotIn(PRIVATE, repr(result))
                self.assertEqual(len(host.calls), 1)
