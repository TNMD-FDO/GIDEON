"""The command contracts for ordered Grafana contact points."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import unittest
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml  # type: ignore[import-untyped]
from forms_harness import assert_logs_fix, command_form
from test_grafana import canned_grafana_connection

from gideon.host import alerts, audit, grafana, report, secrets, stack
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.site import load_site
from gideon.host.sysio import Command, PathLike

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
RENDERED = "/etc/gideon/rendered"
COMPOSE = (ROOT / "tests/fixtures/render/example/compose.yaml").read_text()
PAGE_MESSAGE = yaml.safe_load(
    (ROOT / "tests/fixtures/render/example/grafana/provisioning/alerting/contact-points.yaml").read_text()
)["contactPoints"][0]["receivers"][0]["settings"]["message"]


class FakeHost:
    def __init__(self, *, euid: int = 0, compose: str = COMPOSE, secret: str | None = "break-glass", site: bool = True) -> None:
        self.euid = euid
        self.files = {
            f"{RENDERED}/compose.yaml": compose,
        }
        if site:
            self.files[str(EXAMPLE)] = EXAMPLE.read_text()
        if secret is not None:
            self.files["/etc/gideon/secrets/grafana_admin_password"] = secret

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
        del check, input, cwd, env, timeout
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        try:
            return self.files[str(path)]
        except KeyError as exc:
            raise FileNotFoundError(str(path)) from exc

    def geteuid(self) -> int:
        return self.euid


class FakeAudit:
    AuditRow = audit.AuditRow

    def __init__(self, *, probe_problem: str | None = None, write_problem: str | None = None) -> None:
        self.probe_problem = probe_problem
        self.write_problem = write_problem
        self.rows: list[audit.AuditRow] = []

    def probe(self, io: FakeHost, rendered_dir: PathLike) -> str | None:
        del io, rendered_dir
        return self.probe_problem

    def write_rows(self, io: FakeHost, rendered_dir: PathLike, rows: tuple[audit.AuditRow, ...]) -> str | None:
        del io, rendered_dir
        self.rows.extend(rows)
        return self.write_problem


class FakeGrafana:
    def __init__(self, *, ready: bool = True, receiver: grafana.Receiver | None = None, nudge_receiver: grafana.Receiver | None = None, result: grafana.TestResult | None = None) -> None:
        self.ready = ready
        self.receiver = receiver
        self.nudge_receiver = nudge_receiver
        self.result = result or grafana.TestResult(True, 200)
        self.credentials: list[tuple[str, str] | None] = []
        self.tested: tuple[grafana.Receiver, Mapping[str, object], tuple[str, ...]] | None = None
        self.receiver_reads: list[str] = []

    def request(self, method: str, path: str) -> grafana.Response:
        del method, path
        return grafana.Response(200 if self.ready else 503)

    def get_receiver(self, name: str) -> grafana.Receiver | None:
        self.receiver_reads.append(name)
        if name == "page":
            return self.receiver
        if name == "nudge":
            return self.nudge_receiver
        raise AssertionError(f"unexpected receiver: {name}")

    def test_receiver(self, receiver: grafana.Receiver, integration: Mapping[str, object], *, recipients: Sequence[str]) -> grafana.TestResult:
        self.tested = (receiver, integration, tuple(recipients))
        return self.result


class CommandTests(unittest.TestCase):
    def run_command(
        self,
        host: Any,
        fake_grafana: FakeGrafana | Callable[..., grafana.Client],
        audit_backend: FakeAudit | None = None,
    ) -> tuple[int, str, FakeAudit]:
        backend = audit_backend or FakeAudit()
        out = io.StringIO()

        def client_factory(*, credential: tuple[str, str] | None = None) -> Any:
            if isinstance(fake_grafana, FakeGrafana):
                return self._client(fake_grafana, credential)
            return fake_grafana(credential=credential)

        with contextlib.redirect_stdout(out):
            code = alerts.run_alerts_test(
                argparse.Namespace(),
                host=host,
                site_path=EXAMPLE,
                rendered_dir=RENDERED,
                client_factory=client_factory,
                audit=backend,
                sleep=lambda _: None,
            )
        return code, out.getvalue(), backend

    @staticmethod
    def _client(fake: FakeGrafana, credential: tuple[str, str] | None) -> FakeGrafana:
        fake.credentials.append(credential)
        return fake

    def receiver(
        self,
        receiver_type: str = "email",
        *,
        count: int = 1,
        addresses: str = "csa1@example.org;csa2@example.org",
    ) -> grafana.Receiver:
        integrations = tuple(
            {
                "uid": f"page-email-{index}",
                "type": receiver_type,
                "version": "1",
                "disableResolveMessage": False,
                "settings": {"addresses": addresses, "singleEmail": True, "message": PAGE_MESSAGE},
                "secureFields": {},
            }
            for index in range(count)
        )
        return grafana.Receiver("page-email", "page", integrations)

    def page_lookup_reply(self) -> tuple[int, object]:
        config = load_site(EXAMPLE).config
        assert config is not None
        receiver = self.receiver(addresses=";".join(config.alerts.recipients))
        return 200, {
            "items": [{
                "metadata": {"name": receiver.uid},
                "spec": {"title": receiver.title, "integrations": receiver.integrations},
            }],
        }

    def run_with_grafana_replies(
        self, *send_replies: tuple[int, object] | OSError
    ) -> tuple[int, str, FakeAudit]:
        connections = [
            reply if isinstance(reply, OSError) else canned_grafana_connection(*reply)
            for reply in ((200, {"database": "ok"}), *send_replies)
        ]
        factory = partial(grafana.Client, "http://127.0.0.1/grafana")
        with patch.object(grafana.Client, "_connection", side_effect=connections):
            return self.run_command(FakeHost(), factory)

    def test_success_has_ordered_rows_and_safe_audit_detail(self) -> None:
        fake = FakeGrafana(receiver=self.receiver())
        code, out, backend = self.run_command(FakeHost(), fake)
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertEqual(
            [line.split(":", 1)[0] for line in lines[:4]],
            ["preconditions", "grafana", "send", "audit"],
        )
        self.assertEqual(lines[-1], "check the inbox")
        self.assertEqual(fake.credentials, [None, (GRAFANA_ADMIN_USER, "break-glass")])
        assert fake.tested is not None
        self.assertEqual(fake.tested[0].uid, "page-email")
        self.assertEqual(fake.tested[1]["uid"], "page-email-0")
        tested_settings = fake.tested[1]["settings"]
        self.assertIsInstance(tested_settings, Mapping)
        assert isinstance(tested_settings, Mapping)
        self.assertEqual(tested_settings["message"], PAGE_MESSAGE)
        self.assertEqual(fake.tested[2], ("csa1@example.org", "csa2@example.org"))
        self.assertEqual(len(backend.rows), 1)
        detail = backend.rows[0].detail
        site_result = load_site(EXAMPLE)
        assert site_result.config is not None
        self.assertEqual(
            detail,
            {
                "recipients": len(site_result.config.alerts.recipients),
                "relay": (
                    f"{site_result.config.alerts.smtp.host}:"
                    f"{site_result.config.alerts.smtp.port}"
                ),
                "outcome": "ok",
                "smtp_code": None,
            },
        )
        self.assertNotIn("csa1@example.org", json.dumps(detail))

    def test_alerts_test_reads_and_sends_only_page_beside_nudge(self) -> None:
        nudge = grafana.Receiver(
            "nudge-email",
            "nudge",
            ({
                "uid": "nudge-email",
                "type": "email",
                "settings": {"addresses": "csa1@example.org;csa2@example.org", "singleEmail": True},
            },),
        )
        fake = FakeGrafana(receiver=self.receiver(), nudge_receiver=nudge)
        code, out, backend = self.run_command(FakeHost(), fake)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.receiver_reads, ["page"])
        assert fake.tested is not None
        self.assertEqual(fake.tested[0].title, "page")
        self.assertEqual(fake.tested[1]["uid"], "page-email-0")
        self.assertEqual(len(backend.rows), 1)

    def test_failed_send_still_records_audit_and_returns_one(self) -> None:
        fake = FakeGrafana(
            receiver=self.receiver(),
            result=grafana.TestResult(False, 200, "smtp returned 550 for <recipient>", "fix", 550),
        )
        code, out, backend = self.run_command(FakeHost(), fake)
        self.assertEqual(code, 1)
        self.assertIn("send: refuse", out)
        self.assertIn("audit: ok", out)
        self.assertEqual(backend.rows[0].detail["outcome"], "failed")
        self.assertEqual(backend.rows[0].detail["smtp_code"], 550)

    def test_refused_grafana_sign_in_names_rotation_and_records_failure(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        lookup = self.page_lookup_reply()
        for installed in (False, True):
            report.set_installed_form(installed)
            for status in (401, 403):
                refusal = (status, {"message": "Fictitious refusal."})
                for replies in ((refusal,), (lookup, refusal)):
                    with self.subTest(installed=installed, status=status, during_post=len(replies) == 2):
                        code, out, backend = self.run_with_grafana_replies(*replies)
                        self.assertEqual(code, 1, out)
                        self.assertIn("grafana: ok", out)
                        send = next(line for line in out.splitlines() if line.startswith("send:"))
                        detail, fix = send.split(" Fix: ", 1)
                        self.assertTrue(detail.startswith("send: refuse —"), send)
                        self.assertTrue(detail.endswith(
                            f"Grafana refused the sign-in as {GRAFANA_ADMIN_USER}."
                        ), send)
                        self.assertEqual(fix, grafana.administrator_rotation_route())
                        self.assertIn("audit: ok", out)
                        self.assertEqual(len(backend.rows), 1)
                        self.assertEqual(backend.rows[0].detail["outcome"], "failed")
                        self.assertIsNone(backend.rows[0].detail["smtp_code"])

    def test_receiver_lookup_and_transport_failures_show_the_logs_fix(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for reply in (
                    (500, {"message": "Fictitious receiver lookup failure."}),
                    ConnectionRefusedError("Fictitious refused connection."),
                ):
                    with self.subTest(reply=reply):
                        code, out, backend = self.run_with_grafana_replies(reply)
                        self.assertEqual(code, 1, out)
                        send = next(line for line in out.splitlines() if line.startswith("send: refuse"))
                        assert_logs_fix(self, send.partition(" Fix: ")[2], ("grafana",), PRODUCTION_STACK)
                        self.assertIn("audit: ok", out)
                        self.assertEqual(backend.rows[0].detail["outcome"], "failed")

    def test_receiver_delivery_failure_keeps_the_smtp_fix_and_reply_code(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        lookup = self.page_lookup_reply()
        smtp_code = 550
        delivery = (200, {"status": "failure", "error": f"Fictitious SMTP reply {smtp_code}."})
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                code, out, backend = self.run_with_grafana_replies(lookup, delivery)
                self.assertEqual(code, 1, out)
                send = next(line for line in out.splitlines() if line.startswith("send: refuse"))
                self.assertEqual(
                    send.split(" Fix: ", 1)[1],
                    f"Run {report.command('preflight')}, then correct {secrets.secret_path('smtp_password')}.",
                )
                self.assertEqual(backend.rows[0].detail["smtp_code"], smtp_code)

    def test_missing_or_ambiguous_email_integration_fails_with_apply(self) -> None:
        cases = (None, self.receiver("slack"), self.receiver(count=2))
        for receiver in cases:
            with self.subTest(receiver=receiver):
                fake = FakeGrafana(receiver=receiver)
                code, out, backend = self.run_command(FakeHost(), fake)
                self.assertEqual(code, 1)
                self.assertIn("send: refuse", out)
                self.assertIn("apply", out)
                self.assertEqual(len(backend.rows), 1)
                self.assertEqual(backend.rows[0].detail["outcome"], "failed")

    def test_stored_destination_mismatch_fails_before_sending(self) -> None:
        fake = FakeGrafana(
            receiver=self.receiver(addresses="other@example.org;csa2@example.org")
        )
        code, out, backend = self.run_command(FakeHost(), fake)
        self.assertEqual(code, 1)
        self.assertIn("does not match the site file", out)
        self.assertIn("apply", out)
        self.assertIsNone(fake.tested)
        self.assertEqual(backend.rows[0].detail["outcome"], "failed")

    def test_precondition_refusals_stop_in_the_first_row(self) -> None:
        cases = (
            (FakeHost(euid=1000), "sudo"),
            (FakeHost(site=False), "site file"),
            (FakeHost(compose=""), "rendered Compose"),
            (FakeHost(compose="services: {}\n"), "apply"),
            (FakeHost(secret=None), "apply"),
        )
        for host, expected in cases:
            with self.subTest(expected=expected):
                code, out, backend = self.run_command(host, FakeGrafana(receiver=self.receiver()))
                self.assertEqual(code, 1)
                self.assertTrue(out.startswith("preconditions: refuse"))
                self.assertIn(expected, out)
                self.assertEqual(backend.rows, [])

    def test_root_and_rendered_stack_fixes_follow_the_invoked_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                command = "gideon" if installed else "sudo python3 -m gideon"
                root_command = "gideon" if installed else "python3 -m gideon"
                for host, expected in (
                    (
                        FakeHost(euid=1000),
                        "preconditions: refuse — root privileges are required. "
                        f"Fix: Run {root_command} alerts test as root, for example with sudo.\n",
                    ),
                    (
                        FakeHost(compose="services: {}\n"),
                        f"preconditions: refuse — rendered Compose has no grafana service. Fix: Run {command} apply, then retry.\n",
                    ),
                ):
                    with self.subTest(row=expected):
                        code, out, backend = self.run_command(host, FakeGrafana())
                        self.assertEqual(code, 1)
                        self.assertEqual(out, expected)
                        self.assertEqual(backend.rows, [])
                        if installed:
                            self.assertNotIn("python3 -m gideon", out)

    def test_empty_secret_refuses_before_factory_and_audit(self) -> None:
        host = FakeHost(secret="")
        fake = FakeGrafana(receiver=self.receiver())
        code, out, backend = self.run_command(host, fake)
        path = secrets.secret_path("grafana_admin_password")

        self.assertEqual(code, 1)
        self.assertIn(f"preconditions: refuse — Secret file is empty: {path}.", out)
        self.assertIn(f"Rewrite {path} in place from the office password manager, then retry.", out)
        self.assertEqual(fake.credentials, [])
        self.assertEqual(backend.rows, [])
        self.assertEqual(len(out.splitlines()), 1)

    def test_unreadable_secret_fix_names_password_manager_without_command(self) -> None:
        class UnreadableSecretHost(FakeHost):
            def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
                if str(path) == str(secrets.secret_path("grafana_admin_password")):
                    raise OSError("fictitious read failure")
                return super().read_text(path, encoding=encoding)

        code, out, backend = self.run_command(UnreadableSecretHost(), FakeGrafana())
        path = secrets.secret_path("grafana_admin_password")

        self.assertEqual(code, 1)
        self.assertIn(f"preconditions: refuse — Secret file is unreadable: {path}", out)
        self.assertIn(f"Rewrite {path} in place from the office password manager, then retry.", out)
        self.assertNotIn("apply", out)
        self.assertEqual(backend.rows, [])

    def test_grafana_refusal_names_logs_and_does_not_audit(self) -> None:
        code, out, backend = self.run_command(
            FakeHost(), FakeGrafana(ready=False, receiver=self.receiver())
        )
        self.assertEqual(code, 1)
        row = next(line for line in out.splitlines() if line.startswith("grafana: refuse"))
        self.assertEqual(row.split(" Fix: ", 1)[1], stack.logs_fix(RENDERED, "grafana"))
        self.assertEqual(backend.rows, [])


if __name__ == "__main__":
    unittest.main()
