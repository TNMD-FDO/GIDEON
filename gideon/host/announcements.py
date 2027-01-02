"""Fixed window, command, model, and kept-turn announcements and their standing set."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Final

from gideon.host import backuplock, servedpins, site, windowrecord
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.host.windowrecord import Window

LEVELS: Final = ("info", "warning", "error", "success")
# An id is printed in rows and refusals, so it is held to this grammar.
ID_PATTERN: Final = re.compile(r"[a-z0-9-]+")
_WINDOW_AHEAD: Final = "This system will be unavailable for maintenance from {start} until {end}."
_WINDOW_UNDER_WAY: Final = "This system is under maintenance and may be unavailable until {end}."
_COMMAND_UNAVAILABLE: Final = "This system is unavailable right now."
_COMMAND_WITH_END: Final = "This system is unavailable right now, and maintenance may continue until {end}."
_MODEL_UNDER_TEST: Final = "Answers are coming from a model under test."
_MODEL_UNDER_TEST_WITH_END: Final = "Answers are coming from a model under test until {end}."
_KEPT_TURNS: Final = (
    "Rating a Legal answer keeps a copy of the answer and the conversation before it, "
    "without your name, "
    "on this server for your office's own staff to review for {interval}, "
    "and removing the rating or deleting the chat removes that copy overnight."
)
_KEPT_TURN_INTERVALS: Final = {
    "60d": "60 days",
    "90d": "90 days",
    "180d": "180 days",
    "1y": "1 year",
}
# exempt: an identifier's length, no measured figure
_MODEL_ID_HASH_LENGTH: Final = 12
WINDOW_NOTE: Final = "The next maintenance window is from {start} until {end}."
NO_WINDOW_NOTE: Final = "No maintenance window is announced."

WEEKDAYS: Final = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
)
MONTHS: Final = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


@dataclass(frozen=True, slots=True)
class Announcement:
    """A fixed plain-text notice with a level and dismissal policy."""

    id: str
    """Use a new id each time an announcement is raised.

    A browser remembers dismissals by id alone and prunes them only at a later
    dismissal.
    """

    level: str
    text: str
    dismissible: bool

    def __post_init__(self) -> None:
        if not ID_PATTERN.fullmatch(self.id):
            raise ValueError(
                f"Announcement {self.id!r} needs a non-empty id of lowercase letters, "
                "digits, and hyphens."
            )
        if self.level not in LEVELS:
            raise ValueError(f"Announcement {self.id!r} needs a level from {', '.join(LEVELS)}.")
        if not self.text:
            raise ValueError(f"Announcement {self.id!r} needs non-empty text.")
        if self.text.splitlines() != [self.text]:
            raise ValueError(f"Announcement {self.id!r} needs text on one line.")
        if any(character in self.text for character in "$\\`*_<[~"):
            raise ValueError(f"Announcement {self.id!r} needs text free of Markdown punctuation.")
        if re.match(r"[#-]|\d+\.", self.text.lstrip()):
            raise ValueError(
                f"Announcement {self.id!r} needs text that starts without a heading or list marker."
            )
        if "://" in self.text:
            raise ValueError(f"Announcement {self.id!r} needs text free of URLs.")


def office_time(instant: datetime, timezone: tzinfo) -> str:
    """Render an instant in office time with fixed English names."""

    local = instant.astimezone(timezone)
    period = "AM" if local.hour < 12 else "PM"
    return (
        f"{WEEKDAYS[local.weekday()]}, {MONTHS[local.month - 1]} {local.day} "
        f"at {local.hour % 12 or 12}:{local.minute:02d} {period}"
    )


def note_line(window: Window | None, timezone: tzinfo) -> str:
    """Return the release note's maintenance window sentence."""

    text = NO_WINDOW_NOTE if window is None else WINDOW_NOTE.format(
        start=office_time(window.starts_at, timezone), end=office_time(window.ends_at, timezone),
    )
    return Announcement("window-note", "info", text, dismissible=False).text


def window_announcements(
    window: Window | None, now: datetime, timezone: tzinfo,
) -> tuple[Announcement, ...]:
    """Return the announcement for a standing window in its current phase."""

    if window is None:
        return ()
    phase = windowrecord.phase(window, now)
    identifier = f"window-{window.key}-{phase}"
    end = office_time(window.ends_at, timezone)
    if phase == "ahead":
        text = _WINDOW_AHEAD.format(start=office_time(window.starts_at, timezone), end=end)
        return (Announcement(identifier, "info", text, dismissible=True),)
    return (Announcement(identifier, "warning", _WINDOW_UNDER_WAY.format(end=end), dismissible=False),)


def command_holder(io: Host) -> backuplock.Holding | Problem:
    """Read the primary announcement lock, falling back to the nested lock if free."""

    try:
        holding = backuplock.held_by(io, lock=backuplock.UNAVAILABLE_LOCK)
        if holding.held:
            return holding
        return backuplock.held_by(io, lock=backuplock.UNAVAILABLE_NESTED_LOCK)
    except (OSError, UnicodeError):
        return Problem(
            "the unavailability announcement locks could not be read.",
            f"Restore access to {backuplock.LOCK_DIR} and {backuplock.LOCK_TABLE}, then retry.",
        )


def command_announcement(
    record: backuplock.Record, window: Window | None, now: datetime, timezone: tzinfo,
) -> Announcement:
    """Render the running command's warning for the current window phase."""

    started = record.started.astimezone(UTC).strftime("%Y%m%dt%H%M%S%fz")
    text = _COMMAND_UNAVAILABLE
    if window is not None and windowrecord.phase(window, now) == "under-way":
        text = _COMMAND_WITH_END.format(end=office_time(window.ends_at, timezone))
    return Announcement(f"unavailable-{started}-{record.pid}", "warning", text, dismissible=False)


def model_announcement(
    pins: tuple[servedpins.ServedPin, ...], window: Window | None, now: datetime, timezone: tzinfo,
) -> Announcement:
    """Render the model-under-test warning for the current window phase."""

    identity = json.dumps([(pin.role, pin.revision) for pin in pins])
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:_MODEL_ID_HASH_LENGTH]
    text = _MODEL_UNDER_TEST
    if window is not None and windowrecord.phase(window, now) == "under-way":
        text = _MODEL_UNDER_TEST_WITH_END.format(end=office_time(window.ends_at, timezone))
    return Announcement(f"model-under-test-{digest}", "warning", text, dismissible=False)


def kept_turn_announcement(kept_turns: str) -> Announcement | None | Problem:
    """Render the disclosure for the site's kept-turn policy."""

    if site.kept_turns_off(kept_turns):
        return None
    interval = _KEPT_TURN_INTERVALS.get(kept_turns)
    if interval is None:
        return Problem(
            "retention.kept_turns has no announcement for its interval.",
            "Correct retention.kept_turns in the site file, then retry.",
        )
    text = _KEPT_TURNS.format(interval=interval)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:_MODEL_ID_HASH_LENGTH]
    return Announcement(f"kept-turn-{digest}", "info", text, dismissible=True)


def standing(
    io: Host, rendered_dir: PathLike, *, holder: backuplock.Holding | Problem,
    now: datetime, timezone: tzinfo, kept_turns: str, timeout: float | None = None,
    install_home: PathLike = servedpins.INSTALL_HOME,
) -> tuple[Announcement, ...] | Problem:
    """Read announcements from the command holder, window, served pins, and kept-turn policy."""

    if isinstance(holder, Problem):
        return holder
    event = windowrecord.newest(io, rendered_dir, timeout=timeout)
    if isinstance(event, Problem):
        return event
    window = windowrecord.standing_window(event, now)
    kept = kept_turn_announcement(kept_turns)
    if isinstance(kept, Problem):
        return kept
    disclosure = () if kept is None else (kept,)
    if holder.record is None:
        desired = window_announcements(window, now, timezone)
        if holder.held:
            return (*desired, *disclosure)
        pins = servedpins.differing_pins(io, rendered_dir, install_home=install_home)
        if isinstance(pins, Problem):
            return pins
        if not pins:
            return (*desired, *disclosure)
        return (*desired, model_announcement(pins, window, now, timezone), *disclosure)
    command = command_announcement(holder.record, window, now, timezone)
    if window is not None and windowrecord.phase(window, now) == "under-way":
        return (command, *disclosure)
    return (command, *window_announcements(window, now, timezone), *disclosure)
