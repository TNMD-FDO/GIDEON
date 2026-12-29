"""Backup root behavior and command boundaries over a recording host seam."""

import ast
import errno
import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Generator, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from unittest import mock

from test_pgbackrest import info_json

from gideon.host import backup, backuproots, backupset, cas, pgbackrest, stack
from gideon.host.render.pgbackrest import (
    CIPHER_REPOSITORY_ROOT,
    PLAIN_REPOSITORY_PATH,
    PLAIN_REPOSITORY_ROOT,
    REPOSITORY_PATH,
)
from gideon.host.report import Problem
from gideon.host.steps.disk import data_directory_modes
from gideon.host.sysio import (
    Command,
    Host,
    LchownHost,
    PathLike,
    RealHost,
    StreamingReadBytesHost,
)

ROOT = "example-root"
SOURCE = "/example/source"
PARTIAL = "/example/staging/sets/current.partial"
PREVIOUS = "/example/staging/sets/previous"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ROOT_NAMES = frozenset(root.name for root in backupset.inventory_roots("/example/checkout"))


def root_boundary_findings(source: str, module: str) -> list[str]:
    """Find root names, kind reads, and layout constants in command syntax."""

    findings: list[str] = []
    for node in ast.walk(ast.parse(source, filename=module)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if any(node.value == name or node.value.startswith(name + "/") for name in ROOT_NAMES):
                findings.append(f"{module}:{node.lineno}: root-name literal {node.value!r}")
        elif isinstance(node, ast.Attribute):
            if node.attr in {"snapshotted", "restore_in_place"} and isinstance(node.ctx, ast.Load):
                findings.append(f"{module}:{node.lineno}: root policy read .{node.attr}")
            if node.attr in {"FILES_DIR", "REPOSITORY_PATH"}:
                findings.append(f"{module}:{node.lineno}: layout reference .{node.attr}")
        elif isinstance(node, ast.Name) and node.id in {"FILES_DIR", "REPOSITORY_PATH"}:
            findings.append(f"{module}:{node.lineno}: layout reference {node.id}")
    return findings


def completed(
    argv: Sequence[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


def entry(path: str, *, size: int = 7, mtime: float = 100.0, sha256: str | None = None) -> backupset.Entry:
    return backupset.Entry(path, "f", size, 1000, 1000, 0o644, mtime, sha256)


def listing(*entries: backupset.Entry) -> str:
    records = ["d\t4096\t1000\t1000\t755\t100.0\t\0"]
    records.extend(
        f"f\t{item.size}\t{item.uid}\t{item.gid}\t{item.mode:o}\t{item.mtime}\t{item.path}\0"
        for item in entries
    )
    return "".join(records)


def previous(*entries: backupset.Entry) -> backupset.SetRef:
    manifest = backupset.Manifest(
        1,
        "pre-example",
        backupset.Kind.LABELLED,
        NOW,
        NOW,
        "example-release",
        "/example/checkout",
        "example-commit",
        "example.test",
        None,
        "example-backup",
        "full",
        NOW,
        {},
        {ROOT: entries},
        "a" * 64,
        ("example-recipient",),
        backupset.LinkVerdict(0, 0),
        "b" * 64,
    )
    return backupset.SetRef("pre-example", PREVIOUS, NOW, True, manifest)


def manifest_with(inventory: Mapping[str, tuple[backupset.Entry, ...]]) -> backupset.Manifest:
    ref = previous()
    assert ref.manifest is not None
    return replace(ref.manifest, inventory=inventory)


def later_ref(
    label: str,
    inventory: Mapping[str, tuple[backupset.Entry, ...]],
    *,
    ids: backupset.AccountIds | None = None,
    listings: Mapping[str, backupset.ListingPin] | None = None,
) -> backupset.SetRef:
    value = replace(
        manifest_with(inventory), label=label, gideon_ids=ids,
        listings={} if listings is None else listings,
    )
    return backupset.SetRef(label, f"/example/staging/sets/{label}", NOW, True, value)


class FakeHost:
    """Return scripted command results and record calls in their actual order."""

    def __init__(
        self,
        responses: Sequence[subprocess.CompletedProcess[str] | OSError] = (),
        stats: Mapping[str, os.stat_result] | None = None,
        existing: Sequence[str] = (),
        files: Mapping[str, str] | None = None,
    ) -> None:
        self.responses = list(responses)
        self.contents: dict[str, bytes | OSError | ValueError | OverflowError] = {}
        self.fail_mode: str | None = None
        self.fail_owner: str | None = None
        self.fail_chmod_at: int | None = None
        self.stats = dict(stats or {})
        self.existing = set(existing)
        self.files = dict(files or {})
        self.calls: list[tuple[str, object, object]] = []

    def read_bytes(self, path: PathLike) -> bytes:
        key = os.fspath(path)
        if key not in self.contents:
            raise FileNotFoundError(key)
        data = self.contents[key]
        if isinstance(data, Exception):
            raise data
        return data

    def read_pieces(self, path: PathLike, piece_size: int) -> Generator[bytes, None, None]:
        self.calls.append(("read_pieces", os.fspath(path), piece_size))
        data = self.read_bytes(path)
        for start in range(0, len(data), piece_size):
            yield data[start : start + piece_size]

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.calls.append(("read_text", key, {}))
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def exists(self, path: PathLike) -> bool:
        self.calls.append(("exists", os.fspath(path), {}))
        return os.fspath(path) in self.existing

    def run(self, argv: Command, **kwargs: object) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        self.calls.append(("run", command, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected command: {command}")
        response = self.responses.pop(0)
        if isinstance(response, OSError):
            raise response
        if tuple(response.args) != command:
            raise AssertionError(f"expected {response.args}, got {command}")
        return response

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        self.calls.append(("mkdir", os.fspath(path), {"mode": mode, "parents": parents, "exist_ok": exist_ok}))

    def stat(self, path: PathLike) -> os.stat_result:
        self.calls.append(("stat", os.fspath(path), {}))
        if os.fspath(path) in self.stats:
            return self.stats[os.fspath(path)]
        raise FileNotFoundError(os.fspath(path))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.calls.append(("chown", os.fspath(path), (uid, gid)))
        if path == self.fail_owner:
            raise PermissionError(errno.EACCES, f"denied {path}", path)

    def lchown(self, path: PathLike, uid: int, gid: int) -> None:
        self.calls.append(("lchown", os.fspath(path), (uid, gid)))
        if path == self.fail_owner:
            raise PermissionError(errno.EACCES, f"denied {path}", path)

    def chmod(self, path: PathLike, mode: int) -> None:
        self.calls.append(("chmod", os.fspath(path), mode))
        if self.fail_chmod_at == sum(call[0] == "chmod" for call in self.calls):
            raise OSError("mode denied")
        if path == self.fail_mode:
            raise PermissionError(errno.EACCES, f"mode denied {path}", path)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        self.calls.append(("unlink", os.fspath(path), {"missing_ok": missing_ok}))


def bound(host: FakeHost, kind: backupset.RootKind, old: backupset.SetRef | None = None) -> backuproots.TakingRoot:
    row = backupset.InventoryRoot(ROOT, SOURCE, ("cache/",), kind, True)
    (root,) = backuproots.taking(cast(StreamingReadBytesHost, host), (row,), PARTIAL, old)
    return root


class ClaimGroups(unittest.TestCase):
    def test_merged_claims_sort_owners_then_modes_and_skip_link_mode(self) -> None:
        first = backuproots.Claims()
        second = backuproots.Claims()
        recorded = backupset.AccountIds(1000, 1000)
        local = backupset.AccountIds(1001, 1002)
        mapping = backupset.OwnerMap(recorded, local)
        first.claim("/first/z", replace(entry("z"), mode=0o750), mapping)
        second.claim("/second/a", entry("a"), mapping)
        second.claim("/second/link", backupset.Entry("link", "l", 1, 1000, 1000, 0o777, 100.0, None), mapping)
        second.claim("/second/root", replace(entry("root"), uid=0, gid=0), mapping)
        first.merge(second)
        host = FakeHost()

        self.assertEqual((first.entries_claimed, first.gideon_owned, first.owner_paths), (4, 3, 4))
        self.assertIsNone(first.apply(cast(LchownHost, host), "fetch"))
        self.assertEqual(host.calls, [
            ("chown", "/second/root", (0, 0)),
            ("chown", "/first/z", (local.uid, local.gid)),
            ("chown", "/second/a", (local.uid, local.gid)),
            ("lchown", "/second/link", (local.uid, local.gid)),
            ("chmod", "/second/a", 0o644),
            ("chmod", "/second/root", 0o644),
            ("chmod", "/first/z", 0o750),
        ])

    def test_failure_reports_only_the_stage_pass_progress_and_error(self) -> None:
        private = "/example/fictitious client letter.pdf"
        for operation in ("chown", "lchown", "chmod"):
            with self.subTest(operation=operation):
                claims = backuproots.Claims()
                claims.add_owner("/example/first", 1, 2)
                claims.add_owner(private, 1, 2, is_link=operation == "lchown")
                claims.add_owner("/example/last", 3, 4)
                claims.add_mode("/example/first", 0o600)
                if operation != "lchown":
                    claims.add_mode(private, 0o640)
                host = FakeHost()
                if operation == "chmod":
                    host.fail_mode = private
                    detail = "mode changes failed after 1 of 2"
                else:
                    host.fail_owner = private
                    detail = "owner changes failed after 1 of 3"
                problem = claims.apply(cast(LchownHost, host), "fetch")
                self.assertEqual(problem, Problem(f"fetch: {detail}: PermissionError (EACCES)", ""))
                self.assertEqual(host.calls[-1][:2], (operation, private))

    def test_invalid_path_or_id_reports_only_the_error_class(self) -> None:
        private = "/example/fictitious client letter.pdf"
        for error in (ValueError(private), OverflowError(private)):
            with self.subTest(error=error):
                claims = backuproots.Claims()
                claims.add_owner(private, 1, 2)
                host = FakeHost()
                with mock.patch.object(host, "chown", side_effect=error):
                    problem = claims.apply(cast(LchownHost, host), "files")
                self.assertEqual(problem, Problem(f"files: owner changes failed after 0 of 1: {type(error).__name__}", ""))


class Take(unittest.TestCase):
    def test_snapshot_copies_and_returns_previous_file_pairs(self) -> None:
        old = previous(entry("nested/file"), entry("other"))
        destination = os.path.join(backupset.files_dir(PARTIAL), ROOT)
        old_copy = os.path.join(backupset.files_dir(PREVIOUS), ROOT)
        argv = (
            "rsync", "-a", "--exclude=cache/", f"--link-dest={old_copy}/",
            SOURCE + "/", destination + "/",
        )
        host = FakeHost((completed(argv),))

        outcome = bound(host, backupset.RootKind.SNAPSHOT, old).take()

        self.assertEqual(
            outcome,
            backuproots.Taken(
                True,
                {
                    f"{ROOT}/nested/file": (
                        os.path.join(destination, "nested/file"),
                        os.path.join(old_copy, "nested/file"),
                    ),
                    f"{ROOT}/other": (
                        os.path.join(destination, "other"),
                        os.path.join(old_copy, "other"),
                    ),
                },
            ),
        )
        self.assertEqual(
            host.calls,
            [
                ("mkdir", destination, {"mode": 0o750, "parents": True, "exist_ok": True}),
                ("run", argv, {}),
            ],
        )
        self.assertEqual(host.responses, [])

    def test_repository_take_makes_no_copy(self) -> None:
        host = FakeHost()
        self.assertEqual(bound(host, backupset.RootKind.REPOSITORY).take(), backuproots.Taken(False, {}))
        self.assertEqual(host.calls, [])

    def test_snapshot_refuses_a_failed_rsync(self) -> None:
        destination = os.path.join(backupset.files_dir(PARTIAL), ROOT)
        argv = ("rsync", "-a", "--exclude=cache/", SOURCE + "/", destination + "/")
        host = FakeHost((completed(argv, returncode=23, stderr="rsync: denied\n"),))
        self.assertEqual(
            bound(host, backupset.RootKind.SNAPSHOT).take(),
            Problem(f"rsync failed for {ROOT}: rsync: denied", ""),
        )
        self.assertEqual(
            host.calls,
            [
                ("mkdir", destination, {"mode": 0o750, "parents": True, "exist_ok": True}),
                ("run", argv, {}),
            ],
        )

    def test_snapshot_refuses_a_raised_seam_error(self) -> None:
        destination = os.path.join(backupset.files_dir(PARTIAL), ROOT)
        host = FakeHost((OSError("disk unavailable"),))
        self.assertEqual(
            bound(host, backupset.RootKind.SNAPSHOT).take(),
            Problem("file snapshot failed: disk unavailable", ""),
        )
        self.assertEqual(
            host.calls,
            [
                ("mkdir", destination, {"mode": 0o750, "parents": True, "exist_ok": True}),
                ("run", ("rsync", "-a", "--exclude=cache/", SOURCE + "/", destination + "/"), {}),
            ],
        )


class RepositoryPrune(unittest.TestCase):
    def test_plaintext_repository_removed_after_last_claiming_set(self) -> None:
        argv = ("rm", "-rf", "--", PLAIN_REPOSITORY_PATH)
        host = FakeHost((completed(argv),), existing=(PLAIN_REPOSITORY_PATH,))
        root = backupset.InventoryRoot(CIPHER_REPOSITORY_ROOT, REPOSITORY_PATH, (), backupset.RootKind.REPOSITORY, False)
        (taking,) = backuproots.taking(cast(StreamingReadBytesHost, host), (root,), PARTIAL, None)
        current = later_ref("fictitious-ciphered", {CIPHER_REPOSITORY_ROOT: ()})
        old = later_ref("fictitious-plaintext", {PLAIN_REPOSITORY_ROOT: ()})

        self.assertEqual(taking.prune((current, old)), backuproots.Pruned(0, ""))
        self.assertEqual(host.calls, [])
        self.assertEqual(
            taking.prune((current, replace(old, label=old.label + backupset.PARTIAL_SUFFIX, complete=False, manifest=None))),
            backuproots.Pruned(1, f"{PLAIN_REPOSITORY_ROOT}: removed the plaintext repository"),
        )
        self.assertEqual(host.calls, [("exists", PLAIN_REPOSITORY_PATH, {}), ("run", argv, {"cwd": None})])
        self.assertEqual(host.responses, [])

    def test_plaintext_repository_waits_for_unreadable_manifest(self) -> None:
        host = FakeHost(existing=(PLAIN_REPOSITORY_PATH,))
        root = backupset.InventoryRoot(CIPHER_REPOSITORY_ROOT, REPOSITORY_PATH, (), backupset.RootKind.REPOSITORY, False)
        (taking,) = backuproots.taking(cast(StreamingReadBytesHost, host), (root,), PARTIAL, None)
        current = later_ref("fictitious-ciphered", {CIPHER_REPOSITORY_ROOT: ()})
        unreadable = replace(later_ref("fictitious-unreadable", {}), complete=False, manifest=None)
        self.assertEqual(taking.prune((current, unreadable)), backuproots.Pruned(0, ""))
        self.assertEqual(host.calls, [])
        for suffix in (backupset.PARTIAL_SUFFIX, backupset.REMOVING_SUFFIX):
            with self.subTest(suffix=suffix):
                argv = ("rm", "-rf", "--", PLAIN_REPOSITORY_PATH)
                host.responses.append(completed(argv))
                interrupted = replace(unreadable, label=unreadable.label + suffix, path=unreadable.path + suffix)
                self.assertEqual(taking.prune((current, interrupted)), backuproots.Pruned(1, f"{PLAIN_REPOSITORY_ROOT}: removed the plaintext repository"))
                self.assertEqual(host.calls[-1], ("run", argv, {"cwd": None}))

    def test_plaintext_repository_stays_for_a_suffixed_label_whose_manifest_names_it(self) -> None:
        host = FakeHost(existing=(PLAIN_REPOSITORY_PATH,))
        root = backupset.InventoryRoot(CIPHER_REPOSITORY_ROOT, REPOSITORY_PATH, (), backupset.RootKind.REPOSITORY, False)
        (taking,) = backuproots.taking(cast(StreamingReadBytesHost, host), (root,), PARTIAL, None)
        current = later_ref("fictitious-ciphered", {CIPHER_REPOSITORY_ROOT: ()})
        for suffix in (backupset.PARTIAL_SUFFIX, backupset.REMOVING_SUFFIX):
            with self.subTest(suffix=suffix):
                old = later_ref("fictitious-plaintext", {PLAIN_REPOSITORY_ROOT: ()})
                kept = replace(old, label=old.label + suffix, path=old.path + suffix)
                self.assertEqual(taking.prune((current, kept)), backuproots.Pruned(0, ""))
                self.assertEqual(host.calls, [])

    def test_plaintext_repository_removal_is_guarded_by_its_path(self) -> None:
        source = f"/example/elsewhere/{CIPHER_REPOSITORY_ROOT}"
        host = FakeHost(existing=(PLAIN_REPOSITORY_PATH,))
        root = backupset.InventoryRoot(CIPHER_REPOSITORY_ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        (taking,) = backuproots.taking(cast(StreamingReadBytesHost, host), (root,), PARTIAL, None)

        self.assertEqual(taking.prune(()), Problem(
            f"refusing plaintext repository removal outside {PLAIN_REPOSITORY_PATH}: "
            f"/example/elsewhere/{PLAIN_REPOSITORY_ROOT}", "",
        ))
        self.assertEqual(host.calls, [])


class StoreTaking(unittest.TestCase):
    """A store is copied before and after the archive boundary, and its listing pinned."""

    def setUp(self) -> None:
        self.copy = "/example/staging/" + ROOT
        self.listing_path = backupset.listing_path(PARTIAL, ROOT)
        self.stray_argv = (
            "find", ".", "-regextype", "posix-basic", "-mindepth", "1",
            "!", "(", "-type", "d", "-regex", r"\./[0-9a-f]\{2\}", ")",
            "!", "(", "-type", "d", "-regex", r"\./[0-9a-f]\{2\}/[0-9a-f]\{2\}", ")",
            "!", "-name", ".*",
            "!", "(", "-type", "f", "-regex", r"\./\([0-9a-f]\{2\}\)/\([0-9a-f]\{2\}\)/\1\2[0-9a-f]\{60\}", ")",
            "-print", "-quit",
        )

    def root(self, host: FakeHost, prior: backupset.SetRef | None = None) -> backuproots.TakingRoot:
        row = backupset.InventoryRoot(ROOT, SOURCE, (".*",), backupset.RootKind.STORE, False)
        (root,) = backuproots.taking(cast(StreamingReadBytesHost, host), (row,), PARTIAL, prior)
        return root

    def pass_commands(self, number: int) -> tuple[tuple[str, ...], ...]:
        listing = f"{PARTIAL}/{ROOT}.pass{number}.listing"
        paths = f"{PARTIAL}/{ROOT}.pass{number}.paths"
        return (
            ("find", ".", "-regextype", "posix-basic", "-type", "f", "-regex",
             r"\./\([0-9a-f]\{2\}\)/\([0-9a-f]\{2\}\)/\1\2[0-9a-f]\{60\}",
             "-fprintf", listing, r"%f\t%s\n"),
            ("env", "LC_ALL=C", "sort", "-o", listing, listing),
            ("awk", "-F", "\t", "-v", f"paths={paths}",
             'BEGIN {printf "" > paths} {print substr($1, 1, 2) "/" substr($1, 3, 2) "/" $1 > paths}', listing),
            ("rsync", "-rtp", "--stats", "--exclude=.*", "--ignore-existing", f"--files-from={paths}", SOURCE + "/", self.copy + "/"),
        )

    def test_store_take_lists_live_objects_and_never_links_to_previous(self) -> None:
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "a" * 64, 0, 0)
        old = previous()
        assert old.manifest is not None
        for prior in (None, old, replace(old, manifest=replace(old.manifest, listings={ROOT: pin})),
                      replace(old, manifest=replace(old.manifest, listings={ROOT: replace(pin, objects=1)}))):
            with self.subTest(prior=prior):
                commands = self.pass_commands(1)
                host = FakeHost((completed(self.stray_argv), *(completed(argv) for argv in commands[:-1]),
                                 completed(commands[-1], stdout="Number of regular files transferred: 1\n")), existing=(SOURCE,))
                self.assertEqual(self.root(host, prior).take(), backuproots.Taken(True, {}))
                self.assertEqual(host.calls, [
                    ("exists", SOURCE, {}),
                    ("run", self.stray_argv, {"cwd": SOURCE}),
                    ("run", commands[0], {"cwd": SOURCE}),
                    ("run", commands[1], {"cwd": None}),
                    ("run", commands[2], {"cwd": None}),
                    ("mkdir", self.copy, {"mode": 0o750, "parents": True, "exist_ok": True}),
                    ("run", commands[3], {"cwd": None}),
                ])
                self.assertEqual(host.responses, [])

    def test_complete_runs_pass_two_and_reports_arrivals(self) -> None:
        commands = self.pass_commands(2)
        host = FakeHost((*(completed(argv) for argv in commands[:-1]),
                         completed(commands[-1], stdout="Number of regular files transferred: 1,234\n")), existing=(SOURCE,))
        self.assertEqual(self.root(host).complete(), backuproots.Completed(True, 1234, f"{ROOT}: 1234 object(s)"))
        self.assertEqual(host.calls, [
            ("exists", SOURCE, {}),
            ("run", commands[0], {"cwd": SOURCE}),
            ("run", commands[1], {"cwd": None}),
            ("run", commands[2], {"cwd": None}),
            ("mkdir", self.copy, {"mode": 0o750, "parents": True, "exist_ok": True}),
            ("run", commands[3], {"cwd": None}),
        ])
        self.assertEqual(host.responses, [])

    def test_complete_only_user_written_snapshots_act(self) -> None:
        for kind in (backupset.RootKind.SNAPSHOT, backupset.RootKind.REPOSITORY):
            with self.subTest(kind=kind):
                idle = FakeHost()
                self.assertEqual(bound(idle, kind).complete(), backuproots.Completed(False, 0, ""))
                self.assertEqual(idle.calls, [])
        for prior in (None, previous()):
            with self.subTest(previous=prior):
                link_dest = (
                    (f"--link-dest={backupset.files_dir(PREVIOUS)}/{ROOT}/",)
                    if prior is not None else ()
                )
                argv = (
                    "rsync", "-a", "--exclude=cache/", *link_dest, "--stats",
                    SOURCE + "/", os.path.join(backupset.files_dir(PARTIAL), ROOT) + "/",
                )
                row = backupset.InventoryRoot(
                    ROOT, SOURCE, ("cache/",), backupset.RootKind.SNAPSHOT, True, True
                )
                copied = FakeHost((completed(argv, stdout="Number of regular files transferred: 3\n"),))
                (snapshot,) = backuproots.taking(cast(StreamingReadBytesHost, copied), (row,), PARTIAL, prior)
                self.assertEqual(snapshot.complete(), backuproots.Completed(True, 3, f"{ROOT}: 3 file(s)"))
                self.assertEqual(copied.calls, [("run", argv, {"cwd": None})])
                self.assertEqual(copied.responses, [])

                for response in (completed(argv, returncode=23, stderr="disk full"), OSError("rsync unavailable")):
                    with self.subTest(response=response):
                        failed_snapshot = FakeHost((response,))
                        (snapshot,) = backuproots.taking(cast(StreamingReadBytesHost, failed_snapshot), (row,), PARTIAL, prior)
                        outcome = snapshot.complete()
                        self.assertIsInstance(outcome, Problem)
                        assert isinstance(outcome, Problem)
                        self.assertIn("file snapshot", outcome.problem)
                        self.assertEqual(outcome.fix, "")
                        self.assertEqual(failed_snapshot.calls, [("run", argv, {"cwd": None})])

    def test_store_pass_refusals_keep_their_detail_and_fix(self) -> None:
        for number in (1, 2):
            with self.subTest(number=number):
                absent = FakeHost()
                root = self.root(absent)
                self.assertEqual(root.take() if number == 1 else root.complete(), Problem(
                    f"content-addressed store root is missing: {SOURCE}",
                    "Run sudo python3 -m gideon host provision --only disk-layout, then retry.",
                ))
            commands = ((self.stray_argv,) if number == 1 else ()) + self.pass_commands(number)
            for index, argv in enumerate(commands):
                for response in (completed(argv, returncode=24, stderr="tool denied"), OSError("tool unavailable")):
                    with self.subTest(number=number, tool=argv[0], response=response):
                        host = FakeHost((*(completed(item) for item in commands[:index]), response), existing=(SOURCE,))
                        root = self.root(host)
                        problem = root.take() if number == 1 else root.complete()
                        self.assertIsInstance(problem, Problem)
                        assert isinstance(problem, Problem)
                        self.assertIn("tool", problem.problem)
                        self.assertEqual(problem.fix, "")
                        self.assertEqual(host.responses, [])
            host = FakeHost((*(completed(argv) for argv in commands),), existing=(SOURCE,))
            root = self.root(host)
            problem = root.take() if number == 1 else root.complete()
            self.assertIsInstance(problem, Problem)
            assert isinstance(problem, Problem)
            self.assertIn("reported no transferred file count", problem.problem)

    def test_store_take_names_stray_at_live_path_before_copying(self) -> None:
        host = FakeHost((completed(self.stray_argv, stdout="./aa/bb/not-an-object\n"),), existing=(SOURCE,))
        self.assertEqual(self.root(host).take(), Problem(
            f"{SOURCE}/aa/bb/not-an-object is not an object in its own shard directories",
            "Move the named path out of the live content-addressed store, then re-run backup run.",
        ))
        self.assertEqual(host.calls, [("exists", SOURCE, {}), ("run", self.stray_argv, {"cwd": SOURCE})])

    def test_store_inventory_unions_passes_removes_scratch_and_reads_pin(self) -> None:
        union_argv = ("env", "LC_ALL=C", "sort", "-u", "-o", self.listing_path,
                      f"{PARTIAL}/{ROOT}.pass1.listing", f"{PARTIAL}/{ROOT}.pass2.listing")
        sha_argv = ("sha256sum", self.listing_path)
        awk_argv = ("awk", "-F", "\t", '{n++; b+=$2} END {printf "%.0f %.0f\\n", n, b}', self.listing_path)
        digest = "c" * 64
        responses = (
            completed(union_argv),
            completed(sha_argv, stdout=f"{digest}  {self.listing_path}\n"),
            completed(awk_argv, stdout="2 17\n"),
        )
        stats = {self.listing_path: os.stat_result((0, 0, 0, 0, 0, 0, 136, 0, 0, 0))}
        host = FakeHost(responses, stats=stats)
        self.assertEqual(self.root(host).inventory(), backuproots.Inventoried(
            (), 17, backupset.ListingPin(f"{ROOT}.listing", 136, digest, 2, 17),
        ))
        self.assertEqual(host.calls, [
            ("run", union_argv, {"cwd": None}),
            *(('unlink', f"{PARTIAL}/{ROOT}.pass{number}.{suffix}", {"missing_ok": False})
              for number in (1, 2) for suffix in ("listing", "paths")),
            ("run", sha_argv, {"cwd": None}),
            ("run", awk_argv, {"cwd": None}),
            ("stat", self.listing_path, {}),
        ])
        self.assertEqual(host.responses, [])
        malformed = FakeHost(responses[:-1] + (completed(awk_argv, stdout="bad count\n"),), stats=stats)
        problem = self.root(malformed).inventory()
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertIn("pinning", problem.problem)
        self.assertEqual(problem.fix, "")
        for index, argv, phrase in ((0, union_argv, "union"), (1, sha_argv, "hashing"), (2, awk_argv, "counting")):
            with self.subTest(tool=argv[0]):
                failed = FakeHost((*responses[:index], completed(argv, returncode=1, stderr="tool denied")), stats=stats)
                outcome = self.root(failed).inventory()
                self.assertIsInstance(outcome, Problem)
                assert isinstance(outcome, Problem)
                self.assertIn(phrase, outcome.problem)
                self.assertIn("tool denied", outcome.problem)
                self.assertEqual(outcome.fix, "")
                self.assertEqual(failed.responses, [])


class StorePruning(unittest.TestCase):
    """Prune only objects absent from every verified remaining listing."""

    def setUp(self) -> None:
        self.copy = "/example/staging/" + ROOT
        self.named = f"/example/staging.prune-{ROOT}.named.listing"
        self.listed_copy = f"/example/staging.prune-{ROOT}.copy.listing"
        self.content = f"{'a' * 64}\t7\n"
        self.pin = backupset.ListingPin(f"{ROOT}.listing", len(self.content), hashlib.sha256(self.content.encode()).hexdigest(), 1, 7)
        self.refs = (
            later_ref("old-form", {}, listings={ROOT: self.pin}),
            replace(later_ref("new-form", {}, listings={ROOT: self.pin}),
                    manifest=replace(manifest_with({}), version=backupset.MANIFEST_VERSION, listings={ROOT: self.pin})),
        )
        self.listings = tuple(os.path.join(ref.path, self.pin.file) for ref in self.refs)
        self.stats = {path: cast(os.stat_result, mock.Mock(st_size=self.pin.size)) for path in self.listings}
        self.hash_commands = tuple(("sha256sum", path) for path in self.listings)
        self.responses = tuple(completed(argv, stdout=f"{self.pin.sha256}  {argv[1]}\n") for argv in self.hash_commands)
        self.commands = (
            ("env", "LC_ALL=C", "sort", "-u", "-o", self.named, *self.listings),
            ("find", ".", "-regextype", "posix-basic", "-type", "f", "-regex",
             r"\./\([0-9a-f]\{2\}\)/\([0-9a-f]\{2\}\)/\1\2[0-9a-f]\{60\}",
             "-fprintf", self.listed_copy, r"%f\t%s\n"),
            ("env", "LC_ALL=C", "sort", "-o", self.listed_copy, self.listed_copy),
            ("env", "LC_ALL=C", "join", "-t", "\t", "-j", "1", "-v", "2", self.named, self.listed_copy),
            ("xargs", "-0", "-r", "rm", "-f", "--"),
        )
        self.cleanup = [("unlink", path, {"missing_ok": True}) for path in (self.named, self.listed_copy)]
        self.verified: list[tuple[str, object, object]] = []
        for path, argv in zip(self.listings, self.hash_commands, strict=True):
            self.verified.extend((("stat", path, {}), ("run", argv, {"cwd": None})))
        self.pipeline = [("run", argv, {"cwd": self.copy if index == 1 else None})
                         for index, argv in enumerate(self.commands[:-1])]

    def test_prune_verifies_both_forms_then_removes_only_unnamed_objects(self) -> None:
        unnamed = ("b" * 64, "c" * 64)
        joined = "".join(f"{name}\t9\n" for name in unnamed)
        host = FakeHost((*self.responses, *(completed(argv) for argv in self.commands[:3]),
                         completed(self.commands[3], stdout=joined), completed(self.commands[4])),
                        stats=self.stats, existing=(self.copy,))
        ignored = (later_ref("unpinned", {}), replace(self.refs[0], complete=False), replace(self.refs[0], manifest=None))
        result = bound(host, backupset.RootKind.STORE).prune((*self.refs, *ignored))
        self.assertEqual(result, backuproots.Pruned(2, f"{ROOT}: removed 2 object(s) from the store copy"))
        self.assertEqual(host.calls, [
            *self.cleanup, *self.verified, ("exists", self.copy, {}), *self.pipeline,
            ("run", self.commands[4], {"cwd": self.copy, "input": "".join(f"{name[:2]}/{name[2:4]}/{name}\0" for name in unnamed)}),
            *self.cleanup,
        ])
        self.assertEqual(host.responses, [])

    def test_prune_without_pins_leaves_copy_alone_and_other_kinds_do_nothing(self) -> None:
        host = FakeHost()
        self.assertEqual(bound(host, backupset.RootKind.STORE).prune((later_ref("unpinned", {}),)),
                         backuproots.Pruned(0, f"{ROOT}: the store copy is left as it is; no listing names it"))
        self.assertEqual(host.calls, self.cleanup * 2)
        for kind in (backupset.RootKind.SNAPSHOT, backupset.RootKind.REPOSITORY):
            with self.subTest(kind=kind):
                idle = FakeHost()
                self.assertEqual(bound(idle, kind).prune(self.refs), backuproots.Pruned(0, ""))
                self.assertEqual(idle.calls, [])

    def test_prune_refuses_a_missing_copy_after_verifying_listings(self) -> None:
        host = FakeHost(self.responses, stats=self.stats)
        self.assertEqual(bound(host, backupset.RootKind.STORE).prune(self.refs),
                         Problem(f"store copy for {ROOT} is missing: {self.copy}", ""))
        self.assertEqual(host.calls, [*self.cleanup, *self.verified, ("exists", self.copy, {}), *self.cleanup])

    def test_prune_pin_failure_names_set_and_listing_and_removes_nothing(self) -> None:
        for absent, size, digest, response in (
            (True, self.pin.size, self.pin.sha256, None),
            (False, self.pin.size + 1, self.pin.sha256, None),
            (False, self.pin.size, "d" * 64, None),
            (False, self.pin.size, self.pin.sha256, completed(self.hash_commands[1], returncode=1, stderr="denied")),
            (False, self.pin.size, self.pin.sha256, OSError("unavailable")),
            (False, self.pin.size, self.pin.sha256, completed(self.hash_commands[1], stdout="malformed")),
        ):
            with self.subTest(absent=absent, size=size, digest=digest, response=response):
                stats = dict(self.stats)
                stats[self.listings[1]] = cast(os.stat_result, mock.Mock(st_size=size))
                if absent:
                    stats.pop(self.listings[1])
                bad_hash = response if response is not None else completed(self.hash_commands[1], stdout=f"{digest}  {self.listings[1]}\n")
                host = FakeHost((self.responses[0],) if absent else (self.responses[0], bad_hash), stats=stats, existing=(self.copy,))
                outcome = bound(host, backupset.RootKind.STORE).prune(self.refs)
                self.assertIsInstance(outcome, Problem)
                assert isinstance(outcome, Problem)
                self.assertIn(self.refs[1].label, outcome.problem)
                self.assertIn(self.listings[1], outcome.problem)
                self.assertEqual(outcome.fix, "")
                self.assertEqual(host.calls, [*self.cleanup, *(self.verified[:-1] if absent else self.verified), *self.cleanup])
                self.assertEqual(host.responses, [])

    def test_prune_tool_failures_stop_and_always_unlink_scratch(self) -> None:
        for index, argv in enumerate(self.commands):
            for response in (completed(argv, returncode=1, stderr="denied"), OSError("unavailable")):
                with self.subTest(index=index, response=response):
                    host = FakeHost((*self.responses, *(completed(item) for item in self.commands[:index]), response),
                                    stats=self.stats, existing=(self.copy,))
                    result = bound(host, backupset.RootKind.STORE).prune(self.refs)
                    self.assertIsInstance(result, Problem)
                    assert isinstance(result, Problem)
                    self.assertEqual(result.fix, "")
                    attempted = self.pipeline[:index + 1] if index < 4 else [*self.pipeline, ("run", self.commands[4], {"cwd": self.copy, "input": ""})]
                    self.assertEqual(host.calls, [*self.cleanup, *self.verified, ("exists", self.copy, {}), *attempted, *self.cleanup])
                    self.assertEqual(host.responses, [])

    def test_prune_malformed_join_removes_nothing_and_empty_join_feeds_no_paths(self) -> None:
        for joined in (f"{'b' * 64}\t9\n../escape\t1\n", f"{'b' * 64}\tbad\n", f"{'b' * 64}\t1\textra\n", ""):
            with self.subTest(joined=joined):
                responses = (*self.responses, *(completed(argv) for argv in self.commands[:3]), completed(self.commands[3], stdout=joined))
                host = FakeHost((*responses, completed(self.commands[4])) if not joined else responses,
                                stats=self.stats, existing=(self.copy,))
                outcome = bound(host, backupset.RootKind.STORE).prune(self.refs)
                removal = []
                if joined:
                    self.assertEqual(outcome, Problem(f"store prune listing join for {ROOT} returned a malformed line", ""))
                else:
                    self.assertEqual(outcome, backuproots.Pruned(0, f"{ROOT}: removed 0 object(s) from the store copy"))
                    removal = [("run", self.commands[4], {"cwd": self.copy, "input": ""})]
                self.assertEqual(host.calls, [*self.cleanup, *self.verified, ("exists", self.copy, {}), *self.pipeline, *removal, *self.cleanup])
                self.assertEqual(host.responses, [])

    def test_prune_initial_cleanup_failure_refuses_before_reading_any_listing(self) -> None:
        host = FakeHost()
        original_unlink = host.unlink

        def unlink(path: PathLike, *, missing_ok: bool = False) -> None:
            original_unlink(path, missing_ok=missing_ok)
            raise OSError("denied")

        with mock.patch.object(host, "unlink", side_effect=unlink):
            self.assertEqual(bound(host, backupset.RootKind.STORE).prune(self.refs),
                             Problem(f"store prune for {ROOT} failed: denied", ""))
        self.assertEqual(host.calls, [self.cleanup[0], *self.cleanup])


class ReownRealTree(unittest.TestCase):
    """The re-own applies modes on a real tree and leaves a link's outside referent alone."""

    def test_file_and_directory_modes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            file = directory / "example file"
            file.touch()
            file.chmod(0o600)
            directory.chmod(0o700)
            claims = backuproots.Claims()
            for path, mode in ((file, 0o640), (directory, 0o750)):
                claims.add_owner(str(path), os.getuid(), os.getgid())
                claims.add_mode(str(path), mode)
            self.assertIsNone(claims.apply(RealHost(), "files"))
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o640)
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o750)

    def test_link_is_reowned_without_changing_its_outside_referent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary) / "tree"
            tree.mkdir()
            outside = tree.parent / "outside"
            outside.touch()
            outside.chmod(0o600)
            link = tree / "link"
            link.symlink_to(outside)
            uid, gid = os.getuid(), os.getgid()
            before = outside.stat()
            ids = backupset.AccountIds(uid, gid)
            claims = backuproots.Claims()
            item = backupset.Entry(link.name, "l", 1, uid, gid, 0o777, 100.0, None)
            mapping = backupset.OwnerMap(ids, ids)
            claims.claim(str(link), item, mapping)
            # Following a dangling link fails even when chown would preserve the outside file's ids.
            dangling = tree / "dangling"
            dangling.symlink_to(tree.parent / "missing")
            claims.claim(str(dangling), replace(item, path=dangling.name), mapping)
            self.assertEqual(claims.modes, {})
            self.assertIsNone(claims.apply(RealHost(), "files"))
            after = outside.stat()
            for path in (link, dangling):
                metadata = path.lstat()
                self.assertTrue(stat.S_ISLNK(metadata.st_mode))
                self.assertEqual((metadata.st_uid, metadata.st_gid), (uid, gid))
            self.assertEqual((after.st_uid, after.st_gid, after.st_mode), (before.st_uid, before.st_gid, before.st_mode))


@unittest.skipUnless(shutil.which("sha256sum"), "sha256sum is required for the digest comparison")
class SnapshotRealHashes(unittest.TestCase):
    """Snapshot copies keep the SHA-256 digest of each regular file's bytes."""

    @staticmethod
    def digest(path: Path) -> str:
        with path.open("rb") as source:
            checked = subprocess.run(["sha256sum"], stdin=source, capture_output=True, text=True, check=True)
        return checked.stdout.split()[0]

    def test_names_with_spaces_backslashes_and_newlines_keep_their_digests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(backupset.files_dir(temporary)) / ROOT
            directory.mkdir(parents=True)
            expected: dict[str, str] = {}
            for name in ("two words", "back\\slash", "two\nlines", "all three\\ in\none"):
                file = directory / name
                file.write_bytes(name.encode() + b"\x00\xff")
                expected[name] = self.digest(file)
            (directory / "link").symlink_to(directory / "missing")
            row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
            (root,) = backuproots.taking(RealHost(), (row,), temporary, None)
            result = root.inventory()
            assert isinstance(result, backuproots.Inventoried), result
            self.assertEqual({item.path: item.sha256 for item in result.entries if item.kind == "f"}, expected)
            self.assertTrue(all(item.sha256 is None for item in result.entries if item.kind != "f"))

    def test_hard_linked_copies_in_two_sets_have_the_same_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            first, second = base / "first", base / "second"
            original = Path(backupset.files_dir(first)) / ROOT / "shared"
            linked = Path(backupset.files_dir(second)) / ROOT / original.name
            original.parent.mkdir(parents=True)
            linked.parent.mkdir(parents=True)
            original.write_bytes(b"fictitious shared file")
            linked.hardlink_to(original)
            self.assertTrue(original.samefile(linked))
            expected = self.digest(original)
            row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
            for directory in (first, second):
                with self.subTest(directory=directory.name):
                    (root,) = backuproots.taking(RealHost(), (row,), str(directory), None)
                    result = root.inventory()
                    assert isinstance(result, backuproots.Inventoried), result
                    file, = (item for item in result.entries if item.kind == "f")
                    self.assertEqual((file.path, file.sha256), (original.name, expected))


class StoreRealTools(unittest.TestCase):
    """Real tools take and complete snapshot and store roots."""

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the snapshot copy")
    def test_old_set_verifies_its_archive_credential_and_preserves_the_live_box_state(self) -> None:
        name, credential = backupset.ARCHIVE_CREDENTIAL
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            live = base / "live"
            live.mkdir()
            selected = base / "sets" / "older"
            copy = Path(backupset.files_dir(selected)) / name
            copy.mkdir(parents=True)
            (copy / credential).write_bytes(b"fictitious former credential")
            (copy / "config.yaml").write_bytes(b"fictitious site")
            row = next(root for root in backupset.inventory_roots(str(base)) if root.name == name)
            row = replace(row, source=str(live))
            io = RealHost()
            ids = backupset.AccountIds(os.getuid(), os.getgid())
            entries = tuple(
                entry(file.name, sha256=hashlib.sha256(file.read_bytes()).hexdigest())
                for file in sorted(copy.iterdir())
            )
            ref = replace(previous(), path=str(selected), manifest=manifest_with({name: entries}))
            (root,) = backuproots.held(io, (row,), ref)
            self.assertIsNone(root.verify())

            config = live / credential
            for present in (False, True):
                with self.subTest(present=present):
                    if present:
                        config.write_bytes(b"fictitious current credential on the live box")
                        config.chmod(0o600)
                        before = config.stat()
                    result = root.put_back(ids)
                    assert isinstance(result, backuproots.PutBack), result
                    self.assertEqual(result.claims.entries_claimed, 1)
                    self.assertNotIn(str(config), [path for paths in result.claims.owners.values() for path in paths])
                    self.assertNotIn(str(config), [path for paths in result.claims.modes.values() for path in paths])
                    self.assertEqual((live / "config.yaml").read_bytes(), (copy / "config.yaml").read_bytes())
                    if present:
                        self.assertEqual(config.stat(), before)
                        self.assertEqual(config.read_bytes(), b"fictitious current credential on the live box")
                    else:
                        self.assertFalse(config.exists())

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the snapshot copy")
    def test_live_mode_holds_before_and_after_claims(self) -> None:
        for case in ("recorded", "missing", "overlay"):
            with self.subTest(case=case):
                self._check_live_mode(case)

    def _check_live_mode(self, case: str) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            live = Path(temporary) / "live"
            live.mkdir()
            selected = Path(temporary) / "sets" / "selected"
            copy = Path(backupset.files_dir(selected)) / ROOT
            copy.mkdir(parents=True)
            copy.chmod(0o700 if case == "overlay" else 0o755)
            ids = backupset.AccountIds(os.getuid(), os.getgid())
            recorded = backupset.Entry(backupset.ROOT_ENTRY, "d", 4096, ids.uid, ids.gid, 0o755, 100.0, None)
            entries = () if case == "missing" else (replace(recorded, mode=stat.S_IMODE(copy.stat().st_mode)),)
            ref = replace(previous(), path=str(selected), manifest=manifest_with({ROOT: entries}))
            later: tuple[backupset.SetRef, ...] = ()
            if case == "overlay":
                newest = selected.parent / "newest"
                overlay = Path(backupset.files_dir(newest)) / ROOT
                overlay.mkdir(parents=True)
                overlay.chmod(0o755)
                later = (replace(later_ref("newest", {ROOT: (recorded,)}), path=str(newest)),)
            row = backupset.InventoryRoot(ROOT, str(live), (), backupset.RootKind.SNAPSHOT, True, True)
            io = RealHost()
            (root,) = backuproots.held(io, (row,), ref, later)
            assert isinstance(root, backuproots._HeldSnapshot)
            live.chmod(0o755 if case == "missing" else 0o700)

            outcome = replace(root, layout_mode=0o700).put_back(ids)

            assert isinstance(outcome, backuproots.PutBack), outcome
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o700)
            self.assertIsNone(outcome.claims.apply(io, "files"))
            self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o700)

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store-copy case")
    def test_live_staged_upload_passes_the_shape_check_and_is_not_copied(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            source.mkdir()
            partial = Path(temporary) / "sets" / "current.partial"
            partial.mkdir(parents=True)
            host = RealHost()
            existing = b"invented stored object"
            upload = b"invented streaming upload"
            existing_name = cas.put(host, existing, root=source)
            assert isinstance(existing_name, str)
            copy = Path(backupset.store_copy_dir(temporary, ROOT))
            store = next(row for row in backupset.inventory_roots(temporary) if row.kind == backupset.RootKind.STORE)
            row = backupset.InventoryRoot(ROOT, str(source), store.exclusions, backupset.RootKind.STORE, False)
            (root,) = backuproots.taking(host, (row,), str(partial), None)
            staged: list[Path] = []
            taken: list[backuproots.Taken | Problem] = []

            def pieces() -> Iterator[bytes]:
                yield upload[:1]
                staged.extend((source / cas.STAGING_DIRECTORY).iterdir())
                taken.append(root.take())
                yield upload[1:]

            name = cas.put_stream(host, pieces(), len(upload), root=source)
            self.assertEqual(name, hashlib.sha256(upload).hexdigest())
            assert isinstance(name, str)
            self.assertEqual(len(staged), 1)
            self.assertTrue(staged[0].parent.name.startswith("."))
            self.assertTrue(staged[0].name.startswith("."))
            self.assertEqual(taken, [backuproots.Taken(True, {})])
            self.assertEqual(cas.object_path(existing_name, copy).read_bytes(), existing)
            self.assertFalse(cas.object_path(name, copy).exists())
            self.assertFalse((copy / cas.STAGING_DIRECTORY).exists())
            self.assertEqual(root.complete(), backuproots.Completed(True, 1, f"{ROOT}: 1 object(s)"))
            outcome = root.inventory()
            self.assertIsInstance(outcome, backuproots.Inventoried)
            assert isinstance(outcome, backuproots.Inventoried)
            self.assertEqual(outcome.set_bytes, len(existing) + len(upload))
            self.assertEqual(cas.object_path(name, copy).read_bytes(), upload)
            self.assertFalse((copy / cas.STAGING_DIRECTORY).exists())

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real snapshot case")
    def test_user_written_snapshot_second_pass_adds_and_rewrites_without_deleting(self) -> None:
        """A second pass keeps the first copy's files and counts changed files."""

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "source"
            source.mkdir()
            partial = base / "sets" / "current.partial"
            row = backupset.InventoryRoot(ROOT, str(source), (), backupset.RootKind.SNAPSHOT, True, True)
            (root,) = backuproots.taking(RealHost(), (row,), str(partial), None)
            changed = source / "changed.txt"
            removed = source / "removed.txt"
            changed.write_bytes(b"first")
            removed.write_bytes(b"keep in the set")
            self.assertEqual(root.take(), backuproots.Taken(True, {}))

            changed.write_bytes(b"rewritten after the first pass")
            (source / "arrived.txt").write_bytes(b"new after the first pass")
            removed.unlink()
            self.assertEqual(root.complete(), backuproots.Completed(True, 2, f"{ROOT}: 2 file(s)"))

            copy = Path(backupset.files_dir(partial)) / ROOT
            self.assertEqual((copy / changed.name).read_bytes(), changed.read_bytes())
            self.assertEqual((copy / "arrived.txt").read_bytes(), b"new after the first pass")
            self.assertEqual((copy / removed.name).read_bytes(), b"keep in the set")

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real snapshot overlay case")
    def test_snapshot_overlay_keeps_selected_only_and_recovers_intermediate_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            live = base / "live"
            live.mkdir()
            selected_path = base / "staging" / "sets" / "selected"
            middle_path = base / "staging" / "sets" / "middle"
            newest_path = base / "staging" / "sets" / "newest"

            def copy_with(path: Path, files: Mapping[str, bytes]) -> tuple[backupset.Entry, ...]:
                copy = Path(backupset.files_dir(path)) / ROOT
                copy.mkdir(parents=True)
                entries: list[backupset.Entry] = []
                for name, data in files.items():
                    file = copy / name
                    file.write_bytes(data)
                    details = file.stat()
                    entries.append(backupset.Entry(
                        name, "f", len(data), details.st_uid, details.st_gid,
                        stat.S_IMODE(details.st_mode), details.st_mtime,
                        hashlib.sha256(data).hexdigest(),
                    ))
                return tuple(entries)

            selected_entries = copy_with(selected_path, {
                "shared": b"partial", "selected-only": b"selected bytes",
            })
            middle_entries = copy_with(middle_path, {
                "shared": b"whole uploaded file", "middle-only": b"intermediate bytes",
            })
            newest_entries = copy_with(newest_path, {"newest-only": b"newest bytes"})
            selected = replace(
                previous(), path=str(selected_path),
                manifest=manifest_with({ROOT: selected_entries}),
            )
            middle = replace(later_ref("middle", {ROOT: middle_entries}), path=str(middle_path))
            newest = replace(later_ref("newest", {ROOT: newest_entries}), path=str(newest_path))
            row = backupset.InventoryRoot(ROOT, str(live), (), backupset.RootKind.SNAPSHOT, True, True)
            (root,) = backuproots.held(RealHost(), (row,), selected, (middle, newest))

            self.assertIsNone(root.verify())
            outcome = root.put_back(backupset.AccountIds(os.getuid(), os.getgid()))
            self.assertIsInstance(outcome, backuproots.PutBack)
            assert isinstance(outcome, backuproots.PutBack)
            self.assertEqual(outcome.clauses, (f"{ROOT}: added or rewrote 3 file(s) (with middle, newest)",))
            self.assertEqual(outcome.added, {ROOT: 3})
            self.assertEqual((live / "shared").read_bytes(), b"whole uploaded file")
            self.assertEqual((live / "selected-only").read_bytes(), b"selected bytes")
            self.assertEqual((live / "middle-only").read_bytes(), b"intermediate bytes")
            self.assertEqual((live / "newest-only").read_bytes(), b"newest bytes")

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store-copy case")
    def test_two_passes_include_a_later_object_and_pin_the_listing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            partial = Path(temporary) / "sets" / "current.partial"
            source.mkdir()
            partial.mkdir(parents=True)
            copy = Path(backupset.store_copy_dir(temporary, ROOT))
            row = backupset.InventoryRoot(ROOT, str(source), (".*",), backupset.RootKind.STORE, False)
            (root,) = backuproots.taking(RealHost(), (row,), str(partial), None)

            def put(data: bytes) -> str:
                name = hashlib.sha256(data).hexdigest()
                path = cas.object_path(name, source)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                return name

            first = put(b"first object")
            writer_temporary = cas.object_path(first, source).parent / ".writer-temp"
            writer_temporary.write_bytes(b"uncommitted")
            self.assertEqual(root.take(), backuproots.Taken(True, {}))
            cas.object_path(first, source).unlink()
            second = put(b"second object")
            self.assertEqual(root.complete(), backuproots.Completed(True, 1, f"{ROOT}: 1 object(s)"))
            outcome = root.inventory()
            self.assertIsInstance(outcome, backuproots.Inventoried)
            assert isinstance(outcome, backuproots.Inventoried)
            self.assertEqual(outcome.entries, ())
            self.assertEqual(outcome.set_bytes, len(b"first object") + len(b"second object"))
            assert outcome.pin is not None
            listing_path = Path(backupset.listing_path(partial, ROOT))
            content = listing_path.read_text(encoding="utf-8")
            self.assertEqual(content, "".join(f"{name}\t{size}\n" for name, size in sorted(((first, len(b"first object")), (second, len(b"second object"))))))
            self.assertEqual(outcome.pin, backupset.ListingPin(listing_path.name, len(content.encode()), hashlib.sha256(content.encode()).hexdigest(), 2, outcome.set_bytes))
            for name, data in ((first, b"first object"), (second, b"second object")):
                self.assertEqual(cas.object_path(name, copy).read_bytes(), data)
            self.assertTrue(writer_temporary.exists())
            self.assertFalse((copy / first[:2] / first[2:4] / writer_temporary.name).exists())
            self.assertFalse((partial / "files" / ROOT).exists())
            self.assertEqual(sorted(path.name for path in partial.iterdir()), [listing_path.name])

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store-copy case")
    def test_a_live_object_changed_later_never_replaces_the_copy_every_set_pins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            sets = Path(temporary) / "sets"
            content = b"fictitious intact object"
            name = hashlib.sha256(content).hexdigest()
            live = cas.object_path(name, source)
            live.parent.mkdir(parents=True)
            live.write_bytes(content)
            row = backupset.InventoryRoot(ROOT, str(source), (".*",), backupset.RootKind.STORE, False)
            copied = cas.object_path(name, backupset.store_copy_dir(temporary, ROOT))
            for label in ("first.partial", "second.partial"):
                partial = sets / label
                partial.mkdir(parents=True)
                (root,) = backuproots.taking(RealHost(), (row,), str(partial), None)
                self.assertIsInstance(root.take(), backuproots.Taken)
                self.assertIsInstance(root.complete(), backuproots.Completed)
                self.assertEqual(copied.read_bytes(), content)
                live.write_bytes(b"fictitious damaged bytes, longer")
                os.utime(live, (0, 0))

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store-copy case")
    def test_empty_store_passes_create_an_empty_pinned_listing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            partial = Path(temporary) / "sets" / "current.partial"
            source.mkdir()
            partial.mkdir(parents=True)
            row = backupset.InventoryRoot(ROOT, str(source), (".*",), backupset.RootKind.STORE, False)
            (root,) = backuproots.taking(RealHost(), (row,), str(partial), None)
            self.assertEqual(root.take(), backuproots.Taken(True, {}))
            self.assertEqual(root.complete(), backuproots.Completed(True, 0, f"{ROOT}: 0 object(s)"))
            outcome = root.inventory()
            self.assertEqual(outcome, backuproots.Inventoried(
                (), 0, backupset.ListingPin(f"{ROOT}.listing", 0, hashlib.sha256(b"").hexdigest(), 0, 0),
            ))
            self.assertEqual(Path(backupset.listing_path(partial, ROOT)).read_bytes(), b"")
            self.assertFalse((partial / "files" / ROOT).exists())

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store-copy case")
    def test_two_runs_share_one_copy_and_prune_only_unpinned_objects(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            staging = base / "staging"
            source = base / "live"
            source.mkdir()
            host = RealHost()
            row = backupset.InventoryRoot(ROOT, str(source), (".*",), backupset.RootKind.STORE, False)
            data: dict[str, bytes] = {}

            def put(content: bytes) -> str:
                name = hashlib.sha256(content).hexdigest()
                path = cas.object_path(name, source)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                data[name] = content
                return name

            def finish(root: backuproots.TakingRoot, label: str, names: Sequence[str], finished: datetime) -> backupset.SetRef:
                outcome = root.inventory()
                self.assertIsInstance(outcome, backuproots.Inventoried)
                assert isinstance(outcome, backuproots.Inventoried)
                listing_path = Path(backupset.listing_path(root.partial, ROOT))
                expected = "".join(f"{name}\t{len(data[name])}\n" for name in sorted(names))
                self.assertEqual(listing_path.read_text(), expected)
                pin = backupset.ListingPin(listing_path.name, len(expected.encode()), hashlib.sha256(expected.encode()).hexdigest(), len(names), sum(len(data[name]) for name in names))
                self.assertEqual(outcome, backuproots.Inventoried((), pin.bytes, pin))
                value = replace(manifest_with({}), version=backupset.MANIFEST_VERSION, label=label, finished=finished, listings={ROOT: pin})
                Path(root.partial, backupset.MANIFEST_NAME).write_text(value.to_json())
                final = staging / "sets" / label
                Path(root.partial).rename(final)
                self.assertFalse((final / "files" / ROOT).exists())
                self.assertEqual(sorted(path.name for path in final.iterdir()), [pin.file, backupset.MANIFEST_NAME])
                return backupset.SetRef(label, str(final), finished, True, value)

            shared = put(b"shared across two fictitious backups")
            old_only = put(b"present in the first pass alone")
            first_partial = staging / "sets" / "20251223T000000Z.partial"
            first_partial.mkdir(parents=True)
            (first_root,) = backuproots.taking(host, (row,), str(first_partial), None)
            self.assertEqual(first_root.take(), backuproots.Taken(True, {}))
            cas.object_path(old_only, source).unlink()
            first_late = put(b"arrived after the first archive boundary")
            self.assertEqual(first_root.complete(), backuproots.Completed(True, 1, f"{ROOT}: 1 object(s)"))
            first = finish(first_root, "20251223T000000Z", (shared, old_only, first_late), NOW - timedelta(days=9))
            copy = Path(backupset.store_copy_dir(staging, ROOT))
            shared_before = cas.object_path(shared, copy).stat()
            cas.object_path(first_late, source).unlink()

            second_early = put(b"new in the second backup's first pass")
            second_partial = staging / "sets" / "20260101T000000Z.partial"
            second_partial.mkdir()
            (second_root,) = backuproots.taking(host, (row,), str(second_partial), first)
            self.assertEqual(second_root.take(), backuproots.Taken(True, {}))
            shared_after = cas.object_path(shared, copy).stat()
            self.assertEqual((shared_after.st_ino, shared_after.st_mtime_ns), (shared_before.st_ino, shared_before.st_mtime_ns))
            cas.object_path(second_early, source).unlink()
            second_late = put(b"new in the second backup's second pass")
            self.assertEqual(second_root.complete(), backuproots.Completed(True, 1, f"{ROOT}: 1 object(s)"))
            second = finish(second_root, "20260101T000000Z", (shared, second_early, second_late), NOW)
            for name, content in data.items():
                self.assertEqual(cas.object_path(name, copy).read_bytes(), content)

            with mock.patch.object(backupset, "STAGING", str(staging)), mock.patch.object(backupset, "SETS_DIR", str(staging / "sets")):
                stage, removed = backup._prune_stage(host, now=NOW, local_days=7, final=second.path, roots=(second_root,))
            self.assertEqual((stage.ok, removed, stage.detail), (True, 1, f"pruned 1 old set(s); {ROOT}: removed 2 object(s) from the store copy"))
            self.assertFalse(Path(first.path).exists())
            self.assertTrue(Path(second.path).exists())
            for name in (old_only, first_late):
                self.assertFalse(cas.object_path(name, copy).exists())
                self.assertTrue(cas.object_path(name, copy).parent.is_dir())
            for name in (shared, second_early, second_late):
                self.assertEqual(cas.object_path(name, copy).read_bytes(), data[name])
            self.assertFalse(Path(f"{staging}.prune-{ROOT}.named.listing").exists())
            self.assertFalse(Path(f"{staging}.prune-{ROOT}.copy.listing").exists())

    def test_old_form_listing_pins_objects_until_its_set_is_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            staging = Path(temporary) / "staging"
            copy = Path(backupset.store_copy_dir(staging, ROOT))
            data = {hashlib.sha256(content).hexdigest(): content for content in (b"shared", b"old only", b"new only")}
            shared, old_only, new_only = data
            for name, content in data.items():
                path = cas.object_path(name, copy)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            refs = []
            for version, label, names, finished in (
                (1, "20251226T000000Z", (shared, old_only), NOW - timedelta(days=6)),
                (backupset.MANIFEST_VERSION, "20260101T000000Z", (shared, new_only), NOW),
            ):
                set_path = staging / "sets" / label
                set_path.mkdir(parents=True)
                if version == 1:
                    for name in names:
                        path = cas.object_path(name, set_path / "files" / ROOT)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data[name])
                listing = "".join(f"{name}\t{len(data[name])}\n" for name in sorted(names))
                pin = backupset.ListingPin(f"{ROOT}.listing", len(listing.encode()), hashlib.sha256(listing.encode()).hexdigest(), len(names), sum(len(data[name]) for name in names))
                (set_path / pin.file).write_text(listing)
                value = replace(manifest_with({}), version=version, label=label, finished=finished, listings={ROOT: pin})
                (set_path / backupset.MANIFEST_NAME).write_text(value.to_json())
                refs.append(backupset.SetRef(label, str(set_path), finished, True, value))
            old, current = refs
            row = backupset.InventoryRoot(ROOT, "/example/unused-live", (".*",), backupset.RootKind.STORE, False)
            (root,) = backuproots.taking(RealHost(), (row,), str(staging / "sets" / "current.partial"), None)
            with mock.patch.object(backupset, "STAGING", str(staging)), mock.patch.object(backupset, "SETS_DIR", str(staging / "sets")):
                stage, removed = backup._prune_stage(RealHost(), now=NOW, local_days=7, final=current.path, roots=(root,))
                self.assertEqual((stage.ok, removed, stage.detail), (True, 0, f"pruned 0 old set(s); {ROOT}: removed 0 object(s) from the store copy"))
                self.assertTrue(cas.object_path(old_only, copy).exists())
                stage, removed = backup._prune_stage(RealHost(), now=NOW + timedelta(days=2), local_days=7, final=current.path, roots=(root,))
            self.assertEqual((stage.ok, removed, stage.detail), (True, 1, f"pruned 1 old set(s); {ROOT}: removed 1 object(s) from the store copy"))
            self.assertFalse(Path(old.path).exists())
            self.assertFalse(cas.object_path(old_only, copy).exists())
            self.assertTrue(Path(current.path).exists())
            self.assertFalse((Path(current.path) / "files" / ROOT).exists())
            for name in (shared, new_only):
                self.assertEqual(cas.object_path(name, copy).read_bytes(), data[name])

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store put-back case")
    def test_put_back_adds_only_intact_missing_objects_and_keeps_live_files(self) -> None:
        for version in (1, backupset.MANIFEST_VERSION):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                source = base / "live"
                source.mkdir()
                source.chmod(cas.DIRECTORY_MODE)
                set_path = base / "staging" / "sets" / "current"
                set_path.mkdir(parents=True)
                value = replace(manifest_with({}), version=version)
                copy = Path(backupset.store_copy(base / "staging", set_path, value, ROOT))
                copy.mkdir(parents=True)

                def put(directory: Path, data: bytes, *, name: str | None = None) -> str:
                    object_name = name or hashlib.sha256(data).hexdigest()
                    object_path = cas.object_path(object_name, directory)
                    object_path.parent.mkdir(parents=True, exist_ok=True)
                    object_path.write_bytes(data)
                    return object_name

                held_name = put(copy, b"held in the set")
                put(source, b"different live bytes", name=held_name)
                damaged_name = put(copy, b"damaged copy", name=hashlib.sha256(b"original bytes").hexdigest())
                added_name = put(copy, b"new object")
                live_only = put(source, b"live only")
                names_and_sizes = sorted(
                    ((held_name, len(b"held in the set")), (damaged_name, len(b"damaged copy")),
                     (added_name, len(b"new object")))
                )
                content = "".join(f"{name}\t{size}\n" for name, size in names_and_sizes)
                listing_path = Path(backupset.listing_path(set_path, ROOT))
                listing_path.write_text(content, encoding="utf-8")
                pin = backupset.ListingPin(
                    listing_path.name, len(content.encode()), hashlib.sha256(content.encode()).hexdigest(),
                    len(names_and_sizes), sum(size for _, size in names_and_sizes),
                )
                manifest = replace(value, listings={ROOT: pin})
                unlisted = None
                if manifest.store_in_staging:
                    unlisted = put(copy, b"pinned by another fictitious set")
                ref = backupset.SetRef("current", str(set_path), NOW, True, manifest)
                row = backupset.InventoryRoot(ROOT, str(source), (), backupset.RootKind.STORE, False)
                with mock.patch.object(backupset, "STAGING", str(base / "staging")):
                    (root,) = backuproots.held(RealHost(), (row,), ref)
                    self.assertIsNone(root.verify())
                    walk_dir = base / "walk"
                    walk_dir.mkdir()
                    self.assertEqual(root.walk(str(walk_dir)), backuproots.StoreWalk(
                        pin.objects, pin.bytes, tuple(name for name, _ in names_and_sizes), (damaged_name,),
                    ))
                    outcome = root.put_back(backupset.AccountIds(2000, 2000))
                self.assertIsInstance(outcome, backuproots.PutBack)
                assert isinstance(outcome, backuproots.PutBack)
                self.assertEqual(outcome.counts, {ROOT: backuproots.StoreCounts(1, 1)})
                self.assertEqual(outcome.clauses, (f"{ROOT}: added 1 object(s), 1 left out",))
                self.assertIn(damaged_name, outcome.closing_lines[0])
                self.assertEqual(cas.object_path(held_name, source).read_bytes(), b"different live bytes")
                self.assertEqual(cas.object_path(live_only, source).read_bytes(), b"live only")
                self.assertFalse(cas.object_path(damaged_name, source).exists())
                if unlisted is not None:
                    self.assertFalse(cas.object_path(unlisted, source).exists())
                added_path = cas.object_path(added_name, source)
                self.assertEqual(added_path.read_bytes(), b"new object")
                self.assertEqual(stat.S_IMODE(added_path.stat().st_mode), cas.OBJECT_MODE)
                self.assertEqual(stat.S_IMODE(added_path.parent.stat().st_mode), cas.DIRECTORY_MODE)
                self.assertFalse((base / f"staging.live-{ROOT}.listing").exists())

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the real store put-back case")
    def test_later_copy_repairs_a_damaged_object_and_adds_its_own_object(self) -> None:
        for selected_version, later_version in ((1, 1), (1, 2), (2, 1), (2, 2)):
            with self.subTest(selected=selected_version, later=later_version), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                source = base / "live"
                source.mkdir()
                source.chmod(cas.DIRECTORY_MODE)
                selected_path = base / "staging" / "sets" / "selected"
                later_path = base / "staging" / "sets" / "later"

                def put(directory: Path, data: bytes, *, name: str | None = None) -> str:
                    object_name = name or hashlib.sha256(data).hexdigest()
                    path = cas.object_path(object_name, directory)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    return object_name

                selected_path.mkdir(parents=True)
                later_path.mkdir(parents=True)
                selected_manifest = replace(manifest_with({}), version=selected_version)
                later_manifest = replace(manifest_with({}), version=later_version)
                selected_copy = Path(backupset.store_copy(base / "staging", selected_path, selected_manifest, ROOT))
                later_copy = Path(backupset.store_copy(base / "staging", later_path, later_manifest, ROOT))
                selected_good = put(selected_copy, b"selected object")
                repaired = put(selected_copy, b"damaged object", name=hashlib.sha256(b"whole object").hexdigest())
                put(later_copy, b"whole object")
                later_only = put(later_copy, b"later object")
                live_only = put(source, b"live object")

                def pin_for(set_path: Path, sizes: Mapping[str, int]) -> backupset.ListingPin:
                    content = "".join(f"{name}\t{size}\n" for name, size in sorted(sizes.items()))
                    listing_path = Path(backupset.listing_path(set_path, ROOT))
                    listing_path.write_text(content, encoding="utf-8")
                    return backupset.ListingPin(
                        listing_path.name, len(content.encode()), hashlib.sha256(content.encode()).hexdigest(),
                        len(sizes), sum(sizes.values()),
                    )

                selected_pin = pin_for(selected_path, {selected_good: len(b"selected object"), repaired: len(b"damaged object")})
                later_pin = pin_for(later_path, {repaired: len(b"whole object"), later_only: len(b"later object")})
                selected = backupset.SetRef(
                    "selected", str(selected_path), NOW, True,
                    replace(selected_manifest, listings={ROOT: selected_pin}),
                )
                later = backupset.SetRef(
                    "later", str(later_path), NOW, True,
                    replace(later_manifest, listings={ROOT: later_pin}),
                )
                row = backupset.InventoryRoot(ROOT, str(source), (), backupset.RootKind.STORE, False)
                with mock.patch.object(backupset, "STAGING", str(base / "staging")):
                    (root,) = backuproots.held(RealHost(), (row,), selected, (later,))
                    self.assertIsNone(root.verify())
                    outcome = root.put_back(backupset.AccountIds(2000, 2000))
                self.assertIsInstance(outcome, backuproots.PutBack)
                assert isinstance(outcome, backuproots.PutBack)
                self.assertEqual(outcome.counts, {ROOT: backuproots.StoreCounts(3, 0)})
                self.assertEqual(outcome.clauses, (f"{ROOT}: added 3 object(s), 0 left out (with later)",))
                self.assertEqual(outcome.closing_lines, ())
                for name, expected in ((selected_good, b"selected object"), (repaired, b"whole object"),
                                       (later_only, b"later object"), (live_only, b"live object")):
                    self.assertEqual(cas.object_path(name, source).read_bytes(), expected)
                for name in (selected_good, repaired, later_only):
                    path = cas.object_path(name, source)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), cas.OBJECT_MODE)
                    self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), cas.DIRECTORY_MODE)


class Inventory(unittest.TestCase):
    def test_snapshot_lists_then_hashes_sorted_entries_and_counts_files(self) -> None:
        directory = os.path.join(backupset.files_dir(PARTIAL), ROOT)
        find_argv = ("find", directory, "-printf", backupset.FIND_FORMAT)
        data = b"\xff" * cas.READ_PIECE_BYTES + b"fictitious final piece"
        large = entry("z-large", size=len(data))
        empty = entry("a-empty", size=0)
        host = FakeHost((completed(find_argv, stdout=listing(large, empty)),))
        large_path = os.path.join(directory, large.path)
        empty_path = os.path.join(directory, empty.path)
        host.contents = {large_path: data, empty_path: b""}

        outcome = bound(host, backupset.RootKind.SNAPSHOT).inventory()

        self.assertEqual(
            outcome,
            backuproots.Inventoried(
                (
                    backupset.Entry(".", "d", 4096, 1000, 1000, 0o755, 100.0, None),
                    replace(empty, sha256=hashlib.sha256(b"").hexdigest()),
                    replace(large, sha256=hashlib.sha256(data).hexdigest()),
                ),
                len(data),
            ),
        )
        self.assertEqual(host.calls, [
            ("run", find_argv, {}),
            ("read_pieces", empty_path, cas.READ_PIECE_BYTES),
            ("read_pieces", large_path, cas.READ_PIECE_BYTES),
        ])
        self.assertEqual(host.responses, [])

    def test_repository_carries_unchanged_hashes_and_hashes_mutable_files(self) -> None:
        old_hash = "e" * 64
        old = previous(entry("old.dat", sha256=old_hash), entry("backup.info", sha256="f" * 64))
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        hash_argv = ("sha256sum", "--", os.path.join(SOURCE, "backup.info"), os.path.join(SOURCE, "new.dat"))
        host = FakeHost(
            (
                completed(find_argv, stdout=listing(entry("new.dat"), entry("old.dat"), entry("backup.info"))),
                completed(
                    hash_argv,
                    stdout=f"{'a' * 64}  {SOURCE}/backup.info\n{'b' * 64}  {SOURCE}/new.dat\n",
                ),
            )
        )

        outcome = bound(host, backupset.RootKind.REPOSITORY, old).inventory()

        self.assertEqual(
            outcome,
            backuproots.Inventoried(
                (
                    backupset.Entry(".", "d", 4096, 1000, 1000, 0o755, 100.0, None),
                    entry("backup.info", sha256="a" * 64),
                    entry("new.dat", sha256="b" * 64),
                    entry("old.dat", sha256=old_hash),
                ),
                0,
            ),
        )
        self.assertEqual(host.calls, [("run", find_argv, {}), ("run", hash_argv, {})])

    def test_repository_hashes_in_chunks_of_two_hundred(self) -> None:
        paths = tuple(f"file-{number:03}" for number in range(201))
        entries = tuple(entry(path) for path in paths)
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        first_argv = ("sha256sum", "--", *(os.path.join(SOURCE, path) for path in paths[:200]))
        last_argv = ("sha256sum", "--", os.path.join(SOURCE, paths[200]))
        host = FakeHost(
            (
                completed(find_argv, stdout=listing(*entries)),
                completed(first_argv, stdout="".join(f"{'a' * 64}  {SOURCE}/{path}\n" for path in paths[:200])),
                completed(last_argv, stdout=f"{'a' * 64}  {SOURCE}/{paths[200]}\n"),
            )
        )

        outcome = bound(host, backupset.RootKind.REPOSITORY).inventory()

        self.assertIsInstance(outcome, backuproots.Inventoried)
        assert isinstance(outcome, backuproots.Inventoried)
        self.assertEqual(outcome.set_bytes, 0)
        self.assertEqual(tuple(item.path for item in outcome.entries[1:]), paths)
        self.assertTrue(all(item.sha256 == "a" * 64 for item in outcome.entries[1:]))
        self.assertEqual(
            host.calls,
            [("run", find_argv, {}), ("run", first_argv, {}), ("run", last_argv, {})],
        )

    def test_snapshot_and_repository_return_exact_listing_and_hash_refusals(self) -> None:
        for kind in (backupset.RootKind.SNAPSHOT, backupset.RootKind.REPOSITORY):
            directory = os.path.join(backupset.files_dir(PARTIAL), ROOT) if kind is backupset.RootKind.SNAPSHOT else SOURCE
            find_argv = ("find", directory, "-printf", backupset.FIND_FORMAT)
            cases: tuple[tuple[str, tuple[subprocess.CompletedProcess[str] | OSError, ...], str, tuple[tuple[str, ...], ...]], ...] = (
                ("find status", (completed(find_argv, returncode=1, stderr="denied"),), f"find failed for {directory}: denied", (find_argv,)),
                ("find raised", (OSError("unavailable"),), f"find failed for {directory}: unavailable", (find_argv,)),
                ("find parse", (completed(find_argv, stdout="bad\0"),), f"find listing was malformed for {directory}: find listing record 1 has the wrong field count", (find_argv,)),
            )
            if kind is backupset.RootKind.REPOSITORY:
                hash_argv = ("sha256sum", "--", os.path.join(directory, "file"))
                cases += (
                    ("hash status", (completed(find_argv, stdout=listing(entry("file"))), completed(hash_argv, returncode=1, stderr="denied")), f"hashing failed for {directory}: denied", (find_argv, hash_argv)),
                    ("hash raised", (completed(find_argv, stdout=listing(entry("file"))), OSError("unavailable")), f"hashing failed for {directory}: unavailable", (find_argv, hash_argv)),
                    ("hash parse", (completed(find_argv, stdout=listing(entry("file"))), completed(hash_argv, stdout="bad\n")), f"hash listing was malformed for {directory}: sha256sum line 1 is malformed", (find_argv, hash_argv)),
                )
            for label, responses, detail, expected_argv in cases:
                with self.subTest(kind=kind, case=label):
                    host = FakeHost(responses)
                    self.assertEqual(bound(host, kind).inventory(), Problem(detail, ""))
                    self.assertEqual(host.calls, [("run", argv, {}) for argv in expected_argv])
                    self.assertEqual(host.responses, [])

    def test_snapshot_read_failure_reports_only_root_progress_and_error(self) -> None:
        directory = os.path.join(backupset.files_dir(PARTIAL), ROOT)
        find_argv = ("find", directory, "-printf", backupset.FIND_FORMAT)
        first = entry("a-first")
        private = entry("fictitious client letter.pdf")
        path = os.path.join(directory, private.path)
        for error, kind in (
            (PermissionError(errno.EACCES, f"denied {path}", path), "PermissionError (EACCES)"),
            (OSError(path), "OSError"),
            (ValueError(path), "ValueError"),
            (OverflowError(path), "OverflowError"),
        ):
            with self.subTest(kind=kind):
                host = FakeHost((completed(find_argv, stdout=listing(first, private, entry("last"))),))
                host.contents = {os.path.join(directory, first.path): b"example", path: error}
                self.assertEqual(
                    bound(host, backupset.RootKind.SNAPSHOT).inventory(),
                    Problem(f"hashing failed for {ROOT} after 1 of 3 file(s): {kind}", ""),
                )
                self.assertEqual(host.calls, [
                    ("run", find_argv, {}),
                    ("read_pieces", os.path.join(directory, first.path), cas.READ_PIECE_BYTES),
                    ("read_pieces", path, cas.READ_PIECE_BYTES),
                ])

    def test_merge_hashes_keeps_its_own_fix(self) -> None:
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        hash_argv = ("sha256sum", "--", os.path.join(SOURCE, "file"))
        host = FakeHost((completed(find_argv, stdout=listing(entry("file"))), completed(hash_argv)))

        outcome = bound(host, backupset.RootKind.REPOSITORY).inventory()
        expected = backupset.merge_hashes((entry("file"),), {})

        self.assertIsInstance(expected, Problem)
        self.assertEqual(outcome, expected)
        assert isinstance(outcome, Problem)
        self.assertTrue(outcome.fix)
        self.assertEqual(host.calls, [("run", find_argv, {}), ("run", hash_argv, {})])


class Check(unittest.TestCase):
    def test_snapshot_samples_one_percent_and_verify_all_keeps_manifest_order(self) -> None:
        paths = tuple(f"file-{number:03}" for number in range(201))
        recorded = tuple(entry(path, sha256="a" * 64) for path in reversed(paths))
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        (root,) = backuproots.pushed(cast(Host, FakeHost()), (row,), manifest_with({ROOT: recorded}), "pre-example")
        place = f"sets/pre-example/{backupset.FILES_DIR}/{ROOT}"

        self.assertEqual(
            root.check(verify_all=False),
            backuproots.Checked(
                (),
                tuple((f"{place}/{path}", "a" * 64) for path in (paths[0], paths[100], paths[200])),
            ),
        )
        self.assertEqual(
            root.check(verify_all=True),
            backuproots.Checked((), tuple((f"{place}/{path}", "a" * 64) for path in reversed(paths))),
        )

    def test_repository_adds_mandatory_files_before_the_sample(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        special = (
            f"backup/{pgbackrest.STANZA}/backup.info",
            f"archive/{pgbackrest.STANZA}/archive.info",
            f"backup/{pgbackrest.STANZA}/example-backup/backup.manifest",
        )
        recorded = tuple(entry(path, sha256=character * 64) for path, character in zip(special, "abc", strict=True))
        (root,) = backuproots.pushed(cast(Host, FakeHost()), (row,), manifest_with({ROOT: recorded}), "pre-example")
        place = os.path.relpath(source, backupset.STAGING)

        self.assertEqual(
            root.check(verify_all=False),
            backuproots.Checked(
                tuple((f"{place}/{path}", character * 64) for path, character in zip(special, "abc", strict=True)),
                ((f"{place}/{special[1]}", "b" * 64),),
            ),
        )
        self.assertEqual(
            root.check(verify_all=True),
            backuproots.Checked(
                tuple((f"{place}/{path}", character * 64) for path, character in zip(special, "abc", strict=True)),
                tuple((f"{place}/{path}", character * 64) for path, character in zip(special, "abc", strict=True)),
            ),
        )

    def test_repository_refuses_each_missing_mandatory_file(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        special = (
            f"backup/{pgbackrest.STANZA}/backup.info",
            f"archive/{pgbackrest.STANZA}/archive.info",
            f"backup/{pgbackrest.STANZA}/example-backup/backup.manifest",
        )
        for missing in special:
            with self.subTest(missing=missing):
                recorded = tuple(entry(path, sha256="a" * 64) for path in special if path != missing)
                (root,) = backuproots.pushed(cast(Host, FakeHost()), (row,), manifest_with({ROOT: recorded}), "pre-example")
                self.assertEqual(
                    root.check(verify_all=False),
                    Problem(f"the set's repository inventory lacks {missing}", ""),
                )

    def test_unknown_name_uses_snapshot_layout_and_missing_snapshot_is_empty(self) -> None:
        known = backupset.InventoryRoot("known", SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        recorded = entry("file", sha256="a" * 64)
        roots = backuproots.pushed(
            cast(Host, FakeHost()), (known,), manifest_with({"unknown": (recorded,)}), "pre-example"
        )

        self.assertEqual(tuple(root.name for root in roots), ("known", "unknown"))
        self.assertEqual(roots[0].check(verify_all=False), backuproots.Checked((), ()))
        self.assertEqual(
            roots[1].check(verify_all=False),
            backuproots.Checked(
                (), ((f"sets/pre-example/{backupset.FILES_DIR}/unknown/file", "a" * 64),)
            ),
        )

    def test_missing_repository_refuses_its_first_mandatory_file(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        (root,) = backuproots.pushed(cast(Host, FakeHost()), (row,), manifest_with({}), "pre-example")

        self.assertEqual(
            root.check(verify_all=False),
            Problem(f"the set's repository inventory lacks backup/{pgbackrest.STANZA}/backup.info", ""),
        )


class StoreCheck(unittest.TestCase):
    """A pushed store contributes its listing and a bounded object sample."""

    def test_listing_is_mandatory_and_sample_uses_every_hundredth_line(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        lines = tuple(f"{index:064x}\t7\n" for index in range(201))
        pin = backupset.ListingPin(f"{ROOT}.listing", len("".join(lines)), "c" * 64, len(lines), 7 * len(lines))
        value = replace(manifest_with({}), listings={ROOT: pin})
        listing_path = os.path.join(backupset.set_dir("pre-example"), pin.file)
        awk_argv = ("awk", "NR % 100 == 1", listing_path)
        sample = "".join(lines[index] for index in (0, 100, 200))
        host = FakeHost((completed(awk_argv, stdout=sample),), files={listing_path: "".join(lines)})
        (root,) = backuproots.pushed(cast(Host, host), (row,), value, "pre-example")

        place = f"sets/pre-example/{backupset.FILES_DIR}/{ROOT}"
        mandatory = ((f"sets/pre-example/{pin.file}", pin.sha256),)
        expected_sample = tuple(
            (f"{place}/{name[:2]}/{name[2:4]}/{name}", name)
            for name in (f"{index:064x}" for index in (0, 100, 200))
        )
        self.assertEqual(root.check(verify_all=False), backuproots.Checked(mandatory, expected_sample))
        self.assertEqual(host.calls, [("run", awk_argv, {"cwd": None})])
        self.assertEqual(host.responses, [])

        all_sample = tuple(
            (f"{place}/{name[:2]}/{name[2:4]}/{name}", name)
            for name in (f"{index:064x}" for index in range(201))
        )
        self.assertEqual(root.check(verify_all=True), backuproots.Checked(mandatory, all_sample))
        self.assertEqual(host.calls[-1], ("read_text", listing_path, {}))

    def test_store_without_pin_checks_nothing_and_arrival_uses_pin_bytes(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        host = FakeHost()
        (unlisted,) = backuproots.pushed(cast(Host, host), (row,), manifest_with({}), "pre-example")
        self.assertEqual(unlisted.check(verify_all=False), backuproots.Checked((), ()))
        self.assertEqual(unlisted.check(verify_all=True), backuproots.Checked((), ()))
        self.assertEqual(unlisted.arrived(None), 0)
        self.assertEqual(host.calls, [])

        pin = backupset.ListingPin(f"{ROOT}.listing", 10, "a" * 64, 2, 100)
        current = replace(manifest_with({}), listings={ROOT: pin})
        (root,) = backuproots.pushed(cast(Host, host), (row,), current, "pre-example")
        self.assertEqual(root.arrived(None), pin.bytes)
        for previous_bytes, expected in ((0, 100), (40, 60), (100, 0), (120, 0)):
            with self.subTest(previous_bytes=previous_bytes):
                older = replace(current, listings={ROOT: replace(pin, bytes=previous_bytes)})
                self.assertEqual(root.arrived(older), expected)
        self.assertEqual(root.arrived(manifest_with({})), pin.bytes)
        for kind in (backupset.RootKind.SNAPSHOT, backupset.RootKind.REPOSITORY):
            with self.subTest(kind=kind):
                source = SOURCE if kind is backupset.RootKind.SNAPSHOT else os.path.join(backupset.STAGING, ROOT)
                other_row = backupset.InventoryRoot(ROOT, source, (), kind, False)
                (other,) = backuproots.pushed(cast(Host, host), (other_row,), current, "pre-example")
                self.assertEqual(other.arrived(None), 0)
                self.assertEqual(other.arrived(current), 0)

    def test_listing_tool_failure_and_malformed_line_refuse(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "a" * 64, 0, 0)
        value = replace(manifest_with({}), listings={ROOT: pin})
        listing_path = os.path.join(backupset.set_dir("pre-example"), pin.file)
        awk_argv = ("awk", "NR % 100 == 1", listing_path)
        failed = FakeHost((completed(awk_argv, returncode=1, stderr="denied"),))
        (root,) = backuproots.pushed(cast(Host, failed), (row,), value, "pre-example")
        self.assertEqual(root.check(verify_all=False), Problem(f"store listing sample for {ROOT} failed: denied", ""))
        malformed = FakeHost((completed(awk_argv, stdout="../bad\t7\n"),))
        (root,) = backuproots.pushed(cast(Host, malformed), (row,), value, "pre-example")
        self.assertEqual(root.check(verify_all=False), Problem(f"store listing sample line 1 is malformed for {ROOT}", ""))


def tree_stat(directories: Sequence[str], files: Sequence[str]) -> subprocess.CompletedProcess[str]:
    argv = ("stat", "-c", "%f", "--", *directories, *files)
    return completed(argv, stdout="41ed\n" * len(directories) + "81a4\n" * len(files))


class Fetch(unittest.TestCase):
    def test_settle_maps_inventory_then_owns_and_modes_the_staging_skeleton(self) -> None:
        side = os.path.dirname(os.path.dirname(PREVIOUS))
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        directory = backupset.Entry(".", "d", 4096, 1000, 1000, 0o755, 100.0, None)
        item = entry("file")
        recorded = backupset.AccountIds(item.uid, item.gid)
        local = backupset.AccountIds(2000, 2001)
        ref = later_ref("example", {ROOT: (directory, item)}, ids=recorded)
        older = later_ref("earlier", {})
        sets = (ref, older)
        base = os.path.join(backupset.files_dir(ref.path), ROOT, "")
        find = ("find", base, "-printf", backupset.FIND_FORMAT)
        push = os.path.join(side, backupset.PUSH_RECORD_NAME)
        manifests = [os.path.join(value.path, backupset.MANIFEST_NAME) for value in sets]
        tarballs = [os.path.join(value.path, backupset.TARBALL_NAME) for value in sets]
        skeleton = [backupset.sets_dir(side)]
        for value in sets:
            skeleton.extend((value.path, backupset.files_dir(value.path)))
        staging = ("chown", "gideon:gideon", "--", side)
        records = (push, manifests[0], tarballs[0], manifests[1], tarballs[1])
        inspection = tree_stat(
            (side, *skeleton, base.rstrip("/")),
            (push, manifests[0], tarballs[0], manifests[1], tarballs[1]),
        )
        host = FakeHost((inspection, completed(find, stdout=listing(item)), completed(staging)))
        result = backuproots.settle(cast(LchownHost, host), (row,), side, sets, local, "/example/rendered")
        self.assertEqual(result, backuproots.Settled(entries_claimed=2, gideon_owned=2, no_record_sets=1))
        self.assertEqual(host.calls, [
            ("run", tuple(inspection.args), {}),
            ("run", find, {}),
            ("chown", base + ".", (local.uid, local.gid)),
            ("chown", base + item.path, (local.uid, local.gid)),
            ("chmod", base + item.path, item.mode),
            ("chmod", base + ".", directory.mode),
            *(("chown", path, (0, 0)) for path in (*records, *skeleton)),
            ("run", staging, {"input": None, "timeout": None}),
            ("chmod", side, backuproots.staging_mode()),
            *(("chmod", path, 0o755) for path in skeleton),
            *(("chmod", path, 0o600) for path in tarballs),
            *(("chmod", path, 0o644) for path in (push, *manifests)),
        ])
        self.assertEqual(host.responses, [])

    def test_settle_stops_at_a_failed_claim_or_staging_owner(self) -> None:
        side = "/example/side"
        push = os.path.join(side, backupset.PUSH_RECORD_NAME)
        staging = ("chown", "gideon:gideon", "--", side)
        for failure, expected in (
            (push, Problem("fetch: owner changes failed after 0 of 2: PermissionError (EACCES)", "")),
            (None, Problem("re-owned the staging root: denied", "")),
        ):
            with self.subTest(expected=expected):
                inspection = tree_stat((side, backupset.sets_dir(side)), (push,))
                host = FakeHost((inspection,) if failure else (inspection, completed(staging, returncode=1, stderr="denied")))
                host.fail_owner = failure
                result = backuproots.settle(
                    cast(LchownHost, host), (), side, (), backupset.AccountIds(2000, 2001), "/example/rendered",
                )
                self.assertEqual(result, expected)
                self.assertEqual(host.calls[-1][0], "chown" if failure else "run")
                self.assertEqual(host.responses, [])

    def test_settle_refuses_a_link_at_the_store_copy_whose_root_lists_no_entries(self) -> None:
        side = os.path.dirname(os.path.dirname(PREVIOUS))
        store = "example-store"
        row = backupset.InventoryRoot(store, os.path.join(backupset.STAGING, store), (".*",), backupset.RootKind.STORE, False)
        pin = backupset.ListingPin("example.listing", 0, hashlib.sha256(b"").hexdigest(), 0, 0)
        ref = later_ref("example", {}, listings={store: pin})
        (bound,) = backuproots.fetched(cast(LchownHost, FakeHost(())), (row,), side, (ref,))
        self.assertEqual(bound.entries, ())
        base = bound.base.rstrip("/")
        directories = (side, backupset.sets_dir(side), ref.path, backupset.files_dir(ref.path), base)
        files = (
            os.path.join(side, backupset.PUSH_RECORD_NAME), os.path.join(ref.path, backupset.MANIFEST_NAME),
            os.path.join(ref.path, backupset.TARBALL_NAME), os.path.join(ref.path, pin.file),
        )
        response = tree_stat(directories, files)
        modes = response.stdout.splitlines()
        modes[directories.index(base)] = "a1ff"
        response.stdout = "\n".join(modes) + "\n"
        host = FakeHost((response,))
        problem = backuproots.settle(
            cast(LchownHost, host), (row,), side, (ref,), backupset.AccountIds(2000, 2001), "/example/rendered",
        )
        self.assertEqual(problem, Problem(f"the fetched tree holds a symbolic link at {base}", ""))
        self.assertEqual(host.calls, [("run", tuple(response.args), {})])

    def test_settle_refuses_links_and_missing_paths_before_arrival_or_ownership_changes(self) -> None:
        side = os.path.dirname(os.path.dirname(PREVIOUS))
        row = backupset.InventoryRoot(ROOT, os.path.join(backupset.STAGING, ROOT), (), backupset.RootKind.REPOSITORY, False)
        pin = backupset.ListingPin("example.listing", 0, hashlib.sha256(b"").hexdigest(), 0, 0)
        ref = later_ref("example", {ROOT: (entry("example-file"),)}, listings={"example-store": pin})
        files_dir = backupset.files_dir(ref.path)
        base = os.path.join(side, ROOT)
        tarball = os.path.join(ref.path, backupset.TARBALL_NAME)
        listing_path = os.path.join(ref.path, pin.file)
        directories = (side, backupset.sets_dir(side), ref.path, files_dir, base)
        files = (
            os.path.join(side, backupset.PUSH_RECORD_NAME),
            os.path.join(ref.path, backupset.MANIFEST_NAME), tarball, listing_path,
        )
        paths = (*directories, *files)
        for path in (ref.path, files_dir, base, tarball, listing_path):
            with self.subTest(path=path):
                response = tree_stat(directories, files)
                kinds = response.stdout.splitlines()
                kinds[paths.index(path)] = "a1ff"
                response.stdout = "\n".join(kinds) + "\n"
                host = FakeHost((response,))
                problem = backuproots.settle(
                    cast(LchownHost, host), (row,), side, (ref,), backupset.AccountIds(2000, 2001), "/example/rendered",
                )
                self.assertEqual(problem, Problem(f"the fetched tree holds a symbolic link at {path}", ""))
                self.assertEqual(host.calls, [("run", tuple(response.args), {})])

        missing = tree_stat(directories, files)
        missing.returncode = 1
        missing.stdout = missing.stdout.removesuffix("81a4\n")
        host = FakeHost((missing,))
        problem = backuproots.settle(
            cast(LchownHost, host), (row,), side, (ref,), backupset.AccountIds(2000, 2001), "/example/rendered",
        )
        self.assertEqual(problem, Problem("the fetched tree lacks a set's record, manifest, tarball, or directory", ""))
        self.assertEqual(host.calls, [("run", tuple(missing.args), {})])

    def test_arrival_does_nothing_for_snapshot_then_reowns_repository(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        rendered = "/example/rendered"
        source = os.path.join(backupset.STAGING, "example-repository")
        rows = (
            backupset.InventoryRoot("snapshot", SOURCE, (), backupset.RootKind.SNAPSHOT, True),
            backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False),
        )
        repository = os.path.join(side, os.path.relpath(source, backupset.STAGING))
        uid_argv = tuple(stack.exec_argv(rendered, "postgres", "id", "-u", "postgres"))
        gid_argv = tuple(stack.exec_argv(rendered, "postgres", "id", "-g", "postgres"))
        commands = (
            ("chown", "-R", "-h", "31:32", repository),
            ("find", repository, "-type", "d", "-exec", "chmod", "0750", "{}", "+"),
            ("find", repository, "-type", "f", "-exec", "chmod", "0640", "{}", "+"),
        )
        host = FakeHost(
            (completed(uid_argv, stdout="31\n"), completed(gid_argv, stdout="32\n"),
             *(completed(argv) for argv in commands))
        )
        roots = backuproots.landed(cast(Host, host), rows, side)

        self.assertEqual(tuple(root.name for root in roots), ("snapshot", ROOT))
        self.assertIsNone(roots[0].arrive(rendered))
        self.assertIsNone(roots[1].arrive(rendered))
        self.assertEqual(
            host.calls,
            [("run", uid_argv, {"timeout": 60.0}), ("run", gid_argv, {"timeout": 60.0}),
             *(("run", argv, {"input": None, "timeout": None}) for argv in commands)],
        )

    def test_arrival_preserves_identity_lookup_problem_and_fix(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        rendered = "/example/rendered"
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        exec_argv = tuple(stack.exec_argv(rendered, "postgres", "id", "-u", "postgres"))
        fallback_argv = tuple(stack.compose_argv(rendered, "run", "--rm", "--no-deps", "postgres", "id", "-u", "postgres"))
        host = FakeHost((completed(exec_argv, returncode=1, stderr="unavailable"), completed(fallback_argv, returncode=1, stderr="denied")))
        (root,) = backuproots.landed(cast(Host, host), (row,), side)

        self.assertEqual(
            root.arrive(rendered),
            Problem("pgBackRest one-off postgres -u lookup failed: denied", stack.logs_fix(rendered, "postgres")),
        )
        self.assertEqual(host.calls, [("run", exec_argv, {"timeout": 60.0}), ("run", fallback_argv, {"timeout": 60.0})])

    def test_arrival_uses_empty_fix_when_identity_has_no_diagnostic(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        host = FakeHost()
        (root,) = backuproots.landed(cast(Host, host), (row,), side)

        with mock.patch.object(pgbackrest, "container_identity", return_value=(None, None)):
            self.assertEqual(root.arrive("/example/rendered"), Problem("postgres identity lookup failed", ""))
        self.assertEqual(host.calls, [])

    def test_arrival_reports_each_failed_mode_or_owner_command(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        rendered = "/example/rendered"
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        repository = os.path.join(side, os.path.relpath(source, backupset.STAGING))
        uid_argv = tuple(stack.exec_argv(rendered, "postgres", "id", "-u", "postgres"))
        gid_argv = tuple(stack.exec_argv(rendered, "postgres", "id", "-g", "postgres"))
        commands = (
            (("chown", "-R", "-h", "31:32", repository), f"re-owned {repository}"),
            (("find", repository, "-type", "d", "-exec", "chmod", "0750", "{}", "+"), f"applied pgBackRest directory modes under {repository}"),
            (("find", repository, "-type", "f", "-exec", "chmod", "0640", "{}", "+"), f"applied pgBackRest file modes under {repository}"),
        )
        for index, (argv, detail) in enumerate(commands):
            with self.subTest(command=argv[0], index=index):
                responses = [completed(uid_argv, stdout="31\n"), completed(gid_argv, stdout="32\n")]
                responses.extend(completed(prior) for prior, _ in commands[:index])
                responses.append(completed(argv, returncode=1, stderr="denied"))
                host = FakeHost(responses)
                (root,) = backuproots.landed(cast(Host, host), (row,), side)
                self.assertEqual(root.arrive(rendered), Problem(f"{detail}: denied", ""))
                self.assertEqual(
                    host.calls,
                    [("run", uid_argv, {"timeout": 60.0}), ("run", gid_argv, {"timeout": 60.0}),
                     *(("run", prior, {"input": None, "timeout": None}) for prior, _ in commands[:index + 1])],
                )

    def test_fetched_snapshot_walks_with_trailing_slash_and_maps_claims(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        root_entry = backupset.Entry(".", "d", 4096, 1000, 1000, 0o755, 100.0, None)
        file_entry = entry("file")
        manifest = replace(
            manifest_with({ROOT: (root_entry, file_entry)}),
            gideon_ids=backupset.AccountIds(1000, 1000),
        )
        ref = backupset.SetRef("pre-example", PREVIOUS, NOW, True, manifest)
        base = os.path.join(backupset.files_dir(PREVIOUS), ROOT, "")
        find_argv = ("find", base, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(find_argv, stdout=listing(file_entry)),))
        (root,) = backuproots.fetched(cast(LchownHost, host), (row,), "/example/side", (ref,))

        outcome = root.reown(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(outcome, backuproots.Claims)
        assert isinstance(outcome, backuproots.Claims)
        self.assertEqual((outcome.entries_claimed, outcome.gideon_owned, outcome.owner_paths), (2, 2, 2))
        self.assertEqual(outcome.owners, {(2000, 2000, False): [os.path.join(base, "."), os.path.join(base, "file")]})
        self.assertEqual(outcome.modes, {0o755: [os.path.join(base, ".")], 0o644: [os.path.join(base, "file")]})
        self.assertEqual(host.calls, [("run", find_argv, {})])

    def test_fetched_repository_walks_then_applies_only_mode_overrides(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        root_entry = backupset.Entry(".", "d", 4096, 1000, 1000, 0o700, 100.0, None)
        file_entry = entry("file", sha256="a" * 64)
        file_entry = replace(file_entry, mode=0o600)
        manifest = manifest_with({ROOT: (root_entry, file_entry)})
        ref = backupset.SetRef("pre-example", PREVIOUS, NOW, True, manifest)
        base = os.path.join(side, os.path.relpath(source, backupset.STAGING))
        find_argv = ("find", base, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(find_argv, stdout=listing(file_entry)),))
        (root,) = backuproots.fetched(cast(LchownHost, host), (row,), side, (ref,))

        outcome = root.reown(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(outcome, backuproots.Claims)
        assert isinstance(outcome, backuproots.Claims)
        self.assertEqual((outcome.entries_claimed, outcome.gideon_owned, outcome.owner_paths), (0, 0, 0))
        self.assertEqual(
            host.calls,
            [("run", find_argv, {}), ("chmod", os.path.join(base, "file"), file_entry.mode),
             ("chmod", os.path.join(base, "."), root_entry.mode)],
        )

    def test_fetched_repository_mode_refusal_has_empty_fix(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        root_entry = backupset.Entry(".", "d", 4096, 1000, 1000, 0o700, 100.0, None)
        ref = backupset.SetRef("pre-example", PREVIOUS, NOW, True, manifest_with({ROOT: (root_entry,)}))
        base = os.path.join(side, os.path.relpath(source, backupset.STAGING))
        find_argv = ("find", base, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(find_argv, stdout=listing()),))
        host.fail_mode = os.path.join(base, ".")
        (root,) = backuproots.fetched(cast(LchownHost, host), (row,), side, (ref,))

        self.assertEqual(
            root.reown(backupset.AccountIds(2000, 2000)),
            Problem("fetch: mode changes failed after 0 of 1: PermissionError (EACCES)", ""),
        )
        self.assertEqual(host.calls, [("run", find_argv, {}), ("chmod", os.path.join(base, "."), root_entry.mode)])

    def test_fetched_binds_repository_first_then_each_sets_manifest_order(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        source = os.path.join(backupset.STAGING, "example-repository")
        rows = (
            backupset.InventoryRoot("second", SOURCE, (), backupset.RootKind.SNAPSHOT, True),
            backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False),
            backupset.InventoryRoot("first", SOURCE, (), backupset.RootKind.SNAPSHOT, True),
        )
        newest_manifest = manifest_with({"first": (entry("a"),), "second": (entry("b"),), ROOT: ()})
        older_manifest = manifest_with({"second": (entry("c"),), "unknown": (entry("d"),)})
        newest = backupset.SetRef("pre-example", PREVIOUS, NOW, True, newest_manifest)
        older = backupset.SetRef("pre-older", "/example/staging/sets/older", NOW, True, older_manifest)
        host = FakeHost()

        roots = backuproots.fetched(cast(LchownHost, host), rows, side, (newest, older))

        self.assertEqual(tuple(root.name for root in roots), (ROOT, "first", "second", "second"))
        self.assertEqual(
            tuple(root.base for root in roots),
            (
                os.path.join(side, os.path.relpath(source, backupset.STAGING)),
                os.path.join(backupset.files_dir(PREVIOUS), "first", ""),
                os.path.join(backupset.files_dir(PREVIOUS), "second", ""),
                os.path.join(backupset.files_dir(older.path), "second", ""),
            ),
        )
        self.assertEqual(host.calls, [])

    def test_fetched_unknown_name_is_skipped_and_missing_repository_walks_empty(self) -> None:
        side = f"{backupset.STAGING}.fetch-example"
        source = os.path.join(backupset.STAGING, "example-repository")
        rows = (
            backupset.InventoryRoot("known", SOURCE, (), backupset.RootKind.SNAPSHOT, True),
            backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False),
        )
        manifest = manifest_with({"unknown": (entry("file"),)})
        ref = backupset.SetRef("pre-example", PREVIOUS, NOW, True, manifest)
        base = os.path.join(side, os.path.relpath(source, backupset.STAGING))
        find_argv = ("find", base, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(find_argv, stdout=listing()),))
        roots = backuproots.fetched(cast(LchownHost, host), rows, side, (ref,))

        self.assertEqual(tuple(root.name for root in roots), (ROOT,))
        outcome = roots[0].reown(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(outcome, backuproots.Claims)
        assert isinstance(outcome, backuproots.Claims)
        self.assertEqual((outcome.entries_claimed, outcome.owner_paths), (0, 0))
        self.assertEqual(host.calls, [("run", find_argv, {})])

    def test_fetched_physical_mismatch_keeps_its_own_fix(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        manifest = manifest_with({ROOT: (entry("missing"),)})
        ref = backupset.SetRef("pre-example", PREVIOUS, NOW, True, manifest)
        base = os.path.join(backupset.files_dir(PREVIOUS), ROOT, "")
        find_argv = ("find", base, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(find_argv, stdout=listing()),))
        (root,) = backuproots.fetched(cast(LchownHost, host), (row,), "/example/side", (ref,))

        outcome = root.reown(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(outcome, Problem)
        assert isinstance(outcome, Problem)
        self.assertEqual(
            outcome.problem,
            f"1 inventoried path(s) under {base} are not what the manifest declares "
            "(a link in place of a file or directory, or a path beneath a link)",
        )
        self.assertIn("backup push --verify-all", outcome.fix)
        self.assertEqual(host.calls, [("run", find_argv, {})])


class HeldRoots(unittest.TestCase):
    def test_selected_and_overlay_copies_hold_the_mode_even_on_failure(self) -> None:
        source = backupset.FRONTEND_UPLOADS
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.SNAPSHOT, True, True)
        recorded = backupset.Entry(backupset.ROOT_ENTRY, "d", 4096, 1000, 1000, 0o755, 100.0, None)
        selected = later_ref("selected", {ROOT: (recorded,)})
        later = later_ref("later", {ROOT: (replace(recorded, mode=0o750),)})
        copy = os.path.join(backupset.files_dir(selected.path), ROOT)
        overlay = os.path.join(backupset.files_dir(later.path), ROOT)
        put = ("rsync", "-a", "--delete", copy + "/", source + "/")
        walk = ("find", source, "-printf", backupset.FIND_FORMAT)
        add = ("rsync", "-a", "--stats", overlay + "/", source + "/")
        mode = dict(data_directory_modes())[Path(source)]
        hold = ("chmod", source, mode)
        detail = f"cannot set {ROOT} to mode {mode:04o}: mode denied"
        for argv, error in ((put, f"restored {ROOT}: denied"), (add, f"snapshot overlay for {ROOT} failed: denied")):
            for copy_failed, hold_failed in ((False, False), (True, False), (False, True), (True, True)):
                if argv == put and not (copy_failed or hold_failed):
                    continue
                with self.subTest(copy=argv[2], copy_failed=copy_failed, hold_failed=hold_failed):
                    responses: list[subprocess.CompletedProcess[str]] = []
                    expected: list[tuple[str, object]] = []
                    if argv == add:
                        responses.extend((completed(put), completed(walk, stdout=listing())))
                        expected.extend([("run", put), ("chmod", source), ("run", walk)])
                    responses.append(
                        completed(argv, returncode=1, stderr="denied") if copy_failed
                        else completed(argv, stdout="Number of regular files transferred: 0\n")
                    )
                    host = FakeHost(responses)
                    if hold_failed:
                        host.fail_chmod_at = 2 if argv == add else 1
                    (root,) = backuproots.held(cast(Host, host), (row,), selected, (later,))

                    outcome = root.put_back(backupset.AccountIds(2000, 2001))

                    expected.extend([("run", argv), ("chmod", source)])
                    self.assertEqual([(kind, path) for kind, path, _ in host.calls], expected)
                    self.assertEqual([call for call in host.calls if call[0] == "chmod"], [hold] * (2 if argv == add else 1))
                    if hold_failed:
                        self.assertEqual(outcome, Problem(f"{error}; {detail}" if copy_failed else detail, cas.provision_fix()))
                    elif copy_failed:
                        self.assertEqual(outcome, Problem(error, ""))
                    else:
                        assert isinstance(outcome, backuproots.PutBack), outcome
                        self.assertEqual(outcome.claims.modes, {mode: [os.path.join(source, backupset.ROOT_ENTRY)]})

    def test_only_in_place_snapshots_at_layout_paths_hold_modes(self) -> None:
        rows = backupset.inventory_roots("/example/checkout")
        uploads = next(row for row in rows if row.user_written)
        other = (
            replace(uploads, name="invented", source=SOURCE),
            replace(uploads, name="kept", restore_in_place=False),
        )
        inventory = (*rows, *other)
        selected = later_ref("selected", {row.name: () for row in inventory})
        host = FakeHost()
        modes = {str(path): mode for path, mode in data_directory_modes()}
        bound = backuproots.held(cast(Host, host), inventory, selected)
        for row, root in zip(inventory, bound, strict=True):
            with self.subTest(root=root.name):
                host.calls.clear()
                self.assertIsNone(root.hold_mode())
                if row.snapshotted and row.restore_in_place and row.source in modes:
                    self.assertEqual(host.calls, [("chmod", row.source, modes[row.source])])
                else:
                    self.assertEqual(host.calls, [])

    def test_layout_mode_replaces_recorded_root_mode_and_precedes_walk(self) -> None:
        source = backupset.FRONTEND_UPLOADS
        recorded = backupset.Entry(backupset.ROOT_ENTRY, "d", 4096, 1000, 1000, 0o755, 100.0, None)
        ref = later_ref("selected", {ROOT: (recorded,)}, ids=backupset.AccountIds(1000, 1000))
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.SNAPSHOT, True)
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        argv = ("rsync", "-a", "--delete", copy + "/", source + "/")
        walk = ("find", source, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(argv), completed(walk, stdout=listing())))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        result = root.put_back(backupset.AccountIds(2000, 2001))

        assert isinstance(result, backuproots.PutBack), result
        path = os.path.join(source, backupset.ROOT_ENTRY)
        self.assertEqual(host.calls, [
            ("run", argv, {"input": None, "timeout": None}),
            ("chmod", source, 0o700),
            ("run", walk, {}),
        ])
        self.assertEqual(result.claims.modes, {0o700: [path]})
        self.assertEqual(result.claims.owners, {(2000, 2001, False): [path]})
        self.assertEqual((result.claims.entries_claimed, result.claims.gideon_owned), (1, 1))

    def test_layout_mode_without_root_entry_keeps_only_a_known_owner(self) -> None:
        source = backupset.FRONTEND_UPLOADS
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.SNAPSHOT, True)
        ref = later_ref("selected", {ROOT: ()})
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        argv = ("rsync", "-a", "--delete", copy + "/", source + "/")
        walk = ("find", source, "-printf", backupset.FIND_FORMAT)
        details = os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 0, 3000, 3001, 0, 0, 0, 0))
        for stats in ({source: details}, {}):
            with self.subTest(readable=bool(stats)):
                host = FakeHost((completed(argv), completed(walk, stdout=listing())), stats)
                (root,) = backuproots.held(cast(Host, host), (row,), ref)

                result = root.put_back(backupset.AccountIds(2000, 2001))

                assert isinstance(result, backuproots.PutBack), result
                self.assertEqual(result.claims.owners, {(3000, 3001, False): [source]} if stats else {})
                self.assertEqual(result.claims.modes, {0o700: [source]})
                self.assertIn(("chmod", source, 0o700), host.calls)

    def test_older_set_leaves_absent_derived_snapshots_live(self) -> None:
        rows = tuple(
            root for root in backupset.inventory_roots("/example/checkout")
            if root.set_may_predate
        )
        selected = replace(previous(), manifest=manifest_with({}))
        host = FakeHost()

        bound = backuproots.held(cast(Host, host), rows, selected)

        self.assertEqual(len(bound), 2)
        for root in bound:
            with self.subTest(root=root.name):
                self.assertFalse(root.present)
                self.assertIsNone(root.hold_mode())
                self.assertIsNone(root.verify())
                self.assertIsNone(root.prove("/example/rendered"))
                self.assertEqual(
                    root.put_back(backupset.AccountIds(2000, 2000)),
                    backuproots.PutBack(
                        (),
                        (backuproots.PREDATES_ROOT_CLAUSE.format(name=root.name),),
                        backuproots.Claims(),
                    ),
                )
        self.assertEqual(host.calls, [])

    def test_present_derived_snapshots_restore_with_anchored_exclusions(self) -> None:
        rows = tuple(
            root for root in backupset.inventory_roots("/example/checkout")
            if root.set_may_predate
        )
        file = entry("collection/snapshot")
        inventory = {row.name: (file,) for row in rows}
        manifest = replace(
            manifest_with(inventory),
            gideon_ids=backupset.AccountIds(3000, 3000),
        )
        selected = replace(previous(), manifest=manifest)
        responses: list[subprocess.CompletedProcess[str]] = []
        expected_calls: list[tuple[str, object, object]] = []
        for row in rows:
            copy = os.path.join(backupset.files_dir(selected.path), row.name)
            argv = (
                "rsync", "-a", "--delete", *(f"--exclude={pattern}" for pattern in row.exclusions),
                copy + "/", row.source + "/",
            )
            find_argv = ("find", row.source, "-printf", backupset.FIND_FORMAT)
            responses.extend((completed(argv), completed(find_argv, stdout=listing(file))))
            expected_calls.extend((
                ("stat", row.source, {}),
                ("run", argv, {"input": None, "timeout": None}),
                ("chmod", row.source, dict(data_directory_modes())[Path(row.source)]),
                ("run", find_argv, {}),
            ))
        host = FakeHost(responses)

        bound = backuproots.held(cast(Host, host), rows, selected)

        for root in bound:
            with self.subTest(root=root.name):
                self.assertTrue(root.present)
                outcome = root.put_back(backupset.AccountIds(2000, 2000))
                self.assertIsInstance(outcome, backuproots.PutBack)
                assert isinstance(outcome, backuproots.PutBack)
                self.assertEqual(outcome.restored, (root.name,))
                self.assertEqual(
                    outcome.claims.owners,
                    {(1000, 1000, False): [os.path.join(root.source, file.path)]},
                )
        self.assertEqual(host.calls, expected_calls)

    def test_older_root_without_predate_policy_refuses_missing_copy(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        selected = replace(previous(), manifest=manifest_with({}))
        copy = os.path.join(backupset.files_dir(selected.path), ROOT)
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((OSError("missing copy"),))

        (root,) = backuproots.held(cast(Host, host), (row,), selected)

        self.assertTrue(root.present)
        problem = root.verify()
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertEqual(problem.problem, f"cannot list {copy}: missing copy")
        self.assertEqual(host.calls, [("run", find_argv, {})])

    def test_supplies_requires_a_store_pin_or_user_written_in_place_inventory(self) -> None:
        store = backupset.InventoryRoot("store", SOURCE, (), backupset.RootKind.STORE, False)
        snapshot = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True, True)
        pin = backupset.ListingPin("store.listing", 0, "a" * 64, 0, 0)
        empty = manifest_with({})

        self.assertTrue(backuproots.supplies(replace(empty, listings={store.name: pin}), (store, snapshot)))
        self.assertTrue(backuproots.supplies(manifest_with({ROOT: ()}), (store, snapshot)))
        self.assertFalse(backuproots.supplies(empty, (store, snapshot)))
        self.assertFalse(backuproots.supplies(manifest_with({ROOT: ()}), (store, replace(snapshot, user_written=False))))
        self.assertFalse(backuproots.supplies(manifest_with({ROOT: ()}), (store, replace(snapshot, restore_in_place=False))))

    def test_held_binds_all_later_sets_to_snapshot_and_newest_listing_to_store(self) -> None:
        snapshot = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True, True)
        store = backupset.InventoryRoot("store", SOURCE, (), backupset.RootKind.STORE, False)
        pin = backupset.ListingPin("store.listing", 0, "a" * 64, 0, 0)
        selected = replace(previous(), manifest=manifest_with({ROOT: ()}))
        first = later_ref("later-one", {ROOT: ()}, listings={store.name: pin})
        second = later_ref("later-two", {ROOT: ()}, listings={store.name: pin})
        uploads_only = later_ref("later-three", {ROOT: ()})

        snapshot_root, store_root = backuproots.held(
            cast(Host, FakeHost()), (snapshot, store), selected, (first, second, uploads_only)
        )
        self.assertIsInstance(snapshot_root, backuproots._HeldSnapshot)
        self.assertIsInstance(store_root, backuproots._HeldStore)
        assert isinstance(snapshot_root, backuproots._HeldSnapshot)
        assert isinstance(store_root, backuproots._HeldStore)
        self.assertTrue(snapshot_root.present)
        self.assertTrue(store_root.present)
        self.assertEqual(snapshot_root.later, (first, second, uploads_only))
        self.assertIs(store_root.later, second)

        (store_root,) = backuproots.held(cast(Host, FakeHost()), (store,), selected, (uploads_only,))
        assert isinstance(store_root, backuproots._HeldStore)
        self.assertIsNone(store_root.later)

    def test_held_store_binds_each_form_and_reads_listings_from_their_sets(self) -> None:
        pin = backupset.ListingPin("fictitious-store.listing", 0, hashlib.sha256(b"").hexdigest(), 0, 0)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        staging = "/example/staging"
        for selected_version, later_version in ((1, 1), (1, 2), (2, 1), (2, 2)):
            with self.subTest(selected=selected_version, later=later_version):
                selected = replace(previous(), manifest=replace(manifest_with({}), version=selected_version, listings={ROOT: pin}))
                later = later_ref("later", {}, listings={ROOT: pin})
                assert later.manifest is not None and selected.manifest is not None
                later = replace(later, manifest=replace(later.manifest, version=later_version))
                assert later.manifest is not None
                selected_copy = backupset.store_copy(staging, selected.path, selected.manifest, ROOT)
                later_copy = backupset.store_copy(staging, later.path, later.manifest, ROOT)
                listings = tuple(os.path.join(ref.path, pin.file) for ref in (selected, later))
                host = FakeHost(
                    tuple(completed(("sha256sum", listing), stdout=f"{pin.sha256}  {listing}\n") for listing in listings),
                    stats={listing: cast(os.stat_result, mock.Mock(st_size=pin.size)) for listing in listings},
                )
                (root,) = backuproots.held(cast(Host, host), (row,), selected, (later,))
                assert isinstance(root, backuproots._HeldStore)
                self.assertEqual((root.set_path, root.copy), (selected.path, selected_copy))
                self.assertEqual(root._listings(), ((selected.path, selected_copy, pin), (later.path, later_copy, pin)))
                self.assertIsNone(root.verify())
                self.assertEqual(host.calls, [
                    ("stat", listings[0], {}), ("run", ("sha256sum", listings[0]), {"cwd": None}),
                    ("stat", listings[1], {}), ("run", ("sha256sum", listings[1]), {"cwd": None}),
                ])
                self.assertEqual(host.responses, [])

    def test_snapshot_verify_walks_exact_copy_then_checks_hashes(self) -> None:
        file = entry("nested/file", sha256="a" * 64)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        ref = replace(previous(), manifest=manifest_with({ROOT: (file,)}))
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        hash_argv = ("sha256sum", "-c", "-")
        host = FakeHost((completed(find_argv, stdout=listing(file)), completed(hash_argv, stdout="nested/file: OK\n")))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        self.assertEqual((root.name, root.source, root.copy, root.entries), (ROOT, SOURCE, copy, (file,)))
        self.assertIsNone(root.verify())
        self.assertEqual(
            host.calls,
            [
                ("run", find_argv, {}),
                ("run", hash_argv, {"input": f"{'a' * 64}  nested/file\n", "cwd": copy}),
            ],
        )
        self.assertIsNone(root.prove("/example/rendered"))
        self.assertEqual(len(host.calls), 2)

    def test_snapshot_verify_walks_and_hashes_each_later_copy(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True, True)
        selected_file = entry("selected", sha256="a" * 64)
        first_file = entry("first", sha256="b" * 64)
        second_file = entry("second", sha256="c" * 64)
        selected = replace(previous(), manifest=manifest_with({ROOT: (selected_file,)}))
        first = later_ref("later-one", {ROOT: (first_file,)})
        second = later_ref("later-two", {ROOT: (second_file,)})
        hash_argv = ("sha256sum", "-c", "-")
        copies = (
            (selected, selected_file), (first, first_file), (second, second_file),
        )
        responses: list[subprocess.CompletedProcess[str]] = []
        calls: list[tuple[str, object, object]] = []
        for ref, file in copies:
            copy = os.path.join(backupset.files_dir(ref.path), ROOT)
            find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
            responses.extend((
                completed(find_argv, stdout=listing(file)),
                completed(hash_argv, stdout=f"{file.path}: OK\n"),
            ))
            calls.extend((
                ("run", find_argv, {}),
                ("run", hash_argv, {"input": f"{file.sha256}  {file.path}\n", "cwd": copy}),
            ))
        host = FakeHost(responses)
        (root,) = backuproots.held(cast(Host, host), (row,), selected, (first, second))
        self.assertIsNone(root.verify())
        self.assertEqual(host.calls, calls)
        self.assertEqual(host.responses, [])

        failed = FakeHost((*responses[:-1], completed(hash_argv, returncode=1, stdout="second: FAILED\n")))
        (root,) = backuproots.held(cast(Host, failed), (row,), selected, (first, second))
        self.assertEqual(
            root.verify(), Problem(f"checksum verification failed for 1 path(s) in {ROOT}", "")
        )
        self.assertEqual(failed.calls, calls)

    def test_snapshot_verify_refuses_a_stray_path_with_walk_fix(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        ref = replace(previous(), manifest=manifest_with({ROOT: ()}))
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((
            completed(find_argv, stdout=listing(entry("stray"), entry("Client letter.pdf"))),
        ))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        problem = root.verify()

        self.assertEqual(
            problem,
            Problem(
                f"2 path(s) under {copy} are not in the manifest",
                "The fetched or restored tree does not match its manifest; re-run "
                "sudo python3 -m gideon backup push --verify-all on the source box, "
                "then retry restore.",
            ),
        )
        assert isinstance(problem, Problem)
        for listed in ("stray", "Client letter"):
            self.assertNotIn(listed, problem.problem + problem.fix)
            self.assertNotIn(listed, repr(problem))
        self.assertEqual(host.calls, [("run", find_argv, {})])

    def test_snapshot_verify_refuses_find_and_missing_hash(self) -> None:
        file = entry("file")
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        ref = replace(previous(), manifest=manifest_with({ROOT: (file,)}))
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        for response, detail in (
            (OSError("unavailable"), f"cannot list {copy}: unavailable"),
            (
                completed(
                    find_argv,
                    returncode=1,
                    stdout=listing(entry("Client letter.pdf")),
                    stderr=f"find: '{copy}/Client letter.pdf': Permission denied",
                ),
                f"cannot list {copy}: find exited with status 1",
            ),
            (
                completed(find_argv, stdout="malformed\0"),
                f"listing of {copy} is malformed: find listing record 1 has the wrong field count",
            ),
        ):
            with self.subTest(detail=detail):
                host = FakeHost((response,))
                (root,) = backuproots.held(cast(Host, host), (row,), ref)
                problem = root.verify()
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertEqual(problem.problem, detail)
                self.assertIn("backup push --verify-all", problem.fix)
                self.assertEqual(host.calls, [("run", find_argv, {})])
        host = FakeHost((completed(find_argv, stdout=listing(file)),))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)
        self.assertEqual(root.verify(), Problem(f"{ROOT} contains a file without an inventory hash", ""))
        self.assertEqual(host.calls, [("run", find_argv, {})])

    def test_snapshot_verify_prefers_failed_lines_before_exit_status(self) -> None:
        file = entry("file", sha256="a" * 64)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        ref = replace(previous(), manifest=manifest_with({ROOT: (file,)}))
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        hash_argv = ("sha256sum", "-c", "-")
        for hash_result, expected in (
            (completed(hash_argv, returncode=1, stdout="file: FAILED open or read\n", stderr="denied"),
             f"checksum verification failed for 1 path(s) in {ROOT}"),
            (completed(hash_argv, returncode=1, stderr="denied"),
             f"checksum verification failed for {ROOT}: denied"),
            (OSError("unavailable"), f"checksum verification failed for {ROOT}: unavailable"),
        ):
            with self.subTest(expected=expected):
                host = FakeHost((completed(find_argv, stdout=listing(file)), hash_result))
                (root,) = backuproots.held(cast(Host, host), (row,), ref)
                self.assertEqual(root.verify(), Problem(expected, ""))
                self.assertEqual(
                    host.calls,
                    [
                        ("run", find_argv, {}),
                        ("run", hash_argv, {"input": f"{'a' * 64}  file\n", "cwd": copy}),
                    ],
                )

    def test_repository_place_and_proof_use_the_same_relative_path(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        file = entry("archive/file", sha256="a" * 64)
        mutable = entry("archive.info", sha256="b" * 64)
        manifest = manifest_with({ROOT: (file, mutable)})
        live = backupset.SetRef("pre-example", backupset.set_dir("pre-example"), NOW, True, manifest)
        side = f"{backupset.STAGING}.fetch-example"
        fetched = replace(live, path=os.path.join(side, os.path.relpath(live.path, backupset.STAGING)))
        hash_argv = ("sha256sum", "-c", "-")
        for ref, copy, repository in (
            (live, source, None),
            (fetched, os.path.join(side, os.path.relpath(source, backupset.STAGING)),
             os.path.join(side, os.path.relpath(source, backupset.STAGING))),
        ):
            with self.subTest(path=ref.path):
                verify_argv = tuple(pgbackrest.verify_argv("/example/rendered", repository=repository))
                host = FakeHost((completed(hash_argv, stdout="archive/file: OK\n"), completed(verify_argv, stdout="status: ok\n")))
                (root,) = backuproots.held(cast(Host, host), (row,), ref)
                self.assertEqual((root.source, root.copy), (source, copy))
                self.assertIsNone(root.verify())
                self.assertIsNone(root.prove("/example/rendered"))
                self.assertEqual(root.put_back(backupset.AccountIds(2000, 2000)), backuproots.PutBack((), (), backuproots.Claims()))
                self.assertEqual(
                    host.calls,
                    [
                        ("run", hash_argv, {"input": f"{'a' * 64}  archive/file\n", "cwd": copy}),
                        ("run", verify_argv, {"timeout": 3600.0}),
                    ],
                )

    def test_repository_proof_refuses_with_stage_fix_left_empty(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        ref = replace(previous(), path=backupset.set_dir("pre-example"), manifest=manifest_with({ROOT: ()}))
        verify_argv = tuple(pgbackrest.verify_argv("/example/rendered"))
        info_argv = tuple(pgbackrest.run_argv("/example/rendered", "info", "--output=json"))
        for response, expected in (
            (completed(verify_argv, returncode=1, stderr="denied"), "pgBackRest verify failed (exit status 1). No verification counts were reported."),
            (OSError("unavailable"), "pgBackRest verify could not run (OSError)."),
        ):
            with self.subTest(expected=expected):
                host = FakeHost((response, completed(info_argv, stdout=info_json())))
                (root,) = backuproots.held(cast(Host, host), (row,), ref)
                self.assertIsNone(root.verify())
                self.assertEqual(root.prove("/example/rendered"), Problem(expected, ""))
                self.assertEqual(host.calls, [
                    ("run", verify_argv, {"timeout": 3600.0}),
                    ("run", info_argv, {"timeout": 60.0}),
                ])

    def test_repository_verify_refuses_missing_hash_without_a_walk(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        ref = replace(
            previous(),
            path=backupset.set_dir("pre-example"),
            manifest=manifest_with({ROOT: (entry("archive/file"),)}),
        )
        host = FakeHost()
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        self.assertEqual(root.verify(), Problem(f"{ROOT} contains a file without an inventory hash", ""))
        self.assertEqual(host.calls, [])

    def test_snapshot_put_back_requires_and_claims_the_same_name_under_a_derived_root(self) -> None:
        _, credential = backupset.ARCHIVE_CREDENTIAL
        for row in backupset.inventory_roots("/example/checkout"):
            if not row.set_may_predate:
                continue
            items = (entry(credential), entry("example.snapshot"))
            ref = replace(previous(), manifest=manifest_with({row.name: items}))
            copy = os.path.join(backupset.files_dir(ref.path), row.name)
            argv = (
                "rsync", "-a", "--delete", *(f"--exclude={pattern}" for pattern in row.exclusions),
                copy + "/", row.source + "/",
            )
            walk = ("find", row.source, "-printf", backupset.FIND_FORMAT)
            for present in (False, True):
                with self.subTest(root=row.name, present=present):
                    live = items if present else items[1:]
                    host = FakeHost((completed(argv), completed(walk, stdout=listing(*live))))
                    (root,) = backuproots.held(cast(Host, host), (row,), ref)
                    result = root.put_back(backupset.AccountIds(2000, 2001))
                    if not present:
                        assert isinstance(result, Problem), result
                        self.assertIn("1 inventoried path(s)", result.problem)
                    else:
                        assert isinstance(result, backuproots.PutBack), result
                        paths = [os.path.join(row.source, item.path) for item in items]
                        self.assertEqual(result.claims.owners, {(items[0].uid, items[0].gid, False): paths})
                        self.assertEqual(result.claims.modes[items[0].mode], paths)
                        self.assertEqual(result.claims.entries_claimed, len(items))

    def test_snapshot_put_back_preserves_live_directory_then_claims_entries(self) -> None:
        file = entry("file")
        manifest = replace(manifest_with({ROOT: (file,)}), gideon_ids=backupset.AccountIds(1000, 1000))
        ref = replace(previous(), manifest=manifest)
        row = backupset.InventoryRoot(ROOT, SOURCE, ("cache/",), backupset.RootKind.SNAPSHOT, True)
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        rsync_argv = ("rsync", "-a", "--delete", "--exclude=cache/", copy + "/", SOURCE + "/")
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        details = os.stat_result((stat.S_IFDIR | 0o750, 0, 0, 0, 3000, 3001, 0, 0, 0, 0))
        host = FakeHost(
            (completed(rsync_argv), completed(find_argv, stdout=listing(file))),
            {SOURCE: details},
        )
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        result = root.put_back(backupset.AccountIds(2000, 2001))

        self.assertIsInstance(result, backuproots.PutBack)
        assert isinstance(result, backuproots.PutBack)
        self.assertEqual((result.restored, result.clauses), ((ROOT,), ()))
        self.assertEqual(result.claims.owners, {(3000, 3001, False): [SOURCE], (2000, 2001, False): [os.path.join(SOURCE, "file")]})
        self.assertEqual(result.claims.modes, {0o750: [SOURCE], 0o644: [os.path.join(SOURCE, "file")]})
        self.assertEqual((result.claims.entries_claimed, result.claims.gideon_owned, result.claims.owner_paths), (1, 1, 2))
        self.assertEqual(
            host.calls,
            [
                ("stat", SOURCE, {}),
                ("run", rsync_argv, {"input": None, "timeout": None}),
                ("run", find_argv, {}),
            ],
        )

    def test_snapshot_put_back_overlays_applying_later_sets_in_order(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, ("cache/",), backupset.RootKind.SNAPSHOT, True, True)
        selected_file = replace(entry("same"), uid=1001, gid=1001)
        first_file = replace(entry("same"), uid=3001, gid=3001)
        middle_file = replace(entry("middle"), uid=3000, gid=3000)
        newest_file = replace(entry("same"), uid=4001, gid=4001)
        root_entry = backupset.Entry(backupset.ROOT_ENTRY, "d", 4096, 4000, 4000, 0o750, 100.0, None)
        selected = replace(
            previous(), manifest=replace(
                manifest_with({ROOT: (selected_file,)}), gideon_ids=backupset.AccountIds(1000, 1000),
            ),
        )
        first = later_ref(
            "later-one", {ROOT: (first_file, middle_file)}, ids=backupset.AccountIds(3000, 3000),
        )
        skipped = later_ref("later-empty", {})
        newest = later_ref(
            "later-two", {ROOT: (root_entry, newest_file)}, ids=backupset.AccountIds(4000, 4000),
        )
        selected_copy = os.path.join(backupset.files_dir(selected.path), ROOT)
        first_copy = os.path.join(backupset.files_dir(first.path), ROOT)
        newest_copy = os.path.join(backupset.files_dir(newest.path), ROOT)
        put_back_argv = (
            "rsync", "-a", "--delete", "--exclude=cache/", selected_copy + "/", SOURCE + "/",
        )
        first_argv = ("rsync", "-a", "--stats", "--exclude=cache/", first_copy + "/", SOURCE + "/")
        newest_argv = ("rsync", "-a", "--stats", "--exclude=cache/", newest_copy + "/", SOURCE + "/")
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        details = os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 0, 5000, 5001, 0, 0, 0, 0))
        host = FakeHost((
            completed(put_back_argv),
            completed(find_argv, stdout=listing(selected_file)),
            completed(first_argv, stdout="Number of regular files transferred: 1\n"),
            completed(newest_argv, stdout="Number of regular files transferred: 2\n"),
        ), {SOURCE: details})
        (root,) = backuproots.held(cast(Host, host), (row,), selected, (first, skipped, newest))

        outcome = root.put_back(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(outcome, backuproots.PutBack)
        assert isinstance(outcome, backuproots.PutBack)
        self.assertEqual(outcome.restored, (ROOT,))
        self.assertEqual(outcome.clauses, (f"{ROOT}: added or rewrote 3 file(s) (with later-one, later-two)",))
        self.assertEqual(outcome.added, {ROOT: 3})
        self.assertEqual(outcome.claims.owners, {
            (4001, 4001, False): [os.path.join(SOURCE, "same")],
            (2000, 2000, False): [os.path.join(SOURCE, "middle"), os.path.join(SOURCE, ".")],
        })
        self.assertEqual(outcome.claims.modes, {
            0o644: [os.path.join(SOURCE, "same"), os.path.join(SOURCE, "middle")],
            0o750: [os.path.join(SOURCE, ".")],
        })
        self.assertEqual((outcome.claims.entries_claimed, outcome.claims.gideon_owned), (3, 2))
        self.assertEqual(host.calls, [
            ("stat", SOURCE, {}),
            ("run", put_back_argv, {"input": None, "timeout": None}),
            ("run", find_argv, {}),
            ("run", first_argv, {"cwd": None}),
            ("run", newest_argv, {"cwd": None}),
        ])
        self.assertEqual(host.responses, [])

    def test_snapshot_overlay_reports_zero_and_non_user_written_skips_it(self) -> None:
        later = later_ref("later-one", {ROOT: ()})
        selected = replace(previous(), manifest=manifest_with({ROOT: ()}))
        copy = os.path.join(backupset.files_dir(selected.path), ROOT)
        later_copy = os.path.join(backupset.files_dir(later.path), ROOT)
        put_back_argv = ("rsync", "-a", "--delete", copy + "/", SOURCE + "/")
        overlay_argv = ("rsync", "-a", "--stats", later_copy + "/", SOURCE + "/")
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True, True)
        host = FakeHost((
            completed(put_back_argv), completed(find_argv, stdout=listing()),
            completed(overlay_argv, stdout="Number of regular files transferred: 0\n"),
        ))
        (root,) = backuproots.held(cast(Host, host), (row,), selected, (later,))
        outcome = root.put_back(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(outcome, backuproots.PutBack)
        assert isinstance(outcome, backuproots.PutBack)
        self.assertEqual(outcome.clauses, (f"{ROOT}: added or rewrote 0 file(s) (with later-one)",))
        self.assertEqual(outcome.added, {ROOT: 0})
        self.assertEqual([call[1] for call in host.calls if call[0] == "run"], [put_back_argv, find_argv, overlay_argv])

        copy_find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        idle = FakeHost((
            completed(copy_find_argv, stdout=listing()),
            completed(put_back_argv),
            completed(find_argv, stdout=listing()),
        ))
        (root,) = backuproots.held(cast(Host, idle), (replace(row, user_written=False),), selected, (later,))
        self.assertIsNone(root.verify())
        outcome = root.put_back(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(outcome, backuproots.PutBack)
        assert isinstance(outcome, backuproots.PutBack)
        self.assertEqual((outcome.clauses, outcome.added), ((), {}))
        self.assertEqual(
            [call[1] for call in idle.calls if call[0] == "run"],
            [copy_find_argv, put_back_argv, find_argv],
        )

    def test_snapshot_put_back_refuses_rsync_and_walk(self) -> None:
        file = entry("file")
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        ref = replace(previous(), manifest=manifest_with({ROOT: (file,)}))
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        rsync_argv = ("rsync", "-a", "--delete", copy + "/", SOURCE + "/")
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        for response, expected in (
            (completed(rsync_argv, returncode=1, stderr="denied"), f"restored {ROOT}: denied"),
            (OSError("unavailable"), f"restored {ROOT}: unavailable"),
        ):
            with self.subTest(expected=expected):
                host = FakeHost((response,))
                (root,) = backuproots.held(cast(Host, host), (row,), ref)
                self.assertEqual(root.put_back(backupset.AccountIds(2000, 2000)), Problem(expected, ""))
                self.assertEqual(host.calls, [("stat", SOURCE, {}), ("run", rsync_argv, {"input": None, "timeout": None})])
        host = FakeHost((completed(rsync_argv), completed(find_argv, stdout=listing())))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)
        problem = root.put_back(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertEqual(
            problem.problem,
            f"1 inventoried path(s) under {SOURCE} are not what the manifest declares "
            "(a link in place of a file or directory, or a path beneath a link)",
        )
        self.assertIn("backup push --verify-all", problem.fix)
        self.assertEqual(
            host.calls,
            [("stat", SOURCE, {}), ("run", rsync_argv, {"input": None, "timeout": None}), ("run", find_argv, {})],
        )

    def test_snapshot_put_back_uses_recorded_root_without_stat(self) -> None:
        recorded_root = backupset.Entry(
            backupset.ROOT_ENTRY,
            "d",
            4096,
            1000,
            1000,
            0o755,
            100.0,
            None,
        )
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        ref = replace(previous(), manifest=manifest_with({ROOT: (recorded_root,)}))
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        rsync_argv = ("rsync", "-a", "--delete", copy + "/", SOURCE + "/")
        find_argv = ("find", SOURCE, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(rsync_argv), completed(find_argv, stdout=listing())))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        result = root.put_back(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(result, backuproots.PutBack)
        assert isinstance(result, backuproots.PutBack)
        self.assertEqual(result.claims.owners, {(1000, 1000, False): [os.path.join(SOURCE, backupset.ROOT_ENTRY)]})
        self.assertEqual(
            host.calls,
            [("run", rsync_argv, {"input": None, "timeout": None}), ("run", find_argv, {})],
        )

    def test_held_skips_unknown_names_and_missing_snapshot_walks_empty(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, True)
        manifest = manifest_with({"unknown": (entry("file"),)})
        ref = replace(previous(), manifest=manifest)
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        host = FakeHost((completed(find_argv, stdout=listing()),))
        roots = backuproots.held(cast(Host, host), (row,), ref)

        self.assertEqual(tuple(root.name for root in roots), (ROOT,))
        self.assertTrue(roots[0].present)
        self.assertEqual(roots[0].entries, ())
        self.assertIsNone(roots[0].verify())
        self.assertEqual(host.calls, [("run", find_argv, {})])

    def test_held_missing_repository_hashes_nothing_but_still_proves(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        row = backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False)
        ref = replace(previous(), path=backupset.set_dir("pre-example"), manifest=manifest_with({"unknown": (entry("file"),)}))
        verify_argv = tuple(pgbackrest.verify_argv("/example/rendered"))
        host = FakeHost((completed(verify_argv, stdout="status: ok\n"),))
        (root,) = backuproots.held(cast(Host, host), (row,), ref)

        self.assertEqual(root.entries, ())
        self.assertTrue(root.present)
        self.assertIsNone(root.verify())
        self.assertIsNone(root.prove("/example/rendered"))
        self.assertEqual(host.calls, [("run", verify_argv, {"timeout": 3600.0})])

    def test_kept_copy_clause_and_carrying_lookup(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.SNAPSHOT, False)
        ref = replace(previous(), manifest=manifest_with({ROOT: ()}))
        host = FakeHost()
        roots = backuproots.held(cast(Host, host), (row,), ref)
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)

        self.assertIs(backuproots.carrying(roots, SOURCE), roots[0])
        self.assertEqual(
            roots[0].put_back(backupset.AccountIds(2000, 2000)),
            backuproots.PutBack(
                (),
                (f"the {ROOT} copy stays in {copy} (clone the tag the manifest names)",),
                backuproots.Claims(),
            ),
        )
        with self.assertRaisesRegex(LookupError, "/absent"):
            backuproots.carrying(roots, "/absent")
        self.assertEqual(host.calls, [])

    def test_held_uses_registry_order_and_requires_a_manifest(self) -> None:
        source = os.path.join(backupset.STAGING, "example-repository")
        rows = (
            backupset.InventoryRoot(ROOT, source, (), backupset.RootKind.REPOSITORY, False),
            backupset.InventoryRoot("other", SOURCE, (), backupset.RootKind.SNAPSHOT, False),
        )
        ref = replace(previous(), manifest=manifest_with({"other": (), "unknown": (entry("file"),)}))
        host = FakeHost()

        self.assertEqual(tuple(root.name for root in backuproots.held(cast(Host, host), rows, ref)), (ROOT, "other"))
        with self.assertRaisesRegex(ValueError, "held set has no manifest"):
            backuproots.held(cast(Host, host), rows, replace(ref, manifest=None))
        self.assertEqual(host.calls, [])


class StoreRestore(unittest.TestCase):
    def _bound(self, host: FakeHost, pin: backupset.ListingPin | None) -> backuproots.HeldRoot:
        manifest = replace(manifest_with({}), listings={ROOT: pin} if pin is not None else {})
        ref = replace(previous(), manifest=manifest)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        (root,) = backuproots.held(cast(Host, host), (row,), ref)
        return root

    def test_landed_store_is_bound_and_does_nothing(self) -> None:
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        host = FakeHost()
        (root,) = backuproots.landed(cast(Host, host), (row,), "/example/side")
        self.assertEqual(root.name, ROOT)
        self.assertIsNone(root.arrive("/example/rendered"))
        self.assertEqual(host.calls, [])

    def test_fetched_store_reowns_copy_once_and_claims_listing(self) -> None:
        pin = backupset.ListingPin(f"{ROOT}.listing", 4, "a" * 64, 1, 9)
        manifest = replace(manifest_with({}), listings={ROOT: pin})
        ref = replace(previous(), manifest=manifest)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        copy = os.path.join(backupset.files_dir(ref.path), ROOT)
        argv = ("chown", "-R", "-h", "0:0", copy)
        host = FakeHost((completed(argv),))
        (root,) = backuproots.fetched(cast(LchownHost, host), (row,), "/example/side", (ref,))

        claims = root.reown(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(claims, backuproots.Claims)
        assert isinstance(claims, backuproots.Claims)
        listing_path = os.path.join(ref.path, pin.file)
        self.assertEqual(claims.owners, {(0, 0, False): [listing_path]})
        self.assertEqual(claims.modes, {0o644: [listing_path]})
        self.assertEqual(host.calls, [("run", argv, {"cwd": None})])
        for response in (completed(argv, returncode=1, stderr="denied"), OSError("unavailable")):
            with self.subTest(response=response):
                failed = FakeHost((response,))
                (bound_root,) = backuproots.fetched(cast(LchownHost, failed), (row,), "/example/side", (ref,))
                problem = bound_root.reown(backupset.AccountIds(2000, 2000))
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertEqual(problem.fix, "")
                self.assertEqual(failed.calls, [("run", argv, {"cwd": None})])

    def test_fetched_ignores_store_without_pin_or_registry_row(self) -> None:
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "a" * 64, 0, 0)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        unpinned = replace(previous(), manifest=manifest_with({}))
        unknown = replace(previous(), manifest=replace(manifest_with({}), listings={"unknown": pin}))
        host = FakeHost()
        self.assertEqual(backuproots.fetched(cast(LchownHost, host), (row,), "/side", (unpinned, unknown)), ())
        self.assertEqual(host.calls, [])

    def test_fetched_binds_the_shared_copy_once_at_the_first_new_form_set(self) -> None:
        side = "/example/side"
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, hashlib.sha256(b"").hexdigest(), 0, 0)
        refs = []
        for version, label in ((1, "old-one"), (2, "new-one"), (1, "old-two"), (2, "new-two")):
            ref = later_ref(label, {}, listings={ROOT: pin})
            assert ref.manifest is not None
            refs.append(replace(ref, path=f"{side}/sets/{label}", manifest=replace(ref.manifest, version=version)))
        shared = backupset.store_copy_dir(side, ROOT)
        assert refs[0].manifest is not None and refs[2].manifest is not None
        bases = (
            backupset.store_copy(side, refs[0].path, refs[0].manifest, ROOT),
            shared,
            backupset.store_copy(side, refs[2].path, refs[2].manifest, ROOT),
        )
        listing_paths = tuple(os.path.join(ref.path, pin.file) for ref in refs)
        expected_listings = ((listing_paths[0],), (listing_paths[1], listing_paths[3]), (listing_paths[2],))
        commands = tuple(("chown", "-R", "-h", "0:0", base) for base in bases)
        host = FakeHost(tuple(completed(argv) for argv in commands))
        ignored = (replace(refs[1], complete=False), replace(refs[1], manifest=None), later_ref("unpinned", {}))
        roots = backuproots.fetched(cast(LchownHost, host), (row,), side, (*refs, *ignored))
        self.assertEqual(tuple(root.base for root in roots), bases)
        self.assertEqual(tuple(root.manifest for root in roots), tuple(refs[index].manifest for index in (0, 1, 2)))
        for root, listings in zip(roots, expected_listings, strict=True):
            assert isinstance(root, backuproots._FetchedStore)
            self.assertEqual(root.listings, listings)
            claims = root.reown(backupset.AccountIds(2000, 2000))
            assert isinstance(claims, backuproots.Claims)
            self.assertEqual(claims.owners, {(0, 0, False): list(listings)})
            self.assertEqual(claims.modes, {0o644: list(listings)})
        self.assertEqual(host.calls, [("run", argv, {"cwd": None}) for argv in commands])
        self.assertEqual(host.responses, [])

        old_only = FakeHost()
        roots = backuproots.fetched(cast(LchownHost, old_only), (row,), side, (refs[0], refs[2]))
        self.assertEqual(tuple(root.base for root in roots), (bases[0], bases[2]))
        self.assertNotIn(shared, tuple(root.base for root in roots))
        self.assertEqual(old_only.calls, [])

    def test_held_store_verifies_listing_pin_and_refuses_mismatch(self) -> None:
        content = f"{'a' * 64}\t5\n"
        pin = backupset.ListingPin(f"{ROOT}.listing", len(content), hashlib.sha256(content.encode()).hexdigest(), 1, 5)
        listing_path = os.path.join(PREVIOUS, pin.file)
        argv = ("sha256sum", listing_path)
        stats = {listing_path: cast(os.stat_result, mock.Mock(st_size=pin.size))}
        host = FakeHost((completed(argv, stdout=f"{pin.sha256}  {listing_path}\n"),), stats=stats)
        root = self._bound(host, pin)
        self.assertIsNone(root.verify())
        self.assertIsNone(root.prove("/rendered"))
        self.assertEqual(host.calls, [("stat", listing_path, {}), ("run", argv, {"cwd": None})])
        for size, digest, response in (
            (pin.size + 1, pin.sha256, None),
            (pin.size, "b" * 64, None),
            (pin.size, pin.sha256, completed(argv, returncode=1, stderr="denied")),
        ):
            with self.subTest(size=size, digest=digest, response=response):
                failed = FakeHost(
                    (response or completed(argv, stdout=f"{digest}  {listing_path}\n"),),
                    stats={listing_path: cast(os.stat_result, mock.Mock(st_size=size))},
                )
                problem = self._bound(failed, pin).verify()
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertIn("backup push --verify-all", problem.fix)
        absent = FakeHost()
        problem = self._bound(absent, pin).verify()
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertIn("backup push --verify-all", problem.fix)

    def test_held_store_without_pin_runs_nothing_and_keeps_live_store(self) -> None:
        host = FakeHost()
        root = self._bound(host, None)
        self.assertIsNone(root.verify())
        self.assertIsNone(root.prove("/rendered"))
        self.assertEqual(
            root.put_back(backupset.AccountIds(2000, 2000)),
            backuproots.PutBack((), (f"{ROOT}: the set predates this root; the live store is left as it is",), backuproots.Claims()),
        )
        self.assertEqual(host.calls, [])

    def test_held_store_absent_live_root_has_provision_fix(self) -> None:
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "a" * 64, 0, 0)
        host = FakeHost()
        problem = self._bound(host, pin).put_back(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertIn(SOURCE, problem.problem)
        self.assertIn("host provision --only disk-layout", problem.fix)
        self.assertEqual(host.calls, [("exists", SOURCE, {})])

    def test_held_store_put_back_runs_listing_join_check_and_transfer_in_order(self) -> None:
        name = "a" * 64
        damaged = "b" * 64
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "c" * 64, 2, 12)
        set_listing = os.path.join(PREVIOUS, pin.file)
        live_listing = f"{backupset.STAGING}.live-{ROOT}.listing"
        copy = os.path.join(backupset.files_dir(PREVIOUS), ROOT)
        find_argv = (
            "find", ".", "-regextype", "posix-basic", "-type", "f", "-regex",
            r"\./\([0-9a-f]\{2\}\)/\([0-9a-f]\{2\}\)/\1\2[0-9a-f]\{60\}",
            "-fprintf", live_listing, r"%f\t%s\n",
        )
        sort_argv = ("env", "LC_ALL=C", "sort", "-o", live_listing, live_listing)
        join_argv = ("env", "LC_ALL=C", "join", "-t", "\t", "-j", "1", "-v", "1", set_listing, live_listing)
        hash_argv = ("sha256sum", "-c", "-")
        transfer_argv = (
            "rsync", "-rtp", "--stats", f"--chmod=D{cas.DIRECTORY_MODE:o},F{cas.OBJECT_MODE:o}",
            "--ignore-existing", "--files-from=-", copy + "/", SOURCE + "/",
        )
        host = FakeHost(
            (
                completed(find_argv), completed(sort_argv),
                completed(join_argv, stdout=f"{name}\t5\n{damaged}\t7\n"),
                completed(hash_argv, returncode=1, stdout=f"aa/aa/{name}: OK\nbb/bb/{damaged}: FAILED\n"),
                completed(transfer_argv, stdout="Number of regular files transferred: 1\n"),
            ),
            existing=(SOURCE,),
        )
        outcome = self._bound(host, pin).put_back(backupset.AccountIds(2000, 2000))

        self.assertIsInstance(outcome, backuproots.PutBack)
        assert isinstance(outcome, backuproots.PutBack)
        self.assertEqual(outcome.counts, {ROOT: backuproots.StoreCounts(1, 1)})
        self.assertEqual(outcome.clauses, (f"{ROOT}: added 1 object(s), 1 left out",))
        self.assertIn(damaged, outcome.closing_lines[0])
        self.assertEqual(
            host.calls,
            [
                ("exists", SOURCE, {}),
                ("unlink", live_listing, {"missing_ok": True}),
                ("run", find_argv, {"cwd": SOURCE}),
                ("run", sort_argv, {"cwd": None}),
                ("run", join_argv, {"cwd": None}),
                ("unlink", live_listing, {"missing_ok": True}),
                ("run", hash_argv, {"input": f"{name}  aa/aa/{name}\n{damaged}  bb/bb/{damaged}\n", "cwd": copy}),
                ("run", transfer_argv, {"cwd": None, "input": f"aa/aa/{name}\n"}),
            ],
        )
        self.assertEqual(host.responses, [])

    def test_later_store_copy_supplies_a_damaged_and_a_new_object(self) -> None:
        first = "a" * 64
        repaired = "b" * 64
        later_only = "c" * 64
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "d" * 64, 2, 12)
        later_path = "/example/staging/sets/later"
        later_pin = backupset.ListingPin(f"{ROOT}.listing", 0, "e" * 64, 3, 18)
        later_manifest = replace(manifest_with({}), listings={ROOT: later_pin})
        later = backupset.SetRef("later", later_path, NOW, True, later_manifest)
        selected_manifest = replace(manifest_with({}), listings={ROOT: pin})
        selected = replace(previous(), manifest=selected_manifest)
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        live_listing = f"{backupset.STAGING}.live-{ROOT}.listing"
        find_argv = tuple(backuproots._store_listing_argv(live_listing))
        sort_argv = ("env", "LC_ALL=C", "sort", "-o", live_listing, live_listing)
        hash_argv = ("sha256sum", "-c", "-")
        first_copy = os.path.join(backupset.files_dir(PREVIOUS), ROOT)
        later_copy = os.path.join(backupset.files_dir(later_path), ROOT)

        def join_argv(set_path: str) -> tuple[str, ...]:
            return ("env", "LC_ALL=C", "join", "-t", "\t", "-j", "1", "-v", "1",
                    os.path.join(set_path, pin.file), live_listing)

        def transfer_argv(copy: str) -> tuple[str, ...]:
            return ("rsync", "-rtp", "--stats", f"--chmod=D{cas.DIRECTORY_MODE:o},F{cas.OBJECT_MODE:o}",
                    "--ignore-existing", "--files-from=-", copy + "/", SOURCE + "/")

        host = FakeHost((
            completed(find_argv), completed(sort_argv),
            completed(join_argv(PREVIOUS), stdout=f"{first}\t5\n{repaired}\t7\n"),
            completed(hash_argv, returncode=1, stdout=f"aa/aa/{first}: OK\nbb/bb/{repaired}: FAILED\n"),
            completed(transfer_argv(first_copy), stdout="Number of regular files transferred: 1\n"),
            completed(find_argv), completed(sort_argv),
            completed(join_argv(later_path), stdout=f"{repaired}\t7\n{later_only}\t6\n"),
            completed(hash_argv, stdout=f"bb/bb/{repaired}: OK\ncc/cc/{later_only}: OK\n"),
            completed(transfer_argv(later_copy), stdout="Number of regular files transferred: 2\n"),
        ), existing=(SOURCE,))
        (root,) = backuproots.held(cast(Host, host), (row,), selected, (later,))
        outcome = root.put_back(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(outcome, backuproots.PutBack)
        assert isinstance(outcome, backuproots.PutBack)
        self.assertEqual(outcome.counts, {ROOT: backuproots.StoreCounts(3, 0)})
        self.assertEqual(outcome.clauses, (f"{ROOT}: added 3 object(s), 0 left out (with later)",))
        self.assertEqual(outcome.closing_lines, ())
        self.assertEqual([call[1] for call in host.calls if call[0] == "run"], [
            find_argv, sort_argv, join_argv(PREVIOUS), hash_argv, transfer_argv(first_copy),
            find_argv, sort_argv, join_argv(later_path), hash_argv, transfer_argv(later_copy),
        ])
        self.assertEqual(host.responses, [])

    def test_held_store_put_back_refuses_failed_tools_with_empty_fix(self) -> None:
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "c" * 64, 1, 5)
        live_listing = f"{backupset.STAGING}.live-{ROOT}.listing"
        listing = os.path.join(PREVIOUS, pin.file)
        find_argv = tuple(backuproots._store_listing_argv(live_listing))
        sort_argv = ("env", "LC_ALL=C", "sort", "-o", live_listing, live_listing)
        join_argv = ("env", "LC_ALL=C", "join", "-t", "\t", "-j", "1", "-v", "1", listing, live_listing)
        for commands, phrase in (
            ((completed(find_argv, returncode=1, stderr="denied"),), "live store listing"),
            ((completed(find_argv), completed(sort_argv, returncode=1, stderr="denied")), "live store listing sort"),
            ((completed(find_argv), completed(sort_argv), completed(join_argv, returncode=1, stderr="denied")), "store listing join"),
        ):
            with self.subTest(phrase=phrase):
                host = FakeHost(commands, existing=(SOURCE,))
                problem = self._bound(host, pin).put_back(backupset.AccountIds(2000, 2000))
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertIn(phrase, problem.problem)
                self.assertIn("denied", problem.problem)
                self.assertEqual(problem.fix, "")
                self.assertEqual(host.calls[-1], ("unlink", live_listing, {"missing_ok": True}))

        name = "a" * 64
        hash_argv = ("sha256sum", "-c", "-")
        host = FakeHost(
            (completed(find_argv), completed(sort_argv), completed(join_argv, stdout=f"{name}\t5\n"),
             completed(hash_argv, returncode=1, stderr="unavailable")),
            existing=(SOURCE,),
        )
        problem = self._bound(host, pin).put_back(backupset.AccountIds(2000, 2000))
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertIn("store object check", problem.problem)
        self.assertEqual(problem.fix, "")
        # The scratch listing is gone once the join has read it, before any object is hashed.
        self.assertEqual(host.calls[-2], ("unlink", live_listing, {"missing_ok": True}))
        self.assertEqual(host.calls[-1][1], hash_argv)

    def test_scratch_listing_that_cannot_be_removed_after_the_join_does_not_refuse(self) -> None:
        pin = backupset.ListingPin(f"{ROOT}.listing", 0, "c" * 64, 0, 0)
        live_listing = f"{backupset.STAGING}.live-{ROOT}.listing"
        listing = os.path.join(PREVIOUS, pin.file)
        find_argv = tuple(backuproots._store_listing_argv(live_listing))
        sort_argv = ("env", "LC_ALL=C", "sort", "-o", live_listing, live_listing)
        join_argv = ("env", "LC_ALL=C", "join", "-t", "\t", "-j", "1", "-v", "1", listing, live_listing)
        host = FakeHost((completed(find_argv), completed(sort_argv), completed(join_argv)), existing=(SOURCE,))
        removals = iter((None, PermissionError(live_listing)))

        def unlink(path: PathLike, *, missing_ok: bool = False) -> None:
            host.calls.append(("unlink", os.fspath(path), {"missing_ok": missing_ok}))
            failure = next(removals)
            if failure is not None:
                raise failure

        with mock.patch.object(host, "unlink", unlink):
            outcome = self._bound(host, pin).put_back(backupset.AccountIds(2000, 2000))
        self.assertEqual(
            outcome,
            backuproots.PutBack(
                (), (f"{ROOT}: added 0 object(s), {backuproots.NOTHING_LEFT_OUT_DETAIL}",),
                backuproots.Claims(), {ROOT: backuproots.StoreCounts(0, 0)}, (),
            ),
        )


class ListingNames(unittest.TestCase):
    def test_names_keep_listing_order_and_empty_listing_passes(self) -> None:
        path = "/example/store.listing"
        names = (hashlib.sha256(b"fictitious second").hexdigest(), hashlib.sha256(b"fictitious first").hexdigest())
        for content, expected in ((f"{names[0]}\t0\n{names[1]}\t123\n", names), ("", ())):
            with self.subTest(content=content):
                host = FakeHost(files={path: content})
                self.assertEqual(backuproots.listing_names(cast(Host, host), path), expected)
                self.assertEqual(host.calls, [("read_text", path, {})])

    def test_malformed_lines_and_unreadable_listing_refuse(self) -> None:
        path = "/example/store.listing"
        name = hashlib.sha256(b"fictitious object").hexdigest()
        for content in (
            f"{name}  5\n", f"{name[:-1]}\t5\n", f"{name.upper()}\t5\n",
            f"{name}\t\n", f"{name}\t-1\n", f"{name}\t1.5\n", f"{name}\t5\textra\n", "\n",
        ):
            with self.subTest(content=content):
                host = FakeHost(files={path: content})
                self.assertEqual(
                    backuproots.listing_names(cast(Host, host), path),
                    Problem(f"store listing {path} contains a malformed line", ""),
                )
        problem = backuproots.listing_names(cast(Host, FakeHost()), path)
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertIn(path, problem.problem)
        self.assertEqual(problem.fix, "")


class HashObjects(unittest.TestCase):
    def test_hashes_every_name_in_bounded_batches_and_keeps_failed_names(self) -> None:
        names = tuple(hashlib.sha256(f"fictitious object {i}".encode()).hexdigest() for i in range(1001))
        paths = tuple(f"{name[:2]}/{name[2:4]}/{name}" for name in names)
        argv = ("sha256sum", "-c", "-")
        host = FakeHost((
            completed(argv, returncode=1, stdout="".join(f"{path}: OK\n" for path in paths[:999]) + f"{paths[999]}: FAILED\n"),
            completed(argv, stdout=f"{paths[1000]}: OK\n"),
        ))
        self.assertEqual(
            backuproots.hash_objects(cast(Host, host), SOURCE, names),
            ([*names[:999], names[1000]], [names[999]]),
        )
        self.assertEqual(host.calls, [
            ("run", argv, {"cwd": SOURCE, "input": "".join(f"{name}  {path}\n" for name, path in zip(names[:1000], paths[:1000], strict=True))}),
            ("run", argv, {"cwd": SOURCE, "input": f"{names[1000]}  {paths[1000]}\n"}),
        ])

    def test_empty_names_run_no_command(self) -> None:
        host = FakeHost()
        self.assertEqual(backuproots.hash_objects(cast(Host, host), SOURCE, ()), ([], []))
        self.assertEqual(host.calls, [])

    def test_incomplete_duplicate_foreign_and_exit_inconsistent_reports_refuse(self) -> None:
        names = tuple(hashlib.sha256(data).hexdigest() for data in (b"fictitious first", b"fictitious second"))
        paths = tuple(f"{name[:2]}/{name[2:4]}/{name}" for name in names)
        argv = ("sha256sum", "-c", "-")
        okay = "".join(f"{path}: OK\n" for path in paths)
        for result in (
            completed(argv, stdout=f"{paths[0]}: OK\n"),
            completed(argv, stdout=okay + f"{paths[0]}: OK\n"),
            completed(argv, stdout=okay + "foreign: OK\n"),
            completed(argv, returncode=1, stdout=okay),
            completed(argv, stdout=f"{paths[0]}: OK\n{paths[1]}: FAILED\n"),
            completed(argv, returncode=2, stdout=okay),
            completed(argv, returncode=1, stderr="unavailable"),
            PermissionError("sha256sum unavailable"),
        ):
            with self.subTest(result=result):
                host = FakeHost((result,))
                problem = backuproots.hash_objects(cast(Host, host), SOURCE, names)
                self.assertIsInstance(problem, Problem)
                assert isinstance(problem, Problem)
                self.assertIn("store object check", problem.problem)
                self.assertEqual(problem.fix, "")
                self.assertEqual(len(host.calls), 1)


class HeldStoreWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.walk_dir = "/example/walk"
        self.copy = os.path.join(backupset.files_dir(PREVIOUS), ROOT)
        self.walk_listing = os.path.join(self.walk_dir, ROOT + ".listing")
        objects = (b"fictitious second", b"fictitious first")
        self.names = tuple(hashlib.sha256(data).hexdigest() for data in objects)
        self.content = "".join(f"{name}\t{len(data)}\n" for name, data in zip(self.names, objects, strict=True))
        # The manifest may name a listing differently from the scratch file.
        self.pin = backupset.ListingPin(
            "set-store.listing", len(self.content), hashlib.sha256(self.content.encode()).hexdigest(),
            len(objects), sum(map(len, objects)),
        )
        self.set_listing = os.path.join(PREVIOUS, self.pin.file)
        self.argv = (
            tuple(backuproots._store_stray_argv()),
            tuple(backuproots._store_listing_argv(self.walk_listing)),
            tuple(backuproots._store_sort_argv(self.walk_listing)),
            ("sha256sum", self.walk_listing),
            ("awk", "-F", "\t", '{n++; b+=$2} END {printf "%.0f %.0f\\n", n, b}', self.walk_listing),
        )

    def _bound(self, host: FakeHost, pin: backupset.ListingPin | None, *, version: int = 1) -> backuproots.HeldRoot:
        manifest = replace(manifest_with({}), version=version, listings={ROOT: pin} if pin is not None else {})
        row = backupset.InventoryRoot(ROOT, SOURCE, (), backupset.RootKind.STORE, False)
        (root,) = backuproots.held(cast(Host, host), (row,), replace(previous(), manifest=manifest))
        return root

    def _host(self, *hash_results: subprocess.CompletedProcess[str]) -> FakeHost:
        return FakeHost((
            completed(self.argv[0]), completed(self.argv[1]), completed(self.argv[2]),
            completed(self.argv[3], stdout=f"{self.pin.sha256}  {self.walk_listing}\n"),
            completed(self.argv[4], stdout=f"{self.pin.objects} {self.pin.bytes}\n"),
            *hash_results,
        ), stats={self.walk_listing: cast(os.stat_result, mock.Mock(st_size=self.pin.size))},
            files={self.set_listing: self.content})

    def test_walk_holds_copy_to_pin_then_reads_set_listing_and_hashes_every_name(self) -> None:
        argv = ("sha256sum", "-c", "-")
        for failed in (False, True):
            with self.subTest(failed=failed):
                paths = tuple(f"{name[:2]}/{name[2:4]}/{name}" for name in self.names)
                output = "".join(f"{path}: {'FAILED' if failed else 'OK'}\n" for path in reversed(paths))
                host = self._host(completed(argv, returncode=int(failed), stdout=output))
                self.assertEqual(
                    self._bound(host, self.pin).walk(self.walk_dir),
                    backuproots.StoreWalk(self.pin.objects, self.pin.bytes, self.names, tuple(sorted(self.names)) if failed else ()),
                )
                self.assertEqual(host.calls, [
                    ("run", self.argv[0], {"cwd": self.copy}),
                    ("run", self.argv[1], {"cwd": self.copy}),
                    ("run", self.argv[2], {"cwd": None}),
                    ("run", self.argv[3], {"cwd": None}),
                    ("run", self.argv[4], {"cwd": None}),
                    ("stat", self.walk_listing, {}),
                    ("read_text", self.set_listing, {}),
                    ("run", argv, {"cwd": self.copy, "input": "".join(f"{name}  {path}\n" for name, path in zip(self.names, paths, strict=True))}),
                ])

    def test_staging_walk_checks_only_listed_names_and_keeps_the_pin_counts(self) -> None:
        copy = backupset.store_copy_dir("/example/staging", ROOT)
        paths = tuple(f"{name[:2]}/{name[2:4]}/{name}" for name in self.names)
        argv = ("sha256sum", "-c", "-")
        for failed in (False, True):
            with self.subTest(failed=failed):
                failed_names = (self.names[0],) if failed else ()
                output = "".join(f"{path}: {'FAILED' if name in failed_names else 'OK'}\n"
                                 for name, path in zip(self.names, paths, strict=True))
                host = FakeHost((completed(self.argv[0]), completed(argv, returncode=int(failed), stdout=output)),
                                files={self.set_listing: self.content})
                self.assertEqual(self._bound(host, self.pin, version=backupset.MANIFEST_VERSION).walk(self.walk_dir),
                                 backuproots.StoreWalk(self.pin.objects, self.pin.bytes, self.names, failed_names))
                self.assertEqual(host.calls, [
                    ("run", self.argv[0], {"cwd": copy}),
                    ("read_text", self.set_listing, {}),
                    ("run", argv, {"cwd": copy, "input": "".join(f"{name}  {path}\n" for name, path in zip(self.names, paths, strict=True))}),
                ])
                self.assertEqual(host.responses, [])

    def test_staging_walk_refuses_count_mismatch_and_stray_before_hashing(self) -> None:
        copy = backupset.store_copy_dir("/example/staging", ROOT)
        host = FakeHost((completed(self.argv[0]),), files={self.set_listing: self.content})
        wrong = replace(self.pin, objects=self.pin.objects + 1)
        self.assertEqual(self._bound(host, wrong, version=backupset.MANIFEST_VERSION).walk(self.walk_dir),
                         Problem(f"store listing {self.set_listing} names {len(self.names)} object(s), expected {wrong.objects}", ""))
        self.assertEqual(host.calls, [("run", self.argv[0], {"cwd": copy}), ("read_text", self.set_listing, {})])
        host = FakeHost((completed(self.argv[0], stdout="./stray\n"),))
        self.assertEqual(self._bound(host, self.pin, version=backupset.MANIFEST_VERSION).walk(self.walk_dir),
                         Problem(f"{copy}/stray is not an object in its own shard directories", ""))
        self.assertEqual(host.calls, [("run", self.argv[0], {"cwd": copy})])

    def test_no_pin_and_stray_entry_refuse_before_listing(self) -> None:
        host = FakeHost()
        self.assertEqual(
            self._bound(host, None).walk(self.walk_dir),
            Problem(f"{ROOT}: the set predates the store listing", "Run sudo python3 -m gideon backup run, then retry."),
        )
        self.assertEqual(host.calls, [])
        host = FakeHost((completed(self.argv[0], stdout="./stray\n"),))
        self.assertEqual(
            self._bound(host, self.pin).walk(self.walk_dir),
            Problem(f"{self.copy}/stray is not an object in its own shard directories", ""),
        )
        self.assertEqual(host.calls, [("run", self.argv[0], {"cwd": self.copy})])

    def test_each_pin_field_must_match_before_names_are_read_or_hashed(self) -> None:
        for pin in (
            replace(self.pin, size=self.pin.size + 1), replace(self.pin, sha256=hashlib.sha256(b"different fictitious listing").hexdigest()),
            replace(self.pin, objects=self.pin.objects + 1), replace(self.pin, bytes=self.pin.bytes + 1),
        ):
            with self.subTest(pin=pin):
                host = self._host()
                self.assertEqual(
                    self._bound(host, pin).walk(self.walk_dir),
                    Problem(f"{self.copy} does not match the store listing's manifest pin", ""),
                )
                self.assertEqual(host.calls[-1], ("stat", self.walk_listing, {}))

    def test_tool_failures_refuse_without_retry_and_have_empty_fix(self) -> None:
        for index, argv in enumerate(self.argv):
            for result in (completed(argv, returncode=1, stderr="denied"), PermissionError("unavailable")):
                with self.subTest(index=index, result=result):
                    host = self._host()
                    host.responses[index:] = [result]
                    problem = self._bound(host, self.pin).walk(self.walk_dir)
                    self.assertIsInstance(problem, Problem)
                    assert isinstance(problem, Problem)
                    self.assertEqual(problem.fix, "")
                    self.assertEqual(len(host.calls), index + 1)

    def test_short_hash_report_and_malformed_set_listing_refuse(self) -> None:
        host = self._host(completed(("sha256sum", "-c", "-"), stdout=f"{self.names[0][:2]}/{self.names[0][2:4]}/{self.names[0]}: OK\n"))
        problem = self._bound(host, self.pin).walk(self.walk_dir)
        self.assertIsInstance(problem, Problem)
        assert isinstance(problem, Problem)
        self.assertIn("store object check", problem.problem)
        self.assertEqual(problem.fix, "")
        host = self._host()
        host.files[self.set_listing] = "fictitious malformed listing\n"
        self.assertEqual(
            self._bound(host, self.pin).walk(self.walk_dir),
            Problem(f"store listing {self.set_listing} contains a malformed line", ""),
        )
        self.assertEqual(host.calls[-1], ("read_text", self.set_listing, {}))

    def test_empty_store_walks_without_hash_command(self) -> None:
        self.content = ""
        self.pin = replace(self.pin, size=0, sha256=hashlib.sha256(b"").hexdigest(), objects=0, bytes=0)
        host = self._host()
        self.assertEqual(self._bound(host, self.pin).walk(self.walk_dir), backuproots.StoreWalk(0, 0, (), ()))
        self.assertEqual(host.calls[-1], ("read_text", self.set_listing, {}))

    def test_other_kinds_refuse_and_base_requires_implementation(self) -> None:
        host = FakeHost()
        ref = previous()
        assert ref.manifest is not None
        for kind in (backupset.RootKind.SNAPSHOT, backupset.RootKind.REPOSITORY):
            with self.subTest(kind=kind):
                row = backupset.InventoryRoot(ROOT, SOURCE, (), kind, False)
                (root,) = backuproots.held(cast(Host, host), (row,), ref)
                self.assertEqual(root.walk(self.walk_dir), Problem(f"{ROOT} is not a store", ""))
        root = backuproots.HeldRoot(cast(Host, host), ROOT, SOURCE, self.copy, (), ref.manifest)
        with self.assertRaises(NotImplementedError):
            root.walk(self.walk_dir)
        self.assertEqual(host.calls, [])


class CommandBoundary(unittest.TestCase):
    def test_commands_keep_root_decisions_in_bound_roots(self) -> None:
        repository = Path(__file__).resolve().parent.parent
        for name in ("backup.py", "restore.py", "drill.py"):
            module = Path("gideon/host") / name
            with self.subTest(module=str(module)):
                source = (repository / module).read_text(encoding="utf-8")
                self.assertEqual(root_boundary_findings(source, str(module)), [])

    def test_every_rule_refuses_inline_command_source(self) -> None:
        name = next(iter(sorted(ROOT_NAMES)))
        examples = (
            (f"value = {name!r}\n", f"root-name literal {name!r}"),
            (f"value = {name + '/child'!r}\n", f"root-name literal {name + '/child'!r}"),
            (f'value = f"{name}/{{child}}"\n', f"root-name literal {name + '/'!r}"),
            ("value = root.snapshotted\n", "root policy read .snapshotted"),
            ("value = root.restore_in_place\n", "root policy read .restore_in_place"),
            ("value = FILES_DIR\n", "layout reference FILES_DIR"),
            ("value = backupset.REPOSITORY_PATH\n", "layout reference .REPOSITORY_PATH"),
        )
        for source, finding in examples:
            with self.subTest(source=source):
                self.assertEqual(root_boundary_findings(source, "inline.py"), [f"inline.py:1: {finding}"])


if __name__ == "__main__":
    unittest.main()
