"""Operator situations and the start screen rendered from them."""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Final

from gideon.host import logs, tree

_EVERYTHING_ELSE: Final = "Everything else\n  gideon --help, and the start-here card at "
_ROOT_LINE: Final = (
    "Every command runs as root: sudo asks for the password at most once a sitting,\n"
    "how often being the office's policy."
)


@dataclass(frozen=True, slots=True)
class Value:
    """A required argument typed by the operator or selected by number.

    A callable supplies choices on demand. A flag precedes the argument when
    set, and the argument is positional otherwise.
    """

    label: str
    flag: str | None = None
    choices: tuple[str, ...] | Callable[[], tuple[str, ...]] | None = None


@dataclass(frozen=True, slots=True)
class Guard:
    """The word to confirm a command, its effect, and its runbook reference."""

    word: str
    sentence: str
    runbook: str


@dataclass(frozen=True, slots=True)
class Entry:
    """A command path, its display hint, and the arguments it takes."""

    path: str
    hint: str = ""
    fixed_args: tuple[str, ...] = ()
    value: Value | None = None
    guard: Guard | None = None


@dataclass(frozen=True, slots=True)
class Situation:
    """A start-screen heading and the entries under it."""

    heading: str
    entries: tuple[Entry, ...]


def _log_source_names() -> tuple[str, ...]:
    services, units = logs.source_names()
    return (*services, *units)


RESTORE_GUARD: Final = Guard(
    "restore",
    "This replaces live data on the box with data recovered from a backup.",
    "docs/runbooks/backup-restore.md §4",
)
UPGRADE_GUARD: Final = Guard(
    "upgrade",
    "This applies the selected release on the box after securing a pre-upgrade backup.",
    "docs/runbooks/install-upgrade.md §2",
)
ROLLBACK_GUARD: Final = Guard(
    "rollback",
    "This restores the pre-upgrade backup and applies its release on the box.",
    "docs/runbooks/install-upgrade.md §3",
)


# A command that prints other programs' lines, any of which may carry a fix of
# its own, offers a next step only from its own refusal, which begins with its name.
REFUSAL_STEP_COMMANDS: Final = frozenset({"logs"})
TERMINAL_COMMANDS: Final = frozenset({"feedback review"})

SITUATIONS: Final = (
    Situation(
        "An alert email arrived, or something looks wrong",
        (Entry("status"), Entry("logs", "<service>", value=Value("service", choices=_log_source_names))),
    ),
    Situation(
        "A decision is waiting on a person",
        (
            Entry("proposals"),
            Entry("feedback review", "--reviewer <role-id>", value=Value("role ID", flag="--reviewer")),
            Entry("eval candidates", "--out <dir>", value=Value("dir", flag="--out")),
        ),
    ),
    Situation(
        "The site file, a certificate, or the mail relay changed",
        (Entry("apply"), Entry("tls reload"), Entry("alerts test")),
    ),
    Situation(
        "Backups, and going back in time",
        (
            Entry("backup run"),
            Entry("backup push"),
            Entry("backup drill"),
            Entry(
                "restore", "--from staging|target",
                value=Value("source", flag="--from", choices=("staging", "target")),
                guard=RESTORE_GUARD,
            ),
        ),
    ),
    Situation(
        "Upgrade day",
        (
            Entry("upgrade", "<tag>", value=Value("tag"), guard=UPGRADE_GUARD),
            Entry("upgrade", "--rollback", ("--rollback",), guard=ROLLBACK_GUARD),
        ),
    ),
    Situation("After an engine or driver change", (Entry("engine verify"),)),
    Situation("Someone joined or left", (Entry("users reconcile", "--now", ("--now",)),)),
)


def start_screen(tree_root: Path | None = None, *, numbered: bool = False) -> str:
    """Render the situations, the everything-else line, and the root line."""
    root = tree.tree_root() if tree_root is None else tree_root
    numbers = count(1)
    blocks = []
    for situation in SITUATIONS:
        lines = [situation.heading]
        for entry in situation.entries:
            prefix = f"{next(numbers)}. " if numbered else ""
            lines.append(f"  {prefix}gideon {entry.path} {entry.hint}".rstrip())
        blocks.append("\n".join(lines))
    everything_else = f"{_EVERYTHING_ELSE}{root / tree.START_HERE_CARD}"
    return "\n\n".join(["Where to start:", "\n".join([*blocks, everything_else]), _ROOT_LINE])
