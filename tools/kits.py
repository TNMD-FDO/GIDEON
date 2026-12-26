"""Shared helpers for the eval set's kits.

The kits share directory locks, atomic writes, file ownership and pins, SHA-256 validation,
manifest reading, draft and intake refusals, the draft host and output check,
argument parsing, and public opinion links.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, NoReturn, Protocol, TextIO

from gideon.evaluation import evalset
from gideon.host.sysio import BytesHost, LockingHost

OUTPUT_FIX: Final[str] = "Choose an empty output directory outside the checkout, then retry."
_REPORTER_CITE: Final[re.Pattern[str]] = re.compile(r"([0-9]+) (.+) ([0-9]+)")
ORIGINAL_BASE: Final[str] = "https://www.courtlistener.com/c/"


def is_hex(value: object) -> bool:
    """Whether a value is a lowercase hexadecimal SHA-256 digest."""

    return isinstance(value, str) and evalset.SHA256_PATTERN.fullmatch(value) is not None


def read_manifest(
    path: Path,
    *,
    keys: tuple[str, ...],
    format_field: str,
    format_value: int,
    unreadable: Callable[[], Exception],
    not_json: Callable[[], Exception],
    unsupported_format: Callable[[], Exception],
    invalid_shape: Callable[[], Exception],
) -> Mapping[str, Any]:
    """Read a UTF-8 JSON manifest and check its format and ordered keys.

    Each failure raises the refusal its caller builds, so a kit keeps its own
    wording: text that cannot be read, text that is not JSON, a value that is
    not a mapping, a format other than *format_value*, then keys other than
    *keys* in order. The format is held before the keys, so a manifest of
    another format is named as such whatever keys it carries.
    """

    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise unreadable() from error
    try:
        value = json.loads(raw_text)
    except ValueError as error:
        raise not_json() from error
    if not isinstance(value, Mapping):
        raise invalid_shape()
    raw_format = value.get(format_field)
    if type(raw_format) is not int or raw_format != format_value:
        raise unsupported_format()
    if tuple(value) != keys:
        raise invalid_shape()
    return value


def pin_file(path: Path) -> tuple[int, str] | None:
    """Record one file's line count and byte-prefix digest, or its absence."""

    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    return len(raw.splitlines()), hashlib.sha256(raw).hexdigest()


def hold_file(path: Path, pin: tuple[int, str] | None) -> bool:
    """Hold a recorded prefix while allowing complete-line appends."""

    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return pin is None
    if raw and not raw.endswith(b"\n"):
        return False
    if pin is None:
        return True
    count, digest = pin
    lines = raw.splitlines(keepends=True)
    return len(lines) >= count and hashlib.sha256(b"".join(lines[:count])).hexdigest() == digest


def owner_of(path: Path) -> tuple[int, int]:
    """The uid and gid of *path*'s nearest existing directory, which files
    written beneath it under sudo are handed to."""

    anchor = next(item for item in (path, *path.parents) if item.exists())
    status = anchor.stat()
    return status.st_uid, status.st_gid


def make_directory(path: Path, owner: tuple[int, int]) -> None:
    """Create *path* and any missing parents, each handed to *owner*."""

    missing = [item for item in (path, *path.parents) if not item.exists()]
    for item in reversed(missing):
        item.mkdir()
        os.chown(item, *owner)


def write_atomic(
    path: Path, payload: bytes, *, owner: tuple[int, int] | None = None, new_mode: int = 0o644,
) -> None:
    """Replace *path* with *payload* whole, or leave it as it was.

    The file keeps the mode of the one it replaces, or takes *new_mode*, rather
    than the temporary file's 0600; a file holding text only its owner may read
    passes 0600. Under sudo, *owner* hands it back to the person who reads and
    edits it next.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o7777
    except FileNotFoundError:
        mode = new_mode
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fchmod(output.fileno(), mode)
            if owner is not None:
                os.fchown(output.fileno(), *owner)
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class DraftHost(BytesHost, LockingHost, Protocol):
    """The box's record, store, and lock operations a kit's draft uses."""


class DraftError(Exception):
    """One content-free stage refusal and its corrective action."""

    def __init__(self, stage: str, problem: str, fix: str) -> None:
        super().__init__(problem)
        self.stage = stage
        self.problem = problem
        self.fix = fix


def check_output(path: Path, checkout: Path) -> None:
    """Refuse an output outside an empty directory or inside the checkout."""

    try:
        resolved = path.resolve()
        root = checkout.resolve()
    except (OSError, RuntimeError) as error:
        raise DraftError("write", "output path cannot be resolved", OUTPUT_FIX) from error
    if resolved == root or root in resolved.parents:
        raise DraftError("write", "output is inside the checkout", OUTPUT_FIX)
    if path.exists():
        if not path.is_dir():
            raise DraftError("write", "output is not an empty directory", OUTPUT_FIX)
        try:
            if any(path.iterdir()):
                raise DraftError("write", "output directory is not empty", OUTPUT_FIX)
        except OSError as error:
            raise DraftError("write", "output directory cannot be read", OUTPUT_FIX) from error


class IntakeError(Exception):
    """A content-free, located refusal and its fix."""

    def __init__(self, stage: str, problem: str, fix: str) -> None:
        super().__init__(problem)
        self.stage = stage
        self.problem = problem
        self.fix = fix


@contextmanager
def directory_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock across atomic replacements of files in this directory."""

    try:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise IntakeError(
            "lock", f"the directory {path} cannot be opened", "Check the directory and its read permissions, then retry.",
        ) from error
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise IntakeError(
                "lock", f"another intake holds the lock on {path}", "Wait for that intake to finish, then retry.",
            ) from error
        except OSError as error:
            raise IntakeError(
                "lock", f"the directory {path} cannot be locked", "Check directory lock support, then retry.",
            ) from error
        yield
    finally:
        os.close(directory)


class ArgumentParser(argparse.ArgumentParser):
    """Argument parser that writes usage errors to the caller's stream."""

    def __init__(
        self,
        prog: str,
        error_stream: TextIO,
        error_message: str | None = None,
        *,
        description: str | None = None,
    ) -> None:
        super().__init__(prog=prog, description=description)
        self.error_stream = error_stream
        self.error_message = error_message

    def error(self, message: str) -> NoReturn:
        self.print_usage(self.error_stream)
        text = (
            f"{self.prog}: error: {message}"
            if self.error_message is None
            else self.error_message
        )
        self.error_stream.write(f"{text}\n")
        raise SystemExit(2)


def original_link(cites: Sequence[str]) -> str:
    """The public copy of the opinion, found by its first printed reporter cite."""

    for cite in cites:
        found = _REPORTER_CITE.fullmatch(cite)
        if found is not None and "LEXIS" not in found.group(2):
            volume, reporter, page = found.groups()
            return f"{ORIGINAL_BASE}{urllib.parse.quote(reporter)}/{volume}/{page}/"
    return "no printed reporter cite recorded; search the opinion id"
