"""Detect agent harnesses in the calling process's Linux ancestry.

The harness's environment markers are not read: sudo resets them, and a
tmux server started from a session hands them to every pane a person later
types in. The name the kernel reports for each ancestor survives both.

Its limit: a person with root, or a session that drives another terminal's
keys, acts outside what this process tree shows, as the session hook's own
fence does.
"""

import os

from gideon.host.sysio import Host

HARNESS_NAMES = frozenset({"claude", "codex"})


def in_agent_session(host: Host, *, parent_pid: int | None = None) -> bool:
    """Check the ancestors and treat an unreadable process as an agent session."""

    pid = os.getppid() if parent_pid is None else parent_pid
    seen: set[int] = set()
    while pid:
        if pid < 0 or pid in seen:
            return True
        seen.add(pid)
        try:
            proc_stat = host.read_text(f"/proc/{pid}/stat")
            reported_pid, opening, rest = proc_stat.partition(" (")
            # The command name can contain spaces and closing parentheses.
            name, closing, fields = rest.rpartition(") ")
            if reported_pid != str(pid) or not opening or not closing:
                return True
            _, parent, *_ = fields.split()
            pid = int(parent)
        except (OSError, ValueError):
            return True
        if name in HARNESS_NAMES:
            return True
    return False
