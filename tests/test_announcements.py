"""The announcement validation rules and the standing set."""

import hashlib
import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]
from test_backuplock import LockFake
from test_servedpins import (
    COMPOSE_PATH,
    EXAMPLE_PROFILE,
    EXAMPLE_RENDERED_FILES,
    LOCK_NAME,
    MANIFEST_PATH,
    MODELS_LOCK_TEXT,
    altered_revision,
    example_compose,
    lock_with_altered_generator,
)
from test_windowrecord import END, EVENT, KEY, RENDERED, START, FakeHost, reply

from gideon.host import announcements, backuplock, report, servedpins, site, stack
from gideon.host.announcements import (
    ID_PATTERN,
    LEVELS,
    Announcement,
    command_announcement,
    command_holder,
    kept_turn_announcement,
    model_announcement,
    note_line,
    office_time,
    standing,
    window_announcements,
)
from gideon.host.render.engine import GENERATOR, MODEL_SERVERS
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.host.sysio import PathLike
from gideon.host.windowrecord import Window

_NOTICE_ID = "moon-cafe-1"
_NOTICE_TEXT = "The moon cafe closes at 21:00 - reopening tomorrow."
_COMMAND_RECORD = backuplock.Record("fixture upgrade", 1234, EVENT.at)
_INSTALL_HOME = Path("/fictitious-announcements-release")
_LOCK_PATH = str(_INSTALL_HOME / LOCK_NAME)


class StandingHost(LockFake, FakeHost):
    """Serve a window event and a render without models or held locks by default."""

    def __init__(self, *, stdout: str = "") -> None:
        LockFake.__init__(self)
        FakeHost.__init__(self, stdout=stdout)
        self.files[backuplock.LOCK_TABLE] = ""
        self.files[COMPOSE_PATH] = "services: {}\n"

    def hold(self, lock: backuplock.Lock, record: backuplock.Record) -> None:
        inode = len(self.stats) + 1
        self.stats[lock.path] = os.stat_result((0, inode, 0, 1, 0, 0, 0, 0, 0, 0))
        self.files[lock.path] = record.to_json()
        self.files[backuplock.LOCK_TABLE] = self.read_text(backuplock.LOCK_TABLE) + (
            f"{inode}: FLOCK ADVISORY WRITE {record.pid} 00:00:{inode} 0 EOF\n"
        )


def differing_host(*, stdout: str = "") -> StandingHost:
    """Serve the example render against an installed generator pin that differs."""

    host = StandingHost(stdout=stdout)
    host.files.update(EXAMPLE_RENDERED_FILES)
    host.files[_LOCK_PATH] = lock_with_altered_generator(MODELS_LOCK_TEXT, EXAMPLE_PROFILE)
    return host


def site_with_kept_turns(text: str, kept_turns: str) -> str:
    """Set the retention policy in a fake site's YAML."""

    document = yaml.load(text, Loader=site.SiteLoader)
    document.setdefault("retention", {})["kept_turns"] = kept_turns
    return yaml.safe_dump(document)


def window_query_argv(rendered_dir: PathLike) -> tuple[str, ...]:
    """The metrics role's command that reads the maintenance window record."""

    return tuple(stack.exec_argv(
        rendered_dir, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
        "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
        "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
    ))


class Announcements(unittest.TestCase):
    def test_fixed_sentence_is_accepted_at_each_level(self) -> None:
        for level in LEVELS:
            with self.subTest(level=level):
                notice = Announcement(_NOTICE_ID, level, _NOTICE_TEXT, dismissible=True)
                self.assertEqual(notice.text, _NOTICE_TEXT)
                self.assertEqual(notice.level, level)

    def test_invalid_id_is_refused_without_the_text(self) -> None:
        for invalid_id in ("", "Moon-cafe", "moon_cafe", "moon/cafe", "moon cafe", "moon-café"):
            with self.subTest(invalid_id=invalid_id):
                with self.assertRaisesRegex(
                    ValueError, "lowercase letters, digits, and hyphens"
                ) as raised:
                    Announcement(invalid_id, LEVELS[0], _NOTICE_TEXT, dismissible=False)
                self.assertIn(repr(invalid_id), str(raised.exception))
                self.assertNotIn(_NOTICE_TEXT, str(raised.exception))

    def test_invalid_level_is_refused_without_the_text(self) -> None:
        with self.assertRaisesRegex(ValueError, "needs a level") as raised:
            Announcement(_NOTICE_ID, "interplanetary", _NOTICE_TEXT, dismissible=False)
        self.assertIn(_NOTICE_ID, str(raised.exception))
        self.assertNotIn(_NOTICE_TEXT, str(raised.exception))

    def test_invalid_text_is_refused_without_echoing_it(self) -> None:
        cases = (
            ("", "non-empty text"),
            (f"{_NOTICE_TEXT}\nThe moon bakery stays open.", "one line"),
            (f"{_NOTICE_TEXT}\n", "one line"),
            (f"{_NOTICE_TEXT}\u2028The moon bakery stays open.", "one line"),
            *(
                (f"{_NOTICE_TEXT} {character}", "Markdown punctuation")
                for character in "$\\`*_<[~"
            ),
            *(
                (f"{marker} {_NOTICE_TEXT}", "heading or list marker")
                for marker in ("#", "-", " 12.")
            ),
            (f"{_NOTICE_TEXT} https://moon-cafe.invalid", "free of URLs"),
        )
        for invalid_text, rule in cases:
            with self.subTest(invalid_text=invalid_text):
                with self.assertRaisesRegex(ValueError, rule) as raised:
                    Announcement(_NOTICE_ID, LEVELS[0], invalid_text, dismissible=False)
                self.assertIn(_NOTICE_ID, str(raised.exception))
                self.assertNotIn(_NOTICE_TEXT, str(raised.exception))


class KeptTurnAnnouncement(unittest.TestCase):
    def test_each_interval_has_the_fixed_sentence_and_a_distinct_stable_id(self) -> None:
        ids: set[str] = set()
        for interval, words in (("60d", "60 days"), ("90d", "90 days"), ("180d", "180 days"), ("1y", "1 year")):
            with self.subTest(interval=interval):
                text = (
                    "Rating a Legal answer keeps a copy of the answer and the conversation before it, "
                    "without your name, "
                    f"on this server for your office's own staff to review for {words}, "
                    "and removing the rating or deleting the chat removes that copy overnight."
                )
                digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:announcements._MODEL_ID_HASH_LENGTH]
                notice = kept_turn_announcement(interval)
                assert isinstance(notice, Announcement)
                self.assertEqual(notice, Announcement(f"kept-turn-{digest}", "info", text, dismissible=True))
                self.assertEqual(kept_turn_announcement(interval), notice)
                self.assertNotIn(notice.id, ids)
                ids.add(notice.id)

    def test_every_allowed_interval_is_worded(self) -> None:
        field = next(field for field in site.FIELD_REGISTRY if field.path == "retention.kept_turns")
        self.assertEqual(set(announcements._KEPT_TURN_INTERVALS), set(field.allowed_values) - {"off"})

    def test_off_has_no_announcement_and_unknown_interval_is_a_problem(self) -> None:
        self.assertIsNone(kept_turn_announcement("off"))
        unknown = "fictitious private interval"
        problem = kept_turn_announcement(unknown)
        assert isinstance(problem, report.Problem)
        self.assertIn("retention.kept_turns", problem.problem)
        self.assertIn("site file", problem.fix)
        self.assertNotIn(unknown, problem.problem + problem.fix)


class OfficeTime(unittest.TestCase):
    def test_midnight_noon_and_office_date(self) -> None:
        zone = ZoneInfo("America/Denver")
        for hour, expected in (
            (6, "Friday, July 3 at 12:04 AM"),
            (18, "Friday, July 3 at 12:04 PM"),
            (5, "Thursday, July 2 at 11:04 PM"),
        ):
            with self.subTest(hour=hour):
                instant = datetime(2026, 7, 3, hour, 4, tzinfo=UTC)
                self.assertEqual(office_time(instant, zone), expected)

    def test_note_uses_each_endpoints_offset_across_a_clock_change(self) -> None:
        start = datetime(2025, 3, 9, 8, 30, tzinfo=UTC)
        end = start + timedelta(hours=1)
        window = Window(_NOTICE_ID, start, end, start - timedelta(days=1), "example-operator")
        zone = ZoneInfo("America/Denver")
        self.assertEqual(
            note_line(window, zone),
            "The next maintenance window is from Sunday, March 9 at 1:30 AM "
            "until Sunday, March 9 at 3:30 AM.",
        )
        [ahead] = window_announcements(window, window.recorded_at, zone)
        [under_way] = window_announcements(window, start, zone)
        self.assertEqual(
            ahead.text, "This system will be unavailable for maintenance from Sunday, March 9 at 1:30 AM "
            "until Sunday, March 9 at 3:30 AM.",
        )
        self.assertEqual(
            under_way.text, "This system is under maintenance and may be unavailable until Sunday, March 9 at 3:30 AM.",
        )

    def test_empty_note_is_the_whole_sentence(self) -> None:
        self.assertEqual(note_line(None, UTC), "No maintenance window is announced.")

    def test_sentences_accept_all_weekdays_and_months(self) -> None:
        weekdays: set[str] = set()
        months: set[str] = set()
        start = datetime(2026, 1, 1, 15, 0, tzinfo=UTC)
        for day in range(365):
            instant = start + timedelta(days=day)
            weekday, date = office_time(instant, UTC).split(", ")
            weekdays.add(weekday)
            months.add(date.split()[0])
            window = Window(_NOTICE_ID, instant - timedelta(hours=1), instant, start, "example-operator")
            [ahead] = window_announcements(window, window.starts_at - timedelta(hours=1), UTC)
            [under_way] = window_announcements(window, window.starts_at, UTC)
            for text in (note_line(window, UTC), ahead.text, under_way.text):
                self.assertTrue(text.endswith(f"until {weekday}, {date}."))
        self.assertEqual(weekdays, {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"})
        self.assertEqual(months, {
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        })


class Standing(unittest.TestCase):
    def test_unknown_kept_turn_interval_refuses_the_standing_set(self) -> None:
        host = StandingHost(stdout=reply())
        unknown = "fictitious private interval"
        expected = kept_turn_announcement(unknown)
        assert isinstance(expected, report.Problem)
        self.assertEqual(standing(
            host, RENDERED, holder=command_holder(host), now=EVENT.at, timezone=UTC, kept_turns=unknown,
        ), expected)

    def test_kept_turn_announcement_is_last_in_every_standing_set(self) -> None:
        notice = kept_turn_announcement("60d")
        assert isinstance(notice, Announcement)
        window = Window(KEY, START, END, EVENT.at, EVENT.actor)
        ahead = window_announcements(window, EVENT.at, UTC)
        differing = differing_host(stdout=reply())
        pins = servedpins.differing_pins(differing, RENDERED, install_home=_INSTALL_HOME)
        assert isinstance(pins, tuple) and pins
        no_record = StandingHost(stdout=reply())
        no_record.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        no_record.files[backuplock.UNAVAILABLE_LOCK.path] = ""
        command = StandingHost(stdout=reply())
        command.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        for name, host, now, expected in (
            ("free, no window or pins", StandingHost(), EVENT.at, ()),
            ("free, no differing pins", StandingHost(stdout=reply()), EVENT.at, ahead),
            ("free, differing pins", differing, EVENT.at, (*ahead, model_announcement(pins, window, EVENT.at, UTC))),
            ("held, no record", no_record, EVENT.at, ahead),
            ("command, ahead", command, EVENT.at, (command_announcement(_COMMAND_RECORD, window, EVENT.at, UTC), *ahead)),
            ("command, under way", command, START, (command_announcement(_COMMAND_RECORD, window, START, UTC),)),
        ):
            with self.subTest(holder=name):
                holder = command_holder(host)
                self.assertEqual(standing(
                    host, RENDERED, holder=holder, now=now, timezone=UTC, kept_turns="off", install_home=_INSTALL_HOME,
                ), expected)
                self.assertEqual(standing(
                    host, RENDERED, holder=holder, now=now, timezone=UTC, kept_turns="60d", install_home=_INSTALL_HOME,
                ), (*expected, notice))

    def test_no_event_withdrawal_and_end_all_have_no_standing_announcement(self) -> None:
        for payload, now in (
            ("", START), (reply(act="withdraw", starts_at=None, ends_at=None), START), (reply(), END),
        ):
            with self.subTest(payload=payload, now=now):
                host = StandingHost(stdout=payload)
                holder = command_holder(host)
                self.assertEqual(holder, backuplock.Holding(False, None))
                self.assertEqual(standing(host, RENDERED, holder=holder, now=now, timezone=UTC, kept_turns="off"), ())
                [(argv, sql)] = host.calls
                self.assertEqual(tuple(argv), window_query_argv(RENDERED))
                self.assertIn("FROM public.maintenance_window_events", sql or "")

    def test_phases_have_distinct_ids_and_dismissal_policies(self) -> None:
        start = datetime(2026, 7, 3, 0, 0, tzinfo=UTC)
        end = start + timedelta(hours=12)
        host = StandingHost(stdout=reply(starts_at=start.isoformat(), ends_at=end.isoformat()))
        holder = command_holder(host)
        self.assertEqual(standing(host, RENDERED, holder=holder, now=start - timedelta(seconds=1), timezone=UTC, kept_turns="off"), (
            Announcement(
                f"window-{KEY}-ahead", "info", "This system will be unavailable for maintenance from "
                "Friday, July 3 at 12:00 AM until Friday, July 3 at 12:00 PM.", dismissible=True,
            ),
        ))
        self.assertEqual(standing(host, RENDERED, holder=holder, now=start, timezone=UTC, kept_turns="off"), (
            Announcement(
                f"window-{KEY}-under-way", "warning", "This system is under maintenance and may be unavailable "
                "until Friday, July 3 at 12:00 PM.", dismissible=False,
            ),
        ))

    def test_reused_numeric_id_cannot_reuse_a_dismissal_id(self) -> None:
        moved = "22222222-2222-4222-8222-222222222222"
        for key in (KEY, moved):
            host = StandingHost(stdout=reply(id=EVENT.id, key=key))
            holder = command_holder(host)
            for now, phase in ((EVENT.at, "ahead"), (START, "under-way")):
                with self.subTest(key=key, phase=phase):
                    result = standing(host, RENDERED, holder=holder, now=now, timezone=UTC, kept_turns="off")
                    assert isinstance(result, tuple)
                    self.assertEqual([item.id for item in result], [f"window-{key}-{phase}"])

    def test_unreadable_record_returns_a_problem(self) -> None:
        host = StandingHost(stdout="fictitious unreadable reply")
        host.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        holder = command_holder(host)
        self.assertEqual(standing(host, RENDERED, holder=holder, now=START, timezone=UTC, kept_turns="off"), report.Problem(
            "maintenance window reader returned an unreadable event.", f"Run {report.command('apply')}, then retry.",
        ))

    def test_primary_holder_precedes_nested_and_standing_uses_the_supplied_reading(self) -> None:
        host = StandingHost()
        nested = replace(_COMMAND_RECORD, command="fixture apply", pid=_COMMAND_RECORD.pid + 1)
        host.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        host.hold(backuplock.UNAVAILABLE_NESTED_LOCK, nested)
        primary = command_holder(host)
        self.assertEqual(primary, backuplock.Holding(True, _COMMAND_RECORD))
        del host.stats[backuplock.UNAVAILABLE_LOCK.path]
        fallback = command_holder(host)
        self.assertEqual(fallback, backuplock.Holding(True, nested))

        with patch.object(host, "stat", wraps=host.stat) as read_lock:
            self.assertEqual(standing(host, RENDERED, holder=primary, now=START, timezone=UTC, kept_turns="off"), (
                command_announcement(_COMMAND_RECORD, None, START, UTC),
            ))
            self.assertEqual(standing(host, RENDERED, holder=fallback, now=START, timezone=UTC, kept_turns="off"), (
                command_announcement(nested, None, START, UTC),
            ))
            read_lock.assert_not_called()

    def test_command_stands_first_ahead_and_replaces_window_under_way(self) -> None:
        host = differing_host(stdout=reply())
        host.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        holder = command_holder(host)
        window = Window(KEY, START, END, EVENT.at, EVENT.actor)
        zone = ZoneInfo("America/Denver")
        with patch.object(host, "read_text", wraps=host.read_text) as read:
            ahead = standing(host, RENDERED, holder=holder, now=EVENT.at, timezone=zone, kept_turns="off", install_home=_INSTALL_HOME)
            under_way = standing(host, RENDERED, holder=holder, now=START, timezone=zone, kept_turns="off", install_home=_INSTALL_HOME)
        read.assert_not_called()
        assert isinstance(ahead, tuple) and isinstance(under_way, tuple)
        command_ahead, window_ahead = ahead
        [command_under_way] = under_way
        self.assertEqual(command_ahead.text, "This system is unavailable right now.")
        self.assertEqual(window_announcements(window, EVENT.at, zone), (window_ahead,))
        self.assertEqual(command_under_way.text, (
            f"This system is unavailable right now, and maintenance may continue until {office_time(END, zone)}."
        ))
        self.assertEqual(command_under_way.id, command_ahead.id)
        for notice in (command_ahead, command_under_way):
            self.assertEqual(notice.level, "warning")
            self.assertFalse(notice.dismissible)

    def test_command_id_uses_the_instant_and_pid(self) -> None:
        original = command_announcement(_COMMAND_RECORD, None, START, UTC)
        for record in (
            replace(_COMMAND_RECORD, pid=_COMMAND_RECORD.pid + 1),
            replace(_COMMAND_RECORD, started=_COMMAND_RECORD.started + timedelta(microseconds=1)),
        ):
            with self.subTest(record=record):
                notice = command_announcement(record, None, START, UTC)
                self.assertNotEqual(notice.id, original.id)
                self.assertRegex(notice.id, ID_PATTERN)
        equivalent = replace(
            _COMMAND_RECORD, started=_COMMAND_RECORD.started.astimezone(ZoneInfo("America/Denver")),
        )
        self.assertEqual(command_announcement(equivalent, None, START, UTC), original)

    def test_unreadable_primary_record_leaves_the_window_as_it_stands(self) -> None:
        host = differing_host(stdout=reply())
        host.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        host.hold(backuplock.UNAVAILABLE_NESTED_LOCK, replace(_COMMAND_RECORD, pid=_COMMAND_RECORD.pid + 1))
        host.files[backuplock.UNAVAILABLE_LOCK.path] = ""
        holder = command_holder(host)
        self.assertEqual(holder, backuplock.Holding(True, None))
        window = Window(KEY, START, END, EVENT.at, EVENT.actor)
        with patch.object(host, "read_text", wraps=host.read_text) as read:
            self.assertEqual(
                standing(host, RENDERED, holder=holder, now=START, timezone=UTC, kept_turns="off", install_home=_INSTALL_HOME),
                window_announcements(window, START, UTC),
            )
        read.assert_not_called()

    def test_each_model_role_raises_a_nondismissible_warning(self) -> None:
        host = StandingHost()
        host.files.update(EXAMPLE_RENDERED_FILES)
        host.files[_LOCK_PATH] = MODELS_LOCK_TEXT
        holder = command_holder(host)
        ids: set[str] = set()
        for member in MODEL_SERVERS:
            with self.subTest(role=member.role):
                compose = example_compose()
                command = compose["services"][member.service_name]["command"]
                index = command.index("--revision") + 1
                command[index] = altered_revision(command[index])
                host.files[COMPOSE_PATH] = yaml.safe_dump(compose)
                result = standing(host, RENDERED, holder=holder, now=START, timezone=UTC, kept_turns="off", install_home=_INSTALL_HOME)
                assert isinstance(result, tuple)
                [notice] = result
                self.assertRegex(notice.id, r"^model-under-test-[a-f0-9]{12}$")
                self.assertEqual(notice, Announcement(
                    notice.id, "warning", "Answers are coming from a model under test.", dismissible=False,
                ))
                self.assertNotIn(notice.id, ids)
                ids.add(notice.id)

    def test_model_warning_follows_the_window_and_keeps_its_id_across_phases(self) -> None:
        host = differing_host(stdout=reply())
        holder = command_holder(host)
        window = Window(KEY, START, END, EVENT.at, EVENT.actor)
        zone = ZoneInfo("America/Denver")
        identifier = None
        for now, current_window, text in (
            (EVENT.at, window, "Answers are coming from a model under test."),
            (START, window, f"Answers are coming from a model under test until {office_time(END, zone)}."),
            (END, None, "Answers are coming from a model under test."),
        ):
            with self.subTest(now=now):
                result = standing(host, RENDERED, holder=holder, now=now, timezone=zone, kept_turns="off", install_home=_INSTALL_HOME)
                assert isinstance(result, tuple)
                identifier = result[-1].id if identifier is None else identifier
                self.assertEqual(result, (
                    *window_announcements(current_window, now, zone),
                    Announcement(identifier, "warning", text, dismissible=False),
                ))
        host.files[_LOCK_PATH] = MODELS_LOCK_TEXT
        self.assertEqual(
            standing(host, RENDERED, holder=holder, now=START, timezone=zone, kept_turns="off", install_home=_INSTALL_HOME),
            window_announcements(window, START, zone),
        )

    def test_new_served_revision_for_the_same_role_has_a_new_id(self) -> None:
        host = differing_host()
        pins = servedpins.differing_pins(host, RENDERED, install_home=_INSTALL_HOME)
        assert isinstance(pins, tuple)
        [pin] = pins
        self.assertEqual(pin.role, GENERATOR.role)
        changed = replace(pin, revision=altered_revision(pin.revision))
        original = model_announcement((pin,), None, START, UTC)
        self.assertNotEqual(model_announcement((changed,), None, START, UTC).id, original.id)

    def test_each_pin_reader_problem_passes_through(self) -> None:
        for path in (COMPOSE_PATH, MANIFEST_PATH, _LOCK_PATH):
            with self.subTest(path=path):
                host = differing_host(stdout=reply())
                del host.files[path]
                expected = servedpins.differing_pins(host, RENDERED, install_home=_INSTALL_HOME)
                assert isinstance(expected, report.Problem)
                self.assertEqual(standing(
                    host, RENDERED, holder=command_holder(host), now=START, timezone=UTC, kept_turns="off", install_home=_INSTALL_HOME,
                ), expected)

    def test_unreadable_lock_table_is_a_problem(self) -> None:
        host = StandingHost()
        host.hold(backuplock.UNAVAILABLE_LOCK, _COMMAND_RECORD)
        host.files[backuplock.LOCK_TABLE] = PermissionError("fixture access failure")
        holder = command_holder(host)
        self.assertIsInstance(holder, report.Problem)
        assert isinstance(holder, report.Problem)
        self.assertIn(backuplock.LOCK_TABLE, holder.fix)
        self.assertIs(standing(host, RENDERED, holder=holder, now=START, timezone=UTC, kept_turns="off"), holder)
        self.assertEqual(host.calls, [])

    def test_standing_passes_the_window_read_bound(self) -> None:
        host = StandingHost()
        holder = command_holder(host)
        timeout = 2.5
        with patch.object(host, "run", wraps=host.run) as run:
            self.assertEqual(standing(host, RENDERED, holder=holder, now=START, timezone=UTC, kept_turns="off", timeout=timeout), ())
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["timeout"], timeout)
