"""Read, unpack and verify the browser environment with python3 -I by path.

UTF-8 JSON, exact keys, no duplicate keys: format (integer 1), python
(CPython wheel tag cp<major><minor>), playwright (numeric dotted version),
archives and files (nonempty arrays). An archive has url (HTTPS with a
unique final filename, also its fetched name), size (positive integer),
sha256 (lowercase hex), kind (wheel or browser). A file has archive (that
filename), path, mode (integer permission bits without group/other write)
and sha256. Wheel paths are packages/<member>, browser ZIP paths are
browsers/<installation directory>/<member>. Paths are unique, relative,
without empty, dot, parent, backslash or control components or file parents.
Unknown archives, malformed fields and unreadable locks refuse.

unpack LOCK FETCH DEST requires a new directory. Bad sizes, hashes, ZIPs,
unsafe or repeated members, links, special files, missing locked members
and I/O errors abort the build and discard its tree. Unlisted regular files
are counted and skipped. verify LOCK DEST refuses missing or extra files,
links, special entries, foreign ownership, group/other write, a directory
whose mode is not 0755, changed file permissions or bytes, and unreadable trees. Index is one-based in files,
zero for a failure without a locked file. Neither command prints input text.
"""

import hashlib
import json
import re
import secrets
import shutil
import stat
import sys
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Root's and readable by the browser's account, which runs the environment's files.
DIRECTORY_MODE = 0o755


@dataclass(frozen=True)
class Archive:
    url: str
    size: int
    sha256: str
    kind: str

    @property
    def name(self) -> str:
        return urlsplit(self.url).path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class File:
    archive: str
    path: str
    mode: int
    sha256: str


@dataclass(frozen=True)
class Lock:
    format: int
    python: str
    playwright: str
    archives: tuple[Archive, ...]
    files: tuple[File, ...]
    digest: str

    def directory_name(self) -> str:
        return f"env-{self.digest}-{secrets.token_hex(16)}"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid browser environment")


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _path(name: str) -> None:
    _require(isinstance(name, str) and name.isprintable() and "\\" not in name)
    _require(all(part not in ("", ".", "..") for part in name.split("/")))


def _archive(row: dict[str, Any]) -> Archive:
    _require(isinstance(row, dict) and row.keys() == {"url", "size", "sha256", "kind"})
    archive = Archive(**row)
    _require(archive.kind in ("wheel", "browser"))
    _require(type(archive.size) is int and archive.size > 0)
    _require(_matches(archive.sha256, "[0-9a-f]{64}"))
    _require(_matches(archive.url, r"https://[!-~]+") and "\\" not in archive.url)
    url = urlsplit(archive.url)
    _require(bool(url.hostname) and url.username is None and not url.fragment)
    _require(url.path.startswith("/") and not url.netloc.endswith(":"))
    _require(url.port != 0)
    _path(archive.name)
    return archive


def _member(file: File, archive: Archive) -> str:
    if archive.kind == "wheel":
        _require(file.path.startswith("packages/"))
        return file.path.removeprefix("packages/")
    parts = file.path.split("/", 2)
    _require(len(parts) == 3 and parts[0] == "browsers")
    return parts[2]


def read_lock(path: Path) -> Lock:
    return parse_lock(path.read_bytes())


def parse_lock(raw: bytes) -> Lock:
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    _require(isinstance(data, dict) and data.keys() == {
        "format", "python", "playwright", "archives", "files"
    })
    _require(type(data["format"]) is int and data["format"] == 1)
    _require(_matches(data["python"], r"cp[1-9][0-9]+"))
    _require(_matches(data["playwright"], r"[0-9]+\.[0-9]+\.[0-9]+"))
    for key in ("archives", "files"):
        _require(isinstance(data[key], list) and bool(data[key]))
    archives = tuple(_archive(row) for row in data["archives"])
    sources = {archive.name: archive for archive in archives}
    _require(len(sources) == len(archives))

    files = []
    paths: set[str] = set()
    members: set[tuple[str, str]] = set()
    for row in data["files"]:
        _require(isinstance(row, dict) and row.keys() == {"archive", "path", "mode", "sha256"})
        file = File(**row)
        _require(isinstance(file.archive, str) and file.archive in sources)
        _require(type(file.mode) is int and 0 <= file.mode <= 0o777 and not file.mode & 0o022)
        _require(_matches(file.sha256, "[0-9a-f]{64}"))
        _path(file.path)
        member = (file.archive, _member(file, sources[file.archive]))
        _require(file.path not in paths and member not in members)
        paths.add(file.path)
        members.add(member)
        files.append(file)
    for name in paths:
        _require(all(str(parent) not in paths for parent in Path(name).parents))
    return Lock(data["format"], data["python"], data["playwright"], archives,
                tuple(files), hashlib.sha256(raw).hexdigest())


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def members(archive: zipfile.ZipFile) -> Iterator[zipfile.ZipInfo]:
    """Check even the entries the lock omits, yielding regular files alone."""
    seen: set[str] = set()
    for info in archive.infolist():
        _require(info.orig_filename == info.filename)
        name = info.filename.removesuffix("/")
        _path(name)
        _require(name not in seen)
        seen.add(name)
        kind = stat.S_IFMT(info.external_attr >> 16)
        expected = stat.S_IFDIR if info.is_dir() else stat.S_IFREG
        _require(kind in (0, expected))
        if not info.is_dir():
            yield info


def _parents(destination: Path, file: File, directories: set[Path]) -> Iterator[Path]:
    """Visit new directories from the top down, once per tree."""
    for parent in reversed(Path(file.path).parents):
        directory = destination / parent
        if directory not in directories:
            yield directory
            directories.add(directory)


def unpack(lock: Lock, fetch: Path, destination: Path) -> int:
    """Return the number of skipped files. Only remove a tree we created."""
    destination.mkdir(mode=0o700)
    skipped = 0
    complete = False
    try:
        # The caller's umask masks mkdir, so each directory is set to the mode the
        # browser's account needs to reach its files.
        destination.chmod(DIRECTORY_MODE)
        directories = {destination}
        for archive in lock.archives:
            wanted = {_member(file, archive): file for file in lock.files
                      if file.archive == archive.name}
            source = fetch / archive.name
            metadata = source.lstat()
            _require(stat.S_ISREG(metadata.st_mode) and metadata.st_size == archive.size)
            with source.open("rb") as stream:
                _require(hashlib.file_digest(stream, "sha256").hexdigest() == archive.sha256)
                stream.seek(0)
                with zipfile.ZipFile(stream) as contents:
                    for info in members(contents):
                        file = wanted.pop(info.filename, None)
                        if file is None:
                            skipped += 1
                            continue
                        target = destination / file.path
                        for directory in _parents(destination, file, directories):
                            directory.mkdir(mode=0o700)
                            directory.chmod(DIRECTORY_MODE)
                        with contents.open(info) as reader, target.open("xb") as writer:
                            shutil.copyfileobj(reader, writer)
                        _require(_hash(target) == file.sha256)
                        target.chmod(file.mode)
            _require(not wanted)
        complete = True
        return skipped
    finally:
        if not complete:
            shutil.rmtree(destination)


def _trusted(path: Path, root: int) -> int:
    info = path.lstat()
    _require(info.st_uid == root and not info.st_mode & 0o022)
    _require(stat.S_ISDIR(info.st_mode) or info.st_nlink == 1)
    return info.st_mode


def _directory(path: Path, root: int) -> None:
    mode = _trusted(path, root)
    _require(stat.S_ISDIR(mode) and stat.S_IMODE(mode) == DIRECTORY_MODE)


def verify(lock: Lock, destination: Path, *, root: int = 0) -> int:
    """Return the checked file count. Check ancestors before descending."""
    directories = {destination}
    files: set[Path] = set()
    index = 0
    try:
        _directory(destination, root)
        for file in lock.files:
            index = len(files) + 1
            path = destination / file.path
            for directory in _parents(destination, file, directories):
                _directory(directory, root)
            mode = _trusted(path, root)
            _require(stat.S_ISREG(mode) and stat.S_IMODE(mode) == file.mode)
            _require(_hash(path) == file.sha256)
            files.add(path)
        index = 0
        for directory in directories:
            for entry in directory.iterdir():
                _require(entry in files or entry in directories)
    except (OSError, ValueError) as error:
        raise Refusal(index, len(files)) from error
    return len(files)


class Refusal(ValueError):
    def __init__(self, index: int, checked: int):
        self.index = index
        self.checked = checked


def main(argv: list[str], *, root: int = 0) -> int:
    count = checked = index = skipped = 0
    try:
        match argv:
            case ["verify", path, directory]:
                lock = read_lock(Path(path))
                count = len(lock.files)
                checked = verify(lock, Path(directory), root=root)
            case ["unpack", path, fetch, directory]:
                lock = read_lock(Path(path))
                count = len(lock.files)
                skipped = unpack(lock, Path(fetch), Path(directory))
                checked = count
            case _:
                raise ValueError
    except Refusal as error:
        index, checked = error.index, error.checked
    except Exception:  # noqa: BLE001 - ZIP codecs and filesystem errors can quote paths
        pass
    else:
        print(f"files={count} checked={checked} skipped={skipped} ok")
        return 0
    print(f"files={count} checked={checked} index={index} refused")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
