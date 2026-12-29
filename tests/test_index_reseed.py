"""Lexical store reseed and rollback over recorded host operations."""

import ast
import contextlib
import io
import json
import os
import stat
import subprocess
import unittest
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from derivedstores_fake import (
    OPENSEARCH_AUTHINFO_PATH,
    matters_generation,
    opensearch_authinfo_result,
    opensearch_snapshot_entry,
    turn_search_reply,
)
from forms_harness import assert_logs_fix, command_form
from test_announcements import site_with_kept_turns, window_query_argv
from test_derivedstores import OS_PASSWORD, TURN_PASSWORD, os_reply
from test_host_import_boundary import REPO_ROOT, absolute_targets, iter_imports
from test_index_record import row_for
from test_owui import ADMIN_KEY, Frontend, banner_row, factory_for

from gideon.cli import build_parser
from gideon.host import (
    announcements,
    announcesync,
    backuplock,
    derivedstores,
    keptturns,
    owui,
    report,
    secrets,
    site,
    stack,
    worker,
)
from gideon.host.index import record, reseed
from gideon.host.index.reserve import DATA_DF_ARGV
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_REPOSITORY,
    OPENSEARCH_REST_PORT,
    OPENSEARCH_SERVICE_NAME,
    OPENSEARCH_TURN_SECRET_NAME,
    OPENSEARCH_TURN_USER,
    OPENSEARCH_USER,
)
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.render.systemd import MATTERS_LOCK_WAIT_SECONDS
from gideon.host.render.worker import BINDING_QUEUE, FILL_TASK, LEXICAL_QUEUE
from gideon.host.steps.disk import opensearch_data_root_permissions
from gideon.host.sysio import Command, PathLike

NOW = datetime(2099, 3, 4, 5, 6, 7, tzinfo=UTC)
LOCKS = (backuplock.CORPUS_LOCK, backuplock.BACKUP_LOCK, backuplock.ENGINE_LOCK, backuplock.MATTERS_LOCK)
ANNOUNCEMENT_LOCKS = (
    backuplock.UNAVAILABLE_LOCK.path, backuplock.UNAVAILABLE_NESTED_LOCK.path, backuplock.ANNOUNCEMENTS_SYNC_LOCK.path,
)
STAGES = ("preconditions", "reading", "snapshot", "announce", "stop", "swap", "start", "recover", "compare", "remove", "clear", "summary")
ROLLBACK_STAGES = ("preconditions", "announce", "stop", "swap", "start", "verify", "remove", "clear", "summary")
RESUMED_ROLLBACK_STAGES = ("preconditions", "announce", "start", "verify", "remove", "clear", "summary")
REPOSITORY = f"/_snapshot/{OPENSEARCH_REPOSITORY}"
FIRST = "fictitious-index-a"
SECOND = "fictitious-index-z"
ALIAS = "fictitious-current"
INDEX_LIST = "/_cat/indices?format=json&expand_wildcards=all&h=index,status,pri.store.size&bytes=b"
SNAPSHOT_LIST = "/_cat/indices/*,-.*?format=json&expand_wildcards=open,hidden"
STATS = "/_stats/store?expand_wildcards=all&forbid_closed_indices=false"
ALIASES = "/_alias?expand_wildcards=all"


@dataclass(frozen=True)
class Directory:
    inode: int
    device: int
    mode: int
    uid: int
    gid: int


@dataclass(frozen=True)
class Inventory:
    sizes: Mapping[str, int | None]
    counts: Mapping[str, int]
    aliases: Mapping[str, tuple[str, ...]]


EMPTY = Inventory({}, {}, {})


class SimulatedKill(BaseException):
    """Stop the fake immediately after a directory rename."""


class FakeHost:
    """Model the live and aside directories, the service, and its repository."""

    def __init__(self, root: Path) -> None:
        defaults = reseed.ReseedPaths()
        self.paths = reseed.ReseedPaths(
            root / defaults.data.name, root / defaults.aside.name,
            root / defaults.removing.name, root / defaults.discard.name,
        )
        self.rendered = root / "rendered"
        self.compose = self.rendered / "compose.yaml"
        self.site = root / "site.yaml"
        self.files = {
            self.site: (REPO_ROOT / "config/site.example.yaml").read_text(),
            self.compose: f"services:\n  {OPENSEARCH_SERVICE_NAME}: {{}}\n",
            secrets.secret_path(OPENSEARCH_PASSWORD_SECRET_NAME): OS_PASSWORD + "\n",
            secrets.secret_path(OPENSEARCH_TURN_SECRET_NAME): TURN_PASSWORD + "\n",
            secrets.secret_path("gideon_admin_api_key"): ADMIN_KEY + "\n",
        }
        self.frontend = Frontend()
        self.frontend.keys["u-admin"] = ADMIN_KEY
        self.client_factory = factory_for(self.frontend)
        uid, gid, mode = opensearch_data_root_permissions()
        self.original = Directory(23, 17, stat.S_IFDIR | mode, uid, gid)
        self.directories = {
            root: Directory(11, self.original.device, stat.S_IFDIR | 0o755, 0, 0),
            self.paths.data: self.original,
        }
        self.euid = 0
        self.running = True
        self.health = "healthy"
        self.starting_polls = 1
        self.active_inode = self.original.inode
        self.started_roots: list[Directory] = []
        self.job: int | None = None
        self.binding_jobs = 0
        self.switch_running = False
        self.target_appears = False
        self.reader_authorized = True
        self.reader_refused: set[str] = set()
        self.generation_rows: list[record.GenerationRow] = []
        self.original_inventory = Inventory({SECOND: 321, FIRST: 179}, {FIRST: 3, SECOND: 7}, {ALIAS: (SECOND, FIRST)})
        self.recovered_inventory = self.original_inventory
        self.restored = False
        self.snapshot_name = derivedstores.opensearch_snapshot_name(NOW)
        self.snapshot_start = int(NOW.timestamp() * 1000)
        self.repository_registered = False
        self.snapshot_created = False
        self.snapshot_lists = 0
        self.verification_listing: list[dict[str, object]] | None = None
        self.recovery_names: tuple[str, ...] | None = None
        self.free_bytes = [1000, 1000]
        self.locks: dict[str, str] = {}
        self.lock_attempts: list[str] = []
        self.acquired: list[str] = []
        self.releases: list[str] = []
        self.reads: list[Path] = []
        self.calls: list[tuple[list[str], str | None]] = []
        self.requests: list[tuple[str, str]] = []
        self.events: list[str] = []
        self.event_locks: list[set[str]] = []
        self.event_directories: list[set[Path]] = []
        self.event_banners: list[tuple[object, ...]] = []
        self.failures: dict[str, int] = {}
        self.kill_after: str | None = None
        self.interrupt_at: str | None = None
        self.staging: str | None = None
        self.interrupt_after_rename: str | None = None
        self.elapsed = 0.0
        self.first_stop_at: float | None = None
        self.reader_checked_at: float | None = None
        self.sleeps: list[float] = []

    def geteuid(self) -> int:
        return self.euid

    def exists(self, path: PathLike) -> bool:
        return Path(path) in self.files or Path(path) in self.directories

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = Path(path)
        self.reads.append(key)
        if key == Path(backuplock.LOCK_TABLE):
            return "\n".join(
                f"{inode}: FLOCK ADVISORY WRITE 1 00:00:{inode} 0 EOF"
                for inode, lock in enumerate(ANNOUNCEMENT_LOCKS, 1) if lock in self.locks
            )
        if os.fspath(path) in self.locks:
            return self.locks[os.fspath(path)]
        if key not in self.files:
            raise FileNotFoundError(path)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        raise AssertionError(f"unexpected write to {path}")

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise AssertionError(f"unexpected unlink of {path}")

    def listdir(self, path: PathLike) -> list[str]:
        if Path(path) not in self.directories:
            raise FileNotFoundError(path)
        return sorted(entry.name for entry in self.directories if entry.parent == Path(path))

    def stat(self, path: PathLike) -> os.stat_result:
        key = os.fspath(path)
        if key in ANNOUNCEMENT_LOCKS and key in self.locks:
            inode = ANNOUNCEMENT_LOCKS.index(key) + 1
            return os.stat_result((0, inode, 0, 1, 0, 0, 0, 0, 0, 0))
        directory = self.directories.get(Path(path))
        if directory is None:
            raise FileNotFoundError(path)
        mode = directory.mode
        if stat.S_ISLNK(mode):
            mode = self.original.mode
        return os.stat_result((mode, directory.inode, directory.device, 1, directory.uid, directory.gid, 0, 0, 0, 0))

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        assert os.fspath(path) == backuplock.LOCK_DIR, f"unexpected path-based directory creation of {path}"

    def chmod(self, path: PathLike, mode: int) -> None:
        raise AssertionError(f"unexpected path-based mode change of {path}")

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise AssertionError(f"unexpected path-based owner change of {path}")

    def staging_problem(self, path: PathLike) -> str | None:
        self.record(f"staging:{Path(path).name}")
        return self.staging

    def make_owned_directory(self, path: PathLike, uid: int, gid: int, mode: int) -> None:
        root = Path(path)
        assert root in (self.paths.data, self.paths.discard) and not self.exists(path)
        if self.record("mkdir" if root == self.paths.data else "make-marker"):
            raise OSError("fictitious directory creation failed")
        parent = self.directories[root.parent]
        self.directories[root] = Directory(29, parent.device, stat.S_IFDIR | mode, uid, gid)

    def sync_directory(self, path: PathLike) -> None:
        assert Path(path) in self.directories
        self.record(f"sync:{path}")

    def take_lock(self, path: PathLike, text: str) -> str | None:
        key = os.fspath(path)
        self.lock_attempts.append(key)
        if key == backuplock.MATTERS_LOCK.path and self.switch_running:
            return backuplock.Record("index promote fixture --unattended", os.getpid() + 1, NOW).to_json()
        if key in self.locks:
            return self.locks[key]
        self.acquired.append(key)
        self.locks[key] = text
        return None

    def release_lock(self, path: PathLike) -> None:
        key = os.fspath(path)
        if self.locks.pop(key, None) is not None:
            self.releases.append(key)

    def sleep(self, seconds: float) -> None:
        if self.switch_running:
            assert not self.calls
            assert set(self.locks) == {lock.path for lock in LOCKS[:-1]}
            self.switch_running = False
        self.sleeps.append(seconds)
        self.elapsed += seconds

    def record(self, event: str) -> int:
        self.events.append(event)
        self.event_locks.append(set(self.locks))
        self.event_directories.append(set(self.directories))
        self.event_banners.append(tuple(row["id"] for row in self.frontend.banners))
        self.elapsed += 20 if event == "rm" else 1
        if self.interrupt_at == event:
            self.interrupt_at = None
            raise KeyboardInterrupt
        return self.failures.get(event, 0)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert env is None
        command = list(argv)
        self.calls.append((command, input))
        if command == keptturns.psql_argv(
            self.rendered, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
        ):
            reply = "unchanged\n1234\n" if "SELECT 'on'," in (input or "") else "unchanged\n"
            return subprocess.CompletedProcess(command, 0, reply, "")
        if tuple(command) == window_query_argv(self.rendered):
            assert input is not None and "FROM public.maintenance_window_events" in input
            return subprocess.CompletedProcess(command, 0, "", "")
        if command == worker.psql_argv(self.rendered):
            assert input is not None
            if "SELECT row_to_json(generation) FROM public.index_generations" in input:
                return self.reply(
                    command, "generation-record",
                    "".join(json.dumps(asdict(row)) + "\n" for row in self.generation_rows),
                )
            if "SELECT count(*) FROM (" in input:
                assert BINDING_QUEUE in input and FILL_TASK in input
                assert "status IN ('todo', 'doing')" in input
                return self.reply(command, "binding-jobs", f"{self.binding_jobs}\n")
            binding, sql = input.split("\n", 1)
            assert binding == worker.bind("v_queue", LEXICAL_QUEUE)
            assert sql.startswith("SELECT id FROM procrastinate_jobs WHERE")
            assert "status IN ('todo', 'doing')" in sql
            return self.reply(command, "job", "" if self.job is None else f"{self.job}\n")
        if command == stack.exec_argv(self.rendered, OPENSEARCH_SERVICE_NAME, "curl", "-s", "-S", "-K", "-"):
            assert input is not None
            return self.opensearch(command, input)
        assert input is None
        if command == stack.compose_argv(self.rendered, "ps", "--all", "--format", "json"):
            event = "ps-old" if self.active_inode == self.original.inode else "ps-new"
            health = self.health
            if self.started_roots and (event == "ps-new" or self.paths.discard in self.directories) and self.starting_polls:
                self.starting_polls -= 1
                health = "starting"
            rows = [{"Service": OPENSEARCH_SERVICE_NAME, "State": "running" if self.running else "exited", "Health": health}]
            return self.reply(command, event, json.dumps(rows))
        if command == stack.compose_argv(self.rendered, "stop", OPENSEARCH_SERVICE_NAME):
            return self.stop(command)
        if command == stack.compose_argv(self.rendered, "up", "-d", "--no-deps", OPENSEARCH_SERVICE_NAME):
            directory = self.directories[self.paths.data]
            restarting = directory.inode == self.original.inode
            result = self.reply(command, "restart-old" if restarting else "start-new")
            if result.returncode == 0:
                self.started_roots.append(directory)
                self.running, self.active_inode = True, directory.inode
                self.health = "healthy"
            return result
        if command[:-1] == ["stat", "--format=%f %u %g %d", "--"]:
            root = Path(command[-1])
            assert root in (self.paths.data, self.paths.aside)
            directory = self.directories[root]
            return self.reply(command, "stat", f"{directory.mode:x} {directory.uid} {directory.gid} {directory.device}\n")
        if command == [*DATA_DF_ARGV[:-1], str(self.paths.data)]:
            return self.reply(command, "df", f"Size Avail\n2000 {self.free_bytes.pop(0)}\n")
        if command[:3] == ["mv", "-T", "--"]:
            return self.rename(command)
        if command[:-1] == ["rm", "-rf", "--one-file-system", "--"]:
            root = Path(command[-1])
            assert root in (self.paths.removing, self.paths.discard)
            result = self.reply(command, "rm")
            if result.returncode == 0:
                del self.directories[root]
            return result
        raise AssertionError(f"unexpected child: {command}")

    def reply(self, command: list[str], event: str, stdout: str = "") -> subprocess.CompletedProcess[str]:
        code = self.record(event)
        stderr = f"fictitious {event} error" if code else ""
        if code and event == "restore":
            stderr += f" {OS_PASSWORD}"
        return subprocess.CompletedProcess(command, code, stdout, stderr)

    def stop(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        old_root = self.paths.aside not in self.directories
        if old_root:
            self.first_stop_at = self.elapsed
        result = self.reply(command, "stop-old" if old_root else "stop-new")
        if old_root or result.returncode == 0:
            self.running = False
        if old_root and self.target_appears:
            self.directories[self.paths.aside] = replace(self.original, inode=31)
        return result

    def rename(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        source, target = map(Path, command[3:])
        moves = {
            (self.paths.data, self.paths.aside): "swap-rename",
            (self.paths.aside, self.paths.removing): "remove-rename",
            (self.paths.data, self.paths.discard): "discard-live",
            (self.paths.aside, self.paths.data): "restore-aside",
        }
        assert source in self.directories and target not in self.directories
        event = moves[source, target]
        result = self.reply(command, event)
        if result.returncode == 0:
            self.directories[target] = self.directories.pop(source)
            if self.interrupt_after_rename == event:
                self.interrupt_after_rename = None
                raise KeyboardInterrupt
            if self.kill_after == event:
                self.kill_after = None
                raise SimulatedKill(event)
        return result

    def snapshot_entry(self, **changes: object) -> dict[str, object]:
        entry = opensearch_snapshot_entry(
            self.snapshot_name, self.snapshot_start, "SUCCESS", total=2, successful=2, failed=0,
            indices=tuple(self.original_inventory.counts),
        )
        return {**entry, **changes}

    def opensearch(self, command: list[str], request: str) -> subprocess.CompletedProcess[str]:
        assert self.running and self.health == "healthy"
        options = dict(line.split(" = ", 1) for line in request.splitlines())
        method = json.loads(options["request"])
        url = json.loads(options["url"])
        base = f"http://127.0.0.1:{OPENSEARCH_REST_PORT}"
        assert url.startswith(base + "/")
        path = url.removeprefix(base)
        self.requests.append((method, path))
        if path == OPENSEARCH_AUTHINFO_PATH:
            assert json.loads(options["user"]) == f"{OPENSEARCH_TURN_USER}:{TURN_PASSWORD}"
            assert self.active_inode != self.original.inode
            self.record("reader")
            self.reader_checked_at = self.elapsed
            result = opensearch_authinfo_result(command, request, self.rendered, authorized=self.reader_authorized)
            assert result is not None
            return result
        new = self.active_inode != self.original.inode
        inventory = (self.recovered_inventory if self.restored else EMPTY) if new else self.original_inventory
        if method == "POST" and path.endswith("/_search"):
            assert new
            assert json.loads(options["user"]) == f"{OPENSEARCH_TURN_USER}:{TURN_PASSWORD}"
            assert json.loads(json.loads(options["data"])) == {"size": 0, "track_total_hits": True}
            name = path.removeprefix("/").removesuffix("/_search")
            if name in self.reader_refused:
                response = os_reply({"error": "fictitious permission refusal"}, 403)
            elif name not in inventory.counts:
                response = os_reply({"error": "fictitious absent index"}, 404)
            else:
                response = os_reply(turn_search_reply(inventory.counts[name]))
            self.reader_checked_at = self.elapsed
            return self.reply(command, "reader-search", response)
        assert json.loads(options["user"]) == f"{OPENSEARCH_USER}:{OS_PASSWORD}"
        if method == "GET" and path in (INDEX_LIST, SNAPSHOT_LIST):
            indices = [
                {"index": name, "status": "close" if size is None else "open",
                 "pri.store.size": None if size is None else str(size)}
                for name, size in inventory.sizes.items() if path == INDEX_LIST or size is not None
            ]
            return self.reply(command, "indices-new" if new else "indices-old", os_reply(indices))
        if method == "GET" and path == STATS:
            return self.reply(command, "stats", os_reply({"indices": {}}))
        if method == "GET" and path == ALIASES:
            aliases: dict[str, object] = {
                name: {"aliases": {alias: {} for alias, targets in inventory.aliases.items() if name in targets}}
                for name in inventory.sizes
            }
            return self.reply(command, "aliases-new" if new else "aliases-old", os_reply(aliases))
        if method == "GET" and path.endswith("/_count"):
            name = path[1:].removesuffix("/_count")
            return self.reply(command, "count-new" if new else "count-old", os_reply({"count": inventory.counts[name]}))
        body = json.loads(json.loads(options["data"])) if "data" in options else None
        return self.repository_request(command, method, path, body, new)

    def repository_request(
        self, command: list[str], method: str, path: str, body: object, new: bool,
    ) -> subprocess.CompletedProcess[str]:
        if (method, path) == ("DELETE", REPOSITORY):
            assert new
            self.repository_registered = False
            return self.reply(command, "unregister", os_reply({"error": "fictitious missing registration"}, 404))
        if (method, path) == ("PUT", REPOSITORY):
            assert not self.repository_registered
            self.repository_registered = True
            return self.reply(command, "register", os_reply({"acknowledged": True}))
        assert self.repository_registered
        snapshot = f"{REPOSITORY}/{self.snapshot_name}"
        if (method, path) == ("PUT", f"{snapshot}?wait_for_completion=true"):
            assert not new and body == {"indices": "*,-.*", "include_global_state": False, "partial": False}
            self.snapshot_created = True
            return self.reply(command, "create-snapshot", os_reply({"snapshot": self.snapshot_entry()}))
        assert self.snapshot_created
        if (method, path) == ("GET", f"{REPOSITORY}/_all"):
            self.snapshot_lists += 1
            entries = [self.snapshot_entry()]
            if not new and self.snapshot_lists == 2 and self.verification_listing is not None:
                entries = self.verification_listing
            if new and self.recovery_names is not None:
                entries = [self.snapshot_entry(indices=list(self.recovery_names))]
            return self.reply(command, "list-snapshot", os_reply({"snapshots": entries}))
        if method == "DELETE" and new:
            names = self.recovery_names if self.recovery_names is not None else tuple(self.original_inventory.counts)
            assert path[1:] in names
            return self.reply(command, "delete-index", os_reply({"error": "fictitious missing index"}, 404))
        if (method, path) == ("POST", f"{snapshot}/_restore?wait_for_completion=true"):
            assert new and not self.restored
            names = self.recovery_names if self.recovery_names is not None else tuple(self.original_inventory.counts)
            assert body == {"indices": ",".join(sorted(names)), "include_global_state": False}
            result = self.reply(command, "restore", os_reply({"snapshot": {"shards": {"failed": 0}}}))
            self.restored = result.returncode == 0
            return result
        raise AssertionError(f"unexpected OpenSearch request: {method} {path}")


class ReseedTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.addCleanup(secrets.select_directory, secrets.current_directory())
        secrets.select_directory(self.root / "secrets")
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        report.set_installed_form(False)
        self.host = FakeHost(self.root)

    def run_reseed(
        self, *, rollback: bool = False, expected_banners: tuple[announcements.Announcement, ...] = (),
    ) -> tuple[int, str, str]:
        host = self.host
        locks_before = dict(host.locks)
        acquired_before = len(host.acquired)
        attempts_before, releases_before = len(host.lock_attempts), len(host.releases)
        out, err = io.StringIO(), io.StringIO()
        args = build_parser().parse_args(["index", "reseed", *(["--rollback"] if rollback else [])])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = reseed.run_index_reseed(
                args, host=host, rendered_dir=host.rendered, site_path=host.site,
                paths=host.paths, clock=lambda: NOW, sleep=host.sleep, monotonic=lambda: host.elapsed,
                client_factory=host.client_factory,
            )
        self.assertEqual(host.locks, locks_before)
        attempts = host.lock_attempts[attempts_before:]
        sync_path = backuplock.ANNOUNCEMENTS_SYNC_LOCK.path
        releases = host.releases[releases_before:]
        self.assertEqual(releases.count(sync_path), attempts.count(sync_path))
        acquired = [path for path in host.acquired[acquired_before:] if path != sync_path]
        self.assertEqual([path for path in releases if path != sync_path], acquired[::-1])
        self.assertEqual(attempts[:len(LOCKS)], [lock.path for lock in LOCKS[:len(attempts)]])
        self.assertTrue(all(
            path in ANNOUNCEMENT_LOCKS or path == backuplock.MATTERS_LOCK.path for path in attempts[len(LOCKS):]
        ))
        for seen in host.event_locks:
            self.assertEqual(seen - set(ANNOUNCEMENT_LOCKS), {lock.path for lock in LOCKS})
        self.assertEqual(host.frontend.banners, [{"title": None, **banner_row(item)} for item in expected_banners])
        for password in (OS_PASSWORD, TURN_PASSWORD, ADMIN_KEY):
            for form in (password, json.dumps(password)[1:-1]):
                self.assertNotIn(form, out.getvalue() + err.getvalue())
                for argv, _ in host.calls:
                    self.assertNotIn(form, " ".join(argv))
        rows = [line for line in out.getvalue().splitlines() if not line.startswith(report.NEXT_LABEL)]
        for line in rows:
            self.assertRegex(line.partition(" Fix: ")[0], r"\(\d+\.\d s\)$")
        return code, out.getvalue(), err.getvalue()

    def assert_announcement_lifecycle(self, *, rollback: bool, stop_event: str) -> None:
        host = self.host
        host.files[host.site] = site_with_kept_turns(
            (REPO_ROOT / "tests/fixtures/site/second-office.yaml").read_text(), "180d",
        )
        config = site.load_site_text(host.files[host.site]).config
        assert config is not None
        notice = announcements.kept_turn_announcement(config.retention.kept_turns)
        assert isinstance(notice, announcements.Announcement)
        command_path = "index reseed --rollback" if rollback else "index reseed"
        with (
            patch.object(announcesync, "raise_announcement", wraps=announcesync.raise_announcement) as raised,
            patch.object(announcesync, "clear_announcement", wraps=announcesync.clear_announcement) as cleared,
        ):
            code, out, err = self.run_reseed(rollback=rollback, expected_banners=(notice,))
        self.assertEqual((code, err), (0, ""), out)
        common = {
            "hostname": config.hostname, "timezone": ZoneInfo(config.office.timezone),
            "site_path": host.site,
            "now": NOW, "client_factory": host.client_factory,
        }
        raised.assert_called_once_with(host, host.rendered, command=report.command_name(command_path), **common)
        cleared.assert_called_once()
        handle = cleared.call_args.args[2]
        cleared.assert_called_once_with(host, host.rendered, handle, **common)
        self.assertEqual(host.event_banners[host.events.index(stop_event)], (handle.id, notice.id))
        self.assertEqual(host.event_banners[host.events.index("rm")], (handle.id, notice.id))
        self.assertIn(f"announce: ok — raised {handle.id}", out)
        self.assertIn(f"clear: ok — cleared {handle.id}", out)
        self.assertEqual([row.split(":", 1)[0] for row in out.splitlines()[-4:]], ["remove", "clear", "summary", "Next"])

    def interrupt_at_row(self, name: str, *, rollback: bool = False) -> tuple[int, str, str]:
        print_stage = report.print_stage

        def interrupt(row: report.StageResult) -> None:
            if row.name == name and row.ok:
                raise KeyboardInterrupt
            print_stage(row)

        with patch.object(report, "print_stage", side_effect=interrupt):
            return self.run_reseed(rollback=rollback)

    def interrupt_during_clear(self, *, rollback: bool = False) -> tuple[int, str, str]:
        host = self.host
        handle = host.frontend.handle
        interrupted = False

        def interrupt(method: str, path: str, body: object | None, credential: str | None) -> owui.Response:
            nonlocal interrupted
            if backuplock.UNAVAILABLE_LOCK.path not in host.locks and not interrupted:
                interrupted = True
                raise KeyboardInterrupt
            return handle(method, path, body, credential)

        with patch.object(host.frontend, "handle", side_effect=interrupt):
            result = self.run_reseed(rollback=rollback)
        self.assertTrue(interrupted)
        return result

    def assert_interrupted(
        self, result: tuple[int, str, str], stage: str, *, clear: bool, rollback_fix: bool,
    ) -> str:
        code, out, err = result
        self.assertEqual((code, err), (1, ""), out)
        rows = out.splitlines()
        refusals = [row for row in rows if ": refuse — " in row]
        self.assertEqual(len(refusals), 1, out)
        [row] = refusals
        self.assertTrue(row.startswith(f"{stage}: refuse — interrupted"), out)
        self.assertEqual(sum(line.startswith("clear: ok — ") for line in rows), int(clear), out)
        self.assertNotIn(report.NEXT_LABEL, out)
        detail, _, fix = row.partition(" Fix: ")
        command = report.command("index reseed --rollback" if rollback_fix else "index reseed")
        self.assertIn(command, fix)
        if not rollback_fix:
            self.assertNotIn(report.command("index reseed --rollback"), fix)
        return detail


class ForwardReseed(ReseedTestCase):
    def refuse(self, stage: str, problem: str, *, rollback: bool = False) -> tuple[str, str]:
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (1, ""), out)
        rows = out.splitlines()
        expected_stages = list(STAGES[:STAGES.index(stage) + 1])
        if "announce" in expected_stages[:-1] and stage != "summary":
            self.assertTrue(rows.pop().startswith("clear: ok — "), out)
        self.assertEqual([row.split(":", 1)[0] for row in rows], expected_stages)
        self.assertTrue(all(": ok — " in row for row in rows[:-1]), out)
        self.assertTrue(rows[-1].startswith(f"{stage}: refuse — "), out)
        detail, _, fix = rows[-1].partition(" Fix: ")
        self.assertIn(problem, detail)
        expected = report.command("index reseed --rollback" if rollback else "index reseed")
        self.assertIn(expected, fix)
        if not rollback:
            self.assertNotIn(report.command("index reseed --rollback"), fix)
        return detail, fix

    def refuse_without_stopping(self, stage: str, problem: str, *, rollback: bool = False) -> tuple[str, str]:
        directories, running = dict(self.host.directories), self.host.running
        row = self.refuse(stage, problem, rollback=rollback)
        self.assertEqual((self.host.directories, self.host.running), (directories, running))
        self.assertEqual(self.host.started_roots, [])
        self.assertNotIn("stop-old", self.host.events)
        self.assertNotIn("swap-rename", self.host.events)
        return row

    def refuse_with_aside(self, stage: str, problem: str, *, stopped: bool = True) -> tuple[str, str]:
        detail, fix = self.refuse(stage, problem, rollback=True)
        self.assertIn(str(self.host.paths.aside), detail)
        self.assertEqual(self.host.directories[self.host.paths.aside], self.host.original)
        self.assertEqual(self.host.running, not stopped)
        self.assertEqual(self.host.events[-1], "stop-new")
        self.assertNotIn("rm", self.host.events)
        return detail, fix

    def test_root_required_before_site_or_lock_io(self) -> None:
        self.host.euid = 42
        code, out, err = self.run_reseed()
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(
            err,
            "gideon index reseed: root privileges are required. "
            "Fix: Run python3 -m gideon index reseed as root, for example with sudo.\n",
        )
        self.assertEqual((self.host.reads, self.host.calls, self.host.lock_attempts), ([], [], []))

    def test_missing_and_invalid_site_files_refuse_before_locks(self) -> None:
        for invalid in (False, True):
            with self.subTest(invalid=invalid):
                self.host = FakeHost(self.root)
                if invalid:
                    self.host.files[self.host.site] = "[fictitious invalid YAML"
                    problem = "site file has a YAML parse error"
                else:
                    del self.host.files[self.host.site]
                    problem = f"site file is missing: {self.host.site}"
                _, fix = self.refuse_without_stopping("preconditions", problem)
                self.assertEqual(self.host.lock_attempts, [])
                self.assertEqual(self.host.calls, [])
                self.assertIn("config/site.example.yaml", fix)

    def test_each_contended_nonwaiting_lock_refuses_and_releases_the_ones_already_taken(self) -> None:
        holder = backuplock.Record("fictitious lock holder", os.getpid() + 1000, NOW).to_json()
        for index, lock in enumerate(LOCKS[:-1]):
            with self.subTest(lock=lock.noun):
                self.host = FakeHost(self.root)
                self.host.locks[lock.path] = holder
                self.refuse_without_stopping("preconditions", f"the {lock.noun} lock is held by fictitious lock holder")
                self.assertEqual(self.host.lock_attempts, [item.path for item in LOCKS[:index + 1]])
                self.assertEqual(self.host.releases, [item.path for item in reversed(LOCKS[:index])])
                self.assertEqual(self.host.calls, [])

    def test_matters_wait_expires_before_reads_and_releases_the_other_locks(self) -> None:
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                self.host = FakeHost(self.root)
                self.host.locks[backuplock.MATTERS_LOCK.path] = backuplock.Record(
                    "fixture switch", os.getpid() + 1, NOW,
                ).to_json()
                code, out, err = self.run_reseed(rollback=rollback)
                self.assertEqual((code, err), (1, ""), out)
                self.assertIn("preconditions: refuse", out)
                self.assertIn("Wait for fixture switch", out)
                command = "index reseed --rollback" if rollback else "index reseed"
                self.assertIn(f"run {report.command(command)} again", out)
                self.assertEqual(sum(self.host.sleeps), MATTERS_LOCK_WAIT_SECONDS)
                self.assertEqual(self.host.calls, [])

    def test_reseed_waits_for_the_switch_before_counting_and_completes(self) -> None:
        self.host.switch_running = True
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        self.assertFalse(self.host.switch_running)
        self.assertIn("indices-old", self.host.events)

    def test_outstanding_binding_jobs_refuse_before_the_first_count(self) -> None:
        self.host.binding_jobs = 1
        _, fix = self.refuse_without_stopping("preconditions", "binding jobs are queued or running")
        self.assertIn("Wait for the binding jobs", fix)
        self.assertEqual(self.host.events, ["job", "binding-jobs"])

    def test_queued_job_refuses_before_store_requests(self) -> None:
        self.host.job = 73
        _, fix = self.refuse_without_stopping("preconditions", f"index job {self.host.job} is queued or running")
        self.assertIn("Wait for the job", fix)
        self.assertEqual(self.host.events, ["job"])

    def test_missing_service_and_unhealthy_store_refuse_in_preconditions(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.host = FakeHost(self.root)
                self.host.files[self.host.compose] = "services: {}\n"
                _, fix = self.refuse_without_stopping("preconditions", "declares no OpenSearch service")
                self.assertIn(report.command("apply"), fix)
                self.assertEqual(self.host.requests, [])

                self.host = FakeHost(self.root)
                self.host.health = "unhealthy"
                _, fix = self.refuse_without_stopping("preconditions", "not healthy")
                prefix = "Check Docker Compose access and run "
                self.assertTrue(fix.startswith(prefix), fix)
                read, separator, tail = fix.removeprefix(prefix).partition(".")
                self.assertEqual(separator + tail, f". Run {report.command('index reseed')} again.")
                assert_logs_fix(self, read, (OPENSEARCH_SERVICE_NAME,), PRODUCTION_STACK)
                self.assertEqual(self.host.requests, [])

    def test_each_missing_secret_names_apply_before_store_requests(self) -> None:
        for secret in (OPENSEARCH_PASSWORD_SECRET_NAME, OPENSEARCH_TURN_SECRET_NAME):
            with self.subTest(secret=secret):
                self.host = FakeHost(self.root)
                path = secrets.secret_path(secret)
                del self.host.files[path]
                _, fix = self.refuse_without_stopping("preconditions", f"Secret file is missing: {path}")
                self.assertIn(report.command("apply"), fix)
                self.assertEqual(self.host.requests, [])

    def test_no_private_staging_parent_refuses_while_the_store_still_runs(self) -> None:
        self.host.staging = "fictitious staging parent is writable by a group or other accounts"
        _, fix = self.refuse_without_stopping("preconditions", "a new data root cannot be prepared")
        self.assertIn(str(self.host.paths.data.parent.parent), fix)
        self.assertNotIn(("GET", INDEX_LIST), self.host.requests)

    def test_rejects_symlink_wrong_owner_wrong_mode_and_different_device(self) -> None:
        original = self.host.original
        for directory in (
            replace(original, mode=stat.S_IFLNK | stat.S_IMODE(original.mode)),
            replace(original, uid=original.uid + 1),
            replace(original, gid=original.gid + 1),
            replace(original, mode=original.mode ^ stat.S_IXGRP),
            replace(original, device=original.device + 1),
        ):
            with self.subTest(directory=directory):
                self.host = FakeHost(self.root)
                data = self.host.paths.data
                self.host.directories[data] = directory
                _, fix = self.refuse_without_stopping("preconditions", f"{data} does not match the OpenSearch data root layout")
                self.assertIn(f"{original.uid}:{original.gid}", fix)
                self.assertIn(f"{stat.S_IMODE(original.mode):04o}", fix)
                self.assertEqual(self.host.requests, [])

    def test_aside_or_discard_refuses_even_with_another_removal_and_a_stopped_store(self) -> None:
        for path in (self.host.paths.aside, self.host.paths.discard):
            for removing in (False, True):
                with self.subTest(path=path, removing=removing):
                    self.host = FakeHost(self.root)
                    self.host.running = False
                    self.host.directories[path] = replace(self.host.original, inode=43)
                    if removing:
                        self.host.directories[self.host.paths.removing] = replace(self.host.original, inode=47)
                    self.refuse_without_stopping("preconditions", str(path), rollback=True)
                    self.assertEqual(self.host.calls, [])

    def test_forward_stages_are_timed_and_only_the_verified_store_survives(self) -> None:
        host = self.host
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        rows = out.splitlines()
        self.assertEqual([row.split(":", 1)[0] for row in rows[:-1]], list(STAGES))
        self.assertTrue(all(": ok — " in row for row in rows[:-1]), out)
        self.assertEqual(rows[-1], report.next_step("apply"))
        self.assertEqual(host.releases, [
            backuplock.ANNOUNCEMENTS_SYNC_LOCK.path, backuplock.UNAVAILABLE_LOCK.path,
            backuplock.ANNOUNCEMENTS_SYNC_LOCK.path, *(lock.path for lock in reversed(LOCKS)),
        ])
        self.assertEqual(host.events.count("df"), 2)
        self.assertEqual(host.events.count("ps-new"), 2)
        self.assertEqual(len(host.sleeps), 1)
        ordered = ("df", "create-snapshot", "stop-old", "swap-rename", "start-new", "restore", "reader", "remove-rename", "rm")
        positions = [host.events.index(event) for event in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(host.events[host.events.index("swap-rename") + 1], f"sync:{host.paths.data.parent}")
        self.assertEqual(host.events[host.events.index("remove-rename") + 1], f"sync:{host.paths.removing.parent}")
        self.assertTrue(host.running and host.restored)
        self.assertEqual(set(host.directories), {self.root, host.paths.data})
        [fresh] = host.started_roots
        self.assertNotEqual(fresh.inode, host.original.inode)
        self.assertEqual(fresh, replace(host.original, inode=fresh.inode))
        self.assertEqual(host.directories[host.paths.data], fresh)
        assert host.reader_checked_at is not None and host.first_stop_at is not None
        downtime = host.reader_checked_at - host.first_stop_at
        self.assertGreater(downtime, 0)
        self.assertGreater(host.elapsed - host.reader_checked_at, 0)
        self.assertIn(f"unavailable for {downtime:.1f} s", rows[-2])

    def test_short_space_at_either_read_precedes_the_stop(self) -> None:
        for position, stage in enumerate(("reading", "snapshot")):
            with self.subTest(stage=stage):
                self.host = FakeHost(self.root)
                needed = sum(size for size in self.host.original_inventory.sizes.values() if size is not None)
                self.host.free_bytes[position] = needed - 1
                _, fix = self.refuse_without_stopping(stage, f"{needed - 1} bytes free")
                self.assertIn("Free space", fix)
                self.assertEqual(self.host.events.count("df"), position + 1)
                self.assertEqual(self.host.snapshot_created, stage == "snapshot")

    def test_closed_index_refuses_at_reading_and_names_the_index_in_the_fix(self) -> None:
        original = self.host.original_inventory
        self.host.original_inventory = replace(original, sizes={**original.sizes, FIRST: None})
        _, fix = self.refuse_without_stopping("reading", f"OpenSearch index {FIRST} is closed")
        self.assertIn(f"Open or delete {FIRST}", fix)
        self.assertIn("stats", self.host.events)
        self.assertNotIn("df", self.host.events)
        self.assertFalse(self.host.snapshot_created)

    def test_snapshot_repository_must_confirm_the_newest_whole_snapshot_and_exact_names(self) -> None:
        for changes, phrase in (
            ({"state": "PARTIAL"}, "is PARTIAL"),
            ({"shards": {"total": 2, "successful": 1, "failed": 0}}, "1/2 successful shards"),
            ({"shards": {"total": 2, "successful": 2, "failed": 1}}, "1 failed"),
            ({"indices": [FIRST, "fictitious-other"]}, "fictitious-other"),
        ):
            with self.subTest(changes=changes):
                self.host = FakeHost(self.root)
                self.host.verification_listing = [self.host.snapshot_entry(**changes)]
                self.refuse_without_stopping("snapshot", phrase)
                self.assertEqual(self.host.snapshot_lists, 2)
                self.assertEqual(self.host.events.count("df"), 1)

        self.host = FakeHost(self.root)
        self.host.verification_listing = [
            self.host.snapshot_entry(snapshot="fictitious-newer", start_time_in_millis=self.host.snapshot_start + 1),
            self.host.snapshot_entry(),
        ]
        self.refuse_without_stopping("snapshot", "found fictitious-newer")
        self.assertEqual(self.host.snapshot_lists, 2)

    def test_stop_failure_and_occupied_rename_target_restart_the_untouched_store(self) -> None:
        for stage, phrase in (("stop", "fictitious stop-old error"), ("swap", "rename target already exists")):
            with self.subTest(stage=stage):
                self.host = FakeHost(self.root)
                if stage == "stop":
                    self.host.failures["stop-old"] = 1
                else:
                    self.host.target_appears = True
                detail, _ = self.refuse(stage, phrase)
                self.assertIn("restarted on its untouched root", detail)
                self.assertEqual(self.host.started_roots, [self.host.original])
                self.assertEqual(self.host.directories[self.host.paths.data], self.host.original)
                self.assertTrue(self.host.running)
                self.assertNotIn("swap-rename", self.host.events)
                self.assertNotIn("rm", self.host.events)
                if stage == "swap":
                    self.assertNotEqual(self.host.directories[self.host.paths.aside], self.host.original)

    def test_refusals_after_the_swap_preserve_the_aside_and_stop_the_new_store(self) -> None:
        for event, stage, phrase in (
            ("mkdir", "swap", "could not prepare"),
            ("start-new", "start", "fictitious start-new error"),
            ("ps-new", "start", "fictitious ps-new error"),
            ("restore", "recover", "fictitious restore error"),
            ("indices-new", "compare", "fictitious indices-new error"),
        ):
            with self.subTest(event=event):
                self.host = FakeHost(self.root)
                self.host.failures[event] = 127
                detail, _ = self.refuse_with_aside(stage, phrase)
                self.assertEqual(self.host.events.count(event), 1)
                self.assertIn("new store is stopped", detail)
                if event == "restore":
                    self.assertIn("[redacted]", detail)

    def test_failed_stop_after_recovery_refusal_is_named_beside_rollback(self) -> None:
        self.host.failures.update({"restore": 3, "stop-new": 7})
        detail, fix = self.refuse_with_aside("recover", "exit 3", stopped=False)
        self.assertIn("could not stop the new store", detail)
        self.assertIn("exit 7", detail)
        self.assertIn(stack.logs_fix(self.host.rendered, OPENSEARCH_SERVICE_NAME), fix)

    def test_recovery_refuses_a_different_set_of_reported_indices(self) -> None:
        self.host.recovery_names = (FIRST,)
        self.refuse_with_aside("recover", f"recovered indices {FIRST}, expected {FIRST}, {SECOND}")
        self.assertNotIn("indices-new", self.host.events)

    def test_changed_indices_counts_or_aliases_refuse_before_reader_sign_in(self) -> None:
        for changed in ("indices", "counts", "aliases"):
            with self.subTest(changed=changed):
                self.host = FakeHost(self.root)
                original = self.host.original_inventory
                if changed == "indices":
                    phrase = f"restored indices {FIRST} differ from the original indices {FIRST}, {SECOND}"
                    self.host.recovered_inventory = replace(
                        original, sizes={FIRST: original.sizes[FIRST]}, counts={FIRST: original.counts[FIRST]},
                    )
                elif changed == "counts":
                    count = original.counts[FIRST]
                    phrase = f"index {FIRST} has {count + 1} documents after recovery, expected {count}"
                    self.host.recovered_inventory = replace(original, counts={**original.counts, FIRST: count + 1})
                else:
                    phrase = f"restored alias targets differ for {ALIAS}"
                    self.host.recovered_inventory = replace(original, aliases={ALIAS: (FIRST,)})
                self.refuse_with_aside("compare", phrase)
                self.assertNotIn("reader", self.host.events)

    def test_reader_mismatch_names_rollback_before_apply(self) -> None:
        self.host.reader_authorized = False
        _, fix = self.refuse_with_aside("compare", "turn reader cannot sign in")
        self.assertLess(fix.index(report.command("index reseed --rollback")), fix.index(report.command("apply")))

    def test_compare_reads_live_generations_with_lexical_reader_alone(self) -> None:
        matter = matters_generation("fictitious-matter-space", "live")
        corpus = row_for()
        corpus = replace(corpus, state="live", dense_built_at=corpus.lexical_built_at,
                         built_at=corpus.lexical_built_at, promoted_at=corpus.lexical_built_at)
        retired = matters_generation("fictitious-retired-space", "retired")
        self.host.generation_rows = [corpus, matter, retired]
        self.host.original_inventory = self.host.recovered_inventory = replace(
            self.host.original_inventory,
            sizes={**self.host.original_inventory.sizes, matter.gen_id: 123},
            counts={**self.host.original_inventory.counts, matter.gen_id: 0},
        )
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("turn readers read 1 generation(s) in opensearch", out)
        self.assertIn(f"absent: {corpus.gen_id} in opensearch", out)
        self.assertEqual(
            [path for method, path in self.host.requests if method == "POST" and path.endswith("/_search")],
            [f"/{corpus.gen_id}/_search", f"/{matter.gen_id}/_search"],
        )
        self.assertLess(self.host.events.index("generation-record"), self.host.events.index("reader"))
        self.assertLess(self.host.events.index("reader-search"), self.host.events.index("remove-rename"))
        self.assertFalse(any("qdrant" in command for command, _ in self.host.calls))

    def test_generation_reader_refusal_preserves_aside_and_names_rollback(self) -> None:
        matter = matters_generation("fictitious-matter-space", "live")
        self.host.generation_rows = [matter]
        self.host.reader_refused.add(matter.gen_id)
        self.host.original_inventory = self.host.recovered_inventory = replace(
            self.host.original_inventory,
            sizes={**self.host.original_inventory.sizes, matter.gen_id: 123},
            counts={**self.host.original_inventory.counts, matter.gen_id: 0},
        )
        _, fix = self.refuse_with_aside("compare", f"turn reader cannot read {matter.gen_id}")
        self.assertLess(fix.index(report.command("index reseed --rollback")), fix.index(report.command("apply")))
        self.assertNotIn("remove-rename", self.host.events)

    def test_unavailable_live_generation_record_refuses_before_reader_sign_in(self) -> None:
        self.host.failures["generation-record"] = 3
        self.refuse_with_aside("compare", "generation record read failed (exit 3)")
        self.assertNotIn("reader", self.host.events)
        self.assertNotIn("remove-rename", self.host.events)

    def test_primary_size_changes_do_not_fail_compare(self) -> None:
        original = self.host.original_inventory
        self.host.recovered_inventory = replace(original, sizes={FIRST: 89, SECOND: 511})
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("compare: ok", out)
        self.assertIn("reader", self.host.events)
        self.assertTrue(self.host.running)

    def test_empty_store_skips_snapshot_and_recovery_and_only_checks_reader_after_start(self) -> None:
        self.host.original_inventory = EMPTY
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        for stage in ("snapshot", "recover"):
            self.assertIn(f"{stage}: ok — skipped (no index)", out)
        self.assertEqual(self.host.requests, [("GET", INDEX_LIST), ("GET", ALIASES), ("GET", OPENSEARCH_AUTHINFO_PATH)])
        self.assertTrue(self.host.running)

    def test_removal_rename_failure_keeps_aside_and_stops_the_store(self) -> None:
        self.host.failures["remove-rename"] = 1
        self.refuse_with_aside("remove", "fictitious remove-rename error")
        self.assertIn("reader", self.host.events)
        self.assertNotIn(self.host.paths.removing, self.host.directories)

    def test_removal_deletion_failure_leaves_verified_store_running_and_names_bare_command(self) -> None:
        self.host.failures["rm"] = 1
        detail, _ = self.refuse("remove", "fictitious rm error")
        self.assertIn("reseed complete, OpenSearch remains running", detail)
        self.assertIn(str(self.host.paths.removing), detail)
        self.assertNotIn(self.host.paths.aside, self.host.directories)
        self.assertEqual(self.host.directories[self.host.paths.removing], self.host.original)
        self.assertNotIn("stop-new", self.host.events)
        self.assertTrue(self.host.running)

        del self.host.failures["rm"]
        self.assert_finishes_removal()

    def test_bare_run_finishes_removing_root_without_reading_the_store(self) -> None:
        host = self.host
        host.directories[host.paths.removing] = replace(host.original, inode=43)
        host.running = False
        del host.files[host.compose]
        del host.files[secrets.secret_path(OPENSEARCH_PASSWORD_SECRET_NAME)]
        del host.files[secrets.secret_path(OPENSEARCH_TURN_SECRET_NAME)]
        self.assert_finishes_removal()

    def assert_finishes_removal(self) -> None:
        host = self.host
        before = len(host.calls)
        reads_before = len(host.reads)
        frontend_before = list(host.frontend.calls)
        running = host.running
        directories = dict(host.directories)
        del directories[host.paths.removing]
        code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        [row] = out.splitlines()
        self.assertIn(f"preconditions: ok — finished removing the old data root at {host.paths.removing}", row)
        self.assertEqual(host.calls[before:], [(["rm", "-rf", "--one-file-system", "--", str(host.paths.removing)], None)])
        self.assertEqual(host.reads[reads_before:], [host.site])
        self.assertEqual(host.directories, directories)
        self.assertEqual(host.running, running)
        self.assertEqual(host.frontend.calls, frontend_before)

    def test_announcement_uses_site_and_clock_and_clears_once_before_the_summary(self) -> None:
        self.assert_announcement_lifecycle(rollback=False, stop_event="stop-old")

    def test_down_frontend_leaves_announcement_ok_and_opensearch_reseed_completes(self) -> None:
        host = self.host
        with patch.object(host.frontend, "handle", return_value=owui.Response(503, {})) as request:
            code, out, err = self.run_reseed()
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(request.call_count, 2)
        self.assertIn("announce: ok — lock held, announcement not shown yet", out)
        self.assertIn("clear: ok — lock released, banner left to the next announcements sync firing", out)
        self.assertIn("summary: ok — OpenSearch reseeded", out)
        self.assertTrue(host.running and host.restored)

    def test_interrupt_before_stop_leaves_the_live_root_untouched(self) -> None:
        for event, stage in (("job", "preconditions"), ("indices-old", "reading"), ("create-snapshot", "snapshot")):
            with self.subTest(stage=stage):
                self.host = host = FakeHost(self.root)
                host.interrupt_at = event
                detail = self.assert_interrupted(self.run_reseed(), stage, clear=False, rollback_fix=False)
                self.assertIn("nothing changed", detail)
                self.assertEqual(host.directories[host.paths.data], host.original)
                self.assertTrue(host.running)
                self.assertNotIn("stop-old", host.events)
                self.assertEqual(host.frontend.calls, [])

        self.host = host = FakeHost(self.root)
        detail = self.assert_interrupted(self.interrupt_at_row("announce"), "announce", clear=True, rollback_fix=False)
        self.assertIn("nothing changed", detail)
        self.assertNotIn("stop-old", host.events)
        self.assertTrue(host.running)
        self.assertEqual(host.directories[host.paths.data], host.original)

    def test_interrupt_while_taking_engine_lock_releases_the_corpus_and_backup_locks(self) -> None:
        host = self.host
        take_lock = host.take_lock

        def interrupt(path: PathLike, record: str) -> str | None:
            if os.fspath(path) == backuplock.ENGINE_LOCK.path:
                raise KeyboardInterrupt
            return take_lock(path, record)

        with patch.object(host, "take_lock", side_effect=interrupt):
            self.assert_interrupted(self.run_reseed(), "preconditions", clear=False, rollback_fix=False)
        self.assertEqual(host.releases, [backuplock.BACKUP_LOCK.path, backuplock.CORPUS_LOCK.path])
        self.assertEqual(host.events, [])

    def test_interrupt_at_stop_or_before_swap_rename_restarts_the_untouched_store(self) -> None:
        for event, stage in (("stop-old", "stop"), ("swap-rename", "swap")):
            with self.subTest(stage=stage):
                self.host = host = FakeHost(self.root)
                host.interrupt_at = event
                detail = self.assert_interrupted(self.run_reseed(), stage, clear=True, rollback_fix=False)
                self.assertIn("restarted on its untouched root", detail)
                self.assertEqual(host.started_roots, [host.original])
                self.assertEqual(host.directories[host.paths.data], host.original)
                self.assertNotIn(host.paths.aside, host.directories)
                self.assertTrue(host.running)

    def test_interrupt_after_swap_rename_stops_new_store_and_keeps_aside(self) -> None:
        for event, stage in (
            ("swap-rename", "swap"), ("start-new", "start"), ("restore", "recover"),
            ("reader", "compare"), ("remove-rename", "remove"),
        ):
            with self.subTest(stage=stage):
                self.host = host = FakeHost(self.root)
                if event == "swap-rename":
                    host.interrupt_after_rename = event
                else:
                    host.interrupt_at = event
                detail = self.assert_interrupted(self.run_reseed(), stage, clear=True, rollback_fix=True)
                self.assertIn(f"kept the old data root at {host.paths.aside}", detail)
                self.assertIn("new store is stopped", detail)
                self.assertFalse(host.running)
                self.assertEqual(host.directories[host.paths.aside], host.original)
                self.assertNotIn(host.paths.removing, host.directories)
                self.assertEqual(host.events[-1], "stop-new")

    def test_interrupt_at_removal_cutoff_or_in_deletion_keeps_verified_store_running(self) -> None:
        for after_rename in (False, True):
            with self.subTest(after_rename=after_rename):
                self.host = host = FakeHost(self.root)
                if after_rename:
                    host.interrupt_after_rename = "remove-rename"
                else:
                    host.interrupt_at = "rm"
                detail = self.assert_interrupted(self.run_reseed(), "remove", clear=True, rollback_fix=False)
                self.assertIn("reseed complete, OpenSearch remains running", detail)
                self.assertNotIn("stop-new", host.events)
                self.assertTrue(host.running and host.restored)
                self.assertEqual(host.directories[host.paths.removing], host.original)
                self.assertNotIn(host.paths.aside, host.directories)
                self.assert_finishes_removal()

    def test_interrupt_at_summary_leaves_the_verified_store_running(self) -> None:
        host = self.host
        detail = self.assert_interrupted(self.interrupt_at_row("summary"), "summary", clear=True, rollback_fix=False)
        self.assertIn("reseed complete, OpenSearch remains running", detail)
        self.assertNotIn("stop-new", host.events)
        self.assertTrue(host.running and host.restored)
        self.assertNotIn(host.paths.removing, host.directories)

    def test_a_row_that_cannot_be_written_after_the_swap_still_stops_the_new_store(self) -> None:
        host = self.host
        print_stage = report.print_stage

        def broken(row: report.StageResult) -> None:
            if row.name == "start" and row.ok:
                raise BrokenPipeError
            print_stage(row)

        with patch.object(report, "print_stage", side_effect=broken):
            code, out, err = self.run_reseed()
        self.assertEqual((code, err), (1, ""), out)
        [row] = [line for line in out.splitlines() if ": refuse — " in line]
        detail, _, fix = row.partition(" Fix: ")
        self.assertTrue(detail.startswith("start: refuse — stopped by BrokenPipeError"), out)
        self.assertIn("new store is stopped", detail)
        self.assertIn(report.command("index reseed --rollback"), fix)
        self.assertFalse(host.running)
        self.assertEqual(host.directories[host.paths.aside], host.original)
        self.assertNotIn("restore", host.events)

    def test_a_closed_output_still_names_the_rollback_on_stderr(self) -> None:
        host = self.host
        print_stage = report.print_stage
        closed = False

        def broken(row: report.StageResult) -> None:
            nonlocal closed
            closed = closed or (row.name == "start" and row.ok)
            if closed:
                raise BrokenPipeError
            print_stage(row)

        with patch.object(report, "print_stage", side_effect=broken):
            code, out, err = self.run_reseed()
        self.assertEqual(code, 1, out + err)
        self.assertNotIn(": refuse — ", out)
        self.assertNotIn("clear:", out)
        self.assertIn("start: stopped by BrokenPipeError", err)
        self.assertIn("clear: cleared", err)
        self.assertIn(report.command("index reseed --rollback"), err)
        self.assertFalse(host.running)

    def test_interrupt_during_clear_still_reconciles_the_banner(self) -> None:
        detail = self.assert_interrupted(self.interrupt_during_clear(), "clear", clear=True, rollback_fix=False)
        self.assertIn("reseed complete, OpenSearch remains running", detail)
        self.assertTrue(self.host.running and self.host.restored)
        self.assertNotIn("stop-new", self.host.events)


class RollbackReseed(ReseedTestCase):
    def seed(self, *, aside: bool = True, live: bool = True, discard: bool = False) -> None:
        self.host = host = FakeHost(self.root)
        host.running = False
        del host.files[secrets.secret_path(OPENSEARCH_TURN_SECRET_NAME)]
        original = host.directories.pop(host.paths.data)
        if aside:
            host.directories[host.paths.aside] = original
        if live:
            host.directories[host.paths.data] = replace(original, inode=41) if aside else original
            host.active_inode = host.directories[host.paths.data].inode
        if discard:
            host.directories[host.paths.discard] = replace(original, inode=43)

    def test_rollback_waits_for_the_switch_before_store_reads_and_completes(self) -> None:
        self.seed()
        self.host.switch_running = True
        self.host.binding_jobs = 1
        code, out, err = self.run_reseed(rollback=True)
        self.assertEqual((code, err), (0, ""), out)
        self.assertFalse(self.host.switch_running)
        self.assertNotIn("binding-jobs", self.host.events)

    def assert_completed(self, stages: tuple[str, ...], inventory: Inventory, *, since: int = 0) -> None:
        host = self.host
        code, out, err = self.run_reseed(rollback=True)
        self.assertEqual((code, err), (0, ""), out)
        rows = out.splitlines()
        self.assertEqual([row.split(":", 1)[0] for row in rows[:-1]], list(stages))
        self.assertTrue(all(": ok — " in row for row in rows[:-1]), out)
        self.assertEqual(rows[-1], report.next_step("index reseed"))
        verify = next(row for row in rows if row.startswith("verify: "))
        self.assertIn("service user signed in", verify)
        for name, count in inventory.counts.items():
            self.assertIn(f"{name} ({count} documents)", verify)
        for alias, names in inventory.aliases.items():
            self.assertIn(f"{alias} -> {', '.join(sorted(names))}", verify)
        events = host.events[since:]
        alias_event = "aliases-old" if host.active_inode == host.original.inode else "aliases-new"
        alias_read, removed = events.index(alias_event), events.index("rm")
        self.assertLess(alias_read, removed)
        first_action = next(
            index for index, event in enumerate(events) if event.startswith(("stop-", "start-", "restart-"))
        )
        markers = {host.paths.aside, host.paths.discard}
        for entries in host.event_directories[since + first_action:since + removed + 1]:
            self.assertTrue(markers & entries, events)
        for entries in host.event_directories[since + alias_read:since + removed + 1]:
            self.assertIn(host.paths.discard, entries)
        self.assertTrue(host.running)
        self.assertEqual(set(host.directories), {self.root, host.paths.data})
        self.assertNotIn(secrets.secret_path(OPENSEARCH_TURN_SECRET_NAME), host.reads)
        self.assertNotIn(("GET", OPENSEARCH_AUTHINFO_PATH), host.requests)

    def assert_refused(self, stage: str, problem: str) -> str:
        code, out, err = self.run_reseed(rollback=True)
        self.assertEqual((code, err), (1, ""), out)
        rows = out.splitlines()
        if stage not in ("preconditions", "announce", "clear", "summary"):
            self.assertTrue(rows.pop().startswith("clear: ok — "), out)
        else:
            self.assertNotIn("clear: ", out)
        detail, _, fix = rows[-1].partition(" Fix: ")
        self.assertTrue(detail.startswith(f"{stage}: refuse — "), detail)
        self.assertIn(problem, detail)
        self.assertIn(report.command("index reseed --rollback"), fix)
        self.assertNotIn(report.NEXT_LABEL, out)
        return detail

    def test_rollback_requires_root_site_all_locks_idle_queue_and_declared_service(self) -> None:
        self.seed()
        self.host.euid = 42
        code, out, err = self.run_reseed(rollback=True)
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(
            err,
            "gideon index reseed: root privileges are required. "
            "Fix: Run python3 -m gideon index reseed --rollback as root, for example with sudo.\n",
        )
        self.assertEqual(self.host.reads, [])

        for unavailable in ("site", "corpus", "backup", "engine", "job", "service"):
            with self.subTest(unavailable=unavailable):
                self.seed()
                host = self.host
                if unavailable == "site":
                    del host.files[host.site]
                    problem = "site file is missing"
                elif unavailable == "job":
                    host.job = 73
                    problem = "index job 73 is queued or running"
                elif unavailable == "service":
                    host.files[host.compose] = "services: {}\n"
                    problem = "declares no OpenSearch service"
                else:
                    lock = next(item for item in LOCKS if item.noun == unavailable)
                    host.locks[lock.path] = backuplock.Record("fictitious lock holder", os.getpid() + 1, NOW).to_json()
                    problem = f"the {lock.noun} lock is held"
                before = dict(host.directories)
                self.assert_refused("preconditions", problem)
                self.assertEqual(host.directories, before)
                self.assertIn(host.events, ([], ["job"]))

    def test_live_and_aside_roll_back_even_when_service_is_stopped_or_unhealthy(self) -> None:
        for running, health in ((True, "healthy"), (False, ""), (True, "unhealthy")):
            with self.subTest(running=running, health=health):
                self.seed()
                host = self.host
                host.running, host.health = running, health
                self.assert_completed(ROLLBACK_STAGES, host.original_inventory)
                self.assertEqual(host.events[:3], ["job", "stat", "stop-new"])
                self.assertEqual(host.events.count("ps-old"), 2)
                before, after = (host.events.index(event) for event in ("discard-live", "restore-aside"))
                self.assertLess(before, after)
                self.assertEqual(host.events[before + 1], f"sync:{self.root}")
                self.assertEqual(host.events[after + 1], f"sync:{self.root}")
                self.assertEqual(host.started_roots, [host.original])
                self.assertEqual(host.directories[host.paths.data], host.original)

    def test_aside_alone_creates_a_marker_before_the_move_and_resumes_after_failed_start(self) -> None:
        self.seed(live=False)
        host = self.host
        host.failures["restart-old"] = 1
        self.assert_refused("start", "fictitious restart-old error")
        marker = host.events.index("make-marker")
        moved = host.events.index("restore-aside")
        self.assertLess(marker, moved)
        self.assertIn(host.paths.discard, host.event_directories[moved])
        self.assertEqual(host.directories[host.paths.data], host.original)
        self.assertEqual(set(host.directories), {self.root, host.paths.data, host.paths.discard})

        del host.failures["restart-old"]
        since = len(host.events)
        self.assert_completed(RESUMED_ROLLBACK_STAGES, host.original_inventory, since=since)
        self.assertEqual(host.events[since:since + 2], ["job", "restart-old"])

    def test_aside_alone_with_no_private_staging_parent_refuses_before_the_stop(self) -> None:
        self.seed(live=False)
        host = self.host
        host.staging = "fictitious staging parent is writable by a group or other accounts"
        before = dict(host.directories)
        self.assert_refused("preconditions", "a new data root cannot be prepared")
        self.assertEqual(host.directories, before)
        self.assertNotIn("make-marker", host.events)
        self.assertFalse(any(event.startswith("stop") for event in host.events))

    def test_kill_after_first_rename_resumes_the_second_rename_with_no_live_root(self) -> None:
        self.seed()
        host = self.host
        discarded = host.directories[host.paths.data]
        host.kill_after = "discard-live"
        with self.assertRaises(SimulatedKill):
            self.run_reseed(rollback=True)
        self.assertNotIn(host.paths.data, host.directories)
        self.assertEqual(host.directories[host.paths.aside], host.original)
        self.assertEqual(host.directories[host.paths.discard], discarded)
        self.assertEqual(host.locks, {})

        since = len(host.events)
        self.assert_completed(ROLLBACK_STAGES, host.original_inventory, since=since)
        self.assertIn("restore-aside", host.events[since:])
        self.assertNotIn("discard-live", host.events[since:])
        self.assertNotIn("make-marker", host.events[since:])

    def test_kill_after_second_rename_resumes_at_start_with_discard_kept_until_verify(self) -> None:
        self.seed()
        host = self.host
        discarded = host.directories[host.paths.data]
        host.kill_after = "restore-aside"
        with self.assertRaises(SimulatedKill):
            self.run_reseed(rollback=True)
        self.assertNotIn(host.paths.aside, host.directories)
        self.assertEqual(host.directories[host.paths.data], host.original)
        self.assertEqual(host.directories[host.paths.discard], discarded)
        self.assertEqual(host.locks, {})

        since = len(host.events)
        self.assert_completed(RESUMED_ROLLBACK_STAGES, host.original_inventory, since=since)
        self.assertEqual(host.events[since:since + 2], ["job", "restart-old"])
        self.assertNotIn("restore-aside", host.events[since:])

    def test_nothing_to_roll_back_passes_with_or_without_live_root(self) -> None:
        for live, removing in ((True, False), (False, False), (True, True)):
            with self.subTest(live=live, removing=removing):
                self.seed(aside=False, live=live)
                host = self.host
                if removing:
                    host.directories[host.paths.removing] = replace(host.original, inode=47)
                before = dict(host.directories)
                code, out, err = self.run_reseed(rollback=True)
                self.assertEqual((code, err), (0, ""), out)
                [row] = out.splitlines()
                self.assertIn("nothing to roll back", row)
                self.assertEqual(host.events, ["job"])
                self.assertEqual(host.directories, before)
                self.assertEqual(host.frontend.calls, [])

    def test_unmade_states_refuse_with_every_path_named_and_no_changes(self) -> None:
        for aside, live, removing in ((True, True, False), (False, False, False), (False, True, True)):
            with self.subTest(aside=aside, live=live, removing=removing):
                self.seed(aside=aside, live=live, discard=True)
                host = self.host
                if removing:
                    host.directories[host.paths.removing] = replace(host.original, inode=47)
                before = dict(host.directories)
                detail = self.assert_refused("preconditions", "cannot roll back this combination")
                for path in (host.paths.aside, host.paths.data, host.paths.discard, host.paths.removing):
                    self.assertIn(f"{path} ({'present' if path in before else 'absent'})", detail)
                self.assertEqual(host.events, ["job"])
                self.assertEqual(host.directories, before)

    def test_foreign_aside_directory_refuses_before_stop_or_rename(self) -> None:
        self.seed()
        host = self.host
        host.directories[host.paths.aside] = replace(host.original, gid=host.original.gid + 1)
        before = dict(host.directories)
        self.assert_refused("preconditions", f"{host.paths.aside} does not match the OpenSearch data root layout")
        self.assertEqual(host.events, ["job", "stat"])
        self.assertEqual(host.directories, before)

    def test_verification_refusal_keeps_discard_after_old_root_is_back(self) -> None:
        self.seed()
        host = self.host
        host.failures["aliases-old"] = 7
        self.assert_refused("verify", "fictitious aliases-old error")
        self.assertEqual(host.directories[host.paths.data], host.original)
        self.assertNotIn(host.paths.aside, host.directories)
        self.assertIn(host.paths.discard, host.directories)
        self.assertNotIn("rm", host.events)

    def test_after_a_restore_over_discard_alone_rollback_preserves_the_restored_live_root(self) -> None:
        self.seed(aside=False, discard=True)
        host = self.host
        restored = replace(host.original, inode=53)
        host.directories[host.paths.data] = restored
        host.recovered_inventory = Inventory(
            {"fictitious-restored": 317}, {"fictitious-restored": 13},
            {"fictitious-restored-alias": ("fictitious-restored",)},
        )
        host.restored = True
        host.running = True
        self.assert_completed(RESUMED_ROLLBACK_STAGES, host.recovered_inventory)
        self.assertEqual(host.directories[host.paths.data], restored)
        self.assertEqual(host.started_roots, [restored])
        self.assertEqual(host.events, ["job", "start-new", "ps-new", "ps-new", "indices-new", "count-new", "aliases-new", "rm"])

    def test_rollback_announces_before_stopping_and_clears_once_on_success(self) -> None:
        self.seed()
        self.assert_announcement_lifecycle(rollback=True, stop_event="stop-new")

    def test_rollback_clears_on_stop_swap_and_removal_refusals(self) -> None:
        for event, stage in (("stop-new", "stop"), ("restore-aside", "swap"), ("rm", "remove")):
            with self.subTest(stage=stage):
                self.seed()
                host = self.host
                host.failures[event] = 7
                self.assert_refused(stage, f"fictitious {event} error")
                self.assertTrue({host.paths.aside, host.paths.discard} & host.directories.keys())

    def test_rollback_interrupts_report_remaining_paths_and_keep_markers(self) -> None:
        for event, stage, after_rename in (
            ("job", "preconditions", False),
            ("stop-new", "stop", False),
            ("discard-live", "swap", True),
            ("restore-aside", "swap", True),
            ("restart-old", "start", False),
            ("aliases-old", "verify", False),
            ("rm", "remove", False),
        ):
            with self.subTest(event=event):
                self.seed()
                host = self.host
                if after_rename:
                    host.interrupt_after_rename = event
                else:
                    host.interrupt_at = event
                detail = self.assert_interrupted(
                    self.run_reseed(rollback=True), stage, clear=stage != "preconditions", rollback_fix=True,
                )
                self.assertIn("paths left:", detail)
                for path in (host.paths.aside, host.paths.data, host.paths.discard, host.paths.removing):
                    self.assertIn(f"{path} ({'present' if path in host.directories else 'absent'})", detail)
                self.assertTrue({host.paths.aside, host.paths.discard} & host.directories.keys())
                if after_rename:
                    self.assertIn(host.paths.discard, host.directories)
                    self.assertEqual(host.paths.aside in host.directories, event == "discard-live")
                    self.assertEqual(host.paths.data in host.directories, event == "restore-aside")
                self.assertEqual(host.events.count("rm"), int(stage == "remove"))

    def test_interrupt_at_rollback_announce_clears_without_stopping_or_renaming(self) -> None:
        self.seed()
        host = self.host
        before = dict(host.directories)
        self.assert_interrupted(self.interrupt_at_row("announce", rollback=True), "announce", clear=True, rollback_fix=True)
        self.assertEqual(host.events, ["job", "stat"])
        self.assertEqual(host.directories, before)

    def test_interrupt_at_rollback_summary_neither_removes_again_nor_leaves_a_banner(self) -> None:
        self.seed()
        host = self.host
        detail = self.assert_interrupted(self.interrupt_at_row("summary", rollback=True), "summary", clear=True, rollback_fix=True)
        self.assertIn(f"{host.paths.data} (present)", detail)
        self.assertIn(f"{host.paths.discard} (absent)", detail)
        self.assertEqual(host.events.count("rm"), 1)
        self.assertTrue(host.running)

    def test_interrupt_during_rollback_clear_preserves_the_live_root(self) -> None:
        self.seed()
        host = self.host
        detail = self.assert_interrupted(
            self.interrupt_during_clear(rollback=True), "clear", clear=True, rollback_fix=True,
        )
        self.assertIn(f"{host.paths.data} (present)", detail)
        self.assertIn(f"{host.paths.discard} (absent)", detail)
        self.assertEqual(host.directories[host.paths.data], host.original)
        self.assertEqual(host.events.count("rm"), 1)


class RealRootCreation(unittest.TestCase):
    """The real host's new root over a temporary directory this account owns."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.root.chmod(0o700)
        self.shared = self.root / "fictitious-shared"
        self.shared.mkdir(mode=0o777)
        self.path = self.shared / "fictitious-store"
        self.staging = self.root / ".fictitious-store.new"
        self.ids = (os.getuid(), os.getgid())

    def make(self, mode: int = 0o750) -> None:
        reseed.RealReseedHost().make_owned_directory(self.path, *self.ids, mode)

    def test_the_root_is_prepared_in_the_private_parent_then_published(self) -> None:
        real_rename = os.rename
        seen: list[tuple[int, int]] = []

        def publish(source: PathLike, target: PathLike) -> None:
            facts = os.lstat(source)
            seen.append((Path(source).parent == self.root, stat.S_IMODE(facts.st_mode)))
            real_rename(source, target)

        with patch.object(os, "rename", side_effect=publish):
            self.make()
        self.assertEqual(seen, [(True, 0o750)])
        facts = os.lstat(self.path)
        self.assertTrue(stat.S_ISDIR(facts.st_mode))
        self.assertEqual((facts.st_uid, facts.st_gid, stat.S_IMODE(facts.st_mode)), (*self.ids, 0o750))
        self.assertFalse(os.path.lexists(self.staging))

    def test_a_shared_parent_one_level_up_is_refused_before_anything_is_made(self) -> None:
        self.root.chmod(0o770)
        with self.assertRaises(PermissionError):
            self.make()
        self.assertEqual(os.listdir(self.root), [self.shared.name])

    def test_a_link_at_the_path_is_never_followed(self) -> None:
        target = self.root / "fictitious-target"
        target.mkdir(mode=0o755)
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            self.make()
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)
        self.assertTrue(self.path.is_symlink())

    def test_an_occupied_path_is_refused_and_an_empty_one_replaced(self) -> None:
        self.path.mkdir()
        (self.path / "fictitious-entry").touch()
        with self.assertRaises(OSError):
            self.make()
        self.assertTrue((self.path / "fictitious-entry").exists())

        (self.path / "fictitious-entry").unlink()
        self.make()
        self.assertEqual(stat.S_IMODE(os.lstat(self.path).st_mode), 0o750)

    def test_a_left_staging_directory_is_cleared_first(self) -> None:
        self.staging.mkdir()
        self.make()
        self.assertTrue(self.path.is_dir())
        self.assertFalse(os.path.lexists(self.staging))


class Imports(unittest.TestCase):
    def test_module_imports_no_evaluation_or_worker_implementation_at_any_depth(self) -> None:
        path = Path(reseed.__file__)
        tree = ast.parse(path.read_text(), filename=str(path))
        forbidden = ("gideon.evaluation", "gideon.worker")
        imports = [name for node in iter_imports(tree, module_level_only=False) for name in absolute_targets(node, path)]
        self.assertEqual([name for name in imports if any(name == base or name.startswith(base + ".") for base in forbidden)], [])
