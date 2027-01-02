"""Postgres roles, databases, and forward-only migration convergence.

Each pass clears any password set by a passwordless role, restores its past
password validity, grants the database specs' named roles CONNECT and TEMPORARY,
revokes both from PUBLIC on every database, and revokes PUBLIC's large-object
constructors in both application databases. The frontend reader gains login
only after verification of its column grants and the claims function's privileges.

Every statement reaches the server through ``docker compose exec`` over the
container's unix socket, which the official image trusts for every role, so no
password ever travels in argv or an environment.  SQL goes on stdin only.
"""

import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, overload

from gideon.host import owuiclaims, owuiowner, owuitables, pgbackrest, report, stack
from gideon.host.secrets import read_secret
from gideon.host.sysio import CompletedText, Host, PathLike

_POSTGRES_SERVICE: Final = "postgres"
_SUPERUSER: Final = "postgres"
_ADMIN_DATABASE: Final = "postgres"
_SCHEMA_ROLE: Final = "gideon"
_SCHEMA_DATABASE: Final = "gideon"
_OWUI_DATABASE: Final = "openwebui"
OWUI_READER_ROLE: Final = owuiclaims.READER
# exempt: a fixed past instant, not a tuned figure. Postgres checks it on
# every password method, so a password a passwordless role sets is expired.
_PASSWORDLESS_VALID_UNTIL: Final = "2000-01-01 00:00:00+00"
_LARGE_OBJECT_CONSTRUCTORS: Final = (
    "pg_catalog.lo_create(oid)", "pg_catalog.lo_creat(integer)", "pg_catalog.lo_from_bytea(oid, bytea)"
)
REPLAY_WAIT_SECONDS: Final = 900.0
# exempt: mechanics, not a tuned figure. How long one session's end is awaited
# before a refused reader convergence reports it still open.
_READER_END_WAIT_MILLISECONDS: Final = 5000
_REPLAY_POLL_SECONDS: Final = 2.0
# The version is spliced into SQL as a literal, so the accepted names are the
# characters a version can safely be.
_MIGRATION_NAME = re.compile(r"^[0-9]{4}_[a-z0-9_]+\.sql$")


@dataclass(frozen=True, slots=True)
class RoleSpec:
    """One role, its optional password file, memberships, login and function grants."""

    name: str
    secret_name: str | None = None
    # Granted by the superuser on every converge (idempotent): a migration
    # runs as gideon, which may not grant a predefined role.
    memberships: tuple[str, ...] = ()
    no_login: bool = False
    functions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DatabaseSpec:
    """One application database, its owner, and roles granted CONNECT and TEMPORARY."""

    name: str
    owner: str
    connect_roles: tuple[str, ...] = ()
    temporary_roles: tuple[str, ...] = ()


ROLE_SPECS: Final[tuple[RoleSpec, ...]] = (
    RoleSpec("openwebui", "postgres_openwebui_password"),
    RoleSpec("gideon", "postgres_gideon_password"),
    RoleSpec("gideon_audit", "postgres_gideon_audit_password"),
    RoleSpec("gideon_ro_metrics", "postgres_gideon_ro_metrics_password", ("pg_monitor",)),
    RoleSpec("gideon_eval", "postgres_gideon_eval_password"),
    RoleSpec("gideon_worker", "postgres_gideon_worker_password"),
    RoleSpec("gideon_ro_turn", "postgres_gideon_ro_turn_password"),
    RoleSpec("gideon_ro_session"),
    RoleSpec("gideon_keeper", "postgres_gideon_keeper_password"),
    RoleSpec("gideon_upload", "postgres_gideon_upload_password"),
    RoleSpec("gideon_ro_sibling", "postgres_gideon_ro_sibling_password"),
    RoleSpec("gideon_ro_grafana", "postgres_gideon_ro_grafana_password"),
    RoleSpec(owuiclaims.DEFINER, no_login=True),
    RoleSpec("gideon_retention"),
    RoleSpec("gideon_owners"),
    RoleSpec("gideon_holds"),
    RoleSpec(
        "gideon_import",
        functions=(
            "public.import_begin(uuid, text, text)",
            "public.import_find(text, text)",
            "public.import_known(uuid)",
            "public.import_put(uuid, jsonb)",
            "public.import_seal(uuid)",
            "public.import_list(uuid, boolean)",
            "public.import_counts(uuid)",
        ),
    ),
    RoleSpec(owuiowner.CALLER, no_login=True),
    RoleSpec(owuiowner.DEFINER, no_login=True),
    RoleSpec(OWUI_READER_ROLE, "postgres_gideon_ro_owui_password", no_login=True),
)
DATABASE_SPECS: Final[tuple[DatabaseSpec, ...]] = (
    DatabaseSpec(_OWUI_DATABASE, "openwebui", connect_roles=(OWUI_READER_ROLE, owuiowner.CALLER)),
    # Removing a role from either tuple requires an explicit revoke in that
    # change, since converge reasserts named grants and revokes only from PUBLIC.
    DatabaseSpec(
        "gideon", "gideon",
        connect_roles=(
            "gideon_audit", "gideon_ro_metrics", "gideon_eval", "gideon_worker",
            "gideon_ro_turn", "gideon_ro_session", "gideon_keeper", "gideon_upload",
            "gideon_ro_sibling", "gideon_ro_grafana", "gideon_retention",
            "gideon_owners", "gideon_holds", "gideon_import",
        ),
        temporary_roles=("gideon_worker",),
    ),
)

# E81 starting value: bound one read within the reconcile's interval.
OWUI_READER_STATEMENT_TIMEOUT_SECONDS: Final = 10
# E81 starting value: release locks when the reader's transaction sits idle.
OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS: Final = 5
# E81 starting value: end a whole read transaction within one reconcile interval.
OWUI_READER_TRANSACTION_TIMEOUT_SECONDS: Final = 30


@dataclass(frozen=True, slots=True)
class ConvergeReport:
    """The changes made by one store convergence pass, or its refusal."""

    created_roles: tuple[str, ...] = ()
    created_databases: tuple[str, ...] = ()
    applied_migrations: tuple[str, ...] = ()
    problem: str | None = None
    fix: str = ""

    @property
    def ok(self) -> bool:
        return self.problem is None


@dataclass(frozen=True, slots=True)
class ReplayReach:
    """The last replayed commit, WAL position, and segment after recovery."""

    instant: datetime | None
    lsn: str
    segment: str
    segment_size: int


def _logs_fix(rendered_dir: PathLike) -> str:
    return stack.logs_fix(rendered_dir, _POSTGRES_SERVICE)


def _migration_fix(path: Path) -> str:
    return f"Correct migration {path}, then retry."


def _psql(
    io: Host,
    rendered_dir: PathLike,
    *,
    role: str,
    database: str,
    flags: tuple[str, ...],
    sql: str,
) -> CompletedText:
    argv = stack.exec_argv(
        rendered_dir, _POSTGRES_SERVICE, "psql", "-U", role, "-d", database, *flags, "-f", "-"
    )
    return io.run(argv, input=sql)


def _query(
    io: Host,
    rendered_dir: PathLike,
    *,
    sql: str,
    action: str,
    role: str = _SUPERUSER,
    database: str = _ADMIN_DATABASE,
) -> tuple[str, ...] | str:
    """One-column query results as stripped lines, or the problem text."""

    try:
        result = _psql(io, rendered_dir, role=role, database=database, flags=("-tA",), sql=sql)
    except OSError as exc:
        return f"psql {action} failed: {exc}"
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        return f"psql {action} failed: {detail}"
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


def _replay_query(io: Host, rendered_dir: PathLike, sql: str) -> str | report.Problem:
    """Read replay state, keeping empty columns for SQL nulls."""

    try:
        result = _psql(
            io,
            rendered_dir,
            role=_SUPERUSER,
            database=_ADMIN_DATABASE,
            flags=("-tA", "-F", "\t", "-v", "ON_ERROR_STOP=1"),
            sql=sql,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return report.Problem(f"psql replay query failed: {exc}", _logs_fix(rendered_dir))
    if result.returncode != 0:
        return report.Problem(
            f"psql replay query failed: {report.command_detail(result)}",
            _logs_fix(rendered_dir),
        )
    return result.stdout


def replay_reach(
    io: Host,
    rendered_dir: PathLike,
    *,
    sleep: Callable[[float], None] = time.sleep,
    wait_seconds: float = REPLAY_WAIT_SECONDS,
) -> ReplayReach | report.Problem:
    """Wait for recovery to end, then read its reach before any restart.

    Postgres answers during replay, and ``pg_walfile_name`` cannot run in
    recovery, so the reach is read only once recovery has ended; the replay
    functions turn null again at a restart. A null commit instant is a valid
    reach: no commit was replayed.
    """

    remaining = wait_seconds
    while True:
        recovery = _replay_query(io, rendered_dir, "SELECT pg_is_in_recovery();\n")
        if isinstance(recovery, report.Problem):
            return recovery
        state = recovery.strip()
        if state == "f":
            break
        if state != "t":
            return report.Problem(
                "Postgres returned a malformed recovery state.", _logs_fix(rendered_dir)
            )
        if remaining <= 0:
            return report.Timeout(
                f"Postgres is still in recovery after waiting {wait_seconds:g} seconds.",
                _logs_fix(rendered_dir),
            )
        interval = min(_REPLAY_POLL_SECONDS, remaining)
        sleep(interval)
        remaining -= interval

    # The replay position is the end of the last record, which after a WAL
    # switch is the next segment's first byte, and pg_walfile_name names the
    # segment holding the byte it is given: the segment is the last byte's.
    answer = _replay_query(
        io,
        rendered_dir,
        "SELECT pg_last_xact_replay_timestamp(), pg_last_wal_replay_lsn(), "
        "pg_walfile_name(pg_last_wal_replay_lsn() - 1), "
        "(SELECT setting FROM pg_settings WHERE name = 'wal_segment_size');\n",
    )
    if isinstance(answer, report.Problem):
        return answer
    try:
        instant_text, lsn, segment, size_text = (
            column.strip() for column in answer.rstrip("\r\n").split("\t")
        )
        if not lsn:
            return report.Problem(
                "Postgres has no replay position; the server did not recover.",
                _logs_fix(rendered_dir),
            )
        pgbackrest.lsn_value(lsn)
        if not size_text.isdecimal():
            raise ValueError("WAL segment size is not a byte count")
        segment_size = int(size_text)
        pgbackrest.segment_ordinal(segment, pgbackrest.segments_per_log(segment_size))
        instant = datetime.fromisoformat(instant_text) if instant_text else None
        if instant is not None:
            if instant.tzinfo is None or instant.utcoffset() is None:
                raise ValueError("replay instant has no timezone")
            instant = instant.astimezone(UTC)
    except ValueError as exc:
        return report.Problem(
            f"Postgres returned a malformed replay reach: {exc}.",
            _logs_fix(rendered_dir),
        )
    return ReplayReach(instant, lsn, segment, segment_size)


def _statement(
    io: Host,
    rendered_dir: PathLike,
    *,
    role: str,
    database: str,
    sql: str,
    action: str,
    sensitive: bool = False,
) -> str | None:
    """Run one autocommit statement; the problem text, or None on success.

    A ``sensitive`` statement carries a secret, and psql's diagnostics can
    quote the failing line, so only the exit status is reported for it.
    """

    try:
        result = _psql(
            io, rendered_dir, role=role, database=database, flags=("-v", "ON_ERROR_STOP=1"), sql=sql
        )
    except OSError as exc:
        return f"psql {action} failed: {exc}"
    if result.returncode != 0:
        if sensitive:
            return f"psql {action} failed: exit {result.returncode}"
        detail = result.stderr.strip() or f"exit {result.returncode}"
        return f"psql {action} failed: {detail}"
    return None


def _create_role_sql(role: str, password: str, *, no_login: bool = False) -> str:
    """CREATE ROLE with its password bound through a psql variable, never interpolated."""

    if any(character in password for character in "\r\n\x00"):
        raise ValueError("the password contains CR, LF, or NUL")
    escaped = password.replace("'", "''")
    login = "NOLOGIN" if no_login else "LOGIN"
    return f"\\set pw '{escaped}'\nCREATE ROLE {role} {login} PASSWORD :'pw';\n"


def _migration_files(io: Host, root: Path) -> tuple[Path, ...] | str:
    directory = root / "migrations"
    try:
        names = io.listdir(directory)
    except OSError as exc:
        return f"Migration directory is unreadable: {directory} ({exc})."
    return tuple(
        sorted((directory / name for name in names if _MIGRATION_NAME.fullmatch(name)), key=lambda path: path.name)
    )


def _migration_sql(path: Path, source: str) -> str:
    """The migration text followed by its version row, so both commit or neither."""

    separator = "" if source.endswith("\n") else "\n"
    return f"{source}{separator}INSERT INTO schema_migrations (version) VALUES ('{path.stem}');\n"


def _run_migrations(io: Host, rendered_dir: PathLike, root: Path, report: ConvergeReport) -> ConvergeReport:
    # The runner owns its bookkeeping: no migration ever has to create the
    # table the runner reads.
    schema_error = _statement(
        io,
        rendered_dir,
        role=_SCHEMA_ROLE,
        database=_SCHEMA_DATABASE,
        sql=(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());\n"
        ),
        action="schema_migrations statement",
    )
    if schema_error is not None:
        return replace(report, problem=schema_error, fix=_logs_fix(rendered_dir))

    applied = _query(
        io,
        rendered_dir,
        sql="SELECT version FROM schema_migrations ORDER BY version;\n",
        action="migration version query",
        role=_SCHEMA_ROLE,
        database=_SCHEMA_DATABASE,
    )
    if isinstance(applied, str):
        return replace(report, problem=applied, fix=_logs_fix(rendered_dir))

    files = _migration_files(io, root)
    if isinstance(files, str):
        return replace(report, problem=files, fix="Restore the release checkout's migrations directory, then retry.")
    for path in files:
        if path.stem in applied:
            continue
        try:
            source = io.read_text(path)
        except (OSError, UnicodeError) as exc:
            return replace(report, problem=f"Migration is unreadable: {path} ({exc}).", fix=_migration_fix(path))
        try:
            result = _psql(
                io,
                rendered_dir,
                role=_SCHEMA_ROLE,
                database=_SCHEMA_DATABASE,
                flags=("-v", "ON_ERROR_STOP=1", "--single-transaction"),
                sql=_migration_sql(path, source),
            )
        except OSError as exc:
            return replace(report, problem=f"Migration failed: {path} ({exc}).", fix=_migration_fix(path))
        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit {result.returncode}"
            return replace(report, problem=f"Migration failed: {path} ({detail}).", fix=_migration_fix(path))
        report = replace(report, applied_migrations=report.applied_migrations + (path.stem,))
    return report


def converge(io: Host, rendered_dir: PathLike, root: PathLike | None = None) -> ConvergeReport:
    """Converge roles and database access, then apply pending migrations in order.

    An existing role with a password file is never altered (a rotation is an
    explicit CSA action). A passwordless role is the one exception: Postgres
    lets a login set its own password, so every pass, as the superuser, nulls
    it and restores the past validity the role cannot move. ``CREATE
    DATABASE`` cannot share a transaction, so every creation is its own
    autocommit statement. The frontend's large-object constructors are fenced
    before the named CONNECT and TEMPORARY grants. Both privileges are then
    revoked from PUBLIC on every database, as are the constructors in GIDEON's
    database.
    """

    checkout = Path(__file__).parents[2] if root is None else Path(root)
    report = ConvergeReport()

    roles = _query(io, rendered_dir, sql="SELECT rolname FROM pg_roles ORDER BY rolname;\n", action="role query")
    if isinstance(roles, str):
        return replace(report, problem=roles, fix=_logs_fix(rendered_dir))
    for spec in ROLE_SPECS:
        if spec.name in roles:
            continue
        if spec.secret_name is None:
            login = "NOLOGIN" if spec.no_login else "LOGIN"
            sql = f"CREATE ROLE {spec.name} {login} VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
        else:
            secret = read_secret(io, spec.secret_name)
            if not secret.ok or secret.value is None:
                return replace(report, problem=secret.problem or f"Secret is unavailable: {spec.secret_name}.", fix=secret.fix)
            try:
                sql = _create_role_sql(spec.name, secret.value, no_login=spec.no_login)
            except ValueError as exc:
                return replace(
                    report,
                    problem=f"Unable to create role {spec.name}: {exc}.",
                    fix=f"Correct /etc/gideon/secrets/{spec.secret_name}, then retry.",
                )
        error = _statement(
            io,
            rendered_dir,
            role=_SUPERUSER,
            database=_ADMIN_DATABASE,
            sql=sql,
            action=f"CREATE ROLE {spec.name}",
            sensitive=spec.secret_name is not None,
        )
        if error is not None:
            return replace(report, problem=error, fix=_logs_fix(rendered_dir))
        report = replace(report, created_roles=report.created_roles + (spec.name,))

    # Predefined-role memberships are re-granted every run: GRANT of a held
    # membership is a no-op, and only the superuser may grant them.
    for spec in ROLE_SPECS:
        for membership in spec.memberships:
            error = _statement(
                io,
                rendered_dir,
                role=_SUPERUSER,
                database=_ADMIN_DATABASE,
                sql=f"GRANT {membership} TO {spec.name};\n",
                action=f"GRANT {membership} TO {spec.name}",
            )
            if error is not None:
                return replace(report, problem=error, fix=_logs_fix(rendered_dir))

    for spec in ROLE_SPECS:
        if spec.secret_name is not None:
            continue
        error = _statement(
            io,
            rendered_dir,
            role=_SUPERUSER,
            database=_ADMIN_DATABASE,
            sql=f"ALTER ROLE {spec.name} PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n",
            action=f"ALTER ROLE {spec.name}",
        )
        if error is not None:
            return replace(report, problem=error, fix=_logs_fix(rendered_dir))

    databases = _query(
        io, rendered_dir, sql="SELECT datname FROM pg_database ORDER BY datname;\n", action="database query"
    )
    if isinstance(databases, str):
        return replace(report, problem=databases, fix=_logs_fix(rendered_dir))
    for database in DATABASE_SPECS:
        if database.name in databases:
            continue
        error = _statement(
            io,
            rendered_dir,
            role=_SUPERUSER,
            database=_ADMIN_DATABASE,
            sql=f"CREATE DATABASE {database.name} OWNER {database.owner};\n",
            action=f"CREATE DATABASE {database.name}",
        )
        if error is not None:
            return replace(report, problem=error, fix=_logs_fix(rendered_dir))
        report = replace(report, created_databases=report.created_databases + (database.name,))

    # A restored database can arrive with the caller already open. Its grants
    # go first, so a session that will not end leaves no way to the write, and
    # every close is attempted whatever an earlier one answered.
    revoked = _owui_psql(io, rendered_dir, _owner_revoke_sql(), "revoke frontend owner change grants")
    failures = [] if isinstance(revoked, tuple) else [revoked]
    for spec in ROLE_SPECS:
        if spec.secret_name is None and spec.no_login:
            closed = _close_owui_role(io, rendered_dir, spec.name)
            if closed is not None:
                failures.append(closed)
    if failures:
        return replace(
            report, problem="; ".join(failure.problem for failure in failures), fix=_logs_fix(rendered_dir),
        )

    # Function privileges are per database. The frontend's owner keeps its
    # existing reach, and the reader cannot connect before this fence exists.
    constructors = ", ".join(_LARGE_OBJECT_CONSTRUCTORS)
    frontend = next(database for database in DATABASE_SPECS if database.name == _OWUI_DATABASE)
    error = _statement(
        io,
        rendered_dir,
        role=_SUPERUSER,
        database=_OWUI_DATABASE,
        sql=(
            "BEGIN;\n"
            f"REVOKE EXECUTE ON FUNCTION {constructors} FROM PUBLIC;\n"
            f"GRANT EXECUTE ON FUNCTION {constructors} TO {frontend.owner};\n"
            "COMMIT;\n"
        ),
        action="fence the frontend's large-object constructors",
    )
    if error is not None:
        return replace(report, problem=error, fix=_logs_fix(rendered_dir))

    for database in DATABASE_SPECS:
        for privilege, roles in (
            ("CONNECT", database.connect_roles),
            ("TEMPORARY", database.temporary_roles),
        ):
            if not roles:
                continue
            action = f"GRANT {privilege} ON DATABASE {database.name} TO {', '.join(roles)}"
            error = _statement(
                io,
                rendered_dir,
                role=_SUPERUSER,
                database=_ADMIN_DATABASE,
                sql=f"{action};\n",
                action=action,
            )
            if error is not None:
                return replace(report, problem=error, fix=_logs_fix(rendered_dir))

    # Grant first so every service keeps its access throughout convergence.
    # The server quotes catalogue names, including databases the release did not create.
    error = _statement(
        io,
        rendered_dir,
        role=_SUPERUSER,
        database=_ADMIN_DATABASE,
        sql=(
            "DO $$\n"
            "DECLARE database_name name;\n"
            "BEGIN\n"
            "    FOR database_name IN SELECT datname FROM pg_database LOOP\n"
            "        EXECUTE format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', database_name);\n"
            "    END LOOP;\n"
            "END;\n"
            "$$;\n"
        ),
        action="REVOKE CONNECT, TEMPORARY ON every database FROM PUBLIC",
    )
    if error is not None:
        return replace(report, problem=error, fix=_logs_fix(rendered_dir))

    # A read-only role must persist nothing, and PUBLIC may create large
    # objects by default; no GIDEON role uses them. A function's privileges
    # are per database, and only the superuser owns the catalog's.
    error = _statement(
        io,
        rendered_dir,
        role=_SUPERUSER,
        database=_SCHEMA_DATABASE,
        sql=f"REVOKE EXECUTE ON FUNCTION {constructors} FROM PUBLIC;\n",
        action="REVOKE EXECUTE ON the large-object constructors FROM PUBLIC",
    )
    if error is not None:
        return replace(report, problem=error, fix=_logs_fix(rendered_dir))

    report = _run_migrations(io, rendered_dir, checkout, report)
    if not report.ok:
        return report

    # A sibling may have recorded the migration before the grantee existed.
    for spec in ROLE_SPECS:
        if not spec.functions:
            continue
        grants = "".join(
            f"    IF pg_catalog.to_regprocedure('{signature}') IS NOT NULL THEN\n"
            f"        GRANT EXECUTE ON FUNCTION {signature} TO {spec.name};\n"
            "    END IF;\n"
            for signature in spec.functions
        )
        error = _statement(
            io,
            rendered_dir,
            role=_SCHEMA_ROLE,
            database=_SCHEMA_DATABASE,
            sql=(
                "DO $$\nBEGIN\n"
                f"    GRANT USAGE ON SCHEMA public TO {spec.name};\n"
                f"{grants}"
                "END;\n$$;\n"
            ),
            action=f"grant functions to {spec.name}",
        )
        if error is not None:
            return replace(report, problem=error, fix=_logs_fix(rendered_dir))
    return report


def _owui_catalog_sql(expected: str) -> str:
    claims = ",\n".join(
        f"    ('{table}', '{column}', '{kind}')" for table, column, kind in owuiclaims.BASE_TABLE_COLUMNS
    )
    markers = ", ".join(f"'{name}'" for name in sorted(owuitables.SOFT_DELETE_MARKERS))
    return f"""WITH expected(table_name, column_name, data_type) AS (VALUES
{expected},
{claims}
), columns AS (
    SELECT c.table_schema || '.' || c.table_name AS table_name, c.column_name, c.data_type
    FROM information_schema.columns c
    JOIN information_schema.tables t USING (table_catalog, table_schema, table_name)
    WHERE t.table_type = 'BASE TABLE'
)
SELECT e.table_name || '.' || e.column_name
FROM expected e
WHERE NOT EXISTS (
    SELECT 1 FROM columns c
    WHERE c.table_name = e.table_name AND c.column_name = e.column_name AND c.data_type = e.data_type
)
UNION
SELECT c.table_name || '.' || c.column_name FROM columns c
WHERE c.table_name IN (SELECT table_name FROM expected) AND c.column_name IN ({markers})
ORDER BY 1;
"""


def _owui_grant_sql() -> str:
    # The reader keeps PUBLIC's USAGE on the schema, which its reads need.
    grants = [
        "BEGIN;",
        f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {OWUI_READER_ROLE};",
        f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {OWUI_READER_ROLE};",
        f"REVOKE CREATE ON SCHEMA public FROM {OWUI_READER_ROLE};",
        f"REVOKE CREATE, TEMPORARY ON DATABASE {_OWUI_DATABASE} FROM {OWUI_READER_ROLE};",
    ]
    for table, columns in owuitables.TABLE_COLUMNS.items():
        names = ", ".join(column.name for column in columns)
        grants.append(f"GRANT SELECT ({names}) ON TABLE {table} TO {OWUI_READER_ROLE};")
    schema = owuitables.CLAIMS_SCHEMA
    roles = f"{owuiclaims.DEFINER}, {OWUI_READER_ROLE}"
    grants.extend((
        _claims_revoke_sql().rstrip(),
        f"CREATE SCHEMA IF NOT EXISTS {schema} AUTHORIZATION {_SUPERUSER};",
        f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC, {roles};",
        f"REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {roles};",
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {schema} FROM {roles};",
        f"REVOKE ALL ON ALL ROUTINES IN SCHEMA {schema} FROM {roles};",
        f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {owuiclaims.DEFINER};",
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {owuiclaims.DEFINER};",
        f"REVOKE ALL ON ALL ROUTINES IN SCHEMA public FROM {owuiclaims.DEFINER};",
        f"REVOKE ALL ON SCHEMA public FROM {owuiclaims.DEFINER};",
        f"REVOKE CREATE, TEMPORARY ON DATABASE {_OWUI_DATABASE} FROM {owuiclaims.DEFINER};",
        f"GRANT USAGE ON SCHEMA public TO {owuiclaims.DEFINER};",
        owuiclaims.GRANT_SQL,
        owuiclaims.DEFINITION.rstrip(),
        # On a repeat pass the routine revoke also cleared the owner's EXECUTE.
        f"GRANT EXECUTE ON FUNCTION {owuitables.CLAIMS_SIGNATURE} TO {owuiclaims.DEFINER};",
        "COMMIT;",
    ))
    return "\n".join(grants) + "\n"


def _owui_privileges_sql(expected: str) -> str:
    # Effective privileges include PUBLIC's grants and inherited grants. The
    # SELECT set must match in both directions, with no whole-table access,
    # column writes, grant options, sequence access, object creation in any
    # schema or the database, or access to a large-object constructor. The
    # sequence check raises on any other relation, and the planner may test
    # it before the kind filter, so the sequences are chosen behind a fence.
    constructors = ", ".join(f"('{name}')" for name in _LARGE_OBJECT_CONSTRUCTORS)
    return f"""WITH expected(table_name, column_name, data_type) AS (VALUES
{expected}
), relations AS (
    SELECT c.oid, n.nspname || '.' || c.relname AS table_name
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
), columns AS (
    SELECT r.oid, r.table_name, a.attname::text AS column_name, a.attnum
    FROM relations r JOIN pg_catalog.pg_attribute a ON r.oid = a.attrelid
    WHERE a.attnum > 0 AND NOT a.attisdropped
), readable AS (
    SELECT table_name, column_name FROM columns
    WHERE pg_catalog.has_column_privilege('{OWUI_READER_ROLE}', oid, attnum, 'SELECT')
), missing AS (
    SELECT table_name, column_name FROM expected EXCEPT SELECT * FROM readable
), extra AS (
    SELECT * FROM readable EXCEPT SELECT table_name, column_name FROM expected
), sequences AS MATERIALIZED (
    SELECT c.oid, n.nspname || '.' || c.relname AS sequence_name
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
    WHERE n.nspname = 'public' AND c.relkind = 'S'
), constructors(signature) AS (VALUES {constructors})
SELECT table_name FROM missing
UNION SELECT table_name FROM extra
UNION SELECT table_name FROM relations
WHERE pg_catalog.has_table_privilege('{OWUI_READER_ROLE}', oid,
    'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN')
UNION SELECT table_name FROM columns
WHERE pg_catalog.has_column_privilege('{OWUI_READER_ROLE}', oid, attnum,
    'INSERT, UPDATE, REFERENCES, SELECT WITH GRANT OPTION')
UNION SELECT sequence_name FROM sequences
WHERE pg_catalog.has_sequence_privilege('{OWUI_READER_ROLE}', oid, 'USAGE, SELECT, UPDATE')
UNION SELECT 'schema ' || n.nspname FROM pg_catalog.pg_namespace n
WHERE pg_catalog.has_schema_privilege('{OWUI_READER_ROLE}', n.oid, 'CREATE')
UNION SELECT 'database ' || pg_catalog.current_database()
WHERE pg_catalog.has_database_privilege('{OWUI_READER_ROLE}', pg_catalog.current_database(), 'CREATE, TEMPORARY')
UNION SELECT signature FROM constructors
WHERE pg_catalog.to_regprocedure(signature) IS NULL
    OR pg_catalog.has_function_privilege('{OWUI_READER_ROLE}', pg_catalog.to_regprocedure(signature), 'EXECUTE')
ORDER BY 1;
"""


def _owui_reader_functions_sql() -> str:
    return f"""WITH expected(kind, item) AS (VALUES
    ('usage', 'public'), ('usage', '{owuitables.CLAIMS_SCHEMA}'), ('function', '{owuitables.CLAIMS_SIGNATURE}')
), schemas AS (
    SELECT oid, nspname FROM pg_catalog.pg_namespace
    WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
      AND pg_catalog.has_schema_privilege('{OWUI_READER_ROLE}', oid, 'USAGE')
), actual(kind, item) AS (
    SELECT 'usage', nspname::text FROM schemas
    UNION ALL SELECT 'function',
        pg_catalog.format('%I.%I(%s)', n.nspname, p.proname, pg_catalog.oidvectortypes(p.proargtypes))
    FROM pg_catalog.pg_proc p JOIN schemas n ON n.oid = p.pronamespace
    WHERE pg_catalog.has_function_privilege('{OWUI_READER_ROLE}', p.oid, 'EXECUTE')
)
(SELECT * FROM expected EXCEPT SELECT * FROM actual)
UNION (SELECT * FROM actual EXCEPT SELECT * FROM expected)
ORDER BY 1, 2;
"""


def _owui_psql(
    io: Host, rendered_dir: PathLike, sql: str, action: str, *, query: bool = False,
) -> tuple[str, ...] | report.Problem:
    flags: tuple[str, ...] = ("-v", "ON_ERROR_STOP=1")
    if query:
        flags = ("-tA", *flags)
    fix = _logs_fix(rendered_dir)
    try:
        result = _psql(io, rendered_dir, role=_SUPERUSER, database=_OWUI_DATABASE, flags=flags, sql=sql)
    except (OSError, subprocess.SubprocessError) as exc:
        return report.Problem(f"psql {action} failed: {type(exc).__name__}", fix)
    if result.returncode != 0:
        return report.Problem(f"psql {action} failed: exit {result.returncode}", fix)
    return tuple(line.strip() for line in result.stdout.splitlines() if line.strip())


@overload
def _close_owui_role(
    io: Host, rendered_dir: PathLike, role: str, problem: report.Problem,
) -> report.Problem: ...


@overload
def _close_owui_role(io: Host, rendered_dir: PathLike, role: str) -> report.Problem | None: ...


def _close_owui_role(
    io: Host, rendered_dir: PathLike, role: str, problem: report.Problem | None = None,
) -> report.Problem | None:
    """Close login and existing sessions, preserving any original refusal."""
    label = "reader" if role == OWUI_READER_ROLE else role
    # NOLOGIN refuses the next connection alone; a session already open
    # keeps whatever reach the refused read-back found, so it is ended.
    notes: list[str] = []
    disabled = _owui_psql(
        io, rendered_dir, f"ALTER ROLE {role} NOLOGIN;\n", f"disable frontend {label} login",
    )
    if isinstance(disabled, report.Problem):
        notes.append(disabled.problem)
    ended = _owui_psql(
        io,
        rendered_dir,
        # The planner may evaluate a WHERE clause's terms in any order,
        # so the role's sessions are chosen first behind a fence and
        # no other session is ever passed to the terminate call. The call
        # also answers false for a session that left on its own, so the
        # survivors are counted afresh by a second statement.
        "WITH readers AS MATERIALIZED (SELECT pid FROM pg_catalog.pg_stat_activity "
        f"WHERE usename = '{role}' AND pid <> pg_catalog.pg_backend_pid())\n"
        f"SELECT count(pg_catalog.pg_terminate_backend(pid, {_READER_END_WAIT_MILLISECONDS})) FROM readers;\n"
        "SELECT count(*) FROM pg_catalog.pg_stat_activity "
        f"WHERE usename = '{role}' AND pid <> pg_catalog.pg_backend_pid();\n",
        f"end frontend {label} sessions",
        query=True,
    )
    if isinstance(ended, report.Problem):
        notes.append(ended.problem)
    elif ended[-1:] != ("0",):
        notes.append(f"a frontend {label} session did not end")
    if not notes:
        return problem
    if problem is None:
        return report.Problem("; ".join(notes), _logs_fix(rendered_dir))
    # The follow-up's failure is the database server's, so its logs join
    # the original fix when that names another service's.
    postgres = _logs_fix(rendered_dir)
    fix = problem.fix if problem.fix == postgres else f"{problem.fix}; {postgres}"
    return report.Problem("; ".join((problem.problem, *notes)), fix)


def converge_owui_reader(io: Host, rendered_dir: PathLike) -> str | report.Problem:
    """Verify the frontend's catalog and converge its reader's columns and claims function.

    The tables exist only after the frontend's first start, so this runs once
    the frontend is ready. The revoke and the grants share one transaction,
    so a hand-added grant is removed without the reader losing its reach. Login
    is given only after the reader, definer and function match their contracts.
    Every refusal takes it away and ends the reader's sessions.
    """
    fix = stack.logs_fix(rendered_dir, "open-webui")

    expected = ",\n".join(
        f"    ('{table}', '{column.name}', '{column.data_type}')"
        for table, columns in owuitables.TABLE_COLUMNS.items() for column in columns
    )
    catalog = _owui_psql(io, rendered_dir, _owui_catalog_sql(expected), "frontend catalog query", query=True)
    if isinstance(catalog, report.Problem):
        return _close_owui_reader(io, rendered_dir, catalog)
    if catalog:
        problem = report.Problem(f"Frontend catalog differs at {', '.join(catalog)}", fix)
        return _close_owui_reader(io, rendered_dir, problem)

    for sql, action in (
        (_owui_grant_sql(), "converge frontend reader grants"),
        (
            "BEGIN;\n"
            f"ALTER ROLE {OWUI_READER_ROLE} SET default_transaction_read_only = on;\n"
            f"ALTER ROLE {OWUI_READER_ROLE} SET statement_timeout = '{OWUI_READER_STATEMENT_TIMEOUT_SECONDS}s';\n"
            f"ALTER ROLE {OWUI_READER_ROLE} SET idle_in_transaction_session_timeout = '{OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS}s';\n"
            f"ALTER ROLE {OWUI_READER_ROLE} SET transaction_timeout = '{OWUI_READER_TRANSACTION_TIMEOUT_SECONDS}s';\n"
            "COMMIT;\n",
            "set frontend reader defaults",
        ),
    ):
        result = _owui_psql(io, rendered_dir, sql, action)
        if isinstance(result, report.Problem):
            return _close_owui_reader(io, rendered_dir, result)

    for sql, action, label in (
        (_owui_privileges_sql(expected), "frontend privilege query", "Frontend reader privileges"),
        (_owui_reader_functions_sql(), "frontend reader function query", "Frontend reader functions and schemas"),
        (
            _owner_reach_sql(owuiclaims.DEFINER, owuiclaims.DEFINER_REACH),
            "frontend claims definer privileges", "Frontend claims definer privileges",
        ),
        (
            _owner_function_sql(owuitables.CLAIMS_SIGNATURE, owuiclaims.FUNCTION_PROPERTIES, owuiclaims.VOLATILITY),
            "frontend claims function query", "Frontend claims function properties",
        ),
    ):
        result = _owui_psql(io, rendered_dir, sql, action, query=True)
        if isinstance(result, report.Problem):
            return _close_owui_reader(io, rendered_dir, result)
        if result:
            problem = report.Problem(f"{label} differ at {', '.join(result)}", fix)
            return _close_owui_reader(io, rendered_dir, problem)

    enabled = _owui_psql(
        io, rendered_dir, f"ALTER ROLE {OWUI_READER_ROLE} LOGIN;\n", "enable frontend reader login",
    )
    if isinstance(enabled, report.Problem):
        return _close_owui_reader(io, rendered_dir, enabled)
    return "frontend reader grants are current"


def _function_fence_sql(signature: str, fenced: tuple[str, str]) -> str:
    # Closing login alone leaves a path through a member of either role or a
    # hand-made EXECUTE grant, so every grant but the owner's goes, and every
    # membership in the two roles, each by its own grantor.
    roles = ", ".join(f"'{role}'" for role in fenced)
    return f"""DO $revoke$
DECLARE
    function_oid regprocedure := pg_catalog.to_regprocedure('{signature}');
    item record;
BEGIN
    IF function_oid IS NOT NULL THEN
        -- A superuser's revoke acts as the owner, the grantor of every grant
        -- an owner's role can hold on its own function.
        FOR item IN
            SELECT DISTINCT a.grantee FROM pg_catalog.pg_proc p
            CROSS JOIN LATERAL pg_catalog.aclexplode(coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) a
            WHERE p.oid = function_oid AND a.grantee <> p.proowner
        LOOP
            EXECUTE pg_catalog.format(
                'REVOKE ALL ON FUNCTION %s FROM %s CASCADE', function_oid,
                CASE WHEN item.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.quote_ident(pg_catalog.pg_get_userbyid(item.grantee)) END
            );
        END LOOP;
    END IF;
    FOR item IN
        SELECT pg_catalog.pg_get_userbyid(m.roleid) AS granted, pg_catalog.pg_get_userbyid(m.member) AS member,
               pg_catalog.pg_get_userbyid(m.grantor) AS grantor
        FROM pg_catalog.pg_auth_members m
        WHERE pg_catalog.pg_get_userbyid(m.roleid) IN ({roles})
    LOOP
        EXECUTE pg_catalog.format('REVOKE %I FROM %I GRANTED BY %I CASCADE', item.granted, item.member, item.grantor);
    END LOOP;
END;
$revoke$;
"""


def _owner_revoke_sql() -> str:
    return _function_fence_sql(owuiowner.SIGNATURE, (owuiowner.CALLER, owuiowner.DEFINER))


def _claims_revoke_sql() -> str:
    # A member of the definer would read every file's meta, filenames among it.
    return _function_fence_sql(owuitables.CLAIMS_SIGNATURE, (owuiclaims.DEFINER, OWUI_READER_ROLE))


@overload
def _close_fenced(
    io: Host, rendered_dir: PathLike, revoke: tuple[str, str], role: str, problem: report.Problem,
) -> report.Problem: ...


@overload
def _close_fenced(
    io: Host, rendered_dir: PathLike, revoke: tuple[str, str], role: str, problem: None,
) -> report.Problem | None: ...


def _close_fenced(
    io: Host, rendered_dir: PathLike, revoke: tuple[str, str], role: str, problem: report.Problem | None,
) -> report.Problem | None:
    """Revoke the function's grants and the roles' memberships, then close the role's login and sessions."""
    sql, action = revoke
    revoked = _owui_psql(io, rendered_dir, sql, action)
    closed = (
        _close_owui_role(io, rendered_dir, role) if problem is None
        else _close_owui_role(io, rendered_dir, role, problem)
    )
    if not isinstance(revoked, report.Problem):
        return closed
    base = closed or report.Problem("", _logs_fix(rendered_dir))
    postgres = _logs_fix(rendered_dir)
    fix = base.fix if postgres in base.fix else f"{base.fix}; {postgres}"
    return report.Problem("; ".join(part for part in (base.problem, revoked.problem) if part), fix)


@overload
def _close_owner_change(io: Host, rendered_dir: PathLike, problem: report.Problem) -> report.Problem: ...


@overload
def _close_owner_change(io: Host, rendered_dir: PathLike) -> report.Problem | None: ...


def _close_owner_change(
    io: Host, rendered_dir: PathLike, problem: report.Problem | None = None,
) -> report.Problem | None:
    """Take every way to the owner change away, then the caller's login and sessions."""
    revoke = (_owner_revoke_sql(), "revoke frontend owner change grants")
    return _close_fenced(io, rendered_dir, revoke, owuiowner.CALLER, problem)


def _close_owui_reader(io: Host, rendered_dir: PathLike, problem: report.Problem) -> report.Problem:
    """Take every way to the claims function away, then the reader's login and sessions."""
    revoke = (_claims_revoke_sql(), "revoke frontend claims grants")
    return _close_fenced(io, rendered_dir, revoke, OWUI_READER_ROLE, problem)


def close_owui_owner_change(io: Host, rendered_dir: PathLike) -> str | report.Problem:
    """Close the owner change even when an interrupted apply never made its caller."""
    exists = _query(
        io, rendered_dir, sql=f"SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{owuiowner.CALLER}');\n",
        action="frontend owner change role query",
    )
    if isinstance(exists, str):
        return report.Problem(exists, _logs_fix(rendered_dir))
    if exists == ("t",):
        problem = _close_owner_change(io, rendered_dir)
        if problem is not None:
            return problem
    elif exists != ("f",):
        return report.Problem("Frontend owner change role query returned an invalid reply", _logs_fix(rendered_dir))
    return "frontend owner change is closed"


def _owner_catalog_sql() -> str:
    expected = ",\n".join(
        f"    ('{table}', '{column}', '{kind}')" for table, column, kind in owuiowner.BASE_TABLE_COLUMNS
    )
    tables = ", ".join(f"'{table}'" for table in sorted(owuiowner.NO_USER_TRIGGERS))
    return f"""WITH expected(table_name, column_name, data_type) AS (VALUES
{expected}
)
SELECT e.table_name || '.' || e.column_name FROM expected e
WHERE NOT EXISTS (
    SELECT 1 FROM information_schema.columns c
    JOIN information_schema.tables t USING (table_catalog, table_schema, table_name)
    WHERE t.table_type = 'BASE TABLE' AND c.table_schema || '.' || c.table_name = e.table_name
      AND c.column_name = e.column_name AND c.data_type = e.data_type
)
UNION SELECT name || ' trigger'
FROM unnest(ARRAY[{tables}]) AS names(name)
JOIN pg_catalog.pg_trigger t ON t.tgrelid = pg_catalog.to_regclass(name)
WHERE NOT t.tgisinternal
ORDER BY 1;
"""


def _owner_grants_sql() -> str:
    roles = f"{owuiowner.CALLER}, {owuiowner.DEFINER}"
    return f"""BEGIN;
{_owner_revoke_sql()}CREATE SCHEMA IF NOT EXISTS {owuiowner.SCHEMA} AUTHORIZATION {_SUPERUSER};
REVOKE ALL ON SCHEMA {owuiowner.SCHEMA} FROM PUBLIC, {roles};
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {roles};
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {roles};
REVOKE CREATE ON SCHEMA public FROM {roles};
REVOKE CREATE, TEMPORARY ON DATABASE {_OWUI_DATABASE} FROM {roles};
{owuiowner.GRANT_SQL}
{owuiowner.DEFINITION}COMMIT;
"""


def _owner_defaults_sql() -> str:
    return f"""BEGIN;
ALTER ROLE {owuiowner.CALLER} SET statement_timeout = '{OWUI_READER_STATEMENT_TIMEOUT_SECONDS}s';
ALTER ROLE {owuiowner.CALLER} SET lock_timeout = '{OWUI_READER_STATEMENT_TIMEOUT_SECONDS}s';
ALTER ROLE {owuiowner.CALLER} SET idle_in_transaction_session_timeout = '{OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS}s';
ALTER ROLE {owuiowner.CALLER} SET transaction_timeout = '{OWUI_READER_TRANSACTION_TIMEOUT_SECONDS}s';
COMMIT;
"""


def _owner_reach_sql(role: str, reach: owuiowner.RoleReach) -> str:
    # Compare effective reach in both directions. The definer owns the function
    # but cannot call it by name without USAGE on the private schema.
    expected = [] if reach.login is None else [f"('login', '{str(reach.login).lower()}')"]
    for kind, names in (
        ("connect", reach.connect), ("usage", reach.schema_usage), ("function", reach.functions),
        ("attribute", reach.attributes), ("membership", reach.memberships), ("table", reach.tables),
        ("sequence", reach.sequences), ("create", reach.create), ("temporary", reach.temporary),
        ("default", reach.default_privileges),
    ):
        expected.extend(f"('{kind}', '{name}')" for name in sorted(names))
    for grant in reach.columns:
        expected.extend(f"('{grant.privilege}', '{grant.table}.{column}')" for column in grant.columns)
    rows = ",\n    ".join(expected)
    constructors = ", ".join(f"('{name}')" for name in _LARGE_OBJECT_CONSTRUCTORS)
    return f"""WITH expected(kind, item) AS (VALUES
    {rows}
), target AS (
    SELECT * FROM pg_catalog.pg_roles WHERE rolname = '{role}'
), schemas AS (
    SELECT oid, nspname FROM pg_catalog.pg_namespace
    WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
), relations AS (
    SELECT c.oid, pg_catalog.format('%I.%I', n.nspname, c.relname) AS relation
    FROM pg_catalog.pg_class c JOIN schemas n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
), sequences AS MATERIALIZED (
    SELECT c.oid, n.nspname || '.' || c.relname AS sequence_name
    FROM pg_catalog.pg_class c JOIN schemas n ON n.oid = c.relnamespace WHERE c.relkind = 'S'
), constructors(signature) AS (VALUES {constructors}),
actual(kind, item) AS (
    SELECT 'login', rolcanlogin::text FROM target WHERE {reach.login is not None}
    UNION ALL SELECT 'attribute', flag FROM target CROSS JOIN LATERAL (VALUES
        ('superuser', rolsuper), ('createdb', rolcreatedb), ('createrole', rolcreaterole),
        ('replication', rolreplication), ('bypassrls', rolbypassrls)
    ) AS flags(flag, enabled) WHERE enabled
    UNION ALL SELECT 'membership', pg_catalog.pg_get_userbyid(m.roleid)
    FROM pg_catalog.pg_auth_members m JOIN target t ON m.member = t.oid
    UNION ALL SELECT 'member', pg_catalog.pg_get_userbyid(m.member)
    FROM pg_catalog.pg_auth_members m JOIN target t ON m.roleid = t.oid
    UNION ALL SELECT 'default', d.oid::text FROM pg_catalog.pg_default_acl d JOIN target t ON d.defaclrole = t.oid
    UNION ALL SELECT 'connect', datname FROM pg_catalog.pg_database
    WHERE pg_catalog.has_database_privilege('{role}', oid, 'CONNECT')
    UNION ALL SELECT 'temporary', datname FROM pg_catalog.pg_database
    WHERE pg_catalog.has_database_privilege('{role}', oid, 'TEMPORARY')
    UNION ALL SELECT 'create', 'database ' || datname FROM pg_catalog.pg_database
    WHERE pg_catalog.has_database_privilege('{role}', oid, 'CREATE')
    UNION ALL SELECT 'create', 'schema ' || nspname FROM pg_catalog.pg_namespace
    WHERE pg_catalog.has_schema_privilege('{role}', oid, 'CREATE')
    UNION ALL SELECT 'usage', nspname FROM schemas
    WHERE pg_catalog.has_schema_privilege('{role}', oid, 'USAGE')
    UNION ALL SELECT 'function', pg_catalog.format('%I.%I(%s)', n.nspname, p.proname, pg_catalog.oidvectortypes(p.proargtypes))
    FROM pg_catalog.pg_proc p JOIN schemas n ON n.oid = p.pronamespace
    WHERE pg_catalog.has_schema_privilege('{role}', n.oid, 'USAGE')
      AND pg_catalog.has_function_privilege('{role}', p.oid, 'EXECUTE')
    UNION ALL SELECT 'constructor', signature FROM constructors
    WHERE pg_catalog.to_regprocedure(signature) IS NULL
       OR pg_catalog.has_function_privilege('{role}', pg_catalog.to_regprocedure(signature), 'EXECUTE')
    UNION ALL SELECT 'table', relation FROM relations
    WHERE pg_catalog.has_table_privilege('{role}', oid,
        'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN')
    UNION ALL SELECT 'sequence', sequence_name FROM sequences
    WHERE pg_catalog.has_sequence_privilege('{role}', oid, 'USAGE, SELECT, UPDATE')
    UNION ALL SELECT privilege, r.relation || '.' || a.attname
    FROM relations r JOIN pg_catalog.pg_attribute a ON a.attrelid = r.oid
    CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES'),
        ('SELECT WITH GRANT OPTION'), ('UPDATE WITH GRANT OPTION')) AS rights(privilege)
    WHERE a.attnum > 0 AND NOT a.attisdropped
      AND pg_catalog.has_column_privilege('{role}', r.oid, a.attnum, privilege)
)
(SELECT * FROM expected EXCEPT SELECT * FROM actual)
UNION (SELECT * FROM actual EXCEPT SELECT * FROM expected)
ORDER BY 1, 2;
"""


def _owner_function_sql(
    signature: str, properties: owuiowner.FunctionProperties, volatility: str | None = None,
) -> str:
    volatility_check = "" if volatility is None else f" AND f.provolatile = '{volatility[0].lower()}'"
    settings = ", ".join(f"'{setting}'" for setting in properties.settings)
    execute = ", ".join(f"'{role}'" for role in sorted(properties.execute))
    grantable = ", ".join(f"'{role}'" for role in sorted(properties.grantable))
    return f"""WITH function_row AS (
    SELECT p.* FROM pg_catalog.pg_proc p
    WHERE p.oid = pg_catalog.to_regprocedure('{signature}')
), access_list AS (
    SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(a.grantee)::text END AS grantee,
           a.is_grantable
    FROM function_row f CROSS JOIN LATERAL pg_catalog.aclexplode(
        coalesce(f.proacl, pg_catalog.acldefault('f', f.proowner))
    ) a
)
SELECT 'function properties' WHERE NOT EXISTS (
    SELECT 1 FROM function_row f JOIN pg_catalog.pg_language l ON l.oid = f.prolang
    JOIN pg_catalog.pg_namespace n ON n.oid = f.pronamespace
    WHERE pg_catalog.pg_get_userbyid(f.proowner) = '{properties.owner}'
      AND pg_catalog.pg_get_userbyid(n.nspowner) = '{_SUPERUSER}'
      AND l.lanname = '{properties.language}' AND f.prosecdef = {properties.security_definer}
      AND f.proconfig = ARRAY[{settings}]::text[]{volatility_check}
)
UNION SELECT 'function execute' WHERE
    ARRAY(SELECT grantee FROM access_list ORDER BY grantee) <> ARRAY[{execute}]::text[]
UNION SELECT 'function grant option' WHERE
    ARRAY(SELECT grantee FROM access_list WHERE is_grantable ORDER BY grantee) <> ARRAY[{grantable}]::text[];
"""


def converge_owui_owner_change(io: Host, rendered_dir: PathLike) -> str | report.Problem:
    """Open the owner change only after both roles and the function match their contracts."""
    caller = owuiowner.CALLER
    catalog = _owui_psql(io, rendered_dir, _owner_catalog_sql(), "frontend owner catalog query", query=True)
    if isinstance(catalog, report.Problem):
        return _close_owner_change(io, rendered_dir, catalog)
    if catalog:
        problem = report.Problem(
            f"Frontend owner catalog differs at {', '.join(catalog)}", stack.logs_fix(rendered_dir, "open-webui"),
        )
        return _close_owner_change(io, rendered_dir, problem)

    for sql, action, query in (
        (_owner_grants_sql(), "converge frontend owner grants", False),
        (_owner_defaults_sql(), "set frontend owner defaults", False),
        (_owner_reach_sql(caller, owuiowner.CALLER_REACH), "frontend caller privileges", True),
        (_owner_reach_sql(owuiowner.DEFINER, owuiowner.DEFINER_REACH), "frontend definer privileges", True),
        (_owner_function_sql(owuiowner.SIGNATURE, owuiowner.FUNCTION_PROPERTIES), "frontend owner function query", True),
        (f"ALTER ROLE {caller} LOGIN;\n", "enable frontend owner change login", False),
    ):
        result = _owui_psql(io, rendered_dir, sql, action, query=query)
        if isinstance(result, report.Problem):
            return _close_owner_change(io, rendered_dir, result)
        if query and result:
            problem = report.Problem(f"{action} differs at {', '.join(result)}", _logs_fix(rendered_dir))
            return _close_owner_change(io, rendered_dir, problem)
    return "frontend owner change is current"
