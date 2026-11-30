"""Provision the standalone session hook and its managed settings drop-in."""

import json
import stat
from pathlib import Path
from typing import Final

from gideon.host import sessionhook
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
# The harness drops a settings file its user cannot read, so each directory above it is checked.
_SETTINGS_DIRECTORIES: Final = (
    sessionhook.MANAGED_SETTINGS_DIR, str(Path(sessionhook.HOOK_SETTINGS).parent),
)
# exempt: a harness bound on one local process, in seconds.
_HOOK_TIMEOUT: Final = 10
_DROP_IN: Final = json.dumps({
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

# A path, the text it holds (None for a directory), its mode, and its finding.
_Finding = tuple[str, str | None, int, CheckResult | None]


def _directory_check(host: Host, path: str) -> CheckResult | None:
    """Check that a directory above the drop-in is root's and open to every session user."""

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


def _findings(context: ProvisionContext) -> list[_Finding]:
    source = Path(sessionhook.__file__)
    try:
        program_text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise StepFailure(
            f"cannot read the release's session hook source {source}: {exc}",
            "Restore the session hook source in the release checkout, then re-run provision.",
        ) from exc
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
            (sessionhook.HOOK_SETTINGS, _DROP_IN, _SETTINGS_MODE),
        )
    ]
    return directories + files


class SessionHookStep(Step):
    """Install the session fence on the build box."""

    name = "session-hook"
    summary = "install the managed session fence"
    build_box_only = True

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            findings = _findings(context)
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        for disposition in (Disposition.UNFIXABLE, Disposition.DRIFT):
            for _, _, _, result in findings:
                if result is not None and result.disposition is disposition:
                    return result
        return CheckResult(
            Disposition.CONVERGED,
            f"{sessionhook.HOOK_PROGRAM} and {sessionhook.HOOK_SETTINGS} match the release",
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
        # Directories first and the program before the drop-in, so no drop-in names an absent file.
        for path, text, mode, _ in repairs:
            if text is None:
                host.mkdir(path, mode=mode, parents=True, exist_ok=True)
            else:
                host.write_text(path, text, mode=mode)
            host.chmod(path, mode)
            host.chown(path, 0, 0)
        return (
            "The session fence is installed. A person can remove it by running "
            f"sudo rm {sessionhook.HOOK_SETTINGS}."
        )
