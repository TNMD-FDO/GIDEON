"""Window boundaries give evaluation work a predictable end and next opening."""

import unittest
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from gideon.evaluation import window
from gideon.host.render.systemd import NIGHTLY_CALENDAR

ZONE = "Etc/UTC"


def _monday() -> date:
    current = date(2099, 1, 1)
    while current.weekday() != 0:
        current += timedelta(days=1)
    return current


def _opening(day: date, timezone_name: str = ZONE) -> datetime:
    return datetime.combine(
        day,
        time(window.QUIET_WINDOW_START_HOUR),
        tzinfo=ZoneInfo(timezone_name),
    )


def _morning(day: date, timezone_name: str = ZONE) -> datetime:
    return datetime.combine(
        day,
        time(window.QUIET_WINDOW_END_HOUR),
        tzinfo=ZoneInfo(timezone_name),
    )


def _next_weekday(day: date) -> date:
    candidate = day + timedelta(days=1)
    while candidate.weekday() in window.WEEKEND_DAYS:
        candidate += timedelta(days=1)
    return candidate


class WindowText(unittest.TestCase):
    def test_refusal_pair_appends_the_suffix_to_both_strings(self) -> None:
        opening = _opening(_monday())
        judgement = window.WindowJudgement(False, "fictitious office hours", opening, _morning(_monday()))
        for suffix in ("", "; fictitious engine-call clause"):
            with self.subTest(suffix=suffix):
                self.assertEqual(window.refusal_text(judgement, suffix), (
                    f"outside the quiet window: {judgement.description}{suffix}",
                    f"Next opening is {opening.isoformat()}{suffix}; add --force for an announced window.",
                ))
        self.assertEqual(window.refusal_text(judgement), window.refusal_text(judgement, ""))

    def test_passing_detail_appends_forced_whenever_the_flag_is_set(self) -> None:
        monday = _monday()
        for clock in (_morning(monday), _opening(monday)):
            with self.subTest(clock=clock):
                judgement = window.window_judgement(clock, ZONE)
                self.assertEqual(window.passing_detail(judgement, False), judgement.description)
                self.assertEqual(window.passing_detail(judgement, True), f"{judgement.description}, forced")


class QuietWindow(unittest.TestCase):
    """The window's boundaries and calendar transitions are deterministic."""

    def test_weekday_edges_and_weekend_report_the_next_opening(self) -> None:
        monday = _monday()
        cases = (
            (
                datetime.combine(monday, time(window.QUIET_WINDOW_START_HOUR), tzinfo=ZoneInfo(ZONE)),
                True,
                f"inside the quiet window ({window.QUIET_WINDOW_START_HOUR:02d}:00 {ZONE}, {monday.strftime('%A')})",
                _opening(monday),
                _morning(monday + timedelta(days=1)),
            ),
            (
                datetime.combine(monday, time(window.QUIET_WINDOW_END_HOUR), tzinfo=ZoneInfo(ZONE)),
                False,
                f"office hours ({window.QUIET_WINDOW_END_HOUR:02d}:00 {ZONE}, {monday.strftime('%A')})",
                _opening(monday),
                _morning(monday + timedelta(days=1)),
            ),
            (
                datetime.combine(monday - timedelta(days=3), time(20, 0), tzinfo=ZoneInfo(ZONE)),
                True,
                f"inside the quiet window (20:00 {ZONE}, {(monday - timedelta(days=3)).strftime('%A')})",
                _opening(monday),
                _morning(monday),
            ),
            (
                datetime.combine(monday - timedelta(days=2), time(12, 0), tzinfo=ZoneInfo(ZONE)),
                True,
                f"weekend ({(monday - timedelta(days=2)).strftime('%A')})",
                _opening(monday),
                _morning(monday),
            ),
            (
                datetime.combine(monday - timedelta(days=1), time(23, 0), tzinfo=ZoneInfo(ZONE)),
                True,
                f"weekend ({(monday - timedelta(days=1)).strftime('%A')})",
                _opening(monday),
                _morning(monday),
            ),
            (
                datetime.combine(monday, time(window.QUIET_WINDOW_END_HOUR - 1), tzinfo=ZoneInfo(ZONE)),
                True,
                f"inside the quiet window ({window.QUIET_WINDOW_END_HOUR - 1:02d}:00 {ZONE}, {monday.strftime('%A')})",
                _opening(monday),
                _morning(monday),
            ),
        )
        for clock, inside, description, next_opening, end in cases:
            with self.subTest(clock=clock):
                result = window.window_judgement(clock, ZONE)
                self.assertEqual(result.inside, inside)
                self.assertEqual(result.description, description)
                self.assertEqual(result.next_opening, next_opening)
                self.assertEqual(result.end, end)

    def test_deadline_is_the_next_weekday_morning(self) -> None:
        monday = _monday()
        wednesday = monday + timedelta(days=2)
        friday = monday + timedelta(days=4)
        cases = (
            (datetime.combine(monday + timedelta(days=5), time(12), tzinfo=ZoneInfo(ZONE)), monday + timedelta(days=7)),
            (datetime.combine(wednesday, time(20), tzinfo=ZoneInfo(ZONE)), wednesday + timedelta(days=1)),
            (datetime.combine(wednesday, time(12), tzinfo=ZoneInfo(ZONE)), wednesday + timedelta(days=1)),
            (datetime.combine(friday, time(15), tzinfo=ZoneInfo(ZONE)), monday + timedelta(days=7)),
        )
        for clock, end_day in cases:
            with self.subTest(clock=clock):
                self.assertEqual(window.window_judgement(clock, ZONE).end, _morning(end_day))

    def test_daylight_saving_transition_keeps_the_local_window(self) -> None:
        zone_name = "America/Chicago"
        zone = ZoneInfo(zone_name)
        first = datetime(2099, 1, 1, 12, tzinfo=zone)
        transition_day = next(
            (first + timedelta(days=offset)).date()
            for offset in range(366)
            if (first + timedelta(days=offset)).utcoffset()
            != (first + timedelta(days=offset + 1)).utcoffset()
        )
        clock = datetime.combine(transition_day, time(12), tzinfo=zone)
        result = window.window_judgement(clock, zone_name)
        decision_result = window.decision_judgement(clock, zone_name)
        next_weekday = _next_weekday(transition_day)
        self.assertTrue(result.inside)
        self.assertEqual(result.description, f"weekend ({clock.strftime('%A')})")
        self.assertEqual(result.next_opening, _opening(next_weekday, zone_name))
        self.assertEqual(result.end, _morning(next_weekday, zone_name))
        # The opening is 19:00 local on the far side of the shift, so its UTC
        # offset differs from the clock's: the arithmetic is local, not fixed.
        self.assertNotEqual(result.next_opening.utcoffset(), clock.utcoffset())
        self.assertEqual(result.next_opening.hour, window.QUIET_WINDOW_START_HOUR)
        self.assertTrue(decision_result.inside)
        self.assertEqual(decision_result.next_opening, clock)
        self.assertEqual(decision_result.end, _morning(next_weekday, zone_name))
        self.assertNotEqual(decision_result.end.utcoffset(), clock.utcoffset())

    def test_naive_clock_is_read_as_utc(self) -> None:
        monday = _monday()
        naive = datetime.combine(monday, time(window.QUIET_WINDOW_END_HOUR))
        aware = naive.replace(tzinfo=UTC)
        self.assertEqual(
            window.window_judgement(naive, ZONE),
            window.window_judgement(aware, ZONE),
        )
        self.assertEqual(
            window.decision_judgement(naive, ZONE),
            window.decision_judgement(aware, ZONE),
        )


class DecisionWindow(unittest.TestCase):
    """The weekend boundary admits Friday night through Monday morning."""

    def test_edges_and_next_opening(self) -> None:
        monday = _monday()
        friday = monday + timedelta(days=4)
        saturday = friday + timedelta(days=1)
        wednesday = monday + timedelta(days=2)
        next_monday = monday + timedelta(days=7)
        cases = (
            (
                datetime.combine(friday, time(18, 59), tzinfo=ZoneInfo(ZONE)),
                False,
                f"outside the weekend window (Friday 18:59 {ZONE})",
                _opening(friday),
                _morning(next_monday),
            ),
            (
                datetime.combine(friday, time(19), tzinfo=ZoneInfo(ZONE)),
                True,
                f"weekend window (Friday 19:00 {ZONE})",
                datetime.combine(friday, time(19), tzinfo=ZoneInfo(ZONE)),
                _morning(next_monday),
            ),
            (
                datetime.combine(monday, time(5, 59), tzinfo=ZoneInfo(ZONE)),
                True,
                f"weekend window (Monday 05:59 {ZONE})",
                datetime.combine(monday, time(5, 59), tzinfo=ZoneInfo(ZONE)),
                _morning(monday),
            ),
            (
                datetime.combine(monday, time(6), tzinfo=ZoneInfo(ZONE)),
                False,
                f"outside the weekend window (Monday 06:00 {ZONE})",
                _opening(friday),
                _morning(monday + timedelta(days=1)),
            ),
            (
                datetime.combine(saturday, time(12), tzinfo=ZoneInfo(ZONE)),
                True,
                f"weekend window (Saturday 12:00 {ZONE})",
                datetime.combine(saturday, time(12), tzinfo=ZoneInfo(ZONE)),
                _morning(next_monday),
            ),
            (
                datetime.combine(wednesday, time(20), tzinfo=ZoneInfo(ZONE)),
                False,
                f"outside the weekend window (Wednesday 20:00 {ZONE})",
                _opening(friday),
                _morning(wednesday + timedelta(days=1)),
            ),
        )
        self.assertEqual(friday.weekday(), window.DECISION_WINDOW_START_WEEKDAY)
        self.assertEqual(monday.weekday(), window.DECISION_WINDOW_END_WEEKDAY)
        for clock, inside, description, next_opening, end in cases:
            with self.subTest(clock=clock):
                result = window.decision_judgement(clock, ZONE)
                self.assertEqual(result.inside, inside)
                self.assertEqual(result.description, description)
                self.assertEqual(result.next_opening, next_opening)
                self.assertEqual(result.end, end)

    def test_checkpoint_raises_at_and_after_the_deadline(self) -> None:
        end = _morning(_monday())
        readings = iter((end - timedelta(microseconds=1), end))
        checkpoint = window.deadline_checkpoint(lambda: next(readings), end)
        checkpoint()
        with self.assertRaises(window.WindowOverrun) as raised:
            checkpoint()
        self.assertEqual(raised.exception.end, end)

        past_checkpoint = window.deadline_checkpoint(
            lambda: end + timedelta(microseconds=1), end
        )
        with self.assertRaises(window.WindowOverrun) as raised:
            past_checkpoint()
        self.assertEqual(raised.exception.end, end)


class NightlyWindow(unittest.TestCase):
    """End each nightly at 06:00 so weekend waits cannot span daytime."""

    def test_nightly_edges_openings_and_ends(self) -> None:
        monday = _monday()
        tuesday = monday + timedelta(days=1)
        saturday = monday + timedelta(days=5)
        sunday = saturday + timedelta(days=1)
        cases = (
            (monday, time(21), True, _morning(tuesday)),
            (tuesday, time(3), True, _morning(tuesday)),
            (tuesday, time(6), False, _morning(tuesday + timedelta(days=1))),
            (saturday, time(12), False, _morning(sunday)),
            (saturday, time(21), True, _morning(sunday)),
            (sunday, time(6), False, _morning(monday + timedelta(days=7))),
        )
        for day, local_time, inside, end in cases:
            clock = datetime.combine(day, local_time, tzinfo=ZoneInfo(ZONE))
            with self.subTest(clock=clock):
                result = window.nightly_judgement(clock, ZONE)
                label = "inside the night" if inside else "outside the night"
                self.assertEqual(result.inside, inside)
                self.assertEqual(result.description, f"{label} ({clock.strftime('%A %H:%M')} {ZONE})")
                self.assertEqual(result.next_opening, clock if inside else _opening(day))
                self.assertEqual(result.end, end)
        saturday_noon = datetime.combine(saturday, time(12), tzinfo=ZoneInfo(ZONE))
        self.assertTrue(window.window_judgement(saturday_noon, ZONE).inside)
        self.assertFalse(window.nightly_judgement(saturday_noon, ZONE).inside)

    def test_daylight_saving_weekend_ends_on_sunday_morning(self) -> None:
        zone_name = "America/Chicago"
        zone = ZoneInfo(zone_name)
        first = datetime(2099, 1, 1, 12, tzinfo=zone)
        saturday = next(
            (first + timedelta(days=offset)).date()
            for offset in range(366)
            if (first + timedelta(days=offset)).utcoffset()
            != (first + timedelta(days=offset + 1)).utcoffset()
        )
        night = datetime.combine(saturday, time(21), tzinfo=zone)
        result = window.nightly_judgement(night, zone_name)
        self.assertTrue(result.inside)
        self.assertEqual(result.next_opening, night)
        self.assertEqual(result.end, _morning(saturday + timedelta(days=1), zone_name))
        self.assertNotEqual(result.end.utcoffset(), night.utcoffset())

    def test_naive_clock_is_read_as_utc(self) -> None:
        naive = datetime.combine(_monday(), time(3))
        self.assertEqual(
            window.nightly_judgement(naive, "America/Chicago"),
            window.nightly_judgement(naive.replace(tzinfo=UTC), "America/Chicago"),
        )


class WeeklyWindow(unittest.TestCase):
    def test_nightly_start_hour_matches_the_timer(self) -> None:
        timer_start = time.fromisoformat(NIGHTLY_CALENDAR.split()[-1])
        self.assertEqual(time(window.NIGHTLY_START_HOUR), timer_start)

    def test_weekend_openings_and_deadlines(self) -> None:
        monday = _monday()
        saturday = monday + timedelta(days=5)
        sunday = saturday + timedelta(days=1)
        next_saturday = saturday + timedelta(days=7)
        start = time(window.QUIET_WINDOW_END_HOUR)
        end = time(window.NIGHTLY_START_HOUR)
        cases = (
            (monday, time(12), False, saturday),
            (saturday, time(start.hour - 1, 59), False, saturday),
            (saturday, start, True, saturday),
            (saturday, time(end.hour - 1, 59), True, next_saturday),
            (saturday, end, False, next_saturday),
            (sunday, start, True, next_saturday),
            (sunday, end, False, next_saturday),
        )
        for day, local_time, inside, opens_on in cases:
            clock = datetime.combine(day, local_time, tzinfo=ZoneInfo(ZONE))
            with self.subTest(clock=clock):
                judgement = window.weekly_judgement(clock, ZONE)
                self.assertEqual(judgement.inside, inside)
                self.assertEqual(judgement.next_opening, clock if inside else _morning(opens_on))
                expected_end = datetime.combine(day, end, tzinfo=clock.tzinfo) if inside else window.window_judgement(clock, ZONE).end
                self.assertEqual(judgement.end, expected_end)

    def test_daylight_saving_weekend_uses_each_days_local_deadline(self) -> None:
        zone = ZoneInfo("America/Chicago")
        saturday = date(2026, 3, 7)
        sunday = saturday + timedelta(days=1)
        before_change = _morning(saturday, zone.key)
        after_change = _morning(sunday, zone.key)
        saturday_run = window.weekly_judgement(before_change.astimezone(UTC), zone.key)
        sunday_run = window.weekly_judgement(after_change.astimezone(UTC), zone.key)
        self.assertTrue(saturday_run.inside and sunday_run.inside)
        self.assertEqual(saturday_run.next_opening, before_change)
        self.assertEqual(sunday_run.next_opening, after_change)
        end_time = time(window.NIGHTLY_START_HOUR)
        self.assertEqual(saturday_run.end, datetime.combine(saturday, end_time, tzinfo=zone))
        self.assertEqual(sunday_run.end, datetime.combine(sunday, end_time, tzinfo=zone))
        self.assertNotEqual(saturday_run.end.utcoffset(), sunday_run.end.utcoffset())


if __name__ == "__main__":
    unittest.main()
