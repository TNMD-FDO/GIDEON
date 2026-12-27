"""Publish the box's firing page count and read time for the textfile collector."""

from datetime import datetime
from pathlib import Path
from typing import Final

from gideon.host.report import Problem
from gideon.host.sysio import Host
from gideon.status import attention

PAGES: Final = "gideon_needs_attention_pages"
READ_TIME: Final = "gideon_needs_attention_read_time_seconds"
UNREADABLE: Final = -1
FRESHNESS_SECONDS: Final = 180
DIRECTORY: Final = Path("/run/gideon-textfile")
FILE_NAME: Final = "needs-attention.prom"
DIRECTORY_MODE: Final = 0o755
FILE_MODE: Final = 0o644


def metrics(result: tuple[attention.Page, ...] | Problem, now: datetime) -> str:
    """Expose only the count and the Unix time of the read."""
    count = UNREADABLE if isinstance(result, Problem) else attention.firing_count(result)
    return (
        f"# HELP {PAGES} Unsilenced firing pages, or {UNREADABLE} if unreadable.\n"
        f"# TYPE {PAGES} gauge\n"
        f"{PAGES} {count}\n"
        f"# HELP {READ_TIME} Unix time of the page count read.\n"
        f"# TYPE {READ_TIME} gauge\n"
        f"{READ_TIME} {int(now.timestamp())}\n"
    )


def write(host: Host, text: str) -> None:
    """Replace the file whole through a sibling temporary, readable by the exporter's user.

    The directory's mode is set after the make, since a run under a narrow umask would
    otherwise leave a directory the exporter cannot enter until the next reboot.
    """
    host.mkdir(DIRECTORY, mode=DIRECTORY_MODE, exist_ok=True)
    host.chmod(DIRECTORY, DIRECTORY_MODE)
    host.write_text(DIRECTORY / FILE_NAME, text, mode=FILE_MODE)
