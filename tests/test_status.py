"""The box status report and its recorded page count."""

import argparse
import ast
import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any, NoReturn, cast
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from forms_harness import assert_logs_fix, command_form
from test_grafana import canned_grafana_connection
from test_improvement_feedback import FakeClient, _rated_item, _response
from test_improvement_shape import KEPT_SITE_TEXT, shape_reply_line
from test_improvement_upstream import watch_state_row

import gideon
from gideon import cli
from gideon.evaluation import panel_record
from gideon.evaluation.command import git_argv
from gideon.host import (
    backupset,
    grafana,
    nogpu,
    owui,
    report,
    retention,
    secrets,
    site,
    stack,
)
from gideon.host.checks.capacity import DATA_DF_ARGV
from gideon.host.owuifeedbackshapes import page_path
from gideon.host.render import systemd, worker
from gideon.host.render.ci import CI_ROOT
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.render.worker import METRICS_ROLE
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike, RealHost
from gideon.improvement import (
    keptfeedback,
    omissionruns,
    owuifeedback,
    proposals,
    supportruns,
    triggers,
)
from gideon.improvement.feedback import SectionRatings
from gideon.improvement.sections import (
    FEEDBACK_WINDOW_DAYS,
    Context,
    Row,
    Scope,
    Section,
    SectionReport,
    demand,
    read_fix,
    review,
    shape,
    upstream,
)
from gideon.improvement.sections.feedback import FEEDBACK_SECTION
from gideon.improvement.sections.guardrail import GUARDRAIL_SECTION
from gideon.status import attention, command, glance, record

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_LINE = (
    "could not check — trigger registry could not be loaded Fix: " + triggers.REGISTRY_FIX
)
SITE_PATH = Path("/tmp/gideon-status/site.yaml")
BAD_SITE_PATH = Path("/tmp/gideon-status/invalid-site.yaml")
RENDERED = Path("/tmp/gideon-status/rendered")
CHECKOUT = Path("/tmp/gideon-status/checkout")
TRIGGERS_PATH = CHECKOUT / "config/triggers.yaml"
STAGING = Path("/tmp/gideon-status/staging")
NOW = datetime(2099, 1, 3, 12, tzinfo=UTC)
DEMAND_SQL = demand.statement(NOW.timestamp())
KEPT_FEEDBACK_SQL = keptfeedback.statement(NOW.timestamp(), retention.RETENTION_DAYS["1y"])
SHAPE_SQL = shape.statement({"fictional-message"})
OMISSION_SQL = omissionruns.statement(NOW.timestamp())
SUPPORT_SQL = supportruns.statement(NOW.timestamp())
CANDIDATES_PATH = Path("/tmp/gideon-status/candidates.txt")
CERTIFICATE = "-----BEGIN CERTIFICATE-----\nFICTITIOUS\n-----END CERTIFICATE-----\n"
SITE_TEXT = (ROOT / "config/site.example.yaml").read_text(encoding="utf-8")
_SITE_CONFIG = site.load_site_text(SITE_TEXT).config
assert _SITE_CONFIG is not None
OFFICE_TIMEZONE = _SITE_CONFIG.office.timezone
TRIGGERS_TEXT = (ROOT / "config/triggers.yaml").read_text(encoding="utf-8")
COMPOSE_TEXT = "services:\n  grafana: {}\n  postgres: {}\n"
SIBLING_COMPOSE_TEXT = "services:\n  sibling-a: {}\n  sibling-b: {}\n  sibling-c: {}\n"
SET_LABEL = "20990103T090000Z"
WINDOW_KEY = "11111111-2222-4333-8444-666666666666"
WINDOW_ACTOR = "fictitious-window-operator"


def _manifest(finished: datetime) -> str:
    started = finished - timedelta(minutes=1)
    document = {
        "archive_through": finished.isoformat(),
        "checkout": "/fictitious/checkout",
        "commit": "fictitious-commit",
        "finished": finished.isoformat(),
        "hard_links": {"linked": 0, "sampled": 0},
        "hostname": "gideon.example.org",
        "inventory": {},
        "kind": "nightly",
        "label": SET_LABEL,
        "pgbackrest_label": "fictitious-backup-label",
        "pgbackrest_type": "full",
        "previous_label": None,
        "recipient": "age1fictitiousrecipient",
        "recipients": ["age1fictitiousrecipient"],
        "release": "v1000.0.0",
        "row_counts": {},
        "secrets_fingerprint": "f" * 64,
        "started": started.isoformat(),
        "tarball_sha256": "b" * 64,
        "version": 1,
    }
    return json.dumps(document)


def _newest_run(**overrides: object) -> str:
    row: dict[str, object] = {
        "run_id": "11111111-2222-4333-8444-555555555555",
        "slice": "fixture-slice",
        "kind": "smoke",
        "stack": "ci",
        "verdict": "pass",
        "partial": False,
        "finished_at": (NOW - timedelta(hours=3)).isoformat(),
    }
    row.update(overrides)
    return json.dumps(row)


def _window_event(starts_at: datetime | None = None, ends_at: datetime | None = None) -> str:
    return json.dumps({
        "id": 1,
        "key": WINDOW_KEY,
        "at": (NOW - timedelta(days=1)).isoformat(),
        "act": "withdraw" if starts_at is None else "set",
        "starts_at": None if starts_at is None else starts_at.astimezone(UTC).isoformat(),
        "ends_at": None if ends_at is None else ends_at.astimezone(UTC).isoformat(),
        "actor": WINDOW_ACTOR,
    })


def _matter_row(
    kb_id: str = "fictitious-kb", *, total: int = 1,
    since: datetime = NOW - timedelta(days=12, hours=3),
    expiry: datetime = NOW + timedelta(days=40, hours=-10), held: bool = False,
) -> str:
    return f"{total}|{kb_id}|{since.isoformat()}|{expiry.isoformat()}|{int(held)}\n"


def _developer_lines(stdout: str) -> tuple[str, ...]:
    block = stdout.split("developer\n", 1)[1].split("\nstatus:", 1)[0]
    return tuple(block.splitlines())


def _alert(
    title: str,
    started_at: str,
    *,
    alert_class: str = "page",
    heartbeat: bool = False,
    nudge: str | None = None,
    state: str = "active",
    summary: str = "Fictitious summary",
    runbook: str = "docs/runbooks/observability.md#example",
    silenced: bool = False,
) -> grafana.Alert:
    labels = {"alertname": title, "class": "dashboard" if heartbeat else alert_class}
    if heartbeat:
        labels["heartbeat"] = "true"
    if nudge is not None:
        labels["nudge"] = nudge
    return grafana.Alert(
        labels=labels,
        annotations={"summary": summary, "runbook": runbook},
        starts_at=started_at,
        state=state,
        silenced=silenced,
    )


class ReadOnlyHost:
    """Dict-backed Host that answers status reads and refuses every write."""

    def __init__(
        self,
        *,
        euid: int = 0,
        files: Mapping[str, str] | None = None,
        directories: Sequence[str] = (),
        compose_rc: int = 0,
        compose_stdout: str | None = None,
        sibling_compose_rc: int = 0,
        sibling_compose_stdout: str | None = None,
        psql_rc: int = 0,
        psql_stdout: str = "",
        room_stdout: str = "t|12345|4321|3456|47\n",
        window_reply: tuple[int, str, str] | OSError = (0, "", ""),
        matters_reply: tuple[int, str, str] | OSError = (0, "", ""),
        eval_run_rc: int = 0,
        eval_run_stdout: str = "null",
        guardrail_rc: int = 0,
        guardrail_stdout: str = "",
        kept_feedback_stdout: str = "",
        shape_rc: int = 0,
        shape_stdout: str = "",
        upstream_stdout: str = "",
        demand_rc: int = 0,
        demand_stdout: str = "",
        df_rc: int = 0,
        df_stdout: str = "Size Avail\n2000000000 500000000\n",
        handshake_rc: int = 0,
        handshake_stdout: str | None = None,
        x509_rc: int = 0,
        x509_stdout: str = "notAfter=Jan 13 12:00:00 2099 GMT\n",
        set_names: Sequence[str] = (SET_LABEL,),
    ) -> None:
        self.euid = euid
        self.files = dict(files or {})
        self.directories = set(directories)
        self.set_names = tuple(set_names)
        self.compose_rc = compose_rc
        self.compose_stdout = compose_stdout or json.dumps(
            [
                {"Service": "grafana", "State": "running"},
                {"Service": "postgres", "State": "exited"},
            ]
        )
        self.sibling_compose_rc = sibling_compose_rc
        self.sibling_compose_stdout = (
            sibling_compose_stdout
            if sibling_compose_stdout is not None
            else json.dumps(
                [
                    {"Service": name, "State": "running"}
                    for name in ("sibling-a", "sibling-b", "sibling-c")
                ]
            )
        )
        self.psql_rc = psql_rc
        self.psql_stdout = psql_stdout
        self.room_stdout = room_stdout
        self.window_reply = window_reply
        self.matters_reply = matters_reply
        self.eval_run_rc = eval_run_rc
        self.eval_run_stdout = eval_run_stdout
        self.guardrail_rc = guardrail_rc
        self.guardrail_stdout = guardrail_stdout
        self.kept_feedback_stdout = kept_feedback_stdout
        self.shape_rc = shape_rc
        self.shape_stdout = shape_stdout
        self.upstream_stdout = upstream_stdout
        self.demand_rc = demand_rc
        self.demand_stdout = demand_stdout
        self.df_rc = df_rc
        self.df_stdout = df_stdout
        self.handshake_rc = handshake_rc
        self.handshake_stdout = (
            handshake_stdout
            if handshake_stdout is not None
            else f"CONNECTED\n{CERTIFICATE}---\n"
        )
        self.x509_rc = x509_rc
        self.x509_stdout = x509_stdout
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.byte_reads: list[str] = []
        self.write_attempted = False
        for path in (*self.files, *self.directories):
            self.directories.update(parent.as_posix() for parent in Path(path).parents)

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout, passthrough
        command_argv = tuple(argv)
        self.calls.append((command_argv, input))
        if command_argv == tuple(git_argv(CHECKOUT, *omissionruns.TAG_ARGS)):
            return self._completed(command_argv, 0)
        if command_argv[:2] == ("docker", "compose"):
            if "psql" in command_argv:
                if input is not None and "maintenance_window_events" in input:
                    if isinstance(self.window_reply, OSError):
                        raise self.window_reply
                    return self._completed(command_argv, *self.window_reply)
                if input is not None and "public.unowned_matters" in input:
                    if isinstance(self.matters_reply, OSError):
                        raise self.matters_reply
                    return self._completed(command_argv, *self.matters_reply)
                if input in (OMISSION_SQL, SUPPORT_SQL):
                    return self._completed(command_argv, self.psql_rc, "")
                if input is not None and "FROM eval_runs" in input:
                    return self._completed(
                        command_argv, self.eval_run_rc, self.eval_run_stdout
                    )
                if input in (panel_record.SITTINGS_SQL, review.REVIEW_STATEMENT):
                    return self._completed(command_argv, self.psql_rc, "")
                if input is not None and "FROM guardrail_trips" in input:
                    return self._completed(
                        command_argv, self.guardrail_rc, self.guardrail_stdout
                    )
                if input == KEPT_FEEDBACK_SQL:
                    return self._completed(command_argv, self.psql_rc, self.kept_feedback_stdout)
                if input == SHAPE_SQL:
                    return self._completed(command_argv, self.shape_rc, self.shape_stdout)
                if input is not None and "FROM public.turn_log" in input:
                    return self._completed(command_argv, self.psql_rc, "")
                if input == upstream.STATEMENT:
                    return self._completed(command_argv, self.psql_rc, self.upstream_stdout)
                if input == DEMAND_SQL:
                    return self._completed(command_argv, self.demand_rc, self.demand_stdout)
                if input is not None and "FROM public.search_room" in input:
                    return self._completed(command_argv, self.psql_rc, self.room_stdout)
                return self._completed(command_argv, self.psql_rc, self.psql_stdout)
            if "ps" in command_argv:
                project = command_argv[command_argv.index("--project-directory") + 1]
                if project == os.fspath(RENDERED):
                    return self._completed(command_argv, self.compose_rc, self.compose_stdout)
                if project == os.fspath(CI_ROOT):
                    return self._completed(
                        command_argv, self.sibling_compose_rc, self.sibling_compose_stdout
                    )
                raise AssertionError(f"unexpected Compose project: {project}")
            raise AssertionError(f"unexpected Compose command: {command_argv}")
        if command_argv == DATA_DF_ARGV:
            return self._completed(command_argv, self.df_rc, self.df_stdout)
        if command_argv[:2] == ("openssl", "s_client"):
            return self._completed(
                command_argv,
                self.handshake_rc,
                self.handshake_stdout,
                "fictitious handshake failure" if self.handshake_rc else "",
            )
        if command_argv[:2] == ("openssl", "x509") and "-enddate" in command_argv:
            return self._completed(command_argv, self.x509_rc, self.x509_stdout)
        raise AssertionError(f"unexpected host command: {command_argv}")

    @staticmethod
    def _completed(
        argv: tuple[str, ...], rc: int, stdout: str = "", stderr: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(argv), rc, stdout, stderr)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del path, text, encoding, mode
        self._refuse_write()

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path).rstrip("/")
        if key == os.fspath(STAGING / "sets"):
            return list(self.set_names)
        if key not in self.directories:
            raise FileNotFoundError(key)
        prefix = f"{key}/"
        children = {
            child[len(prefix) :].split("/", 1)[0]
            for child in (*self.files, *self.directories)
            if child.startswith(prefix) and child != key
        }
        return sorted(children)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del path, missing_ok
        self._refuse_write()

    def read_bytes(self, path: PathLike) -> bytes:
        key = os.fspath(path)
        self.byte_reads.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key].encode("utf-8")

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key not in self.directories:
            raise FileNotFoundError(key)
        return os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 2, 0, 0, 0, 0, 0, 0))

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.files:
            return os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        return self.stat(path)

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode
        self._refuse_write()

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del path, uid, gid
        self._refuse_write()

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del path, mode, parents, exist_ok
        self._refuse_write()

    def geteuid(self) -> int:
        return self.euid

    def take_lock(self, path: PathLike, record: str) -> str | None:
        del path, record
        return self._refuse_write()

    def release_lock(self, path: PathLike) -> None:
        del path
        self._refuse_write()

    def _refuse_write(self) -> NoReturn:
        self.write_attempted = True
        raise AssertionError("status attempted a write")


def _host(
    *,
    psql_stdout: str | None = None,
    set_names: Sequence[str] = (SET_LABEL,),
    build_box: bool = False,
    **overrides: Any,
) -> ReadOnlyHost:
    files = {
        os.fspath(SITE_PATH): SITE_TEXT,
        os.fspath(TRIGGERS_PATH): TRIGGERS_TEXT,
        os.fspath(RENDERED / "compose.yaml"): COMPOSE_TEXT,
        os.fspath(secrets.secret_path("grafana_admin_password")): "fictitious-grafana-secret\n",
    }
    if build_box:
        files[os.fspath(nogpu.BUILD_BOX_PATH)] = "fictitious build-box marker\n"
        files[os.fspath(Path(CI_ROOT) / "compose.yaml")] = SIBLING_COMPOSE_TEXT
    directories = [os.fspath(STAGING / "sets")]
    if set_names:
        directories.append(os.fspath(STAGING / "sets" / SET_LABEL))
        files[os.fspath(STAGING / "sets" / SET_LABEL / backupset.MANIFEST_NAME)] = _manifest(
            NOW - timedelta(hours=3)
        )
    if psql_stdout is None:
        psql_stdout = (
            f"backup_push|{(NOW - timedelta(hours=1)).isoformat()}|recorded-set\n"
            f"backup_drill|{(NOW - timedelta(hours=2)).isoformat()}|passed\n"
        )
    return ReadOnlyHost(
        files=files,
        directories=directories,
        psql_stdout=psql_stdout,
        set_names=set_names,
        **overrides,
    )


class FakeGrafana:
    def __init__(self, alerts: Sequence[grafana.Alert] = (), error: Exception | None = None) -> None:
        self.alerts = tuple(alerts)
        self.error = error
        self.reads = 0

    def get_alerts(self) -> tuple[grafana.Alert, ...]:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return self.alerts


class FakeSection:
    def __init__(
        self,
        name: str,
        scope: Scope,
        result: SectionReport | Problem,
    ) -> None:
        self.name = name
        self.scope: Scope = scope
        self.result = result
        self.calls = 0

    def render(self, context: Context) -> SectionReport | Problem:
        del context
        self.calls += 1
        return self.result


class FeedbackContextSection:
    name: str = "feedback-context"
    scope: Scope = "office"

    def __init__(self) -> None:
        self.reading: SectionRatings | Problem | None = None
        self.clock: float | None = None

    def render(self, context: Context) -> SectionReport | Problem:
        self.reading = context.feedback()
        self.clock = context.now()
        if isinstance(self.reading, Problem):
            return self.reading
        return SectionReport("read complete", ())


class Status(unittest.TestCase):
    def setUp(self) -> None:
        self.hosts: list[ReadOnlyHost] = []

    def tearDown(self) -> None:
        for host in self.hosts:
            self.assertFalse(host.write_attempted)

    def make_host(self, **overrides: Any) -> ReadOnlyHost:
        host = _host(**overrides)
        self.hosts.append(host)
        return host

    def run_status(
        self,
        host: ReadOnlyHost,
        fake: FakeGrafana | None = None,
        *flags: str,
        client_factory: Callable[..., grafana.Client] | None = None,
        factory_error: Exception | None = None,
        sections: Sequence[Section] | None = (),
        owui_factory: Any = None,
        site_path: PathLike = SITE_PATH,
        triggers_path: PathLike = TRIGGERS_PATH,
        now: datetime = NOW,
    ) -> tuple[int, str, str, list[object]]:
        out, err = io.StringIO(), io.StringIO()
        factory_calls: list[object] = []

        def make_client(**kwargs: object) -> grafana.Client:
            factory_calls.append(kwargs.get("credential"))
            if factory_error is not None:
                raise factory_error
            if client_factory is not None:
                return client_factory(**kwargs)
            return cast(grafana.Client, fake or FakeGrafana())

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = command.run_status(
                cli.build_parser().parse_args(["status", *flags]),
                host=host,
                site_path=site_path,
                candidates_path=CANDIDATES_PATH,
                rendered_dir=RENDERED,
                staging=STAGING,
                checkout_root=CHECKOUT,
                triggers_path=triggers_path,
                client_factory=make_client,
                owui_client_factory=owui_factory,
                sections=sections,
                now=now,
            )
        return code, out.getvalue(), err.getvalue(), factory_calls

    def assert_record(
        self, host: ReadOnlyHost, expected: int, fake: FakeGrafana | None = None, **kwargs: Any,
    ) -> str:
        with (
            patch.object(host, "mkdir") as mkdir, patch.object(host, "chmod") as chmod,
            patch.object(host, "write_text") as write,
        ):
            code, stdout, stderr, _ = self.run_status(host, fake, "--record", **kwargs)
        self.assertEqual((code, stdout), (2 if expected == record.UNREADABLE else 0, ""))
        if code:
            self.assertIn("could not check", stderr)
            self.assertIn(" Fix: ", stderr)
        else:
            self.assertEqual(stderr, "")
        self.assertEqual(host.calls, [])
        mkdir.assert_called_once_with(record.DIRECTORY, mode=0o755, exist_ok=True)
        chmod.assert_called_once_with(record.DIRECTORY, 0o755)
        write.assert_called_once()
        text = write.call_args.args[1]
        write.assert_called_with(record.DIRECTORY / record.FILE_NAME, text, mode=0o644)
        samples = [line for line in text.splitlines() if not line.startswith("#")]
        self.assertEqual(samples, [f"{record.PAGES} {expected}", f"{record.READ_TIME} {int(NOW.timestamp())}"])
        for name in (record.PAGES, record.READ_TIME):
            self.assertIn(f"# HELP {name} ", text)
            self.assertIn(f"# TYPE {name} gauge\n", text)
        self.assertNotIn("Fictitious", text)
        return stderr

    def test_record_counts_the_same_pages_as_plain_status(self) -> None:
        alerts = (
            _alert("FictitiousActive", NOW.isoformat()),
            _alert("FictitiousMuted", NOW.isoformat(), state="suppressed", silenced=True),
            _alert("FictitiousDashboard", NOW.isoformat(), alert_class="dashboard"),
        )
        fake = FakeGrafana(alerts)
        count = attention.firing_count(attention.pages(alerts))
        self.assert_record(self.make_host(), count, fake)
        self.assertEqual(fake.reads, 1)
        code, stdout, stderr, _ = self.run_status(self.make_host(), fake)
        self.assertEqual((code, stderr), (1, ""))
        self.assertTrue(stdout.rstrip().endswith(f"status: {count} need attention"))
        self.assertEqual(fake.reads, 2)

    def test_malformed_page_prevents_plain_and_recorded_all_clear(self) -> None:
        factory = partial(grafana.Client, "http://127.0.0.1/grafana")
        body = [{"labels": {"class": "page"}, "annotations": {}, "status": {}}]
        with patch.object(grafana.Client, "_connection", return_value=canned_grafana_connection(200, body)):
            code, stdout, stderr, _ = self.run_status(self.make_host(), client_factory=factory)
            self.assertEqual((code, stderr), (2, ""))
            self.assertIn("invalid alert list", stdout)
            self.assertTrue(stdout.rstrip().endswith("status: could not check"))
        with patch.object(grafana.Client, "_connection", return_value=canned_grafana_connection(200, body)):
            self.assertIn("invalid alert list", self.assert_record(self.make_host(), -1, client_factory=factory))

    def test_record_distinguishes_empty_from_unreadable(self) -> None:
        factory = partial(grafana.Client, "http://127.0.0.1/grafana")
        for status, body, expected in ((200, [], 0), (200, {}, -1), (403, {}, -1)):
            with (
                self.subTest(status=status, body=body),
                patch.object(grafana.Client, "_connection", return_value=canned_grafana_connection(status, body)),
            ):
                error = self.assert_record(self.make_host(), expected, client_factory=factory)
                if status == 403:
                    self.assertIn(grafana.administrator_rotation_route(), error)
        for failure in (ConnectionRefusedError(), ValueError("private")):
            with self.subTest(failure=failure):
                error = self.assert_record(self.make_host(), -1, FakeGrafana(error=failure))
                self.assertNotIn("private", error)
        key = os.fspath(secrets.secret_path("grafana_admin_password"))
        for secret in (None, ""):
            with self.subTest(secret=secret):
                host = self.make_host()
                if secret is None:
                    del host.files[key]
                else:
                    host.files[key] = secret
                self.assertIn(key, self.assert_record(host, -1))
        invalid = self.make_host()
        invalid.files[os.fspath(SITE_PATH)] = "hostname: Fictitious-Value\n"
        error = self.assert_record(invalid, -1)
        self.assertIn("site file could not be loaded.", error)
        self.assertIn(f"Run {report.command('status')} to read its errors.", error)
        self.assertNotIn("Fictitious-Value", error)
        self.assertNotIn("hostname", error)

    def test_record_requires_root_before_any_read_or_write(self) -> None:
        code, stdout, stderr, calls = self.run_status(self.make_host(euid=1000), None, "--record")
        self.assertEqual((code, stdout, calls), (2, "", []))
        self.assertIn("status --record as root", stderr)

    def test_failed_replace_preserves_the_last_whole_file(self) -> None:
        host = self.make_host()
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(record, "DIRECTORY", Path(root) / "collector"),
            patch.object(host, "mkdir", RealHost().mkdir),
            patch.object(host, "chmod", RealHost().chmod),
            patch.object(host, "write_text", RealHost().write_text),
        ):
            target = record.DIRECTORY / record.FILE_NAME
            previous_mask = os.umask(0o077)
            try:
                self.assertEqual(self.run_status(host, None, "--record")[:3], (0, "", ""))
            finally:
                os.umask(previous_mask)
            self.assertEqual(stat.S_IMODE(record.DIRECTORY.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
            previous = target.read_text()
            with patch("os.replace", side_effect=OSError("private")):
                code, stdout, stderr, _ = self.run_status(host, FakeGrafana(error=OSError()), "--record")
            self.assertEqual((code, stdout), (1, ""))
            self.assertIn("Fix: ", stderr)
            self.assertNotIn("private", stderr)
            self.assertEqual(target.read_text(), previous)
            self.assertEqual(list(record.DIRECTORY.iterdir()), [target])

    def test_freshness_exceeds_two_every_minute_runs(self) -> None:
        self.assertEqual(systemd.ATTENTION_COUNT_CALENDAR.split()[1], "*:*:00")
        self.assertGreater(record.FRESHNESS_SECONDS, 2 * timedelta(minutes=1).total_seconds())

    def test_firing_alert_prints_three_blocks_and_exits_one(self) -> None:
        host = self.make_host()
        fake = FakeGrafana((_alert("FictitiousPage", (NOW - timedelta(minutes=30)).isoformat()),))
        code, stdout, stderr, factory_calls = self.run_status(host, fake)

        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertEqual(
            factory_calls,
            [(GRAFANA_ADMIN_USER, "fictitious-grafana-secret")],
        )
        self.assertIn(
            "needs attention\nFictitiousPage: Fictitious summary"
            f" — {CHECKOUT / 'docs/runbooks/observability.md#example'} (firing 30m)\n",
            stdout,
        )
        self.assertIn("waiting on you\nnone\nat a glance", stdout)
        self.assertTrue(stdout.rstrip().endswith("status: 1 need attention"))
        self.assertEqual(fake.reads, 1)

    def test_page_line_names_the_runbook_for_its_reader(self) -> None:
        cases = (
            ("docs/runbooks/fictitious.md §4", f"{CHECKOUT}/docs/runbooks/fictitious.md §4"),
            ("/tmp/fictitious-runbook.md §4", "/tmp/fictitious-runbook.md §4"),
            ("https://example.invalid/runbook.md §4", "https://example.invalid/runbook.md §4"),
            ("", ""),
        )
        for runbook, expected in cases:
            with self.subTest(runbook=runbook):
                page = attention.Page(
                    title="Fictitious page",
                    summary="Fictitious summary",
                    runbook=runbook,
                    started_at=NOW - timedelta(minutes=30),
                    suppressed=False,
                )
                clause = f" — {expected}" if expected else ""
                self.assertEqual(
                    attention.page_line(page, NOW, CHECKOUT),
                    f"Fictitious page: Fictitious summary{clause} (firing 30m)",
                )

    def test_clear_alerts_exit_zero_and_glance_uses_each_reader(self) -> None:
        host = self.make_host()
        fake = FakeGrafana()
        code, stdout, stderr, _ = self.run_status(host, fake)

        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("needs attention\nnone\nwaiting on you\nnone", stdout)
        self.assertIn(
            f"at a glance\nversion: {gideon.__version__}\nmaintenance window: none\n",
            stdout,
        )
        self.assertIn("services: 1 of 2 up; not running: postgres", stdout)
        self.assertIn(f"backup set: {SET_LABEL}, 3h ago", stdout)
        self.assertIn("off-box push: recorded-set pushed 1h ago", stdout)
        self.assertIn("drill: passed, 2h ago", stdout)
        self.assertIn("TLS certificate: 10 days left, expires 2099-01-13", stdout)
        self.assertIn("/data: 0.5 GB free of 2.0 GB (25.0%)", stdout)
        self.assertTrue(stdout.rstrip().endswith("status: nothing needs attention"))
        self.assertEqual(fake.reads, 1)
        psql_calls = [(argv, sql) for argv, sql in host.calls if "psql" in argv]
        self.assertEqual(len(psql_calls), 4)
        [(matter_argv, query)] = [
            (argv, sql) for argv, sql in psql_calls if sql is not None and "public.unowned_matters" in sql
        ]
        self.assertEqual(matter_argv[matter_argv.index("-U") + 1], METRICS_ROLE)
        self.assertIn("count(*) OVER ()", query)
        self.assertIn(
            "CASE WHEN held_since IS NOT NULL THEN '1' ELSE '0' END FROM public.unowned_matters",
            " ".join(query.split()),
        )
        self.assertIn("ORDER BY expires_at, kb_id", query)
        self.assertIn(f"LIMIT {glance._MATTER_LIMIT}", query)
        self.assertNotRegex(query, r"\b(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|owner_user_id)\b")
        self.assertIn("unowned matters: none", stdout.splitlines())
        [(argv, sql)] = [
            (args, query) for args, query in psql_calls if query and "FROM public.search_room" in query
        ]
        self.assertEqual(argv[argv.index("-U") + 1], METRICS_ROLE)
        self.assertIn("public.room_left(r)", sql)
        self.assertIn("valid_until > statement_timestamp()", sql)
        self.assertIn("statement_timestamp() - r.read_at", sql)
        self.assertNotIn("ceiling_chunks", sql)
        window_reads = [
            (argv, sql) for argv, sql in psql_calls
            if sql is not None and "maintenance_window_events" in sql
        ]
        self.assertEqual(len(window_reads), 1)
        [(argv, sql)] = window_reads
        self.assertEqual(argv[argv.index("-U") + 1], METRICS_ROLE)
        self.assertRegex(
            sql, r"\ASELECT\b[^;]*\bFROM public\.maintenance_window_events\b[^;]*;\s*\Z"
        )
        self.assertNotRegex(sql, r"\b(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE)\b")
        self.assertFalse(host.write_attempted)

    def test_unowned_matters_none_is_clear_without_a_fix(self) -> None:
        fact = glance.unowned_matters_fact(self.make_host(), RENDERED, OFFICE_TIMEZONE, NOW)
        self.assertEqual(fact, glance.Fact("unowned matters", "none", ""))
        self.assertFalse(fact.failed)

    def test_unowned_matters_show_ages_and_office_delete_dates_with_reassignment_in_both_forms(self) -> None:
        expiry = datetime(2099, 3, 25, 2, tzinfo=UTC)
        rows = (
            _matter_row("sample-A", total=3, expiry=expiry)
            + _matter_row("sample_B", total=3, since=NOW - timedelta(hours=7), expiry=expiry, held=True)
            + _matter_row("sample-C", total=3, since=NOW - timedelta(minutes=18), expiry=expiry + timedelta(days=1))
        )
        detail = (
            "3 — sample-A unowned 12d 3h, delete date 2099-03-24; "
            "sample_B unowned 7h, held: would otherwise be deleted 2099-03-24; "
            "sample-C unowned 18m, delete date 2099-03-25"
        )
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                fix = f"Run {prefix} matters reassign <matter-id> <address>."
                host = self.make_host(matters_reply=(0, rows, ""))
                fact = glance.unowned_matters_fact(host, RENDERED, OFFICE_TIMEZONE, NOW)
                self.assertTrue(fact.failed)
                self.assertEqual(fact, glance.Fact("unowned matters", detail, fix))
                code, stdout, stderr, _ = self.run_status(host)
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(f"unowned matters: {detail} Fix: {fix}", stdout.splitlines())

    def test_unowned_matters_bound_lists_only_the_soonest_and_counts_the_rest(self) -> None:
        total = glance._MATTER_LIMIT + 2
        rows = "".join(
            _matter_row(f"invented-{index}", total=total, expiry=NOW + timedelta(days=index + 1))
            for index in range(glance._MATTER_LIMIT)
        )
        host = self.make_host(matters_reply=(0, rows, ""))
        fact = glance.unowned_matters_fact(host, RENDERED, OFFICE_TIMEZONE, NOW)
        self.assertTrue(fact.failed)
        self.assertTrue(fact.detail.startswith(f"{total} — "))
        self.assertEqual(fact.detail.count(" unowned "), glance._MATTER_LIMIT)
        self.assertTrue(fact.detail.endswith("; 2 more"))
        self.assertIn(report.command("matters reassign <matter-id> <address>"), fact.fix)

    def test_unowned_matters_failure_has_the_postgres_fix_in_each_form(self) -> None:
        for installed, reply in product((False, True), ((3, "", "private diagnostic"), OSError("private diagnostic"))):
            with self.subTest(installed=installed, reply=reply), command_form(installed):
                host = self.make_host(matters_reply=reply)
                fact = glance.unowned_matters_fact(host, RENDERED, OFFICE_TIMEZONE, NOW)
                self.assertTrue(fact.failed)
                self.assertTrue(fact.detail.startswith("could not read — metrics reader"))
                self.assertNotIn("private diagnostic", fact.detail)
                assert_logs_fix(self, fact.fix, ("postgres",), PRODUCTION_STACK)
                code, stdout, stderr, _ = self.run_status(host)
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(glance.fact_line(fact), stdout.splitlines())

    def test_bad_unowned_rows_refuse_the_whole_read_with_the_postgres_fix(self) -> None:
        good = _matter_row()
        before_hold = good.rpartition("|")[0]
        cases = (
            before_hold, before_hold + "|", before_hold + "|2", before_hold + "|10",
            _matter_row(total=2, held=True) + _matter_row("other", total=2).replace("|0\n", "|invalid\n"),
            "broken", good.rstrip() + "|extra", good.replace("1|", "unknown|", 1),
            good.replace("1|", "0|", 1), _matter_row(total=2),
            _matter_row(""), _matter_row("bad id"), _matter_row("session:invented"),
            _matter_row(since=NOW.replace(tzinfo=None)), _matter_row(expiry=NOW.replace(tzinfo=None)),
            "1|fictional|invalid|2099-04-01T00:00:00Z|0", "1|fictional|2099-01-01T00:00:00Z||1",
            _matter_row(expiry=NOW - timedelta(days=20)),
            _matter_row(total=2) + _matter_row(total=2),
            _matter_row(total=2) + _matter_row("other", total=1),
            _matter_row(total=2) + _matter_row("bad id", total=2),
            "".join(_matter_row(f"extra-{i}", total=glance._MATTER_LIMIT + 1) for i in range(glance._MATTER_LIMIT + 1)),
        )
        for rows in cases:
            with self.subTest(rows=rows):
                host = self.make_host(matters_reply=(0, rows, ""))
                fact = glance.unowned_matters_fact(host, RENDERED, OFFICE_TIMEZONE, NOW)
                self.assertTrue(fact.failed)
                self.assertTrue(fact.detail.startswith("could not read —"))
                self.assertNotIn("fictitious-kb", fact.detail)
                self.assertEqual(fact.fix, stack.logs_fix(RENDERED, "postgres"))

    def test_unowned_matters_timezone_failure_matches_the_window_before_any_query(self) -> None:
        host = self.make_host()
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                window = glance.window_fact(host, RENDERED, "Fictitious/Office", NOW)
                fact = glance.unowned_matters_fact(host, RENDERED, "Fictitious/Office", NOW)
                self.assertTrue(fact.failed)
                self.assertEqual((fact.detail, fact.fix), (window.detail, window.fix))
                self.assertIn(report.command("status"), fact.fix)
                self.assertEqual(host.calls, [])

    def test_unowned_matters_is_last_at_a_glance_and_only_pages_set_the_exit(self) -> None:
        pages = (
            (0, FakeGrafana()),
            (1, FakeGrafana((_alert("Matter unowned", NOW.isoformat()),))),
            (2, FakeGrafana(error=grafana.GrafanaError("fictitious Grafana failure"))),
        )
        replies = ((0, "", ""), (0, _matter_row(), ""), (0, _matter_row(held=True), ""), (1, "", ""))
        for build_box, reply, (expected, reader) in product((False, True), replies, pages):
            with self.subTest(build_box=build_box, reply=reply, expected=expected):
                host = self.make_host(build_box=build_box, matters_reply=reply)
                code, stdout, stderr, _ = self.run_status(host, reader)
                self.assertEqual((code, stderr), (expected, ""))
                lines = stdout.splitlines()
                row, = [line for line in lines if line.startswith("unowned matters:")]
                last = lines.index("developer") if build_box else len(lines) - 1
                self.assertEqual(lines[last - 1], row)
                self.assertTrue(lines[last - 2].startswith("search room:"))
                self.assertTrue(lines[last - 3].startswith("/data:"))

    def test_search_room_follows_data_and_shows_only_estimated_pages_for_room_and_both_counts(self) -> None:
        pages = 12345 // worker.ROOM_CHUNKS_PER_PAGE
        code, stdout, stderr, _ = self.run_status(self.make_host())
        self.assertEqual((code, stderr), (0, ""))
        lines = stdout.splitlines()
        self.assertTrue(lines[-4].startswith("/data: "))
        self.assertTrue(lines[-2].startswith("unowned matters:"))
        self.assertEqual(
            lines[-3],
            f"search room: about {pages:,} pages left before uploads stop "
            "(reading 0m old; 4,321 chunks reserved, 3,456 matters points)",
        )

    def test_search_room_rounds_down_and_clamps_without_failing_at_the_upload_line(self) -> None:
        with patch.object(worker, "ROOM_CHUNKS_PER_PAGE", 7):
            for chunks, pages in ((23, 3), (0, 0), (-13, 0)):
                with self.subTest(chunks=chunks):
                    fact = glance.search_room_fact(self.make_host(room_stdout=f"t|{chunks}|8|9|89\n"), RENDERED)
                    self.assertFalse(fact.failed)
                    self.assertEqual(fact.fix, "")
                    self.assertEqual(
                        fact.detail,
                        f"about {pages} pages left before uploads stop "
                        "(reading 1m old; 8 chunks reserved, 9 matters points)",
                    )

    def test_expired_and_absent_readings_hide_room_and_leave_the_alert_exit_code_clear(self) -> None:
        fix = stack.logs_fix(RENDERED, worker.WORKER_SERVICE_NAME)
        for row, detail in (
            ("f|12345|8|9|93600", "reading expired (1d 2h old)"),
            ("f||8||", "no reading taken yet"),
        ):
            with self.subTest(row=row):
                host = self.make_host(room_stdout=row)
                code, stdout, stderr, _ = self.run_status(host)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(stdout.splitlines()[-3], f"search room: {detail} Fix: {fix}")

    def test_unreadable_search_room_points_to_postgres(self) -> None:
        for rc, rows in (
            (1, "t|12|3|4|5"), (0, ""), (0, "t|12|3|4|5\nf||0||"), (0, "t|12"),
            (0, "t||0||"), (0, "x|12|3|4|5"), (0, "f|12|3|4|bad"), (0, "t|bad|3|4|5"),
            (0, "t|12|-3|4|5"), (0, "t|12|3||5"),
        ):
            with self.subTest(rc=rc, rows=rows):
                host = self.make_host(psql_rc=rc, room_stdout=rows)
                fact = glance.search_room_fact(host, RENDERED)
                self.assertTrue(fact.failed)
                self.assertTrue(fact.detail.startswith("could not read — "))
                self.assertEqual(fact.fix, stack.logs_fix(RENDERED, "postgres"))

    def test_window_line_uses_office_time_at_the_phase_edges(self) -> None:
        """The start's instant is under way and the end's instant reads none."""

        zone = ZoneInfo(OFFICE_TIMEZONE)
        start = datetime(2099, 1, 3, 17, 15, tzinfo=zone).astimezone(UTC)
        end = datetime(2099, 1, 3, 19, 45, tzinfo=zone).astimezone(UTC)
        self.assertNotEqual(start.hour, start.astimezone(zone).hour)
        event = _window_event(start, end)
        minute = timedelta(minutes=1)
        under_way = "under way until Saturday, January 3 at 7:45 PM"
        cases = (
            ("no event", "", start, "none"),
            ("withdrawn", _window_event(), start, "none"),
            ("before start", event, start - minute, "next from Saturday, January 3 at 5:15 PM"),
            ("at start", event, start, under_way),
            ("inside", event, start + minute, under_way),
            ("at end", event, end, "none"),
            ("after end", event, end + minute, "none"),
        )
        for case, window_record, now, detail in cases:
            with self.subTest(case=case):
                host = self.make_host(window_reply=(0, window_record, ""))
                fact = glance.window_fact(host, RENDERED, OFFICE_TIMEZONE, now)
                self.assertEqual(fact, glance.Fact("maintenance window", detail, ""))

                code, stdout, stderr, _ = self.run_status(host, now=now)
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(f"maintenance window: {detail}", stdout.splitlines())
                self.assertNotIn(WINDOW_KEY, stdout)
                self.assertNotIn(WINDOW_ACTOR, stdout)

    def test_unreadable_window_records_have_the_apply_fix(self) -> None:
        valid_row = _window_event(NOW, NOW + timedelta(hours=1))
        cases = (
            ((3, valid_row, WINDOW_ACTOR), "maintenance window reader failed: exit 3"),
            ((3, "", "ERROR:  42P01"), "the maintenance window event table is missing."),
            ((0, WINDOW_ACTOR, ""), "maintenance window reader returned an unreadable event."),
            (
                FileNotFoundError("fictitious command"),
                "maintenance window reader failed: command could not run",
            ),
        )
        for reply, problem in cases:
            with self.subTest(problem=problem):
                host = self.make_host(window_reply=reply)
                fact = glance.window_fact(host, RENDERED, OFFICE_TIMEZONE, NOW)
                detail = f"could not read — {problem}"
                fix = report.apply_fix()
                self.assertEqual(fact, glance.Fact("maintenance window", detail, fix))

                code, stdout, stderr, _ = self.run_status(host)
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(f"maintenance window: {detail} Fix: {fix}", stdout.splitlines())
                self.assertNotIn(WINDOW_KEY, stdout)
                self.assertNotIn(WINDOW_ACTOR, stdout)

    def test_invalid_office_timezone_refuses_before_printing_blocks(self) -> None:
        host = self.make_host()
        host.files[os.fspath(SITE_PATH)] = SITE_TEXT.replace(
            OFFICE_TIMEZONE, "Fictitious/Office", 1
        )
        code, stdout, stderr, _ = self.run_status(host)

        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("office.timezone", stderr)
        self.assertIn("expected a valid IANA timezone", stderr)
        self.assertIn("Fix: Correct the site file", stderr)
        self.assertEqual(host.calls, [])

    def test_window_line_does_not_change_the_page_exit_rule(self) -> None:
        """The exit code follows the page read alone, on a GPU host and the build box."""

        hour = timedelta(hours=1)
        windows = (
            ("none", (0, "", "")),
            ("under way until ", (0, _window_event(NOW, NOW + hour), "")),
            ("next from ", (0, _window_event(NOW + hour, NOW + 2 * hour), "")),
            ("could not read", (3, "", "")),
        )
        pages = (
            (0, FakeGrafana(), "status: nothing needs attention"),
            (
                1,
                FakeGrafana((_alert("FictitiousPage", NOW.isoformat()),)),
                "status: 1 need attention",
            ),
            (
                2,
                FakeGrafana(error=grafana.GrafanaError("fictitious Grafana failure")),
                "status: could not check",
            ),
        )
        for build_box, (detail, reply), (expected_code, grafana_reader, closing) in product(
            (False, True), windows, pages
        ):
            with self.subTest(build_box=build_box, window=detail, page_exit=expected_code):
                host = self.make_host(build_box=build_box, window_reply=reply)
                code, stdout, stderr, _ = self.run_status(host, grafana_reader)

                self.assertEqual((code, stderr), (expected_code, ""))
                self.assertIn(f"\nmaintenance window: {detail}", stdout)
                self.assertEqual(stdout.splitlines()[-1], closing)

    def test_developer_block_order_and_build_box_marker_gate(self) -> None:
        for mode in ("build box", "no marker", "marker pair"):
            with self.subTest(mode=mode):
                host = self.make_host(build_box=True, eval_run_stdout=_newest_run())
                if mode == "no marker":
                    del host.files[os.fspath(nogpu.BUILD_BOX_PATH)]
                elif mode == "marker pair":
                    host.files[os.fspath(nogpu.NO_GPU_PATH)] = "fictitious no-GPU marker\n"
                product = FakeSection(
                    "product-section",
                    "product",
                    SectionReport("pending", (Row("build-action", "fired", "review it"),)),
                )

                code, stdout, stderr, _ = self.run_status(
                    host, FakeGrafana(), sections=(product,)
                )

                self.assertEqual((code, stderr), (0, ""))
                sibling_reads = [
                    argv for argv, _ in host.calls
                    if "ps" in argv and argv[argv.index("--project-directory") + 1] == CI_ROOT
                ]
                newest_reads = [
                    sql for _argv, sql in host.calls if sql is not None and "FROM eval_runs" in sql
                ]
                if mode == "build box":
                    headers = ("needs attention", "waiting on you", "at a glance", "developer")
                    positions = [stdout.index(f"{header}\n") for header in headers]
                    self.assertEqual(positions, sorted(positions))
                    self.assertLess(positions[-1], stdout.index("status: nothing needs attention"))
                    self.assertIn("sibling stack: up, 3 of 3 services", stdout)
                    self.assertIn("eval run: fixture-slice smoke on ci: pass, 3h ago", stdout)
                    self.assertIn("product-section: build-action — review it", stdout)
                    self.assertEqual(product.calls, 1)
                    self.assertEqual((len(sibling_reads), len(newest_reads)), (1, 1))
                else:
                    self.assertNotIn("\ndeveloper\n", stdout)
                    self.assertNotIn("build-action", stdout)
                    self.assertEqual(product.calls, 0)
                    self.assertEqual((sibling_reads, newest_reads), ([], []))

    def test_sibling_service_states_and_fixes(self) -> None:
        partial = json.dumps(
            [
                {"Service": "sibling-a", "State": "running"},
                {"Service": "sibling-b", "State": "exited"},
            ]
        )
        cases = (
            ("not converged", None, 0, "sibling stack: down, not converged", "cistack up"),
            ("all up", "default", 0, "sibling stack: up, 3 of 3 services", None),
            ("all down", "[]", 0, "sibling stack: down, 0 of 3 services", "cistack up"),
            (
                "partly up", partial, 0,
                "sibling stack: 1 of 3 services up; not running: sibling-b, sibling-c",
                "cistack status",
            ),
            (
                "Compose failed", "default", 2,
                "sibling stack: could not read — Compose service status is unavailable.",
                "cistack status",
            ),
            (
                "invalid compose", "default", 0,
                "sibling stack: could not read — rendered Compose file has no services map.",
                "cistack status",
            ),
        )
        for name, answer, rc, detail, fix in cases:
            with self.subTest(name=name):
                host = self.make_host(
                    build_box=True,
                    sibling_compose_rc=rc,
                    sibling_compose_stdout=None if answer == "default" else answer,
                )
                if name == "not converged":
                    del host.files[os.fspath(Path(CI_ROOT) / "compose.yaml")]
                elif name == "invalid compose":
                    host.files[os.fspath(Path(CI_ROOT) / "compose.yaml")] = "services: []\n"

                code, stdout, stderr, _ = self.run_status(host, FakeGrafana())

                self.assertEqual((code, stderr), (0, ""))
                line = next(line for line in _developer_lines(stdout) if line.startswith("sibling stack:"))
                self.assertTrue(line.startswith(detail))
                if fix is None:
                    self.assertNotIn("Fix:", line)
                else:
                    self.assertIn(f"Fix: Run sudo python3 -m tools.{fix}, then retry.", line)
                    self.assertNotIn("gideon apply", line)
                sibling_reads = [
                    argv for argv, _ in host.calls
                    if "ps" in argv and argv[argv.index("--project-directory") + 1] == CI_ROOT
                ]
                self.assertEqual(len(sibling_reads), 0 if name in ("not converged", "invalid compose") else 1)

    def test_sibling_exists_failure_and_production_compose_are_independent(self) -> None:
        host = self.make_host(build_box=True)
        original_exists = host.exists

        def fail_sibling_exists(path: PathLike) -> bool:
            if os.fspath(path) == os.fspath(Path(CI_ROOT) / "compose.yaml"):
                raise OSError("fictitious unreadable sibling")
            return original_exists(path)

        with patch.object(host, "exists", side_effect=fail_sibling_exists):
            code, stdout, stderr, _ = self.run_status(host, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(
            "sibling stack: could not read — sibling Compose file is unavailable. "
            "Fix: Run sudo python3 -m tools.cistack status, then retry.",
            stdout,
        )
        self.assertIn("services: 1 of 2 up; not running: postgres", stdout)

        production_down = self.make_host(build_box=True, compose_rc=2)
        code, stdout, stderr, _ = self.run_status(production_down, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("services: could not read", stdout)
        self.assertIn("sibling stack: up, 3 of 3 services", stdout)

    def test_eval_run_line_age_partial_and_null_slice(self) -> None:
        cases = (
            (
                "complete",
                _newest_run(),
                "eval run: fixture-slice smoke on ci: pass, 3h ago",
            ),
            (
                "partial",
                _newest_run(
                    partial=True,
                    verdict="fail",
                    finished_at=(NOW - timedelta(minutes=15)).isoformat(),
                ),
                "eval run: fixture-slice smoke on ci: fail (partial), 15m ago",
            ),
            (
                "no slice",
                _newest_run(slice=None),
                "eval run: no slice smoke on ci: pass, 3h ago",
            ),
        )
        for name, document, expected in cases:
            with self.subTest(name=name):
                host = self.make_host(build_box=True, eval_run_stdout=document)
                code, stdout, stderr, _ = self.run_status(host, FakeGrafana())
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(expected, _developer_lines(stdout))
                self.assertTrue(
                    any("FROM eval_runs" in (sql or "") for _argv, sql in host.calls)
                )

    def test_eval_run_none_yet_and_failed_read_have_their_fixes(self) -> None:
        empty = self.make_host(build_box=True)
        code, stdout, stderr, _ = self.run_status(empty, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(
            "eval run: none yet Fix: Run sudo python3 -m tools.cistack smoke, then retry.",
            _developer_lines(stdout),
        )

        failed = self.make_host(build_box=True, eval_run_rc=3)
        code, stdout, stderr, _ = self.run_status(failed, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(
            f"eval run: could not read — eval reader failed: exit 3 "
            f"Fix: {stack.logs_fix(RENDERED, 'postgres')}",
            _developer_lines(stdout),
        )

    def test_product_sections_print_fired_rows_and_failures_once(self) -> None:
        first = FakeSection(
            "triggers",
            "product",
            SectionReport(
                "trigger details",
                (
                    Row("fired-one", "fired", "first decision"),
                    Row("quiet", "not fired", "quiet detail"),
                    Row("unmeasured", "not yet measurable", "unmeasured detail"),
                    Row("rated", "rated", "rated detail"),
                ),
            ),
        )
        second = FakeSection(
            "challenger",
            "product",
            SectionReport("challenger details", (Row("fired-two", "fired", "second decision"),)),
        )
        broken = FakeSection(
            "broken-product", "product", Problem("fictional reader failed", "Run the fictional reader.")
        )
        office = FakeSection(
            "office-section",
            "office",
            SectionReport("office details", (Row("office-action", "fired", "office decision"),)),
        )
        host = self.make_host(build_box=True)

        code, stdout, stderr, _ = self.run_status(
            host, FakeGrafana(), sections=(first, office, broken, second)
        )

        self.assertEqual((code, stderr), (0, ""))
        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        developer = _developer_lines(stdout)
        self.assertEqual(waiting, "office-action: office decision")
        self.assertIn("triggers: fired-one — first decision", developer)
        self.assertIn("challenger: fired-two — second decision", developer)
        self.assertIn(
            "broken-product: could not read — fictional reader failed "
            "Fix: Run the fictional reader.",
            developer,
        )
        self.assertLess(
            developer.index("triggers: fired-one — first decision"),
            developer.index("challenger: fired-two — second decision"),
        )
        for hidden in ("quiet", "unmeasured", "rated", "office-action", "none fired"):
            with self.subTest(hidden=hidden):
                self.assertNotIn(hidden, "\n".join(developer))
        self.assertEqual((first.calls, office.calls, broken.calls, second.calls), (1, 1, 1, 1))

    def test_product_sections_report_none_fired(self) -> None:
        product = FakeSection(
            "triggers",
            "product",
            SectionReport(
                "quiet",
                (
                    Row("not-fired", "not fired", "quiet detail"),
                    Row("rated", "rated", "rated detail"),
                ),
            ),
        )
        host = self.make_host(build_box=True)
        code, stdout, stderr, _ = self.run_status(host, FakeGrafana(), sections=(product,))

        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(
            _developer_lines(stdout),
            (
                "sibling stack: up, 3 of 3 services",
                "eval run: none yet Fix: Run sudo python3 -m tools.cistack smoke, then retry.",
                "proposals: none fired",
            ),
        )
        self.assertEqual(product.calls, 1)

    def test_unloadable_registry_prints_the_same_line_in_both_blocks(self) -> None:
        host = self.make_host(build_box=True)
        host.files[os.fspath(TRIGGERS_PATH)] = "version: [not valid\n"
        product = FakeSection(
            "product-section",
            "product",
            SectionReport("would fire", (Row("hidden", "fired", "hidden"),)),
        )

        code, stdout, stderr, _ = self.run_status(host, FakeGrafana(), sections=(product,))

        self.assertEqual((code, stderr), (0, ""))
        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        self.assertEqual(waiting, REGISTRY_LINE)
        self.assertEqual(_developer_lines(stdout)[-1], waiting)
        self.assertEqual(stdout.count(waiting), 2)
        self.assertEqual(product.calls, 0)
        self.assertIn("sibling stack:", stdout)
        self.assertIn("eval run:", stdout)

    def test_developer_failures_never_change_attention_exit_or_write(self) -> None:
        cases = (
            (0, FakeGrafana(), "status: nothing needs attention"),
            (
                1,
                FakeGrafana((_alert("FictitiousPage", NOW.isoformat()),)),
                "status: 1 need attention",
            ),
            (
                2,
                FakeGrafana(error=grafana.GrafanaError("fictional Grafana failure")),
                "status: could not check",
            ),
        )
        for expected_code, grafana_reader, closing in cases:
            with self.subTest(expected_code=expected_code):
                host = self.make_host(
                    build_box=True,
                    sibling_compose_rc=2,
                    eval_run_rc=3,
                )
                product = FakeSection(
                    "broken-product", "product", Problem("fictional read failed", "Fix the fiction.")
                )

                code, stdout, stderr, _ = self.run_status(
                    host, grafana_reader, sections=(product,)
                )

                self.assertEqual((code, stderr), (expected_code, ""))
                self.assertTrue(stdout.rstrip().endswith(closing))
                developer = _developer_lines(stdout)
                self.assertEqual(sum("could not read" in line for line in developer), 3)
                self.assertTrue(all("Fix:" in line for line in developer))
                self.assertEqual(product.calls, 1)
                self.assertFalse(host.write_attempted)

    def test_silenced_page_is_printed_but_does_not_make_status_red(self) -> None:
        host = self.make_host()
        fake = FakeGrafana(
            (_alert("SuppressedPage", NOW.isoformat(), state="suppressed", silenced=False),)
        )
        code, stdout, stderr, _ = self.run_status(host, fake)

        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("SuppressedPage: Fictitious summary", stdout)
        self.assertIn("(silenced, firing 0m)", stdout)
        self.assertTrue(stdout.rstrip().endswith("status: nothing needs attention"))

    def test_heartbeat_and_dashboard_are_filtered_and_pages_sort_by_start(self) -> None:
        host = self.make_host()
        fake = FakeGrafana(
            (
                _alert("ZetaPage", (NOW - timedelta(minutes=20)).isoformat()),
                _alert("Heartbeat", NOW.isoformat(), heartbeat=True),
                _alert("DashboardAlert", NOW.isoformat(), alert_class="dashboard"),
                _alert("AlphaPage", "2099-01-03T10:00:00.123456789Z"),
            )
        )
        code, stdout, stderr, _ = self.run_status(host, fake)

        self.assertEqual((code, stderr), (1, ""))
        alpha = stdout.index("AlphaPage:")
        zeta = stdout.index("ZetaPage:")
        self.assertLess(alpha, zeta)
        self.assertIn(
            f"AlphaPage: Fictitious summary — {CHECKOUT / 'docs/runbooks/observability.md#example'} (firing 1h)",
            stdout,
        )
        self.assertNotIn("Heartbeat:", stdout)
        self.assertNotIn("DashboardAlert:", stdout)
        self.assertTrue(stdout.rstrip().endswith("status: 2 need attention"))

    def test_nudge_dashboard_does_not_enter_needs_attention_or_change_exit(self) -> None:
        for with_page in (False, True):
            with self.subTest(with_page=with_page):
                alerts = [
                    _alert(
                        "Proposals waiting",
                        NOW.isoformat(),
                        alert_class="dashboard",
                        nudge="true",
                    )
                ]
                if with_page:
                    alerts.append(_alert("Fictitious page", NOW.isoformat()))
                code, stdout, stderr, _ = self.run_status(
                    self.make_host(), FakeGrafana(tuple(alerts))
                )
                self.assertEqual((code, stderr), (int(with_page), ""))
                needs_attention = stdout.split("waiting on you", 1)[0]
                self.assertNotIn("Proposals waiting", needs_attention)
                self.assertEqual("Fictitious page:" in needs_attention, with_page)
                self.assertTrue(stdout.rstrip().endswith(
                    "status: 1 need attention" if with_page
                    else "status: nothing needs attention"
                ))

    def test_unreachable_grafana_and_factory_error_exit_two_but_print_other_blocks(self) -> None:
        cases = (
            (self.make_host(), FakeGrafana(error=grafana.GrafanaError("fictional Grafana failure")), None),
            (self.make_host(), None, grafana.GrafanaError("fictional constructor failure")),
        )
        for host, fake, factory_error in cases:
            with self.subTest(factory_error=factory_error is not None):
                code, stdout, stderr, _ = self.run_status(
                    host, fake, factory_error=factory_error
                )
                self.assertEqual((code, stderr), (2, ""))
                self.assertIn("needs attention\ncould not check —", stdout)
                self.assertIn("waiting on you\nnone\nat a glance", stdout)
                self.assertTrue(stdout.rstrip().endswith("status: could not check"))

    def test_refused_grafana_sign_in_names_rotation_and_prints_other_blocks(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        factory = partial(grafana.Client, "http://127.0.0.1/grafana")
        for installed in (False, True):
            report.set_installed_form(installed)
            for status in (401, 403):
                connection = canned_grafana_connection(status, {"message": "Fictitious refusal."})
                with (
                    self.subTest(installed=installed, status=status),
                    patch.object(grafana.Client, "_connection", return_value=connection),
                ):
                    code, stdout, stderr, _ = self.run_status(self.make_host(), client_factory=factory)
                    self.assertEqual((code, stderr), (2, ""))
                    row = next(line for line in stdout.splitlines() if line.startswith("could not check —"))
                    detail, fix = row.split(" Fix: ", 1)
                    self.assertEqual(
                        detail, f"could not check — Grafana refused the sign-in as {GRAFANA_ADMIN_USER}."
                    )
                    self.assertEqual(fix, grafana.administrator_rotation_route())
                    self.assertIn(report.command("secrets rotate grafana_admin_password"), fix)
                    self.assertNotIn("logs grafana", fix)
                    self.assertIn("waiting on you\nnone\nat a glance", stdout)
                    self.assertTrue(stdout.rstrip().endswith("status: could not check"))

    def test_other_grafana_failures_show_the_logs_fix(self) -> None:
        factory = partial(grafana.Client, "http://127.0.0.1/grafana")
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for failure in (
                    (500, {"message": "Fictitious server failure."}),
                    ConnectionRefusedError("Fictitious refused connection."),
                    grafana.GrafanaError("fictional Grafana failure", "Repair the fictitious server."),
                ):
                    with self.subTest(failure=failure):
                        host = self.make_host()
                        if isinstance(failure, grafana.GrafanaError):
                            code, stdout, stderr, _ = self.run_status(host, FakeGrafana(error=failure))
                        else:
                            connection = failure if isinstance(failure, OSError) else canned_grafana_connection(*failure)
                            with patch.object(grafana.Client, "_connection", side_effect=[connection]):
                                code, stdout, stderr, _ = self.run_status(host, client_factory=factory)
                        self.assertEqual((code, stderr), (2, ""))
                        row = next(line for line in stdout.splitlines() if line.startswith("could not check —"))
                        assert_logs_fix(self, row.partition(" Fix: ")[2], ("grafana",), PRODUCTION_STACK)

    def test_empty_grafana_secret_refuses_before_opening_client(self) -> None:
        host = self.make_host()
        path = secrets.secret_path("grafana_admin_password")
        host.files[os.fspath(path)] = "\n"
        code, stdout, stderr, factory_calls = self.run_status(host)

        self.assertEqual((code, stderr), (2, ""))
        self.assertIn(f"could not check — Secret file is empty: {path}.", stdout)
        self.assertIn(f"Rewrite {path} in place from the office password manager, then retry.", stdout)
        self.assertEqual(factory_calls, [])

    def test_non_root_and_invalid_site_refuse_on_stderr(self) -> None:
        host = self.make_host(euid=1000)
        code, stdout, stderr, _ = self.run_status(host)
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(
            stderr,
            "gideon status: root privileges are required. "
            "Fix: Run python3 -m gideon status as root, for example with sudo.\n",
        )

        invalid = self.make_host()
        invalid.files[os.fspath(BAD_SITE_PATH)] = "hostname: []\n"
        code, stdout, stderr, _ = self.run_status(invalid, site_path=BAD_SITE_PATH)
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("gideon status:", stderr)
        self.assertIn("Correct the site file", stderr)

    def test_main_reads_command_form_before_status_refuses_without_box_access(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        with (
            patch.object(RealHost, "geteuid", return_value=1000) as geteuid,
            patch.object(RealHost, "read_text", side_effect=AssertionError("box read")) as read_text,
        ):
            for installed in (True, False):
                with self.subTest(installed=installed):
                    environment = (
                        {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"}
                        if installed
                        else {}
                    )
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        patch.dict(os.environ, environment, clear=True),
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(err),
                    ):
                        code = cli.main(["status"])
                    self.assertEqual(code, 2)
                    self.assertEqual(out.getvalue(), "")
                    root_prefix = "gideon" if installed else "python3 -m gideon"
                    self.assertEqual(
                        err.getvalue(),
                        "gideon status: root privileges are required. "
                        f"Fix: Run {root_prefix} status as root, for example with sudo.\n",
                    )
            self.assertEqual(geteuid.call_count, 2)
            read_text.assert_not_called()

    def test_every_status_command_fix_uses_the_runs_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        command_pattern = re.compile(
            r"(?:(?:sudo )?python3 -m )?gideon "
            r"(?P<path>backup run|backup push|backup drill|proposals|status|apply)\b"
        )
        expected_paths = {"status", "apply", "backup run", "backup push", "backup drill", "proposals"}

        class MalformedFeedbackClient:
            def request(self, method: str, path: str, **kwargs: object) -> owui.Response:
                del method, path, kwargs
                return owui.Response(200, {})

        def malformed_feedback(**kwargs: object) -> owui.Client:
            del kwargs
            return cast(owui.Client, MalformedFeedbackClient())

        for installed in (True, False):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                printed: list[str] = []

                for room, service in (("f||0||", worker.WORKER_SERVICE_NAME), ("", "postgres")):
                    code, stdout, stderr, _ = self.run_status(self.make_host(room_stdout=room))
                    self.assertEqual((code, stderr), (0, ""))
                    line = next(line for line in stdout.splitlines() if line.startswith("search room:"))
                    assert_logs_fix(self, line.partition(" Fix: ")[2], (service,), PRODUCTION_STACK)

                # The installed wrapper re-executes under sudo before status,
                # so this installed-form non-root refusal is reachable in-process only.
                non_root = self.make_host(euid=1000)
                code, stdout, stderr, _ = self.run_status(non_root)
                self.assertEqual(code, 2)
                printed.extend((stdout, stderr))

                invalid_site = self.make_host()
                invalid_site.files[os.fspath(SITE_PATH)] = "hostname: []\n"
                code, stdout, stderr, _ = self.run_status(invalid_site)
                self.assertEqual(code, 2)
                printed.extend((stdout, stderr))

                failed_readers = self.make_host(
                    build_box=True,
                    set_names=(),
                    compose_rc=1,
                    sibling_compose_rc=1,
                    psql_rc=1,
                    window_reply=(1, "", ""),
                    guardrail_rc=1,
                    eval_run_rc=1,
                    df_rc=1,
                    handshake_rc=1,
                )
                del failed_readers.files[os.fspath(secrets.secret_path("grafana_admin_password"))]
                code, stdout, stderr, _ = self.run_status(
                    failed_readers,
                    sections=(FEEDBACK_SECTION, GUARDRAIL_SECTION),
                )
                self.assertEqual(code, 2)
                self.assertIn(
                    "maintenance window: could not read — maintenance window reader failed: exit 1 "
                    f"Fix: Run {prefix} apply, then retry.",
                    stdout.splitlines(),
                )
                printed.extend((stdout, stderr))

                unreadable_zone = self.make_host()
                with patch.object(glance, "ZoneInfo", side_effect=ZoneInfoNotFoundError):
                    code, stdout, stderr, _ = self.run_status(unreadable_zone)
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(
                    "maintenance window: could not read — the office timezone could not be loaded. "
                    "Fix: Install timezone data or correct office.timezone in the site file, "
                    f"then run {prefix} status.",
                    stdout.splitlines(),
                )
                self.assertFalse(any(
                    sql is not None and "maintenance_window_events" in sql
                    for _, sql in unreadable_zone.calls
                ))
                printed.append(stdout)

                unreadable_registry = self.make_host()
                unreadable_registry.files[os.fspath(TRIGGERS_PATH)] = "version: [not valid\n"
                code, stdout, stderr, _ = self.run_status(
                    unreadable_registry,
                    FakeGrafana(error=grafana.GrafanaError("fictional Grafana failure")),
                )
                self.assertEqual(code, 2)
                printed.extend((stdout, stderr))

                missing_compose = self.make_host(set_names=(), psql_stdout="")
                del missing_compose.files[os.fspath(RENDERED / "compose.yaml")]
                missing_compose.files[os.fspath(secrets.secret_path("gideon_admin_api_key"))] = "fictitious-key"
                code, stdout, stderr, _ = self.run_status(
                    missing_compose,
                    sections=(FEEDBACK_SECTION,),
                    owui_factory=malformed_feedback,
                )
                self.assertEqual((code, stderr), (0, ""))
                printed.append(stdout)

                found: set[str] = set()
                for line in "\n".join(printed).splitlines():
                    if installed:
                        self.assertNotIn("python3 -m gideon", line)
                    if "Fix: " not in line:
                        continue
                    fix = line.split("Fix: ", 1)[1]
                    for match in command_pattern.finditer(fix):
                        path = match.group("path")
                        found.add(path)
                        expected_prefix = prefix
                        if fix.endswith("as root, for example with sudo."):
                            expected_prefix = "gideon" if installed else "python3 -m gideon"
                        self.assertEqual(match.group(0), f"{expected_prefix} {path}")
                self.assertEqual(found, expected_paths)

    def test_push_uses_the_audit_row_not_a_newer_staging_push_record(self) -> None:
        files = {
            os.fspath(SITE_PATH): SITE_TEXT,
            os.fspath(TRIGGERS_PATH): TRIGGERS_TEXT,
            os.fspath(RENDERED / "compose.yaml"): COMPOSE_TEXT,
            os.fspath(secrets.secret_path("grafana_admin_password")): "fictitious-secret\n",
            os.fspath(STAGING / "push.json"): json.dumps(
                {"pushed_at": (NOW - timedelta(minutes=5)).isoformat(), "newest_set": "later-failed-push"}
            ),
            os.fspath(STAGING / "sets" / SET_LABEL / backupset.MANIFEST_NAME): _manifest(
                NOW - timedelta(hours=3)
            ),
        }
        host = ReadOnlyHost(
            files=files,
            directories=(os.fspath(STAGING / "sets"),),
            psql_stdout=f"backup_push|{(NOW - timedelta(hours=1)).isoformat()}|verified-push\n",
        )
        self.hosts.append(host)
        code, stdout, stderr, _ = self.run_status(host, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("off-box push: verified-push pushed 1h ago", stdout)
        self.assertNotIn("later-failed-push", stdout)

    def test_failed_audit_read_marks_both_rows_with_postgres_logs_fix(self) -> None:
        host = self.make_host(psql_rc=1)
        facts = glance.record_facts(host, RENDERED, NOW)
        push_line, drill_line = (glance.fact_line(fact) for fact in facts)
        logs = stack.logs_fix(RENDERED, "postgres")

        self.assertIn("off-box push: could not read", push_line)
        self.assertIn("drill: could not read", drill_line)
        self.assertTrue(push_line.endswith(f"Fix: {logs}"))
        self.assertTrue(drill_line.endswith(f"Fix: {logs}"))

    def test_waiting_block_prints_only_fired_office_rows_and_skips_product(self) -> None:
        host = self.make_host()
        fired = FakeSection(
            "office-fired",
            "office",
            SectionReport("section detail", (
                Row("owed-action", "fired", "one action"),
                Row("rated-item", "rated", "feedback count"),
                Row("quiet", "not fired", "none"),
            )),
        )
        none = FakeSection(
            "office-none",
            "office",
            SectionReport("no pending work", (Row("not-owed", "not fired", "none"),)),
        )
        problem = FakeSection(
            "office-problem", "office", Problem("fictional read failed", "Run the fictional reader.")
        )
        product = FakeSection(
            "product-section", "product", SectionReport("never", (Row("hidden", "fired", "hidden"),))
        )
        code, stdout, stderr, _ = self.run_status(
            host, FakeGrafana(), sections=(fired, none, problem, product)
        )

        self.assertEqual((code, stderr), (0, ""))
        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        self.assertIn("owed-action: one action", waiting)
        self.assertIn("office-problem: fictional read failed Fix: Run the fictional reader.", waiting)
        self.assertNotIn("quiet", waiting)
        self.assertNotIn("rated-item", waiting)
        self.assertNotIn("not-owed", waiting)
        self.assertNotIn("product-section", waiting)
        self.assertEqual(product.calls, 0)

    def test_waiting_block_lists_an_open_upstream_notice_only_on_the_build_box(self) -> None:
        source = "fictional-open"
        line = json.dumps(watch_state_row(source))
        open_notice = (
            f"{source}: newest upstream 2099-01-02, newest pinned 2099-01-01 "
            "(corpus-2099-01-01), first sighting 2099-01-02"
        )
        for build_box, expected in ((True, open_notice), (False, "none")):
            with self.subTest(build_box=build_box):
                host = self.make_host(build_box=build_box, upstream_stdout=line)
                code, stdout, stderr, _ = self.run_status(host, sections=(upstream.UPSTREAM_SECTION,))

                self.assertEqual((code, stderr), (0, ""))
                waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
                self.assertEqual(waiting, expected)
                self.assertEqual(sum(sql == upstream.STATEMENT for _argv, sql in host.calls), 1)

    def test_both_commands_bind_every_report_reader_through_report_context(self) -> None:
        host = self.make_host()
        host.files[os.fspath(SITE_PATH)] = KEPT_SITE_TEXT
        host.files[os.fspath(CANDIDATES_PATH)] = ""
        build = proposals.report_context
        contexts: list[Context] = []

        def capture(*args: Any, **kwargs: Any) -> Context:
            context = build(*args, **kwargs)
            contexts.append(context)
            return context

        with patch.object(proposals, "report_context", side_effect=capture):
            with contextlib.redirect_stdout(io.StringIO()):
                code = proposals.run_proposals(
                    argparse.Namespace(), host=host, checkout_root=CHECKOUT, rendered_dir=RENDERED,
                    site_path=SITE_PATH, candidates_path=CANDIDATES_PATH, sections=(),
                )
            self.assertEqual(code, 0)
            self.assertEqual(len(contexts), 1)
            code, _, stderr, _ = self.run_status(host, sections=())
            self.assertEqual((code, stderr), (0, ""))
            self.assertEqual(len(contexts), 2)

        for command_name, context in zip(("proposals", "status"), contexts, strict=True):
            with self.subTest(command=command_name):
                self.assertEqual(context.query(review.REVIEW_STATEMENT), ())
                self.assertIsInstance(context.feedback(), SectionRatings)
                self.assertIsInstance(context.candidates(), dict)
                self.assertEqual(context.kept_turns(), "1y")
                self.assertEqual(context.release_tags(), {})

    def test_default_registry_leaves_review_out_of_the_waiting_block(self) -> None:
        self.assertEqual(command._EXCLUDED_SECTIONS, (review.REVIEW_SECTION,))
        self.assertIn(review.REVIEW_SECTION, proposals.SECTIONS)
        stamp = int(NOW.timestamp()) - 10
        host = self.make_host(
            kept_feedback_stdout=f"down|fictional-chat|fictional-message|{LEGAL_PIPE_ID}|{stamp}|\n",
            shape_stdout=shape_reply_line("fictional-message", "fictional-chat"),
        )
        host.files[os.fspath(SITE_PATH)] = KEPT_SITE_TEXT
        with patch.object(proposals.ratings, "keeping", wraps=proposals.ratings.keeping) as keeping:
            code, stdout, stderr, _ = self.run_status(host, sections=None)

        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("waiting on you\nnone\nat a glance", stdout)
        self.assertNotIn("review:", stdout)
        self.assertNotIn("kept-turns reading is not bound", stdout)
        keeping.assert_not_called()
        queries = [sql for _, sql in host.calls]
        self.assertNotIn(review.REVIEW_STATEMENT, queries)
        for sql in (KEPT_FEEDBACK_SQL, SHAPE_SQL, upstream.STATEMENT, DEMAND_SQL):
            self.assertEqual(queries.count(sql), 1)

    def test_explicit_sections_are_walked_as_given(self) -> None:
        host = self.make_host()
        code, stdout, stderr, _ = self.run_status(host, sections=(review.REVIEW_SECTION,))
        self.assertEqual((code, stderr), (0, ""))
        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        self.assertEqual(waiting, "none")
        self.assertEqual(sum(sql == review.REVIEW_STATEMENT for _, sql in host.calls), 1)

    def test_committed_registry_prints_a_fired_candidates_trigger_on_the_build_box(self) -> None:
        candidates = (
            "# reviewed support-1 2098-09-01\nFictional waiting question?\n\n"
            "# taken eval-v1 support-2 2098-08-01\nFictional taken question?\n"
        )
        for build_box in (True, False):
            with self.subTest(build_box=build_box):
                host = self.make_host(build_box=build_box)
                host.files[os.fspath(CANDIDATES_PATH)] = candidates
                host.files[os.fspath(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET))] = "fictional-admin-key"
                client = FakeClient([_response({"items": [], "total": 0})])
                factory = Mock(return_value=cast(owui.Client, client))
                code, stdout, stderr, _ = self.run_status(host, FakeGrafana(), sections=None, owui_factory=factory)

                self.assertEqual((code, stderr), (0, ""))
                self.assertNotIn("is not bound", stdout)
                if build_box:
                    [row] = (line for line in _developer_lines(stdout) if line.startswith("triggers:"))
                    self.assertTrue(row.startswith(
                        "triggers: eval-set-cut — any: accepted_waiting 1 at-least 30; "
                        "oldest_waiting_days 124 at-least 90;"
                    ), row)
                    self.assertEqual(host.byte_reads, [os.fspath(CANDIDATES_PATH)])
                else:
                    self.assertNotIn("developer\n", stdout)
                    self.assertEqual(host.byte_reads, [])

    def test_office_sections_share_feedback_and_rated_and_counted_rows_do_not_wait(self) -> None:
        stamp = int(NOW.timestamp()) - 10
        for kept in (False, True):
            with self.subTest(kept=kept):
                host = self.make_host(
                    guardrail_stdout="fictional-family|fictional-pattern|fictional-chat|1\n",
                    kept_feedback_stdout=f"down|fictional-chat|fictional-message|{LEGAL_PIPE_ID}|{stamp}|\n",
                    shape_stdout=shape_reply_line("fictional-message", "fictional-chat"),
                )
                if not kept:
                    host.files[os.fspath(secrets.secret_path(owuifeedback.ADMIN_KEY_SECRET))] = "fictional-admin-key"
                item = _rated_item(LEGAL_PIPE_ID, "fictional-rating", -1, stamp)
                client = FakeClient([_response({"items": [item], "total": 1})])
                factory = Mock(return_value=cast(owui.Client, client))
                key = patch.object(proposals.ratings, "_kept_turns", return_value="1y") if kept else contextlib.nullcontext()
                with (
                    key,
                    patch.object(proposals.ratings, "source", wraps=proposals.ratings.source) as bind,
                    patch.object(command.fired, "lines", wraps=command.fired.lines) as fired_lines,
                ):
                    code, stdout, stderr, _ = self.run_status(
                        host, FakeGrafana(), sections=(FEEDBACK_SECTION, GUARDRAIL_SECTION, shape.SHAPE_SECTION),
                        owui_factory=factory,
                    )

                context = fired_lines.call_args.args[0]
                bind.assert_called_once_with(host, SITE_PATH, context.query, context.now, factory)
                waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(waiting, "none")
                self.assertEqual(sum(sql == KEPT_FEEDBACK_SQL for _, sql in host.calls), int(kept))
                self.assertEqual(sum("FROM public.turn_log" in (sql or "") and sql != SHAPE_SQL for _, sql in host.calls), 1)
                self.assertEqual(sum("FROM guardrail_trips" in (sql or "") for _, sql in host.calls), 1)
                self.assertEqual(sum(sql == SHAPE_SQL for _, sql in host.calls), 1)
                self.assertNotIn("route/lookup", stdout)
                if kept:
                    factory.assert_not_called()
                    self.assertEqual(client.calls, [])
                else:
                    factory.assert_called_once_with(api_key="fictional-admin-key")
                    self.assertEqual(client.calls, [("GET", page_path(1))])

    def test_refused_guardrail_read_is_one_waiting_line_with_its_fix(self) -> None:
        host = self.make_host(guardrail_rc=1)
        code, stdout, stderr, _ = self.run_status(
            host, FakeGrafana(), sections=(GUARDRAIL_SECTION,)
        )

        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(waiting.count("guardrail:"), 1)
        self.assertIn("guardrail: metrics reader failed with exit code 1 Fix:", waiting)
        self.assertTrue(waiting.endswith("then retry."))

    def test_counted_demand_rows_do_not_print_in_status(self) -> None:
        court_id = "fictional-missing-court"
        host = self.make_host(demand_stdout=json.dumps({
            "route": "lookup",
            "support_level": "thin",
            "out_of_corpus_objects": [{"type": "court", "resolved": court_id}],
            "turns": 1,
        }))
        code, stdout, stderr, _ = self.run_status(
            host, FakeGrafana(), sections=(demand.DEMAND_SECTION,)
        )

        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(sum(sql == DEMAND_SQL for _argv, sql in host.calls), 1)
        self.assertIn("waiting on you\nnone\nat a glance", stdout)
        self.assertNotIn("demand:", stdout)
        self.assertNotIn(court_id, stdout)
        self.assertNotIn("support/thin/lookup", stdout)

    def test_refused_demand_read_is_one_waiting_line_with_its_fix(self) -> None:
        host = self.make_host(demand_rc=1)
        code, stdout, stderr, _ = self.run_status(
            host, FakeGrafana(), sections=(demand.DEMAND_SECTION,)
        )

        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(waiting, f"demand: metrics reader failed with exit code 1 Fix: {read_fix()}")

    def test_refused_shape_read_is_one_waiting_line_with_its_fix(self) -> None:
        stamp = int(NOW.timestamp()) - 10
        host = self.make_host(
            kept_feedback_stdout=f"down|fictional-chat|fictional-message|{LEGAL_PIPE_ID}|{stamp}|\n",
            shape_rc=1,
        )
        host.files[os.fspath(SITE_PATH)] = KEPT_SITE_TEXT
        code, stdout, stderr, _ = self.run_status(host, FakeGrafana(), sections=(shape.SHAPE_SECTION,))

        waiting = stdout.split("waiting on you\n", 1)[1].split("\nat a glance", 1)[0]
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(waiting, f"shape: metrics reader failed with exit code 1 Fix: {read_fix()}")

    def test_feedback_context_fields_and_owui_factory_reach_read(self) -> None:
        host = self.make_host()
        host.files[os.fspath(secrets.secret_path("gideon_admin_api_key"))] = "fictional-admin-key"
        section = FeedbackContextSection()
        calls: list[tuple[str, str]] = []

        class Client:
            def request(self, method: str, path: str, **kwargs: object) -> owui.Response:
                del kwargs
                calls.append((method, path))
                return owui.Response(200, {"items": [], "total": 0})

        def factory(**kwargs: object) -> owui.Client:
            self.assertEqual(kwargs.get("api_key"), "fictional-admin-key")
            return cast(owui.Client, Client())

        code, _stdout, stderr, _ = self.run_status(
            host, FakeGrafana(), sections=(section,), owui_factory=factory
        )
        self.assertEqual((code, stderr), (0, ""))
        assert _SITE_CONFIG is not None
        covered_days = retention.RETENTION_DAYS[_SITE_CONFIG.retention.chats]
        days = min(FEEDBACK_WINDOW_DAYS, covered_days)
        self.assertEqual(section.reading, SectionRatings((), 0, 0, "listed", days, covered_days))
        self.assertEqual(section.clock, NOW.timestamp())
        self.assertEqual(calls, [("GET", "/api/v1/evaluations/feedbacks/list?page=1")])

    def test_frontend_down_refuses_each_office_section_from_one_shared_read(self) -> None:
        host = self.make_host()
        host.files[os.fspath(secrets.secret_path("gideon_admin_api_key"))] = "fictional-admin-key"
        factory_calls = 0

        def factory(**kwargs: object) -> owui.Client:
            nonlocal factory_calls
            factory_calls += 1
            del kwargs
            raise owui.OwuiError("Open WebUI request failed.", "Check Open WebUI availability, then retry.")

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = command.run_status(
                argparse.Namespace(record=False),
                host=host,
                site_path=SITE_PATH,
                rendered_dir=RENDERED,
                staging=STAGING,
                checkout_root=CHECKOUT,
                triggers_path=TRIGGERS_PATH,
                client_factory=lambda **kwargs: cast(grafana.Client, FakeGrafana()),
                owui_client_factory=factory,
                now=NOW,
            )
        waiting = out.getvalue().split("waiting on you\n", 1)[1].split("at a glance\n", 1)[0]
        self.assertEqual(code, 0)
        self.assertEqual(
            waiting,
            "feedback: Open WebUI request failed. Fix: Check Open WebUI availability, then retry.\n"
            "guardrail: Open WebUI request failed. Fix: Check Open WebUI availability, then retry.\n"
            "shape: Open WebUI request failed. Fix: Check Open WebUI availability, then retry.\n",
        )
        self.assertEqual(factory_calls, 1)

    def test_waiting_block_reports_none_and_unloadable_registry(self) -> None:
        host = self.make_host()
        office = FakeSection(
            "office-none",
            "office",
            SectionReport("no pending work", (Row("not-owed", "not fired", "none"),)),
        )
        code, stdout, stderr, _ = self.run_status(host, FakeGrafana(), sections=(office,))
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("waiting on you\nnone\n", stdout)

        broken = self.make_host()
        broken.files[os.fspath(TRIGGERS_PATH)] = "version: [not valid\n"
        code, stdout, stderr, _ = self.run_status(broken, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"waiting on you\n{REGISTRY_LINE}\n", stdout)

        missing = self.make_host()
        del missing.files[os.fspath(TRIGGERS_PATH)]
        code, stdout, stderr, _ = self.run_status(missing, FakeGrafana())
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"waiting on you\n{REGISTRY_LINE}\n", stdout)

    def test_the_module_holds_no_registry_fix_of_its_own(self) -> None:
        source = Path(command.__file__).read_text(encoding="utf-8")
        self.assertNotIn("config/triggers.yaml from", source)
        self.assertNotIn("_REGISTRY_FIX", source)

    def test_glance_readers_report_none_yet_for_backup_and_audit_rows(self) -> None:
        host = self.make_host(set_names=(), psql_stdout="")
        backup = glance.backup_set_fact(host, STAGING, NOW)
        push, drill = glance.record_facts(host, RENDERED, NOW)

        self.assertEqual(backup.detail, "none yet")
        self.assertIn("backup run", backup.fix)
        self.assertEqual(push.detail, "none yet")
        self.assertIn("backup push", push.fix)
        self.assertEqual(drill.detail, "none yet")
        self.assertIn("backup drill", drill.fix)

    def test_glance_readers_render_their_failure_lines(self) -> None:
        broken_compose = self.make_host(compose_rc=1)
        service_line = glance.fact_line(glance.services_fact(broken_compose, RENDERED))
        broken_sets = self.make_host()

        def fail_listdir(path: PathLike) -> list[str]:
            if os.fspath(path) == os.fspath(STAGING / "sets"):
                raise PermissionError("fictitious staging refusal")
            return ReadOnlyHost.listdir(broken_sets, path)

        broken_sets.listdir = fail_listdir  # type: ignore[method-assign]
        backup_line = glance.fact_line(glance.backup_set_fact(broken_sets, STAGING, NOW))
        broken_tls = self.make_host(handshake_rc=1)
        tls_line = glance.fact_line(glance.tls_fact(broken_tls, "gideon.example.org", NOW))
        broken_data = self.make_host(df_rc=1)
        data_line = glance.fact_line(glance.data_fact(broken_data))

        for line in (service_line, backup_line, tls_line, data_line):
            with self.subTest(line=line):
                self.assertIn("could not read", line)
                self.assertIn("Fix:", line)

    def test_age_text_boundaries(self) -> None:
        cases = (
            (timedelta(minutes=59, seconds=59), "59m"),
            (timedelta(hours=1), "1h"),
            (timedelta(hours=23, minutes=59), "23h"),
            (timedelta(days=1), "1d 0h"),
            (timedelta(days=2, hours=7, minutes=59), "2d 7h"),
        )
        for age, expected in cases:
            with self.subTest(age=age):
                self.assertEqual(glance.age_text(NOW, NOW - age), expected)

    def test_status_package_imports_only_stdlib_yaml_and_gideon(self) -> None:
        package = ROOT / "gideon" / "status"
        allowed = set(sys.stdlib_module_names) | {"yaml", "gideon"}
        paths = sorted(package.glob("*.py"))
        self.assertIn(package / "developer.py", paths)
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    roots = [alias.name.split(".", 1)[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module is not None:
                    roots = [node.module.split(".", 1)[0]]
                else:
                    continue
                for root in roots:
                    with self.subTest(path=path.name, root=root):
                        self.assertIn(root, allowed)


class MenuAttention(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(grafana.ssl, "create_default_context"))

    def read_count(
        self, host: ReadOnlyHost, *, client_factory: Callable[..., grafana.Client] | None = None,
    ) -> int | None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = attention.read_menu_count(host=host, site_path=SITE_PATH, client_factory=client_factory)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertFalse(host.write_attempted)
        return result

    def test_only_unsilenced_pages_count(self) -> None:
        active = _alert("Fictitious firing page", NOW.isoformat())
        silenced = _alert("Fictitious silenced page", NOW.isoformat(), state="suppressed", silenced=True)
        dashboard = _alert("Fictitious dashboard alert", NOW.isoformat(), alert_class="dashboard")
        for alerts, expected in (((active, silenced, dashboard), 1), ((silenced,), 0)):
            with self.subTest(expected=expected):
                client = FakeGrafana(alerts)
                factory = Mock(return_value=client)
                self.assertEqual(self.read_count(_host(), client_factory=factory), expected)
                self.assertEqual(client.reads, 1)
                factory.assert_called_once()

    def test_missing_or_invalid_site_file_and_unreadable_secret(self) -> None:
        for site_text in (None, "not: [valid YAML"):
            with self.subTest(site_text=site_text):
                host = _host()
                if site_text is None:
                    del host.files[os.fspath(SITE_PATH)]
                else:
                    host.files[os.fspath(SITE_PATH)] = site_text
                factory = Mock()
                self.assertIsNone(self.read_count(host, client_factory=factory))
                factory.assert_not_called()

        host = _host()
        read_text = host.read_text

        def unreadable(path: PathLike, *, encoding: str = "utf-8") -> str:
            if Path(path) == secrets.secret_path("grafana_admin_password"):
                raise PermissionError("fictitious unreadable secret")
            return read_text(path, encoding=encoding)

        factory = Mock()
        with patch.object(host, "read_text", side_effect=unreadable):
            self.assertIsNone(self.read_count(host, client_factory=factory))
        factory.assert_not_called()

    def test_refused_sign_in_and_failed_requests_return_none(self) -> None:
        for status in (401, 403):
            with (
                self.subTest(status=status),
                patch.object(grafana.Client, "_connection", return_value=canned_grafana_connection(status, {})) as connect,
            ):
                self.assertIsNone(self.read_count(_host()))
                connect.assert_called_once_with()
        for failure in (grafana.GrafanaError("fictitious API failure"), OSError("fictitious transport failure")):
            with self.subTest(failure=failure):
                client = FakeGrafana(error=failure)
                self.assertIsNone(self.read_count(_host(), client_factory=Mock(return_value=client)))
                self.assertEqual(client.reads, 1)

    def test_menu_and_status_open_clients_with_their_own_timeouts(self) -> None:
        with patch.object(
            grafana.Client, "_connection", autospec=True, return_value=canned_grafana_connection(200, []),
        ) as connection:
            self.assertEqual(self.read_count(_host()), 0)
            with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                code = command.run_status(
                    argparse.Namespace(record=False), host=_host(), site_path=SITE_PATH, rendered_dir=RENDERED,
                    staging=STAGING, checkout_root=CHECKOUT, triggers_path=TRIGGERS_PATH, now=NOW, sections=(),
                )
            self.assertEqual((code, stderr.getvalue()), (0, ""))
            self.assertTrue(stdout.getvalue().rstrip().endswith("status: nothing needs attention"))
        menu_client, status_client = (call.args[0] for call in connection.call_args_list)
        self.assertEqual(menu_client._timeout, attention._MENU_REQUEST_TIMEOUT)
        self.assertEqual(status_client._timeout, grafana.Client("https://fictitious-grafana.example.org")._timeout)


if __name__ == "__main__":
    unittest.main()
