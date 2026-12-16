"""Maintenance window commands over a fake site, lock, event record, and Grafana client."""

import contextlib
import http.client
import io
import json
import os
import subprocess
import unittest
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from uuid import UUID
from zoneinfo import ZoneInfo

import yaml  # type: ignore[import-untyped]
from forms_harness import assert_logs_fix, command_form
from test_backup import FakeHost as BackupHost

from gideon.cli import build_parser
from gideon.host import (
    announcements,
    backuplock,
    grafana,
    report,
    secrets,
    site,
    stack,
    window,
)
from gideon.host.render.grafana import GRAFANA_ADMIN_USER, GrafanaRulesArtifact
from gideon.host.render.systemd import NIGHTLY_CALENDAR, NIGHTLY_TIMEOUT_START_SECONDS
from gideon.host.sysio import Command, PathLike

SITE_PATH = "/fictitious-site/site.yaml"
RENDERED = "/fictitious-rendered"
COMPOSE_PATH = str(Path(RENDERED) / "compose.yaml")
GRAFANA_PASSWORD = "fictitious-break-glass-password"
SITE = (Path(__file__).parent / "fixtures/site/second-office.yaml").read_text(encoding="utf-8")
CONFIG = site.load_site_text(SITE).config
assert CONFIG is not None
ZONE = ZoneInfo(CONFIG.office.timezone)
LOCK = backuplock.WINDOW_LOCK.path
NOW = datetime(2025, 1, 10, 19, tzinfo=UTC)
ACTOR = "example-operator"
START = "2025-01-13 12:00"
END = "2025-01-13 13:00"


class FakeHost(BackupHost):
    """Keep the rows and expose which calls were covered by the box lock."""

    def __init__(self, *, grafana_available: bool = False) -> None:
        super().__init__(files={SITE_PATH: SITE})
        if grafana_available:
            self.files[COMPOSE_PATH] = "services: {grafana: {}}"
            self.files[str(secrets.secret_path("grafana_admin_password"))] = GRAFANA_PASSWORD
        self.events: list[dict[str, object]] = []
        self.operations: list[tuple[str, bool]] = []
        self.release_count = 0
        self.newest_error = False
        self.append_error = False
        self.hide_read_back = False
        self.read_back_error = False
        self.before_newest: Callable[[], None] | None = None

    def release_lock(self, path: PathLike) -> None:
        assert os.fspath(path) in self.locks
        super().release_lock(path)
        self.release_count += 1

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert input is not None
        assert "psql" in argv and RENDERED in argv
        values: dict[str, str] = {}
        for line in input.splitlines():
            if line.startswith("\\set "):
                _, name, value = line.split(" ", 2)
                values[name] = value[1:-1]
        locked = LOCK in self.locks
        command = list(argv)
        if "INSERT INTO public.maintenance_window_events" in input:
            self.operations.append(("append", locked))
            if self.append_error:
                return subprocess.CompletedProcess(command, 3, "", "fictitious diagnostic")
            self.events.append({
                "id": len(self.events) + 1, "key": values["v_key"], "at": NOW.isoformat(),
                "act": values["v_act"], "actor": values["v_actor"],
                "starts_at": values["v_starts_at"] or None, "ends_at": values["v_ends_at"] or None,
            })
            return subprocess.CompletedProcess(command, 0, "", "")

        assert "FROM public.maintenance_window_events" in input
        if "WHERE key" in input:
            self.operations.append(("landed", locked))
            if self.read_back_error:
                return subprocess.CompletedProcess(command, 3, "", "fictitious diagnostic")
            rows = [] if self.hide_read_back else [row for row in self.events if row["key"] == values["v_key"]]
        else:
            self.operations.append(("newest", locked))
            if self.before_newest is not None:
                self.before_newest()
            if self.newest_error:
                return subprocess.CompletedProcess(command, 3, "", "psql:<stdin>:5: ERROR:  42P01\n")
            rows = self.events
        return subprocess.CompletedProcess(command, 0, json.dumps(rows[-1]) + "\n" if rows else "", "")


def invoke(
    host: FakeHost, subcommand: str, *flags: str, now: datetime = NOW, actor: str | None = ACTOR,
    client_factory: Callable[..., grafana.Client] | None = None,
) -> tuple[int, str, str]:
    args = build_parser().parse_args(["window", subcommand, *flags])
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        if subcommand == "show":
            code = window.run_window_show(args, host=host, rendered_dir=RENDERED, site_path=SITE_PATH, now=now)
        else:
            run = window.run_window_set if subcommand == "set" else window.run_window_withdraw
            code = run(
                args, host=host, rendered_dir=RENDERED, site_path=SITE_PATH, now=now, actor=actor,
                client_factory=client_factory,
            )
    return code, out.getvalue(), err.getvalue()


def record_window(
    host: FakeHost, start: str = START, end: str = END, *, now: datetime = NOW, actor: str | None = ACTOR,
    silence: Sequence[str] = (), client_factory: Callable[..., grafana.Client] | None = None,
) -> tuple[int, str, str]:
    silence_flags = [flag for title in silence for flag in ("--silence", title)]
    return invoke(
        host, "set", "--start", start, "--end", end, *silence_flags, now=now, actor=actor,
        client_factory=client_factory,
    )


def window_silence(key: str, silence_id: str, *, state: str = "active") -> grafana.Silence:
    return grafana.Silence(
        silence_id, state, window._silence_comment(key), "Fictitious rule",
        "2099-01-02T03:04:05Z", "2099-01-02T04:04:05Z",
    )


class SetWindow(unittest.TestCase):
    def test_first_event_records_the_instant_and_actor_under_one_claim(self) -> None:
        host = FakeHost()
        factory = Mock()
        code, out, err = record_window(host, START.replace(" ", "T"), client_factory=factory)
        self.assertEqual((code, err), (0, ""))
        factory.assert_not_called()
        [event] = host.events
        self.assertEqual(UUID(str(event["key"])).version, 4)
        self.assertEqual(event["act"], "set")
        self.assertEqual(event["actor"], ACTOR)
        for field, minute in (("starts_at", START), ("ends_at", END)):
            expected = datetime.fromisoformat(minute).replace(tzinfo=ZONE).astimezone(UTC)
            self.assertEqual(event[field], expected.isoformat())
        first, second = out.splitlines()
        self.assertTrue(first.startswith("window: ok"))
        self.assertIn(f"office timezone {ZONE.key}, newest event none", first)
        self.assertTrue(second.startswith("record: ok"))
        self.assertIn(f"event {event['key']}", second)
        self.assertIn("from Monday, January 13 at 12:00 PM until Monday, January 13 at 1:00 PM", second)
        self.assertEqual(host.operations, [("newest", True), ("append", True), ("landed", True)])
        self.assertEqual(host.locks, {})
        self.assertEqual(host.release_count, 1)

    def test_running_window_can_move_to_a_later_day_and_read_ahead(self) -> None:
        host = FakeHost(grafana_available=True)
        self.assertEqual(record_window(host, "2025-01-10 11:30", "2025-01-10 13:30")[0], 0)
        self.assertIn("is under way", invoke(host, "show")[1])
        first_key = host.events[-1]["key"]
        silence = window_silence(str(first_key), "fictitious-running-silence")
        client = Mock(spec=grafana.Client)
        client.get_silences.return_value = (silence,)
        factory = Mock(return_value=client)
        code, out, err = record_window(host, client_factory=factory)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(len(host.events), 2)
        self.assertEqual(host.events[0]["key"], first_key)
        self.assertNotEqual(host.events[-1]["key"], first_key)
        self.assertIn(f"moved {first_key}", out)
        self.assertEqual(out.splitlines()[-1], f"expire: ok — expired silence {silence.id} for window {first_key}")
        self.assertEqual(client.method_calls, [call.get_silences(), call.expire_silence(silence.id)])
        factory.assert_called_once_with(credential=(GRAFANA_ADMIN_USER, GRAFANA_PASSWORD))
        self.assertNotIn(GRAFANA_PASSWORD, out + err)
        self.assertIn(f"{host.events[-1]['key']} is ahead", invoke(host, "show")[1])

    def test_working_day_warning_skips_the_weekend(self) -> None:
        for start, warns in (
            ("2025-01-11 14:00", True),
            ("2025-01-13 11:59", True),
            (START, False),
            ("2025-01-13 12:01", False),
            ("2025-01-10 11:00", True),
        ):
            with self.subTest(start=start):
                host = FakeHost()
                code, out, err = record_window(host, start)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(len(host.events), 1)
                warning = "announce a maintenance window at least one working day ahead"
                self.assertEqual(warning in out, warns)
                self.assertEqual("docs/runbooks/install-upgrade.md §2" in out, warns)

    def test_bad_spans_refuse_with_fixes_and_write_nothing(self) -> None:
        for start, end, now, detail, flag in (
            ("fictitious text", END, NOW, "must be an office time", "--start"),
            ("2025-02-30 12:00", END, NOW, "must be an office time", "--start"),
            (START, END + ":00", NOW, "must be an office time", "--end"),
            (START, END + "+00:00", NOW, "must be an office time", "--end"),
            (START, START, NOW, "--end must be after --start", "--end"),
            ("2025-01-10 11:00", "2025-01-10 12:00", NOW, "--end must be after now", "--end"),
            ("2025-04-10 13:01", "2025-04-10 14:00", NOW, "more than 90 days", "--start"),
            ("2025-03-09 02:30", "2025-03-09 04:00", NOW, "does not exist", "--start"),
            ("2025-03-09 01:30", "2025-03-09 02:30", NOW, "does not exist", "--end"),
            ("2025-11-02 01:30", "2025-11-02 03:00", datetime(2025, 11, 1, tzinfo=UTC), "occurs twice", "--start"),
        ):
            with self.subTest(start=start, end=end), patch.object(report, "_installed_form", True):
                host = FakeHost()
                code, out, err = record_window(host, start, end, now=now)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("window: refuse", out)
                self.assertIn(detail, out)
                self.assertIn("Fix: Run gideon window set", out)
                self.assertIn(flag, out.split("Fix:")[1])
                self.assertNotIn("fictitious text", out)
                self.assertEqual((host.events, host.operations, host.locks), ([], [], {}))

    def test_start_exactly_at_the_limit_is_accepted(self) -> None:
        host = FakeHost()
        self.assertEqual(record_window(host, "2025-04-10 13:00", "2025-04-10 14:00")[0], 0)

    def test_actor_defaults_to_sudo_or_the_effective_account(self) -> None:
        for env, expected in (({"SUDO_USER": "example-invoker"}, "example-invoker"), ({}, "example-effective")):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True), patch(
                "gideon.host.window.pwd.getpwuid", return_value=SimpleNamespace(pw_name="example-effective"),
            ) as lookup:
                host = FakeHost()
                self.assertEqual(record_window(host, actor=None)[0], 0)
                self.assertEqual(host.events[0]["actor"], expected)
                if env:
                    lookup.assert_not_called()
                else:
                    lookup.assert_called_once_with(0)

    def test_actor_control_characters_refuse_without_echo_or_write(self) -> None:
        for character in ("\n", "\x00", "\x7f", "\u0085"):
            with self.subTest(character=character):
                host = FakeHost()
                code, out, err = record_window(host, actor=f"example-unsafe{character}account")
                self.assertEqual((code, out), (1, ""))
                self.assertIn("control character", err)
                self.assertIn("Fix:", err)
                self.assertNotIn("example-unsafe", err)
                self.assertEqual((host.events, host.operations, host.locks), ([], [], {}))


class WindowSilences(unittest.TestCase):
    RULES_PATH = str(Path(RENDERED) / GrafanaRulesArtifact.relative_path)
    ORDINARY = "Fictitious service alert"
    NIGHTLY = "Fictitious nightly alert"
    HEARTBEAT = "Fictitious keepalive alert"
    INCIDENT = "Fictitious denial alert"
    UNCONFIRMED = "Fictitious missing row alert"
    PRIVATE = "fictitious private text"

    def silence_host(self) -> FakeHost:
        host = FakeHost(grafana_available=True)
        host.files[self.RULES_PATH] = yaml.safe_dump({"groups": [
            {"rules": [{"uid": "fictitious-service", "title": self.ORDINARY, "labels": {}}]},
            {"rules": [
                {"uid": window._NIGHTLY_OVERDUE_UID, "title": self.NIGHTLY, "labels": {}},
                {"uid": "fictitious-keepalive", "title": self.HEARTBEAT, "labels": {"heartbeat": "true"}},
                {"uid": "fictitious-denial", "title": self.INCIDENT, "labels": {window._INCIDENT_LABEL: "true"}},
                {"uid": window._AUDIT_UNCONFIRMED_UID, "title": self.UNCONFIRMED, "labels": {}},
            ]},
        ]})
        return host

    def assert_before_record(self, host: FakeHost, factory: Mock, out: str, err: str, code: int) -> None:
        self.assertEqual((code, err), (1, ""))
        self.assertTrue(out.startswith("window: refuse"))
        self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual((host.events, host.operations, host.mkdir_calls, host.locks), ([], [], [], {}))
        self.assertEqual(host.release_count, 0)
        factory.assert_not_called()
        self.assertNotIn(self.PRIVATE, out)
        self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def test_bad_span_refuses_before_reading_rules(self) -> None:
        host = FakeHost()
        factory = Mock()
        with patch.object(host, "read_text", wraps=host.read_text) as read:
            code, out, err = record_window(host, self.PRIVATE, silence=(self.ORDINARY,), client_factory=factory)
        self.assert_before_record(host, factory, out, err, code)
        self.assertIn("--start must be an office time", out)
        self.assertEqual([str(call.args[0]) for call in read.call_args_list], [SITE_PATH])

    def test_missing_unreadable_and_invalid_rules_refuse_before_lock(self) -> None:
        cases = (
            (FileNotFoundError(self.PRIVATE), "could not be read"),
            (PermissionError(self.PRIVATE), "could not be read"),
            (f"groups: [{self.PRIVATE}", "are invalid"),
            (f"groups: {self.PRIVATE}", "are invalid"),
            ("groups: [{rules: {}}]", "are invalid"),
            ("groups: [{rules: [{uid: fictitious, title: 42}]}]", "are invalid"),
            ("groups: [{rules: [{uid: fictitious, title: Fictitious, labels: []}]}]", "are invalid"),
        )
        for content, detail in cases:
            with self.subTest(content=content):
                host = FakeHost()
                factory = Mock()
                with patch.object(host, "read_text", side_effect=[SITE, content]) as read:
                    code, out, err = record_window(host, silence=(self.PRIVATE,), client_factory=factory)
                self.assert_before_record(host, factory, out, err, code)
                self.assertIn(f"Grafana alert rules {detail}", out)
                self.assertIn(f"Fix: {report.apply_fix()}", out)
                self.assertEqual([str(call.args[0]) for call in read.call_args_list], [SITE_PATH, self.RULES_PATH])

    def test_unknown_title_and_never_silenced_rules_refuse_before_lock(self) -> None:
        never_silenced = (self.HEARTBEAT, self.INCIDENT, self.UNCONFIRMED)
        for title, problem in (
            (self.PRIVATE, "--silence names no alert rule this server provisions"),
            (self.HEARTBEAT, "the channel heartbeat is never silenced"),
            (self.INCIDENT, "the conflicts-wall incident rule is never silenced, because its email is how"),
            (self.UNCONFIRMED, "the unconfirmed audit row rule is never silenced, because it is the only page"),
        ):
            for silence in ((title,), (self.ORDINARY, title), (title, self.ORDINARY)):
                with self.subTest(silence=silence):
                    host = self.silence_host()
                    factory = Mock()
                    code, out, err = record_window(host, silence=silence, client_factory=factory)
                    self.assert_before_record(host, factory, out, err, code)
                    self.assertIn(problem, out)
                    self.assertNotIn(title, out)
                    fix = out.split("Fix: ")[1]
                    if title in never_silenced:
                        self.assertEqual(fix.strip(), f"Run {report.command('window set')} without --silence.")
                    else:
                        self.assertIn(self.ORDINARY, fix)
                        self.assertIn(self.NIGHTLY, fix)
                        for refused in never_silenced:
                            self.assertNotIn(refused, fix)

    def test_set_creates_silences_once_per_title_in_flag_order_after_read_back(self) -> None:
        host = self.silence_host()
        client = Mock(spec=grafana.Client)
        factory = Mock(return_value=client)

        def create(*_args: object) -> str:
            self.assertEqual(host.operations, [("newest", True), ("append", True), ("landed", True)])
            self.assertIn(LOCK, host.locks)
            return f"fictitious-silence-{client.create_silence.call_count}"

        client.create_silence.side_effect = create
        with patch.object(grafana, "administrator", wraps=grafana.administrator) as administrator:
            code, out, err = record_window(
                host, silence=(self.NIGHTLY, self.ORDINARY, self.NIGHTLY), client_factory=factory,
            )
        self.assertEqual((code, err), (0, ""))
        assert CONFIG is not None
        administrator.assert_called_once_with(host, CONFIG.hostname, client_factory=factory)
        factory.assert_called_once_with(credential=(GRAFANA_ADMIN_USER, GRAFANA_PASSWORD))
        [event] = host.events
        starts_at = datetime.fromisoformat(str(event["starts_at"]))
        ends_at = datetime.fromisoformat(str(event["ends_at"]))
        [nightly, ordinary] = [call.args for call in client.create_silence.call_args_list]
        self.assertEqual((nightly[0], ordinary[0]), (self.NIGHTLY, self.ORDINARY))
        for request in (nightly, ordinary):
            self.assertEqual(request[1], starts_at)
            self.assertIn(str(event["key"]), request[3])
            self.assertEqual(request[4], "gideon window set")
            self.assertNotIn(ACTOR, str(request))
            self.assertNotIn(GRAFANA_PASSWORD, str(request))
        self.assertEqual(ordinary[2], ends_at + timedelta(minutes=20))

        first, second, nightly_row, ordinary_row = out.splitlines()
        self.assertTrue(first.startswith("window: ok"))
        self.assertTrue(second.startswith("record: ok"))
        for row, request, index in ((nightly_row, nightly, 1), (ordinary_row, ordinary, 2)):
            self.assertEqual(
                row, f"silence: ok — {request[0]} silenced until {announcements.office_time(request[2], ZONE)}, "
                f"silence fictitious-silence-{index}",
            )
        self.assertEqual((host.locks, host.release_count), ({}, 1))
        self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def test_nightly_silence_covers_the_first_run_after_the_window_in_elapsed_time(self) -> None:
        nightly_clock = time.fromisoformat(NIGHTLY_CALENDAR.split()[-1])
        cases = (
            ("2025-01-10 15:00", "2025-01-12 18:00", date(2025, 1, 12)),
            ("2025-01-10 15:00", f"2025-01-12 {nightly_clock:%H:%M}", date(2025, 1, 13)),
            ("2025-03-08 15:00", "2025-03-08 18:00", date(2025, 3, 8)),
        )
        for start, end, nightly_day in cases:
            with self.subTest(start=start, end=end):
                host = self.silence_host()
                client = Mock(spec=grafana.Client)
                client.create_silence.return_value = "fictitious-nightly-silence"
                code, out, err = record_window(
                    host, start, end, silence=(self.NIGHTLY,), client_factory=Mock(return_value=client),
                )
                self.assertEqual((code, err), (0, ""))
                client.create_silence.assert_called_once()
                actual_end = client.create_silence.call_args.args[2]
                expected_end = datetime.combine(nightly_day, nightly_clock, ZONE).astimezone(UTC) + timedelta(
                    seconds=NIGHTLY_TIMEOUT_START_SECONDS, minutes=20,
                )
                self.assertEqual(actual_end, expected_end)
                if nightly_day.month == 3:
                    self.assertEqual(actual_end.astimezone(ZONE).strftime("%H:%M"), "08:20")
                self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def test_each_create_failure_reports_its_fix_and_later_rules_are_still_sent(self) -> None:
        cases = (
            (grafana.GrafanaError("Grafana silence creation returned HTTP 400.", status=400), False),
            (grafana.SilenceCreationUnconfirmed("Grafana silence creation received no HTTP response."), True),
            (grafana.SilenceCreationUnconfirmed(
                "Grafana silence creation could not be confirmed (HTTP 202).", status=202,
            ), True),
            (grafana.SilenceCreationUnconfirmed(
                "Grafana silence creation could not be confirmed (HTTP 502).", status=502,
            ), True),
            (OSError(self.PRIVATE), True),
            (http.client.HTTPException(self.PRIVATE), True),
        )
        for installed in (True, False):
            with command_form(installed):
                for failure, unconfirmed in (*cases, (grafana.SignInRefused(), False)):
                    with self.subTest(installed=installed, error=type(failure), status=getattr(failure, "status", None)):
                        self.assert_create_failure(failure, unconfirmed=unconfirmed)

    def assert_create_failure(self, failure: Exception, *, unconfirmed: bool) -> None:
        host = self.silence_host()
        client = Mock(spec=grafana.Client)
        client.create_silence.side_effect = [failure, "fictitious-nightly-silence"]
        factory = Mock(return_value=client)
        code, out, err = record_window(host, silence=(self.ORDINARY, self.NIGHTLY), client_factory=factory)
        self.assertEqual((code, err), (1, ""))
        self.assertEqual([call.args[0] for call in client.create_silence.call_args_list], [self.ORDINARY, self.NIGHTLY])
        factory.assert_called_once()
        [event] = host.events
        key = event["key"]
        _, record, rejected, later = out.splitlines()
        self.assertIn(f"record: ok — event {key}", record)
        self.assertIn(f"Maintenance window {key} is ahead", invoke(host, "show")[1])
        self.assertTrue(rejected.startswith("silence: refuse"))
        self.assertIn(self.ORDINARY, rejected)
        if unconfirmed:
            self.assertIn(f"could not be confirmed. Grafana may hold it under window {key}", rejected)
        else:
            self.assertIn(f"window {key} stands without a silence", rejected)
        if isinstance(failure, grafana.GrafanaError):
            self.assertIn(failure.problem, rejected)
        else:
            self.assertIn("The request to Grafana failed.", rejected)
        fix = rejected.split("Fix: ")[1]
        if isinstance(failure, grafana.SignInRefused):
            self.assertEqual(fix, grafana.administrator_rotation_route())
            self.assertIn(report.command("secrets rotate grafana_admin_password"), fix)
        else:
            assert_logs_fix(self, fix, ("grafana",), stack.stack_for_root(RENDERED))
        self.assertIn("silence: ok", later)
        self.assertIn("fictitious-nightly-silence", later)
        self.assertEqual((host.locks, host.release_count), ({}, 1))
        self.assertNotIn(self.PRIVATE, out + err)
        self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def test_inaccessible_grafana_fails_each_row_after_recording_without_sending(self) -> None:
        secret = str(secrets.secret_path("grafana_admin_password"))
        for installed in (True, False):
            for reason in ("missing secret", "no service", "invalid Compose"):
                with self.subTest(installed=installed, reason=reason), command_form(installed):
                    host = self.silence_host()
                    if reason == "missing secret":
                        del host.files[secret]
                        fix_detail = f"Rewrite {secret} in place"
                    else:
                        host.files[COMPOSE_PATH] = "services: {}" if reason == "no service" else self.PRIVATE
                        fix_detail = report.apply_fix()
                    factory = Mock()
                    code, out, err = record_window(host, silence=(self.ORDINARY, self.NIGHTLY), client_factory=factory)
                    self.assertEqual((code, err), (1, ""))
                    factory.assert_not_called()
                    [event] = host.events
                    key = event["key"]
                    _, record, first, second = out.splitlines()
                    self.assertIn(f"record: ok — event {key}", record)
                    self.assertIn(f"Maintenance window {key} is ahead", invoke(host, "show")[1])
                    for row, title in ((first, self.ORDINARY), (second, self.NIGHTLY)):
                        self.assertTrue(row.startswith(f"silence: refuse — window {key} stands without a silence for {title}."))
                        self.assertIn(f"Fix: {fix_detail}", row)
                        if reason == "missing secret":
                            self.assertIn(report.command("apply"), row)
                    self.assertNotIn(GRAFANA_PASSWORD, out + err)
                    self.assertNotIn(self.PRIVATE, out + err)

    def test_rule_markers_match_the_example_render(self) -> None:
        example = Path(__file__).parent / "fixtures/render/example" / GrafanaRulesArtifact.relative_path
        document = yaml.safe_load(example.read_text(encoding="utf-8"))
        rules = {rule["title"]: rule for group in document["groups"] for rule in group["rules"]}
        self.assertEqual(set(rules["Channel heartbeat"]["labels"]) - {"class"}, {window._HEARTBEAT_LABEL})
        self.assertEqual(rules["Nightly run overdue"]["uid"], window._NIGHTLY_OVERDUE_UID)
        self.assertEqual(set(rules["Conflicts-wall incident"]["labels"]) - {"class"}, {window._INCIDENT_LABEL})
        self.assertEqual(rules["Audit row unconfirmed"]["uid"], window._AUDIT_UNCONFIRMED_UID)

        host = FakeHost()
        host.files[self.RULES_PATH] = example.read_text(encoding="utf-8")
        rendered = window._read_rules(host, RENDERED)
        assert not isinstance(rendered, report.Problem)
        never_silenced = {"Channel heartbeat", "Conflicts-wall incident", "Audit row unconfirmed"}
        for title in rules:
            with self.subTest(title=title):
                checked = window._check_silence_titles((title,), rendered)
                if title in never_silenced:
                    self.assertIsInstance(checked, report.Problem)
                else:
                    assert not isinstance(checked, report.Problem), checked
                    self.assertEqual([rule.title for rule in checked], [title])
        unknown = window._check_silence_titles((self.PRIVATE,), rendered)
        assert isinstance(unknown, report.Problem)
        offered = unknown.fix.split("alert rules: ", 1)[1].removesuffix(".").split(", ")
        self.assertEqual(set(offered), set(rules) - never_silenced)

    def test_move_expires_only_active_and_pending_silences_with_the_old_comment(self) -> None:
        host = self.silence_host()
        self.assertEqual(record_window(host)[0], 0)
        key = str(host.events[0]["key"])
        active = window_silence(key, "fictitious-active-silence")
        pending = window_silence(key, "fictitious-pending-silence", state="pending")
        expired = window_silence(key, "fictitious-expired-silence", state="expired")
        hand_made = replace(active, id="fictitious-hand-made-silence", comment=f"Fictitious hand-made note for {key}")
        client = Mock(spec=grafana.Client)

        def list_silences() -> tuple[grafana.Silence, ...]:
            self.assertIn(LOCK, host.locks)
            self.assertEqual(host.operations[-1], ("landed", True))
            self.assertEqual(len(host.events), 2)
            return active, pending, expired, hand_made

        client.get_silences.side_effect = list_silences
        client.create_silence.return_value = "fictitious-new-silence"
        factory = Mock(return_value=client)
        code, out, err = record_window(host, silence=(self.ORDINARY,), client_factory=factory)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(client.method_calls[:-1], [
            call.get_silences(), call.expire_silence(active.id), call.expire_silence(pending.id),
        ])
        client.create_silence.assert_called_once()
        self.assertEqual(client.method_calls[-1][0], "create_silence")
        factory.assert_called_once_with(credential=(GRAFANA_ADMIN_USER, GRAFANA_PASSWORD))
        _, record, first, second, created = out.splitlines()
        self.assertIn(f"moved {key}", record)
        self.assertEqual(first, f"expire: ok — expired silence {active.id} for window {key}")
        self.assertEqual(second, f"expire: ok — expired silence {pending.id} for window {key}")
        self.assertTrue(created.startswith(f"silence: ok — {self.ORDINARY}"))
        self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def assert_expire_failure(self, row: str, key: str, cause: str) -> None:
        detail = row.split("Fix: ")[0]
        self.assertTrue(detail.startswith("expire: refuse"))
        self.assertIn(f"window {key} still stand, muting their rules until each one ends", detail)
        self.assertIn("Expire them by hand on the Grafana silences page.", detail)
        self.assertIn(cause, detail)
        for phrase in ("window set", "window withdraw", "retry", "re-run"):
            self.assertNotIn(phrase, detail)

    def test_expiry_failures_report_manual_recovery_and_still_create_new_silences(self) -> None:
        for installed in (True, False):
            with command_form(installed):
                cases = (
                    ("read", grafana.GrafanaError("Grafana silence lookup returned HTTP 502.", status=502)),
                    ("read", grafana.SignInRefused()),
                    ("read", http.client.HTTPException(self.PRIVATE)),
                    ("delete", grafana.GrafanaError("Grafana silence expiry returned HTTP 500.", status=500)),
                    ("delete", grafana.SignInRefused()),
                    ("delete", OSError(self.PRIVATE)),
                )
                for operation, failure in cases:
                    with self.subTest(installed=installed, operation=operation, error=type(failure)):
                        self.assert_failed_expiry(operation, failure)

    def assert_failed_expiry(self, operation: str, failure: Exception) -> None:
        host = self.silence_host()
        self.assertEqual(record_window(host)[0], 0)
        key = str(host.events[0]["key"])
        first = window_silence(key, "fictitious-first-silence")
        second = window_silence(key, "fictitious-second-silence")
        client = Mock(spec=grafana.Client)
        if operation == "read":
            client.get_silences.side_effect = failure
        else:
            client.get_silences.return_value = (first, second)
            client.expire_silence.side_effect = (failure, None)
        client.create_silence.return_value = "fictitious-new-silence"
        code, out, err = record_window(host, silence=(self.ORDINARY,), client_factory=Mock(return_value=client))
        self.assertEqual((code, err), (1, ""))
        _, current = host.events
        self.assertIn(f"Maintenance window {current['key']} is ahead", invoke(host, "show")[1])
        self.assertEqual(host.locks, {})
        _, record, rejected, *after = out.splitlines()
        self.assertIn(f"record: ok — event {current['key']}", record)
        cause = failure.problem if isinstance(failure, grafana.GrafanaError) else "The request to Grafana failed."
        self.assert_expire_failure(rejected, key, cause)
        fix = rejected.split("Fix: ")[1]
        if isinstance(failure, grafana.SignInRefused):
            self.assertIn(report.command("secrets rotate grafana_admin_password"), fix)
            self.assertEqual(fix, grafana.administrator_rotation_route())
        else:
            assert_logs_fix(self, fix, ("grafana",), stack.stack_for_root(RENDERED))

        client.get_silences.assert_called_once_with()
        if operation == "read":
            client.expire_silence.assert_not_called()
            self.assertEqual(len(after), 1)
        else:
            self.assertIn(first.id, rejected)
            self.assertEqual(client.expire_silence.call_args_list, [call(first.id), call(second.id)])
            self.assertEqual(len(after), 2)
            self.assertIn(f"expire: ok — expired silence {second.id} for window {key}", after[0])
        client.create_silence.assert_called_once()
        self.assertTrue(after[-1].startswith(f"silence: ok — {self.ORDINARY}"))
        self.assertNotIn(self.PRIVATE, out + err)
        self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def test_move_reports_expiry_access_failure_before_creation_failures_and_sends_nothing(self) -> None:
        secret = str(secrets.secret_path("grafana_admin_password"))
        for installed in (True, False):
            with self.subTest(installed=installed), command_form(installed):
                host = self.silence_host()
                self.assertEqual(record_window(host)[0], 0)
                del host.files[secret]
                factory = Mock()
                code, out, err = record_window(host, silence=(self.ORDINARY, self.NIGHTLY), client_factory=factory)
                self.assertEqual((code, err), (1, ""))
                factory.assert_not_called()
                previous, current = host.events
                _, record, expiry, first, second = out.splitlines()
                self.assertIn(f"record: ok — event {current['key']}", record)
                self.assertIn(f"Maintenance window {current['key']} is ahead", invoke(host, "show")[1])
                cause = f"Secret file is missing: {secret}."
                self.assert_expire_failure(expiry, str(previous["key"]), cause)
                for row, title in ((first, self.ORDINARY), (second, self.NIGHTLY)):
                    self.assertTrue(row.startswith(f"silence: refuse — window {current['key']} stands without a silence for {title}."))
                    self.assertIn(cause, row)
                for row in (expiry, first, second):
                    self.assertIn(f"Fix: Rewrite {secret} in place", row)
                    self.assertIn(report.command("apply"), row)
                self.assertNotIn(GRAFANA_PASSWORD, out + err)

    def test_repeating_a_partial_set_expires_the_first_silence_and_creates_the_full_set(self) -> None:
        host = self.silence_host()
        held: dict[str, grafana.Silence] = {}
        client = Mock(spec=grafana.Client)
        factory = Mock(return_value=client)

        def create(title: str, start: datetime, end: datetime, comment: str, _creator: str) -> str:
            if title == self.NIGHTLY and len(host.events) == 1:
                raise grafana.GrafanaError("Grafana silence creation returned HTTP 400.", status=400)
            silence_id = f"fictitious-silence-{client.create_silence.call_count}"
            held[silence_id] = grafana.Silence(silence_id, "active", comment, title, start.isoformat(), end.isoformat())
            return silence_id

        def expire(silence_id: str) -> None:
            held[silence_id] = replace(held[silence_id], state="expired")

        client.create_silence.side_effect = create
        client.get_silences.side_effect = lambda: tuple(held.values())
        client.expire_silence.side_effect = expire
        titles = self.ORDINARY, self.NIGHTLY
        code, out, err = record_window(host, silence=titles, client_factory=factory)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("silence: refuse", out)
        self.assertNotIn(GRAFANA_PASSWORD, out + err)
        [old_silence] = held.values()
        key = str(host.events[0]["key"])
        self.assertIn(key, old_silence.comment)
        client.get_silences.assert_not_called()

        code, out, err = record_window(host, silence=titles, client_factory=factory)
        self.assertEqual((code, err), (0, ""))
        _, current = host.events
        self.assertNotEqual(current["key"], key)
        client.get_silences.assert_called_once_with()
        client.expire_silence.assert_called_once_with(old_silence.id)
        self.assertEqual(held[old_silence.id].state, "expired")
        active = [silence for silence in held.values() if silence.state == "active"]
        self.assertEqual([silence.alertname for silence in active], list(titles))
        self.assertTrue(all(str(current["key"]) in silence.comment for silence in active))
        _, record, expiry, *created = out.splitlines()
        self.assertIn(f"moved {key}", record)
        self.assertEqual(expiry, f"expire: ok — expired silence {old_silence.id} for window {key}")
        self.assertEqual(len(created), len(active))
        for row, silence in zip(created, active, strict=True):
            self.assertTrue(row.startswith(f"silence: ok — {silence.alertname}"))
            self.assertIn(silence.id, row)
        self.assertEqual(factory.call_count, 2)
        self.assertNotIn(GRAFANA_PASSWORD, out + err)


class WithdrawAndShow(unittest.TestCase):
    def test_withdraw_appends_and_read_back_confirms_its_own_event(self) -> None:
        host = FakeHost(grafana_available=True)
        self.assertEqual(record_window(host)[0], 0)
        key = str(host.events[0]["key"])
        silence = window_silence(key, "fictitious-withdrawn-silence", state="pending")
        client = Mock(spec=grafana.Client)
        client.get_silences.return_value = (silence,)
        factory = Mock(return_value=client)
        code, out, err = invoke(host, "withdraw", client_factory=factory)
        self.assertEqual((code, err), (0, ""))
        previous, event = host.events
        self.assertNotEqual(event["key"], previous["key"])
        self.assertEqual((event["act"], event["actor"], event["starts_at"], event["ends_at"]), ("withdraw", ACTOR, None, None))
        first, second, expiry = out.splitlines()
        self.assertTrue(first.startswith("window: ok"))
        self.assertIn(f"record: ok — event {event['key']} withdrew {previous['key']}", second)
        self.assertEqual(expiry, f"expire: ok — expired silence {silence.id} for window {key}")
        self.assertEqual(client.method_calls, [call.get_silences(), call.expire_silence(silence.id)])
        factory.assert_called_once_with(credential=(GRAFANA_ADMIN_USER, GRAFANA_PASSWORD))
        self.assertNotIn(GRAFANA_PASSWORD, out + err)
        self.assertEqual(host.operations[-3:], [("newest", True), ("append", True), ("landed", True)])
        self.assertEqual(host.locks, {})
        self.assertEqual(invoke(host, "show"), (0, "No maintenance window is recorded.\n", ""))

    def test_withdraw_without_a_standing_window_refuses_and_releases(self) -> None:
        for installed, command in ((True, "gideon window set"), (False, "sudo python3 -m gideon window set")):
            with self.subTest(installed=installed), patch.object(report, "_installed_form", installed):
                host = FakeHost()
                code, out, err = invoke(host, "withdraw")
                self.assertEqual((code, err), (1, ""))
                self.assertIn("window: refuse — no maintenance window stands.", out)
                self.assertIn(f"Fix: Run {command}", out)
                self.assertEqual(host.operations, [("newest", True)])
                self.assertEqual(host.events, [])
                self.assertEqual(host.locks, {})
                self.assertEqual(host.release_count, 1)

    def test_show_and_note_cover_ahead_under_way_and_no_window(self) -> None:
        host = FakeHost()
        self.assertEqual(invoke(host, "show"), (0, "No maintenance window is recorded.\n", ""))
        self.assertEqual(record_window(host)[0], 0)
        event = host.events[0]
        start = datetime.fromisoformat(str(event["starts_at"]))
        end = datetime.fromisoformat(str(event["ends_at"]))
        span = "from Monday, January 13 at 12:00 PM until Monday, January 13 at 1:00 PM"
        host.operations.clear()
        for now, phase in ((NOW, "ahead"), (start, "under way")):
            with self.subTest(now=now):
                self.assertEqual(invoke(host, "show", now=now), (
                    0, f"Maintenance window {event['key']} is {phase} {span}, "
                    f"recorded by {ACTOR} on Friday, January 10 at 12:00 PM.\n", "",
                ))
                self.assertEqual(invoke(host, "show", "--note", now=now), (
                    0, f"The next maintenance window is {span}.\n", "",
                ))
        self.assertEqual(invoke(host, "show", now=end), (0, "No maintenance window is recorded.\n", ""))
        self.assertEqual(invoke(host, "show", "--note", now=end), (0, "No maintenance window is announced.\n", ""))
        self.assertEqual(host.operations, [("newest", False)] * 6)


class RefusalsAndLock(unittest.TestCase):
    def test_root_refusal_precedes_lock_and_read(self) -> None:
        for subcommand, flags in (("set", ("--start", START, "--end", END)), ("withdraw", ()), ("show", ("--note",))):
            with self.subTest(subcommand=subcommand):
                host = FakeHost()
                host.euid = 1000
                code, out, err = invoke(host, subcommand, *flags)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("root is required", err)
                self.assertIn(f"Fix: Run {report.command(f'window {subcommand}', sudo=False)}", err)
                self.assertEqual((host.mkdir_calls, host.operations), ([], []))

    def test_a_held_lock_names_its_holder_and_prevents_both_writes(self) -> None:
        holder = backuplock.Record("gideon window set", os.getpid() + 1, NOW - timedelta(minutes=1))
        host = FakeHost()
        host.locks[LOCK] = holder.to_json()
        for code, out, err in (record_window(host), invoke(host, "withdraw")):
            self.assertEqual((code, out), (1, ""))
            self.assertIn(f"held by {holder.command} since {holder.started.isoformat()} (pid {holder.pid})", err)
            self.assertIn("Fix: Wait", err)
        self.assertEqual((host.events, host.operations, host.release_count), ([], [], 0))
        self.assertEqual(host.locks, {LOCK: holder.to_json()})

    def test_overlapping_withdrawals_append_exactly_one_event(self) -> None:
        host = FakeHost(grafana_available=True)
        self.assertEqual(record_window(host)[0], 0)
        first_pid = os.getpid()
        other: list[tuple[int, str, str]] = []
        client = Mock(spec=grafana.Client)
        client.get_silences.return_value = ()
        factory = Mock(return_value=client)

        def overlap() -> None:
            host.before_newest = None
            with patch("gideon.host.backuplock.os.getpid", return_value=first_pid + 1):
                other.append(invoke(host, "withdraw", client_factory=factory))

        host.before_newest = overlap
        code, out, err = invoke(host, "withdraw", client_factory=factory)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"expire: ok — no active or pending silence carried window key {host.events[0]['key']}", out)
        factory.assert_called_once_with(credential=(GRAFANA_ADMIN_USER, GRAFANA_PASSWORD))
        self.assertEqual(client.method_calls, [call.get_silences()])
        self.assertNotIn(GRAFANA_PASSWORD, out + err)
        [(code, out, err)] = other
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"held by gideon window withdraw since {NOW.isoformat()} (pid {first_pid})", err)
        self.assertIn("Fix:", err)
        self.assertEqual([event["act"] for event in host.events], ["set", "withdraw"])
        self.assertEqual(host.locks, {})
        self.assertEqual(host.release_count, 2)

    def test_missing_read_failed_append_and_missing_read_back_release_the_lock(self) -> None:
        for failure, detail, event_count, command in (
            ("newest_error", "window: refuse — the maintenance window event table is missing", 0, "apply"),
            ("append_error", "record: refuse — maintenance window writer failed: exit 3", 0, None),
            ("hide_read_back", "could not be confirmed", 1, "window show"),
            ("read_back_error", "was written but could not be read back", 1, "window show"),
        ):
            with self.subTest(failure=failure), patch.object(report, "_installed_form", True):
                host = FakeHost()
                setattr(host, failure, True)
                code, out, err = record_window(host)
                self.assertEqual((code, err), (1, ""))
                self.assertIn(detail, out)
                self.assertIn("Fix:", out)
                if command is not None:
                    self.assertIn(report.command(command), out)
                self.assertNotIn("fictitious diagnostic", out)
                self.assertNotIn("record: ok", out)
                self.assertEqual(len(host.events), event_count)
                self.assertEqual(host.locks, {})
                self.assertEqual(host.release_count, 1)

    def test_an_unconfirmed_edit_names_the_replaced_windows_silences_for_hand_expiry(self) -> None:
        for subcommand in ("set", "withdraw"):
            for failure in ("hide_read_back", "read_back_error"):
                with self.subTest(subcommand=subcommand, failure=failure):
                    host = FakeHost()
                    self.assertEqual(record_window(host)[0], 0)
                    first_key = host.events[0]["key"]
                    setattr(host, failure, True)
                    factory = Mock()
                    if subcommand == "set":
                        code, out, err = record_window(host, client_factory=factory)
                    else:
                        code, out, err = invoke(host, "withdraw", client_factory=factory)
                    self.assertEqual((code, err), (1, ""))
                    factory.assert_not_called()
                    fix = out.splitlines()[-1].split("Fix: ")[1]
                    self.assertIn(report.command("window show"), fix)
                    self.assertIn(
                        "If the edit landed, expire by hand on the Grafana silences page each active or pending "
                        f"silence whose comment carries window {first_key}.",
                        fix,
                    )

        host = FakeHost()
        host.read_back_error = True
        code, out, _ = record_window(host)
        self.assertEqual(code, 1)
        self.assertNotIn("silences page", out)

    def test_show_note_read_failure_produces_no_sentence_or_lock(self) -> None:
        host = FakeHost()
        host.newest_error = True
        code, out, err = invoke(host, "show", "--note")
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"Fix: Run {report.command('apply')}", err)
        self.assertEqual(host.operations, [("newest", False)])
