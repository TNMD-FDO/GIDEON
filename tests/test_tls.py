"""TLS contracts: material validation, the ingress probe, and `tls reload`."""

import argparse
import contextlib
import io
import os
import ssl
import subprocess
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from forms_harness import COMMAND_PREFIXES, assert_logs_fix, command_form

from gideon.host import report, stack, tls
from gideon.host.render.services.caddy import CaddyService
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.stack import compose_argv
from gideon.host.sysio import Command, PathLike

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
HOSTNAME = "gideon.example.org"
ADDRESS = "192.0.2.10"
CERT, KEY, CA = tls.CERT_PATH, tls.KEY_PATH, tls.CA_PATH
RENDERED = "/etc/gideon/rendered"
PUBKEY = "-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----\n"
LEAF = "-----BEGIN CERTIFICATE-----\nMIIC\n-----END CERTIFICATE-----\n"
FINGERPRINT = "sha256 Fingerprint=81:2C:7A:46:FB:2D:27:AA\n"

Outcome = subprocess.CompletedProcess[str] | list[subprocess.CompletedProcess[str]]


def done(argv: tuple[str, ...], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), rc, stdout, stderr)


X509_PARSE = ("openssl", "x509", "-in", CERT, "-noout")
KEY_PARSE = ("openssl", "pkey", "-in", KEY, "-noout", "-passin", "pass:")
X509_PUB = ("openssl", "x509", "-in", CERT, "-noout", "-pubkey")
KEY_PUB = ("openssl", "pkey", "-in", KEY, "-pubout", "-passin", "pass:")
VERIFY = ("openssl", "verify", "-CAfile", CA, CERT)
CHECKHOST = ("openssl", "x509", "-in", CERT, "-noout", "-checkhost", HOSTNAME)
CHECKIP = ("openssl", "x509", "-in", CERT, "-noout", "-checkip", ADDRESS)
CHECKEND = ("openssl", "x509", "-in", CERT, "-noout", "-checkend", "0")
HANDSHAKE = ("openssl", "s_client", "-connect", "127.0.0.1:443", "-servername", HOSTNAME, "-verify_hostname", HOSTNAME, "-CAfile", CA, "-verify_return_error")
ADDRESS_HANDSHAKE = ("openssl", "s_client", "-connect", "127.0.0.1:443", "-noservername", "-verify_ip", ADDRESS, "-CAfile", CA, "-verify_return_error")
SERVED_FP = ("openssl", "x509", "-noout", "-fingerprint", "-sha256")
PLACED_FP = ("openssl", "x509", "-in", CERT, "-noout", "-fingerprint", "-sha256")
SERVED_ENDDATE = ("openssl", "x509", "-noout", "-enddate")
RECREATE = tuple(compose_argv(RENDERED, "up", "-d", "--no-deps", "--force-recreate", "caddy"))


def valid_material() -> dict[tuple[str, ...], Outcome]:
    return {
        X509_PARSE: done(X509_PARSE),
        KEY_PARSE: done(KEY_PARSE),
        X509_PUB: done(X509_PUB, stdout=PUBKEY),
        KEY_PUB: done(KEY_PUB, stdout=PUBKEY),
        VERIFY: done(VERIFY, stdout=f"{CERT}: OK\n"),
        CHECKHOST: done(CHECKHOST, stdout=f"Hostname {HOSTNAME} does match certificate\n"),
        CHECKEND: done(CHECKEND, stdout="Certificate will not expire\n"),
    }


def healthy_ingress() -> dict[tuple[str, ...], Outcome]:
    return {
        HANDSHAKE: done(HANDSHAKE, stdout=f"CONNECTED\n{LEAF}---\nVerify return code: 0 (ok)\n"),
        SERVED_FP: done(SERVED_FP, stdout=FINGERPRINT),
        PLACED_FP: done(PLACED_FP, stdout=FINGERPRINT),
    }


def matching_address() -> subprocess.CompletedProcess[str]:
    return done(CHECKIP, stdout=f"IP {ADDRESS} does match certificate\n")


def nonmatching_address() -> subprocess.CompletedProcess[str]:
    return done(CHECKIP, stdout=f"IP {ADDRESS} does NOT match certificate\n")


def healthy_address_ingress() -> dict[tuple[str, ...], Outcome]:
    return {
        **healthy_ingress(),
        ADDRESS_HANDSHAKE: done(ADDRESS_HANDSHAKE, stdout=f"CONNECTED\n{LEAF}---\n"),
    }


def address_connection(status: int = 302, location: str | None = "/grafana/") -> Mock:
    connection = Mock()
    connection.getresponse.return_value.status = status
    connection.getresponse.return_value.getheader.return_value = location
    return connection


class FakeHost:
    """Commands map argv → an outcome or a queue of outcomes; files is the set of existing paths."""

    def __init__(self, commands: Mapping[tuple[str, ...], Outcome], *, files: Mapping[str, str] | None = None, euid: int = 0) -> None:
        self.commands: dict[tuple[str, ...], Outcome] = dict(commands)
        self.files = dict(files or {})
        self.euid = euid
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.reads: list[str] = []

    def run(self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout
        command = tuple(argv)
        self.calls.append((command, input))
        outcome = self.commands.get(command)
        if isinstance(outcome, list):
            return outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if outcome is None:
            return subprocess.CompletedProcess(list(command), 127, "", "")
        return outcome

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        self.reads.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        self.files[os.fspath(path)] = text

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        raise NotImplementedError

    def geteuid(self) -> int:
        return self.euid


def material_files() -> dict[str, str]:
    return {CERT: "cert", KEY: "<never read>", CA: "ca"}


class Material(unittest.TestCase):
    def test_valid_material_passes_without_reading_the_key(self) -> None:
        host = FakeHost(valid_material(), files=material_files())
        self.assertEqual(tls.validate_material(host, HOSTNAME), ())
        self.assertEqual(host.reads, [])
        self.assertTrue(all(call[1] == "" for call in host.calls), "openssl must never wait on a terminal")

    def test_missing_file_names_its_fixed_home(self) -> None:
        files = material_files()
        del files[KEY]
        errors = tls.validate_material(FakeHost(valid_material(), files=files), HOSTNAME)
        self.assertEqual(len(errors), 1)
        self.assertIn(KEY, errors[0])
        self.assertIn("Fix:", errors[0])

    def test_each_openssl_failure_is_a_refusal(self) -> None:
        cases = {
            "cert parse": (X509_PARSE, done(X509_PARSE, 1, stderr="unable to load certificate")),
            "key parse": (KEY_PARSE, done(KEY_PARSE, 1, stderr="unable to load key")),
            "chain": (VERIFY, done(VERIFY, 2, stderr="unable to get local issuer certificate")),
            "hostname": (CHECKHOST, done(CHECKHOST, 1, stdout=f"Hostname {HOSTNAME} does NOT match certificate\n")),
            "expired": (CHECKEND, done(CHECKEND, 1, stdout="Certificate will expire\n")),
        }
        for label, (argv, outcome) in cases.items():
            with self.subTest(case=label):
                commands = valid_material()
                commands[argv] = outcome
                errors = tls.validate_material(FakeHost(commands, files=material_files()), HOSTNAME)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("Fix:", errors[0])

    def test_public_key_mismatch_names_both_files(self) -> None:
        commands = valid_material()
        commands[KEY_PUB] = done(KEY_PUB, stdout=PUBKEY.replace("MIIB", "MIIZ"))
        errors = tls.validate_material(FakeHost(commands, files=material_files()), HOSTNAME)
        self.assertEqual(len(errors), 1)
        self.assertIn(CERT, errors[0])
        self.assertIn(KEY, errors[0])

    def test_absent_openssl_names_the_package(self) -> None:
        errors = tls.validate_material(FakeHost({}, files=material_files()), HOSTNAME)
        self.assertTrue(errors)
        self.assertIn("apt-get install -y openssl", errors[0])

    def test_address_certificate_check_judges_exit_code_and_answer(self) -> None:
        for outcome, expected in (
            (matching_address(), None),
            (nonmatching_address(), "certificate does not match https_address"),
            (done(CHECKIP, stdout=""), "certificate does not match https_address"),
            (done(CHECKIP, 1, stdout=matching_address().stdout, stderr=ADDRESS), "openssl exit 1"),
            (done(CHECKIP, 127, stderr=ADDRESS), "openssl is not available"),
        ):
            with self.subTest(expected=expected):
                host = FakeHost({CHECKIP: outcome}, files=material_files())
                problem = tls.certificate_address_problem(
                    host, ADDRESS, after_reissue="then re-run apply", after_withdrawal="then re-run apply",
                    retry="then re-run apply",
                )
                self.assertEqual(host.calls, [(CHECKIP, "")])
                self.assertEqual(host.reads, [])
                if expected is None:
                    self.assertIsNone(problem)
                else:
                    assert problem is not None
                    self.assertIn(expected, problem.problem)
                    self.assertNotIn(ADDRESS, problem.problem + problem.fix)
                    if outcome.returncode == 127:
                        self.assertEqual(problem.fix, f"{tls._OPENSSL_REINSTALL}, then re-run apply.")
                    else:
                        self.assertIn("docs/runbooks/office-services-setup.md §4", problem.fix)
                        # Withdrawal is offered only for a readable certificate lacking the address.
                        withdrawal = outcome.returncode == 0
                        self.assertEqual("remove https_address" in problem.fix, withdrawal)

    def test_address_certificate_check_refuses_missing_file_and_tool_failures(self) -> None:
        endings = {
            "after_reissue": "run tls reload, then re-run apply",
            "after_withdrawal": "then re-run apply",
            "retry": "then re-run apply",
        }
        host = FakeHost({})
        problem = tls.certificate_address_problem(host, ADDRESS, **endings)
        assert problem is not None
        self.assertIn("TLS file is missing", problem.problem)
        self.assertNotIn("remove https_address", problem.fix)
        self.assertEqual(host.calls, [])
        with patch.object(host, "exists", side_effect=PermissionError(ADDRESS)):
            problem = tls.certificate_address_problem(host, ADDRESS, **endings)
        assert problem is not None
        self.assertIn("TLS file is unreadable", problem.problem)
        self.assertNotIn("remove https_address", problem.fix)
        self.assertNotIn(ADDRESS, problem.problem + problem.fix)
        self.assertEqual(host.calls, [])
        for error in (subprocess.TimeoutExpired(list(CHECKIP), 30), OSError(ADDRESS)):
            with self.subTest(error=type(error).__name__):
                host = FakeHost({}, files=material_files())
                with patch.object(host, "run", side_effect=error) as run:
                    problem = tls.certificate_address_problem(host, ADDRESS, **endings)
                assert problem is not None
                self.assertIn("openssl", problem.problem)
                # A check that could not run knows nothing of the certificate:
                # no reload, no withdrawal, only the caller's own command again.
                self.assertEqual(problem.fix, f"{tls._OPENSSL_REINSTALL}, then re-run apply.")
                run.assert_called_once_with(list(CHECKIP), input="", timeout=tls._OPENSSL_TIMEOUT)

    def test_address_certificate_fix_uses_each_callers_endings(self) -> None:
        for installed in (False, True):
            with command_form(installed):
                prefix = COMMAND_PREFIXES[installed]
                for command, withdrawal, expected_withdrawal in (
                    ("apply", f"then re-run {report.command('apply')}", f"then re-run {prefix} apply"),
                    ("secrets rotate example-secret",
                     f"run {report.command('apply')}, then re-run {report.command('secrets rotate example-secret')}",
                     f"run {prefix} apply, then re-run {prefix} secrets rotate example-secret"),
                ):
                    with self.subTest(installed=installed, command=command):
                        problem = tls.certificate_address_problem(
                            FakeHost({CHECKIP: nonmatching_address()}, files=material_files()),
                            ADDRESS,
                            after_reissue=f"then re-run {report.command(command)}",
                            after_withdrawal=withdrawal,
                            retry=f"then re-run {report.command(command)}",
                        )
                        assert problem is not None
                        self.assertEqual(
                            problem.fix,
                            "Install a certificate covering the hostname and https_address as described in "
                            f"docs/runbooks/office-services-setup.md §4, then re-run {prefix} {command}. "
                            f"Or remove https_address from /etc/gideon/site.yaml, {expected_withdrawal}.",
                        )
                        self.assertNotIn(ADDRESS, problem.problem + problem.fix)

    def test_validate_material_checks_address_after_hostname_and_collects_errors(self) -> None:
        commands = {**valid_material(), CHECKIP: matching_address()}
        host = FakeHost(commands, files=material_files())
        self.assertEqual(tls.validate_material(host, HOSTNAME, address=ADDRESS), ())
        self.assertEqual(
            [call[0] for call in host.calls],
            [X509_PARSE, KEY_PARSE, X509_PUB, KEY_PUB, VERIFY, CHECKHOST, CHECKIP, CHECKEND],
        )
        self.assertEqual(host.reads, [])
        commands[CHECKIP] = nonmatching_address()
        commands[CHECKEND] = done(CHECKEND, 1, stderr="certificate has expired")
        errors = tls.validate_material(FakeHost(commands, files=material_files()), HOSTNAME, address=ADDRESS)
        self.assertEqual(len(errors), 2)
        self.assertIn("certificate does not match https_address", errors[0])
        self.assertIn("certificate expiry check failed", errors[1])
        self.assertNotIn(ADDRESS, "\n".join(errors))


class Probe(unittest.TestCase):
    def test_public_fingerprint_helpers_use_the_bounded_probe_vectors(self) -> None:
        commands = healthy_ingress()
        custom_handshake = (
            "openssl",
            "s_client",
            "-connect",
            "192.168.122.10:443",
            "-servername",
            HOSTNAME,
            "-verify_hostname",
            HOSTNAME,
            "-CAfile",
            "/tmp/acceptance-ca.pem",
            "-verify_return_error",
        )
        commands[custom_handshake] = done(
            custom_handshake,
            stdout=f"CONNECTED\n{LEAF}---\nVerify return code: 0 (ok)\n",
        )
        host = FakeHost(commands)
        served = tls.served_fingerprint(
            host,
            connect="192.168.122.10:443",
            hostname=HOSTNAME,
            cafile="/tmp/acceptance-ca.pem",
        )
        self.assertEqual(served, "812c7a46fb2d27aa")
        self.assertEqual(
            host.calls[0][0],
            custom_handshake,
        )
        placed = tls.file_fingerprint(host, CERT)
        self.assertEqual(placed, "812c7a46fb2d27aa")
        self.assertEqual(host.calls[-1][0], PLACED_FP)

    def test_public_fingerprint_helpers_return_problems_for_bad_fingerprints(self) -> None:
        commands = healthy_ingress()
        commands[SERVED_FP] = done(SERVED_FP, stdout="not a fingerprint\n")
        result = tls.served_fingerprint(
            FakeHost(commands),
            connect="192.168.122.10:443",
            hostname=HOSTNAME,
            cafile=CA,
        )
        self.assertIsInstance(result, tls.Problem)

        commands = healthy_ingress()
        commands[PLACED_FP] = done(PLACED_FP, stdout="not a fingerprint\n")
        result = tls.file_fingerprint(FakeHost(commands), CERT)
        self.assertIsInstance(result, tls.Problem)

    def test_served_leaf_matches_placed_certificate(self) -> None:
        host = FakeHost(healthy_ingress())
        result = tls.probe_ingress(host, HOSTNAME, sleep=lambda _: None)
        self.assertTrue(result.ok, result)
        self.assertIn(CERT, result.detail)
        self.assertEqual(host.calls[1], (SERVED_FP, LEAF.rstrip("\n")))

    def test_slow_start_is_retried_then_passes(self) -> None:
        commands = healthy_ingress()
        ok = commands[HANDSHAKE]
        assert not isinstance(ok, list)
        commands[HANDSHAKE] = [done(HANDSHAKE, 1, stderr="connect:errno=111"), done(HANDSHAKE, 1, stderr="connect:errno=111"), ok]
        naps: list[float] = []
        result = tls.probe_ingress(FakeHost(commands), HOSTNAME, attempts=5, sleep=naps.append)
        self.assertTrue(result.ok)
        self.assertEqual(len(naps), 2)

    def test_exhausted_attempts_fail_with_the_logs_fix(self) -> None:
        commands = healthy_ingress()
        commands[HANDSHAKE] = done(HANDSHAKE, 1, stderr="connect:errno=111")
        naps: list[float] = []
        result = tls.probe_ingress(FakeHost(commands), HOSTNAME, attempts=3, sleep=naps.append)
        self.assertFalse(result.ok)
        self.assertIn("after 3 attempts", result.detail)
        self.assertEqual(result.fix, stack.logs_fix(RENDERED, CaddyService.name))
        self.assertEqual(len(naps), 2)

    def test_fingerprint_mismatch_is_not_retried(self) -> None:
        commands = healthy_ingress()
        commands[PLACED_FP] = done(PLACED_FP, stdout=FINGERPRINT.replace("81:2C", "00:00"))
        naps: list[float] = []
        host = FakeHost(commands)
        result = tls.probe_ingress(host, HOSTNAME, attempts=5, sleep=naps.append)
        self.assertFalse(result.ok)
        self.assertIn("does not match", result.detail)
        self.assertEqual(naps, [])
        self.assertEqual(sum(call[0] == HANDSHAKE for call in host.calls), 1)

    def test_fingerprint_timeout_is_a_probe_failure_not_a_traceback(self) -> None:
        class TimingOutHost(FakeHost):
            def run(self, argv: Command, **kwargs: object) -> subprocess.CompletedProcess[str]:
                if tuple(argv) == SERVED_FP:
                    raise subprocess.TimeoutExpired(list(argv), 30)
                return super().run(argv, **kwargs)  # type: ignore[arg-type]

        result = tls.probe_ingress(TimingOutHost(healthy_ingress()), HOSTNAME, sleep=lambda _: None)
        self.assertFalse(result.ok)
        self.assertIn("openssl", result.detail)

    def test_handshake_without_a_certificate_fails(self) -> None:
        commands = healthy_ingress()
        commands[HANDSHAKE] = done(HANDSHAKE, 0, stdout="CONNECTED\n")
        result = tls.probe_ingress(FakeHost(commands), HOSTNAME, sleep=lambda _: None)
        self.assertFalse(result.ok)

    def test_served_fingerprint_uses_no_sni_and_verifies_ip(self) -> None:
        host = FakeHost(healthy_address_ingress())
        self.assertEqual(
            tls.served_fingerprint(host, connect="127.0.0.1:443", hostname=HOSTNAME, cafile=CA, address=ADDRESS),
            "812c7a46fb2d27aa",
        )
        self.assertEqual(host.calls, [(ADDRESS_HANDSHAKE, ""), (SERVED_FP, LEAF.rstrip("\n"))])

    def test_address_probe_uses_the_supplied_target_and_files_for_both_origins(self) -> None:
        connect_address, connect_port = "127.0.0.1", 10443
        cafile, leaf_path = Path("/tmp/fixture-ca.pem"), Path("/tmp/fixture-leaf.pem")
        connect = f"{connect_address}:{connect_port}"
        name_argv = ("openssl", "s_client", "-connect", connect, "-servername", HOSTNAME,
                     "-verify_hostname", HOSTNAME, "-CAfile", str(cafile), "-verify_return_error")
        address_argv = ("openssl", "s_client", "-connect", connect, "-noservername", "-verify_ip",
                        ADDRESS, "-CAfile", str(cafile), "-verify_return_error")
        placed_argv = ("openssl", "x509", "-in", str(leaf_path), "-noout", "-fingerprint", "-sha256")
        host = FakeHost({
            name_argv: [done(name_argv, 1), done(name_argv, stdout=LEAF)],
            address_argv: done(address_argv, stdout=LEAF),
            SERVED_FP: done(SERVED_FP, stdout=FINGERPRINT),
            placed_argv: done(placed_argv, stdout=FINGERPRINT),
        })
        connection = address_connection()
        expected_calls = [name_argv, name_argv, SERVED_FP, placed_argv, address_argv, SERVED_FP]
        naps: list[float] = []

        def make_connection(*args: object, **kwargs: object) -> Mock:
            self.assertEqual([call[0] for call in host.calls], expected_calls)
            return connection

        factory = Mock(side_effect=make_connection)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with patch.object(tls.ssl, "create_default_context", return_value=context) as create_context:
            result = tls.probe_ingress(
                host, HOSTNAME, address=ADDRESS, connect_address=connect_address,
                connect_port=connect_port, cafile=cafile, leaf_path=leaf_path,
                connection_factory=factory, sleep=naps.append,
            )
        self.assertTrue(result.ok, result)
        self.assertIn("Both HTTPS origins verified", result.detail)
        self.assertNotIn(ADDRESS, result.detail)
        self.assertEqual(result.fix, "")
        self.assertEqual(naps, [tls._PROBE_RETRY_SECONDS])
        create_context.assert_called_once_with(cafile=str(cafile))
        factory.assert_called_once_with(connect_address, connect_port, context=context,
                                        server_hostname=ADDRESS, timeout=tls._PROBE_TIMEOUT)
        connection.request.assert_called_once_with("GET", "/grafana", headers={"Host": ADDRESS})
        connection.getresponse.assert_called_once_with()
        connection.getresponse.return_value.close.assert_called_once_with()
        connection.close.assert_called_once_with()

    def test_address_probe_refuses_handshake_and_fingerprint_failures_without_retry(self) -> None:
        for installed in (False, True):
            with command_form(installed):
                prefix = COMMAND_PREFIXES[installed]
                for argv, outcome, expected in (
                    (ADDRESS_HANDSHAKE, done(ADDRESS_HANDSHAKE, 1, stderr=ADDRESS), "handshake failed"),
                    (ADDRESS_HANDSHAKE, done(ADDRESS_HANDSHAKE, 127, stderr=ADDRESS), "openssl is not available"),
                    (ADDRESS_HANDSHAKE, done(ADDRESS_HANDSHAKE), "no certificate"),
                    (SERVED_FP, done(SERVED_FP, 1, stderr=ADDRESS), "fingerprint failed"),
                    (SERVED_FP, done(SERVED_FP, stdout="bad fingerprint"), "no SHA-256 fingerprint"),
                    (SERVED_FP, done(SERVED_FP, stdout=FINGERPRINT.replace("81:2C", "00:00")), "does not match"),
                ):
                    with self.subTest(installed=installed, expected=expected):
                        commands = healthy_address_ingress()
                        commands[argv] = [done(SERVED_FP, stdout=FINGERPRINT), outcome] if argv == SERVED_FP else outcome
                        host = FakeHost(commands)
                        naps: list[float] = []
                        factory = Mock()
                        result = tls.probe_ingress(host, HOSTNAME, address=ADDRESS, sleep=naps.append, connection_factory=factory)
                        self.assertFalse(result.ok)
                        self.assertIn(expected, result.detail)
                        self.assertIn("address origin", result.detail)
                        self.assertNotIn(ADDRESS, result.detail + result.fix)
                        self.assertTrue(result.fix.endswith(f"Run {prefix} apply, then read Caddy's logs with {prefix} logs caddy."))
                        self.assertEqual(naps, [])
                        self.assertEqual([call[0] for call in host.calls].count(ADDRESS_HANDSHAKE), 1)
                        factory.assert_not_called()

    def test_address_handshake_timeout_does_not_echo_argv(self) -> None:
        host = FakeHost({})
        with patch.object(host, "run", side_effect=subprocess.TimeoutExpired(list(ADDRESS_HANDSHAKE), 15)) as run:
            problem = tls.served_fingerprint(host, connect="127.0.0.1:443", hostname=HOSTNAME, cafile=CA, address=ADDRESS)
        assert isinstance(problem, tls.Problem)
        self.assertIn("could not run openssl s_client", problem.problem)
        self.assertNotIn(ADDRESS, problem.problem + problem.fix)
        self.assertIn("apt-get install -y openssl", problem.fix)
        run.assert_called_once_with(list(ADDRESS_HANDSHAKE), input="", timeout=tls._PROBE_TIMEOUT)

    def test_address_route_refuses_wrong_answers_and_connection_failure_once(self) -> None:
        for installed in (False, True):
            with command_form(installed):
                prefix = COMMAND_PREFIXES[installed]
                for status, location, error, expected in (
                    (200, None, None, "web front is not serving the address origin"),
                    (302, f"https://{ADDRESS}/grafana/", None, "did not redirect /grafana to /grafana/"),
                    (500, None, None, "returned HTTP 500"),
                    (302, "/grafana/", OSError(ADDRESS), "HTTPS request to the address origin failed"),
                ):
                    with self.subTest(installed=installed, expected=expected):
                        host = FakeHost(healthy_address_ingress())
                        connection = address_connection(status, location)
                        if error is not None:
                            connection.request.side_effect = error
                        factory = Mock(return_value=connection)
                        naps: list[float] = []
                        with patch.object(tls.ssl, "create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)):
                            result = tls.probe_ingress(host, HOSTNAME, address=ADDRESS,
                                                       connection_factory=factory, sleep=naps.append)
                        self.assertFalse(result.ok)
                        self.assertIn(expected, result.detail)
                        self.assertNotIn(ADDRESS, result.detail + result.fix)
                        self.assertEqual(result.fix, f"Run {prefix} apply, then read Caddy's logs with {prefix} logs caddy.")
                        self.assertEqual(naps, [])
                        self.assertEqual([call[0] for call in host.calls],
                                         [HANDSHAKE, SERVED_FP, PLACED_FP, ADDRESS_HANDSHAKE, SERVED_FP])
                        factory.assert_called_once()
                        connection.request.assert_called_once_with("GET", "/grafana", headers={"Host": ADDRESS})
                        connection.close.assert_called_once_with()

    def test_address_probe_is_skipped_when_hostname_fingerprint_differs(self) -> None:
        commands = healthy_address_ingress()
        commands[PLACED_FP] = done(PLACED_FP, stdout=FINGERPRINT.replace("81:2C", "00:00"))
        host = FakeHost(commands)
        factory = Mock()
        result = tls.probe_ingress(host, HOSTNAME, address=ADDRESS, connection_factory=factory)
        self.assertFalse(result.ok)
        self.assertEqual([call[0] for call in host.calls], [HANDSHAKE, SERVED_FP, PLACED_FP])
        factory.assert_not_called()


class ServedExpiry(unittest.TestCase):
    def test_handshake_and_x509_stdin_return_aware_utc_expiry(self) -> None:
        handshake = (
            "openssl", "s_client", "-connect", "192.0.2.12:443", "-servername",
            HOSTNAME, "-verify_hostname", HOSTNAME, "-CAfile", "/tmp/fake-ca.pem",
            "-verify_return_error",
        )
        host = FakeHost(
            {
                handshake: done(handshake, stdout=f"CONNECTED\n{LEAF}---\n"),
                SERVED_ENDDATE: done(SERVED_ENDDATE, stdout="notAfter=Jan  2 03:04:05 2099 GMT\n"),
            }
        )
        result = tls.served_expiry(
            host,
            connect="192.0.2.12:443",
            hostname=HOSTNAME,
            cafile="/tmp/fake-ca.pem",
        )
        self.assertEqual(result, datetime(2099, 1, 2, 3, 4, 5, tzinfo=UTC))
        self.assertEqual(host.calls[0][0], handshake)
        self.assertEqual(host.calls[1], (SERVED_ENDDATE, LEAF.rstrip("\n")))

    def test_handshake_missing_certificate_and_bad_expiry_return_problems(self) -> None:
        handshake = HANDSHAKE
        for stdout, enddate, expected in (
            ("CONNECTED\n", None, "no certificate"),
            (f"CONNECTED\n{LEAF}---\n", "notAfter=unparseable\n", "invalid expiry"),
            (f"CONNECTED\n{LEAF}---\n", "", "no expiry date"),
        ):
            with self.subTest(expected=expected):
                commands: dict[tuple[str, ...], Outcome] = {
                    handshake: done(handshake, stdout=stdout),
                }
                if enddate is not None:
                    commands[SERVED_ENDDATE] = done(SERVED_ENDDATE, stdout=enddate)
                result = tls.served_expiry(
                    FakeHost(commands),
                    connect="127.0.0.1:443",
                    hostname=HOSTNAME,
                    cafile=CA,
                )
                self.assertIsInstance(result, tls.Problem)
                assert isinstance(result, tls.Problem)
                self.assertIn(expected, result.problem)
                self.assertTrue(result.fix)

    def test_handshake_failure_preserves_caddy_fix(self) -> None:
        result = tls.served_expiry(
            FakeHost({HANDSHAKE: done(HANDSHAKE, rc=1, stderr="connection refused")}),
            connect="127.0.0.1:443",
            hostname=HOSTNAME,
            cafile=CA,
        )
        self.assertIsInstance(result, tls.Problem)
        assert isinstance(result, tls.Problem)
        self.assertIn("handshake failed", result.problem)
        self.assertEqual(result.fix, stack.logs_fix(RENDERED, CaddyService.name))


def reload(host: FakeHost) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = tls.run_tls_reload(argparse.Namespace(), host=host, site_path="/tmp/site.yaml", rendered_dir=RENDERED)
    return code, out.getvalue(), err.getvalue()


def reload_files(*, compose: bool = True, address: str | None = None) -> dict[str, str]:
    files = material_files()
    files["/tmp/site.yaml"] = EXAMPLE.read_text()
    if address is not None:
        files["/tmp/site.yaml"] += f"\nhttps_address: {address}\n"
    if compose:
        files[f"{RENDERED}/compose.yaml"] = "name: gideon\n"
    return files


class Reload(unittest.TestCase):
    def test_root_and_missing_compose_fixes_follow_the_invoked_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                root_command = "gideon" if installed else "python3 -m gideon"
                apply_command = "gideon" if installed else "sudo python3 -m gideon"

                code, out, err = reload(FakeHost({}, files=reload_files(), euid=1000))
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    f"gideon tls reload: root is required. Fix: Run {root_command} tls reload as root, for example with sudo.\n",
                )

                code, out, err = reload(FakeHost({}, files=reload_files(compose=False)))
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    f"gideon tls reload: rendered Compose file is missing: {RENDERED}/compose.yaml. Fix: Run {apply_command} apply, then retry.\n",
                )
                if installed:
                    self.assertNotIn("python3 -m gideon", err)

    def test_root_required(self) -> None:
        code, _, err = reload(FakeHost({}, files=reload_files(), euid=1000))
        self.assertEqual(code, 1)
        self.assertIn("Fix:", err)

    def test_missing_rendered_compose_points_at_apply(self) -> None:
        code, _, err = reload(FakeHost({}, files=reload_files(compose=False)))
        self.assertEqual(code, 1)
        self.assertIn("gideon apply", err)

    def test_invalid_material_stops_before_caddy_is_touched(self) -> None:
        commands = valid_material()
        commands[CHECKEND] = done(CHECKEND, 1, stdout="Certificate will expire\n")
        host = FakeHost(commands, files=reload_files())
        code, _, err = reload(host)
        self.assertEqual(code, 1)
        self.assertIn("Fix:", err)
        self.assertNotIn(RECREATE, [call[0] for call in host.calls])

    def test_recreate_failure_prints_the_logs_fix(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                commands = {**valid_material(), RECREATE: done(RECREATE, 1, stderr="no such service")}
                code, out, err = reload(FakeHost(commands, files=reload_files()))
                self.assertEqual((code, err), (1, ""))
                row = next(line for line in out.splitlines() if line.startswith("recreate: refuse"))
                detail, _, read = row.partition(" Fix: ")
                self.assertIn("no such service", detail)
                assert_logs_fix(self, read, (CaddyService.name,), PRODUCTION_STACK)

    def test_success_reports_three_stages(self) -> None:
        commands = {**valid_material(), **healthy_ingress(), RECREATE: done(RECREATE)}
        host = FakeHost(commands, files=reload_files())
        code, out, err = reload(host)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual([line.split(":")[0] for line in lines], ["material", "recreate", "ingress"])
        self.assertTrue(all(": ok" in line for line in lines))
        self.assertIn(RECREATE, [call[0] for call in host.calls])

    def test_reload_refuses_certificate_without_address_before_recreate(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                prefix = COMMAND_PREFIXES[installed]
                host = FakeHost({**valid_material(), CHECKIP: nonmatching_address()}, files=reload_files(address=ADDRESS))
                code, out, err = reload(host)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("certificate does not match https_address", err)
                self.assertNotIn(ADDRESS, err)
                self.assertEqual(
                    err.partition(" Fix: ")[2],
                    "Install a certificate covering the hostname and https_address as described in "
                    f"docs/runbooks/office-services-setup.md §4, then re-run {prefix} tls reload. "
                    f"Or remove https_address from /etc/gideon/site.yaml, run {prefix} render, "
                    f"then re-run {prefix} tls reload, then run {prefix} apply if the address had been applied.\n",
                )
                self.assertEqual([call[0] for call in host.calls],
                                 [X509_PARSE, KEY_PARSE, X509_PUB, KEY_PUB, VERIFY, CHECKHOST, CHECKIP, CHECKEND])

    def test_reload_with_address_reports_three_stages(self) -> None:
        commands = {**valid_material(), CHECKIP: matching_address(), **healthy_address_ingress(), RECREATE: done(RECREATE)}
        host = FakeHost(commands, files=reload_files(address=ADDRESS))
        connection = address_connection()
        with (patch.object(tls.ssl, "create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
              patch.object(tls, "SniHTTPSConnection", return_value=connection) as factory):
            code, out, err = reload(host)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual([line.split(":")[0] for line in lines], ["material", "recreate", "ingress"])
        self.assertTrue(all(": ok" in line for line in lines))
        self.assertIn("Both HTTPS origins verified", lines[-1])
        self.assertNotIn(ADDRESS, out)
        self.assertEqual([call[0] for call in host.calls],
                         [X509_PARSE, KEY_PARSE, X509_PUB, KEY_PUB, VERIFY, CHECKHOST, CHECKIP, CHECKEND,
                          RECREATE, HANDSHAKE, SERVED_FP, PLACED_FP, ADDRESS_HANDSHAKE, SERVED_FP])
        factory.assert_called_once()
        connection.request.assert_called_once_with("GET", "/grafana", headers={"Host": ADDRESS})

    def test_reload_address_route_refusal_reports_ingress_fix_in_both_forms(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                commands = {**valid_material(), CHECKIP: matching_address(), **healthy_address_ingress(), RECREATE: done(RECREATE)}
                host = FakeHost(commands, files=reload_files(address=ADDRESS))
                with (patch.object(tls.ssl, "create_default_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)),
                      patch.object(tls, "SniHTTPSConnection", return_value=address_connection(200, None))):
                    code, out, err = reload(host)
                self.assertEqual((code, err), (1, ""))
                lines = out.splitlines()
                self.assertEqual([line.split(" — ")[0] for line in lines],
                                 ["material: ok", "recreate: ok", "ingress: refuse"])
                detail, _, fix = lines[-1].partition(" Fix: ")
                self.assertIn("web front is not serving the address origin", detail)
                self.assertNotIn(ADDRESS, out)
                prefix = COMMAND_PREFIXES[installed]
                self.assertEqual(fix, f"Run {prefix} apply, then read Caddy's logs with {prefix} logs caddy.")


class Stack(unittest.TestCase):
    def test_compose_argv_is_pinned(self) -> None:
        self.assertEqual(
            compose_argv("/etc/gideon/rendered", "ps", "--all"),
            ["docker", "compose", "--project-directory", "/etc/gideon/rendered", "-f", "/etc/gideon/rendered/compose.yaml", "ps", "--all"],
        )
