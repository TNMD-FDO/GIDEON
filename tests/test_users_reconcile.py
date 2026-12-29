"""users reconcile: the membership truth table, audit protocol, and refusals."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from forms_harness import assert_logs_fix, command_form
from test_backuplock import LockFake

from gideon.host import backuplock, keptturns, matterowners, report, site
from gideon.host.ldap import ldapsearch_argv
from gideon.host.owui import Client, Response, User
from gideon.host.render.owui import BREAK_GLASS, EVAL_IDENTITY
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.stack import exec_argv
from gideon.host.sysio import Command, PathLike
from gideon.host.users import (
    Correction,
    RoleReading,
    departed,
    read_roles,
    run_reconcile,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config/site.example.yaml"
SITE = "/etc/gideon/site.yaml"
RENDERED = "/etc/gideon/rendered"
ADMIN_KEY = "sk-admin"
BASE = "DC=example,DC=org"
USERS_DN = f"CN=GIDEON-Users,CN=Users,{BASE}"
ADMINS_DN = f"CN=GIDEON-Admins,CN=Users,{BASE}"
AUDIT_PSQL = tuple(exec_argv(RENDERED, "postgres", "psql", "-U", "gideon_audit", "-d", "gideon", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-"))


OWNERS_PSQL = tuple(keptturns.psql_argv(
    RENDERED, matterowners.OWNERS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
))


def search(group_dn: str) -> tuple[str, ...]:
    return tuple(ldapsearch_argv("example.org", 636, "svc-gideon-ldap", BASE, f"(&(objectClass=user)(memberOf={group_dn}))", ("sAMAccountName", "userPrincipalName")))


def ldif(*members: tuple[str, str | None]) -> str:
    records = []
    for account, upn in members:
        lines = [f"dn: CN={account},CN=Users,{BASE}", f"sAMAccountName: {account}"]
        if upn:
            lines.append(f"userPrincipalName: {upn}")
        records.append("\n".join(lines))
    return "\n\n".join(records) + "\n"


class FakeHost:
    def __init__(self, commands: Mapping[tuple[str, ...], subprocess.CompletedProcess[str]], files: Mapping[str, str], *, euid: int = 0, audit_rc: int = 0) -> None:
        self.commands = dict(commands)
        self.files = dict(files)
        self.euid = euid
        self.audit_rc = audit_rc
        self.audit_sql: list[str] = []
        self.owners_sql: list[str] = []
        self.calls: list[tuple[str, ...]] = []
        self.guard = LockFake()

    def run(self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        self.calls.append(command)
        if command == AUDIT_PSQL:
            self.audit_sql.append(input or "")
            return subprocess.CompletedProcess(list(command), self.audit_rc, "", "")
        if command == OWNERS_PSQL:
            self.owners_sql.append(input or "")
            return self.commands.get(command, subprocess.CompletedProcess(list(command), 0, "", ""))
        return self.commands.get(command, subprocess.CompletedProcess(list(command), 127, "", "not found"))

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        raise NotImplementedError

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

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

    def geteuid(self) -> int:
        return self.euid


class Frontend:
    def __init__(self, users: list[dict[str, Any]], knowledge: list[dict[str, Any]] | None = None) -> None:
        self.users = users
        self.knowledge = knowledge or []
        self.user_total: int | None = None
        self.knowledge_total: int | None = None
        self.role_updates: list[tuple[str, str]] = []
        self.ready = True
        self.fail_update_for: str | None = None

    def handle(self, method: str, path: str, body: object | None, credential: str | None) -> Response:
        route = path.split("?")[0]
        if route == "/ready":
            return Response(200, {"status": self.ready})
        if credential != ADMIN_KEY:
            return Response(401, {"detail": "unauthorized"})
        if route == "/api/v1/users/all":
            total = len(self.users) if self.user_total is None else self.user_total
            return Response(200, {"users": self.users, "total": total})
        if route.startswith("/api/v1/users/") and route.endswith("/update"):
            assert isinstance(body, Mapping)
            user_id = route.split("/")[4]
            if user_id == self.fail_update_for:
                return Response(500, {"detail": "boom"})
            user = next(user for user in self.users if user["id"] == user_id)
            user["role"] = body["role"]
            self.role_updates.append((user_id, body["role"]))
            return Response(200, user)
        if route == "/api/v1/knowledge/":
            page = int(path.partition("page=")[2] or 1)
            total = len(self.knowledge) if self.knowledge_total is None else self.knowledge_total
            return Response(200, {"items": self.knowledge if page == 1 else [], "total": total})
        return Response(200, "<!doctype html>")


class FakeClient(Client):
    def __init__(self, frontend: Frontend, *, api_key: str | None = None, token: str | None = None) -> None:
        super().__init__("http://fake", api_key=api_key, token=token)
        self.frontend = frontend

    def request(self, method: str, path: str, body: object | None = None) -> Response:
        return self.frontend.handle(method, path, body, self._api_key if self._api_key is not None else self._token)


def user(user_id: str, email: str, role: str, *, name: str | None = None) -> dict[str, Any]:
    return {"id": user_id, "email": email, "name": name or user_id, "role": role}


def frontend() -> Frontend:
    return Frontend(
        [
            user("u-admin", BREAK_GLASS.email, "admin", name=BREAK_GLASS.username),
            user("u-eval", EVAL_IDENTITY.email, "user", name=EVAL_IDENTITY.username),
            user("u-alice", "alice@example.org", "user"),          # in admins → promote
            user("u-bob", "bob@example.org", "admin"),             # left admins → demote
            user("u-carol", "carol@example.org", "user"),          # left users → pending
            user("u-dave", "dave@example.org", "pending"),         # re-added → user
            user("u-erin", "Erin@EXAMPLE.ORG", "user"),            # steady, case-insensitive UPN join
            user("u-frank", "frank@example.org", "user"),          # no UPN → pending
        ],
        knowledge=[{"id": "kb-1", "name": "Matter", "user_id": "u-carol"}, {"id": "kb-2", "name": "Ok", "user_id": "u-erin"}, {"id": "kb-3", "name": "Gone", "user_id": "u-ghost"}, {"id": "kb-4", "name": "Restored", "user_id": "u-dave"}],
    )


def directory() -> dict[tuple[str, ...], subprocess.CompletedProcess[str]]:
    users_group = ldif(("alice", "alice@example.org"), ("bob", "bob@example.org"), ("dave", "dave@example.org"), ("erin", "erin@example.org"), ("frank", None), ("newbie", "newbie@example.org"))
    admins_group = ldif(("alice", "alice@example.org"), ("zed", "zed@example.org"))
    return {
        search(USERS_DN): subprocess.CompletedProcess(list(search(USERS_DN)), 0, users_group, ""),
        search(ADMINS_DN): subprocess.CompletedProcess(list(search(ADMINS_DN)), 0, admins_group, ""),
    }


def files(*, admin_key: bool = True) -> dict[str, str]:
    result = {SITE: EXAMPLE.read_text()}
    if admin_key:
        result["/etc/gideon/secrets/gideon_admin_api_key"] = ADMIN_KEY + "\n"
    return result


def reconcile(host: FakeHost, front: Frontend, *, now: bool) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()

    def factory(*, api_key: str | None = None, token: str | None = None) -> Client:
        return FakeClient(front, api_key=api_key, token=token)

    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = run_reconcile(argparse.Namespace(now=now), host=host, client_factory=factory, sleep=lambda _: None)
    return code, out.getvalue(), err.getvalue()


class SharedReading(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost(directory(), files())
        config = site.load_site(SITE, host=self.host).config
        assert config is not None
        self.ldap = config.auth.ldap
        self.front = frontend()

    def test_reading_preserves_current_accounts_and_projects_roles_without_writing(self) -> None:
        def admin_client() -> Client:
            self.assertEqual(self.host.calls, [search(USERS_DN), search(ADMINS_DN)])
            return FakeClient(self.front, api_key=ADMIN_KEY)

        # A short knowledge listing would refuse the command after this reading.
        self.front.knowledge_total = len(self.front.knowledge) + 1
        reading = read_roles(self.host, self.ldap, admin_client)
        assert isinstance(reading, RoleReading), reading
        accounts = tuple(User(**row) for row in self.front.users)
        self.assertEqual(reading.frontend_users, accounts)
        self.assertEqual(reading.users_by_upn, {account.email.casefold(): account for account in accounts[2:]})
        self.assertEqual(reading.users_by_upn["erin@example.org"].email, "Erin@EXAMPLE.ORG")
        self.assertEqual(reading.corrections, (
            Correction("u-alice", "user", "admin", "in GIDEON-Admins"),
            Correction("u-bob", "admin", "user", "not in GIDEON-Admins"),
            Correction("u-carol", "user", "pending", "not in GIDEON-Users"),
            Correction("u-dave", "pending", "user", "in GIDEON-Users"),
            Correction("u-frank", "user", "pending", "not in GIDEON-Users"),
        ))
        self.assertEqual(reading.inconsistencies, (
            "inconsistency: zed is in GIDEON-Admins but not GIDEON-Users",
            "inconsistency: frank has no userPrincipalName",
        ))
        users, admins = reading.directory_groups
        self.assertEqual((users.configured_value, admins.configured_value), (self.ldap.users_group, self.ldap.admins_group))
        self.assertEqual([(member.account, member.upn) for member in users.members[-2:]], [
            ("frank", None), ("newbie", "newbie@example.org"),
        ])
        self.assertEqual([member.account for member in admins.members], ["alice", "zed"])
        self.assertEqual(reading.final_role, {
            "u-admin": "admin", "u-eval": "user", "u-alice": "admin", "u-bob": "user",
            "u-carol": "pending", "u-dave": "user", "u-erin": "user", "u-frank": "pending",
        })
        self.assertEqual(self.front.role_updates, [])
        self.assertEqual(self.host.calls, [search(USERS_DN), search(ADMINS_DN)])

    def test_departed_uses_only_pending_and_missing(self) -> None:
        for role in ("pending", "missing"):
            self.assertTrue(departed(role))
        for role in ("user", "admin", "unknown"):
            self.assertFalse(departed(role))

    def test_failed_directory_read_stops_before_opening_the_frontend(self) -> None:
        command = search(ADMINS_DN)
        self.host.commands[command] = subprocess.CompletedProcess(list(command), 49, "", "invalid credentials")

        def unexpected_client() -> Client:
            self.fail("A failed directory read reached the frontend.")

        problem = read_roles(self.host, self.ldap, unexpected_client)
        assert isinstance(problem, report.Problem), problem
        self.assertEqual(problem.problem, "LDAP membership search failed for auth.ldap.admins_group (exit 49).")
        self.assertIn("docs/runbooks/office-services-setup.md", problem.fix)

    def test_incomplete_user_list_returns_the_frontend_refusal(self) -> None:
        count = len(self.front.users)
        self.front.user_total = count + 1
        problem = read_roles(self.host, self.ldap, lambda: FakeClient(self.front, api_key=ADMIN_KEY))
        assert isinstance(problem, report.Problem), problem
        self.assertIn(f"{count} distinct ids, reported total {count + 1}", problem.problem)
        self.assertTrue(problem.fix)
        self.assertEqual(self.front.role_updates, [])

    def test_failed_client_construction_returns_the_logs_fix(self) -> None:
        def unavailable() -> Client:
            raise OSError("invented connection failure")

        problem = read_roles(self.host, self.ldap, unavailable)
        assert isinstance(problem, report.Problem), problem
        self.assertEqual(problem.problem, "Open WebUI request failed.")
        assert_logs_fix(self, problem.fix, ("open-webui",), PRODUCTION_STACK)


class Report(unittest.TestCase):
    def test_bare_run_reports_with_would_and_changes_nothing(self) -> None:
        host = FakeHost(directory(), files())
        front = frontend()
        code, out, err = reconcile(host, front, now=False)
        self.assertEqual((code, err), (0, ""), out)
        lines = out.splitlines()
        self.assertTrue(all(line.startswith("would ") for line in lines), lines)
        self.assertIn("would u-alice: user → admin (in GIDEON-Admins)", lines)
        self.assertIn("would u-bob: admin → user (not in GIDEON-Admins)", lines)
        self.assertIn("would u-carol: user → pending (not in GIDEON-Users)", lines)
        self.assertIn("would u-dave: pending → user (in GIDEON-Users)", lines)
        self.assertIn("would u-frank: user → pending (not in GIDEON-Users)", lines)
        self.assertIn("would inconsistency: zed is in GIDEON-Admins but not GIDEON-Users", lines)
        self.assertIn("would inconsistency: frank has no userPrincipalName", lines)
        self.assertIn("would orphaned knowledge base kb-1: owner u-carol is pending", lines)
        self.assertIn("would orphaned knowledge base kb-3: owner u-ghost is missing", lines)
        self.assertFalse(any("kb-4" in line for line in lines), "a restored owner is not an orphan")
        self.assertIn("would snapshot: 2 groups recorded", lines)
        self.assertIn("would record owners for 4 knowledge base(s)", lines)
        self.assertIn("would Summary: 5 correction(s), 2 orphaned knowledge base(s), 2 group(s) snapshotted.", lines)
        for absent in ("u-admin", "u-eval", "u-erin", "kb-2"):
            self.assertFalse(any(absent in line for line in lines), absent)
        self.assertEqual(front.role_updates, [])
        self.assertEqual(host.audit_sql, [])
        self.assertNotIn(OWNERS_PSQL, host.calls)
        self.assertNotIn(ADMIN_KEY, out)


class Enforce(unittest.TestCase):
    def test_now_probes_snapshots_then_intents_updates_and_applied_rows_in_order(self) -> None:
        host = FakeHost(directory(), files())
        front = frontend()
        code, out, err = reconcile(host, front, now=True)
        self.assertEqual((code, err), (0, ""), out)
        self.assertFalse(any(line.startswith("would ") for line in out.splitlines()))
        self.assertEqual(front.role_updates, [("u-alice", "admin"), ("u-bob", "user"), ("u-carol", "pending"), ("u-dave", "user"), ("u-frank", "pending")])
        lines = out.splitlines()
        self.assertEqual(lines[0], "snapshot: 2 groups recorded")
        self.assertEqual(lines[-1], (
            "Summary: 5 correction(s), 2 orphaned knowledge base(s), 2 group(s) snapshotted, "
            "0 matter(s) marked unowned, 0 mark(s) ended."
        ))
        self.assertLess(lines.index("u-alice: user → admin (in GIDEON-Admins)"), lines.index("orphaned knowledge base kb-1: owner u-carol is pending"))
        self.assertEqual(host.audit_sql[0], "SELECT 1;\n")
        snapshot = host.audit_sql[1]
        self.assertEqual(snapshot.count("membership_snapshot"), 2)
        self.assertIn('"account": "frank", "upn": null, "user_id": null', snapshot)
        self.assertIn('"account": "newbie", "upn": "newbie@example.org", "user_id": null', snapshot)
        kinds = [("intent" if "reconcile.role.intent" in sql else "applied") for sql in host.audit_sql[2:]]
        self.assertEqual(kinds, ["intent", "applied"] * 5)
        self.assertIn("\\set v_user 'u-alice'", host.audit_sql[2])
        self.assertIn('"to": "admin"', host.audit_sql[2])
        self.assertIn("\\set v_actor 'u-admin'", host.audit_sql[2])
        run_ids = {line for sql in host.audit_sql[1:] for line in sql.splitlines() if line.startswith("\\set v_run_id")}
        self.assertEqual(len(run_ids), 1)
        self.assertEqual(host.calls[-2:], [AUDIT_PSQL, OWNERS_PSQL])
        self.assertEqual(host.calls.count(OWNERS_PSQL), 1)
        script, = host.owners_sql
        self.assertIn(next(iter(run_ids)), script.splitlines())
        bound, = (line for line in script.splitlines() if line.startswith("\\bind "))
        self.assertEqual(json.loads(bound.removeprefix("\\bind '").removesuffix("'")), [
            {"kb_id": "kb-1", "owner_user_id": "u-carol", "unowned": True},
            {"kb_id": "kb-2", "owner_user_id": "u-erin", "unowned": False},
            {"kb_id": "kb-3", "owner_user_id": "u-ghost", "unowned": True},
            {"kb_id": "kb-4", "owner_user_id": "u-dave", "unowned": False},
        ])
        joined = "\n".join(host.audit_sql)
        self.assertIn("alice@example.org", joined)
        for text in ("Matter", ADMIN_KEY):
            self.assertNotIn(text, joined)

    def test_owner_events_follow_corrections_and_precede_inconsistencies_and_orphans(self) -> None:
        since = "2036-01-03T22:15:10Z"
        expiry = "2036-04-02T22:15:10Z"
        events = (
            "kb-1|matter_owner_changed||\n"
            f"kb-1|matter_unowned|{since}|{expiry}\n"
            f"kb-3|matter_unowned|{since}|{expiry}\n"
            f"kb-4|matter_unowned_ended|{since}|{expiry}\n"
        )
        commands = directory()
        commands[OWNERS_PSQL] = subprocess.CompletedProcess(list(OWNERS_PSQL), 0, events, "")
        host = FakeHost(commands, files())
        code, out, err = reconcile(host, frontend(), now=True)
        self.assertEqual((code, err), (0, ""), out)
        lines = out.splitlines()
        dates = f"unowned_since={since} expires_at={expiry}"
        start = lines.index("u-frank: user → pending (not in GIDEON-Users)") + 1
        self.assertEqual(lines[start:start + 5], [
            "matter_owner_changed kb-1",
            f"matter_unowned kb-1 {dates}",
            f"matter_unowned kb-3 {dates}",
            f"matter_unowned_ended kb-4 {dates}",
            "inconsistency: zed is in GIDEON-Admins but not GIDEON-Users",
        ])
        self.assertEqual(lines[-3:], [
            "orphaned knowledge base kb-1: owner u-carol is pending",
            "orphaned knowledge base kb-3: owner u-ghost is missing",
            "Summary: 5 correction(s), 2 orphaned knowledge base(s), 2 group(s) snapshotted, "
            "2 matter(s) marked unowned, 1 mark(s) ended.",
        ])

    def test_invalid_ids_are_counted_once_per_base_and_excluded_from_both_readings(self) -> None:
        for now in (False, True):
            with self.subTest(now=now):
                host = FakeHost(directory(), files())
                front = frontend()
                front.knowledge.extend([
                    {"id": "bad:id", "name": "Private", "user_id": "u-erin"},
                    {"id": "kb-5", "name": "Private", "user_id": "bad owner"},
                    {"id": "other:bad", "name": "Private", "user_id": "bad owner"},
                ])
                code, out, err = reconcile(host, front, now=now)
                self.assertEqual((code, err), (0, ""), out)
                self.assertNotIn("Private", out)
                if now:
                    self.assertIn("owners: 3 knowledge base(s) skipped", out)
                    self.assertIn("orphaned knowledge base kb-5: owner bad owner is missing", out)
                    script, = host.owners_sql
                    for invalid in ("bad:id", "kb-5", "other:bad", "bad owner", "Private"):
                        self.assertNotIn(invalid, script)
                    self.assertIn("kb-1", script)
                else:
                    self.assertIn("would record owners for 4 knowledge base(s)", out)
                    self.assertNotIn(OWNERS_PSQL, host.calls)

    def test_ownership_failure_keeps_applied_corrections_and_refuses_with_the_function_fix(self) -> None:
        commands = directory()
        commands[OWNERS_PSQL] = subprocess.CompletedProcess(list(OWNERS_PSQL), 3, "", "ERROR:  42883\n")
        host = FakeHost(commands, files())
        front = frontend()
        code, out, err = reconcile(host, front, now=True)
        self.assertEqual(code, 1)
        self.assertIn("SQLSTATE 42883", err)
        self.assertIn(report.apply_fix(), err)
        self.assertEqual(front.role_updates[-1], ("u-frank", "pending"))
        self.assertEqual(len(front.role_updates), 5)
        self.assertIn("reconcile.role.applied", host.audit_sql[-1])
        self.assertIn("u-frank: user → pending", out)
        self.assertNotIn("Summary:", out)
        self.assertNotIn("inconsistency:", out)
        self.assertNotIn("orphaned knowledge base", out)

    def test_failed_update_stops_after_its_intent_row(self) -> None:
        host = FakeHost(directory(), files())
        front = frontend()
        front.fail_update_for = "u-bob"
        code, _, err = reconcile(host, front, now=True)
        self.assertEqual(code, 1)
        self.assertIn("role update failed for u-bob", err)
        self.assertEqual(front.role_updates, [("u-alice", "admin")])
        self.assertIn("u-alice: user → admin", _)
        self.assertNotIn("u-bob:", _)
        self.assertNotIn("Summary:", _)
        intents = [sql for sql in host.audit_sql if "reconcile.role.intent" in sql]
        applied = [sql for sql in host.audit_sql if "reconcile.role.applied" in sql]
        self.assertEqual(len(intents), 2)
        self.assertEqual(len(applied), 1)
        self.assertNotIn(OWNERS_PSQL, host.calls)

    def test_audit_probe_failure_refuses_before_any_update(self) -> None:
        host = FakeHost(directory(), files(), audit_rc=2)
        front = frontend()
        code, _, err = reconcile(host, front, now=True)
        self.assertEqual(code, 1)
        self.assertIn("audit writer is unavailable", err)
        self.assertIn("logs postgres", err)
        self.assertEqual(front.role_updates, [])
        self.assertEqual(host.audit_sql, ["SELECT 1;\n"])


class OneEnforcingRun(unittest.TestCase):
    def test_enforcing_run_holds_the_reconcile_lock_and_releases_it(self) -> None:
        host = FakeHost(directory(), files())
        code, out, err = reconcile(host, frontend(), now=True)
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(host.guard.take_calls, [backuplock.RECONCILE_LOCK.path])
        self.assertEqual(host.guard.locks, {})

    def test_bare_run_takes_no_lock(self) -> None:
        host = FakeHost(directory(), files())
        code, _, err = reconcile(host, frontend(), now=False)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(host.guard.take_calls, [])

    def test_a_held_lock_refuses_before_any_read_or_write(self) -> None:
        host = FakeHost(directory(), files())
        holder = backuplock.Record("gideon users reconcile", 4242, backuplock.datetime.datetime(2035, 1, 1, tzinfo=backuplock.datetime.UTC))
        host.guard.locks[backuplock.RECONCILE_LOCK.path] = holder.to_json()
        front = frontend()
        code, out, err = reconcile(host, front, now=True)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("the users reconcile lock is held by gideon users reconcile", err)
        self.assertIn("pid 4242", err)
        self.assertEqual(host.audit_sql, [])
        self.assertEqual(front.role_updates, [])
        self.assertNotIn(OWNERS_PSQL, host.calls)
        self.assertNotIn(search(USERS_DN), host.calls)
        self.assertNotIn(search(ADMINS_DN), host.calls)
        self.assertIn(backuplock.RECONCILE_LOCK.path, host.guard.locks)

    def test_a_failed_owners_write_still_releases_the_lock(self) -> None:
        commands = directory()
        commands[OWNERS_PSQL] = subprocess.CompletedProcess(list(OWNERS_PSQL), 3, "", "ERROR:  22023\n")
        host = FakeHost(commands, files())
        code, _, _ = reconcile(host, frontend(), now=True)
        self.assertEqual(code, 1)
        self.assertEqual(host.guard.locks, {})


class Refusals(unittest.TestCase):
    def assert_short_read(self, front: Frontend, count: int) -> None:
        host = FakeHost(directory(), files())
        code, out, err = reconcile(host, front, now=True)
        self.assertEqual((code, out), (1, ""))
        self.assertIn(f"{count} distinct ids, reported total {count + 1}", err)
        self.assertIn("Open WebUI", err)
        self.assertEqual(host.audit_sql, ["SELECT 1;\n"])
        self.assertEqual(front.role_updates, [])
        self.assertNotIn(OWNERS_PSQL, host.calls)

    def test_user_list_one_short_refuses_before_snapshot_correction_or_owner_write(self) -> None:
        front = frontend()
        front.user_total = len(front.users) + 1
        self.assert_short_read(front, len(front.users))

    def test_knowledge_list_one_short_refuses_before_snapshot_correction_or_owner_write(self) -> None:
        front = frontend()
        front.knowledge_total = len(front.knowledge) + 1
        self.assert_short_read(front, len(front.knowledge))

    def test_root_and_missing_key_fixes_follow_the_invoked_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                root_command = "gideon" if installed else "python3 -m gideon"
                apply_command = "gideon" if installed else "sudo python3 -m gideon"

                code, out, err = reconcile(
                    FakeHost(directory(), files(), euid=1000), frontend(), now=False
                )
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    f"gideon users reconcile: root is required. Fix: Run {root_command} users reconcile as root, for example with sudo.\n",
                )

                code, out, err = reconcile(
                    FakeHost(directory(), files(admin_key=False)), frontend(), now=False
                )
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(
                    err,
                    f"gideon users reconcile: the break-glass API key is missing. Fix: Run {apply_command} apply, then retry.\n",
                )
                if installed:
                    self.assertNotIn("python3 -m gideon", err)

    def test_root_required(self) -> None:
        code, _, err = reconcile(FakeHost(directory(), files(), euid=1000), frontend(), now=False)
        self.assertEqual(code, 1)
        self.assertIn("sudo", err)

    def test_missing_admin_key_names_apply(self) -> None:
        code, _, err = reconcile(FakeHost(directory(), files(admin_key=False)), frontend(), now=False)
        self.assertEqual(code, 1)
        self.assertIn("gideon apply", err)

    def test_directory_failure_names_the_leaf_and_the_checklist(self) -> None:
        commands = directory()
        commands[search(ADMINS_DN)] = subprocess.CompletedProcess(list(search(ADMINS_DN)), 49, "", "invalid credentials")
        host = FakeHost(commands, files())
        front = frontend()
        code, _, err = reconcile(host, front, now=True)
        self.assertEqual(code, 1)
        self.assertIn("auth.ldap.admins_group", err)
        self.assertIn("docs/runbooks/office-services-setup.md §1", err)
        self.assertEqual(front.role_updates, [])

    def test_frontend_not_ready_refuses_with_logs(self) -> None:
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                front = frontend()
                front.ready = False
                code, out, err = reconcile(FakeHost(directory(), files()), front, now=False)
                self.assertEqual((code, out), (1, ""))
                row, = err.splitlines()
                detail, _, read = row.partition(" Fix: ")
                self.assertIn("Open WebUI is not ready", detail)
                assert_logs_fix(self, read, ("open-webui",), PRODUCTION_STACK)

    def test_password_never_reaches_argv(self) -> None:
        host = FakeHost(directory(), files())
        reconcile(host, frontend(), now=False)
        for call in host.calls:
            if call and call[0] == "env":
                self.assertIn("-y", call)
                self.assertIn("/etc/gideon/secrets/ldap_bind_password", call)
