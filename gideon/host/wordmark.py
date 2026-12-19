"""Choose a wordmark that fits a terminal window."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from gideon.host import style

type MarkNumber = Literal[6, 3, 2]

# exempt: the indent and gap between the balance and the name.
_INDENT = "  "
_GAP = "   "

# exempt: wordmark rows stored as the balance column and the joined name.
_MARKS: tuple[tuple[MarkNumber, tuple[tuple[str, str], ...]], ...] = (
    (6, (
        ('       ()        ', ' ██████╗ ██╗██████╗ ███████╗ ██████╗ ███╗   ██╗'),
        ('  ______||______ ', '██╔════╝ ██║██╔══██╗██╔════╝██╔═══██╗████╗  ██║'),
        ('   /\\   ||   /\\  ', '██║  ███╗██║██║  ██║█████╗  ██║   ██║██╔██╗ ██║'),
        ('  /  \\  ||  /  \\ ', '██║   ██║██║██║  ██║██╔══╝  ██║   ██║██║╚██╗██║'),
        (' /____\\ || /____\\', '╚██████╔╝██║██████╔╝███████╗╚██████╔╝██║ ╚████║'),
        ('     ___||___    ', ' ╚═════╝ ╚═╝╚═════╝ ╚══════╝ ╚═════╝ ╚═╝  ╚═══╝'),
    )),
    (3, (
        ('      o      ', '  ____ ___ ____  _____  ___  _   _'),
        (' _____|_____ ', ' / ___|_ _|  _ \\| ____|/ _ \\| \\ | |'),
        ('  /\\  |  /\\  ', '| |  _ | || | | |  _| | | | |  \\| |'),
        (' /__\\ | /__\\ ', '| |_| || || |_| | |___| |_| | |\\  |'),
        ('    __|__    ', ' \\____|___|____/|_____|\\___/|_| \\_|'),
    )),
    (2, (
        (' _____|_____ ', '  ___ ___ ___  ___  ___  _  _'),
        ('  /\\  |  /\\  ', ' / __|_ _|   \\| __|/ _ \\| \\| |'),
        (' /__\\ | /__\\ ', '| (_ || || |) | _|| (_) | .` |'),
        ('    __|__    ', ' \\___|___|___/|___|\\___/|_|\\_|'),
    )),
)


@dataclass(frozen=True, slots=True)
class Mark:
    """The selected wordmark and its drawn rows."""

    number: MarkNumber
    lines: tuple[str, ...]


def pick(columns: int, rows: int, *, can_encode: Callable[[str], bool], colour: bool) -> Mark | None:
    """Draw the largest wordmark that fits the available columns and rows."""

    for number, mark in _MARKS:
        width = max(len(balance) + len(name) for balance, name in mark) + len(_INDENT) + len(_GAP)
        if len(mark) > rows or width > columns:
            continue
        if number == 6 and not can_encode("\n".join(balance + name for balance, name in mark)):
            continue
        return Mark(number, tuple(
            _INDENT
            + style.sgr(balance, style.YELLOW if colour else None)
            + _GAP
            + style.sgr(style.sgr(name, style.CYAN if colour else None), style.BOLD)
            for balance, name in mark
        ))
    return None


def header(version: str, hostname: str | None) -> str:
    """Name the running version and include the host when known."""
    name = f"GIDEON {version}"
    return f"{name} · {hostname}" if hostname else name
