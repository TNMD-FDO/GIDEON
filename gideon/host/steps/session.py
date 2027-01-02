"""Provision the standalone session fence and its managed harness documents.

Claude Code's document also cuts a stdio MCP server's environment to the
harness's allowlist and the server's own configured variables.
"""

import json
import stat
import subprocess
from pathlib import Path
from typing import Final

from gideon.host import sessionadapter, sessionhook
from gideon.host.steps import (
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    StepFailure,
    owned_file_check,
)
from gideon.host.sysio import Host

_DIRECTORY_MODE: Final = 0o755
_PROGRAM_MODE: Final = 0o755
_SETTINGS_MODE: Final = 0o644
# Each managed directory must be open to every session user.
_SETTINGS_DIRECTORIES: Final = (
    sessionhook.MANAGED_SETTINGS_DIR, str(Path(sessionhook.HOOK_SETTINGS).parent),
    sessionhook.CODEX_MANAGED_DIR, sessionhook.OPENCODE_MANAGED_DIR, sessionhook.PLUGIN_DIR,
)
# exempt: a harness bound on one local process, in seconds.
_HOOK_TIMEOUT: Final = 10
MANAGED_MARKER: Final = "Managed by the GIDEON session-hook provision step. Do not edit."
_CODEX_MARKER_LINE: Final = f"# {MANAGED_MARKER}"
_OPENCODE_MARKER_LINE: Final = f"// {MANAGED_MARKER}"
ADAPTER_WITHDRAWALS: Final = (
    (sessionhook.CODEX_REQUIREMENTS, _CODEX_MARKER_LINE),
    (sessionhook.OPENCODE_CONFIG, _OPENCODE_MARKER_LINE),
    (sessionhook.PLUGIN_FILE, None),
    (sessionhook.ADAPTER_PROGRAM, None),
)
# The allowlist rides the hook's drop-in because a stdio server starts before any
# call the hook can judge. The broader scrub stays unset: it also reaches every
# Bash command and hook.
_MCP_ALLOWLIST_ENV: Final = "CLAUDE_CODE_MCP_ALLOWLIST_ENV"
_DROP_IN: Final = json.dumps({
    "env": {_MCP_ALLOWLIST_ENV: "1"},
    "hooks": {
        "PreToolUse": [{
            "matcher": "*",
            "hooks": [{
                "type": "command",
                "command": sessionhook.HOOK_PROGRAM,
                "args": [],
                "onFailure": "block",
                "timeout": _HOOK_TIMEOUT,
            }],
        }],
    },
}, indent=2) + "\n"

_PROOF_SESSION_ID: Final = "gideon-provision-proof"
_PROOF_COMMAND: Final = f"stat {sessionhook.DRILL_ROOT}"
_PROOF_SERVER: Final = "gideon-provision-proof-server"


def _codex_call(tool: str, inputs: dict[str, str]) -> dict[str, object]:
    return {
        "session_id": _PROOF_SESSION_ID,
        "turn_id": "gideon-provision-turn",
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "cwd": "/",
        "tool_input": inputs,
    }


# Each harness word, its fixed fenced call, and the rule its refusal must name.
_PROOF_CALLS: Final = (
    ("codex", _codex_call("Bash", {"command": _PROOF_COMMAND}), "data-path"),
    ("opencode", {
        "tool": "shell",
        "input": {"command": _PROOF_COMMAND},
        "sessionID": _PROOF_SESSION_ID,
        "directory": "/",
    }, "data-path"),
    ("codex", _codex_call(f"mcp__{_PROOF_SERVER}__lookup", {}), "mcp-server"),
    ("codex", _codex_call("ReadMcpResourceTool", {}), "mcp-server"),
)

# A path, the text it holds (None for a directory), its mode, and its finding.
_Finding = tuple[str, str | None, int, CheckResult | None]


def codex_requirements() -> str:
    """Render the managed Codex hook requirements."""

    return (
        f"{_CODEX_MARKER_LINE}\n"
        "[features]\n"
        "hooks = true\n\n"
        "[[hooks.PreToolUse]]\n"
        "[[hooks.PreToolUse.hooks]]\n"
        'type = "command"\n'
        f'command = "{sessionhook.ADAPTER_PROGRAM} codex"\n'
        f"timeout = {_HOOK_TIMEOUT}\n"
        'onFailure = "block"\n'
    )


def opencode_config() -> str:
    """Render the managed OpenCode plugin policy and configuration."""

    # The last matching policy decides, so the allow follows the blanket deny.
    return f"{_OPENCODE_MARKER_LINE}\n" + json.dumps({
        "policies": [
            {"action": "plugin.use", "resource": "*", "effect": "deny"},
            {"action": "plugin.use", "resource": sessionhook.PLUGIN_DIR, "effect": "allow"},
        ],
        "plugins": [sessionhook.PLUGIN_DIR],
    }, indent=2) + "\n"


def _directory_check(host: Host, path: str) -> CheckResult | None:
    """Check that a managed directory is root's and open to every session user."""

    fix = f"Make {path} a root-owned directory with mode {_DIRECTORY_MODE:04o}, then re-run provision."
    try:
        details = host.stat(path)
    except FileNotFoundError:
        return CheckResult(Disposition.DRIFT, f"{path} is missing", fix)
    except OSError as exc:
        return CheckResult(Disposition.UNFIXABLE, f"cannot stat {path}: {exc}", fix)
    if not stat.S_ISDIR(details.st_mode):
        return CheckResult(Disposition.UNFIXABLE, f"{path} is not a directory", fix)
    mode = stat.S_IMODE(details.st_mode)
    if mode != _DIRECTORY_MODE:
        return CheckResult(
            Disposition.DRIFT, f"{path} has mode {mode:04o}, expected {_DIRECTORY_MODE:04o}", fix,
        )
    if details.st_uid != 0 or details.st_gid != 0:
        return CheckResult(
            Disposition.DRIFT,
            f"{path} is owned by {details.st_uid}:{details.st_gid}, expected root:root",
            fix,
        )
    return None


def _source_text(source: Path, name: str) -> str:
    try:
        return source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise StepFailure(
            f"cannot read the release's {name} source {source}: {exc}",
            f"Restore the {name} source in the release checkout, then re-run provision.",
        ) from exc


def _managed_document_check(host: Host, path: str, expected: str) -> CheckResult | None:
    fix = f"Repair {path}, then re-run provision."
    finding = owned_file_check(host, path, expected, _SETTINGS_MODE, fix)
    if finding is None or finding.disposition is Disposition.UNFIXABLE:
        return finding
    # A document with drift is repairable only when absent or carrying our marker.
    try:
        current = host.read_text(path)
    except FileNotFoundError:
        return finding
    except (OSError, UnicodeError) as exc:
        return CheckResult(Disposition.UNFIXABLE, f"cannot read {path}: {exc}", fix)
    if current.partition("\n")[0] != expected.partition("\n")[0]:
        return CheckResult(
            Disposition.UNFIXABLE,
            f"{path} belongs to another party and GIDEON never overwrites it",
            f"Ask the owner to move {path} out of the managed path, then re-run provision.",
        )
    return finding


def _findings(context: ProvisionContext) -> list[_Finding]:
    program_text = _source_text(Path(sessionhook.__file__), "session hook")
    adapter_text = _source_text(Path(sessionadapter.__file__), "session adapter")
    plugin_text = _source_text(Path(__file__).resolve().parent.parent / "sessionplugin.js", "session plugin")
    directories: list[_Finding] = [
        (path, None, _DIRECTORY_MODE, _directory_check(context.host, path))
        for path in _SETTINGS_DIRECTORIES
    ]
    files: list[_Finding] = [
        (path, text, mode, owned_file_check(
            context.host, path, text, mode, f"Repair {path}, then re-run provision.",
        ))
        for path, text, mode in (
            (sessionhook.HOOK_PROGRAM, program_text, _PROGRAM_MODE),
            (sessionhook.ADAPTER_PROGRAM, adapter_text, _PROGRAM_MODE),
            (sessionhook.PLUGIN_FILE, plugin_text, _SETTINGS_MODE),
            (sessionhook.HOOK_SETTINGS, _DROP_IN, _SETTINGS_MODE),
        )
    ]
    for path, text in (
        (sessionhook.CODEX_REQUIREMENTS, codex_requirements()),
        (sessionhook.OPENCODE_CONFIG, opencode_config()),
    ):
        files.append((path, text, _SETTINGS_MODE, _managed_document_check(context.host, path, text)))
    return directories + files


def _prove(host: Host) -> None:
    """Require each installed adapter call to be refused under its expected rule."""

    fix = "Repair the installed session adapter or hook, then re-run provision."
    for word, call, rule in _PROOF_CALLS:
        proof = f"{word} session adapter proof ({rule})"
        try:
            result = host.run([sessionhook.ADAPTER_PROGRAM, word], input=json.dumps(call), timeout=_HOOK_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise StepFailure(f"{proof} timed out", fix) from None
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise StepFailure(f"{proof} could not run or read its result", fix) from None
        if result.returncode == 0:
            raise StepFailure(f"{proof} answered the call", fix)
        if result.returncode != 2:
            raise StepFailure(f"{proof} exited {result.returncode}", fix)
        if result.stdout:
            raise StepFailure(f"{proof} wrote to stdout", fix)
        if not result.stderr.startswith(f"{sessionhook.HOOK_IDENTIFIER} ({rule}):"):
            raise StepFailure(f"{proof} returned the wrong refusal rule", fix)


class SessionHookStep(Step):
    """Install the session fence on the build box."""

    name = "session-hook"
    summary = "install the managed session fence"
    build_box_only = True

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            findings = _findings(context)
            for disposition in (Disposition.UNFIXABLE, Disposition.DRIFT):
                for _, _, _, result in findings:
                    if result is not None and result.disposition is disposition:
                        return result
            _prove(context.host)
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        return CheckResult(
            Disposition.CONVERGED,
            f"{sessionhook.HOOK_PROGRAM}, {sessionhook.ADAPTER_PROGRAM}, {sessionhook.PLUGIN_FILE}, "
            f"{sessionhook.HOOK_SETTINGS}, {sessionhook.CODEX_REQUIREMENTS} and {sessionhook.OPENCODE_CONFIG} "
            "match the release and every adapter proof passed",
            "",
        )

    def apply(self, context: ProvisionContext) -> str | None:
        repairs = [finding for finding in _findings(context) if finding[3] is not None]
        for _, _, _, result in repairs:
            if result is not None and result.disposition is Disposition.UNFIXABLE:
                raise StepFailure(result.detail, result.fix)
        if not repairs:
            return None

        host = context.host
        # Directories and programs precede the documents so no document names an absent file.
        for path, text, mode, _ in repairs:
            if text is None:
                host.mkdir(path, mode=mode, parents=True, exist_ok=True)
            else:
                host.write_text(path, text, mode=mode)
            host.chmod(path, mode)
            host.chown(path, 0, 0)
        _prove(host)
        return (
            "The session fence is installed. Each harness session must restart to pick up the change. "
            "A person can remove it by running "
            f"sudo rm {sessionhook.HOOK_SETTINGS}, sudo rm {sessionhook.CODEX_REQUIREMENTS}, "
            f"and sudo rm {sessionhook.OPENCODE_CONFIG}."
        )
