"""The reconcile reader and the owner change against the frontend's own tables.

Run with ``python3 -m unittest tests/contract/owui_reconcile_tables.py`` on the
self-hosted runner after the images are mirrored. The throwaway stack starts
Postgres, converges the stores from this checkout, starts Open WebUI, and
converges the reader and owner change after frontend readiness. The cases
check the catalog, each role's reach, grant and function repair, and closure
of login and open sessions. The reader follows a file and chat through their
lifetime. The claims reader follows an upload through extraction and checks
the uploader's current write access, account and knowledge base at each read.
The caller's outcomes are checked against the stored owner and a
transfer against live routes, individual and group grants, and file ownership.
The lock timer bounds a blocked call. An idle session of either role must release
a waiting migration. With scripted directory membership, both commands carry
a bound matter from departure through transfer to the end of its mark and
five audit rows. A final check searches Postgres logs for invented text.

For a hand run from the checkout root, use
``sudo -H -u gh-runner env DOCKER_CONTEXT=gideon-runner python3 -B -m unittest tests/contract/owui_reconcile_tables.py``
for the runner's daemon, or ``sudo python3 -B -m unittest tests/contract/owui_reconcile_tables.py``
for the system daemon. The two daemons do not see each other's projects. The
shared contract lock clears both throwaway projects and is held through teardown.
The shared stack reads ``GIDEON_CONTRACT_REGISTRY``, ``GIDEON_CONTRACT_PORT``,
and ``GIDEON_CONTRACT_LOCK_WAIT``.
"""

import argparse
import csv
import hashlib
import http.client
import io
import json
import secrets as token_secrets
import shutil
import subprocess
import sys
import time
import unittest
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import owui_apply_manifest as manifest_contract
import stackguard

from gideon.host import (
    backuplock,
    keptturns,
    matterreassign,
    owui,
    owuiclaims,
    owuiowner,
    owuitables,
    owuiturn,
    secrets,
    site,
    stack,
    stores,
    users,
)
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
_PENDING_NAME = "Fictitious paper-dawn astronomer"
_PENDING_EMAIL = "paper-dawn@example.invalid"
_CREATOR_GROUP = "Fictitious paper observatory creators"
_READ_GROUP = "Fictitious paper observatory readers"
_SHARED_NAME = "Fictitious shared paper observatory"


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
        local = self.run_locally(
            argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough,
        )
        if local is not None:
            return local
        # The stores' Host calls are the same Compose argv the stack owns.
        prefix = stack.compose_argv(self.stack.directory)
        assert list(argv[:len(prefix)]) == prefix
        assert cwd is None and timeout is None and not passthrough
        result = self.stack.compose(*argv[len(prefix):], input=input, env=env)
        if check:
            result.check_returncode()
        return result

    def run_locally(
        self, argv: Command, *, check: bool, input: str | None, cwd: PathLike | None,
        env: Mapping[str, str] | None, timeout: float | None, passthrough: bool,
    ) -> subprocess.CompletedProcess[str] | None:
        """Leave every call to the shared stack."""
        return None


class ReconcileHost(ContractHost):
    """Run the commands on the stack with a scripted directory and root identity."""

    def __init__(self, contract_stack: manifest_contract.ContractStack, members: list[owui.User]) -> None:
        super().__init__(contract_stack)
        self.members = members
        config = site.load_site(contract_stack.site_path).config
        assert config is not None
        self.directory = config.auth.ldap

    def geteuid(self) -> int:
        """Answer the commands' privilege check as root."""
        return 0

    def run_locally(
        self, argv: Command, *, check: bool, input: str | None, cwd: PathLike | None,
        env: Mapping[str, str] | None, timeout: float | None, passthrough: bool,
    ) -> subprocess.CompletedProcess[str] | None:
        """Serve group searches locally and retain the stack guard on timed writes."""
        if "ldapsearch" in argv:
            listing = ""
            if argv[-3] == f"(&(objectClass=user)(memberOf={self.directory.users_group_dn}))":
                for member in self.members:
                    account = member.email.partition("@")[0]
                    listing += (
                        f"dn: CN={account},CN=Users,{self.directory.search_base}\n"
                        f"sAMAccountName: {account}\nuserPrincipalName: {member.email}\n\n"
                    )
            else:
                assert argv[-3] == f"(&(objectClass=user)(memberOf={self.directory.admins_group_dn}))"
            return subprocess.CompletedProcess(argv, 0, listing, "")
        if timeout is not None:
            assert not passthrough
            return subprocess.run(
                argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout,
                capture_output=True, text=True, pass_fds=(self.stack.guard.fd,),
            )
        return None


class ReconcileTablesContract(manifest_contract.FrontendContract):
    guard: stackguard.LockHandle
    stack: manifest_contract.ContractStack
    original_secrets_dir: Path
    host: ContractHost
    invented_text: set[str]
    initial_login: list[list[str]]
    initial_connection: subprocess.CompletedProcess[str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.guard = stackguard.guard()
        cls.invented_text = set()
        cls.signed_in_admin_token = None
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
            cls._converge_owner_change()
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
    def _login_state(cls, role: str = stores.OWUI_READER_ROLE) -> list[list[str]]:
        return cls._rows(f"SELECT rolcanlogin FROM pg_roles WHERE rolname = '{role}';\n", database="postgres")

    @classmethod
    def _converge_reader(cls) -> str:
        result = stores.converge_owui_reader(cls.host, cls.stack.directory)
        assert isinstance(result, str), result
        return result

    def _snapshot(self) -> owuitables.Snapshot:
        knowledge, memberships, files, chats = (
            self._rows(sql, role=stores.OWUI_READER_ROLE) for sql in owuitables.STATEMENTS.values()
        )
        claims = self._rows(owuitables.CLAIMS_STATEMENT, role=stores.OWUI_READER_ROLE)
        snapshot = owuitables.build_snapshot(knowledge, memberships, files, chats, claims)
        self.assertEqual(snapshot.dropped_rows, dict.fromkeys(owuitables.TABLE_COLUMNS, 0))
        self.assertEqual(snapshot.dangling_memberships, 0)
        self.assertEqual(snapshot.dropped_claims, 0)
        self.assertEqual(len(snapshot.claims), len(claims))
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

    def _assert_login_refused(
        self, result: subprocess.CompletedProcess[str], role: str = stores.OWUI_READER_ROLE,
    ) -> None:
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'role "{role}" is not permitted to log in', result.stderr)

    def _assert_privilege_refusal(
        self, sql: str, *, role: str = stores.OWUI_READER_ROLE, read_write: bool = False, write: bool = False,
    ) -> None:
        # On a regression, a successful mutation is still rolled back.
        begin = "BEGIN READ WRITE;" if read_write else "BEGIN;"
        result = self._psql(f"\\set VERBOSITY sqlstate\n{begin}\n{sql}\nROLLBACK;\n", role=role)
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
        # vector store. The claims statement runs even with no files.
        client = self.admin_session()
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
            ("public.file", "filename"), ("public.file", "data"), ("public.file", "meta"), ("public.file", "hash"),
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

    def _create_knowledge(
        self, creator: owui.Client, name: str, owner_id: str, grants: list[dict[str, str]],
    ) -> str:
        response = creator.request("POST", "/api/v1/knowledge/create", {
            "name": name, "description": _KNOWLEDGE_DESCRIPTION,
            "access_grants": grants,
        })
        self.assertEqual(response.status, 200, "Knowledge creation was refused.")
        assert isinstance(response.body, dict)
        knowledge_id, created_at = response.body.get("id"), response.body.get("created_at")
        assert isinstance(knowledge_id, str) and type(created_at) is int
        self.assertIn((knowledge_id, owner_id, created_at), self._snapshot().knowledge_bases)
        return knowledge_id

    @classmethod
    def _converge_owner_change(cls) -> None:
        result = stores.converge_owui_owner_change(cls.host, cls.stack.directory)
        assert isinstance(result, str), result

    def test_owner_catalog(self) -> None:
        """Check the base columns and the absence of frontend triggers."""
        self._assert_base_columns(owuiowner.BASE_TABLE_COLUMNS)
        for table in owuiowner.NO_USER_TRIGGERS:
            self.assertEqual(self._rows(
                f"SELECT tgname FROM pg_trigger WHERE tgrelid = '{table}'::regclass AND NOT tgisinternal;\n"
            ), [])

    def _assert_base_columns(self, columns: tuple[tuple[str, str, str], ...]) -> None:
        tables = {table for table, _, _ in columns}
        names = ", ".join(f"'{table}'" for table in sorted(tables))
        observed = self._rows(
            "SELECT c.table_schema || '.' || c.table_name, c.column_name, c.data_type "
            "FROM information_schema.columns c JOIN information_schema.tables t "
            "USING (table_catalog, table_schema, table_name) WHERE t.table_type = 'BASE TABLE' "
            f"AND c.table_schema || '.' || c.table_name IN ({names});\n"
        )
        for column in columns:
            self.assertIn(list(column), observed)

    def _assert_owner_state(self) -> None:
        caller, definer = owuiowner.CALLER, owuiowner.DEFINER
        self._assert_no_owner_membership()
        self.assertEqual(self._login_state(caller), [["t"]])
        self.assertEqual(self._login_state(definer), [["f"]])
        self._assert_login_refused(self._psql("SELECT 1;\n", role=definer), definer)
        for role, reach in ((caller, owuiowner.CALLER_REACH), (definer, owuiowner.DEFINER_REACH)):
            with self.subTest(role=role):
                self._assert_role_reach(role, reach)
        self._assert_function(owuiowner.SIGNATURE, owuiowner.FUNCTION_PROPERTIES, owuiowner.DEFINITION)

    def _assert_role_reach(self, role: str, reach: owuiowner.RoleReach) -> None:
        self.assertCountEqual(self._rows(
            f"SELECT datname FROM pg_database WHERE has_database_privilege('{role}', oid, 'CONNECT');\n"
        ), [[database] for database in reach.connect])
        self.assertCountEqual(self._rows(
            f"SELECT table_name FROM information_schema.table_privileges WHERE grantee = '{role}';\n"
        ), [[table] for table in reach.tables])
        self.assertCountEqual(self._rows(
            "SELECT format('%I.%I', table_schema, table_name), column_name, privilege_type, is_grantable "
            f"FROM information_schema.column_privileges WHERE grantee = '{role}';\n"
        ), [
            [grant.table, column, grant.privilege, "NO"]
            for grant in reach.columns for column in grant.columns
        ])
        self._assert_callable_functions(role, reach.schema_usage, reach.functions)

    def _assert_callable_functions(self, role: str, schemas: frozenset[str], functions: frozenset[str]) -> None:
        self.assertCountEqual(self._rows(
            "SELECT nspname FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema' "
            f"AND has_schema_privilege('{role}', oid, 'USAGE');\n"
        ), [[schema] for schema in schemas])
        self.assertCountEqual(self._rows(
            "SELECT format('%I.%I(%s)', n.nspname, p.proname, oidvectortypes(p.proargtypes)) "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
            f"AND has_schema_privilege('{role}', n.oid, 'USAGE') "
            f"AND has_function_privilege('{role}', p.oid, 'EXECUTE');\n"
        ), [[signature] for signature in functions])

    def _assert_function(self, signature: str, properties: owuiowner.FunctionProperties, definition: str) -> None:
        function = f"'{signature}'::regprocedure"
        self.assertEqual(self._rows(
            "SELECT pg_get_userbyid(p.proowner), l.lanname, p.prosecdef::text, array_to_json(p.proconfig), p.prosrc "
            f"FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang WHERE p.oid = {function};\n"
        ), [[
            properties.owner, properties.language, str(properties.security_definer).lower(),
            json.dumps(properties.settings, separators=(",", ":")), definition.split("$function$")[1],
        ]])
        acl = self._rows(
            "SELECT a.grantee, pg_get_userbyid(a.grantee), a.is_grantable FROM pg_proc p "
            "CROSS JOIN LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            f"WHERE p.oid = {function};\n"
        )
        self.assertNotIn("0", [oid for oid, _, _ in acl])
        self.assertCountEqual([role for _, role, _ in acl], properties.execute)
        self.assertCountEqual([role for _, role, option in acl if option == "t"], properties.grantable)

    def test_claims_reach_and_function_catalog(self) -> None:
        """The reader can ask for pairs. Only the no-login definer can read their source columns."""
        self._assert_base_columns(owuiclaims.BASE_TABLE_COLUMNS)
        definer = owuiclaims.DEFINER
        self.assertEqual(self._login_state(definer), [["f"]])
        self._assert_login_refused(self._psql("SELECT 1;\n", role=definer), definer)
        self.assertEqual(self._rows(
            f"SELECT 1 FROM pg_auth_members WHERE '{definer}'::regrole IN (member, roleid);\n"
        ), [])
        self._assert_role_reach(definer, owuiclaims.DEFINER_REACH)
        self._assert_grants()
        self._assert_callable_functions(
            stores.OWUI_READER_ROLE, frozenset({"public", owuitables.CLAIMS_SCHEMA}), frozenset({owuitables.CLAIMS_SIGNATURE}),
        )
        self._assert_function(owuitables.CLAIMS_SIGNATURE, owuiclaims.FUNCTION_PROPERTIES, owuiclaims.DEFINITION)
        result = owuiclaims.DEFINITION.split("RETURNS ", 1)[1].splitlines()[0].replace("TABLE (", "TABLE(")
        self.assertEqual(self._rows(
            "SELECT pg_get_userbyid(n.nspowner) = current_user, p.provolatile, pg_get_function_result(p.oid) "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            f"WHERE p.oid = '{owuitables.CLAIMS_SIGNATURE}'::regprocedure;\n"
        ), [["t", owuiclaims.VOLATILITY[0].lower(), result]])
        self._assert_privilege_refusal(f"SELECT * FROM {owuitables.CLAIMS_SIGNATURE};", role=owuiowner.CALLER)
        self._snapshot()

    def _change_owner(self, knowledge_id: str, previous: str, new: str) -> str:
        sql = keptturns.bind_script(owuiowner.CALL, [knowledge_id, previous, new])
        result = self._psql(sql, role=owuiowner.CALLER)
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = owuiowner.parse_reply(result.stdout)
        assert isinstance(outcome, str), outcome
        return outcome

    def test_owner_caller_reach(self) -> None:
        """Exercise the one call and the database's denials under the caller's login."""
        self._assert_owner_state()
        self.assertEqual(self._change_owner("absent_archive", "former_fixture", "next_fixture"), "not_found")
        tables = self._rows(
            "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables "
            "WHERE schemaname !~ '^pg_' AND schemaname <> 'information_schema';\n"
        )
        self.assertTrue(tables)
        for (table,) in tables:
            with self.subTest(table=table):
                self._assert_privilege_refusal(f"SELECT * FROM {table} LIMIT 0;", role=owuiowner.CALLER)
        other = f"{owuiowner.SCHEMA}.contract_other"
        self._rows(
            f"BEGIN;\nCREATE FUNCTION {other}() RETURNS integer LANGUAGE sql AS 'SELECT 1';\n"
            f"REVOKE EXECUTE ON FUNCTION {other}() FROM PUBLIC;\nCOMMIT;\n"
        )
        try:
            self._assert_privilege_refusal(f"SELECT {other}();", role=owuiowner.CALLER)
        finally:
            self._rows(f"DROP FUNCTION {other}();\n")
        self._assert_privilege_refusal("CREATE TEMP TABLE contract_owner_probe (id int);", role=owuiowner.CALLER)
        refused = self._psql("SELECT 1;\n", role=owuiowner.CALLER, database="gideon")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('permission denied for database "gideon"', refused.stderr)

    @contextmanager
    def _open_session(self, role: str, statement: str) -> Iterator[int]:
        """Keep psql's input open until the tested operation has finished."""
        argv = stack.compose_argv(self.stack.directory, *self._psql_args(role, "openwebui"))
        bound = stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS
        with subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, pass_fds=(self.guard.fd,),
        ) as session:
            try:
                assert session.stdin is not None
                session.stdin.write(f"{statement}\nSET application_name = 'contract_owner_session';\n")
                session.stdin.flush()
                [[pid]] = self._wait_for_rows(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = 'contract_owner_session' "
                    f"AND usename = '{role}' AND state IN ('idle', 'idle in transaction');\n", bound,
                )
                yield int(pid)
            finally:
                _, detail = session.communicate(input="ROLLBACK;\n", timeout=bound)
                if role == owuiowner.CALLER:
                    self.assertNotEqual(session.returncode, 0, detail)
                else:
                    self.assertEqual(session.returncode, 0, detail)

    def _assert_caller_closed(self, pid: int) -> None:
        self.assertEqual(self._login_state(owuiowner.CALLER), [["f"]])
        self._assert_login_refused(self._psql("SELECT 1;\n", role=owuiowner.CALLER), owuiowner.CALLER)
        self.assertEqual(self._rows(
            f"SELECT pid FROM pg_stat_activity WHERE pid = {pid} OR usename = '{owuiowner.CALLER}';\n"
        ), [])

    def _assert_no_owner_membership(self) -> None:
        for role in (owuiowner.CALLER, owuiowner.DEFINER):
            self.assertEqual(self._rows(f"SELECT pg_has_role('openwebui', '{role}', 'MEMBER');\n"), [["f"]])

    def test_owner_reconvergence_and_login(self) -> None:
        """Repair manual edits and close both new and established connections on refusal."""
        self._assert_owner_state()
        body = owuiowner.DEFINITION.split("$function$")[1]
        tampered = owuiowner.DEFINITION.replace(body, "BEGIN RETURN 'fixture_drift'; END;").split("ALTER FUNCTION")[0]
        for sql, evidence in (
            (f"GRANT SELECT ON TABLE public.auth TO {owuiowner.CALLER};",
             f"SELECT has_table_privilege('{owuiowner.CALLER}', 'public.auth', 'SELECT');"),
            (f"GRANT {owuiowner.CALLER} TO openwebui;",
             f"SELECT pg_has_role('openwebui', '{owuiowner.CALLER}', 'MEMBER');"),
            (f"GRANT EXECUTE ON FUNCTION {owuiowner.SIGNATURE} TO {stores.OWUI_READER_ROLE};",
             f"SELECT has_function_privilege('{stores.OWUI_READER_ROLE}', '{owuiowner.SIGNATURE}', 'EXECUTE');"),
            (f"GRANT EXECUTE ON FUNCTION {owuiowner.SIGNATURE} TO PUBLIC;",
             f"SELECT has_function_privilege('{stores.OWUI_READER_ROLE}', '{owuiowner.SIGNATURE}', 'EXECUTE');"),
            (tampered, f"SELECT prosrc LIKE '%fixture_drift%' FROM pg_proc WHERE oid = '{owuiowner.SIGNATURE}'::regprocedure;"),
        ):
            with self.subTest(edit=sql.splitlines()[0]):
                self._rows(sql + "\n")
                try:
                    self.assertEqual(self._rows(evidence + "\n"), [["t"]])
                finally:
                    self._converge_owner_change()
                self._assert_owner_state()

        table, column, _ = owuiowner.BASE_TABLE_COLUMNS[0]
        moved = "contract_owner_moved_column"
        with self._open_session(owuiowner.CALLER, "SELECT 1;") as pid:
            self._rows(f"ALTER TABLE {table} RENAME COLUMN {column} TO {moved};\n")
            try:
                self._rows(f"GRANT {owuiowner.CALLER}, {owuiowner.DEFINER} TO openwebui;\n")
                result = stores.converge_owui_owner_change(self.host, self.stack.directory)
                assert isinstance(result, Problem), result
                self.assertIn(f"{table}.{column}", result.problem)
                self.assertEqual(result.fix, stack.logs_fix(self.stack.directory, "open-webui"))
                self._assert_caller_closed(pid)
                self._assert_no_owner_membership()
                self.assertEqual(self._rows(
                    f"SELECT has_function_privilege('{owuiowner.CALLER}', '{owuiowner.SIGNATURE}', 'EXECUTE');\n"
                ), [["f"]])
            finally:
                self._rows(f"ALTER TABLE {table} RENAME COLUMN {moved} TO {column};\n")
                self._converge_owner_change()

        for action in ("stores", "close"):
            with self.subTest(action=action), self._open_session(owuiowner.CALLER, "SELECT 1;") as pid:
                try:
                    if action == "stores":
                        result_stores = stores.converge(self.host, self.stack.directory, root=manifest_contract.ROOT)
                        self.assertTrue(result_stores.ok, result_stores.problem)
                        self._assert_caller_closed(pid)
                    else:
                        for _ in range(2):
                            closed = stores.close_owui_owner_change(self.host, self.stack.directory)
                            self.assertIsInstance(closed, str, closed)
                            self._assert_caller_closed(pid)
                finally:
                    self._converge_owner_change()
                self._assert_owner_state()

    def _owner_account(self, label: str) -> tuple[owui.User, str]:
        """Give each invented account its own credentials and an ordinary session."""
        password = token_secrets.token_urlsafe(24)
        account = self.admin_session().add_user(
            f"Fictitious {label} astronomer", f"{label}@example.invalid", password, "user",
        )
        self.invented_text.update((account.name, account.email))
        self.assertEqual(account.role, "user")
        return account, owuiturn.signin(manifest_contract.client_factory, account.email, password)

    def _owner_fixture(self, label: str) -> tuple[str, str, str]:
        admin = self.admin_session()
        administrator, = (user for user in admin.users_all() if user.email == BREAK_GLASS.email)
        account, _ = self._owner_account(label)
        name = f"Fictitious {label} collection"
        self.invented_text.add(name)
        knowledge_id = self._create_knowledge(admin, name, administrator.id, [])
        return knowledge_id, administrator.id, account.id

    def _stored_owner(self, knowledge_id: str) -> str | None:
        # Read through the reconcile role on a separate connection after the call.
        owners = [owner for key, owner, _ in self._snapshot().knowledge_bases if key == knowledge_id]
        self.assertLessEqual(len(owners), 1)
        return owners[0] if owners else None

    def test_owner_outcomes_without_a_write(self) -> None:
        """Read the stored owner after every refusal returned by the function."""
        knowledge_id, previous, candidate = self._owner_fixture("paper-comet")
        pending = self.admin_session().add_user(
            _PENDING_NAME, _PENDING_EMAIL, token_secrets.token_urlsafe(24), "pending",
        )
        self.assertEqual(pending.role, "pending")
        cases = {
            "not_found": ("absent_archive", previous, candidate),
            "owner_moved": (knowledge_id, "stale_astronomer", candidate),
            "same_owner": (knowledge_id, previous, previous),
            "new_owner_missing": (knowledge_id, previous, "absent_astronomer"),
            "new_owner_inactive": (knowledge_id, previous, pending.id),
        }
        self.assertEqual(set(cases), owuiowner.OUTCOMES - {"changed"})
        for outcome, ids in cases.items():
            with self.subTest(outcome=outcome):
                self.assertEqual(self._change_owner(*ids), outcome)
                self.assertEqual(self._stored_owner(knowledge_id), previous)
                if outcome == "not_found":
                    self.assertIsNone(self._stored_owner(ids[0]))

    def _assert_access(self, client: owui.Client, knowledge_id: str, owner_id: str, *, writable: bool) -> None:
        detail = client.request("GET", f"/api/v1/knowledge/{quote(knowledge_id, safe='')}")
        self.assertEqual(detail.status, 200)
        assert isinstance(detail.body, dict)
        self.assertEqual(detail.body["user_id"], owner_id)
        self.assertIs(detail.body["write_access"], writable)
        self.assertEqual([row.user_id for row in client.knowledge_all() if row.id == knowledge_id], [owner_id])

    def test_owner_change_through_frontend_routes(self) -> None:
        """Observe the transfer and unchanged sharing in the same frontend sessions."""
        admin = self.admin_session()
        previous, token = self._owner_account("paper-sun")
        successor, next_token = self._owner_account("paper-planet")
        individual, individual_token = self._owner_account("paper-cloud")
        member, member_token = self._owner_account("paper-sky")
        former = manifest_contract.client_factory(token=token)
        new = manifest_contract.client_factory(token=next_token)
        readers = (
            manifest_contract.client_factory(token=individual_token), manifest_contract.client_factory(token=member_token),
        )
        creators = admin.create_group(_CREATOR_GROUP, {"workspace": {"knowledge": True}, "sharing": {"knowledge": True}})
        admin.add_group_users(creators.id, [previous.id])
        group = admin.create_group(_READ_GROUP, {})
        admin.add_group_users(group.id, [member.id])
        self.assertCountEqual(admin.group_members(group.id), [member.id])
        grants = [
            {"principal_type": "user", "principal_id": individual.id, "permission": "read"},
            {"principal_type": "group", "principal_id": group.id, "permission": "read"},
        ]
        knowledge_id = self._create_knowledge(former, _SHARED_NAME, previous.id, grants)
        file_id, before = self._upload(token, knowledge_id)
        self._assert_file_state(before, file_id, previous.id, (knowledge_id,))
        grant_query = keptturns.bind_script(
            "SELECT id, principal_type, principal_id, permission, created_at FROM public.access_grant "
            "WHERE resource_type = 'knowledge' AND resource_id = $1::jsonb->>0 ORDER BY id", [knowledge_id],
        )
        original = self._rows(grant_query)
        self.assertCountEqual([row[1:4] for row in original], [
            [grant["principal_type"], grant["principal_id"], grant["permission"]] for grant in grants
        ])
        self._assert_access(former, knowledge_id, previous.id, writable=True)
        path = f"/api/v1/knowledge/{quote(knowledge_id, safe='')}"
        self.assertEqual(new.request("GET", path).status, 401)
        self.assertNotIn(knowledge_id, {row.id for row in new.knowledge_all()})
        for client in readers:
            self._assert_access(client, knowledge_id, previous.id, writable=False)

        # Keep the same tokens, groups and frontend process across the call.
        self.assertEqual(self._change_owner(knowledge_id, previous.id, successor.id), "changed")
        self._assert_access(new, knowledge_id, successor.id, writable=True)
        self.assertEqual(former.request("GET", path).status, 401)
        self.assertNotIn(knowledge_id, {row.id for row in former.knowledge_all()})
        for client in readers:
            self._assert_access(client, knowledge_id, successor.id, writable=False)
        self.assertEqual(self._rows(grant_query), original)
        self._assert_file_state(self._snapshot(), file_id, previous.id, (knowledge_id,))

    def test_owner_bounds(self) -> None:
        """Observe the caller waiting on a row and a migration waiting on the caller."""
        statement = stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS
        idle = stores.OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS
        transaction = stores.OWUI_READER_TRANSACTION_TIMEOUT_SECONDS
        settings = self._rows(
            "SELECT split_part(setting, '=', 1), split_part(setting, '=', 2) "
            "FROM pg_db_role_setting s JOIN pg_roles r ON r.oid = s.setrole "
            "CROSS JOIN LATERAL unnest(s.setconfig) AS settings(setting) "
            f"WHERE s.setdatabase = 0 AND r.rolname = '{owuiowner.CALLER}';\n"
        )
        self.assertCountEqual(settings, [
            ["statement_timeout", f"{statement}s"], ["lock_timeout", f"{statement}s"],
            ["idle_in_transaction_session_timeout", f"{idle}s"], ["transaction_timeout", f"{transaction}s"],
        ])
        knowledge_id, previous, new = self._owner_fixture("paper-orbit")
        call = keptturns.bind_script(owuiowner.CALL, [knowledge_id, previous, new])
        table, column, _ = owuiowner.BASE_TABLE_COLUMNS[0]
        hold = keptturns.bind_script(f"SELECT {column} FROM {table} WHERE {column} = $1::jsonb->>0 FOR UPDATE", [knowledge_id])
        # Separate the equal statement and lock deadlines so only the lock
        # timer can report its SQLSTATE while the row stays locked.
        with self._open_session("postgres", "BEGIN;\n" + hold) as pid, ThreadPoolExecutor(max_workers=1) as executor:
            change = executor.submit(
                self._psql, f"\\set VERBOSITY sqlstate\nSET statement_timeout = '{transaction}s';\n{call}",
                role=owuiowner.CALLER,
            )
            self._wait_for_rows(
                f"SELECT pid FROM pg_stat_activity WHERE usename = '{owuiowner.CALLER}' "
                f"AND {pid} = ANY(pg_blocking_pids(pid));\n", statement,
            )
            refused = change.result(timeout=statement + idle)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("55P03", refused.stderr)
        self.assertEqual(self._stored_owner(knowledge_id), previous)
        self._assert_migration_bound(owuiowner.CALLER, table, call, "RowExclusiveLock")
        self.assertEqual(self._stored_owner(knowledge_id), previous)

    def _post_upload(self, token: str, knowledge_id: str, *, background: bool) -> owui.Response:
        # Send the same form and matter metadata for background and synchronous extraction.
        boundary = "gideon-reconcile-contract-boundary"
        metadata = json.dumps({"knowledge_id": knowledge_id})
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"metadata\"\r\n\r\n{metadata}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{_FILE_NAME}\"\r\n"
            f"Content-Type: text/plain\r\n\r\n{_FILE_CONTENT}\r\n--{boundary}--\r\n"
        ).encode()
        with closing(http.client.HTTPConnection("127.0.0.1", manifest_contract.PORT, timeout=60)) as connection:
            path = f"/api/v1/files/?process_in_background={str(background).lower()}"
            connection.request("POST", path, body=body, headers={
                "Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}",
            })
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.status, 200, "File upload was refused.")
        payload = json.loads(raw)
        assert isinstance(payload, dict) and isinstance(payload.get("id"), str)
        return owui.Response(response.status, payload)

    def _upload(self, token: str, knowledge_id: str) -> tuple[str, owuitables.Snapshot]:
        uploaded = self._post_upload(token, knowledge_id, background=False)
        assert isinstance(uploaded.body, dict)
        return uploaded.body["id"], self._snapshot()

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

    def _claim_base(self, name: str, grants: list[dict[str, str]]) -> tuple[str, str]:
        admin = self.admin_session()
        administrator, = (user for user in admin.users_all() if user.email == BREAK_GLASS.email)
        self.invented_text.add(name)
        return self._create_knowledge(admin, name, administrator.id, grants), administrator.id

    def _assert_claim(
        self, snapshot: owuitables.Snapshot, knowledge_id: str, file_id: str, *, present: bool, status: str,
    ) -> None:
        # Check the preconditions as postgres. The reader sees only the two ids.
        statement = keptturns.bind_script(
            "SELECT meta -> 'data' ->> 'knowledge_id', data ->> 'status', hash IS NOT NULL "
            "FROM public.file WHERE id = $1::jsonb->>0",
            [file_id],
        )
        self.assertEqual(self._rows(statement), [[knowledge_id, status, "t" if status == "completed" else "f"]])
        self.assertEqual(
            {pair for pair in snapshot.claims if pair[1] == file_id},
            {(knowledge_id, file_id)} if present else set(),
        )

    def _failed_upload(self, token: str, knowledge_id: str) -> str:
        self._clear_process_stub()
        self.addCleanup(self._clear_process_stub)
        refusal = "Fictitious paper-moon extraction refusal."
        self.invented_text.add(refusal)
        (self.stack.turn_scripts / "process.json").write_text(
            json.dumps({"status": 422, "body": refusal}), encoding="utf-8",
        )
        uploaded = self._post_upload(token, knowledge_id, background=True)
        data = self._processed_file(manifest_contract.client_factory(token=token), uploaded)
        self.assertEqual(data["status"], "failed")
        self.assertIn(refusal, str(data["error"]))
        assert isinstance(uploaded.body, dict)
        return uploaded.body["id"]

    def test_claim_from_pending_through_link_and_detach(self) -> None:
        writer, token = self._owner_account("paper-eclipse")
        client = manifest_contract.client_factory(token=token)
        knowledge_id, _ = self._claim_base("Fictitious paper eclipse archive", [
            {"principal_type": "user", "principal_id": writer.id, "permission": "write"},
        ])

        # Hold the real background request at the extraction hook until the
        # reader has observed the pending row. No sleep races the link commit.
        paused = self.stack.compose("pause", "stub")
        self.assertEqual(paused.returncode, 0, paused.stderr)
        try:
            uploaded = self._post_upload(token, knowledge_id, background=True)
            assert isinstance(uploaded.body, dict)
            file_id = uploaded.body["id"]
            pending = self._snapshot()
            self._assert_file_state(pending, file_id, writer.id, ())
            self._assert_claim(pending, knowledge_id, file_id, present=True, status="pending")
        finally:
            resumed = self.stack.compose("unpause", "stub")
            self.assertEqual(resumed.returncode, 0, resumed.stderr)

        # The status route can say completed before the frontend commits knowledge_file.
        self._wait_for_rows(keptturns.bind_script(
            "SELECT 1 FROM public.knowledge_file WHERE knowledge_id = $1::jsonb->>0 AND file_id = $1::jsonb->>1",
            [knowledge_id, file_id],
        ), manifest_contract.UPLOAD_STATUS_TIMEOUT_SECONDS)
        self.assertEqual(self._processed_file(client, uploaded)["status"], "completed")
        linked = self._snapshot()
        self._assert_file_state(linked, file_id, writer.id, (knowledge_id,))
        self._assert_claim(linked, knowledge_id, file_id, present=False, status="completed")
        detached = self._change_membership(client, knowledge_id, file_id, "remove?delete_file=false")
        self._assert_file_state(detached, file_id, writer.id, ())
        self._assert_claim(detached, knowledge_id, file_id, present=False, status="completed")

    def test_claim_rechecks_group_write_and_knowledge_existence_after_failure(self) -> None:
        admin = self.admin_session()
        uploader, token = self._owner_account("paper-aurora")
        group_name = "Fictitious paper aurora writers"
        self.invented_text.add(group_name)
        group = admin.create_group(group_name, {})
        knowledge_id, owner_id = self._claim_base("Fictitious paper aurora observations", [
            {"principal_type": "user", "principal_id": uploader.id, "permission": "read"},
            {"principal_type": "group", "principal_id": group.id, "permission": "write"},
        ])
        client = manifest_contract.client_factory(token=token)
        self._assert_access(client, knowledge_id, owner_id, writable=False)
        file_id = self._failed_upload(token, knowledge_id)

        def check(*, present: bool) -> None:
            snapshot = self._snapshot()
            self._assert_file_state(snapshot, file_id, uploader.id, ())
            self._assert_claim(snapshot, knowledge_id, file_id, present=present, status="failed")

        check(present=False)
        admin.add_group_users(group.id, [uploader.id])
        self._assert_access(client, knowledge_id, owner_id, writable=True)
        check(present=True)
        admin.remove_group_users(group.id, [uploader.id])
        check(present=False)
        admin.add_group_users(group.id, [uploader.id])
        check(present=True)
        deleted = admin.request("DELETE", f"/api/v1/knowledge/{quote(knowledge_id, safe='')}/delete")
        self.assertEqual(deleted.status, 200)
        self.assertIsNone(self._stored_owner(knowledge_id))
        check(present=False)

    def test_claim_requires_an_active_uploader_even_with_a_standing_write_grant(self) -> None:
        admin = self.admin_session()
        uploader, token = self._owner_account("paper-orion")
        knowledge_id, _ = self._claim_base("Fictitious paper Orion records", [
            {"principal_type": "user", "principal_id": uploader.id, "permission": "write"},
        ])
        file_id = self._failed_upload(token, knowledge_id)
        grant = keptturns.bind_script(
            "SELECT id FROM public.access_grant WHERE resource_type = 'knowledge' AND resource_id = $1::jsonb->>0 "
            "AND principal_type = 'user' AND principal_id = $1::jsonb->>1 AND permission = 'write'",
            [knowledge_id, uploader.id],
        )
        [[grant_id]] = self._rows(grant)
        self._assert_claim(self._snapshot(), knowledge_id, file_id, present=True, status="failed")
        for role in ("pending", "user"):
            with self.subTest(role=role):
                self.assertEqual(admin.update_role(uploader.id, role).role, role)
                self.assertEqual(self._rows(grant), [[grant_id]])
                snapshot = self._snapshot()
                self._assert_file_state(snapshot, file_id, uploader.id, ())
                self._assert_claim(snapshot, knowledge_id, file_id, present=role == "user", status="failed")

    def test_membership_life(self) -> None:
        admin = self.admin_session()
        administrator, = (user for user in admin.users_all() if user.email == BREAK_GLASS.email)
        before = self._snapshot()
        password = token_secrets.token_urlsafe(24)
        owner = admin.add_user(_OWNER_NAME, _OWNER_EMAIL, password, "user")
        self.assertEqual(owner.role, "user")
        self.assertEqual(self._snapshot(), before)
        token = owuiturn.signin(manifest_contract.client_factory, owner.email, password)
        client = manifest_contract.client_factory(token=token)
        grants = [{"principal_type": "user", "principal_id": owner.id, "permission": "write"}]
        first, second = (
            self._create_knowledge(admin, name, administrator.id, grants) for name in _KNOWLEDGE_NAMES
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
        self._assert_migration_bound(stores.OWUI_READER_ROLE, table, statement, "AccessShareLock")

    def _assert_migration_bound(self, role: str, table: str, statement: str, lock: str) -> None:
        statement_bound = stores.OWUI_READER_STATEMENT_TIMEOUT_SECONDS
        idle_bound = stores.OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS
        transaction_bound = stores.OWUI_READER_TRANSACTION_TIMEOUT_SECONDS
        column = "contract_idle_probe"
        holder_app = "contract_idle_holder"
        owner_app = "contract_migration_owner"
        lock_timeout = idle_bound + statement_bound
        argv = stack.compose_argv(self.stack.directory, *self._psql_args(role, "openwebui"))
        alter_requested = False
        try:
            with subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, pass_fds=(self.guard.fd,),
            ) as holder:
                try:
                    assert holder.stdin is not None
                    holder.stdin.write(f"SET application_name = '{holder_app}';\nBEGIN;\n{statement}\n")
                    holder.stdin.flush()
                    [[pid]] = self._wait_for_rows(
                        "SELECT a.pid FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid "
                        f"WHERE a.usename = '{role}' AND a.application_name = '{holder_app}' "
                        f"AND a.state = 'idle in transaction' AND l.granted AND l.mode = '{lock}' "
                        f"AND l.relation = '{table}'::regclass;\n", transaction_bound,
                    )
                    holder_pid = int(pid)

                    with ThreadPoolExecutor(max_workers=1) as executor:
                        alter_requested = True
                        altered = executor.submit(
                            self._psql,
                            f"SET application_name = '{owner_app}';\nSET lock_timeout = '{lock_timeout}s';\n"
                            f"ALTER TABLE {table} ADD COLUMN {column} integer;\n", role="openwebui",
                        )
                        # Observe the owner waiting on this particular holder,
                        # before the server releases the holder's lock.
                        self._wait_for_rows(
                            "SELECT pid FROM pg_stat_activity "
                            f"WHERE usename = 'openwebui' AND application_name = '{owner_app}' "
                            f"AND {holder_pid} = ANY(pg_blocking_pids(pid));\n", idle_bound,
                        )
                        result = altered.result(timeout=lock_timeout + statement_bound)
                        self.assertEqual(result.returncode, 0, result.stderr)

                    # The client was still holding stdin open throughout the
                    # migration. The server, rather than a client COMMIT,
                    # must have removed its backend and released the lock.
                    self._wait_for_rows(
                        f"SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = {holder_pid});\n",
                        statement_bound,
                    )
                    _, detail = holder.communicate(input="SELECT 1;\n", timeout=statement_bound)
                    self.assertNotEqual(holder.returncode, 0, detail)
                    self.assertTrue(any(
                        f"[{holder_pid}]" in line and "terminating connection due to idle-in-transaction timeout" in line
                        for line in self._postgres_logs().splitlines()
                    ), "Postgres did not log the holder's idle transaction timeout.")
                finally:
                    if holder.poll() is None:
                        holder.kill()
                        holder.communicate(timeout=statement_bound)
        finally:
            if alter_requested:
                self._rows(
                    f"SET lock_timeout = '{lock_timeout}s';\nALTER TABLE {table} DROP COLUMN IF EXISTS {column};\n",
                    role="openwebui",
                )

    def test_scripted_departure_and_reassignment(self) -> None:
        """Follow a bound matter through both commands and the next owner reading."""
        previous, token = self._owner_account("paper-meteor")
        successor, _ = self._owner_account("paper-nebula")
        admin = self.admin_session()
        group = "Fictitious paper meteor creators"
        name = "Fictitious paper meteor collection"
        adder = "fictional-adder"
        self.invented_text.update((group, name, adder))
        creators = admin.create_group(group, {"workspace": {"knowledge": True}})
        admin.add_group_users(creators.id, [previous.id])
        matter_id = self._create_knowledge(manifest_contract.client_factory(token=token), name, previous.id, [])

        database = keptturns.KEEPER_DATABASE
        digest = hashlib.sha256(name.encode()).hexdigest()
        [[doc_id]] = self._rows(
            f"SELECT doc_id FROM upload_open('{digest}', 600);\n", database=database, role="gideon_upload",
        )
        self.assertEqual(self._rows(
            f"SELECT public.binding_open('{matter_id}', '{doc_id}', '{adder}');\n",
            database=database, role="gideon_worker",
        ), [["pending"]])

        host = ReconcileHost(self.stack, [previous, successor])
        host.members.remove(previous)
        key = self.stack.secrets / "gideon_admin_api_key"
        key.write_text(admin.mint_api_key() + "\n")
        key.chmod(0o440)
        directory = self.stack.directory
        table = directory / "locks"
        table.touch()
        lock = replace(backuplock.RECONCILE_LOCK, path=str(directory / "users-reconcile.lock"))
        marked = f"SELECT owner_user_id FROM public.unowned_matters WHERE kb_id = '{matter_id}';\n"

        def reconcile() -> None:
            self.assertEqual(users.run_reconcile(
                argparse.Namespace(now=True), host=host, rendered_dir=directory,
                site_path=self.stack.site_path, client_factory=manifest_contract.client_factory,
            ), 0)

        with (
            patch.object(backuplock, "LOCK_DIR", str(directory)),
            patch.object(backuplock, "LOCK_TABLE", str(table)),
            patch.object(backuplock, "RECONCILE_LOCK", lock),
        ):
            reconcile()
            self.assertEqual(self._rows(marked, database=database), [[previous.id]])
            self.assertEqual(matterreassign.run_matters_reassign(
                argparse.Namespace(matter_id=matter_id, address=successor.email), host=host, rendered_dir=directory,
                site_path=self.stack.site_path, client_factory=manifest_contract.client_factory,
            ), 0)
            self.assertEqual(self._stored_owner(matter_id), successor.id)
            self.assertEqual(self._rows(marked, database=database), [[previous.id]])
            reconcile()
            self.assertEqual(self._rows(marked, database=database), [])

        rows = self._rows(
            f"SELECT kind, user_id, kb_ids = ARRAY['{matter_id}'], actor_user_id, chat_id, detail "
            f"FROM public.audit_log WHERE '{matter_id}' = ANY(kb_ids) ORDER BY id;\n", database=database,
        )
        self.assertEqual([row[:5] for row in rows], [
            [kind, owner, "t", "", ""] for kind, owner in (
                ("matter_unowned", previous.id),
                ("matter_reassign", successor.id),
                ("matter_reassigned", successor.id),
                ("matter_owner_changed", successor.id),
                ("matter_unowned_ended", successor.id),
            )
        ])
        mark, intent, applied, changed, ended = (json.loads(row[5]) for row in rows)
        self.assertEqual(set(mark), {"unowned_since", "expires_at"})
        change = {"previous_owner_user_id": previous.id, "owner_user_id": successor.id}
        self.assertEqual((intent, applied, changed), (change, change, change))
        self.assertEqual(ended, {**mark, "cause": "reassigned"})

    def test_store_logs_hold_no_invented_text(self) -> None:
        # unittest's alphabetical order puts this log check after the other
        # cases. Assert on the values without printing the log on a failure.
        logs = self._postgres_logs()
        for name, value in (
            ("pending name", _PENDING_NAME), ("pending email", _PENDING_EMAIL),
            ("creator group", _CREATOR_GROUP), ("read group", _READ_GROUP), ("shared name", _SHARED_NAME),
            *(("owner fixture", text) for text in sorted(self.invented_text)),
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
