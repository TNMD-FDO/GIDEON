"""Run a fixed harness from the root-owned release tree in an emptied environment."""

import os
import re
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

WRAPPER_HOME: Final = Path("/usr/local/sbin")
RELEASE_COPY: Final = Path("/usr/local/lib/gideon-dev/current")
MARKER: Final = ".gideon-release"
PYTHON: Final = "/usr/bin/python3"
CHILD_ENV: Final = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "GIDEON_SESSION_WRAPPER": "1",
}
_RELEASE_FIX: Final = "Run sudo python3 -m gideon host provision --only dev-wrappers from the checkout."
_RUN_ID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True, slots=True)
class Verb:
    module: str
    entrypoint: Path
    fixed_words: tuple[str, ...]
    switches: frozenset[str] = frozenset()
    valued_flags: Mapping[str, re.Pattern[str]] = field(default_factory=dict)
    repeatable_flags: frozenset[str] = frozenset()
    stdin_flags: frozenset[str] = frozenset()
    passes_stdin: bool = False


VERBS: Final = {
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
        switches=frozenset({"--force", "--decision", "--unsigned", "--tuning"}),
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
    "turns": Verb(
        "tools.turns", Path("tools/turns/__main__.py"), (),
        switches=frozenset({
            "--service", "--unfiltered", "--no-instruction", "--stream", "--force", "--dry-run", "--answers",
        }),
        valued_flags={
            "--model": re.compile(r"general|legal"),
            "--repeat": re.compile(r"[0-9]{1,3}"),
            "--concurrent": re.compile(r"[0-9]{1,3}"),
            "--case": re.compile(r"[A-Za-z0-9_.-]{1,128}"),
        },
        repeatable_flags=frozenset({"--case"}), passes_stdin=True,
    ),
}


def _usage(spec: Verb) -> str:
    flags = [(flag, " <value>") for flag in spec.valued_flags]
    flags.extend((flag, "") for flag in sorted(spec.switches | spec.stdin_flags))
    return "".join(f" [{flag}{value}]{'...' if flag in spec.repeatable_flags else ''}" for flag, value in flags)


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
            if not value or value.startswith("-") or "/" in value or spec.valued_flags[word].fullmatch(value) is None:
                return None
            arguments.extend((word, value))
        elif word in spec.stdin_flags and not passes_stdin:
            passes_stdin = True
            arguments.extend((word, "-"))
        else:
            return None
    if spec.passes_stdin:
        arguments.append("-")
    return arguments, passes_stdin


def _trusted(path: Path, kind: Callable[[int], bool], root: int) -> bool:
    info = path.lstat()
    return kind(info.st_mode) and info.st_uid == root and not info.st_mode & 0o022


def _copy(current: Path, entrypoint: Path, root: int) -> Path:
    home = current.parent
    if not _trusted(home, stat.S_ISDIR, root) or not stat.S_ISLNK(current.lstat().st_mode):
        raise ValueError("invalid release copy")
    name = os.readlink(current).removeprefix(f"{home}/")
    if not name.startswith("tree-") or "/" in name:
        raise ValueError("invalid release copy")
    copy = home / name
    if not _trusted(copy, stat.S_ISDIR, root) or not _trusted(copy / MARKER, stat.S_ISREG, root):
        raise ValueError("invalid release copy")
    for directory in reversed(entrypoint.parents[:-1]):
        if not _trusted(copy / directory, stat.S_ISDIR, root):
            raise ValueError("invalid release copy")
    if not _trusted(copy / entrypoint, stat.S_ISREG, root):
        raise ValueError("invalid release copy")
    return copy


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
        copy = _copy(release_copy, spec.entrypoint, root)
        os.chdir(copy)
    except (OSError, ValueError):
        return refuse("the whole release copy is unavailable or unsafe.", _RELEASE_FIX)
    try:
        if not passes_stdin:
            _empty_stdin()
        sys.stdout.flush()
        sys.stderr.flush()
        # Exec preserves the signal mask and ignored signals. The new Python installs
        # its own handlers as it would when started directly under sudo.
        execve(python, (python, "-B", "-s", "-m", spec.module, *arguments), dict(CHILD_ENV))
    except OSError:
        return refuse("cannot start the harness.", "Repair the system Python and wrapper's access, then retry.", 1)
    return 0


if __name__ == "__main__" and Path(__file__).name == "harnesswrap.py":
    raise SystemExit(main("", sys.argv[1:]))
