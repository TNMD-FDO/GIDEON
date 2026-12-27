"""Check the configuration readers, bounded reply grammar, and run memo."""

import hashlib
import json
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import get_args
from unittest.mock import Mock, patch

from gideon.evaluation import treeconfig
from gideon.host import stack
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.report import Problem
from gideon.host.sysio import BoundedOutputHost, RealHost
from gideon.turn.config import OverrideRefusal, effective_config
from gideon.turn.research import SAMPLING_IDS, effective_research_config, turn_hash

HASH = hashlib.sha256(b"fictitious tree configuration").hexdigest()
DIR = Path("/example/sibling")


class Readers(unittest.TestCase):
    def setUp(self) -> None:
        self.host = Mock(spec=BoundedOutputHost)
        self.reader = treeconfig.SiblingReader(self.host, DIR)
        self.request = treeconfig.Request({"fictitious-tree-key": "on"}, True, 2, SAMPLING_IDS[0])
        self.argv = stack.exec_argv(DIR, API_SERVICE_NAME, "python3", "-m", "gideon.turn.configread")

    def reply(self, data: bytes, *, code: int = 0) -> None:
        self.host.run_bounded.return_value = subprocess.CompletedProcess(self.argv, code, data, b"fictitious diagnostic")

    def test_in_process_answers_as_the_turn_does(self) -> None:
        for reranker in (False, True):
            for overrides in (None, {"query_plan": "on"}, {"fictitious-tree-key": "on"}, {"query_plan": "fictitious"}):
                request = treeconfig.Request(overrides, reranker, 2, SAMPLING_IDS[0])
                with self.subTest(request=request):
                    effective = effective_config(overrides, reranker=reranker)
                    expected = effective.state if isinstance(effective, OverrideRefusal) else treeconfig.Answer(
                        turn_hash(effective, effective_research_config(request.thinking_budget, sampling=request.sampling)),
                        effective["query_plan"],
                    )
                    self.assertEqual(treeconfig.InProcessReader().read(request), expected)

    def test_in_process_hashes_the_named_instruction_with_the_other_research_settings(self) -> None:
        candidate = "legal-instruction-fictitious@1"
        request = treeconfig.Request(None, True, 2, SAMPLING_IDS[-1], instruction=candidate)
        retrieval = effective_config(request.overrides, reranker=request.reranker)
        assert not isinstance(retrieval, OverrideRefusal)
        research = effective_research_config(2, sampling=request.sampling, instruction=candidate)
        self.assertEqual(treeconfig.IN_PROCESS.read(request), treeconfig.Answer(
            turn_hash(retrieval, research), retrieval["query_plan"],
        ))

    def test_wire_preserves_the_four_key_bytes_and_appends_only_a_named_instruction(self) -> None:
        self.reply(f"{HASH} on\n".encode())
        request = treeconfig.Request(None, False)
        original = b'{"overrides":null,"reranker":false,"thinking_budget":null,"sampling":null}'
        self.assertEqual(self.reader.read(request), treeconfig.Answer(HASH, "on"))
        self.assertEqual(self.host.run_bounded.call_args.kwargs["input"], original)
        candidate = "legal-instruction-fictitious@1"
        self.assertEqual(self.reader.read(replace(request, instruction=candidate)), treeconfig.Answer(HASH, "on"))
        self.assertEqual(self.host.run_bounded.call_count, 2)
        self.assertEqual(json.loads(self.host.run_bounded.call_args.kwargs["input"]), {
            **json.loads(original), "instruction": candidate,
        })

    def test_older_tree_refusing_a_named_instruction_reports_the_read_problem_and_fix(self) -> None:
        self.reply(b"", code=2)
        result = self.reader.read(replace(self.request, instruction="legal-instruction-fictitious@1"))
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn("exited 2", result.problem)
        self.assertIn("onto main", result.fix)
        self.assertIn("converge", result.fix.lower())
        self.host.run_bounded.assert_called_once()

    def test_wire_answers_and_exact_child_request(self) -> None:
        self.assertEqual(set(get_args(treeconfig.RefusalState.__value__)),
                         set(get_args(OverrideRefusal.__annotations__["state"])))
        for reply, expected in (
            (f"{HASH} on\n".encode(), treeconfig.Answer(HASH, "on")),
            (f"{HASH} off\n".encode(), treeconfig.Answer(HASH, "off")),
            (b"refused override_not_allowed\n", "override_not_allowed"),
            (b"refused override_invalid\n", "override_invalid"),
        ):
            with self.subTest(reply=reply):
                self.reply(reply)
                reader = treeconfig.SiblingReader(self.host, DIR)
                self.assertEqual(reader.read(self.request), expected)
                args, kwargs = self.host.run_bounded.call_args
                self.assertEqual(args, (self.argv,))
                self.assertEqual(kwargs["limit"], treeconfig.MAX_REPLY_BYTES)
                self.assertEqual(kwargs["timeout"], treeconfig.TIMEOUT_SECONDS)
                self.assertEqual(json.loads(kwargs["input"]), {
                    "overrides": self.request.overrides, "reranker": self.request.reranker,
                    "thinking_budget": self.request.thinking_budget, "sampling": self.request.sampling,
                })

    def test_every_invalid_reply_refuses_without_echoing_it(self) -> None:
        for data in (
            b"", b"x" * (treeconfig.MAX_REPLY_BYTES + 1), b"fictitious not hex on\n",
            f"{HASH} on\n{HASH} off\n".encode(), f"{HASH} on third\n".encode(),
            f"{HASH} on".encode(), f"{HASH} on\r\n".encode(), f"{HASH}  on\n".encode(),
            f"{HASH} fictitious\n".encode(), b"refused fictitious_state\n", b"\xff",
        ):
            with self.subTest(data=data):
                self.reply(data)
                result = treeconfig.SiblingReader(self.host, DIR).read(self.request)
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn("converge", result.fix.lower())
                self.assertIn("onto main", result.fix)
                self.assertNotIn("fictitious", result.problem + result.fix)
                self.assertNotIn("diagnostic", result.problem + result.fix)

    def test_nonzero_exit_and_timeout_refuse_even_with_a_valid_reply(self) -> None:
        self.reply(f"{HASH} on\n".encode(), code=73)
        problem = self.reader.read(self.request)
        assert isinstance(problem, Problem)
        self.assertIn("73", problem.problem)
        for error in (subprocess.TimeoutExpired(self.argv, 1), OSError("fictitious diagnostic")):
            self.host.run_bounded.side_effect = error
            result = treeconfig.SiblingReader(self.host, DIR).read(self.request)
            self.assertIsInstance(result, Problem)
            assert isinstance(result, Problem)
            self.assertEqual(result.fix, problem.fix)
            self.assertNotIn("diagnostic", result.problem)

    def test_memo_is_by_the_request_and_is_owned_by_the_reader(self) -> None:
        self.reply(f"{HASH} on\n".encode())
        for request in (
            self.request, treeconfig.Request(self.request.overrides, False, 2, SAMPLING_IDS[0]),
            treeconfig.Request(self.request.overrides, True, None, SAMPLING_IDS[0]),
            treeconfig.Request(self.request.overrides, True, 2, None),
            treeconfig.Request(MappingProxyType({"another-fictional-key": "on"}), True, 2, SAMPLING_IDS[0]),
        ):
            with self.subTest(request=request):
                self.assertEqual(self.reader.read(request), treeconfig.Answer(HASH, "on"))
                self.assertEqual(self.reader.read(request), treeconfig.Answer(HASH, "on"))
        self.assertEqual(self.host.run_bounded.call_count, 5)
        self.assertEqual(treeconfig.SiblingReader(self.host, DIR).read(self.request), treeconfig.Answer(HASH, "on"))
        self.assertEqual(self.host.run_bounded.call_count, 6)

    def test_real_bounded_child_refuses_an_overflow_and_a_stall(self) -> None:
        for code, detail, timeout in (
            (f"import sys,time; sys.stdout.buffer.write(b'x'*{treeconfig.MAX_REPLY_BYTES + 1}); sys.stdout.flush(); time.sleep(5)",
             "within its bound", 3.0),
            ("import time; time.sleep(5)", "timed out", 0.5),
        ):
            with (
                self.subTest(code=code),
                patch.object(stack, "exec_argv", return_value=[sys.executable, "-c", code]),
                patch.object(treeconfig, "TIMEOUT_SECONDS", timeout),
            ):
                problem = treeconfig.SiblingReader(RealHost(), DIR).read(self.request)
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertIn(detail, problem.problem)
                self.assertIn("onto main", problem.fix)

    def test_memo_keeps_a_refusal_and_a_failed_read(self) -> None:
        for reply in (b"refused override_invalid\n", b"fictitious malformed reply"):
            self.host.run_bounded.reset_mock()
            self.reply(reply)
            reader = treeconfig.SiblingReader(self.host, DIR)
            first = reader.read(self.request)
            self.assertEqual(reader.read(self.request), first)
            self.host.run_bounded.assert_called_once()
