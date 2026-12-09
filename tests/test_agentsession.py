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
        for harness in ("claude", "codex"):
            host = process_host((401, "sudo", 302), (302, "fixture-shell", 203), (203, harness, 1))
            for parent in (203, 401):
                with (
                    self.subTest(harness=harness, parent=parent),
                    patch.object(agentsession.os, "getppid", return_value=parent),
                ):
                    self.assertTrue(agentsession.in_agent_session(host))

    def test_non_harness_ancestors_reach_the_root(self) -> None:
        host = process_host((401, "fixture (codex) shell", 302), (302, "sudo", 1), (1, "fixture-init", 0))
        self.assertFalse(agentsession.in_agent_session(host, parent_pid=401))

    def test_unreadable_ancestor_fails_closed(self) -> None:
        host = process_host((401, "sudo", 302))
        self.assertTrue(agentsession.in_agent_session(host, parent_pid=401))

    def test_cyclic_ancestry_fails_closed(self) -> None:
        host = process_host((401, "sudo", 302), (302, "fixture-shell", 401))
        self.assertTrue(agentsession.in_agent_session(host, parent_pid=401))
