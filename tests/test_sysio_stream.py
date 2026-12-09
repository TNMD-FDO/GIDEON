"""The host stream's output, child status, and process lifetime over real pipes."""

import os
import signal
import sys
import tempfile
import unittest
from contextlib import nullcontext, suppress
from pathlib import Path

from gideon.host.sysio import _STREAM_STDERR_LIMIT, RealHost


class EarlyExit(Exception):
    """A failure raised by the consumer while the child is still running."""


def reap_if_left(pid: int) -> None:
    with suppress(ChildProcessError):
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == 0:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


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
