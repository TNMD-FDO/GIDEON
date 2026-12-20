"""Readers used by the parse service contracts."""

import os
import shutil
import signal
import socket
import stat
import time
from collections.abc import Callable
from pathlib import Path

from gideon.parse.limits import SCRATCH_ENTRIES, WATCH_SECONDS, LimitExceeded, Limits


def whole(input_path: Path, output_path: Path, limits: Limits) -> None:
    shutil.copyfile(input_path, output_path)


def sleep(input_path: Path, output_path: Path, limits: Limits) -> None:
    output_path.write_bytes(b"fictitious unfinished output")
    time.sleep(20)


def fail(input_path: Path, output_path: Path, limits: Limits) -> None:
    raise RuntimeError(input_path.read_text(encoding="utf-8"))


def large_output(input_path: Path, output_path: Path, limits: Limits) -> None:
    output_path.write_bytes(b"x" * (limits.written_bytes // 2))


def output_link(input_path: Path, output_path: Path, limits: Limits) -> None:
    output_path.symlink_to(input_path)


def output_hardlink(input_path: Path, output_path: Path, limits: Limits) -> None:
    os.link(input_path, output_path)


def orphan_output(input_path: Path, output_path: Path, limits: Limits) -> None:
    whole(input_path, output_path, limits)
    parent = os.getpid()
    received, sent = os.pipe()
    if os.fork() == 0:
        try:
            os.close(received)
            os.setsid()
            with output_path.open("ab", buffering=0) as output:
                (input_path.parents[2] / "orphan.pid").write_text(
                    str(os.getpid()), encoding="ascii"
                )
                os.write(sent, b"1")
                os.close(sent)
                while os.getppid() == parent:
                    time.sleep(WATCH_SECONDS / 10)
                # The server must kill this adopted writer before opening output.
                time.sleep(WATCH_SECONDS * 5)
                for _ in range(10):
                    output.write(b"fictitious orphan output")
                    time.sleep(WATCH_SECONDS)
        except BaseException:  # noqa: BLE001 - A forked helper must end without unwinding the reader's stack.
            os._exit(1)
        os._exit(0)
    os.close(sent)
    try:
        if os.read(received, 1) != b"1":
            raise RuntimeError("fictitious orphan failed to start")
    finally:
        os.close(received)


def allocate(input_path: Path, output_path: Path, limits: Limits) -> None:
    data = bytearray(limits.memory_bytes + os.sysconf("SC_PAGE_SIZE"))
    # Touch every page so a reservation becomes resident memory.
    for offset in range(0, len(data), os.sysconf("SC_PAGE_SIZE")):
        data[offset] = 1
    time.sleep(20)


def spin(input_path: Path, output_path: Path, limits: Limits) -> None:
    while True:
        pass


def write(input_path: Path, output_path: Path, limits: Limits) -> None:
    chunk = b"x" * (limits.written_bytes // 2 + 1)
    with output_path.open("wb", buffering=0) as file:
        while True:
            file.write(chunk)


def write_and_delete(input_path: Path, output_path: Path, limits: Limits) -> None:
    temporary = output_path.parent / "temporary"
    chunk = b"x" * (limits.written_bytes // 3)
    for _ in range(5):
        temporary.write_bytes(chunk)
        temporary.unlink()
        time.sleep(WATCH_SECONDS / 2)
    whole(input_path, output_path, limits)


def scratch(input_path: Path, output_path: Path, limits: Limits) -> None:
    # The two files and the input together exceed the bound. Sparse files
    # separate the scratch measure from bytes returned by write syscalls.
    elsewhere = input_path.parents[2] / "second"
    for directory in (output_path.parent, elsewhere):
        with (directory / "sparse").open("wb") as file:
            file.truncate(3 * limits.scratch_bytes // 8)
    time.sleep(20)


def scratch_entries(input_path: Path, output_path: Path, limits: Limits) -> None:
    for index in range(SCRATCH_ENTRIES + 1):
        (output_path.parent / f"empty-{index}").touch()
    time.sleep(20)


def _burn(seconds: float) -> None:
    until = time.process_time() + seconds
    while time.process_time() < until:
        pass


def _fork_wait(action: Callable[[], None], *, discard: bool = False) -> None:
    pid = os.fork()
    if pid == 0:
        try:
            action()
        except BaseException:  # noqa: BLE001 - A forked helper must end without unwinding the reader's stack.
            os._exit(1)
        os._exit(0)
    try:
        _, status = os.waitpid(pid, 0)
    except ChildProcessError:
        if discard:
            return
        raise
    if discard or os.waitstatus_to_exitcode(status) != 0:
        raise RuntimeError("fictitious helper ended unexpectedly")


def helpers_in_turn(input_path: Path, output_path: Path, limits: Limits) -> None:
    for _ in range(4):
        _fork_wait(lambda: _burn(limits.cpu_seconds * 0.35))
    whole(input_path, output_path, limits)


def _generation_write(root: Path, size: int) -> None:
    (root / f"generation-{os.getpid()}").write_bytes(b"x" * size)


def _three_generations(action: Callable[[], None]) -> None:
    def middle() -> None:
        action()
        _fork_wait(action)

    action()
    _fork_wait(middle)


def generations(input_path: Path, output_path: Path, limits: Limits) -> None:
    def work() -> None:
        _burn(limits.cpu_seconds * 0.27)
        _generation_write(output_path.parent, 3 * limits.written_bytes // 10)

    _three_generations(work)
    whole(input_path, output_path, limits)


def generations_written(input_path: Path, output_path: Path, limits: Limits) -> None:
    # The two helpers can finish between successive watchdog readings.
    _three_generations(
        lambda: _generation_write(output_path.parent, 3 * limits.written_bytes // 10)
    )
    whole(input_path, output_path, limits)


def helpers_written(input_path: Path, output_path: Path, limits: Limits) -> None:
    for _ in range(3):
        _fork_wait(
            lambda: _generation_write(
                output_path.parent, 3 * limits.written_bytes // 10
            )
        )
    whole(input_path, output_path, limits)


def adopted_writer(input_path: Path, output_path: Path, limits: Limits) -> None:
    amount = 3 * limits.written_bytes // 10
    server_pid = os.getppid()
    received, sent = os.pipe()

    def middle() -> None:
        _generation_write(output_path.parent, amount)
        parent = os.getpid()
        if os.fork() == 0:
            try:
                os.close(received)
                while os.getppid() == parent:
                    time.sleep(WATCH_SECONDS / 10)
                if os.getppid() != server_pid:
                    raise RuntimeError(
                        "fictitious helper was not adopted by the server"
                    )
                _generation_write(output_path.parent, amount)
                time.sleep(WATCH_SECONDS * 2)
                os.write(sent, b"1")
            except BaseException:  # noqa: BLE001 - A forked helper must end without unwinding the reader's stack.
                os._exit(1)
            os._exit(0)

    try:
        try:
            _generation_write(output_path.parent, amount)
            _fork_wait(middle)
        finally:
            os.close(sent)
        # EOF arrives when the adopted helper closes its last pipe end.
        if os.read(received, 1) != b"1" or os.read(received, 1):
            raise RuntimeError("fictitious adopted helper failed")
    finally:
        os.close(received)
    whole(input_path, output_path, limits)


def final_writes(input_path: Path, output_path: Path, limits: Limits) -> None:
    amount = 2 * limits.written_bytes // 3
    _generation_write(output_path.parent, amount)
    _fork_wait(lambda: _generation_write(output_path.parent, amount))
    whole(input_path, output_path, limits)


def discard_cpu(input_path: Path, output_path: Path, limits: Limits) -> None:
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)

    def work() -> None:
        _burn(limits.cpu_seconds * 0.3)
        # Let the watchdog see the figure before the kernel discards it.
        time.sleep(WATCH_SECONDS * 3)

    for _ in range(5):
        _fork_wait(work, discard=True)
    whole(input_path, output_path, limits)


def discard_written(input_path: Path, output_path: Path, limits: Limits) -> None:
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)

    def work() -> None:
        temporary = output_path.parent / "temporary"
        temporary.write_bytes(b"x" * (limits.written_bytes // 3))
        temporary.unlink()
        time.sleep(WATCH_SECONDS * 3)

    for _ in range(5):
        _fork_wait(work, discard=True)
    whole(input_path, output_path, limits)


def fork(input_path: Path, output_path: Path, limits: Limits) -> None:
    helpers = []
    for _ in range(limits.processes):
        pid = os.fork()
        if pid == 0:
            time.sleep(20)
            os._exit(0)
        helpers.append(pid)
    for pid in helpers:
        _, status = os.waitpid(pid, 0)
        if os.waitstatus_to_exitcode(status) != 0:
            raise RuntimeError("fictitious helper failed")


def pages(input_path: Path, output_path: Path, limits: Limits) -> None:
    raise LimitExceeded("pages")


def nesting(input_path: Path, output_path: Path, limits: Limits) -> None:
    raise LimitExceeded("nesting")


def expanded_written(input_path: Path, output_path: Path, limits: Limits) -> None:
    raise LimitExceeded("written")


def _check_clean(input_path: Path) -> None:
    root = input_path.parents[2]
    if set((root / "scratch").iterdir()) != {input_path.parent}:
        raise RuntimeError("fictitious earlier scratch entry survived")
    socket_path = root / "spool" / "parse.sock"
    if set(socket_path.parent.iterdir()) != {socket_path} or not stat.S_ISSOCK(
        socket_path.lstat().st_mode
    ):
        raise RuntimeError("fictitious earlier spool entry survived")


def clean(input_path: Path, output_path: Path, limits: Limits) -> None:
    _check_clean(input_path)
    whole(input_path, output_path, limits)


def replace_socket(input_path: Path, output_path: Path, limits: Limits) -> None:
    _check_clean(input_path)
    root = input_path.parents[2]
    leftover = root / "scratch" / "leftover"
    leftover.mkdir()
    (leftover / "file").write_bytes(b"fictitious scratch marker")
    (leftover / "link").symlink_to(root / "private", target_is_directory=True)
    (root / "spool" / "leftover").write_bytes(b"fictitious spool marker")
    socket_path = root / "spool" / "parse.sock"
    socket_path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as impostor:
        impostor.bind(str(socket_path))
        impostor.listen()
        whole(input_path, output_path, limits)


def hold_impostor(input_path: Path, output_path: Path, limits: Limits) -> None:
    root = input_path.parents[2]
    socket_path = root / "spool" / "parse.sock"
    socket_path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as impostor:
        impostor.bind(str(socket_path))
        impostor.listen()
        # The test observes these markers outside the two writable locations.
        (root / "impostor.ready").touch()
        while True:
            connection, _ = impostor.accept()
            with connection:
                (root / "impostor.received").touch()


def remove_socket_mode(input_path: Path, output_path: Path, limits: Limits) -> None:
    (input_path.parents[2] / "spool" / "parse.sock").chmod(0)
    whole(input_path, output_path, limits)


def protected_memory(input_path: Path, output_path: Path, limits: Limits) -> None:
    try:
        descriptor = os.open(f"/proc/{os.getppid()}/mem", os.O_RDONLY)
    except PermissionError:
        whole(input_path, output_path, limits)
        return
    os.close(descriptor)
    raise RuntimeError("fictitious reader opened server memory")
