"""Install fixed session wrappers, a root-owned copy of the signed tag's whole tree, and signed tags' acceptance."""

import contextlib
import shlex
import stat
import subprocess
import unicodedata
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from os import stat_result
from pathlib import Path
from types import ModuleType
from typing import Final, Literal, cast

from gideon.host import (
    acceptancewrap,
    boxstate,
    harnesswrap,
    releasetag,
    report,
    siblingtree,
)
from gideon.host.releasetag import MARKER
from gideon.host.steps import (
    CheckResult,
    Disposition,
    ProvisionContext,
    Step,
    StepFailure,
    owned_file_check,
)
from gideon.host.steps.command import INSTALL_HOME, home_refusals
from gideon.host.sysio import Host, LstatHost

SNAPSHOT_HOME: Final = Path("/usr/local/lib/gideon-dev")
WRAPPER_HOME: Final = Path("/usr/local/sbin")
_MODE: Final = 0o755
_PATH: Final = "/usr/sbin:/usr/bin:/sbin:/bin"
_WRAPPER_FIX: Final = "Run sudo python3 -m gideon host provision --only dev-wrappers from the checkout."
LOCK_PATHS: Final = ("/run/gideon/backup.lock", "/run/gideon/engine.lock", "/run/gideon/corpus.lock")
LOCK_RECORD_LIMIT: Final = 4096  # exempt: the bounded record read shared with the lock lister
_HEADER: Final = "# Owned by gideon host provision, which rewrites it at every run: an edit does not survive.\n"


@dataclass(frozen=True, slots=True)
class WrapperSpec:
    name: str
    purpose: str
    command: tuple[str, ...]
    grammar: Literal[
        "tables-read", "window-show", "logs", "locks", "ci-up", "ci-smoke", "ci-down", "ci-turns", "ci-eval-run", "ci-sample-build", "ci-program", "status",
        "apply", "render-diff", "host-provision", "upgrade",
        "journal-starts", "nightly-rows", "containers", "log-counts", "nightly-stop", "nightly-start",
        "rendered",
        "engine-verify", "eval-pair", "eval-reference", "eval-run", "eval-cross-judge", "panel-packets", "panel-intake",
        "judgments-holes", "turns", "boards", "turns-browser",
        "acceptance",
    ]
    passes_stdin: bool
    tree: Literal["copy", "install-home"] = "copy"
    requires_session_guard: bool = False


# A test holds these two lists to the rendered timers: read a new timer's code before adding its job.
_LISTED_JOBS: Final = {
    "users-reconcile": "Frontend user and knowledge-base ids, roles, counts, dates, directory accounts and site groups.",
    "backup-drill-retry": "Last drill state, unit names, times and the lock holder's command and pid.",
    "eval-nightly": "Suite and case ids, verdicts, counts, figures, hashes and public corpus ids.",
    "eval-weekly": "Suite and case ids, verdicts, counts, figures, hashes and public corpus ids.",
    "upstream-watch": "Public source names, dates and counts.",
    "archive-push": "Public corpus and model paths, hosts and counts.",
    "retention-sweep": "Counts and states.",
    "announcements-sync": "Banner ids, states, times and the administrator's validated banner slug.",
    "attention-count": "States alone.",
    "matters-switch": "Generation ids, states, binding, fill and job counts, room figures, times and a lock holder's command.",
}
_COUNTED_JOBS: Final = ("backup", "backup-drill", "backup-verify", "proposals-tally")
_COUNTED_REFUSAL: Final = (
    "gideon-dev-logs: a requested job is available as counts only. "
    f"Fix: Run sudo {WRAPPER_HOME / 'gideon-dev-log-counts'} NAME [NAME ...] --since TIME."
)

WRAPPERS: Final = (
    WrapperSpec("gideon-dev-tables-read", "read tables as the session reader", ("tables", "read"), "tables-read", True),
    WrapperSpec("gideon-dev-window-show", "read the maintenance window", ("window", "show"), "window-show", False),
    WrapperSpec("gideon-dev-logs", "listed scheduled job and sibling log reader", ("logs",), "logs", False),
    WrapperSpec("gideon-dev-locks", "read bounded lock records", (), "locks", False),
    WrapperSpec("gideon-dev-ci-up", "converge the CI sibling", (), "ci-up", False),
    WrapperSpec("gideon-dev-ci-smoke", "smoke the CI sibling", (), "ci-smoke", False),
    WrapperSpec("gideon-dev-ci-down", "tear down the CI sibling", (), "ci-down", False),
    WrapperSpec("gideon-dev-ci-turns", "run turn cases on the CI sibling", (), "ci-turns", True),
    WrapperSpec("gideon-dev-ci-eval-run", "run evaluation slices on the CI sibling", (), "ci-eval-run", True),
    WrapperSpec("gideon-dev-ci-sample-build", "build and optionally promote the CI sibling sample", (), "ci-sample-build", False),
    WrapperSpec("gideon-dev-ci-program", "run a program in a CI sibling service", (), "ci-program", True),
    WrapperSpec("gideon-dev-status", "read the installed release's box status", ("status",), "status", False,
                tree="install-home"),
    WrapperSpec("gideon-dev-apply", "converge the installed release", ("apply",), "apply", False,
                tree="install-home", requires_session_guard=True),
    WrapperSpec("gideon-dev-render-diff", "show changes to the rendered configuration", ("render", "--diff"),
                "render-diff", False, tree="install-home"),
    WrapperSpec("gideon-dev-host-provision", "provision the host", ("host", "provision"), "host-provision", False,
                tree="install-home", requires_session_guard=True),
    WrapperSpec("gideon-dev-upgrade", "upgrade to a signed release tag", ("upgrade",), "upgrade", False,
                tree="install-home", requires_session_guard=True),
    WrapperSpec("gideon-dev-journal-starts", "read recent supported command starts", (), "journal-starts", False),
    WrapperSpec("gideon-dev-nightly-rows", "read the nightly suite rows and verdict counts", (), "nightly-rows", False),
    WrapperSpec("gideon-dev-containers", "read the state of a Compose project's containers", (), "containers", False),
    WrapperSpec("gideon-dev-log-counts", "count log lines for production services and counted jobs", (), "log-counts", False),
    WrapperSpec("gideon-dev-nightly-stop", "stop the nightly timer until a bounded return time", (), "nightly-stop", False),
    WrapperSpec("gideon-dev-nightly-start", "start the nightly timer and clear its return", (), "nightly-start", False),
    WrapperSpec("gideon-dev-rendered", "read rendered units, record agreement and sibling source mounts", (), "rendered", False),
    WrapperSpec("gideon-dev-engine-verify", "verify the production engine", ("engine", "verify"), "engine-verify", False),
    WrapperSpec("gideon-dev-eval-pair", "compare recorded evaluation runs", ("eval", "pair"), "eval-pair", True),
    WrapperSpec("gideon-dev-eval-reference", "print reference files from a recorded run", ("eval", "reference", "--print"),
                "eval-reference", False),
    WrapperSpec("gideon-dev-eval-run", "run production evaluation slices", ("eval", "run"), "eval-run", True),
    WrapperSpec("gideon-dev-eval-cross-judge", "grade or close a kept evaluation run", ("eval", "cross-judge"),
                "eval-cross-judge", False),
    WrapperSpec("gideon-dev-judgments-holes", "grade recorded judgments runs' top-ten holes", (), "judgments-holes", False),
    WrapperSpec("gideon-dev-panel-packets", "build a panel packet from a kept run", (), "panel-packets", False),
    WrapperSpec("gideon-dev-panel-intake", "read panel grades or verdicts from standard input", (), "panel-intake", True),
    WrapperSpec("gideon-dev-turns", "run production turn cases", (), "turns", True),
    WrapperSpec("gideon-dev-boards", "check production Grafana boards", (), "boards", False),
    WrapperSpec("gideon-dev-turns-browser", "run production browser turn cases", (), "turns-browser", True),
    WrapperSpec("gideon-dev-acceptance", "run acceptance on a signed release tag or a worktree commit", (), "acceptance", False),
)


@dataclass(frozen=True, slots=True)
class _Program:
    modules: tuple[ModuleType, ...]
    entry: str
    verb: str | None
    kind: str


_PROGRAMS: Final = {
    "ci-up": _Program((siblingtree,), "main", "up", "sibling"),
    "ci-smoke": _Program((siblingtree,), "main", "smoke", "sibling"),
    "ci-down": _Program((siblingtree,), "main", "down", "sibling"),
    "ci-turns": _Program((siblingtree,), "main", "turns", "sibling"),
    "ci-eval-run": _Program((siblingtree,), "main", "eval-run", "sibling"),
    "ci-sample-build": _Program((siblingtree,), "main", "sample-build", "sibling"),
    "ci-program": _Program((siblingtree,), "main", "program", "sibling"),
    "journal-starts": _Program((boxstate,), "main", "journal-starts", "box-state"),
    "nightly-rows": _Program((boxstate,), "main", "nightly-rows", "box-state"),
    "containers": _Program((boxstate,), "main", "containers", "box-state"),
    "log-counts": _Program((boxstate,), "main", "log-counts", "box-state"),
    "nightly-stop": _Program((boxstate,), "main", "nightly-stop", "box-state"),
    "nightly-start": _Program((boxstate,), "main", "nightly-start", "box-state"),
    "rendered": _Program((boxstate,), "main", "rendered", "box-state"),
    "engine-verify": _Program((harnesswrap,), "main", "engine-verify", "harness"),
    "eval-pair": _Program((harnesswrap,), "main", "eval-pair", "harness"),
    "eval-reference": _Program((harnesswrap,), "main", "eval-reference", "harness"),
    "eval-run": _Program((harnesswrap,), "main", "eval-run", "harness"),
    "eval-cross-judge": _Program((harnesswrap,), "main", "eval-cross-judge", "harness"),
    "judgments-holes": _Program((harnesswrap,), "main", "judgments-holes", "harness"),
    "panel-packets": _Program((harnesswrap,), "main", "panel-packets", "harness"),
    "panel-intake": _Program((harnesswrap,), "main", "panel-intake", "harness"),
    "turns": _Program((harnesswrap,), "main", "turns", "harness"),
    "boards": _Program((harnesswrap,), "main", "boards", "harness"),
    "turns-browser": _Program((harnesswrap,), "main", "turns-browser", "harness"),
    "acceptance": _Program((siblingtree, acceptancewrap), "acceptance", None, "acceptance"),
}
_NO_WORDS: Final = ('[ "$#" -eq 0 ]', "")
_GRAMMARS: Final = {
    "tables-read": ('''\
check_arguments() {
    while [ "$#" -gt 0 ]; do
        [ "$#" -ge 2 ] && [ "$1" = --set ] || return 1
        case "$2" in
            -*) return 1 ;;
            *=*) ;;
            *) return 1 ;;
        esac
        shift 2
    done
    return 0
}
check_arguments "$@"''', " [--set NAME=VALUE ...]"),
    "window-show": ('[ "$#" -eq 0 ] || { [ "$#" -eq 1 ] && [ "$1" = --note ]; }', " [--note]"),
    "status": _NO_WORDS,
    "apply": _NO_WORDS,
    "render-diff": _NO_WORDS,
    "host-provision": ('''\
check_arguments() {
    only=no; dry_run=no; list=no
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --only)
                [ "$only" = no ] && [ "$#" -ge 2 ] || return 1
                case "$2" in ''|-*|*[!abcdefghijklmnopqrstuvwxyz0123456789-]*) return 1 ;; esac
                only=yes
                shift ;;
            --dry-run) [ "$dry_run" = no ] || return 1; dry_run=yes ;;
            --list) [ "$list" = no ] || return 1; list=yes ;;
            *) return 1 ;;
        esac
        shift
    done
    return 0
}
check_arguments "$@"''', " [--only STEP] [--dry-run] [--list]"),
    "upgrade": ('''\
check_arguments() {
    [ "$#" -eq 1 ] || return 1
    case "$1" in v*) ;; *) return 1 ;; esac
    tag=${1#v}
    core=${tag%%-*}
    case "$core" in *.*.*) ;; *) return 1 ;; esac
    major=${core%%.*}
    rest=${core#*.}
    minor=${rest%%.*}
    patch=${rest#*.}
    for part in "$major" "$minor" "$patch"; do
        case "$part" in ''|*[!0123456789]*|0[0123456789]*) return 1 ;; esac
    done
    [ "$tag" != "$core" ] || return 0
    prerelease=${tag#*-}
    while :; do
        identifier=${prerelease%%.*}
        case "$identifier" in
            ''|*[!0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-]*) return 1 ;;
            *[!0123456789]*) ;;
            0[0123456789]*) return 1 ;;
        esac
        [ "$identifier" != "$prerelease" ] || return 0
        prerelease=${prerelease#*.}
    done
}
check_arguments "$@"''', " TAG"),
    "logs": ('''\
check_arguments() {
    [ "$#" -gt 0 ] || return 1
    case "$1" in -*) return 1 ;; esac
    scheduled=yes; counted=no
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -*) break ;;
            ''|*/*) return 1 ;;
        esac
        @SCHEDULED@
        shift
    done
    since=no; grep=no; sibling=no
    while [ "$#" -gt 0 ]; do
        [ "$#" -ge 2 ] || return 1
        case "$2" in ''|-*) return 1 ;; esac
        case "$1" in
            --since) [ "$since" = no ] || return 1; since=yes ;;
            --grep) [ "$grep" = no ] || return 1; grep=yes ;;
            --stack) [ "$sibling" = no ] && [ "$2" = ci ] || return 1; sibling=yes ;;
            *) return 1 ;;
        esac
        shift 2
    done
    if [ "$sibling" = no ] && [ "$counted" = yes ]; then
        printf '%s\\n' ''' + shlex.quote(_COUNTED_REFUSAL) + ''' >&2
        exit 2
    fi
    [ "$sibling" = yes ] || [ "$scheduled" = yes ]
}
check_arguments "$@"''', " NAME [NAME ...] [--since WORD] [--grep WORD] [--stack ci]"),
}


def _scheduled_check() -> str:
    listed = "|".join(map(shlex.quote, _LISTED_JOBS))
    counted = "|".join(map(shlex.quote, _COUNTED_JOBS))
    return f'case "$1" in {listed}) ;; {counted}) counted=yes ;; *) scheduled=no ;; esac'


def _boxstate_facts(verb: str) -> boxstate.Facts:
    """Build only the release facts used by the bound box-state verb."""

    if verb == "nightly-rows":
        from gideon.host.render.systemd import NIGHTLY_SERVICE_UNIT

        return {"nightly_service": NIGHTLY_SERVICE_UNIT}
    if verb in {"nightly-stop", "nightly-start"}:
        from gideon.host.render.systemd import NightlyTimerArtifact

        return {"nightly_timer": Path(NightlyTimerArtifact.relative_path).name}
    if verb == "rendered":
        from gideon.host.render.api import API_MOUNT_TARGET
        from gideon.host.render.command import (
            _APPLIED_NAME,
            _MANIFEST_NAME,
            _RENDERED_DIR,
        )
        from gideon.host.render.stackroots import CI_ROOT
        from gideon.host.render.systemd import NightlyServiceArtifact

        return {
            "rendered_root": _RENDERED_DIR,
            "units_dir": Path(NightlyServiceArtifact.relative_path).parent.name,
            "manifest_name": _MANIFEST_NAME,
            "applied_name": _APPLIED_NAME,
            "sibling_compose": str(Path(CI_ROOT) / "compose.yaml"),
            "source_mount_target": API_MOUNT_TARGET,
        }
    if verb == "containers":
        from gideon.host.render.ci import CI_PROJECT
        from gideon.host.render.compose import PROJECT_NAME

        return {"production_project": PROJECT_NAME, "ci_project": CI_PROJECT}
    if verb == "log-counts":
        from gideon.host.logs import _unit_match_groups, source_names
        from gideon.host.render.compose import container_name

        services, units = source_names()
        job_matches: dict[str, tuple[str, ...]] = {}
        for name in _COUNTED_JOBS:
            words: list[str] = []
            for unit in units[name]:
                for group in _unit_match_groups(unit):
                    if words:
                        words.append("+")
                    words.extend(f"{field}={value}" for field, value in group)
            job_matches[name] = tuple(words)
        return {
            "service_containers": {name: container_name(name) for name in services},
            "job_matches": job_matches,
        }
    if verb != "journal-starts":
        raise ValueError("no facts defined for the box-state verb")
    wrapper_runs: dict[str, tuple[str, ...]] = {}
    for spec in WRAPPERS:
        if spec.command:
            wrapper_runs[spec.name] = ("-m", "gideon", *spec.command)
        elif spec.grammar in _PROGRAMS:
            program = _PROGRAMS[spec.grammar]
            if program.verb is None:
                continue
            if program.modules == (siblingtree,):
                wrapper_runs[spec.name] = ("-m", "tools.cistack", program.verb)
            elif program.modules == (harnesswrap,) and spec.name in boxstate.TURN_WRAPPERS:
                harness = harnesswrap.VERBS[program.verb]
                wrapper_runs[spec.name] = ("-m", harness.module, *harness.fixed_words)
    return {"wrapper_runs": wrapper_runs}


def locks_text(spec: WrapperSpec, *, paths: tuple[str, ...] = LOCK_PATHS) -> str:
    """Build the isolated reader of the fixed lock files."""

    fix = f"Run sudo {WRAPPER_HOME / spec.name}."
    return f'''#!/usr/bin/python3 -I
{_HEADER}import json
import os
import sys


def refuse(problem, fix, code):
    print(f"{spec.name}: {{problem}} Fix: {{fix}}", file=sys.stderr)
    raise SystemExit(code)


if os.geteuid() != 0:
    refuse("caller is not root.", {fix!r}, 2)
if len(sys.argv) != 1:
    refuse("arguments are outside the permitted grammar.", {fix!r}, 2)

documents = []
for path in {paths!r}:
    try:
        with open(path, "rb") as stream:
            info = os.fstat(stream.fileno())
            text = stream.read({LOCK_RECORD_LIMIT}).decode("utf-8", "replace")
    except FileNotFoundError:
        document = {{"path": path, "missing": True}}
    except OSError:
        refuse(f"cannot read {{path}}.", f"Repair read access to {{path}}, then run sudo {WRAPPER_HOME / spec.name}.", 1)
    else:
        document = {{"path": path, "major": os.major(info.st_dev),
                    "minor": os.minor(info.st_dev), "inode": info.st_ino, "text": text}}
    documents.append(document)
for document in documents:
    print(json.dumps(document))
'''


def wrapper_text(
    spec: WrapperSpec, *, copy: Path = SNAPSHOT_HOME / "current", id_tool: Path = Path("/usr/bin/id"),
    env_tool: Path = Path("/usr/bin/env"), python: Path = Path("/usr/bin/python3"),
    grep_tool: Path = Path("/usr/bin/grep"),
) -> str:
    """Build the standalone text for one fixed wrapper."""

    if spec.grammar == "locks":
        return locks_text(spec)
    if spec.grammar in _PROGRAMS:
        program = _PROGRAMS[spec.grammar]
        sources = []
        for module in program.modules:
            source = module.__file__
            try:
                if source is None:
                    raise OSError("missing program source")
                sources.append(Path(source).read_text(encoding="utf-8").rstrip())
            except (OSError, UnicodeError) as exc:
                raise StepFailure(
                    f"cannot read the release's {program.kind} wrapper source {source or module.__name__}",
                    f"Restore the {program.kind} wrapper source in the release checkout, then re-run provision.",
                ) from exc
        call_arguments = ["sys.argv[1:]"]
        if program.verb is not None:
            call_arguments.insert(0, repr(program.verb))
            if program.modules == (boxstate,):
                call_arguments.append(repr(_boxstate_facts(program.verb)))
        text = "\n".join(sources)
        return f"#!/usr/bin/python3 -I\n{_HEADER}{text}\nraise SystemExit({program.entry}({', '.join(call_arguments)}))\n"

    def refuse(problem: str, fix: str) -> str:
        return f"{{ printf '%s\\n' {shlex.quote(f'{spec.name}: {problem} Fix: {fix}')} >&2; exit 2; }}"

    invocation = ""
    if spec.tree == "install-home":
        tree = INSTALL_HOME
        missing_refusal, enter_refusal = home_refusals(tree)
        missing = refuse(*missing_refusal)
        enter = refuse(*enter_refusal)
        invocation = f"{report.GIDEON_SESSION_WRAPPER}=1 "
    else:
        tree = copy
        missing = refuse(f"the release copy at {copy} is unavailable.", _WRAPPER_FIX)
        enter = missing
    root = refuse("caller is not root.", f"Run sudo {WRAPPER_HOME / spec.name}.")
    grammar, usage = _GRAMMARS[spec.grammar]
    if spec.grammar == "logs":
        grammar = grammar.replace("@SCHEDULED@", _scheduled_check())
    arguments = refuse("arguments are outside the permitted grammar.", f"Run sudo {WRAPPER_HOME / spec.name}{usage}.")
    guard = ""
    if spec.requires_session_guard:
        guard_path = shlex.quote(str(tree / "gideon/host/report.py"))
        guard_refusal = refuse(
            "cannot confirm the print-once secret guard in the installed release.",
            f"The box administrator must run {report.command(shlex.join(spec.command), force_installed=True)}{usage} directly.",
        )
        guard = (
            f"[ -f {guard_path} ] && [ -r {guard_path} ] && "
            f"{shlex.quote(str(grep_tool))} -F -q -- {shlex.quote(report.GIDEON_SESSION_WRAPPER)} "
            f"{guard_path} 2>/dev/null || {guard_refusal}\n"
        )
    input_redirect = "" if spec.passes_stdin else " </dev/null"
    # The variables repeat -B and -s for the fresh interpreters a run starts, as upgrade's children are.
    return (
        "#!/bin/sh\n"
        f"{_HEADER}"
        f"export PATH={shlex.quote(_PATH)}\n"
        f'if ! uid=$({shlex.quote(str(id_tool))} -u) || [ "$uid" != 0 ]; then {root}; fi\n'
        f"{grammar} || {arguments}\n"
        f"[ -f {shlex.quote(str(tree / 'gideon/__main__.py'))} ] || {missing}\n"
        f"cd {shlex.quote(str(tree))} || {enter}\n"
        f"{guard}"
        f"exec {shlex.quote(str(env_tool))} -i PATH={_PATH} HOME=/root LANG=C.UTF-8 "
        f"PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1 {invocation}"
        f'{shlex.quote(str(python))} -B -s -m gideon {shlex.join(spec.command)} "$@"{input_redirect}\n'
    )


def _fix(action: str) -> str:
    return f"{action}, then re-run {report.command('host provision --only dev-wrappers')}."


def _release(host: Host) -> tuple[releasetag.CheckoutOwner, str, str]:
    owner = releasetag.checkout_owner(host, INSTALL_HOME)
    if isinstance(owner, str):
        raise StepFailure(owner, _fix(f"Restore the checkout at {INSTALL_HOME} with a resolvable owner"))
    head = releasetag.tag_at_head(host, INSTALL_HOME, owner)
    tag_fix = _fix(f"Repair Git access and check out exactly one signed release tag in {INSTALL_HOME} as {owner.name}")
    if isinstance(head, str):
        raise StepFailure(head, tag_fix)
    if head.tag is None:
        raise StepFailure(f"{INSTALL_HOME} is not at an annotated release tag", tag_fix)
    clean = releasetag.tracked_clean(host, INSTALL_HOME, owner)
    if isinstance(clean, str):
        raise StepFailure(clean, _fix(f"Repair Git status in {INSTALL_HOME} as {owner.name}"))
    if not clean:
        raise StepFailure("tracked checkout is dirty", _fix(f"Commit or stash the tracked changes in {INSTALL_HOME} as {owner.name}"))
    signature = releasetag.verify_tag(host, INSTALL_HOME, owner, head.tag)
    if signature.status != "verified":
        fix = tag_fix
        if signature.status == "missing-signers":
            fix = _fix(f"Restore {INSTALL_HOME / releasetag.RELEASE_SIGNERS} from the installed release")
        elif signature.status == "unavailable":
            fix = _fix(f"Repair the signature verifier in {INSTALL_HOME} as {owner.name}")
        raise StepFailure(f"cannot verify {head.tag}: {signature.detail}", fix)
    return owner, head.tag, head.commit


def _lstat(host: LstatHost, path: Path) -> stat_result | None:
    try:
        return host.lstat(path)
    except FileNotFoundError:
        return None


def _root_mode(details: stat_result, mode: int) -> bool:
    return (details.st_uid, details.st_gid, stat.S_IMODE(details.st_mode)) == (0, 0, mode)


# Each entry point must be a regular file in a real directory.
_ENTRYPOINTS: Final = (
    Path("gideon/__main__.py"), Path("tools/cistack/__main__.py"), Path("tools/turns/__main__.py"),
    Path("tools/boards/__main__.py"), Path("gideon/host/browserenv.py"), Path("tools/browserenv/lock.json"),
    Path("tools/panel/packets.py"), Path("tools/panel/intake.py"),
)


def _has_entrypoint(host: LstatHost, copy: Path) -> bool:
    for entrypoint in _ENTRYPOINTS:
        for directory in reversed(entrypoint.parents[:-1]):
            details = _lstat(host, copy / directory)
            if details is None or not stat.S_ISDIR(details.st_mode):
                return False
        details = _lstat(host, copy / entrypoint)
        if details is None or not stat.S_ISREG(details.st_mode):
            return False
    return True


def _closed_to_others(host: Host, copy: Path) -> bool:
    """Whether the copy is only files and directories that are root's and that only root can write."""

    # A release ships no link, and one could lead a root reader to a file outside the copy.
    return not _run(host, ("/usr/bin/find", str(copy), "(", "!", "-type", "f", "!", "-type", "d", "-o",
                           "!", "-uid", "0", "-o", "!", "-gid", "0", "-o", "-perm", "/022", ")", "-print", "-quit"))


@dataclass(frozen=True, slots=True)
class _State:
    owner: releasetag.CheckoutOwner
    tag: str
    commit: str
    home_drift: bool
    current: Path | None
    copy_drift: bool
    leftovers: tuple[Path, ...]
    repairs: tuple[tuple[Path, str, CheckResult], ...]


def _success(result: subprocess.CompletedProcess[str], command: str) -> None:
    if result.returncode != 0:
        raise StepFailure(f"{command} failed: {report.command_detail(result)}", _fix(f"Correct the {command} failure"))


def _run(host: Host, arguments: Sequence[str]) -> str:
    result = host.run(arguments)
    _success(result, Path(arguments[0]).name)
    return result.stdout


def _inspect(host: LstatHost) -> _State:
    owner, tag, commit = _release(host)
    home = _lstat(host, SNAPSHOT_HOME)
    foreign_fix = _fix(f"Inspect {SNAPSHOT_HOME} and move foreign entries out by hand")
    if home is not None and not stat.S_ISDIR(home.st_mode):
        raise StepFailure(f"{SNAPSHOT_HOME} is not a real directory", foreign_fix)
    directories: dict[Path, stat_result] = {}
    current = SNAPSHOT_HOME / "current"
    target = None
    for name in sorted(host.listdir(SNAPSHOT_HOME)) if home is not None else ():
        path = SNAPSHOT_HOME / name
        details = host.lstat(path)
        if stat.S_ISDIR(details.st_mode):
            directories[path] = details
        elif path == current and stat.S_ISLNK(details.st_mode):
            link = _run(host, ("/usr/bin/readlink", "--", str(path))).removesuffix("\n")
            name = link.removeprefix(f"{SNAPSHOT_HOME}/")
            if name not in {"", ".", ".."} and "/" not in name:
                target = SNAPSHOT_HOME / name
        else:
            raise StepFailure(f"foreign entry {path}", foreign_fix)
    if target not in directories:
        target = None
    copy_drift = True
    if target is not None and target.name.startswith("tree-") and _root_mode(directories[target], _MODE):
        marker = _lstat(host, target / MARKER)
        if marker is not None and stat.S_ISREG(marker.st_mode) and _root_mode(marker, 0o644):
            with contextlib.suppress(FileNotFoundError, UnicodeError):
                copy_drift = (host.read_text(target / MARKER) != f"{tag}\n{commit}\n"
                              or not _has_entrypoint(host, target) or not _closed_to_others(host, target))
    repairs = []
    for spec in WRAPPERS:
        path = WRAPPER_HOME / spec.name
        text = wrapper_text(spec)
        fix = _fix(f"Repair {path}")
        wrapper = _lstat(host, path)
        finding: CheckResult | None
        if wrapper is not None and stat.S_ISLNK(wrapper.st_mode):
            finding = CheckResult(Disposition.DRIFT, f"{path} is a link", fix)
        elif wrapper is not None and not stat.S_ISREG(wrapper.st_mode):
            raise StepFailure(f"{path} is not a regular file", fix)
        else:
            finding = owned_file_check(host, path, text, _MODE, fix, kind="wrapper")
        if finding is not None:
            if finding.disposition is Disposition.UNFIXABLE:
                raise StepFailure(finding.detail, finding.fix)
            repairs.append((path, text, finding))
    return _State(owner, tag, commit, home is None or not _root_mode(home, _MODE), target, copy_drift,
                  tuple(path for path in directories if path != target), tuple(repairs))


def _remove_directory(host: LstatHost, path: Path) -> None:
    if path.parent != SNAPSHOT_HOME or not stat.S_ISDIR(host.lstat(path).st_mode):
        raise StepFailure(f"refusing to remove {path}", _fix(f"Inspect {SNAPSHOT_HOME} by hand"))
    _run(host, ("/usr/bin/rm", "-rf", "--", str(path)))


def _git(host: Host, cwd: Path, words: Sequence[str], *, index: Path | None = None, bounded: bool = False) -> str:
    env = dict(releasetag.ROOT_GIT_ENV)
    # The staging fetch would start a detached maintenance run that still writes
    # in the private repository while the staging directory is removed.
    env.update(siblingtree.NO_AUTO_MAINTENANCE)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    argv = ["/usr/bin/git", *words]
    if bounded:
        limit = releasetag.MAX_BUNDLE_BYTES
        argv = ["/usr/bin/prlimit", f"--fsize={limit}:{limit}", "--", *argv]
    result = host.run(argv, cwd=cwd, env=env)
    # The subcommand is the first word that is neither an option nor its setting.
    _success(result, f"git {next(word for word in words if not word.startswith('-') and '=' not in word)}")
    return result.stdout


def _verify_tag(host: Host, repository: Path, state: _State, ref: str) -> None:
    fix = _fix(f"Restore the verified release at {INSTALL_HOME}")
    if _git(host, repository, ("cat-file", "-t", ref)).strip() != "tag":
        raise StepFailure("release tag is not an annotated tag", fix)
    contents = _git(host, repository, ("for-each-ref", "--format=%(tag)%00%(contents:signature)", ref))
    name, separator, signature = contents.partition("\0")
    if not separator or name != state.tag:
        raise StepFailure("the annotated tag name differs from the requested tag", fix)
    if not signature.startswith("-----BEGIN SSH SIGNATURE-----\n"):
        raise StepFailure("the release tag has no SSH signature", fix)
    _git(host, repository, ("-c", f"gpg.ssh.allowedSignersFile={INSTALL_HOME / releasetag.RELEASE_SIGNERS}",
                            "verify-tag", state.tag))
    if _git(host, repository, ("rev-parse", "--verify", f"{ref}^{{commit}}")).strip() != state.commit:
        raise StepFailure("the bundled tag does not name the installed release commit", fix)


def _tag_files(host: Host, repository: Path, index: Path, commit: str) -> set[Path]:
    fix = _fix(f"Repair the release at {INSTALL_HOME}")
    _git(host, repository, ("read-tree", commit), index=index)
    listing = _git(host, repository, ("ls-files", "--stage", "-z"), index=index)
    if listing and not listing.endswith("\0"):
        raise StepFailure("release tag's index listing is malformed", fix)
    files: set[Path] = set()
    for entry in listing.split("\0")[:-1]:
        metadata, separator, name = entry.partition("\t")
        fields = metadata.split()
        path = Path(name)
        # Host.run translates carriage returns into newlines. Refuse control characters
        # in either form so that every path retains its name from the index.
        if (not separator or len(fields) != 3 or fields[0] not in {"100644", "100755"} or fields[2] != "0"
                or not releasetag.COMMIT_RE.fullmatch(fields[1]) or not path.parts or path.is_absolute()
                or path.as_posix() != name or ".." in path.parts or ".git" in path.parts
                or path.parts[0] == MARKER or any(unicodedata.category(char) == "Cc" for char in name)
                or path in files):
            raise StepFailure("release tag tracks an unsafe entry or the reserved marker", fix)
        files.add(path)
    if not files.issuperset(_ENTRYPOINTS):
        raise StepFailure("release tag lacks a required entry point", fix)
    return files


def _tag_tree(host: LstatHost, copy: Path, files: set[Path]) -> None:
    """Check the written tree contains exactly the tracked regular files and their directories."""

    fix = _fix(f"Repair the release at {INSTALL_HOME}")
    directories = {parent for file in files for parent in file.parents}
    pending = [Path(".")]
    seen = set()
    while pending:
        relative = pending.pop()
        path = copy / relative
        info = host.lstat(path)
        if relative in directories and stat.S_ISDIR(info.st_mode):
            pending.extend(relative / name for name in host.listdir(path))
        elif relative in files and stat.S_ISREG(info.st_mode):
            seen.add(relative)
        else:
            raise StepFailure("release tree holds an unsafe or untracked entry", fix)
    if seen != files:
        raise StepFailure("release tree is missing a tracked entry", fix)


def _export(host: LstatHost, state: _State) -> None:
    nonce = uuid.uuid4().hex
    staging = SNAPSHOT_HOME / f".export-{nonce}"
    copy = SNAPSHOT_HOME / f"tree-{nonce}"
    host.mkdir(staging, mode=0o700)
    try:
        host.chmod(staging, 0o700)
        bundle = staging / "bundle"
        ref = f"refs/tags/{state.tag}"
        _success(releasetag.bundle_tag(host, INSTALL_HOME, state.owner, state.tag, bundle), "git bundle")
        heads = _git(host, staging, ("bundle", "list-heads", str(bundle))).split()
        if len(heads) != 2 or heads[1] != ref or not releasetag.COMMIT_RE.fullmatch(heads[0]):
            raise StepFailure("release tag bundle does not name exactly the requested ref",
                              _fix(f"Restore the verified release at {INSTALL_HOME}"))
        object_format = "sha1" if len(heads[0]) == 40 else "sha256"
        repository = staging / "repository"
        _git(host, staging, ("init", "--bare", f"--object-format={object_format}", "--template=", str(repository)))
        _git(host, repository, ("-c", "transfer.fsckObjects=true", "-c", "fetch.unpackLimit=1", "-c", "transfer.unpackLimit=1",
                                "fetch", "--no-tags", "--no-recurse-submodules", str(bundle), f"{ref}:{ref}"), bounded=True)
        _verify_tag(host, repository, state, ref)
        index = staging / "index"
        files = _tag_files(host, repository, index, state.commit)
        host.mkdir(copy, mode=0o700)
        _git(host, repository, (f"--work-tree={copy}", "checkout-index", "--all", f"--prefix={copy}/"), index=index)
        _tag_tree(host, copy, files)
        _run(host, ("/usr/bin/chown", "-hR", "-P", "root:root", "--", str(copy)))
        _run(host, ("/usr/bin/chmod", "-R", "u=rwX,go=rX", "--", str(copy)))
        if not _closed_to_others(host, copy):
            raise StepFailure("release tree holds a link or an entry that is not root's alone",
                              _fix(f"Repair the release at {INSTALL_HOME}"))
    finally:
        _remove_directory(host, staging)
    # Finish staging cleanup before publishing. The temporary link disappears from
    # the unpublished tree at the rename, which is the last operation of the export.
    link = copy / f".current-{nonce}"
    _run(host, ("/usr/bin/ln", "-s", "--", copy.name, str(link)))
    host.write_text(copy / MARKER, f"{state.tag}\n{state.commit}\n", mode=0o644)
    host.chown(copy / MARKER, 0, 0)
    _run(host, ("/usr/bin/mv", "-T", "--", str(link), str(SNAPSHOT_HOME / "current")))


class DevWrappersStep(Step):
    name = "dev-wrappers"
    summary = "install fixed session wrappers, a root-owned copy of the signed tag's whole tree, and signed tags' acceptance"
    build_box_only = True
    requires = ("session-hook",)

    def check(self, context: ProvisionContext) -> CheckResult:
        try:
            state = _inspect(cast(LstatHost, context.host))
        except StepFailure as exc:
            return CheckResult(Disposition.UNFIXABLE, exc.detail, exc.fix)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            return CheckResult(Disposition.UNFIXABLE, f"cannot inspect the wrappers: {exc}",
                               _fix(f"Repair access to {SNAPSHOT_HOME} and {WRAPPER_HOME}"))
        fix = f"Run {report.command('host provision --only dev-wrappers')}."
        if state.home_drift:
            return CheckResult(Disposition.DRIFT, f"{SNAPSHOT_HOME} is missing or has incorrect ownership or mode", fix)
        if state.copy_drift:
            return CheckResult(Disposition.DRIFT, f"{SNAPSHOT_HOME}/current does not name a valid copy of {state.tag}", fix)
        if state.leftovers:
            return CheckResult(Disposition.DRIFT, f"leftover directory {state.leftovers[0]}", fix)
        if state.repairs:
            return state.repairs[0][2]
        return CheckResult(Disposition.CONVERGED, f"{state.tag} and its wrappers match the release", "")

    def apply(self, context: ProvisionContext) -> str | None:
        host = cast(LstatHost, context.host)
        try:
            state = _inspect(host)
            if not (state.home_drift or state.copy_drift or state.leftovers or state.repairs):
                return None
            if state.home_drift:
                host.mkdir(SNAPSHOT_HOME, mode=_MODE, parents=True, exist_ok=True)
                host.chown(SNAPSHOT_HOME, 0, 0)
                host.chmod(SNAPSHOT_HOME, _MODE)
            for path in state.leftovers:
                _remove_directory(host, path)
            if state.copy_drift:
                _export(host, state)
            for path, text, _ in state.repairs:
                host.mkdir(path.parent, mode=_MODE, parents=True, exist_ok=True)
                host.write_text(path, text, mode=_MODE)
                host.chmod(path, _MODE)
                host.chown(path, 0, 0)
            if state.copy_drift and state.current is not None:
                _remove_directory(host, state.current)
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise StepFailure(f"cannot install the wrappers: {exc}",
                              _fix(f"Repair access to {SNAPSHOT_HOME} and {WRAPPER_HOME} and the failed tool")) from exc
        return f"Installed release {state.tag} for the wrappers in {WRAPPER_HOME}."
