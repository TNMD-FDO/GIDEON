"""Detect agent harnesses in the calling process's Linux ancestry.

The harness's environment markers are not read: sudo resets them, and a
tmux server started from a session hands them to every pane a person later
types in. The name the kernel reports for each ancestor survives both.

Its limit: a person with root, or a session that drives another terminal's
keys, acts outside what this process tree shows, as the session hook's own
fence does. The walk matches whole names as the kernel reports them, so it
can miss a renamed program or a custom daemon named by OPENCODE_PTY_BIN
with no server or client above it. When the server has exited, the daemon's
name identifies the session.
"""

import os

from gideon.host.sysio import Host

# From OpenCode v2.6.7 source, not observed in a running session.
OPENCODE_NAMES = frozenset(
    {
        "opencode",  # client
        "opencode.exe",  # server
        "opencode-pty",  # process daemon
        ".opencode-wrapp",  # Nix wrapper truncated to 15 bytes by the kernel
        "opencode2",  # legacy client alias
        "opencode-cli",  # desktop app's server
    }
)
HARNESS_NAMES = frozenset({"claude", "codex"}) | OPENCODE_NAMES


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
