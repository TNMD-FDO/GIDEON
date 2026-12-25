"""Contracts for the OpenCode session plugin driven under node."""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import test_sessionadapter
import test_sessionhook

from gideon.host import sessionadapter, sessionhook

SOURCE = Path(sessionadapter.__file__).with_name("sessionplugin.js")
DRIVER = Path(__file__).parent / "fixtures/sessionplugin/driver.mjs"


class SessionPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required; run python3 -m tools.environment for the environment check and fix")
        assert node is not None
        self.node = node
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.adapter = self.root / "adapter"
        self.plugin = self.root / "plugin.mjs"
        self.source = SOURCE.read_text(encoding="utf-8")
        self.refusal = json.loads(self.constant("REFUSAL"))
        self.copy_plugin(timeout_ms=500)
        self.directory = test_sessionhook.CWD
        self.event = {
            "tool": "shell", "input": {"command": "stat fictitious-file", "workdir": "fictitious-directory"},
            "sessionID": test_sessionhook.SESSION_ID, "id": "fictitious-call", "codemode": False,
        }

    def constant(self, name: str) -> str:
        declarations = re.findall(rf"^const {name} = (.+);$", self.source, re.MULTILINE)
        self.assertEqual(len(declarations), 1, name)
        return declarations[0]

    def copy_plugin(self, *, timeout_ms: int) -> None:
        source = self.source
        for name, replacement in (("ADAPTER_PROGRAM", str(self.adapter)), ("PLUGIN_TIMEOUT_MS", timeout_ms)):
            line = f"const {name} = {self.constant(name)};"
            self.assertEqual(source.count(line), 1)
            source = source.replace(line, f"const {name} = {json.dumps(replacement)};")
        self.plugin.write_text(source, encoding="utf-8")

    def stand_in(self, path: Path, body: str, *, mode: int = 0o755) -> None:
        interpreter = test_sessionadapter.SOURCE.read_text(encoding="utf-8").splitlines()[0]
        path.write_text(f"{interpreter}\n{body}\n", encoding="utf-8")
        path.chmod(mode)

    def drive(self, outcome: str, message: str) -> None:
        result = subprocess.run(
            [self.node, str(DRIVER), str(self.plugin), json.dumps(self.directory)],
            input=json.dumps(self.event), cwd=self.root, capture_output=True, text=True,
            check=False, timeout=json.loads(self.constant("PLUGIN_TIMEOUT_MS")) / 1000 + 3,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)
        self.assertEqual(json.loads(result.stdout), {
            "outcome": outcome, "message": message, "event": self.event,
        })

    def test_constants_match_the_adapter_and_bound(self) -> None:
        self.assertEqual(json.loads(self.constant("ADAPTER_PROGRAM")), sessionhook.ADAPTER_PROGRAM)
        self.assertGreater(json.loads(self.constant("PLUGIN_TIMEOUT_MS")), sessionadapter.ADAPTER_TIMEOUT * 1000)
        self.assertIn("gideon-session-plugin", self.refusal)
        self.assertIn("Answer it as it stands, never re-spelled", self.refusal)

    def test_silent_allow_sends_the_event_and_setup_directory(self) -> None:
        received = self.root / "received.json"
        self.stand_in(self.adapter, f"import sys\nfrom pathlib import Path\nPath({str(received)!r}).write_bytes(sys.stdin.buffer.read())")
        self.drive("allow", "")
        self.assertEqual(json.loads(received.read_bytes()), {
            "tool": self.event["tool"], "input": self.event["input"], "sessionID": self.event["sessionID"],
            "directory": self.directory,
        })

    def test_hook_refusal_uses_the_first_nonempty_line(self) -> None:
        reason = "fictitious adapter refusal"
        self.stand_in(self.adapter,
                      f"import sys\nprint('  \\n  {reason}  \\nother line', file=sys.stderr)\nraise SystemExit(2)")
        self.drive("throw", reason)

    def test_adapter_failures_throw(self) -> None:
        for body, reason in (
            ("raise RuntimeError('fictitious crash')", self.refusal),
            ("import time\ntime.sleep(60)", self.refusal),
            ("print('fictitious output')", self.refusal),
            ("import sys\nprint('fictitious output', file=sys.stderr)", self.refusal),
            ("raise SystemExit(2)", self.refusal),
            ("import os, signal, sys\nprint('fictitious output', file=sys.stderr, flush=True)\n"
             "os.kill(os.getpid(), signal.SIGKILL)", self.refusal),
        ):
            with self.subTest(body=body):
                self.stand_in(self.adapter, body)
                self.drive("throw", reason)

    def test_missing_and_not_executable_adapter_throw(self) -> None:
        self.drive("throw", self.refusal)
        self.stand_in(self.adapter, "pass", mode=0o644)
        self.drive("throw", self.refusal)

    def test_real_adapter_carries_the_hooks_refusal(self) -> None:
        hook = self.root / "hook"
        reason = f"{sessionhook.HOOK_IDENTIFIER} (data-path): fictitious refusal"
        self.stand_in(hook, f"import sys\nprint({reason!r}, file=sys.stderr)\nraise SystemExit(2)")
        self.assertEqual(test_sessionadapter.copy_adapter(self.root, hook), self.adapter)
        self.copy_plugin(timeout_ms=json.loads(self.constant("PLUGIN_TIMEOUT_MS")))
        self.drive("throw", reason)
