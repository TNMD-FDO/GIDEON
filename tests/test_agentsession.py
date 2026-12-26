"""Agent session detection over invented Linux process trees."""

import unittest
from unittest.mock import Mock, patch

from gideon.host import agentsession
from gideon.host.sysio import Host


def process_host(*processes: tuple[int, str, int]) -> Host:
    files = {f"/proc/{pid}/stat": f"{pid} ({name}) S {parent} 0 0\n" for pid, name, parent in processes}

    def read_text(path: str) -> str:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    return Mock(spec=Host, read_text=read_text)


class AgentSession(unittest.TestCase):
    def test_each_harness_is_detected_directly_and_through_sudo(self) -> None:
        for harness in sorted(agentsession.HARNESS_NAMES):
            host = process_host(
                (401, "sudo", 302), (302, "fixture-shell", 203), (203, harness, 1), (1, "fixture-init", 0)
            )
            for parent in (203, 401):
                with (
                    self.subTest(harness=harness, parent=parent),
                    patch.object(agentsession.os, "getppid", return_value=parent),
                ):
                    self.assertTrue(agentsession.in_agent_session(host))

    def test_opencode_process_names(self) -> None:
        self.assertEqual(
            agentsession.OPENCODE_NAMES,
            {"opencode", "opencode.exe", "opencode-pty", ".opencode-wrapp", "opencode2", "opencode-cli"},
        )

    def test_harness_names_fit_the_kernel_limit(self) -> None:
        for name in sorted(agentsession.HARNESS_NAMES):
            with self.subTest(name=name):
                self.assertLessEqual(len(name.encode()), 15)

    def test_opencode_daemon_alone_above_the_shell_is_detected(self) -> None:
        host = process_host((302, "fixture-shell", 203), (203, "opencode-pty", 1), (1, "fixture-init", 0))
        self.assertTrue(agentsession.in_agent_session(host, parent_pid=302))

    def test_near_names_are_not_harnesses(self) -> None:
        for name in ("opencode-x", "opencodes"):
            with self.subTest(name=name):
                host = process_host((203, name, 1), (1, "fixture-init", 0))
                self.assertFalse(agentsession.in_agent_session(host, parent_pid=203))

    def test_non_harness_ancestors_reach_the_root(self) -> None:
        host = process_host((401, "fixture (codex) shell", 302), (302, "sudo", 1), (1, "fixture-init", 0))
        self.assertFalse(agentsession.in_agent_session(host, parent_pid=401))

    def test_unreadable_ancestor_fails_closed(self) -> None:
        host = process_host((401, "sudo", 302))
        self.assertTrue(agentsession.in_agent_session(host, parent_pid=401))

    def test_cyclic_ancestry_fails_closed(self) -> None:
        host = process_host((401, "sudo", 302), (302, "fixture-shell", 401))
        self.assertTrue(agentsession.in_agent_session(host, parent_pid=401))
