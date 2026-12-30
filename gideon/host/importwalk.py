"""Enumerate a pinned production folder and stream its regular files into the store."""

import errno
import hashlib
import os
import re
import stat
import struct
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import (
    PathLike,
    StreamingBytesHost,
    WalkDirectory,
    WalkEntry,
    WalkFile,
    WalkHost,
)

IMPORT_HOME: Final = Path("/data/import")
# exempt: the production name admits only the date and sequence fields in the record.
NAME_SHAPE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{2}")
# E75 starting value: each original meets the extraction hook's upload limit.
SIZE_LIMIT_BYTES: Final = 200 * 1024 * 1024
# exempt: bound a single displayed path in the list.
MAX_PATH_CHARS: Final = 4096
# exempt: the size of one bounded file read.
READ_PIECE_BYTES: Final = 64 * 1024


class ImportHost(WalkHost, StreamingBytesHost, Protocol):
    """The pinned source and the store that receives its bytes."""


@dataclass(frozen=True, slots=True)
class Entry:
    relative: bytes = field(repr=False)
    path_key: str
    path: str = field(repr=False)
    size: int
    mtime_ns: int
    device: int
    inode: int
    mount_id: int | None
    reason: str | None

    @property
    def bytes_to_store(self) -> int:
        return self.size if self.reason is None else 0


@dataclass(frozen=True, slots=True)
class Result:
    entry: Entry
    sha256: str | None
    reason: str | None


def check_wall(host: WalkHost, home: PathLike, name: str) -> Path | Problem:
    """Check the root-only home before looking up the production. A drive may supply its own mode."""

    if not NAME_SHAPE.fullmatch(name):
        return Problem("the production name is invalid.", "Use YYYY-MM-DD-NN with digits and hyphens only.")
    root = Path(home)
    fix = cas.provision_fix()
    try:
        info = host.lstat(root)
    except FileNotFoundError:
        return Problem("the import home is missing.", fix)
    except OSError:
        return Problem("cannot inspect the import home.", fix)
    if stat.S_ISLNK(info.st_mode):
        return Problem("the import home is a symbolic link.", fix)
    if not stat.S_ISDIR(info.st_mode):
        return Problem("the import home is not a directory.", fix)
    if info.st_uid != 0:
        return Problem("root must own the import home.", fix)
    if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        return Problem("the import home grants group or other permissions.", fix)
    try:
        acl = host.access_acl(root)
    except OSError:
        return Problem("cannot check the import home's access control list.", fix)
    if acl is not None and acl != _mode_acl(info.st_mode):
        return Problem(
            "the import home has an extended access control list.",
            "Remove the import home's extended entries with setfacl -b as root, then retry.",
        )

    folder = root / name
    retry = "Place a real production directory under the import home, then retry."
    try:
        source = host.lstat(folder)
    except FileNotFoundError:
        return Problem("the production folder is missing.", retry)
    except OSError:
        return Problem("cannot inspect the production folder.", "Check the folder's permissions, then retry.")
    if stat.S_ISLNK(source.st_mode):
        return Problem("the production folder is a symbolic link.", retry)
    if not stat.S_ISDIR(source.st_mode):
        return Problem("the production folder is not a directory.", retry)
    return folder


def _mode_acl(mode: int) -> bytes:
    """Linux POSIX ACL version 2 with just the mode's owner, owning group and other."""

    # The wall has already ruled out every group and other bit. Each of these
    # three tags carries the undefined id, unlike a named user or group.
    return struct.pack(
        "<IHHIHHIHHI", 2,
        0x01, (mode & stat.S_IRWXU) >> 6, 0xFFFFFFFF,
        0x04, 0, 0xFFFFFFFF,
        0x20, 0, 0xFFFFFFFF,
    )


def _shown_path(relative: bytes) -> tuple[str, bool]:
    """Keep the original bytes for the key. Escape unsafe bytes only for display."""

    text = relative.decode("utf-8", errors="surrogateescape")
    refused = len(text) > MAX_PATH_CHARS
    parts: list[str] = []
    for char in text[:MAX_PATH_CHARS]:
        # Surrogate escapes stand for invalid bytes. Escape controls and
        # Unicode line and paragraph breaks byte by byte as well.
        if unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}:
            parts.extend(f"\\x{byte:02x}" for byte in char.encode("utf-8", errors="surrogateescape"))
            refused = True
        else:
            parts.append(char)
    return "".join(parts)[:MAX_PATH_CHARS], refused


def _classify(item: WalkEntry, mount_id: int) -> str | None:
    mode = item.stat.st_mode
    if stat.S_ISLNK(mode):
        return "link"
    if item.mount_id != mount_id or not stat.S_ISREG(mode):
        return "special"
    if item.stat.st_size == 0:
        return "empty"
    if item.stat.st_size > SIZE_LIMIT_BYTES:
        return "too-large"
    return None


def _listing(host: WalkHost, directory: WalkDirectory, stopped: Callable[[], bool]) -> Iterator[WalkEntry]:
    # A stopped listing may be partial; the caller writes nothing after a stop.
    return iter(sorted(host.list_directory(directory, stopped=stopped), key=lambda item: item.name))


class Walk:
    """The folder stays open across the enumeration, the space check and the reads."""

    def __init__(self, host: ImportHost, root: WalkDirectory, store_root: PathLike) -> None:
        self._host = host
        self._store_root = store_root
        self._mount_id = root.mount_id
        self._chain = [(b"", root)]
        self._directories: dict[bytes, WalkEntry] = {}
        self.entries: list[Entry] = []

    @property
    def bytes_to_store(self) -> int:
        return sum(entry.bytes_to_store for entry in self.entries)

    def _leave(self) -> None:
        _, directory = self._chain.pop()
        self._host.close_directory(directory)

    def _enter(self, relative: bytes, item: WalkEntry) -> str | None:
        if item.mount_id != self._mount_id:
            return "special"
        try:
            child = self._host.open_directory_at(self._chain[-1][1], item.name)
        except OSError as error:
            return "special" if error.errno in (errno.ELOOP, errno.ENOTDIR) else "unreadable"
        if (
            child.mount_id != self._mount_id or not stat.S_ISDIR(child.stat.st_mode)
            or not os.path.samestat(child.stat, item.stat)
        ):
            self._host.close_directory(child)
            return "special" if child.mount_id != self._mount_id else "unreadable"
        self._chain.append((relative + b"/", child))
        return None

    def _enumerate(self, stopped: Callable[[], bool]) -> None:
        # One iterator per pinned directory, including the folder itself.
        levels = [_listing(self._host, self._chain[0][1], stopped)]
        while levels:
            if stopped():
                # The caller writes nothing after a stop, so a partial list is never used.
                return
            item = next(levels[-1], None)
            if item is None:
                levels.pop()
                if levels:
                    self._leave()
                continue
            relative = self._chain[-1][0] + item.name
            info = item.stat
            if stat.S_ISDIR(info.st_mode):
                self._directories[relative] = item
                reason = self._enter(relative, item)
                if reason is None:
                    try:
                        levels.append(_listing(self._host, self._chain[-1][1], stopped))
                    except OSError:
                        self._leave()
                        reason = "unreadable"
                    else:
                        continue
            else:
                reason = _classify(item, self._mount_id)
            shown, refused = _shown_path(relative)
            self.entries.append(Entry(
                relative, hashlib.sha256(relative).hexdigest(), shown,
                info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino, item.mount_id, "path" if refused else reason,
            ))

    def _parent(self, relative: bytes) -> WalkDirectory | None:
        # Prefixes end at a slash, so siblings like a and ab never share a descriptor.
        while not relative.startswith(self._chain[-1][0]):
            self._leave()
        offset = len(self._chain[-1][0])
        while (slash := relative.find(b"/", offset)) != -1:
            path = relative[:slash]
            item = self._directories.get(path)
            if item is None or self._enter(path, item) is not None:
                # Keep the whole subtree unreadable even if its name comes back.
                self._directories.pop(path, None)
                return None
            offset = slash + 1
        return self._chain[-1][1]

    def read(self, entries: Iterable[Entry]) -> Iterator[Result | Problem]:
        """Read the entries left after resume, stopping at the first store refusal."""

        for entry in entries:
            result = self._read(entry)
            yield result
            if isinstance(result, Problem):
                return

    def _read(self, entry: Entry) -> Result | Problem:
        if entry.reason is not None:
            return Result(entry, None, entry.reason)
        parent = self._parent(entry.relative)
        if parent is None:
            return Result(entry, None, "unreadable")
        name = entry.relative.rsplit(b"/", 1)[-1]
        try:
            with self._host.open_file_at(parent, name, READ_PIECE_BYTES) as opened:
                if opened.mount_id != self._mount_id:
                    return Result(entry, None, "special")
                info = opened.stat
                if (
                    not stat.S_ISREG(info.st_mode) or info.st_dev != entry.device
                    or info.st_ino != entry.inode or info.st_size != entry.size
                ):
                    return Result(entry, None, "unreadable")
                return self._store(entry, opened)
        except OSError:
            return Result(entry, None, "unreadable")

    def _store(self, entry: Entry, opened: WalkFile) -> Result | Problem:
        # The store turns iterator failures into Problems too. Mark only source
        # failures here, before the staging file could be published.
        source_failed = False

        def pieces() -> Iterator[bytes]:
            nonlocal source_failed
            remaining = entry.size
            try:
                for piece in opened.pieces:
                    remaining -= len(piece)
                    yield piece
                if remaining:
                    raise OSError("import file size changed")
            except OSError:
                source_failed = True
                raise

        stored = cas.put_stream(self._host, pieces(), min(entry.size, SIZE_LIMIT_BYTES), root=self._store_root)
        if source_failed or isinstance(stored, cas.SizeLimitExceeded):
            return Result(entry, None, "unreadable")
        if isinstance(stored, Problem):
            return stored
        return Result(entry, stored, None)


@contextmanager
def walk(
    host: ImportHost, folder: PathLike, *, store_root: PathLike = cas.ROOT,
    stopped: Callable[[], bool] = lambda: False,
) -> Iterator[Walk | Problem]:
    """Enumerate before the first read and release the current chain on every exit."""

    try:
        root = host.open_directory(folder)
    except OSError:
        yield Problem("cannot open the import folder", "Check the folder and its permissions, then retry.")
        return
    current = Walk(host, root, store_root)
    try:
        current._enumerate(stopped)
    except OSError:
        yield Problem("cannot list the import folder", "Check the folder and its permissions, then retry.")
    else:
        yield current
    finally:
        while current._chain:
            current._leave()
