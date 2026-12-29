"""Backup-run stages over a dict-backed Host seam."""

import argparse
import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Generator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from derivedstores_fake import empty_store_result, empty_store_secrets
from test_pgbackrest import info_json, repository_info

from gideon.host import (
    backup,
    backuplock,
    backuproots,
    backupset,
    cas,
    derivedstores,
    pgbackrest,
    report,
    secrets,
    stack,
    stages,
)
from gideon.host.render.opensearch import OPENSEARCH_SNAPSHOTS_ROOT
from gideon.host.render.pgbackrest import (
    CIPHER_REPOSITORY_ROOT,
    REPOSITORY_PASSPHRASE_NAME,
    REPOSITORY_PATH,
)
from gideon.host.render.qdrant import QDRANT_SNAPSHOTS_ROOT
from gideon.host.report import StageResult
from gideon.host.steps.site_dirs import AGE_IDENTITY_PATH, AGE_RECIPIENT_PATH
from gideon.host.sysio import Command, PathLike, RealHost

RENDERED = "/etc/gideon/rendered"
SITE_PATH = "/etc/gideon/site.yaml"
CHECKOUT = "/work/GIDEON"
NOW = datetime(2026, 9, 2, 12, 0, tzinfo=UTC)
RECIPIENT = "age1" + "a" * 58
IDENTITY = "AGE-SECRET-KEY-1" + "A" * 58
GIDEON_IDS = backupset.AccountIds(999, 983)
OLD_LABEL = "20260901T120000Z"
RESEED_ROOTS = (derivedstores.OPENSEARCH_RESEED_ASIDE, derivedstores.OPENSEARCH_RESEED_DISCARD)
BACKUP_INFO = {
    "repo": [repository_info()],
    "backup": [
        {
            "label": "old-full",
            "type": "full",
            "timestamp": {"stop": (NOW - timedelta(days=3)).timestamp()},
        }
    ]
}
FRESH_INFO = {
    "repo": [repository_info()],
    "backup": [
        {
            "label": "new-incr",
            "type": "incr",
            "timestamp": {"stop": NOW.timestamp()},
        }
    ]
}

SITE = """\
office:
  name: Test Office
  short_name: TEST
  timezone: Etc/UTC
hostname: gideon.test
lan_cidrs: [192.0.2.0/24]
jurisdiction:
  circuit: ca6
  districts: [tnmd]
  states: [TN]
auth:
  ldap:
    host: ad.test
backup:
  target:
    host: nas.test
    path: /backup
alerts:
  smtp:
    host: smtp.test
    from: gideon@test
  recipients: [csa@test]
"""


def result(
    argv: Sequence[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), returncode, stdout, stderr)


def stat_result(
    inode: int,
    *,
    size: int = 10,
    mtime: float = 100.0,
    mode: int = 0o644,
    uid: int = 1000,
    gid: int = 1000,
) -> os.stat_result:
    return os.stat_result(
        (0o100000 | mode, inode, 0, 1, uid, gid, size, mtime, mtime, mtime)
    )


def entry(path: str, *, sha256: str | None = None, size: int = 10, mtime: float = 100.0) -> backupset.Entry:
    return backupset.Entry(path, "f", size, 1000, 1000, 0o644, mtime, sha256)


def previous_manifest() -> backupset.Manifest:
    return backupset.Manifest(
        1,
        OLD_LABEL,
        backupset.Kind.NIGHTLY,
        NOW - timedelta(days=1, minutes=1),
        NOW - timedelta(days=1),
        "0.0.17",
        CHECKOUT,
        "old-commit",
        "gideon.test",
        None,
        "old-full",
        "full",
        NOW - timedelta(days=1),
        {"gideon": {}, "openwebui": {}},
        {
            "etc-gideon": (entry("unchanged", sha256="a" * 64),),
            CIPHER_REPOSITORY_ROOT: (entry("old.dat", sha256="e" * 64),),
        },
        "b" * 64,
        (RECIPIENT,),
        backupset.LinkVerdict(1, 1),
        "f" * 64,
    )


class FakeHost:
    """A command queue plus file and stat dictionaries."""

    def __init__(
        self,
        *,
        files: Mapping[str, str] | None = None,
        names: Sequence[str] = (),
        commands: Mapping[tuple[str, ...], Sequence[subprocess.CompletedProcess[str]]] | None = None,
        stats: Mapping[str, os.stat_result] | None = None,
        euid: int = 0,
    ) -> None:
        self.files = dict(files or {})
        self.piece_reads: list[tuple[str, int]] = []
        self.names = list(names)
        self.commands = {key: list(value) for key, value in (commands or {}).items()}
        self.stats = dict(stats or {})
        self.euid = euid
        self.calls: list[tuple[tuple[str, ...], str | None, float | None]] = []
        self.mkdir_calls: list[str] = []
        self.locks: dict[str, str] = {}
        self.reseed_entries: list[str] = []
        self.reseed_lock_reads: list[set[str]] = []

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env
        command = tuple(argv)
        self.calls.append((command, input, timeout))
        queue = self.commands.get(command)
        if not queue:
            queue = next(
                (value for key, value in self.commands.items() if command[: len(key)] == key and value),
                None,
            )
        reply = queue.pop(0) if queue else empty_store_result(command, input, RENDERED)
        if reply is None:
            reply = result(command)
        if reply.returncode != 0:
            return reply
        if command and command[0] == "mv" and len(command) == 3:
            source, destination = command[1:]
            for path in tuple(self.files):
                if path == source or path.startswith(source + "/"):
                    self.files[destination + path[len(source) :]] = self.files.pop(path)
            for path in tuple(self.stats):
                if path == source or path.startswith(source + "/"):
                    self.stats[destination + path[len(source) :]] = self.stats.pop(path)
            self.names.append(os.path.basename(destination))
        if command[:2] == ("rm", "-rf") and len(command) == 3:
            removed = command[2]
            for path in tuple(self.files):
                if path == removed or path.startswith(removed + "/"):
                    self.files.pop(path)
            self.names = [name for name in self.names if backupset.set_dir(name) != removed]
        return reply

    def read_bytes(self, path: PathLike) -> bytes:
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(errno.ENOENT, f"missing {key}", key)
        return self.files[key].encode("utf-8")

    def read_pieces(self, path: PathLike, piece_size: int) -> Generator[bytes, None, None]:
        self.piece_reads.append((os.fspath(path), piece_size))
        data = self.read_bytes(path)
        for start in range(0, len(data), piece_size):
            yield data[start : start + piece_size]

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding, mode
        self.files[os.fspath(path)] = text

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        if os.fspath(path) == os.fspath(derivedstores.OPENSEARCH_RESEED_ASIDE.parent):
            self.reseed_lock_reads.append(set(self.locks))
            return list(self.reseed_entries)
        if os.fspath(path) == backupset.SETS_DIR:
            return list(self.names)
        return []

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key not in self.stats:
            raise FileNotFoundError(key)
        return self.stats[key]

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in self.stats:
            return self.stats[key]
        if key in self.files:
            return stat_result(1, size=len(self.files[key]))
        raise FileNotFoundError(key)

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del path, uid, gid

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode, parents, exist_ok
        self.mkdir_calls.append(os.fspath(path))
        self.files[os.fspath(path)] = ""

    def take_lock(self, path: PathLike, record: str) -> str | None:
        key = os.fspath(path)
        if key in self.locks:
            return self.locks[key]
        self.locks[key] = record
        return None

    def release_lock(self, path: PathLike) -> None:
        self.locks.pop(os.fspath(path), None)

    def geteuid(self) -> int:
        return self.euid


def _commands(
    *, old: backupset.Manifest | None = None, pre_restore: bool = False,
) -> dict[tuple[str, ...], list[subprocess.CompletedProcess[str]]]:
    info_argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
    proof_argv = tuple(pgbackrest.passphrase_proof_argv(RENDERED, GIDEON_IDS.gid))
    label = backupset.pre_restore_label(NOW) if pre_restore else backupset.nightly_label(NOW)
    partial = backupset.partial_dir(label)
    final = backupset.set_dir(label)
    tarball = os.path.join(partial, backupset.TARBALL_NAME)
    commands: dict[tuple[str, ...], list[subprocess.CompletedProcess[str]]] = {
        ("getent", "passwd", backupset.SERVICE_ACCOUNT): [
            result(
                ("getent", "passwd", backupset.SERVICE_ACCOUNT),
                stdout=(
                    f"{backupset.SERVICE_ACCOUNT}:x:{GIDEON_IDS.uid}:"
                    f"{GIDEON_IDS.gid}::/home/{backupset.SERVICE_ACCOUNT}:/bin/bash\n"
                ),
            )
        ],
        ("getent", "group", secrets.SERVICE_GROUP): [result((), stdout=f"{secrets.SERVICE_GROUP}:x:{GIDEON_IDS.gid}:\n")],
        proof_argv: [result(proof_argv, stdout=info_json())],
        tuple(stack.exec_argv(RENDERED, "postgres", "pg_isready")): [result(())],
        info_argv: [result(info_argv, stdout=json.dumps(BACKUP_INFO)), result(info_argv, stdout=json.dumps(FRESH_INFO))],
        tuple(stack.exec_argv(RENDERED, "postgres", "psql", "-U", "gideon_audit", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-")): [result(())] * 3,
        tuple(pgbackrest.backup_argv(RENDERED, "full", expire_auto=not pre_restore)): [result(())],
        tuple(pgbackrest.backup_argv(RENDERED, "incr")): [result(())],
        tuple(pgbackrest.exec_argv(RENDERED, "check")): [result(())],
        ("age-keygen", "-y", os.fspath(AGE_IDENTITY_PATH)): [
            result((), stdout="age1" + "c" * 58 + "\n")
        ],
        tuple(stack.exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "gideon", "-tA", "-f", "-")): [
            result((), stdout="public.users\ninvalid-name\n"),
            result((), stdout="public.users|3\n"),
        ],
        tuple(stack.exec_argv(RENDERED, "postgres", "psql", "-U", "postgres", "-d", "openwebui", "-tA", "-f", "-")): [
            result((), stdout="main.chats\n"),
            result((), stdout="main.chats|4\n"),
        ],
        ("sha256sum", tarball): [result((), stdout=f"{'c' * 64}  {tarball}\n")],
        ("git", "-c", f"safe.directory={CHECKOUT}", "-C", CHECKOUT, "rev-parse", "HEAD"): [result((), stdout="new-commit\n")],
        ("find", "/etc/gideon/secrets", "-type", "f", "-exec", "sha256sum", "{}", "+"): [
            result((), stdout=f"{'1' * 64}  /etc/gideon/secrets/webui_secret_key\n{'2' * 64}  /etc/gideon/secrets/ldap_bind_password\n")
        ],
        ("mv", partial, final): [result(())],
    }
    for inventory_root in backupset.inventory_roots(CHECKOUT):
        if inventory_root.kind is backupset.RootKind.STORE:
            continue
        directory = (
            os.path.join(backupset.files_dir(partial), inventory_root.name)
            if inventory_root.snapshotted
            else inventory_root.source
        )
        if inventory_root.name == "etc-gideon":
            records = "d\t4096\t1000\t1000\t755\t100.0\t\0f\t10\t1000\t1000\t644\t100.0\tunchanged\0"
        elif inventory_root.name == CIPHER_REPOSITORY_ROOT:
            records = (
                "d\t4096\t1000\t1000\t755\t100.0\t\0"
                "f\t10\t1000\t1000\t644\t100.0\tbackup.info\0"
                "f\t10\t1000\t1000\t644\t100.0\told.dat\0"
                "f\t10\t1000\t1000\t644\t101.0\tnew.dat\0"
            )
        else:
            records = "d\t4096\t1000\t1000\t755\t100.0\t\0f\t5\t1000\t1000\t644\t101.0\tfile.txt\0"
        find_argv: tuple[str, ...] = ("find", directory, "-printf", backupset.FIND_FORMAT)
        commands[find_argv] = [result(find_argv, stdout=records)]
        if inventory_root.kind is backupset.RootKind.REPOSITORY:
            repository_paths = sorted(
                os.path.join(directory, name)
                for name in ("backup.info", "old.dat", "new.dat")
                if old is None or name != "old.dat"
            )
            repository_hash_argv: tuple[str, ...] = ("sha256sum", "--", *repository_paths)
            commands[repository_hash_argv] = [
                result(
                    repository_hash_argv,
                    stdout="".join(f"{'d' * 64}  {path}\n" for path in repository_paths),
                )
            ]
    store = next(root for root in backupset.inventory_roots(CHECKOUT) if root.kind is backupset.RootKind.STORE)
    copy = backupset.store_copy_dir(backupset.STAGING, store.name)
    listing_path = backupset.listing_path(partial, store.name)
    for number, arrived in ((1, 1), (2, 0)):
        store_rsync = (
            "rsync", "-rtp", "--stats", "--exclude=.*",
            "--ignore-existing", f"--files-from={partial}/{store.name}.pass{number}.paths",
            store.source + "/", copy + "/",
        )
        commands[store_rsync] = [
            result(store_rsync, stdout=f"Number of regular files transferred: {arrived}\n")
        ]
    uploads = next(root for root in backupset.inventory_roots(CHECKOUT) if root.user_written)
    uploads_copy = os.path.join(backupset.files_dir(partial), uploads.name)
    previous_copy = (
        (f"--link-dest={backupset.files_dir(backupset.set_dir(old.label))}/{uploads.name}/",)
        if old is not None else ()
    )
    uploads_rsync = (
        "rsync", "-a",
        *(f"--exclude={pattern}" for pattern in uploads.exclusions),
        *previous_copy,
        "--stats", uploads.source + "/", uploads_copy + "/",
    )
    commands[uploads_rsync] = [
        result(uploads_rsync, stdout="Number of regular files transferred: 0\n")
    ]
    commands[tuple(backuproots._store_stray_argv(store.exclusions))] = [result((), stdout="")]
    commands[(
        "env", "LC_ALL=C", "sort", "-u", "-o", listing_path,
        f"{partial}/{store.name}.pass1.listing", f"{partial}/{store.name}.pass2.listing",
    )] = [result(())]
    commands[("sha256sum", listing_path)] = [result((), stdout=f"{'d' * 64}  {listing_path}\n")]
    final_listing = backupset.listing_path(final, store.name)
    commands[("sha256sum", final_listing)] = [result((), stdout=f"{'d' * 64}  {final_listing}\n")]
    commands[("awk", "-F", "\t", '{n++; b+=$2} END {printf "%.0f %.0f\\n", n, b}', listing_path)] = [result((), stdout="1 7\n")]
    if old is not None:
        commands[tuple(pgbackrest.backup_argv(RENDERED, "incr"))] = [result(())]
    return commands


def _host(*, previous: bool = False, euid: int = 0, pre_restore: bool = False) -> FakeHost:
    files = {
        **empty_store_secrets(),
        str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)): "fictitious-archived-passphrase\n",
        SITE_PATH: SITE,
        f"{RENDERED}/compose.yaml": "services: {}\n",
        os.fspath(AGE_RECIPIENT_PATH): RECIPIENT + "\n",
        os.fspath(AGE_IDENTITY_PATH): IDENTITY + "\n",
        os.fspath(cas.ROOT): "",
    }
    names: list[str] = []
    stats: dict[str, os.stat_result] = {}
    label = backupset.pre_restore_label(NOW) if pre_restore else backupset.nightly_label(NOW)
    partial = backupset.partial_dir(label)
    for row in backupset.inventory_roots(CHECKOUT):
        if row.kind is backupset.RootKind.SNAPSHOT:
            copy = os.path.join(backupset.files_dir(partial), row.name)
            if row.name == "etc-gideon":
                files[os.path.join(copy, "unchanged")] = "unchanged!"
            else:
                files[os.path.join(copy, "file.txt")] = "draft"
    old = previous_manifest() if previous else None
    if old is not None:
        names.append(OLD_LABEL)
        files[os.path.join(backupset.set_dir(OLD_LABEL), backupset.MANIFEST_NAME)] = old.to_json()
        stats[os.path.join(backupset.files_dir(partial), "etc-gideon", "unchanged")] = stat_result(7)
        stats[os.path.join(backupset.set_dir(OLD_LABEL), backupset.FILES_DIR, "etc-gideon", "unchanged")] = stat_result(7)
    for path in ("/usr/bin/bash", "/usr/bin/age", "/usr/bin/age-keygen", "/usr/bin/rsync"):
        files[path] = ""
    stats[os.fspath(AGE_IDENTITY_PATH)] = stat_result(
        9, mode=0o400, uid=0, gid=0
    )
    store = next(root for root in backupset.inventory_roots(CHECKOUT) if root.kind is backupset.RootKind.STORE)
    stats[backupset.listing_path(partial, store.name)] = stat_result(10, size=70)
    return FakeHost(
        files=files, names=names, commands=_commands(old=old, pre_restore=pre_restore),
        stats=stats, euid=euid,
    )


class Preconditions(unittest.TestCase):
    def test_root_refusal(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = backup.run_backup_run(argparse.Namespace(), host=_host(euid=1000), now=NOW)
        self.assertEqual(code, 1)
        self.assertIn("root", err.getvalue())

    def test_missing_prerequisite_refusals_name_their_fixes(self) -> None:
        cases = (
            (SITE_PATH, "site file", "Correct the site file"),
            (f"{RENDERED}/compose.yaml", "rendered Compose", "gideon apply"),
            ("/usr/bin/rsync", "backup tool", "host provision --only host-tools"),
            ("/usr/bin/age-keygen", "backup tool", "host provision --only host-tools"),
            (os.fspath(AGE_RECIPIENT_PATH), "age recipient", "age-recipient"),
            (os.fspath(AGE_IDENTITY_PATH), "box identity", "age-identity"),
        )
        for path, problem, fix in cases:
            with self.subTest(path=path):
                host = _host()
                host.files.pop(path)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(argparse.Namespace(), host=host, now=NOW)
                self.assertEqual(code, 1)
                self.assertIn(problem, err.getvalue())
                self.assertIn(fix, err.getvalue())

    def test_identity_custody_refusals_name_the_step(self) -> None:
        for details in (stat_result(9, mode=0o644, uid=0, gid=0), stat_result(9, mode=0o400, uid=1000, gid=1000)):
            with self.subTest(details=details):
                host = _host()
                host.stats[os.fspath(AGE_IDENTITY_PATH)] = details
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(argparse.Namespace(), host=host, now=NOW)
                self.assertEqual(code, 1)
                self.assertIn("box identity is not root-only", err.getvalue())
                self.assertIn("host provision --only age-identity", err.getvalue())

    def test_identity_derivation_refusals_hide_child_stderr(self) -> None:
        command = ("age-keygen", "-y", os.fspath(AGE_IDENTITY_PATH))
        for child in (
            result(command, returncode=1, stderr="DERIVE-CHILD-ERROR"),
            result(command, stdout="not-an-age-recipient\n", stderr="DERIVE-CHILD-ERROR"),
        ):
            with self.subTest(child=child):
                host = _host()
                host.commands[command] = [child]
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(argparse.Namespace(), host=host, now=NOW)
                self.assertEqual(code, 1)
                self.assertIn("box identity cannot be read as an age identity", err.getvalue())
                self.assertIn("Delete /etc/gideon/backup_age_identity", err.getvalue())
                self.assertNotIn("DERIVE-CHILD-ERROR", err.getvalue())

    def test_postgres_info_and_audit_refusals(self) -> None:
        for command, fix_text in (
            (tuple(stack.exec_argv(RENDERED, "postgres", "pg_isready")), "gideon apply"),
            (tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json")), "logs postgres"),
            (tuple(stack.exec_argv(RENDERED, "postgres", "psql", "-U", "gideon_audit", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-")), "logs postgres"),
        ):
            with self.subTest(command=command):
                host = _host()
                host.commands[command] = [result(command, returncode=1)]
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(argparse.Namespace(), host=host, now=NOW)
                self.assertEqual(code, 1)
                self.assertIn(fix_text, err.getvalue())

    def test_plain_repository_refuses_before_backup_stages(self) -> None:
        host = _host()
        command = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        host.commands[command] = [result(command, stdout=info_json(cipher="none"))]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = backup.run_backup_run(argparse.Namespace(), host=host, now=NOW)
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("repository cipher is none", err.getvalue())
        self.assertIn(report.apply_fix(), err.getvalue())

    def test_malformed_recipient_refuses_with_provision_fix(self) -> None:
        host = _host()
        host.files[os.fspath(AGE_RECIPIENT_PATH)] = "not-an-age-recipient\n"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = backup.run_backup_run(argparse.Namespace(), host=host, now=NOW)
        self.assertEqual(code, 1)
        self.assertIn("age recipient is malformed", err.getvalue())
        self.assertIn("host provision --only age-recipient", err.getvalue())

    def test_label_requires_operator_grammar(self) -> None:
        host = _host()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = backup.run_backup_run(
                argparse.Namespace(label="20260902T120000Z", full=False),
                host=host,
                now=NOW,
            )
        self.assertEqual(code, 1)
        self.assertIn("operator label", err.getvalue())
        self.assertIn("pre-[A-Za-z0-9._-]+", err.getvalue())

    def test_nightly_collision_advances_one_second_and_partial_collides(self) -> None:
        complete = backupset.SetRef(
            "20260902T120000Z", "/sets/complete", NOW, True
        )
        partial = backupset.SetRef(
            "20260902T120001Z.partial", "/sets/partial", None, False
        )
        chosen = backup._choose_label(
            args=argparse.Namespace(label=None), now=NOW, sets=(complete, partial)
        )
        self.assertEqual(chosen, ("20260902T120002Z", backupset.Kind.NIGHTLY))


class BackupRun(unittest.TestCase):
    def test_refuses_while_a_foreign_holder_has_the_lock(self) -> None:
        host = _host()
        holder = backuplock.Record("restore", os.getpid() + 1, NOW)
        stored = holder.to_json()
        host.locks[backuplock.BACKUP_LOCK.path] = stored
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None),
                host=host,
                root=CHECKOUT,
                now=NOW,
            )
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(holder.command, err.getvalue())
        self.assertIn(holder.started.isoformat(), err.getvalue())
        self.assertEqual(host.calls, [])
        self.assertEqual(host.locks[backuplock.BACKUP_LOCK.path], stored)

    def test_nested_run_passes_and_leaves_the_holder_lock(self) -> None:
        host = _host()
        stored = backuplock.Record("restore", os.getpid(), NOW).to_json()
        host.locks[backuplock.BACKUP_LOCK.path] = stored
        with contextlib.redirect_stdout(io.StringIO()):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None),
                host=host,
                root=CHECKOUT,
                now=NOW,
            )
        self.assertEqual(code, 0)
        self.assertEqual(host.locks[backuplock.BACKUP_LOCK.path], stored)

    def test_supplied_clock_before_the_backup_stop_never_becomes_the_boundary(self) -> None:
        supplied = NOW
        stop = NOW + timedelta(hours=1)
        host = _host()
        info_argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        fresh = {"repo": [repository_info()], "backup": [{"label": "new-full", "type": "full", "timestamp": {"stop": stop.timestamp()}}]}
        host.commands[info_argv] = [
            result(info_argv, stdout=json.dumps(BACKUP_INFO)),
            result(info_argv, stdout=json.dumps(fresh)),
        ]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None),
                host=host,
                root=CHECKOUT,
                now=supplied,
            )
        self.assertEqual(code, 0, out.getvalue())
        label = backupset.nightly_label(supplied)
        manifest_path = os.path.join(backupset.set_dir(label), backupset.MANIFEST_NAME)
        parsed = backupset.parse_manifest(host.files[manifest_path])
        assert isinstance(parsed, backupset.Manifest)
        self.assertEqual(parsed.label, label)
        self.assertEqual(parsed.started, supplied)
        self.assertGreater(parsed.archive_through, stop)
        self.assertGreater(parsed.finished, stop)
        self.assertIn(
            f"postgres: ok — pgBackRest full backup new-full; archive through {parsed.archive_through.isoformat()}\n",
            out.getvalue(),
        )

    def test_full_run_orders_stages_and_writes_manifest(self) -> None:
        host = _host()
        out = io.StringIO()
        records: list[str] = []
        original_take_lock = host.take_lock

        def capture_lock(path: PathLike, record: str) -> str | None:
            records.append(record)
            return original_take_lock(path, record)

        with (
            mock.patch.object(host, "take_lock", side_effect=capture_lock),
            contextlib.redirect_stdout(out),
        ):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None),
                host=host,
                root=CHECKOUT,
                now=NOW,
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(records), 1)
        record = backuplock.parse(records[0])
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record.command, report.command_name("backup run"))
        self.assertEqual(record.started, NOW)
        self.assertNotIn(backuplock.BACKUP_LOCK.path, host.locks)
        self.assertEqual(
            [line.split(":", 1)[0] for line in out.getvalue().splitlines()],
            ["intent", "indexes", "files", "secrets", "postgres", "complete", "counts", "manifest", "prune", "applied"],
        )
        self.assertIn("indexes: ok — qdrant: 0 collection(s) in ", out.getvalue())
        self.assertIn("; opensearch: 0 index(es) in ", out.getvalue())
        self.assertIn("complete: ok — completed 2 root(s); data-bulk-openwebui: 0 file(s), data-bulk-cas: 0 object(s) arrived since the first pass", out.getvalue())
        self.assertIn("prune: ok — pruned 0 old set(s); data-bulk-cas: removed 0 object(s) from the store copy", out.getvalue())
        manifest_path = os.path.join(backupset.set_dir("20260902T120000Z"), backupset.MANIFEST_NAME)
        parsed = backupset.parse_manifest(host.files[manifest_path])
        self.assertIsInstance(parsed, backupset.Manifest)
        assert isinstance(parsed, backupset.Manifest)
        self.assertGreater(parsed.archive_through, NOW)
        self.assertGreaterEqual(parsed.finished, parsed.archive_through)
        self.assertEqual(parsed.started, NOW)
        self.assertEqual(parsed.version, backupset.MANIFEST_VERSION)
        self.assertTrue(parsed.store_in_staging)
        self.assertEqual(parsed.commit, "new-commit")
        self.assertEqual(parsed.recipients, (RECIPIENT, "age1" + "c" * 58))
        self.assertEqual(parsed.gideon_ids, GIDEON_IDS)
        partial = backupset.partial_dir(parsed.label)
        for row in backupset.inventory_roots(CHECKOUT):
            if row.kind is not backupset.RootKind.SNAPSHOT:
                continue
            with self.subTest(root=row.name):
                copy = os.path.join(backupset.files_dir(partial), row.name)
                installed = os.path.join(backupset.files_dir(backupset.set_dir(parsed.label)), row.name)
                for argv, *_ in host.calls:
                    for argument in argv:
                        self.assertNotIn(copy + "/", argument.rstrip("/"), argv)
                files = [item for item in parsed.inventory[row.name] if item.kind == "f"]
                self.assertTrue(files)
                for item in files:
                    data = host.read_bytes(os.path.join(installed, item.path))
                    self.assertEqual(item.sha256, hashlib.sha256(data).hexdigest())
                    self.assertIn((os.path.join(copy, item.path), cas.READ_PIECE_BYTES), host.piece_reads)
        store = next(root for root in backupset.inventory_roots(CHECKOUT) if root.kind is backupset.RootKind.STORE)
        self.assertNotIn(store.name, parsed.inventory)
        self.assertNotIn(os.path.join(backupset.files_dir(backupset.partial_dir("20260902T120000Z")), store.name), host.mkdir_calls)
        self.assertIn(backupset.store_copy_dir(backupset.STAGING, store.name), host.mkdir_calls)
        self.assertEqual(set(parsed.inventory), {root.name for root in backupset.inventory_roots(CHECKOUT) if root.kind is not backupset.RootKind.STORE})
        self.assertEqual(parsed.listings[store.name], backupset.ListingPin(f"{store.name}.listing", 70, "d" * 64, 1, 7))
        self.assertEqual(
            json.loads(host.files[manifest_path])["gideon_ids"],
            {"gid": GIDEON_IDS.gid, "uid": GIDEON_IDS.uid},
        )
        self.assertEqual(json.loads(host.files[manifest_path])["recipient"], RECIPIENT)
        self.assertEqual(json.loads(host.files[manifest_path])["recipients"], [RECIPIENT, "age1" + "c" * 58])
        self.assertEqual(
            parsed.secrets_fingerprint,
            secrets.secrets_fingerprint({"webui_secret_key": "1" * 64, "ldap_bind_password": "2" * 64}),
        )
        self.assertEqual(parsed.row_counts, {"gideon": {"public.users": 3}, "openwebui": {"main.chats": 4}})
        rsync = [call[0] for call in host.calls if call[0][0] == "rsync"]
        self.assertEqual(len(rsync), 9)
        etc = next(argv for argv in rsync if any("/etc-gideon/" in value for value in argv))
        self.assertIn("--exclude=secrets/", etc)
        self.assertNotIn("--link-dest=/data/backup-staging/sets/", " ".join(etc))
        bash = next(call for call in host.calls if call[0][:2] == ("bash", "-c"))
        self.assertIn("set -o pipefail;", bash[0][2])
        self.assertIn("age -r " + RECIPIENT + " -r age1" + "c" * 58, bash[0][2])
        self.assertIn("secrets: ok — secrets encrypted into the backup set for 2 recipients", out.getvalue())
        self.assertNotIn("secrets.tar.age", bash[0][2].split("tar -C", 1)[0])
        self.assertIn(("mv", backupset.partial_dir("20260902T120000Z"), backupset.set_dir("20260902T120000Z")), [call[0] for call in host.calls])
        expected_rsync = {
            (
                "rsync",
                "-a",
                "--exclude=secrets/",
                "--exclude=rendered/postgres/env",
                "--exclude=rendered/open-webui/env",
                "--exclude=rendered/searxng/env",
                "--exclude=rendered/gideon-egress/env",
                "--exclude=no-gpu",
                "--exclude=build-box",
                "--exclude=backup_age_identity",
                "--exclude=matters-unchecked",
                "--exclude=/archive-remote.conf",
                "/etc/gideon/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/etc-gideon/",
            ),
            (
                "rsync",
                "-a",
                *(f"--exclude={pattern}" for pattern in backupset.CHECKOUT_EXCLUSIONS),
                f"{CHECKOUT}/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/checkout/",
            ),
            (
                "rsync",
                "-a",
                "/data/registry/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/data-registry/",
            ),
            (
                "rsync",
                "-a",
                "/data/bulk/openwebui/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/data-bulk-openwebui/",
            ),
            (
                "rsync", "-a", "--exclude=/tmp/", QDRANT_SNAPSHOTS_ROOT + "/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/data-fast-qdrant-snapshots/",
            ),
            (
                "rsync", "-a", "--exclude=/tests-*/", OPENSEARCH_SNAPSHOTS_ROOT + "/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/data-fast-opensearch-snapshots/",
            ),
            (
                "rsync",
                "-a", "--stats",
                "/data/bulk/openwebui/",
                f"{backupset.partial_dir('20260902T120000Z')}/files/data-bulk-openwebui/",
            ),
            *(
                (
                    "rsync", "-rtp", "--stats", "--exclude=.*",
                    "--ignore-existing",
                    f"--files-from={backupset.partial_dir('20260902T120000Z')}/{store.name}.pass{number}.paths",
                    store.source + "/", backupset.store_copy_dir(backupset.STAGING, store.name) + "/",
                )
                for number in (1, 2)
            ),
        }
        self.assertEqual(set(rsync), expected_rsync)
        self.assertEqual(sum(argv[1:3] == ("-rtp", "--stats") for argv in rsync), 2)
        audit_inputs = [
            call[1]
            for call in host.calls
            if call[0][0] == "docker"
            and "gideon_audit" in call[0]
            and call[1] is not None
        ]
        self.assertEqual(len(audit_inputs), 3)
        self.assertIn('"phase": "intent"', audit_inputs[1] or "")
        self.assertIn('"phase": "applied"', audit_inputs[2] or "")
        applied_line = next(line for line in (audit_inputs[2] or "").splitlines() if line.startswith("\\set v_detail '"))
        applied_detail = json.loads(applied_line.removeprefix("\\set v_detail '").removesuffix("'"))
        self.assertEqual(applied_detail["stage_seconds"], dict.fromkeys(("intent", "indexes", "files", "secrets", "postgres", "complete", "counts", "manifest", "prune"), 0.0))
        self.assertEqual(applied_detail["duration_s"], 0.0)
        self.assertEqual(set(applied_detail["indexes"]), {"qdrant", "opensearch"})
        self.assertEqual(applied_detail["indexes"]["qdrant"]["names"], [])
        self.assertEqual(applied_detail["indexes"]["qdrant"]["bytes"], 0)
        self.assertEqual(applied_detail["indexes"]["opensearch"]["names"], [])
        self.assertIsNone(applied_detail["indexes"]["opensearch"]["bytes"])
        self.assertEqual(applied_detail["files"][store.name], parsed.listings[store.name].objects)
        psql_inputs = [
            call[1]
            for call in host.calls
            if call[0][0] == "docker"
            and "-U" in call[0]
            and "postgres" in call[0]
            and call[1] is not None
        ]
        self.assertIn(
            "SELECT schemaname||'.'||relname FROM pg_stat_user_tables "
            "ORDER BY schemaname, relname;\n",
            psql_inputs,
        )
        self.assertIn(
            "SELECT 'public.users', count(*) FROM public.users;\n", psql_inputs
        )
        self.assertNotIn("invalid-name", "".join(psql_inputs))

    def test_manifest_names_only_the_snapshot_root_and_progress_on_a_failed_read(self) -> None:
        host = _host()
        uploads = next(row for row in backupset.inventory_roots(CHECKOUT) if row.user_written)
        partial = backupset.partial_dir(backupset.nightly_label(NOW))
        copy = os.path.join(backupset.files_dir(partial), uploads.name)
        path, = (name for name in host.files if name.startswith(copy + "/"))
        del host.files[path]

        output = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = backup.run_backup_run(argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT, now=NOW)

        self.assertEqual(code, 1, output.getvalue())
        self.assertIn((path, cas.READ_PIECE_BYTES), host.piece_reads)
        row = next(line for line in output.getvalue().splitlines() if line.startswith("manifest:"))
        self.assertIn(f"manifest: refuse — hashing failed for {uploads.name} after 0 of 1 file(s): FileNotFoundError (ENOENT)", row)
        self.assertIn(backup._stage_fix(), row)
        self.assertNotIn(copy, output.getvalue() + errors.getvalue())
        self.assertNotIn(os.path.basename(path), output.getvalue() + errors.getvalue())
        self.assertNotIn(os.path.join(partial, backupset.MANIFEST_NAME), host.files)

    def test_run_duration_includes_manifest_and_prune_on_the_stage_clock(self) -> None:
        """The run's final tick follows every stage's closing tick."""

        host = _host()
        ticks: list[float] = []

        def clock() -> float:
            tick = float(len(ticks))
            ticks.append(tick)
            return tick

        started_tick = clock()
        with contextlib.redirect_stdout(io.StringIO()):
            code = backup._backup_run_body(
                argparse.Namespace(full=True, label=None),
                io=host,
                rendered_dir=RENDERED,
                site_path=SITE_PATH,
                root=CHECKOUT,
                started=NOW,
                now_was_supplied=False,
                pre_restore=False,
                clock=clock,
                started_tick=started_tick,
            )
        self.assertEqual(code, 0)
        applied_input = next(
            call[1]
            for call in host.calls
            if call[0][0] == "docker"
            and "gideon_audit" in call[0]
            and call[1] is not None
            and '"phase": "applied"' in call[1]
        )
        assert applied_input is not None
        applied_line = next(
            line for line in applied_input.splitlines()
            if line.startswith("\\set v_detail '")
        )
        applied_detail = json.loads(
            applied_line.removeprefix("\\set v_detail '").removesuffix("'")
        )
        timed_stages = (
            "intent", "indexes", "files", "secrets", "postgres",
            "complete", "counts", "manifest", "prune",
        )
        self.assertEqual(applied_detail["stage_seconds"], dict.fromkeys(timed_stages, 1.0))
        self.assertEqual(len(ticks), 2 * len(timed_stages) + 2)
        self.assertEqual(applied_detail["duration_s"], ticks[-1] - started_tick)
        self.assertGreater(
            applied_detail["duration_s"], sum(applied_detail["stage_seconds"].values())
        )

    def test_file_arriving_after_first_pass_is_copied_and_inventoried(self) -> None:
        """The pass after the archive boundary includes a newly written upload."""

        host = _host()
        uploads = next(root for root in backupset.inventory_roots(CHECKOUT) if root.user_written)
        partial = backupset.partial_dir("20260902T120000Z")
        copy = os.path.join(backupset.files_dir(partial), uploads.name)
        text = "upload written after the first pass"
        name = "arrived.txt"
        live_file = os.path.join(uploads.source, name)
        copy_file = os.path.join(copy, name)
        first_pass = ("rsync", "-a", uploads.source + "/", copy + "/")
        second_pass = ("rsync", "-a", "--stats", uploads.source + "/", copy + "/")
        boundary_check = tuple(pgbackrest.exec_argv(RENDERED, "check"))
        find_argv = ("find", copy, "-printf", backupset.FIND_FORMAT)
        digest = hashlib.sha256(text.encode()).hexdigest()
        original_run = host.run

        def run(
            argv: Command,
            *,
            check: bool = False,
            input: str | None = None,
            cwd: PathLike | None = None,
            env: Mapping[str, str] | None = None,
            timeout: float | None = None,
            passthrough: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            command = tuple(argv)
            if command == first_pass:
                self.assertNotIn(live_file, host.files)
            response = original_run(
                argv, check=check, input=input, cwd=cwd, env=env,
                timeout=timeout, passthrough=passthrough,
            )
            if command == boundary_check:
                host.files[live_file] = text
            elif command == second_pass:
                self.assertIn(live_file, host.files)
                host.files[copy_file] = host.files[live_file]
                host.commands[find_argv] = [result(
                    find_argv,
                    stdout=(
                        "d\t4096\t1000\t1000\t755\t100.0\t\0"
                        "f\t5\t1000\t1000\t644\t101.0\tfile.txt\0"
                        f"f\t{len(text)}\t1000\t1000\t644\t102.0\t{name}\0"
                    ),
                )]
                return result(second_pass, stdout="Number of regular files transferred: 1\n")
            return response

        out = io.StringIO()
        with mock.patch.object(host, "run", side_effect=run), contextlib.redirect_stdout(out):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT, now=NOW
            )
        self.assertEqual(code, 0)
        self.assertIn("data-bulk-openwebui: 1 file(s)", out.getvalue())
        self.assertEqual(host.files[os.path.join(backupset.files_dir(backupset.set_dir("20260902T120000Z")), uploads.name, name)], text)
        manifest_path = os.path.join(backupset.set_dir("20260902T120000Z"), backupset.MANIFEST_NAME)
        manifest = backupset.parse_manifest(host.files[manifest_path])
        self.assertIsInstance(manifest, backupset.Manifest)
        assert isinstance(manifest, backupset.Manifest)
        arrived = next(item for item in manifest.inventory[uploads.name] if item.path == name)
        self.assertEqual((arrived.size, arrived.sha256), (len(text), digest))
        calls = [call[0] for call in host.calls]
        self.assertLess(calls.index(first_pass), calls.index(boundary_check))
        self.assertLess(calls.index(boundary_check), calls.index(second_pass))
        self.assertLess(calls.index(second_pass), calls.index(find_argv))

    def test_missing_or_malformed_gideon_account_refuses_before_intent(self) -> None:
        command = ("getent", "passwd", backupset.SERVICE_ACCOUNT)
        cases = (
            result(command, returncode=1),
            result(
                command,
                stdout=(
                    f"{backupset.SERVICE_ACCOUNT}:x:not-a-uid:983::/home/"
                    f"{backupset.SERVICE_ACCOUNT}:/bin/bash\n"
                ),
            ),
        )
        for response in cases:
            with self.subTest(response=response):
                host = _host()
                host.commands[command] = [response]
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(
                        argparse.Namespace(full=True, label=None),
                        host=host,
                        root=CHECKOUT,
                        now=NOW,
                    )
                self.assertEqual(code, 1)
                self.assertEqual(out.getvalue(), "")
                self.assertFalse(any(call[0][0] == "docker" and "gideon_audit" in call[0] for call in host.calls))
                self.assertIn(
                    f"the {backupset.SERVICE_ACCOUNT} service account is missing or malformed.",
                    err.getvalue(),
                )
                self.assertIn(
                    "Run sudo python3 -m gideon host provision, then retry.",
                    err.getvalue(),
                )

    def test_repository_carries_forward_only_unchanged_hashes(self) -> None:
        host = _host(previous=True)
        code = backup.run_backup_run(
            argparse.Namespace(full=True, label=None),
            host=host,
            root=CHECKOUT,
            now=NOW,
        )
        self.assertEqual(code, 0)
        manifest_path = os.path.join(backupset.set_dir("20260902T120000Z"), backupset.MANIFEST_NAME)
        parsed = backupset.parse_manifest(host.files[manifest_path])
        self.assertIsInstance(parsed, backupset.Manifest)
        assert isinstance(parsed, backupset.Manifest)
        repository = {item.path: item for item in parsed.inventory[CIPHER_REPOSITORY_ROOT]}
        self.assertEqual(repository["old.dat"].sha256, "e" * 64)
        self.assertEqual(repository["backup.info"].sha256, "d" * 64)
        self.assertEqual(repository["new.dat"].sha256, "d" * 64)
        self.assertNotIn(
            ("sha256sum", "--", os.path.join(REPOSITORY_PATH, "old.dat")),
            [call[0] for call in host.calls],
        )

    def test_refused_complete_leaves_partial_without_manifest(self) -> None:
        """A failed second pass refuses before the inventory, leaving the set partial and unnamed."""

        host = _host()
        uploads = next(root for root in backupset.inventory_roots(CHECKOUT) if root.user_written)
        uploads_copy = os.path.join(backupset.files_dir(backupset.partial_dir("20260902T120000Z")), uploads.name)
        uploads_argv = ("rsync", "-a", "--stats", uploads.source + "/", uploads_copy + "/")
        host.commands[uploads_argv] = [
            result(uploads_argv, stdout="Number of regular files transferred: 2\n")
        ]
        store = next(root for root in backupset.inventory_roots(CHECKOUT) if root.kind is backupset.RootKind.STORE)
        copy = backupset.store_copy_dir(backupset.STAGING, store.name)
        argv = (
            "rsync", "-rtp", "--stats", "--exclude=.*",
            "--ignore-existing",
            f"--files-from={backupset.partial_dir('20260902T120000Z')}/{store.name}.pass2.paths",
            store.source + "/", copy + "/",
        )
        host.commands[argv] = [result(argv, returncode=23, stderr="disk full")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = backup.run_backup_run(argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT, now=NOW)
        self.assertEqual(code, 1)
        self.assertEqual([line.split(":", 1)[0] for line in out.getvalue().splitlines()], [
            "intent", "indexes", "files", "secrets", "postgres", "complete",
        ])
        self.assertIn("complete: refuse", out.getvalue())
        self.assertIn("disk full", out.getvalue())
        self.assertIn("Fix: Run sudo python3 -m gideon apply, then retry.", out.getvalue())
        rsync_calls = [call[0] for call in host.calls if call[0][0] == "rsync"]
        self.assertLess(rsync_calls.index(uploads_argv), rsync_calls.index(argv))
        self.assertEqual(host.commands[uploads_argv], [])
        self.assertNotIn(os.path.join(backupset.partial_dir("20260902T120000Z"), backupset.MANIFEST_NAME), host.files)
        self.assertNotIn(os.path.join(backupset.set_dir("20260902T120000Z"), backupset.MANIFEST_NAME), host.files)
        self.assertFalse(any(call[0][0] == "mv" for call in host.calls))

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the snapshot copy")
    def test_archive_credential_stays_out_of_the_copy_and_inventory(self) -> None:
        name, credential = backupset.ARCHIVE_CREDENTIAL
        row = next(root for root in backupset.inventory_roots(CHECKOUT) if root.name == name)
        with tempfile.TemporaryDirectory() as temporary:
            live = Path(temporary) / "live"
            live.mkdir()
            (live / credential).write_bytes(b"fictitious archive configuration")
            nested = live / "nested" / credential
            nested.parent.mkdir()
            nested.write_bytes(b"fictitious file of the same name")
            site = live / "site.yaml"
            site.write_bytes(b"fictitious site")
            partial = Path(temporary) / "current.partial"
            host = RealHost()
            (root,) = backuproots.taking(host, (replace(row, source=str(live)),), str(partial), None)
            with mock.patch.object(host, "read_pieces", wraps=host.read_pieces) as reads:
                self.assertEqual(root.take(), backuproots.Taken(True, {}))
                self.assertEqual(root.complete(), backuproots.Completed(False, 0, ""))
                inventory = root.inventory()

            assert isinstance(inventory, backuproots.Inventoried), inventory
            copy = Path(backupset.files_dir(partial)) / name
            self.assertFalse((copy / credential).exists())
            self.assertEqual((copy / "nested" / credential).read_bytes(), nested.read_bytes())
            self.assertEqual(
                [item.path for item in inventory.entries],
                [backupset.ROOT_ENTRY, "nested", f"nested/{credential}", site.name],
            )
            for call in reads.call_args_list:
                self.assertNotEqual(Path(call.args[0]), copy / credential)

    def test_previous_set_with_archive_credential_keeps_the_other_hard_link(self) -> None:
        host = _host(previous=True)
        name, credential = backupset.ARCHIVE_CREDENTIAL
        old = previous_manifest()
        recorded = entry(credential, sha256="f" * 64)
        old = replace(old, inventory={**old.inventory, name: (*old.inventory[name], recorded)})
        host.files[os.path.join(backupset.set_dir(old.label), backupset.MANIFEST_NAME)] = old.to_json()
        host.stats[os.path.join(backupset.files_dir(backupset.set_dir(old.label)), name, credential)] = stat_result(8)
        root = next(row for row in backupset.inventory_roots(CHECKOUT) if row.name == name)
        host.files[os.path.join(root.source, credential)] = "fictitious archive configuration"

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = backup.run_backup_run(argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT, now=NOW)

        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("files: ok", output.getvalue())
        copies = [argv for argv, *_ in host.calls if argv[0] == "rsync" and argv[-2] == root.source + "/"]
        self.assertEqual(len(copies), 1)
        self.assertIn(f"--exclude=/{credential}", copies[0])
        label = backupset.nightly_label(NOW)
        path = os.path.join(backupset.set_dir(label), backupset.MANIFEST_NAME)
        current = backupset.parse_manifest(host.files[path])
        assert isinstance(current, backupset.Manifest)
        self.assertEqual(current.hard_links, old.hard_links)
        self.assertNotIn(credential, [item.path for item in current.inventory[name]])
        self.assertFalse(any(Path(read).name == credential for read, _ in host.piece_reads))

    def test_incremental_rule_and_link_dest(self) -> None:
        host = _host(previous=True)
        entries = [path.name for path in RESEED_ROOTS]
        host.reseed_entries.extend(entries)
        # The previous repository is useful to carry forward, while the one
        # unchanged snapshotted file proves --link-dest and the verdict.
        for path in (
            os.path.join(backupset.partial_dir("20260902T120000Z"), backupset.FILES_DIR, "etc-gideon", "unchanged"),
            os.path.join(backupset.set_dir(OLD_LABEL), backupset.FILES_DIR, "etc-gideon", "unchanged"),
        ):
            host.stats[path] = stat_result(7)
        # The default FakeHost reports all other commands successful; this
        # test focuses on the generated rsync and pgBackRest argv.
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(
            backup, "_backup_type", wraps=backup._backup_type
        ) as decide:
            code = backup.run_backup_run(
                argparse.Namespace(full=False, label=None),
                host=host,
                root=CHECKOUT,
                now=NOW,
            )
        self.assertEqual(code, 0)
        decide.assert_called_once()
        self.assertIn(f"indexes: ok — {derivedstores.INDEXES_INCREMENTAL_DETAIL}", out.getvalue())
        self.assertEqual(host.reseed_lock_reads, [])
        self.assertEqual(host.reseed_entries, entries)
        self.assertFalse(any("qdrant" in call[0] or "opensearch" in call[0] for call in host.calls))
        rsync = [call[0] for call in host.calls if call[0][0] == "rsync"]
        self.assertTrue(any("--link-dest=/data/backup-staging/sets/20260901T120000Z" in value for value in rsync[0]))
        self.assertTrue(any("--type=incr" in call[0] for call in host.calls if call[0][0] == "docker" and "pgbackrest" in call[0]))
        audit_inputs = [
            request for argv, request, _ in host.calls
            if "gideon_audit" in argv and request is not None
        ]
        applied_line = next(
            line for line in audit_inputs[-1].splitlines() if line.startswith("\\set v_detail '")
        )
        applied_detail = json.loads(applied_line.removeprefix("\\set v_detail '").removesuffix("'"))
        self.assertEqual(
            applied_detail["indexes"], {"skipped": derivedstores.INDEXES_INCREMENTAL_DETAIL}
        )

    def test_pre_restore_skips_store_snapshot_before_files(self) -> None:
        host = _host(pre_restore=True)
        entries = [path.name for path in RESEED_ROOTS]
        host.reseed_entries.extend(entries)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT,
                now=NOW, pre_restore=True,
            )
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(
            [line.split(":", 1)[0] for line in out.getvalue().splitlines()[:3]],
            ["intent", "indexes", "files"],
        )
        self.assertIn(f"indexes: ok — {derivedstores.INDEXES_PRE_RESTORE_DETAIL}", out.getvalue())
        self.assertEqual(host.reseed_lock_reads, [])
        self.assertEqual(host.reseed_entries, entries)
        self.assertFalse(any("qdrant" in argv or "opensearch" in argv for argv, _, _ in host.calls))
        label = backupset.pre_restore_label(NOW)
        manifest = backupset.parse_manifest(host.files[os.path.join(backupset.set_dir(label), backupset.MANIFEST_NAME)])
        assert isinstance(manifest, backupset.Manifest)
        self.assertEqual(manifest.kind, backupset.Kind.PRE_RESTORE)

    def test_full_backup_refuses_unfinished_reseed_before_any_snapshot(self) -> None:
        for path in RESEED_ROOTS:
            for full, label, suffix in (
                (False, None, ""),
                (True, None, " --full"),
                (False, "pre-example-release", " --label pre-example-release"),
            ):
                with self.subTest(path=path, full=full, label=label):
                    host = _host()
                    host.reseed_entries.append(path.name)
                    if not full and label is None:
                        info_argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
                        host.commands[info_argv] = [result(info_argv, stdout=info_json(2))]
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = backup.run_backup_run(
                            argparse.Namespace(full=full, label=label),
                            host=host, root=CHECKOUT, now=NOW,
                        )

                    self.assertEqual(code, 1, out.getvalue())
                    rows = out.getvalue().splitlines()
                    self.assertEqual(len(rows), 2, out.getvalue())
                    intent, indexes = rows
                    self.assertTrue(intent.startswith("intent: ok"), intent)
                    self.assertTrue(indexes.startswith("indexes: refuse"), indexes)
                    self.assertIn(str(path), indexes)
                    self.assertIn(
                        f"Run {report.command('index reseed --rollback')}, then run "
                        f"{report.command('backup run' + suffix)} again.",
                        indexes,
                    )
                    self.assertFalse(any("qdrant" in argv or "opensearch" in argv for argv, _, _ in host.calls))
                    self.assertFalse(any(argv[0] == "rsync" for argv, _, _ in host.calls))
                    self.assertEqual(host.reseed_lock_reads, [{backuplock.BACKUP_LOCK.path}])
                    self.assertEqual(host.reseed_entries, [path.name])
                    self.assertEqual(host.locks, {})

    def test_snapshot_refusal_stops_before_files_with_store_fix(self) -> None:
        host = _host()
        body = json.dumps({"status": {"error": "snapshot refused"}})
        reply = f"HTTP/1.0 403 Forbidden\r\ncontent-length: {len(body)}\r\n\r\n{body}"
        qdrant_exec = tuple(stack.exec_argv(RENDERED, "qdrant"))
        host.commands[qdrant_exec] = [result(qdrant_exec, stdout=reply)]
        out = io.StringIO()

        with contextlib.redirect_stdout(out):
            code = backup.run_backup_run(
                argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT, now=NOW
            )

        self.assertEqual(code, 1)
        self.assertEqual(
            [line.split(":", 1)[0] for line in out.getvalue().splitlines()],
            ["intent", "indexes"],
        )
        self.assertIn("snapshot refused", out.getvalue())
        self.assertIn(stack.logs_fix(RENDERED, "qdrant"), out.getvalue())
        self.assertFalse(any(argv[0] == "rsync" for argv, _, _ in host.calls))

    def test_labelled_postgres_backup_is_full_and_disables_expire_auto(self) -> None:
        host = _host()
        stage, backup_stage = backup._postgres_stage(
            host,
            RENDERED,
            backup_type="full",
            kind=backupset.Kind.LABELLED,
        )
        self.assertTrue(stage.ok)
        self.assertIsNotNone(backup_stage)
        backup_calls = [
            call[0]
            for call in host.calls
            if call[0][0] == "docker" and "pgbackrest" in call[0] and "backup" in call[0]
        ]
        self.assertEqual(
            backup_calls,
            [tuple(pgbackrest.backup_argv(RENDERED, "full", expire_auto=False))],
        )

    def test_postgres_commits_after_boundary_before_archive_check(self) -> None:
        psql = tuple(stages.psql_argv(RENDERED, "gideon", on_error_stop=True))
        self.assertEqual(psql[-4:], ("-v", "ON_ERROR_STOP=1", "-f", "-"))
        check = tuple(pgbackrest.exec_argv(RENDERED, "check"))
        for kind, backup_type, expire_auto in (
            (backupset.Kind.NIGHTLY, "incr", True),
            (backupset.Kind.LABELLED, "full", False),
        ):
            with self.subTest(kind=kind):
                host = _host()
                stage, backup_stage = backup._postgres_stage(
                    host,
                    RENDERED,
                    backup_type=backup_type,
                    kind=kind,
                )
                self.assertTrue(stage.ok, stage.detail)
                self.assertIsNotNone(backup_stage)
                backup_argv = tuple(
                    pgbackrest.backup_argv(
                        RENDERED,
                        backup_type,
                        expire_auto=expire_auto,
                    )
                )
                calls = [(argv, input_text) for argv, input_text, _timeout in host.calls]
                start = calls.index((backup_argv, None))
                self.assertEqual(
                    calls[start : start + 3],
                    [
                        (backup_argv, None),
                        (psql, "SELECT pg_current_xact_id();\n"),
                        (check, None),
                    ],
                )

    def test_postgres_refuses_failed_boundary_commit_before_check(self) -> None:
        host = _host()
        psql = tuple(stages.psql_argv(RENDERED, "gideon", on_error_stop=True))
        host.commands[psql] = [result(psql, returncode=3, stderr="SQL error")]
        stage, backup_stage = backup._postgres_stage(
            host,
            RENDERED,
            backup_type="full",
            kind=backupset.Kind.NIGHTLY,
        )
        self.assertFalse(stage.ok)
        self.assertEqual(stage.name, "postgres")
        self.assertEqual(stage.fix, backup._stage_fix())
        self.assertIn("SQL error", stage.detail)
        self.assertIsNone(backup_stage)
        self.assertNotIn(tuple(pgbackrest.exec_argv(RENDERED, "check")), [call[0] for call in host.calls])

    def test_psql_default_argv_is_unchanged(self) -> None:
        self.assertEqual(
            stages.psql_argv(RENDERED, "gideon"),
            stack.exec_argv(
                RENDERED,
                "postgres",
                "psql",
                "-U",
                "postgres",
                "-d",
                "gideon",
                "-tA",
                "-f",
                "-",
            ),
        )

    def test_backup_type_uses_seven_day_full_boundary(self) -> None:
        no_full = pgbackrest.InfoResult(infos=())
        three_days = pgbackrest.InfoResult(
            infos=(
                pgbackrest.BackupInfo(
                    "full-3d", "full", (NOW - timedelta(days=3)).timestamp()
                ),
            )
        )
        eight_days = pgbackrest.InfoResult(
            infos=(
                pgbackrest.BackupInfo(
                    "full-8d", "full", (NOW - timedelta(days=8)).timestamp()
                ),
            )
        )
        self.assertEqual(
            backup._backup_type(no_full.infos, full_requested=False, now=NOW), "full"
        )
        self.assertEqual(
            backup._backup_type(
                three_days.infos, full_requested=False, now=NOW
            ),
            "incr",
        )
        self.assertEqual(
            backup._backup_type(
                eight_days.infos, full_requested=False, now=NOW
            ),
            "full",
        )

    def test_hard_link_verdict_failure_stops_before_secrets(self) -> None:
        host = _host(previous=True)
        current_path = os.path.join(
            backupset.partial_dir("20260902T120000Z"),
            backupset.FILES_DIR,
            "etc-gideon",
            "unchanged",
        )
        host.stats[current_path] = stat_result(8)
        err = io.StringIO()
        with contextlib.redirect_stdout(err):
            code = backup.run_backup_run(
                argparse.Namespace(full=False, label=None),
                host=host,
                root=CHECKOUT,
                now=NOW,
            )
        self.assertEqual(code, 1)
        self.assertIn("no hard links to the previous set", err.getvalue())
        self.assertIn(
            "Fix: Confirm /data/backup-staging is one filesystem, then re-run backup run",
            err.getvalue(),
        )
        self.assertFalse(any(call[0][:2] == ("bash", "-c") for call in host.calls))

    def test_prune_removes_candidates_and_refuses_unsafe_paths(self) -> None:
        old = replace(
            previous_manifest(), finished=NOW - timedelta(days=8)
        )
        host = FakeHost(
            names=[OLD_LABEL],
            files={
                os.path.join(backupset.set_dir(OLD_LABEL), backupset.MANIFEST_NAME): old.to_json()
            },
        )
        stage, count = backup._prune_stage(
            host,
            now=NOW,
            local_days=7,
            final=backupset.set_dir("new"),
            roots=(),
        )
        self.assertTrue(stage.ok)
        self.assertEqual(count, 1)
        self.assertIn(
            ("rm", "-rf", backupset.set_dir(OLD_LABEL)),
            [call[0] for call in host.calls],
        )

        with mock.patch.object(
            backup.backupset,
            "prune_candidates",
            return_value=("/tmp/not-a-set",),
        ):
            unsafe, unsafe_count = backup._prune_stage(
                host,
                now=NOW,
                local_days=7,
                final=backupset.set_dir("new"),
                roots=(),
            )
        self.assertFalse(unsafe.ok)
        self.assertEqual(unsafe_count, 0)
        self.assertIn("outside /data/backup-staging/sets", unsafe.detail)

    def test_prune_reloads_sets_then_calls_every_root_and_collects_clauses(self) -> None:
        old = replace(previous_manifest(), finished=NOW - timedelta(days=8))
        current = replace(previous_manifest(), label="20260902T120000Z", finished=NOW)
        host = FakeHost(
            names=[old.label, current.label, "unfinished"],
            files={os.path.join(backupset.set_dir(value.label), backupset.MANIFEST_NAME): value.to_json()
                   for value in (old, current)},
        )
        roots = tuple(mock.Mock(spec=backuproots.TakingRoot) for _ in range(3))
        roots[0].prune.return_value = backuproots.Pruned(0, "")
        roots[1].prune.return_value = backuproots.Pruned(2, "example-store: removed 2 object(s) from the store copy")
        roots[2].prune.return_value = backuproots.Pruned(1, "another root clause")
        calls = mock.Mock()
        for index, root in enumerate(roots):
            calls.attach_mock(root.prune, f"root{index}")
        with mock.patch.object(backupset, "list_sets", wraps=backupset.list_sets) as listed:
            stage, count = backup._prune_stage(host, now=NOW, local_days=7, final=backupset.set_dir(current.label), roots=roots)
        remaining = (
            backupset.SetRef(current.label, backupset.set_dir(current.label), current.finished, True, current),
            backupset.SetRef("unfinished", backupset.set_dir("unfinished"), None, False),
        )
        self.assertEqual(listed.call_args_list, [mock.call(host, backupset.STAGING), mock.call(host, backupset.STAGING)])
        self.assertEqual(calls.mock_calls, [mock.call.root0(remaining), mock.call.root1(remaining), mock.call.root2(remaining)])
        self.assertEqual(host.calls, [(("rm", "-rf", backupset.set_dir(old.label)), None, None)])
        self.assertEqual((stage, count), (StageResult(
            "prune", True, "pruned 1 old set(s); example-store: removed 2 object(s) from the store copy, another root clause", "",
        ), 1))

    def test_prune_root_problem_stops_the_stage_and_preserves_or_supplies_its_fix(self) -> None:
        for fix in ("", "example repair"):
            with self.subTest(fix=fix):
                host = FakeHost()
                refused = mock.Mock(spec=backuproots.TakingRoot)
                refused.prune.return_value = backupset.Problem("example prune refusal", fix)
                uncalled = mock.Mock(spec=backuproots.TakingRoot)
                stage, count = backup._prune_stage(host, now=NOW, local_days=7, final=backupset.set_dir("new"), roots=(refused, uncalled))
                self.assertEqual((stage, count), (StageResult("prune", False, "example prune refusal", fix or backup._PRUNE_FIX), 0))
                refused.prune.assert_called_once_with(())
                uncalled.prune.assert_not_called()
                self.assertEqual(host.calls, [])

    def test_prune_cannot_relist_sets_refuses_before_any_root(self) -> None:
        host = FakeHost()
        root = mock.Mock(spec=backuproots.TakingRoot)
        with mock.patch.object(backupset, "list_sets", side_effect=((), OSError("denied"))) as listed:
            stage, count = backup._prune_stage(host, now=NOW, local_days=7, final=backupset.set_dir("new"), roots=(root,))
        self.assertEqual((stage, count), (StageResult("prune", False, "cannot list backup sets: denied", backup._PRUNE_FIX), 0))
        self.assertEqual(listed.call_args_list, [mock.call(host, backupset.STAGING), mock.call(host, backupset.STAGING)])
        root.prune.assert_not_called()
        self.assertEqual(host.calls, [])

    def test_failed_tar_stops_before_pgbackrest(self) -> None:
        host = _host()
        bash_command = ("bash", "-c")
        # Identify the generated command after the run starts by making every
        # bash invocation fail in the fake.
        host.commands[bash_command] = [result(bash_command, returncode=1)]
        code = backup.run_backup_run(argparse.Namespace(full=True, label=None), host=host, root=CHECKOUT, now=NOW)
        self.assertEqual(code, 1)
        self.assertNotIn(backuplock.BACKUP_LOCK.path, host.locks)
        self.assertFalse(any(call[0][0] == "docker" and "pgbackrest" in call[0] and "backup" in call[0] for call in host.calls))

    def test_missing_or_replaced_repository_passphrase_refuses_before_tar_or_set_completion(self) -> None:
        path = str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME))
        running_info = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        proof = tuple(pgbackrest.passphrase_proof_argv(RENDERED, GIDEON_IDS.gid))
        for missing in (True, False):
            with self.subTest(missing=missing):
                host = _host()
                if missing:
                    del host.files[path]
                else:
                    host.files[path] = "fictitious-replaced-passphrase\n"
                    host.commands[proof] = [result(proof, stdout=info_json(99))]
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = backup.run_backup_run(argparse.Namespace(full=True, label=None), host=host, now=NOW, root=CHECKOUT)
                self.assertEqual(code, 1, out.getvalue() + err.getvalue())
                self.assertIn("secrets: refuse", out.getvalue())
                self.assertIn(path, out.getvalue())
                self.assertIn("docs/runbooks/backup-restore.md §4", out.getvalue())
                calls = [call[0] for call in host.calls]
                self.assertIn(running_info, calls)
                self.assertEqual(proof in calls, not missing)
                self.assertFalse(any(argv[:2] == ("bash", "-c") and "tar -C" in argv[2] for argv in calls))
                self.assertNotIn("postgres:", out.getvalue())
                self.assertNotIn("manifest:", out.getvalue())
                self.assertNotIn("fictitious-replaced-passphrase", out.getvalue() + err.getvalue() + str(calls))
                final = backupset.set_dir(backupset.nightly_label(NOW))
                self.assertFalse(host.exists(os.path.join(final, backupset.MANIFEST_NAME)))
                self.assertFalse(host.exists(os.path.join(backupset.partial_dir(backupset.nightly_label(NOW)), backupset.TARBALL_NAME)))
