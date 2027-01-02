"""Contracts for the standalone session adapter and its harness translations."""

import ast
import inspect
import io
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_sessionhook

from gideon.host import sessionadapter, sessionhook

SOURCE = Path(sessionadapter.__file__)
FIXTURE = Path(__file__).parent / "fixtures/sessionadapter/codex-on-failure-block.json"


def prefixed_call() -> dict[str, object]:
    return test_sessionhook.call("mcp__fictitious__lookup", {"query": "fictitious", "options": [1, "two"]})


def codex_call(payload: object) -> object:
    if not isinstance(payload, dict):
        return payload
    tool = payload.get("tool_name")
    inputs = payload.get("tool_input")
    if not isinstance(inputs, dict):
        return payload
    if tool == "Read":
        return {**payload, "tool_name": "view_image", "tool_input": {"path": inputs.get("file_path")}}
    if tool in ("Write", "Edit"):
        header = "Add File" if tool == "Write" else "Update File"
        text = f"*** Begin Patch\n*** {header}: {inputs['file_path']}\n*** End Patch"
        return {**payload, "tool_name": "apply_patch", "tool_input": {"command": text}}
    return payload


def opencode_call(payload: object) -> object:
    if not isinstance(payload, dict):
        return payload
    tool = payload.get("tool_name")
    inputs = payload.get("tool_input")
    tools = {"Bash": "shell", "Read": "read", "Write": "write", "Edit": "edit", "Grep": "grep", "Glob": "glob"}
    if isinstance(inputs, dict):
        renames = {"file_path": "path"} if tool in ("Read", "Write", "Edit") else {}
        if tool == "Edit":
            renames.update(old_string="oldString", new_string="newString")
        elif tool == "Grep":
            renames["glob"] = "include"
        inputs = {renames.get(key, key): value for key, value in inputs.items()}
    return {
        "tool": tools.get(tool, tool) if isinstance(tool, str) else tool,
        "input": inputs, "sessionID": payload.get("session_id"), "directory": payload.get("cwd"),
    }


class CodexDecisionTests(test_sessionhook.DecisionTests):
    def decision(self, payload: object) -> str | None:
        return sessionhook.decide(
            sessionadapter.translate("codex", codex_call(payload)), resolve=test_sessionhook.resolve,
        )


class OpenCodeDecisionTests(test_sessionhook.DecisionTests):
    def decision(self, payload: object) -> str | None:
        return sessionhook.decide(
            sessionadapter.translate("opencode", opencode_call(payload)), resolve=test_sessionhook.resolve,
        )


class TranslationTests(unittest.TestCase):
    def test_patch_headers(self) -> None:
        paths = ["fictitious-new", "/fictitious/remove", "fictitious-old", "fictitious-moved"]
        text = (
            "<<'EOF'\n*** Begin Patch\n"
            f"  *** Add File: {paths[0]}  \n+fictitious content\n"
            f"\t*** Delete File: {paths[1]}\n"
            f" *** Update File: {paths[2]}\n"
            f"   *** Move to: {paths[3]} \n"
            "@@\n-fictitious old text\n+fictitious new text\n*** End Patch\nEOF"
        )
        self.assertEqual(
            sessionadapter.translate("codex", test_sessionhook.command(text, tool="apply_patch")),
            test_sessionhook.call("apply_patch", {"file_paths": paths}),
        )
        self.assertEqual(
            sessionadapter.translate("opencode", opencode_message("patch", {"patchText": text})),
            test_sessionhook.call("patch", {"file_paths": paths}),
        )

    def test_image_and_passthrough_tools(self) -> None:
        path = "fictitious-image.png"
        self.assertEqual(
            sessionadapter.translate("codex", test_sessionhook.call("view_image", {"path": path})),
            test_sessionhook.read(path),
        )
        for payload in (
            test_sessionhook.command("stat fictitious-file", "/fictitious-workdir"),
            test_sessionhook.call("fictitious-tool", {"target_path": "fictitious-file"}),
            prefixed_call(),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(
                    sessionadapter.translate("codex", {**payload, "turn_id": "fictitious-turn"}), payload,
                )

    def test_unreadable_translations_keep_ids(self) -> None:
        for tool, inputs in (
            ("apply_patch", {"command": "*** Begin Patch\n*** End Patch"}),
            ("apply_patch", {"command": "*** Add File:  "}),
            ("apply_patch", {"command": 123}),
            ("view_image", {}),
            ("view_image", {"path": 123}),
            ("Bash", "fictitious input"),
        ):
            with self.subTest(tool=tool, inputs=inputs):
                self.assertEqual(
                    sessionadapter.translate("codex", test_sessionhook.call(tool, inputs)),
                    test_sessionhook.call(tool, None),
                )
        self.assertEqual(
            sessionadapter.translate("codex", {
                "session_id": "fixture", "tool_name": 123, "cwd": [], "tool_input": {},
            }),
            {"session_id": "fixture", "tool_input": None},
        )
        payloads: tuple[object, ...] = (None, [], 123, "fictitious input")
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertEqual(sessionadapter.translate("codex", payload), {"tool_input": None})


def opencode_message(tool: str, inputs: object, directory: str = test_sessionhook.CWD) -> dict[str, object]:
    return {"tool": tool, "input": inputs, "sessionID": test_sessionhook.SESSION_ID, "directory": directory}


class OpenCodeTranslationTests(unittest.TestCase):
    def test_registry_names_and_the_mcp_rule(self) -> None:
        # OpenCode's registry leaves the hook unable to tell which tools came from an MCP server.
        for tool, path, expected in (
            ("fictitious_mcp_lookup", "fictitious-file", "mcp-server"),
            ("fictitious_lookup", "fictitious-file", None),
            ("fictitious_lookup", sessionhook.DRILL_ROOT, "data-path"),
        ):
            with self.subTest(tool=tool, path=path):
                payload = sessionadapter.translate("opencode", opencode_message(tool, {"path": path}))
                self.assertEqual(sessionhook.decide(payload, resolve=test_sessionhook.resolve), expected)
        server = min(sessionhook.MCP_SERVERS)
        for skill_id, expected in ((f"{server}:skill://fictitious/SKILL.md", "mcp-server"), (f"{server}:deploy", None)):
            with self.subTest(skill_id=skill_id):
                payload = sessionadapter.translate("opencode", opencode_message("skill", {"id": skill_id}))
                self.assertEqual(sessionhook.decide(payload, resolve=test_sessionhook.resolve), expected)

    def test_shell_workdir(self) -> None:
        fields = {"command": "stat fictitious-file", "persistent": False, "source_path": "fictitious-source"}
        directory = test_sessionhook.CWD
        for workdir, expected in (
            ("sub/../fictitious-directory", f"{directory}/fictitious-directory"),
            ("/fictitious/../fictitious-absolute", "/fictitious-absolute"),
        ):
            with self.subTest(workdir=workdir):
                message = opencode_message("shell", {**fields, "workdir": workdir})
                self.assertEqual(
                    sessionadapter.translate("opencode", message), test_sessionhook.call("Bash", fields, expected),
                )
        self.assertEqual(
            sessionadapter.translate("opencode", opencode_message("shell", fields)),
            test_sessionhook.call("Bash", fields),
        )

    def test_file_and_search_fields(self) -> None:
        path = "fictitious-file"
        extra = {"source_path": "fictitious-source"}
        for tool, inputs, expected_tool, expected_inputs in (
            ("read", {"path": path, "offset": 1}, "Read", {"file_path": path, "offset": 1}),
            ("write", {"path": path, "content": "fictitious content"},
             "Write", {"file_path": path, "content": "fictitious content"}),
            ("edit", {"path": path, "oldString": "fictitious old", "newString": "fictitious new", "replaceAll": True},
             "Edit", {"file_path": path, "old_string": "fictitious old", "new_string": "fictitious new", "replaceAll": True}),
            ("grep", {"path": path, "pattern": "fictitious", "include": "*.txt", "literal": True},
             "Grep", {"path": path, "pattern": "fictitious", "glob": "*.txt", "literal": True}),
            ("glob", {"path": path, "pattern": "*.txt", "hidden": True},
             "Glob", {"path": path, "pattern": "*.txt", "hidden": True}),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(
                    sessionadapter.translate("opencode", opencode_message(tool, {**inputs, **extra})),
                    test_sessionhook.call(expected_tool, {**expected_inputs, **extra}),
                )

    def test_machine_paths_are_unreadable(self) -> None:
        machine = "fictitious-machine:/etc"
        for tool, inputs in (
            ("shell", {"command": "stat fictitious-file", "workdir": machine}),
            ("read", {"path": machine}),
            ("write", {"path": machine, "content": "fictitious"}),
            ("edit", {"path": machine, "oldString": "fictitious", "newString": "fictitious"}),
            ("grep", {"path": machine, "pattern": "fictitious"}),
            ("glob", {"path": machine, "pattern": "*.txt"}),
            ("cd", {"path": machine}),
            ("patch", {"patchText": f"*** Begin Patch\n*** Update File: fictitious-file\n*** Move to: {machine}\n*** End Patch"}),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(
                    sessionadapter.translate("opencode", opencode_message(tool, inputs)),
                    test_sessionhook.call(tool, None),
                )

    def test_execute_is_unreadable_whatever_its_code(self) -> None:
        for code in ("console.log('fictitious harmless text')", "", f"read({sessionhook.DRILL_ROOT!r})"):
            with self.subTest(code=code):
                translated = sessionadapter.translate("opencode", opencode_message("execute", {"code": code}))
                self.assertEqual(translated, test_sessionhook.call("execute", None))
                self.assertEqual(sessionhook.decide(translated, resolve=test_sessionhook.resolve), "unreadable")

    def test_a_directory_change_is_unreadable_whatever_its_target(self) -> None:
        # The plugin judges relative paths against its load directory, so no call may move the session off it.
        for path in ("fictitious-subdirectory", "/fictitious-elsewhere", None):
            with self.subTest(path=path):
                translated = sessionadapter.translate("opencode", opencode_message("cd", {"path": path}))
                self.assertEqual(translated, test_sessionhook.call("cd", None))
                self.assertEqual(sessionhook.decide(translated, resolve=test_sessionhook.resolve), "unreadable")

    def test_passthrough_tools(self) -> None:
        for tool, inputs in (
            ("skill", {"id": "fictitious:frontend.deploy"}),
            ("webfetch", {"url": "https://example.test/fictitious", "format": "text"}),
            ("fictitious_mcp_tool", {"path": "fictitious-file", "argument": ["fictitious", 1]}),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(
                    sessionadapter.translate("opencode", opencode_message(tool, inputs)),
                    test_sessionhook.call(tool, inputs),
                )

    def test_unreadable_inputs_keep_ids(self) -> None:
        cases: tuple[tuple[str, object], ...] = (
            ("shell", {"command": 123}),
            ("shell", {"command": "fictitious", "workdir": 123}),
            ("patch", {"patchText": "*** Begin Patch\n*** End Patch"}),
            ("patch", {"patchText": 123}),
            ("read", {"path": "fictitious-file", "file_path": "another-fictitious-file"}),
            ("read", None), ("read", "fictitious"), ("read", []),
        )
        for tool, inputs in cases:
            with self.subTest(tool=tool, inputs=inputs):
                self.assertEqual(
                    sessionadapter.translate("opencode", opencode_message(tool, inputs)),
                    test_sessionhook.call(tool, None),
                )
        message = opencode_message("shell", {"command": "stat fictitious-file"})
        del message["directory"]
        expected = {"session_id": test_sessionhook.SESSION_ID, "tool_name": "shell", "tool_input": None}
        for value in (message, {**message, "directory": "relative-directory"}, {**message, "directory": 123}):
            with self.subTest(value=value):
                self.assertEqual(sessionadapter.translate("opencode", value), expected)
        self.assertEqual(sessionadapter.translate("opencode", None), {"tool_input": None})


def copy_program(source: Path, target: Path, replacements: dict[str, tuple[str | int, str | int]]) -> None:
    text = source.read_text(encoding="utf-8")
    for name, (value, replacement) in replacements.items():
        line = f"{name}: Final = {json.dumps(value)}"
        if text.count(line) != 1:
            raise AssertionError(f"Expected one declaration of {name} in {source}")
        text = text.replace(line, f"{name}: Final = {json.dumps(replacement)}")
    target.write_text(text, encoding="utf-8")
    target.chmod(0o755)


def copy_adapter(root: Path, hook: Path, *, timeout: int = sessionadapter.ADAPTER_TIMEOUT) -> Path:
    program = root / "adapter"
    copy_program(SOURCE, program, {
        "HOOK_PROGRAM": (sessionadapter.HOOK_PROGRAM, str(hook)),
        "SYSLOG_SOCKET": (sessionadapter.SYSLOG_SOCKET, str(root / "missing-log")),
        "ADAPTER_TIMEOUT": (sessionadapter.ADAPTER_TIMEOUT, timeout),
    })
    return program


def run_adapter(
    program: Path, stdin: bytes, *words: str, user: int | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [str(program), *words], input=stdin, cwd=program.parent, capture_output=True,
        check=False, timeout=sessionadapter.ADAPTER_TIMEOUT + 3, user=user,
    )


class ReleasedContractTests(test_sessionhook.DecisionTests):
    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        root = Path(directory.name)
        hook = root / "released-hook"
        # The stand-in exposes the hook's released exit-status and stderr contract alone.
        hook.write_text(
            f"#!{sys.executable} -I\n"
            "import json, posixpath, runpy, sys\n"
            "from types import SimpleNamespace\n"
            f"CWD = {test_sessionhook.CWD!r}\n"
            f"backupset = SimpleNamespace(FRONTEND_UPLOADS={test_sessionhook.backupset.FRONTEND_UPLOADS!r})\n"
            + inspect.getsource(test_sessionhook.resolve)
            + f"decide = runpy.run_path({str(test_sessionhook.SOURCE.resolve())!r})['decide']\n"
            "rule = decide(json.load(sys.stdin), resolve=resolve)\n"
            "if rule is not None:\n"
            "    print(f'fictitious refusal ({rule})', file=sys.stderr)\n"
            "    sys.exit(2)\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        cls.program = copy_adapter(root, hook)

    program: Path

    def decision(self, payload: object) -> str | None:
        # The contract is the hook's exit status and line; the translations are held in-process.
        result = run_adapter(self.program, json.dumps(codex_call(payload)).encode("utf-8"), "codex")
        self.assertEqual(result.stdout, b"")
        if result.returncode == 0:
            self.assertEqual(result.stderr, b"")
            return None
        self.assertEqual(result.returncode, 2, result.stderr)
        match = re.fullmatch(rb"fictitious refusal \(([^)]+)\)\n", result.stderr)
        self.assertIsNotNone(match, result.stderr)
        assert match is not None
        return match[1].decode("ascii")


class PathTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.hook = self.root / "hook"
        self.program = copy_adapter(self.root, self.hook, timeout=1)
        payload = test_sessionhook.command("stat fictitious-file")
        self.stdin = {
            "codex": json.dumps(codex_call(payload)).encode("utf-8"),
            "opencode": json.dumps(opencode_call(payload)).encode("utf-8"),
        }
        # The research note's section B3 records the outcomes under onFailure block.
        self.outcomes = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def stand_in(self, body: str, *, mode: int = 0o755) -> None:
        interpreter = SOURCE.read_text(encoding="utf-8").splitlines()[0]
        self.hook.write_text(f"{interpreter}\n{body}\n", encoding="utf-8")
        self.hook.chmod(mode)

    def assert_outcome(self, result: subprocess.CompletedProcess[bytes], expected: str, word: str) -> None:
        self.assertEqual(result.stdout, b"")
        if expected == "block":
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertTrue(result.stderr.strip())
            self.assertEqual(len(result.stderr.splitlines()), 1)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b"")
        if word != "codex":
            return
        stderr_kind = "text" if result.stderr else "empty"
        matches = [
            row["outcome"] for row in self.outcomes
            if row["exit_code"] == result.returncode and row["stdout_kind"] in ("empty", "any")
            and row["stderr_kind"] in (stderr_kind, "any")
        ]
        self.assertEqual(matches, [expected])

    def test_failures_by_path(self) -> None:
        for body in (
            "raise RuntimeError('fictitious crash')",
            "import time\ntime.sleep(60)",
            "print('fictitious output')",
            "import sys\nprint('fictitious output', file=sys.stderr)",
            "raise SystemExit(2)",
            "import sys\nprint('  ', file=sys.stderr)\nraise SystemExit(2)",
            "import os\nos.write(2, b'\\xff')\nraise SystemExit(2)",
            "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)",
        ):
            self.stand_in(body)
            for word, stdin in self.stdin.items():
                with self.subTest(body=body, word=word):
                    result = run_adapter(self.program, stdin, word)
                    self.assert_outcome(result, "block", word)
                    self.assertEqual(result.stderr.decode().strip(), sessionadapter._REFUSAL)

    def test_missing_and_not_executable(self) -> None:
        for word, stdin in self.stdin.items():
            with self.subTest(word=word, case="missing"):
                result = run_adapter(self.program, stdin, word)
                self.assert_outcome(result, "block", word)
                self.assertEqual(result.stderr.decode().strip(), sessionadapter._REFUSAL)
        self.stand_in("pass", mode=0o644)
        for word, stdin in self.stdin.items():
            with self.subTest(word=word, case="not executable"):
                result = run_adapter(self.program, stdin, word)
                self.assert_outcome(result, "block", word)
                self.assertEqual(result.stderr.decode().strip(), sessionadapter._REFUSAL)

    def test_clean_allow_and_hook_refusal(self) -> None:
        self.stand_in("pass")
        for word, stdin in self.stdin.items():
            with self.subTest(word=word):
                self.assert_outcome(run_adapter(self.program, stdin, word), "allow", word)
        for text, expected in (("fictitious refusal", "fictitious refusal"),
                               ("  fictitious\nrefusal  ", "fictitious refusal")):
            self.stand_in(f"import sys\nprint({text!r}, file=sys.stderr)\nraise SystemExit(2)")
            for word, stdin in self.stdin.items():
                with self.subTest(text=text, word=word):
                    result = run_adapter(self.program, stdin, word)
                    self.assert_outcome(result, "block", word)
                    self.assertEqual(result.stderr, (expected + "\n").encode("utf-8"))

    def test_only_one_supported_harness_word(self) -> None:
        self.stand_in("pass")
        for words in ((), ("fictitious",), ("opencode", "fictitious"), ("codex", "fictitious")):
            with self.subTest(words=words):
                word = words[0] if words and words[0] in self.stdin else "codex"
                result = run_adapter(self.program, self.stdin[word], *words)
                self.assert_outcome(result, "block", word)
                self.assertEqual(result.stderr.decode().strip(), sessionadapter._REFUSAL)

    def test_codex_prefixed_call_reaches_the_installed_hook(self) -> None:
        copy_program(test_sessionhook.SOURCE, self.hook, {
            "INSTALL_HOME": (sessionhook.INSTALL_HOME, str(self.root)),
            "SYSLOG_SOCKET": (sessionhook.SYSLOG_SOCKET, str(self.root / "missing-log")),
        })
        result = run_adapter(self.program, json.dumps(prefixed_call()).encode("utf-8"), "codex")
        self.assert_outcome(result, "block", "codex")
        self.assertTrue(result.stderr.startswith(f"{sessionhook.HOOK_IDENTIFIER} (mcp-server):".encode("ascii")))
        self.assertIn(b"It matched fictitious.", result.stderr)
        message = opencode_message("skill", {"id": "fictitious:skill://other/SKILL.md"}, str(self.root))
        result = run_adapter(self.program, json.dumps(message).encode("utf-8"), "opencode")
        self.assert_outcome(result, "block", "opencode")
        self.assertIn(f"(mcp-server): {sessionhook._SKILL_ADDRESS}".encode("ascii"), result.stderr)

    def test_real_hook_passes_another_account(self) -> None:
        copy_program(test_sessionhook.SOURCE, self.hook, {
            "INSTALL_HOME": (sessionhook.INSTALL_HOME, "/"),
            "SESSIONS_ACCOUNT": (sessionhook.SESSIONS_ACCOUNT, "fictitious-sessions"),
            "SYSLOG_SOCKET": (sessionhook.SYSLOG_SOCKET, str(self.root / "missing-log")),
        })
        # The runner's own groups never decide the result: the copy fences one fictitious group.
        groups = 'FENCED_GROUPS: Final = frozenset({"sudo", "docker", "lxd", "libvirt"})'
        text = self.hook.read_text(encoding="utf-8")
        self.assertEqual(text.count(groups), 1)
        self.hook.write_text(text.replace(groups, 'FENCED_GROUPS: Final = frozenset({"fictitious-fenced"})'),
                             encoding="utf-8")
        # Root is always fenced, so a root test runner drops to a co-tenant for this proof.
        self.root.chmod(0o755)
        user = pwd.getpwnam("nobody").pw_uid if os.getuid() == 0 else None
        payload = test_sessionhook.command(f"stat {sessionhook.DRILL_ROOT}")
        for word, message in (("codex", codex_call(payload)), ("opencode", opencode_call(payload))):
            for stdin in (json.dumps(message).encode("utf-8"), b"fictitious malformed JSON"):
                with self.subTest(stdin=stdin, word=word):
                    self.assert_outcome(run_adapter(self.program, stdin, word, user=user), "allow", word)


class EntrypointTests(unittest.TestCase):
    def test_standalone_imports_and_shebang(self) -> None:
        source = SOURCE.read_text(encoding="utf-8")
        self.assertEqual(source.splitlines()[0], "#!/usr/bin/python3 -I")
        for node in ast.walk(ast.parse(source, filename=str(SOURCE))):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name.partition(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").partition(".")[0], sys.stdlib_module_names)

    def test_constants_match_the_hook(self) -> None:
        self.assertEqual(sessionadapter.HOOK_PROGRAM, sessionhook.HOOK_PROGRAM)
        self.assertEqual(sessionadapter.HOOK_IDENTIFIER, sessionhook.HOOK_IDENTIFIER)
        self.assertEqual(sessionadapter.SYSLOG_SOCKET, sessionhook.SYSLOG_SOCKET)

    def test_adapter_refusal_journals_original_ids_and_survives_a_broken_stream(self) -> None:
        payload = test_sessionhook.command("fictitious private command", tool="Bäash-1!")
        payload["session_id"] = "fïxture-7\n"
        shell = {**payload, "tool_name": "Bash"}
        for word, message, translated, tool in (
            ("codex", payload, payload, "Bash-1"),
            ("opencode", opencode_call(shell), shell, "shell"),
        ):
            with (
                self.subTest(word=word),
                patch.object(sys, "argv", [str(SOURCE), word]),
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(message).encode()))),
                patch.object(sessionadapter.subprocess, "run", side_effect=OSError("fictitious start error")) as run,
                patch.object(sessionadapter.socket, "socket") as sock,
                patch.object(sessionadapter.os, "write", side_effect=OSError("fictitious broken stream")) as write,
            ):
                sender = sock.return_value.__enter__.return_value
                line = f"<13>{sessionhook.HOOK_IDENTIFIER}: session=fxture-7 tool={tool} rule=unreadable".encode("ascii")
                sender.sendto.return_value = len(line)
                self.assertEqual(sessionadapter.main(), 2)
                sender.sendto.assert_called_once_with(line, sessionhook.SYSLOG_SOCKET)
                write.assert_called_once_with(2, (sessionadapter._REFUSAL + "\n").encode("utf-8"))
                run.assert_called_once_with(
                    [sessionhook.HOOK_PROGRAM], input=json.dumps(translated).encode("utf-8"), env={},
                    capture_output=True, timeout=sessionadapter.ADAPTER_TIMEOUT, check=False,
                )

    def test_hook_refusal_is_not_journaled_again(self) -> None:
        payload = test_sessionhook.command("stat fictitious-file")
        reason = b"fictitious hook refusal\n"
        result = subprocess.CompletedProcess([sessionhook.HOOK_PROGRAM], 2, b"", reason)
        for word, message in (("codex", payload), ("opencode", opencode_call(payload))):
            with (
                self.subTest(word=word),
                patch.object(sys, "argv", [str(SOURCE), word]),
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(message).encode()))),
                patch.object(sessionadapter.subprocess, "run", return_value=result),
                patch.object(sessionadapter.socket, "socket") as sock,
                patch.object(sessionadapter.os, "write") as write,
            ):
                self.assertEqual(sessionadapter.main(), 2)
                sock.assert_not_called()
                write.assert_called_once_with(2, reason)
