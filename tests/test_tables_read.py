"""Session table reads through the CLI and a fake Postgres reader."""

import argparse
import base64
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from functools import partial
from typing import TextIO
from unittest.mock import Mock, patch

from forms_harness import host_without_units
from test_stores import FakeHost as StoreHost

from gideon.cli import main
from gideon.host import report, stack, stores, tablesread
from gideon.host.render.worker import WORKER_DATABASE_HOST, WORKER_DATABASE_NAME

SCRIPT = "\n  SELECT 'fictitious observatory' AS label;\n\nSELECT 7 AS count;"
CSV = 'label\n"fictitious observatory,\r\ncafé"\ncount\n7'
ENCODED = base64.b64encode(CSV.encode()).decode()
DIAGNOSTIC = "FICTITIOUS_CHILD_DIAGNOSTIC"
STATUS_FIX = "Check the Postgres service with gideon status, then retry."
INPUT_FIX = "Run gideon tables read < file.sql with a plain SQL file."
TIMEOUT_FIX = "Narrow the query or split the script, then run gideon tables read again."


class FakeHost(StoreHost):
    """Record the reader call and return a planted result."""

    def __init__(
        self, *, status: int = 0, diagnostic: str = "", uid: int = 0, stdout: str = ENCODED,
    ) -> None:
        self.uid = uid
        stderr = f"{diagnostic}\n{DIAGNOSTIC}\n"
        super().__init__(lambda argv, _: subprocess.CompletedProcess(argv, status, stdout, stderr), {})

    def geteuid(self) -> int:
        return self.uid


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def invoke(
    host: FakeHost, *flags: str, installed: bool = False, stdin: TextIO | None = None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    environment = {report.GIDEON_INSTALLED_COMMAND: "1"} if installed else {}
    with (
        (io.StringIO(SCRIPT) if stdin is None else stdin) as source,
        patch.dict(os.environ, environment, clear=True),
        patch.object(report, "_installed_form", False),
        patch.object(tablesread, "RealHost", return_value=host),
        patch("sys.stdin", source),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = main(["tables", "read", *flags], host=host_without_units())
    return code, out.getvalue(), err.getvalue()


class TablesRead(unittest.TestCase):
    def assert_private_key(self, host: FakeHost, stdout: str, stderr: str) -> str:
        (argv, stdin), = host.calls
        assert stdin is not None
        first_line, _, script = stdin.partition("\n")
        self.assertRegex(first_line, r"^\\restrict [A-Za-z0-9]+$")
        self.assertEqual(script, SCRIPT)
        key = first_line.removeprefix("\\restrict ")
        self.assertFalse(any(key in arg for arg in argv))
        self.assertNotIn(key, stdout)
        self.assertNotIn(key, stderr)
        return key

    def test_runs_bounded_psql_with_ordered_bindings_and_prints_csv_verbatim(self) -> None:
        host = FakeHost()
        rendered = "/tmp/fictitious-rendered"
        key = "FictitiousRestrictKey37"
        out, err = io.StringIO(), io.StringIO()
        with (
            io.StringIO(SCRIPT) as stdin,
            patch.object(host, "run", wraps=host.run) as run,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = tablesread.run_tables_read(
                argparse.Namespace(set=["label_7=fictitious café=a", "count=7", "empty="]),
                host=host, rendered_dir=rendered, stdin=stdin, key=lambda: key,
            )
        self.assertEqual((code, out.getvalue(), err.getvalue()), (0, CSV, ""))
        run.assert_called_once_with(
            stack.exec_argv(
                rendered, WORKER_DATABASE_HOST,
                "bash", "-c", tablesread._BOUNDED_OUTPUT, "bash",
                str(tablesread._OUTPUT_BOUND), str(tablesread._STDERR_BOUND),
                "psql", "-X", "-q", "--csv", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate",
                "-v", f"FETCH_COUNT={tablesread._FETCH_COUNT}",
                "-v", "label_7=fictitious café=a", "-v", "count=7", "-v", "empty=",
                "-U", "gideon_ro_session", "-d",
                f"dbname={WORKER_DATABASE_NAME} options='-c statement_timeout={tablesread._STATEMENT_TIMEOUT}s'",
                "-f", "-",
            ),
            input=f"\\restrict {key}\n{SCRIPT}",
            timeout=tablesread._HOST_TIMEOUT,
        )
        self.assertEqual(self.assert_private_key(host, out.getvalue(), err.getvalue()), key)

    def test_default_key_is_fresh_on_each_run(self) -> None:
        host = FakeHost()
        code, out, err = invoke(host)
        self.assertEqual((code, out, err), (0, CSV, ""))
        first_key = self.assert_private_key(host, out, err)
        host.calls.clear()

        code, out, err = invoke(host)
        self.assertEqual((code, out, err), (0, CSV, ""))
        self.assertNotEqual(first_key, self.assert_private_key(host, out, err))

    def test_reader_role_has_no_secret_and_wrapper_uses_the_overflow_status(self) -> None:
        self.assertIn(tablesread._SESSION_ROLE, {spec.name for spec in stores.ROLE_SPECS if spec.secret_name is None})
        self.assertIn(
            f"if (( size > bound )); then\n    exit {tablesread._OVERFLOW_STATUS}\nfi\n",
            tablesread._BOUNDED_OUTPUT,
        )

    def assert_refusal(
        self, host: FakeHost, problem: str, fix: str, *, flags: tuple[str, ...] = (),
        stdin: Callable[[], TextIO] | None = None, reads: int = 0, root: bool = True,
    ) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed):
                host.calls.clear()
                code, out, err = invoke(host, *flags, installed=installed, stdin=None if stdin is None else stdin())
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn(DIAGNOSTIC, err)
                refusal, = err.splitlines()
                detail, separator, actual_fix = refusal.partition(" Fix: ")
                self.assertEqual((detail, separator), (f"gideon tables read: {problem}", " Fix: "))
                if installed:
                    self.assertEqual(actual_fix, fix)
                else:
                    prefix = "sudo python3 -m gideon " if root else "python3 -m gideon "
                    self.assertEqual(actual_fix, fix.replace("gideon ", prefix))
                self.assertEqual(len(host.calls), reads)
                if reads:
                    self.assert_private_key(host, out, err)

    def test_root_is_required_before_any_child(self) -> None:
        self.assert_refusal(
            FakeHost(uid=1234), "root is required.",
            "Run gideon tables read as root, for example with sudo.", root=False,
        )

    def test_refuses_terminal_and_blank_input_before_any_child(self) -> None:
        self.assert_refusal(
            FakeHost(), "plain SQL must come from a file or pipe.", INPUT_FIX, stdin=lambda: Terminal(SCRIPT),
        )
        for text in ("", " \t\n\r"):
            with self.subTest(text=text):
                self.assert_refusal(
                    FakeHost(), "the SQL script is empty.", INPUT_FIX, stdin=partial(io.StringIO, text),
                )

    def test_refuses_undecodable_input_before_any_child(self) -> None:
        def undecodable_input(errors: str) -> TextIO:
            return io.TextIOWrapper(io.BytesIO(b"\xff"), encoding="utf-8", errors=errors)

        for errors in ("strict", "surrogateescape"):
            with self.subTest(errors=errors):
                self.assert_refusal(
                    FakeHost(), "the SQL script could not be decoded as text.", INPUT_FIX,
                    stdin=partial(undecodable_input, errors),
                )

    def test_refuses_invalid_bindings_before_any_child(self) -> None:
        fix = (
            "Run gideon tables read with --set NAME=VALUE for each variable. "
            "Use distinct names starting with a lowercase letter and containing only lowercase "
            "letters, digits, or underscores. Values must contain no NULs or line breaks."
        )
        for flags in (
            ("--set", "label"), ("--set", "ON_ERROR_STOP=off"), ("--set", "7label=one"),
            ("--set", "label.with.dot=one"), ("--set", "label=one", "--set", "label=two"),
            ("--set", "label=one\x00two"), ("--set", "label=one\ntwo"), ("--set", "label=one\rtwo"),
        ):
            with self.subTest(flags=flags):
                self.assert_refusal(FakeHost(), "invalid or repeated --set binding.", fix, flags=flags)

    def test_refuses_an_unavailable_reader_or_unreadable_result(self) -> None:
        for error, problem in (
            (OSError(DIAGNOSTIC), "the Postgres reader could not run."),
            (UnicodeDecodeError("utf-8", b"\xff", 0, 1, DIAGNOSTIC),
             "the Postgres reader returned an unreadable result."),
        ):
            with self.subTest(error=type(error).__name__):
                host = FakeHost()
                host.respond = Mock(side_effect=error)
                self.assert_refusal(host, problem, STATUS_FIX, reads=1)
        for stdout in ("not base64!", base64.b64encode(b"\xff").decode()):
            with self.subTest(stdout=stdout):
                self.assert_refusal(
                    FakeHost(stdout=stdout), "the Postgres reader returned an unreadable result.",
                    STATUS_FIX, reads=1,
                )
        self.assert_refusal(
            FakeHost(status=127), "the Postgres reader could not run (exit 127).", STATUS_FIX, reads=1,
        )

    def test_reports_overflow_with_the_output_fix(self) -> None:
        self.assert_refusal(
            FakeHost(status=tablesread._OVERFLOW_STATUS), "the CSV result exceeded the output limit.",
            "Use a LIMIT, an aggregate, or a narrower query, then run gideon tables read again.", reads=1,
        )

    def test_host_and_statement_timeouts_use_timeout_refusals(self) -> None:
        host = FakeHost()
        host.respond = Mock(side_effect=subprocess.TimeoutExpired(
            "fictitious reader", tablesread._HOST_TIMEOUT, output=CSV, stderr=DIAGNOSTIC,
        ))
        with patch.object(tablesread, "_refuse", wraps=tablesread._refuse) as refuse:
            self.assert_refusal(
                host, "the Postgres reader timed out.",
                f"{TIMEOUT_FIX} If a statement may still be running, read pg_stat_activity with gideon tables read.",
                reads=1,
            )
            self.assert_refusal(
                FakeHost(status=3, diagnostic="ERROR:  57014"),
                "a SQL statement timed out (SQLSTATE 57014).", TIMEOUT_FIX, reads=1,
            )
        self.assertEqual(refuse.call_count, 4)
        for refusal in refuse.call_args_list:
            self.assertIsInstance(refusal.args[0], report.Timeout)

    def test_failed_connections_distinguish_the_missing_role_from_other_errors(self) -> None:
        self.assert_refusal(
            FakeHost(
                status=2,
                diagnostic='psql: error: connection to server on socket "/fictitious/socket" failed: '
                           f'FATAL:  role "{tablesread._SESSION_ROLE}" does not exist',
            ),
            "the session reader role is missing.", "Run gideon apply, then retry.", reads=1,
        )
        self.assert_refusal(
            FakeHost(status=2, diagnostic="psql: error: connection refused"),
            "the Postgres connection failed (exit 2).", STATUS_FIX, reads=1,
        )

    def test_missing_or_denied_relations_get_the_two_part_fix(self) -> None:
        for state in ("42P01", "42501", "3F000"):
            with self.subTest(state=state):
                self.assert_refusal(
                    FakeHost(status=3, diagnostic=f"psql:<stdin>:6: ERROR:  {state}"),
                    f"the script named a relation the read-only role cannot see or read (SQLSTATE {state}).",
                    f"Check the table name against the tables the read-only role can read: {', '.join(tablesread.READABLE_TABLES)}. "
                    "If this release should grant access, run gideon apply, then retry.", reads=1,
                )

    def test_later_statement_failure_discards_earlier_csv_and_only_reports_status_and_state(self) -> None:
        self.assert_refusal(
            FakeHost(status=3, diagnostic="psql:<stdin>:5: ERROR:  42601"),
            "the Postgres reader failed with exit 3 (SQLSTATE 42601).",
            "Check the SQL script, then run gideon tables read again.", reads=1,
        )

    def test_restricted_backslash_commands_get_the_plain_sql_fix(self) -> None:
        self.assert_refusal(
            FakeHost(status=3, diagnostic=r"backslash commands are restricted; only \unrestrict is allowed"),
            "the Postgres reader failed with exit 3.",
            "Use plain SQL without backslash commands, then run gideon tables read again.", reads=1,
        )


class BoundedOutputWrapper(unittest.TestCase):
    """The wrapper text itself, run by the local bash over a stand-in for psql."""

    def run_wrapper(
        self, child: str, *, bound: int = 64, error_bound: int = 16, limit: str = "",
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        with tempfile.TemporaryDirectory() as scratch:
            prefix = f"ulimit -f {limit}; trap '' XFSZ; " if limit else ""
            result = subprocess.run(
                ["bash", "-c", prefix + 'exec bash -c "$0" bash "$@"', tablesread._BOUNDED_OUTPUT,
                 str(bound), str(error_bound), "bash", "-c", child],
                capture_output=True, text=True, check=False, timeout=30,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": scratch},
            )
            return result, os.listdir(scratch)

    def test_inside_the_bound_the_output_passes_whole_and_encoded(self) -> None:
        result, left = self.run_wrapper("printf 'x\\n\"a\\r\\nb\"\\n'; exit 0")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(base64.b64decode(result.stdout, validate=True), b'x\n"a\r\nb"\n')
        self.assertEqual(left, [])

    def test_the_child_status_passes_through_with_its_output(self) -> None:
        result, left = self.run_wrapper("printf 'a\\n'; echo failure >&2; exit 3")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stderr, "failure\n")
        self.assertEqual(left, [])

    def test_past_the_bound_nothing_passes_and_the_overflow_status_returns(self) -> None:
        result, left = self.run_wrapper("head -c 100000 /dev/zero; exit 0")
        self.assertEqual((result.returncode, result.stdout), (tablesread._OVERFLOW_STATUS, ""))
        self.assertEqual(left, [])

    @unittest.skipUnless(
        "GNU coreutils" in subprocess.run(
            ["tail", "--version"], capture_output=True, text=True, check=False,
        ).stdout,
        "the wrapper runs the Postgres image's GNU tail; this host's tail overshoots -c on a pipe",
    )
    def test_only_the_tail_of_stderr_passes(self) -> None:
        result, _ = self.run_wrapper(
            "for i in $(seq 1 1000); do echo notice >&2; done; echo 'ERROR:  42P01' >&2; exit 3",
        )
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stderr, "notice\nERROR:  42P01\n"[-16:])

    def test_a_failed_write_passes_nothing(self) -> None:
        result, left = self.run_wrapper("head -c 4096 /dev/zero; exit 0", bound=100000, limit="1")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(left, [])
