"""Host child streams and metadata reads over real descriptors and files."""

import os
import select
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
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

from gideon.host import sysio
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

    def test_only_a_passthrough_child_can_write_to_the_active_copy_descriptor(self) -> None:
        child = """
import os
import sys

name, descriptor = sys.argv[1:]
try:
    os.fstat(int(descriptor))
except OSError:
    inherited = False
else:
    inherited = True
print(os.environ.get(name, 'absent'), inherited)
if inherited and os.environ.get(name) == descriptor:
    os.write(int(descriptor), b'fictitious copied line\\n')
"""
        reader, writer = os.pipe()
        name = sysio._PLAIN_COPY_FD
        argv = [sys.executable, "-B", "-c", child, name, str(writer)]
        host = RealHost()
        with (
            os.fdopen(reader, encoding="utf-8") as plain,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdin,
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout,
            redirect_stdout(stdout),
            inherited_descriptors(stdin, stdout),
            ThreadPoolExecutor(max_workers=1) as worker,
        ):
            try:
                with sysio.plain_copy({name: str(writer)}):
                    captured = host.run(argv, env={name: str(writer)}, timeout=5)
                    self.assertEqual((captured.returncode, captured.stdout, captured.stderr), (0, "absent False\n", ""))
                    active = worker.submit(host.run, argv, passthrough=True, timeout=5).result(timeout=10)
                    self.assertEqual(active.returncode, 0)
                after = host.run(argv, passthrough=True, timeout=5)
                self.assertEqual(after.returncode, 0)
            finally:
                with suppress(OSError):
                    os.close(writer)
            stdout.seek(0)
            self.assertEqual(stdout.read(), f"{writer} True\nabsent False\n")
            self.assertEqual(plain.read(), "fictitious copied line\n")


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


@contextmanager
def fixture_fifo(path: Path) -> Iterator[int]:
    os.mkfifo(path)
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


class TerminalStream(unittest.TestCase):
    """The command menu's two outputs over real descriptors."""

    window = (91, 33)

    def read_screen_through(self, stream: Iterator[sysio.TerminalEvent], marker: str) -> str:
        screen = ""
        while marker not in screen:
            source, chunk = next(stream)
            self.assertEqual(source, "screen")
            screen += chunk
        return screen

    def test_child_has_two_terminal_outputs_and_streams_an_unfinished_line_before_exit(self) -> None:
        child = """
import os
import signal

signal.alarm(10)
os.write(1, f'fictitious stdout {os.isatty(1)} {tuple(os.get_terminal_size(1))}\\n'.encode())
os.write(2, f'fictitious stderr {os.isatty(2)} {tuple(os.get_terminal_size(2))}\\n'.encode())
os.write(1, f'fictitious stdin {os.isatty(0)}; waiting at the fixture gate'.encode())
with open('fixture-gate', 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(90)
raise SystemExit(23)
"""
        expected = (
            f"fictitious stdout True {self.window}\n"
            f"fictitious stderr True {self.window}\n"
            "fictitious stdin False; waiting at the fixture gate"
        )
        argv = [sys.executable, "-B", "-c", child]
        with (
            tempfile.TemporaryDirectory() as root,
            fixture_fifo(Path(root) / "fixture-gate") as gate,
            RealHost().stream_terminal(argv, cwd=root, window=lambda: self.window) as stream,
        ):
            self.assertEqual(self.read_screen_through(stream, "; waiting at the fixture gate"), expected)
            self.assertIsNone(stream.returncode)
            os.write(gate, b"x")
            self.assertEqual(list(stream), [])
            self.assertEqual(stream.returncode, 23)

    def test_plain_lines_arrive_apart_from_screen_chunks(self) -> None:
        child = """
import os
import signal
import sys

signal.alarm(10)
copy_fd = int(os.environ[sys.argv[1]])
os.write(1, b'fictitious screen')
os.write(copy_fd, b'fictitious plain line\\nfictitious plain fragment')
os.write(2, b' on both streams\\n')
"""
        argv = [sys.executable, "-B", "-c", child, sysio._PLAIN_COPY_FD]
        with tempfile.TemporaryDirectory() as root, RealHost().stream_terminal(
            argv, cwd=root, window=lambda: self.window,
        ) as stream:
            events = list(stream)
            self.assertEqual(stream.returncode, 0)
        self.assertEqual("".join(text for source, text in events if source == "screen"), "fictitious screen on both streams\n")
        self.assertEqual([text for source, text in events if source == "plain"], [
            "fictitious plain line\n", "fictitious plain fragment",
        ])

    def test_drains_more_than_a_pipeful_from_each_output(self) -> None:
        child = """
import fcntl
import os
import signal
import sys

signal.alarm(10)
copy_fd = int(os.environ[sys.argv[1]])
capacity = fcntl.fcntl(copy_fd, fcntl.F_GETPIPE_SZ)
with os.fdopen(copy_fd, 'wb') as plain:
    plain.write(f'{capacity}\\n'.encode())
    plain.write(b'p' * (capacity + 1) + b'\\n')
    plain.flush()
    sys.stdout.buffer.write(b's' * (capacity + 1))
    sys.stdout.buffer.flush()
"""
        argv = [sys.executable, "-B", "-c", child, sysio._PLAIN_COPY_FD]
        with tempfile.TemporaryDirectory() as root, RealHost().stream_terminal(
            argv, cwd=root, window=lambda: self.window,
        ) as stream:
            events = list(stream)
            self.assertEqual(stream.returncode, 0)
        capacity, plain = [text for source, text in events if source == "plain"]
        self.assertEqual(plain, "p" * (int(capacity) + 1) + "\n")
        self.assertEqual("".join(text for source, text in events if source == "screen"), "s" * (int(capacity) + 1))

    def test_an_interrupted_read_leaves_later_events_available(self) -> None:
        child = """
import os
import signal
import sys

signal.alarm(10)
os.write(1, b'fictitious ready')
with open('fixture-gate', 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(90)
os.write(2, b'fictitious later screen')
os.write(int(os.environ[sys.argv[1]]), b'fictitious later plain\\n')
"""
        argv = [sys.executable, "-B", "-c", child, sysio._PLAIN_COPY_FD]
        with (
            tempfile.TemporaryDirectory() as root,
            fixture_fifo(Path(root) / "fixture-gate") as gate,
            RealHost().stream_terminal(argv, cwd=root, window=lambda: self.window) as stream,
        ):
            self.assertEqual(self.read_screen_through(stream, "fictitious ready"), "fictitious ready")
            with (
                patch.object(selectors.DefaultSelector, "select", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                next(stream)
            self.assertIsNone(stream.returncode)
            os.write(gate, b"x")
            events = list(stream)
            self.assertEqual(stream.returncode, 0)
        self.assertEqual("".join(text for source, text in events if source == "screen"), "fictitious later screen")
        self.assertEqual([text for source, text in events if source == "plain"], ["fictitious later plain\n"])

    def test_leaving_early_reaps_the_child_and_closes_all_stream_descriptors(self) -> None:
        child = """
import os
import signal

signal.alarm(10)
os.write(1, f'{os.getpid()}\\n'.encode())
signal.pause()
"""
        argv = [sys.executable, "-B", "-c", child]
        with tempfile.TemporaryDirectory() as root:
            descriptors = set(os.listdir("/proc/self/fd"))
            with RealHost().stream_terminal(argv, cwd=root, window=lambda: self.window) as stream:
                pid = int(self.read_screen_through(stream, "\n"))
                self.addCleanup(reap_if_left, pid)
                self.assertEqual(os.waitpid(pid, os.WNOHANG), (0, 0))
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors)

    def test_absent_binary_reports_once_on_each_output_and_returns_127(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            absent = str(Path(root) / "fictitious-missing-command")
            with RealHost().stream_terminal([absent], cwd=root, window=lambda: self.window) as stream:
                line = f"{absent}: command not found\n"
                self.assertEqual(list(stream), [("screen", line), ("plain", line)])
                self.assertEqual(stream.returncode, 127)

    def test_a_silent_child_draws_its_final_row_at_the_resized_width(self) -> None:
        child = """
import os
import signal
import sys
import time

signal.alarm(5)
width = os.get_terminal_size().columns
print('fictitious waiting', flush=True)
while os.get_terminal_size().columns == width:
    time.sleep(0.01)
columns, rows = os.get_terminal_size()
if rows != int(sys.argv[1]):
    raise SystemExit(90)
label = 'fictitious final row'
print(label.ljust(columns, '.'))
"""
        requested = self.window

        def window() -> tuple[int, int]:
            return requested

        resized = (69, 26)
        argv = [sys.executable, "-B", "-c", child, str(resized[1])]
        with tempfile.TemporaryDirectory() as root, RealHost().stream_terminal(argv, cwd=root, window=window) as stream:
            self.assertEqual(self.read_screen_through(stream, "fictitious waiting\n"), "fictitious waiting\n")
            requested = resized
            self.assertEqual("".join(text for _, text in stream), "fictitious final row".ljust(resized[0], ".") + "\n")
            self.assertEqual(stream.returncode, 0)

    def test_failed_window_reads_and_sets_keep_the_previous_size(self) -> None:
        child = """
import os
import signal

signal.alarm(5)
print('fictitious waiting', flush=True)
with open('fixture-gate', 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(90)
print(tuple(os.get_terminal_size()))
"""
        resized = (69, 26)
        argv = [sys.executable, "-B", "-c", child]
        set_window = termios.tcsetwinsize

        def check_failure(failure: str, root: str, gate: int) -> None:
            waiting = False

            def window() -> tuple[int, int]:
                if not waiting:
                    return self.window
                if failure == "read":
                    os.write(gate, b"x")
                    raise OSError("fictitious window read failure")
                return resized

            def resize(descriptor: int, size: tuple[int, int]) -> None:
                if size == (resized[1], resized[0]):
                    os.write(gate, b"x")
                    raise OSError("fictitious window set failure")
                set_window(descriptor, size)

            with (
                patch.object(termios, "tcsetwinsize", side_effect=resize),
                RealHost().stream_terminal(argv, cwd=root, window=window) as stream,
            ):
                self.assertEqual(self.read_screen_through(stream, "fictitious waiting\n"), "fictitious waiting\n")
                waiting = True
                self.assertEqual("".join(text for _, text in stream), f"{self.window}\n")
                self.assertEqual(stream.returncode, 0)

        for failure in ("read", "set"):
            with (
                self.subTest(failure=failure),
                tempfile.TemporaryDirectory() as root,
                fixture_fifo(Path(root) / "fixture-gate") as gate,
            ):
                check_failure(failure, root, gate)

    def test_unavailable_terminal_falls_back_to_merged_without_the_copy_variable(self) -> None:
        child = """
import os
import sys

print(os.isatty(1), sys.argv[1] in os.environ, flush=True)
print('fictitious merged diagnostic', file=sys.stderr, end='')
raise SystemExit(23)
"""
        name = sysio._PLAIN_COPY_FD
        argv = [sys.executable, "-B", "-c", child, name]
        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(os, "openpty", side_effect=OSError("fictitious unavailable terminal")),
            RealHost().stream_terminal(argv, cwd=root, window=lambda: self.window, env={name: "fictitious stale value"}) as stream,
        ):
            self.assertIsNone(sys.exception())
            self.assertEqual(list(stream), [
                ("screen", "False False\n"), ("plain", "False False\n"),
                ("screen", "fictitious merged diagnostic"), ("plain", "fictitious merged diagnostic"),
            ])
            self.assertEqual(stream.returncode, 23)

    def test_the_fallback_reads_on_after_an_interrupt_between_lines(self) -> None:
        class ScriptedLines(Iterator[str]):
            def __init__(self, script: tuple[str | BaseException, ...]) -> None:
                self._script = iter(script)

            def __next__(self) -> str:
                item = next(self._script)
                if isinstance(item, BaseException):
                    raise item
                return item

        @contextmanager
        def merged(
            _host: RealHost, _argv: list[str], *, cwd: str, env: dict[str, str] | None = None,
        ) -> Iterator[sysio.CommandStream[str]]:
            script = ("fictitious first\n", KeyboardInterrupt(), "fictitious second\n")
            yield sysio.CommandStream(ScriptedLines(script), lambda: (23, ""))

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(os, "openpty", side_effect=OSError("fictitious unavailable terminal")),
            patch.object(RealHost, "stream_merged", merged),
            RealHost().stream_terminal(["fictitious-command"], cwd=root, window=lambda: self.window) as stream,
        ):
            self.assertEqual([next(stream), next(stream)], [("screen", "fictitious first\n"), ("plain", "fictitious first\n")])
            with self.assertRaises(KeyboardInterrupt):
                next(stream)
            self.assertIsNone(stream.returncode)
            self.assertEqual(list(stream), [("screen", "fictitious second\n"), ("plain", "fictitious second\n")])
            self.assertEqual(stream.returncode, 23)

    def test_permission_error_starting_a_child_propagates_and_releases_descriptors(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            command = Path(root) / "fictitious-nonexecutable-command"
            command.write_text("Fictitious nonexecutable command.", encoding="utf-8")
            command.chmod(0o600)
            descriptors = set(os.listdir("/proc/self/fd"))
            with (
                self.assertRaises(PermissionError) as caught,
                RealHost().stream_terminal([str(command)], cwd=root, window=lambda: self.window),
            ):
                self.fail("a nonexecutable command must raise")
            self.assertEqual(caught.exception.filename, str(command))
            self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors)


class PlainCopy(unittest.TestCase):
    """The inherited pipe preserves plain text for the menu."""

    def test_taking_the_pipe_consumes_the_variable_and_copies_utf8(self) -> None:
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        environment = {sysio._PLAIN_COPY_FD: str(writer), "FIXTURE_VALUE": "fictitious run"}
        text = "Fictitious résumé →\n"
        with sysio.plain_copy(environment) as copy:
            self.assertEqual(environment, {"FIXTURE_VALUE": "fictitious run"})
            assert copy is not None
            copy(text)
        os.set_blocking(reader, False)
        self.assertEqual(os.read(reader, 1024), text.encode("utf-8"))
        self.assertEqual(os.read(reader, 1), b"")

    def test_ignores_an_invalid_value_a_regular_file_and_a_read_only_pipe(self) -> None:
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        with tempfile.TemporaryFile() as regular:
            for value in ("fictitious descriptor", str(regular.fileno()), str(reader)):
                with self.subTest(value=value):
                    environment = {sysio._PLAIN_COPY_FD: value}
                    with sysio.plain_copy(environment) as copy:
                        self.assertIsNone(copy)
                        self.assertEqual(environment, {})

    def test_a_closed_pipe_stops_copying_without_raising(self) -> None:
        reader, writer = os.pipe()
        os.close(reader)
        environment = {sysio._PLAIN_COPY_FD: str(writer)}
        with patch.object(os, "write", wraps=os.write) as write, sysio.plain_copy(environment) as copy:
            assert copy is not None
            copy("Fictitious first line\n")
            copy("Fictitious later line\n")
        self.assertEqual(write.call_count, 1)


class SplitStream(unittest.TestCase):
    def test_child_runs_unbuffered_after_parent_flushes_and_with_separate_streams(self) -> None:
        child = """
import os
import signal
import sys
from pathlib import Path

signal.alarm(10)
if sys.stdin.buffer.read(1):
    raise SystemExit(90)
if Path('fixture-parent-out').read_text() != 'fixture buffered output':
    raise SystemExit(91)
if Path('fixture-parent-err').read_text() != 'fixture buffered diagnostic':
    raise SystemExit(92)
print(os.getcwd())
print(os.environ['FIXTURE_STREAM_VALUE'], file=sys.stderr)
print(os.environ.get(sys.argv[1], 'absent'))
with open('fixture-gate', 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(93)
print('stdout tail', end='')
print('stderr tail', end='', file=sys.stderr)
raise SystemExit(23)
"""
        host: sysio.SplitStreamingHost = RealHost()
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, {"FIXTURE_STREAM_VALUE": "fixture environment", "PYTHONUNBUFFERED": ""}),
        ):
            cwd = Path(root).resolve()
            os.environ.pop(GIDEON_PASSTHROUGH_CHILD, None)
            argv = [sys.executable, "-B", "-c", child, GIDEON_PASSTHROUGH_CHILD]
            with (
                fixture_fifo(cwd / "fixture-gate") as gate,
                (cwd / "fixture-parent-out").open("w", encoding="utf-8") as stdout,
                (cwd / "fixture-parent-err").open("w", encoding="utf-8") as stderr,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                stdout.write("fixture buffered output")
                stderr.write("fixture buffered diagnostic")
                with host.stream_split(argv, cwd=cwd) as stream:
                    self.assertIs(iter(stream), stream)
                    self.assertEqual(next(stream), ("stdout", f"{cwd}\n"))
                    lines = [next(stream), next(stream)]
                    self.assertIsNone(stream.returncode)
                    os.write(gate, b"x")
                    lines.extend(stream)
                    self.assertEqual(stream.returncode, 23)
                self.assertEqual(list(stream), [])
            self.assertEqual([line for source, line in lines if source == "stdout"], ["absent\n", "stdout tail"])
            self.assertEqual([line for source, line in lines if source == "stderr"], [
                "fixture environment\n", "stderr tail",
            ])
            self.assertEqual(os.environ["PYTHONUNBUFFERED"], "")
            self.assertNotIn(GIDEON_PASSTHROUGH_CHILD, os.environ)

    def test_stdout_precedes_waiting_stderr_even_when_the_scan_misses_stdout(self) -> None:
        child = r"""
import os

os.write(1, b'fixture stdout\n')
os.write(2, b'fixture stderr\n')
with open('fixture-ready', 'w') as ready:
    print(os.fstat(2).st_ino, file=ready)
"""
        scan = selectors.DefaultSelector.select
        for miss_stdout in (False, True):
            with (
                self.subTest(miss_stdout=miss_stdout),
                tempfile.TemporaryDirectory() as root,
                fixture_fifo(Path(root) / "fixture-ready") as ready,
                RealHost().stream_split([sys.executable, "-B", "-c", child], cwd=root) as stream,
            ):
                self.assertEqual(select.select([ready], [], [], 10)[0], [ready])
                stderr_inode = int(os.read(ready, 64))
                first_scan = True

                def select_ready(
                    selector: selectors.DefaultSelector, timeout: float | None = None,
                    *, stderr_inode: int = stderr_inode, miss_stdout: bool = miss_stdout,
                ) -> list[tuple[selectors.SelectorKey, int]]:
                    nonlocal first_scan
                    events = scan(selector, timeout)
                    if first_scan:
                        first_scan = False
                        self.assertEqual(len(events), 2)
                        events.sort(key=lambda event: os.fstat(event[0].fd).st_ino != stderr_inode)
                        if miss_stdout:
                            return events[:1]
                    return events

                with patch.object(selectors.DefaultSelector, "select", select_ready):
                    self.assertEqual(list(stream), [("stdout", "fixture stdout\n"), ("stderr", "fixture stderr\n")])
                self.assertEqual(stream.returncode, 0)

    def test_partial_utf8_waits_for_the_rest_without_blocking_stderr(self) -> None:
        child = r"""
import os
import signal

signal.alarm(10)
os.write(1, b'fixture \xe2')
os.write(2, b'fixture diagnostic \xff\n')
with open('fixture-gate', 'rb', buffering=0) as gate:
    if gate.read(1) != b'x':
        raise SystemExit(90)
os.write(1, b'\x86\x92\n')
"""
        with (
            tempfile.TemporaryDirectory() as root,
            fixture_fifo(Path(root) / "fixture-gate") as gate,
            RealHost().stream_split([sys.executable, "-B", "-c", child], cwd=root) as stream,
        ):
            self.assertEqual(next(stream), ("stderr", "fixture diagnostic \ufffd\n"))
            os.write(gate, b"x")
            self.assertEqual(list(stream), [("stdout", "fixture →\n")])
            self.assertEqual(stream.returncode, 0)

    def test_drains_more_than_a_pipeful_from_each_stream(self) -> None:
        child = """
import fcntl
import signal
import sys

signal.alarm(10)
for pipe in (sys.stderr, sys.stdout):
    capacity = fcntl.fcntl(pipe, fcntl.F_GETPIPE_SZ)
    print(capacity, file=pipe)
    print('x' * (capacity + 1), file=pipe)
"""
        with (
            tempfile.TemporaryDirectory() as root,
            RealHost().stream_split([sys.executable, "-B", "-c", child], cwd=root) as stream,
        ):
            lines = list(stream)
            self.assertEqual(stream.returncode, 0)
        for name in ("stdout", "stderr"):
            with self.subTest(name=name):
                capacity, line = [text for source, text in lines if source == name]
                self.assertEqual(line, "x" * (int(capacity) + 1) + "\n")

    def test_absent_binary_is_a_stderr_line_but_a_missing_working_directory_raises(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            absent = str(Path(root) / "fictitious-missing-command")
            with RealHost().stream_split([absent], cwd=root) as stream:
                self.assertEqual(list(stream), [("stderr", f"{absent}: command not found\n")])
                self.assertEqual(stream.returncode, 127)
            with (
                self.assertRaises(FileNotFoundError) as caught,
                RealHost().stream_split([sys.executable], cwd=absent),
            ):
                self.fail("a missing working directory must raise")
            self.assertEqual(caught.exception.filename, absent)

    def test_early_exit_terminates_the_child_and_reaps_it(self) -> None:
        child = """
import os
import signal
from pathlib import Path

def terminate(signum, frame):
    Path('fixture-terminated').touch()
    raise SystemExit(0)

signal.alarm(10)
signal.signal(signal.SIGTERM, terminate)
print(os.getpid())
signal.pause()
"""
        for exceptional in (False, True):
            with self.subTest(exceptional=exceptional), tempfile.TemporaryDirectory() as root:
                exit_context = self.assertRaises(EarlyExit) if exceptional else nullcontext()
                argv = [sys.executable, "-B", "-c", child]
                with exit_context, RealHost().stream_split(argv, cwd=root) as stream:
                    source, line = next(stream)
                    pid = int(line)
                    self.addCleanup(reap_if_left, pid)
                    self.assertEqual(source, "stdout")
                    self.assertEqual(os.waitpid(pid, os.WNOHANG), (0, 0))
                    if exceptional:
                        raise EarlyExit
                self.assertTrue((Path(root) / "fixture-terminated").is_file())
                with self.assertRaises(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)

    def test_interrupt_gives_the_child_time_to_clean_up_with_both_pipes_open(self) -> None:
        child = r"""
import os
import signal
from pathlib import Path

def interrupt(signum, frame):
    with open('fixture-cleanup-gate', 'rb', buffering=0) as gate:
        if gate.read(1) != b'x':
            raise SystemExit(90)
    os.write(1, b'fixture closing stdout\n')
    os.write(2, b'fixture closing stderr\n')
    Path('fixture-cleaned').touch()
    raise SystemExit(0)

signal.alarm(10)
signal.signal(signal.SIGINT, interrupt)
print(os.getpid())
signal.pause()
"""
        wait = subprocess.Popen.wait
        with (
            tempfile.TemporaryDirectory() as root,
            fixture_fifo(Path(root) / "fixture-cleanup-gate") as gate,
        ):
            def release_cleanup(process: subprocess.Popen[bytes], timeout: float | None = None) -> int:
                # The child stays in its cleanup handler until the parent begins the grace wait.
                if timeout == 0.25:
                    os.write(gate, b"x")
                return wait(process, timeout=timeout)

            interrupt = KeyboardInterrupt()
            argv = [sys.executable, "-B", "-c", child]
            with (
                patch.object(subprocess.Popen, "wait", release_cleanup),
                self.assertRaises(KeyboardInterrupt) as caught,
                RealHost().stream_split(argv, cwd=root) as stream,
            ):
                source, line = next(stream)
                pid = int(line)
                self.addCleanup(reap_if_left, pid)
                self.assertEqual(source, "stdout")
                os.kill(pid, signal.SIGINT)
                raise interrupt
            self.assertIs(caught.exception, interrupt)
            self.assertTrue((Path(root) / "fixture-cleaned").is_file())
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)

    def test_interrupt_ends_and_reaps_a_child_that_keeps_running(self) -> None:
        child = """
import os
import signal
from pathlib import Path

def terminate(signum, frame):
    Path('fixture-terminated').touch()

signal.alarm(10)
signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, terminate)
print(os.getpid())
while True:
    signal.pause()
"""
        with tempfile.TemporaryDirectory() as root:
            argv = [sys.executable, "-B", "-c", child]
            with self.assertRaises(KeyboardInterrupt), RealHost().stream_split(argv, cwd=root) as stream:
                source, line = next(stream)
                pid = int(line)
                self.addCleanup(reap_if_left, pid)
                self.assertEqual(source, "stdout")
                os.kill(pid, signal.SIGINT)
                raise KeyboardInterrupt
            self.assertTrue((Path(root) / "fixture-terminated").is_file())
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
