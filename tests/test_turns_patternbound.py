"""The isolated written-pattern matcher and its child process bounds."""

import ast
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from gideon.evaluation.turns import patternbound


class PatternBound(unittest.TestCase):
    def test_matches_in_source_order_with_inline_flags_and_unicode(self) -> None:
        text = 'Fictitious café\nA second line\ud800'
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = patternbound.match(
                ("absent", "(?i)CAFÉ", "(?s)café.*second", "\ud800$", "^A", "second"), text,
            )
        self.assertEqual(result, (False, True, True, True, False, True))
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

    def test_empty_patterns_spawn_nothing(self) -> None:
        child = Mock()
        self.assertEqual(patternbound.match((), "fictitious answer", run=child), ())
        child.assert_not_called()

    def test_exact_child_call_and_program_imports(self) -> None:
        patterns = ("(?i)example", "fictional")
        text = "Example café\ud800"
        child = Mock(return_value=subprocess.CompletedProcess((), 0, b"[true,false]", b""))
        self.assertEqual(patternbound.match(patterns, text, run=child), (True, False))
        child.assert_called_once_with(
            (sys.executable, "-I", "-S", "-B", "-c", patternbound._PROGRAM),
            input=(json.dumps([list(patterns), text], ensure_ascii=True) + "\n").encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, cwd="/",
            timeout=patternbound.WALL_SECONDS, check=False,
        )
        program = ast.parse(patternbound._PROGRAM)
        imports = {alias.name for node in ast.walk(program) if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(imports, {"re", "json", "resource"})
        self.assertFalse(any(isinstance(node, ast.ImportFrom) for node in ast.walk(program)))

    def test_bad_child_results_and_start_failure_are_content_free(self) -> None:
        for child in (
            Mock(return_value=subprocess.CompletedProcess((), 1, b"[true]", b"fictitious private error")),
            Mock(return_value=subprocess.CompletedProcess((), 0, b"fictitious garbage", b"")),
            Mock(return_value=subprocess.CompletedProcess((), 0, b"[]", b"")),
            Mock(return_value=subprocess.CompletedProcess((), 0, b"[1]", b"")),
            Mock(return_value=subprocess.CompletedProcess((), 0, b'{"result":true}', b"")),
            Mock(side_effect=OSError("fictitious private failure")),
            Mock(side_effect=subprocess.TimeoutExpired("fictitious private pattern", 1)),
        ):
            with self.subTest(child=child), redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
                self.assertIsNone(patternbound.match(("example",), "fictitious answer", run=child))
                child.assert_called_once()
                self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

    def catastrophic(self, *, worker: bool) -> None:
        children: list[subprocess.Popen[bytes]] = []
        real_popen = subprocess.Popen

        def start(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            children.append(process)
            return process

        results: list[tuple[bool, ...] | None] = []
        thread: threading.Thread | None = None

        def bounded_run(argv, **kwargs):
            self.assertEqual(kwargs.get("timeout"), patternbound.WALL_SECONDS)
            return subprocess.run(argv, **kwargs)

        def match() -> None:
            results.append(patternbound.match(("(a+)+$",), "a" * 100000 + "!", run=bounded_run))

        try:
            with (
                patch.object(subprocess, "Popen", side_effect=start),
                patch.object(patternbound, "WALL_SECONDS", 0.3 if worker else patternbound.WALL_SECONDS),
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr,
            ):
                started = time.monotonic()
                if worker:
                    thread = threading.Thread(target=match, daemon=True)
                    thread.start()
                    thread.join(timeout=patternbound.WALL_SECONDS + 1)
                    self.assertFalse(thread.is_alive())
                else:
                    match()
                self.assertLess(time.monotonic() - started, patternbound.WALL_SECONDS + 1)
                self.assertEqual(results, [None])
                self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
            child, = children
            self.assertIsNotNone(child.poll())
            with self.assertRaises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)
            if thread is not None and thread.is_alive():
                thread.join(timeout=2)

    def test_catastrophic_match_is_bounded_and_reaped_on_main_thread(self) -> None:
        self.catastrophic(worker=False)

    def test_catastrophic_match_is_bounded_and_reaped_in_worker(self) -> None:
        self.catastrophic(worker=True)
