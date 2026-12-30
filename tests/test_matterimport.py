"""A folder import through the pinned walk and a scripted Postgres child."""

import argparse
import hashlib
import io
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
import unittest
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_importwalk import FakeWalkHost, item
from test_users_reconcile import ADMIN_KEY, SITE, FakeClient, FakeHost, Frontend, files

from gideon.host import (
    audit,
    backuplock,
    cas,
    importwalk,
    keptturns,
    matterimport,
    owui,
    report,
    stack,
    stores,
    users,
)
from gideon.host.index import reserve
from gideon.host.report import Problem
from gideon.host.sysio import PathLike, WalkDirectory, WalkEntry

RENDERED = "/invented/rendered"
HOME = Path("/invented/fixture-incoming")
MATTER = "fictional-matter"
NAME = "2099-08-17-03"
PRIVATE = "fictional-private"
STANDING = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class Knowledge(Frontend):
    def __init__(self, events: list[str]) -> None:
        super().__init__([], [{"id": MATTER, "name": PRIVATE, "user_id": "fixture-owner"}])
        self.events = events
        self.fail_read = False

    def handle(self, method: str, path: str, body: object | None, credential: str | None) -> owui.Response:
        if path == "/ready":
            if not self.events or self.events[-1] != "ready":
                self.events.append("ready")
        else:
            assert method == "GET" and path.startswith("/api/v1/knowledge/")
            assert credential == ADMIN_KEY
            if self.events[-1] != "knowledge":
                self.events.append("knowledge")
            if self.fail_read:
                raise OSError(PRIVATE)
        return super().handle(method, path, body, credential)


class ImportHost(FakeWalkHost):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []
        self.front = Knowledge(self.events)
        self.setup = FakeHost({}, files())
        self.missing: Path | None = None
        self.audit_sql: list[str] = []
        self.audit_rc = 0

    def client(self, *, api_key: str | None = None, token: str | None = None) -> owui.Client:
        return FakeClient(self.front, api_key=api_key, token=token)

    def geteuid(self) -> int:
        self.events.append("root")
        return self.setup.geteuid()

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        self.events.append("site" if str(path) == SITE else "key")
        return self.setup.read_text(path, encoding=encoding)

    def lstat(self, path: PathLike) -> os.stat_result:
        self.events.append("home" if path == HOME else "folder")
        if path == self.missing:
            raise FileNotFoundError(PRIVATE)
        return super().lstat(path)

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        if path == backuplock.LOCK_DIR:
            self.setup.mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
        else:
            super().mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def take_lock(self, path: PathLike, record: str) -> str | None:
        self.events.append("claim")
        return self.setup.take_lock(path, record)

    def release_lock(self, path: PathLike) -> None:
        assert not self.live and not self.files_open
        self.events.append("release")
        self.setup.release_lock(path)

    def open_directory(self, path: PathLike) -> WalkDirectory:
        assert path == HOME / NAME
        assert backuplock.IMPORT_LOCK.path in self.setup.guard.locks
        return self._pin(item(b"root", 1, mode=stat.S_IFDIR))


class Record:
    """Answer the one statement in each child, reading values from its bind line."""

    def __init__(self, host: ImportHost) -> None:
        self.host = host
        self.calls: list[str] = []
        self.argvs: list[tuple[str, ...]] = []
        self.batches: list[list[dict[str, Any]]] = []
        self.import_id: str | None = None
        self.sealed = False
        self.free = 10**12
        self.fail_write = ""
        self.replies: dict[str, str | Exception | subprocess.CompletedProcess[str]] = {}

    def run(self, argv: Sequence[str], *, input: str | None = None) -> subprocess.CompletedProcess[str]:
        if tuple(argv) == reserve.DATA_DF_ARGV:
            assert self.host.live and self.host.listed
            self.host.events.append("space")
            return subprocess.CompletedProcess(argv, 0, f"Size Avail\n{10**12} {self.free}\n", "")
        assert input is not None
        if argv == audit.audit_argv(RENDERED):
            event = "probe"
            if input != "SELECT 1;\n":
                assert backuplock.IMPORT_LOCK.path in self.host.setup.guard.locks
                event = "intent" if audit.set_variable("v_kind", matterimport.INTENT_KIND) in input else "applied"
            self.host.events.append(event)
            self.host.audit_sql.append(input)
            return subprocess.CompletedProcess(argv, 3 if self.fail_write == event else self.host.audit_rc, "", PRIVATE)
        self.argvs.append(tuple(argv))
        sql, bind, execute = input.removesuffix("\n").rsplit("\n", 2)
        assert bind.startswith("\\bind '") and bind.endswith("'") and execute == "\\g"
        data = json.loads(re.sub(r"\\\\|''", lambda match: match[0][0], bind[7:-1]))
        assert PRIVATE not in sql and NAME not in sql and MATTER not in sql
        assert keptturns.bind_script(sql, data) == input
        function = sql.split("public.import_")[1].split("(")[0]
        if function in ("find", "list") and backuplock.IMPORT_LOCK.path not in self.host.setup.guard.locks:
            self.host.events.append(function)
        elif function != "known" or self.import_id:
            holder = backuplock.parse(self.host.setup.guard.locks[backuplock.IMPORT_LOCK.path])
            assert holder and holder.command == report.command_name(matterimport.COMMAND_PATH)
            self.host.events.append(function)
        self.calls.append(function)
        if function in self.replies:
            reply = self.replies[function]
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, subprocess.CompletedProcess):
                return reply
            return subprocess.CompletedProcess(argv, 0, reply, "")
        if function == "find":
            assert data == [MATTER, NAME]
            stdout = "unknown|\n" if self.import_id is None else f"standing|{self.import_id}\n"
        elif function == "known":
            assert data == [self.import_id] and self.host.listed
            stdout = "".join(
                f"{row['path_key']}|{row['size']}|{row['mtime_ns']}\n"
                for batch in self.batches for row in batch
            )
        elif function == "begin":
            assert data[1:] == [MATTER, NAME]
            assert self.host.listed
            assert self.host.live
            status = "standing" if self.import_id else "begun"
            if self.import_id:
                assert self.import_id == data[0]
            self.import_id = data[0]
            stdout = f"{status}|{self.import_id}\n"
        elif function == "put":
            assert data[0] == self.import_id
            self.batches.append(data[1])
            self.sealed = False
            stdout = f"{len(data[1])}|0\n"
        elif function == "seal":
            assert data == [self.import_id]
            assert self.host.live
            self.sealed = True
            stdout = "\n"
        elif function == "counts":
            assert self.sealed and data == [self.import_id]
            reasons = Counter(row["reason"] for batch in self.batches for row in batch)
            stdout = "".join(
                json.dumps([files, "not read" if reason else "waiting", reason]) + "\n"
                for reason, files in reasons.items()
            )
        elif function == "list":
            assert data[0] == self.import_id and type(data[1]) is bool
            rows = sorted((row for batch in self.batches for row in batch), key=lambda row: row["path"])
            stdout = "".join(
                json.dumps([row["path"], NAME, "not read" if row["reason"] else "waiting", row["reason"]]) + "\n"
                for row in rows if data[1] or row["reason"]
            )
        else:
            raise AssertionError("unexpected child")
        return subprocess.CompletedProcess(argv, 0, stdout, "")


class MattersImport(unittest.TestCase):
    def setUp(self) -> None:
        self.host = ImportHost()
        self.record = Record(self.host)
        self.store = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.child = self.enterContext(patch.object(self.host, "run", side_effect=self.record.run))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))

    def tearDown(self) -> None:
        self.assertEqual(self.host.live, {})
        self.assertEqual(self.host.files_open, 0)
        for sql in self.host.audit_sql:
            self.assertNotIn(PRIVATE, sql)
            self.assertNotIn(str(HOME), sql)
        for value in ([call.args[0] for call in self.child.call_args_list], self.err.getvalue(), self.host.setup.guard.locks):
            self.assertNotIn(ADMIN_KEY, str(value))
            self.assertNotIn(PRIVATE, str(value))
            self.assertNotIn(str(HOME), str(value))
            self.assertNotIn(NAME, str(value))
        self.assertNotIn(ADMIN_KEY, self.out.getvalue())
        self.assertNotIn(str(HOME), self.out.getvalue())
        if "list" not in self.record.calls:
            self.assertNotIn(PRIVATE, self.out.getvalue())

    def invoke(self, matter_id: str = MATTER, name: str = NAME, *, mode: str | None = None, agent: bool = False) -> int:
        before = self.host.setup.guard.locks.copy()
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        code = matterimport.run_matters_import(
            argparse.Namespace(matter_id=matter_id, name=name, list=mode), in_session=lambda: agent,
            host=self.host, rendered_dir=RENDERED, store_root=self.store, import_home=HOME,
            client_factory=self.host.client, sleep=lambda _: None,
        )
        self.assertEqual({sig: signal.getsignal(sig) for sig in handlers}, handlers)
        self.assertEqual(self.host.setup.guard.locks, before)
        return code

    def test_free_space_refuses_before_intent_and_exact_fit_can_claim_the_name(self) -> None:
        self.host.tree[1] = [item(PRIVATE.encode(), 2, size=2), item(b"empty", 3, size=0)]
        self.host.contents[2] = (b"xy",)
        self.record.free = 1
        self.assertEqual(self.invoke(), 1)
        self.assertIn(reserve.RUNBOOK_ROW, self.err.getvalue())
        self.assertIsNone(self.record.import_id)
        self.assertEqual(self.record.calls, ["find"])
        self.assertEqual(self.host.audit_sql, ["SELECT 1;\n"])
        self.assertEqual(self.host.opened, [1])
        self.assertEqual(list(self.store.iterdir()), [])
        self.record.free = 2
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.host.consumed, [2])

    def test_failed_intent_leaves_name_unknown_and_failed_applied_reports_the_seal(self) -> None:
        self.record.fail_write = "intent"
        self.assertEqual(self.invoke(), 1)
        self.assertIsNone(self.record.import_id)
        self.assertEqual(self.record.calls, ["find"])
        self.assertIn(users.audit_fix(), self.err.getvalue())
        self.record.fail_write = "applied"
        self.assertEqual(self.invoke(), 1)
        self.assertTrue(self.record.sealed)
        self.assertIn("sealed", self.err.getvalue())

    def interrupt_file(self, inode: int, sig: signal.Signals) -> int:
        def pieces() -> Iterator[bytes]:
            self.assertEqual(self.host.events[-2:], ["intent", "begin"])
            yield b"x"
            signal.raise_signal(sig)
            yield b"y"

        with patch.object(self.host, "contents", {**self.host.contents, inode: pieces()}):
            return self.invoke()

    def test_stop_finishes_the_file_and_resume_only_reads_the_tail(self) -> None:
        self.host.tree[1] = [item(PRIVATE.encode(), 2, size=2), item(b"tail", 3)]
        self.host.contents[3] = (b"z",)
        self.assertEqual(self.interrupt_file(2, signal.SIGINT), 1)
        self.assertEqual(self.host.consumed, [2])
        self.assertEqual(self.record.calls, ["find", "begin", "put"])
        self.assertEqual(self.record.batches[0][0]["sha256"], hashlib.sha256(b"xy").hexdigest())
        self.assertFalse(self.record.sealed)
        self.assertEqual(len(self.host.audit_sql), 2)
        self.assertIn("1 walked, 1 read, 2 stored bytes", self.out.getvalue())
        self.assertIn("stopped", self.out.getvalue())
        self.assertIn("same command", self.out.getvalue())
        self.record.free = 1
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.host.consumed, [2, 3])
        self.assertTrue(self.record.sealed)
        self.assertIn("2 walked, 1 read, 1 stored bytes, 1 already listed", self.out.getvalue())

    def test_stop_during_the_enumeration_writes_nothing_and_leaves_the_name_unknown(self) -> None:
        self.host.tree[1] = [item(b"a", 2), item(b"b", 3, mode=stat.S_IFDIR)]
        self.host.tree[3] = [item(b"c", 4)]
        self.host.contents[2] = (b"a",)
        listing = self.host.list_directory

        def interrupted(directory: WalkDirectory, **options: Any) -> list[WalkEntry]:
            signal.raise_signal(signal.SIGINT)
            return listing(directory, **options)

        with patch.object(self.host, "list_directory", side_effect=interrupted) as listed:
            self.assertEqual(self.invoke(), 1)
        # The enumeration ends at the stop, so the nested directory is never listed.
        self.assertEqual(listed.call_count, 1)
        self.assertEqual(self.record.calls, ["find"])
        self.assertIsNone(self.record.import_id)
        self.assertEqual(self.host.audit_sql, ["SELECT 1;\n"])
        self.assertEqual(self.host.consumed, [])
        self.assertIn("stopped before any write", self.out.getvalue())

    def test_termination_in_an_extension_clears_the_seal_until_completion(self) -> None:
        self.host.tree[1] = [item(b"a", 2)]
        self.host.contents = {2: (b"a",), 4: (b"c",)}
        self.assertEqual(self.invoke(), 0)
        self.assertTrue(self.record.sealed)
        self.host.tree[1].extend([item(b"b", 3, size=2), item(b"c", 4)])
        self.assertEqual(self.interrupt_file(3, signal.SIGTERM), 1)
        self.assertFalse(self.record.sealed)
        self.assertEqual(self.host.events[-3:], ["begin", "put", "release"])
        self.assertEqual(self.invoke(), 0)
        self.assertTrue(self.record.sealed)
        self.assertEqual(self.host.consumed, [2, 3, 4])

    def test_changed_size_or_time_leaves_each_original_row(self) -> None:
        self.host.tree[1] = [item(b"a", 2), item(b"b", 3)]
        self.host.contents = {2: (b"a",), 3: (b"b",)}
        self.assertEqual(self.invoke(), 0)
        self.host.tree[1][0] = item(b"a", 2, size=2)
        self.record.batches[0][1]["mtime_ns"] -= 1
        self.record.free = 0
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.host.consumed, [2, 3])
        self.assertEqual(len(self.record.batches), 1)
        self.assertIn("0 already listed, 2 changed", self.out.getvalue())
        self.assertIn("new production name", self.out.getvalue())

    def test_equal_shown_paths_have_two_rows_and_resume_by_their_own_keys(self) -> None:
        prefix = b"x" * importwalk.MAX_PATH_CHARS
        self.host.tree[1] = [item(prefix + b"a", 2), item(prefix + b"b", 3)]
        self.assertEqual(self.invoke(), 0)
        first, second = self.record.batches[0]
        self.assertEqual(first["path"], second["path"])
        self.assertNotEqual(first["path_key"], second["path_key"])
        self.assertEqual(self.invoke(), 0)
        self.assertIn("2 already listed", self.out.getvalue())
        self.assertEqual(self.host.opened, [1, 1])
        self.assertEqual(len(self.record.batches), 1)

    def test_plain_progress_at_each_thousand_and_live_totals(self) -> None:
        interval = matterimport.PROGRESS_FILES
        self.host.tree[1] = [item(f"{PRIVATE}{i}".encode(), i + 2, size=0) for i in range(2 * interval)]
        self.host.tree[1].insert(0, item(b"a", 2 * interval + 2))
        self.host.contents[2 * interval + 2] = (b"x",)
        self.assertEqual(self.invoke(), 0)
        total = len(self.host.tree[1])
        lines = [line for line in self.out.getvalue().splitlines() if line.startswith("Progress")]
        self.assertEqual(lines, [f"Progress: {i}/{total} files, 1/1 bytes" for i in (interval, 2 * interval)])
        with patch.object(self.out, "isatty", return_value=True):
            self.assertEqual(self.invoke(), 0)
        self.assertIn(f"\rProgress: {total}/{total} files, 0/0 bytes\n", self.out.getvalue())

    def test_full_batches_then_tail_then_seal_with_only_the_record_role_in_argv(self) -> None:
        size = matterimport.BATCH_SIZE
        data = b"invented shared contents"
        for number in reversed(range(2 * size)):
            name = f"{PRIVATE}-'{number:06d}\\é".encode()
            self.host.tree[1].append(item(name, number + 2, size=len(data)))
            self.host.contents[number + 2] = (data,)
        self.host.tree[1].append(item(b"zz-empty", 2 * size + 2, size=0))
        self.assertEqual(self.invoke(), 0, self.err.getvalue())
        self.assertEqual(self.record.calls, ["find", "begin", "put", "put", "put", "seal", "counts"])
        self.assertEqual(self.host.events, [
            "root", "site", "key", "ready", "knowledge", "home", "folder", "probe", "claim",
            "find", "space", "intent", *self.record.calls[1:-1], "applied", "counts", "release",
        ])
        self.assertEqual([len(batch) for batch in self.record.batches], [size, size, 1])
        role, = (spec for spec in stores.ROLE_SPECS if any("public.import_find(" in signature for signature in spec.functions))
        self.assertEqual(role.name, matterimport.IMPORT_ROLE)
        command = keptturns.psql_argv(RENDERED, role.name, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate")
        # The record's child sits outside the terminal's foreground group, so an interrupt spares its batch.
        self.assertEqual(self.record.argvs, [("setsid", "--wait", *command)] * len(self.record.calls))
        rows = [row for batch in self.record.batches for row in batch]
        sources = sorted(self.host.tree[1], key=lambda entry: entry.name)
        for source, row in zip(sources, rows, strict=True):
            self.assertEqual(row, {
                "path_key": hashlib.sha256(source.name).hexdigest(), "path": source.name.decode(),
                "size": source.stat.st_size, "mtime_ns": source.stat.st_mtime_ns,
                "sha256": hashlib.sha256(data).hexdigest() if source.stat.st_size else None,
                "reason": None if source.stat.st_size else "empty",
            })
        self.assertEqual(self.host.consumed, [source.stat.st_ino for source in sources if source.stat.st_size])
        self.assertEqual(self.err.getvalue(), "")
        assert self.record.import_id is not None
        self.assertEqual(str(uuid.UUID(self.record.import_id)), self.record.import_id)
        stored = sum(source.stat.st_size for source in sources)
        _, intent, applied = self.host.audit_sql
        common = {"import_id": self.record.import_id, "name": NAME}
        run = next(line for line in intent.splitlines() if line.startswith("\\set v_run_id "))
        uuid.UUID(run.split("'")[1])
        for sql, kind, detail in (
            (intent, matterimport.INTENT_KIND, {"files_to_read": len(rows) - 1, "bytes_to_read": stored}),
            (applied, matterimport.APPLIED_KIND, {
                "walked": len(rows), "read": len(rows) - 1, "stored_bytes": stored,
                "already_listed": 0, "changed": 0, "not_read": {"empty": 1},
            }),
        ):
            self.assertIn(run, sql)
            self.assertIn(audit.set_variable("v_kind", kind), sql)
            self.assertIn(audit.set_variable("v_kb", '{"' + MATTER + '"}'), sql)
            self.assertIn(audit.set_variable("v_detail", json.dumps(common | detail, sort_keys=True)), sql)
        self.assertEqual(
            self.out.getvalue(),
            f"Import {self.record.import_id} for matter {MATTER}: {len(rows)} walked, {len(rows) - 1} read, "
            f"{stored} stored bytes, 0 already listed, 0 changed, 1 not read.\n"
            f"waiting: {len(rows) - 1}\nnot read (empty): 1\n"
            f"Next: {report.command(f'{matterimport.COMMAND_PATH} {MATTER} {NAME} --list')}\n",
        )

    def test_standing_name_uses_the_existing_id_and_empty_walk_seals(self) -> None:
        self.record.import_id = STANDING
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(self.record.calls, ["find", "known", "begin", "seal", "counts"])
        self.assertIn(STANDING, self.out.getvalue())
        self.assertIn("0 walked", self.out.getvalue())
        self.assertNotIn("Next:", self.out.getvalue())

    def test_default_session_check_precedes_the_find(self) -> None:
        args = argparse.Namespace(matter_id=MATTER, name=NAME, list="all")
        with patch.object(matterimport.agentsession, "in_agent_session", return_value=True) as active:
            self.assertEqual(matterimport.run_matters_import(args, host=self.host), 1)
        active.assert_called_once_with(self.host)
        self.child.assert_not_called()
        self.assertEqual(self.out.getvalue(), "")

    def test_no_refusals_prints_an_empty_list(self) -> None:
        self.record.import_id = STANDING
        self.record.batches = [[{"path": PRIVATE, "reason": None}]]
        self.assertEqual(self.invoke(mode="unread"), 0)
        self.assertEqual(self.out.getvalue(), "")

    def test_both_lists_refuse_non_root_and_agent_before_any_child(self) -> None:
        for mode in ("unread", "all"):
            self.host.setup.euid = 42
            self.assertEqual(self.invoke(mode=mode, agent=True), 1)
            self.assertIn("root", self.err.getvalue())
            self.host.setup.euid = 0
            self.assertEqual(self.invoke(mode=mode, agent=True), 1)
        self.assertEqual(self.err.getvalue().count("agent session cannot"), 2)
        self.assertEqual(self.host.events, ["root"] * 4)
        self.child.assert_not_called()
        self.assertEqual(self.out.getvalue(), "")

    def test_list_reads_the_record_only_and_preserves_equal_paths_and_separators(self) -> None:
        self.host.front.ready = False
        self.record.import_id = STANDING
        path = PRIVATE + "|é"
        self.record.batches = [[
            {"path": path, "reason": None}, {"path": path, "reason": "path"}, {"path": "z", "reason": "link"},
        ]]
        refused = f"{path}\t{NAME}\tnot read\tpath\nz\t{NAME}\tnot read\tlink\n"
        self.assertEqual(self.invoke(mode="unread"), 0)
        self.assertEqual(self.out.getvalue(), refused)
        self.out.seek(0)
        self.out.truncate()
        self.assertEqual(self.invoke(mode="all"), 0)
        self.assertEqual(self.out.getvalue(), f"{path}\t{NAME}\twaiting\t\n" + refused)
        self.assertEqual(self.host.events, ["root", "find", "list"] * 2)
        self.assertEqual(self.host.audit_sql, [])
        self.assertEqual(self.host.opened, [])
        self.assertEqual(self.err.getvalue(), "")

    def test_unknown_and_other_matter_refuse_without_listing(self) -> None:
        self.assertEqual(self.invoke(mode="unread"), 1)
        self.assertIn("unknown", self.err.getvalue())
        self.record.replies["find"] = "other-matter|fixture-other\n"
        self.assertEqual(self.invoke(mode="all"), 1)
        self.assertIn("fixture-other", self.err.getvalue())
        self.assertEqual(self.record.calls, ["find", "find"])
        self.assertEqual(self.out.getvalue(), "")

    def test_bad_list_tail_refuses_without_printing_the_first_path(self) -> None:
        self.record.import_id = STANDING
        row = json.dumps([PRIVATE, NAME, "not read", "deadline"])
        self.record.replies["list"] = row + "\n" + PRIVATE
        self.assertEqual(self.invoke(mode="unread"), 1)
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), self.err.getvalue())

    def test_closing_counts_include_document_failures_even_when_the_walk_refused_nothing(self) -> None:
        self.record.replies["counts"] = "".join(
            json.dumps([index, outcome, "deadline" if outcome == "not read" else None]) + "\n"
            for index, outcome in enumerate(matterimport.OUTCOMES, 1)
        )
        self.assertEqual(self.invoke(), 0)
        for index, outcome in enumerate(matterimport.OUTCOMES, 1):
            label = "not read (deadline)" if outcome == "not read" else outcome
            self.assertIn(f"\n{label}: {index}\n", self.out.getvalue())
        self.assertIn("Next:", self.out.getvalue())

    def test_invalid_counts_after_seal_refuse_without_echoing_the_reply(self) -> None:
        self.record.replies["counts"] = json.dumps([1, PRIVATE, None])
        self.assertEqual(self.invoke(), 1)
        self.assertTrue(self.record.sealed)
        self.assertEqual(self.out.getvalue(), "")
        self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), self.err.getvalue())

    def test_bad_shapes_refuse_before_a_child_or_a_walk(self) -> None:
        for key, name in (("session:fiction", NAME), (MATTER + "\n", NAME), (MATTER, NAME + "\n"), (MATTER, "../" + PRIVATE)):
            self.assertEqual(self.invoke(key, name), 1)
        self.assertEqual(self.record.calls, [])
        self.assertEqual(self.host.opened, [])
        self.assertEqual(list(self.store.iterdir()), [])
        self.assertEqual(self.err.getvalue().count("Fix:"), 4)
        self.assertEqual(self.host.events, [])
        self.assertIsNone(self.record.import_id)

    def test_each_refusal_stops_at_its_check_and_leaves_the_name_unknown(self) -> None:
        order = ["root", "site", "key", "ready", "knowledge", "home", "folder", "probe", "claim"]
        holder = backuplock.Record("gideon matters import", os.getpid() + 1, datetime(2035, 1, 1, tzinfo=UTC))
        lock = backuplock.IMPORT_LOCK
        for case, last, fix in (
            ("root", "root", report.root_fix(matterimport.COMMAND_PATH)),
            ("site", "site", "site file"),
            ("key", "key", users.admin_key_fix()),
            ("ready", "ready", users.frontend_fix()),
            ("listing", "knowledge", users.frontend_fix()),
            ("missing", "knowledge", "knowledge base id"),
            ("home", "home", cas.provision_fix()),
            ("folder", "folder", "production directory"),
            ("probe", "probe", users.audit_fix()),
            ("held", "claim", f"ps -p {holder.pid}"),
            ("nested", "claim", lock.wait_fix),
            ("lock error", "claim", "Repair access"),
        ):
            with self.subTest(case=case):
                self.host.events.clear()
                self.host.audit_sql.clear()
                self.host.setup = FakeHost({}, files())
                self.host.front = Knowledge(self.host.events)
                self.host.audit_rc = 0
                self.err.seek(0)
                self.err.truncate()
                guard = self.host.setup.guard
                match case:
                    case "root":
                        self.host.setup.euid = 42
                    case "site":
                        self.host.setup.files[SITE] = "broken: ["
                    case "key":
                        self.host.setup.files = files(admin_key=False)
                    case "ready":
                        self.host.front.ready = False
                    case "listing":
                        self.host.front.fail_read = True
                    case "missing":
                        self.host.front.knowledge[0]["id"] = "different-matter"
                    case "probe":
                        self.host.audit_rc = 3
                    case "held":
                        guard.locks[lock.path] = holder.to_json()
                    case "nested":
                        guard.locks[lock.path] = backuplock.Record(holder.command, os.getpid(), holder.started).to_json()
                    case "lock error":
                        guard.take_error = PermissionError("fixture lock")

                self.host.missing = {"home": HOME, "folder": HOME / NAME}.get(case)
                self.assertEqual(self.invoke(), 1)
                self.assertEqual(self.host.events, order[:order.index(last) + 1])
                self.assertEqual(self.host.audit_sql, ["SELECT 1;\n"] if last in ("probe", "claim") else [])
                self.assertEqual(guard.take_calls, [lock.path] if last == "claim" else [])
                self.assertEqual(self.record.calls, [])
                self.assertIsNone(self.record.import_id)
                self.assertEqual(self.host.opened, [])
                self.assertEqual(list(self.store.iterdir()), [])
                self.assertEqual(self.out.getvalue(), "")
                self.assertIn(fix, self.err.getvalue())
                if case == "held":
                    self.assertIn(holder.command, self.err.getvalue())
                    self.assertIn(holder.started.isoformat(), self.err.getvalue())

    def test_unexpected_exception_after_claim_releases_the_import_lock(self) -> None:
        self.record.replies["find"] = RuntimeError(PRIVATE)
        with self.assertRaises(RuntimeError):
            self.invoke()
        self.assertEqual(self.host.events[-3:], ["claim", "find", "release"])
        self.assertEqual(self.host.setup.guard.locks, {})

    def test_other_matter_keeps_the_name_and_refuses_before_open(self) -> None:
        self.record.replies["find"] = "other-matter|fictional-other\n"
        self.assertEqual(self.invoke(), 1)
        self.assertIn("fictional-other", self.err.getvalue())
        self.assertEqual(self.record.calls, ["find"])
        self.assertEqual(self.host.opened, [])

    def test_cannot_enumerate_never_claims_the_name(self) -> None:
        self.host.tree.clear()
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.record.calls, ["find"])

    def test_store_failure_stops_before_the_put_and_seal(self) -> None:
        self.host.tree[1] = [item(PRIVATE.encode(), 2)]
        self.store.rmdir()
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.record.calls, ["find", "begin"])
        self.assertIn(cas.provision_fix(), self.err.getvalue())

    def test_child_failures_have_one_fix_and_never_echo_the_diagnostic(self) -> None:
        logs = stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE)
        for state in ("42883", "42P01", "42704", "28000", "22023", ""):
            with self.subTest(state=state):
                stderr = f"psql:<stdin>:2: ERROR:  {state}\n{PRIVATE}" if state else f"{PRIVATE} 42883"
                self.record.replies["find"] = subprocess.CompletedProcess([], 3, "unknown|\n", stderr)
                self.err.truncate(0)
                self.err.seek(0)
                self.assertEqual(self.invoke(), 1)
                self.assertIn(logs if state in ("22023", "") else report.apply_fix(), self.err.getvalue())
                self.assertEqual(self.record.calls, ["find"])
                self.record.calls.clear()
        for failure in (OSError(PRIVATE), subprocess.SubprocessError(PRIVATE), UnicodeError(PRIVATE)):
            self.record.replies["find"] = failure
            self.err.truncate(0)
            self.err.seek(0)
            self.assertEqual(self.invoke(), 1)
            self.assertIn(logs, self.err.getvalue())
            self.assertEqual(self.record.calls, ["find"])
            self.record.calls.clear()

    def test_invalid_reply_at_each_write_stops_before_the_next_file_or_seal(self) -> None:
        self.host.tree[1] = [item(PRIVATE.encode(), 2), item(b"second", 3)]
        self.host.contents = {2: (b"x",), 3: (b"y",)}
        for function, reply, reads in (
            ("find", "standing|invalid\n", []), ("find", "unknown|\nunknown|\n", []),
            ("begin", f"begun|{STANDING}\n", []), ("begin", f"other-matter|{PRIVATE}\n", []),
            ("put", "0|0\n", [2]), ("put", "-1|2\n", [2]), ("seal", "", [2, 3]), ("seal", PRIVATE, [2, 3]),
        ):
            with self.subTest(function=function), patch.object(matterimport, "BATCH_SIZE", 1):
                self.record.replies = {function: reply}
                self.record.calls.clear()
                self.record.import_id = None
                self.host.opened.clear()
                self.host.consumed.clear()
                self.err.truncate(0)
                self.err.seek(0)
                self.assertEqual(self.invoke(), 1)
                self.assertEqual(self.record.calls[-1], function)
                self.assertEqual(self.host.consumed, reads)
                self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), self.err.getvalue())
                self.assertEqual(self.out.getvalue(), "")

    def test_known_rows_validate_the_key_and_both_numbers(self) -> None:
        key = hashlib.sha256(b"fictitious").hexdigest()
        record = matterimport._Record(self.host, RENDERED)
        self.record.replies["known"] = f"{key}|12|-9\n"
        self.assertEqual(record.known(STANDING), {key: (12, -9)})
        for malformed in (f"{key}|-1|0", f"{key}|1|0\n{key}|2|3", f"{PRIVATE}|1|2"):
            self.record.replies["known"] = malformed
            problem = record.known(STANDING)
            assert isinstance(problem, Problem)
            self.assertIn(stack.logs_fix(RENDERED, keptturns.POSTGRES_SERVICE), problem.fix)
            self.assertNotIn(PRIVATE, repr(problem))
