"""Provision the build box's locked browser driver and headless shell."""

import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

from gideon.host import browserenv, egress, report
from gideon.host.steps import (
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    StepFailure,
    apt_install,
    devaccount,
    owned_file_check,
    package_installed,
    temporary_wgetrc,
    wget_argv,
)
from gideon.host.sysio import Host, LockingHost, LstatHost, ReadBytesHost

ACCOUNT: Final = "gideon-browser"
HOME: Final = Path("/var/lib") / ACCOUNT
SHELL: Final = "/usr/sbin/nologin"
ENV_HOME: Final = Path("/usr/local/lib") / ACCOUNT
CURRENT: Final = ENV_HOME / "current"
FETCH: Final = ENV_HOME / "fetch"
SEAT_LOCK: Final = ENV_HOME / "seat.lock"
SESSION_RECORD: Final = ENV_HOME / "grafana-session"
RUN_HOME: Final = Path("/run") / ACCOUNT
RUN_VARIABLE: Final = "GIDEON_BROWSER_RUN"
LAUNCHER: Final = Path("/usr/local/sbin/gideon-browser-launch")
LOCK: Final = Path(__file__).parents[3] / "tools/browserenv/lock.json"
PROGRAM: Final = Path(browserenv.__file__)
PYTHON: Final = "/usr/bin/python3"
_TAG: Final = [PYTHON, "-I", "-c", "import sys; print(sys.implementation.cache_tag.replace('cpython-', 'cp'))"]
_GENERATE: Final = "Run .venv/bin/python -m tools.browserenv on the build box and release the corrected lock."
_ENV_NAME: Final = re.compile(r"env-([0-9a-f]{64})-[0-9a-f]{32}")

# Playwright driver/package/lib/coreBundle.js, nativeDeps.ts, chromium.
PACKAGES: Final = {
    "26.04": (
        "libasound2t64", "libatk-bridge2.0-0t64", "libatk1.0-0t64", "libatspi2.0-0t64",
        "libcairo2", "libcups2t64", "libdbus-1-3", "libdrm2", "libgbm1", "libglib2.0-0t64",
        "libnspr4", "libnss3", "libpango-1.0-0", "libx11-6", "libxcb1", "libxcomposite1",
        "libxdamage1", "libxext6", "libxfixes3", "libxkbcommon0", "libxrandr2", "libnss3-tools",
    ),
}

LAUNCHER_TEXT: Final = f"""#!/bin/sh
set -eu
export PATH=/usr/bin:/bin
[ "$(id -u)" = 0 ] || exit 2
[ "$#" = 2 ] && [ "$2" = run-driver ] || exit 2
case "$1" in */cli.js|cli.js) ;; *) exit 2 ;; esac
run=${{{RUN_VARIABLE}:-}}
case "$run" in {RUN_HOME}/*) ;; *) exit 2 ;; esac
case "${{run#{RUN_HOME}/}}" in ''|.|..|*/*) exit 2 ;; esac
[ ! -L {RUN_HOME} ] && [ "$(stat -c %u:%g:%a {RUN_HOME})" = 0:0:755 ] || exit 2
[ -d "$run" ] && [ ! -L "$run" ] && [ "$(stat -c %U:%a "$run")" = {ACCOUNT}:700 ] || exit 2
driver={CURRENT}/packages/playwright/driver
exec /usr/bin/setpriv --reuid={ACCOUNT} --regid={ACCOUNT} --clear-groups --no-new-privs \\
    /usr/bin/env -i PATH="$PATH" HOME={HOME} TMPDIR="$run" PLAYWRIGHT_BROWSERS_PATH={CURRENT}/browsers \\
    "$driver/node" "$driver/package/cli.js" run-driver
"""


def _fix() -> str:
    return f"Run {report.command('host provision --only browser-env')}."


def _drift(detail: str) -> CheckResult:
    return CheckResult(Disposition.DRIFT, detail, _fix())


def _run(host: Host, argv: list[str]) -> str:
    result = host.run(argv)
    if result.returncode:
        raise StepFailure(f"{argv[0]} exited {result.returncode}", _fix())
    return result.stdout


def _lock(context: ProvisionContext) -> browserenv.Lock:
    try:
        lock = browserenv.parse_lock(cast(ReadBytesHost, context.host).read_bytes(LOCK))
    except (ValueError, OSError, RecursionError) as error:
        raise StepFailure("browser lock is unreadable or malformed", _GENERATE) from error
    tag = context.host.run(_TAG)
    if tag.returncode:
        raise StepFailure(f"cannot read the system Python tag (exit {tag.returncode})",
                          f"Repair {PYTHON}. {_GENERATE}")
    if tag.stdout.strip() != lock.python:
        raise StepFailure("system Python does not match the browser lock", _GENERATE)
    if context.lock.os_lts not in PACKAGES:
        raise StepFailure("no browser packages for the host lock's LTS", _GENERATE)
    return lock


def _lstat(host: Host, path: Path) -> os.stat_result | None:
    try:
        return cast(LstatHost, host).lstat(path)
    except FileNotFoundError:
        return None


def _directory_drift(host: Host, path: Path) -> bool:
    details = _lstat(host, path)
    if details is None:
        return True
    if not stat.S_ISDIR(details.st_mode):
        raise StepFailure(f"{path} is not a directory", f"Restore {path} as a root-owned directory. {_fix()}")
    return details.st_uid != 0 or details.st_gid != 0 or stat.S_IMODE(details.st_mode) != 0o755


def _directory(host: Host, path: Path) -> None:
    host.mkdir(path, mode=0o755, exist_ok=True)
    host.chown(path, 0, 0)
    host.chmod(path, 0o755)


def _inventory(host: Host) -> tuple[str, list[Path]]:
    """Only direct children in the step's namespace may ever be removed."""
    target = ""
    directories: list[Path] = []
    if _lstat(host, ENV_HOME) is None:
        return target, directories
    for name in host.listdir(ENV_HOME):
        path = ENV_HOME / name
        details = cast(LstatHost, host).lstat(path)
        if path == CURRENT and stat.S_ISLNK(details.st_mode):
            link = _run(host, ["/usr/bin/readlink", "--", str(path)]).removesuffix("\n")
            target = link.removeprefix(f"{ENV_HOME}/")
        elif path in (SEAT_LOCK, SESSION_RECORD) and stat.S_ISREG(details.st_mode):
            continue
        elif (path == FETCH or name.startswith("env-")) and stat.S_ISDIR(details.st_mode):
            directories.append(path)
        else:
            raise StepFailure("foreign entry in the browser environment home",
                              f"Inspect and move the foreign entry by hand. {_fix()}")
    return target, directories


def _child(host: Host, verb: str, *paths: Path) -> bool:
    result = host.run([PYTHON, "-I", str(PROGRAM), verb, str(LOCK), *map(str, paths)])
    if result.returncode == 1 and verb == "verify":
        return False
    if result.returncode:
        raise StepFailure(f"browser {verb} exited {result.returncode}", _fix())
    return True


def _generations(target: str, directories: list[Path]) -> tuple[Path | None, list[Path]]:
    previous = next((path for path in directories if path != FETCH and path.name == target), None)
    return previous, [path for path in directories if path != previous]


@dataclass
class _Plan:
    lock: browserenv.Lock
    account: devaccount.AccountState
    packages: list[str]
    finding: CheckResult


def _inspect(context: ProvisionContext) -> _Plan:
    host = context.host
    lock = _lock(context)
    store_drift = _directory_drift(host, ENV_HOME)
    target, directories = _inventory(host)
    account = devaccount.inspect_account(context, ACCOUNT, HOME, SHELL)
    devaccount.inspect_wall(host, ACCOUNT, account)
    packages = [name for name in PACKAGES[context.lock.os_lts] if not package_installed(context, name)]
    if account.missing_tools:
        packages.append("acl")
    if packages:
        account.findings.insert(0, _drift(f"missing browser packages: {', '.join(packages)}"))
    if _directory_drift(host, HOME):
        account.home_drift = True
        account.findings.append(_drift("browser home needs root ownership and mode 0755"))
    if host.exists(Path("/var/lib/systemd/linger") / ACCOUNT):
        account.linger_drift = True
        account.findings.append(_drift("browser lingering is enabled"))
    if store_drift:
        account.findings.append(_drift("browser environment home needs root ownership and mode 0755"))

    previous, leftovers = _generations(target, directories)
    match = _ENV_NAME.fullmatch(target)
    if account.findings:
        finding = account.findings[0]
    elif previous is None or match is None or match[1] != lock.digest:
        finding = _drift("current does not name an environment for this lock")
    elif not _child(host, "verify", previous):
        finding = _drift("browser verification refused")
    elif leftovers:
        finding = _drift("browser environment has leftovers")
    else:
        launcher = _lstat(host, LAUNCHER)
        if launcher is not None and (not stat.S_ISREG(launcher.st_mode) or launcher.st_nlink != 1):
            finding = _drift("browser launcher must be a regular file with one link")
        else:
            finding = owned_file_check(host, LAUNCHER, LAUNCHER_TEXT, 0o755, _fix(), kind="launcher") or CheckResult(
                Disposition.CONVERGED, f"{len(lock.files)} browser files verified", "",
            )
    return _Plan(lock, account, packages, finding)


def _fetch(context: ProvisionContext, lock: browserenv.Lock) -> None:
    from gideon.host.checks.network import PROBE_TIMEOUT_SECONDS, probe_verdict

    host = context.host
    loaded = egress.load_egress_allowlist(egress.default_egress_path(), host=host)
    group = loaded.allowlist.group("browser-tools") if loaded.allowlist else None
    if not group or not group.hosts:
        raise StepFailure("browser-tools is unavailable in config/egress.yaml", egress.ALLOWLIST_FIX)
    allowed = {entry.host for entry in group.hosts}
    for archive in lock.archives:
        if urlsplit(archive.url).hostname not in allowed:
            raise StepFailure("archive outside the browser-tools allowlist", egress.ALLOWLIST_FIX)

    with temporary_wgetrc(host, command=report.command("host provision --only browser-env")) as wgetrc:
        if not wgetrc.ok:
            raise StepFailure(wgetrc.problem or "proxy credentials unavailable", wgetrc.fix)
        for entry in group.hosts:
            argv = wget_argv(context, "/dev/null", entry.probe_url)
            argv[1:1] = [
                "--tries=1", "-S", f"--connect-timeout={PROBE_TIMEOUT_SECONDS}",
                f"--read-timeout={PROBE_TIMEOUT_SECONDS}",
            ]
            try:
                result = host.run(wgetrc.prefix(argv))
            except (OSError, subprocess.SubprocessError) as exc:
                raise StepFailure(f"cannot probe {entry.host}", f"Repair wget and config/egress.yaml. {_fix()}") from exc
            if result.returncode in (126, 127):
                raise StepFailure(f"wget cannot probe {entry.host} (exit {result.returncode})",
                                  f"Repair wget and config/egress.yaml. {_fix()}")
            if probe_verdict(result.returncode, result.stderr, entry.expect) is not None:
                raise StepFailure(f"unreachable browser-tools host {entry.host}",
                                  f"Allow the host listed in config/egress.yaml. {_fix()}")
        host.mkdir(FETCH, mode=0o700)
        for archive in lock.archives:
            path = FETCH / archive.name
            _run(host, wgetrc.prefix(wget_argv(context, str(path), archive.url)))
            if host.stat(path).st_size != archive.size:
                raise StepFailure(f"browser archive size mismatch: {archive.name}", _fix())
            fields = _run(host, ["sha256sum", str(path)]).split(maxsplit=1)
            if len(fields) != 2 or fields[0].lower() != archive.sha256:
                raise StepFailure(f"browser archive checksum mismatch: {archive.name}", _fix())


def _remove(host: Host, path: Path) -> None:
    if path.parent != ENV_HOME or not stat.S_ISDIR(cast(LstatHost, host).lstat(path).st_mode):
        raise StepFailure("unsafe browser directory removal", _fix())
    _run(host, ["/usr/bin/rm", "-rf", "--", str(path)])


def _install(context: ProvisionContext, plan: _Plan) -> None:
    host = context.host
    state = plan.account
    if plan.packages:
        apt_install(context, plan.packages)
    if state.create:
        _run(host, ["groupadd", "--gid", str(state.gid), ACCOUNT])
        _run(host, ["useradd", "--uid", str(state.uid), "--gid", str(state.gid),
                    "--home-dir", str(HOME), "--no-create-home", "--shell", SHELL,
                    "--key", "SUB_UID_COUNT=0", "--key", "SUB_GID_COUNT=0", ACCOUNT])
    devaccount.secure_account(host, ACCOUNT, state)
    if state.home_drift:
        _directory(host, HOME)
    if state.linger_drift:
        _run(host, ["loginctl", "disable-linger", ACCOUNT])
    devaccount.repair_wall(host, ACCOUNT, state)
    _directory(host, ENV_HOME)
    # Browser runs hold the seat's lock, so a build that holds it too never removes
    # the generation a run is using or another build's fetch. It is taken only once
    # the home is root's, and the generations are read again under it.
    locking = cast(LockingHost, host)
    if locking.take_lock(SEAT_LOCK, f"{os.getpid()}\n") is not None:
        raise StepFailure("the browser seat is busy",
                          f"Wait for the browser run or the other provision to finish. {_fix()}")
    try:
        previous, leftovers = _generations(*_inventory(host))
        for path in leftovers:
            _remove(host, path)
        _fetch(context, plan.lock)
        destination = ENV_HOME / plan.lock.directory_name()
        _child(host, "unpack", FETCH, destination)
        if not _child(host, "verify", destination):
            raise StepFailure("new browser environment failed verification", _fix())
        # Stage the link inside the private fetch directory on the same filesystem.
        link = FETCH / "current"
        _run(host, ["/usr/bin/ln", "-s", "--", destination.name, str(link)])
        _run(host, ["/usr/bin/mv", "-Tf", "--", str(link), str(CURRENT)])
        host.write_text(LAUNCHER, LAUNCHER_TEXT, mode=0o755)
        if previous is not None:
            _remove(host, previous)
        _remove(host, FETCH)
    finally:
        locking.release_lock(SEAT_LOCK)


class BrowserEnvStep(Step):
    """Build and verify the build box's isolated browser environment."""

    name = "browser-env"
    summary = "provision the browser account, locked environment and launcher"
    build_box_only = True
    requires = ("session-hook", "disk-layout", "secrets-dirs")

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            return _inspect(context).finding
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            return CheckResult(Disposition.UNFIXABLE, f"cannot inspect browser environment: {exc}", _fix())

    def apply(self, context: ProvisionContext) -> str | None:
        try:
            plan = _inspect(context)
            if plan.finding.disposition == Disposition.CONVERGED:
                return None
            if plan.finding.disposition == Disposition.UNFIXABLE:
                raise StepFailure(plan.finding.detail, plan.finding.fix)
            _install(context, plan)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise StepFailure("cannot install the browser environment", _fix()) from exc
        return f"Verified {len(plan.lock.files)} browser files."
