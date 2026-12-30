"""Contracts for the parse connection and its wire framing."""

import hashlib
import io
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import BinaryIO
from unittest.mock import MagicMock, patch

from test_parse_service import ROOT, TEST_LIMITS, connect, running_server, send_header

from gideon.parse import client, protocol
from gideon.parse.client import ParseFailure, parse
from gideon.parse.limits import REASON_CODES, WATCH_SECONDS


def _caller(root: Path, reader: str, name: str, retry: bool) -> int:
    """Call the public client, recording the first connection for the race test."""

    connected = root / f"{name}.connected"
    original_connect = client._connect_link

    def observe(link: Path, deadline: client._Deadline) -> socket.socket:
        sock = original_connect(link, deadline)
        try:
            if not connected.exists():
                info = link.stat()
                temporary = connected.with_suffix(".tmp")
                temporary.write_text(f"{info.st_dev}:{info.st_ino}", encoding="ascii")
                temporary.replace(connected)
        except BaseException:
            sock.close()
            raise
        return sock

    deadline = time.monotonic() + 4
    with (
        patch.object(client, "_connect_link", side_effect=observe)
        if retry
        else nullcontext()
    ):
        while True:
            try:
                parse(
                    root / "spool" / "parse.sock",
                    root / "private",
                    reader,
                    io.BytesIO(f"fictitious {name} input".encode()),
                    root / "results" / name,
                )
                return 0
            except ParseFailure as error:
                if (
                    not retry
                    or error.reason not in {"busy", "local"}
                    or time.monotonic() >= deadline
                ):
                    print(error.reason, flush=True)
                    return 1


@contextmanager
def _calling(
    root: Path, reader: str, name: str, *, retry: bool = False
) -> Iterator[subprocess.Popen[str]]:
    with subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            str(root),
            reader,
            name,
            "retry" if retry else "once",
        ],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT), "PATH": os.defpath},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as caller:
        try:
            yield caller
        finally:
            if caller.poll() is None:
                caller.kill()
                caller.wait(timeout=3)


def _await(
    predicate: Callable[[], bool], caller: subprocess.Popen[str] | None = None
) -> None:
    deadline = time.monotonic() + 3
    while not predicate():
        if caller is not None and caller.poll() is not None:
            stdout, stderr = caller.communicate()
            raise AssertionError(
                f"caller exited early ({caller.returncode}): {stdout}{stderr}"
            )
        if time.monotonic() >= deadline:
            raise AssertionError(
                "timed out waiting for the fictitious caller or reader"
            )
        time.sleep(0.01)


class SocketLink(unittest.TestCase):
    def test_link_reaches_only_the_original_listener_until_it_closes(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as original,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as impostor,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller,
        ):
            root = Path(directory)
            spool = root / "spool"
            private = root / "private"
            spool.mkdir()
            private.mkdir()
            path = spool / "parse.sock"
            link = private / "parse.sock"
            original.bind(str(path))
            original.listen()
            original.settimeout(2.0)
            os.link(path, link, follow_symlinks=False)

            path.unlink()
            impostor.bind(str(path))
            impostor.listen()
            impostor.setblocking(False)

            payload = b"one fictitious file"
            caller.settimeout(2.0)
            caller.connect(str(link))
            caller.sendall(payload)
            caller.shutdown(socket.SHUT_WR)
            peer, _ = original.accept()
            with peer, peer.makefile("rb") as stream:
                peer.settimeout(2.0)
                self.assertEqual(stream.read(), payload)
            with self.assertRaises(BlockingIOError):
                impostor.accept()

            original.close()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as later:
                later.settimeout(2.0)
                with self.assertRaises(ConnectionRefusedError):
                    later.connect(str(link))
            with self.assertRaises(BlockingIOError):
                impostor.accept()


class WireFraming(unittest.TestCase):
    def test_request_headers_round_trip(self) -> None:
        headers = (
            protocol.Header(protocol.Operation.PARSE, "fictitious-reader_2", 123),
            protocol.Header(
                protocol.Operation.PARSE, "a" * protocol.READER_KEY_BYTES, 0
            ),
            protocol.Header(protocol.Operation.PING, "", 0),
        )
        for header in headers:
            with self.subTest(header=header):
                wire = protocol.encode_header(header)
                self.assertEqual(len(wire), protocol.HEADER_SIZE)
                self.assertEqual(protocol.decode_header(wire), header)

    def test_invalid_requests_are_refused(self) -> None:
        for reader in (
            "",
            "../reader",
            "bad\0key",
            "has spaces",
            "é",
            "a" * (protocol.READER_KEY_BYTES + 1),
        ):
            with self.subTest(reader=reader), self.assertRaises(ValueError):
                protocol.encode_header(
                    protocol.Header(protocol.Operation.PARSE, reader, 0)
                )
        for header in (
            protocol.Header(protocol.Operation.PING, "fictional", 0),
            protocol.Header(protocol.Operation.PING, "", 1),
            protocol.Header(protocol.Operation.PARSE, "fictional", -1),
            protocol.Header(protocol.Operation.PARSE, "fictional", 1 << 64),
        ):
            with self.subTest(header=header), self.assertRaises(ValueError):
                protocol.encode_header(header)

        wire = protocol.encode_header(
            protocol.Header(protocol.Operation.PARSE, "fictional", 0)
        )
        for invalid in (
            wire[:-1],
            wire + b"x",
            b"X" + wire[1:],
            wire[:4] + bytes([protocol.VERSION - 1]) + wire[5:],
            wire[:4] + bytes([protocol.VERSION ^ 0xFF]) + wire[5:],
            wire[:5] + b"\xff" + wire[6:],
            wire[:6] + b"/" + wire[7:],
            wire[:6] + b"\xff" + wire[7:],
            wire[:5] + bytes([protocol.Operation.PING]) + wire[6:],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                protocol.decode_header(invalid)

    def test_go_and_refusals_round_trip(self) -> None:
        for reason in (None, *REASON_CODES):
            with self.subTest(reason=reason):
                answer = protocol.encode_answer(reason)
                self.assertEqual(len(answer), protocol.ANSWER_SIZE)
                self.assertEqual(protocol.decode_answer(answer), reason)
        with self.assertRaises(ValueError):
            protocol.encode_answer("fictitious-reason")
        unknown = next(
            code for code in range(1, 256) if code not in REASON_CODES.values()
        )
        for answer in (b"", b"\0\0", bytes([unknown])):
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                protocol.decode_answer(answer)

    def test_response_prefix_round_trip(self) -> None:
        usage = protocol.Usage(17, 23, 31, 43, 59, 2, 5)
        for reason in (None, *REASON_CODES):
            with self.subTest(reason=reason):
                payload = b"fictitious output" if reason is None else b""
                response = protocol.Response(reason, usage, len(payload))
                prefix = protocol.encode_response(response)
                self.assertEqual(len(prefix), protocol.RESPONSE_SIZE)
                digest = hashlib.sha256(payload).digest()
                wire = prefix + payload + digest
                header = protocol.decode_response(wire[: protocol.RESPONSE_SIZE])
                self.assertEqual(header, response)
                end = protocol.RESPONSE_SIZE + header.output_length
                self.assertEqual(wire[protocol.RESPONSE_SIZE : end], payload)
                self.assertEqual(wire[end:], digest)
                self.assertEqual(len(wire[end:]), protocol.DIGEST_SIZE)
        empty = protocol.Response(None, protocol.Usage(), 0)
        self.assertEqual(
            protocol.decode_response(protocol.encode_response(empty)), empty
        )

    def test_invalid_responses_are_refused(self) -> None:
        usage = protocol.Usage()
        for response in (
            protocol.Response("fictitious-reason", usage, 0),
            protocol.Response("reader", usage, 1),
            protocol.Response(None, usage, -1),
            protocol.Response(None, usage, 1 << 64),
            protocol.Response(None, protocol.Usage(cpu_ms=-1), 0),
        ):
            with self.subTest(response=response), self.assertRaises(ValueError):
                protocol.encode_response(response)
        success = protocol.encode_response(protocol.Response(None, usage, 1))
        failure = protocol.encode_response(protocol.Response("reader", usage, 0))
        for invalid in (
            success[:-1],
            success + b"x",
            b"\xff" + success[1:],
            failure[:1] + success[1:],
            success[:1] + failure[1:],
            failure[:2] + success[2:],
            failure[:1] + b"\xff" + failure[2:],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                protocol.decode_response(invalid)


class ClientDeadline(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.private = self.root / "private"
        self.private.mkdir()
        self.results = self.root / "results"
        self.results.mkdir()
        self.path = self.root / "parse.sock"
        self.destination = self.results / "output"
        self.payload = b"fictitious input"
        self.output = b"fictitious output" * 100
        self.usage = protocol.Usage(wall_ms=17, written_bytes=len(self.output))
        self.frame = protocol.encode_response(protocol.Response(None, self.usage, len(self.output)))
        self.digest = hashlib.sha256(self.output).digest()

    def test_passed_deadline_at_entry_never_touches_the_lock_or_source(self) -> None:
        source = MagicMock(spec=io.BytesIO)
        with self.assertRaises(ParseFailure) as failure:
            parse(self.path, self.private, "whole", source, self.destination,
                  deadline=10.0, clock=lambda: 10.0)
        self.assertEqual(failure.exception.reason, "cancelled")
        self.assertFalse(failure.exception.admitted)
        self.assertIsNone(failure.exception.usage)
        self.assertEqual(source.mock_calls, [])
        self.assertEqual(list(self.private.iterdir()), [])
        self.assertEqual(list(self.results.iterdir()), [])

    def _failure(
        self, exchange: Callable[[socket.socket, BinaryIO, Event], None],
        *, admitted: bool, usage: protocol.Usage | None = None, reason: str = "cancelled",
        budget: float = 0.15, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        done = Event()

        def respond(listening: socket.socket) -> None:
            peer, _ = listening.accept()
            with peer, peer.makefile("rb") as stream:
                peer.settimeout(0.7)
                self.assertEqual(
                    protocol.decode_header(stream.read(protocol.HEADER_SIZE)),
                    protocol.Header(protocol.Operation.PARSE, "whole", len(self.payload)),
                )
                exchange(peer, stream, done)

        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listening,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            listening.bind(str(self.path))
            listening.listen()
            listening.settimeout(0.7)
            peer = executor.submit(respond, listening)
            try:
                with self.assertRaises(ParseFailure) as failure:
                    parse(self.path, self.private, "whole", io.BytesIO(self.payload),
                          self.destination, deadline=clock() + budget, clock=clock)
            finally:
                done.set()
            peer.result(timeout=0.8)
        self.assertEqual(failure.exception.reason, reason)
        self.assertEqual(failure.exception.admitted, admitted)
        self.assertEqual(failure.exception.usage, usage)
        self.assertEqual(list(self.results.iterdir()), [])

    def test_deadline_limits_connect_and_header_send(self) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listening:
            listening.bind(str(self.path))
            for operation in ("connect", "sendall"):
                with self.subTest(operation=operation):
                    sock = MagicMock(spec=socket.socket)
                    sock.__enter__.return_value = sock
                    getattr(sock, operation).side_effect = TimeoutError
                    with (
                        patch.object(client.socket, "socket", return_value=sock),
                        self.assertRaises(ParseFailure) as failure,
                    ):
                        parse(self.path, self.private, "whole", io.BytesIO(self.payload),
                              self.destination, deadline=0.05, clock=lambda: 0.0)
                    self.assertEqual(failure.exception.reason, "cancelled")
                    self.assertFalse(failure.exception.admitted)
                    self.assertIsNone(failure.exception.usage)
                    self.assertEqual(sock.settimeout.call_args.args, (0.05,))
                    self.assertEqual(list(self.results.iterdir()), [])

    def test_header_wait_uses_the_deadline_even_if_the_clock_is_early(self) -> None:
        def no_answer(peer: socket.socket, stream: BinaryIO, done: Event) -> None:
            self.assertEqual(stream.read(), b"")

        # A timeout using the remaining time must cancel even if the clock
        # still reads before the deadline when the kernel returns.
        self._failure(no_answer, admitted=False, clock=lambda: 0.0, budget=0.05)

    def test_stall_with_time_left_is_local(self) -> None:
        def no_answer(peer: socket.socket, stream: BinaryIO, done: Event) -> None:
            self.assertEqual(stream.read(), b"")

        with patch.object(client, "STALL_SECONDS", 0.04):
            self._failure(no_answer, admitted=False, reason="local", budget=0.5)

    def test_input_send_cancels_when_peer_stops_reading(self) -> None:
        self.payload = b"fictitious input" * (512 * 1024)

        def stop_reading(peer: socket.socket, stream: BinaryIO, done: Event) -> None:
            peer.sendall(protocol.encode_answer(None))
            self.assertTrue(done.wait(0.65), "input send outlasted its deadline")
            self.assertLess(len(stream.read()), len(self.payload))

        self._failure(stop_reading, admitted=True)

    def test_silence_after_input_is_cancelled(self) -> None:
        def no_response(peer: socket.socket, stream: BinaryIO, done: Event) -> None:
            peer.sendall(protocol.encode_answer(None))
            self.assertEqual(stream.read(len(self.payload)), self.payload)
            self.assertEqual(stream.read(), b"")

        self._failure(no_response, admitted=True)

    def test_trickled_response_cannot_extend_the_deadline(self) -> None:
        for prefix, data, usage in (
            (b"", self.frame[:25], None),
            (self.frame, self.output[:25], self.usage),
        ):
            with self.subTest(usage=usage):
                def trickle(
                    peer: socket.socket, stream: BinaryIO, done: Event,
                    prefix: bytes = prefix, data: bytes = data,
                ) -> None:
                    peer.sendall(protocol.encode_answer(None))
                    self.assertEqual(stream.read(len(self.payload)), self.payload)
                    if prefix:
                        peer.sendall(prefix)
                    for byte in data:
                        try:
                            peer.sendall(bytes([byte]))
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        if done.wait(0.02):
                            return
                    self.fail("response trickle outlasted the deadline")

                self._failure(trickle, admitted=True, usage=usage)
                self.path.unlink()

    def test_output_digest_and_end_waits_are_cancelled_with_figures(self) -> None:
        for reply in (
            self.frame + self.output[:1],
            self.frame + self.output + self.digest[:1],
            self.frame + self.output + self.digest,
        ):
            with self.subTest(length=len(reply)):
                def incomplete(
                    peer: socket.socket, stream: BinaryIO, done: Event, reply: bytes = reply,
                ) -> None:
                    peer.sendall(protocol.encode_answer(None))
                    self.assertEqual(stream.read(len(self.payload)), self.payload)
                    peer.sendall(reply)
                    self.assertEqual(stream.read(), b"")

                self._failure(incomplete, admitted=True, usage=self.usage)
                self.path.unlink()

    def test_deadline_after_whole_output_before_rename_prevents_publication(self) -> None:
        now = 0.0
        budget = 0.1
        named_file = tempfile.NamedTemporaryFile

        @contextmanager
        def close_at_deadline(
            *, mode: str, dir: Path, prefix: str, delete: bool,
        ) -> Iterator[object]:
            nonlocal now
            with named_file(mode=mode, dir=dir, prefix=prefix, delete=delete) as file:
                yield file
            now = budget

        def whole(peer: socket.socket, stream: BinaryIO, done: Event) -> None:
            peer.sendall(protocol.encode_answer(None))
            self.assertEqual(stream.read(len(self.payload)), self.payload)
            peer.sendall(self.frame + self.output + self.digest)

        with patch.object(client.tempfile, "NamedTemporaryFile", side_effect=close_at_deadline):
            self._failure(whole, admitted=True, usage=self.usage, budget=budget, clock=lambda: now)

    def test_cancelled_deadline_closes_real_server_connection_and_releases_slot(self) -> None:
        logs: list[str] = []
        with running_server(replace(TEST_LIMITS, wall_seconds=2), logs=logs) as root:
            with self.assertRaises(ParseFailure) as failure:
                parse(root / "spool" / "parse.sock", root / "private", "sleep",
                      io.BytesIO(self.payload), self.destination, deadline=time.monotonic() + 0.3)
            self.assertEqual(failure.exception.reason, "cancelled")
            self.assertTrue(failure.exception.admitted)
            self.assertIsNone(failure.exception.usage)
            limit = time.monotonic() + 0.6
            while list((root / "scratch").iterdir()):
                self.assertLess(time.monotonic(), limit, "cancelled parse left scratch")
                time.sleep(0.01)
        self.assertIn("reader=sleep reason=cancelled", "\n".join(logs))
        self.assertEqual(list(self.results.iterdir()), [])


class ParseClient(unittest.TestCase):
    def test_short_output_and_altered_digest_leave_no_staging_file(self) -> None:
        payload = b"fictitious reader input"
        output = b"x" * io.DEFAULT_BUFFER_SIZE + b"fictitious output tail"
        usage = protocol.Usage(wall_ms=12, written_bytes=len(output))
        prefix = protocol.encode_response(protocol.Response(None, usage, len(output)))
        digest = hashlib.sha256(output).digest()
        altered_digest = bytes([digest[0] ^ 1]) + digest[1:]

        def respond(listening: socket.socket, reply: bytes) -> None:
            peer, _ = listening.accept()
            with peer, peer.makefile("rb") as stream:
                peer.settimeout(2)
                self.assertEqual(
                    protocol.decode_header(stream.read(protocol.HEADER_SIZE)),
                    protocol.Header(protocol.Operation.PARSE, "whole", len(payload)),
                )
                peer.sendall(protocol.encode_answer(None))
                self.assertEqual(stream.read(len(payload)), payload)
                peer.sendall(reply)

        for name, reply in (
            ("short output", prefix + output[:-1]),
            ("altered digest", prefix + output + altered_digest),
        ):
            with (
                self.subTest(name=name),
                tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory,
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listening,
                ThreadPoolExecutor(max_workers=1) as executor,
            ):
                root = Path(directory)
                private = root / "private"
                private.mkdir()
                results = root / "results"
                results.mkdir()
                destination = results / "output"
                path = root / "parse.sock"
                listening.bind(str(path))
                listening.listen()
                listening.settimeout(2)
                peer = executor.submit(respond, listening, reply)
                with (
                    io.BytesIO(payload) as source,
                    self.assertRaises(ParseFailure) as failure,
                ):
                    parse(path, private, "whole", source, destination)
                peer.result(timeout=3)
                self.assertEqual(failure.exception.reason, "local")
                self.assertEqual(failure.exception.usage, usage)
                self.assertTrue(failure.exception.admitted)
                self.assertFalse(destination.exists())
                self.assertEqual(list(results.iterdir()), [])

    def test_failure_frame_survives_a_reset_from_unread_input(self) -> None:
        # The peer ends the parse after a few bytes and closes with the rest
        # of the input unread, which the kernel reports to the caller as a
        # reset once the whole failure frame has been read.
        payload = b"fictitious unread input " * (4 * 1024 * 1024 // 24)
        usage = protocol.Usage(wall_ms=7, peak_scratch_bytes=4096)
        frame = protocol.encode_response(protocol.Response("scratch", usage, 0))

        def respond(listening: socket.socket) -> None:
            peer, _ = listening.accept()
            with peer:
                peer.settimeout(2)
                header = b""
                while len(header) < protocol.HEADER_SIZE:
                    header += peer.recv(protocol.HEADER_SIZE - len(header))
                peer.sendall(protocol.encode_answer(None))
                peer.recv(4096)
                peer.sendall(frame + hashlib.sha256().digest())

        with (
            tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listening,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            root = Path(directory)
            private = root / "private"
            private.mkdir()
            destination = root / "output"
            path = root / "parse.sock"
            listening.bind(str(path))
            listening.listen()
            listening.settimeout(2)
            peer = executor.submit(respond, listening)
            with (
                io.BytesIO(payload) as source,
                self.assertRaises(ParseFailure) as failure,
            ):
                parse(path, private, "whole", source, destination)
            peer.result(timeout=3)
            self.assertEqual(failure.exception.reason, "scratch")
            self.assertEqual(failure.exception.usage, usage)
            self.assertTrue(failure.exception.admitted)
            self.assertFalse(destination.exists())

    def test_whole_output_published(self) -> None:
        with running_server() as root:
            payload = b"fictitious whole file" * 1000
            destination = root / "results" / "output"
            with io.BytesIO(payload) as source:
                usage = parse(
                    root / "spool" / "parse.sock",
                    root / "private",
                    "whole",
                    source,
                    destination,
                )
            self.assertEqual(destination.read_bytes(), payload)
            self.assertGreater(usage.wall_ms, 0)
            self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_wall_failure_leaves_no_output(self) -> None:
        with running_server() as root:
            destination = root / "results" / "output"
            with (
                io.BytesIO(b"fictitious input") as source,
                self.assertRaises(ParseFailure) as failure,
            ):
                parse(
                    root / "spool" / "parse.sock",
                    root / "private",
                    "sleep",
                    source,
                    destination,
                )
            self.assertEqual(failure.exception.reason, "wall")
            usage = failure.exception.usage
            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertGreater(usage.wall_ms, 0)
            self.assertTrue(failure.exception.admitted)
            self.assertEqual(list(destination.parent.iterdir()), [])

    def test_scratch_bound_during_upload_reaches_caller(self) -> None:
        class SlowInput(io.BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                # Leave time for a watchdog tick between chunks of the upload.
                if self.tell():
                    time.sleep(2 * WATCH_SECONDS)
                if size is not None and size >= 0:
                    size = min(size, 32 * 1024)
                return super().read(size)

        payload = b"x" * (3 * 1024**2)
        limits = replace(
            TEST_LIMITS,
            wall_seconds=4,
            scratch_bytes=8 * 1024,
            written_bytes=len(payload) * 2,
        )
        with running_server(limits) as root, SlowInput(payload) as source:
            destination = root / "results" / "output"
            with self.assertRaises(ParseFailure) as failure:
                parse(
                    root / "spool" / "parse.sock",
                    root / "private",
                    "whole",
                    source,
                    destination,
                )
            self.assertEqual(failure.exception.reason, "scratch")
            usage = failure.exception.usage
            self.assertIsNotNone(usage)
            assert usage is not None
            self.assertGreater(usage.peak_scratch_bytes, limits.scratch_bytes)
            self.assertEqual(usage.peak_processes, 0)
            self.assertGreater(source.tell(), 0)
            self.assertLess(source.tell(), len(payload))
            self.assertFalse(destination.exists())
            self.assertEqual(list(destination.parent.iterdir()), [])
            self.assertEqual(list((root / "scratch").iterdir()), [])

    def test_busy_refusal_leaves_input_unread(self) -> None:
        with (
            running_server() as root,
            connect(root) as first,
            first.makefile("rb") as answer,
        ):
            send_header(first, "sleep", 1)
            self.assertIsNone(protocol.decode_answer(answer.read(protocol.ANSWER_SIZE)))
            first.sendall(b"x")
            destination = root / "results" / "output"
            with io.BytesIO(b"fictitious second input") as source:
                with self.assertRaises(ParseFailure) as failure:
                    parse(
                        root / "spool" / "parse.sock",
                        root / "second",
                        "whole",
                        source,
                        destination,
                    )
                self.assertEqual(source.tell(), 0)
            self.assertEqual(failure.exception.reason, "busy")
            self.assertFalse(failure.exception.admitted)
            self.assertIsNone(failure.exception.usage)
            self.assertEqual(list(destination.parent.iterdir()), [])

    def test_two_callers_with_same_lock_second_is_busy(self) -> None:
        with (
            running_server(replace(TEST_LIMITS, wall_seconds=3)) as root,
            _calling(root, "sleep", "first") as first,
        ):
            _await(lambda: any((root / "scratch").glob("parse-*/output")), first)
            destination = root / "results" / "second"
            with io.BytesIO(b"fictitious second input") as source:
                with self.assertRaises(ParseFailure) as failure:
                    parse(
                        root / "spool" / "parse.sock",
                        root / "private",
                        "whole",
                        source,
                        destination,
                    )
                self.assertEqual(source.tell(), 0)
            self.assertEqual(failure.exception.reason, "busy")
            self.assertFalse(failure.exception.admitted)
            self.assertIsNone(failure.exception.usage)
            self.assertFalse(destination.exists())
            first.kill()
            self.assertEqual(first.wait(timeout=3), -signal.SIGKILL)

    def test_killed_caller_cannot_expose_next_caller_to_impostor(self) -> None:
        with (
            running_server(replace(TEST_LIMITS, wall_seconds=4)) as root,
            _calling(root, "hold_impostor", "first") as first,
        ):
            _await(lambda: (root / "impostor.ready").exists(), first)
            path = root / "spool" / "parse.sock"
            link = next((root / "private").glob("*.sock"))
            original = link.stat()
            self.assertFalse(os.path.samestat(original, path.stat()))
            server_pid = int((root / "server.pid").read_text(encoding="ascii"))
            descriptor = os.pidfd_open(server_pid)
            second_connected = root / "second.connected"
            try:
                # Hold the real server just before it can notice the first
                # connection's death. The impostor remains live in the gap.
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                paused = True
                try:
                    _await(
                        lambda: (
                            Path(f"/proc/{server_pid}/stat")
                            .read_text()
                            .rpartition(")")[2]
                            .split()[0]
                            == "T"
                        )
                    )
                    first.kill()
                    self.assertEqual(first.wait(timeout=3), -signal.SIGKILL)
                    with _calling(root, "whole", "second", retry=True) as second:
                        try:
                            _await(second_connected.exists, second)
                            self.assertEqual(
                                second_connected.read_text(encoding="ascii"),
                                f"{original.st_dev}:{original.st_ino}",
                            )
                            self.assertFalse((root / "impostor.received").exists())
                        finally:
                            signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                            paused = False
                        stdout, stderr = second.communicate(timeout=6)
                        self.assertEqual(second.returncode, 0, stdout + stderr)
                finally:
                    if paused:
                        signal.pidfd_send_signal(descriptor, signal.SIGCONT)
            finally:
                os.close(descriptor)
            self.assertEqual(
                (root / "results" / "second").read_bytes(), b"fictitious second input"
            )
            self.assertFalse((root / "results" / "first").exists())
            self.assertFalse((root / "impostor.received").exists())
            self.assertTrue(os.path.samefile(link, path))
            self.assertFalse(os.path.samestat(original, path.stat()))

    def test_restart_relinks_dead_socket_once(self) -> None:
        with tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory:
            root = Path(directory)
            path = root / "spool" / "parse.sock"
            private = root / "private"
            with running_server(root=root):
                first = root / "results" / "first"
                parse(
                    path, private, "whole", io.BytesIO(b"fictitious first input"), first
                )
                self.assertEqual(first.read_bytes(), b"fictitious first input")
                link = next(private.glob("*.sock"))
                original = link.stat()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead:
                dead.settimeout(2)
                with self.assertRaises(ConnectionRefusedError):
                    dead.connect(str(link))
            with running_server(root=root):
                second = root / "results" / "second"
                with patch("gideon.parse.client.os.link", wraps=os.link) as make_link:
                    parse(
                        path,
                        private,
                        "whole",
                        io.BytesIO(b"fictitious second input"),
                        second,
                    )
                make_link.assert_called_once_with(path, link, follow_symlinks=False)
                self.assertEqual(second.read_bytes(), b"fictitious second input")
                self.assertTrue(os.path.samefile(path, link))
                self.assertFalse(os.path.samestat(original, link.stat()))

    def test_non_socket_path_is_local_without_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            private = root / "private"
            private.mkdir()
            path = root / "not-a-socket"
            path.write_bytes(b"fictitious non-socket")
            destination = root / "output"
            with (
                patch("gideon.parse.client.os.link", wraps=os.link) as make_link,
                self.assertRaises(ParseFailure) as failure,
            ):
                parse(
                    path, private, "whole", io.BytesIO(b"fictitious input"), destination
                )
            self.assertEqual(failure.exception.reason, "local")
            self.assertFalse(failure.exception.admitted)
            self.assertIsNone(failure.exception.usage)
            self.assertEqual(make_link.call_count, 1)
            self.assertFalse(list(private.glob("*.sock")))
            self.assertFalse(destination.exists())
            self.assertEqual(path.read_bytes(), b"fictitious non-socket")

    def test_previous_version_is_invalid_before_the_client_reads_input(self) -> None:
        source = MagicMock(wraps=io.BytesIO(b"fictitious input"))
        with running_server() as root, patch.object(protocol, "VERSION", protocol.VERSION - 1):
            destination = root / "results" / "output"
            with self.assertRaises(ParseFailure) as failure:
                parse(root / "spool" / "parse.sock", root / "private", "whole", source, destination)
            self.assertFalse(destination.exists())
        self.assertEqual(failure.exception.reason, "invalid")
        self.assertFalse(failure.exception.admitted)
        self.assertIsNone(failure.exception.usage)
        source.read.assert_not_called()

    def test_header_refusal_and_measured_failure_of_same_reason(self) -> None:
        with running_server() as root:
            destination = root / "results" / "output"
            for payload, admitted in (
                (b"x" * (TEST_LIMITS.written_bytes + 1), False),
                (b"fictitious input", True),
            ):
                with (
                    self.subTest(admitted=admitted),
                    self.assertRaises(ParseFailure) as failure,
                ):
                    parse(
                        root / "spool" / "parse.sock", root / "private",
                        "expanded_written", io.BytesIO(payload), destination,
                    )
                self.assertEqual(failure.exception.reason, "written")
                self.assertEqual(failure.exception.admitted, admitted)
                if admitted:
                    usage = failure.exception.usage
                    self.assertIsNotNone(usage)
                    assert usage is not None
                    self.assertGreater(usage.wall_ms, 0)
                else:
                    self.assertIsNone(failure.exception.usage)
                self.assertFalse(destination.exists())

    def test_failed_connect_is_not_admitted_and_has_no_figures(self) -> None:
        with (
            tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as closed,
        ):
            root = Path(directory)
            path = root / "parse.sock"
            private = root / "private"
            private.mkdir()
            closed.bind(str(path))
            closed.close()
            destination = root / "output"
            with self.assertRaises(ParseFailure) as failure:
                parse(path, private, "whole", io.BytesIO(b"fictitious input"), destination)
            self.assertEqual(failure.exception.reason, "local")
            self.assertFalse(failure.exception.admitted)
            self.assertIsNone(failure.exception.usage)
            self.assertFalse(destination.exists())

    def test_lost_connection_after_go_is_admitted_without_figures(self) -> None:
        payload = b"fictitious input"

        def respond(listening: socket.socket) -> None:
            peer, _ = listening.accept()
            with peer, peer.makefile("rb") as stream:
                peer.settimeout(2)
                self.assertEqual(
                    protocol.decode_header(stream.read(protocol.HEADER_SIZE)),
                    protocol.Header(protocol.Operation.PARSE, "whole", len(payload)),
                )
                peer.sendall(protocol.encode_answer(None))
                self.assertEqual(stream.read(len(payload)), payload)

        with (
            tempfile.TemporaryDirectory(prefix="parse-", dir="/tmp") as directory,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listening,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            root = Path(directory)
            private = root / "private"
            private.mkdir()
            path = root / "parse.sock"
            destination = root / "output"
            listening.bind(str(path))
            listening.listen()
            listening.settimeout(2)
            peer = executor.submit(respond, listening)
            with self.assertRaises(ParseFailure) as failure:
                parse(path, private, "whole", io.BytesIO(payload), destination)
            peer.result(timeout=3)
            self.assertEqual(failure.exception.reason, "local")
            self.assertTrue(failure.exception.admitted)
            self.assertIsNone(failure.exception.usage)
            self.assertFalse(destination.exists())

    def test_next_caller_uses_same_link_after_socket_mode_restored(self) -> None:
        with running_server() as root:
            path = root / "spool" / "parse.sock"
            private = root / "private"
            original = path.stat()
            first = root / "results" / "first"
            parse(
                path,
                private,
                "remove_socket_mode",
                io.BytesIO(b"fictitious first input"),
                first,
            )
            self.assertEqual(first.read_bytes(), b"fictitious first input")
            link = next(private.glob("*.sock"))
            self.assertTrue(os.path.samestat(original, link.stat()))
            self.assertEqual(
                stat.S_IMODE(link.stat().st_mode), stat.S_IMODE(original.st_mode)
            )
            second = root / "results" / "second"
            with patch("gideon.parse.client.os.link", wraps=os.link) as make_link:
                parse(
                    path,
                    private,
                    "whole",
                    io.BytesIO(b"fictitious second input"),
                    second,
                )
            make_link.assert_not_called()
            self.assertEqual(second.read_bytes(), b"fictitious second input")
            self.assertTrue(os.path.samefile(path, link))
            self.assertTrue(os.path.samestat(original, link.stat()))


if __name__ == "__main__":
    raise SystemExit(
        _caller(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4] == "retry")
    )
