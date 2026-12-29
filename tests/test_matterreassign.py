"""Matter transfers: reach checks, the two audit writes and uncertain commit replies."""

import contextlib
import io
import json
import subprocess
import unittest
from collections.abc import Mapping

from forms_harness import command_form
from test_users_reconcile import (
    ADMIN_KEY,
    ADMINS_DN,
    AUDIT_PSQL,
    RENDERED,
    SITE,
    USERS_DN,
    FakeClient,
    FakeHost,
    Frontend,
    directory,
    files,
    frontend,
    search,
)

from gideon.cli import build_parser
from gideon.host import audit, backuplock, keptturns, matterreassign, owuiowner, report
from gideon.host.owui import Client, Response
from gideon.host.render.owui import BREAK_GLASS, EVAL_IDENTITY
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.host.stack import exec_argv
from gideon.host.sysio import Command, PathLike

_MARK = tuple(exec_argv(
    RENDERED, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
    "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
    "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
))
_CALL = tuple(keptturns.psql_argv(
    RENDERED, owuiowner.CALLER, keptturns.FRONTEND_DATABASE, "-v", "VERBOSITY=sqlstate",
))
_MATTER = "kb-1"
_TARGET = "ERIN@example.org"
_PREVIOUS = "u-carol"
_NEW = "u-erin"
_NOISE = f"{_TARGET} Fictitious Astronomer child diagnostic"
_READS = ["ready", "probe", "mark", "users", "admins", "accounts", "knowledge"]


class Host(FakeHost):
    """Record stdin and answer the two reads and the three audit calls separately."""

    def __init__(self) -> None:
        super().__init__(directory(), files())
        self.events: list[str] = []
        self.inputs: list[str] = []
        self.mark = "1\n"
        self.mark_exit = 0
        self.mark_error = False
        self.reply = "changed\n"
        self.exit = 0
        self.diagnostics = _NOISE
        self.failure: Exception | None = None
        self.fail_audit = ""
        self.key_unreadable = False

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        """Model an unreadable key separately from a missing one."""
        if self.key_unreadable and str(path).endswith("_admin_api_key"):
            raise PermissionError("invented unreadable credential")
        return super().read_text(path, encoding=encoding)

    def run(
        self, argv: Command, *,
        check: bool = False, input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Track each ordered operation and return its scripted exit status."""
        command = tuple(argv)
        assert backuplock.RECONCILE_LOCK.path in self.guard.locks
        if command == AUDIT_PSQL:
            stage = ("probe", "intent", "applied")[len(self.audit_sql)]
            self.events.append(stage)
            if stage == self.fail_audit:
                self.audit_rc = 3
        elif command == search(USERS_DN):
            self.events.append("users")
        elif command == search(ADMINS_DN):
            self.events.append("admins")
        elif command in (_MARK, _CALL):
            self.calls.append(command)
            self.inputs.append(input or "")
            if command == _MARK:
                self.events.append("mark")
                if self.mark_error:
                    raise FileNotFoundError(_NOISE)
                return subprocess.CompletedProcess(command, self.mark_exit, self.mark, self.diagnostics)
            self.events.append("change")
            if self.failure is not None:
                raise self.failure
            return subprocess.CompletedProcess(command, self.exit, self.reply, self.diagnostics)
        return super().run(argv, input=input)


class Accounts(Frontend):
    """Observe listing order and model the owner visible during a confirming read."""

    def __init__(self, host: Host) -> None:
        fixture = frontend()
        super().__init__(fixture.users, fixture.knowledge)
        self.host = host
        self.confirmed_owner: str | None = None
        self.fail_read = ""

    def handle(self, method: str, path: str, body: object | None, credential: str | None) -> Response:
        """Log frontend reads and expose any second ownership reading."""
        route = path.partition("?")[0]
        events = self.host.events
        if route == "/ready":
            if not events:
                events.append("ready")
        else:
            assert backuplock.RECONCILE_LOCK.path in self.host.guard.locks
            if route == "/api/v1/users/all":
                if "accounts" not in events:
                    events.append("accounts")
            elif route == "/api/v1/knowledge/":
                if not path.endswith("page=1"):
                    reply = super().handle(method, path, body, credential)
                    if events[-1] == "confirm" and self.confirmed_owner == _PREVIOUS:
                        self.knowledge[0]["user_id"] = _NEW
                    return reply
                if "knowledge" in events:
                    events.append("confirm")
                    self.knowledge = [] if self.confirmed_owner is None else [
                        {**self.knowledge[0], "user_id": self.confirmed_owner},
                    ]
                else:
                    events.append("knowledge")
            else:
                raise AssertionError(route)
            if events[-1] == self.fail_read:
                raise OSError(_NOISE)
        return super().handle(method, path, body, credential)


class Reassign(unittest.TestCase):
    """The command under both command forms, from argv to the last write."""

    def setUp(self) -> None:
        """Build the same command tree as the product."""
        self.parser = build_parser()

    def fresh(self) -> None:
        """Give one case its own host and account state."""
        self.host = Host()
        self.front = Accounts(self.host)

    def command(self, *, matter: str = _MATTER, address: str = _TARGET) -> tuple[int, str, str]:
        """Run the parsed command and check the log, lock and privacy boundaries."""
        args = self.parser.parse_args(["matters", "reassign", matter, address])
        out, err = io.StringIO(), io.StringIO()

        def factory(*, api_key: str | None = None, token: str | None = None) -> Client:
            return FakeClient(self.front, api_key=api_key, token=token)

        initial_locks = self.host.guard.locks.copy()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = matterreassign.run_matters_reassign(args, host=self.host, client_factory=factory, sleep=lambda _: None)
        transcript = out.getvalue() + err.getvalue() + repr((
            args, self.host.calls, self.host.audit_sql, self.host.inputs, self.host.guard.locks,
        ))
        for value in (address, _NOISE, "Fictitious Astronomer", ADMIN_KEY, self.front.users[4]["email"]):
            if value:
                self.assertNotIn(value.casefold(), transcript.casefold())
        self.assertEqual(self.front.role_updates, [])
        self.assertEqual(self.host.owners_sql, [])
        self.assertEqual(self.host.guard.locks, initial_locks)
        return code, out.getvalue(), err.getvalue()

    def refusal(self, *, matter: str = _MATTER, address: str = _TARGET) -> tuple[str, str]:
        """Check the refusal shape and return its two parts."""
        code, out, err = self.command(matter=matter, address=address)
        self.assertEqual((code, out), (1, ""), err)
        line, = err.splitlines()
        detail, separator, fix = line.partition(" Fix: ")
        self.assertTrue(detail.startswith(report.command_name("matters reassign") + ": "), line)
        self.assertTrue(separator and fix, line)
        return detail, fix

    def test_binding_order_audit_pair_and_next_step(self) -> None:
        """Check the two SQL bindings, paired audit rows and printed follow-up."""
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.fresh()
                code, out, err = self.command()
                self.assertEqual((code, err), (0, ""), err)
                self.assertEqual(self.host.events, [*_READS, "intent", "change", "applied"])
                first, explanation, step = out.splitlines()
                for identifier in (_MATTER, _PREVIOUS, _NEW):
                    self.assertIn(identifier, first)
                    self.assertNotIn(identifier, repr(self.host.calls))
                self.assertIn("delete date", explanation)
                self.assertIn("again", explanation)
                self.assertEqual(step, report.next_step("users reconcile --now"))
                mark, call = self.host.inputs
                self.assertIn("public.unowned_matters", mark)
                self.assertIn(keptturns.bind_script("", [_MATTER]).lstrip(), mark)
                self.assertEqual(call, keptturns.bind_script(owuiowner.CALL, [_MATTER, _PREVIOUS, _NEW]))
                probe, intent, applied = self.host.audit_sql
                self.assertEqual(probe, "SELECT 1;\n")
                _, run_id = intent.split("\\set v_run_id '", 1)
                run_id = run_id.split("'", 1)[0]
                self.assertTrue(run_id)
                for kind, sql in (("matter_reassign", intent), ("matter_reassigned", applied)):
                    detail = {"previous_owner_user_id": _PREVIOUS, "owner_user_id": _NEW}
                    self.assertIn(audit.set_variable("v_run_id", run_id), sql)
                    self.assertIn(audit.set_variable("v_kind", kind), sql)
                    self.assertIn(audit.set_variable("v_user", _NEW), sql)
                    self.assertIn(audit.set_variable("v_detail", json.dumps(detail, sort_keys=True)), sql)
                    self.assertIn(audit.set_variable("v_kb", '{"' + _MATTER + '"}'), sql)
                    self.assertNotIn("v_actor", sql)
                    self.assertNotIn("v_chat", sql)

    def test_preflight_and_lock_refusals(self) -> None:
        """Stop at each preflight and refuse before later calls."""
        for installed in (False, True):
            for case in ("id", "address", "root", "site", "key", "unreadable", "ready", "lock", "probe"):
                with self.subTest(installed=installed, case=case), command_form(installed):
                    self.fresh()
                    matter, address = _MATTER, _TARGET
                    expected: list[str] = []
                    match case:
                        case "id":
                            matter = "bad:id"
                            fix = report.command("status")
                        case "address":
                            address = "two words@example.invalid"
                            fix = "address"
                        case "root":
                            self.host.euid = 42
                            fix = report.root_fix("matters reassign")
                        case "site":
                            self.host.files[SITE] = "no: ["
                            fix = "site file"
                        case "key":
                            self.host.files = files(admin_key=False)
                            fix = report.apply_fix()
                        case "unreadable":
                            self.host.key_unreadable = True
                            fix = "secret file"
                        case "ready":
                            self.front.ready = False
                            expected = ["ready"]
                            fix = report.command("logs open-webui")
                        case "lock":
                            holder = backuplock.Record("gideon users reconcile", 4242, backuplock.datetime.datetime(2035, 1, 1, tzinfo=backuplock.datetime.UTC))
                            self.host.guard.locks[backuplock.RECONCILE_LOCK.path] = holder.to_json()
                            expected = ["ready"]
                            fix = f"ps -p {holder.pid}"
                        case "probe":
                            self.host.fail_audit = "probe"
                            expected = ["ready", "probe"]
                            fix = report.command("logs postgres")
                    _, repair = self.refusal(matter=matter, address=address)
                    self.assertIn(fix, repair)
                    self.assertEqual(self.host.events, expected)
                    self.assertNotIn(_CALL, self.host.calls)

    def test_invalid_address_never_causes_a_directory_or_readiness_request(self) -> None:
        """Reject malformed and overlong inputs before touching a service."""
        for address in (
            "", "@example.invalid", "nobody@", "a@b@c", "a\\b\n@example.invalid", "a\x00@example.invalid",
            "a\u0085@example.invalid", "a\u200b@example.invalid", "a" * 255 + "@example.invalid",
        ):
            with self.subTest(length=len(address)):
                self.fresh()
                detail, _ = self.refusal(address=address)
                self.assertIn("the sign-in address is invalid.", detail)
                self.assertEqual(self.host.calls, [])
                self.assertEqual(self.host.events, [])

    def test_view_directory_and_listing_refusals_do_not_write(self) -> None:
        """Check the last read and the repair for each refusal."""
        steps = [*_READS, "intent"]
        for installed in (False, True):
            for case, step, fix in (
                ("absent", "mark", "status"), ("mark failure", "mark", "logs postgres"),
                ("malformed", "mark", "logs postgres"), ("directory", "admins", "LDAP"),
                ("accounts", "accounts", "retry"), ("knowledge", "knowledge", "logs open-webui"),
                ("missing base", "knowledge", "logs open-webui"), ("intent", "intent", "logs postgres"),
            ):
                with self.subTest(case=case, installed=installed), command_form(installed):
                    self.fresh()
                    if case == "absent":
                        self.host.mark = ""
                    elif case == "mark failure":
                        self.host.mark_exit = 2
                    elif case == "malformed":
                        self.host.mark = "1\n1\n"
                    elif case == "directory":
                        command = search(ADMINS_DN)
                        self.host.commands[command] = subprocess.CompletedProcess(command, 49, "", _NOISE)
                    elif case == "accounts":
                        self.front.user_total = len(self.front.users) + 1
                    elif case == "knowledge":
                        self.front.fail_read = "knowledge"
                    elif case == "missing base":
                        self.front.knowledge = []
                    else:
                        self.host.fail_audit = "intent"
                    _, repair = self.refusal()
                    self.assertIn(report.command(fix) if fix.startswith(("status", "logs")) else fix, repair)
                    self.assertEqual(self.host.events, steps[:steps.index(step) + 1])
                    self.assertNotIn(_CALL, self.host.calls)

    def test_only_a_current_and_reconciled_active_human_can_receive_the_matter(self) -> None:
        """Check both present and projected standing before recording intent."""
        for installed in (False, True):
            for address, fix in (
                ("absent@example.invalid", "once"), (BREAK_GLASS.email, "active account"),
                (EVAL_IDENTITY.email, "active account"), ("carol@example.org", "users reconcile --now"),
                ("dave@example.org", "users reconcile --now"), ("frank@example.org", "users reconcile --now"),
                ("erin@example.org", "users reconcile --now"),
            ):
                with self.subTest(installed=installed), command_form(installed):
                    self.fresh()
                    self.front.knowledge[0]["user_id"] = _NEW if address == "erin@example.org" else "u-absent"
                    detail, repair = self.refusal(address=address)
                    self.assertIn(report.command(fix) if fix.startswith("users") else fix, repair)
                    if address == "erin@example.org":
                        self.assertIn("already the owner", detail)
                    if address in ("carol@example.org", "dave@example.org", "frank@example.org"):
                        self.assertIn("GIDEON-Users", repair)
                    self.assertEqual(self.host.events, _READS)

    def test_invalid_identifiers_ambiguous_recipients_and_failed_view_refuse_before_intent(self) -> None:
        """Refuse corrupt listings, an ambiguous address and a failed metrics child."""
        for installed in (False, True):
            for case in ("recipient", "previous", "duplicate", "view", "view missing", "view execution"):
                with self.subTest(case=case, installed=installed), command_form(installed):
                    self.fresh()
                    if case == "recipient":
                        self.front.users[6]["id"] = _NOISE
                    elif case == "previous":
                        self.front.knowledge[0]["user_id"] = _NOISE
                    elif case == "duplicate":
                        self.front.users[3]["email"] = _TARGET
                    elif case == "view":
                        self.host.mark = _NOISE
                    elif case == "view missing":
                        self.host.mark_exit = 3
                        self.host.diagnostics = f"ERROR:  42P01\n{_NOISE}"
                    else:
                        self.host.mark_error = True
                    _, fix = self.refusal()
                    if case == "view missing":
                        self.assertEqual(fix, report.apply_fix())
                    else:
                        service = "postgres" if case.startswith("view") else "open-webui"
                        self.assertEqual(fix, report.command(f"logs {service}"))
                    self.assertEqual(self.host.audit_sql, ["SELECT 1;\n"])
                    self.assertNotIn(_CALL, self.host.calls)

    def test_an_active_administrator_can_take_over(self) -> None:
        """Allow an administrator who will be an ordinary user after reconcile."""
        self.fresh()
        code, out, err = self.command(address="bob@example.org")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("u-bob", out)

    def test_every_unchanged_outcome_leaves_only_the_intent(self) -> None:
        """Refuse every non-changing outcome without recording application."""
        for installed in (False, True):
            for word in owuiowner.OUTCOMES - {"changed"}:
                with self.subTest(installed=installed, word=word), command_form(installed):
                    self.fresh()
                    self.host.reply = word + "\n"
                    detail, fix = self.refusal()
                    self.assertIn("Nothing was written", detail)
                    self.assertIn("same command", fix)
                    self.assertEqual(self.host.events, [*_READS, "intent", "change"])

    def test_apply_repairs_a_missing_or_closed_role_schema_or_function(self) -> None:
        """Send a restored database without the caller's reach to apply."""
        for installed in (False, True):
            for diagnostic in (
                f'psql: error: connection failed: FATAL:  role "{owuiowner.CALLER}" does not exist',
                f'psql: error: FATAL:  role "{owuiowner.CALLER}" is not permitted to log in',
                "3F000", "42883", "42501", "28000", "42704",
            ):
                with self.subTest(installed=installed, diagnostic=diagnostic), command_form(installed):
                    self.fresh()
                    self.host.exit = 2 if "FATAL" in diagnostic else 3
                    self.host.diagnostics = (
                        diagnostic if "FATAL" in diagnostic else f"psql:<stdin>:3: ERROR:  {diagnostic}\n"
                    )
                    detail, fix = self.refusal()
                    self.assertIn("Nothing was written", detail)
                    self.assertEqual(fix, report.apply_fix())
                    self.assertEqual(self.host.events, [*_READS, "intent", "change"])

    def test_statement_errors_rolled_back_without_a_second_read(self) -> None:
        """Distinguish known statement failures from a lost connection."""
        for installed in (False, True):
            for state in ("55P03", "57014", "P0001"):
                with self.subTest(installed=installed, state=state), command_form(installed):
                    self.fresh()
                    self.host.exit = 3
                    self.host.diagnostics = f"psql:<stdin>:3: ERROR:  {state}\n{_NOISE}"
                    detail, fix = self.refusal()
                    self.assertIn("Nothing was written", detail)
                    self.assertIn("rolled back", detail)
                    self.assertIn("same command", fix)
                    self.assertEqual(self.host.events, [*_READS, "intent", "change"])
                    self.assertEqual(len(self.host.audit_sql), 2)

    def test_uncertain_child_requires_one_confirming_read_before_an_applied_row(self) -> None:
        """Model a late commit, a visible commit and a failed confirming read."""
        for installed in (False, True):
            for cause in ("timeout", "killed", "missing", "unreadable", "extra row", "lost reply", "transport"):
                for observed in (_NEW, _PREVIOUS, "other-id", None, "read failed"):
                    with self.subTest(installed=installed, cause=cause, observed=observed), command_form(installed):
                        self.fresh()
                        if cause == "timeout":
                            self.host.failure = subprocess.TimeoutExpired(["fixture"], 1, stderr=_NOISE)
                        elif cause == "missing":
                            self.host.failure = FileNotFoundError(_NOISE)
                        elif cause == "unreadable":
                            self.host.failure = UnicodeError(_NOISE)
                        elif cause == "extra row":
                            self.host.reply = "changed\nchanged\n"
                        elif cause == "lost reply":
                            self.host.reply = ""
                        else:
                            self.host.exit = -9 if cause == "killed" else 2
                        self.front.confirmed_owner = observed
                        if observed == "read failed":
                            self.front.fail_read = "confirm"
                        if observed == _NEW:
                            code, out, err = self.command()
                            self.assertEqual((code, err), (0, ""), out)
                            self.assertEqual(self.host.events[-1], "applied")
                        else:
                            detail, fix = self.refusal()
                            self.assertIn("unconfirmed", detail)
                            self.assertIn("same command", fix)
                            self.assertNotIn("users reconcile", fix)
                            self.assertEqual(len(self.host.audit_sql), 2)
                            if observed == _PREVIOUS:
                                self.assertEqual(self.front.knowledge[0]["user_id"], _NEW)
                                self.assertNotIn("applied", self.host.events)
                        self.assertEqual(self.host.events.count("confirm"), 1)
                        self.assertEqual(self.host.calls.count(_CALL), 1)

    def test_applied_write_failure_requires_audit_lookup_and_reconcile(self) -> None:
        """Give the row check and the still-needed mark-clearing command."""
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.fresh()
                self.host.fail_audit = "applied"
                detail, fix = self.refusal()
                self.assertIn("owner changed", detail)
                self.assertIn("unconfirmed", detail)
                self.assertIn(report.command(f"audit query --kb {_MATTER}"), fix)
                self.assertIn(report.command("users reconcile --now"), fix)
                self.assertEqual(self.host.events, [*_READS, "intent", "change", "applied"])
