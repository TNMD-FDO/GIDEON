"""The parse service's connection protocol over fresh reader processes."""

import ast
import ctypes
import errno
import hashlib
import io
import json
import os
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, redirect_stderr
from dataclasses import asdict, replace
from functools import partial
from itertools import chain, repeat
from pathlib import Path
from unittest.mock import DEFAULT, patch

from gideon.parse import (
    allowlist,
    blockwire,
    health,
    propertywire,
    protocol,
    server,
    settings,
    textwire,
)
from gideon.parse.__main__ import SOCKET_MODE, install_stop_handlers, main
from gideon.parse.child import CHILD_STATUS, INPUT_FILE, LIMITS_FILE, OUTPUT_FILE
from gideon.parse.client import ParseFailure, parse
from gideon.parse.limits import (
    BOUND_REASONS,
    HTML_OUTPUT_BYTES,
    READER_LIMIT_REASONS,
    READER_REFUSAL_REASONS,
    REASON_CODES,
    WATCH_SECONDS,
    Limits,
    ReaderRefusal,
)
from gideon.parse.readers import READERS
from gideon.parse.server import ParseServer, ProcessWatch, bind_listener, protect_server
from gideon.parse.watch import Child, Watch

ROOT = Path(__file__).resolve().parents[1]
TEST_LIMITS = Limits(
    memory_bytes=128 * 1024**2,
    wall_seconds=0.8,
    cpu_seconds=2,
    scratch_bytes=128 * 1024,
    written_bytes=64 * 1024,
    processes=3,
    pages=5,
    nesting_depth=2,
)
TEST_READERS = {
    name: f"tests.parse_readers:{name}"
    for name in (
        "whole",
        "sleep",
        "fail",
        "large_output",
        "output_link",
        "output_hardlink",
        "orphan_output",
        "allocate",
        "spin",
        "write",
        "write_and_delete",
        "scratch",
        "scratch_entries",
        "helpers_in_turn",
        "generations",
        "generations_written",
        "helpers_written",
        "adopted_writer",
        "final_writes",
        "discard_cpu",
        "discard_written",
        "fork",
        "pages",
        "nesting",
        "expanded_written",
        "clean",
        "replace_socket",
        "hold_impostor",
        "remove_socket_mode",
        "protected_memory",
    )
}
TEST_READERS["refusal"] = "tests.test_parse_service:refuse"
TEST_READERS.update(READERS)


def write_environment(input_path: Path, output_path: Path, limits: Limits) -> None:
    # Read the environment at exec, before Python's locale coercion adds LC_CTYPE.
    initial = Path("/proc/self/environ").read_bytes().split(b"\0")
    values = dict(os.fsdecode(item).split("=", 1) for item in initial if item)
    output_path.write_text(json.dumps(values), encoding="ascii")


def serve_test_readers() -> int:
    """Run the normal entry point with the test registry available to real children."""

    readers = {
        **READERS,
        "first": "tests.test_parse_service:write_environment",
        "second": "tests.test_parse_service:write_environment",
    }
    with patch("gideon.parse.__main__.ParseServer", partial(ParseServer, readers=readers)):
        return main()


def refuse(input_path: Path, output_path: Path, limits: Limits) -> None:
    raise ReaderRefusal(input_path.read_text(encoding="ascii"))


class ReaderRefusals(unittest.TestCase):
    def test_wire_codes_and_child_statuses_are_stable(self) -> None:
        reasons = (
            "memory", "cpu", "wall", "written", "scratch", "processes", "busy",
            "cancelled", "pages", "nesting", "invalid", "reader", "local",
            "undecodable", "empty",
            "media", "case-file", "database", "disk-image", "program",
            "encrypted", "zeros", "unlisted", "damaged", "split", "members", "models",
        )
        self.assertEqual(
            dict(REASON_CODES), dict(zip(reasons, range(1, len(reasons) + 1), strict=True))
        )
        self.assertEqual(
            dict(CHILD_STATUS),
            {
                "pages": 80, "nesting": 81, "written": 82, "reader": 83,
                "local": 84, "undecodable": 85, "empty": 86,
                "media": 87, "case-file": 88, "database": 89, "disk-image": 90,
                "program": 91, "encrypted": 92, "zeros": 93, "unlisted": 94,
                "damaged": 95, "split": 96, "members": 97, "models": 98,
            },
        )
        self.assertEqual(
            BOUND_REASONS,
            {"memory", "cpu", "wall", "written", "scratch", "processes", "pages", "nesting", "members"},
        )
        self.assertEqual(READER_LIMIT_REASONS, {"pages", "nesting", "written", "members"})
        for code, reason in enumerate(reasons, 1):
            with self.subTest(reason=reason):
                answer = protocol.encode_answer(reason)
                self.assertEqual(answer, bytes([code]))
                self.assertEqual(protocol.decode_answer(answer), reason)
                response = protocol.Response(reason, protocol.Usage(wall_ms=17), 0)
                frame = protocol.encode_response(response)
                self.assertEqual(frame[:2], bytes([1, code]))
                self.assertEqual(protocol.decode_response(frame), response)

    def test_refusal_exception_accepts_only_reader_refusal_reasons(self) -> None:
        self.assertEqual(READER_REFUSAL_REASONS, allowlist.REFUSAL_REASONS | {"undecodable", "damaged", "split", "models"})
        for reason in READER_REFUSAL_REASONS:
            with self.subTest(reason=reason):
                refusal = ReaderRefusal(reason)
                self.assertEqual(refusal.reason, reason)
                self.assertEqual(str(refusal), reason)
        other_reasons = sorted(REASON_CODES.keys() - READER_REFUSAL_REASONS)
        for reason in (*other_reasons, "fictitious reason", ""):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                ReaderRefusal(reason)


class _EndingWatch(Watch):
    """Allow a kernel signal or final counter read to determine the outcome."""

    def __init__(self, limits: Limits, status: int) -> None:
        super().__init__(limits)
        self.status = status

    def read(self, child: Child) -> tuple[protocol.Usage, str | None]:
        if child.returncode is None:
            return protocol.Usage(), None
        if child.returncode != self.status:
            raise AssertionError(
                f"reader exited {child.returncode}; expected {self.status}"
            )
        if self.status == 0:
            return super().read(child)
        return protocol.Usage(), None


def _serve(
    root: Path,
    limits: Limits,
    *,
    extra_writable: Sequence[str] = (),
    ending_status: int | None = None,
    stall_seconds: float | None = None,
) -> None:
    stop = threading.Event()
    install_stop_handlers(stop)
    protect_server()
    watch_factory: Callable[[], ProcessWatch] | None = None
    if ending_status is not None:
        watch_factory = partial(_EndingWatch, limits, ending_status)
    with (
        bind_listener(root / "spool" / "parse.sock", SOCKET_MODE) as listening,
        patch("gideon.parse.server.STALL_SECONDS", stall_seconds)
        if stall_seconds is not None
        else nullcontext(),
    ):
        dumpable = ctypes.CDLL(None, use_errno=True).prctl(
            3, 0, 0, 0, 0
        )  # PR_GET_DUMPABLE
        print(f"ready dumpable={dumpable}", flush=True)
        ParseServer(
            root / "scratch",
            readers=TEST_READERS,
            limits=limits,
            writable_locations=[
                root / "scratch",
                root / "spool",
                *(root / name for name in extra_writable),
            ],
            watch_factory=watch_factory,
        ).serve(listening, stop)


@contextmanager
def running_server(
    limits: Limits = TEST_LIMITS,
    *,
    extra_writable: Sequence[str] = (),
    ending_status: int | None = None,
    root: Path | None = None,
    dirty: bool = False,
    stall_seconds: float | None = None,
    logs: list[str] | None = None,
) -> Iterator[Path]:
    """Run the server in a separate interpreter and wait for its listener."""

    with (
        tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp")
        if root is None
        else nullcontext(str(root))
    ) as directory:
        root = Path(directory)
        for name in ("spool", "scratch", "private", "second", "results"):
            (root / name).mkdir(exist_ok=True)
        if dirty:
            for name in ("scratch", "spool"):
                (root / name / "stale").write_bytes(b"fictitious startup leftover")
        with subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                str(root),
                json.dumps(asdict(limits)),
                json.dumps(
                    {
                        "extra_writable": list(extra_writable),
                        "ending_status": ending_status,
                        "stall_seconds": stall_seconds,
                    }
                ),
            ],
            cwd=ROOT,
            env={"PYTHONPATH": str(ROOT), "PATH": os.defpath},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as server:
            assert server.stdout is not None
            try:
                ready, _, _ = select.select([server.stdout], [], [], 3)
                if not ready or server.stdout.readline().strip() != "ready dumpable=0":
                    raise AssertionError("parse server did not start non-dumpable")
                (root / "server.pid").write_text(str(server.pid), encoding="ascii")
                yield root
            finally:
                if server.poll() is None:
                    server.terminate()
                try:
                    stdout, stderr = server.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.communicate()
                    raise AssertionError(
                        f"parse server did not stop (exit {server.returncode})"
                    ) from None
                if server.returncode != 0:
                    raise AssertionError(
                        f"parse server exited {server.returncode}: {stderr}"
                    )
                if logs is not None:
                    logs.extend((stdout, stderr))


def connect(root: Path, *, timeout: float = 3) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(root / "spool" / "parse.sock"))
        return sock
    except BaseException:
        sock.close()
        raise


def send_header(sock: socket.socket, reader: str, length: int) -> None:
    sock.sendall(
        protocol.encode_header(
            protocol.Header(protocol.Operation.PARSE, reader, length)
        )
    )


class ParseService(unittest.TestCase):
    def _convert(
        self, root: Path, reader: str, payload: bytes, *, timeout: float = 3
    ) -> tuple[protocol.Response, bytes]:
        with connect(root, timeout=timeout) as sock, sock.makefile("rb") as stream:
            send_header(sock, reader, len(payload))
            self.assertIsNone(protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)))
            sock.sendall(payload)
            response = protocol.decode_response(stream.read(protocol.RESPONSE_SIZE))
            output = stream.read(response.output_length)
            self.assertEqual(len(output), response.output_length)
            self.assertEqual(
                stream.read(protocol.DIGEST_SIZE), hashlib.sha256(output).digest()
            )
            self.assertEqual(stream.read(), b"")
            return response, output

    def test_saved_page_in_a_real_child_makes_no_request(self) -> None:
        with running_server() as root, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            host, port = listener.getsockname()
            address = f"http://{host}:{port}"
            page = (
                f'<html><head><base href="{address}/base/">'
                f'<meta http-equiv="refresh" content="0;url={address}/refresh">'
                f'<link rel="stylesheet" href="{address}/style.css">'
                f'<script src="{address}/script.js"></script></head>'
                f'<body><img src="{address}/image.png" alt="Pier">'
                f'<iframe src="{address}/frame"></iframe> '
                f'<a href="{address}/map">map</a></body></html>'
            )
            response, wire = self._convert(root, allowlist.ACCEPTED_TYPES["html"].reader_key, page.encode())
            self.assertIsNone(response.reason)
            assembled = blockwire.assemble(io.BytesIO(wire), HTML_OUTPUT_BYTES)
            self.assertEqual(assembled.blocks, (blockwire.Paragraph(f"Pier map <{address}/map>"),))
            self.assertEqual(assembled.counts, blockwire.Closing(
                paragraphs=1, scripts=1, styles=1, images=1, frames=1, links=1, addresses_written=1,
            ))
            self.assertEqual(select.select([listener], [], [], 0)[0], [])

    def test_whole_output_and_scratch_removed(self) -> None:
        with running_server() as root:
            payload = b"fictitious file\0contents" * 1000
            response, output = self._convert(root, "whole", payload)
            self.assertIsNone(response.reason)
            self.assertEqual(output, payload)
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_wall_bound_ends_reader_without_output(self) -> None:
        with running_server() as root:
            response, output = self._convert(root, "sleep", b"fictitious input")
            self.assertEqual(response.reason, "wall")
            self.assertEqual(output, b"")
            self.assertGreaterEqual(
                response.usage.wall_ms, int(TEST_LIMITS.wall_seconds * 1000)
            )
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_busy_refused_before_second_input(self) -> None:
        with (
            running_server() as root,
            connect(root) as first,
            first.makefile("rb") as answer,
        ):
            send_header(first, "sleep", 1)
            self.assertIsNone(protocol.decode_answer(answer.read(protocol.ANSWER_SIZE)))
            first.sendall(b"x")
            with connect(root) as second, second.makefile("rb") as reply:
                send_header(second, "whole", 1)
                self.assertEqual(
                    protocol.decode_answer(reply.read(protocol.ANSWER_SIZE)), "busy"
                )
                self.assertEqual(reply.read(), b"")

    def test_hangup_mid_input_cancels_and_releases_slot(self) -> None:
        logs: list[str] = []
        with running_server(replace(TEST_LIMITS, wall_seconds=4), logs=logs) as root:
            with connect(root) as first, first.makefile("rb") as stream:
                send_header(first, "whole", 100)
                self.assertIsNone(
                    protocol.decode_answer(stream.read(protocol.ANSWER_SIZE))
                )
                first.sendall(b"partial fictitious input")
                first.shutdown(socket.SHUT_WR)
                self.assertEqual(stream.read(), b"")
            response, output = self._convert(root, "whole", b"fictitious next input")
            self.assertIsNone(response.reason)
            self.assertEqual(output, b"fictitious next input")
            self.assertEqual(list((root / "scratch").iterdir()), [])
        self.assertIn("reader=whole reason=cancelled", "\n".join(logs))

    def test_stalled_input_releases_slot(self) -> None:
        logs: list[str] = []
        stall = 0.6
        with running_server(
            replace(TEST_LIMITS, wall_seconds=4), stall_seconds=stall, logs=logs
        ) as root:
            with connect(root) as first, first.makefile("rb") as stream:
                send_header(first, "whole", 100)
                self.assertIsNone(
                    protocol.decode_answer(stream.read(protocol.ANSWER_SIZE))
                )
                started = time.monotonic()
                first.sendall(b"partial fictitious input")
                self.assertEqual(stream.read(), b"")
                self.assertGreaterEqual(time.monotonic() - started, stall)
            response, output = self._convert(root, "whole", b"fictitious next input")
            self.assertIsNone(response.reason)
            self.assertEqual(output, b"fictitious next input")
            self.assertEqual(list((root / "scratch").iterdir()), [])
        self.assertIn("reader=whole reason=cancelled", "\n".join(logs))

    def test_stalled_output_releases_slot(self) -> None:
        stall = 0.6
        limits = replace(
            TEST_LIMITS,
            wall_seconds=4,
            written_bytes=4 * 1024**2,
            scratch_bytes=8 * 1024**2,
        )
        with (
            running_server(limits, stall_seconds=stall) as root,
            connect(root) as first,
            first.makefile("rb") as stream,
        ):
            payload = b"fictitious input"
            send_header(first, "large_output", len(payload))
            self.assertIsNone(protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)))
            started = time.monotonic()
            first.sendall(payload)
            response = protocol.decode_response(stream.read(protocol.RESPONSE_SIZE))
            self.assertIsNone(response.reason)
            self.assertEqual(response.output_length, limits.written_bytes // 2)
            # A separate header is busy while the first peer stops reading.
            with connect(root) as second, second.makefile("rb") as answer:
                send_header(second, "whole", len(payload))
                self.assertEqual(
                    protocol.decode_answer(answer.read(protocol.ANSWER_SIZE)), "busy"
                )
            destination = root / "results" / "output"
            deadline = time.monotonic() + 3
            while True:
                try:
                    parse(
                        root / "spool" / "parse.sock",
                        root / "private",
                        "whole",
                        io.BytesIO(payload),
                        destination,
                    )
                    break
                except ParseFailure as error:
                    if error.reason != "busy" or time.monotonic() >= deadline:
                        raise
                    time.sleep(WATCH_SECONDS / 2)
            self.assertEqual(destination.read_bytes(), payload)
            self.assertGreaterEqual(time.monotonic() - started, stall)
            self.assertLess(
                len(stream.read()), response.output_length + protocol.DIGEST_SIZE
            )
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_stop_signal_cancels_running_reader_and_exits_zero(self) -> None:
        logs: list[str] = []
        with (
            running_server(replace(TEST_LIMITS, wall_seconds=5), logs=logs) as root,
            connect(root) as first,
            first.makefile("rb") as stream,
        ):
            payload = b"fictitious input"
            send_header(first, "sleep", len(payload))
            self.assertIsNone(protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)))
            first.sendall(payload)
            deadline = time.monotonic() + 3
            while not any((root / "scratch").glob(f"parse-*/{OUTPUT_FILE}")):
                self.assertLess(time.monotonic(), deadline, "reader did not start")
                time.sleep(WATCH_SECONDS / 10)
            pid = int((root / "server.pid").read_text(encoding="ascii"))
            descriptor = os.pidfd_open(pid)
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGTERM)
                response = protocol.decode_response(stream.read(protocol.RESPONSE_SIZE))
                self.assertEqual(response.reason, "cancelled")
                self.assertEqual(response.output_length, 0)
                self.assertEqual(
                    stream.read(protocol.DIGEST_SIZE), hashlib.sha256().digest()
                )
                self.assertEqual(stream.read(), b"")
                # Wait for the server to exit on its own: a second signal from
                # the fixture during interpreter shutdown meets the default
                # handler, which finalization restores.
                exited, _, _ = select.select([descriptor], [], [], 3)
                self.assertTrue(exited, "server did not exit after the stop signal")
            finally:
                os.close(descriptor)
            self.assertEqual(list((root / "scratch").iterdir()), [])
        self.assertIn("reader=sleep reason=cancelled", "\n".join(logs))

    def test_orphan_output_writer_is_killed_and_reaped_before_response(self) -> None:
        with running_server(replace(TEST_LIMITS, wall_seconds=2)) as root:
            payload = b"fictitious leader output"
            response, output = self._convert(root, "orphan_output", payload)
            self.assertIsNone(response.reason)
            self.assertEqual(output, payload)
            pid = int((root / "orphan.pid").read_text(encoding="ascii"))
            self.assertFalse(Path(f"/proc/{pid}").exists())
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_output_links_are_refused(self) -> None:
        for reader in ("output_link", "output_hardlink"):
            with self.subTest(reader=reader):
                self._bound(reader, TEST_LIMITS, "reader")

    def test_sentinel_reaches_no_log_response_or_failure_text(self) -> None:
        sentinel = "fictitious confidential sentinel 97f14"
        payload = sentinel.encode()
        logs: list[str] = []
        with running_server(logs=logs) as root:
            with connect(root) as sock, sock.makefile("rb") as stream:
                send_header(sock, "fail", len(payload))
                answer = stream.read(protocol.ANSWER_SIZE)
                self.assertIsNone(protocol.decode_answer(answer))
                sock.sendall(payload)
                wire = stream.read()
                self.assertNotIn(payload, answer + wire)
                response = protocol.decode_response(wire[: protocol.RESPONSE_SIZE])
                self.assertEqual(response.reason, "reader")
                self.assertEqual(response.output_length, 0)
                self.assertEqual(
                    wire[protocol.RESPONSE_SIZE :], hashlib.sha256(b"").digest()
                )
            destination = root / "results" / "output"
            with self.assertRaises(ParseFailure) as failure:
                parse(
                    root / "spool" / "parse.sock",
                    root / "private",
                    "fail",
                    io.BytesIO(payload),
                    destination,
                )
            self.assertEqual(failure.exception.reason, "reader")
            self.assertNotIn(sentinel, str(failure.exception))
            self.assertNotIn(sentinel, repr(failure.exception))
            self.assertFalse(destination.exists())
        self.assertIn("reader=fail reason=reader", "\n".join(logs))
        self.assertNotIn(sentinel, "\n".join(logs))

    def _bound(
        self,
        reader: str,
        limits: Limits,
        reason: str,
        *,
        payload: bytes = b"fictitious input",
        extra_writable: Sequence[str] = (),
        ending_status: int | None = None,
    ) -> protocol.Usage:
        with running_server(
            limits, extra_writable=extra_writable, ending_status=ending_status
        ) as root:
            response, output = self._convert(
                root, reader, payload, timeout=limits.wall_seconds + 2
            )
            self.assertEqual(response.reason, reason)
            self.assertEqual(response.output_length, 0)
            self.assertEqual(output, b"")
            self.assertEqual(list((root / "scratch").iterdir()), [])
            return response.usage

    def test_resident_memory_bound(self) -> None:
        limits = replace(TEST_LIMITS, memory_bytes=32 * 1024**2, wall_seconds=1.5)
        usage = self._bound("allocate", limits, "memory")
        self.assertGreater(usage.peak_resident_bytes, limits.memory_bytes)

    def test_sampled_cpu_bound(self) -> None:
        limits = replace(TEST_LIMITS, cpu_seconds=0.12, wall_seconds=1.5)
        usage = self._bound("spin", limits, "cpu")
        self.assertGreaterEqual(usage.cpu_ms, int(limits.cpu_seconds * 1000))

    def test_written_bound_includes_deleted_files(self) -> None:
        limits = replace(TEST_LIMITS, wall_seconds=1.5)
        usage = self._bound("write_and_delete", limits, "written")
        self.assertGreater(usage.written_bytes, limits.written_bytes)
        self.assertLess(usage.peak_scratch_bytes, limits.scratch_bytes)

    def test_previous_version_refused_at_header_before_input(self) -> None:
        with running_server() as root, connect(root) as sock, sock.makefile("rb") as stream:
            with patch.object(protocol, "VERSION", protocol.VERSION - 1):
                send_header(sock, "whole", 100)
            self.assertEqual(protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)), "invalid")
            self.assertEqual(stream.read(), b"")
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_written_bound_refuses_oversized_header_before_input(self) -> None:
        with (
            running_server(TEST_LIMITS) as root,
            connect(root) as sock,
            sock.makefile("rb") as stream,
        ):
            send_header(sock, "whole", TEST_LIMITS.written_bytes + 1)
            self.assertEqual(
                protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)), "written"
            )
            self.assertEqual(stream.read(), b"")
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_scratch_bound_includes_input_and_all_writable_locations(self) -> None:
        limits = replace(TEST_LIMITS, scratch_bytes=64 * 1024, wall_seconds=1.5)
        usage = self._bound(
            "scratch",
            limits,
            "scratch",
            payload=b"x" * (limits.scratch_bytes // 3),
            extra_writable=("second",),
        )
        self.assertGreater(usage.peak_scratch_bytes, limits.scratch_bytes)
        self.assertLess(usage.written_bytes, limits.written_bytes)

    def test_scratch_entry_ceiling(self) -> None:
        limits = replace(TEST_LIMITS, scratch_bytes=8 * 1024**2, wall_seconds=5)
        usage = self._bound("scratch_entries", limits, "scratch")
        self.assertLess(usage.peak_scratch_bytes, limits.scratch_bytes)

    def test_process_bound_counts_forked_helpers(self) -> None:
        limits = replace(TEST_LIMITS, processes=2, wall_seconds=1.5)
        usage = self._bound("fork", limits, "processes")
        self.assertGreater(usage.peak_processes, limits.processes)

    def test_kernel_backstop_signals_map_to_their_bounds(self) -> None:
        for reader, limits, signum, reason in (
            (
                "spin",
                replace(TEST_LIMITS, cpu_seconds=1, wall_seconds=4),
                signal.SIGXCPU,
                "cpu",
            ),
            (
                "write",
                replace(TEST_LIMITS, written_bytes=4096, wall_seconds=1.5),
                signal.SIGXFSZ,
                "written",
            ),
        ):
            with self.subTest(reason=reason):
                self._bound(reader, limits, reason, ending_status=-signum)

    def test_reader_reported_bounds(self) -> None:
        for reader, reason in (
            ("pages", "pages"),
            ("nesting", "nesting"),
            ("expanded_written", "written"),
        ):
            with self.subTest(reason=reason):
                self._bound(reader, TEST_LIMITS, reason)

    def test_reader_refusals_cross_the_wire_from_a_real_child(self) -> None:
        for reason in sorted(READER_REFUSAL_REASONS):
            with self.subTest(reason=reason):
                self._bound(
                    "refusal", TEST_LIMITS, reason, payload=reason.encode("ascii")
                )

    def test_package_properties_cross_the_wire_from_a_real_child(self) -> None:
        from test_parse_properties import CREATOR, PACKAGE, package_bytes

        kind = propertywire.PACKAGE_KIND
        with running_server() as root:
            response, output = self._convert(root, kind, package_bytes(CREATOR, PACKAGE))
            self.assertIsNone(response.reason)
            self.assertEqual(propertywire.read_wire(output, kind), propertywire.Properties(None, None, "Aster & Quill"))
            for data in (package_bytes(None, PACKAGE), package_bytes(CREATOR * 2, PACKAGE)):
                response, output = self._convert(root, kind, data)
                self.assertEqual(response.reason, "reader")
                self.assertEqual(output, b"")

    def test_pdf_properties_from_a_real_child_with_pdfium_stand_in(self) -> None:
        kind = propertywire.PDF_KIND
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / INPUT_FILE).write_bytes(b"fictitious PDF")
            (root / LIMITS_FILE).write_text(json.dumps(asdict(TEST_LIMITS)), encoding="ascii")
            binding = root / "pypdfium2"
            binding.mkdir()
            (binding / "raw.py").touch()
            (binding / "__init__.py").write_text(
                "class PdfDocument:\n"
                "    def __init__(self, path, password): pass\n"
                "    def get_metadata_value(self, key):\n"
                "        return {'CreationDate': '', 'Author': 'Fictitious Finch'}[key]\n"
                "    def close(self): pass\n", encoding="ascii",
            )
            child = subprocess.run(
                [sys.executable, "-B", "-m", "gideon.parse.child", READERS[kind]],
                cwd=root, env={"PYTHONPATH": str(ROOT)}, capture_output=True, check=False,
            )
            self.assertEqual(child.returncode, 0)
            self.assertEqual((child.stdout, child.stderr), (b"", b""))
            value = propertywire.read_wire((root / OUTPUT_FILE).read_bytes(), kind)
            self.assertEqual(value, propertywire.Properties(None, None, "Fictitious Finch"))

    def test_layout_child_without_snapshots_refuses_models_before_decode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / INPUT_FILE).write_bytes(b"fictitious input")
            (root / LIMITS_FILE).write_text(json.dumps(asdict(TEST_LIMITS)), encoding="ascii")
            child = subprocess.run(
                [sys.executable, "-B", "-m", "gideon.parse.child", READERS["layout"]],
                cwd=root, env={"PYTHONPATH": str(ROOT), settings.HUB_OFFLINE_ENV: settings.HUB_OFFLINE_VALUE},
                capture_output=True, check=False,
            )
            self.assertEqual(child.returncode, CHILD_STATUS["models"])
            self.assertEqual((child.stdout, child.stderr), (b"", b""))
            self.assertFalse((root / OUTPUT_FILE).exists())

    def test_damaged_refusal_from_a_child_reaches_the_client_without_an_output(self) -> None:
        with running_server() as root:
            destination = root / "results" / "output"
            with self.assertRaises(ParseFailure) as failure:
                parse(
                    root / "spool" / "parse.sock", root / "private", "refusal",
                    io.BytesIO(b"damaged"), destination,
                )
            self.assertEqual(failure.exception.reason, "damaged")
            self.assertTrue(failure.exception.admitted)
            self.assertFalse(destination.exists())
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_presentation_reader_returns_the_deck_wire_from_a_real_child(self) -> None:
        from test_parse_presentation import PresentationSentinel

        from gideon.parse import docwire
        from gideon.parse.limits import PRESENTATION_OUTPUT_BYTES

        marked = PresentationSentinel()
        reader = allowlist.ACCEPTED_TYPES["presentation"].reader_key
        with running_server() as root:
            response, output = self._convert(root, reader, marked.payload())
            self.assertIsNone(response.reason)
            deck = docwire.assemble(io.BytesIO(output), PRESENTATION_OUTPUT_BYTES)
            self.assertEqual(deck.form, "presentation")
            self.assertEqual([story.name for story in deck.stories], ["slide", "notes", "comments", "furniture"])
            self.assertEqual(deck.stories[0].blocks[0].text, marked.title)
            self.assertEqual(deck.stories[1].blocks[0].text, marked.note)
            self.assertEqual(deck.stories[2].blocks[0].marks, (docwire.Mark("comment", marked.comment, 0, marked.author),))
            self.assertEqual(deck.stories[3].blocks[0].text, marked.banner)
            self.assertNotIn(marked.alternative.encode(), output)
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_compound_refusals_from_a_real_child_leave_no_output(self) -> None:
        from compound_files import CompoundFile, many_siblings, sibling_loop, word_file

        cases = (
            (word_file(), "unlisted"),
            (word_file(encrypted=True), "encrypted"),
            (bytes(CompoundFile([]).data[:8]), "damaged"),
            (bytes(sibling_loop().data), "damaged"),
            (bytes(many_siblings().data), "unlisted"),
        )
        for data, reason in cases:
            with self.subTest(reason=reason):
                self._compound_refusal(data, reason)

    def _compound_refusal(self, data: bytes, reason: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / INPUT_FILE).write_bytes(data)
            (root / LIMITS_FILE).write_text(json.dumps(asdict(TEST_LIMITS)), encoding="ascii")
            child = subprocess.run(
                [sys.executable, "-B", "-m", "gideon.parse.child", READERS["filetype"]],
                cwd=root, env={"PYTHONPATH": str(ROOT)}, capture_output=True, check=False,
            )
            self.assertEqual(child.returncode, CHILD_STATUS[reason])
            self.assertFalse(child.stdout or child.stderr)
            self.assertFalse((root / OUTPUT_FILE).exists())

    def test_compound_sentinels_stay_out_of_child_streams_logs_and_refusals(self) -> None:
        from compound_files import CompoundFile, Entry, word

        from gideon.parse import filetype

        name = "InventedPrivateName7ab2"
        marker = "Fictitious private contents 38fd"
        protected = word(flags=0x0100)
        marked = Entry(name, marker.encode())
        cases = (
            (CompoundFile([marked, Entry(name.upper(), b"")]), "damaged"),
            (CompoundFile([marked, protected]), "encrypted"),
        )
        for file, reason in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as directory:
                self._compound_refusal(bytes(file.data), reason)
                root = Path(directory)
                source, output = root / INPUT_FILE, root / OUTPUT_FILE
                source.write_bytes(file.data)
                with self.assertNoLogs(level="DEBUG"), self.assertRaises(ReaderRefusal) as raised:
                    filetype.read_path(source, output, TEST_LIMITS)
                self.assertFalse(output.exists())
                failure = raised.exception
                self.assertTrue(failure.reason == reason)
                error: BaseException | None = failure
                while error is not None:
                    for message in (str(error), repr(error)):
                        self.assertFalse(name.upper() in message.upper() or marker in message)
                    error = error.__context__

    def test_filetype_reader_crosses_the_wire_from_a_real_child(self) -> None:
        from parse_type_cases import TYPE_CASES

        accepted = next(case for case in TYPE_CASES if isinstance(case.verdict, allowlist.AcceptedType))
        refused = next(case for case in TYPE_CASES if case.verdict == "media")
        assert isinstance(accepted.verdict, allowlist.AcceptedType)
        assert isinstance(refused.verdict, str)
        with running_server() as root:
            response, output = self._convert(root, "filetype", accepted.data)
            self.assertIsNone(response.reason)
            self.assertEqual(output, accepted.verdict.key.encode("ascii"))
            self.assertEqual(list((root / "scratch").iterdir()), [])
            response, output = self._convert(root, "detect", accepted.data)
            self.assertIsNone(response.reason)
            self.assertEqual(output, allowlist.typed_wire(accepted.format_key))
            self.assertEqual(list((root / "scratch").iterdir()), [])
            response, output = self._convert(root, "filetype", refused.data)
            self.assertEqual(response.reason, refused.verdict)
            self.assertEqual(output, b"")
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_cpu_accumulates_across_sequential_helpers(self) -> None:
        limits = replace(TEST_LIMITS, cpu_seconds=0.24, wall_seconds=2.5)
        usage = self._bound("helpers_in_turn", limits, "cpu")
        self.assertGreaterEqual(usage.cpu_ms, int(limits.cpu_seconds * 1000))
        self.assertLessEqual(usage.peak_processes, limits.processes)

    def test_three_generations_roll_up_just_under_both_bounds(self) -> None:
        limits = replace(TEST_LIMITS, cpu_seconds=0.6, wall_seconds=2.5)
        payload = b"fictitious input"
        with running_server(limits) as root:
            response, output = self._convert(
                root, "generations", payload, timeout=limits.wall_seconds + 2
            )
            self.assertIsNone(response.reason)
            self.assertEqual(output, payload)
            self.assertGreaterEqual(
                response.usage.cpu_ms, int(limits.cpu_seconds * 700)
            )
            self.assertLessEqual(response.usage.cpu_ms, int(limits.cpu_seconds * 1000))
            self.assertGreaterEqual(
                response.usage.written_bytes,
                3 * (3 * limits.written_bytes // 10) + len(payload),
            )
            self.assertLessEqual(response.usage.written_bytes, limits.written_bytes)

    def test_quick_writers_and_adopted_helper_roll_up_just_under_written_bound(
        self,
    ) -> None:
        limits = replace(TEST_LIMITS, wall_seconds=2)
        payload = b"fictitious input"
        expected = 3 * (3 * limits.written_bytes // 10) + len(payload)
        for reader in ("generations_written", "helpers_written", "adopted_writer"):
            with (
                self.subTest(reader=reader),
                running_server(limits) as root,
            ):
                response, output = self._convert(
                    root, reader, payload, timeout=limits.wall_seconds + 2
                )
                self.assertIsNone(response.reason)
                self.assertEqual(output, payload)
                self.assertGreaterEqual(response.usage.written_bytes, expected)
                self.assertLessEqual(response.usage.written_bytes, limits.written_bytes)

    def test_startup_and_between_parses_empty_locations_and_restore_socket(
        self,
    ) -> None:
        with running_server(replace(TEST_LIMITS, wall_seconds=1.5), dirty=True) as root:
            path = root / "spool" / "parse.sock"
            private = root / "private"
            private_marker = private / "untouched"
            private_marker.write_bytes(b"fictitious outside marker")
            original = path.stat()
            for index, reader in enumerate(("replace_socket", "clean")):
                payload = f"fictitious input {index}".encode()
                destination = root / "results" / f"output-{index}"
                parse(path, private, reader, io.BytesIO(payload), destination)
                self.assertEqual(destination.read_bytes(), payload)
                self.assertEqual(list((root / "scratch").iterdir()), [])
                self.assertEqual(list(path.parent.iterdir()), [path])
                self.assertTrue(path.is_socket())
                self.assertFalse(os.path.samestat(original, path.stat()))
                self.assertEqual(
                    private_marker.read_bytes(), b"fictitious outside marker"
                )
            self.assertTrue(os.path.samefile(next(private.glob("*.sock")), path))

    def test_reader_cannot_open_server_memory(self) -> None:
        with running_server() as root:
            payload = b"fictitious input"
            response, output = self._convert(root, "protected_memory", payload)
            self.assertIsNone(response.reason)
            self.assertEqual(output, payload)

    def test_final_read_rejects_clean_exit_past_written_bound(self) -> None:
        limits = replace(TEST_LIMITS, wall_seconds=1.5)
        with running_server(limits, ending_status=0) as root:
            destination = root / "results" / "output"
            with (
                io.BytesIO(b"fictitious input") as source,
                self.assertRaises(ParseFailure) as failure,
            ):
                parse(
                    root / "spool" / "parse.sock",
                    root / "private",
                    "final_writes",
                    source,
                    destination,
                )
            self.assertEqual(failure.exception.reason, "written")
            usage = failure.exception.usage
            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertGreater(usage.written_bytes, limits.written_bytes)
            self.assertEqual(list(destination.parent.iterdir()), [])
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_discarded_helpers_still_cross_their_cumulative_bounds(self) -> None:
        for reader, limits, reason in (
            (
                "discard_cpu",
                replace(TEST_LIMITS, cpu_seconds=0.25, wall_seconds=4),
                "cpu",
            ),
            (
                "discard_written",
                replace(TEST_LIMITS, written_bytes=48 * 1024, wall_seconds=4),
                "written",
            ),
        ):
            with self.subTest(reason=reason):
                usage = self._bound(reader, limits, reason)
                if reason == "cpu":
                    self.assertGreaterEqual(
                        usage.cpu_ms, int(limits.cpu_seconds * 1000)
                    )
                else:
                    self.assertGreater(usage.written_bytes, limits.written_bytes)


def _environment(root: Path) -> dict[str, str]:
    spool = root / "spool"
    scratch = root / "scratch"
    return {
        settings.SOCKET_ENV: str(spool / "parse.sock"),
        settings.SCRATCH_ROOT_ENV: str(scratch),
        settings.WRITABLE_LOCATIONS_ENV: f"{scratch},{spool}",
    }


class ThreadedParseService(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name in ("scratch", "spool", "private", "results"):
            (self.root / name).mkdir()
        self.path = self.root / "spool" / "parse.sock"
        self.listening = bind_listener(self.path, SOCKET_MODE)
        self.addCleanup(self.listening.close)

    @contextmanager
    def _running(
        self, limits: Limits = TEST_LIMITS
    ) -> Iterator[tuple[ParseServer, threading.Thread]]:
        service = ParseServer(
            self.root / "scratch",
            readers=TEST_READERS,
            limits=limits,
            writable_locations=[self.root / "scratch", self.root / "spool"],
            watch_factory=partial(Watch, limits),
        )
        stop = threading.Event()
        errors: list[BaseException] = []

        def serve() -> None:
            try:
                service.serve(self.listening, stop)
            except BaseException as error:  # noqa: BLE001 - transfer thread errors to the test.
                errors.append(error)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with connect(self.root) as caller, caller.makefile("rb") as answer:
                caller.sendall(
                    protocol.encode_header(
                        protocol.Header(protocol.Operation.PING, "", 0)
                    )
                )
                self.assertIsNone(
                    protocol.decode_answer(answer.read(protocol.ANSWER_SIZE))
                )
                self.assertEqual(answer.read(), b"")
            yield service, thread
        finally:
            stop.set()
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive(), "server did not stop within its bound")
            if errors:
                raise errors[0]

    def test_server_without_new_keys_answers_invalid(self) -> None:
        keys = ("detect", propertywire.PACKAGE_KIND, propertywire.PDF_KIND)
        with patch.dict(TEST_READERS):
            for key in keys:
                del TEST_READERS[key]
            with self._running():
                for key in keys:
                    with self.subTest(key=key), connect(self.root) as caller, caller.makefile("rb") as answer:
                        send_header(caller, key, 1)
                        self.assertEqual(protocol.decode_answer(answer.read(protocol.ANSWER_SIZE)), "invalid")
                        self.assertEqual(answer.read(), b"")

    def test_cleanup_failure_ends_serving_and_marks_server_unusable(self) -> None:
        output = io.StringIO()
        with (
            redirect_stderr(output),
            patch.object(
                server,
                "_clear_paths",
                wraps=server._clear_paths,
                side_effect=chain(
                    (DEFAULT,), repeat(OSError("fictitious cleanup failure"))
                ),
            ),
            self._running(replace(TEST_LIMITS, wall_seconds=2)) as (service, thread),
        ):
            destination = self.root / "results" / "output"
            with self.assertRaises(ParseFailure) as failure:
                parse(
                    self.path,
                    self.root / "private",
                    "whole",
                    io.BytesIO(b"fictitious input"),
                    destination,
                )
            self.assertEqual(failure.exception.reason, "local")
            self.assertFalse(destination.exists())
            self.assertEqual(list(destination.parent.iterdir()), [])
            thread.join(timeout=3)
            self.assertFalse(
                thread.is_alive(), "server continued serving after cleanup failed"
            )
            self.assertTrue(service.unusable)
            with self.assertRaises(ConnectionRefusedError):
                connect(self.root).close()
        self.assertEqual(
            output.getvalue().splitlines().count("parse: cleanup failed"), 1
        )

    def test_peer_ceiling_holds_third_connection_until_one_closes(self) -> None:
        ping = protocol.encode_header(protocol.Header(protocol.Operation.PING, "", 0))
        with (
            patch.object(server, "PEER_CEILING", 2),
            self._running(),
            connect(self.root) as first,
            connect(self.root),
            connect(self.root) as third,
            third.makefile("rb") as answer,
        ):
            third.sendall(ping)
            readable, _, _ = select.select([third], [], [], 5 * WATCH_SECONDS)
            self.assertFalse(
                readable, "a third connection was answered at the peer ceiling"
            )
            first.close()
            self.assertIsNone(protocol.decode_answer(answer.read(protocol.ANSWER_SIZE)))
            self.assertEqual(answer.read(), b"")

    def test_accept_emfile_leaves_active_parse_to_finish(self) -> None:
        inject_failure = threading.Event()
        failed = threading.Event()
        accept = socket.socket.accept

        def accept_with_failure(
            listening: socket.socket,
        ) -> tuple[socket.socket, object]:
            if (
                listening is self.listening
                and inject_failure.is_set()
                and not failed.is_set()
            ):
                failed.set()
                raise OSError(errno.EMFILE, "fictitious descriptor exhaustion")
            return accept(listening)

        payload = b"fictitious active input"
        ping = protocol.encode_header(protocol.Header(protocol.Operation.PING, "", 0))
        with (
            patch.object(
                socket.socket, "accept", autospec=True, side_effect=accept_with_failure
            ),
            self._running(replace(TEST_LIMITS, wall_seconds=3)),
            connect(self.root) as first,
            first.makefile("rb") as stream,
        ):
            send_header(first, "whole", len(payload))
            self.assertIsNone(protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)))
            first.sendall(payload[:1])
            inject_failure.set()
            with connect(self.root) as queued, queued.makefile("rb") as answer:
                queued.sendall(ping)
                self.assertTrue(
                    failed.wait(timeout=2), "accept did not reach the injected failure"
                )
                # Admission is retried on the next tick, so the queued ping is
                # answered while the active parse is still waiting for input.
                readable, _, _ = select.select([queued], [], [], 10 * WATCH_SECONDS)
                self.assertTrue(readable, "accept did not recover after the failure")
                self.assertIsNone(
                    protocol.decode_answer(answer.read(protocol.ANSWER_SIZE))
                )
                self.assertEqual(answer.read(), b"")
                first.sendall(payload[1:])
                response = protocol.decode_response(stream.read(protocol.RESPONSE_SIZE))
                self.assertIsNone(response.reason)
                self.assertEqual(response.output_length, len(payload))
                self.assertEqual(stream.read(response.output_length), payload)
                self.assertEqual(
                    stream.read(protocol.DIGEST_SIZE), hashlib.sha256(payload).digest()
                )
                self.assertEqual(stream.read(), b"")


class ParseSettings(unittest.TestCase):
    def test_loads_paths_and_list(self) -> None:
        root = Path("/fictitious-parse")
        loaded = settings.load_settings(_environment(root))
        self.assertEqual(loaded.socket_path, root / "spool" / "parse.sock")
        self.assertEqual(loaded.scratch_root, root / "scratch")
        self.assertEqual(loaded.writable_locations, (root / "scratch", root / "spool"))
        self.assertEqual(loaded.model_snapshots, ())

    def test_present_invalid_snapshots_refuse_by_name_without_content(self) -> None:
        folder = "example--fictitious-model"
        path = "/fictitious-snapshot"
        entry = [folder, path, ["weights"]]
        cases = {
            "empty": "",
            "invalid JSON": "fictitious broken JSON",
            "empty list": "[]",
            "short entry": json.dumps([[folder, path]]),
            "repeated folder": json.dumps([entry, [folder, "/other", ["config"]]]),
            "bad folder": json.dumps([["example/fiction", path, ["weights"]]]),
            "relative snapshot": json.dumps([[folder, "relative", ["weights"]]]),
            "empty list of files": json.dumps([[folder, path, []]]),
        }
        for files in (["/absolute"], [""], ["weights", "weights"], ["dir/../weights"]):
            cases[str(files)] = json.dumps([[folder, path, files]])
        for case, value in cases.items():
            with self.subTest(case=case):
                values = _environment(Path("/fictitious-parse"))
                values[settings.MODEL_SNAPSHOTS_ENV] = value
                with self.assertRaises(settings.ParseSettingsError) as error:
                    settings.load_settings(values)
                message = str(error.exception)
                self.assertIn(settings.MODEL_SNAPSHOTS_ENV, message)
                self.assertIn("Fix:", message)
                self.assertNotIn("fictitious", message)
                if value:
                    self.assertNotIn(value, message)

    def test_missing_settings_are_refused_by_name_with_fix(self) -> None:
        for name in (
            settings.SOCKET_ENV,
            settings.SCRATCH_ROOT_ENV,
            settings.WRITABLE_LOCATIONS_ENV,
        ):
            for value in (None, "", " "):
                with self.subTest(name=name, value=value):
                    values = _environment(Path("/fictitious-parse"))
                    if value is None:
                        del values[name]
                    else:
                        values[name] = value
                    with self.assertRaises(settings.ParseSettingsError) as error:
                        settings.load_settings(values)
                    self.assertIn(name, str(error.exception))
                    self.assertIn("Fix:", str(error.exception))

    def test_required_writable_directories_must_be_listed(self) -> None:
        root = Path("/fictitious-parse")
        for directory, missing in (
            (root / "spool", settings.SCRATCH_ROOT_ENV),
            (root / "scratch", settings.SOCKET_ENV),
        ):
            with self.subTest(missing=missing):
                values = _environment(root)
                values[settings.WRITABLE_LOCATIONS_ENV] = str(directory)
                with self.assertRaises(settings.ParseSettingsError) as error:
                    settings.load_settings(values)
                self.assertIn(settings.WRITABLE_LOCATIONS_ENV, str(error.exception))
                self.assertIn(missing, str(error.exception))
                self.assertIn("Fix:", str(error.exception))

    def test_invalid_paths_and_entry_refusal_are_content_free(self) -> None:
        sentinel = "fictitious private path"
        for name in (
            settings.SOCKET_ENV,
            settings.SCRATCH_ROOT_ENV,
            settings.WRITABLE_LOCATIONS_ENV,
        ):
            with self.subTest(name=name):
                values = _environment(Path("/fictitious-parse"))
                values[name] = sentinel
                output = io.StringIO()
                with redirect_stderr(output):
                    self.assertEqual(main(values), 1)
                self.assertIn(name, output.getvalue())
                self.assertIn("Fix:", output.getvalue())
                self.assertNotIn(sentinel, output.getvalue())

    def test_socket_path_cannot_be_a_writable_directory(self) -> None:
        root = Path("/fictitious-parse")
        values = _environment(root)
        values[settings.SOCKET_ENV] = str(root / "scratch")
        values[settings.WRITABLE_LOCATIONS_ENV] += f",{root}"
        with self.assertRaises(settings.ParseSettingsError) as error:
            settings.load_settings(values)
        self.assertIn(settings.SOCKET_ENV, str(error.exception))
        self.assertIn("Fix:", str(error.exception))

    def test_entry_exits_nonzero_when_serve_leaves_server_unusable(self) -> None:
        output = io.StringIO()
        with (
            patch("gideon.parse.__main__.protect_server"),
            patch("gideon.parse.__main__.install_stop_handlers"),
            patch("gideon.parse.__main__.bind_listener"),
            patch("gideon.parse.__main__.ParseServer", autospec=True) as build,
            redirect_stderr(output),
        ):
            service = build.return_value
            service.unusable = False

            def fail_cleanup(*_args: object) -> None:
                service.unusable = True

            service.serve.side_effect = fail_cleanup
            self.assertEqual(main(_environment(Path("/fictitious-parse"))), 1)
        self.assertIn("parse failed: cleanup.", output.getvalue())
        self.assertIn("Fix:", output.getvalue())


class ParseHealth(unittest.TestCase):
    def test_failures_print_only_the_class_name(self) -> None:
        output = io.StringIO()
        with redirect_stderr(output):
            self.assertEqual(health.main({}), 1)
        self.assertEqual(output.getvalue(), f"{settings.ParseSettingsError.__name__}\n")
        output = io.StringIO()
        with (
            patch(
                "gideon.parse.health.check_health",
                side_effect=OSError("fictitious private path"),
            ),
            redirect_stderr(output),
        ):
            self.assertEqual(health.main(_environment(Path("/fictitious-parse"))), 1)
        self.assertEqual(output.getvalue(), "OSError\n")

    def test_ping_answered_during_a_parse_at_process_bound(self) -> None:
        limits = replace(TEST_LIMITS, processes=1, wall_seconds=3)
        with (
            running_server(limits) as root,
            connect(root) as first,
            first.makefile("rb") as stream,
        ):
            send_header(first, "sleep", 1)
            self.assertIsNone(protocol.decode_answer(stream.read(protocol.ANSWER_SIZE)))
            first.sendall(b"x")
            deadline = time.monotonic() + 2
            while not any((root / "scratch").glob(f"parse-*/{OUTPUT_FILE}")):
                self.assertLess(time.monotonic(), deadline, "reader did not start")
                time.sleep(WATCH_SECONDS / 10)
            result = subprocess.run(
                [sys.executable, "-B", "-m", "gideon.parse.health"],
                cwd=ROOT,
                env={"PYTHONPATH": str(ROOT), **_environment(root)},
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout + result.stderr, "")
            with connect(root) as second, second.makefile("rb") as answer:
                send_header(second, "whole", 1)
                self.assertEqual(
                    protocol.decode_answer(answer.read(protocol.ANSWER_SIZE)), "busy"
                )

    def test_entry_binds_group_socket_and_health_detects_stop(self) -> None:
        self._check_entry(["-m", "gideon.parse"])

    def test_entry_serves_text_and_keeps_children_offline_with_or_without_snapshots(self) -> None:
        snapshots = (
            settings.ModelSnapshot("example--layout", "/fictitious/layout", ("config", "a/b")),
            settings.ModelSnapshot("example--tables", "/fictitious/tables", ("weights",)),
        )
        for entries in ((), snapshots):
            with self.subTest(entries=entries):
                self._check_entry(
                    [
                        "-c",
                        "from tests.test_parse_service import serve_test_readers; "
                        "raise SystemExit(serve_test_readers())",
                    ],
                    entries,
                )

    def _check_entry(
        self, command: list[str], entries: tuple[settings.ModelSnapshot, ...] | None = None
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory:
            root = Path(directory)
            values = _environment(root)
            if entries:
                values[settings.MODEL_SNAPSHOTS_ENV] = json.dumps(entries)
            for location in (root / "scratch", root / "spool"):
                location.mkdir()
                (location / "leftover").write_bytes(b"fictitious startup leftover")
            path = Path(values[settings.SOCKET_ENV])
            path.write_bytes(b"fictitious stale socket path")
            with subprocess.Popen(
                [sys.executable, "-B", *command],
                cwd=ROOT,
                env=values,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as server:
                try:
                    deadline = time.monotonic() + 3
                    while True:
                        try:
                            health.check_health(path)
                            break
                        except (FileNotFoundError, ConnectionRefusedError):
                            self.assertIsNone(
                                server.poll(), "parse entry exited before serving"
                            )
                            self.assertLess(
                                time.monotonic(), deadline, "parse entry did not start"
                            )
                            time.sleep(WATCH_SECONDS / 10)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), SOCKET_MODE)
                    self.assertFalse(path.stat().st_mode & stat.S_IRWXO)
                    self.assertTrue(path.stat().st_mode & stat.S_IWGRP)
                    self.assertEqual(list((root / "scratch").iterdir()), [])
                    self.assertEqual(list(path.parent.iterdir()), [path])
                    if entries is not None:
                        self._check_children(root, path, entries)
                finally:
                    if server.poll() is None:
                        server.terminate()
                    try:
                        stdout, stderr = server.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.communicate()
                        raise
                    self.assertEqual(server.returncode, 0, stdout + stderr)
            output = io.StringIO()
            with redirect_stderr(output):
                self.assertEqual(health.main(values), 1)
            self.assertEqual(output.getvalue(), "ConnectionRefusedError\n")

    def _check_children(
        self, root: Path, path: Path, entries: tuple[settings.ModelSnapshot, ...]
    ) -> None:
        text = root / "text"
        parse(path, root, "text", io.BytesIO(b"fictitious\r\ntext"), text)
        self.assertEqual(textwire.read_text(text.read_bytes()), textwire.Reading(
            "fictitious\ntext", textwire.EncodingFacts("utf-8", False, 0),
        ))
        for reader in ("first", "second"):
            destination = root / reader
            parse(path, root, reader, io.BytesIO(b"fictitious"), destination)
            environment = json.loads(destination.read_bytes())
            self.assertEqual(environment.pop("HF_HUB_OFFLINE"), "1")
            if entries:
                value = environment.pop(settings.MODEL_SNAPSHOTS_ENV)
                self.assertEqual(settings.read_model_snapshots(value), entries)
            self.assertEqual(set(environment), {
                "PATH", "PYTHONPATH", "HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE",
            })


class StandardLibraryBoundary(unittest.TestCase):
    THIRD_PARTY = {
        "converter.py": {"docling"},
        "layout.py": {"docling_core"},
        "ocr.py": {"numpy", "rapidocr"},
        "pdf.py": {"docling_parse", "pypdfium2"},
        "properties.py": {"pypdfium2"},
    }

    def test_parse_imports_only_standard_library_and_its_own_modules(self) -> None:
        package = ROOT / "gideon" / "parse"
        sources = sorted(package.rglob("*.py"))
        self.assertLessEqual({package / "members.py", package / "archive.py"}, set(sources))
        external_by_module: dict[str, set[str]] = {}
        for source in sources:
            with self.subTest(source=source.name):
                siblings = {item.stem for item in source.parent.glob("*.py")}
                tree = ast.parse(source.read_text(encoding="utf-8"))
                in_function = {
                    child
                    for function in ast.walk(tree)
                    if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
                    for statement in function.body
                    for child in ast.walk(statement)
                    if isinstance(child, ast.Import | ast.ImportFrom)
                }
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = {alias.name.split(".", 1)[0] for alias in node.names}
                    elif isinstance(node, ast.ImportFrom):
                        if node.level:
                            self.assertEqual(node.level, 1)
                            modules = (
                                {node.module}
                                if node.module
                                else {alias.name for alias in node.names}
                            )
                            self.assertEqual(modules - siblings, set())
                            if source != package / "layout.py":
                                self.assertNotIn("converter", modules)
                            continue
                        assert node.module is not None
                        names = {node.module.split(".", 1)[0]}
                    else:
                        continue
                    external = names - sys.stdlib_module_names
                    if external:
                        self.assertIn(node, in_function, f"top-level import at line {node.lineno}")
                        module = source.relative_to(package).as_posix()
                        external_by_module.setdefault(module, set()).update(external)
        self.assertEqual(external_by_module, self.THIRD_PARTY)


if __name__ == "__main__":
    _serve(
        Path(sys.argv[1]), Limits(**json.loads(sys.argv[2])), **json.loads(sys.argv[3])
    )
