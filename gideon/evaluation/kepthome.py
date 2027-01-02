"""Root-only storage for kept answers, their eval sets, panel packets and gradings."""

from __future__ import annotations

import errno
import fcntl
import os
import re
import shutil
import stat
from collections.abc import Iterator, Set
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from gideon.evaluation import evalset
from gideon.host import backupset, report
from gideon.host.sysio import Host

HOME: Final = Path("/var/lib/gideon-dev/kept")
ANSWERS: Final = "answers.jsonl"
SET: Final = "set"
PACKETS: Final = "packets"
PAGE: Final = "packet.html"
MANIFEST: Final = "manifest.json"
GRADINGS: Final = "gradings"
CORE: Final = "core"
RECORD: Final = "grading.json"
HOLES: Final = "holes.jsonl"
ATTEMPT: Final = "attempt-"
FINAL: Final = "final"
STAGING: Final = ".staging-"
"""The prefix of a keep's or a build's unpublished entry, removed by the next close."""
REMOVED: Final = f"{STAGING}removed-"
"""A grading renamed aside under its lock, so its removal can finish after a stop."""

_RUN_ID: Final = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
_DIGEST: Final = evalset.SHA256_PATTERN
_SET_FIX: Final = "Keep the run again from a clean versioned eval set."
_PACKET_FIX: Final = "Use the complete digest of a packet in the kept home."


def _unsafe(level: str) -> report.Problem:
    return report.Problem(
        f"cannot verify the {level} directory",
        f"Have an administrator repair the {level} directory's kind, ownership and mode.",
    )


def _digest_problem(digest: str) -> report.Problem | None:
    if not _DIGEST.fullmatch(digest):
        return report.Problem("invalid packet digest", _PACKET_FIX)
    return None


@dataclass(frozen=True, slots=True, repr=False)
class Home:
    """The kept home and the account that owns its directories."""

    path: Path = HOME
    uid: int = 0
    gid: int = 0

    def _mkdir(self, path: Path, mode: int = 0o700) -> None:
        path.mkdir(mode=mode)
        os.chown(path, self.uid, self.gid, follow_symlinks=False)
        path.chmod(mode)

    def _directory(
        self, path: Path, level: str, *, mode: int = 0o700, create: bool = False,
    ) -> os.stat_result | report.Problem | None:
        """An absent level answers None. Every unsafe reading refuses."""
        try:
            if create:
                with suppress(FileExistsError):
                    self._mkdir(path, mode)
            info = path.lstat()
        except FileNotFoundError:
            return _unsafe(level) if create else None
        except OSError:
            return _unsafe(level)
        if (not stat.S_ISDIR(info.st_mode)
                or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (self.uid, self.gid, mode)):
            return _unsafe(level)
        return info

    def check(self, *, create: bool = False) -> os.stat_result | report.Problem | None:
        state = self._directory(self.path.parent, "state home", mode=0o755, create=create)
        if not isinstance(state, os.stat_result):
            return state
        return self._directory(self.path, "kept home", create=create)

    def prepare(self, host: Host, checkout: Path) -> report.Problem | None:
        """Apply the kept path exclusions before creating either level."""
        try:
            resolved = self.path.resolve()
            if (not self.path.is_absolute() or backupset.under_excluded_root(resolved, checkout)
                    or backupset.inside_checkout(resolved, host)):
                return report.Problem("unsafe kept home location", "Have an administrator check the kept home location.")
        except (OSError, RuntimeError, ValueError):
            return _unsafe("kept home")
        result = self.check(create=True)
        return result if isinstance(result, report.Problem) else None

    def run(self, run_id: str) -> Run | report.Problem:
        if not _RUN_ID.fullmatch(run_id):
            return report.Problem("invalid run id", "Use the run's lowercase UUID.")
        return Run(self, self.path / run_id)

    def gradings(self, *, create: bool = False) -> os.stat_result | report.Problem | None:
        parent = self.check()
        if not isinstance(parent, os.stat_result):
            return parent or (_unsafe("kept home") if create else None)
        return self._directory(self.path / GRADINGS, "gradings", create=create)

    def grading(self, name: str) -> Grading | report.Problem:
        if name != CORE and not _DIGEST.fullmatch(name):
            return report.Problem("invalid grading name", "Use the reserved name or a complete lowercase grading digest.")
        return Grading(self, self.path / GRADINGS / name)

    def find_packet(self, digest: str) -> Path | report.Problem:
        if problem := _digest_problem(digest):
            return problem
        checked = self.check()
        if isinstance(checked, report.Problem):
            return checked
        missing = report.Problem("packet absent", _PACKET_FIX)
        if checked is None:
            return missing
        try:
            for entry in self.path.iterdir():
                if entry.name == GRADINGS:
                    continue
                run = self.run(entry.name)
                if isinstance(run, report.Problem):
                    return _unsafe("run")
                packets = run.packet_directories()
                if isinstance(packets, report.Problem):
                    return packets
                if digest in packets:
                    return packets[digest]
        except OSError:
            return _unsafe("kept home")
        return missing


class Lock(StrEnum):
    TAKEN = "taken"
    HELD = "held"
    GONE = "gone"


@contextmanager
def _lock(value: Run | Grading, level: str) -> Iterator[Lock | report.Problem]:
    before = value.check()
    if not isinstance(before, os.stat_result):
        yield before or Lock.GONE
        return
    try:
        fd = os.open(value.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield Lock.GONE
        return
    except OSError:
        yield _unsafe(level)
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            opened = os.fstat(fd)
        except BlockingIOError:
            yield Lock.HELD
            return
        except OSError:
            yield _unsafe(level)
            return
        after = value.check()
        if not isinstance(after, os.stat_result):
            yield after or Lock.GONE
        elif not os.path.samestat(before, opened) or not os.path.samestat(opened, after):
            yield _unsafe(level)
        else:
            yield Lock.TAKEN
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True, repr=False)
class Grading:
    """Paths under the core name or a validated grading digest."""

    home: Home
    directory: Path

    @property
    def holes(self) -> Path:
        return self.directory / HOLES

    @property
    def final(self) -> Path:
        return self.directory / FINAL

    def check(self, *, create: bool = False) -> os.stat_result | report.Problem | None:
        parent = self.home.gradings(create=create)
        if not isinstance(parent, os.stat_result):
            return parent
        return self.home._directory(self.directory, "grading", create=create)

    def create(self) -> report.Problem | None:
        checked = self.check(create=True)
        return checked if isinstance(checked, report.Problem) else None

    def lock(self) -> AbstractContextManager[Lock | report.Problem]:
        return _lock(self, "grading")

    def remove(self) -> report.Problem | None:
        """Rename the checked tree aside, then remove it, so a stop leaves no half grading."""
        checked = self.check()
        if not isinstance(checked, os.stat_result):
            return checked
        try:
            sweep_removed(self.home)
            self.directory.rename(self._aside)
            _remove_aside(self._aside)
        except OSError:
            return _unsafe("grading")
        return None

    @property
    def _aside(self) -> Path:
        return self.directory.parent / f"{REMOVED}{self.directory.name}"

    def finish_removal(self) -> bool | report.Problem:
        """Whether a removal a stop interrupted was pending for this name, now finished."""
        try:
            return _remove_aside(self._aside)
        except OSError:
            return _unsafe("grading")

    def attempts(self) -> list[Path] | report.Problem:
        """Return private attempt directories in numeric order."""
        checked = self.check()
        if not isinstance(checked, os.stat_result):
            return checked or []
        attempts: list[tuple[int, Path]] = []
        try:
            for path in self.directory.iterdir():
                if not path.name.startswith(ATTEMPT):
                    continue
                number = path.name.removeprefix(ATTEMPT)
                if not number.isascii() or not number.isdecimal():
                    return _unsafe("attempt")
                if not isinstance(self.home._directory(path, "attempt"), os.stat_result):
                    return _unsafe("attempt")
                attempts.append((int(number), path))
        except OSError:
            return _unsafe("grading")
        return [path for _, path in sorted(attempts)]


@dataclass(frozen=True, slots=True)
class Sweep:
    sets_removed: int
    pages_removed: int
    manifests_removed: int
    manifests_left: int
    staging_removed: int = 0
    entries_left: int = 0


@dataclass(frozen=True, slots=True, repr=False)
class Run:
    """Paths under a validated run id. Only the keep creates the directory."""

    home: Home
    directory: Path

    @property
    def answers(self) -> Path:
        return self.directory / ANSWERS

    @property
    def set_copy(self) -> Path:
        return self.directory / SET

    @property
    def packets(self) -> Path:
        return self.directory / PACKETS

    def check(self) -> os.stat_result | report.Problem | None:
        parent = self.home.check()
        if not isinstance(parent, os.stat_result):
            return parent
        return self.home._directory(self.directory, "run")

    def create(self) -> report.Problem | None:
        parent = self.home.check()
        if not isinstance(parent, os.stat_result):
            return parent or _unsafe("kept home")
        try:
            self.home._mkdir(self.directory)
        except FileExistsError:
            return report.Problem("occupied run directory", "Have an administrator check the existing run.")
        except OSError:
            return _unsafe("run")
        checked = self.check()
        return None if isinstance(checked, os.stat_result) else checked or _unsafe("run")

    def lock(self) -> AbstractContextManager[Lock | report.Problem]:
        return _lock(self, "run")

    def set_root(self) -> Path | report.Problem:
        run = self.check()
        if not isinstance(run, os.stat_result):
            return run or _unsafe("run")
        checked = self.home._directory(self.set_copy, "set")
        if not isinstance(checked, os.stat_result):
            return checked or _unsafe("set")
        return self._version() or report.Problem("missing versioned set directory", _SET_FIX)

    def _version(self) -> Path | report.Problem | None:
        """An interrupted sweep can leave set/ empty."""
        try:
            entries = list(self.set_copy.iterdir())
        except OSError:
            return _unsafe("set")
        if not entries:
            return None
        if len(entries) != 1 or not evalset.VERSION_PATTERN.fullmatch(entries[0].name):
            return report.Problem("expected one versioned set directory", _SET_FIX)
        version = self.home._directory(entries[0], "versioned set")
        return entries[0] if isinstance(version, os.stat_result) else _unsafe("versioned set")

    def copy_set(self, source: Path) -> str | report.Problem:
        """Copy into a fresh set directory. The keep owns rollback of the run."""
        if not evalset.VERSION_PATTERN.fullmatch(source.name):
            return report.Problem("invalid set version name", _SET_FIX)
        checked = self.check()
        if not isinstance(checked, os.stat_result):
            return checked or _unsafe("run")
        try:
            if not stat.S_ISDIR(source.lstat().st_mode):
                return report.Problem("unsafe set entries: 1", _SET_FIX)
            self.home._mkdir(self.set_copy)
            rejected = _copy_tree(source, self.set_copy / source.name, self.home)
            if rejected:
                return report.Problem(f"unsafe set entries: {rejected}", _SET_FIX)
            root = self.set_root()
            if isinstance(root, report.Problem):
                return root
            result = evalset.load_set(root)
        except OSError:
            return report.Problem("set copy failed", "Check space and permissions, then repeat the keep.")
        if result.findings or result.loaded is None:
            return report.Problem(f"set copy findings: {len(result.findings)}", _SET_FIX)
        return result.loaded.digest

    def packet_directories(self) -> dict[str, Path] | report.Problem:
        """List the packets for the record reads before a sweep."""
        run = self.check()
        if not isinstance(run, os.stat_result):
            return run or {}
        checked = self.home._directory(self.packets, "packets")
        if not isinstance(checked, os.stat_result):
            return checked or {}
        packets: dict[str, Path] = {}
        try:
            for path in self.packets.iterdir():
                if path.name.startswith(STAGING):
                    # A build in flight or killed before its rename; never a packet.
                    continue
                if problem := _digest_problem(path.name):
                    return problem
                info = self.home._directory(path, "packet")
                if isinstance(info, report.Problem):
                    return info
                if info is not None:
                    packets[path.name] = path
        except OSError:
            return _unsafe("packets")
        return packets

    def sweep(self, recorded: Set[str]) -> Sweep | report.Problem:
        """Under the run lock, remove all text before retiring any manifest."""
        run = self.check()
        if not isinstance(run, os.stat_result):
            return run or Sweep(0, 0, 0, 0)
        packets = self.packet_directories()
        if isinstance(packets, report.Problem):
            return packets
        checked = self.home._directory(self.set_copy, "set")
        if isinstance(checked, report.Problem):
            return checked
        pages = removed = left = staged = others = 0
        try:
            if checked is not None:
                version = self._version()
                if isinstance(version, report.Problem):
                    return version
                shutil.rmtree(self.set_copy)
            staged += _remove_staging(self.directory)
            if self.packets.is_dir() and not self.packets.is_symlink():
                staged += _remove_staging(self.packets)
            for path in packets.values():
                pages += _unlink(path / PAGE)
            for digest, path in packets.items():
                manifest = path / MANIFEST
                if digest in recorded:
                    removed += _unlink(manifest)
                else:
                    with suppress(FileNotFoundError):
                        manifest.lstat()
                        left += 1
            for directory in (*packets.values(), self.packets, self.directory):
                try:
                    directory.rmdir()
                except OSError as error:
                    if error.errno not in (errno.ENOTEMPTY, errno.ENOENT):
                        raise
            with suppress(FileNotFoundError):
                expected = {ANSWERS, PACKETS}
                others = sum(entry.name not in expected for entry in self.directory.iterdir())
        except OSError:
            return report.Problem("kept run sweep failed", "Have an administrator check permissions and repeat the close.")
        return Sweep(int(checked is not None), pages, removed, left, staged, others)


def _gone_ok(function: object, path: str, error: BaseException) -> None:
    """Another process's sweep may finish the same renamed tree first."""
    if not isinstance(error, FileNotFoundError):
        raise error


def _remove_aside(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    shutil.rmtree(path, onexc=_gone_ok)
    return True


def sweep_removed(home: Home) -> int:
    """Finish removals a stop interrupted; only a removal renames a grading to these names."""
    reserved = home.path / GRADINGS
    return sum(_remove_aside(entry) for entry in reserved.iterdir() if entry.name.startswith(REMOVED))


def _remove_staging(directory: Path) -> int:
    """Remove the unpublished entries an interrupted keep or build left, never following a link."""
    removed = 0
    for entry in directory.iterdir():
        if not entry.name.startswith(STAGING):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        removed += 1
    return removed


def _unlink(path: Path) -> int:
    try:
        path.unlink()
    except FileNotFoundError:
        return 0
    return 1


def _copy_tree(source: Path, destination: Path, home: Home) -> int:
    """Walk by descriptor so a link cannot redirect a read between stat and open."""
    rejected = 0

    def fail(error: OSError) -> None:
        raise error

    for current, directories, files, fd in os.fwalk(source, onerror=fail, follow_symlinks=False):
        target = destination / Path(current).relative_to(source)
        home._mkdir(target)
        for name in directories + files:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                rejected += 1
                continue
            opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(opened, "rb") as reader, (target / name).open("xb") as writer:
                if not os.path.samestat(info, os.fstat(opened)):
                    raise OSError("set entry changed")
                os.fchown(writer.fileno(), home.uid, home.gid)
                os.fchmod(writer.fileno(), 0o600)
                shutil.copyfileobj(reader, writer)
    return rejected
