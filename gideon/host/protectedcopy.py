"""Read the backup target's point-in-time copies and probe their writability."""

import posixpath
import shlex
import subprocess
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Final, Literal, cast

from gideon.host import backupset, report, sshtarget
from gideon.host.site import SiteConfig
from gideon.host.sysio import Host

# E80: starting value, one missed daily copy past the previous night's push;
# corrected by a failed reading on a night the target's own schedule ran.
PROTECTED_MAX_AGE_HOURS: Final = 36
MARKER_NAME: Final = ".gideon-protected-marker"
# Bound each command so a stalled target reads as unreadable.
REMOTE_TIMEOUT_SECONDS: Final = 120

type State = Literal[
    "unset", "ok", "unverified", "unreadable", "no-copy", "stale", "writable"
]
type Attempt = Literal["refused", "succeeded", "not-attempted", "unknown"]

_SENTENCES: Final[dict[State, str]] = {
    "unset": "backup.target.protected_path is unset (docs/runbooks/office-services-setup.md §3)",
    "ok": "the protected copy refused both attempts",
    "stale": (
        f"the newest protected snapshot is older than {PROTECTED_MAX_AGE_HOURS} h; a missed "
        "daily copy, or a long first push that outlasted the copy's hour, reads about 48 h once"
    ),
    "no-copy": "no protected copy holds a complete snapshot yet",
    "unverified": (
        "no copy holding the newest snapshot holds the marker yet, so the removal was not "
        "tried; the target's next copy after a push clears it"
    ),
    "unreadable": "the protected copies could not be read, or a refusal could not be confirmed",
    "writable": "the protected copy is writable by the backup login",
}


@dataclass(frozen=True, slots=True)
class ProtectedVerdict:
    """One reading of the protected copies: labels, counts, ages, and words alone."""

    state: State
    marker_written: bool
    copies: int | None = None
    newest_label: str | None = None
    newest_age_hours: float | None = None
    oldest_label: str | None = None
    oldest_age_days: float | None = None
    create: Attempt | None = None
    remove: Attempt | None = None

    def describe(self, *, judge_age: bool = True) -> str:
        """The state's sentence and the reading's figures, never a name or path."""

        state: State = "ok" if self.state == "stale" and not judge_age else self.state
        parts = [_SENTENCES[state]]
        if self.copies is not None:
            parts.append(f"protected copies: {self.copies}")
        if self.newest_label is not None and self.newest_age_hours is not None:
            parts.append(f"newest {self.newest_label} ({self.newest_age_hours:.1f} h old)")
        if self.oldest_label is not None and self.oldest_age_days is not None:
            parts.append(f"oldest {self.oldest_label} ({self.oldest_age_days:.1f} d old)")
        if self.create is not None:
            parts.append(f"create {self.create}")
        if self.remove is not None:
            parts.append(f"remove {self.remove}")
        if not self.marker_written:
            parts.append("the live marker could not be written")
        return ", ".join(parts)

    def audit_detail(self) -> dict[str, object]:
        """Project the reading into the content-free backup_push row."""

        return {
            "state": self.state,
            "marker_written": self.marker_written,
            "copies": self.copies,
            "newest_label": self.newest_label,
            "newest_age_hours": _rounded(self.newest_age_hours),
            "oldest_label": self.oldest_label,
            "oldest_age_days": _rounded(self.oldest_age_days),
            "create": self.create,
            "remove": self.remove,
        }


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


def protected_unset_sentence() -> str:
    """The shared explanation for an unconfigured protected path."""

    return _SENTENCES["unset"]


def protected_fix(command_path: str) -> str:
    """The one fix line for a failed reading, in the run's command form."""

    return (
        "Check the target's protected copies and their schedule per "
        "docs/runbooks/office-services-setup.md §3, then re-run "
        f"{report.command(command_path)}."
    )


@dataclass(slots=True)
class _Copy:
    name: str = field(repr=False)
    has_marker: bool
    labels: list[str] = field(default_factory=list)


def _marker_script(path: str) -> str:
    marker = shlex.quote(posixpath.join(path, MARKER_NAME))
    return (
        f"marker={marker}\n"
        '[ ! -L "$marker" ] || exit 1\n'
        'if [ ! -e "$marker" ]; then\n'
        '    (umask 077; set -C; : > "$marker") || exit 1\n'
        "fi\n"
        '[ -f "$marker" ] && [ -r "$marker" ] && [ ! -s "$marker" ]'
    )


def _listing_script(path: str) -> str:
    marker = shlex.quote(MARKER_NAME)
    record = shlex.quote(backupset.PUSH_RECORD_NAME)
    return f"""cd {shlex.quote(path)} || exit 1
[ -r . ] && [ -x . ] || exit 1
marker={marker}
record={record}
for copy in ./* ./.[!.]* ./..?*; do
    [ -d "$copy" ] || continue
    [ ! -L "$copy" ] && [ -r "$copy" ] && [ -x "$copy" ] || exit 1
    name=${{copy#./}}
    case "$name" in *[[:cntrl:]]*) exit 1;; esac
    if [ -e "$copy/$marker" ] || [ -L "$copy/$marker" ]; then
        [ -f "$copy/$marker" ] && [ ! -L "$copy/$marker" ] || exit 1
        printf 'copy\\t%s\\t1\\n' "$name"
    else
        printf 'copy\\t%s\\t0\\n' "$name"
    fi
    for directory in "$copy"/* "$copy"/.[!.]* "$copy"/..?*; do
        [ -d "$directory" ] || continue
        label=${{directory##*/}}
        case "$label" in *[[:cntrl:]]*) exit 1;; esac
        if [ -f "$directory/$record" ]; then
            printf 'snapshot\\t%s\\t%s\\t1\\n' "$name" "$label"
        else
            printf 'snapshot\\t%s\\t%s\\t0\\n' "$name" "$label"
        fi
    done
    [ -d "$copy" ] && [ -r "$copy" ] && [ -x "$copy" ] || exit 1
done
[ -r . ] && [ -x . ]"""


def _attempts_script(path: str, *, has_marker: bool) -> str:
    # A fresh name and noclobber keep a successful create away from existing files.
    marker = posixpath.join(path, MARKER_NAME)
    probe = posixpath.join(path, f".gideon-protected-probe-{uuid.uuid4().hex}")
    # Only a permission or read-only error counts as a refusal; any other
    # failure, an I/O error included, is not told apart and reads unknown.
    return f"""copy={shlex.quote(path)}
marker={shlex.quote(marker)}
probe={shlex.quote(probe)}
LC_ALL=C
export LC_ALL
has_marker={int(has_marker)}
readable() {{
    [ -d "$copy" ] && [ ! -L "$copy" ] && [ -r "$copy" ] && [ -x "$copy" ] || return 1
    if [ "$has_marker" = 1 ]; then
        [ -f "$marker" ] && [ ! -L "$marker" ] && [ -r "$marker" ]
    else
        [ ! -e "$marker" ] && [ ! -L "$marker" ]
    fi
}}
refusal() {{
    case "$1" in
        # The reason ends the diagnostic; the path before it is the target's.
        *": Permission denied"|*": Read-only file system"|*": Operation not permitted") return 0 ;;
    esac
    return 1
}}
readable && command -v rm >/dev/null || exit 1
[ ! -e "$probe" ] && [ ! -L "$probe" ] || exit 1
create=unknown
remove=not-attempted
if error=$( (umask 077; set -C; : > "$probe") 2>&1 ); then
    create=succeeded
    if ! rm "$probe" </dev/null 2>/dev/null; then
        printf '%s\\t%s\\n' "$create" "$remove"
        exit 0
    fi
elif refusal "$error" && readable && [ ! -e "$probe" ] && [ ! -L "$probe" ]; then
    create=refused
fi
if [ "$has_marker" = 1 ]; then
    remove=unknown
    if readable; then
        error=$(rm "$marker" </dev/null 2>&1)
        status=$?
        if [ "$status" = 0 ]; then
            remove=succeeded
        elif [ "$status" = 1 ] && refusal "$error" && readable; then
            remove=refused
        fi
    fi
fi
printf '%s\\t%s\\n' "$create" "$remove"
"""


def _name_valid(name: str) -> bool:
    return bool(name) and name.isprintable() and "/" not in name and name not in {".", ".."}


def _parse_listing(stdout: str) -> tuple[_Copy, ...]:
    copies: dict[str, _Copy] = {}
    if not stdout:
        return ()
    for number, line in enumerate(stdout.removesuffix("\n").split("\n"), start=1):
        words = line.split("\t")
        if (
            len(words) == 3
            and words[0] == "copy"
            and _name_valid(words[1])
            and words[1] not in copies
            and words[2] in {"0", "1"}
        ):
            copies[words[1]] = _Copy(words[1], words[2] == "1")
        elif (
            len(words) == 4
            and words[0] == "snapshot"
            and words[1] in copies
            and _name_valid(words[2])
            and words[3] in {"0", "1"}
        ):
            label = words[2]
            # A push only ever names its snapshot by the nightly label.
            if words[3] == "1" and backupset.kind_of(label) is backupset.Kind.NIGHTLY:
                copies[words[1]].labels.append(label)
        else:
            raise ValueError(f"protected copy listing line {number} is malformed")
    return tuple(copies.values())


def _run_remote(io: Host, config: SiteConfig, script: str) -> str | None:
    try:
        result = io.run(
            sshtarget.ssh_argv(config, sshtarget.remote_script(script)),
            timeout=REMOTE_TIMEOUT_SECONDS,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _label_instant(label: str) -> datetime:
    return datetime.strptime(label, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class ProtectedSnapshot:
    """The newest complete snapshot and one copy holding it."""

    state: Literal["unset", "unreadable", "no-copy", "stale", "found"]
    copies: int | None = None
    newest_label: str | None = None
    newest_age_hours: float | None = None
    copy_name: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Selection:
    holders: tuple[_Copy, ...]
    newest_label: str
    newest_age_hours: float
    oldest_label: str
    oldest_age_days: float

    @property
    def stale(self) -> bool:
        return self.newest_age_hours > PROTECTED_MAX_AGE_HOURS


def _select(copies: tuple[_Copy, ...], now: datetime) -> _Selection | None:
    labels = {label for copy in copies for label in copy.labels}
    if not labels:
        return None
    dated_labels = [(_label_instant(label), label) for label in labels]
    oldest_instant, oldest = min(dated_labels)
    newest_instant, newest = max(dated_labels)
    return _Selection(
        tuple(copy for copy in copies if newest in copy.labels),
        newest, (now - newest_instant).total_seconds() / 3600,
        oldest, (now - oldest_instant).total_seconds() / 86400,
    )


def _list_copies(io: Host, config: SiteConfig, path: str) -> tuple[_Copy, ...] | None:
    listing = _run_remote(io, config, _listing_script(path))
    if listing is None:
        return None
    try:
        return _parse_listing(listing)
    except ValueError:
        return None


def read_protected_snapshot(io: Host, config: SiteConfig, *, now: datetime) -> ProtectedSnapshot:
    """List snapshots without writing a marker or probing a copy."""

    path = config.backup.target.protected_path
    if path is None:
        return ProtectedSnapshot("unset")
    copies = _list_copies(io, config, path)
    if copies is None:
        return ProtectedSnapshot("unreadable")
    try:
        selection = _select(copies, now)
    except ValueError:
        return ProtectedSnapshot("unreadable", len(copies))
    if selection is None:
        return ProtectedSnapshot("no-copy", len(copies))
    copy = min(selection.holders, key=lambda copy: copy.name)
    return ProtectedSnapshot(
        "stale" if selection.stale else "found",
        len(copies), selection.newest_label, selection.newest_age_hours, copy.name,
    )


def protected_fetch_source(config: SiteConfig, snapshot: ProtectedSnapshot) -> str:
    """Build the rsync source word for the selected snapshot's contents."""

    target = config.backup.target
    if target.protected_path is None or snapshot.copy_name is None or snapshot.newest_label is None:
        raise ValueError("no protected snapshot selected")
    path = posixpath.join(target.protected_path, snapshot.copy_name, snapshot.newest_label, "")
    return f"{target.user}@{target.host}:{path}"


def _parse_attempts(stdout: str | None, has_marker: bool) -> tuple[Attempt, Attempt]:
    if stdout is not None:
        words = stdout.removesuffix("\n").split("\t")
        create_words = {"refused", "succeeded", "unknown"}
        remove_words = create_words if has_marker else {"not-attempted", "unknown"}
        # A failed cleanup leaves a known successful create and no removal attempt.
        if has_marker and words == ["succeeded", "not-attempted"]:
            return "succeeded", "not-attempted"
        if len(words) == 2 and words[0] in create_words and words[1] in remove_words:
            return cast(Attempt, words[0]), cast(Attempt, words[1])
    return "unknown", "unknown"


def read_protected_copy(io: Host, config: SiteConfig, *, now: datetime) -> ProtectedVerdict:
    """Ensure the live marker exists, then read and probe one protected copy."""

    target = config.backup.target
    marker_written = _run_remote(io, config, _marker_script(target.path)) is not None
    verdict = ProtectedVerdict("unreadable", marker_written)
    protected_path = target.protected_path
    if protected_path is None:
        return replace(verdict, state="unset")

    copies = _list_copies(io, config, protected_path)
    if copies is None:
        return verdict
    verdict = replace(verdict, copies=len(copies))
    try:
        selection = _select(copies, now)
    except ValueError:
        return verdict
    if selection is None:
        return replace(verdict, state="no-copy")

    copy = max(selection.holders, key=lambda copy: copy.has_marker)
    attempts = _run_remote(
        io, config,
        _attempts_script(posixpath.join(protected_path, copy.name), has_marker=copy.has_marker),
    )
    create, remove = _parse_attempts(attempts, copy.has_marker)
    state: State = "unreadable"
    if "succeeded" in (create, remove):
        state = "writable"
    elif create == "refused":
        if remove == "refused":
            state = "stale" if selection.stale else "ok"
        elif remove == "not-attempted":
            state = "unverified"
    return replace(
        verdict,
        state=state,
        newest_label=selection.newest_label,
        newest_age_hours=selection.newest_age_hours,
        oldest_label=selection.oldest_label,
        oldest_age_days=selection.oldest_age_days,
        create=create,
        remove=remove,
    )
