"""The frontend reconcile's column grants against the real frontend tables.

Run with ``python3 -m unittest tests/contract/owui_reconcile_tables.py`` on the
self-hosted runner after the images are mirrored. The throwaway stack starts
Postgres, converges the stores from this checkout, starts Open WebUI, and
converges the reader after frontend readiness. The cases hold the catalog, the
reader's reach even in a read-write transaction, the fail-closed login and
reconvergence of its grants, the life of a membership and chat, and the server
ending an idle read transaction so a frontend migration can proceed. The
reader's own statements build the snapshot. The Postgres log is checked for the
absence of the invented frontend names and contents after these cases.

For a hand run from the checkout root, use
``sudo -H -u gh-runner env DOCKER_CONTEXT=gideon-runner python3 -B -m unittest tests/contract/owui_reconcile_tables.py``
for the runner's daemon, or ``sudo python3 -B -m unittest tests/contract/owui_reconcile_tables.py``
for the system daemon. The two daemons do not see each other's projects. The
shared contract lock clears both throwaway projects and is held through teardown.
The shared stack reads ``GIDEON_CONTRACT_REGISTRY``, ``GIDEON_CONTRACT_PORT``,
and ``GIDEON_CONTRACT_LOCK_WAIT``.
"""

import csv
import http.client
import io
import json
import secrets as token_secrets
import shutil
import subprocess
import sys
import time
import unittest
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import owui_apply_manifest as manifest_contract
import stackguard

from gideon.host import owui, owuitables, owuiturn, secrets, stack, stores
from gideon.host.render.owui import BREAK_GLASS, GENERAL_MODEL_ID
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike

_OWNER_NAME = "Fictitious reconcile paper-moon reader"
_OWNER_EMAIL = "paper-moon-reconcile@example.invalid"
_KNOWLEDGE_NAMES = ("Fictitious paper-moon archive", "Fictitious paper-star archive")
_KNOWLEDGE_DESCRIPTION = "Invented archive of paper constellations"
_FILE_NAME = "fictitious-paper-moon.txt"
_FILE_CONTENT = "The fictitious paper moon rests on a cardboard telescope."
_CHAT_TITLE = "Fictitious paper-moon conversation"
_CHAT_CONTENT = "Can the invented telescope see a paper star?"
_REACH_CHAT_TITLE = "Fictitious reader contract"


class ContractHost(manifest_contract.ContractHost):
    """Keep the shared lock inherited by the product's Compose invocations too."""

    def __init__(self, contract_stack: manifest_contract.ContractStack) -> None:
        super().__init__()
        self.stack = contract_stack

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        # The stores' Host calls are the same Compose argv the stack owns.
        prefix = stack.compose_argv(self.stack.directory)
        assert list(argv[:len(prefix)]) == prefix
        assert cwd is None and timeout is None and not passthrough
        result = self.stack.compose(*argv[len(prefix):], input=input, env=env)
        if check:
            result.check_returncode()
        return result


class ReconcileTablesContract(unittest.TestCase):
    guard: stackguard.LockHandle
    stack: manifest_contract.ContractStack
    original_secrets_dir: Path
    host: ContractHost
    initial_login: list[list[str]]
    initial_connection: subprocess.CompletedProcess[str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.guard = stackguard.guard()
        try:
            cls.original_secrets_dir = secrets.current_directory()
            cls.stack = manifest_contract.ContractStack(cls.guard)
            secrets.select_directory(cls.stack.secrets)
            cls.host = ContractHost(cls.stack)
            up = cls.stack.compose(
                "up", "-d", "--wait", "--wait-timeout", str(manifest_contract.HEALTHY_ATTEMPTS * 5), "postgres",
            )
            assert up.returncode == 0, up.stderr
            converged = stores.converge(cls.host, cls.stack.directory, root=manifest_contract.ROOT)
            assert converged.ok, converged.problem
            assert converged.created_roles == tuple(spec.name for spec in stores.ROLE_SPECS), converged
            assert converged.applied_migrations == tuple(
                sorted(path.stem for path in (manifest_contract.ROOT / "migrations").glob("*.sql"))
            ), converged
            cls.initial_login = cls._login_state()
            cls.initial_connection = cls._psql("SELECT 1;\n", role=stores.OWUI_READER_ROLE)

            up = cls.stack.compose("up", "-d", "open-webui")
            assert up.returncode == 0, up.stderr
            ready = owui.wait_ready(
                manifest_contract.client_factory(), attempts=manifest_contract.READY_ATTEMPTS, sleep=time.sleep,
            )
            assert ready.ok, ready.problem
            cls._converge_reader()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            if hasattr(cls, "stack"):
                secrets.select_directory(cls.original_secrets_dir)
                down = cls.stack.compose("down", "-v", "--remove-orphans")
                assert down.returncode == 0, down.stderr
                shutil.rmtree(cls.stack.directory)
        finally:
            cls.guard.release()

    @staticmethod
    def _psql_args(role: str, database: str) -> tuple[str, ...]:
        return (
            "exec", "-T", "postgres", "psql", "-X", "-w", "-U", role, "-d", database,
            "-v", "ON_ERROR_STOP=1", "-q", "--csv", "-t", "-f", "-",
        )

    @classmethod
    def _psql(
        cls, sql: str, *, role: str = "postgres", database: str = "openwebui",
    ) -> subprocess.CompletedProcess[str]:
        return cls.stack.compose(*cls._psql_args(role, database), input=sql)

    @classmethod
    def _rows(
        cls, sql: str, *, role: str = "postgres", database: str = "openwebui",
    ) -> list[list[str]]:
        result = cls._psql(sql, role=role, database=database)
        assert result.returncode == 0, result.stderr
        return list(csv.reader(io.StringIO(result.stdout)))

    @classmethod
    def _login_state(cls) -> list[list[str]]:
        return cls._rows(f"SELECT rolcanlogin FROM pg_roles WHERE rolname = '{stores.OWUI_READER_ROLE}';\n", database="postgres")

    @classmethod
    def _converge_reader(cls) -> str:
        result = stores.converge_owui_reader(cls.host, cls.stack.directory)
        assert isinstance(result, str), result
        return result

    def _snapshot(self) -> owuitables.Snapshot:
        rows = [self._rows(sql, role=stores.OWUI_READER_ROLE) for sql in owuitables.STATEMENTS.values()]
        snapshot = owuitables.build_snapshot(*rows)
        self.assertEqual(snapshot.dropped_rows, dict.fromkeys(owuitables.TABLE_COLUMNS, 0))
        self.assertEqual(snapshot.dangling_memberships, 0)
        return snapshot

    def _assert_grants(self) -> None:
        # These catalog views expand any table grants into column privileges;
        # the separate table check also catches a table-level grant itself.
        where = f"WHERE table_schema = 'public' AND grantee IN ('{stores.OWUI_READER_ROLE}', 'PUBLIC')"
        table_grants = self._rows(f"SELECT table_name, privilege_type FROM information_schema.table_privileges {where};\n")
        self.assertEqual(table_grants, [])
        column_grants = self._rows(
            "SELECT table_schema || '.' || table_name, column_name, privilege_type, is_grantable "
            f"FROM information_schema.column_privileges {where};\n"
        )
        self.assertCountEqual(column_grants, [
            [table, column.name, "SELECT", "NO"]
            for table, columns in owuitables.TABLE_COLUMNS.items() for column in columns
        ])

    def _assert_login_refused(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'role "{stores.OWUI_READER_ROLE}" is not permitted to log in', result.stderr)

    def _assert_privilege_refusal(self, sql: str, *, read_write: bool = False, write: bool = False) -> None:
        # On a regression, a successful mutation is still rolled back.
        begin = "BEGIN READ WRITE;" if read_write else "BEGIN;"
        result = self._psql(f"\\set VERBOSITY sqlstate\n{begin}\n{sql}\nROLLBACK;\n", role=stores.OWUI_READER_ROLE)
        self.assertNotEqual(result.returncode, 0, sql)
        states = ("42501", "25006") if write and not read_write else ("42501",)
        self.assertTrue(any(state in result.stderr for state in states), (sql, result.stderr))

    def test_catalog(self) -> None:
        tables = ", ".join(f"'{table}'" for table in owuitables.TABLE_COLUMNS)
        observed_tables = self._rows(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables "
            f"WHERE table_type = 'BASE TABLE' AND table_schema || '.' || table_name IN ({tables});\n"
        )
        self.assertCountEqual(observed_tables, [[table] for table in owuitables.TABLE_COLUMNS])
        observed_columns = self._rows(
            "SELECT table_schema || '.' || table_name, column_name, data_type FROM information_schema.columns "
            f"WHERE table_schema || '.' || table_name IN ({tables});\n"
        )
        actual = {(table, name): data_type for table, name, data_type in observed_columns}
        for table, columns in owuitables.TABLE_COLUMNS.items():
            for column in columns:
                with self.subTest(table=table, column=column.name):
                    self.assertEqual(actual.get((table, column.name)), column.data_type)
            for name in owuitables.SOFT_DELETE_MARKERS:
                self.assertNotIn((table, name), actual)

        # With only pg_catalog on the search path, the deparsed foreign keys
        # carry their referenced tables' schema names.
        constraints = self._rows(
            "SET search_path TO pg_catalog;\n"
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'public.knowledge_file'::regclass AND contype IN ('u', 'f');\n"
        )
        self.assertIn(["UNIQUE (knowledge_id, file_id)"], constraints)
        self.assertIn(["FOREIGN KEY (knowledge_id) REFERENCES public.knowledge(id) ON DELETE CASCADE"], constraints)
        self.assertIn(["FOREIGN KEY (file_id) REFERENCES public.file(id) ON DELETE CASCADE"], constraints)

    def test_role_reach(self) -> None:
        self.assertEqual(self._rows("SHOW default_transaction_read_only;\n", role=stores.OWUI_READER_ROLE), [["on"]])
        self.assertEqual(self._rows(
            "BEGIN READ WRITE;\nSHOW transaction_read_only;\nROLLBACK;\n", role=stores.OWUI_READER_ROLE,
        ), [["off"]])
        # A real chat gives the snapshot a nonempty row without needing the
        # vector store. All four statements run even when a table is empty.
        token = owuiturn.signin(
            manifest_contract.client_factory, BREAK_GLASS.email, self.stack.passwords["gideon_admin_password"],
        )
        client = manifest_contract.client_factory(token=token)
        owner, = (user for user in client.users_all() if user.email == BREAK_GLASS.email)
        created = client.request("POST", "/api/v1/chats/new", {"chat": {
            "title": _REACH_CHAT_TITLE, "models": [GENERAL_MODEL_ID],
            "history": {"currentId": None, "messages": {}}, "messages": [],
        }})
        self.assertEqual(created.status, 200)
        assert isinstance(created.body, dict)
        chat_id = created.body.get("id")
        assert isinstance(chat_id, str)
        try:
            snapshot = self._snapshot()
            self.assertIn((chat_id, owner.id), snapshot.chats)
        finally:
            self.assertIsNone(owuiturn.delete_chat(client, chat_id), "Contract chat cleanup failed.")

        for table, column in (
            ("public.knowledge", "name"), ("public.knowledge_file", "directory_id"),
            ("public.file", "filename"), ("public.file", "data"), ("public.file", "meta"),
            ("public.chat", "chat"), ("public.chat", "title"),
        ):
            with self.subTest(table=table, column=column):
                self._assert_privilege_refusal(f"SELECT {column} FROM {table} LIMIT 0;")
        for table in ('public."user"', "public.auth", "public.access_grant", "public.chat_file", "public.feedback"):
            with self.subTest(table=table):
                self._assert_privilege_refusal(f"SELECT * FROM {table} LIMIT 0;")

        writes: list[str] = []
        for table, columns in owuitables.TABLE_COLUMNS.items():
            column = columns[0].name
            writes.extend((
                f"INSERT INTO {table} ({column}) VALUES ('fictitious-write-probe');",
                f"UPDATE {table} SET {column} = 'fictitious-write-probe' WHERE false;",
                f"DELETE FROM {table} WHERE false;", f"TRUNCATE TABLE {table};",
            ))
        writes.extend(("CREATE TABLE public.contract_refused_table (id int);", "CREATE TEMP TABLE contract_refused_temp (id int);"))
        for sql in writes:
            for read_write in (False, True):
                with self.subTest(sql=sql, read_write=read_write):
                    self._assert_privilege_refusal(sql, read_write=read_write, write=True)

        for sql in (
            "SELECT pg_catalog.lo_create(0);", "SELECT pg_catalog.lo_creat(0);",
            "SELECT pg_catalog.lo_from_bytea(0, ''::bytea);",
        ):
            with self.subTest(sql=sql):
                self._assert_privilege_refusal(sql, read_write=True, write=True)
                owner_call = self._psql(f"BEGIN;\n{sql}\nROLLBACK;\n", role="openwebui")
                self.assertEqual(owner_call.returncode, 0, owner_call.stderr)

        refused = self._psql("SELECT 1;\n", role=stores.OWUI_READER_ROLE, database="gideon")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('permission denied for database "gideon"', refused.stderr)
        self._assert_grants()

    def test_reconvergence_and_login(self) -> None:
        self.assertEqual(self.initial_login, [["f"]])
        self._assert_login_refused(self.initial_connection)
        self.assertEqual(self._login_state(), [["t"]])
        before = self._snapshot()
        self._assert_grants()
        self._converge_reader()
        self._assert_grants()
        self.assertEqual(self._snapshot(), before)

        table, columns = next(iter(owuitables.TABLE_COLUMNS.items()))
        column = columns[0].name
        self._rows(
            f"BEGIN;\nGRANT SELECT ON TABLE public.auth TO {stores.OWUI_READER_ROLE};\n"
            f"REVOKE SELECT ({column}) ON TABLE {table} FROM {stores.OWUI_READER_ROLE};\nCOMMIT;\n"
        )
        try:
            self._rows("SELECT * FROM public.auth LIMIT 0;\n", role=stores.OWUI_READER_ROLE)
            self._assert_privilege_refusal(f"SELECT {column} FROM {table} LIMIT 0;")
        finally:
            self._converge_reader()
        self._assert_grants()
        self._assert_privilege_refusal("SELECT * FROM public.auth LIMIT 0;")
        self._rows(f"SELECT {column} FROM {table} LIMIT 0;\n", role=stores.OWUI_READER_ROLE)
        self.assertEqual(self._snapshot(), before)

        # A schema or database grant made by hand survives a table revoke, so
        # the next run removes it too.
        self._rows(
            f"BEGIN;\nGRANT CREATE ON SCHEMA public TO {stores.OWUI_READER_ROLE};\n"
            f"GRANT CREATE, TEMPORARY ON DATABASE openwebui TO {stores.OWUI_READER_ROLE};\nCOMMIT;\n"
        )
        try:
            self._rows(
                "BEGIN READ WRITE;\nCREATE TEMP TABLE contract_granted_temp (id int);\nROLLBACK;\n",
                role=stores.OWUI_READER_ROLE,
            )
        finally:
            self._converge_reader()
        reach = (
            f"SELECT pg_catalog.has_schema_privilege('{stores.OWUI_READER_ROLE}', 'public', 'CREATE'), "
            f"pg_catalog.has_database_privilege('{stores.OWUI_READER_ROLE}', 'openwebui', 'CREATE, TEMPORARY');\n"
        )
        self.assertEqual(self._rows(reach), [["f", "f"]])
        self._assert_privilege_refusal("CREATE TEMP TABLE contract_refused_temp (id int);", read_write=True, write=True)

        column = columns[-1].name
        moved = "contract_moved_column"
        open_app = "contract_open_reader"
        argv = stack.compose_argv(self.stack.directory, *self._psql_args(stores.OWUI_READER_ROLE, "openwebui"))
        with subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, pass_fds=(self.guard.fd,),
        ) as reader:
            try:
                assert reader.stdin is not None
                reader.stdin.write(f"SET application_name = '{open_app}';\nSELECT 1;\n")
                reader.stdin.flush()
                [[pid]] = self._wait_for_rows(
                    "SELECT pid FROM pg_stat_activity "
                    f"WHERE usename = '{stores.OWUI_READER_ROLE}' AND application_name = '{open_app}';\n",
                    stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS,
                )
                self._rows(f"ALTER TABLE {table} RENAME COLUMN {column} TO {moved};\n")
                try:
                    result = stores.converge_owui_reader(self.host, self.stack.directory)
                    self.assertIsInstance(result, Problem)
                    assert isinstance(result, Problem)
                    self.assertIn(f"{table}.{column}", result.problem)
                    self.assertEqual(result.fix, stack.logs_fix(self.stack.directory, "open-webui"))
                    self.assertEqual(self._login_state(), [["f"]])
                    self._assert_login_refused(self._psql("SELECT 1;\n", role=stores.OWUI_READER_ROLE))
                    # The session open before the refusal is ended, not left
                    # with the reach the refusal found.
                    self.assertEqual(
                        self._rows(f"SELECT count(*) FROM pg_stat_activity WHERE pid = {int(pid)};\n"), [["0"]],
                    )
                    _, detail = reader.communicate(
                        input="SELECT 1;\n", timeout=stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS,
                    )
                    self.assertNotEqual(reader.returncode, 0, detail)
                finally:
                    self._rows(f"ALTER TABLE {table} RENAME COLUMN {moved} TO {column};\n")
                    self._converge_reader()
            finally:
                if reader.poll() is None:
                    reader.kill()
                    reader.communicate(timeout=stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS)
        self.assertEqual(self._login_state(), [["t"]])
        self._assert_grants()
        self.assertEqual(self._snapshot(), before)

    def _create_knowledge(self, admin: owui.Client, name: str, admin_id: str, writer_id: str) -> str:
        response = admin.request("POST", "/api/v1/knowledge/create", {
            "name": name, "description": _KNOWLEDGE_DESCRIPTION,
            "access_grants": [{"principal_type": "user", "principal_id": writer_id, "permission": "write"}],
        })
        self.assertEqual(response.status, 200, "Knowledge creation was refused.")
        assert isinstance(response.body, dict)
        knowledge_id, created_at = response.body.get("id"), response.body.get("created_at")
        assert isinstance(knowledge_id, str) and type(created_at) is int
        self.assertIn((knowledge_id, admin_id, created_at), self._snapshot().knowledge_bases)
        return knowledge_id

    def _upload(self, token: str, knowledge_id: str) -> tuple[str, owuitables.Snapshot]:
        # The contract stack has the frontend's embedded vector client. Send
        # the page's knowledge metadata and finish processing in the request,
        # so the returned file can be checked after the durable link step.
        boundary = "gideon-reconcile-contract-boundary"
        metadata = json.dumps({"knowledge_id": knowledge_id})
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"\r\n\r\n{metadata}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{_FILE_NAME}\"\r\n"
            f"Content-Type: text/plain\r\n\r\n{_FILE_CONTENT}\r\n--{boundary}--\r\n"
        ).encode()
        with closing(http.client.HTTPConnection("127.0.0.1", manifest_contract.PORT, timeout=60)) as connection:
            connection.request("POST", "/api/v1/files/?process_in_background=false", body=body, headers={
                "Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}",
            })
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.status, 200, "File upload was refused.")
        payload = json.loads(raw)
        assert isinstance(payload, dict) and isinstance(payload.get("id"), str)
        return payload["id"], self._snapshot()

    def _change_membership(
        self, client: owui.Client, knowledge_id: str, file_id: str, endpoint: str,
    ) -> owuitables.Snapshot:
        response = client.request("POST", f"/api/v1/knowledge/{quote(knowledge_id, safe='')}/file/{endpoint}", {
            "file_id": file_id,
        })
        self.assertEqual(response.status, 200, f"Membership {endpoint} was refused.")
        return self._snapshot()

    def _assert_file_state(
        self, snapshot: owuitables.Snapshot, file_id: str, owner_id: str, knowledge_ids: tuple[str, ...],
        *, file_present: bool = True,
    ) -> None:
        # Count each membership and its adder separately from the file row.
        self.assertCountEqual(
            [(knowledge_id, adder) for knowledge_id, member_file, adder, _ in snapshot.memberships if member_file == file_id],
            [(knowledge_id, owner_id) for knowledge_id in knowledge_ids],
        )
        self.assertEqual(
            {row for row in snapshot.files if row[0] == file_id}, {(file_id, owner_id)} if file_present else set(),
        )

    def test_membership_life(self) -> None:
        admin_token = owuiturn.signin(
            manifest_contract.client_factory, BREAK_GLASS.email, self.stack.passwords["gideon_admin_password"],
        )
        admin = manifest_contract.client_factory(token=admin_token)
        administrator, = (user for user in admin.users_all() if user.email == BREAK_GLASS.email)
        before = self._snapshot()
        password = token_secrets.token_urlsafe(24)
        owner = admin.add_user(_OWNER_NAME, _OWNER_EMAIL, password, "user")
        self.assertEqual(owner.role, "user")
        self.assertEqual(self._snapshot(), before)
        token = owuiturn.signin(manifest_contract.client_factory, owner.email, password)
        client = manifest_contract.client_factory(token=token)
        first, second = (
            self._create_knowledge(admin, name, administrator.id, owner.id) for name in _KNOWLEDGE_NAMES
        )
        self.assertNotEqual(first, second)

        original, snapshot = self._upload(token, first)
        self._assert_file_state(snapshot, original, owner.id, (first,))
        snapshot = self._change_membership(client, first, original, "remove")
        self._assert_file_state(snapshot, original, owner.id, (), file_present=False)

        replacement, snapshot = self._upload(token, first)
        self.assertNotEqual(replacement, original)
        self._assert_file_state(snapshot, original, owner.id, (), file_present=False)
        self._assert_file_state(snapshot, replacement, owner.id, (first,))
        snapshot = self._change_membership(client, second, replacement, "add")
        self._assert_file_state(snapshot, replacement, owner.id, (first, second))

        snapshot = self._change_membership(client, first, replacement, "remove?delete_file=false")
        self._assert_file_state(snapshot, replacement, owner.id, (second,))
        snapshot = self._change_membership(client, first, replacement, "add")
        self._assert_file_state(snapshot, replacement, owner.id, (first, second))
        snapshot = self._change_membership(client, first, replacement, "remove")
        self._assert_file_state(snapshot, replacement, owner.id, (), file_present=False)

        survivor, snapshot = self._upload(token, second)
        self.assertNotIn(survivor, (original, replacement))
        self._assert_file_state(snapshot, survivor, owner.id, (second,))
        deleted = admin.request("DELETE", f"/api/v1/knowledge/{quote(second, safe='')}/delete")
        self.assertEqual(deleted.status, 200, "Knowledge deletion was refused.")
        snapshot = self._snapshot()
        self.assertNotIn(second, {row[0] for row in snapshot.knowledge_bases})
        self.assertIn(first, {row[0] for row in snapshot.knowledge_bases})
        self.assertNotIn(second, {row[0] for row in snapshot.memberships})
        self._assert_file_state(snapshot, survivor, owner.id, ())

        created = client.request("POST", "/api/v1/chats/new", {"chat": {
            "title": _CHAT_TITLE, "models": [GENERAL_MODEL_ID],
            "history": {"currentId": "fictitious-message", "messages": {
                "fictitious-message": {"id": "fictitious-message", "role": "user", "content": _CHAT_CONTENT},
            }},
            "messages": [{"id": "fictitious-message", "role": "user", "content": _CHAT_CONTENT}],
        }})
        self.assertEqual(created.status, 200, "Chat creation was refused.")
        assert isinstance(created.body, dict)
        chat_id = created.body.get("id")
        assert isinstance(chat_id, str)
        self.assertIn((chat_id, owner.id), self._snapshot().chats)
        self.assertIsNone(owuiturn.delete_chat(client, chat_id), "Contract chat deletion failed.")
        self.assertNotIn(chat_id, {row[0] for row in self._snapshot().chats})

    def _wait_for_rows(self, sql: str, seconds: float) -> list[list[str]]:
        deadline = time.monotonic() + seconds
        while True:
            rows = self._rows(sql)
            if rows:
                return rows
            if time.monotonic() >= deadline:
                self.fail("The expected reader or migration lock was not observed.")
            time.sleep(0.05)

    def _postgres_logs(self) -> str:
        result = self.stack.compose("logs", "--no-color", "postgres")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout + result.stderr

    def test_role_bounds(self) -> None:
        statement_bound = stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS
        idle_bound = stores.OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS
        transaction_bound = stores.OWUI_READER_TRANSACTION_TIMEOUT_SECONDS
        settings = self._rows(
            "SELECT split_part(setting, '=', 1), split_part(setting, '=', 2) "
            "FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole "
            "CROSS JOIN LATERAL unnest(s.setconfig) AS settings(setting) "
            f"WHERE s.setdatabase = 0 AND r.rolname = '{stores.OWUI_READER_ROLE}';\n"
        )
        self.assertCountEqual(settings, [
            ["default_transaction_read_only", "on"],
            ["statement_timeout", f"{statement_bound}s"],
            ["idle_in_transaction_session_timeout", f"{idle_bound}s"],
            ["transaction_timeout", f"{transaction_bound}s"],
        ])

        table, statement = next(iter(owuitables.STATEMENTS.items()))
        column = "contract_idle_probe"
        reader_app = "contract_idle_reader"
        owner_app = "contract_migration_owner"
        lock_timeout = idle_bound + statement_bound
        argv = stack.compose_argv(self.stack.directory, *self._psql_args(stores.OWUI_READER_ROLE, "openwebui"))
        alter_requested = False
        try:
            with subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, pass_fds=(self.guard.fd,),
            ) as reader:
                try:
                    assert reader.stdin is not None
                    reader.stdin.write(f"SET application_name = '{reader_app}';\nBEGIN;\n{statement}\n")
                    reader.stdin.flush()
                    [[pid]] = self._wait_for_rows(
                        "SELECT a.pid FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid "
                        f"WHERE a.usename = '{stores.OWUI_READER_ROLE}' AND a.application_name = '{reader_app}' "
                        "AND a.state = 'idle in transaction' AND l.granted AND l.mode = 'AccessShareLock' "
                        f"AND l.relation = '{table}'::regclass;\n", transaction_bound,
                    )
                    reader_pid = int(pid)

                    with ThreadPoolExecutor(max_workers=1) as executor:
                        alter_requested = True
                        altered = executor.submit(
                            self._psql,
                            f"SET application_name = '{owner_app}';\nSET lock_timeout = '{lock_timeout}s';\n"
                            f"ALTER TABLE {table} ADD COLUMN {column} integer;\n", role="openwebui",
                        )
                        # Observe the owner waiting on this particular reader,
                        # before the server releases the reader's lock.
                        self._wait_for_rows(
                            "SELECT pid FROM pg_stat_activity "
                            f"WHERE usename = 'openwebui' AND application_name = '{owner_app}' "
                            f"AND {reader_pid} = ANY(pg_blocking_pids(pid));\n", idle_bound,
                        )
                        result = altered.result(timeout=lock_timeout + statement_bound)
                        self.assertEqual(result.returncode, 0, result.stderr)

                    # The client was still holding stdin open throughout the
                    # migration. The server, rather than a client COMMIT,
                    # must have removed its backend and released the lock.
                    self._wait_for_rows(
                        f"SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = {reader_pid});\n",
                        statement_bound,
                    )
                    _, detail = reader.communicate(input="SELECT 1;\n", timeout=statement_bound)
                    self.assertNotEqual(reader.returncode, 0, detail)
                    self.assertTrue(any(
                        f"[{reader_pid}]" in line and "terminating connection due to idle-in-transaction timeout" in line
                        for line in self._postgres_logs().splitlines()
                    ), "Postgres did not log the reader's idle transaction timeout.")
                finally:
                    if reader.poll() is None:
                        reader.kill()
                        reader.communicate(timeout=statement_bound)
        finally:
            if alter_requested:
                self._rows(
                    f"SET lock_timeout = '{lock_timeout}s';\nALTER TABLE {table} DROP COLUMN IF EXISTS {column};\n",
                    role="openwebui",
                )

    def test_store_logs_hold_no_invented_text(self) -> None:
        # unittest's alphabetical order puts this log check after the other
        # cases. Assert on the values without printing the log on a failure.
        logs = self._postgres_logs()
        for name, value in (
            ("owner name", _OWNER_NAME), ("owner email", _OWNER_EMAIL),
            ("first knowledge name", _KNOWLEDGE_NAMES[0]), ("second knowledge name", _KNOWLEDGE_NAMES[1]),
            ("knowledge description", _KNOWLEDGE_DESCRIPTION), ("file name", _FILE_NAME),
            ("file content", _FILE_CONTENT), ("chat title", _CHAT_TITLE),
            ("chat content", _CHAT_CONTENT), ("reach chat title", _REACH_CHAT_TITLE),
        ):
            with self.subTest(field=name):
                self.assertFalse(value in logs, "Postgres logged an invented frontend value.")


if __name__ == "__main__":
    unittest.main()
