"""pgBackRest argv, repository, and JSON-info contracts."""

import json
import os
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from gideon.host import pgbackrest, report, secrets, stack
from gideon.host.render.pgbackrest import (
    REPOSITORY_CIPHER,
    REPOSITORY_PASSPHRASE_ENV,
    REPOSITORY_PASSPHRASE_NAME,
    REPOSITORY_PATH,
)
from gideon.host.sysio import Command, PathLike

RENDERED = "/etc/gideon/rendered"
DRILL = "/data/drill"
COMPOSE = (
    "docker",
    "compose",
    "--project-directory",
    RENDERED,
    "-f",
    f"{RENDERED}/compose.yaml",
)


def repository_info(code: int = 0, cipher: str = REPOSITORY_CIPHER) -> dict[str, object]:
    """One fictitious pgBackRest repository reading, in the upstream JSON shape."""

    return {"cipher": cipher, "status": {"code": code}}


def info_json(code: int = 0, cipher: str = REPOSITORY_CIPHER) -> str:
    return json.dumps([{"name": pgbackrest.STANZA, "repo": [repository_info(code, cipher)]}])


class FakeHost:
    """A dict-backed Host that records commands and seam mutations."""

    def __init__(
        self,
        responses: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]],
    ) -> None:
        self.responses = dict(responses)
        self.calls: list[tuple[tuple[str, ...], float | None]] = []
        self.files: dict[str, str] = {}
        self.file_modes: dict[str, int] = {}
        self.reads: list[str] = []
        self.mkdir_calls: list[tuple[str, int, bool, bool]] = []
        self.chmod_calls: list[tuple[str, int]] = []
        self.chown_calls: list[tuple[str, int, int]] = []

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
        del check, input, cwd, env
        command = tuple(argv)
        self.calls.append((command, timeout))
        return self.responses.get(command, subprocess.CompletedProcess(list(command), 127, "", "missing fake response"))

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        self.reads.append(key)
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
        del path
        return []

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def stat(self, path: PathLike) -> os.stat_result:
        del path
        raise FileNotFoundError

    def lstat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return os.stat_result((self.file_modes.get(key, stat.S_IFREG | 0o440), 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def chmod(self, path: PathLike, mode: int) -> None:
        self.chmod_calls.append((os.fspath(path), mode))

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        self.chown_calls.append((os.fspath(path), uid, gid))

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        self.mkdir_calls.append((os.fspath(path), mode, parents, exist_ok))

    def geteuid(self) -> int:
        return 0


def done(argv: tuple[str, ...], stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), 0, stdout, "")


def failed(argv: tuple[str, ...], stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(argv), 1, "", stderr)


class Argv(unittest.TestCase):
    def test_archive_history_copies_missing_files_without_rewriting_kept_history(self) -> None:
        argv = pgbackrest.archive_history_argv(RENDERED)
        self.assertEqual(argv[:-1], list(COMPOSE) + ["exec", "-T", "-u", "postgres", "postgres", "sh", "-c"])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wal = root / "pg_wal"
            wal.mkdir()
            repository = root / "repository"
            repository.mkdir()
            calls = root / "calls"
            calls.touch()
            stub = root / "pgbackrest"
            stub.write_text(
                '#!/bin/sh\n'
                'case "$2" in\n'
                'archive-get) [ -f "$REPOSITORY/$3" ] || exit 1; cp "$REPOSITORY/$3" "$4" ;;\n'
                'archive-push) printf "%s\\n" "${3##*/}" >> "$CALLS"; '
                '[ "${3##*/}" != "$FAIL_PUSH" ] || exit 23; cp "$3" "$REPOSITORY/${3##*/}" ;;\n'
                '*) exit 127 ;;\n'
                'esac\n',
                encoding="utf-8",
            )
            stub.chmod(0o700)
            env = {**os.environ, "PGDATA": str(root), "REPOSITORY": str(repository), "CALLS": str(calls),
                   "FAIL_PUSH": "", "PATH": str(root) + os.pathsep + os.environ["PATH"]}

            def run_script() -> subprocess.CompletedProcess[str]:
                return subprocess.run(argv[-3:], env=env, capture_output=True, text=True, check=False, timeout=10)

            result = run_script()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text(), "")
            for name in ("00000002.history", "00000003.history"):
                (wal / name).write_text(f"fictitious history for {name}\n", encoding="utf-8")
            # The existing file's bytes (and its ciphered repository hash in
            # production) must survive a repeated apply.
            kept = repository / "00000002.history"
            kept.write_bytes((wal / kept.name).read_bytes())
            result = run_script()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), ["00000003.history"])
            self.assertEqual(kept.read_bytes(), (wal / kept.name).read_bytes())
            self.assertEqual((repository / "00000003.history").read_bytes(), (wal / "00000003.history").read_bytes())
            result = run_script()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), ["00000003.history"])
            for name in ("00000004.history", "00000005.history"):
                (wal / name).write_text(f"fictitious history for {name}\n", encoding="utf-8")
            env["FAIL_PUSH"] = "00000004.history"
            result = run_script()
            self.assertEqual(result.returncode, 23, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), ["00000003.history", "00000004.history"])
            kept.write_text("fictitious different history\n", encoding="utf-8")
            result = run_script()
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertEqual(calls.read_text().splitlines(), ["00000003.history", "00000004.history"])

    def test_exec_runs_as_the_container_postgres_user(self) -> None:
        self.assertEqual(
            tuple(pgbackrest.exec_argv(RENDERED, "backup", "--type=full")),
            COMPOSE
            + (
                "exec",
                "-T",
                "-u",
                "postgres",
                "postgres",
                "pgbackrest",
                "--stanza=gideon",
                "backup",
                "--type=full",
            ),
        )

    def test_run_and_verify_mount_a_side_repository_only_when_given(self) -> None:
        self.assertEqual(
            tuple(pgbackrest.run_argv(DRILL, "restore")),
            (
                "docker",
                "compose",
                "--project-directory",
                DRILL,
                "-f",
                f"{DRILL}/compose.yaml",
                "run",
                "--rm",
                "--no-deps",
                "-u",
                "postgres",
                "postgres",
                "pgbackrest",
                "--stanza=gideon",
                "restore",
            ),
        )
        self.assertEqual(
            tuple(pgbackrest.verify_argv(DRILL, "/data/fetch")),
            (
                "docker",
                "compose",
                "--project-directory",
                DRILL,
                "-f",
                f"{DRILL}/compose.yaml",
                "run",
                "--rm",
                "--no-deps",
                "-u",
                "postgres",
                "-v",
                f"/data/fetch:{pgbackrest.SIDE_REPOSITORY_PATH}",
                "postgres",
                "pgbackrest",
                "--stanza=gideon",
                f"--repo1-path={pgbackrest.SIDE_REPOSITORY_PATH}",
                "verify",
                "--output=text",
                "--verbose",
            ),
        )

    def test_backup_builder_selects_type_and_expiry(self) -> None:
        self.assertEqual(
            tuple(pgbackrest.backup_argv(RENDERED, "incr", expire_auto=False)),
            COMPOSE
            + (
                "exec",
                "-T",
                "-u",
                "postgres",
                "postgres",
                "pgbackrest",
                "--stanza=gideon",
                "backup",
                "--type=incr",
                "--no-expire-auto",
            ),
        )
        with self.assertRaises(ValueError):
            pgbackrest.backup_argv(RENDERED, "differential")


class Operations(unittest.TestCase):
    def test_info_reads_stop_lsn_and_the_archive_with_the_highest_database_id(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        backup = {
            "label": "fictitious-backup", "type": "full", "timestamp": {"stop": 100},
            "archive": {"start": "000000020000000000000005"},
            "lsn": {"stop": "0/7000000"},
        }
        for maximum in ("00000002000000000000000A", None):
            with self.subTest(maximum=maximum):
                newest = {"database": {"id": 9}, "id": "1000-9", "max": maximum}
                older = {"database": {"id": 2}, "id": "1000-2", "max": "000000010000000000000001"}
                document = [{"repo": [repository_info()], "backup": [backup], "archive": [newest, older]}]
                host = FakeHost({argv: done(argv, json.dumps(document))})
                result = pgbackrest.info(host, RENDERED)
                self.assertTrue(result.ok, result.problem)
                self.assertEqual(result.archive_id, newest["id"])
                self.assertEqual(result.archive_max, maximum)
                self.assertEqual(result.infos, (
                    pgbackrest.BackupInfo("fictitious-backup", "full", 100, 2, "0/7000000"),
                ))

    def test_info_refuses_an_archive_without_a_database_id(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        for database in (None, {}, {"id": True}):
            with self.subTest(database=database):
                document = [{"repo": [repository_info()], "archive": [{"database": database, "id": "1000-1", "max": None}]}]
                result = pgbackrest.info(FakeHost({argv: done(argv, json.dumps(document))}), RENDERED)
                self.assertFalse(result.ok)
                self.assertIn("archive database id is missing", result.problem or "")
                self.assertEqual(result.fix, stack.logs_fix(RENDERED, "postgres"))

    def test_info_parses_full_and_incremental_and_finds_newest_full(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        document = (
            '[{"name":"gideon","repo":[' + json.dumps(repository_info()) + '],"backup":['
            '{"label":"20260901-010000F","type":"full","timestamp":{"stop":100},'
            '"archive":{"start":"000000020000000000000005","stop":"000000020000000000000007"}},'
            '{"label":"20260901-020000I","type":"incr","timestamp":{"stop":110}},'
            '{"label":"20260801-010000F","type":"full","timestamp":{"stop":90}}'
            ']}]'
        )
        host = FakeHost({argv: done(argv, document)})
        result = pgbackrest.info(host, RENDERED)
        self.assertTrue(result.ok)
        self.assertEqual(
            result.infos,
            (
                # The timeline is the archive start segment's first eight hex digits.
                pgbackrest.BackupInfo("20260901-010000F", "full", 100.0, timeline=2),
                pgbackrest.BackupInfo("20260901-020000I", "incr", 110.0),
                pgbackrest.BackupInfo("20260801-010000F", "full", 90.0),
            ),
        )
        self.assertEqual(
            pgbackrest.newest_full(result.infos),
            pgbackrest.BackupInfo("20260901-010000F", "full", 100.0, timeline=2),
        )

    def test_info_over_a_stopped_stack_uses_the_one_off_container(self) -> None:
        argv = tuple(pgbackrest.run_argv(RENDERED, "info", "--output=json"))
        document = '[{"name":"gideon","repo":[' + json.dumps(repository_info()) + '],"backup":[{"label":"20260901-010000F","type":"full","timestamp":{"stop":100},"archive":{"start":"000000030000000000000002"}}]}]'
        host = FakeHost({argv: done(argv, document)})
        result = pgbackrest.info(host, RENDERED, running=False)
        self.assertTrue(result.ok, result.problem)
        self.assertEqual(result.infos[0].timeline, 3)
        self.assertIn("run", argv)
        self.assertNotIn("exec", argv)

    def test_malformed_info_is_a_logs_bearing_problem(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        host = FakeHost({argv: done(argv, "not-json")})
        result = pgbackrest.info(host, RENDERED)
        self.assertFalse(result.ok)
        self.assertIn("malformed JSON", result.problem or "")
        self.assertEqual(result.fix, stack.logs_fix(RENDERED, "postgres"))

    def test_check_uses_a_bound_and_reports_the_logs_fix(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "check"))
        info_argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        host = FakeHost({argv: failed(argv, "archive check failed"), info_argv: done(info_argv, info_json())})
        result = pgbackrest.check(host, RENDERED)
        self.assertFalse(result.ok)
        self.assertIn("archive check failed", result.problem or "")
        self.assertEqual(host.calls[0][1], 3600.0)
        self.assertIn("logs postgres", result.fix)

    def test_verify_returns_none_on_success_and_a_problem_on_failure(self) -> None:
        argv = tuple(pgbackrest.verify_argv(RENDERED))
        host = FakeHost({argv: done(argv, "status: ok\n")})
        self.assertIsNone(pgbackrest.verify(host, argv))
        for returncode, status, expected in (
            (0, "error", "status: error"),
            (0, "", "no unambiguous status: ok"),
            (1, "ok", "exit status 1"),
        ):
            with self.subTest(returncode=returncode, status=status):
                stdout = (
                    (f"status: {status}\n" if status else "")
                    + "    checksum invalid: 1, missing: 2\n"
                    + "unreadable file: fictitious/private-file\n"
                )
                host = FakeHost({argv: subprocess.CompletedProcess(argv, returncode, stdout, "fictitious/private-file")})
                problem = pgbackrest.verify(host, argv)
                assert problem is not None
                self.assertIn(expected, problem)
                self.assertIn("checksum invalid: 1", problem)
                self.assertIn("missing: 2", problem)
                self.assertNotIn("private-file", problem)

    def test_stanza_mismatch_has_the_restore_fix_and_other_failures_have_logs(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "stanza-create"))
        info_argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        mismatch = FakeHost({
            argv: failed(argv, "info files do not match the database"),
            info_argv: done(info_argv, info_json()),
        })
        result = pgbackrest.ensure_stanza(mismatch, RENDERED)
        self.assertFalse(result.ok)
        self.assertIn("sudo python3 -m gideon restore --from staging", result.fix)
        self.assertIn(f"move {REPOSITORY_PATH} aside", result.fix)

        other = FakeHost({argv: failed(argv, "permission denied"), info_argv: done(info_argv, info_json())})
        result = pgbackrest.ensure_stanza(other, RENDERED)
        self.assertFalse(result.ok)
        self.assertIn("logs postgres", result.fix)

    def test_existing_stanza_is_accepted(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "stanza-create"))
        for message in ("stanza already exists", "stanza already present"):
            with self.subTest(message=message):
                host = FakeHost({argv: failed(argv, message)})
                result = pgbackrest.ensure_stanza(host, RENDERED)
                self.assertTrue(result.ok)
                self.assertEqual([call[0] for call in host.calls], [argv])

    def test_repository_status_and_cipher(self) -> None:
        argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        for code in (0, 2, 99, 3, 42):
            with self.subTest(code=code):
                reading = pgbackrest.info(FakeHost({argv: done(argv, info_json(code))}), RENDERED)
                self.assertEqual(reading.ok, code in (0, 2))
                self.assertEqual(reading.has_backup, code == 0)
                if reading.ok:
                    self.assertEqual(reading.cipher, REPOSITORY_CIPHER)
                    self.assertIsNone(pgbackrest.require_cipher(reading))
                else:
                    self.assertIn(str(code), reading.problem or "")
                    self.assertEqual(pgbackrest.require_cipher(reading), report.Problem(reading.problem or "", reading.fix))
                    if code == 99:
                        self.assertIn(str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)), reading.fix)
                        self.assertIn("docs/runbooks/backup-restore.md §4", reading.fix)
                    else:
                        self.assertEqual(reading.fix, stack.logs_fix(RENDERED, "postgres"))
        for repos, cipher in (([repository_info(cipher="none")], "none"), ([repository_info(), repository_info(cipher="none")], "mixed")):
            with self.subTest(cipher=cipher):
                reading = pgbackrest.info(FakeHost({argv: done(argv, json.dumps([{"repo": repos}]))}), RENDERED)
                self.assertTrue(reading.ok)
                self.assertEqual(reading.cipher, cipher)
                problem = pgbackrest.require_cipher(reading)
                assert problem is not None
                self.assertIn(cipher, problem.problem)
                self.assertIn(REPOSITORY_CIPHER, problem.problem)
                self.assertEqual(problem.fix, report.apply_fix())

    def test_failed_convergence_with_unreadable_repository_names_passphrase_fix(self) -> None:
        info_argv = tuple(pgbackrest.exec_argv(RENDERED, "info", "--output=json"))
        for action, operation in (("stanza-create", pgbackrest.ensure_stanza), ("check", pgbackrest.check)):
            with self.subTest(action=action):
                argv = tuple(pgbackrest.exec_argv(RENDERED, action))
                host = FakeHost({argv: failed(argv, "fictitious error"), info_argv: done(info_argv, info_json(99))})
                reading = operation(host, RENDERED)
                self.assertFalse(reading.ok)
                self.assertIn(str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)), reading.fix)
                self.assertIn("docs/runbooks/backup-restore.md §4", reading.fix)
                self.assertEqual([call[0] for call in host.calls], [argv, info_argv])

    def test_output_that_is_not_text_reads_as_an_unreadable_repository(self) -> None:
        raw = b"Salted__\xff\xfe"

        class UndecodableHost(FakeHost):
            def run(self, argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
                self.calls.append((tuple(argv), kwargs.get("timeout")))
                raise UnicodeDecodeError("utf-8", raw, 8, 9, "invalid start byte")

        host = UndecodableHost({})
        found = pgbackrest.info(host, RENDERED)
        self.assertTrue(found.unreadable)
        self.assertIn("not text", found.problem or "")
        self.assertIn(str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)), found.fix)
        self.assertNotIn("Salted__", (found.problem or "") + found.fix)

        reading = pgbackrest.check(host, RENDERED)
        self.assertFalse(reading.ok)
        self.assertIn(str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)), reading.fix)
        self.assertNotIn("Salted__", (reading.problem or "") + reading.fix)

        problem = pgbackrest.verify(host, pgbackrest.verify_argv(RENDERED))
        self.assertEqual(problem, "pgBackRest verify printed output that is not text.")

    def test_passphrase_proof_refuses_nonregular_files_before_any_command(self) -> None:
        path = str(secrets.secret_path(REPOSITORY_PASSPHRASE_NAME))
        for mode in (stat.S_IFLNK, stat.S_IFDIR, stat.S_IFIFO):
            with self.subTest(mode=mode):
                host = FakeHost({})
                host.files[path] = "fictitious-passphrase"
                host.file_modes[path] = mode | 0o440
                problem = pgbackrest.prove_passphrase(host, RENDERED)
                assert problem is not None
                self.assertIn(f"not a regular file: {path}", problem.problem)
                self.assertIn("docs/runbooks/backup-restore.md §4", problem.fix)
                self.assertIn(path, problem.fix)
                self.assertEqual(host.calls, [])
                self.assertEqual(host.reads, [])

    def test_passphrase_proof_uses_only_the_file_path_and_readable_ciphered_info(self) -> None:
        path = secrets.secret_path(REPOSITORY_PASSPHRASE_NAME)
        gid = 4242
        group = ("getent", "group", secrets.SERVICE_GROUP)
        argv = tuple(pgbackrest.passphrase_proof_argv(RENDERED, gid))
        mount = f"/run/secrets/{REPOSITORY_PASSPHRASE_NAME}"
        self.assertEqual(
            argv[:-1],
            COMPOSE + (
                "run", "--rm", "--no-deps", "-u", f"postgres:{gid}",
                "-v", f"{path}:{mount}:ro", "--entrypoint", "sh", "postgres", "-c",
            ),
        )
        self.assertIn(f'{REPOSITORY_PASSPHRASE_ENV}="$(cat {mount})"', argv[-1])
        self.assertIn(f"exec pgbackrest --stanza={pgbackrest.STANZA} --output=json info", argv[-1])
        passphrase = "fictitious-proof-passphrase"
        self.assertNotIn(passphrase, " ".join(argv))
        for exists, group_ok, code, cipher, returncode, passes in (
            (False, True, 0, REPOSITORY_CIPHER, 0, False),
            (True, False, 0, REPOSITORY_CIPHER, 0, False),
            (True, True, 0, REPOSITORY_CIPHER, 1, False),
            (True, True, 99, REPOSITORY_CIPHER, 0, False),
            (True, True, 0, "none", 0, False),
            (True, True, 0, REPOSITORY_CIPHER, 0, True),
            (True, True, 2, REPOSITORY_CIPHER, 0, True),
        ):
            with self.subTest(exists=exists, group_ok=group_ok, code=code, cipher=cipher, returncode=returncode):
                group_reply = (
                    done(group, f"{secrets.SERVICE_GROUP}:x:{gid}:\n")
                    if group_ok else failed(group, "missing")
                )
                host = FakeHost({
                    group: group_reply,
                    argv: subprocess.CompletedProcess(argv, returncode, info_json(code, cipher), passphrase),
                })
                if exists:
                    host.files[str(path)] = passphrase + "\n"
                problem = pgbackrest.prove_passphrase(host, RENDERED)
                self.assertEqual(problem is None, passes)
                expected_calls: list[tuple[str, ...]] = [group] if exists else []
                if exists and group_ok:
                    expected_calls.append(argv)
                self.assertEqual([call[0] for call in host.calls], expected_calls)
                self.assertEqual(host.reads, [])
                if problem is not None:
                    self.assertNotIn(passphrase, problem.problem + problem.fix)
                    if exists and not group_ok:
                        self.assertIn(secrets.SERVICE_GROUP_PROBLEM, problem.problem)
                        self.assertIn("host provision --only service-user", problem.fix)
                    else:
                        self.assertIn(str(path), problem.fix)
                        self.assertIn("docs/runbooks/backup-restore.md §4", problem.fix)

    def test_repository_uses_resolved_container_ids_and_the_seam(self) -> None:
        uid = tuple(stack.exec_argv(RENDERED, "postgres", "id", "-u", "postgres"))
        gid = tuple(stack.exec_argv(RENDERED, "postgres", "id", "-g", "postgres"))
        host = FakeHost({uid: done(uid, "4321\n"), gid: done(gid, "5432\n")})
        result = pgbackrest.ensure_repository(host, RENDERED)
        self.assertTrue(result.ok)
        self.assertEqual(
            host.calls,
            [(uid, 60.0), (gid, 60.0)],
        )
        self.assertEqual(
            host.mkdir_calls,
            [(pgbackrest.REPOSITORY_PATH, 0o750, True, True)],
        )
        self.assertEqual(host.chmod_calls, [(pgbackrest.REPOSITORY_PATH, 0o750)])
        self.assertEqual(host.chown_calls, [(pgbackrest.REPOSITORY_PATH, 4321, 5432)])


class History(unittest.TestCase):
    """The repository history supplies timeline ancestry while Postgres is down."""

    def _argv(self, *args: str) -> tuple[str, ...]:
        return COMPOSE + (
            "run", "--rm", "--no-deps", "-u", "postgres", "postgres", "pgbackrest",
            f"--stanza={pgbackrest.STANZA}", *args,
        )

    def test_latest_history_is_read_by_numeric_timeline_and_parsed(self) -> None:
        path = f"archive/{pgbackrest.STANZA}/1000-1"
        listing = self._argv("repo-ls", path, "--output=json")
        get = self._argv("repo-get", f"{path}/0000000A.history")
        files = {
            "00000002.history": {"type": "file"},
            "0000000A.history": {"type": "file"},
            "0000000900000000": {"type": "path"},
            "000000FF.history.partial": {"type": "file"},
        }
        host = FakeHost({
            listing: done(listing, json.dumps(files)),
            get: done(get, "# fictitious ancestry\n\n1\t0/4000000\tfirst fork\n9 1/8000000 later fork\n"),
        })
        result = pgbackrest.history(host, RENDERED, "1000-1")
        self.assertTrue(result.ok, result.problem)
        self.assertEqual(result.latest, 10)
        self.assertEqual(result.chain, ((1, 0x4000000), (9, 0x108000000)))
        self.assertEqual([argv for argv, _ in host.calls], [listing, get])

    def test_timeline_one_has_no_history_file_to_fetch(self) -> None:
        listing = self._argv("repo-ls", f"archive/{pgbackrest.STANZA}/1000-1", "--output=json")
        host = FakeHost({listing: done(listing, '{"0000000100000000":{"type":"path"}}')})
        result = pgbackrest.history(host, RENDERED, "1000-1")
        self.assertTrue(result.ok, result.problem)
        self.assertEqual((result.latest, result.chain), (1, ()))
        self.assertEqual([argv for argv, _ in host.calls], [listing])

    def test_malformed_history_and_failed_commands_return_the_logs_fix(self) -> None:
        path = f"archive/{pgbackrest.STANZA}/1000-1"
        listing = self._argv("repo-ls", path, "--output=json")
        get = self._argv("repo-get", f"{path}/00000002.history")
        for label, responses, expected in (
            ("listing", {listing: failed(listing, "fictitious listing failure")}, "fictitious listing failure"),
            ("get", {listing: done(listing, '{"00000002.history":{}}'), get: failed(get, "fictitious get failure")}, "fictitious get failure"),
            ("line", {listing: done(listing, '{"00000002.history":{}}'), get: done(get, "1 not-an-lsn fictitious fork\n")}, "malformed content"),
        ):
            with self.subTest(label=label):
                result = pgbackrest.history(FakeHost(responses), RENDERED, "1000-1")
                self.assertFalse(result.ok)
                self.assertIn(expected, result.problem or "")
                self.assertEqual(result.fix, stack.logs_fix(RENDERED, "postgres"))


class WalPositions(unittest.TestCase):
    """WAL positions and timeline forks are compared without a running host."""

    def test_lsn_values(self) -> None:
        for text, expected in (("0/0", 0), ("0/FF", 255), ("A/10", 10 * 2**32 + 16)):
            with self.subTest(text=text):
                self.assertEqual(pgbackrest.lsn_value(text), expected)

    def test_segments_per_log(self) -> None:
        for size, expected in ((16 * 1024**2, 256), (64 * 1024**2, 64), (1024**3, 4)):
            with self.subTest(size=size):
                self.assertEqual(pgbackrest.segments_per_log(size), expected)

    def test_segment_ordinals_and_the_log_rollover(self) -> None:
        for name, per_log, expected in (
            ("0000000200000000000000FF", 256, 255),
            ("000000030000000100000000", 256, 256),
            ("000000020000000200000003", 64, 131),
        ):
            with self.subTest(name=name, per_log=per_log):
                self.assertEqual(pgbackrest.segment_ordinal(name, per_log), expected)
        self.assertEqual(
            pgbackrest.segment_ordinal("000000030000000100000000", 256)
            - pgbackrest.segment_ordinal("0000000200000000000000FF", 256),
            1,
        )
        for name in ("00000001", "00000002000000000000000Z"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                pgbackrest.segment_ordinal(name, 256)

    def test_backups_reach_the_latest_timeline_only_before_its_fork(self) -> None:
        chain = ((1, 0x4000000), (2, 0x8000000))
        for timeline, stop, expected in (
            (3, "0/9000000", True),
            (2, "0/7000000", True),
            (2, "0/8000000", True),
            (2, "0/8000001", False),
            (4, "0/1000000", False),
            (3, None, False),
            (2, None, False),
        ):
            with self.subTest(timeline=timeline, stop=stop):
                backup = pgbackrest.BackupInfo("fictitious-backup", "full", 100, timeline, stop)
                self.assertEqual(pgbackrest.reaches_latest(backup, 3, chain), expected)
