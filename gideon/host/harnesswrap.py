"""Run a fixed harness from the root-owned release tree in an emptied environment."""

import hashlib
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

WRAPPER_HOME: Final = Path("/usr/local/sbin")
RELEASE_COPY: Final = Path("/usr/local/lib/gideon-dev/current")
MARKER: Final = ".gideon-release"
PYTHON: Final = "/usr/bin/python3"
CURRENT: Final = Path("/usr/local/lib/gideon-browser/current")
LAUNCHER: Final = Path("/usr/local/sbin/gideon-browser-launch")
PROGRAM: Final = Path("gideon/host/browserenv.py")
LOCK: Final = Path("tools/browserenv/lock.json")
_ENV_FIX: Final = "Run sudo /usr/local/sbin/gideon-dev-host-provision --only browser-env."
_VERIFY_TIMEOUT: Final = 60
CHILD_ENV: Final = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "GIDEON_SESSION_WRAPPER": "1",
}
_RELEASE_FIX: Final = "Run sudo python3 -m gideon host provision --only dev-wrappers from the checkout."
_RUN_ID: Final = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_COUNT: Final = re.compile(r"[0-9]{1,10}")


@dataclass(frozen=True, slots=True)
class Verb:
    module: str
    entrypoint: Path
    fixed_words: tuple[str, ...]
    switches: frozenset[str] = frozenset()
    valued_flags: Mapping[str, re.Pattern[str]] = field(default_factory=dict)
    slash_flags: frozenset[str] = frozenset()
    repeatable_flags: frozenset[str] = frozenset()
    stdin_flags: frozenset[str] = frozenset()
    passes_stdin: bool = False
    browser: bool = False
    positional: re.Pattern[str] | None = None


_CASE: Final = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_REPEAT: Final = re.compile(r"[0-9]{1,3}")

VERBS: Final = {
    "boards": Verb(
        "tools.boards", Path("tools/boards/__main__.py"), ("--images",),
        switches=frozenset({"--trust-ca"}),
        valued_flags={"--width": re.compile(r"[1-9][0-9]{2,3}")},
        browser=True,
        positional=re.compile(
            "gideon-overview|gideon-backup|gideon-gpu|gideon-retrieval|"
            "gideon-generation|gideon-evaluation|gideon-corpus|gideon-retention"
        ),
    ),
    "engine-verify": Verb("gideon", Path("gideon/__main__.py"), ("engine", "verify")),
    "eval-pair": Verb(
        "gideon", Path("gideon/__main__.py"), ("eval", "pair"),
        valued_flags={"--run": _RUN_ID, "--against": _RUN_ID},
        repeatable_flags=frozenset({"--run", "--against"}), stdin_flags=frozenset({"--assessed"}),
    ),
    "eval-reference": Verb(
        "gideon", Path("gideon/__main__.py"), ("eval", "reference", "--print"),
        valued_flags={"--run": _RUN_ID},
    ),
    "eval-run": Verb(
        "gideon", Path("gideon/__main__.py"), ("eval", "run"),
        switches=frozenset({"--force", "--decision", "--unsigned", "--tuning", "--keep"}),
        valued_flags={
            "--slice": re.compile(r"[a-z0-9-]+"),
            "--kind": re.compile(r"manual|smoke"),
            "--against": _RUN_ID,
            "--width": re.compile(r"[0-9]{1,3}"),
            "--baseline": re.compile(r"off|plan-off|plan-on|rerank-off|floor-0|rescore-off"),
            # The product's retrieval whitelist checks the key and scalar value.
            "--override": re.compile(
                r"[a-z0-9._]+=(?:-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|[A-Za-z0-9._@-]{1,64})"
            ),
            "--thinking-budget": re.compile(r"[0-9]{1,6}|off"),
            "--sampling": re.compile(r"card-thinking@1|card-instruct@1|card-instruct-no-penalty@1"),
            "--instruction": re.compile(r"legal-instruction(?:-[a-z0-9]+){0,4}@[1-9][0-9]{0,2}"),
            "--generation": re.compile(
                r"(caselaw)__corpus-[0-9]{4}-[0-9]{2}-[0-9]{2}__[a-z0-9]+(?:-[a-z0-9]+)*(?:__sample)?"
            ),
        },
        repeatable_flags=frozenset({"--slice", "--override"}), stdin_flags=frozenset({"--ranked", "--assessed"}),
    ),
    "eval-cross-judge": Verb(
        "gideon", Path("gideon/__main__.py"), ("eval", "cross-judge"),
        switches=frozenset({"--rehearsal", "--force", "--close"}),
        valued_flags={
            "--run": _RUN_ID,
            "--judge": re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$"),
            "--self-agreement": re.compile(r"shipped|sampled"),
            "--seed": _COUNT,
        },
        slash_flags=frozenset({"--judge"}),
    ),
    "judgments-holes": Verb(
        "tools.judgments.holegrades", Path("tools/judgments/holegrades.py"), (),
        switches=frozenset({"--force"}),
        valued_flags={
            "--run": _RUN_ID,
            "--prior": re.compile(rf"\A(?:core|{_DIGEST.pattern})\Z"),
            "--seed": _COUNT,
        },
        repeatable_flags=frozenset({"--run"}),
    ),
    "panel-packets": Verb(
        "tools.panel.packets", Path("tools/panel/packets.py"), ("--home",),
        switches=frozenset({"--claims", "--rehearsal"}),
        valued_flags={
            "--run": _RUN_ID,
            "--first-packet": _DIGEST,
            "--reader": re.compile(r"(?:CHU-attorney|TRAD-attorney)-[1-9][0-9]*"),
            "--random": _COUNT,
            "--enriched": _COUNT,
            "--seed": _COUNT,
        },
    ),
    "panel-intake": Verb(
        "tools.panel.intake", Path("tools/panel/intake.py"), (),
        switches=frozenset({"--rehearsal", "--dry-run"}),
        valued_flags={"--packet": _DIGEST}, passes_stdin=True,
    ),
    "turns": Verb(
        "tools.turns", Path("tools/turns/__main__.py"), (),
        switches=frozenset({
            "--service", "--unfiltered", "--no-instruction", "--stream", "--force", "--dry-run", "--answers",
        }),
        valued_flags={
            "--model": re.compile(r"general|legal"),
            "--repeat": _REPEAT,
            "--concurrent": re.compile(r"[0-9]{1,3}"),
            "--case": _CASE,
        },
        repeatable_flags=frozenset({"--case"}), passes_stdin=True,
    ),
    "turns-browser": Verb(
        "tools.turns", Path("tools/turns/__main__.py"), ("--browser", "--images"),
        switches=frozenset({"--force", "--dry-run", "--trust-ca", "--beside"}),
        valued_flags={"--case": _CASE, "--repeat": _REPEAT},
        repeatable_flags=frozenset({"--case"}), passes_stdin=True, browser=True,
    ),
}


def _usage(spec: Verb) -> str:
    flags = [(flag, " <value>") for flag in spec.valued_flags]
    flags.extend((flag, "") for flag in sorted(spec.switches | spec.stdin_flags))
    usage = "".join(f" [{flag}{value}]{'...' if flag in spec.repeatable_flags else ''}" for flag, value in flags)
    return usage + (" [<uid>...]" if spec.positional else "")


def _arguments(spec: Verb, words: Sequence[str]) -> tuple[list[str], bool] | None:
    """Check whole words against the bound verb's grammar."""

    arguments = list(spec.fixed_words)
    seen: set[str] = set()
    passes_stdin = spec.passes_stdin
    remaining = iter(words)
    for word in remaining:
        if "/" in word or (word in seen and word not in spec.repeatable_flags):
            return None
        seen.add(word)
        if word in spec.switches:
            arguments.append(word)
        elif word in spec.valued_flags:
            value = next(remaining, "")
            if not value or value.startswith("-") or ("/" in value and word not in spec.slash_flags):
                return None
            if spec.valued_flags[word].fullmatch(value) is None:
                return None
            arguments.extend((word, value))
        elif word in spec.stdin_flags and not passes_stdin:
            passes_stdin = True
            arguments.extend((word, "-"))
        elif spec.positional is not None and spec.positional.fullmatch(word):
            arguments.append(word)
        else:
            return None
    if spec.passes_stdin:
        arguments.append("-")
    return arguments, passes_stdin


def _trusted(path: Path, kind: Callable[[int], bool], root: int) -> bool:
    info = path.lstat()
    return kind(info.st_mode) and info.st_uid == root and not info.st_mode & 0o022


def _linked_tree(current: Path, pattern: str, root: int) -> Path:
    home = current.parent
    if not _trusted(home, stat.S_ISDIR, root) or not stat.S_ISLNK(current.lstat().st_mode):
        raise ValueError("unsafe home or link")
    name = os.readlink(current).removeprefix(f"{home}/")
    if not re.fullmatch(pattern, name) or not _trusted(home / name, stat.S_ISDIR, root):
        raise ValueError("invalid tree")
    return home / name


def _check_file(copy: Path, entrypoint: Path, root: int) -> None:
    for directory in reversed(entrypoint.parents[:-1]):
        if not _trusted(copy / directory, stat.S_ISDIR, root):
            raise ValueError("invalid release copy")
    if not _trusted(copy / entrypoint, stat.S_ISREG, root):
        raise ValueError("invalid release copy")


def _browser_environment(copy: Path, current: Path, python: str, root: int) -> dict[str, str]:
    lock = copy / LOCK
    digest = hashlib.sha256(lock.read_bytes()).hexdigest()
    directory = _linked_tree(current, rf"env-{digest}-[0-9a-f]{{32}}", root)
    result = subprocess.run(
        [python, "-I", str(copy / PROGRAM), "verify", str(lock), str(directory)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=CHILD_ENV, timeout=_VERIFY_TIMEOUT, check=False,
    )
    if result.returncode != 0:
        raise ValueError("verification failed")
    return {
        **CHILD_ENV,
        "PYTHONPATH": str(directory / "packages"),
        "PLAYWRIGHT_BROWSERS_PATH": str(directory / "browsers"),
        "PLAYWRIGHT_NODEJS_PATH": str(LAUNCHER),
    }


def _empty_stdin() -> None:
    descriptor = os.open(os.devnull, os.O_RDONLY)
    if descriptor == 0:
        os.set_inheritable(0, True)
    else:
        try:
            os.dup2(descriptor, 0)
        finally:
            os.close(descriptor)


def main(
    verb: str, words: Sequence[str], *, release_copy: Path = RELEASE_COPY,
    browser_current: Path = CURRENT,
    python: str = PYTHON, root: int = 0, geteuid: Callable[[], int] = os.geteuid,
    execve: Callable[[str, tuple[str, ...], Mapping[str, str]], object] = os.execve,
) -> int:
    """Check the caller, words and copy before replacing the wrapper process."""

    spec = VERBS.get(verb)
    wrapper = f"gideon-dev-{verb}" if spec is not None else "harnesswrap"
    fix = f"Run sudo {WRAPPER_HOME / wrapper}{_usage(spec) if spec is not None else ''}."

    def refuse(problem: str, fix: str, code: int = 2) -> int:
        print(f"{wrapper}: {problem} Fix: {fix}", file=sys.stderr)
        return code

    if geteuid() != root:
        return refuse("caller is not root.", fix)
    if spec is None:
        return refuse("no supported verb is bound.", _RELEASE_FIX)
    checked = _arguments(spec, words)
    if checked is None:
        return refuse("arguments are outside the permitted grammar.", fix)
    arguments, passes_stdin = checked
    try:
        copy = _linked_tree(release_copy, r"tree-[^/]*", root)
        _check_file(copy, Path(MARKER), root)
        _check_file(copy, spec.entrypoint, root)
        if spec.browser:
            _check_file(copy, PROGRAM, root)
            _check_file(copy, LOCK, root)
        os.chdir(copy)
    except (OSError, ValueError):
        return refuse("the whole release copy is unavailable or unsafe.", _RELEASE_FIX)
    environment = dict(CHILD_ENV)
    if spec.browser:
        try:
            environment = _browser_environment(copy, browser_current, python, root)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return refuse("the browser environment is unavailable or unsafe.", _ENV_FIX)
    try:
        if not passes_stdin:
            _empty_stdin()
        sys.stdout.flush()
        sys.stderr.flush()
        # Exec preserves the signal mask and ignored signals. The new Python installs
        # its own handlers as it would when started directly under sudo.
        execve(python, (python, "-B", "-s", "-m", spec.module, *arguments), environment)
    except OSError:
        return refuse("cannot start the harness.", "Repair the system Python and wrapper's access, then retry.", 1)
    return 0


if __name__ == "__main__" and Path(__file__).name == "harnesswrap.py":
    raise SystemExit(main("", sys.argv[1:]))
