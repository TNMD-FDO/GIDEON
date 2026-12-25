#!/usr/bin/python3 -I
"""Translate a harness call and enforce the standalone session hook's decision."""

import json
import os
import posixpath
import re
import socket
import subprocess
import sys
from contextlib import suppress
from typing import Final

HOOK_PROGRAM: Final = "/usr/local/sbin/gideon-session-hook"
HOOK_IDENTIFIER: Final = "gideon-session-hook"
SYSLOG_SOCKET: Final = "/dev/log"
# exempt: a harness bound on one local process, in seconds.
ADAPTER_TIMEOUT: Final = 5

_REFUSAL = (
    "gideon-session-adapter (unreadable): The session adapter could not run or read the session "
    "hook, so this call is refused. Answer it as it stands, never re-spelled."
)
_SAFE_ID = re.compile(r"[^a-zA-Z0-9-]")
_PATCH_HEADERS = ("*** Add File: ", "*** Delete File: ", "*** Update File: ", "*** Move to: ")
_MACHINE_PATH = re.compile(r"[^/:]+:/")
_OPENCODE_TOOLS = {
    "shell": "Bash", "read": "Read", "write": "Write", "edit": "Edit", "grep": "Grep", "glob": "Glob",
}


def _patch_paths(patch: object) -> list[str]:
    if not isinstance(patch, str):
        return []
    paths = []
    for line in patch.splitlines():
        line = line.lstrip()
        for header in _PATCH_HEADERS:
            if line.startswith(header) and (path := line.removeprefix(header).strip()):
                paths.append(path)
    return paths


def _metadata(harness: str, call: dict[str, object]) -> dict[str, str]:
    if harness == "opencode":
        fields = {
            key: value for key, source in (("session_id", "sessionID"), ("tool_name", "tool"))
            if isinstance(value := call.get(source), str)
        }
        directory = call.get("directory")
        if isinstance(directory, str) and posixpath.isabs(directory):
            fields["cwd"] = directory
        return fields
    return {
        key: value for key in ("session_id", "tool_name", "cwd")
        if isinstance(value := call.get(key), str)
    }


def _machine_path(value: object) -> bool:
    return isinstance(value, str) and _MACHINE_PATH.match(value) is not None


_OPENCODE_UNJUDGED: Final = frozenset({
    # A Code Mode program's text is no shell the hook can read.
    "execute",
    # The plugin judges against its load directory, which a session's own directory change would leave behind.
    "cd",
})


def _opencode_input(tool: str, cwd: str, inputs: dict[str, object]) -> dict[str, object] | None:
    if tool in _OPENCODE_UNJUDGED or any(_machine_path(inputs.get(key)) for key in ("workdir", "path")):
        return None
    fields = dict(inputs)
    if tool == "patch":
        paths = _patch_paths(inputs.get("patchText"))
        if not paths or any(_machine_path(path) for path in paths):
            return None
        fields = {"file_paths": paths}
    elif tool == "shell":
        if not isinstance(inputs.get("command"), str):
            return None
        if "workdir" in fields:
            workdir = fields.pop("workdir")
            if not isinstance(workdir, str):
                return None
            cwd = posixpath.normpath(posixpath.join(cwd, workdir))
    else:
        renames = {"path": "file_path"} if tool in ("read", "write", "edit") else {}
        if tool == "edit":
            renames.update(oldString="old_string", newString="new_string")
        elif tool == "grep":
            renames["include"] = "glob"
        for source, target in renames.items():
            if source in fields:
                if target in fields:
                    return None
                fields[target] = fields.pop(source)
    return {"tool_name": _OPENCODE_TOOLS.get(tool, tool), "cwd": cwd, "tool_input": fields}


def translate(harness: str, call: object) -> object:
    """Return the hook's input, preserving ids even for an unreadable call."""

    if not isinstance(call, dict):
        return {"tool_input": None}
    metadata = _metadata(harness, call)
    translated: dict[str, object] = {**metadata, "tool_input": None}
    inputs = call.get("input" if harness == "opencode" else "tool_input")
    tool, cwd = metadata.get("tool_name"), metadata.get("cwd")
    if tool is None or cwd is None or not isinstance(inputs, dict):
        return translated
    if harness == "opencode":
        if fields := _opencode_input(tool, cwd, inputs):
            translated.update(fields)
        return translated
    if harness != "codex":
        return translated
    if tool == "apply_patch":
        if paths := _patch_paths(inputs.get("command")):
            translated["tool_input"] = {"file_paths": paths}
    elif tool == "view_image":
        path = inputs.get("path")
        if isinstance(path, str):
            translated.update(tool_name="Read", tool_input={"file_path": path})
    else:
        translated["tool_input"] = inputs
    return translated


def decide(returncode: int, stdout: bytes, stderr: bytes) -> str | None:
    """Return a single refusal line, or None for the hook's silent success."""

    if returncode == 0 and not stdout and not stderr:
        return None
    if returncode == 2:
        try:
            reason = stderr.decode("utf-8").strip()
        except UnicodeError:
            return _REFUSAL
        if reason:
            return " ".join(reason.splitlines())
    return _REFUSAL


def _journal_id(value: object) -> str:
    if isinstance(value, str):
        return _SAFE_ID.sub("", value) or "unknown"
    return "unknown"


def _journal(harness: str, call: object) -> None:
    fields = _metadata(harness, call) if isinstance(call, dict) else {}
    session = _journal_id(fields.get("session_id"))
    tool = _journal_id(fields.get("tool_name"))
    line = f"<13>{HOOK_IDENTIFIER}: session={session} tool={tool} rule=unreadable".encode("ascii")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        if sock.sendto(line, SYSLOG_SOCKET) != len(line):
            raise OSError("incomplete journal line")


def _reject_json_constant(_value: str) -> None:
    raise ValueError("invalid JSON constant")


def main() -> int:
    """Run one bounded hook call and block unless it returns a silent success."""

    call: object = None
    harness = ""
    try:
        raw = sys.stdin.buffer.read()
        try:
            call = json.loads(raw, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            # The hook decides whether the caller is fenced before judging its input.
            call = None
        harness = sys.argv[1] if len(sys.argv) > 1 else ""
        if len(sys.argv) != 2 or harness not in ("codex", "opencode"):
            raise ValueError("invalid harness word")
        result = subprocess.run(
            [HOOK_PROGRAM], input=json.dumps(translate(harness, call)).encode("utf-8"),
            env={}, capture_output=True, timeout=ADAPTER_TIMEOUT, check=False,
        )
        refusal = decide(result.returncode, result.stdout, result.stderr)
        if refusal is None:
            return 0
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - every adapter error blocks the call.
        refusal = _REFUSAL

    if refusal == _REFUSAL:
        with suppress(Exception, KeyboardInterrupt):
            _journal(harness, call)
    with suppress(Exception, KeyboardInterrupt):
        os.write(2, (refusal + "\n").encode("utf-8"))
    return 2


if __name__ == "__main__":
    sys.exit(main())
