"""In-process CLI entry runs with fenced host calls for command-form tests."""

import contextlib
import io
import os
import re
import shlex
import unittest
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from unittest.mock import patch

from test_host_steps import FakeHost

from gideon import cli
from gideon.host import logs, report
from gideon.host.render.ci import PRODUCTION_STACK
from gideon.host.sysio import Command, CompletedText, PathLike, RealHost

LONG_FORM = re.compile(r"\bpython(?:3)?(?: -B)? -m gideon\b")
COMMAND_PREFIXES = {False: "sudo python3 -m gideon", True: "gideon"}
PLAIN_COMMAND_PREFIXES = {False: "python3 -m gideon", True: "gideon"}


def host_without_units() -> FakeHost:
    """Give a CLI entry a host with an empty rendered unit directory."""

    return FakeHost()


@contextlib.contextmanager
def command_form(installed: bool) -> Iterator[None]:
    """Select the entry's command form for a direct run over a fake host."""

    previous = report.installed_form()
    with patch.dict(os.environ):
        if installed:
            os.environ[report.GIDEON_INSTALLED_COMMAND] = "/fictitious/gideon"
        else:
            os.environ.pop(report.GIDEON_INSTALLED_COMMAND, None)
        report.set_form_from_environment(os.environ)
        try:
            yield
        finally:
            report.set_installed_form(previous)


def assert_logs_fix(
    test: unittest.TestCase, fix: str, names: Sequence[str], stack: str,
) -> None:
    """Check the run's logs command and the named sources on its stack."""

    prefix = COMMAND_PREFIXES[report.installed_form()]
    flag = () if stack == PRODUCTION_STACK else ("--stack", stack)
    test.assertEqual(fix, " ".join((prefix, "logs", *(shlex.quote(name) for name in names), *flag)))
    words = shlex.split(fix)
    services, units = logs.source_names(stack)
    sources = {*services, *units}
    for name in words[len(shlex.split(prefix)) + 1:len(words) - len(flag)]:
        if stack == PRODUCTION_STACK and logs.marked_unit_name(name):
            continue
        test.assertIn(name, sources, f"unknown log source on the {stack} stack")


def run_entry(
    test: unittest.TestCase,
    argv: Command,
    *,
    installed: bool,
    allowed_reads: Mapping[Path, str | OSError] | None = None,
    command_outcome: tuple[Command, CompletedText | OSError] | None = None,
    geteuid_calls: int = 1,
) -> tuple[int, str, str]:
    """Run one CLI entry and verify its host calls, then return its code and streams.

    Each allowed read is expected once, in mapping order. An injected command
    is expected once with the given argv.
    """

    reads = {} if allowed_reads is None else allowed_reads

    def read(path: PathLike, **_kwargs: object) -> str:
        selected = Path(path)
        if selected not in reads:
            raise AssertionError(f"unexpected box read: {path}")
        outcome = reads[selected]
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    def run_command(command: Command, **_kwargs: object) -> CompletedText:
        if command_outcome is None or tuple(command) != tuple(command_outcome[0]):
            raise AssertionError(f"unexpected box command: {command!r}")
        outcome = command_outcome[1]
        if isinstance(outcome, OSError):
            raise outcome
        return outcome

    environment = {report.GIDEON_INSTALLED_COMMAND: "/fictitious/gideon"} if installed else {}
    out, err = io.StringIO(), io.StringIO()
    with (
        patch.dict(os.environ, environment, clear=True),
        # Start in the opposite form so the entry must select the requested one.
        patch.object(report, "_installed_form", not installed),
        patch.object(RealHost, "geteuid", return_value=1000) as geteuid,
        patch.object(RealHost, "read_text", side_effect=read) as read_text,
        patch.object(RealHost, "exists", side_effect=AssertionError("box exists")) as exists,
        patch.object(RealHost, "listdir", side_effect=AssertionError("box list")) as listdir,
        patch.object(RealHost, "run", side_effect=run_command) as run,
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = cli.main(argv, host=host_without_units())

    test.assertEqual(geteuid.call_count, geteuid_calls, "box geteuid calls")
    test.assertEqual([Path(call.args[0]) for call in read_text.call_args_list], list(reads))
    exists.assert_not_called()
    listdir.assert_not_called()
    if command_outcome is None:
        run.assert_not_called()
    else:
        run.assert_called_once()
        test.assertEqual(tuple(run.call_args.args[0]), tuple(command_outcome[0]))
    return code, out.getvalue(), err.getvalue()
