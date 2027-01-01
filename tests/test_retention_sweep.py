"""Retention selection, operational records, shared uploads, audit ordering, and refusals."""

import argparse
import contextlib
import io
import json
import os
import re
import stat
import subprocess
import unittest
import uuid
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from forms_harness import assert_logs_fix, command_form
from test_backuplock import LockFake

from gideon.host import (
    audit,
    backuplock,
    keptturns,
    owuifeedbackshapes,
    owuiturn,
    partitiondrops,
    report,
    retention,
    site,
)
from gideon.host.owui import Client, OwuiError, Response
from gideon.host.owuifeedbackshapes import FEEDBACK_IDS_ROUTE, FEEDBACK_LIST_ROUTE
from gideon.host.render.owui import (
    BREAK_GLASS,
    GENERAL_MODEL_ID,
    LEGAL_PIPE_ID,
    OWUI_DATA_DIR,
)
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.render.worker import METRICS_ROLE, WORKER_SERVICE_NAME
from gideon.host.stack import exec_argv
from gideon.host.sysio import Command, PathLike

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
SITE = "/etc/gideon/site.yaml"
RENDERED = "/etc/gideon/rendered"
PASSWORD_PATH = "/etc/gideon/secrets/gideon_admin_password"
PASSWORD = "fictitious-retention-password"
TOKEN = "fictitious-retention-session-token"
NOW = 2_000_000_000.875
DAY_SECONDS = 24 * 60 * 60
KEEPING_SINCE = int(NOW) - 365 * DAY_SECONDS
TITLE = "Fictitious private chat title"
FILENAME = "fictitious-private-upload.txt"
MESSAGE = "Fictitious private message body"
COMMENT = "Fictitious private feedback comment"
KB_NAME = "Fictitious private knowledge name"
# Deletable uploads reach the record, which accepts the frontend's UUIDv4 ids.
MESSAGE_UPLOAD, TOP_UPLOAD, SHARED_UPLOAD, FAILED_UPLOAD, NEXT_UPLOAD, UPLOAD = (
    str(uuid.UUID(int=number, version=4)) for number in range(1, 7)
)
ADMIN = "fixture-admin"
ALICE = "fixture-alice"
BOB = "fixture-bob"
AUDIT_PSQL = tuple(exec_argv(
    RENDERED, "postgres", "psql", "-U", "gideon_audit", "-d", "gideon",
    "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-",
))
CAPTURE_PSQL = tuple(exec_argv(
    RENDERED, keptturns.POSTGRES_SERVICE, "psql",
    "-X", "-q", "-U", keptturns.SUPERUSER, "-d", keptturns.FRONTEND_DATABASE,
    "-v", "ON_ERROR_STOP=1", "-tA", "-f", "-",
))
CAPTURE_WRITE_PSQL = tuple(exec_argv(
    RENDERED, keptturns.POSTGRES_SERVICE, "psql",
    "-X", "-q", "-U", keptturns.KEEPER_ROLE, "-d", keptturns.KEEPER_DATABASE,
    "-v", "ON_ERROR_STOP=1", "-tA", "--single-transaction", "-F", "|", "-f", "-",
))
EXITS_PSQL = tuple(keptturns.psql_argv(
    RENDERED, keptturns.KEEPER_ROLE, keptturns.KEEPER_DATABASE, "--single-transaction",
))
METRICS_PSQL = tuple(keptturns.psql_argv(
    RENDERED, METRICS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
))
RETENTION_PSQL = tuple(keptturns.psql_argv(
    RENDERED, partitiondrops.RETENTION_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
))


def files(interval: str = "7d", *, kept_turns: str | None = None) -> dict[str, str]:
    site_text = EXAMPLE.read_text() + f"\nretention:\n  chats: {interval}\n"
    if kept_turns is not None:
        site_text += f"  kept_turns: {kept_turns}\n"
    return {
        SITE: site_text,
        PASSWORD_PATH: PASSWORD + "\n",
    }


def tenant(
    chat_id: str, *uploads: str, owner: str = ALICE, ended_at: int | None = None, bindings: int = 0,
) -> dict[str, Any]:
    """One registry row with the uploads recorded on turns in its chat."""

    return {
        "chat_id": chat_id, "created_by": owner, "ended": ended_at is not None, "ended_at": ended_at,
        "bindings": bindings, "files": [{"id": identifier, "added_by": owner} for identifier in uploads],
    }


def bound_json(sql: str) -> Any:
    (bind,) = (line for line in sql.splitlines() if line.startswith("\\bind '"))
    assert bind.endswith("'")
    return json.loads(re.sub(r"\\\\|''", lambda match: match[0][0], bind[7:-1]))


def set_argument(line: str) -> tuple[str, str]:
    """Decode a quoted psql assignment for both the audit writer and the retention role."""

    _, key, literal = line.split(" ", 2)
    return key, literal[1:-1].replace("\\\\", "\\").replace("''", "'")


class FakeHost:
    def __init__(self, events: list[tuple[str, str]], file_contents: Mapping[str, str]) -> None:
        self.events = events
        self.guard = LockFake()
        self.files = dict(file_contents)
        self.euid = 0
        self.unreadable: set[str] = set()
        self.probe_rc = 0
        self.since: int | None = KEEPING_SINCE
        self.switch_rc = 0
        self.capture_read_rc = 0
        self.capture_rows: list[dict[str, object]] = []
        self.capture_write_replies: deque[tuple[int, str]] = deque()
        self.partition_rows: list[dict[str, object]] = [
            {"table": table, "partition": None, "kind": "p", "upper_bound": None}
            for table in partitiondrops.PARTITIONED_TABLES
        ]
        self.tenants: list[dict[str, Any]] = []
        self.session_replies: dict[str, deque[str | None]] = {}
        self.session_calls: list[tuple[str, dict[str, str]]] = []
        self.session_stderr = MESSAGE
        self.document_replies: dict[str, deque[str | None]] = {}
        self.document_calls: list[tuple[str, dict[str, str]]] = []
        self.document_stderr = MESSAGE
        self.partition_drop_replies: deque[str] = deque()
        self.archives_dir = Path(OWUI_DATA_DIR)
        self.archive_files: dict[str, os.stat_result] = {}
        self.archive_list_error: OSError | None = None
        self.archive_stat_errors: set[str] = set()
        self.archive_unlink_errors: set[str] = set()
        self.kept_rows: dict[str, int] = {}
        self.kept_chats: dict[str, str | None] = {}
        self.kept_marks: dict[str, set[str]] = {"rating_swept_at": set(), "chat_swept_at": set()}
        self.exits_rc = 0
        self.metrics_rc = 0
        self.fail_writes: set[int] = set()
        self.writes = 0
        self.audit_sql: list[str] = []
        self.committed_sql: list[str] = []
        self.calls: list[tuple[str, ...]] = []

    def add_unreadable_marker(self, feedback_id: str, updated_at: int) -> None:
        self.capture_rows.append({
            owuifeedbackshapes.ID_KEY: feedback_id,
            owuifeedbackshapes.UNREADABLE_KEY: True,
            owuifeedbackshapes.UPDATED_AT_KEY: updated_at,
        })

    def add_capture_row(
        self, feedback_id: str, updated_at: int, *, rating: object = 1,
        chat_id: str | None = None, chat_present: bool | None = None,
    ) -> None:
        self.capture_rows.append({
            owuifeedbackshapes.ID_KEY: feedback_id,
            owuifeedbackshapes.MODEL_ID_KEY: LEGAL_PIPE_ID,
            owuifeedbackshapes.RATING_KEY: rating,
            owuifeedbackshapes.CREATED_AT_KEY: updated_at,
            owuifeedbackshapes.UPDATED_AT_KEY: updated_at,
            owuifeedbackshapes.CHAT_ID_KEY: chat_id,
            owuifeedbackshapes.CHAT_PRESENT_KEY: chat_present,
            owuifeedbackshapes.QUESTION_KEY: "A fictitious question about a paper moon?",
            owuifeedbackshapes.ANSWER_KEY: "A fictitious answer about a cardboard sky.",
        })

    def _drop_copies(self, ids: list[str]) -> None:
        for rating_id in ids:
            del self.kept_rows[rating_id]
            self.kept_chats.pop(rating_id, None)
            for marks in self.kept_marks.values():
                marks.discard(rating_id)

    def add_partition(self, table: str, partition: str, upper_bound: int) -> None:
        self.partition_rows.append({
            "table": table, "partition": partition, "kind": "r", "upper_bound": upper_bound,
        })

    def add_archive(self, name: str, mtime: float, *, mode: int = stat.S_IFREG | 0o600) -> None:
        self.archive_files[name] = os.stat_result((mode, 0, 0, 1, 0, 0, 0, mtime, mtime, mtime))

    def session_answer(self, sql: str) -> str | None:
        """Serve the retention role's functions and record their bound arguments in request order."""

        match = re.search(r"public\.session_(tenants|file_claim|end|settle)\(", sql)
        if match is None:
            raise AssertionError("Unexpected retention function")
        action = match[1]
        values = dict(set_argument(line) for line in sql.splitlines() if line.startswith("\\set "))
        self.session_calls.append((action, values))
        self.events.append((action, sql))
        if self.session_replies.get(action):
            return self.session_replies[action].popleft()
        if action == "tenants":
            return "".join(json.dumps(row) + "\n" for row in self.tenants)
        return {"file_claim": "claimed", "end": "0", "settle": "settled"}[action] + "\n"

    def _exits_stdout(self, sql: str) -> str:
        if sql.startswith("SELECT json_build_array("):
            return "".join(json.dumps([
                rating_id, self.kept_chats.get(rating_id),
                rating_id in self.kept_marks["rating_swept_at"],
                rating_id in self.kept_marks["chat_swept_at"],
            ]) + "\n" for rating_id in self.kept_rows)
        if sql.startswith("SELECT rating_id FROM "):
            return "".join(rating_id + "\n" for rating_id in self.kept_rows)
        if sql.startswith("WITH marked AS ("):
            column = "rating_swept_at" if "SET rating_swept_at" in sql else "chat_swept_at"
            marks = self.kept_marks[column]
            before = len(marks)
            marks.update(entry["rating_id"] for entry in bound_json(sql))
            return f"{len(marks) - before}\n"
        if sql.startswith("WITH withdrawn AS ("):
            ids = bound_json(sql)
            self._drop_copies(ids)
            return f"{len(ids)}\n"
        if sql.startswith("WITH dropped AS ("):
            dropped = list(self.kept_rows)
        else:
            assert sql.startswith("WITH expired AS (")
            cutoff = bound_json(sql)
            dropped = [rating_id for rating_id, stamp in self.kept_rows.items() if stamp < cutoff]
        self._drop_copies(dropped)
        return f"{len(dropped)}\n{len(self.kept_rows)}\n"

    def _audit_evidence(self, sql: str) -> str:
        requested = bound_json(sql)
        ratings: set[str] = set()
        chats: set[str] = set()
        for batch in audit_batches(self):
            for row in batch:
                if row["kind"] == "feedback_swept":
                    ratings.add(row["detail"]["feedback_id"])
                elif row["kind"] == "chat_swept":
                    chats.add(row["chat_id"])
                    ratings.update(row["detail"]["feedback"])
        at = datetime.fromtimestamp(NOW, UTC).isoformat()
        return "".join(
            json.dumps([kind, identifier, at]) + "\n"
            for kind, ids in (("ratings", ratings), ("chats", chats))
            for identifier in requested[kind] if identifier in ids
        )

    def run(self, argv: Command, *, check: bool = False, input: str | None = None,
            cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        self.calls.append(command)
        if command == CAPTURE_PSQL:
            self.events.append(("capture", "read"))
            if self.capture_read_rc:
                return subprocess.CompletedProcess(list(command), self.capture_read_rc, "", "fictitious capture error")
            clock = {owuifeedbackshapes.READ_SECOND_KEY: int(NOW)}
            stdout = "".join(json.dumps(row) + "\n" for row in (clock, *self.capture_rows))
            return subprocess.CompletedProcess(list(command), 0, stdout, "")
        if command == CAPTURE_WRITE_PSQL:
            self.events.append(("capture", "write"))
            if not self.capture_write_replies:
                raise AssertionError("Unexpected capture write")
            rc, stdout = self.capture_write_replies.popleft()
            if rc == 0:
                outcomes = dict(line.split("|") for line in stdout.splitlines())
                for entry in bound_json(input or ""):
                    rating_id = entry["rating_id"]
                    if outcomes.get(rating_id) in ("new", "changed", "unchanged"):
                        self.kept_rows[rating_id] = entry["updated_at"]
                        self.kept_chats[rating_id] = entry["chat_id"]
            return subprocess.CompletedProcess(list(command), rc, stdout, "fictitious capture write diagnostic")
        if command == METRICS_PSQL:
            sql = input or ""
            self.events.append(("audit-read", sql))
            stdout = self._audit_evidence(sql) if self.metrics_rc == 0 else ""
            return subprocess.CompletedProcess(list(command), self.metrics_rc, stdout, "fictitious audit read diagnostic")
        if command == RETENTION_PSQL:
            sql = input or ""
            if "public.document_" in sql:
                match = re.search(r"public\.document_(drops_ask|candidates|remove)\(", sql)
                if match is None:
                    raise AssertionError("Unexpected document function")
                action = match[1]
                values = dict(set_argument(line) for line in sql.splitlines() if line.startswith("\\set "))
                self.document_calls.append((action, values))
                self.events.append((action, sql))
                replies = self.document_replies.get(action)
                reply = replies.popleft() if replies else {"drops_ask": "0|0\n", "candidates": "", "remove": "removed\n"}[action]
                return subprocess.CompletedProcess(list(command), 1 if reply is None else 0, reply or "", self.document_stderr)
            if "public.session_" in sql:
                reply = self.session_answer(sql)
                return subprocess.CompletedProcess(list(command), 1 if reply is None else 0, reply or "", self.session_stderr)
            if sql.startswith("WITH parents AS ("):
                self.events.append(("partitions", "read"))
                stdout = "".join(json.dumps(row) + "\n" for row in self.partition_rows)
            else:
                assert "SELECT public.operational_partition_drop(" in sql
                self.events.append(("partition-drop", sql))
                if not self.partition_drop_replies:
                    raise AssertionError("Unexpected partition drop")
                stdout = self.partition_drop_replies.popleft() + "\n"
            return subprocess.CompletedProcess(list(command), 0, stdout, "")
        if command == EXITS_PSQL:
            sql = input or ""
            if "FROM public.keeping_switches" in sql:
                reply = "none" if self.since is None else str(self.since)
                return subprocess.CompletedProcess(list(command), self.switch_rc, reply + "\n", MESSAGE)
            self.events.append(("exits", sql))
            if self.exits_rc != 0:
                return subprocess.CompletedProcess(list(command), self.exits_rc, "", MESSAGE)
            return subprocess.CompletedProcess(list(command), 0, self._exits_stdout(sql), "")
        if command != AUDIT_PSQL:
            raise AssertionError(f"Unexpected host command: {command}")
        sql = input or ""
        self.audit_sql.append(sql)
        self.events.append(("SQL", sql))
        if sql == "SELECT 1;\n":
            rc = self.probe_rc
        else:
            rc = 2 if self.writes in self.fail_writes else 0
            self.writes += 1
        if rc == 0:
            self.committed_sql.append(sql)
        return subprocess.CompletedProcess(list(command), rc, "", "fictitious SQL diagnostic")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        assert Path(path).parent != self.archives_dir, "Archive contents must not be read"
        key = os.fspath(path)
        if key in self.unreadable:
            raise PermissionError("fictitious permission denied")
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def geteuid(self) -> int:
        return self.euid

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        raise NotImplementedError

    def listdir(self, path: PathLike) -> list[str]:
        assert Path(path) == self.archives_dir
        self.events.append(("archives", "list"))
        if self.archive_list_error is not None:
            raise self.archive_list_error
        return list(self.archive_files)

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        target = Path(path)
        assert target.parent == self.archives_dir
        self.events.append(("archive-unlink", target.name))
        if target.name in self.archive_unlink_errors:
            raise PermissionError(target.name)
        if target.name not in self.archive_files:
            if missing_ok:
                return
            raise FileNotFoundError(target.name)
        del self.archive_files[target.name]

    def lstat(self, path: PathLike) -> os.stat_result:
        target = Path(path)
        assert target.parent == self.archives_dir
        self.events.append(("archive-lstat", target.name))
        if target.name in self.archive_stat_errors:
            raise PermissionError(target.name)
        if target.name not in self.archive_files:
            raise FileNotFoundError(target.name)
        return self.archive_files[target.name]

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        self.guard.mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def take_lock(self, path: PathLike, record: str) -> str | None:
        return self.guard.take_lock(path, record)

    def release_lock(self, path: PathLike) -> None:
        self.guard.release_lock(path)


class Frontend:
    def __init__(self, events: list[tuple[str, str]]) -> None:
        self.events = events
        self.requests: list[tuple[str, str]] = []
        self.clients: list[FakeClient] = []
        self.users = [
            {"id": ADMIN, "email": BREAK_GLASS.email.upper(), "name": BREAK_GLASS.username, "role": "admin"},
            {"id": ALICE, "email": "alice@example.org", "name": "Alice", "role": "user"},
            {"id": BOB, "email": "bob@example.org", "name": "Bob", "role": "pending"},
        ]
        self.chats: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, dict[str, Any]] = {}
        self.knowledge: dict[str, list[str]] = {}
        self.feedback: dict[str, dict[str, Any]] = {}
        self.overrides: dict[tuple[str, str], Response | Exception] = {}
        self.overrides_by_call: dict[tuple[str, str, int], Response | Exception] = {}
        self.file_delete_status: dict[str, int] = {}
        self.ready = True
        self.signins = 0

    def delete_account(self, user_id: str) -> None:
        self.users = [user for user in self.users if user["id"] != user_id]
        self.chats = {key: chat for key, chat in self.chats.items() if chat["user_id"] != user_id}

    def add_chat(self, chat_id: str, updated_at: object, *, owner: str = ALICE,
                 file_ids: tuple[str, ...] = (), archived: bool = False,
                 pinned: bool = False, folder_id: str | None = None) -> None:
        attachments = [{"type": "file", "id": identifier} for identifier in file_ids]
        self.chats[chat_id] = {
            "id": chat_id, "user_id": owner, "updated_at": updated_at,
            "archived": archived, "pinned": pinned, "folder_id": folder_id,
            "title": TITLE,
            "chat": {
                "title": TITLE, "files": attachments,
                "history": {"messages": {"fixture-message": {
                    "content": MESSAGE, "files": attachments,
                }}},
            },
        }
        for identifier in file_ids:
            self.uploads.setdefault(identifier, {
                "id": identifier, "user_id": owner, "filename": FILENAME,
                "data": {"content": MESSAGE},
            })

    def add_feedback(self, feedback_id: str, updated_at: int, *, owner: str = ALICE,
                     chat_id: object = None, model_id: str | None = None) -> None:
        self.feedback[feedback_id] = {
            "id": feedback_id, "user_id": owner, "created_at": updated_at,
            "updated_at": updated_at, "meta": {"chat_id": chat_id},
            "data": {"comment": COMMENT}, "snapshot": {"chat": {"title": TITLE}},
            "user": {"name": "Fictitious rater", "email": "rater@example.org"},
        }
        if model_id is not None:
            self.feedback[feedback_id]["data"][owuifeedbackshapes.MODEL_ID_KEY] = model_id

    def handle(self, method: str, path: str, body: object | None, credential: str | None) -> Response:
        request = (method, path)
        self.requests.append(request)
        self.events.append(request)
        if request not in (("GET", "/ready"), ("POST", "/api/v1/auths/signin")):
            assert credential == TOKEN
        override = self.overrides.get(request)
        if self.overrides_by_call:
            override = self.overrides_by_call.get((*request, self.requests.count(request)), override)
        if isinstance(override, Exception):
            raise override
        if override is not None:
            return override
        if (method, path) == ("GET", "/ready"):
            return Response(200, {"status": self.ready})
        if (method, path) == ("POST", "/api/v1/auths/signin"):
            assert credential is None
            assert body == {"email": BREAK_GLASS.email, "password": PASSWORD}
            self.signins += 1
            return Response(200, {"token": TOKEN})
        route = urlsplit(path).path
        page = int(parse_qs(urlsplit(path).query).get("page", ["1"])[0])
        if (method, route) == ("GET", "/api/v1/users/all"):
            return Response(200, {"users": self.users, "total": len(self.users)})
        if method == "GET" and route.startswith("/api/v1/chats/list/user/"):
            owner = route.rsplit("/", 1)[1]
            chats = [item for item in self.chats.values() if item["user_id"] == owner]
            chats.sort(key=lambda item: item["id"])
            return Response(200, [
                {key: item[key] for key in ("id", "title", "updated_at")}
                for item in chats[(page - 1) * 60:page * 60]
            ])
        if method == "GET" and route == "/api/v1/knowledge/":
            items = [{"id": key, "name": KB_NAME, "user_id": BOB} for key in self.knowledge]
            return Response(200, {"items": items[(page - 1) * 30:page * 30], "total": len(items)})
        if method == "GET" and route.startswith("/api/v1/knowledge/") and route.endswith("/files"):
            identifiers = self.knowledge[route.split("/")[-2]]
            return Response(200, {
                "items": [{"id": identifier} for identifier in identifiers[(page - 1) * 30:page * 30]],
                "total": len(identifiers),
            })
        if (method, route) == ("GET", FEEDBACK_LIST_ROUTE):
            users = {user["id"] for user in self.users}
            items = [item for item in self.feedback.values() if "user_id" not in item or item["user_id"] in users]
            return Response(200, {"items": items[(page - 1) * 30:page * 30], "total": len(items)})
        if (method, route) == ("GET", FEEDBACK_IDS_ROUTE):
            keys = ("id", "user_id", "created_at", "updated_at")
            rows = sorted(self.feedback.values(), key=lambda row: row.get("updated_at") or 0, reverse=True)
            return Response(200, [{key: row.get(key) for key in keys} for row in rows])
        if method == "GET" and route.startswith("/api/v1/files/") and route.endswith("/process/status"):
            # The status route names presence alone, never the file's text.
            status_id = route.split("/")[4]
            return Response(200, {"status": "completed"}) if status_id in self.uploads else Response(404, None)
        identifier = route.rsplit("/", 1)[1]
        if route.startswith("/api/v1/chats/"):
            records = self.chats
        elif route.startswith("/api/v1/files/"):
            records = self.uploads
        elif route.startswith("/api/v1/evaluations/feedback/"):
            records = self.feedback
            identifier = unquote(identifier)
        else:
            raise AssertionError(f"Unexpected frontend request: {method} {path}")
        if identifier not in records:
            return Response(404, None)
        if method == "GET":
            return Response(200, records[identifier])
        if method != "DELETE":
            raise AssertionError(f"Unexpected frontend method: {method}")
        del records[identifier]
        if route.startswith("/api/v1/files/"):
            status = self.file_delete_status.get(identifier, 200)
            return Response(status, {"message": "File deleted"} if status == 200 else {"detail": MESSAGE})
        return Response(200, True)


class FakeClient(Client):
    def __init__(self, frontend: Frontend, *, api_key: str | None = None, token: str | None = None) -> None:
        super().__init__("http://frontend.example.org", api_key=api_key, token=token)
        self.frontend = frontend

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        assert self._api_key is None
        return self.frontend.handle(method, path, body, self._token)


def audit_batches(host: FakeHost) -> list[list[dict[str, Any]]]:
    """Read the committed rows from the audit writer's psql stdin."""
    batches: list[list[dict[str, Any]]] = []
    for sql in host.committed_sql:
        values: dict[str, str] = {}
        rows = []
        for line in sql.splitlines():
            if line.startswith("\\set "):
                key, value = set_argument(line)
                values[key] = value
            elif line.startswith("INSERT INTO audit_log "):
                rows.append({
                    "run_id": values["v_run_id"], "kind": values["v_kind"],
                    "actor_user_id": values.get("v_actor"), "user_id": values.get("v_user"),
                    "chat_id": values.get("v_chat"), "kb_ids": values["v_kb"],
                    "detail": json.loads(values["v_detail"]),
                })
                values = {}
        if rows:
            batches.append(rows)
    return batches


class SweepCase(unittest.TestCase):
    kept_turns: str | None = None

    def setUp(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        report.set_installed_form(False)
        self.reset_case()

    def reset_case(self, interval: str = "7d") -> None:
        self.events: list[tuple[str, str]] = []
        self.host = FakeHost(self.events, files(interval, kept_turns=self.kept_turns))
        self.front = Frontend(self.events)
        self.stages: list[report.StageResult] = []
        self.sleeps: list[float] = []
        self.boundary = int(NOW) - 7 * DAY_SECONDS

    def sweep(self, *, archives_dir: PathLike = OWUI_DATA_DIR) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        print_stage = report.print_stage

        def factory(*, api_key: str | None = None, token: str | None = None) -> Client:
            client = FakeClient(self.front, api_key=api_key, token=token)
            self.front.clients.append(client)
            return client

        def observe(stage: report.StageResult) -> None:
            self.stages.append(stage)
            print_stage(stage)

        with (
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
            patch.object(report, "print_stage", side_effect=observe),
        ):
            code = retention.run_retention_sweep(
                argparse.Namespace(), host=self.host, client_factory=factory,
                sleep=self.sleeps.append, clock=lambda: NOW, archives_dir=archives_dir,
            )
        for credential in (PASSWORD, TOKEN):
            for text in (
                out.getvalue(), err.getvalue(), repr(self.stages), repr(self.front.clients),
                repr(self.host.calls), "\n".join(self.host.audit_sql), repr(audit_batches(self.host)),
            ):
                self.assertNotIn(credential, text)
        return code, out.getvalue(), err.getvalue()

    def stage(self, name: str) -> report.StageResult:
        return next(stage for stage in self.stages if stage.name == name)

    def counts(self, name: str) -> dict[str, int]:
        return {key: int(value) for key, value in re.findall(r"([\w-]+)=(\d+)", self.stage(name).detail)}

    def rows(self, kind: str) -> list[dict[str, Any]]:
        return [row for batch in audit_batches(self.host) for row in batch if row["kind"] == kind]

    def calls_for(self, action: str) -> list[dict[str, str]]:
        return [values for name, values in self.host.session_calls if name == action]

    def settle_calls_without_ending(self) -> list[dict[str, str]]:
        """The settle's bound values beside the end's, which takes no ending chats."""

        return [
            {key: value for key, value in values.items() if key != "v_ending_chat_ids"}
            for values in self.calls_for("settle")
        ]

    def assert_success(self) -> str:
        previous_signins = self.front.signins
        code, out, err = self.sweep()
        self.assertEqual((code, err), (0, ""), out)
        self.assertTrue(all(stage.ok for stage in self.stages), out)
        self.assertEqual([stage.name for stage in self.stages], [
            "capture", "partitions", "archives", "signin", "exits", "chats", "files", "feedback", "sessions",
            "documents", "audit",
        ])
        self.assertEqual(self.stage("signin").detail, "signed in as the break-glass administrator")
        self.assertEqual(self.front.signins, previous_signins + 1)
        return out

    def assert_feedback_selection(self, *, candidates: int, chat_deleted: int) -> None:
        intent, = self.rows("retention_sweep")
        self.assertEqual(intent["detail"]["feedback_candidates"], candidates)
        self.assertEqual(self.counts("feedback")["swept-chat-deleted"], chat_deleted)

    def assert_feedback_swept(self, feedback_id: str, chat_id: str, *, rater: str) -> None:
        row, = self.rows("feedback_swept")
        self.assertEqual(row["user_id"], rater)
        self.assertEqual(row["detail"], {"feedback_id": feedback_id, "chat_id": chat_id})

    def assert_chat_checks_before_delete(self, *chat_ids: str) -> None:
        requests = self.front.requests
        accounts = ("GET", "/api/v1/users/all")
        listing, *controls = (index for index, request in enumerate(requests) if request == accounts)
        self.assertTrue(controls)
        first_delete = next((index for index, (method, _) in enumerate(requests) if method == "DELETE"), len(requests))
        self.assertLess(controls[-1], first_delete)
        for chat_id in chat_ids:
            read = ("GET", f"/api/v1/chats/{chat_id}")
            reads = [index for index, request in enumerate(requests) if request == read]
            self.assertTrue(reads, read)
            self.assertLess(listing, reads[0])
            self.assertLess(reads[-1], controls[-1])


class Selection(SweepCase):
    def test_interval_keys_and_integer_cutoffs_cover_the_site_grammar(self) -> None:
        self.assertEqual(set(retention.RETENTION_DAYS), set(site._RETENTION_VALUES))
        for interval in site._RETENTION_VALUES:
            with self.subTest(interval=interval):
                days = 365 if interval == "1y" else int(interval[:-1])
                self.assertEqual(retention.RETENTION_DAYS[interval], days)
                boundary = retention.cutoff(NOW, interval)
                self.assertIs(type(boundary), int)
                self.assertEqual(boundary, int(NOW) - days * DAY_SECONDS)

    def test_unknown_interval_refuses_before_any_request(self) -> None:
        with self.assertRaises(ValueError):
            retention.cutoff(NOW, "fictitious-interval")
        self.reset_case("fictitious-interval")
        code, out, err = self.sweep()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("retention.chats", err)
        self.assertIn("Correct the site file", err)
        self.assertEqual(self.front.requests, [])
        self.assertEqual(self.host.calls, [])

    def test_unknown_kept_turn_interval_refuses_before_any_request(self) -> None:
        self.host.files[SITE] = files(kept_turns="fictitious-interval")[SITE]

        code, out, err = self.sweep()

        self.assertEqual((code, out), (1, ""))
        self.assertIn("retention.kept_turns", err)
        self.assertIn("Correct the site file", err)
        self.assertEqual(self.front.requests, [])
        self.assertEqual(self.host.calls, [])

    def test_one_second_older_is_swept_equal_and_younger_are_kept(self) -> None:
        self.front.add_chat("fixture-older", self.boundary - 1)
        self.front.add_chat("fixture-equal", self.boundary)
        self.front.add_chat("fixture-younger", self.boundary + 1)
        self.assert_success()
        self.assertEqual(set(self.front.chats), {"fixture-equal", "fixture-younger"})
        self.assertEqual(self.counts("chats"), {
            "accounts": len(self.front.users), "read": 3, "candidates": 1,
            "swept": 1, "vanished": 0, "resumed": 0, "failed": 0,
        })
        intent = self.rows("retention_sweep")[0]["detail"]
        self.assertIs(type(intent["cutoff"]), int)
        self.assertEqual(intent["cutoff"], self.boundary)

    def test_one_year_sweeps_only_beyond_365_days(self) -> None:
        self.reset_case("1y")
        boundary = int(NOW) - 365 * DAY_SECONDS
        self.front.add_chat("fixture-older", boundary - 1)
        self.front.add_chat("fixture-equal", boundary)
        self.front.add_chat("fixture-younger", boundary + 1)
        self.assert_success()
        self.assertEqual(set(self.front.chats), {"fixture-equal", "fixture-younger"})
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["interval"], "1y")

    def test_archived_pinned_folder_and_every_account_are_subject_to_retention(self) -> None:
        for chat_id, options in (
            ("fixture-archived", {"archived": True}),
            ("fixture-pinned", {"pinned": True}),
            ("fixture-folder", {"folder_id": "fixture-folder-id"}),
            ("fixture-admin-chat", {"owner": ADMIN}),
            ("fixture-pending-chat", {"owner": BOB}),
        ):
            self.front.add_chat(chat_id, self.boundary - 1, **options)
        self.front.add_chat("fixture-control", int(NOW))
        self.assert_success()
        self.assertEqual(set(self.front.chats), {"fixture-control"})
        self.assertEqual(self.counts("chats")["swept"], 5)
        self.assertEqual({row["user_id"] for row in self.rows("chat_swept")}, {ADMIN, ALICE, BOB})

    def test_full_chat_page_and_shorter_page_are_read_before_any_delete(self) -> None:
        for index in range(62):
            self.front.add_chat(f"fixture-page-{index:03}", self.boundary - 1)
        self.assert_success()
        self.assertEqual(self.front.chats, {})
        paths = [("GET", f"/api/v1/chats/list/user/{ALICE}?page={page}") for page in (1, 2)]
        for request in paths:
            self.assertEqual(self.front.requests.count(request), 1)
        self.assertNotIn(("GET", f"/api/v1/chats/list/user/{ALICE}?page=3"), self.front.requests)
        first_delete = next(index for index, (method, _) in enumerate(self.events) if method == "DELETE")
        self.assertTrue(all(self.events.index(request) < first_delete for request in paths))
        self.assertEqual(self.counts("chats")["candidates"], 62)
        self.assertEqual(self.counts("chats")["read"], 62)

    def test_vanished_candidate_is_skipped_for_each_not_found_status(self) -> None:
        for status in owuiturn.NOT_FOUND_STATUSES:
            with self.subTest(status=status):
                self.reset_case()
                self.front.add_chat("fixture-vanished", self.boundary - 1)
                self.front.overrides[("GET", "/api/v1/chats/fixture-vanished")] = Response(status, None)
                self.assert_success()
                self.assertEqual(self.counts("chats")["vanished"], 1)
                self.assertEqual(self.counts("chats")["swept"], 0)
                self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
                self.assertEqual(self.rows("chat_swept"), [])

    def test_unconfirmed_or_failed_chat_delete_does_not_stop_later_work(self) -> None:
        for response in (Response(200, False), Response(503, None), OwuiError("fictitious failure")):
            with self.subTest(response=response):
                self.reset_case()
                self.front.add_chat("fixture-a-refused", self.boundary - 1)
                self.front.add_chat("fixture-b-swept", self.boundary - 1, file_ids=(UPLOAD,))
                self.front.add_feedback("fixture-rating", self.boundary - 1)
                self.front.overrides[("DELETE", "/api/v1/chats/fixture-a-refused")] = response
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertFalse(self.stage("chats").ok)
                self.assertIn("logs open-webui", self.stage("chats").fix)
                self.assertEqual(self.counts("chats")["failed"], 1)
                self.assertEqual(self.counts("chats")["swept"], 1)
                self.assertEqual(set(self.front.chats), {"fixture-a-refused"})
                self.assertEqual(self.front.uploads, {})
                self.assertEqual(self.front.feedback, {})
                self.assertTrue(self.stage("audit").ok)

    def test_chat_resumed_since_the_listing_is_kept_and_protects_its_files(self) -> None:
        self.front.add_chat("fixture-resumed", self.boundary - 1, file_ids=(SHARED_UPLOAD,))
        self.front.add_chat("fixture-expired", self.boundary - 1, file_ids=(SHARED_UPLOAD,))
        resumed = dict(self.front.chats["fixture-resumed"], updated_at=int(NOW))
        self.front.overrides[("GET", "/api/v1/chats/fixture-resumed")] = Response(200, resumed)
        self.assert_success()
        self.assertEqual(set(self.front.chats), {"fixture-resumed"})
        self.assertNotIn(("DELETE", "/api/v1/chats/fixture-resumed"), self.front.requests)
        self.assertIn(SHARED_UPLOAD, self.front.uploads)
        self.assertEqual(self.counts("chats")["resumed"], 1)
        self.assertEqual(self.counts("chats")["swept"], 1)
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], [
            {"id": SHARED_UPLOAD, "outcome": "kept", "reason": "still-named"},
        ])

    def test_unread_references_leave_the_owners_chats_for_the_next_run(self) -> None:
        knowledge_route = ("GET", "/api/v1/knowledge/?page=1")
        for failing in (
            ("GET", "/api/v1/chats/fixture-unread-candidate"),
            ("GET", "/api/v1/chats/fixture-young"),
            knowledge_route,
        ):
            with self.subTest(failing=failing):
                self.reset_case()
                self.front.add_chat("fixture-named", self.boundary - 1, file_ids=(UPLOAD,))
                self.front.add_chat("fixture-young", int(NOW))
                if failing[1].endswith("unread-candidate"):
                    self.front.add_chat("fixture-unread-candidate", self.boundary - 1)
                self.front.add_chat("fixture-bob-chat", self.boundary - 1, owner=BOB)
                self.front.overrides[failing] = OwuiError("fictitious failure")
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertFalse(self.stage("chats").ok)
                self.assertIn("fixture-named", self.front.chats)
                self.assertIn(UPLOAD, self.front.uploads)
                self.assertNotIn(("DELETE", "/api/v1/chats/fixture-named"), self.front.requests)
                # Another account's chat naming no upload is still swept.
                self.assertNotIn("fixture-bob-chat", self.front.chats)
                self.assertEqual([row["chat_id"] for row in self.rows("chat_swept")], ["fixture-bob-chat"])

    def test_invalid_chat_timestamp_refuses_selection_without_deleting(self) -> None:
        for value in (None, True, "fictitious timestamp"):
            with self.subTest(value=value):
                self.reset_case()
                self.front.add_chat("fixture-invalid", value)
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertFalse(self.stage("chats").ok)
                self.assertIn("logs open-webui", self.stage("chats").fix)
                self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))


class IdleAges(SweepCase):
    """The intent row measures the listing before the sweep deletes chats."""

    def test_idle_bands_cover_each_edge_in_interval_order(self) -> None:
        intervals = list(retention.RETENTION_DAYS)
        names = [*intervals, "older"]
        for interval, following in zip(intervals, names[1:], strict=True):
            edge = retention.RETENTION_DAYS[interval] * DAY_SECONDS
            for age, band in ((edge - 1, interval), (edge, interval), (edge + 1, following)):
                with self.subTest(interval=interval, age=age):
                    counts = retention._idle_bands([age])
                    self.assertEqual(list(counts), names)
                    self.assertEqual(counts, {name: int(name == band) for name in names})

    def test_bands_above_each_interval_count_its_candidates(self) -> None:
        intervals = list(retention.RETENTION_DAYS)
        ages = [
            days * DAY_SECONDS + offset
            for days in retention.RETENTION_DAYS.values()
            for offset in (-1, 0, 1)
        ]
        for index, interval in enumerate(intervals):
            with self.subTest(interval=interval):
                self.reset_case(interval)
                for number, age in enumerate(ages):
                    self.front.add_chat(f"fixture-idle-{number}", int(NOW) - age)
                self.assert_success()
                intent, = self.rows("retention_sweep")
                detail = intent["detail"]
                bands = detail["idle_bands"]
                above = [*intervals[index + 1:], "older"]
                self.assertEqual(sum(bands[band] for band in above), detail["candidates"])
                self.assertEqual(sum(bands.values()), len(ages))
                self.assertEqual(detail["oldest_idle_s"], max(ages))
                self.assertIs(type(detail["oldest_idle_s"]), int)
                self.assertEqual(len(self.rows("chat_swept")), detail["candidates"])

    def test_chat_used_after_the_run_started_has_zero_idle_seconds(self) -> None:
        self.front.add_chat("fixture-future-chat", int(NOW) + 1)
        self.assert_success()
        intent, = self.rows("retention_sweep")
        detail = intent["detail"]
        youngest = next(iter(retention.RETENTION_DAYS))
        self.assertEqual(detail["idle_bands"][youngest], 1)
        self.assertEqual(detail["oldest_idle_s"], 0)
        self.assertEqual(detail["candidates"], 0)

    def test_repeated_listing_item_contributes_its_last_seen_age_once(self) -> None:
        for number in range(retention._CHAT_PAGE_SIZE):
            self.front.add_chat(f"fixture-paged-{number:03}", int(NOW) - 20)
        repeated = "fixture-paged-000"
        self.front.chats[repeated]["updated_at"] = self.boundary
        page_two = f"/api/v1/chats/list/user/{ALICE}?page=2"
        self.front.overrides["GET", page_two] = Response(200, [{
            "id": repeated, "updated_at": int(NOW) - 10, "title": TITLE,
        }])
        self.assert_success()
        intent, = self.rows("retention_sweep")
        detail = intent["detail"]
        self.assertIn(("GET", page_two), self.front.requests)
        self.assertEqual(detail["chats_read"], len(self.front.chats) + 1)
        self.assertEqual(sum(detail["idle_bands"].values()), len(self.front.chats))
        self.assertEqual(detail["oldest_idle_s"], 20)


class Sessions(SweepCase):
    """Expired chats and user deletions share the upload rule and have separate counts."""

    def test_expired_chat_is_read_after_delete_and_ended_only_on_confirmed_absence(self) -> None:
        for deleted in (True, False):
            with self.subTest(deleted=deleted):
                self.reset_case()
                chat = "fixture-expired"
                path = f"/api/v1/chats/{chat}"
                self.front.add_chat(chat, self.boundary - 1, file_ids=(UPLOAD,))
                self.host.tenants = [tenant(chat, UPLOAD)]
                if not deleted:
                    self.front.overrides["DELETE", path] = Response(503, None)

                code, out, err = self.sweep()

                self.assertEqual((code, err), (0 if deleted else 1, ""), out)
                self.assertTrue(self.stage("sessions").ok, out)
                reading = next(i for i, (kind, _) in enumerate(self.events) if kind == "tenants")
                self.assertLess(self.events.index(("DELETE", path)), reading)
                self.assertIn(("GET", path), self.events[reading:])
                self.assertEqual(self.front.requests.count(("GET", path)), 2)
                self.assertEqual(self.counts("sessions")["kept"], int(not deleted))
                self.assertEqual(self.counts("sessions")["settled"], int(deleted))
                if deleted:
                    self.assertEqual(self.counts("files")["deleted"], 1)
                    self.assertEqual(self.counts("sessions")["files-gone"], 1)
                    self.assertEqual(self.calls_for("end")[0]["v_chat_id"], chat)
                    self.assertEqual(self.settle_calls_without_ending(), self.calls_for("end"))
                else:
                    self.assertEqual(self.calls_for("end"), [])
                    self.assertIn(UPLOAD, self.front.uploads)

    def test_interrupted_sweep_reaches_upload_after_listing_loses_the_chat(self) -> None:
        chat = "fixture-interrupted"
        self.front.add_chat(chat, self.boundary - 1, file_ids=(UPLOAD,))
        self.host.tenants = [tenant(chat, UPLOAD)]
        self.front.overrides["GET", f"/api/v1/files/{UPLOAD}"] = RuntimeError("fixture sweep interrupted")
        with self.assertRaisesRegex(RuntimeError, "fixture sweep interrupted"):
            self.sweep()
        self.assertNotIn(chat, self.front.chats)
        self.assertIn(UPLOAD, self.front.uploads)
        self.assertEqual(self.calls_for("end"), [])
        self.front.overrides.clear()
        self.stages.clear()
        self.assert_success()
        self.assertEqual(self.counts("files"), {"named": 0, "deleted": 0, "gone": 0, "kept": 0, "failed": 0})
        self.assertEqual(self.counts("sessions")["files-deleted"], 1)
        self.assertEqual(self.counts("sessions")["settled"], 1)
        self.assertNotIn(UPLOAD, self.front.uploads)
        self.assertEqual(json.loads(self.calls_for("end")[0]["v_files"]), [{"id": UPLOAD, "outcome": "deleted"}])

    def test_only_confirmed_chats_of_the_owner_reach_a_claim_after_frontend_checks(self) -> None:
        ending = ["fixture-first", "fixture-second"]
        for chat_id in ending:
            self.front.add_chat(chat_id, self.boundary - 1, file_ids=(UPLOAD, SHARED_UPLOAD, NEXT_UPLOAD, TOP_UPLOAD))
        self.front.add_chat("fixture-young", int(NOW), file_ids=(SHARED_UPLOAD,))
        self.front.knowledge = {"fixture-knowledge": [NEXT_UPLOAD]}
        self.front.uploads[TOP_UPLOAD]["user_id"] = BOB
        self.front.add_chat("fixture-refused", self.boundary - 1)
        self.front.overrides["DELETE", "/api/v1/chats/fixture-refused"] = Response(503, None)
        self.front.add_chat("fixture-second-account", self.boundary - 1, owner=BOB)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertFalse(self.stage("chats").ok)
        self.assertTrue(self.stage("files").ok)
        claim, = self.calls_for("file_claim")
        self.assertEqual(claim["v_file_id"], UPLOAD)
        self.assertEqual(json.loads(claim["v_ending_chat_ids"]), ending)
        claim_at = next(i for i, (kind, _) in enumerate(self.events) if kind == "file_claim")
        for chat_id in ending:
            self.assertLess(self.events.index(("DELETE", f"/api/v1/chats/{chat_id}")), claim_at)
        self.assertLess(self.events.index(("GET", f"/api/v1/files/{UPLOAD}")), claim_at)
        self.assertLess(claim_at, self.events.index(("DELETE", f"/api/v1/files/{UPLOAD}")))
        self.assertEqual(set(self.front.uploads), {SHARED_UPLOAD, NEXT_UPLOAD, TOP_UPLOAD})
        self.assertEqual(self.counts("files")["kept"], 3)

    def test_held_and_failed_claims_leave_the_upload_and_report_the_outcome(self) -> None:
        for answer, outcome in (("held", "kept"), (None, "failed"), ("unexpected", "failed")):
            with self.subTest(answer=answer):
                self.reset_case()
                self.front.add_chat("fixture-expired", self.boundary - 1, file_ids=(UPLOAD,))
                self.host.session_replies["file_claim"] = deque([answer])
                code, out, err = self.sweep()
                self.assertEqual((code, err), (int(outcome == "failed"), ""), out)
                self.assertEqual(len(self.calls_for("file_claim")), 1)
                self.assertNotIn(("DELETE", f"/api/v1/files/{UPLOAD}"), self.front.requests)
                self.assertIn(UPLOAD, self.front.uploads)
                self.assertEqual(self.counts("files")[outcome], 1)
                detail = self.rows("chat_swept")[0]["detail"]["files"]
                if outcome == "kept":
                    self.assertEqual(detail, [{"id": UPLOAD, "outcome": "kept", "reason": "session"}])
                else:
                    self.assertEqual(detail, [{"id": UPLOAD, "outcome": "failed"}])
                    self.assertIn("logs postgres", self.stage("files").fix)
                    self.assertNotIn(MESSAGE, out)

    def test_documents_require_the_signed_in_actor_for_the_intent(self) -> None:
        self.front.users = [user for user in self.front.users if user["id"] != ADMIN]
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertFalse(self.stage("audit").ok)
        self.assertEqual(self.host.document_calls, [])

    def test_documents_show_waiting_and_reasked_drops_and_only_a_reask_fails_the_row(self) -> None:
        for waiting, asked in ((3, 0), (2, 1)):
            with self.subTest(waiting=waiting, asked=asked):
                self.reset_case()
                self.host.document_replies["drops_ask"] = deque([f"{waiting}|{asked}\n"])
                code, out, err = self.sweep()
                self.assertEqual((code, err), (int(asked > 0), ""), out)
                self.assertEqual(self.host.document_calls, [("drops_ask", {}), ("candidates", {})])
                self.assertEqual(self.counts("documents")["drops-waiting"], waiting)
                self.assertEqual(self.counts("documents")["drops-asked"], asked)
                self.assertEqual(self.stage("documents").ok, asked == 0)
                if asked:
                    self.assertIn("A document's home points remain after an earlier run.", out)
                    self.assertEqual(
                        self.stage("documents").fix,
                        f"Run {report.command(f'logs {WORKER_SERVICE_NAME}')}, then retry.",
                    )

    def test_documents_failure_after_sessions_sets_the_exit_code(self) -> None:
        self.host.document_replies["candidates"] = deque([None])
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["documents"])
        self.assertIn("logs postgres", self.stage("documents").fix)
        self.assertLess(out.index("sessions:"), out.index("documents:"))
        self.assertLess(out.index("documents:"), out.index("audit:"))
        self.assertNotIn(MESSAGE, out)

    def test_sessions_report_read_failure_after_feedback_before_audit(self) -> None:
        self.front.add_feedback("fixture-old-rating", self.boundary - 1)
        self.host.session_replies["tenants"] = deque([None])
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["sessions"])
        self.assertIn("logs postgres", self.stage("sessions").fix)
        self.assertLess(out.index("feedback:"), out.index("sessions:"))
        self.assertLess(out.index("sessions:"), out.index("audit:"))
        self.assertLess(self.events.index(("DELETE", owuifeedbackshapes.delete_path("fixture-old-rating"))),
                        next(i for i, (kind, _) in enumerate(self.events) if kind == "tenants"))
        self.assertNotIn(MESSAGE, out)


class Uploads(SweepCase):
    def test_only_nonempty_file_ids_from_both_locations_are_deleted_once(self) -> None:
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=(TOP_UPLOAD, MESSAGE_UPLOAD))
        record = self.front.chats["fixture-chat"]["chat"]
        ignored = [
            {"type": kind, "id": f"fixture-{kind}"} for kind in ("image", "chat", "note")
        ] + [{"type": "file", "id": ""}, {"type": "file", "id": None}, {"type": "file", "id": 42}]
        record["files"] = [{"type": "file", "id": TOP_UPLOAD}, *ignored]
        record["history"]["messages"]["fixture-message"]["files"] = [
            {"type": "file", "id": MESSAGE_UPLOAD},
            {"type": "file", "id": TOP_UPLOAD}, *ignored,
        ]
        self.assert_success()
        self.assertEqual(self.front.uploads, {})
        deleted = [path for method, path in self.front.requests if method == "DELETE"]
        self.assertEqual(deleted, [
            "/api/v1/chats/fixture-chat", f"/api/v1/files/{MESSAGE_UPLOAD}", f"/api/v1/files/{TOP_UPLOAD}",
        ])
        self.assertEqual(self.counts("files"), {"named": 2, "deleted": 2, "gone": 0, "kept": 0, "failed": 0})
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], [
            {"id": MESSAGE_UPLOAD, "outcome": "deleted"}, {"id": TOP_UPLOAD, "outcome": "deleted"},
        ])

    def test_another_accounts_upload_is_kept_with_its_reason(self) -> None:
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=("fixture-foreign",))
        self.front.uploads["fixture-foreign"]["user_id"] = BOB
        self.assert_success()
        self.assertIn("fixture-foreign", self.front.uploads)
        self.assertNotIn(("DELETE", "/api/v1/files/fixture-foreign"), self.front.requests)
        self.assertEqual(self.counts("files")["kept"], 1)
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], [
            {"id": "fixture-foreign", "outcome": "kept", "reason": "other-owner"},
        ])

    def test_young_chat_protects_shared_files_and_is_read_once(self) -> None:
        identifiers = ("fixture-shared-a", "fixture-shared-b")
        self.front.add_chat("fixture-expired", self.boundary - 1, file_ids=identifiers)
        self.front.add_chat("fixture-young", int(NOW), file_ids=identifiers)
        self.assert_success()
        self.assertEqual(set(self.front.chats), {"fixture-young"})
        self.assertEqual(set(self.front.uploads), set(identifiers))
        self.assertEqual(self.front.requests.count(("GET", "/api/v1/chats/fixture-young")), 1)
        self.assertEqual(self.counts("files")["kept"], len(identifiers))
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], [
            {"id": identifier, "outcome": "kept", "reason": "still-named"} for identifier in identifiers
        ])

    def test_shared_file_waits_for_every_expired_chat_deletion(self) -> None:
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                self.reset_case()
                for chat_id in ("fixture-first", "fixture-second"):
                    self.front.add_chat(chat_id, self.boundary - 1, file_ids=(SHARED_UPLOAD,))
                if not confirmed:
                    self.front.overrides[("DELETE", "/api/v1/chats/fixture-second")] = Response(200, False)
                code, out, err = self.sweep()
                self.assertEqual((code, err), (0 if confirmed else 1, ""), out)
                file_read = self.front.requests.index(("GET", f"/api/v1/files/{SHARED_UPLOAD}"))
                for chat_id in ("fixture-first", "fixture-second"):
                    self.assertLess(self.front.requests.index(("DELETE", f"/api/v1/chats/{chat_id}")), file_read)
                    self.assertEqual(self.front.requests.count(("GET", f"/api/v1/chats/{chat_id}")), 1)
                if confirmed:
                    self.assertEqual(self.front.chats, {})
                    self.assertNotIn(SHARED_UPLOAD, self.front.uploads)
                    self.assertEqual(self.front.requests.count(("DELETE", f"/api/v1/files/{SHARED_UPLOAD}")), 1)
                    self.assertEqual(self.counts("files")["deleted"], 1)
                    expected = {"id": SHARED_UPLOAD, "outcome": "deleted"}
                else:
                    self.assertEqual(set(self.front.chats), {"fixture-second"})
                    self.assertIn(SHARED_UPLOAD, self.front.uploads)
                    self.assertNotIn(("DELETE", f"/api/v1/files/{SHARED_UPLOAD}"), self.front.requests)
                    self.assertEqual(self.counts("files")["kept"], 1)
                    expected = {"id": SHARED_UPLOAD, "outcome": "kept", "reason": "still-named"}
                for row in self.rows("chat_swept"):
                    self.assertEqual(row["detail"]["files"], [expected])

    def test_knowledge_files_are_read_page_by_page_once_and_kept(self) -> None:
        identifiers = [f"fixture-kb-file-{index:02}" for index in range(31)]
        self.front.knowledge = {"fixture-kb": identifiers}
        self.front.add_chat("fixture-first", self.boundary - 1, file_ids=(identifiers[-1],))
        self.front.add_chat("fixture-second", self.boundary - 1, file_ids=(identifiers[0],))
        self.assert_success()
        self.assertEqual(self.counts("files")["kept"], 2)
        for page in (1, 2, 3):
            self.assertEqual(self.front.requests.count(("GET", f"/api/v1/knowledge/fixture-kb/files?page={page}")), 1)
        self.assertFalse(any("directory_id" in path for _, path in self.front.requests))
        for row in self.rows("chat_swept"):
            self.assertEqual(row["detail"]["files"][0]["outcome"], "kept")
            self.assertEqual(row["detail"]["files"][0]["reason"], "knowledge")
        first_delete = next(index for index, (method, _) in enumerate(self.front.requests) if method == "DELETE")
        self.assertLess(self.front.requests.index(("GET", "/api/v1/knowledge/fixture-kb/files?page=3")), first_delete)

    def test_a_missing_upload_is_gone_without_a_delete(self) -> None:
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=("fixture-gone",))
        del self.front.uploads["fixture-gone"]
        self.assert_success()
        self.assertEqual(self.counts("files")["gone"], 1)
        self.assertNotIn(("DELETE", "/api/v1/files/fixture-gone"), self.front.requests)
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], [
            {"id": "fixture-gone", "outcome": "gone"},
        ])

    def test_file_delete_400_fails_the_row_but_keeps_the_chat_swept(self) -> None:
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=(FAILED_UPLOAD, NEXT_UPLOAD))
        self.front.file_delete_status[FAILED_UPLOAD] = 400
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(self.front.chats, {})
        self.assertEqual(self.front.uploads, {})
        self.assertEqual(self.counts("chats")["swept"], 1)
        self.assertEqual(self.counts("files"), {"named": 2, "deleted": 1, "gone": 0, "kept": 0, "failed": 1})
        self.assertFalse(self.stage("files").ok)
        self.assertIn("logs open-webui", self.stage("files").fix)
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["files"], [
            {"id": FAILED_UPLOAD, "outcome": "failed"}, {"id": NEXT_UPLOAD, "outcome": "deleted"},
        ])


class Feedback(SweepCase):
    def test_every_feedback_page_is_read_before_the_first_delete(self) -> None:
        for index in range(32):
            self.front.add_feedback(f"fixture-rating-{index:02}", self.boundary - 1)
        self.assert_success()
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(self.counts("feedback")["read"], 32)
        self.assertEqual(self.counts("feedback")["swept-by-age"], 32)
        self.assertEqual(len(self.rows("feedback_swept")), 32)
        first_delete = next(index for index, (method, _) in enumerate(self.front.requests) if method == "DELETE")
        for page in (1, 2, 3):
            request = ("GET", f"{FEEDBACK_LIST_ROUTE}?page={page}")
            self.assertEqual(self.front.requests.count(request), 1)
            self.assertLess(self.front.requests.index(request), first_delete)

    def test_age_and_swept_chat_select_feedback_independently(self) -> None:
        self.front.add_chat("fixture-swept", self.boundary - 1)
        self.front.add_chat("fixture-control", int(NOW))
        self.front.add_feedback("fixture-old-rating", self.boundary - 1, chat_id="fixture-control")
        self.front.add_feedback("fixture-equal-rating", self.boundary, chat_id="fixture-control")
        self.front.add_feedback("fixture-young-rating", self.boundary + 1, chat_id="fixture-control")
        self.front.add_feedback("fixture-linked-rating", int(NOW), owner=BOB, chat_id="fixture-swept")
        self.assert_success()
        self.assertEqual(set(self.front.feedback), {"fixture-equal-rating", "fixture-young-rating"})
        self.assertEqual(self.counts("feedback"), {
            "read": 4, "unlisted": 0, "swept-by-age": 1, "swept-with-chat": 1, "swept-orphaned": 0,
            "swept-chat-deleted": 0, "held": 0, "gone": 0, "failed": 0,
        })
        aged = self.rows("feedback_swept")
        self.assertEqual(len(aged), 1)
        self.assertEqual(aged[0]["user_id"], ALICE)
        self.assertIsNone(aged[0]["chat_id"])
        self.assertEqual(aged[0]["detail"], {"feedback_id": "fixture-old-rating", "chat_id": "fixture-control"})
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["feedback"], ["fixture-linked-rating"])
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_candidates"], 2)

    def test_bad_feedback_listing_leaves_feedback_and_still_sweeps_chats(self) -> None:
        for failure in (
            owuifeedbackshapes.ID_KEY,
            owuifeedbackshapes.USER_ID_KEY,
            owuifeedbackshapes.UPDATED_AT_KEY,
            "HTTP 404",
        ):
            with self.subTest(failure=failure):
                self.reset_case()
                self.front.add_chat("fixture-chat", self.boundary - 1)
                self.front.add_feedback("fixture-valid-rating", self.boundary - 1, chat_id="fixture-chat")
                self.front.add_feedback("fixture-other-rating", self.boundary - 1)
                other = self.front.feedback["fixture-other-rating"]
                if failure == "HTTP 404":
                    self.front.overrides[("GET", f"{FEEDBACK_LIST_ROUTE}?page=1")] = Response(404, None)
                    read = 0
                elif failure == owuifeedbackshapes.UPDATED_AT_KEY:
                    other[failure] = "fictional time"
                    read = 2
                else:
                    del other[failure]
                    read = 2

                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["feedback"])
                self.assertEqual(
                    self.stage("feedback").detail,
                    f"read={read}, unlisted=0, swept-by-age=0, swept-with-chat=0, swept-orphaned=0, "
                    "swept-chat-deleted=0, held=0, gone=0, failed=1; "
                    "Open WebUI feedback listing could not be read.",
                )
                self.assertIn("logs open-webui", self.stage("feedback").fix)
                self.assertEqual(
                    [request for request in self.front.requests if request[0] == "DELETE"],
                    [("DELETE", "/api/v1/chats/fixture-chat")],
                )
                self.assertEqual(set(self.front.feedback), {"fixture-valid-rating", "fixture-other-rating"})
                self.assertEqual(self.rows("feedback_swept"), [])
                self.assertEqual(self.rows("chat_swept")[0]["detail"]["feedback"], [])

    def test_age_sweep_preserves_only_readable_chat_references(self) -> None:
        surviving_chat = "fixture-surviving-chat"
        self.front.add_chat(surviving_chat, int(NOW))
        expected_chats = {
            "fixture-absent-meta": None,
            "fixture-bad-meta": None,
            "fixture-bad-chat-reference": None,
            "fixture-bad-data": surviving_chat,
        }
        for feedback_id in expected_chats:
            self.front.add_feedback(feedback_id, self.boundary - 1, chat_id=surviving_chat)
        del self.front.feedback["fixture-absent-meta"][owuifeedbackshapes.META_KEY]
        self.front.feedback["fixture-bad-meta"][owuifeedbackshapes.META_KEY] = "fictional metadata"
        self.front.feedback["fixture-bad-chat-reference"][owuifeedbackshapes.META_KEY] = {
            owuifeedbackshapes.CHAT_ID_KEY: 42,
        }
        self.front.feedback["fixture-bad-data"][owuifeedbackshapes.DATA_KEY] = "fictional data"

        self.assert_success()
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(set(self.front.chats), {surviving_chat})
        self.assertEqual(self.counts("feedback")["swept-by-age"], len(expected_chats))
        self.assertEqual(
            [row["detail"] for row in self.rows("feedback_swept")],
            [{"feedback_id": feedback_id, "chat_id": chat_id} for feedback_id, chat_id in expected_chats.items()],
        )
        self.assertEqual(
            [request for request in self.front.requests if request[0] == "DELETE"],
            [("DELETE", owuifeedbackshapes.delete_path(feedback_id)) for feedback_id in expected_chats],
        )

    def test_delete_path_percent_quotes_the_whole_feedback_id(self) -> None:
        feedback_id = "fixture/rating?mark#hash%value"
        self.front.add_feedback(feedback_id, self.boundary - 1)
        path = owuifeedbackshapes.delete_path(feedback_id)
        self.assertEqual(path, "/api/v1/evaluations/feedback/fixture%2Frating%3Fmark%23hash%25value")

        self.assert_success()
        self.assertEqual(self.front.feedback, {})
        self.assertEqual([request for request in self.front.requests if request[0] == "DELETE"], [("DELETE", path)])

    def test_age_alone_drops_non_id_chat_references(self) -> None:
        for chat_id in (None, 42, {"text": MESSAGE}, MESSAGE):
            with self.subTest(chat_id=chat_id):
                self.reset_case()
                self.front.add_feedback("fixture-rating", self.boundary - 1, chat_id=chat_id)
                self.assert_success()
                self.assertEqual(self.rows("feedback_swept")[0]["detail"], {"feedback_id": "fixture-rating", "chat_id": None})
                self.assertNotIn(MESSAGE, "\n".join(self.host.audit_sql))

    def test_feedback_deletion_requires_true_and_continues_after_failure(self) -> None:
        for response in (Response(200, False), Response(500, None), OwuiError("fictitious failure")):
            with self.subTest(response=response):
                self.reset_case()
                for feedback_id in ("fixture-failed-rating", "fixture-next-rating"):
                    self.front.add_feedback(feedback_id, self.boundary - 1)
                self.front.overrides[("DELETE", "/api/v1/evaluations/feedback/fixture-failed-rating")] = response
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual(set(self.front.feedback), {"fixture-failed-rating"})
                self.assertEqual(self.counts("feedback")["failed"], 1)
                self.assertEqual(self.counts("feedback")["swept-by-age"], 1)
                self.assertIn("logs open-webui", self.stage("feedback").fix)
                self.assertEqual(len(self.rows("feedback_swept")), 1)


class DeletedChatFeedback(SweepCase):
    def test_deleted_chat_rating_requires_a_successful_control_read_for_each_not_found_status(self) -> None:
        chat_id, rating_id = "fixture-deleted-chat", "fixture-general-rating"
        chat_read = ("GET", f"/api/v1/chats/{chat_id}")
        rating_delete = ("DELETE", owuifeedbackshapes.delete_path(rating_id))
        for status in owuiturn.NOT_FOUND_STATUSES:
            for control_succeeds in (True, False):
                with self.subTest(status=status, control_succeeds=control_succeeds):
                    self.reset_case()
                    self.front.add_feedback(rating_id, int(NOW), owner=BOB, chat_id=chat_id, model_id=GENERAL_MODEL_ID)
                    self.front.overrides[chat_read] = Response(status, None)
                    if not control_succeeds:
                        self.front.overrides_by_call[("GET", "/api/v1/users/all", 2)] = Response(503, None)

                    code, out, err = self.sweep()

                    self.assertEqual((code, err), (0 if control_succeeds else 1, ""), out)
                    self.assertEqual(self.front.requests.count(chat_read), 1)
                    self.assertEqual(self.front.requests.count(("GET", "/api/v1/users/all")), 2)
                    self.assert_chat_checks_before_delete(chat_id)
                    deletes = [request for request in self.front.requests if request[0] == "DELETE"]
                    if control_succeeds:
                        self.assertEqual(deletes, [rating_delete])
                        self.assertEqual(self.front.feedback, {})
                        self.assert_feedback_selection(candidates=1, chat_deleted=1)
                        self.assert_feedback_swept(rating_id, chat_id, rater=BOB)
                    else:
                        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["feedback"])
                        self.assertEqual(self.stage("feedback").detail.partition("; ")[2],
                                         "Open WebUI deleted chat read failed.")
                        self.assertEqual(self.counts("feedback")["failed"], 1)
                        self.assertEqual(deletes, [])
                        self.assertEqual(set(self.front.feedback), {rating_id})
                        self.assert_feedback_selection(candidates=0, chat_deleted=0)
                        self.assertEqual(self.rows("feedback_swept"), [])

    def test_listed_or_missing_or_invalid_chat_references_need_no_chat_read(self) -> None:
        for chat_id, owner in (
            ("fixture-alice-chat", ALICE),
            ("fixture-bob-chat", BOB),
            (None, None),
            ("fictitious invalid chat id", None),
        ):
            with self.subTest(chat_id=chat_id, owner=owner):
                self.reset_case()
                if chat_id is not None and owner is not None:
                    self.front.add_chat(chat_id, int(NOW), owner=owner)
                rating_id = "fixture-alice-rating"
                self.front.add_feedback(rating_id, int(NOW), owner=ALICE, chat_id=chat_id, model_id=GENERAL_MODEL_ID)

                self.assert_success()

                self.assertEqual(set(self.front.feedback), {rating_id})
                self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
                self.assertEqual([path for method, path in self.front.requests
                                  if method == "GET" and path.startswith("/api/v1/chats/")], [
                    f"/api/v1/chats/list/user/{user['id']}?page=1" for user in self.front.users
                ])
                self.assert_feedback_selection(candidates=0, chat_deleted=0)
                self.assertEqual(self.rows("feedback_swept"), [])

    def test_unlisted_chat_that_reads_present_keeps_its_rating(self) -> None:
        chat_id, rating_id = "fixture-new-chat", "fixture-general-rating"
        self.front.add_feedback(rating_id, int(NOW), chat_id=chat_id, model_id=GENERAL_MODEL_ID)
        self.front.overrides[("GET", f"/api/v1/chats/{chat_id}")] = Response(200, {"id": chat_id})

        self.assert_success()

        self.assert_chat_checks_before_delete(chat_id)
        self.assertEqual(set(self.front.feedback), {rating_id})
        self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
        self.assert_feedback_selection(candidates=0, chat_deleted=0)
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_incomplete_chat_listing_prevents_chat_reads_and_deletion(self) -> None:
        expired_chat, deleted_chat = "fixture-expired-chat", "fixture-deleted-chat"
        rating_id = "fixture-general-rating"
        self.front.add_chat(expired_chat, self.boundary - 1)
        self.front.add_feedback(rating_id, int(NOW), chat_id=deleted_chat, model_id=GENERAL_MODEL_ID)
        self.front.overrides[("GET", f"/api/v1/chats/list/user/{BOB}?page=1")] = Response(503, None)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["chats", "sessions"])
        self.assertIn("Open WebUI chat listing was incomplete.", self.stage("sessions").detail)
        self.assertIn("logs open-webui", self.stage("sessions").fix)
        self.assertEqual(self.host.session_calls, [])
        self.assertEqual(self.host.document_calls, [("drops_ask", {}), ("candidates", {})])
        self.assertTrue(self.stage("documents").ok)
        for chat_id in (expired_chat, deleted_chat):
            self.assertNotIn(("GET", f"/api/v1/chats/{chat_id}"), self.front.requests)
        self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
        self.assertEqual(set(self.front.chats), {expired_chat})
        self.assertEqual(set(self.front.feedback), {rating_id})
        self.assertEqual(self.counts("feedback")["swept-chat-deleted"], 0)
        self.assertEqual(self.rows("retention_sweep"), [])
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_failed_chat_read_leaves_its_rating_and_other_deleted_chat_rating_goes(self) -> None:
        unread_chat, deleted_chat = "fixture-a-unread-chat", "fixture-b-deleted-chat"
        expired_chat = "fixture-expired-chat"
        kept_rating, swept_rating = "fixture-unread-rating", "fixture-deleted-rating"
        self.front.add_chat(expired_chat, self.boundary - 1)
        self.front.add_feedback(kept_rating, int(NOW), chat_id=unread_chat, model_id=GENERAL_MODEL_ID)
        self.front.add_feedback(swept_rating, int(NOW), owner=BOB, chat_id=deleted_chat, model_id=GENERAL_MODEL_ID)
        self.front.overrides[("GET", f"/api/v1/chats/{unread_chat}")] = OwuiError(MESSAGE)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["feedback"])
        self.assertEqual(self.stage("feedback").detail.partition("; ")[2], "Open WebUI deleted chat read failed.")
        assert_logs_fix(self, self.stage("feedback").fix, ("open-webui",), PRODUCTION_STACK)
        self.assertNotIn(MESSAGE, out)
        self.assertEqual(self.counts("feedback")["failed"], 1)
        self.assert_chat_checks_before_delete(unread_chat, deleted_chat)
        self.assertEqual([request for request in self.front.requests if request[0] == "DELETE"], [
            ("DELETE", f"/api/v1/chats/{expired_chat}"),
            ("DELETE", owuifeedbackshapes.delete_path(swept_rating)),
        ])
        self.assertEqual(set(self.front.feedback), {kept_rating})
        self.assert_feedback_selection(candidates=1, chat_deleted=1)
        self.assert_feedback_swept(swept_rating, deleted_chat, rater=BOB)

    def test_failed_delete_of_deleted_chat_rating_writes_no_feedback_row(self) -> None:
        chat_id, rating_id = "fixture-deleted-chat", "fixture-general-rating"
        self.front.add_feedback(rating_id, int(NOW), chat_id=chat_id, model_id=GENERAL_MODEL_ID)
        delete = ("DELETE", owuifeedbackshapes.delete_path(rating_id))
        self.front.overrides[delete] = Response(200, False)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["feedback"])
        self.assertEqual(self.counts("feedback")["failed"], 1)
        self.assert_chat_checks_before_delete(chat_id)
        self.assertEqual([request for request in self.front.requests if request[0] == "DELETE"], [delete])
        self.assertEqual(set(self.front.feedback), {rating_id})
        self.assert_feedback_selection(candidates=1, chat_deleted=0)
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_expired_rating_on_deleted_chat_is_swept_by_age_without_a_chat_read(self) -> None:
        chat_id, rating_id = "fixture-deleted-chat", "fixture-expired-rating"
        self.front.add_feedback(rating_id, self.boundary - 1, chat_id=chat_id, model_id=GENERAL_MODEL_ID)

        self.assert_success()

        self.assertNotIn(("GET", f"/api/v1/chats/{chat_id}"), self.front.requests)
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(self.counts("feedback")["swept-by-age"], 1)
        self.assert_feedback_selection(candidates=1, chat_deleted=0)
        self.assert_feedback_swept(rating_id, chat_id, rater=ALICE)


class UnlistedFeedback(SweepCase):
    def test_complete_listing_still_reads_ids_once_after_last_page_and_no_records(self) -> None:
        for size, last_page in ((0, 1), (32, 3)):
            with self.subTest(size=size):
                self.reset_case()
                for index in range(size):
                    self.front.add_feedback(f"fixture-listed-{index}", int(NOW))

                self.assert_success()

                ids = ("GET", FEEDBACK_IDS_ROUTE)
                self.assertEqual(self.front.requests.count(ids), 1)
                self.assertLess(self.events.index(("GET", owuifeedbackshapes.page_path(last_page))),
                                self.events.index(ids))
                self.assertEqual(self.counts("feedback")["read"], size)
                self.assertEqual(self.counts("feedback")["unlisted"], 0)
                for rating in self.front.feedback:
                    self.assertNotIn(("GET", owuifeedbackshapes.delete_path(rating)), self.front.requests)

    def test_deleted_accounts_general_rating_goes_when_its_chat_reads_gone(self) -> None:
        chat, rating = "fixture-departed-chat", "fixture-departed-rating"
        self.front.add_chat(chat, int(NOW), owner=BOB)
        self.front.add_feedback(rating, int(NOW), owner=BOB, chat_id=chat, model_id=GENERAL_MODEL_ID)
        self.front.add_feedback("fixture-listed", int(NOW))
        self.front.delete_account(BOB)

        self.assert_success()

        path = owuifeedbackshapes.delete_path(rating)
        self.assertEqual([method for method, target in self.front.requests if target == path], ["GET", "DELETE"])
        self.assertLess(self.events.index(("GET", path)), self.events.index(("GET", f"/api/v1/chats/{chat}")))
        self.assertEqual(set(self.front.feedback), {"fixture-listed"})
        self.assert_feedback_selection(candidates=1, chat_deleted=1)
        self.assert_feedback_swept(rating, chat, rater=BOB)
        self.assertEqual(self.counts("feedback")["read"], 1)
        self.assertEqual(self.counts("feedback")["unlisted"], 1)
        intent, = self.rows("retention_sweep")
        self.assertEqual(intent["detail"]["feedback_read"], 1)
        self.assertEqual(intent["detail"]["feedback_unlisted"], 1)

    def test_rating_without_chat_waits_until_past_the_age_boundary(self) -> None:
        self.front.add_feedback("fixture-at-cutoff", self.boundary, owner=BOB)
        self.front.add_feedback("fixture-before-cutoff", self.boundary - 1, owner=BOB)
        self.front.delete_account(BOB)

        self.assert_success()

        self.assertEqual(set(self.front.feedback), {"fixture-at-cutoff"})
        self.assertEqual(self.counts("feedback")["unlisted"], 2)
        self.assertEqual(self.counts("feedback")["swept-by-age"], 1)
        row, = self.rows("feedback_swept")
        self.assertEqual(row["detail"], {"feedback_id": "fixture-before-cutoff", "chat_id": None})

    def test_legal_rating_requires_confirmation_and_withdrawal_of_any_kept_copy(self) -> None:
        self.kept_turns = "60d"
        chat, rating = "fixture-absent-chat", "fixture-departed-legal"
        cutoff = int(NOW) - keptturns.CONFIRMATION_MARGIN_SECONDS
        for copied, confirmed in ((True, True), (False, False), (False, True)):
            with self.subTest(copied=copied, confirmed=confirmed):
                self.reset_case()
                stamp = cutoff - 1 if confirmed else cutoff
                self.front.add_chat(chat, stamp, owner=BOB)
                self.front.add_feedback(rating, stamp, owner=BOB, chat_id=chat, model_id=LEGAL_PIPE_ID)
                self.front.delete_account(BOB)
                self.host.add_capture_row(rating, stamp, chat_id=chat, chat_present=False)
                if copied:
                    self.host.kept_rows[rating] = stamp
                    self.host.kept_chats[rating] = chat
                    self.front.overrides_by_call[("GET", f"/api/v1/chats/{chat}", 1)] = OwuiError(MESSAGE)

                code, out, err = self.sweep()

                self.assertEqual((code, err), (1 if copied else 0, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["exits"] if copied else [])
                self.assertEqual(self.host.kept_rows, {rating: stamp} if copied else {})
                held = copied or not confirmed
                self.assertEqual(self.counts("feedback")["unlisted"], 1)
                self.assertEqual(self.counts("feedback")["held"], int(held))
                self.assert_feedback_selection(candidates=1, chat_deleted=int(not held))
                path = owuifeedbackshapes.delete_path(rating)
                methods = [method for method, target in self.front.requests if target == path]
                if held:
                    self.assertEqual(methods, ["GET"])
                    self.assertIn(rating, self.front.feedback)
                    self.assertEqual(self.rows("feedback_swept"), [])
                else:
                    self.assertEqual(methods, ["GET", "GET", "DELETE"])
                    self.assertEqual(self.front.feedback, {})
                    self.assert_feedback_swept(rating, chat, rater=BOB)

    def test_another_owners_chat_keeps_its_rating_until_swept(self) -> None:
        for expired in (False, True):
            with self.subTest(expired=expired):
                self.reset_case()
                chat, rating = "fixture-shared-chat", "fixture-shared-rating"
                self.front.add_chat(chat, self.boundary - 1 if expired else int(NOW), owner=ALICE)
                self.front.add_feedback(rating, int(NOW), owner=BOB, chat_id=chat)
                self.front.delete_account(BOB)

                self.assert_success()

                self.assertEqual(self.counts("feedback")["unlisted"], 1)
                self.assertEqual(self.counts("feedback")["swept-with-chat"], int(expired))
                if expired:
                    self.assertEqual(self.front.feedback, {})
                    row, = self.rows("chat_swept")
                    self.assertEqual(row["chat_id"], chat)
                    self.assertEqual(row["detail"]["feedback"], [rating])
                else:
                    self.assertIn(chat, self.front.chats)
                    self.assertIn(rating, self.front.feedback)

    def test_current_raters_rating_posted_after_listing_is_read_and_kept(self) -> None:
        chat, rating = "fixture-current-chat", "fixture-late-rating"
        self.front.add_chat(chat, int(NOW))
        self.front.add_feedback(rating, int(NOW), chat_id=chat)
        self.front.overrides[("GET", owuifeedbackshapes.page_path(1))] = Response(200, {"items": [], "total": 0})

        self.assert_success()

        self.assertIn(("GET", owuifeedbackshapes.delete_path(rating)), self.front.requests)
        self.assertEqual(self.counts("feedback")["read"], 0)
        self.assertEqual(self.counts("feedback")["unlisted"], 1)
        self.assertIn(rating, self.front.feedback)

    def test_missing_record_counts_gone_and_next_unlisted_rating_still_goes(self) -> None:
        gone, expired = "fixture-vanished", "fixture-expired"
        self.front.add_feedback(gone, int(NOW), owner=BOB)
        self.front.add_feedback(expired, self.boundary - 1, owner=BOB)
        self.front.delete_account(BOB)
        self.front.overrides[("GET", owuifeedbackshapes.delete_path(gone))] = Response(404, None)

        self.assert_success()

        self.assertEqual(self.counts("feedback")["gone"], 1)
        self.assertEqual(self.counts("feedback")["unlisted"], 1)
        self.assertEqual(self.counts("feedback")["swept-by-age"], 1)
        self.assertEqual(set(self.front.feedback), {gone})
        row, = self.rows("feedback_swept")
        self.assertEqual(row["detail"]["feedback_id"], expired)

    def assert_unlisted_failure(self, *, gone: int = 0) -> None:
        remaining = set(self.front.feedback)
        self.front.delete_account(BOB)
        self.front.add_feedback("fixture-listed-expired", self.boundary - 1)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["feedback"])
        self.assertEqual(self.stage("feedback").detail.partition("; ")[2],
                         "Open WebUI unlisted feedback could not be read.")
        assert_logs_fix(self, self.stage("feedback").fix, ("open-webui",), PRODUCTION_STACK)
        counts = self.counts("feedback")
        self.assertEqual((counts["gone"], counts["unlisted"], counts["swept-by-age"]), (gone, 0, 1))
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unlisted"], 0)
        self.assertEqual(set(self.front.feedback), remaining)
        self.assertEqual([request for request in self.front.requests if request[0] == "DELETE"],
                         [("DELETE", owuifeedbackshapes.delete_path("fixture-listed-expired"))])
        row, = self.rows("feedback_swept")
        self.assertEqual(row["detail"]["feedback_id"], "fixture-listed-expired")
        self.assertNotIn(MESSAGE, out)

    def test_ids_failure_rejects_every_row_before_any_record_read(self) -> None:
        valid = {"id": "fixture-first", "user_id": BOB, "updated_at": self.boundary - 1}
        failures = (
            OwuiError(MESSAGE), Response(503, None), Response(200, {"items": []}),
            Response(200, [valid, {**valid, "id": None}]),
            Response(200, [valid, {**valid, "id": "fixture-second", "user_id": ""}]),
            Response(200, [valid, {**valid, "id": "fixture-second", "updated_at": True}]),
        )
        for installed in (False, True):
            for failure in failures:
                with self.subTest(installed=installed, failure=failure), command_form(installed):
                    self.reset_case()
                    self.front.add_feedback("fixture-first", self.boundary - 1, owner=BOB)
                    self.front.overrides[("GET", FEEDBACK_IDS_ROUTE)] = failure

                    self.assert_unlisted_failure()

                    self.assertNotIn(("GET", owuifeedbackshapes.delete_path("fixture-first")), self.front.requests)

    def test_failed_record_read_discards_prior_records_and_keeps_gone_count(self) -> None:
        first, gone, last = "fixture-first", "fixture-gone", "fixture-last"
        failures = (
            OSError(MESSAGE), Response(500, None), Response(200, []), Response(200, {"id": first}),
        )
        cases: list[tuple[tuple[str, ...], OSError | Response]] = [
            ((first, last), failure) for failure in failures
        ]
        cases.append(((first, gone, last), Response(500, None)))
        for installed in (False, True):
            for ratings, failure in cases:
                with self.subTest(installed=installed, ratings=ratings, failure=failure), command_form(installed):
                    self.reset_case()
                    for index, rating in enumerate(ratings):
                        self.front.add_feedback(rating, self.boundary - 1 - index, owner=BOB)
                    self.front.overrides[("GET", owuifeedbackshapes.delete_path(gone))] = Response(404, None)
                    self.front.overrides[("GET", owuifeedbackshapes.delete_path(last))] = failure

                    self.assert_unlisted_failure(gone=int(gone in ratings))

                    self.assertEqual(
                        [path for method, path in self.front.requests
                         if method == "GET" and path.startswith(owuifeedbackshapes.FEEDBACK_DELETE_ROUTE + "/")],
                        [owuifeedbackshapes.delete_path(rating) for rating in ratings],
                    )

    def test_failed_listing_skips_ids(self) -> None:
        self.front.overrides[("GET", owuifeedbackshapes.page_path(1))] = Response(500, None)
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertNotIn(("GET", FEEDBACK_IDS_ROUTE), self.front.requests)

    def test_unlisted_record_text_stays_out_of_reports_audit_and_reprs(self) -> None:
        rating = "fixture-private-rating"
        self.front.add_feedback(rating, self.boundary - 1, owner=BOB)
        self.front.delete_account(BOB)
        record = self.front.feedback[rating]
        code, out, err = self.sweep()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(("GET", owuifeedbackshapes.delete_path(rating)), self.front.requests)
        for text in (out, err, repr(self.stages), repr(self.front.clients), repr(self.host.calls),
                     repr(audit_batches(self.host)), repr(Response(200, record)),
                     repr(owuifeedbackshapes.read_listed_item(record)), *self.host.audit_sql):
            self.assertNotIn(COMMENT, text)
            self.assertNotIn(TITLE, text)


class CapturedFeedback(SweepCase):
    kept_turns = "60d"

    def assert_unreadable_capture(self, released: int) -> None:
        counts = self.counts("capture")
        self.assertEqual(counts["unreadable"], 1)
        self.assertEqual(counts["released"], released)
        capture, = self.rows("kept_turns_capture")
        self.assertEqual(capture["detail"], {**counts, "outcome": "ok"})

    def test_released_legal_rating_follows_each_deletion_rule(self) -> None:
        rating_id, chat_id = "fixture-unreadable-rating", "fixture-unreadable-chat"
        for reason in ("swept-by-age", "swept-with-chat", "swept-chat-deleted", "swept-orphaned"):
            with self.subTest(reason=reason):
                interval = "7d" if reason == "swept-by-age" else "90d"
                self.reset_case(interval)
                cutoff = retention.cutoff(NOW, interval)
                stamp = int(NOW) - keptturns.UNREADABLE_HOLD_SECONDS - 1
                if reason == "swept-by-age":
                    stamp = min(stamp, cutoff - 1)
                    self.front.add_chat(chat_id, int(NOW))
                elif reason == "swept-with-chat":
                    self.front.add_chat(chat_id, cutoff - 1)
                self.front.add_feedback(rating_id, stamp, chat_id=chat_id, model_id=LEGAL_PIPE_ID)
                if reason == "swept-orphaned":
                    self.host.add_capture_row(rating_id, stamp, chat_id=chat_id, chat_present=False)
                    self.host.capture_rows[-1][owuifeedbackshapes.ANSWER_KEY] = 3
                    prior = audit.AuditRow(
                        run_id=str(uuid.uuid4()), kind="chat_swept", actor_user_id=ADMIN,
                        user_id=ALICE, chat_id=chat_id, kb_ids=(), detail={"files": [], "feedback": []},
                    )
                    self.assertIsNone(audit.write_rows(self.host, RENDERED, (prior,)))
                else:
                    self.host.add_unreadable_marker(rating_id, stamp)

                self.assert_success()

                self.assert_unreadable_capture(released=1)
                self.assertEqual(self.front.feedback, {})
                self.assertEqual(self.counts("feedback")[reason], 1)
                self.assertEqual(self.counts("feedback")["held"], 0)
                self.assert_feedback_selection(candidates=1, chat_deleted=int(reason == "swept-chat-deleted"))
                if reason == "swept-with-chat":
                    chat, = self.rows("chat_swept")
                    self.assertEqual(chat["chat_id"], chat_id)
                    self.assertEqual(chat["detail"]["feedback"], [rating_id])
                    self.assertEqual(self.rows("feedback_swept"), [])
                else:
                    self.assert_feedback_swept(rating_id, chat_id, rater=ALICE)

    def test_unreadable_hold_and_edits_protect_legal_ratings_on_a_deleted_chat(self) -> None:
        chat_id, rating_id = "fixture-missing-chat", "fixture-held-rating"
        path = owuifeedbackshapes.delete_path(rating_id)
        edge = int(NOW) - keptturns.UNREADABLE_HOLD_SECONDS
        old = edge - 2
        inside = edge + 1
        for case, model, stamp, listed, current in (
            ("inside", LEGAL_PIPE_ID, inside, inside, inside),
            ("edited before listing", LEGAL_PIPE_ID, old, old + 1, old + 1),
            ("edited before item read", LEGAL_PIPE_ID, old, old, old + 1),
            ("General", GENERAL_MODEL_ID, inside, inside, inside),
        ):
            with self.subTest(case=case):
                self.reset_case("90d")
                general = model == GENERAL_MODEL_ID
                self.host.add_unreadable_marker(rating_id, stamp)
                self.front.add_feedback(rating_id, listed, chat_id=chat_id, model_id=model)
                if current != listed:
                    self.front.overrides[("GET", path)] = Response(200, {owuifeedbackshapes.UPDATED_AT_KEY: current})

                self.assert_success()

                self.assert_unreadable_capture(released=int(stamp < edge))
                self.assert_feedback_selection(candidates=1, chat_deleted=int(general))
                self.assertEqual(self.counts("feedback")["held"], int(not general))
                intent, = self.rows("retention_sweep")
                unconfirmed = model == LEGAL_PIPE_ID and (stamp >= edge or listed != stamp)
                self.assertEqual(intent["detail"]["feedback_unconfirmed"], int(unconfirmed))
                methods = [method for method, target in self.front.requests if target == path]
                if general:
                    self.assertEqual(methods, ["DELETE"])
                    self.assertEqual(self.front.feedback, {})
                    self.assert_feedback_swept(rating_id, chat_id, rater=ALICE)
                else:
                    self.assertEqual(methods, ["GET"] if current != listed else [])
                    self.assertIn(rating_id, self.front.feedback)
                    self.assertEqual(self.rows("feedback_swept"), [])

    def test_next_sweep_marks_the_kept_copy_of_a_released_rating_swept_by_age(self) -> None:
        rating_id = "fixture-earlier-copy"
        stamp = min(self.boundary, int(NOW) - keptturns.UNREADABLE_HOLD_SECONDS) - 1
        self.host.kept_rows[rating_id] = stamp - 1
        self.host.add_unreadable_marker(rating_id, stamp)
        self.front.add_feedback(rating_id, stamp, model_id=LEGAL_PIPE_ID)

        self.assert_success()

        self.assert_unreadable_capture(released=1)
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(self.rows("feedback_swept")[0]["detail"], {"feedback_id": rating_id, "chat_id": None})
        self.assertEqual(self.host.kept_marks["rating_swept_at"], set())
        self.host.capture_rows.clear()
        self.stages.clear()
        self.assert_success()

        self.assertEqual(self.counts("exits")["marked"], 1)
        self.assertEqual(self.counts("exits")["withdrawn"], 0)
        self.assertEqual(self.host.kept_marks["rating_swept_at"], {rating_id})
        self.assertEqual(self.host.kept_rows, {rating_id: stamp - 1})

    def test_capture_starts_at_the_switch_and_releases_an_earlier_rating_by_age(self) -> None:
        switch = self.boundary - DAY_SECONDS
        self.host.since = switch
        before, edge, after = "fixture-before", "fixture-edge", "fixture-after"
        for rating, stamp in ((before, switch - 1), (edge, switch), (after, switch + 1)):
            self.front.add_feedback(rating, stamp, model_id=LEGAL_PIPE_ID)
            self.host.add_capture_row(rating, stamp)
        self.host.capture_write_replies.append((0, f"{edge}|new\n{after}|new\n"))

        self.assert_success()

        self.assertEqual(self.host.kept_rows, {edge: switch, after: switch + 1})
        self.assertEqual([row["detail"]["feedback_id"] for row in self.rows("feedback_swept")],
                         [before, edge, after])
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(self.counts("feedback")["held"], 0)
        self.assertEqual(self.counts("feedback")["swept-by-age"], 3)
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 0)
        counts = {
            "read": 3, "new": 2, "changed": 0, "unchanged": 0, "stale": 0,
            "unreadable": 0, "uncopied": 1, "released": 0, "since": switch,
        }
        self.assertEqual(self.counts("capture"), counts)
        self.assertEqual(self.rows("kept_turns_capture")[0]["detail"], {**counts, "outcome": "ok"})

    def test_rating_flipped_after_the_switch_replaces_its_copy(self) -> None:
        rating = "fixture-revised-thumb"
        switch = self.boundary + DAY_SECONDS
        self.host.since = switch
        for stamp, thumb, outcome in ((switch, 1, "new"), (switch + 1, -1, "changed")):
            self.stages.clear()
            self.host.capture_rows.clear()
            self.front.add_feedback(rating, stamp, model_id=LEGAL_PIPE_ID)
            self.host.add_capture_row(rating, stamp, rating=thumb)
            self.host.capture_write_replies.append((0, f"{rating}|{outcome}\n"))

            self.assert_success()

            self.assertEqual(self.counts("capture")[outcome], 1)
            self.assertEqual(self.host.kept_rows, {rating: stamp})
            self.assertEqual(self.rows("kept_turns_capture")[-1]["detail"]["since"], switch)

    def test_unreadable_ratings_leave_only_before_the_switch_when_no_copy_remains(self) -> None:
        chat = "fixture-paper-boat"
        cutoff = retention.cutoff(NOW, self.kept_turns)
        for switch in (self.boundary + 1, cutoff - 2):
            with self.subTest(switch=switch):
                self.reset_case()
                self.host.since = switch
                self.front.add_chat(chat, self.boundary - 1)
                for rating, stamp in (
                    ("fixture-before", switch - 1), ("fixture-at", switch), ("fixture-after", switch + 1),
                ):
                    self.front.add_feedback(rating, stamp, chat_id=chat, model_id=LEGAL_PIPE_ID)
                    self.host.capture_rows.append({"id": rating, "unreadable": True})

                self.assert_success()

                self.assertEqual(self.front.chats, {})
                self.assertEqual(set(self.front.feedback), {"fixture-at", "fixture-after"})
                self.assertEqual(self.counts("capture")["unreadable"], 3)
                self.assertEqual(self.counts("feedback")["held"], 2)
                self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 2)
                self.assertEqual(self.rows("chat_swept")[0]["detail"]["feedback"], ["fixture-before"])
                self.assertIn(("DELETE", owuifeedbackshapes.delete_path("fixture-before")), self.front.requests)

    def test_unknown_remaining_copies_hold_an_unreadable_pre_switch_rating(self) -> None:
        rating = "fixture-unknown-copy"
        stamp = self.boundary - 1
        self.host.since = self.boundary
        self.host.exits_rc = 1
        self.front.add_feedback(rating, stamp, model_id=LEGAL_PIPE_ID)
        self.host.capture_rows.append({"id": rating, "unreadable": True})
        self.host.kept_rows[rating] = stamp

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["exits"])
        self.assertIn(rating, self.front.feedback)
        self.assertEqual(self.counts("feedback")["held"], 1)
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_pre_switch_rating_updated_after_listing_survives_the_delete_check(self) -> None:
        rating = "fixture-moving-stamp"
        self.host.since = self.boundary
        self.front.add_feedback(rating, self.boundary - 1, model_id=LEGAL_PIPE_ID)
        self.host.capture_rows.append({"id": rating, "unreadable": True})
        path = owuifeedbackshapes.delete_path(rating)
        self.front.overrides[("GET", path)] = Response(200, {owuifeedbackshapes.UPDATED_AT_KEY: self.boundary})

        self.assert_success()

        self.assertEqual([method for method, target in self.front.requests if target == path], ["GET"])
        self.assertIn(rating, self.front.feedback)
        self.assertEqual(self.counts("feedback")["held"], 1)
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_no_switch_is_recorded_between_the_switch_read_and_the_capture(self) -> None:
        sync_path = backuplock.ANNOUNCEMENTS_SYNC_LOCK.path
        held: list[tuple[str, bool]] = []
        run = self.host.run

        def observe(argv: Command, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            sql = kwargs.get("input") or ""
            if tuple(argv) == EXITS_PSQL and "FROM public.keeping_switches" in sql:
                held.append(("switch", sync_path in self.host.guard.locks))
            elif tuple(argv) in (CAPTURE_PSQL, CAPTURE_WRITE_PSQL):
                held.append(("capture", sync_path in self.host.guard.locks))
            elif tuple(argv) == EXITS_PSQL:
                held.append(("exits", sync_path in self.host.guard.locks))
            return run(argv, **kwargs)

        rating = "fixture-locked-capture"
        self.front.add_feedback(rating, KEEPING_SINCE + 1, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(rating, KEEPING_SINCE + 1)
        self.host.capture_write_replies.append((0, f"{rating}|new\n"))
        with patch.object(self.host, "run", side_effect=observe):
            self.assert_success()

        self.assertEqual(held[0], ("switch", True))
        self.assertIn(("capture", True), held)
        self.assertTrue(all(locked for stage, locked in held if stage in ("switch", "capture")))
        self.assertTrue(all(not locked for stage, locked in held if stage == "exits"))
        self.assertNotIn(sync_path, self.host.guard.locks)

    def test_a_sync_holding_its_lock_past_the_wait_fails_the_capture_alone(self) -> None:
        sync_path = backuplock.ANNOUNCEMENTS_SYNC_LOCK.path
        holder = backuplock.Record("gideon announcements sync", os.getpid() + 1, datetime.fromtimestamp(NOW, UTC))
        self.host.guard.locks[sync_path] = holder.to_json()
        rating = "fixture-waiting-capture"
        self.front.add_feedback(rating, KEEPING_SINCE + 1, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(rating, KEEPING_SINCE + 1)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["capture"])
        self.assertIn("announcements sync", self.stage("capture").detail)
        self.assertNotIn(CAPTURE_PSQL, self.host.calls)
        self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
        self.assertEqual(self.host.kept_rows, {})
        self.assertIn(rating, self.front.feedback)
        self.assertEqual(self.counts("feedback")["held"], 1)
        self.assertEqual(self.host.guard.locks, {sync_path: holder.to_json()})
        self.assertGreater(sum(self.sleeps), 0)

    def test_missing_or_failed_switch_holds_ratings_and_expires_only_by_interval(self) -> None:
        cutoff = retention.cutoff(NOW, self.kept_turns)
        rating = "fixture-unknown-notice"
        for rc in (0, 2):
            with self.subTest(rc=rc):
                self.reset_case()
                self.host.since = None
                self.host.switch_rc = rc
                self.front.add_feedback(rating, self.boundary - 1, model_id=LEGAL_PIPE_ID)
                self.host.add_capture_row(rating, self.boundary - 1)
                self.host.kept_rows = {"fixture-too-old": cutoff - 1, rating: cutoff}

                code, out, err = self.sweep()

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["capture"])
                self.assertIn("announcements sync", self.stage("capture").fix)
                self.assertIn("since=null", self.stage("capture").detail)
                self.assertNotIn(MESSAGE, out)
                self.assertNotIn(MESSAGE, repr(self.rows("kept_turns_capture")))
                self.assertNotIn(CAPTURE_PSQL, self.host.calls)
                self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
                self.assertEqual(self.host.kept_rows, {rating: cutoff})
                self.assertIn(rating, self.front.feedback)
                self.assertEqual(self.counts("feedback")["held"], 1)
                self.assertEqual(self.counts("exits")["expired"], 1)
                self.assertEqual(self.rows("kept_turns_capture")[0]["detail"], {
                    "read": 0, "new": 0, "changed": 0, "unchanged": 0, "stale": 0,
                    "unreadable": 0, "uncopied": 0, "released": 0, "since": None, "outcome": "failed",
                })

    def test_switching_back_releases_the_old_copy_with_or_without_an_intervening_sweep(self) -> None:
        rating = "fixture-first-notice"
        stamp = self.boundary - 1
        for intervening in (False, True):
            with self.subTest(intervening=intervening):
                self.reset_case("60d")
                self.host.since = stamp - 1
                self.front.add_feedback(rating, stamp, model_id=LEGAL_PIPE_ID)
                self.host.add_capture_row(rating, stamp)
                self.host.capture_write_replies.append((0, f"{rating}|new\n"))
                self.assert_success()
                self.assertEqual(self.host.kept_rows, {rating: stamp})
                self.assertIn(rating, self.front.feedback)
                if intervening:
                    self.stages.clear()
                    self.host.files[SITE] = files(kept_turns="off")[SITE]
                    self.assert_success()
                    self.assertEqual(self.counts("exits")["dropped"], 1)
                    self.assertEqual(self.front.feedback, {})
                    self.host.capture_rows.clear()
                self.stages.clear()
                self.host.files[SITE] = files(kept_turns=self.kept_turns)[SITE]
                self.host.since = stamp + 1
                self.assert_success()

                self.assertEqual(self.counts("capture")["since"], stamp + 1)
                self.assertEqual(self.counts("exits")["expired"], int(not intervening))
                self.assertEqual(self.host.kept_rows, {})
                self.assertEqual(self.front.feedback, {})
                self.assertEqual([row["detail"]["feedback_id"] for row in self.rows("feedback_swept")], [rating])

    def test_deleted_chat_rating_waits_for_its_kept_copy_to_leave(self) -> None:
        chat_id, rating_id = "fixture-deleted-legal-chat", "fixture-legal-rating"
        stamp = int(NOW) - keptturns.CONFIRMATION_MARGIN_SECONDS - 1
        chat_read = ("GET", f"/api/v1/chats/{chat_id}")
        rating_path = owuifeedbackshapes.delete_path(rating_id)
        for exits_can_read in (False, True):
            with self.subTest(exits_can_read=exits_can_read):
                self.reset_case()
                self.front.add_feedback(rating_id, stamp, chat_id=chat_id, model_id=LEGAL_PIPE_ID)
                self.host.add_capture_row(rating_id, stamp, chat_id=chat_id, chat_present=False)
                self.host.kept_rows[rating_id] = stamp
                self.host.kept_chats[rating_id] = chat_id
                if not exits_can_read:
                    self.front.overrides_by_call[(*chat_read, 1)] = OwuiError("fictitious exits chat read failure")

                code, out, err = self.sweep()

                self.assertEqual((code, err), (0 if exits_can_read else 1, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok],
                                 [] if exits_can_read else ["exits"])
                self.assertEqual(self.front.requests.count(chat_read), 2)
                self.assert_chat_checks_before_delete(chat_id)
                self.assertEqual(self.counts("capture")["uncopied"], 1)
                self.assertEqual(self.counts("exits")["withdrawn"], int(exits_can_read))
                self.assertEqual(self.counts("feedback")["held"], int(not exits_can_read))
                self.assert_feedback_selection(candidates=1, chat_deleted=int(exits_can_read))
                rating_requests = [method for method, path in self.front.requests if path == rating_path]
                if exits_can_read:
                    self.assertEqual(self.host.kept_rows, {})
                    self.assertEqual(self.front.feedback, {})
                    self.assertEqual(rating_requests, ["GET", "DELETE"])
                    withdrawn = next(index for index, (kind, sql) in enumerate(self.events)
                                     if kind == "exits" and sql.startswith("WITH withdrawn AS ("))
                    self.assertLess(withdrawn, self.events.index(("GET", rating_path)))
                    self.assert_feedback_swept(rating_id, chat_id, rater=ALICE)
                else:
                    self.assertEqual(self.host.kept_rows, {rating_id: stamp})
                    self.assertEqual(set(self.front.feedback), {rating_id})
                    self.assertEqual(rating_requests, [])
                    self.assertEqual(self.rows("feedback_swept"), [])

    def test_deleted_chat_rating_without_a_copy_requires_capture_confirmation(self) -> None:
        chat_id, rating_id = "fixture-deleted-legal-chat", "fixture-uncopied-rating"
        rating_path = owuifeedbackshapes.delete_path(rating_id)
        confirmation_boundary = int(NOW) - keptturns.CONFIRMATION_MARGIN_SECONDS
        for stamp, confirmed in ((confirmation_boundary - 1, True), (confirmation_boundary, False)):
            with self.subTest(confirmed=confirmed):
                self.reset_case()
                self.front.add_feedback(rating_id, stamp, owner=BOB, chat_id=chat_id, model_id=LEGAL_PIPE_ID)
                self.host.add_capture_row(rating_id, stamp, chat_id=chat_id, chat_present=False)

                self.assert_success()

                self.assert_chat_checks_before_delete(chat_id)
                self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
                self.assertEqual(self.host.kept_rows, {})
                self.assertEqual(self.counts("capture")["uncopied"], 1)
                self.assertEqual(self.counts("feedback")["held"], int(not confirmed))
                self.assert_feedback_selection(candidates=1, chat_deleted=int(confirmed))
                self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], int(not confirmed))
                rating_requests = [method for method, path in self.front.requests if path == rating_path]
                if confirmed:
                    self.assertEqual(self.front.feedback, {})
                    self.assertEqual(rating_requests, ["GET", "DELETE"])
                    self.assert_feedback_swept(rating_id, chat_id, rater=BOB)
                else:
                    self.assertEqual(set(self.front.feedback), {rating_id})
                    self.assertEqual(rating_requests, [])
                    self.assertEqual(self.rows("feedback_swept"), [])

    def test_confirmed_orphan_is_swept_as_an_orphan_without_a_chat_read(self) -> None:
        chat_id, rating_id = "fixture-previously-swept-chat", "fixture-confirmed-orphan"
        stamp = int(NOW) - keptturns.CONFIRMATION_MARGIN_SECONDS - 1
        self.front.add_feedback(rating_id, stamp, owner=BOB, chat_id=chat_id, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(rating_id, stamp, chat_id=chat_id, chat_present=False)
        self.host.capture_write_replies.append((0, f"{rating_id}|new\n"))
        prior = audit.AuditRow(
            run_id=str(uuid.uuid4()), kind="chat_swept", actor_user_id=ADMIN,
            user_id=ALICE, chat_id=chat_id, kb_ids=(), detail={"files": [], "feedback": []},
        )
        self.assertIsNone(audit.write_rows(self.host, RENDERED, (prior,)))

        self.assert_success()

        self.assertNotIn(("GET", f"/api/v1/chats/{chat_id}"), self.front.requests)
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(self.counts("feedback")["swept-orphaned"], 1)
        self.assert_feedback_selection(candidates=1, chat_deleted=0)
        self.assert_feedback_swept(rating_id, chat_id, rater=BOB)

    def _confirmed_rating(self) -> tuple[str, int]:
        feedback_id = "fixture-captured-rating"
        updated_at = self.boundary - 2
        self.front.add_feedback(feedback_id, updated_at, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(feedback_id, updated_at)
        self.host.capture_write_replies.append((0, f"{feedback_id}|new\n"))
        return feedback_id, updated_at

    def test_failed_capture_holds_legal_ratings_by_age_and_with_their_chat(self) -> None:
        chat_id, upload_id = "fixture-expired-chat", UPLOAD
        self.front.add_chat(chat_id, self.boundary - 1, file_ids=(upload_id,))
        aged, linked, general = "fixture-aged-legal", "fixture-linked-legal", "fixture-general"
        self.front.add_feedback(aged, self.boundary - 1, model_id=LEGAL_PIPE_ID)
        self.front.add_feedback(linked, int(NOW), chat_id=chat_id, model_id=LEGAL_PIPE_ID)
        self.front.add_feedback(general, self.boundary - 1, model_id=GENERAL_MODEL_ID)
        self.host.capture_read_rc = 2
        kept_boundary = retention.cutoff(NOW, self.kept_turns)
        self.host.kept_rows = {
            "fixture-expired-copy": kept_boundary - 1,
            "fixture-retained-copy": kept_boundary,
        }

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["capture"])
        self.assertIn("exit code 2", self.stage("capture").detail)
        self.assertIn("logs postgres", self.stage("capture").fix)
        self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
        self.assertEqual(set(self.front.feedback), {aged, linked})
        self.assertEqual(self.front.chats, {})
        self.assertEqual(self.front.uploads, {})
        self.assertEqual([request for request in self.front.requests if request[0] == "DELETE"], [
            ("DELETE", f"/api/v1/chats/{chat_id}"), ("DELETE", f"/api/v1/files/{upload_id}"),
            ("DELETE", owuifeedbackshapes.delete_path(general)),
        ])
        for feedback_id in (aged, linked):
            self.assertNotIn(("GET", owuifeedbackshapes.delete_path(feedback_id)), self.front.requests)
        self.assertEqual(self.counts("feedback"), {
            "read": 3, "unlisted": 0, "swept-by-age": 1, "swept-with-chat": 0, "swept-orphaned": 0,
            "swept-chat-deleted": 0, "held": 2, "gone": 0, "failed": 0,
        })
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 2)
        self.assertEqual(self.rows("chat_swept")[0]["detail"]["feedback"], [])
        self.assertEqual([row["detail"]["feedback_id"] for row in self.rows("feedback_swept")], [general])
        counts = {
            "read": 0, "new": 0, "changed": 0, "unchanged": 0, "stale": 0,
            "unreadable": 0, "uncopied": 0, "released": 0, "since": KEEPING_SINCE,
        }
        self.assertEqual(self.counts("capture"), counts)
        capture, = self.rows("kept_turns_capture")
        self.assertEqual(capture["detail"], {**counts, "outcome": "failed"})
        self.assertEqual(
            (capture["actor_user_id"], capture["user_id"], capture["chat_id"], capture["kb_ids"]),
            (None, None, None, "{}"),
        )
        self.assertEqual(self.host.kept_rows, {"fixture-retained-copy": kept_boundary})
        exits_counts = {"expired": 1, "withdrawn": 0, "marked": 0, "dropped": 0, "kept": 1}
        self.assertEqual(self.counts("exits"), exits_counts)
        exits, = self.rows("kept_turns_exits")
        self.assertEqual(exits["detail"], {**exits_counts, "interval": self.kept_turns, "outcome": "ok"})

    def test_ratings_past_the_kept_turn_cutoff_are_swept_only_past_the_chat_cutoff(self) -> None:
        chat_interval = "90d"
        self.reset_case(chat_interval)
        chat_boundary = retention.cutoff(NOW, chat_interval)
        aged, equal = "fixture-aged-uncopied-rating", "fixture-equal-uncopied-rating"
        stamps = {aged: chat_boundary - 1, equal: chat_boundary}
        for rating_id, stamp in stamps.items():
            self.front.add_feedback(rating_id, stamp, model_id=LEGAL_PIPE_ID)
            self.host.add_capture_row(rating_id, stamp)
        self.host.kept_rows = dict(stamps)

        out = self.assert_success()

        self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
        self.assertEqual(self.host.kept_rows, {})
        self.assertEqual(set(self.front.feedback), {equal})
        paths = {owuifeedbackshapes.delete_path(rating_id) for rating_id in stamps}
        aged_path = owuifeedbackshapes.delete_path(aged)
        self.assertEqual([request for request in self.front.requests if request[1] in paths], [
            ("GET", aged_path), ("DELETE", aged_path),
        ])
        expiry = next(index for index, (kind, sql) in enumerate(self.events)
                      if kind == "exits" and sql.startswith("WITH expired AS ("))
        self.assertLess(expiry, self.events.index(("GET", aged_path)))
        self.assertEqual(self.counts("feedback")["held"], 0)
        self.assertEqual(self.counts("exits")["expired"], len(stamps))
        self.assertEqual([row["detail"]["feedback_id"] for row in self.rows("feedback_swept")], [aged])
        counts = {
            "read": len(stamps), "new": 0, "changed": 0, "unchanged": 0,
            "stale": 0, "unreadable": 0, "uncopied": len(stamps), "released": 0, "since": KEEPING_SINCE,
        }
        self.assertEqual(self.counts("capture"), counts)
        self.assertEqual([row["detail"] for row in self.rows("kept_turns_capture")], [{**counts, "outcome": "ok"}])
        for rating_id in stamps:
            self.assertNotIn(rating_id, out)

    def test_orphan_is_swept_after_confirmation_while_a_recent_orphan_is_held(self) -> None:
        chat_id, unnamed_chat = "fixture-swept-chat", "fixture-user-deleted-chat"
        confirmed, recent = "fixture-confirmed-orphan", "fixture-recent-orphan"
        general, absent = "fixture-general-rating", "fixture-chat-absent-rating"
        settled_at = int(NOW) - keptturns.CONFIRMATION_MARGIN_SECONDS - 1
        recent_at = settled_at + 1
        # Listed again after the capture saw it absent, so its rating is judged by the orphan rule alone.
        self.front.add_chat(unnamed_chat, int(NOW))
        prior = audit.AuditRow(
            run_id=str(uuid.uuid4()), kind="chat_swept", actor_user_id=ADMIN,
            user_id=ALICE, chat_id=chat_id, kb_ids=(), detail={"files": [], "feedback": []},
        )
        self.assertIsNone(audit.write_rows(self.host, RENDERED, (prior,)))
        for rating_id, stamp in ((confirmed, settled_at), (recent, recent_at)):
            self.front.add_feedback(rating_id, stamp, chat_id=chat_id, model_id=LEGAL_PIPE_ID)
            self.host.add_capture_row(rating_id, stamp, chat_id=chat_id, chat_present=False)
        self.front.add_feedback(general, settled_at, chat_id=chat_id, model_id=GENERAL_MODEL_ID)
        self.front.add_feedback(absent, settled_at, chat_id=unnamed_chat, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(absent, settled_at, chat_id=unnamed_chat, chat_present=False)
        self.host.capture_write_replies.append((0, f"{confirmed}|new\n{recent}|new\n"))

        self.assert_success()

        capture_read = self.events.index(("capture", "read"))
        capture_write = self.events.index(("capture", "write"))
        (lookup,) = [sql for kind, sql in self.events[capture_read:capture_write] if kind == "audit-read"]
        self.assertEqual(bound_json(lookup), {"ratings": [], "chats": sorted([chat_id, unnamed_chat])})
        self.assertEqual(self.host.kept_rows, {confirmed: settled_at, recent: recent_at})
        self.assertEqual(self.counts("capture")["uncopied"], 1)
        self.assertEqual(set(self.front.feedback), {recent, absent})
        confirmed_path = owuifeedbackshapes.delete_path(confirmed)
        paths = {owuifeedbackshapes.delete_path(rating_id) for rating_id in (confirmed, recent, general, absent)}
        # A General rating is never an orphan: its unlisted chat reads gone, so it goes as a deleted chat's.
        self.assertEqual([request for request in self.front.requests if request[1] in paths], [
            ("GET", confirmed_path), ("DELETE", confirmed_path),
            ("DELETE", owuifeedbackshapes.delete_path(general)),
        ])
        self.assertEqual([row["detail"] for row in self.rows("feedback_swept")], [
            {"feedback_id": confirmed, "chat_id": chat_id}, {"feedback_id": general, "chat_id": chat_id},
        ])
        intent, = self.rows("retention_sweep")
        self.assertEqual(intent["detail"]["feedback_candidates"], 3)
        self.assertEqual(intent["detail"]["feedback_unconfirmed"], 1)
        self.assertEqual(self.counts("feedback"), {
            "read": 4, "unlisted": 0, "swept-by-age": 0, "swept-with-chat": 0, "swept-orphaned": 1,
            "swept-chat-deleted": 1, "held": 1, "gone": 0, "failed": 0,
        })
        exits_counts = {"expired": 0, "withdrawn": 0, "marked": 2, "dropped": 0, "kept": 2}
        self.assertEqual(self.counts("exits"), exits_counts)
        exits, = self.rows("kept_turns_exits")
        self.assertEqual(exits["detail"], {**exits_counts, "interval": self.kept_turns, "outcome": "ok"})

    def test_failed_capture_audit_read_holds_absent_chat_rating_and_keeps_other_confirmation(self) -> None:
        ordinary, stamp = self._confirmed_rating()
        absent, chat_id = "fixture-absent-chat-rating", "fixture-absent-chat"
        self.front.add_feedback(absent, stamp, chat_id=chat_id, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(absent, stamp, chat_id=chat_id, chat_present=False)
        self.host.metrics_rc = 3

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["capture"])
        self.assertIn("kept turn audit read failed with exit code 3", self.stage("capture").detail)
        self.assertEqual(self.counts("capture")["new"], 1)
        self.assertEqual(self.counts("capture")["uncopied"], 0)
        self.assertEqual(self.host.kept_rows, {ordinary: stamp})
        self.assertEqual(set(self.front.feedback), {absent})
        paths = {owuifeedbackshapes.delete_path(rating_id) for rating_id in (ordinary, absent)}
        ordinary_path = owuifeedbackshapes.delete_path(ordinary)
        self.assertEqual([request for request in self.front.requests if request[1] in paths], [
            ("GET", ordinary_path), ("DELETE", ordinary_path),
        ])
        self.assertEqual(self.counts("feedback")["held"], 1)
        capture, = self.rows("kept_turns_capture")
        self.assertEqual(capture["detail"]["outcome"], "failed")

    def test_unrated_feedback_waits_for_its_copy_to_be_withdrawn_on_retry(self) -> None:
        for failure in ("keeper", "audit"):
            with self.subTest(failure=failure):
                self.reset_case()
                rating_id = "fixture-unrated-rating"
                stamp = self.boundary - 1
                self.front.add_feedback(rating_id, stamp, model_id=LEGAL_PIPE_ID, chat_id=None)
                self.host.add_capture_row(rating_id, stamp, rating=0)
                self.host.kept_rows[rating_id] = stamp
                path = owuifeedbackshapes.delete_path(rating_id)
                if failure == "keeper":
                    self.host.exits_rc = 3
                else:
                    self.host.metrics_rc = 3

                code, out, err = self.sweep()

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["exits"])
                self.assertEqual(self.host.kept_rows, {rating_id: stamp})
                self.assertIn(rating_id, self.front.feedback)
                self.assertEqual([request for request in self.front.requests if request[1] == path], [])
                self.assertEqual(self.counts("capture")["uncopied"], 1)
                self.assertEqual(self.counts("feedback")["held"], 1)
                self.assertEqual(self.rows("feedback_swept"), [])
                self.assertEqual(self.rows("chat_swept"), [])
                first_exits, = self.rows("kept_turns_exits")
                # A failed first statement leaves the remaining count unknown, never zero.
                unknown = {"kept": None} if failure == "keeper" else {}
                self.assertEqual("kept=unknown" in self.stage("exits").detail, failure == "keeper")
                self.assertEqual(first_exits["detail"], {
                    **self.counts("exits"), **unknown, "interval": self.kept_turns, "outcome": "failed",
                })
                self.assertEqual(first_exits["detail"]["withdrawn"], 0)

                self.host.exits_rc = self.host.metrics_rc = 0
                self.stages.clear()
                self.front.requests.clear()
                self.events.clear()
                self.assert_success()

                self.assertEqual(self.host.kept_rows, {})
                self.assertEqual(self.front.feedback, {})
                self.assertEqual([request for request in self.front.requests if request[1] == path], [
                    ("GET", path), ("DELETE", path),
                ])
                withdrawn = next(index for index, (kind, sql) in enumerate(self.events)
                                 if kind == "exits" and sql.startswith("WITH withdrawn AS ("))
                self.assertLess(withdrawn, self.events.index(("GET", path)))
                self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
                self.assertEqual(self.counts("feedback")["held"], 0)
                self.assertEqual(self.counts("feedback")["swept-by-age"], 1)
                self.assertEqual([row["detail"]["feedback_unconfirmed"] for row in self.rows("retention_sweep")],
                                 [1, 0])
                feedback, = self.rows("feedback_swept")
                self.assertEqual(feedback["detail"], {"feedback_id": rating_id, "chat_id": None})
                exits_counts = {"expired": 0, "withdrawn": 1, "marked": 0, "dropped": 0, "kept": 0}
                self.assertEqual(self.counts("exits"), exits_counts)
                self.assertEqual(self.rows("kept_turns_exits")[-1]["detail"], {
                    **exits_counts, "interval": self.kept_turns, "outcome": "ok",
                })
                self.assertFalse(any("WITH marked AS (" in (sql or "") for kind, sql in self.events if kind == "exits"))

    def test_failed_second_batch_holds_only_the_unconfirmed_rating(self) -> None:
        committed, updated_at = self._confirmed_rating()
        unconfirmed = "fixture-uncommitted-rating"
        self.front.add_feedback(unconfirmed, updated_at, model_id=LEGAL_PIPE_ID)
        self.host.add_capture_row(unconfirmed, updated_at)
        self.host.capture_write_replies.append((2, f"{unconfirmed}|new\n"))

        with patch.object(keptturns, "BATCH_SIZE", 1):
            code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["capture"])
        self.assertIn("exit code 2", self.stage("capture").detail)
        self.assertEqual(self.host.calls.count(CAPTURE_WRITE_PSQL), 2)
        self.assertEqual(set(self.front.feedback), {unconfirmed})
        paths = {owuifeedbackshapes.delete_path(item) for item in (committed, unconfirmed)}
        committed_path = owuifeedbackshapes.delete_path(committed)
        self.assertEqual([request for request in self.front.requests if request[1] in paths], [
            ("GET", committed_path), ("DELETE", committed_path),
        ])
        self.assertEqual(self.counts("feedback")["held"], 1)
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 1)
        self.assertEqual([row["detail"]["feedback_id"] for row in self.rows("feedback_swept")], [committed])
        counts = {
            "read": 2, "new": 1, "changed": 0, "unchanged": 0, "stale": 0,
            "unreadable": 0, "uncopied": 0, "released": 0, "since": KEEPING_SINCE,
        }
        self.assertEqual(self.counts("capture"), counts)
        self.assertEqual([row["detail"] for row in self.rows("kept_turns_capture")], [{**counts, "outcome": "failed"}])

    def test_rating_changed_between_capture_and_listing_is_held_without_an_item_request(self) -> None:
        feedback_id, captured_at = self._confirmed_rating()
        self.front.feedback[feedback_id][owuifeedbackshapes.UPDATED_AT_KEY] = captured_at + 1
        path = owuifeedbackshapes.delete_path(feedback_id)

        self.assert_success()

        self.assertLess(self.events.index(("capture", "write")), self.events.index(("GET", f"{FEEDBACK_LIST_ROUTE}?page=1")))
        self.assertEqual([method for method, target in self.front.requests if target == path], [])
        self.assertEqual(self.counts("feedback")["held"], 1)
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 1)
        self.assertIn(feedback_id, self.front.feedback)
        self.assertEqual(self.rows("feedback_swept"), [])
        counts = {
            "read": 1, "new": 1, "changed": 0, "unchanged": 0, "stale": 0,
            "unreadable": 0, "uncopied": 0, "released": 0, "since": KEEPING_SINCE,
        }
        self.assertEqual([row["detail"] for row in self.rows("kept_turns_capture")], [{**counts, "outcome": "ok"}])

    def test_rating_changed_after_listing_is_held_without_a_problem(self) -> None:
        feedback_id, listed_at = self._confirmed_rating()
        path = owuifeedbackshapes.delete_path(feedback_id)
        self.front.overrides[("GET", path)] = Response(200, {owuifeedbackshapes.UPDATED_AT_KEY: listed_at + 1})

        self.assert_success()

        self.assertLess(self.events.index(("GET", f"{FEEDBACK_LIST_ROUTE}?page=2")), self.events.index(("GET", path)))
        self.assertEqual([method for method, target in self.front.requests if target == path], ["GET"])
        self.assertEqual(self.counts("feedback"), {
            "read": 1, "unlisted": 0, "swept-by-age": 0, "swept-with-chat": 0, "swept-orphaned": 0,
            "swept-chat-deleted": 0, "held": 1, "gone": 0, "failed": 0,
        })
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 0)
        self.assertIn(feedback_id, self.front.feedback)
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_server_error_on_item_read_holds_the_rating_and_fails_the_feedback_stage(self) -> None:
        feedback_id, _ = self._confirmed_rating()
        path = owuifeedbackshapes.delete_path(feedback_id)
        self.front.overrides[("GET", path)] = Response(500, {"detail": MESSAGE})

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["feedback"])
        self.assertIn("Open WebUI feedback could not be read before deletion.", self.stage("feedback").detail)
        self.assertIn("logs open-webui", self.stage("feedback").fix)
        self.assertNotIn(MESSAGE, out)
        self.assertEqual(self.counts("feedback"), {
            "read": 1, "unlisted": 0, "swept-by-age": 0, "swept-with-chat": 0, "swept-orphaned": 0,
            "swept-chat-deleted": 0, "held": 1, "gone": 0, "failed": 1,
        })
        self.assertEqual([method for method, target in self.front.requests if target == path], ["GET"])
        self.assertIn(feedback_id, self.front.feedback)
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_missing_item_is_counted_gone_without_a_delete(self) -> None:
        feedback_id, _ = self._confirmed_rating()
        path = owuifeedbackshapes.delete_path(feedback_id)
        self.front.overrides[("GET", path)] = Response(404, None)

        self.assert_success()

        self.assertEqual([method for method, target in self.front.requests if target == path], ["GET"])
        self.assertEqual(self.counts("feedback"), {
            "read": 1, "unlisted": 0, "swept-by-age": 0, "swept-with-chat": 0, "swept-orphaned": 0,
            "swept-chat-deleted": 0, "held": 0, "gone": 1, "failed": 0,
        })
        self.assertEqual(self.rows("feedback_swept"), [])

    def test_other_model_and_missing_model_are_deleted_without_an_item_read(self) -> None:
        general, unknown = "fixture-general-rating", "fixture-unknown-model-rating"
        self.front.add_feedback(general, self.boundary - 1, model_id=GENERAL_MODEL_ID)
        self.front.add_feedback(unknown, self.boundary - 1)

        self.assert_success()

        paths = [owuifeedbackshapes.delete_path(item) for item in (general, unknown)]
        self.assertEqual([request for request in self.front.requests if request[1] in paths], [
            ("DELETE", path) for path in paths
        ])
        self.assertEqual(self.front.feedback, {})
        self.assertEqual(self.counts("feedback")["held"], 0)
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 0)


class KeepingOff(SweepCase):
    def test_deleted_chat_legal_rating_is_swept_without_a_feedback_item_read(self) -> None:
        chat_id, rating_id = "fixture-deleted-legal-chat", "fixture-legal-rating"
        self.front.add_feedback(rating_id, int(NOW), chat_id=chat_id, model_id=LEGAL_PIPE_ID)
        rating_path = owuifeedbackshapes.delete_path(rating_id)

        self.assert_success()

        self.assert_chat_checks_before_delete(chat_id)
        self.assertNotIn(CAPTURE_PSQL, self.host.calls)
        self.assertEqual([method for method, path in self.front.requests if path == rating_path], ["DELETE"])
        self.assertEqual(self.front.feedback, {})
        self.assert_feedback_selection(candidates=1, chat_deleted=1)
        self.assert_feedback_swept(rating_id, chat_id, rater=ALICE)

    def test_off_skips_capture_and_sweeps_legal_ratings_without_item_reads(self) -> None:
        chat_id = "fixture-expired-chat"
        self.front.add_chat(chat_id, self.boundary - 1)
        aged, linked, young = "fixture-aged-legal", "fixture-linked-legal", "fixture-young-legal"
        self.front.add_feedback(aged, self.boundary - 1, model_id=LEGAL_PIPE_ID)
        self.front.add_feedback(linked, int(NOW), chat_id=chat_id, model_id=LEGAL_PIPE_ID)
        self.front.add_feedback(young, int(NOW), model_id=LEGAL_PIPE_ID)

        self.assert_success()

        self.assertNotIn(CAPTURE_PSQL, self.host.calls)
        self.assertNotIn(CAPTURE_WRITE_PSQL, self.host.calls)
        self.assertTrue(self.stage("capture").detail.startswith("off, "))
        counts = {
            "read": 0, "new": 0, "changed": 0, "unchanged": 0, "stale": 0,
            "unreadable": 0, "uncopied": 0, "released": 0,
        }
        self.assertEqual(self.counts("capture"), counts)
        capture, = self.rows("kept_turns_capture")
        self.assertEqual(capture["detail"], {**counts, "since": None, "outcome": "off"})
        paths = {owuifeedbackshapes.delete_path(item) for item in (aged, linked, young)}
        self.assertEqual([request for request in self.front.requests if request[1] in paths], [
            ("DELETE", owuifeedbackshapes.delete_path(aged)),
            ("DELETE", owuifeedbackshapes.delete_path(linked)),
        ])
        self.assertEqual(set(self.front.feedback), {young})
        self.assertEqual(self.counts("feedback")["held"], 0)
        self.assertEqual(self.rows("retention_sweep")[0]["detail"]["feedback_unconfirmed"], 0)

    def test_failed_exits_is_reported_and_the_frontend_sweep_continues(self) -> None:
        self.host.exits_rc = 3
        self.front.add_feedback("fixture-aged-legal", self.boundary - 1, model_id=LEGAL_PIPE_ID)

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["exits"])
        self.assertIn("exit code 3", self.stage("exits").detail)
        self.assertIn("logs postgres", self.stage("exits").fix)
        self.assertNotIn(MESSAGE, out)
        self.assertEqual(self.front.feedback, {})
        exits, = self.rows("kept_turns_exits")
        # A failed drop never reads as an empty store.
        self.assertIn("kept=unknown", self.stage("exits").detail)
        self.assertEqual(exits["detail"], {
            **self.counts("exits"), "kept": None, "interval": "off", "outcome": "failed",
        })
        self.assertEqual(len(self.rows("feedback_swept")), 1)


class Partitions(SweepCase):
    kept_turns = "60d"

    def test_intent_and_drops_run_between_capture_and_signin_and_extend_the_audit_count(self) -> None:
        first, last = partitiondrops.PARTITIONED_TABLES[0], partitiondrops.PARTITIONED_TABLES[-1]
        cutoff = int(NOW) - partitiondrops.YEAR_DAYS * DAY_SECONDS
        self.host.add_partition(first, "fixture_equal", cutoff)
        self.host.add_partition(first, "fixture_older", cutoff - 1)
        self.host.add_partition(first, "fixture_young", cutoff + 1)
        self.host.add_partition(last, "fixture_utc", cutoff)
        outcomes = ("dropped", "busy", "dropped")
        self.host.partition_drop_replies.extend(outcomes)

        out = self.assert_success()

        self.assertLess(out.index("capture:"), out.index("partitions:"))
        self.assertLess(out.index("partitions:"), out.index("archives:"))
        self.assertLess(out.index("archives:"), out.index("signin:"))
        self.assertEqual(self.counts("partitions"), {
            "tables": len(partitiondrops.PARTITIONED_TABLES), "partitions": 4, "selected": 3,
            "dropped": outcomes.count("dropped"), "busy": outcomes.count("busy"), "refused": 0,
            "unreadable": 0, "unlisted": 0, "missing": 0,
        })
        intent, = self.rows("partition_drop")
        self.assertIsNone(intent["actor_user_id"])
        self.assertIsNone(intent["user_id"])
        self.assertIsNone(intent["chat_id"])
        self.assertEqual(intent["run_id"], self.rows("kept_turns_capture")[0]["run_id"])
        self.assertEqual(intent["detail"], {
            "cutoff": cutoff, "days": partitiondrops.YEAR_DAYS,
            "partitions": {first: ["fixture_older", "fixture_equal"], last: ["fixture_utc"]},
        })
        capture_event = next(index for index, (kind, sql) in enumerate(self.events)
                             if kind == "SQL" and "kept_turns_capture" in sql)
        intent_event = next(index for index, (kind, sql) in enumerate(self.events)
                            if kind == "SQL" and "partition_drop" in sql)
        read_event = self.events.index(("partitions", "read"))
        signin_event = self.events.index(("POST", "/api/v1/auths/signin"))
        self.assertLess(capture_event, read_event)
        self.assertLess(read_event, intent_event)
        drops = [(index, sql) for index, (kind, sql) in enumerate(self.events) if kind == "partition-drop"]
        targets = [(first, "fixture_older"), (first, "fixture_equal"), (last, "fixture_utc")]
        for (index, sql), (table, partition) in zip(drops, targets, strict=True):
            self.assertLess(intent_event, index)
            self.assertLess(index, signin_event)
            self.assertIn(audit.set_variable("v_table", table), sql)
            self.assertIn(audit.set_variable("v_partition", partition), sql)
            self.assertIn(audit.set_variable("v_run_id", intent["run_id"]), sql)
        self.assertEqual(self.rows("partition_dropped"), [])
        self.assertEqual(self.counts("audit"), {
            "written": sum(map(len, audit_batches(self.host))) + outcomes.count("dropped"),
        })

    def test_failed_partition_intent_issues_no_drop_and_keeps_the_first_audit_problem(self) -> None:
        for capture_audit_failed in (False, True):
            with self.subTest(capture_audit_failed=capture_audit_failed):
                self.reset_case()
                self.host.add_partition(partitiondrops.PARTITIONED_TABLES[0], "fixture_old", 0)
                self.host.fail_writes = {0, 1} if capture_audit_failed else {1}

                code, out, err = self.sweep()

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["partitions", "audit"])
                self.assertTrue(any("partition_drop" in sql for sql in self.host.audit_sql))
                self.assertEqual(self.rows("partition_drop"), [])
                self.assertFalse(any(kind == "partition-drop" for kind, _ in self.events))
                self.assertEqual(self.counts("partitions")["selected"], 1)
                self.assertEqual(self.counts("partitions")["dropped"], 0)
                self.assertIn("partition drop intent audit write failed", self.stage("partitions").detail)
                expected = "capture audit write failed" if capture_audit_failed else "partition drop intent audit write failed"
                self.assertIn(expected, self.stage("audit").detail)
                if capture_audit_failed:
                    assert_logs_fix(self, self.stage("audit").fix, ("postgres",), PRODUCTION_STACK)
                else:
                    self.assertEqual(self.stage("audit").fix, f"Run {report.command('logs postgres')}, then retry.")
                self.assertEqual(self.counts("audit"), {"written": sum(map(len, audit_batches(self.host)))})

    def test_partition_problem_alone_fails_the_run_while_the_frontend_sweep_continues(self) -> None:
        self.host.partition_rows.append({
            "table": "fixture_unlisted", "partition": None, "kind": "p", "upper_bound": None,
        })
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=(UPLOAD,))
        self.front.add_feedback("fixture-feedback", self.boundary - 1, chat_id="fixture-chat")

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["partitions"])
        self.assertIn("unlisted tables: fixture_unlisted", self.stage("partitions").detail)
        self.assertEqual(self.counts("chats")["swept"], 1)
        self.assertEqual(self.counts("files")["deleted"], 1)
        self.assertEqual(self.counts("feedback")["swept-with-chat"], 1)
        self.assertEqual((self.front.chats, self.front.uploads, self.front.feedback), ({}, {}, {}))


class Archives(SweepCase):
    def test_both_operational_stages_finish_before_signin_and_count_the_archive_audit_rows(self) -> None:
        cutoff = int(NOW) - partitiondrops.YEAR_DAYS * DAY_SECONDS
        self.host.archives_dir = Path("/fictional/archive-directory")
        old, young = "audit.2030-01-01_00-00-00_000000.log.zip", "audit.2030-02-01_00-00-00_000000.log.zip"
        self.host.add_archive(old, cutoff - 1)
        self.host.add_archive(young, cutoff)
        self.host.add_partition(partitiondrops.PARTITIONED_TABLES[0], "fixture_old", cutoff)
        self.host.partition_drop_replies.append("dropped")

        code, out, err = self.sweep(archives_dir=self.host.archives_dir)

        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual([stage.name for stage in self.stages], [
            "capture", "partitions", "archives", "signin", "exits", "chats", "files", "feedback", "sessions",
            "documents", "audit",
        ])
        self.assertLess(out.index("capture:"), out.index("partitions:"))
        self.assertLess(out.index("partitions:"), out.index("archives:"))
        self.assertLess(out.index("archives:"), out.index("signin:"))
        self.assertEqual(self.counts("archives"), {"listed": 2, "removed": 1, "kept": 1, "failed": 0})
        self.assertEqual(set(self.host.archive_files), {young})
        drop = next(index for index, (kind, _) in enumerate(self.events) if kind == "partition-drop")
        intent = next(index for index, (kind, sql) in enumerate(self.events) if kind == "SQL" and "audit_archives_sweep'" in sql)
        outcome = next(index for index, (kind, sql) in enumerate(self.events) if kind == "SQL" and "audit_archives_swept'" in sql)
        unlink = self.events.index(("archive-unlink", old))
        self.assertLess(drop, self.events.index(("archives", "list")))
        self.assertLess(intent, unlink)
        self.assertLess(unlink, outcome)
        self.assertLess(outcome, self.events.index(("POST", "/api/v1/auths/signin")))
        before, = self.rows("audit_archives_sweep")
        after, = self.rows("audit_archives_swept")
        self.assertEqual(before["detail"], {"cutoff": cutoff, "count": 1})
        self.assertEqual(after["detail"], {"removed": 1, "failed": 0})
        self.assertEqual({before["run_id"], after["run_id"]}, {self.rows("partition_drop")[0]["run_id"]})
        self.assertEqual(self.counts("audit"), {"written": sum(map(len, audit_batches(self.host))) + 1})
        for name in (old, young):
            self.assertNotIn(name, out)
            self.assertNotIn(name, "\n".join(self.host.audit_sql))

    def test_archive_removal_problem_alone_fails_the_run_while_frontend_work_continues(self) -> None:
        old = "audit.2030-01-01_00-00-00_000000.log.zip"
        self.host.add_archive(old, 0)
        self.host.archive_unlink_errors.add(old)
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=(UPLOAD,))
        self.front.add_feedback("fixture-feedback", self.boundary - 1, chat_id="fixture-chat")

        code, out, err = self.sweep()

        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["archives"])
        self.assertEqual(self.counts("archives"), {"listed": 1, "removed": 0, "kept": 0, "failed": 1})
        self.assertEqual(self.counts("chats")["swept"], 1)
        self.assertEqual(self.counts("files")["deleted"], 1)
        self.assertEqual(self.counts("feedback")["swept-with-chat"], 1)
        self.assertIn(old, self.host.archive_files)
        self.assertNotIn(old, out)

    def test_failed_archive_outcome_write_joins_the_first_audit_problem(self) -> None:
        for capture_failed in (False, True):
            with self.subTest(capture_failed=capture_failed):
                self.reset_case()
                old = "audit.2030-01-01_00-00-00_000000.log.zip"
                self.host.add_archive(old, 0)
                self.host.fail_writes = {0, 2} if capture_failed else {2}

                code, out, err = self.sweep()

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages if not stage.ok], ["archives", "audit"])
                self.assertEqual(self.counts("archives")["removed"], 1)
                self.assertNotIn(old, self.host.archive_files)
                self.assertEqual(len(self.rows("audit_archives_sweep")), 1)
                self.assertEqual(self.rows("audit_archives_swept"), [])
                expected = "capture audit write failed" if capture_failed else "audit_archives_swept audit write failed"
                self.assertIn(expected, self.stage("audit").detail)
                self.assertEqual(self.counts("audit"), {"written": sum(map(len, audit_batches(self.host)))})


class Audit(SweepCase):
    def test_listings_and_intent_precede_deletes_and_applied_rows_batch_by_account(self) -> None:
        self.front.add_chat("fixture-alice-first", self.boundary - 1, file_ids=(UPLOAD,))
        self.front.add_chat("fixture-alice-second", self.boundary - 1)
        self.front.add_chat("fixture-bob-chat", self.boundary - 1, owner=BOB)
        self.front.add_chat("fixture-control", int(NOW))
        self.front.knowledge = {"fixture-kb": []}
        self.front.add_feedback("fixture-age-rating", self.boundary - 1, chat_id="fixture-control")
        self.front.add_feedback("fixture-linked-rating", int(NOW), owner=BOB, chat_id="fixture-alice-first")
        self.host.kept_rows = {"fixture-first-copy": int(NOW), "fixture-second-copy": self.boundary}
        kept_copies = len(self.host.kept_rows)
        out = self.assert_success()
        expected_listings = [
            ("GET", "/api/v1/users/all"),
            *(("GET", f"/api/v1/chats/list/user/{user['id']}?page=1") for user in self.front.users),
            ("GET", "/api/v1/knowledge/?page=1"), ("GET", "/api/v1/knowledge/?page=2"),
            ("GET", "/api/v1/knowledge/fixture-kb/files?page=1"),
            ("GET", f"{FEEDBACK_LIST_ROUTE}?page=1"), ("GET", f"{FEEDBACK_LIST_ROUTE}?page=2"),
            ("GET", FEEDBACK_IDS_ROUTE),
        ]
        first_delete = next(index for index, (method, _) in enumerate(self.events) if method == "DELETE")
        exits_event = next(index for index, (method, _) in enumerate(self.events) if method == "exits")
        exits_audit = next(index for index, (method, text) in enumerate(self.events) if method == "SQL" and "kept_turns_exits" in text)
        intent_event = next(index for index, (method, text) in enumerate(self.events) if method == "SQL" and "retention_sweep" in text)
        for request in expected_listings:
            self.assertEqual(self.front.requests.count(request), 1)
            self.assertLess(self.events.index(request), exits_event)
        self.assertLess(exits_event, exits_audit)
        self.assertLess(exits_audit, intent_event)
        self.assertLess(intent_event, first_delete)
        self.assertEqual(self.host.audit_sql[0], "SELECT 1;\n")
        batches = audit_batches(self.host)
        self.assertEqual([[row["kind"] for row in batch] for batch in batches], [
            ["kept_turns_capture"], ["kept_turns_exits"], ["retention_sweep"],
            ["chat_swept", "chat_swept", "feedback_swept"], ["chat_swept"],
        ])
        capture, exits, intent = (batch[0] for batch in batches[:3])
        self.assertIsNone(capture["actor_user_id"])
        self.assertIsNone(exits["user_id"])
        self.assertIsNone(exits["chat_id"])
        counts = {"expired": 0, "withdrawn": 0, "marked": 0, "dropped": kept_copies, "kept": 0}
        self.assertEqual(self.counts("exits"), counts)
        self.assertEqual(exits["detail"], {**counts, "interval": "off", "outcome": "ok"})
        self.assertIsNone(intent["user_id"])
        self.assertIsNone(intent["chat_id"])
        bands = dict.fromkeys((*retention.RETENTION_DAYS, "older"), 0)
        bands[next(iter(retention.RETENTION_DAYS))] = 1
        oldest_idle_s = int(NOW) - self.boundary + 1
        bands[next(band for band, days in retention.RETENTION_DAYS.items() if days * DAY_SECONDS >= oldest_idle_s)] = 3
        self.assertEqual(intent["detail"], {
            "interval": "7d", "cutoff": self.boundary, "accounts": len(self.front.users),
            "chats_read": 4, "candidates": 3, "feedback_read": 2,
            "feedback_unlisted": 0, "feedback_candidates": 2,
            "feedback_unconfirmed": 0,
            "idle_bands": bands, "oldest_idle_s": oldest_idle_s,
        })
        self.assertEqual({row["user_id"] for row in batches[3]}, {ALICE})
        self.assertEqual({row["user_id"] for row in batches[4]}, {BOB})
        self.assertEqual({row["chat_id"] for row in self.rows("chat_swept")}, {
            "fixture-alice-first", "fixture-alice-second", "fixture-bob-chat",
        })
        all_rows = [row for batch in batches for row in batch]
        self.assertEqual({row["actor_user_id"] for row in all_rows[1:]}, {ADMIN})
        self.assertEqual({row["kb_ids"] for row in all_rows}, {"{}"})
        run_ids = {row["run_id"] for row in all_rows}
        self.assertEqual(len(run_ids), 1)
        uuid.UUID(next(iter(run_ids)))
        for row in self.rows("chat_swept"):
            self.assertEqual(set(row["detail"]), {"files", "feedback"})
            for upload in row["detail"]["files"]:
                self.assertEqual(set(upload), {"id", "outcome"})
        self.assertEqual(set(self.rows("feedback_swept")[0]["detail"]), {"feedback_id", "chat_id"})
        self.assertEqual(self.counts("audit"), {"written": len(all_rows)})
        alice_batch = next(index for index, (method, text) in enumerate(self.events) if method == "SQL" and "fixture-alice-first" in text)
        alice_last_delete = self.events.index(("DELETE", "/api/v1/evaluations/feedback/fixture-linked-rating"))
        self.assertLess(alice_last_delete, alice_batch)
        self.assertLess(alice_batch, self.events.index(("DELETE", "/api/v1/chats/fixture-bob-chat")))
        for forbidden in (TITLE, FILENAME, MESSAGE, COMMENT, KB_NAME, "rater@example.org"):
            self.assertNotIn(forbidden, out)
            self.assertNotIn(forbidden, "\n".join(self.host.audit_sql))
        for identifier in (ADMIN, ALICE, BOB, "fixture-alice-first", UPLOAD, "fixture-age-rating"):
            self.assertNotIn(identifier, out)

    def test_failed_intent_writes_no_applied_rows_and_deletes_nothing(self) -> None:
        self.front.add_chat("fixture-chat", self.boundary - 1, file_ids=(UPLOAD,))
        self.front.add_feedback("fixture-rating", self.boundary - 1, chat_id="fixture-chat")
        self.host.fail_writes = {2}
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
        self.assertIn("fixture-chat", self.front.chats)
        self.assertIn(UPLOAD, self.front.uploads)
        self.assertIn("fixture-rating", self.front.feedback)
        self.assertEqual(self.counts("chats")["swept"], 0)
        self.assertEqual(self.counts("files")["deleted"], 0)
        self.assertEqual(self.counts("feedback")["swept-by-age"], 0)
        self.assertEqual(self.counts("feedback")["swept-with-chat"], 0)
        self.assertEqual(self.counts("audit"), {"written": 2})
        self.assertFalse(self.stage("audit").ok)
        self.assertIn("logs postgres", self.stage("audit").fix)
        self.assertEqual([[row["kind"] for row in batch] for batch in audit_batches(self.host)], [
            ["kept_turns_capture"], ["kept_turns_exits"],
        ])
        self.assertEqual(self.host.writes, 3)

    def test_failed_applied_batch_does_not_stop_the_next_account(self) -> None:
        self.front.add_chat("fixture-alice-chat", self.boundary - 1)
        self.front.add_chat("fixture-bob-chat", self.boundary - 1, owner=BOB)
        self.host.fail_writes = {3}
        code, out, err = self.sweep()
        self.assertEqual((code, err), (1, ""), out)
        self.assertEqual(self.front.chats, {})
        self.assertFalse(self.stage("audit").ok)
        self.assertIn("logs postgres", self.stage("audit").fix)
        self.assertEqual([row["chat_id"] for row in self.rows("chat_swept")], ["fixture-bob-chat"])
        self.assertEqual(self.counts("audit"), {"written": 4})

    def test_repeated_empty_sweep_records_capture_exits_and_intent(self) -> None:
        for _ in range(2):
            self.stages.clear()
            self.assert_success()
        self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
        batches = audit_batches(self.host)
        self.assertEqual([[row["kind"] for row in batch] for batch in batches], [
            ["kept_turns_capture"], ["kept_turns_exits"], ["retention_sweep"],
            ["kept_turns_capture"], ["kept_turns_exits"], ["retention_sweep"],
        ])
        for intent in self.rows("retention_sweep"):
            self.assertEqual(intent["detail"]["candidates"], 0)
            self.assertEqual(intent["detail"]["idle_bands"], dict.fromkeys((*retention.RETENTION_DAYS, "older"), 0))
            self.assertIsNone(intent["detail"]["oldest_idle_s"])


class Refusals(SweepCase):
    def test_second_sweep_refuses_at_the_lock_in_both_command_forms(self) -> None:
        lock = backuplock.RETENTION_LOCK
        holder = backuplock.Record("gideon retention sweep", os.getpid() + 1, datetime.fromtimestamp(NOW, UTC))
        for installed in (False, True):
            with self.subTest(installed=installed):
                self.reset_case()
                report.set_installed_form(installed)
                self.host.guard.locks[lock.path] = holder.to_json()

                code, out, err = self.sweep()

                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages], ["preconditions"])
                stage = self.stage("preconditions")
                self.assertFalse(stage.ok)
                self.assertIn(f"the retention sweep lock is held by {holder.command}", stage.detail)
                self.assertIn(f"ps -p {holder.pid}", stage.fix)
                self.assertIn("then retry.", stage.fix)
                self.assertIn(stage.fix, out)
                self.assertEqual(self.front.requests, [("GET", "/ready")])
                self.assertEqual(self.host.calls, [AUDIT_PSQL])
                self.assertEqual(self.host.audit_sql, ["SELECT 1;\n"])
                self.assertEqual(self.host.guard.take_calls, [lock.path])
                self.assertEqual(self.host.guard.locks, {lock.path: holder.to_json()})
                self.assertEqual(self.sleeps, [])

    def test_pre_run_refusals_and_fixes_in_both_command_forms(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                for failure in ("root", "site", "missing-password", "unreadable-password", "ready", "audit"):
                    with self.subTest(failure=failure):
                        self.reset_case()
                        root_command = "gideon" if installed else "python3 -m gideon"
                        apply_command = "gideon" if installed else "sudo python3 -m gideon"
                        if failure == "root":
                            self.host.euid = 1000
                            expected = f"root is required. Fix: Run {root_command} retention sweep as root, for example with sudo."
                        elif failure == "site":
                            self.host.files[SITE] = "hostname: [unterminated"
                            expected = "Correct the site file, then retry."
                        elif failure == "missing-password":
                            del self.host.files[PASSWORD_PATH]
                            expected = f"the break-glass password is missing. Fix: Run {apply_command} apply, then retry."
                        elif failure == "unreadable-password":
                            self.host.unreadable.add(PASSWORD_PATH)
                            expected = "Correct the secret file, then retry."
                        elif failure == "ready":
                            self.front.ready = False
                            expected = "Open WebUI is not ready."
                        else:
                            self.host.probe_rc = 2
                            expected = "audit writer is unavailable"
                        code, out, err = self.sweep()
                        self.assertEqual((code, out), (1, ""), err)
                        self.assertTrue(err.startswith("gideon retention sweep: "), err)
                        self.assertIn(expected, err)
                        self.assertIn("Fix:", err)
                        if failure in ("root", "missing-password"):
                            self.assertEqual(err, f"gideon retention sweep: {expected}\n")
                        if failure in ("site", "unreadable-password"):
                            self.assertIn("site" if failure == "site" else PASSWORD_PATH, err)
                        if failure in ("ready", "audit"):
                            source = "open-webui" if failure == "ready" else "postgres"
                            row, = err.splitlines()
                            assert_logs_fix(self, row.partition(" Fix: ")[2], (source,), PRODUCTION_STACK)
                        if installed:
                            self.assertNotIn("python3 -m gideon", err)
                        self.assertEqual(self.front.signins, 0)
                        self.assertFalse(any(method == "DELETE" for method, _ in self.front.requests))
                        if failure not in ("ready", "audit"):
                            self.assertEqual(self.front.requests, [])
                            self.assertEqual(self.host.calls, [])
                        elif failure == "ready":
                            self.assertTrue(self.sleeps)
                            self.assertTrue(all(request == ("GET", "/ready") for request in self.front.requests))
                            self.assertEqual(self.host.calls, [])
                        else:
                            self.assertEqual(self.host.audit_sql, ["SELECT 1;\n"])
                            self.assertEqual(self.host.calls, [AUDIT_PSQL])

    def test_signin_failure_is_a_row_without_any_authenticated_read(self) -> None:
        for response, outcome in (
            (Response(401, {"detail": PASSWORD + TOKEN}), "dropped"),
            (OwuiError(PASSWORD + TOKEN), "not-past"),
        ):
            with self.subTest(response=type(response).__name__, outcome=outcome):
                self.reset_case()
                self.host.files[SITE] = files(kept_turns="60d")[SITE]
                self.host.add_partition(partitiondrops.PARTITIONED_TABLES[0], "fixture_old", 0)
                self.host.partition_drop_replies.append(outcome)
                archive = "audit.2030-01-01_00-00-00_000000.log.zip"
                self.host.add_archive(archive, 0)
                if outcome == "not-past":
                    self.host.archive_unlink_errors.add(archive)
                self.front.overrides[("POST", "/api/v1/auths/signin")] = response
                code, out, err = self.sweep()
                self.assertEqual((code, err), (1, ""), out)
                self.assertEqual([stage.name for stage in self.stages], ["capture", "partitions", "archives", "signin"])
                self.assertLess(out.index("capture:"), out.index("partitions:"))
                self.assertLess(out.index("partitions:"), out.index("archives:"))
                self.assertLess(out.index("archives:"), out.index("signin:"))
                self.assertEqual(self.stage("partitions").ok, outcome == "dropped")
                self.assertEqual(self.counts("partitions")["dropped"], int(outcome == "dropped"))
                self.assertEqual(self.stage("archives").ok, outcome == "dropped")
                self.assertEqual(self.counts("archives")["removed"], int(outcome == "dropped"))
                drop_event = next(index for index, (kind, _) in enumerate(self.events) if kind == "partition-drop")
                archive_event = self.events.index(("archive-unlink", archive))
                self.assertLess(drop_event, archive_event)
                self.assertLess(archive_event, self.events.index(("POST", "/api/v1/auths/signin")))
                self.assertFalse(self.stage("signin").ok)
                self.assertIn("logs open-webui", self.stage("signin").fix)
                self.assertEqual(self.front.requests, [("GET", "/ready"), ("POST", "/api/v1/auths/signin")])
                self.assertEqual(self.host.audit_sql[0], "SELECT 1;\n")
                self.assertIn(CAPTURE_PSQL, self.host.calls)
                self.assertFalse(any(kind == "exits" for kind, _ in self.events))
                self.assertEqual([[row["kind"] for row in batch] for batch in audit_batches(self.host)], [
                    ["kept_turns_capture"], ["partition_drop"], ["audit_archives_sweep"], ["audit_archives_swept"],
                ])
                lock_path = backuplock.RETENTION_LOCK.path
                sync_path = backuplock.ANNOUNCEMENTS_SYNC_LOCK.path
                self.assertEqual(self.host.guard.take_calls, [lock_path, sync_path])
                self.assertNotIn(lock_path, self.host.guard.locks)
                self.assertNotIn(sync_path, self.host.guard.locks)

    def test_response_and_client_reprs_do_not_expose_credentials(self) -> None:
        self.assert_success()
        for credential in (PASSWORD, TOKEN):
            self.assertNotIn(credential, repr(Response(200, {"password": PASSWORD, "token": TOKEN})))
            self.assertNotIn(credential, repr(self.front.clients))
