"""Host child streams and metadata reads over real descriptors and files."""

import os
import signal
import stat
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import (
    ExitStack,
    contextmanager,
    nullcontext,
    redirect_stderr,
    redirect_stdout,
    suppress,
)
from pathlib import Path
from typing import TextIO
from unittest.mock import patch

from gideon.host.report import GIDEON_PASSTHROUGH_CHILD
from gideon.host.sysio import _STREAM_STDERR_LIMIT, LstatHost, RealHost, TerminalHost


class EarlyExit(Exception):
    """A failure raised by the consumer while the child is still running."""


class NonFollowingStat(unittest.TestCase):
    def test_lstat_reads_the_link_and_stat_reads_its_target(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "fixture-file"
            target.touch()
            link = Path(root) / "fixture-link"
            link.symlink_to(target)
            host: LstatHost = RealHost()
            self.assertTrue(stat.S_ISLNK(host.lstat(link).st_mode))
            self.assertTrue(stat.S_ISREG(host.stat(link).st_mode))


def reap_if_left(pid: int) -> None:
    with suppress(ChildProcessError):
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == 0:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


@contextmanager
def inherited_descriptors(*streams: TextIO) -> Iterator[None]:
    """Give a child fixture files on descriptors zero, one, and two."""

    with ExitStack() as restore:
        for descriptor, stream in enumerate(streams):
            previous = os.dup(descriptor)
            restore.callback(os.close, previous)
            restore.callback(os.dup2, previous, descriptor)
            os.dup2(stream.fileno(), descriptor)
        yield


class AttachedRun(unittest.TestCase):
    def test_child_inherits_all_streams_after_the_parent_flushes(self) -> None:
        child = """
import os
import sys

print(sys.stdin.read().strip())
print(os.getcwd())
print(os.environ['FIXTURE_ATTACHED_MARKER'], file=sys.stderr)
raise SystemExit(23)
"""
        host: TerminalHost = RealHost()
        with (
            tempfile.TemporaryDirectory() as root,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdin,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr,
        ):
            cwd = Path(root).resolve()
            stdin.write("fictitious child input\n")
            stdin.seek(0)
            with inherited_descriptors(stdin, stdout, stderr), redirect_stdout(stdout), redirect_stderr(stderr):
                print("fictitious parent output")
                print("fictitious parent diagnostic", file=sys.stderr)
                code = host.run_attached(
                    [sys.executable, "-B", "-c", child], cwd=cwd,
                    env={"FIXTURE_ATTACHED_MARKER": "fictitious child diagnostic"},
                )
            self.assertEqual(code, 23)
            stdout.seek(0)
            stderr.seek(0)
            self.assertEqual(stdout.read(), f"fictitious parent output\nfictitious child input\n{cwd}\n")
            self.assertEqual(stderr.read(), "fictitious parent diagnostic\nfictitious child diagnostic\n")

    def test_interrupt_while_waiting_continues_waiting_for_the_same_child(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch("gideon.host.sysio.subprocess.Popen") as launch:
            child = launch.return_value
            child.wait.side_effect = [KeyboardInterrupt, 23]
            argv = ["fictitious-attached-command"]
            self.assertEqual(RealHost().run_attached(argv, cwd=root), 23)
            launch.assert_called_once_with(argv, cwd=root, env=None)
            self.assertEqual(child.wait.call_count, 2)
            child.terminate.assert_not_called()
            child.kill.assert_not_called()

    def test_absent_binary_returns_127_but_a_missing_working_directory_raises(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            absent = str(Path(root) / "fictitious-missing-attached-command")
            with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr, redirect_stderr(stderr):
                self.assertEqual(RealHost().run_attached([absent], cwd=root), 127)
                stderr.seek(0)
                self.assertEqual(stderr.read(), f"{absent}: command not found\n")
            with self.assertRaises(FileNotFoundError):
                RealHost().run_attached([sys.executable], cwd=absent)


class PassthroughRun(unittest.TestCase):
    def test_marker_is_added_only_to_passthrough_children(self) -> None:
        key = "FIXTURE_CHILD_VALUE"
        child = (
            "import os, sys\n"
            "print(os.environ.get(sys.argv[1], 'absent'))\n"
            "print(os.environ[sys.argv[2]])\n"
        )
        argv = [sys.executable, "-B", "-c", child, GIDEON_PASSTHROUGH_CHILD, key]
        host = RealHost()
        with patch.dict(os.environ, {key: "fixture parent"}):
            os.environ.pop(GIDEON_PASSTHROUGH_CHILD, None)
            parent = dict(os.environ)
            explicit = {**parent, key: "fixture explicit"}
            for env, value in ((None, parent[key]), (explicit, explicit[key])):
                with (
                    self.subTest(env=value),
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdin,
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout,
                    tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr,
                ):
                    with inherited_descriptors(stdin, stdout, stderr), redirect_stdout(stdout), redirect_stderr(stderr):
                        result = host.run(argv, env=env, passthrough=True)
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                    stdout.seek(0)
                    self.assertEqual(stdout.read(), f"1\n{value}\n")
                    captured = host.run(argv, env=env)
                    self.assertEqual((captured.returncode, captured.stdout, captured.stderr), (
                        0, f"absent\n{value}\n", "",
                    ))
                    self.assertEqual(dict(os.environ), parent)
                    self.assertNotIn(GIDEON_PASSTHROUGH_CHILD, explicit)


class Stream(unittest.TestCase):
    def test_lines_arrive_before_exit_in_order_with_replacement(self) -> None:
        child = """
import os
import signal
import sys

signal.alarm(10)
if sys.stdin.buffer.read(1):
    raise SystemExit(90)
os.write(1, b'first fixture line\\n')
with open(sys.argv[1], 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(91)
os.write(1, b'second fixture line \\xff\\nlast fixture line')
os.write(2, b'fixture diagnostic\\n')
raise SystemExit(23)
"""
        with tempfile.TemporaryDirectory() as root:
            gate = Path(root) / "fixture-gate"
            os.mkfifo(gate)
            fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
            try:
                with RealHost().stream([sys.executable, "-B", "-c", child, str(gate)]) as stream:
                    self.assertIs(iter(stream), stream)
                    self.assertEqual(next(stream), "first fixture line\n")
                    self.assertIsNone(stream.returncode)
                    os.write(fd, b"x")
                    self.assertEqual(list(stream), ["second fixture line \ufffd\n", "last fixture line"])
                    self.assertEqual((stream.returncode, stream.stderr), (23, "fixture diagnostic\n"))
                self.assertEqual(list(stream), [])
            finally:
                os.close(fd)

    def test_large_stderr_cannot_block_stdout_and_is_read_back_bounded(self) -> None:
        child = """
import signal
import sys

signal.alarm(10)
sys.stderr.buffer.write(b'\\xff' + b'x' * int(sys.argv[1]))
sys.stderr.buffer.flush()
print('fixture stdout')
"""
        argv = [sys.executable, "-B", "-c", child, str(_STREAM_STDERR_LIMIT + 2**20)]
        with RealHost().stream(argv) as stream:
            self.assertEqual(list(stream), ["fixture stdout\n"])
            self.assertEqual(stream.returncode, 0)
            self.assertEqual(stream.stderr, "\ufffd" + "x" * (_STREAM_STDERR_LIMIT - 1))

    def test_absent_binary_is_an_empty_stream_with_status_127(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            absent = str(Path(root) / "fictitious-missing-journal-reader")
            with RealHost().stream([absent]) as stream:
                self.assertEqual(list(stream), [])
                self.assertEqual((stream.returncode, stream.stderr), (127, f"{absent}: command not found"))

    def test_leaving_with_a_live_child_terminates_and_reaps_it(self) -> None:
        child = """
import os
import signal

signal.alarm(10)
print(os.getpid(), flush=True)
signal.pause()
"""
        for exceptional in (False, True):
            with self.subTest(exceptional=exceptional):
                exit_context = self.assertRaises(EarlyExit) if exceptional else nullcontext()
                with exit_context, RealHost().stream([sys.executable, "-B", "-c", child]) as stream:
                    pid = int(next(stream))
                    self.addCleanup(reap_if_left, pid)
                    self.assertEqual(os.waitpid(pid, os.WNOHANG), (0, 0))
                    if exceptional:
                        raise EarlyExit
                with self.assertRaises(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)


class MergedStream(unittest.TestCase):
    def test_both_streams_arrive_before_exit_in_written_order(self) -> None:
        child = """
import os
import signal
import sys

signal.alarm(10)
if sys.stdin.buffer.read(1):
    raise SystemExit(90)
os.write(1, (os.getcwd() + '\\n').encode())
os.write(2, (os.environ['FIXTURE_STREAM_MARKER'] + '\\n').encode())
with open('fixture-gate', 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(91)
os.write(2, b'fixture diagnostic \\xff\\n')
os.write(1, b'last fixture line')
raise SystemExit(23)
"""
        with tempfile.TemporaryDirectory() as root:
            cwd = Path(root).resolve()
            gate = cwd / "fixture-gate"
            os.mkfifo(gate)
            fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
            try:
                with RealHost().stream_merged(
                    [sys.executable, "-B", "-c", child], cwd=cwd, env={"FIXTURE_STREAM_MARKER": "fixture env"},
                ) as stream:
                    self.assertEqual(next(stream), f"{cwd}\n")
                    self.assertEqual(next(stream), "fixture env\n")
                    self.assertIsNone(stream.returncode)
                    os.write(fd, b"x")
                    self.assertEqual(list(stream), ["fixture diagnostic \ufffd\n", "last fixture line"])
                    self.assertEqual(stream.returncode, 23)
            finally:
                os.close(fd)

    def test_absent_binary_reports_command_not_found_and_status_127(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            absent = str(Path(root) / "fictitious-missing-command")
            with RealHost().stream_merged([absent], cwd=root) as stream:
                self.assertEqual(list(stream), [f"{absent}: command not found\n"])
                self.assertEqual(stream.returncode, 127)

    def test_leaving_with_a_live_child_terminates_and_reaps_it(self) -> None:
        child = """
import os
import signal
from pathlib import Path

def terminate(signum, frame):
    Path('fixture-terminated').touch()
    raise SystemExit(0)

signal.alarm(10)
signal.signal(signal.SIGTERM, terminate)
print(os.getpid(), flush=True)
signal.pause()
"""
        for exceptional in (False, True):
            with self.subTest(exceptional=exceptional), tempfile.TemporaryDirectory() as cwd:
                exit_context = self.assertRaises(EarlyExit) if exceptional else nullcontext()
                argv = [sys.executable, "-B", "-c", child]
                with exit_context, RealHost().stream_merged(argv, cwd=cwd) as stream:
                    pid = int(next(stream))
                    self.addCleanup(reap_if_left, pid)
                    self.assertEqual(os.waitpid(pid, os.WNOHANG), (0, 0))
                    if exceptional:
                        raise EarlyExit
                self.assertTrue((Path(cwd) / "fixture-terminated").is_file())
                with self.assertRaises(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)
