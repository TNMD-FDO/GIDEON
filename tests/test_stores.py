"""Store convergence: roles, databases, and the forward-only migration runner."""

import ast
import os
import re
import sqlite3
import subprocess
import unittest
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import call, patch

from gideon.api import process
from gideon.evaluation import (
    cross_judge,
    panel_record,
    record,
    self_agreement,
    span_grounding,
)
from gideon.guardrail.writer import TRIP_CHAT_ID_PATTERN
from gideon.host import (
    keptturns,
    matterimport,
    models,
    owuiclaims,
    owuiowner,
    owuitables,
    report,
    stores,
    tablesread,
)
from gideon.host.index import header, sample
from gideon.host.render import api, worker
from gideon.host.secrets import read_secret
from gideon.host.stack import exec_argv, logs_fix
from gideon.host.stores import (
    _LARGE_OBJECT_CONSTRUCTORS,
    _PASSWORDLESS_VALID_UNTIL,
    DATABASE_SPECS,
    OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS,
    OWUI_READER_ROLE,
    OWUI_READER_STATEMENT_TIMEOUT_SECONDS,
    OWUI_READER_TRANSACTION_TIMEOUT_SECONDS,
    ROLE_SPECS,
    _claims_revoke_sql,
    _owner_revoke_sql,
    close_owui_owner_change,
    converge,
    converge_owui_owner_change,
    converge_owui_reader,
)
from gideon.host.sysio import Command, PathLike
from gideon.improvement import keptfeedback
from gideon.parse import encoding, propertywire
from gideon.parse.allowlist import RECHECKED_REASONS, REFUSAL_REASONS
from gideon.parse.limits import BOUND_REASONS
from gideon.parse.members import MEMBER_REASONS
from gideon.worker import (
    binding,
    latercopies,
    pdflayout,
    regroup,
    room,
    sectionauthors,
    sheets,
    upload,
)

ROOT = Path(__file__).resolve().parent.parent
RENDERED = "/etc/gideon/rendered"
SECRETS = {
    "/etc/gideon/secrets/postgres_openwebui_password": "owui-pw\n",
    "/etc/gideon/secrets/postgres_gideon_password": "gid'eon-pw\n",
    "/etc/gideon/secrets/postgres_gideon_audit_password": "audit-pw\n",
    "/etc/gideon/secrets/postgres_gideon_ro_metrics_password": "metrics-pw\n",
    "/etc/gideon/secrets/postgres_gideon_eval_password": "eval-pw\n",
    "/etc/gideon/secrets/postgres_gideon_worker_password": "worker-pw\n",
    "/etc/gideon/secrets/postgres_gideon_ro_turn_password": "fixture-turn-reader-pw\n",
    "/etc/gideon/secrets/postgres_gideon_keeper_password": "fixture-keeper-pw\n",
    "/etc/gideon/secrets/postgres_gideon_upload_password": "fixture-upload-pw\n",
    "/etc/gideon/secrets/postgres_gideon_ro_sibling_password": "fixture-sibling-reader-pw\n",
    "/etc/gideon/secrets/postgres_gideon_ro_grafana_password": "fixture-grafana-reader-pw\n",
    "/etc/gideon/secrets/postgres_gideon_ro_owui_password": "fixture-frontend-reader-pw\n",
}
MIGRATIONS = {
    f"{ROOT}/migrations/0001_audit_log.sql": (ROOT / "migrations/0001_audit_log.sql").read_text(),
    f"{ROOT}/migrations/0002_metrics_reader.sql": (ROOT / "migrations/0002_metrics_reader.sql").read_text(),
    f"{ROOT}/migrations/0003_guardrail_trips.sql": (ROOT / "migrations/0003_guardrail_trips.sql").read_text(),
    f"{ROOT}/migrations/0004_eval_runs.sql": (ROOT / "migrations/0004_eval_runs.sql").read_text(),
    f"{ROOT}/migrations/0005_eval_runs_decision.sql": (ROOT / "migrations/0005_eval_runs_decision.sql").read_text(),
    f"{ROOT}/migrations/0006_guardrail_trips_chat_id.sql": (ROOT / "migrations/0006_guardrail_trips_chat_id.sql").read_text(),
    f"{ROOT}/migrations/0007_procrastinate_queue.sql": (ROOT / "migrations/0007_procrastinate_queue.sql").read_text(),
    f"{ROOT}/migrations/0008_corpus_lockfiles.sql": (ROOT / "migrations/0008_corpus_lockfiles.sql").read_text(),
    f"{ROOT}/migrations/0009_upstream_observations.sql": (ROOT / "migrations/0009_upstream_observations.sql").read_text(),
    f"{ROOT}/migrations/0010_documents_opinions.sql": (ROOT / "migrations/0010_documents_opinions.sql").read_text(),
    f"{ROOT}/migrations/0011_second.sql": "CREATE TABLE second (id int);\n",
    f"{ROOT}/migrations/0015_search_turns.sql": (ROOT / "migrations/0015_search_turns.sql").read_text(),
    f"{ROOT}/migrations/0017_index_generations.sql": (ROOT / "migrations/0017_index_generations.sql").read_text(),
    f"{ROOT}/migrations/0018_chunk_embeddings.sql": (ROOT / "migrations/0018_chunk_embeddings.sql").read_text(),
    f"{ROOT}/migrations/0019_known_overruled.sql": (ROOT / "migrations/0019_known_overruled.sql").read_text(),
    f"{ROOT}/migrations/0021_dupe_clusters.sql": (ROOT / "migrations/0021_dupe_clusters.sql").read_text(),
    f"{ROOT}/migrations/0023_generation_documents.sql": (ROOT / "migrations/0023_generation_documents.sql").read_text(),
    f"{ROOT}/migrations/0024_eval_runs_engine_conditions.sql": (ROOT / "migrations/0024_eval_runs_engine_conditions.sql").read_text(),
    f"{ROOT}/migrations/0025_opinions_case_name.sql": (ROOT / "migrations/0025_opinions_case_name.sql").read_text(),
    f"{ROOT}/migrations/0026_eval_runs_gated_cases.sql": (ROOT / "migrations/0026_eval_runs_gated_cases.sql").read_text(),
    f"{ROOT}/migrations/0027_stage_counts.sql": (ROOT / "migrations/0027_stage_counts.sql").read_text(),
    f"{ROOT}/migrations/0028_walk_pipeline.sql": (ROOT / "migrations/0028_walk_pipeline.sql").read_text(),
    f"{ROOT}/migrations/0029_documents_illegible.sql": (ROOT / "migrations/0029_documents_illegible.sql").read_text(),
    f"{ROOT}/migrations/0030_generation_gold.sql": (ROOT / "migrations/0030_generation_gold.sql").read_text(),
    f"{ROOT}/migrations/0032_chunk_embeddings_header.sql": (ROOT / "migrations/0032_chunk_embeddings_header.sql").read_text(),
    f"{ROOT}/migrations/0033_turn_reader.sql": (ROOT / "migrations/0033_turn_reader.sql").read_text(),
    f"{ROOT}/migrations/0034_turn_log.sql": (ROOT / "migrations/0034_turn_log.sql").read_text(),
    f"{ROOT}/migrations/0035_session_reader.sql": (ROOT / "migrations/0035_session_reader.sql").read_text(),
    f"{ROOT}/migrations/0036_turn_reader_sections.sql": (ROOT / "migrations/0036_turn_reader_sections.sql").read_text(),
    f"{ROOT}/migrations/0037_turn_reader_chunks.sql": (ROOT / "migrations/0037_turn_reader_chunks.sql").read_text(),
    f"{ROOT}/migrations/0038_opinions_author.sql": (ROOT / "migrations/0038_opinions_author.sql").read_text(),
    f"{ROOT}/migrations/0039_turn_reader_treatment.sql": (ROOT / "migrations/0039_turn_reader_treatment.sql").read_text(),
    f"{ROOT}/migrations/0040_opinions_en_banc.sql": (ROOT / "migrations/0040_opinions_en_banc.sql").read_text(),
    f"{ROOT}/migrations/0041_section_authors.sql": (ROOT / "migrations/0041_section_authors.sql").read_text(),
    f"{ROOT}/migrations/0042_citation_signals_actor.sql": (
        ROOT / "migrations/0042_citation_signals_actor.sql"
    ).read_text(),
    f"{ROOT}/migrations/0043_panel_grades.sql": (ROOT / "migrations/0043_panel_grades.sql").read_text(),
    f"{ROOT}/migrations/0044_eval_runs_cross_judge_kind.sql": (
        ROOT / "migrations/0044_eval_runs_cross_judge_kind.sql"
    ).read_text(),
    f"{ROOT}/migrations/0045_panel_grades_checks.sql": (ROOT / "migrations/0045_panel_grades_checks.sql").read_text(),
    f"{ROOT}/migrations/0046_kept_turns.sql": (ROOT / "migrations/0046_kept_turns.sql").read_text(),
    f"{ROOT}/migrations/0047_panel_grades_second_reader.sql": (
        ROOT / "migrations/0047_panel_grades_second_reader.sql"
    ).read_text(),
    f"{ROOT}/migrations/0048_kept_turns_review.sql": (ROOT / "migrations/0048_kept_turns_review.sql").read_text(),
    f"{ROOT}/migrations/0049_kept_turns_exits.sql": (ROOT / "migrations/0049_kept_turns_exits.sql").read_text(),
    f"{ROOT}/migrations/0050_eval_results_support.sql": (
        ROOT / "migrations/0050_eval_results_support.sql"
    ).read_text(),
    f"{ROOT}/migrations/0051_eval_runs_self_agreement_kind.sql": (
        ROOT / "migrations/0051_eval_runs_self_agreement_kind.sql"
    ).read_text(),
    f"{ROOT}/migrations/0052_kept_turns_metrics_columns.sql": (
        ROOT / "migrations/0052_kept_turns_metrics_columns.sql"
    ).read_text(),
    f"{ROOT}/migrations/0053_panel_claims.sql": (ROOT / "migrations/0053_panel_claims.sql").read_text(),
    f"{ROOT}/migrations/0054_opinions_citation_count.sql": (
        ROOT / "migrations/0054_opinions_citation_count.sql"
    ).read_text(),
    f"{ROOT}/migrations/0055_opinions_date_contradicted.sql": (
        ROOT / "migrations/0055_opinions_date_contradicted.sql"
    ).read_text(),
    f"{ROOT}/migrations/0056_section_authors_cased.sql": (ROOT / "migrations/0056_section_authors_cased.sql").read_text(),
    f"{ROOT}/migrations/0057_dupe_later_copies.sql": (ROOT / "migrations/0057_dupe_later_copies.sql").read_text(),
    f"{ROOT}/migrations/0058_opinions_case_index.sql": (ROOT / "migrations/0058_opinions_case_index.sql").read_text(),
    f"{ROOT}/migrations/0059_turn_reader_turn_log.sql": (ROOT / "migrations/0059_turn_reader_turn_log.sql").read_text(),
    f"{ROOT}/migrations/0060_upload_documents.sql": (ROOT / "migrations/0060_upload_documents.sql").read_text(),
    f"{ROOT}/migrations/0061_upload_parse_reasons.sql": (
        ROOT / "migrations/0061_upload_parse_reasons.sql"
    ).read_text(),
    f"{ROOT}/migrations/0062_matters_generation.sql": (ROOT / "migrations/0062_matters_generation.sql").read_text(),
    f"{ROOT}/migrations/0063_upload_type_refusals.sql": (
        ROOT / "migrations/0063_upload_type_refusals.sql"
    ).read_text(),
    f"{ROOT}/migrations/0064_sibling_reader.sql": (ROOT / "migrations/0064_sibling_reader.sql").read_text(),
    f"{ROOT}/migrations/0065_matter_bindings.sql": (ROOT / "migrations/0065_matter_bindings.sql").read_text(),
    f"{ROOT}/migrations/0066_sheet_rows.sql": (ROOT / "migrations/0066_sheet_rows.sql").read_text(),
    f"{ROOT}/migrations/0067_search_room.sql": (ROOT / "migrations/0067_search_room.sql").read_text(),
    f"{ROOT}/migrations/0068_operational_partition_drop.sql": (
        ROOT / "migrations/0068_operational_partition_drop.sql"
    ).read_text(),
    f"{ROOT}/migrations/0069_kept_turns_review_columns.sql": (
        ROOT / "migrations/0069_kept_turns_review_columns.sql"
    ).read_text(),
    f"{ROOT}/migrations/0070_turn_log_failure_cause.sql": (ROOT / "migrations/0070_turn_log_failure_cause.sql").read_text(),
    f"{ROOT}/migrations/0071_section_forms.sql": (ROOT / "migrations/0071_section_forms.sql").read_text(),
    f"{ROOT}/migrations/0072_owui_files.sql": (ROOT / "migrations/0072_owui_files.sql").read_text(),
    f"{ROOT}/migrations/0073_binding_learned.sql": (ROOT / "migrations/0073_binding_learned.sql").read_text(),
    f"{ROOT}/migrations/0074_opinions_caption_family_names.sql": (
        ROOT / "migrations/0074_opinions_caption_family_names.sql"
    ).read_text(),
    f"{ROOT}/migrations/0075_build_holds.sql": (ROOT / "migrations/0075_build_holds.sql").read_text(),
    f"{ROOT}/migrations/0076_pdf_pages.sql": (ROOT / "migrations/0076_pdf_pages.sql").read_text(),
    f"{ROOT}/migrations/0077_document_members.sql": (ROOT / "migrations/0077_document_members.sql").read_text(),
    f"{ROOT}/migrations/0078_binding_reopen.sql": (ROOT / "migrations/0078_binding_reopen.sql").read_text(),
    f"{ROOT}/migrations/0079_keeping_switches.sql": (ROOT / "migrations/0079_keeping_switches.sql").read_text(),
    f"{ROOT}/migrations/0080_upload_deadline_hits.sql": (ROOT / "migrations/0080_upload_deadline_hits.sql").read_text(),
    f"{ROOT}/migrations/0081_layout_sections.sql": (ROOT / "migrations/0081_layout_sections.sql").read_text(),
    f"{ROOT}/migrations/0082_binding_fill.sql": (ROOT / "migrations/0082_binding_fill.sql").read_text(),
    f"{ROOT}/migrations/0083_matter_owners.sql": (ROOT / "migrations/0083_matter_owners.sql").read_text(),
    f"{ROOT}/migrations/0084_case_law_only_rows.sql": (ROOT / "migrations/0084_case_law_only_rows.sql").read_text(),
    f"{ROOT}/migrations/0085_owui_file_names.sql": (ROOT / "migrations/0085_owui_file_names.sql").read_text(),
    f"{ROOT}/migrations/0086_citation_picks.sql": (ROOT / "migrations/0086_citation_picks.sql").read_text(),
    f"{ROOT}/migrations/0087_session_bindings.sql": (ROOT / "migrations/0087_session_bindings.sql").read_text(),
    f"{ROOT}/migrations/0088_search_room_readers.sql": (ROOT / "migrations/0088_search_room_readers.sql").read_text(),
    f"{ROOT}/migrations/0089_document_citations.sql": (ROOT / "migrations/0089_document_citations.sql").read_text(),
    f"{ROOT}/migrations/0090_word_paragraphs.sql": (ROOT / "migrations/0090_word_paragraphs.sql").read_text(),
    f"{ROOT}/migrations/0091_member_bindings.sql": (ROOT / "migrations/0091_member_bindings.sql").read_text(),
    f"{ROOT}/migrations/0092_grafana_reader.sql": (ROOT / "migrations/0092_grafana_reader.sql").read_text(),
    f"{ROOT}/migrations/0093_grafana_reader_matter_owners.sql": (
        ROOT / "migrations/0093_grafana_reader_matter_owners.sql"
    ).read_text(),
    f"{ROOT}/migrations/0094_grafana_reader_upload_deadline_hits.sql": (
        ROOT / "migrations/0094_grafana_reader_upload_deadline_hits.sql"
    ).read_text(),
    f"{ROOT}/migrations/0095_grafana_reader_search_room.sql": (
        ROOT / "migrations/0095_grafana_reader_search_room.sql"
    ).read_text(),
    f"{ROOT}/migrations/0096_matter_regroup.sql": (ROOT / "migrations/0096_matter_regroup.sql").read_text(),
    f"{ROOT}/migrations/0097_slide_anchors.sql": (ROOT / "migrations/0097_slide_anchors.sql").read_text(),
    f"{ROOT}/migrations/0098_session_ends.sql": (ROOT / "migrations/0098_session_ends.sql").read_text(),
    f"{ROOT}/migrations/0099_text_encodings.sql": (ROOT / "migrations/0099_text_encodings.sql").read_text(),
    f"{ROOT}/migrations/0100_matter_imports.sql": (ROOT / "migrations/0100_matter_imports.sql").read_text(),
    f"{ROOT}/migrations/0101_document_file_types.sql": (ROOT / "migrations/0101_document_file_types.sql").read_text(),
    f"{ROOT}/migrations/0102_opinions_reporter_cites_index.sql": (
        ROOT / "migrations/0102_opinions_reporter_cites_index.sql"
    ).read_text(),
    f"{ROOT}/migrations/0103_opinions_case_digits_index.sql": (ROOT / "migrations/0103_opinions_case_digits_index.sql").read_text(),
    f"{ROOT}/migrations/0104_transcript_times.sql": (ROOT / "migrations/0104_transcript_times.sql").read_text(),
    f"{ROOT}/migrations/0105_matter_holds.sql": (ROOT / "migrations/0105_matter_holds.sql").read_text(),
    f"{ROOT}/migrations/0106_matter_ready_counts.sql": (ROOT / "migrations/0106_matter_ready_counts.sql").read_text(),
    f"{ROOT}/migrations/0107_document_removal.sql": (ROOT / "migrations/0107_document_removal.sql").read_text(),
    f"{ROOT}/migrations/0108_document_properties.sql": (ROOT / "migrations/0108_document_properties.sql").read_text(),
    f"{ROOT}/migrations/0109_matter_asserted_citations.sql": (ROOT / "migrations/0109_matter_asserted_citations.sql").read_text(),
    f"{ROOT}/migrations/0110_matter_claims.sql": (ROOT / "migrations/0110_matter_claims.sql").read_text(),
    f"{ROOT}/migrations/README.md": "not a migration",
}

Responder = Callable[[tuple[str, ...], str | None], subprocess.CompletedProcess[str]]


def psql(role: str, database: str, *flags: str) -> tuple[str, ...]:
    return tuple(exec_argv(RENDERED, "postgres", "psql", "-U", role, "-d", database, *flags, "-f", "-"))


QUERY = ("-tA",)
STATEMENT = ("-v", "ON_ERROR_STOP=1")
MIGRATION = ("-v", "ON_ERROR_STOP=1", "--single-transaction")
SESSION_PASSWORD_RESET = (
    f"ALTER ROLE gideon_ro_session PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
)
RETENTION_PASSWORD_RESET = (
    f"ALTER ROLE gideon_retention PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
)
OWNERS_PASSWORD_RESET = (
    f"ALTER ROLE gideon_owners PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
)
IMPORT_PASSWORD_RESET = (
    f"ALTER ROLE gideon_import PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
)
HOLDS_PASSWORD_RESET = (
    f"ALTER ROLE gideon_holds PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
)
CONNECT_GRANT = (
    "GRANT CONNECT ON DATABASE gideon TO gideon_audit, gideon_ro_metrics, "
    "gideon_eval, gideon_worker, gideon_ro_turn, gideon_ro_session, gideon_keeper, gideon_upload, "
    "gideon_ro_sibling, gideon_ro_grafana, gideon_retention, gideon_owners, gideon_holds, gideon_import;\n"
)
OWNER_ROLES = (owuiowner.CALLER, owuiowner.DEFINER)
FENCED_ROLES = (owuiclaims.DEFINER, *OWNER_ROLES)
CLAIMS_RESET = f"ALTER ROLE {owuiclaims.DEFINER} PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"
OWNER_RESETS = [
    f"ALTER ROLE {role} PASSWORD NULL VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n" for role in OWNER_ROLES
]
OWUI_CONNECT_GRANT = f"GRANT CONNECT ON DATABASE openwebui TO {OWUI_READER_ROLE}, {owuiowner.CALLER};\n"
TEMPORARY_GRANT = "GRANT TEMPORARY ON DATABASE gideon TO gideon_worker;\n"
PUBLIC_DATABASE_REVOKE = (
    "DO $$\n"
    "DECLARE database_name name;\n"
    "BEGIN\n"
    "    FOR database_name IN SELECT datname FROM pg_database LOOP\n"
    "        EXECUTE format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', database_name);\n"
    "    END LOOP;\n"
    "END;\n"
    "$$;\n"
)
LARGE_OBJECT_REVOKE = (
    "REVOKE EXECUTE ON FUNCTION pg_catalog.lo_create(oid), pg_catalog.lo_creat(integer), "
    "pg_catalog.lo_from_bytea(oid, bytea) FROM PUBLIC;\n"
)
OWUI_LARGE_OBJECT_FENCE = (
    "BEGIN;\n" + LARGE_OBJECT_REVOKE
    + LARGE_OBJECT_REVOKE.replace("REVOKE", "GRANT").replace("FROM PUBLIC", "TO openwebui")
    + "COMMIT;\n"
)


class FakeHost:
    """Every run is answered by ``respond(argv, input)``; calls record argv and stdin."""

    def __init__(self, respond: Responder, files: Mapping[str, str]) -> None:
        self.respond = respond
        self.files = dict(files)
        self.calls: list[tuple[tuple[str, ...], str | None]] = []

    def run(self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None, env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False) -> subprocess.CompletedProcess[str]:
        del check, cwd, timeout
        assert env is None, "no environment may carry a credential"
        command = tuple(argv)
        self.calls.append((command, input))
        return self.respond(command, input)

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
        prefix = os.fspath(path).rstrip("/") + "/"
        names = [key[len(prefix):] for key in self.files if key.startswith(prefix) and "/" not in key[len(prefix):]]
        if not names:
            raise FileNotFoundError(prefix)
        return names

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        raise NotImplementedError

    def geteuid(self) -> int:
        return 0


def ok(command: tuple[str, ...], stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(command), 0, stdout, "")


def fail(command: tuple[str, ...], stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(command), 1, "", stderr)


class FreshServer:
    """Answers the queries of an empty server, remembering what converge created."""

    def __init__(self) -> None:
        self.roles: list[str] = ["postgres"]
        self.databases: list[str] = ["postgres", "template1"]
        self.versions: list[str] = []

    def __call__(self, command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
        sql = stdin or ""
        if "pg_terminate_backend" in sql:
            return ok(command, "0\n0\n")
        if "FROM pg_roles" in sql:
            return ok(command, "\n".join(self.roles) + "\n")
        if sql.startswith("SELECT datname FROM pg_database"):
            return ok(command, "\n".join(self.databases) + "\n")
        if "FROM schema_migrations" in sql:
            return ok(command, "\n".join(self.versions) + "\n")
        if "CREATE ROLE" in sql:
            self.roles.append(sql.split("CREATE ROLE ")[1].split()[0])
        elif "CREATE DATABASE" in sql:
            self.databases.append(sql.split("CREATE DATABASE ")[1].split()[0])
        elif "INSERT INTO schema_migrations" in sql:
            self.versions.append(sql.rsplit("('", 1)[1].split("'")[0])
        return ok(command)


def frontend_closures(host: FakeHost) -> list[tuple[tuple[str, ...], str]]:
    """Check the owner grant revocation followed by each session fence."""
    statements = [sql for _, sql in host.calls if sql and "pg_terminate_backend" in sql]
    result = [(psql("postgres", "openwebui", *STATEMENT), _owner_revoke_sql())]
    for role, sql in zip(FENCED_ROLES, statements, strict=True):
        assert sql.count(f"usename = '{role}'") == 2
        assert "AS MATERIALIZED" in sql
        assert sql.endswith("AND pid <> pg_catalog.pg_backend_pid();\n")
        result.append((psql("postgres", "openwebui", *STATEMENT), f"ALTER ROLE {role} NOLOGIN;\n"))
        result.append((psql("postgres", "openwebui", *QUERY, *STATEMENT), sql))
    return result


class DatabaseAccess(unittest.TestCase):
    def test_every_role_owns_or_connects_to_exactly_one_database(self) -> None:
        self.assertCountEqual(
            [role for database in DATABASE_SPECS for role in (database.owner, *database.connect_roles)],
            [role.name for role in ROLE_SPECS if role.name not in (owuiowner.DEFINER, owuiclaims.DEFINER)],
        )

    def test_every_temporary_role_can_connect_to_its_database(self) -> None:
        for database in DATABASE_SPECS:
            with self.subTest(database=database.name):
                self.assertLessEqual(set(database.temporary_roles), set(database.connect_roles))

    def test_frontend_reader_is_created_without_login_and_connects_only_to_frontend(self) -> None:
        reader, = (spec for spec in ROLE_SPECS if spec.name == OWUI_READER_ROLE)
        self.assertEqual(reader.secret_name, "postgres_gideon_ro_owui_password")
        self.assertEqual(reader.memberships, ())
        self.assertEqual([spec.name for spec in ROLE_SPECS if spec.no_login], [*FENCED_ROLES, OWUI_READER_ROLE])
        for spec in ROLE_SPECS:
            if spec.name in FENCED_ROLES:
                self.assertIsNone(spec.secret_name)
                self.assertEqual(spec.memberships, ())
        frontend, = (spec for spec in DATABASE_SPECS if spec.name == "openwebui")
        self.assertEqual(frontend.owner, "openwebui")
        self.assertEqual(frontend.connect_roles, (OWUI_READER_ROLE, owuiowner.CALLER))
        self.assertEqual(frontend.temporary_roles, ())

    def test_only_the_duplicate_clustering_module_creates_temporary_tables(self) -> None:
        create_temp = re.compile(r"\bCREATE\s+TEMP(?:ORARY)?\s+TABLE\b", re.IGNORECASE)
        callers = set()
        for path in (ROOT / "gideon").rglob("*.py"):
            if any(
                isinstance(node, ast.Constant) and isinstance(node.value, str) and create_temp.search(node.value)
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            ):
                callers.add(path.relative_to(ROOT).as_posix())
        self.assertEqual(callers, {"gideon/worker/dupes.py"})


class Converge(unittest.TestCase):
    def test_first_pass_creates_everything_in_order_with_sql_on_stdin_only(self) -> None:
        server = FreshServer()
        host = FakeHost(server, {**SECRETS, **MIGRATIONS})
        with patch("gideon.host.stores.read_secret", wraps=read_secret) as read:
            report = converge(host, RENDERED, root=ROOT)
        self.assertEqual(read.call_args_list, [call(host, Path(path).name) for path in SECRETS])
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(
            report.created_roles,
            (
                "openwebui", "gideon", "gideon_audit", "gideon_ro_metrics", "gideon_eval",
                "gideon_worker", "gideon_ro_turn", "gideon_ro_session", "gideon_keeper", "gideon_upload",
                "gideon_ro_sibling", "gideon_ro_grafana", owuiclaims.DEFINER,
                "gideon_retention", "gideon_owners", "gideon_holds",
                "gideon_import", *OWNER_ROLES, OWUI_READER_ROLE,
            ),
        )
        self.assertEqual(report.created_databases, ("openwebui", "gideon"))
        self.assertEqual(
            report.applied_migrations,
            (
                "0001_audit_log",
                "0002_metrics_reader",
                "0003_guardrail_trips",
                "0004_eval_runs",
                "0005_eval_runs_decision",
                "0006_guardrail_trips_chat_id",
                "0007_procrastinate_queue",
                "0008_corpus_lockfiles",
                "0009_upstream_observations",
                "0010_documents_opinions",
                "0011_second",
                "0015_search_turns",
                "0017_index_generations",
                "0018_chunk_embeddings",
                "0019_known_overruled",
                "0021_dupe_clusters",
                "0023_generation_documents",
                "0024_eval_runs_engine_conditions",
                "0025_opinions_case_name",
                "0026_eval_runs_gated_cases",
                "0027_stage_counts",
                "0028_walk_pipeline",
                "0029_documents_illegible",
                "0030_generation_gold",
                "0032_chunk_embeddings_header",
                "0033_turn_reader",
                "0034_turn_log",
                "0035_session_reader",
                "0036_turn_reader_sections",
                "0037_turn_reader_chunks",
                "0038_opinions_author",
                "0039_turn_reader_treatment",
                "0040_opinions_en_banc",
                "0041_section_authors",
                "0042_citation_signals_actor",
                "0043_panel_grades",
                "0044_eval_runs_cross_judge_kind",
                "0045_panel_grades_checks",
                "0046_kept_turns",
                "0047_panel_grades_second_reader",
                "0048_kept_turns_review",
                "0049_kept_turns_exits",
                "0050_eval_results_support",
                "0051_eval_runs_self_agreement_kind",
                "0052_kept_turns_metrics_columns",
                "0053_panel_claims",
                "0054_opinions_citation_count",
                "0055_opinions_date_contradicted",
                "0056_section_authors_cased",
                "0057_dupe_later_copies",
                "0058_opinions_case_index",
                "0059_turn_reader_turn_log",
                "0060_upload_documents",
                "0061_upload_parse_reasons",
                "0062_matters_generation",
                "0063_upload_type_refusals",
                "0064_sibling_reader",
                "0065_matter_bindings",
                "0066_sheet_rows",
                "0067_search_room",
                "0068_operational_partition_drop",
                "0069_kept_turns_review_columns",
                "0070_turn_log_failure_cause",
                "0071_section_forms",
                "0072_owui_files",
                "0073_binding_learned",
                "0074_opinions_caption_family_names",
                "0075_build_holds",
                "0076_pdf_pages",
                "0077_document_members",
                "0078_binding_reopen",
                "0079_keeping_switches",
                "0080_upload_deadline_hits",
                "0081_layout_sections",
                "0082_binding_fill",
                "0083_matter_owners",
                "0084_case_law_only_rows",
                "0085_owui_file_names",
                "0086_citation_picks",
                "0087_session_bindings",
                "0088_search_room_readers",
                "0089_document_citations",
                "0090_word_paragraphs",
                "0091_member_bindings",
                "0092_grafana_reader",
                "0093_grafana_reader_matter_owners",
                "0094_grafana_reader_upload_deadline_hits",
                "0095_grafana_reader_search_room",
                "0096_matter_regroup",
                "0097_slide_anchors",
                "0098_session_ends",
                "0099_text_encodings",
                "0100_matter_imports",
                "0101_document_file_types",
                "0102_opinions_reporter_cites_index",
                "0103_opinions_case_digits_index",
                "0104_transcript_times",
                "0105_matter_holds",
                "0106_matter_ready_counts",
                "0107_document_removal",
                "0108_document_properties",
                "0109_matter_asserted_citations",
                "0110_matter_claims",
            ),
        )

        argvs = [call[0] for call in host.calls]
        self.assertEqual(argvs[0], psql("postgres", "postgres", *QUERY))
        role_statements = [call for call in host.calls if call[1] and "CREATE ROLE" in call[1]]
        admin_statement = psql("postgres", "postgres", *STATEMENT)
        self.assertEqual([entry[0] for entry in role_statements], [admin_statement] * len(report.created_roles))
        self.assertIn(
            (
                admin_statement,
                f"CREATE ROLE gideon_ro_session LOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n",
            ),
            role_statements,
        )
        self.assertLess(datetime.fromisoformat(_PASSWORDLESS_VALID_UNTIL), datetime.now(UTC))
        gideon_sql = role_statements[1][1] or ""
        self.assertIn("\\set pw 'gid''eon-pw'\n", gideon_sql)
        self.assertIn("CREATE ROLE gideon LOGIN PASSWORD :'pw';", gideon_sql)
        self.assertEqual(
            role_statements[-10],
            (admin_statement, "\\set pw 'fixture-sibling-reader-pw'\nCREATE ROLE gideon_ro_sibling LOGIN PASSWORD :'pw';\n"),
        )
        self.assertEqual(
            role_statements[-9],
            (admin_statement, "\\set pw 'fixture-grafana-reader-pw'\nCREATE ROLE gideon_ro_grafana LOGIN PASSWORD :'pw';\n"),
        )
        self.assertEqual(
            role_statements[-8],
            (admin_statement, f"CREATE ROLE {owuiclaims.DEFINER} NOLOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"),
        )
        self.assertEqual(
            role_statements[-7],
            (admin_statement, f"CREATE ROLE gideon_retention LOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"),
        )
        self.assertEqual(
            role_statements[-6],
            (admin_statement, f"CREATE ROLE gideon_owners LOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"),
        )
        self.assertEqual(
            role_statements[-5],
            (admin_statement, f"CREATE ROLE gideon_holds LOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"),
        )
        self.assertEqual(
            role_statements[-4],
            (admin_statement, f"CREATE ROLE gideon_import LOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n"),
        )
        self.assertEqual(
            role_statements[-3:-1],
            [(admin_statement, f"CREATE ROLE {role} NOLOGIN VALID UNTIL '{_PASSWORDLESS_VALID_UNTIL}';\n")
             for role in OWNER_ROLES],
        )
        self.assertEqual(
            role_statements[-1],
            (admin_statement, f"\\set pw 'fixture-frontend-reader-pw'\nCREATE ROLE {OWUI_READER_ROLE} NOLOGIN PASSWORD :'pw';\n"),
        )
        for command, _ in host.calls:
            joined = " ".join(command)
            self.assertNotIn("owui-pw", joined)
            self.assertNotIn("eon-pw", joined)
            self.assertNotIn("audit-pw", joined)
            self.assertNotIn("metrics-pw", joined)
            self.assertNotIn("eval-pw", joined)
            self.assertNotIn("worker-pw", joined)
            self.assertNotIn("fixture-turn-reader-pw", joined)
            self.assertNotIn("fixture-keeper-pw", joined)
            self.assertNotIn("fixture-upload-pw", joined)
            self.assertNotIn("fixture-sibling-reader-pw", joined)
            self.assertNotIn("fixture-grafana-reader-pw", joined)
            self.assertNotIn("fixture-frontend-reader-pw", joined)
        last_role = host.calls.index(role_statements[-1])
        migration_setup = argvs.index(psql("gideon", "gideon", *STATEMENT))
        self.assertEqual(host.calls[last_role + 1:migration_setup], [
            (admin_statement, "GRANT pg_monitor TO gideon_ro_metrics;\n"),
            (admin_statement, SESSION_PASSWORD_RESET),
            (admin_statement, CLAIMS_RESET),
            (admin_statement, RETENTION_PASSWORD_RESET),
            (admin_statement, OWNERS_PASSWORD_RESET),
            (admin_statement, HOLDS_PASSWORD_RESET),
            (admin_statement, IMPORT_PASSWORD_RESET),
            *((admin_statement, sql) for sql in OWNER_RESETS),
            (psql("postgres", "postgres", *QUERY), "SELECT datname FROM pg_database ORDER BY datname;\n"),
            (admin_statement, "CREATE DATABASE openwebui OWNER openwebui;\n"),
            (admin_statement, "CREATE DATABASE gideon OWNER gideon;\n"),
            *frontend_closures(host),
            (psql("postgres", "openwebui", *STATEMENT), OWUI_LARGE_OBJECT_FENCE),
            (admin_statement, OWUI_CONNECT_GRANT),
            (admin_statement, CONNECT_GRANT),
            (admin_statement, TEMPORARY_GRANT),
            (admin_statement, PUBLIC_DATABASE_REVOKE),
            (psql("postgres", "gideon", *STATEMENT), LARGE_OBJECT_REVOKE),
        ])
        # Every migration-side call runs as gideon in gideon; the version row rides in the same transaction.
        self.assertIn(psql("gideon", "gideon", *STATEMENT), argvs)
        self.assertIn(psql("gideon", "gideon", *QUERY), argvs)
        migration_runs = [call for call in host.calls if call[0] == psql("gideon", "gideon", *MIGRATION)]
        self.assertEqual(len(migration_runs), sum(path.endswith(".sql") for path in MIGRATIONS))
        first_migration = MIGRATIONS[f"{ROOT}/migrations/0001_audit_log.sql"]
        self.assertTrue((migration_runs[0][1] or "").startswith(first_migration))
        self.assertTrue((migration_runs[0][1] or "").endswith("INSERT INTO schema_migrations (version) VALUES ('0001_audit_log');\n"))
        metrics_migration = next(call[1] or "" for call in migration_runs if "0002_metrics_reader" in (call[1] or ""))
        self.assertIn("GRANT USAGE ON SCHEMA public TO gideon_ro_metrics;", metrics_migration)
        self.assertIn("GRANT SELECT ON TABLE audit_log TO gideon_ro_metrics;", metrics_migration)
        # A migration runs as gideon, which may not grant a predefined role:
        # the pg_monitor membership is the superuser's, re-granted every run.
        self.assertNotIn("GRANT pg_monitor", metrics_migration)
        self.assertTrue(metrics_migration.endswith("INSERT INTO schema_migrations (version) VALUES ('0002_metrics_reader');\n"))
        for (_, applied_sql), stem in zip(migration_runs[-3:], report.applied_migrations[-3:], strict=True):
            self.assertEqual(
                applied_sql,
                MIGRATIONS[f"{ROOT}/migrations/{stem}.sql"] + f"INSERT INTO schema_migrations (version) VALUES ('{stem}');\n",
            )
        self.assertLess(argvs.index(psql("gideon", "gideon", *STATEMENT)), argvs.index(psql("gideon", "gideon", *QUERY)))
        self.assert_import_grants(host)

    def assert_import_grants(self, host: FakeHost) -> None:
        command, sql = host.calls[-1]
        self.assertEqual(command, psql("gideon", "gideon", *STATEMENT))
        self.assertIn("GRANT USAGE ON SCHEMA public TO gideon_import;", sql or "")
        role, = (spec for spec in ROLE_SPECS if spec.name == "gideon_import")
        for signature in role.functions:
            self.assertIn(
                f"IF pg_catalog.to_regprocedure('{signature}') IS NOT NULL THEN "
                f"GRANT EXECUTE ON FUNCTION {signature} TO {role.name}; END IF;",
                " ".join((sql or "").split()),
            )

    def test_role_created_after_the_migration_receives_the_grants(self) -> None:
        host = FakeHost(FreshServer(), {**SECRETS, **MIGRATIONS})
        older_roles = tuple(spec for spec in ROLE_SPECS if spec.name != "gideon_import")
        older_databases = tuple(
            replace(db, connect_roles=tuple(role for role in db.connect_roles if role != "gideon_import"))
            for db in DATABASE_SPECS
        )
        with patch.object(stores, "ROLE_SPECS", older_roles), patch.object(stores, "DATABASE_SPECS", older_databases):
            first = converge(host, RENDERED, root=ROOT)
        self.assertTrue(first.ok, first.problem)
        self.assertNotIn("gideon_import", first.created_roles)
        self.assertIn("0100_matter_imports", first.applied_migrations)
        host.calls.clear()
        second = converge(host, RENDERED, root=ROOT)
        self.assertTrue(second.ok, second.problem)
        self.assertEqual(second.created_roles, ("gideon_import",))
        self.assertEqual(second.applied_migrations, ())
        self.assert_import_grants(host)

    def test_second_pass_only_reasserts_roles_and_database_access(self) -> None:
        server = FreshServer()
        host = FakeHost(server, {**SECRETS, **MIGRATIONS})
        first = converge(host, RENDERED, root=ROOT)
        self.assertTrue(first.ok, first.problem)
        host.calls.clear()
        report = converge(host, RENDERED, root=ROOT)
        self.assertTrue(report.ok)
        self.assertEqual((report.created_roles, report.created_databases, report.applied_migrations), ((), (), ()))
        admin_statement = psql("postgres", "postgres", *STATEMENT)
        admin_query = psql("postgres", "postgres", *QUERY)
        self.assert_import_grants(host)
        self.assertEqual(host.calls[:-1], [
            (admin_query, "SELECT rolname FROM pg_roles ORDER BY rolname;\n"),
            (admin_statement, "GRANT pg_monitor TO gideon_ro_metrics;\n"),
            (admin_statement, SESSION_PASSWORD_RESET),
            (admin_statement, CLAIMS_RESET),
            (admin_statement, RETENTION_PASSWORD_RESET),
            (admin_statement, OWNERS_PASSWORD_RESET),
            (admin_statement, HOLDS_PASSWORD_RESET),
            (admin_statement, IMPORT_PASSWORD_RESET),
            *((admin_statement, sql) for sql in OWNER_RESETS),
            (admin_query, "SELECT datname FROM pg_database ORDER BY datname;\n"),
            *frontend_closures(host),
            (psql("postgres", "openwebui", *STATEMENT), OWUI_LARGE_OBJECT_FENCE),
            (admin_statement, OWUI_CONNECT_GRANT),
            (admin_statement, CONNECT_GRANT),
            (admin_statement, TEMPORARY_GRANT),
            (admin_statement, PUBLIC_DATABASE_REVOKE),
            (psql("postgres", "gideon", *STATEMENT), LARGE_OBJECT_REVOKE),
            (psql("gideon", "gideon", *STATEMENT),
             "CREATE TABLE IF NOT EXISTS schema_migrations("
             "version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());\n"),
            (psql("gideon", "gideon", *QUERY), "SELECT version FROM schema_migrations ORDER BY version;\n"),
        ])

    def test_existing_roles_with_secrets_are_never_altered(self) -> None:
        server = FreshServer()
        server.roles.extend((
            "gideon", "gideon_ro_metrics", "gideon_eval", "gideon_worker", "gideon_ro_turn",
            "gideon_ro_session", "gideon_keeper", "gideon_upload", "gideon_ro_sibling", "gideon_ro_grafana",
            owuiclaims.DEFINER, "gideon_retention", "gideon_owners", "gideon_holds", "gideon_import",
            *OWNER_ROLES, OWUI_READER_ROLE,
        ))
        host = FakeHost(server, {**SECRETS, **MIGRATIONS})
        report = converge(host, RENDERED, root=ROOT)
        self.assertTrue(report.ok, report.problem)
        self.assertEqual(report.created_roles, ("openwebui", "gideon_audit"))
        self.assertEqual(
            [sql for _, sql in host.calls if sql and sql.startswith("ALTER ROLE")],
            [SESSION_PASSWORD_RESET, CLAIMS_RESET, RETENTION_PASSWORD_RESET, OWNERS_PASSWORD_RESET, HOLDS_PASSWORD_RESET,
             IMPORT_PASSWORD_RESET, *OWNER_RESETS, *(f"ALTER ROLE {role} NOLOGIN;\n" for role in FENCED_ROLES)],
        )

    def test_passwordless_role_and_database_access_failures_stop_before_migrations(self) -> None:
        for sql_prefix, action in (
            ("CREATE ROLE gideon_ro_session", "CREATE ROLE gideon_ro_session"),
            ("ALTER ROLE gideon_ro_session", "ALTER ROLE gideon_ro_session"),
            ("CREATE ROLE gideon_retention", "CREATE ROLE gideon_retention"),
            ("ALTER ROLE gideon_retention", "ALTER ROLE gideon_retention"),
            ("CREATE ROLE gideon_owners", "CREATE ROLE gideon_owners"),
            ("ALTER ROLE gideon_owners", "ALTER ROLE gideon_owners"),
            ("CREATE ROLE gideon_import", "CREATE ROLE gideon_import"),
            ("ALTER ROLE gideon_import", "ALTER ROLE gideon_import"),
            ("CREATE ROLE gideon_holds", "CREATE ROLE gideon_holds"),
            ("ALTER ROLE gideon_holds", "ALTER ROLE gideon_holds"),
            (OWUI_CONNECT_GRANT, OWUI_CONNECT_GRANT.removesuffix(";\n")),
            (CONNECT_GRANT, CONNECT_GRANT.removesuffix(";\n")),
            (TEMPORARY_GRANT, TEMPORARY_GRANT.removesuffix(";\n")),
            (PUBLIC_DATABASE_REVOKE, "REVOKE CONNECT, TEMPORARY ON every database FROM PUBLIC"),
        ):
            with self.subTest(action=action):
                server = FreshServer()

                def respond(
                    command: tuple[str, ...], stdin: str | None,
                    *, sql_prefix: str = sql_prefix, server: FreshServer = server,
                ) -> subprocess.CompletedProcess[str]:
                    if stdin and stdin.startswith(sql_prefix):
                        return fail(command, "fixture statement failure")
                    return server(command, stdin)

                host = FakeHost(respond, {**SECRETS, **MIGRATIONS})
                report = converge(host, RENDERED, root=ROOT)
                self.assertFalse(report.ok)
                self.assertEqual(report.problem, f"psql {action} failed: fixture statement failure")
                self.assertEqual(report.fix, logs_fix(RENDERED, "postgres"))
                self.assertEqual(report.applied_migrations, ())
                argv, sql = host.calls[-1]
                self.assertEqual(argv, psql("postgres", "postgres", *STATEMENT))
                self.assertTrue((sql or "").startswith(sql_prefix))
                self.assertFalse(any("schema_migrations" in (sql or "") for _, sql in host.calls))

    def test_large_object_revoke_failure_stops_before_migrations(self) -> None:
        server = FreshServer()

        def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
            if stdin == LARGE_OBJECT_REVOKE:
                return fail(command, "fixture statement failure")
            return server(command, stdin)

        host = FakeHost(respond, {**SECRETS, **MIGRATIONS})
        report = converge(host, RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertEqual(
            report.problem,
            "psql REVOKE EXECUTE ON the large-object constructors FROM PUBLIC failed: fixture statement failure",
        )
        self.assertEqual(report.fix, logs_fix(RENDERED, "postgres"))
        self.assertEqual(report.applied_migrations, ())
        self.assertEqual(host.calls[-1], (psql("postgres", "gideon", *STATEMENT), LARGE_OBJECT_REVOKE))

    def test_frontend_large_object_fence_failure_stops_before_connect_grants(self) -> None:
        server = FreshServer()

        def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
            if stdin == OWUI_LARGE_OBJECT_FENCE:
                return fail(command, "fixture statement failure")
            return server(command, stdin)

        host = FakeHost(respond, {**SECRETS, **MIGRATIONS})
        result = converge(host, RENDERED, root=ROOT)
        self.assertFalse(result.ok)
        self.assertIn("large-object constructors", result.problem or "")
        self.assertEqual(result.fix, logs_fix(RENDERED, "postgres"))
        self.assertEqual(result.created_databases, ("openwebui", "gideon"))
        self.assertEqual(result.applied_migrations, ())
        self.assertEqual(host.calls[-1], (psql("postgres", "openwebui", *STATEMENT), OWUI_LARGE_OBJECT_FENCE))
        self.assertNotIn(OWUI_CONNECT_GRANT, [sql for _, sql in host.calls])

    def test_missing_role_secret_refuses_before_any_statement(self) -> None:
        files = {**SECRETS, **MIGRATIONS}
        del files["/etc/gideon/secrets/postgres_gideon_password"]
        host = FakeHost(FreshServer(), files)
        report = converge(host, RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertIn("postgres_gideon_password", report.problem or "")
        self.assertEqual(report.created_roles, ("openwebui",))

    def test_password_with_a_line_break_refuses(self) -> None:
        files = {**SECRETS, **MIGRATIONS, "/etc/gideon/secrets/postgres_gideon_password": "bad\rvalue\n"}
        report = converge(FakeHost(FreshServer(), files), RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertIn("CR, LF, or NUL", report.problem or "")

    def test_role_statement_failure_reports_only_the_exit_status(self) -> None:
        def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
            if stdin and "CREATE ROLE" in stdin:
                return fail(command, "ERROR: near \\set pw 'owui-pw'")
            return FreshServer()(command, stdin)

        report = converge(FakeHost(respond, {**SECRETS, **MIGRATIONS}), RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertNotIn("owui-pw", report.problem or "")
        self.assertIn("exit 1", report.problem or "")
        self.assertIn("logs postgres", report.fix)

    def test_query_failure_names_the_logs_fix(self) -> None:
        def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
            return fail(command, "could not connect")

        report = converge(FakeHost(respond, {**SECRETS, **MIGRATIONS}), RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertIn("could not connect", report.problem or "")
        self.assertEqual(report.fix, logs_fix(RENDERED, "postgres"))

    def test_failed_migration_names_the_file_and_records_nothing_after_it(self) -> None:
        server = FreshServer()

        def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
            if stdin and "CREATE TABLE second" in stdin:
                return fail(command, "ERROR: syntax error")
            return server(command, stdin)

        report = converge(FakeHost(respond, {**SECRETS, **MIGRATIONS}), RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertIn("0011_second.sql", report.problem or "")
        self.assertIn("0011_second.sql", report.fix)
        self.assertEqual(
            report.applied_migrations,
            (
                "0001_audit_log",
                "0002_metrics_reader",
                "0003_guardrail_trips",
                "0004_eval_runs",
                "0005_eval_runs_decision",
                "0006_guardrail_trips_chat_id",
                "0007_procrastinate_queue",
                "0008_corpus_lockfiles",
                "0009_upstream_observations",
                "0010_documents_opinions",
            ),
        )
        self.assertEqual(
            server.versions,
            [
                "0001_audit_log",
                "0002_metrics_reader",
                "0003_guardrail_trips",
                "0004_eval_runs",
                "0005_eval_runs_decision",
                "0006_guardrail_trips_chat_id",
                "0007_procrastinate_queue",
                "0008_corpus_lockfiles",
                "0009_upstream_observations",
                "0010_documents_opinions",
            ],
        )

    def test_applied_versions_are_skipped_and_names_are_lexical(self) -> None:
        server = FreshServer()
        server.versions.append("0001_audit_log")
        host = FakeHost(server, {**SECRETS, **MIGRATIONS})
        report = converge(host, RENDERED, root=ROOT)
        self.assertEqual(
            report.applied_migrations,
            (
                "0002_metrics_reader",
                "0003_guardrail_trips",
                "0004_eval_runs",
                "0005_eval_runs_decision",
                "0006_guardrail_trips_chat_id",
                "0007_procrastinate_queue",
                "0008_corpus_lockfiles",
                "0009_upstream_observations",
                "0010_documents_opinions",
                "0011_second",
                "0015_search_turns",
                "0017_index_generations",
                "0018_chunk_embeddings",
                "0019_known_overruled",
                "0021_dupe_clusters",
                "0023_generation_documents",
                "0024_eval_runs_engine_conditions",
                "0025_opinions_case_name",
                "0026_eval_runs_gated_cases",
                "0027_stage_counts",
                "0028_walk_pipeline",
                "0029_documents_illegible",
                "0030_generation_gold",
                "0032_chunk_embeddings_header",
                "0033_turn_reader",
                "0034_turn_log",
                "0035_session_reader",
                "0036_turn_reader_sections",
                "0037_turn_reader_chunks",
                "0038_opinions_author",
                "0039_turn_reader_treatment",
                "0040_opinions_en_banc",
                "0041_section_authors",
                "0042_citation_signals_actor",
                "0043_panel_grades",
                "0044_eval_runs_cross_judge_kind",
                "0045_panel_grades_checks",
                "0046_kept_turns",
                "0047_panel_grades_second_reader",
                "0048_kept_turns_review",
                "0049_kept_turns_exits",
                "0050_eval_results_support",
                "0051_eval_runs_self_agreement_kind",
                "0052_kept_turns_metrics_columns",
                "0053_panel_claims",
                "0054_opinions_citation_count",
                "0055_opinions_date_contradicted",
                "0056_section_authors_cased",
                "0057_dupe_later_copies",
                "0058_opinions_case_index",
                "0059_turn_reader_turn_log",
                "0060_upload_documents",
                "0061_upload_parse_reasons",
                "0062_matters_generation",
                "0063_upload_type_refusals",
                "0064_sibling_reader",
                "0065_matter_bindings",
                "0066_sheet_rows",
                "0067_search_room",
                "0068_operational_partition_drop",
                "0069_kept_turns_review_columns",
                "0070_turn_log_failure_cause",
                "0071_section_forms",
                "0072_owui_files",
                "0073_binding_learned",
                "0074_opinions_caption_family_names",
                "0075_build_holds",
                "0076_pdf_pages",
                "0077_document_members",
                "0078_binding_reopen",
                "0079_keeping_switches",
                "0080_upload_deadline_hits",
                "0081_layout_sections",
                "0082_binding_fill",
                "0083_matter_owners",
                "0084_case_law_only_rows",
                "0085_owui_file_names",
                "0086_citation_picks",
                "0087_session_bindings",
                "0088_search_room_readers",
                "0089_document_citations",
                "0090_word_paragraphs",
                "0091_member_bindings",
                "0092_grafana_reader",
                "0093_grafana_reader_matter_owners",
                "0094_grafana_reader_upload_deadline_hits",
                "0095_grafana_reader_search_room",
                "0096_matter_regroup",
                "0097_slide_anchors",
                "0098_session_ends",
                "0099_text_encodings",
                "0100_matter_imports",
                "0101_document_file_types",
                "0102_opinions_reporter_cites_index",
                "0103_opinions_case_digits_index",
                "0104_transcript_times",
                "0105_matter_holds",
                "0106_matter_ready_counts",
                "0107_document_removal",
                "0108_document_properties",
                "0109_matter_asserted_citations",
                "0110_matter_claims",
            ),
        )

    def test_missing_migrations_directory_refuses(self) -> None:
        report = converge(FakeHost(FreshServer(), SECRETS), RENDERED, root=ROOT)
        self.assertFalse(report.ok)
        self.assertIn("migrations", report.problem or "")


def frontend_host(*replies: str | int | Exception) -> FakeHost:
    answers = iter(replies)

    def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return subprocess.CompletedProcess(list(command), answer, "invented row text", "invented diagnostic text")
        return ok(command, answer)

    return FakeHost(respond, {})


class OwuiReaderConvergence(unittest.TestCase):
    NOLOGIN = f"ALTER ROLE {OWUI_READER_ROLE} NOLOGIN;\n"

    def assert_refusal(self, result: str | report.Problem, expected: str, *, service: str = "open-webui") -> None:
        self.assertIsInstance(result, report.Problem)
        assert isinstance(result, report.Problem)
        self.assertIn(expected, result.problem)
        self.assertEqual(result.fix, logs_fix(RENDERED, service))
        self.assertNotIn("invented row text", result.problem)
        self.assertNotIn("invented diagnostic text", result.problem)

    def assert_login_taken_and_sessions_ended(self, host: FakeHost, *, login_tried: bool = False) -> None:
        # A member of the claims definer keeps file.meta unless the fence goes before the login.
        self.assertEqual(host.calls[-3], (psql("postgres", "openwebui", *STATEMENT), _claims_revoke_sql()))
        (disable_argv, disable_sql), (end_argv, end_sql) = host.calls[-2:]
        self.assertEqual((disable_argv, disable_sql), (psql("postgres", "openwebui", *STATEMENT), self.NOLOGIN))
        self.assertEqual(end_argv, psql("postgres", "openwebui", "-tA", *STATEMENT))
        self.assertIn(f"usename = '{OWUI_READER_ROLE}'", end_sql or "")
        self.assertIn("pg_catalog.pg_terminate_backend(pid, ", end_sql or "")
        logins = [sql for _, sql in host.calls].count(f"ALTER ROLE {OWUI_READER_ROLE} LOGIN;\n")
        self.assertEqual(logins, int(login_tried))

    def test_catalog_grants_read_only_readback_and_login_in_order(self) -> None:
        host = frontend_host(*([""] * 8))
        result = converge_owui_reader(host, RENDERED)
        self.assertEqual(result, "frontend reader grants are current")
        query = psql("postgres", "openwebui", "-tA", *STATEMENT)
        statement = psql("postgres", "openwebui", *STATEMENT)
        self.assertEqual([argv for argv, _ in host.calls], [query, statement, statement, *([query] * 4), statement])
        catalog, grants, settings, privileges, functions, definer, function, login = (sql or "" for _, sql in host.calls)

        # The expected catalog and privilege list, as well as the GRANTs,
        # come from the same column definitions the reader's statements use.
        expected_grants = [
            "BEGIN;", f"REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM {OWUI_READER_ROLE};",
            f"REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM {OWUI_READER_ROLE};",
            f"REVOKE CREATE ON SCHEMA public FROM {OWUI_READER_ROLE};",
            f"REVOKE CREATE, TEMPORARY ON DATABASE openwebui FROM {OWUI_READER_ROLE};",
        ]
        for table, columns in owuitables.TABLE_COLUMNS.items():
            for column in columns:
                expected = f"('{table}', '{column.name}', '{column.data_type}')"
                self.assertIn(expected, catalog)
                self.assertIn(expected, privileges)
            names = ", ".join(column.name for column in columns)
            expected_grants.append(f"GRANT SELECT ({names}) ON TABLE {table} TO {OWUI_READER_ROLE};")
        for table, name, kind in owuiclaims.BASE_TABLE_COLUMNS:
            expected = f"('{table}', '{name}', '{kind}')"
            self.assertIn(expected, catalog)
            if not any(item.name == name for item in owuitables.TABLE_COLUMNS.get(table, ())):
                self.assertNotIn(expected, privileges)
        schema = owuitables.CLAIMS_SCHEMA
        roles = f"{owuiclaims.DEFINER}, {OWUI_READER_ROLE}"
        self.assertEqual(grants.splitlines(), [
            *expected_grants,
            *_claims_revoke_sql().splitlines(),
            f"CREATE SCHEMA IF NOT EXISTS {schema} AUTHORIZATION postgres;",
            f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC, {roles};",
            f"REVOKE ALL ON ALL TABLES IN SCHEMA {schema} FROM {roles};",
            f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {schema} FROM {roles};",
            f"REVOKE ALL ON ALL ROUTINES IN SCHEMA {schema} FROM {roles};",
            f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {owuiclaims.DEFINER};",
            f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {owuiclaims.DEFINER};",
            f"REVOKE ALL ON ALL ROUTINES IN SCHEMA public FROM {owuiclaims.DEFINER};",
            f"REVOKE ALL ON SCHEMA public FROM {owuiclaims.DEFINER};",
            f"REVOKE CREATE, TEMPORARY ON DATABASE openwebui FROM {owuiclaims.DEFINER};",
            f"GRANT USAGE ON SCHEMA public TO {owuiclaims.DEFINER};",
            *owuiclaims.GRANT_SQL.splitlines(), *owuiclaims.DEFINITION.splitlines(),
            f"GRANT EXECUTE ON FUNCTION {owuitables.CLAIMS_SIGNATURE} TO {owuiclaims.DEFINER};",
            "COMMIT;",
        ])
        self.assertIn("information_schema.columns", catalog)
        self.assertIn("t.table_type = 'BASE TABLE'", catalog)
        self.assertIn("c.data_type = e.data_type", catalog)
        for marker in owuitables.SOFT_DELETE_MARKERS:
            self.assertIn(f"'{marker}'", catalog)
        self.assertEqual(settings.splitlines(), [
            "BEGIN;",
            f"ALTER ROLE {OWUI_READER_ROLE} SET default_transaction_read_only = on;",
            f"ALTER ROLE {OWUI_READER_ROLE} SET statement_timeout = '{OWUI_READER_STATEMENT_TIMEOUT_SECONDS}s';",
            f"ALTER ROLE {OWUI_READER_ROLE} SET idle_in_transaction_session_timeout = '{OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS}s';",
            f"ALTER ROLE {OWUI_READER_ROLE} SET transaction_timeout = '{OWUI_READER_TRANSACTION_TIMEOUT_SECONDS}s';",
            "COMMIT;",
        ])
        self.assertIn("SELECT table_name, column_name FROM expected EXCEPT SELECT * FROM readable", privileges)
        self.assertIn("SELECT * FROM readable EXCEPT SELECT table_name, column_name FROM expected", privileges)
        self.assertIn("n.nspname = 'public'", privileges)
        self.assertIn(f"has_table_privilege('{OWUI_READER_ROLE}'", privileges)
        self.assertIn(f"has_column_privilege('{OWUI_READER_ROLE}'", privileges)
        self.assertIn("SELECT WITH GRANT OPTION", privileges)
        self.assertIn(f"has_function_privilege('{OWUI_READER_ROLE}'", privileges)
        self.assertIn(f"has_sequence_privilege('{OWUI_READER_ROLE}', oid, 'USAGE, SELECT, UPDATE')", privileges)
        self.assertIn(f"has_schema_privilege('{OWUI_READER_ROLE}', n.oid, 'CREATE')", privileges)
        self.assertIn(
            f"has_database_privilege('{OWUI_READER_ROLE}', pg_catalog.current_database(), 'CREATE, TEMPORARY')",
            privileges,
        )
        for constructor in _LARGE_OBJECT_CONSTRUCTORS:
            self.assertIn(f"('{constructor}')", privileges)
        self.assertIn("('usage', 'public')", functions)
        self.assertIn(f"('usage', '{schema}')", functions)
        self.assertIn(f"('function', '{owuitables.CLAIMS_SIGNATURE}')", functions)
        self.assertIn("nspname !~ '^pg_' AND nspname <> 'information_schema'", functions)
        self.assertIn(f"has_schema_privilege('{OWUI_READER_ROLE}', oid, 'USAGE')", functions)
        self.assertIn(f"has_function_privilege('{OWUI_READER_ROLE}', p.oid, 'EXECUTE')", functions)
        self.assertIn("oidvectortypes(p.proargtypes)", functions)
        self.assertEqual(functions.count("EXCEPT"), 2)
        self.assertIn(f"rolname = '{owuiclaims.DEFINER}'", definer)
        self.assertIn("('login', 'false')", definer)
        self.assertIn("('usage', 'public')", definer)
        self.assertNotIn(owuitables.CLAIMS_SIGNATURE, definer)
        for grant in owuiclaims.DEFINER_REACH.columns:
            for name in grant.columns:
                self.assertIn(f"('{grant.privilege}', '{grant.table}.{name}')", definer)
        self.assertIn("pg_auth_members", definer)
        self.assertEqual(definer.count("EXCEPT"), 2)
        self.assertIn(f"to_regprocedure('{owuitables.CLAIMS_SIGNATURE}')", function)
        properties = owuiclaims.FUNCTION_PROPERTIES
        for value in (properties.owner, properties.language, *properties.settings, *properties.execute):
            self.assertIn(f"'{value}'", function)
        self.assertIn(f"f.prosecdef = {properties.security_definer}", function)
        self.assertIn(f"f.provolatile = '{owuiclaims.VOLATILITY[0].lower()}'", function)
        self.assertIn("pg_get_userbyid(n.nspowner) = 'postgres'", function)
        self.assertIn("aclexplode(", function)
        self.assertIn("is_grantable", function)
        self.assertEqual(login, f"ALTER ROLE {OWUI_READER_ROLE} LOGIN;\n")

    def test_catalog_refusal_changes_only_login(self) -> None:
        table, columns = next(iter(owuitables.TABLE_COLUMNS.items()))
        names = [f"{table}.{column}" for column in (columns[0].name, columns[-1].name, *owuitables.SOFT_DELETE_MARKERS)]
        names.extend(f"{source}.{column}" for source, column, _ in owuiclaims.BASE_TABLE_COLUMNS)
        for name in names:
            with self.subTest(name=name):
                host = frontend_host(f"{name}\n", "", "", "0")
                result = converge_owui_reader(host, RENDERED)
                self.assert_refusal(result, name)
                self.assertEqual(len(host.calls), 4)
                self.assert_login_taken_and_sessions_ended(host)
                self.assertNotIn("GRANT", host.calls[0][1] or "")

    def test_readback_refusal_takes_login_away(self) -> None:
        for name in (
            next(iter(owuitables.TABLE_COLUMNS)), "public.fixture_other", "public.fixture_sequence",
            "schema public", "database openwebui", "pg_catalog.lo_create(oid)",
        ):
            with self.subTest(name=name):
                host = frontend_host("", "", "", f"{name}\n", "", "", "0")
                result = converge_owui_reader(host, RENDERED)
                self.assert_refusal(result, name)
                self.assertEqual(len(host.calls), 7)
                self.assert_login_taken_and_sessions_ended(host)

    def test_each_claim_readback_difference_closes_the_reader(self) -> None:
        for step, (label, difference) in enumerate((
            ("reader functions and schemas", "function|fixture.extra()"),
            ("claims definer privileges", "member|fixture_member"),
            ("claims function properties", "function grant option"),
        ), start=4):
            with self.subTest(label=label):
                host = frontend_host(*([""] * step), difference, "", "", "0")
                result = converge_owui_reader(host, RENDERED)
                self.assert_refusal(result, f"{label} differ at {difference}")
                self.assertEqual(len(host.calls), step + 4)
                self.assert_login_taken_and_sessions_ended(host)

    def test_every_failed_call_refuses_and_disables_login_without_diagnostics(self) -> None:
        for step, action in enumerate((
            "frontend catalog query", "converge frontend reader grants", "set frontend reader defaults",
            "frontend privilege query", "frontend reader function query", "frontend claims definer privileges",
            "frontend claims function query", "enable frontend reader login",
        )):
            for failure in (1, 127, OSError("invented diagnostic text"), subprocess.SubprocessError("invented diagnostic text")):
                with self.subTest(step=step, failure=type(failure).__name__):
                    host = frontend_host(*([""] * step), failure, "", "", "0")
                    result = converge_owui_reader(host, RENDERED)
                    self.assert_refusal(result, action, service="postgres")
                    self.assertEqual(len(host.calls), step + 4)
                    self.assert_login_taken_and_sessions_ended(host, login_tried=step == 7)

    def test_failed_login_removal_still_ends_sessions_and_is_reported(self) -> None:
        host = frontend_host(1, "", 127, "0")
        result = converge_owui_reader(host, RENDERED)
        self.assert_refusal(result, "disable frontend reader login failed: exit 127", service="postgres")
        self.assertEqual(len(host.calls), 4)
        self.assert_login_taken_and_sessions_ended(host)

    def test_a_session_left_open_or_an_unread_end_is_reported(self) -> None:
        for answer, expected in (
            ("1", "a frontend reader session did not end"), (2, "end frontend reader sessions failed: exit 2"),
        ):
            with self.subTest(answer=answer):
                host = frontend_host("public.chat.id\n", "", "", answer)
                result = converge_owui_reader(host, RENDERED)
                self.assertIsInstance(result, report.Problem)
                assert isinstance(result, report.Problem)
                self.assertIn("public.chat.id", result.problem)
                self.assertIn(expected, result.problem)
                self.assertNotIn("invented", result.problem)
                # The catalog's fix keeps its frontend logs, joined by the
                # database server's for the follow-up that went wrong.
                self.assertEqual(result.fix, f"{logs_fix(RENDERED, 'open-webui')}; {logs_fix(RENDERED, 'postgres')}")
                self.assert_login_taken_and_sessions_ended(host)

    def test_a_session_that_left_on_its_own_is_not_reported(self) -> None:
        # The terminate call answers false for a session already gone; only
        # the fresh count of survivors decides.
        host = frontend_host("public.chat.id\n", "", "", "1\n0")
        result = converge_owui_reader(host, RENDERED)
        self.assert_refusal(result, "public.chat.id")
        self.assertNotIn("did not end", result.problem if isinstance(result, report.Problem) else "")
        (_, end_sql) = host.calls[-1]
        self.assertIn("count(pg_catalog.pg_terminate_backend(pid, ", end_sql or "")
        self.assertEqual((end_sql or "").count("FROM pg_catalog.pg_stat_activity"), 2)

    def test_claims_fence_revokes_function_grants_and_memberships_of_both_roles(self) -> None:
        fence = _claims_revoke_sql()
        self.assertIn(f"pg_catalog.to_regprocedure('{owuitables.CLAIMS_SIGNATURE}')", fence)
        self.assertIn(f"IN ('{owuiclaims.DEFINER}', '{OWUI_READER_ROLE}')", fence)
        self.assertIn("'REVOKE ALL ON FUNCTION %s FROM %s CASCADE'", fence)
        self.assertIn("'REVOKE %I FROM %I GRANTED BY %I CASCADE'", fence)
        self.assertNotIn(owuiowner.SIGNATURE, fence)

    def test_a_failed_claims_fence_still_closes_the_reader_and_is_reported(self) -> None:
        host = frontend_host("public.chat.id\n", 3, "", "0")
        result = converge_owui_reader(host, RENDERED)
        assert isinstance(result, report.Problem)
        self.assertIn("public.chat.id", result.problem)
        self.assertIn("revoke frontend claims grants failed: exit 3", result.problem)
        self.assertNotIn("invented", result.problem)
        self.assertEqual(result.fix, f"{logs_fix(RENDERED, 'open-webui')}; {logs_fix(RENDERED, 'postgres')}")
        self.assertEqual(len(host.calls), 4)
        self.assert_login_taken_and_sessions_ended(host)


class OwuiOwnerConvergence(unittest.TestCase):
    def test_grants_transaction_opens_with_revoke(self) -> None:
        host = frontend_host(*([""] * 7))
        self.assertIsInstance(converge_owui_owner_change(host, RENDERED), str)
        grants = host.calls[1][1] or ""
        self.assertTrue(grants.startswith(f"BEGIN;\n{_owner_revoke_sql()}CREATE SCHEMA"))

    def test_refusal_revokes_before_nologin_even_if_the_revoke_fails(self) -> None:
        host = frontend_host("fixture catalog difference", 7, "", "0")
        result = converge_owui_owner_change(host, RENDERED)
        assert isinstance(result, report.Problem)
        self.assertIn("fixture catalog difference", result.problem)
        self.assertIn("revoke frontend owner change grants failed: exit 7", result.problem)
        self.assert_closed(host)

    def test_catalog_transaction_defaults_three_readbacks_then_login(self) -> None:
        host = frontend_host(*([""] * 7))
        self.assertEqual(converge_owui_owner_change(host, RENDERED), "frontend owner change is current")
        statement = psql("postgres", "openwebui", *STATEMENT)
        query = psql("postgres", "openwebui", *QUERY, *STATEMENT)
        self.assertEqual([argv for argv, _ in host.calls], [query, statement, statement, query, query, query, statement])
        catalog, grants, defaults, caller, definer, function, login = [sql or "" for _, sql in host.calls]
        for table, column, kind in owuiowner.BASE_TABLE_COLUMNS:
            self.assertIn(f"('{table}', '{column}', '{kind}')", catalog)
        self.assertIn("BASE TABLE", catalog)
        self.assertIn("NOT t.tgisinternal", catalog)
        for table in owuiowner.NO_USER_TRIGGERS:
            self.assertIn(f"'{table}'", catalog)
        roles = ", ".join(OWNER_ROLES)
        self.assertEqual(grants.splitlines(), [
            "BEGIN;",
            *_owner_revoke_sql().splitlines(),
            f"CREATE SCHEMA IF NOT EXISTS {owuiowner.SCHEMA} AUTHORIZATION postgres;",
            f"REVOKE ALL ON SCHEMA {owuiowner.SCHEMA} FROM PUBLIC, {roles};",
            f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {roles};",
            f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {roles};",
            f"REVOKE CREATE ON SCHEMA public FROM {roles};",
            f"REVOKE CREATE, TEMPORARY ON DATABASE openwebui FROM {roles};",
            *owuiowner.GRANT_SQL.splitlines(), *owuiowner.DEFINITION.splitlines(), "COMMIT;",
        ])
        for setting, seconds in (
            ("statement_timeout", OWUI_READER_STATEMENT_TIMEOUT_SECONDS),
            ("lock_timeout", OWUI_READER_STATEMENT_TIMEOUT_SECONDS),
            ("idle_in_transaction_session_timeout", OWUI_READER_IDLE_TRANSACTION_TIMEOUT_SECONDS),
            ("transaction_timeout", OWUI_READER_TRANSACTION_TIMEOUT_SECONDS),
        ):
            self.assertIn(f"ALTER ROLE {owuiowner.CALLER} SET {setting} = '{seconds}s';", defaults)
        for role, reach, sql in (
            (owuiowner.CALLER, owuiowner.CALLER_REACH, caller),
            (owuiowner.DEFINER, owuiowner.DEFINER_REACH, definer),
        ):
            with self.subTest(role=role):
                self.assertIn(f"rolname = '{role}'", sql)
                if reach.login is None:
                    self.assertNotIn("('login', ", sql)
                    self.assertIn("rolcanlogin::text FROM target WHERE False", sql)
                else:
                    self.assertIn(f"('login', '{str(reach.login).lower()}')", sql)
                    self.assertIn("rolcanlogin::text FROM target WHERE True", sql)
                for name in reach.connect | reach.schema_usage | reach.functions:
                    self.assertIn(f"'{name}'", sql)
                for grant in reach.columns:
                    for column in grant.columns:
                        self.assertIn(f"('{grant.privilege}', '{grant.table}.{column}')", sql)
                for check in ("database", "schema", "function", "table", "column", "sequence"):
                    self.assertIn(f"has_{check}_privilege('{role}'", sql)
                for constructor in _LARGE_OBJECT_CONSTRUCTORS:
                    self.assertIn(constructor, sql)
                for catalog_name in ("pg_auth_members", "pg_default_acl", "rolcanlogin", "rolsuper", "rolbypassrls"):
                    self.assertIn(catalog_name, sql)
                self.assertEqual(sql.count("EXCEPT"), 2)
        self.assertNotIn(owuiowner.SIGNATURE, definer)
        self.assertNotIn("WITH GRANT OPTION', 'public.", caller)
        properties = owuiowner.FUNCTION_PROPERTIES
        self.assertIn(f"to_regprocedure('{owuiowner.SIGNATURE}')", function)
        self.assertNotIn("provolatile", function)
        for value in (properties.owner, properties.language, *properties.settings, *properties.execute, *properties.grantable):
            self.assertIn(f"'{value}'", function)
        self.assertIn(f"f.prosecdef = {properties.security_definer}", function)
        self.assertIn("aclexplode(", function)
        self.assertIn("coalesce(f.proacl, pg_catalog.acldefault('f', f.proowner))", function)
        self.assertIn("is_grantable", function)
        self.assertEqual(login, f"ALTER ROLE {owuiowner.CALLER} LOGIN;\n")

    def assert_closed(self, host: FakeHost) -> None:
        self.assertEqual(host.calls[-3], (psql("postgres", "openwebui", *STATEMENT), _owner_revoke_sql()))
        self.assertEqual(host.calls[-2], (
            psql("postgres", "openwebui", *STATEMENT), f"ALTER ROLE {owuiowner.CALLER} NOLOGIN;\n",
        ))
        end = host.calls[-1][1] or ""
        self.assertIn(f"usename = '{owuiowner.CALLER}'", end)
        self.assertIn("pg_terminate_backend", end)
        self.assertNotIn(owuiowner.DEFINER, end)

    def test_catalog_and_each_readback_difference_close_the_caller(self) -> None:
        for step, difference in (
            (0, "public.knowledge.user_id"), (0, "public.knowledge trigger"),
            (3, "fixture caller reach"), (4, "fixture definer reach"), (5, "fixture function access"),
        ):
            with self.subTest(step=step, difference=difference):
                host = frontend_host(*([""] * step), difference, "", "", "0")
                result = converge_owui_owner_change(host, RENDERED)
                assert isinstance(result, report.Problem)
                self.assertIn(difference, result.problem)
                self.assertEqual(result.fix, logs_fix(RENDERED, "open-webui" if step == 0 else "postgres"))
                self.assertEqual(len(host.calls), step + 4)
                self.assert_closed(host)

    def test_failed_statement_at_each_step_closes_the_caller(self) -> None:
        for step in range(7):
            for failure in (7, OSError("invented detail"), subprocess.TimeoutExpired("invented command", 1)):
                with self.subTest(step=step, failure=failure):
                    host = frontend_host(*([""] * step), failure, "", "", "0")
                    result = converge_owui_owner_change(host, RENDERED)
                    assert isinstance(result, report.Problem)
                    self.assertEqual(result.fix, logs_fix(RENDERED, "postgres"))
                    self.assertNotIn("invented", result.problem)
                    self.assertIn("exit 7" if isinstance(failure, int) else type(failure).__name__, result.problem)
                    self.assertEqual(len(host.calls), step + 4)
                    self.assert_closed(host)

    def test_close_before_and_after_role_creation(self) -> None:
        absent = frontend_host("f\n")
        self.assertIsInstance(close_owui_owner_change(absent, RENDERED), str)
        self.assertEqual(len(absent.calls), 1)
        self.assertIn("FROM pg_roles", absent.calls[0][1] or "")
        self.assertIn(f"rolname = '{owuiowner.CALLER}'", absent.calls[0][1] or "")
        present = frontend_host("t", "", "", "1\n0")
        self.assertIsInstance(close_owui_owner_change(present, RENDERED), str)
        self.assert_closed(present)

    def test_close_refuses_query_failure_disabled_login_failure_or_survivors(self) -> None:
        for replies in (
            (1,), ("",), ("f\nt",), ("t", 1, "", "0"), ("t", "", 1, "0"),
            ("t", "", "", "1"), ("t", "", "", ""), ("t", "", "", 2),
        ):
            with self.subTest(replies=replies):
                host = frontend_host(*replies)
                result = close_owui_owner_change(host, RENDERED)
                assert isinstance(result, report.Problem)
                self.assertEqual(result.fix, logs_fix(RENDERED, "postgres"))
                self.assertEqual(len(host.calls), len(replies))

    def test_stores_refuses_before_grants_and_migrations_if_a_session_survives(self) -> None:
        for role in FENCED_ROLES:
            with self.subTest(role=role):
                server = FreshServer()

                def respond(
                    command: tuple[str, ...], stdin: str | None, *, role: str = role, server: FreshServer = server,
                ) -> subprocess.CompletedProcess[str]:
                    if "pg_terminate_backend" in (stdin or "") and f"usename = '{role}'" in (stdin or ""):
                        return ok(command, "1\n1")
                    return server(command, stdin)

                host = FakeHost(respond, {**SECRETS, **MIGRATIONS})
                result = converge(host, RENDERED, root=ROOT)
                self.assertFalse(result.ok)
                self.assertIn(role, result.problem or "")
                self.assertEqual(result.fix, logs_fix(RENDERED, "postgres"))
                self.assertNotIn(OWUI_CONNECT_GRANT, [sql for _, sql in host.calls])
                self.assertEqual(result.applied_migrations, ())

    def test_stores_closes_both_roles_and_reports_both_when_the_revoke_fails(self) -> None:
        server = FreshServer()

        def respond(command: tuple[str, ...], stdin: str | None) -> subprocess.CompletedProcess[str]:
            if stdin == _owner_revoke_sql():
                return subprocess.CompletedProcess(command, 3, "", "")
            if "pg_terminate_backend" in (stdin or "") and f"usename = '{owuiowner.CALLER}'" in (stdin or ""):
                return ok(command, "1\n1")
            return server(command, stdin)

        host = FakeHost(respond, {**SECRETS, **MIGRATIONS})
        result = converge(host, RENDERED, root=ROOT)
        self.assertFalse(result.ok)
        self.assertIn("revoke frontend owner change grants failed", result.problem or "")
        self.assertIn(owuiowner.CALLER, result.problem or "")
        statements = [sql for _, sql in host.calls]
        for role in OWNER_ROLES:
            self.assertIn(f"ALTER ROLE {role} NOLOGIN;\n", statements)
        self.assertLess(statements.index(_owner_revoke_sql()), statements.index(f"ALTER ROLE {owuiowner.CALLER} NOLOGIN;\n"))
        self.assertEqual(result.fix, logs_fix(RENDERED, "postgres"))
        self.assertNotIn(OWUI_CONNECT_GRANT, statements)
        self.assertEqual(result.applied_migrations, ())


class Migration0001(unittest.TestCase):
    def test_the_committed_migration_upholds_the_audit_contract(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0001_audit_log.sql"]
        self.assertIn("PARTITION BY RANGE (at)", text)
        self.assertIn("SECURITY DEFINER", text)
        self.assertIn("SET search_path = pg_catalog, public", text)
        self.assertIn("CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.audit_log", text)
        self.assertIn("GRANT INSERT ON TABLE audit_log TO gideon_audit", text)
        self.assertNotIn("GRANT SELECT", text)
        self.assertNotIn("schema_migrations", text)

    def test_audit_role_can_only_insert_audit_log_across_all_migrations(self) -> None:
        audit_table = r"(?:PUBLIC\s*\.\s*)?AUDIT_LOG"
        grant = re.compile(r"\bGRANT ([^;]+?) ON (?:TABLE )?([^;]+?) TO ([^;]+);")
        ownership = re.compile(rf"\bALTER TABLE (?:IF EXISTS )?(?:ONLY )?{audit_table} OWNER TO GIDEON_AUDIT\s*;")
        schema_grant = "ALL TABLES IN SCHEMA "
        has_insert = False
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            with self.subTest(migration=path.name):
                text = path.read_text(encoding="utf-8")
                text = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
                sql = " ".join(text.replace('"', "").upper().split())
                self.assertNotRegex(sql, ownership, "Fix: keep the audit role from owning audit_log.")
                for privileges, targets, grantees in grant.findall(sql):
                    recipients = re.split(r" WITH GRANT OPTION| GRANTED BY ", grantees, maxsplit=1)[0]
                    roles = {role.strip() for role in recipients.split(",")}
                    if roles.isdisjoint({"GIDEON_AUDIT", "PUBLIC"}):
                        continue
                    if targets.startswith(schema_grant):
                        applies = "PUBLIC" in {schema.strip() for schema in targets.removeprefix(schema_grant).split(",")}
                    else:
                        applies = any(re.fullmatch(audit_table, table.strip()) for table in targets.split(","))
                    if applies:
                        self.assertEqual(privileges, "INSERT", "Fix: grant the audit role only INSERT on audit_log.")
                        has_insert = has_insert or "GIDEON_AUDIT" in roles
        self.assertTrue(has_insert, "Fix: grant INSERT on audit_log to gideon_audit.")


class Migration0002(unittest.TestCase):
    def test_metrics_reader_is_read_only_and_uses_the_runner_version_row(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0002_metrics_reader.sql"]
        self.assertIn("GRANT USAGE ON SCHEMA public TO gideon_ro_metrics;", text)
        self.assertIn("GRANT SELECT ON TABLE audit_log TO gideon_ro_metrics;", text)
        self.assertNotIn("GRANT pg_monitor", text)
        self.assertNotIn("INSERT", text)
        self.assertNotIn("schema_migrations", text)


class Migration0003(unittest.TestCase):
    def test_guardrail_trips_is_append_only_and_partitioned(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0003_guardrail_trips.sql"]
        self.assertIn("PARTITION BY RANGE (at)", text)
        self.assertIn("SECURITY DEFINER", text)
        self.assertIn("SET search_path = pg_catalog, public", text)
        self.assertIn("CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.guardrail_trips", text)
        self.assertIn("GRANT INSERT ON TABLE guardrail_trips TO gideon_audit", text)
        self.assertIn("GRANT SELECT ON TABLE guardrail_trips TO gideon_ro_metrics", text)
        self.assertIn("CHECK (source IN ('user', 'eval'))", text)
        self.assertNotIn("GRANT UPDATE", text)
        self.assertNotIn("GRANT DELETE", text)
        self.assertNotIn("schema_migrations", text)


class Migration0004(unittest.TestCase):
    def test_eval_tables_are_partitioned_and_append_only(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0004_eval_runs.sql"]
        self.assertIn("CREATE TABLE eval_runs", text)
        self.assertIn("PARTITION BY RANGE (started_at)", text)
        self.assertIn("PRIMARY KEY (run_id, started_at)", text)
        self.assertIn("CREATE TABLE eval_results", text)
        self.assertIn("PARTITION BY RANGE (run_started_at)", text)
        self.assertIn("PRIMARY KEY (run_id, case_id, repeat, run_started_at)", text)
        self.assertIn("CHECK (stack IN ('production', 'ci'))", text)
        self.assertIn("'smoke', 'nightly', 'weekly-off', 'decision'", text)
        self.assertIn("'candidate', 'engine-verify', 'manual'", text)
        self.assertEqual(text.count("CHECK (verdict IN ('pass', 'fail'))"), 2)
        self.assertIn("repeats integer NOT NULL CHECK (repeats >= 1)", text)
        self.assertIn("repeat integer NOT NULL CHECK (repeat >= 1)", text)
        self.assertIn("overrides jsonb NOT NULL DEFAULT '{}'::jsonb", text)

    def test_partition_functions_are_hardened_and_grants_are_minimal(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0004_eval_runs.sql"]
        self.assertEqual(text.count("SECURITY DEFINER"), 2)
        self.assertEqual(text.count("SET search_path = pg_catalog, public"), 2)
        self.assertIn("public.%I PARTITION OF public.eval_runs", text)
        self.assertIn("public.%I PARTITION OF public.eval_results", text)
        self.assertEqual(text.count("to_char(month_start, 'YYYYMM')"), 2)
        self.assertIn("ALTER FUNCTION eval_runs_ensure_partition(timestamptz) OWNER TO gideon;", text)
        self.assertIn("ALTER FUNCTION eval_results_ensure_partition(timestamptz) OWNER TO gideon;", text)
        self.assertEqual(text.count("REVOKE ALL ON FUNCTION"), 2)
        self.assertEqual(text.count("GRANT EXECUTE ON FUNCTION"), 2)
        self.assertIn("GRANT USAGE ON SCHEMA public TO gideon_eval;", text)
        self.assertIn("GRANT INSERT ON TABLE eval_runs TO gideon_eval;", text)
        self.assertIn("GRANT INSERT ON TABLE eval_results TO gideon_eval;", text)
        self.assertIn("GRANT SELECT ON TABLE eval_runs TO gideon_ro_metrics;", text)
        self.assertIn("GRANT SELECT ON TABLE eval_results TO gideon_ro_metrics;", text)
        self.assertNotIn("GRANT UPDATE", text)
        self.assertNotIn("GRANT DELETE", text)
        self.assertNotIn("GRANT SELECT ON TABLE eval_runs TO gideon_eval", text)
        self.assertNotIn("GRANT SELECT ON TABLE eval_results TO gideon_eval", text)
        self.assertNotIn("REFERENCES", text)
        self.assertNotIn("schema_migrations", text)


class Migration0005(unittest.TestCase):
    def test_decision_columns_keep_existing_runs_and_allow_no_decision(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0005_eval_runs_decision.sql"]
        self.assertIn("ALTER TABLE eval_runs", text)
        self.assertIn("ADD COLUMN forced boolean NOT NULL DEFAULT false", text)
        self.assertIn("ADD COLUMN partial boolean NOT NULL DEFAULT false", text)
        self.assertIn("ADD COLUMN decision jsonb", text)


class Migration0007(unittest.TestCase):
    def test_worker_grants_are_exact_and_keep_finished_jobs(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0007_procrastinate_queue.sql"]
        expected = (
            "GRANT USAGE ON SCHEMA public TO gideon_worker;",
            "GRANT SELECT, INSERT, UPDATE ON TABLE procrastinate_jobs TO gideon_worker;",
            "GRANT INSERT ON TABLE procrastinate_events TO gideon_worker;",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE procrastinate_workers TO gideon_worker;",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE procrastinate_periodic_defers TO gideon_worker;",
            "GRANT USAGE ON SEQUENCE procrastinate_jobs_id_seq TO gideon_worker;",
            "GRANT USAGE ON SEQUENCE procrastinate_events_id_seq TO gideon_worker;",
            "GRANT USAGE ON SEQUENCE procrastinate_periodic_defers_id_seq TO gideon_worker;",
        )
        self.assertEqual(
            tuple(line for line in text.splitlines() if line.startswith("GRANT ")),
            expected,
            "Fix: restore the worker's reviewed table and sequence grants.",
        )
        jobs_grant = re.search(r"^GRANT .+ ON TABLE procrastinate_jobs TO gideon_worker;$", text, re.M)
        self.assertIsNotNone(jobs_grant, "Fix: restore the worker's jobs-table grant.")
        assert jobs_grant is not None
        self.assertNotIn(
            "DELETE", jobs_grant.group(),
            "Fix: keep finished jobs; remove DELETE from the jobs-table grant.",
        )
        self.assertNotIn(
            "SECURITY DEFINER", text,
            "Fix: leave queue functions as invoker functions.",
        )
        self.assertNotIn(
            "schema_migrations", text,
            "Fix: leave version bookkeeping to the migration runner.",
        )


class Migration0009(unittest.TestCase):
    def test_observations_are_append_only_and_metrics_can_read_bindings(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0009_upstream_observations.sql"]
        self.assertIn("PRIMARY KEY (source, observed_at)", text)
        self.assertIn("CHECK (outcome IN ('observed', 'unanswered'))", text)
        self.assertIn("(outcome = 'observed') = (latest_label IS NOT NULL)", text)
        self.assertIn("(outcome = 'unanswered') = (detail IS NOT NULL)", text)
        grants = tuple(line for line in text.splitlines() if line.startswith("GRANT "))
        self.assertEqual(grants, (
            "GRANT SELECT, INSERT ON TABLE upstream_observations TO gideon_worker;",
            "GRANT SELECT ON TABLE upstream_observations TO gideon_ro_metrics;",
            "GRANT SELECT ON TABLE corpus_lockfiles TO gideon_ro_metrics;",
            "GRANT SELECT ON TABLE source_snapshots TO gideon_ro_metrics;",
            "GRANT SELECT ON TABLE lockfile_sources TO gideon_ro_metrics;",
        ))
        self.assertNotIn("schema_migrations", text)


class Migration0017(unittest.TestCase):
    """Generation identity, lifecycle checks, and record access are constrained."""

    def setUp(self) -> None:
        self.text = MIGRATIONS[f"{ROOT}/migrations/0017_index_generations.sql"]

    def test_identity_and_input_checks_match_the_host_grammar(self) -> None:
        self.assertIn("CREATE TABLE index_generations", self.text)
        self.assertIn("gen_id text PRIMARY KEY", self.text)
        base_pattern = worker.GENERATION_PATTERN.removesuffix(
            rf"(?:__{worker.SAMPLE_SUFFIX})?"
        )
        self.assertIn(f"gen_id ~ '^{base_pattern}$'", self.text)
        manifest = MIGRATIONS[f"{ROOT}/migrations/0023_generation_documents.sql"]
        self.assertIn("ALTER TABLE index_generations DROP CONSTRAINT index_generations_gen_id_check;", manifest)
        self.assertIn("ALTER TABLE index_generations ADD CONSTRAINT index_generations_gen_id_check", manifest)
        self.assertIn(f"gen_id ~ '^{worker.GENERATION_PATTERN}$'", manifest)
        self.assertIn("octet_length(gen_id) < 255", manifest)
        self.assertIn("octet_length(gen_id) < 255", self.text)
        self.assertIn(
            f"embedding_space ~ '{models.EMBEDDING_SPACE_ID.pattern}'", self.text,
        )
        self.assertIn("corpus_lockfile text NOT NULL REFERENCES corpus_lockfiles(label)", self.text)
        self.assertIn("lockfiles text[] NOT NULL", self.text)
        self.assertIn("cardinality(lockfiles) > 0 AND lockfiles @> ARRAY[corpus_lockfile]", self.text)
        self.assertIn("pipeline text NOT NULL CHECK (pipeline ~ '^[0-9]+\\.[0-9]+\\.[0-9]+$')", self.text)
        self.assertIn("inputs_hash text NOT NULL CHECK (inputs_hash ~ '^[0-9a-f]{64}$')", self.text)
        self.assertIn("UNIQUE (collection, inputs_hash)", self.text)
        for column, expected in (
            ("collection", set(worker.COLLECTION_NAMES)),
            ("state", set(worker.GENERATION_STATES)),
            ("failure_reason", worker.LEXICAL_FAILURE_REASONS),
        ):
            with self.subTest(column=column):
                match = re.search(rf"CHECK \({column} IN \((.*?)\)\)", self.text, re.S)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(set(re.findall(r"'([^']+)'", match.group(1))), expected)

    def test_lifecycle_checks_and_progress_defaults(self) -> None:
        sql = " ".join(self.text.split())
        for check in (
            "CHECK ((state = 'failed') = (failure_reason IS NOT NULL))",
            "CHECK ((built_at IS NOT NULL) = ( lexical_built_at IS NOT NULL AND dense_built_at IS NOT NULL ))",
            "CHECK (promoted_at IS NULL OR state IN ('live', 'retired'))",
            "CHECK ((state = 'retired') = (retired_at IS NOT NULL))",
        ):
            with self.subTest(check=check):
                self.assertIn(check, sql)
        self.assertIn("state text NOT NULL", sql)
        self.assertIn("counts jsonb NOT NULL DEFAULT '{}'::jsonb", sql)
        self.assertIn("bytes bigint NOT NULL DEFAULT 0 CHECK (bytes >= 0)", sql)
        self.assertIn("created_at timestamptz NOT NULL DEFAULT now()", sql)
        for column in ("lexical_built_at", "dense_built_at", "built_at", "promoted_at", "retired_at"):
            self.assertIn(f"{column} timestamptz", sql)

    def test_grants_allow_progress_and_metrics_reads_without_deletion(self) -> None:
        grants = tuple(line for line in self.text.splitlines() if line.startswith("GRANT "))
        self.assertEqual(grants, (
            "GRANT SELECT, INSERT, UPDATE ON TABLE index_generations TO gideon_worker;",
            "GRANT SELECT ON TABLE index_generations TO gideon_ro_metrics;",
        ))
        self.assertNotIn("DELETE", self.text)
        self.assertNotIn("schema_migrations", self.text)
        manifest = MIGRATIONS[f"{ROOT}/migrations/0023_generation_documents.sql"]
        self.assertEqual(tuple(line for line in manifest.splitlines() if line.startswith("GRANT ")), (
            "GRANT SELECT, INSERT ON TABLE generation_documents TO gideon_worker;",
            "GRANT SELECT ON TABLE generation_documents TO gideon_ro_metrics;",
        ))
        self.assertNotIn("UPDATE", manifest)
        self.assertNotIn("DELETE", manifest)


class Migration0020(unittest.TestCase):
    """Manifest rows retain document identity and allow append-only worker writes."""

    def setUp(self) -> None:
        self.text = MIGRATIONS[f"{ROOT}/migrations/0023_generation_documents.sql"]
        self.sql = " ".join(self.text.split())

    def test_manifest_has_its_generation_key_hashes_and_write_timestamp(self) -> None:
        self.assertIn("CREATE TABLE generation_documents", self.sql)
        self.assertIn("gen_id text NOT NULL REFERENCES index_generations(gen_id)", self.sql)
        self.assertIn("PRIMARY KEY (gen_id, source_id)", self.sql)
        self.assertIn(f"source_id ~ '^{sample.SOURCE_ID_PATTERN}$'", self.sql)
        self.assertIn(f"char_length(source_id) BETWEEN 1 AND {sample.SOURCE_ID_MAX_LENGTH}", self.sql)
        for column in ("canonical_text_sha256", "doc_id"):
            self.assertIn(f"{column} text NOT NULL CHECK ({column} ~ '^[0-9a-f]{{64}}$')", self.sql)
        self.assertIn("indexed_at timestamptz NOT NULL DEFAULT now()", self.sql)
        self.assertNotIn("schema_migrations", self.text)

    def test_manifest_grants_only_worker_append_and_metrics_read(self) -> None:
        grants = tuple(line for line in self.text.splitlines() if line.startswith("GRANT "))
        self.assertEqual(grants, (
            f"GRANT SELECT, INSERT ON TABLE generation_documents TO {worker.WORKER_ROLE};",
            f"GRANT SELECT ON TABLE generation_documents TO {worker.METRICS_ROLE};",
        ))
        self.assertNotIn("UPDATE", self.text)
        self.assertNotIn("DELETE", self.text)

    def test_replacement_generation_check_keeps_the_byte_limit_and_optional_sample(self) -> None:
        self.assertIn("ALTER TABLE index_generations DROP CONSTRAINT index_generations_gen_id_check;", self.sql)
        self.assertIn("ALTER TABLE index_generations ADD CONSTRAINT index_generations_gen_id_check", self.sql)
        match = re.search(r"gen_id ~ '([^']+)'", self.text)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1), f"^{worker.GENERATION_PATTERN}$")
        self.assertIn("octet_length(gen_id) < 255", self.sql)
        base = f"{worker.COLLECTION_NAMES[0]}__corpus-2099-01-03__fictitious-space"
        for value in (base, sample.sample_name(base)):
            with self.subTest(value=value):
                self.assertIsNotNone(re.fullmatch(match.group(1), value))
        for suffix in ("__unknown", "__sample__sample", "__sample-extra"):
            with self.subTest(suffix=suffix):
                self.assertIsNone(re.fullmatch(match.group(1), base + suffix))


class Migration0019(unittest.TestCase):
    """Listed pairs retain their snapshot identity and unresolved decisions."""

    def setUp(self) -> None:
        self.text = MIGRATIONS[f"{ROOT}/migrations/0019_known_overruled.sql"]

    def test_pair_identity_is_bound_to_both_source_snapshots(self) -> None:
        self.assertIn("CREATE TABLE known_overruled", self.text)
        self.assertIn("row_id text PRIMARY KEY CHECK (row_id ~ '^[0-9a-f]{64}$')", self.text)
        for source, snapshot in (
            ("source", "source_snapshot"),
            ("caselaw_source", "caselaw_snapshot"),
        ):
            with self.subTest(source=source):
                self.assertIn(f"{source} text NOT NULL", self.text)
                self.assertIn(f"{snapshot} date NOT NULL", self.text)
                self.assertIn(
                    f"FOREIGN KEY ({source}, {snapshot}) REFERENCES source_snapshots(source, snapshot_date)",
                    self.text,
                )
        self.assertIn("list_order integer NOT NULL CHECK (list_order > 0)", self.text)
        self.assertIn("ordinal integer NOT NULL CHECK (ordinal >= 0)", self.text)
        self.assertIn(
            "UNIQUE (source, source_snapshot, caselaw_source, caselaw_snapshot, list_order, ordinal)",
            self.text,
        )

    def test_resolution_and_qualifier_checks_match_the_vocabularies(self) -> None:
        for column, expected in (
            ("overruling_resolution", {"cite", "docket", "ambiguous", "absent"}),
            ("overruled_resolution", {"cite", "name", "ambiguous", "absent"}),
            ("qualifier", {"in_part", "on_other_grounds", "none"}),
        ):
            with self.subTest(column=column):
                self.assertIn(f"{column} text NOT NULL", self.text)
                match = re.search(rf"CHECK \({column} IN \((.*?)\)\)", self.text, re.S)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual(set(re.findall(r"'([^']+)'", match.group(1))), expected)
        for decision in ("overruling", "overruled"):
            with self.subTest(decision=decision):
                self.assertIn(f"{decision}_name text NOT NULL", self.text)
                self.assertIn(f"{decision}_cite text,", self.text)
                self.assertIn(f"{decision}_cluster bigint,", self.text)
                self.assertIn(
                    f"CHECK (({decision}_cluster IS NULL) = ({decision}_resolution IN ('ambiguous', 'absent')))",
                    self.text,
                )
        self.assertIn("overruling_docket text,", self.text)
        self.assertIn("overruling_year integer NOT NULL", self.text)
        self.assertIn("overruled_year integer,", self.text)
        self.assertIn("found_at timestamptz NOT NULL", self.text)

    def test_cluster_index_and_grants_preserve_append_only_rows(self) -> None:
        sql = " ".join(self.text.split())
        self.assertIn(
            "CREATE INDEX known_overruled_overruled_cluster_idx ON known_overruled (overruled_cluster) "
            "WHERE overruled_cluster IS NOT NULL;",
            sql,
        )
        grants = tuple(line for line in self.text.splitlines() if line.startswith("GRANT "))
        self.assertEqual(grants, (
            "GRANT SELECT, INSERT ON TABLE known_overruled TO gideon_worker;",
            "GRANT SELECT ON TABLE known_overruled TO gideon_ro_metrics;",
        ))
        self.assertNotIn("UPDATE", self.text)
        self.assertNotIn("DELETE", self.text)
        self.assertNotIn("schema_migrations", self.text)


class Migration0021(unittest.TestCase):
    """Clustering has generation-scoped keys, constrained counts, and limited grants."""

    def setUp(self) -> None:
        self.text = MIGRATIONS[f"{ROOT}/migrations/0021_dupe_clusters.sql"]

    def test_clusters_and_members_are_constrained_and_cascade_with_the_generation(self) -> None:
        sql = " ".join(self.text.split())
        for clause in (
            "CREATE TABLE dupe_clusters (",
            "gen_id text NOT NULL REFERENCES index_generations(gen_id) ON DELETE CASCADE",
            "PRIMARY KEY (gen_id, cluster_id)",
            "chunk_count bigint NOT NULL CHECK (chunk_count > 0)",
            "opinion_count bigint NOT NULL CHECK (opinion_count > 0 AND opinion_count <= chunk_count)",
            "boilerplate boolean NOT NULL",
            "CREATE TABLE dupe_members ( gen_id text NOT NULL",
            "PRIMARY KEY (gen_id, content_hash)",
            "FOREIGN KEY (gen_id, cluster_id) REFERENCES dupe_clusters(gen_id, cluster_id) ON DELETE CASCADE",
            "CHECK (cluster_id <> content_hash)",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, sql)
        self.assertEqual(sql.count("cluster_id text NOT NULL CHECK (cluster_id ~ '^[0-9a-f]{64}$')"), 2)
        self.assertIn("content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$')", sql)
        self.assertIn("ALTER TABLE index_generations ADD COLUMN clustered_at timestamptz;", sql)
        self.assertNotIn("ALTER TABLE chunks", sql)

    def test_grants_allow_whole_set_rebuilds_and_metrics_reads(self) -> None:
        grants = {line for line in self.text.splitlines() if line.startswith("GRANT ")}
        self.assertEqual(grants, {
            f"GRANT {privileges} ON TABLE {table} TO {role};"
            for table in ("dupe_clusters", "dupe_members")
            for privileges, role in (
                ("SELECT, INSERT, DELETE", worker.WORKER_ROLE),
                ("SELECT", "gideon_ro_metrics"),
            )
        })
        self.assertNotIn("schema_migrations", self.text)

    def test_failure_reason_check_is_replaced_with_the_shared_union(self) -> None:
        drop = "ALTER TABLE index_generations DROP CONSTRAINT index_generations_failure_reason_check;"
        add = "ALTER TABLE index_generations ADD CONSTRAINT index_generations_failure_reason_check"
        self.assertIn(drop, self.text)
        self.assertIn(add, self.text)
        self.assertLess(self.text.index(drop), self.text.index(add))
        match = re.search(r"CHECK \(failure_reason IN \((.*?)\)\)", self.text, re.S)
        assert match is not None
        reasons = set(re.findall(r"'([^']+)'", match.group(1)))
        self.assertEqual(reasons, worker.GENERATION_FAILURE_REASONS)
        previous = MIGRATIONS[f"{ROOT}/migrations/0018_chunk_embeddings.sql"]
        previous_match = re.search(r"CHECK \(failure_reason IN \((.*?)\)\)", previous, re.S)
        assert previous_match is not None
        self.assertEqual(reasons, set(re.findall(r"'([^']+)'", previous_match.group(1))) | {"cluster-budget"})

    def test_build_report_checks_are_widened_without_changing_the_coupling(self) -> None:
        previous = (ROOT / "migrations/0020_build_reports.sql").read_text()
        for column, added in (("failed_stage", "cluster"), ("failure_reason", "cluster-budget")):
            with self.subTest(column=column):
                constraint = f"build_reports_{column}_check"
                drop = f"ALTER TABLE build_reports DROP CONSTRAINT {constraint};"
                add = f"ALTER TABLE build_reports ADD CONSTRAINT {constraint}"
                self.assertIn(drop, self.text)
                self.assertIn(add, self.text)
                self.assertLess(self.text.index(drop), self.text.index(add))
                old = re.search(rf"{column} text CHECK \({column} IN \((.*?)\)\)", previous, re.S)
                new = re.search(rf"{add}\s+CHECK \({column} IN \((.*?)\)\)", self.text, re.S)
                assert old is not None and new is not None
                values = set(re.findall(r"'([^']+)'", new.group(1)))
                self.assertEqual(values, set(re.findall(r"'([^']+)'", old.group(1))) | {added})
                if column == "failure_reason":
                    self.assertEqual(values, worker.GENERATION_FAILURE_REASONS)
        self.assertNotIn("DROP CONSTRAINT build_reports_check", self.text)
        self.assertNotIn("CHECK ((state = 'failed')", self.text)
        self.assertNotIn("DROP TABLE", self.text)


class Migration0025(unittest.TestCase):
    def test_case_name_is_nullable_collapsed_metadata_with_existing_grants(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0025_opinions_case_name.sql"]
        self.assertIn("ALTER TABLE opinions", text)
        self.assertIn("ADD COLUMN case_name text", text)
        self.assertIn(
            "CHECK (case_name IS NULL OR case_name = "
            "btrim(regexp_replace(case_name, '[[:space:]]+', ' ', 'g')))",
            " ".join(text.split()),
        )
        for forbidden in ("DEFAULT", "NOT NULL", "GRANT", "schema_migrations"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)


class Migration0032(unittest.TestCase):
    def test_ledger_adds_the_bare_default_and_rekeys_with_existing_grants(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0032_chunk_embeddings_header.sql"]
        sql = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
        self.assertEqual(
            " ".join(sql.split()),
            "ALTER TABLE chunk_embeddings ADD COLUMN header_hash text NOT NULL "
            f"DEFAULT '{header.BARE_HEADER_HASH}' CHECK (header_hash ~ '^[0-9a-f]{{64}}$'); "
            "ALTER TABLE chunk_embeddings DROP CONSTRAINT chunk_embeddings_pkey; "
            "ALTER TABLE chunk_embeddings ADD PRIMARY KEY (content_hash, header_hash, embedding_space);",
        )


class Migration0033(unittest.TestCase):
    def test_turn_reader_receives_only_schema_usage_and_the_six_table_reads(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0033_turn_reader.sql"]
        sql = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
        self.assertEqual(
            " ".join(sql.split()),
            "GRANT USAGE ON SCHEMA public TO gideon_ro_turn; "
            "GRANT SELECT ON TABLE index_generations, documents, opinions, anchors, citations, "
            "cluster_treatment TO gideon_ro_turn;",
        )


class Migration0034(unittest.TestCase):
    def test_turn_log_partition_function_and_append_only_grants(self) -> None:
        sql = MIGRATIONS[f"{ROOT}/migrations/0034_turn_log.sql"]
        self.assertIn("CREATE TABLE IF NOT EXISTS turn_log", sql)
        self.assertIn("PARTITION BY RANGE (at)", sql)
        self.assertIn("CREATE OR REPLACE FUNCTION turn_log_ensure_partition", sql)
        self.assertIn("SECURITY DEFINER", sql)
        self.assertIn("SET search_path = pg_catalog, public", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.turn_log", sql)
        self.assertIn("REVOKE ALL ON FUNCTION turn_log_ensure_partition(timestamptz) FROM PUBLIC;", sql)
        self.assertEqual(re.findall(r"^GRANT .*;", sql, re.MULTILINE), [
            "GRANT EXECUTE ON FUNCTION turn_log_ensure_partition(timestamptz) TO gideon_audit;",
            "GRANT INSERT ON TABLE turn_log TO gideon_audit;",
            "GRANT SELECT ON TABLE turn_log TO gideon_ro_metrics;",
        ])


class SessionReaderGrants(unittest.TestCase):
    def test_session_reader_matches_metrics_table_reads_and_only_gets_schema_usage(self) -> None:
        session = "GIDEON_RO_SESSION"
        metrics = "GIDEON_RO_METRICS"
        reads: dict[str, set[str]] = {session: set(), metrics: set()}
        schema_usage = False
        grant = re.compile(r"\b(ALTER DEFAULT PRIVILEGES(?: [^;]+?)? )?GRANT ([^;]+?) TO ([^;]+);")
        table_grant = re.compile(r"(.+?) ON (?:TABLE )?((?:[\w.]+\s*,\s*)*[\w.]+)")

        for path in sorted((ROOT / "migrations").glob("*.sql")):
            with self.subTest(migration=path.name):
                sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
                sql = " ".join(sql.replace('"', "").upper().split())
                for default_privileges, privilege, grantees in grant.findall(sql):
                    names = re.split(r" WITH | GRANTED BY ", grantees, maxsplit=1)[0]
                    roles = {name.strip() for name in names.split(",")}
                    if roles.isdisjoint(reads):
                        continue
                    match = table_grant.fullmatch(privilege)
                    if session in roles:
                        self.assertNotIn(
                            "(", privilege.partition(" ON ")[0],
                            f"Remove the column grant {privilege} to {session}.",
                        )
                        self.assertFalse(default_privileges, "Keep default privileges off the session reader.")
                        self.assertEqual(grantees, names, "Keep grant options off the session reader.")
                        if privilege == "USAGE ON SCHEMA PUBLIC":
                            schema_usage = True
                        else:
                            self.assertTrue(
                                match and match[1] == "SELECT",
                                f"Unexpected session reader grant: {privilege}",
                            )
                    if not default_privileges and match and "SELECT" in {item.strip() for item in match[1].split(",")}:
                        tables = {name.strip().removeprefix("PUBLIC.") for name in match[2].split(",")}
                        for role in roles.intersection(reads):
                            reads[role].update(tables)

        self.assertTrue(schema_usage)
        self.assertTrue(reads[metrics])
        self.assertEqual(reads[session], reads[metrics])
        self.assertEqual(tuple(sorted(name.lower() for name in reads[session])), tablesread.READABLE_TABLES)
        spec = next(spec for spec in ROLE_SPECS if spec.name == session.lower())
        self.assertEqual(spec.memberships, ())


# The one function the Grafana reader runs, for the "Search room low" rule:
# it reads only the search room row it is handed, which the reader can read.
_GRAFANA_FUNCTIONS = ("public.room_left(public.search_room)",)


class GrafanaReaderGrants(unittest.TestCase):
    def test_reader_logins_have_separate_secrets_and_only_metrics_has_pg_monitor(self) -> None:
        grafana, = (spec for spec in ROLE_SPECS if spec.name == "gideon_ro_grafana")
        metrics, = (spec for spec in ROLE_SPECS if spec.name == "gideon_ro_metrics")
        self.assertEqual(grafana.secret_name, "postgres_gideon_ro_grafana_password")
        self.assertEqual(grafana.memberships, ())
        self.assertFalse(grafana.no_login)
        self.assertEqual(metrics.secret_name, "postgres_gideon_ro_metrics_password")
        self.assertEqual(metrics.memberships, ("pg_monitor",))
        self.assertFalse(metrics.no_login)

    def _assert_grants(self, migrations: Mapping[str, str]) -> None:
        grafana = "gideon_ro_grafana"
        metrics = "gideon_ro_metrics"
        reads: dict[str, set[str]] = {grafana: set(), metrics: set()}
        executes: set[str] = set()
        schema_usage = False
        grant = re.compile(r"\b(alter default privileges(?: [^;]+?)? )?grant ([^;]+?) to ([^;]+);")
        table_grant = re.compile(r"([\w, ]+) on (?:table )?((?:[\w.]+\s*,\s*)*[\w.]+)")
        for migration, text in migrations.items():
            sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
            sql = " ".join(sql.replace('"', "").lower().split())
            for default, privilege, grantees in grant.findall(sql):
                names = re.split(r" with | granted by ", grantees, maxsplit=1)[0]
                roles = {name.strip().removeprefix("group ") for name in names.split(",")}
                match = table_grant.fullmatch(privilege)
                if grafana in roles or "public" in roles:
                    detail = f"{migration}: {privilege} to {grantees}"
                    self.assertFalse(default, detail)
                    self.assertEqual(grantees, names, detail)
                    if privilege == "usage on schema public":
                        schema_usage = schema_usage or grafana in roles
                        continue
                    function = privilege.removeprefix("execute on function ")
                    if function != privilege and function in _GRAFANA_FUNCTIONS and grafana in roles:
                        executes.add(function)
                        continue
                    self.assertTrue(match and match[1] == "select", detail)
                    self.assertIn(grafana, roles, detail)
                if not default and match and "select" in {item.strip() for item in match[1].split(",")}:
                    tables = {name.strip().removeprefix("public.") for name in match[2].split(",")}
                    for role in roles.intersection(reads):
                        reads[role].update(tables)
            self.assertNotRegex(sql, r"\brevoke [^;]+ from [^;]*\bgideon_ro_grafana\b", migration)

        self.assertTrue(schema_usage, "public: missing Grafana schema USAGE")
        self.assertEqual(executes, set(_GRAFANA_FUNCTIONS), "room_left: missing Grafana EXECUTE")
        self.assertEqual(reads[grafana], reads[metrics])
        self.assertEqual(tuple(sorted(reads[grafana])), tablesread.READABLE_TABLES)

    def test_grafana_reads_exactly_the_metrics_readers_tables(self) -> None:
        self._assert_grants({
            path.name: path.read_text(encoding="utf-8")
            for path in sorted((ROOT / "migrations").glob("*.sql"))
        })

    def test_each_unapproved_grant_fails_naming_its_target(self) -> None:
        for target, sql in (
            ("fixture_table", "GRANT SELECT ON TABLE public.fixture_table TO gideon_ro_grafana;"),
            ("kept_turns", "GRANT SELECT (turn_id) ON TABLE kept_turns TO gideon_ro_grafana;"),
            ("tables", "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO gideon_ro_grafana;"),
            ("documents", "GRANT SELECT ON documents TO gideon_ro_grafana WITH GRANT OPTION;"),
            ("fixture_function", "GRANT EXECUTE ON FUNCTION fixture_function() TO gideon_ro_grafana;"),
            ("room_read", "GRANT EXECUTE ON FUNCTION public.room_read(bigint) TO gideon_ro_grafana;"),
            ("room_left", "GRANT EXECUTE ON FUNCTION public.room_left(public.search_room) TO PUBLIC;"),
            ("fixture_sequence", "GRANT SELECT ON SEQUENCE fixture_sequence TO gideon_ro_grafana;"),
            ("documents", "GRANT SELECT, UPDATE ON TABLE documents TO gideon_ro_grafana;"),
            ("documents", "GRANT INSERT ON TABLE documents TO gideon_worker, gideon_ro_grafana;"),
            ("pg_monitor", "GRANT pg_monitor TO gideon_ro_grafana;"),
            ("public", "GRANT CREATE ON SCHEMA public TO gideon_ro_grafana;"),
            ("chunks", "REVOKE SELECT ON TABLE chunks FROM gideon_ro_grafana;"),
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, target):
                self._assert_grants({**MIGRATIONS, "fixture.sql": sql})


class TurnReaderTableGrants(unittest.TestCase):
    def test_later_turn_reader_grants_allow_only_the_named_table_reads(self) -> None:
        for migration, tables in (
            ("0036_turn_reader_sections", "sections"),
            ("0037_turn_reader_chunks", "chunks"),
            ("0039_turn_reader_treatment", "citation_signals, build_reports"),
        ):
            with self.subTest(migration=migration):
                text = MIGRATIONS[f"{ROOT}/migrations/{migration}.sql"]
                sql = " ".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
                self.assertEqual(" ".join(sql.split()), f"GRANT SELECT ON TABLE {tables} TO gideon_ro_turn;")


class Migration0038(unittest.TestCase):
    def test_author_is_nullable_collapsed_metadata_with_existing_grants(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0038_opinions_author.sql"]
        self.assertIn("ALTER TABLE opinions", text)
        self.assertIn("ADD COLUMN author text", text)
        self.assertIn(
            "CHECK (author IS NULL OR author = "
            "btrim(regexp_replace(author, '[[:space:]]+', ' ', 'g')))",
            " ".join(text.split()),
        )
        for forbidden in ("DEFAULT", "NOT NULL", "GRANT", "schema_migrations"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)


class Migration0040(unittest.TestCase):
    def test_en_banc_is_nullable_boolean_metadata_with_existing_grants(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0040_opinions_en_banc.sql"]
        sql = " ".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
        self.assertEqual(" ".join(sql.split()), "ALTER TABLE opinions ADD COLUMN en_banc boolean;")
        for forbidden in ("DEFAULT", "NOT NULL", "GRANT", "schema_migrations"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)


class Migration0041(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0041_section_authors.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_columns_keys_and_document_index(self) -> None:
        for clause in (
            "CREATE TABLE section_authors (",
            "section_id text NOT NULL,",
            "pipeline text NOT NULL,",
            "doc_id text NOT NULL REFERENCES documents(doc_id),",
            "author text NOT NULL CHECK",
            "basis text NOT NULL CHECK (basis IN (",
            "PRIMARY KEY (section_id, pipeline),",
            "FOREIGN KEY (section_id, pipeline) REFERENCES sections (section_id, pipeline),",
            "CREATE INDEX section_authors_doc_id_idx ON section_authors (doc_id);",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, self.sql)

    def test_author_is_collapsed_and_present_exactly_for_the_naming_bases(self) -> None:
        self.assertIn("CHECK (author = btrim(regexp_replace(author, '[[:space:]]+', ' ', 'g')))", self.sql)
        self.assertIn("CHECK ((author <> '') = (basis IN ('written', 'recorded', 'surname')))", self.sql)

    def test_grants_allow_worker_inserts_and_reader_selects(self) -> None:
        self.assertCountEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            "GRANT SELECT, INSERT ON TABLE section_authors TO gideon_worker;",
            "GRANT SELECT ON TABLE section_authors TO gideon_ro_turn;",
            "GRANT SELECT ON TABLE section_authors TO gideon_ro_metrics;",
            "GRANT SELECT ON TABLE section_authors TO gideon_ro_session;",
        ])
        self.assertNotRegex(self.sql, r"\b(?:UPDATE|DELETE)\b")


class Migration0043(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0043_panel_grades.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_panel_grades_keys_and_values(self) -> None:
        for clause in (
            "CREATE TABLE IF NOT EXISTS panel_grades (",
            "sitting uuid NOT NULL,",
            "kind text NOT NULL CHECK (kind IN ('sitting', 'rehearsal'))",
            "at timestamptz NOT NULL DEFAULT now(),",
            "sat_on date NOT NULL,",
            "packet_digest text NOT NULL,",
            "ordinal integer NOT NULL CHECK (ordinal >= 1)",
            "run_id uuid NOT NULL,",
            "run_started_at timestamptz NOT NULL,",
            "product_version text NOT NULL,",
            "stack text NOT NULL CHECK (stack IN ('production', 'ci'))",
            "case_id text NOT NULL,",
            "repeat integer NOT NULL CHECK (repeat >= 1)",
            "part text NOT NULL CHECK (part IN ('random', 'failure-enriched'))",
            "reader text NOT NULL,",
            "reader_grade integer NOT NULL CHECK (reader_grade BETWEEN 0 AND 3)",
            "judge_grade integer NOT NULL CHECK (judge_grade BETWEEN 0 AND 3)",
            "judge_prompt text NOT NULL,",
            "PRIMARY KEY (packet_digest, ordinal, run_started_at) ) PARTITION BY RANGE (run_started_at);",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, self.sql)
        self.assertNotRegex(self.sql, r"\b(?:question|answer|passage|reason|detail)\b")

    def test_partition_function_follows_eval_results_months_and_has_minimal_grants(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0004_eval_runs.sql"]
        _, _, function = previous.partition("CREATE OR REPLACE FUNCTION eval_results_ensure_partition")
        for clause in (
            "CREATE OR REPLACE FUNCTION panel_grades_ensure_partition(moment timestamptz)",
            "SECURITY DEFINER SET search_path = pg_catalog, public AS $function$",
            "format('panel_grades_%s', to_char(month_start, 'YYYYMM'));",
            "CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.panel_grades",
            "'FOR VALUES FROM (%L) TO (%L)', partition_name, month_start, month_end",
            "ALTER FUNCTION panel_grades_ensure_partition(timestamptz) OWNER TO gideon;",
            "REVOKE ALL ON FUNCTION panel_grades_ensure_partition(timestamptz) FROM PUBLIC;",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, self.sql)
        bounds = function.split("DECLARE", 1)[1].split("partition_name", 1)[0]
        self.assertIn("DECLARE " + " ".join(bounds.split()), self.sql)
        self.assertCountEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            "GRANT EXECUTE ON FUNCTION panel_grades_ensure_partition(timestamptz) TO gideon_eval;",
            "GRANT INSERT ON TABLE panel_grades TO gideon_eval;",
            "GRANT SELECT ON TABLE panel_grades TO gideon_ro_metrics;",
            "GRANT SELECT ON TABLE panel_grades TO gideon_ro_session;",
        ])
        self.assertNotRegex(self.sql, r"\b(?:UPDATE|DELETE|schema_migrations)\b")

    def test_kept_pin_columns_are_nullable_without_defaults(self) -> None:
        self.assertIn(
            "ALTER TABLE eval_runs ADD COLUMN IF NOT EXISTS kept_lines integer, "
            "ADD COLUMN IF NOT EXISTS kept_sha256 text;",
            self.sql,
        )


class Migration0044(unittest.TestCase):
    def test_cross_judge_widens_the_existing_kind_constraint(self) -> None:
        old = MIGRATIONS[f"{ROOT}/migrations/0004_eval_runs.sql"]
        new = MIGRATIONS[f"{ROOT}/migrations/0044_eval_runs_cross_judge_kind.sql"]
        old_kinds = re.search(r"kind IN \(([^)]+)\)", old)
        new_kinds = re.search(r"kind IN \(([^)]+)\)", new)
        assert old_kinds is not None and new_kinds is not None
        self.assertEqual(re.findall(r"'([^']+)'", new_kinds[1]), [
            *re.findall(r"'([^']+)'", old_kinds[1]), cross_judge.KIND,
        ])
        sql = " ".join(new.split())
        drop = "ALTER TABLE eval_runs DROP CONSTRAINT IF EXISTS eval_runs_kind_check;"
        add = "ALTER TABLE eval_runs ADD CONSTRAINT eval_runs_kind_check CHECK (kind IN ("
        self.assertLess(sql.index(drop), sql.index(add))
        self.assertIn(f"written by {record.EVAL_ROLE} from eval {cross_judge.KIND}", sql)


class Migration0045(unittest.TestCase):
    def test_panel_grades_adds_nullable_columns_with_closed_words(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0045_panel_grades_checks.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        columns = {
            "arm": panel_record.ARMS,
            "reference_check": panel_record.REFERENCE_CHECKS,
            "reason_code": panel_record.REASON_CODES,
        }
        clauses = [
            f"ADD COLUMN IF NOT EXISTS {name} text CHECK ({name} IN ({', '.join(map(repr, words))}))"
            for name, words in columns.items()
        ]
        self.assertEqual(sql, "ALTER TABLE panel_grades " + ", ".join(clauses) + ";")


class Migration0046(unittest.TestCase):
    def test_only_the_keeper_receives_grants(self) -> None:
        sql = MIGRATIONS[f"{ROOT}/migrations/0046_kept_turns.sql"]
        self.assertEqual(re.findall(r"^\s*(GRANT\b[^;]+;)", sql, re.M | re.I), [
            "GRANT USAGE ON SCHEMA public TO gideon_keeper;",
            "GRANT SELECT, INSERT, UPDATE ON TABLE kept_turns TO gideon_keeper;",
        ])

    def test_only_the_metrics_reader_can_select_named_kept_turn_columns(self) -> None:
        table = keptturns.KEPT_TURNS_TABLE.upper()
        metrics = record.METRICS_ROLE.upper()
        allowed_columns = {column.upper() for column in keptfeedback.GRANTED_COLUMNS} - {"QUESTION", "ANSWER"}
        readers = {"PUBLIC", *(spec.name.upper() for spec in ROLE_SPECS if spec.name.startswith("gideon_ro_"))}
        grant = re.compile(r"\b(ALTER DEFAULT PRIVILEGES(?: [^;]+?)? )?GRANT ([^;]+?) ON ([^;]+?) TO ([^;]+);")
        column_select = re.compile(r"SELECT\s*\(([^()]+)\)")
        all_tables = "ALL TABLES IN SCHEMA "

        for path in sorted((ROOT / "migrations").glob("*.sql")):
            with self.subTest(migration=path.name):
                sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
                sql = " ".join(sql.replace('"', "").upper().split())
                for default, privilege, targets, grantees in grant.findall(sql):
                    names = re.split(r" WITH | GRANTED BY ", grantees, maxsplit=1)[0]
                    roles = {name.strip().removeprefix("GROUP ") for name in names.split(",")}
                    if readers.isdisjoint(roles):
                        continue
                    if default and targets == "TABLES":
                        schemas = default.strip().partition(" IN SCHEMA ")[2]
                        reaches_table = not schemas or "PUBLIC" in {schema.strip() for schema in schemas.split(",")}
                    elif targets.startswith(all_tables):
                        schemas = targets.removeprefix(all_tables)
                        reaches_table = "PUBLIC" in {schema.strip() for schema in schemas.split(",")}
                    else:
                        relations = re.sub(r" *\. *", ".", targets.removeprefix("TABLE "))
                        tables = {name.strip().removeprefix("PUBLIC.") for name in relations.split(",")}
                        reaches_table = table in tables
                    if not reaches_table:
                        continue
                    columns = column_select.fullmatch(privilege)
                    if columns is None or default or targets.startswith(all_tables):
                        self.fail(f"Remove the {privilege} grant on {targets} to {names}.")
                    for column in columns[1].split(","):
                        column = column.strip()
                        self.assertTrue(
                            roles == {metrics} and grantees == names and column in allowed_columns,
                            f"Remove the grant on column {column.lower()} of {targets} to {grantees}.",
                        )


class Migration0047(unittest.TestCase):
    def test_second_reader_widens_kind_and_requires_a_first_packet_digest(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0047_panel_grades_second_reader.sql"]
        sql = re.sub(r"--[^\n]*", "", text)
        statements = [" ".join(statement.split()) for statement in sql.split(";") if statement.strip()]
        kinds = ", ".join(map(repr, panel_record.KINDS))
        self.assertEqual(statements, [
            "ALTER TABLE panel_grades DROP CONSTRAINT IF EXISTS panel_grades_kind_check",
            f"ALTER TABLE panel_grades ADD CONSTRAINT panel_grades_kind_check CHECK (kind IN ({kinds}))",
            "ALTER TABLE panel_grades ADD COLUMN IF NOT EXISTS first_packet_digest text",
            "ALTER TABLE panel_grades DROP CONSTRAINT IF EXISTS panel_grades_first_packet_digest_check",
            "ALTER TABLE panel_grades ADD CONSTRAINT panel_grades_first_packet_digest_check "
            f"CHECK ((kind = {panel_record.SECOND_READER!r}) = (first_packet_digest IS NOT NULL))",
        ])


class Migration0048(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0048_kept_turns_review.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.statements = sql.removesuffix(";").split("; ")

    def test_review_columns_have_no_constraints_or_defaults(self) -> None:
        self.assertEqual(self.statements[0], (
            f"ALTER TABLE {keptturns.KEPT_TURNS_TABLE} "
            "ADD COLUMN IF NOT EXISTS reviewed_at timestamptz, "
            "ADD COLUMN IF NOT EXISTS review text, "
            "ADD COLUMN IF NOT EXISTS reviewed_content_at timestamptz, "
            "ADD COLUMN IF NOT EXISTS review_block text"
        ))

    def test_ledger_holds_only_block_ids_and_times_and_grants_only_the_keeper(self) -> None:
        self.assertEqual(self.statements[1:], [
            "CREATE TABLE IF NOT EXISTS adopted_blocks ( block_id text PRIMARY KEY, "
            "adopted_at timestamptz DEFAULT now() )",
            f"GRANT SELECT, INSERT, DELETE ON TABLE adopted_blocks TO {keptturns.KEEPER_ROLE}",
        ])


class Migration0049(unittest.TestCase):
    def test_adds_nullable_marks_and_grants_delete_only_to_the_keeper(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0049_kept_turns_exits.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql.removesuffix(";").split("; "), [
            f"ALTER TABLE {keptturns.KEPT_TURNS_TABLE} "
            "ADD COLUMN IF NOT EXISTS rating_swept_at timestamptz, "
            "ADD COLUMN IF NOT EXISTS chat_swept_at timestamptz",
            f"GRANT DELETE ON TABLE {keptturns.KEPT_TURNS_TABLE} TO {keptturns.KEEPER_ROLE}",
        ])


class Migration0050(unittest.TestCase):
    def test_support_is_a_nullable_object_on_the_partitioned_parent(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0050_eval_results_support.sql"]
        sql = re.sub(r"--[^\n]*", "", text)
        statements = [" ".join(statement.split()) for statement in sql.split(";") if statement.strip()]
        self.assertEqual(statements, [
            "ALTER TABLE eval_results ADD COLUMN support jsonb "
            "CHECK (support IS NULL OR jsonb_typeof(support) = 'object')",
        ])


class Migration0051(unittest.TestCase):
    def test_self_agreement_widens_the_existing_kind_constraint_on_each_apply(self) -> None:
        old = MIGRATIONS[f"{ROOT}/migrations/0044_eval_runs_cross_judge_kind.sql"]
        new = MIGRATIONS[f"{ROOT}/migrations/0051_eval_runs_self_agreement_kind.sql"]
        old_kinds = re.search(r"kind IN \(([^)]+)\)", old)
        new_kinds = re.search(r"kind IN \(([^)]+)\)", new)
        assert old_kinds is not None and new_kinds is not None
        self.assertEqual(re.findall(r"'([^']+)'", new_kinds[1]), [
            *re.findall(r"'([^']+)'", old_kinds[1]), self_agreement.KIND,
        ])
        sql = " ".join(new.split())
        drop = "ALTER TABLE eval_runs DROP CONSTRAINT IF EXISTS eval_runs_kind_check;"
        add = "ALTER TABLE eval_runs ADD CONSTRAINT eval_runs_kind_check CHECK (kind IN ("
        self.assertTrue(sql.startswith(f"{drop} {add}"))
        self.assertIn(f"written by {record.EVAL_ROLE} from eval {cross_judge.KIND}", sql)


class Migration0052(unittest.TestCase):
    def test_grants_only_select_on_the_readers_columns(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0052_kept_turns_metrics_columns.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(
            sql,
            f"GRANT SELECT ({', '.join(keptfeedback.RATING_COLUMNS)}) "
            f"ON TABLE {keptturns.KEPT_TURNS_TABLE} TO {record.METRICS_ROLE};",
        )


class Migration0053(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0053_panel_claims.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_panel_claims_keys_and_closed_values(self) -> None:
        kinds = f"'{panel_record.SITTING}', '{panel_record.REHEARSAL}'"
        parts = f"'{panel_record.RANDOM}', '{panel_record.FAILURE_ENRICHED}'"
        verdicts = f"'{span_grounding.SUPPORTED}', '{span_grounding.UNSUPPORTED}'"
        start = "CREATE TABLE IF NOT EXISTS panel_claims ("
        end = "PRIMARY KEY (packet_digest, ordinal, run_started_at) ) PARTITION BY RANGE (run_started_at);"
        self.assertEqual(self.sql.split("CREATE OR REPLACE FUNCTION", 1)[0].strip(), " ".join((
            start,
            "sitting uuid NOT NULL,",
            f"kind text NOT NULL CHECK (kind IN ({kinds})),",
            "at timestamptz NOT NULL DEFAULT now(),",
            "sat_on date NOT NULL,",
            "packet_digest text NOT NULL,",
            "ordinal integer NOT NULL CHECK (ordinal >= 1),",
            "run_id uuid NOT NULL,",
            "run_started_at timestamptz NOT NULL,",
            "product_version text NOT NULL,",
            "stack text NOT NULL CHECK (stack IN ('production', 'ci')),",
            "case_id text NOT NULL,",
            "repeat integer NOT NULL CHECK (repeat >= 1),",
            "claim integer NOT NULL CHECK (claim >= 1),",
            f"part text NOT NULL CHECK (part IN ({parts})),",
            "reader text NOT NULL,",
            f"reader_verdict text NOT NULL CHECK (reader_verdict IN ({verdicts})),",
            f"judge_verdict text NOT NULL CHECK (judge_verdict IN ({verdicts})),",
            "support_prompt text NOT NULL,",
            end,
        )))

    def test_partition_creation_is_rerunnable_and_uses_the_panel_months(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0043_panel_grades.sql"]
        function = previous.split("CREATE OR REPLACE FUNCTION", 1)[1].split("ALTER FUNCTION", 1)[0]
        expected = re.sub(r"--[^\n]*", "", function).replace("panel_grades", "panel_claims")
        actual = self.sql.split("CREATE OR REPLACE FUNCTION", 1)[1].split("ALTER FUNCTION", 1)[0]
        self.assertEqual(actual.strip(), " ".join(expected.split()))

    def test_partition_function_owner_and_grants_are_limited_to_the_claims_record(self) -> None:
        self.assertIn("ALTER FUNCTION panel_claims_ensure_partition(timestamptz) OWNER TO gideon;", self.sql)
        self.assertIn("REVOKE ALL ON FUNCTION panel_claims_ensure_partition(timestamptz) FROM PUBLIC;", self.sql)
        self.assertCountEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION panel_claims_ensure_partition(timestamptz) TO {record.EVAL_ROLE};",
            f"GRANT INSERT ON TABLE panel_claims TO {record.EVAL_ROLE};",
            f"GRANT SELECT ON TABLE panel_claims TO {record.METRICS_ROLE};",
            "GRANT SELECT ON TABLE panel_claims TO gideon_ro_session;",
        ])
        self.assertNotRegex(self.sql, r"\b(?:UPDATE|DELETE|INSERT INTO|panel_grades|eval_runs|schema_migrations)\b")


class Migration0054(unittest.TestCase):
    def test_citation_count_is_nullable_integer_metadata_with_existing_grants(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0054_opinions_citation_count.sql"]
        sql = " ".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
        self.assertEqual(" ".join(sql.split()), "ALTER TABLE opinions ADD COLUMN IF NOT EXISTS citation_count integer;")
        for forbidden in ("DEFAULT", "NOT NULL", "GRANT", "schema_migrations"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, sql)


class Migration0055(unittest.TestCase):
    def test_re_runnable_add_of_nullable_boolean(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0055_opinions_date_contradicted.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, "ALTER TABLE opinions ADD COLUMN IF NOT EXISTS decided_date_contradicted boolean;")


class Migration0056(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0056_section_authors_cased.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_removal_precedes_replacing_the_basis_check(self) -> None:
        delete, drop, add, end = self.sql.split(";")
        self.assertTrue(delete.startswith("DELETE FROM section_authors WHERE "))
        self.assertEqual(drop.strip(), "ALTER TABLE section_authors DROP CONSTRAINT section_authors_basis_check")
        check = re.fullmatch(
            r"ALTER TABLE section_authors ADD CONSTRAINT section_authors_basis_check CHECK \(basis IN \(([^)]*)\)\)",
            add.strip(),
        )
        assert check is not None
        words = re.findall(r"'([^']+)'", check[1])
        self.assertEqual(len(words), 8)
        self.assertEqual(frozenset(words), sectionauthors.BASES)
        self.assertEqual(end, "")

    def test_removal_excludes_empty_authors_and_checks_the_catalog_before_deleting(self) -> None:
        delete = self.sql.split(";", 1)[0]
        self.assertEqual(
            delete,
            "DELETE FROM section_authors WHERE ( basis = 'ambiguous' OR ( author <> '' AND ( "
            "author ~ '[[:upper:]][[:upper:]]' OR author !~ '^[[:upper:]]' OR author !~ '[[:lower:]]' ) ) ) "
            "AND NOT EXISTS ( SELECT 1 FROM pg_constraint WHERE conrelid = 'section_authors'::regclass "
            "AND contype = 'c' AND strpos(pg_get_constraintdef(oid), '''no_recorded_author''') > 0 )",
        )

    def test_keeps_existing_grants(self) -> None:
        self.assertNotRegex(self.sql, r"\b(?:GRANT|REVOKE)\b")


class Migration0057(unittest.TestCase):
    def setUp(self) -> None:
        self.text = MIGRATIONS[f"{ROOT}/migrations/0057_dupe_later_copies.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", self.text).split())

    def test_table_has_derived_keys_and_only_the_named_grants(self) -> None:
        ddl = self.sql.split(";", 1)[0]
        chunks = (ROOT / "migrations/0016_chunks.sql").read_text()
        chunk_check = re.search(r"CHECK \(chunk_id ~ ('[^']+')\)", chunks)
        opinions = MIGRATIONS[f"{ROOT}/migrations/0010_documents_opinions.sql"]
        precedential = re.search(r"CHECK \(precedential IN \(([^)]+)\)\)", opinions)
        later_precedential = re.search(
            r"later_precedential text NOT NULL CHECK \(later_precedential IN \(([^)]+)\)\)", ddl,
        )
        assert chunk_check is not None and precedential is not None and later_precedential is not None
        self.assertEqual(re.findall(r"'[^']+'", later_precedential[1]), re.findall(r"'[^']+'", precedential[1]))
        self.assertTrue(ddl.startswith("CREATE TABLE IF NOT EXISTS dupe_later_copies ("))
        for clause in (
            f"chunk_id text NOT NULL CHECK (chunk_id ~ {chunk_check[1]})",
            f"later_chunk_id text NOT NULL CHECK (later_chunk_id ~ {chunk_check[1]})",
            "PRIMARY KEY (gen_id, chunk_id)",
            "CHECK (chunk_id <> later_chunk_id)",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, ddl)
        self.assertEqual(re.findall(r"REFERENCES [^,]+", ddl), [
            "REFERENCES index_generations(gen_id) ON DELETE CASCADE",
        ])
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            "GRANT SELECT, INSERT, DELETE ON TABLE dupe_later_copies TO gideon_worker;",
            "GRANT SELECT ON TABLE dupe_later_copies TO gideon_ro_metrics, gideon_ro_session, gideon_ro_turn;",
        ])
        self.assertNotIn("schema_migrations", self.sql)

    def test_fill_is_bounded_and_guarded_for_reruns_and_separate_corpus(self) -> None:
        self.assertRegex(self.text, r"(?m)^-- exempt: .*\nSET LOCAL statement_timeout = '15min';$")
        self.assertIn("SET LOCAL statement_timeout = '15min'; WITH eligible AS", self.sql)
        eligible = self.sql.split("WITH eligible AS", 1)[1].split("manifest AS", 1)[0]
        for guard in (
            "g.clustered_at IS NOT NULL",
            "g.state IN ('built', 'live')",
            "NOT (g.counts ? 'cluster_later_copies')",
            "AND EXISTS ( SELECT 1 FROM generation_documents AS d WHERE d.gen_id = g.gen_id )",
            "AND NOT EXISTS ( SELECT 1 FROM generation_documents AS d WHERE d.gen_id = g.gen_id "
            "AND NOT EXISTS (SELECT 1 FROM opinions AS o WHERE o.doc_id = d.doc_id) )",
        ):
            with self.subTest(guard=guard):
                self.assertIn(guard, eligible)
        self.assertIn("FROM eligible AS g JOIN generation_documents AS d ON d.gen_id = g.gen_id", self.sql)
        self.assertIn("FROM opinion_keys AS o JOIN chunks AS c ON c.doc_id = o.doc_id AND c.pipeline = o.pipeline", self.sql)
        self.assertIn("m.gen_id = o.gen_id AND m.content_hash = c.content_hash", self.sql)
        self.assertIn(
            "k.gen_id = o.gen_id AND k.cluster_id = COALESCE(m.cluster_id, c.content_hash) AND k.opinion_count > 1",
            self.sql,
        )

    def test_docket_patterns_and_latest_copy_order_match_the_worker(self) -> None:
        digits = re.findall(r"regexp_replace\(o\.docket, '([^']+)', '', 'g'\)", self.sql)
        numbers = re.findall(r"regexp_matches\(o\.docket, '([^']+)', 'g'\)", self.sql)
        self.assertEqual(digits, [latercopies.DOCKET_NON_DIGITS])
        self.assertEqual(numbers, [latercopies.DOCKET_NUMBER])
        for clause in (
            "WHERE NOT o.decided_date_is_approximate AND o.docket IS NOT NULL",
            "WHERE o.digits <> ''",
            "SELECT DISTINCT ON (gen_id, cluster_id, court, docket_key)",
            "JOIN latest_by_key AS later USING (gen_id, cluster_id, court, docket_key)",
            "WHERE later.decided_date > earlier.decided_date AND later.doc_id <> earlier.doc_id",
            'ORDER BY gen_id, cluster_id, court, docket_key, decided_date DESC, doc_id COLLATE "C" ASC, ordinal ASC',
            'later.decided_date DESC, later.doc_id COLLATE "C" ASC, later.ordinal ASC',
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, self.sql)

    def test_fill_marks_eligible_generations_with_inserted_counts_including_zero(self) -> None:
        self.assertIn(
            "RETURNING gen_id ), inserted_counts AS ( SELECT gen_id, COUNT(*) AS copies FROM inserted GROUP BY gen_id )",
            self.sql,
        )
        self.assertIn(
            "UPDATE index_generations AS g "
            "SET counts = g.counts || jsonb_build_object('cluster_later_copies', COALESCE(n.copies, 0)) "
            "FROM eligible AS e LEFT JOIN inserted_counts AS n ON n.gen_id = e.gen_id WHERE g.gen_id = e.gen_id;",
            self.sql,
        )


class Migration0058(unittest.TestCase):
    def test_only_adds_a_rerunnable_case_index(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0058_opinions_case_index.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, "CREATE INDEX IF NOT EXISTS opinions_case_idx ON public.opinions (court, docket, decided_date);")


class Migration0059(unittest.TestCase):
    def test_only_grants_the_turn_reader_and_adds_the_rerunnable_partial_index(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0059_turn_reader_turn_log.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, (
            "GRANT SELECT ON TABLE turn_log TO gideon_ro_turn; "
            "CREATE INDEX IF NOT EXISTS turn_log_chat_message_idx ON public.turn_log (chat_id, message_id) "
            "WHERE chat_id IS NOT NULL AND message_id IS NOT NULL;"
        ))


class Migration0060(unittest.TestCase):
    """The upload row and its restricted schema functions."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0060_upload_documents.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(r"CREATE FUNCTION (upload_\w+)(\(.*?\$function\$;)", self.sql))

    def test_only_matter_rows_lose_the_source_and_gain_attempt_coordinates(self) -> None:
        ddl = self.sql.split("CREATE FUNCTION", 1)[0]
        for clause in (
            "ALTER COLUMN source DROP NOT NULL",
            "ALTER COLUMN source_snapshot DROP NOT NULL",
            "(profile = 'matter' AND source IS NULL AND source_snapshot IS NULL) OR "
            "(profile <> 'matter' AND source IS NOT NULL AND source_snapshot IS NOT NULL)",
            "ADD COLUMN deadline_at timestamptz, ADD COLUMN job_id bigint,",
            "profile = 'matter' OR (deadline_at IS NULL AND job_id IS NULL)",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, ddl)
        self.assertEqual(re.findall(r"DROP CONSTRAINT (\w+)", ddl), ["documents_failure_reason_check"])
        old = MIGRATIONS[f"{ROOT}/migrations/0029_documents_illegible.sql"]
        previous = re.search(r"failure_reason IN \(([^)]+)\)", old)
        widened = re.search(r"failure_reason IN \(([^)]+)\)", ddl)
        assert previous is not None and widened is not None
        reasons = re.findall(r"'([^']+)'", previous[1])
        self.assertCountEqual(re.findall(r"'([^']+)'", widened[1]), [*reasons, "deadline", "undecodable"])
        self.assertNotRegex(ddl, r"\b(?:UPDATE|DELETE|INSERT INTO|CREATE ROLE)\b")
        self.assertNotIn("schema_migrations", self.sql)

    def test_six_definers_have_only_the_named_execute_grants(self) -> None:
        signatures = {
            "upload_open": "text, integer",
            "upload_state": "text",
            "upload_expire": "text",
            "upload_start": "text, bigint",
            "upload_finish_ready": "text, bigint, text, text, timestamptz",
            "upload_finish_failed": "text, bigint, text, text",
        }
        self.assertEqual(self.functions.keys(), signatures.keys())
        partition = MIGRATIONS[f"{ROOT}/migrations/0001_audit_log.sql"]
        search_path = re.search(r"SET search_path = [^\n]+", partition)
        assert search_path is not None
        for name, types in signatures.items():
            with self.subTest(function=name):
                function = self.functions[name]
                self.assertIn("SECURITY DEFINER", function)
                self.assertIn(f"{search_path[0]}, pg_temp AS $function$", function)
                parameters = function[1:function.index(")")].split(",")
                self.assertEqual(", ".join(parameter.split()[-1] for parameter in parameters), types)
                self.assertIn(f"ALTER FUNCTION {name}({types}) OWNER TO gideon;", self.sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {name}({types}) FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            "GRANT USAGE ON SCHEMA public TO gideon_upload;",
            "GRANT EXECUTE ON FUNCTION upload_open(text, integer) TO gideon_upload;",
            "GRANT EXECUTE ON FUNCTION upload_state(text) TO gideon_upload;",
            "GRANT EXECUTE ON FUNCTION upload_expire(text) TO gideon_upload, gideon_worker;",
            "GRANT EXECUTE ON FUNCTION upload_start(text, bigint) TO gideon_worker;",
            "GRANT EXECUTE ON FUNCTION upload_finish_ready(text, bigint, text, text, timestamptz) TO gideon_worker;",
            "GRANT EXECUTE ON FUNCTION upload_finish_failed(text, bigint, text, text) TO gideon_worker;",
        ])

    def test_open_joins_the_existing_attempt_or_defers_a_new_one(self) -> None:
        function = self.functions["upload_open"]
        self.assertIn(
            "RETURNS TABLE ( doc_id text, state text, failure_reason text, "
            "canonical_text_sha256 text, deadline_at timestamptz )",
            function,
        )
        self.assertIn("v_doc_id := encode(sha256(convert_to(E'matter\\n' || p_sha256, 'UTF8')), 'hex');", function)
        self.assertIn("p_deadline_seconds IS NULL OR p_deadline_seconds <= 0", function)
        self.assertIn("ON CONFLICT ON CONSTRAINT documents_pkey DO NOTHING", function)
        self.assertIn("WHERE d.doc_id = v_doc_id AND d.profile = 'matter' FOR UPDATE", function)
        self.assertIn("v_document.failure_reason NOT IN ('deadline', 'interrupted')", function)
        self.assertIn("CASE WHEN v_document.status = 'processing' THEN v_document.deadline_at END; RETURN;", function)
        defer = re.search(
            r"v_job_id := \(public\.procrastinate_defer_jobs_v1\(ARRAY\[ "
            r"ROW\('upload', 'gideon\.worker\.tasks\.upload', (\d+), v_doc_id, NULL, "
            r"jsonb_build_object\('doc_id', v_doc_id, 'sha256', p_sha256\), NULL\) "
            r"\]::public\.procrastinate_job_to_defer_v1\[\]\)\)\[1\];",
            function,
        )
        assert defer is not None
        self.assertGreater(int(defer[1]), 0)
        self.assertLess(function.index("FOR UPDATE"), defer.start())
        reopen = function[defer.end():]
        for clause in (
            "IF v_job_id IS NULL THEN RAISE EXCEPTION",
            "SET status = 'processing', attempts = 0, begun_at = v_now",
            "sha256 = NULL, canonical_text_sha256 = NULL, failure_reason = NULL",
            "ingested_at = NULL, job_id = v_job_id",
            "deadline_at = v_now + make_interval(secs => p_deadline_seconds)",
            "RETURN QUERY SELECT v_doc_id, 'opened'::text",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, reopen)

    def test_poll_and_expire_read_matter_alone_and_expire_judges_under_lock(self) -> None:
        for name in ("upload_state", "upload_expire"):
            with self.subTest(function=name):
                function = self.functions[name]
                self.assertIn(
                    "RETURNS TABLE ( status text, failure_reason text, "
                    "canonical_text_sha256 text, checked_at timestamptz )",
                    function,
                )
                self.assertIn("WHERE d.doc_id = p_doc_id AND d.profile = 'matter'", function)
                self.assertIn("clock_timestamp()", function)
        expire = self.functions["upload_expire"]
        self.assertLess(expire.index("FOR UPDATE"), expire.index("clock_timestamp()"))
        self.assertIn("v_document.status = 'processing' AND v_document.deadline_at <= v_now", expire)
        self.assertIn("SET status = 'failed', failure_reason = 'deadline', ingested_at = v_now", expire)
        self.assertIn("RETURNING d.* INTO v_document", expire)

    def test_job_transitions_require_the_current_processing_attempt(self) -> None:
        for name in ("upload_start", "upload_finish_ready", "upload_finish_failed"):
            with self.subTest(function=name):
                function = self.functions[name]
                self.assertIn(
                    "WHERE d.doc_id = p_doc_id AND d.profile = 'matter' "
                    "AND d.status = 'processing' AND d.job_id = p_job_id FOR UPDATE;",
                    function,
                )
                self.assertLess(function.index("FOR UPDATE"), function.index("clock_timestamp()"))
        start = self.functions["upload_start"]
        documents = MIGRATIONS[f"{ROOT}/migrations/0010_documents_opinions.sql"]
        ceiling = re.search(r"attempts BETWEEN 0 AND (\d+)", documents)
        assert ceiling is not None
        self.assertIn("IF NOT FOUND THEN RETURN 'skip';", start)
        self.assertIn("WHEN v_document.deadline_at <= v_now THEN 'deadline'", start)
        self.assertIn(f"WHEN v_document.attempts >= {ceiling[1]} THEN 'interrupted'", start)
        self.assertIn("RETURN 'closed';", start)
        self.assertIn("SET attempts = d.attempts + 1", start)
        self.assertIn("RETURN 'run';", start)

        ready = self.functions["upload_finish_ready"]
        self.assertIn(
            "IF NOT FOUND OR v_deadline_at IS NULL OR v_deadline_at <= clock_timestamp() THEN RAISE EXCEPTION",
            ready,
        )
        self.assertIn(
            "SET status = 'ready', sha256 = p_sha256, canonical_text_sha256 = p_canonical_text_sha256, "
            "ingested_at = p_at, anchored_at = p_at",
            ready,
        )
        self.assertEqual(ready.count("clock_timestamp()"), 1)
        failed = self.functions["upload_finish_failed"]
        self.assertIn("IF NOT FOUND THEN RETURN false;", failed)
        self.assertIn("SET status = 'failed', sha256 = p_sha256, ingested_at = v_now", failed)
        self.assertIn("failure_reason = CASE WHEN v_deadline_at <= v_now THEN 'deadline' ELSE p_reason END", failed)
        self.assertIn("RETURN true;", failed)


def _widened_failure_reasons(text: str) -> list[str]:
    sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
    widened = re.fullmatch(
        r"ALTER TABLE documents DROP CONSTRAINT documents_failure_reason_check, "
        r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN "
        r"\((\s*'[^']+'(?:,\s*'[^']+')*\s*)\)\);",
        sql,
    )
    assert widened is not None
    return re.findall(r"'([^']+)'", widened[1])


class Migration0061(unittest.TestCase):
    """The document row admits the parse bounds without changing its transitions."""

    def test_only_widens_the_failure_reason_constraint(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0061_upload_parse_reasons.sql"]
        previous = MIGRATIONS[f"{ROOT}/migrations/0060_upload_documents.sql"]
        old = re.search(r"failure_reason IN \(([^)]+)\)", previous)
        assert old is not None
        old_reasons = re.findall(r"'([^']+)'", old[1])
        reasons = _widened_failure_reasons(text)
        self.assertCountEqual(reasons, [*old_reasons, *(BOUND_REASONS - {"members"})])



class Migration0062(unittest.TestCase):
    """Upload-fed identities widen the record's checks without changing its grants."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0062_matters_generation.sql"]
        self.sql = " ".join(line.strip() for line in text.splitlines() if not line.startswith("--")).strip()
        self.sql = " ".join(self.sql.split())

    def test_name_grammar_and_nullable_inputs_are_coupled_to_collection(self) -> None:
        names = ", ".join(f"'{name}'" for name in worker.COLLECTION_NAMES + worker.UPLOAD_COLLECTION_NAMES)
        self.assertIn(f"CHECK (collection IN ({names}))", self.sql)
        for collection, grammar in (
            (worker.COLLECTION_NAMES[0], worker.GENERATION_PATTERN),
            (worker.UPLOAD_COLLECTION_NAMES[0], worker.MATTERS_GENERATION_PATTERN),
        ):
            self.assertIn(f"(collection = '{collection}' AND gen_id ~ '^{grammar}$')", self.sql)
        self.assertIn("octet_length(gen_id) < 255", self.sql)
        self.assertIn("ALTER COLUMN corpus_lockfile DROP NOT NULL", self.sql)
        self.assertIn("ALTER COLUMN pipeline DROP NOT NULL", self.sql)
        self.assertIn(
            "(collection = 'matters' AND corpus_lockfile IS NULL AND pipeline IS NULL "
            "AND cardinality(lockfiles) = 0) OR "
            "(collection = 'caselaw' AND corpus_lockfile IS NOT NULL AND pipeline IS NOT NULL "
            "AND cardinality(lockfiles) > 0 AND lockfiles @> ARRAY[corpus_lockfile])",
            self.sql,
        )

    def test_every_statement_converges_when_run_under_a_new_stem(self) -> None:
        # The original check is unnamed. Its two-column catalog lookup cannot
        # select the replacement or any of the lifecycle constraints.
        discovery = (
            "DO $migration$ DECLARE old_check text; BEGIN "
            "SELECT conname INTO old_check FROM pg_constraint "
            "WHERE conrelid = 'public.index_generations'::regclass AND contype = 'c' "
            "AND cardinality(conkey) = 2 AND conkey @> ARRAY( "
            "SELECT attnum FROM pg_attribute "
            "WHERE attrelid = 'public.index_generations'::regclass "
            "AND attname IN ('corpus_lockfile', 'lockfiles') ); "
            "IF FOUND THEN EXECUTE format('ALTER TABLE public.index_generations "
            "DROP CONSTRAINT IF EXISTS %I', old_check); END IF; END $migration$;"
        )
        self.assertEqual(self.sql.count(discovery), 1)
        statements = [statement.strip() for statement in self.sql.replace(discovery, "").split(";") if statement.strip()]
        dropped: set[str] = set()
        prefix = "ALTER TABLE index_generations "
        for statement in statements:
            self.assertTrue(statement.startswith(prefix), statement)
            operation = statement.removeprefix(prefix)
            if match := re.fullmatch(r"DROP CONSTRAINT IF EXISTS (\w+)", operation):
                dropped.add(match[1])
            elif match := re.fullmatch(r"ADD CONSTRAINT (\w+) CHECK \(.+\)", operation):
                self.assertIn(match[1], dropped)
                dropped.remove(match[1])
            else:
                self.assertIn(operation, (
                    "ALTER COLUMN corpus_lockfile DROP NOT NULL",
                    "ALTER COLUMN pipeline DROP NOT NULL",
                ))
        self.assertEqual(dropped, set())


class Migration0063(unittest.TestCase):
    """The document row admits and reopens attempts for upload type refusals."""

    def test_widens_the_failure_reason_constraint(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0061_upload_parse_reasons.sql"]
        text = MIGRATIONS[f"{ROOT}/migrations/0063_upload_type_refusals.sql"]
        old_reasons = _widened_failure_reasons(previous)
        ddl = text.split("CREATE OR REPLACE FUNCTION", 1)[0]
        reasons = _widened_failure_reasons(ddl)
        self.assertCountEqual(reasons, [*old_reasons, *(REFUSAL_REASONS - set(old_reasons))])

    def test_upload_open_changes_only_the_reopen_condition(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0060_upload_documents.sql"]
        text = MIGRATIONS[f"{ROOT}/migrations/0063_upload_type_refusals.sql"]
        old = re.search(r"^CREATE FUNCTION upload_open\(.*?^\$function\$;", previous, re.MULTILINE | re.DOTALL)
        new = re.search(r"^CREATE OR REPLACE FUNCTION upload_open\(.*?^\$function\$;", text, re.MULTILINE | re.DOTALL)
        assert old is not None and new is not None
        condition = r"v_document\.failure_reason NOT IN \(([^)]+)\)"
        old_condition = re.search(condition, old[0])
        new_condition = re.search(condition, new[0])
        assert old_condition is not None and new_condition is not None
        reopened = re.findall(r"'([^']+)'", new_condition[1])
        self.assertCountEqual(reopened, ["deadline", "interrupted", *RECHECKED_REASONS])
        self.assertNotIn("empty", reopened)
        self.assertNotIn("zeros", reopened)
        self.assertEqual(
            new[0].replace("CREATE OR REPLACE FUNCTION", "CREATE FUNCTION", 1)
            .replace(new_condition[0], old_condition[0], 1),
            old[0],
        )
        grants = re.findall(
            r"^(?:ALTER FUNCTION|REVOKE ALL ON FUNCTION|GRANT EXECUTE ON FUNCTION) upload_open\([^\n]+;$",
            previous, re.MULTILINE,
        )
        self.assertEqual(len(grants), 3)
        self.assertEqual(text[new.end():].strip().splitlines(), grants)


class Migration0064(unittest.TestCase):
    """The sibling reads only the corpus, with mixed tables under row security."""

    MIXED = ("documents", "sections", "anchors", "chunks")
    PROFILES = "profile IN ('caselaw', 'authority')"
    CASE_LAW_ONLY = {
        "opinions": "only the case-law ingest writes a row; an upload writes none",
        "section_authors": "only the case-law author pass writes a row; an upload writes none",
        "section_forms": "only the case-law form pass writes a row; an upload writes none",
        "citations": "only the case-law citation pass writes a row; an upload writes none",
        "citation_picks": "only the case-law ingest picks a target for a shared reporter cite",
        "citation_signals": "only the case-law treatment pass writes a row; an upload writes none",
    }

    @staticmethod
    def _sql(text: str) -> str:
        text = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
        return " ".join(text.split())

    def setUp(self) -> None:
        self.migrations = {
            path.name: path.read_text(encoding="utf-8")
            for path in sorted((ROOT / "migrations").glob("*.sql"))
        }
        self.sql = self._sql(self.migrations["0064_sibling_reader.sql"])

    def _assert_grants(self, migrations: Mapping[str, str]) -> None:
        expected = set(self.MIXED) | self.CASE_LAW_ONLY.keys()
        granted: set[str] = set()
        document_references: set[str] = set()
        schema_usage = False
        grant = re.compile(r"\b(ALTER DEFAULT PRIVILEGES(?: [^;]+?)? )?GRANT ([^;]+?) TO ([^;]+);", re.I)
        for migration, text in migrations.items():
            sql = re.sub(r"\s*\.\s*", ".", self._sql(text).replace('"', "")).lower()
            for table, definition in re.findall(r"\bcreate table (?:if not exists )?([\w.]+)\s*\(([^;]+);", sql):
                if re.search(r"\breferences (?:public\.)?documents\b", definition):
                    document_references.add(table.removeprefix("public."))
            for default, privilege, grantees in grant.findall(sql):
                recipients = re.split(r" with | granted by ", grantees, maxsplit=1)[0]
                roles = {role.strip().removeprefix("group ") for role in recipients.split(",")}
                if roles.isdisjoint({"gideon_ro_sibling", "public"}):
                    continue
                detail = f"{migration}: {privilege} TO {grantees}"
                self.assertFalse(default, detail)
                self.assertEqual(grantees, recipients, detail)
                if privilege == "usage on schema public":
                    schema_usage = schema_usage or "gideon_ro_sibling" in roles
                    continue
                tables = re.fullmatch(r"select on (?:table )?((?:[\w.]+\s*,\s*)*[\w.]+)", privilege)
                self.assertIsNotNone(tables, detail)
                assert tables is not None
                granted.update(table.strip().removeprefix("public.") for table in tables[1].split(","))
            for privilege, grantees in re.findall(r"\brevoke ([^;]+?) from ([^;]+);", sql):
                self.assertNotRegex(grantees, r"\bgideon_ro_sibling\b", f"{migration}: {privilege}")

        self.assertTrue(schema_usage, "public: missing sibling schema USAGE")
        for table in sorted((granted & document_references) - set(self.MIXED)):
            self.assertIn(table, self.CASE_LAW_ONLY, f"{table}: references documents without a case-law-only declaration")
        self.assertEqual(granted, expected, "The sibling's granted tables must match their declarations.")

    def _assert_policies(self, migrations: Mapping[str, str]) -> None:
        enabled: set[str] = set()
        policies: dict[str, dict[str, str]] = {table: {} for table in self.MIXED}
        for migration, text in migrations.items():
            sql = re.sub(r"\s*\.\s*", ".", self._sql(text).replace('"', ""))
            for relation, operation in re.findall(
                r"\bALTER TABLE (?:IF EXISTS )?(?:ONLY )?([\w.]+) ([^;]+);", sql, re.I,
            ):
                table = relation.lower().removeprefix("public.")
                if table not in self.MIXED:
                    continue
                self.assertNotRegex(
                    operation.upper(), r"(?:^|,\s*)(?:FORCE|DISABLE) ROW LEVEL SECURITY\b",
                    f"{migration}: {table}",
                )
                if re.search(r"(?:^|,\s*)ENABLE ROW LEVEL SECURITY\b", operation, re.I):
                    enabled.add(table)
            for action, name, relation, body in re.findall(
                r"\b(CREATE|DROP|ALTER) POLICY (?:IF EXISTS )?(\w+) ON ([\w.]+)([^;]*);", sql, re.I,
            ):
                table = relation.lower().removeprefix("public.")
                if table not in self.MIXED:
                    continue
                if action.upper() == "DROP":
                    policies[table].pop(name, None)
                elif action.upper() == "CREATE":
                    self.assertNotIn(name, policies[table], f"{migration}: {table}")
                    policies[table][name] = body.strip()
                else:
                    self.fail(f"{migration}: {table}: altered policy {name}")
            # A migration is one transaction. A drop and recreation within it
            # can converge, but no committed version may lose either policy.
            if enabled or any(policies.values()):
                self._assert_policy_state(enabled, policies)
        self._assert_policy_state(enabled, policies)

    def _assert_case_law_only_rows(self, migrations: Mapping[str, str]) -> None:
        function = "case_law_only_row"
        definition = (
            f"CREATE OR REPLACE FUNCTION public.{function}() RETURNS trigger LANGUAGE plpgsql "
            "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$ "
            "BEGIN IF NOT EXISTS ( SELECT 1 FROM public.documents "
            f"WHERE doc_id = NEW.doc_id AND {self.PROFILES} ) THEN "
            "RAISE EXCEPTION '% requires a caselaw or authority document', TG_TABLE_NAME "
            "USING ERRCODE = 'PGC01'; END IF; RETURN NEW; END; $function$;"
        )
        defined = False
        bound: set[str] = set()
        required: set[str] = set()
        for migration, text in migrations.items():
            sql = re.sub(r"\s*\.\s*", ".", self._sql(text).replace('"', ""))
            for match in re.finditer(
                rf"\b(CREATE(?: OR REPLACE)?|ALTER|DROP) FUNCTION (?:IF EXISTS )?(?:public\.)?{function}\b",
                sql, re.I,
            ):
                detail = f"{migration}: {function}"
                if match[1].upper() == "ALTER":
                    owner = f"ALTER FUNCTION public.{function}() OWNER TO gideon;"
                    self.assertTrue(sql.startswith(owner, match.start()), detail)
                else:
                    self.assertTrue(sql.startswith(definition, match.start()), detail)
                    defined = True

            for relation, operation in re.findall(
                r"\bALTER TABLE (?:IF EXISTS )?(?:ONLY )?([\w.]+) ([^;]+);", sql, re.I,
            ):
                table = relation.lower().removeprefix("public.")
                if table in self.CASE_LAW_ONLY:
                    self.assertNotRegex(
                        operation.upper(),
                        rf"\b(?:DISABLE|ENABLE (?:REPLICA|ALWAYS)) TRIGGER (?:ALL|USER|{function.upper()})\b",
                        f"{migration}: {table}",
                    )
            for action, events, relation, body in re.findall(
                rf"\b(CREATE(?: OR REPLACE)?|DROP|ALTER) TRIGGER (?:IF EXISTS )?{function} "
                r"(?:([^;]+?) )?ON ([\w.]+)([^;]*);", sql, re.I,
            ):
                table = relation.lower().removeprefix("public.")
                if table not in self.CASE_LAW_ONLY:
                    continue
                detail = f"{migration}: {table}"
                if action.upper() == "DROP":
                    bound.discard(table)
                else:
                    self.assertTrue(action.upper().startswith("CREATE"), detail)
                    self.assertEqual(events, "BEFORE INSERT OR UPDATE OF doc_id", detail)
                    self.assertEqual(body.strip(), f"FOR EACH ROW EXECUTE FUNCTION public.{function}()", detail)
                    required.add(table)
                    bound.add(table)
            # A drop and recreation may share a transaction.
            for table in sorted(required - bound):
                self.fail(f"{migration}: {table}: missing {function} trigger")
            if bound:
                self.assertTrue(defined, f"{migration}: missing {function} function")
        for table in self.CASE_LAW_ONLY:
            self.assertIn(table, bound, f"{table}: missing {function} trigger")

    def _assert_policy_state(self, enabled: set[str], policies: Mapping[str, dict[str, str]]) -> None:
        self.assertEqual(enabled, set(self.MIXED), "Missing row security on mixed tables.")
        for table in self.MIXED:
            condition = self.PROFILES if table == "documents" else (
                f"EXISTS ( SELECT 1 FROM public.documents AS d WHERE d.doc_id = {table}.doc_id "
                f"AND d.{self.PROFILES} )"
            )
            self.assertCountEqual(
                policies[table].values(),
                (
                    "AS PERMISSIVE FOR ALL TO PUBLIC USING (true) WITH CHECK (true)",
                    f"AS RESTRICTIVE FOR ALL TO gideon_ro_sibling USING ({condition})",
                ),
                f"{table}: keep both policies with their written profile list and unchanged reach.",
            )

    def test_every_statement_converges_when_run_under_a_new_stem(self) -> None:
        statements = [statement.strip() for statement in self.sql.split(";") if statement.strip()]
        self.assertRegex(statements[0], r"^SET LOCAL lock_timeout = '[1-9][0-9]*s'$")
        dropped: set[tuple[str, str]] = set()
        for statement in statements[1:]:
            if statement.startswith("GRANT "):
                continue
            if statement in {f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY" for table in self.MIXED}:
                continue
            if match := re.fullmatch(r"DROP POLICY IF EXISTS (\w+) ON (\w+)", statement):
                self.assertIn(match[2], self.MIXED)
                dropped.add((match[1], match[2]))
            elif match := re.fullmatch(r"CREATE POLICY (\w+) ON (\w+) AS .+", statement):
                key = (match[1], match[2])
                self.assertIn(key, dropped, statement)
                dropped.remove(key)
            else:
                self.fail(f"Non-converging statement: {statement}")
        self.assertEqual(dropped, set())

    def test_the_role_has_only_the_named_grants_and_mixed_table_policies(self) -> None:
        self._assert_grants(self.migrations)
        self._assert_policies(self.migrations)
        self.assertNotRegex(self.sql.upper(), r"\bREVOKE\b")
        renumbered = {**self.migrations, "fixture.sql": self.migrations["0064_sibling_reader.sql"]}
        self._assert_grants(renumbered)
        self._assert_policies(renumbered)

    def test_case_law_only_rows_survive_a_renumbered_migration(self) -> None:
        self._assert_case_law_only_rows(self.migrations)
        renumbered = {**self.migrations, "fixture.sql": self.migrations["0084_case_law_only_rows.sql"]}
        self._assert_case_law_only_rows(renumbered)

    def test_a_case_law_only_table_without_the_trigger_fails_by_name(self) -> None:
        migrations = {**self.migrations, "fixture.sql": (
            "CREATE TABLE fixture_notes (doc_id text REFERENCES public.documents(doc_id)); "
            "GRANT SELECT ON TABLE fixture_notes TO gideon_ro_sibling;"
        )}
        with patch.object(self, "CASE_LAW_ONLY", {"fixture_notes": "fixture", **self.CASE_LAW_ONLY}):
            self._assert_grants(migrations)
            with self.assertRaisesRegex(AssertionError, "fixture_notes: missing case_law_only_row trigger"):
                self._assert_case_law_only_rows(migrations)

    def test_each_unapproved_trigger_change_fails_naming_its_table(self) -> None:
        for table in self.CASE_LAW_ONLY:
            trigger = (
                "CREATE OR REPLACE TRIGGER case_law_only_row "
                f"BEFORE INSERT OR UPDATE OF doc_id ON public.{table} "
                "FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row();"
            )
            binding = [stem for stem, text in self.migrations.items() if trigger in self._sql(text)]
            self.assertEqual(len(binding), 1, table)
            stem, migration = binding[0], self._sql(self.migrations[binding[0]])
            for sql in (
                f"DROP TRIGGER case_law_only_row ON public.{table};",
                f"ALTER TABLE public.{table} DISABLE TRIGGER case_law_only_row;",
                f"ALTER TABLE {table} DISABLE TRIGGER ALL;",
                f"ALTER TABLE {table} DISABLE TRIGGER USER;",
                f"ALTER TABLE {table} ENABLE REPLICA TRIGGER case_law_only_row;",
                f"ALTER TABLE {table} ENABLE ALWAYS TRIGGER case_law_only_row;",
                trigger.replace("BEFORE", "AFTER"),
                trigger.replace("INSERT OR UPDATE OF doc_id", "INSERT"),
                trigger.replace("UPDATE OF doc_id", "UPDATE"),
                trigger.replace("FOR EACH ROW", "FOR EACH STATEMENT"),
                trigger.replace("public.case_law_only_row()", "public.fixture_trigger()"),
            ):
                with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, f"fixture.sql: {table}"):
                    self._assert_case_law_only_rows({**self.migrations, "fixture.sql": sql})
            with self.subTest(missing=table), self.assertRaisesRegex(AssertionError, f"{table}: missing"):
                self._assert_case_law_only_rows({**self.migrations, stem: migration.replace(trigger, "")})

    def test_each_unapproved_function_change_fails_naming_the_function(self) -> None:
        migration = self._sql(self.migrations["0084_case_law_only_rows.sql"])
        start = migration.index("CREATE OR REPLACE FUNCTION")
        definition = migration[start:migration.index("$function$;") + len("$function$;")]
        for sql in (
            definition.replace(self.PROFILES, "profile NOT IN ('matter')"),
            definition.replace(self.PROFILES, "profile <> 'matter'"),
            definition.replace(self.PROFILES, "profile IN ('caselaw', 'authority', 'fixture')"),
            definition.replace("SECURITY DEFINER", "SECURITY INVOKER"),
            "DROP FUNCTION public.case_law_only_row() CASCADE;",
            "ALTER FUNCTION public.case_law_only_row() OWNER TO fixture_role;",
            "ALTER FUNCTION public.case_law_only_row() SET search_path = public;",
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, "fixture.sql: case_law_only_row"):
                self._assert_case_law_only_rows({**self.migrations, "fixture.sql": sql})

    def test_each_unapproved_grant_fails_naming_its_target(self) -> None:
        for target, sql in (
            ("fixture_table", "GRANT SELECT ON TABLE public.fixture_table TO gideon_ro_sibling;"),
            ("fixture_notes: references documents", (
                "CREATE TABLE fixture_notes (doc_id text REFERENCES public.documents(doc_id)); "
                "GRANT SELECT ON TABLE fixture_notes TO gideon_ro_sibling;"
            )),
            ("documents", "GRANT UPDATE ON TABLE documents TO gideon_ro_sibling;"),
            ("documents", "GRANT SELECT (doc_id) ON TABLE documents TO gideon_ro_sibling;"),
            ("public", "GRANT CREATE ON SCHEMA public TO gideon_ro_sibling;"),
            ("fixture_function", "GRANT EXECUTE ON FUNCTION fixture_function() TO gideon_ro_sibling;"),
            ("fixture_sequence", "GRANT USAGE ON SEQUENCE fixture_sequence TO gideon_ro_sibling;"),
            ("tables", "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO gideon_ro_sibling;"),
            ("documents", "GRANT SELECT ON TABLE documents TO gideon_ro_sibling WITH GRANT OPTION;"),
            ("fixture_role", "GRANT fixture_role TO gideon_ro_sibling;"),
            ("fixture_table", "GRANT SELECT ON TABLE fixture_table TO PUBLIC;"),
            ("chunks", "REVOKE SELECT ON TABLE chunks FROM gideon_ro_sibling;"),
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, target):
                self._assert_grants({**self.migrations, "fixture.sql": sql})
        for missing, fragment in (
            ("public", "GRANT USAGE ON SCHEMA public TO gideon_ro_sibling;"),
            ("opinions", "opinions, "),
        ):
            with self.subTest(missing=missing), self.assertRaisesRegex(AssertionError, missing):
                self._assert_grants({
                    **self.migrations, "0064_sibling_reader.sql": self.sql.replace(fragment, ""),
                })

    def test_each_unapproved_policy_change_fails_naming_its_table(self) -> None:
        for table in self.MIXED:
            for sql in (
                f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY;",
                f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;",
                f"DROP POLICY all_rows ON {table};",
                f"DROP POLICY sibling_public_rows ON {table};",
                f"CREATE POLICY fixture_policy ON {table} FOR ALL TO PUBLIC USING (true);",
                f"CREATE POLICY all_rows ON {table} FOR ALL TO PUBLIC USING (true);",
                f"ALTER POLICY sibling_public_rows ON {table} USING (true);",
            ):
                with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, table):
                    self._assert_policies({**self.migrations, "fixture.sql": sql})
            with self.subTest(table=table), self.assertRaisesRegex(AssertionError, table):
                self._assert_policies({
                    **self.migrations,
                    "0064_sibling_reader.sql": self.sql.replace(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;", ""),
                })
        for role, condition in (
            ("PUBLIC", "profile IN ('caselaw', 'authority')"),
            ("gideon_ro_sibling, PUBLIC", "profile IN ('caselaw', 'authority')"),
            ("gideon_ro_sibling", "profile NOT IN ('matter')"),
            ("gideon_ro_sibling", "profile <> 'matter'"),
            ("gideon_ro_sibling", "profile IN ('caselaw', 'authority', 'matter')"),
        ):
            sql = (
                "DROP POLICY sibling_public_rows ON documents; "
                f"CREATE POLICY sibling_public_rows ON documents AS RESTRICTIVE FOR ALL TO {role} "
                f"USING ({condition});"
            )
            with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, "documents"):
                self._assert_policies({**self.migrations, "fixture.sql": sql})
        for body in (
            "AS PERMISSIVE FOR SELECT TO PUBLIC USING (true)",
            "AS PERMISSIVE FOR ALL TO gideon_ro_sibling USING (true) WITH CHECK (true)",
            "AS PERMISSIVE FOR ALL TO PUBLIC USING (true) WITH CHECK (false)",
        ):
            sql = f"DROP POLICY all_rows ON sections; CREATE POLICY all_rows ON sections {body};"
            with self.subTest(sql=sql), self.assertRaisesRegex(AssertionError, "sections"):
                self._assert_policies({**self.migrations, "fixture.sql": sql})
        for table in self.MIXED[1:]:
            with self.subTest(table=table), self.assertRaisesRegex(AssertionError, table):
                self._assert_policies({
                    **self.migrations, "fixture.sql": self.sql.replace(f"d.doc_id = {table}.doc_id", "true"),
                })

    def test_no_copy_from_targets_a_mixed_table(self) -> None:
        tables = "|".join(self.MIXED)
        copy_from = re.compile(
            rf"\bCOPY\s+(?:public\s*\.\s*)?(?:{tables})\b\s*(?:\([^)]*\)\s*)?FROM\b", re.I,
        )
        for path in (ROOT / "gideon").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotRegex(node.value.replace('"', ""), copy_from, str(path))

    def test_no_migration_or_product_string_names_session_replication_role(self) -> None:
        setting = re.compile(r"\bsession_replication_role\b", re.I)
        for migration, text in self.migrations.items():
            self.assertNotRegex(text, setting, migration)
        for path in (ROOT / "gideon").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertNotRegex(node.value, setting, str(path))


class Migration0065(unittest.TestCase):
    """The matter binding record and its schema-owned queue requests."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/{worker.BINDING_MIGRATION_STEM}.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(r"CREATE OR REPLACE FUNCTION public\.(binding_\w+)(\(.*?\$function\$;)", self.sql))

    def test_every_create_converges_when_run_under_a_new_stem(self) -> None:
        creates = re.findall(r"\bCREATE (?:UNIQUE )?\w+(?: \w+ \w+)?", self.sql)
        self.assertEqual(creates, [
            "CREATE TABLE IF NOT", "CREATE TABLE IF NOT", "CREATE INDEX IF NOT",
            "CREATE OR REPLACE FUNCTION", "CREATE OR REPLACE FUNCTION",
        ])
        self.assertNotRegex(self.sql, r"\bDROP\b|\bADD (?:COLUMN|CONSTRAINT)\b")

    def test_tables_hold_tenant_grammar_and_binding_state(self) -> None:
        bounded_id = TRIP_CHAT_ID_PATTERN.pattern
        self.assertEqual(worker.TENANT_PATTERN, f"(session:)?{bounded_id}")
        ddl = self.sql.split("CREATE OR REPLACE FUNCTION", 1)[0]
        states = ", ".join(f"'{state}'" for state in worker.BINDING_STATES)
        for clause in (
            "CREATE TABLE IF NOT EXISTS kb_registry (",
            f"kb_id text PRIMARY KEY CHECK (kb_id ~ '^{worker.TENANT_PATTERN}$')",
            "profile text NOT NULL CHECK (profile = 'matter')",
            "retention_class text NOT NULL CHECK (retention_class IN ('session', 'matter'))",
            "CHECK ((retention_class = 'session') = (kb_id LIKE 'session:%'))",
            f"created_by text NOT NULL CHECK (created_by ~ '^{bounded_id}$')",
            "created_at timestamptz NOT NULL DEFAULT now()",
            "expires_at timestamptz,",
            "CREATE TABLE IF NOT EXISTS kb_documents (",
            "kb_id text NOT NULL REFERENCES public.kb_registry(kb_id)",
            "doc_id text NOT NULL REFERENCES public.documents(doc_id)",
            f"added_by text NOT NULL CHECK (added_by ~ '^{bounded_id}$')",
            "added_at timestamptz NOT NULL DEFAULT now()",
            f"state text NOT NULL CHECK (state IN ({states}))",
            "indexed_at timestamptz, CHECK ((state = 'indexed') = (indexed_at IS NOT NULL))",
            "PRIMARY KEY (kb_id, doc_id)",
            "CREATE INDEX IF NOT EXISTS kb_documents_doc_id_idx ON public.kb_documents (doc_id);",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, ddl)

    def test_definers_and_grants_are_limited_to_the_worker(self) -> None:
        signatures = {
            "binding_open": "p_kb_id text, p_doc_id text, p_added_by text",
            "binding_close": "p_kb_id text, p_doc_id text",
        }
        self.assertEqual(self.functions.keys(), signatures.keys())
        grants = []
        for name, parameters in signatures.items():
            with self.subTest(function=name):
                self.assertTrue(self.functions[name].startswith(
                    f"({parameters}) RETURNS text LANGUAGE plpgsql SECURITY DEFINER "
                    "SET search_path = pg_catalog, public, pg_temp AS $function$"
                ))
                types = ", ".join(parameter.split()[-1] for parameter in parameters.split(", "))
                signature = f"public.{name}({types})"
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
                grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            *grants,
            f"GRANT SELECT, UPDATE, DELETE ON TABLE public.kb_documents TO {worker.WORKER_ROLE};",
            f"GRANT SELECT ON TABLE public.kb_registry TO {worker.WORKER_ROLE};",
            f"GRANT DELETE ON TABLE public.chunk_embeddings TO {worker.WORKER_ROLE};",
        ])

    def test_defer_rows_match_the_binding_identity_and_deduplicate_waiting_jobs(self) -> None:
        self.assertEqual(worker.BINDING_PRIORITY, upload.UPLOAD_PRIORITY)
        documents = MIGRATIONS[f"{ROOT}/migrations/0010_documents_opinions.sql"]
        doc_id = re.search(r"doc_id text PRIMARY KEY CHECK \(doc_id ~ '([^']+)'\)", documents)
        assert doc_id is not None
        for name, task in (("binding_open", worker.BIND_TASK), ("binding_close", worker.UNBIND_TASK)):
            with self.subTest(function=name):
                function = self.functions[name]
                self.assertIn(f"IF p_kb_id IS NULL OR p_kb_id !~ '^{worker.TENANT_PATTERN}$' THEN RAISE EXCEPTION", function)
                self.assertIn(f"IF p_doc_id IS NULL OR p_doc_id !~ '{doc_id[1]}' THEN RAISE EXCEPTION", function)
                self.assertIn("v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', p_doc_id);", function)
                self.assertIn(
                    "NOT EXISTS ( SELECT 1 FROM public.procrastinate_jobs AS j "
                    f"WHERE j.status = 'todo' AND j.task_name = '{task}' AND j.args = v_args ) THEN",
                    function,
                )
                defer = (
                    "v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[ "
                    f"ROW('{worker.BINDING_QUEUE}', '{task}', {worker.BINDING_PRIORITY}, p_doc_id, NULL, v_args, NULL) "
                    "]::public.procrastinate_job_to_defer_v1[]))[1];"
                )
                self.assertIn(defer, function)
                self.assertLess(function.rindex("FOR UPDATE"), function.index(defer))
                self.assertIn("IF v_job_id IS NULL THEN RAISE EXCEPTION", function)

    def test_open_locks_and_returns_the_binding_state(self) -> None:
        function = self.functions["binding_open"]
        pending, indexed, removing = worker.BINDING_STATES
        self.assertEqual(worker.BINDING_OPEN_ANSWERS, (pending, indexed))
        for clause in (
            f"IF p_added_by IS NULL OR p_added_by !~ '^{TRIP_CHAT_ID_PATTERN.pattern}$' THEN RAISE EXCEPTION",
            "SELECT 1 FROM public.documents AS d WHERE d.doc_id = p_doc_id AND d.profile = 'matter'",
            "INSERT INTO public.kb_registry (kb_id, profile, retention_class, created_by) "
            "VALUES (p_kb_id, 'matter', CASE WHEN p_kb_id LIKE 'session:%' THEN 'session' ELSE 'matter' END, p_added_by) "
            "ON CONFLICT (kb_id) DO NOTHING; "
            "PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;",
            "LOOP INSERT INTO public.kb_documents (kb_id, doc_id, added_by, state) "
            f"VALUES (p_kb_id, p_doc_id, p_added_by, '{pending}') ON CONFLICT (kb_id, doc_id) DO NOTHING; "
            "SELECT b.state INTO v_state FROM public.kb_documents AS b "
            "WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id FOR UPDATE; EXIT WHEN FOUND; END LOOP;",
            f"IF v_state = '{removing}' THEN UPDATE public.kb_documents AS b SET state = '{pending}', indexed_at = NULL "
            "WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id RETURNING b.state INTO v_state; END IF;",
            f"IF v_state = '{pending}' AND NOT EXISTS",
            "RETURN v_state;",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, function)

    def test_close_locks_marks_removing_and_returns_the_answer(self) -> None:
        function = self.functions["binding_close"]
        self.assertCountEqual(re.findall(r"RETURN '([^']+)';", function), worker.BINDING_CLOSE_ANSWERS)
        removing, absent = worker.BINDING_CLOSE_ANSWERS
        self.assertIn(removing, worker.BINDING_STATES)
        self.assertIn(
            "PERFORM 1 FROM public.kb_documents AS b WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id FOR UPDATE; "
            f"IF NOT FOUND THEN RETURN '{absent}'; END IF;",
            function,
        )
        self.assertIn(
            f"UPDATE public.kb_documents AS b SET state = '{removing}', indexed_at = NULL "
            "WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id;",
            function,
        )
        self.assertTrue(function.endswith(f"RETURN '{removing}'; END; $function$;"))


class Migration0066(unittest.TestCase):
    """Spreadsheet rows and sections widen the existing record shapes."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0066_sheet_rows.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.statements = [statement.strip() for statement in sql.split(";") if statement.strip()]
        self.assertEqual(len(self.statements), 3)

    def _original_values(self, filename: str, column: str) -> list[str]:
        text = (ROOT / "migrations" / filename).read_text()
        match = re.search(rf"{column} IN \(([^)]+)\)", text)
        assert match is not None
        return re.findall(r"'([^']+)'", match[1])

    def test_every_added_constraint_is_dropped_first(self) -> None:
        """The sibling holds this migration under its earlier number, so a second run converges."""
        for statement in self.statements:
            added = re.findall(r"ADD CONSTRAINT (\w+)", statement)
            dropped = re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", statement)
            self.assertTrue(added)
            self.assertEqual(added, dropped)

    def test_anchor_kind_and_required_attributes(self) -> None:
        kinds = [*self._original_values("0012_anchors.sql", "kind"), "sheet_row"]
        original = worker.ANCHOR_KINDS[:worker.ANCHOR_KINDS.index("sheet_row") + 1]
        self.assertEqual(tuple(kinds), original)
        names = ", ".join(f"'{kind}'" for kind in kinds)
        self.assertEqual(self.statements[0], (
            "ALTER TABLE anchors DROP CONSTRAINT IF EXISTS anchors_kind_check, "
            "DROP CONSTRAINT IF EXISTS anchors_sheet_row_attrs_check, "
            f"ADD CONSTRAINT anchors_kind_check CHECK (kind IN ( {names} )), "
            "ADD CONSTRAINT anchors_sheet_row_attrs_check CHECK ( "
            "kind <> 'sheet_row' OR COALESCE( jsonb_typeof(attrs -> 'scheme') = 'string' AND "
            "jsonb_typeof(attrs -> 'cells') = 'array', false ) )"
        ))

    def test_section_type_widening_matches_the_sheet_types(self) -> None:
        for relation, filename, statement in zip(
            ("sections", "chunks"), ("0011_sections.sql", "0016_chunks.sql"),
            self.statements[1:], strict=True,
        ):
            with self.subTest(relation=relation):
                previous = self._original_values(filename, "section_type")
                self.assertEqual(tuple(previous), worker.SECTION_TYPES)
                self.assertTrue(set(previous).isdisjoint(sheets.UPLOAD_SECTION_TYPES))
                constraint = f"{relation}_section_type_check"
                match = re.fullmatch(
                    rf"ALTER TABLE {relation} DROP CONSTRAINT IF EXISTS {constraint}, "
                    rf"ADD CONSTRAINT {constraint} CHECK \(section_type IN \(([^)]+)\)\)",
                    statement,
                )
                assert match is not None
                values = re.findall(r"'([^']+)'", match[1])
                self.assertEqual(values, [*previous, *sheets.UPLOAD_SECTION_TYPES])


class Migration0067(unittest.TestCase):
    """The search room, held reservations, and guarded upload and binding transitions."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0067_search_room.sql"]
        self.assertIn(
            "Lock order: tenant registry row, document row, binding row, room row last.",
            text,
        )
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(
            r"CREATE OR REPLACE FUNCTION public\.(\w+)(\(.*?\$function\$;)", self.sql,
        ))

    def test_singleton_starts_unread_and_preserves_the_counter_on_a_rerun(self) -> None:
        table = self.sql.split("CREATE OR REPLACE FUNCTION", 1)[0]
        for clause in (
            "CREATE TABLE IF NOT EXISTS search_room (",
            "id smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1)",
            "ceiling_chunks bigint CHECK (ceiling_chunks >= 0)",
            "margin_chunks bigint CHECK (margin_chunks >= 0 AND margin_chunks <= ceiling_chunks)",
            "matters_points bigint CHECK (matters_points >= 0)",
            "other_points bigint CHECK (other_points >= 0)",
            "read_at timestamptz, valid_until timestamptz",
            "reserved_chunks bigint NOT NULL DEFAULT 0 CHECK (reserved_chunks >= 0)",
            "INSERT INTO public.search_room (id) VALUES (1) ON CONFLICT (id) DO NOTHING;",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, table)

    def test_room_left_uses_the_larger_matter_holding_and_requires_a_reading(self) -> None:
        self.assertIn(
            "SELECT CASE WHEN (p_room).read_at IS NOT NULL THEN "
            "(p_room).ceiling_chunks - (p_room).margin_chunks - (p_room).other_points "
            "- greatest((p_room).reserved_chunks, (p_room).matters_points) END;",
            self.functions["room_left"],
        )

    def test_room_read_validates_all_figures_and_updates_only_the_reading(self) -> None:
        function = self.functions["room_read"]
        self.assertIn(
            "IF (p_ceiling_chunks >= 0 AND p_margin_chunks >= 0 "
            "AND p_margin_chunks <= p_ceiling_chunks AND p_matters_points >= 0 "
            "AND p_other_points >= 0 AND p_valid_seconds > 0) IS NOT TRUE THEN "
            "RAISE EXCEPTION 'invalid search room reading'; END IF;",
            function,
        )
        self.assertIn("v_read_at timestamptz := clock_timestamp();", function)
        self.assertIn(
            "UPDATE public.search_room SET ceiling_chunks = p_ceiling_chunks, "
            "margin_chunks = p_margin_chunks, matters_points = p_matters_points, "
            "other_points = p_other_points, read_at = v_read_at, "
            "valid_until = v_read_at + make_interval(secs => p_valid_seconds) WHERE id = 1;",
            function,
        )
        self.assertNotIn("reserved_chunks", function)

    def test_only_the_worker_can_read_and_write_a_reading(self) -> None:
        for name, types in (
            ("room_left", "public.search_room"),
            ("room_read", "bigint, bigint, bigint, bigint, integer"),
        ):
            with self.subTest(function=name):
                signature = f"public.{name}({types})"
                self.assertIn(
                    "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp",
                    self.functions[name],
                )
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+(?:room_left|room_read|search_room)[^;]*;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION public.room_read(bigint, bigint, bigint, bigint, integer) TO {worker.WORKER_ROLE};",
            f"GRANT SELECT ON TABLE public.search_room TO {worker.WORKER_ROLE};",
        ])

    def test_document_size_is_nullable_and_reserved_only_for_processing_or_ready_matters(self) -> None:
        self.assertIn(
            "ALTER TABLE documents ADD COLUMN IF NOT EXISTS room_chunks bigint, "
            "DROP CONSTRAINT IF EXISTS documents_room_chunks_check, "
            "ADD CONSTRAINT documents_room_chunks_check CHECK ( room_chunks IS NULL OR ( "
            "profile = 'matter' AND status IN ('processing', 'ready') AND room_chunks >= 0 ) ),",
            self.sql,
        )

    def test_failure_reason_constraint_preserves_every_reason_and_admits_room(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0063_upload_type_refusals.sql"]
        old_reasons = _widened_failure_reasons(previous.split("CREATE OR REPLACE FUNCTION", 1)[0])
        widened = re.search(
            r"DROP CONSTRAINT IF EXISTS documents_failure_reason_check, "
            r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)\);",
            self.sql,
        )
        assert widened is not None
        reasons = re.findall(r"'([^']+)'", widened[1])
        self.assertEqual(reasons, [*old_reasons, room.ROOM_REASON])
        # A later migration widens the same constraint for the archive reader's reasons.
        later = re.search(
            r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)\);",
            MIGRATIONS[f"{ROOT}/migrations/0077_document_members.sql"],
        )
        assert later is not None
        self.assertLessEqual(upload.ROW_FAILURE_REASONS, set(reasons) | set(re.findall(r"'([^']+)'", later[1])))

    def test_upload_definers_keep_their_signatures_and_named_grants(self) -> None:
        signatures = {
            "upload_reserve": ("text, bigint, bigint", worker.WORKER_ROLE),
            "upload_settle": ("text, bigint", worker.WORKER_ROLE),
            "upload_finish_ready": ("text, bigint, text, text, timestamptz", worker.WORKER_ROLE),
            "upload_open": ("text, integer", api.UPLOAD_ROLE),
        }
        grants = []
        for name, (types, role) in signatures.items():
            with self.subTest(function=name):
                function = self.functions[name]
                parameters = function[1:function.index(")")].split(",")
                self.assertEqual(", ".join(parameter.split()[-1] for parameter in parameters), types)
                self.assertIn("SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp", function)
                signature = f"public.{name}({types})"
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
                grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {role};")
        self.assertEqual(re.findall(r"GRANT [^;]+public\.upload_[^;]+;", self.sql), grants)

    def test_reserve_locks_the_current_attempt_before_the_room_and_refuses_unread(self) -> None:
        function = self.functions["upload_reserve"]
        document = (
            "SELECT d.room_chunks INTO v_previous FROM public.documents AS d "
            "WHERE d.doc_id = p_doc_id AND d.profile = 'matter' "
            "AND d.status = 'processing' AND d.job_id = p_job_id FOR UPDATE; "
            "IF NOT FOUND THEN RETURN 'skip'; END IF;"
        )
        reading = (
            "SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE; "
            "IF NOT FOUND OR v_room.valid_until IS NULL OR v_room.valid_until <= clock_timestamp() "
            "THEN RETURN 'unread'; END IF; v_left := public.room_left(v_room); "
            "IF v_left IS NULL THEN RETURN 'unread'; END IF;"
        )
        self.assertIn(document, function)
        self.assertIn(
            "IF p_chunks IS NULL OR p_chunks < 0 THEN RAISE EXCEPTION 'invalid upload chunk count'; END IF;",
            function,
        )
        self.assertIn(reading, function)
        self.assertLess(function.index(document), function.index(reading))
        self.assertEqual(function.count("FOR UPDATE"), 2)
        self.assertLess(function.index(reading), function.index("UPDATE public.documents"))

    def test_reserve_compares_only_the_change_in_holding_before_either_write(self) -> None:
        function = self.functions["upload_reserve"]
        judgment = (
            "SELECT greatest(1, count(*)) INTO v_copies FROM public.kb_documents AS b WHERE b.doc_id = p_doc_id; "
            "v_delta := (p_chunks - coalesce(v_previous, 0)) * v_copies; "
            f"IF v_delta > 0 AND v_delta > v_left THEN RETURN '{room.ROOM_REASON}'; END IF;"
        )
        self.assertIn(judgment, function)
        self.assertNotRegex(function[:function.index(judgment)], r"\b(?:INSERT INTO|UPDATE public\.|DELETE FROM)\b")
        self.assertTrue(function.endswith(
            "UPDATE public.documents AS d SET room_chunks = p_chunks "
            "WHERE d.doc_id = p_doc_id AND d.room_chunks IS DISTINCT FROM p_chunks; "
            "UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks + v_delta "
            "WHERE r.id = 1 AND v_delta <> 0; RETURN 'reserved'; END; $function$;"
        ))
        self.assertEqual(set(re.findall(r"RETURN '([^']+)';", function)), {
            "reserved", room.ROOM_REASON, "unread", "skip",
        })

    def test_settle_checks_the_ready_attempt_against_the_bind_jobs_chunk_predicate(self) -> None:
        function = self.functions["upload_settle"]
        self.assertIn(
            "SELECT d.room_chunks INTO v_chunks FROM public.documents AS d "
            "WHERE d.doc_id = p_doc_id AND d.profile = 'matter' "
            "AND d.status = 'ready' AND d.job_id = p_job_id FOR UPDATE;",
            function,
        )
        count = re.search(r"SELECT count\(\*\) FROM public\.(\w+) AS c WHERE ([^)]+)", function)
        assert count is not None
        bound = binding.CHUNKS_SQL.split(" FROM ", 1)[1].rsplit(" ORDER BY ", 1)[0]
        self.assertEqual(f"{count[1]} WHERE {count[2].replace('c.', '').replace('p_doc_id', '%s').strip()}", bound)
        self.assertIn(
            f"IF NOT FOUND OR v_chunks IS DISTINCT FROM ( {count[0].strip()} ) "
            "THEN RAISE EXCEPTION 'upload settlement refused'; END IF;",
            function,
        )
        self.assertNotRegex(function, r"\b(?:INSERT INTO|UPDATE public\.|DELETE FROM)\b")

    def test_finish_ready_adds_the_reservation_to_the_existing_attempt_guard(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0060_upload_documents.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        old = re.search(r"CREATE FUNCTION upload_finish_ready(\(.*?\$function\$;)", sql)
        assert old is not None
        self.assertEqual(
            self.functions["upload_finish_ready"],
            old[1].replace(
                "AND d.status = 'processing' AND d.job_id = p_job_id FOR UPDATE;",
                "AND d.status = 'processing' AND d.job_id = p_job_id AND d.room_chunks IS NOT NULL FOR UPDATE;",
            ),
        )

    def test_open_checks_room_before_inserting_or_deferring_and_rejoins_existing_attempts(self) -> None:
        function = self.functions["upload_open"]
        lookup = (
            "LOOP SELECT d.* INTO v_document FROM public.documents AS d "
            "WHERE d.doc_id = v_doc_id FOR UPDATE; v_exists := FOUND; IF v_exists THEN "
            "IF v_document.profile <> 'matter' OR v_document.status = 'withdrawn' "
            "THEN RAISE EXCEPTION 'upload document unavailable'; END IF;"
        )
        existing = (
            "RETURN QUERY SELECT v_doc_id, v_document.status, v_document.failure_reason, "
            "v_document.canonical_text_sha256, "
            "CASE WHEN v_document.status = 'processing' THEN v_document.deadline_at END; RETURN; END IF; END IF;"
        )
        refusal = (
            "SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1; "
            "IF v_room.valid_until > clock_timestamp() AND public.room_left(v_room) <= 0 THEN "
            f"RETURN QUERY SELECT v_doc_id, 'failed'::text, '{room.ROOM_REASON}'::text, "
            "NULL::text, NULL::timestamptz; RETURN; END IF;"
        )
        insert = (
            "EXIT WHEN v_exists; INSERT INTO public.documents (doc_id, profile, status, attempts, begun_at) "
            "VALUES (v_doc_id, 'matter', 'processing', 0, clock_timestamp()) "
            "ON CONFLICT ON CONSTRAINT documents_pkey DO NOTHING; EXIT WHEN FOUND; END LOOP;"
        )
        for clause in (lookup, existing, refusal, insert):
            self.assertIn(clause, function)
        self.assertIn("IF v_document.status <> 'failed' OR v_document.failure_reason NOT IN (", function)
        self.assertEqual(function.count("FOR UPDATE"), 1)
        self.assertLess(function.index(lookup), function.index(existing))
        self.assertLess(function.index(existing), function.index(refusal))
        self.assertLess(function.index(refusal), function.index(insert))
        self.assertLess(function.index(insert), function.index("public.procrastinate_defer_jobs_v1"))
        self.assertNotRegex(function[:function.index(insert)], r"\b(?:INSERT INTO|UPDATE public\.|DELETE FROM)\b")

    def test_open_preserves_the_previous_signature_identity_and_defer_and_reopens_room(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0063_upload_type_refusals.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        old = re.search(r"CREATE OR REPLACE FUNCTION upload_open(\(.*?\$function\$;)", sql)
        assert old is not None
        function = self.functions["upload_open"]
        self.assertEqual(function.split("DECLARE", 1)[0], old[1].split("DECLARE", 1)[0])
        self.assertEqual(
            function.split("BEGIN ", 1)[1].split(" LOOP ", 1)[0],
            old[1].split("BEGIN ", 1)[1].split(" INSERT INTO ", 1)[0],
        )
        condition = r"v_document\.failure_reason NOT IN \(([^)]+)\)"
        old_reopened = re.search(condition, old[1])
        new_reopened = re.search(condition, function)
        assert old_reopened is not None and new_reopened is not None
        self.assertEqual(
            re.findall(r"'([^']+)'", new_reopened[1]),
            [*re.findall(r"'([^']+)'", old_reopened[1]), room.ROOM_REASON],
        )
        self.assertEqual(
            function.split("v_now := clock_timestamp();", 1)[1],
            old[1].split("v_now := clock_timestamp();", 1)[1],
        )

    def test_backfill_rebuilds_ready_matter_sizes_and_all_reserved_holdings(self) -> None:
        self.assertIn(
            "UPDATE public.documents AS d "
            "SET room_chunks = (SELECT count(*) FROM public.chunks AS c WHERE c.doc_id = d.doc_id) "
            "WHERE d.profile = 'matter' AND d.status = 'ready';",
            self.sql,
        )
        self.assertIn(
            "UPDATE public.search_room AS r SET reserved_chunks = coalesce(( "
            "SELECT sum(d.room_chunks * greatest(1, ( SELECT count(*) FROM public.kb_documents AS b "
            "WHERE b.doc_id = d.doc_id ))) FROM public.documents AS d WHERE d.room_chunks IS NOT NULL "
            "), 0) WHERE r.id = 1;",
            self.sql,
        )

    def test_binding_open_locks_registry_document_binding_then_room_before_inserting(self) -> None:
        function = self.functions["binding_open"]
        registry = "PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;"
        document = (
            "SELECT d.room_chunks INTO v_chunks FROM public.documents AS d "
            "WHERE d.doc_id = p_doc_id AND d.profile = 'matter' FOR UPDATE; "
            "IF NOT FOUND THEN RAISE EXCEPTION 'binding document unavailable'; END IF;"
        )
        binding_row = (
            "SELECT b.state INTO v_state FROM public.kb_documents AS b "
            "WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id FOR UPDATE; IF NOT FOUND THEN"
        )
        reading = "SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE;"
        insert = (
            "INSERT INTO public.kb_documents (kb_id, doc_id, added_by, state) "
            f"VALUES (p_kb_id, p_doc_id, p_added_by, '{worker.BINDING_STATES[0]}') RETURNING state INTO v_state;"
        )
        for clause in (registry, document, binding_row, reading, insert):
            self.assertIn(clause, function)
        positions = [function.index(clause) for clause in (registry, document, binding_row, reading, insert)]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(function.count("FOR UPDATE"), 4)
        self.assertNotRegex(function, r"\bDELETE\b")

    def test_binding_open_rolls_back_the_registry_insert_on_a_room_refusal(self) -> None:
        function = self.functions["binding_open"]
        registry = (
            "BEGIN INSERT INTO public.kb_registry (kb_id, profile, retention_class, created_by) "
            "VALUES (p_kb_id, 'matter', CASE WHEN p_kb_id LIKE 'session:%' THEN 'session' ELSE 'matter' END, p_added_by) "
            "ON CONFLICT (kb_id) DO NOTHING; "
            "PERFORM 1 FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE;"
        )
        refusal = re.search(r"RAISE EXCEPTION SQLSTATE '([^']+)' USING MESSAGE = 'binding room refused';", function)
        assert refusal is not None
        handler = f"EXCEPTION WHEN SQLSTATE '{refusal[1]}' THEN RETURN '{room.ROOM_REASON}'; END;"
        self.assertIn(registry, function)
        self.assertIn(handler, function)
        self.assertLess(function.index(registry), refusal.start())
        self.assertLess(refusal.start(), function.index("INSERT INTO public.kb_documents"))
        self.assertLess(function.index("INSERT INTO public.kb_documents"), function.index(handler))
        self.assertLess(function.index(handler), function.index("public.procrastinate_defer_jobs_v1"))
        self.assertNotIn("UPDATE public.kb_registry", function)

    def test_only_further_bindings_with_recorded_sizes_judge_and_move_room(self) -> None:
        function = self.functions["binding_open"]
        admission = (
            "IF NOT FOUND THEN SELECT r.* INTO v_room FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE; "
            "IF NOT FOUND THEN RAISE EXCEPTION 'binding room unread'; END IF; "
            "IF v_chunks IS NOT NULL AND EXISTS ( "
            "SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = p_doc_id ) THEN "
            "v_left := public.room_left(v_room); "
            "IF v_room.valid_until IS NULL OR v_room.valid_until <= clock_timestamp() OR v_left IS NULL "
            "THEN RAISE EXCEPTION 'binding room unread'; END IF; "
            "IF v_chunks > 0 AND v_chunks > v_left THEN"
        )
        self.assertIn(admission, function)
        self.assertIn(
            "UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks + v_chunks "
            "WHERE r.id = 1 AND v_chunks <> 0; END IF; INSERT INTO public.kb_documents",
            function,
        )
        self.assertEqual(function.count("UPDATE public.search_room"), 1)
        self.assertLess(function.index(admission), function.index("UPDATE public.search_room"))
        self.assertLess(function.index("UPDATE public.search_room"), function.index("INSERT INTO public.kb_documents"))

    def test_binding_open_preserves_the_existing_identity_state_and_defer(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0065_matter_bindings.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        old = re.search(r"CREATE OR REPLACE FUNCTION public\.binding_open(\(.*?\$function\$;)", sql)
        assert old is not None
        function = self.functions["binding_open"]
        self.assertEqual(function.split("DECLARE", 1)[0], old[1].split("DECLARE", 1)[0])
        self.assertEqual(
            function.split("BEGIN ", 1)[1].split(" BEGIN ", 1)[0],
            old[1].split("BEGIN ", 1)[1].split(" IF NOT EXISTS ", 1)[0],
        )
        removing = f"IF v_state = '{worker.BINDING_STATES[2]}' THEN"
        self.assertEqual(function.split(removing, 1)[1], old[1].split(removing, 1)[1])

    def test_document_release_clears_size_only_on_the_named_transitions_or_releases_on_delete(self) -> None:
        function = self.functions["document_room_release"]
        transition = (
            "IF TG_OP = 'UPDATE' THEN IF NOT ( "
            "(OLD.status IN ('processing', 'ready') AND NEW.status NOT IN ('processing', 'ready')) "
            "OR (OLD.status = 'failed' AND NEW.status = 'processing') ) THEN RETURN NEW; END IF; "
            "NEW.room_chunks := NULL; END IF;"
        )
        holding = (
            "IF OLD.room_chunks IS NOT NULL THEN "
            "IF TG_OP = 'DELETE' THEN PERFORM 1 FROM public.kb_documents AS b "
            "WHERE b.doc_id = OLD.doc_id FOR KEY SHARE; END IF; "
            "PERFORM 1 FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE; "
            "IF NOT FOUND THEN RAISE EXCEPTION 'search room unavailable'; END IF; "
            "SELECT greatest(1, count(*)) INTO v_copies FROM public.kb_documents AS b WHERE b.doc_id = OLD.doc_id; "
            "UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks - OLD.room_chunks * v_copies "
            "WHERE r.id = 1; END IF;"
        )
        self.assertIn(transition, function)
        self.assertIn(holding, function)
        self.assertLess(function.index(transition), function.index(holding))
        self.assertEqual(function.count("FOR UPDATE"), 1)
        self.assertEqual(function.count("FOR KEY SHARE"), 1)
        self.assertLess(function.index("FOR KEY SHARE"), function.index("FOR UPDATE"))
        self.assertNotRegex(function, r"\bFOR (?:NO KEY UPDATE|SHARE)\b")
        self.assertTrue(function.endswith("IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END; $function$;"))

    def test_document_release_covers_expiry_failed_finishes_and_reopens_but_preserves_a_reserve_rerun(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0060_upload_documents.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        functions = dict(re.findall(r"CREATE FUNCTION (upload_\w+)(\(.*?\$function\$;)", sql))
        for name in ("upload_expire", "upload_start", "upload_finish_failed"):
            with self.subTest(function=name):
                function = functions[name]
                self.assertIn("AND d.profile = 'matter'", function)
                self.assertIn("FOR UPDATE;", function)
                self.assertIn("SET status = 'failed'", function)
        self.assertIn("SET status = 'processing'", self.functions["upload_open"])
        self.assertIn("SET status = 'ready'", self.functions["upload_finish_ready"])
        self.assertIn(
            "UPDATE public.documents AS d SET room_chunks = p_chunks "
            "WHERE d.doc_id = p_doc_id AND d.room_chunks IS DISTINCT FROM p_chunks;",
            self.functions["upload_reserve"],
        )
        self.assertNotIn("SET status", self.functions["upload_reserve"])
        # A failed row has no reservation. The reopen clears the nullable size,
        # and the reserve's size-only update bypasses the release branch.
        self.assertIn(
            "(OLD.status = 'failed' AND NEW.status = 'processing') ) THEN RETURN NEW; END IF; "
            "NEW.room_chunks := NULL; END IF; IF OLD.room_chunks IS NOT NULL THEN",
            self.functions["document_room_release"],
        )

    def test_binding_delete_releases_only_the_departing_copies_above_the_unbound_holding(self) -> None:
        function = self.functions["binding_room_release"]
        lock = (
            "IF NOT EXISTS (SELECT 1 FROM removed_bindings) THEN RETURN NULL; END IF; "
            "PERFORM 1 FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE; "
            "IF NOT FOUND THEN RAISE EXCEPTION 'search room unavailable'; END IF;"
        )
        released = (
            "SELECT coalesce(sum(d.room_chunks * (removed.copies - CASE WHEN EXISTS ( "
            "SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id "
            ") THEN 0 ELSE 1 END)), 0) INTO v_released FROM public.documents AS d "
            "JOIN ( SELECT doc_id, count(*) AS copies FROM removed_bindings GROUP BY doc_id "
            ") AS removed ON removed.doc_id = d.doc_id WHERE d.room_chunks IS NOT NULL;"
        )
        decrement = (
            "UPDATE public.search_room AS r SET reserved_chunks = r.reserved_chunks - v_released "
            "WHERE r.id = 1 AND v_released <> 0;"
        )
        for clause in (lock, released, decrement):
            self.assertIn(clause, function)
        self.assertLess(function.index(lock), function.index(released))
        self.assertLess(function.index(released), function.index(decrement))
        self.assertEqual(function.count("FOR UPDATE"), 1)
        self.assertNotRegex(function, r"\bFOR (?:NO KEY UPDATE|SHARE|KEY SHARE)\b")

    def test_release_triggers_are_rerunnable_and_have_no_direct_execute_grants(self) -> None:
        self.assertIn(
            "DROP TRIGGER IF EXISTS document_room_release ON public.documents; "
            "CREATE TRIGGER document_room_release BEFORE UPDATE OR DELETE ON public.documents "
            "FOR EACH ROW EXECUTE FUNCTION public.document_room_release();",
            self.sql,
        )
        self.assertIn(
            "DROP TRIGGER IF EXISTS binding_room_release ON public.kb_documents; "
            "CREATE TRIGGER binding_room_release AFTER DELETE ON public.kb_documents "
            "REFERENCING OLD TABLE AS removed_bindings FOR EACH STATEMENT "
            "EXECUTE FUNCTION public.binding_room_release();",
            self.sql,
        )
        for name, types in (
            ("binding_open", "text, text, text"),
            ("document_room_release", ""),
            ("binding_room_release", ""),
        ):
            with self.subTest(function=name):
                signature = f"public.{name}({types})"
                self.assertIn("SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp", self.functions[name])
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+public\.(?:binding_open|document_room_release|binding_room_release)[^;]*;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION public.binding_open(text, text, text) TO {worker.WORKER_ROLE};",
        ])


class Migration0068(unittest.TestCase):
    """The retention role drops expired partitions through the audited function alone."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0068_operational_partition_drop.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_function_is_owned_by_gideon_and_executable_only_by_the_passwordless_retention_role(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.operational_partition_drop( "
            "p_table text, p_partition text, p_run_id uuid, p_release text ) "
            "RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp "
            "SET lock_timeout = '1ms' AS $function$",
            self.sql,
        )
        signature = "public.operational_partition_drop(text, text, uuid, text)"
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION {signature} TO gideon_retention;",
            "GRANT USAGE ON SCHEMA public TO gideon_retention;",
        ])
        role, = (spec for spec in ROLE_SPECS if spec.name == "gideon_retention")
        self.assertIsNone(role.secret_name)
        self.assertFalse(role.no_login)
        self.assertEqual(role.memberships, ())

    def test_one_block_takes_every_lock_and_rolls_back_each_answer_but_dropped(self) -> None:
        clauses = (
            "RETURN 'not-listed'; END IF; BEGIN",
            "EXECUTE format('LOCK TABLE ONLY public.%I IN ACCESS EXCLUSIVE MODE NOWAIT', p_table);",
            "FROM pg_inherits AS inheritance",
            "parent_schema.nspname = 'public' AND parent.relname = p_table AND parent.relkind = 'p'",
            "child_schema.nspname = 'public' AND child.relname = p_partition AND child.relkind = 'r'",
            "IF NOT FOUND THEN v_outcome := 'not-a-partition'; RAISE SQLSTATE 'GR001';",
            "EXECUTE format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE NOWAIT', p_partition);",
            "SELECT pg_get_expr(child.relpartbound, child.oid) INTO v_bound",
            "IF v_upper > now() - interval '8760 hours' THEN v_outcome := 'not-past'; RAISE SQLSTATE 'GR001';",
            "EXECUTE format('DROP TABLE public.%I', p_partition);",
            "INSERT INTO public.audit_log (run_id, kind, release, detail) "
            "VALUES (p_run_id, 'partition_dropped', p_release, "
            "jsonb_build_object('table', p_table, 'partition', p_partition));",
            "EXCEPTION WHEN lock_not_available THEN RETURN 'busy'; "
            "WHEN undefined_table THEN RETURN 'not-a-partition'; "
            "WHEN SQLSTATE 'GR001' THEN RETURN v_outcome; END; RETURN 'dropped';",
        )
        previous = -1
        for clause in clauses:
            with self.subTest(clause=clause):
                self.assertIn(clause, self.sql)
                position = self.sql.index(clause)
                self.assertGreater(position, previous)
                previous = position
        self.assertNotIn("CASCADE", self.sql)
        self.assertNotIn("audit_log_ensure_partition", self.sql)

    def test_migrations_preserve_the_drop_function_grants_and_partition_ownership(self) -> None:
        allowed_grants = {
            "grant execute on function public.operational_partition_drop(text, text, uuid, text) to gideon_retention;",
            "grant usage on schema public to gideon_retention;",
            "grant execute on function public.session_file_claim(text, text[]) to gideon_retention;",
            "grant execute on function public.session_tenants() to gideon_retention;",
            "grant execute on function public.session_end(text, jsonb, uuid, text) to gideon_retention;",
            "grant execute on function public.session_settle(text, jsonb, uuid, text, text[]) to gideon_retention;",
            "grant execute on function public.document_candidates() to gideon_retention;",
            "grant execute on function public.document_remove(text, text[], uuid, text) to gideon_retention;",
            "grant execute on function public.document_drops_ask() to gideon_retention;",
        }
        tables = re.search(r"\bARRAY\[(.*?)\]", self.sql)
        assert tables is not None
        parents = set(re.findall(r"'([^']+)'", tables[1]))
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            with self.subTest(migration=path.name):
                sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
                sql = " ".join(sql.replace('"', "").lower().split())
                for grant in re.findall(r"\bgrant [^;]+;", sql):
                    if re.search(r"\b(?:operational_partition_drop|gideon_retention)\b", grant):
                        self.assertIn(grant, allowed_grants, f"{path.name}: {grant}")
                    self.assertNotRegex(grant, r"\bon all functions in schema public\b")
                for table in re.findall(r"\balter table (?:if exists )?(?:only )?(?:public\.)?(\w+) owner to", sql):
                    self.assertNotIn(table, parents, f"{path.name}: {table}")
        for spec in ROLE_SPECS:
            self.assertNotIn("gideon", spec.memberships, spec.name)


class Migration0069(unittest.TestCase):
    def test_grants_only_select_on_the_review_columns(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0069_kept_turns_review_columns.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(
            sql,
            f"GRANT SELECT ({', '.join(keptfeedback.REVIEW_COLUMNS)}) "
            f"ON TABLE {keptturns.KEPT_TURNS_TABLE} TO {record.METRICS_ROLE};",
        )


class Migration0070(unittest.TestCase):
    def test_only_adds_a_nullable_rerunnable_cause_column(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0070_turn_log_failure_cause.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, "ALTER TABLE turn_log ADD COLUMN IF NOT EXISTS failure_cause text;")

    def test_existing_reader_grants_cover_the_whole_table(self) -> None:
        for migration, role in (
            ("0034_turn_log", "gideon_ro_metrics"),
            ("0035_session_reader", "gideon_ro_session"),
            ("0059_turn_reader_turn_log", "gideon_ro_turn"),
        ):
            with self.subTest(role=role):
                text = MIGRATIONS[f"{ROOT}/migrations/{migration}.sql"]
                grants = re.findall(r"GRANT SELECT ON TABLE\s+([^;]+?)\s+TO " + role + ";", text)
                self.assertIn("turn_log", [table.strip() for grant in grants for table in grant.split(",")])


class Migration0071(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0071_section_forms.sql"]
        self.sql = " ".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
        self.sql = " ".join(self.sql.split())

    def test_columns_keys_and_document_index(self) -> None:
        for clause in (
            "CREATE TABLE IF NOT EXISTS section_forms (",
            "section_id text NOT NULL,",
            "pipeline text NOT NULL,",
            "doc_id text NOT NULL REFERENCES documents(doc_id),",
            "form text CHECK (form IN (",
            "PRIMARY KEY (section_id, pipeline),",
            "FOREIGN KEY (section_id, pipeline) REFERENCES sections (section_id, pipeline)",
            "CREATE INDEX IF NOT EXISTS section_forms_doc_id_idx ON section_forms (doc_id);",
        ):
            with self.subTest(clause=clause):
                self.assertIn(clause, self.sql)

    def test_statements_are_rerunnable_and_grants_are_insert_only(self) -> None:
        statements = [statement.strip() for statement in self.sql.split(";") if statement.strip()]
        self.assertTrue(statements[0].startswith("CREATE TABLE IF NOT EXISTS section_forms ("))
        self.assertEqual(statements[1], "CREATE INDEX IF NOT EXISTS section_forms_doc_id_idx ON section_forms (doc_id)")
        self.assertCountEqual(statements[2:], [
            "GRANT SELECT, INSERT ON TABLE section_forms TO gideon_worker",
            "GRANT SELECT ON TABLE section_forms TO gideon_ro_turn",
            "GRANT SELECT ON TABLE section_forms TO gideon_ro_metrics",
            "GRANT SELECT ON TABLE section_forms TO gideon_ro_session",
            "GRANT SELECT ON TABLE section_forms TO gideon_ro_sibling",
        ])


class Migration0072(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0072_owui_files.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_rerunnable_table_and_index_with_cascading_document_reference(self) -> None:
        self.assertIn("CREATE TABLE IF NOT EXISTS owui_files (", self.sql)
        self.assertIn(
            "file_id text PRIMARY KEY CHECK (file_id ~ "
            "'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')",
            self.sql,
        )
        self.assertIn("doc_id text NOT NULL REFERENCES public.documents(doc_id) ON DELETE CASCADE", self.sql)
        self.assertIn("seen_at timestamptz NOT NULL DEFAULT clock_timestamp()", self.sql)
        self.assertIn("CREATE INDEX IF NOT EXISTS owui_files_doc_id_idx ON public.owui_files (doc_id);", self.sql)
        self.assertNotRegex(self.sql, r"ALTER TABLE [^;]*OWNER TO")

    def test_definer_function_and_grants(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.upload_open_file( p_sha256 text, p_deadline_seconds integer, p_file_id text ) "
            "RETURNS TABLE ( doc_id text, state text, failure_reason text, canonical_text_sha256 text, deadline_at timestamptz ) "
            "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp",
            self.sql,
        )
        function = "public.upload_open_file(text, integer, text)"
        self.assertIn(f"ALTER FUNCTION {function} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC;", self.sql)
        self.assertEqual(
            re.findall(r"GRANT [^;]+;", self.sql),
            [
                "GRANT SELECT ON TABLE public.owui_files TO gideon_worker;",
                f"GRANT EXECUTE ON FUNCTION {function} TO gideon_upload;",
            ],
        )


class Migration0073(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0073_binding_learned.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_existing_bindings_start_unmarked_and_reruns_preserve_marks(self) -> None:
        self.assertIn(
            "ALTER TABLE kb_documents ADD COLUMN IF NOT EXISTS learned boolean NOT NULL DEFAULT false;",
            self.sql,
        )
        self.assertNotIn("UPDATE public.kb_documents", self.sql.split("CREATE OR REPLACE FUNCTION", 1)[0])

    def test_open_changes_only_validation_insert_and_reopen(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0067_search_room.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        old = re.search(r"CREATE OR REPLACE FUNCTION public\.binding_open\(.*?\$function\$;", sql)
        assert old is not None
        expected = old[0].replace("p_added_by text)", "p_added_by text, p_learned boolean)")
        expected = expected.replace(
            "BEGIN INSERT INTO public.kb_registry",
            "IF p_learned IS NULL THEN RAISE EXCEPTION 'invalid learned mark'; END IF; "
            "BEGIN INSERT INTO public.kb_registry",
        )
        pending = worker.BINDING_STATES[0]
        expected = expected.replace(
            f"(kb_id, doc_id, added_by, state) VALUES (p_kb_id, p_doc_id, p_added_by, '{pending}')",
            f"(kb_id, doc_id, added_by, state, learned) VALUES (p_kb_id, p_doc_id, p_added_by, '{pending}', p_learned)",
        )
        expected = expected.replace("indexed_at = NULL", "indexed_at = NULL, learned = p_learned")
        self.assertEqual(expected.count("learned = p_learned"), 1)
        self.assertIn(f"'{pending}', p_learned)", expected)
        self.assertIn(expected, self.sql)

    def test_three_argument_open_delegates_with_false(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.binding_open(p_kb_id text, p_doc_id text, p_added_by text) "
            "RETURNS text LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp "
            "AS $function$ SELECT public.binding_open(p_kb_id, p_doc_id, p_added_by, false); $function$;",
            self.sql,
        )

    def test_both_signatures_grant_execute_to_the_worker(self) -> None:
        grants = []
        for arguments in ("text, text, text, boolean", "text, text, text"):
            function = f"public.binding_open({arguments})"
            self.assertIn(f"ALTER FUNCTION {function} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC;", self.sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {function} TO {worker.WORKER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)


class Migration0074(unittest.TestCase):
    def test_re_runnable_add_of_nullable_text_array(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0074_opinions_caption_family_names.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, "ALTER TABLE opinions ADD COLUMN IF NOT EXISTS caption_family_names text[];")


class Migration0075(unittest.TestCase):
    """Build holds share the upload line's room lock and survive repeated migrations."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0075_build_holds.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(
            r"CREATE OR REPLACE FUNCTION public\.(\w+)(\(.*?\$function\$;)", self.sql,
        ))

    def test_holds_and_counters_start_empty_only_on_creation(self) -> None:
        schema = self.sql.split("CREATE OR REPLACE FUNCTION", 1)[0]
        for clause in (
            "CREATE TABLE IF NOT EXISTS build_holds (",
            "gen_id text PRIMARY KEY REFERENCES index_generations(gen_id)",
            "held_chunks bigint NOT NULL CHECK (held_chunks >= 0)",
            "read_points bigint NOT NULL DEFAULT 0 CHECK (read_points >= 0)",
            "taken_at timestamptz NOT NULL DEFAULT clock_timestamp()",
            "ALTER TABLE search_room",
        ):
            self.assertIn(clause, schema)
        for column in ("held_chunks", "release_count"):
            self.assertIn(
                f"ADD COLUMN IF NOT EXISTS {column} bigint NOT NULL DEFAULT 0 CHECK ({column} >= 0)",
                schema,
            )
        self.assertNotRegex(schema, r"\b(INSERT|UPDATE|DELETE|TRUNCATE)\b")

    def test_fixed_paths_and_only_worker_entry_points(self) -> None:
        grants = [f"GRANT SELECT ON TABLE public.build_holds TO {worker.WORKER_ROLE};"]
        signatures = {
            "room_left": "public.search_room",
            "room_counts_check": "text[], bigint[]",
            "room_sort": "bigint, text[], bigint[], text, boolean",
            "room_read": "bigint, bigint, bigint, text[], bigint[], integer, bigint",
            "build_admit": "text, bigint, bigint, text[], bigint[], bigint",
            "room_release": "text, boolean",
            "build_release": "text",
            "build_state_release": "",
        }
        self.assertEqual(self.functions.keys(), signatures.keys())
        for name, arguments in signatures.items():
            function = f"public.{name}({arguments})"
            self.assertIn("SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp", self.functions[name])
            self.assertIn(f"ALTER FUNCTION {function} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC;", self.sql)
            if name in ("room_read", "build_admit", "build_release"):
                grants.append(f"GRANT EXECUTE ON FUNCTION {function} TO {worker.WORKER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)

    def test_room_left_counts_holds_and_the_old_reader_stands(self) -> None:
        left = self.functions["room_left"]
        self.assertIn("(p_room public.search_room) RETURNS bigint LANGUAGE sql IMMUTABLE", left)
        self.assertIn("WHEN (p_room).read_at IS NOT NULL", left)
        self.assertIn(
            "(p_room).ceiling_chunks - (p_room).margin_chunks - (p_room).other_points "
            "- (p_room).held_chunks - greatest((p_room).reserved_chunks, (p_room).matters_points)",
            left,
        )
        self.assertNotIn("FROM", left)
        self.assertNotIn("DROP FUNCTION", self.sql)
        self.assertEqual(self.sql.count("CREATE OR REPLACE FUNCTION public.room_read("), 1)
        self.assertNotIn("p_other_points bigint", self.functions["room_read"])
        self.assertNotIn("room_read(bigint, bigint, bigint, bigint, integer)", self.sql)

    def test_unbound_home_fits_inside_its_reservation_in_room_left(self) -> None:
        expression = self.functions["room_left"].split(" THEN ", 1)[1].split(" END;", 1)[0]
        query = "SELECT " + expression.replace("(p_room).", ":")
        chunks = ("fictional first", "fictional first", "fictional last")
        home = len(set(chunks))
        with closing(sqlite3.connect(":memory:")) as database:
            database.create_function("greatest", 2, max)

            def left(matters: int, other: int = 0) -> int:
                return database.execute(query, {
                    "ceiling_chunks": 100, "margin_chunks": 10, "held_chunks": 5,
                    "reserved_chunks": len(chunks), "matters_points": matters, "other_points": other,
                }).fetchone()[0]

            reserved = left(0)
            self.assertEqual(reserved, 100 - 10 - 5 - len(chunks))
            self.assertEqual(left(home), reserved)
            self.assertEqual(left(len(chunks)), reserved)
            self.assertEqual(left(0, home), reserved - home)

    def test_sort_counts_missing_holders_and_only_writes_points_for_a_reading(self) -> None:
        check = self.functions["room_counts_check"]
        for clause in (
            "cardinality(p_names) <> cardinality(p_counts)",
            "c.name IS NULL OR c.name = '' OR count(*) > 1",
            "count(c.points) = 0 OR min(c.points) < 0",
            "RAISE EXCEPTION 'invalid collection counts'",
        ):
            self.assertIn(clause, check)
        sort = self.functions["room_sort"]
        self.assertLess(
            sort.index("PERFORM public.room_counts_check(p_names, p_counts)"),
            sort.index("UPDATE public.build_holds"),
        )
        admit = self.functions["build_admit"]
        self.assertLess(
            admit.index("PERFORM public.room_counts_check(p_names, p_counts)"),
            admit.index("FROM unnest(p_names, p_counts)"),
        )
        for clause in (
            "UPDATE public.build_holds AS h SET read_points = coalesce(",
            "WHERE c.name = h.gen_id ), 0)",
            "held_chunks = (SELECT coalesce(sum(greatest(h.held_chunks, h.read_points)), 0)",
            "matters_points = CASE WHEN p_reading OR r.read_at IS NOT NULL THEN p_matters_points END",
            "other_points = CASE WHEN p_reading OR r.read_at IS NOT NULL THEN",
            "SELECT coalesce(sum(c.points), 0)",
            "WHERE c.name IS DISTINCT FROM p_live AND NOT EXISTS",
        ):
            self.assertIn(clause, sort)
        self.assertNotRegex(sort, r"(ceiling_chunks|margin_chunks|read_at|valid_until) =")

    def test_reading_and_admission_check_the_locked_counter_before_writing(self) -> None:
        read = self.functions["room_read"]
        admit = self.functions["build_admit"]
        for body, answer in ((read, "RETURN;"), (admit, "RETURN 'moved';")):
            lock = body.index("FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE")
            check = body.index(f"IF v_room.release_count <> p_release_count THEN {answer}")
            self.assertLess(lock, check)
            self.assertNotRegex(body[:check], r"\b(INSERT INTO|UPDATE public|DELETE FROM|room_sort)\b")
            self.assertLess(check, body.index("PERFORM public.room_sort"))
        for clause in (
            "p_ceiling_chunks >= 0 AND p_margin_chunks >= 0 AND p_margin_chunks <= p_ceiling_chunks",
            "p_matters_points >= 0 AND p_valid_seconds > 0 AND p_release_count >= 0",
            "public.room_sort(p_matters_points, p_names, p_counts, NULL, true)",
            "SET ceiling_chunks = p_ceiling_chunks, margin_chunks = p_margin_chunks",
            "read_at = v_read_at, valid_until = v_read_at + make_interval(secs => p_valid_seconds)",
            "RETURNING r.matters_points, r.other_points, r.held_chunks, r.reserved_chunks, public.room_left(r)",
        ):
            self.assertIn(clause, read)

    def test_admission_excludes_candidate_and_counts_unlisted_holds_and_reservation(self) -> None:
        admit = self.functions["build_admit"]
        self.assertLess(admit.index("FOR UPDATE"), admit.index("FROM public.search_room"))
        self.assertIn("g.state IN ('building', 'failed') FOR UPDATE; IF NOT FOUND THEN RETURN 'skip'", admit)
        for clause in (
            "g.collection = 'matters' AND g.state = 'live'",
            "sum(c.points) FILTER (WHERE c.name = v_live)",
            "sum(greatest(c.points, h.held_chunks))",
            "FULL JOIN public.build_holds AS h ON h.gen_id = c.name",
            "WHERE coalesce(c.name, h.gen_id) <> p_gen_id",
            "v_used - v_matters + greatest(v_matters, v_room.reserved_chunks)",
            "IF v_used >= p_ceiling_chunks OR v_used + p_chunks > p_ceiling_chunks THEN RETURN 'room'",
            "UPDATE public.build_holds SET held_chunks = p_chunks",
            "v_answer := 'renewed'",
            "INSERT INTO public.build_holds (gen_id, held_chunks) VALUES (p_gen_id, p_chunks)",
            "v_answer := 'held'",
            "public.room_sort(v_matters, p_names, p_counts, v_live, false)",
        ):
            self.assertIn(clause, admit)
        self.assertLess(admit.index("RETURN 'room'"), admit.index("UPDATE public.build_holds"))
        self.assertLess(admit.index("INSERT INTO"), admit.index("PERFORM public.room_sort"))

    def test_both_releases_lock_in_order_and_advance_the_counter_only_for_a_hold(self) -> None:
        run = self.functions["build_release"]
        self.assertIn("FROM public.index_generations WHERE gen_id = p_gen_id FOR UPDATE", run)
        self.assertLess(run.index("FOR UPDATE"), run.index("RETURN public.room_release(p_gen_id, false)"))
        release = self.functions["room_release"]
        lock = release.index("FROM public.search_room WHERE id = 1 FOR UPDATE")
        self.assertLess(release.index("RETURN 'none'"), lock)
        self.assertLess(lock, release.index("DELETE FROM public.build_holds WHERE gen_id = p_gen_id"))
        self.assertIn("CASE WHEN p_state_write THEN greatest(held_chunks, read_points) ELSE read_points END", release)
        self.assertIn("other_points = CASE WHEN read_at IS NOT NULL THEN other_points + v_points END", release)
        self.assertIn("held_chunks = (SELECT coalesce(sum(greatest(h.held_chunks, h.read_points)), 0)", release)
        self.assertIn("release_count = release_count + 1", release)
        self.assertIn("RETURN 'released'", release)

    def test_every_state_write_ending_outside_building_releases_even_failed_over_failed(self) -> None:
        self.assertIn(
            "DROP TRIGGER IF EXISTS build_state_release ON public.index_generations; "
            "CREATE TRIGGER build_state_release AFTER UPDATE OF state ON public.index_generations "
            "FOR EACH ROW WHEN (NEW.state <> 'building') EXECUTE FUNCTION public.build_state_release();",
            self.sql,
        )
        self.assertNotIn("OLD.state", self.sql)
        self.assertIn("PERFORM public.room_release(NEW.gen_id, true)", self.functions["build_state_release"])


class Migration0076(unittest.TestCase):
    """PDF pages widen the document and retry vocabularies and require typed anchors."""

    def setUp(self) -> None:
        self.previous = MIGRATIONS[f"{ROOT}/migrations/0067_search_room.sql"]
        self.text = MIGRATIONS[f"{ROOT}/migrations/0076_pdf_pages.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", self.text).split())

    def test_document_check_adds_damaged_to_every_previous_reason(self) -> None:
        condition = r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)\);"
        old = re.search(condition, self.previous)
        new = re.search(condition, self.text)
        assert old is not None and new is not None
        self.assertTrue(self.sql.startswith(
            "ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_failure_reason_check, "
            "ADD CONSTRAINT documents_failure_reason_check CHECK "
        ))
        reasons = re.findall(r"'([^']+)'", new[1])
        self.assertEqual(reasons, [*re.findall(r"'([^']+)'", old[1]), "damaged"])
        # The archive reader's migration widens the same constraint by its own reasons.
        later = re.search(condition, MIGRATIONS[f"{ROOT}/migrations/0077_document_members.sql"])
        assert later is not None
        self.assertLessEqual(upload.ROW_FAILURE_REASONS, set(reasons) | set(re.findall(r"'([^']+)'", later[1])))

    def test_open_only_widens_the_reopen_list_and_preserves_owner_and_grants(self) -> None:
        function = r"CREATE OR REPLACE FUNCTION public\.upload_open\(.*?^\$function\$;"
        old = re.search(function, self.previous, re.MULTILINE | re.DOTALL)
        new = re.search(function, self.text, re.MULTILINE | re.DOTALL)
        assert old is not None and new is not None
        condition = r"v_document\.failure_reason NOT IN \(([^)]+)\)"
        before = re.search(condition, old[0])
        after = re.search(condition, new[0])
        assert before is not None and after is not None
        self.assertEqual(
            re.findall(r"'([^']+)'", after[1]),
            [*re.findall(r"'([^']+)'", before[1]), "damaged"],
        )
        self.assertEqual(new[0].replace(after[0], before[0], 1), old[0])
        grants = re.findall(
            r"^(?:ALTER FUNCTION|REVOKE ALL ON FUNCTION|GRANT EXECUTE ON FUNCTION) "
            r"public\.upload_open\(text, integer\)[^\n]+;$", self.previous, re.MULTILINE,
        )
        self.assertEqual(len(grants), 3)
        self.assertEqual(self.text[new.end():].strip().splitlines(), grants)

    def test_page_check_requires_both_strings_only_on_pdf_page_anchors(self) -> None:
        self.assertIn(
            "ALTER TABLE anchors DROP CONSTRAINT IF EXISTS anchors_pdf_page_attrs_check, "
            "ADD CONSTRAINT anchors_pdf_page_attrs_check CHECK ( "
            "kind <> 'pdf_page' OR COALESCE( "
            "jsonb_typeof(attrs -> 'scheme') = 'string' AND "
            "jsonb_typeof(attrs -> 'class') = 'string', false ) );",
            self.sql,
        )


class Migration0077(unittest.TestCase):
    """Containers link their members by position and close once every member settles."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0077_document_members.sql"]
        self.assertIn("Lock order: container row, member row, then the room row.", text)
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(
            r"CREATE OR REPLACE FUNCTION public\.(\w+)(\(.*?\$function\$;)", self.sql,
        ))

    def test_archive_reasons_preserve_the_previous_constraint_and_cover_the_worker(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0076_pdf_pages.sql"]
        previous_sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())

        def allowed(sql: str) -> list[str]:
            widened = re.search(
                r"DROP CONSTRAINT IF EXISTS documents_failure_reason_check, "
                r"ADD CONSTRAINT documents_failure_reason_check CHECK \(failure_reason IN \(([^)]+)\)\);",
                sql,
            )
            assert widened is not None
            reasons = re.findall(r"'([^']+)'", widened[1])
            return reasons

        reasons = allowed(self.sql)
        self.assertEqual(reasons, [*allowed(previous_sql), "split", "members"])
        self.assertLessEqual(upload.ROW_FAILURE_REASONS, set(reasons))

    def test_rerunnable_links_and_manifest(self) -> None:
        table = self.sql.split("CREATE OR REPLACE FUNCTION", 1)[0]
        for clause in (
            "CREATE TABLE IF NOT EXISTS document_members (",
            "container text NOT NULL REFERENCES public.documents(doc_id)",
            "position integer NOT NULL CHECK (position >= 0)",
            "member text REFERENCES public.documents(doc_id)",
            "path_start integer, path_end integer",
            "PRIMARY KEY (container, position)",
            "CHECK ((member IS NULL) <> (reason IS NULL))",
            "CREATE INDEX IF NOT EXISTS document_members_member_idx ON public.document_members (member);",
            "ALTER TABLE documents ADD COLUMN IF NOT EXISTS manifest_sha256 text "
            "CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$');",
        ):
            self.assertIn(clause, table)
        reasons = re.search(r"reason text CHECK \(reason IN \(([^)]+)\)\)", table)
        assert reasons is not None
        self.assertCountEqual(re.findall(r"'([^']+)'", reasons[1]), MEMBER_REASONS)

    def test_definer_functions_and_worker_only_grants(self) -> None:
        signatures = {
            "member_put": "text, bigint, integer, text, text, integer",
            "member_seal": "text, bigint, integer, text, text",
            "member_close_start": "text, bigint, text, integer",
            "member_close_finish": "text, bigint, integer[], integer[]",
        }
        self.assertEqual(self.functions.keys(), signatures.keys())
        grants = [f"GRANT SELECT ON TABLE public.document_members TO {worker.WORKER_ROLE};"]
        for name, arguments in signatures.items():
            self.assertIn(
                "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp",
                self.functions[name],
            )
            function = f"public.{name}({arguments})"
            self.assertIn(f"ALTER FUNCTION {function} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC;", self.sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {function} TO {worker.WORKER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)

    def test_only_current_processing_attempt_locks_the_container(self) -> None:
        for name in ("member_put", "member_seal", "member_close_start"):
            function = self.functions[name]
            with self.subTest(name=name):
                self.assertIn(
                    "FROM public.documents AS d WHERE d.doc_id = p_container AND d.profile = 'matter' "
                    "AND d.status = 'processing' AND d.job_id = p_job_id FOR UPDATE; IF NOT FOUND THEN",
                    function.split("END IF;", 1)[0],
                )
                self.assertIn("'skip'", function.split("END IF;", 1)[0])

    def test_reopening_reasons_match_upload_open(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0076_pdf_pages.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        opened = re.search(r"CREATE OR REPLACE FUNCTION public\.upload_open\(.*?\$function\$;", sql)
        assert opened is not None
        condition = r"v_document\.failure_reason NOT IN \(([^)]+)\)"
        original = re.search(condition, opened[0])
        member = re.search(condition, self.functions["member_put"])
        assert original is not None and member is not None
        self.assertCountEqual(re.findall(r"'([^']+)'", member[1]), re.findall(r"'([^']+)'", original[1]))

    def test_member_open_or_join_precedes_link_replacement(self) -> None:
        put = self.functions["member_put"]
        self.assertIn("IF p_reason IS NOT NULL THEN state := 'failed'; failure_reason := p_reason; ELSE", put)
        self.assertIn(r"v_doc_id := encode(sha256(convert_to(E'matter\n' || p_sha256, 'UTF8')), 'hex');", put)
        self.assertIn("LOOP SELECT d.* INTO v_document FROM public.documents AS d "
                      "WHERE d.doc_id = v_doc_id FOR UPDATE;", put)
        self.assertIn("state := v_document.status; failure_reason := v_document.failure_reason;", put)
        self.assertIn(
            "IF v_room.valid_until > clock_timestamp() AND public.room_left(v_room) <= 0 THEN "
            "v_doc_id := NULL; state := 'failed'; failure_reason := 'room'; v_reason := 'room'; "
            "EXIT; END IF; IF NOT v_exists THEN INSERT INTO public.documents",
            put,
        )
        self.assertIn("ON CONFLICT ON CONSTRAINT documents_pkey DO NOTHING; CONTINUE WHEN NOT FOUND;", put)
        self.assertIn(
            "ROW('upload', 'gideon.worker.tasks.upload', 1, v_doc_id, NULL, "
            "jsonb_build_object('doc_id', v_doc_id, 'sha256', p_sha256, 'depth', p_depth), NULL)",
            put,
        )
        self.assertIn("job_id = v_job_id, deadline_at = v_deadline", put)
        self.assertIn(
            "INSERT INTO public.document_members (container, position, member, reason) "
            "VALUES (p_container, p_position, v_doc_id, v_reason) ON CONFLICT (container, position) "
            "DO UPDATE SET member = EXCLUDED.member, reason = EXCLUDED.reason, path_start = NULL, path_end = NULL;",
            put,
        )

    def test_seal_requires_full_prefix_and_queues_one_close_per_attempt(self) -> None:
        seal = self.functions["member_seal"]
        self.assertIn(
            "SELECT count(*) FROM public.document_members AS m WHERE m.container = p_container "
            "AND m.position < p_count ) <> p_count THEN RAISE EXCEPTION",
            seal,
        )
        self.assertIn(
            "DELETE FROM public.document_members AS m WHERE m.container = p_container AND m.position >= p_count; "
            "UPDATE public.documents AS d SET manifest_sha256 = p_manifest_sha256 WHERE d.doc_id = p_container;",
            seal,
        )
        self.assertIn(
            "v_args := jsonb_build_object('doc_id', p_container, 'sha256', p_sha256, 'attempt', p_job_id); "
            "IF NOT EXISTS ( SELECT 1 FROM public.procrastinate_jobs AS j "
            "WHERE j.status = 'todo' AND j.task_name = 'gideon.worker.tasks.upload' "
            "AND j.args @> jsonb_build_object('doc_id', p_container, 'attempt', p_job_id) ) THEN",
            seal,
        )
        self.assertIn("ROW('upload', 'gideon.worker.tasks.upload', 1, p_container, NULL, v_args, NULL)", seal)


    def test_close_orders_transient_failures_and_waits_for_processing_members(self) -> None:
        start = self.functions["member_close_start"]
        self.assertIn("IF v_deadline <= clock_timestamp() THEN v_reason := 'deadline';", start)
        self.assertIn(
            "SELECT bool_or(d.status = 'processing'), CASE "
            "WHEN bool_or(m.reason = 'room' OR (d.status = 'failed' AND d.failure_reason = 'room')) THEN 'room' "
            "WHEN bool_or(d.status = 'failed' AND d.failure_reason = 'deadline') THEN 'deadline' "
            "WHEN bool_or(d.status = 'failed' AND d.failure_reason = 'interrupted') THEN 'interrupted'",
            start,
        )
        self.assertIn(
            "FROM public.document_members AS m LEFT JOIN public.documents AS d ON d.doc_id = m.member "
            "WHERE m.container = p_container; IF v_wait THEN", start,
        )
        self.assertIn(
            "ROW('upload', 'gideon.worker.tasks.upload', 1, p_container, NULL, "
            "jsonb_build_object('doc_id', p_container, 'sha256', p_sha256, 'attempt', p_job_id), "
            "clock_timestamp() + make_interval(secs => p_wait_seconds))", start,
        )
        self.assertIn("IF v_job_id IS NULL THEN RAISE EXCEPTION", start)
        self.assertLess(start.index("RETURN 'wait'"), start.index("RETURN 'run'"))
        self.assertIn("IF NOT public.upload_finish_failed(p_container, p_job_id, v_reason, p_sha256)", start)
        self.assertIn("RETURN v_reason;", start)

    def test_close_requires_ready_attempt_and_one_offset_pair_per_link(self) -> None:
        finish = self.functions["member_close_finish"]
        self.assertIn(
            "FROM public.documents AS d WHERE d.doc_id = p_container AND d.profile = 'matter' "
            "AND d.status = 'ready' AND d.job_id = p_job_id AND d.manifest_sha256 IS NOT NULL "
            "FOR UPDATE; IF NOT FOUND THEN RAISE EXCEPTION", finish,
        )
        self.assertIn(
            "SELECT count(*) INTO v_count FROM public.document_members AS m WHERE m.container = p_container; "
            "IF cardinality(p_starts) IS DISTINCT FROM v_count OR cardinality(p_ends) IS DISTINCT FROM v_count "
            "THEN RAISE EXCEPTION", finish,
        )
        self.assertIn(
            "UPDATE public.document_members AS m SET path_start = offsets.first_char, path_end = offsets.last_char "
            "FROM unnest(p_starts, p_ends) WITH ORDINALITY AS offsets(first_char, last_char, ordinal) "
            "WHERE m.container = p_container AND m.position = offsets.ordinal - 1; "
            "UPDATE public.documents AS d SET manifest_sha256 = NULL WHERE d.doc_id = p_container;", finish,
        )


class Migration0078(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0078_binding_reopen.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(
            r"CREATE OR REPLACE FUNCTION public\.(\w+)\((.*?)\$function\$;", self.sql,
        ))

    def test_worker_only_definers_validate_and_lock_the_pair(self) -> None:
        self.assertEqual(set(self.functions), {"binding_reopen", "binding_ask"})
        previous = MIGRATIONS[f"{ROOT}/migrations/0073_binding_learned.sql"]
        validation = previous[previous.index("IF p_kb_id IS NULL"):previous.index("IF p_added_by IS NULL")]
        grants = []
        for name, body in self.functions.items():
            signature = f"public.{name}(text, text)"
            self.assertTrue(body.startswith(
                "p_kb_id text, p_doc_id text) RETURNS text LANGUAGE plpgsql SECURITY DEFINER "
                "SET search_path = pg_catalog, public, pg_temp AS $function$",
            ))
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};")
            self.assertIn(" ".join(validation.split()), body)
            self.assertIn(
                "SELECT b.state INTO v_state FROM public.kb_documents AS b "
                "WHERE b.kb_id = p_kb_id AND b.doc_id = p_doc_id FOR UPDATE; "
                "IF NOT FOUND THEN RETURN 'absent';", body,
            )
        self.assertCountEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)

    def test_reopen_marks_only_and_ask_defers_only(self) -> None:
        pending, indexed, removing = worker.BINDING_STATES
        reopen = self.functions["binding_reopen"]
        self.assertIn(f"IF v_state <> '{indexed}' THEN RETURN v_state;", reopen)
        self.assertIn(f"SET state = '{pending}', indexed_at = NULL WHERE", reopen)
        self.assertNotIn("procrastinate", reopen)
        ask = self.functions["binding_ask"]
        self.assertNotIn("UPDATE public.", ask)
        self.assertNotIn("binding_close", ask)
        self.assertIn("WHERE collection = 'matters' AND state = 'live'", ask)
        self.assertIn(f"WHEN '{pending}' THEN '{worker.BIND_TASK}'", ask)
        self.assertIn(f"WHEN '{removing}' THEN '{worker.UNBIND_TASK}'", ask)
        self.assertIn("WHERE j.status = 'todo' AND j.task_name = v_task AND j.args = v_args", ask)
        self.assertIn(
            "v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[ "
            f"ROW('{worker.BINDING_QUEUE}', v_task, {worker.BINDING_PRIORITY}, p_doc_id, NULL, v_args, NULL) "
            "]::public.procrastinate_job_to_defer_v1[]))[1]; IF v_job_id IS NULL THEN RAISE EXCEPTION", ask,
        )


class Migration0079(unittest.TestCase):
    def test_only_the_keeper_receives_grants(self) -> None:
        sql = MIGRATIONS[f"{ROOT}/migrations/0079_keeping_switches.sql"]
        self.assertEqual(re.findall(r"^\s*(GRANT\b[^;]+;)", sql, re.M | re.I), [
            "GRANT USAGE ON SCHEMA public TO gideon_keeper;",
            "GRANT SELECT, INSERT ON TABLE keeping_switches TO gideon_keeper;",
        ])


class Migration0080(unittest.TestCase):
    """Deadline hits belong to the upload close and survive a reopened document."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0080_upload_deadline_hits.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(
            r"CREATE OR REPLACE FUNCTION public\.(\w+)(\(.*?\$function\$;)", self.sql,
        ))

    def test_hits_keep_only_the_closed_job_time_word_and_count(self) -> None:
        self.assertTrue(self.sql.startswith(
            "CREATE TABLE IF NOT EXISTS upload_deadline_hits ( "
            "id bigint GENERATED ALWAYS AS IDENTITY, at timestamptz NOT NULL, job_id bigint NOT NULL, "
            "closed_by text NOT NULL CHECK (closed_by IN ('expire', 'start', 'finish')), "
            "attempts integer NOT NULL CHECK (attempts >= 0), PRIMARY KEY (id, at) ) PARTITION BY RANGE (at);"
        ))

    def test_only_the_existing_entry_points_and_readers_have_grants(self) -> None:
        signatures = {
            "upload_deadline_hits_ensure_partition": "timestamptz",
            "upload_deadline_hit": "bigint, text, integer, timestamptz",
            "upload_expire": "text",
            "upload_start": "text, bigint",
            "upload_finish_failed": "text, bigint, text, text",
            "operational_partition_drop": "text, text, uuid, text",
        }
        self.assertEqual(self.functions.keys(), signatures.keys())
        for name, arguments in signatures.items():
            signature = f"public.{name}({arguments})"
            self.assertIn("SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp", self.functions[name])
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            "GRANT SELECT ON TABLE upload_deadline_hits TO gideon_ro_metrics;",
            "GRANT SELECT ON TABLE upload_deadline_hits TO gideon_ro_session;",
            "GRANT EXECUTE ON FUNCTION public.upload_expire(text) TO gideon_upload, gideon_worker;",
            "GRANT EXECUTE ON FUNCTION public.upload_start(text, bigint) TO gideon_worker;",
            "GRANT EXECUTE ON FUNCTION public.upload_finish_failed(text, bigint, text, text) TO gideon_worker;",
            "GRANT EXECUTE ON FUNCTION public.operational_partition_drop(text, text, uuid, text) TO gideon_retention;",
        ])

    def test_month_creation_serializes_before_the_insert(self) -> None:
        partition = self.functions["upload_deadline_hits_ensure_partition"]
        for clause in (
            "SET TimeZone = 'UTC'",
            "month_start timestamptz := date_trunc('month', moment)",
            "month_end timestamptz := month_start + interval '1 month'",
            "partition_name text := format('upload_deadline_hits_%s', to_char(month_start, 'YYYYMM'))",
            "FOR VALUES FROM (%L) TO (%L)', partition_name, month_start, month_end",
        ):
            self.assertIn(clause, partition)
        self.assertLess(
            partition.index("PERFORM pg_advisory_xact_lock(hashtextextended(partition_name, 0));"),
            partition.index("CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.upload_deadline_hits"),
        )
        self.assertIn(
            "BEGIN PERFORM public.upload_deadline_hits_ensure_partition(p_at); "
            "INSERT INTO public.upload_deadline_hits (job_id, closed_by, attempts, at) "
            "VALUES (p_job_id, p_closed_by, p_attempts, p_at); END;",
            self.functions["upload_deadline_hit"],
        )

    def test_closes_add_one_call_after_the_deadline_update(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0060_upload_documents.sql"]
        old = dict(re.findall(r"CREATE FUNCTION (\w+)(\(.*?\$function\$;)", " ".join(previous.split())))
        self.assertEqual(self.functions["upload_expire"], old["upload_expire"].replace(
            "RETURNING d.* INTO v_document;",
            "RETURNING d.* INTO v_document; "
            "PERFORM public.upload_deadline_hit(v_document.job_id, 'expire', v_document.attempts, v_now);",
        ))
        self.assertEqual(self.functions["upload_start"], old["upload_start"].replace(
            "RETURN 'closed';",
            "IF v_reason = 'deadline' THEN "
            "PERFORM public.upload_deadline_hit(p_job_id, 'start', v_document.attempts, v_now); "
            "END IF; RETURN 'closed';",
        ))
        reason = "CASE WHEN v_deadline_at <= v_now THEN 'deadline' ELSE p_reason END"
        finish = old["upload_finish_failed"].replace(
            "v_now timestamptz;", "v_attempts integer; v_reason text; v_now timestamptz;",
        ).replace(
            "SELECT d.deadline_at INTO v_deadline_at", "SELECT d.deadline_at, d.attempts INTO v_deadline_at, v_attempts",
        ).replace(reason, "v_reason").replace(
            "UPDATE public.documents", f"v_reason := {reason}; UPDATE public.documents",
        ).replace(
            "RETURN true;",
            "IF v_reason = 'deadline' THEN "
            "PERFORM public.upload_deadline_hit(p_job_id, 'finish', v_attempts, v_now); END IF; RETURN true;",
        )
        self.assertEqual(self.functions["upload_finish_failed"], finish)

    def test_retention_only_extends_the_array(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0068_operational_partition_drop.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", previous).split())
        old = sql.split("FUNCTION public.operational_partition_drop", 1)[1].split(" ALTER FUNCTION", 1)[0]
        self.assertEqual(
            self.functions["operational_partition_drop"],
            old.replace("'maintenance_window_events'", "'maintenance_window_events', 'upload_deadline_hits'"),
        )

    def test_each_statement_can_run_again(self) -> None:
        statements = re.sub(r"\$function\$.*?\$function\$", "", self.sql).split(";")
        for statement in statements:
            if statement.strip():
                self.assertTrue(statement.strip().startswith((
                    "CREATE TABLE IF NOT EXISTS ", "CREATE OR REPLACE FUNCTION ", "ALTER FUNCTION ",
                    "REVOKE ALL ON FUNCTION ", "GRANT ",
                )), statement)


class Migration0081(unittest.TestCase):
    """PDF uploads widen the section checks without changing the opinion vocabulary."""

    def test_only_the_three_named_checks_are_replaced_in_full(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0081_layout_sections.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        statements = [statement.strip() for statement in sql.split(";") if statement.strip()]
        additions = set(pdflayout.PDF_SECTION_TYPES) - set(worker.SECTION_TYPES) - set(sheets.UPLOAD_SECTION_TYPES)
        self.assertEqual(additions, {"body", "caption"})
        checks = (
            ("sections", "section_type", "0066_sheet_rows", additions),
            ("chunks", "section_type", "0066_sheet_rows", additions),
            ("sections", "typed_by", "0011_sections", {"layout"}),
        )
        self.assertEqual(len(statements), len(checks))
        for statement, (relation, column, stem, extra) in zip(statements, checks, strict=True):
            with self.subTest(relation=relation, column=column):
                constraint = f"{relation}_{column}_check"
                previous = (ROOT / "migrations" / f"{stem}.sql").read_text()
                old = re.search(rf"{column} IN \(([^)]+)\)", previous)
                new = re.fullmatch(
                    rf"ALTER TABLE {relation} DROP CONSTRAINT IF EXISTS {constraint}, "
                    rf"ADD CONSTRAINT {constraint} CHECK \({column} IN \(([^)]+)\)\)",
                    statement,
                )
                assert old is not None and new is not None
                before = re.findall(r"'([^']+)'", old[1])
                self.assertCountEqual(re.findall(r"'([^']+)'", new[1]), [*before, *extra])


class Migration0082(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0082_binding_fill.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_fill_locks_the_pair_and_defers_only_indexed_bindings(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0078_binding_reopen.sql"]
        validation = previous[previous.index("IF p_kb_id IS NULL"):previous.index("IF v_state <>")]
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.binding_fill(p_kb_id text, p_doc_id text) RETURNS text "
            "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$", self.sql,
        )
        self.assertIn(" ".join(validation.split()), self.sql)
        self.assertIn(f"IF v_state <> '{worker.BINDING_STATES[1]}' THEN RETURN v_state;", self.sql)
        self.assertNotIn("index_generations", self.sql)
        self.assertNotIn("UPDATE public.", self.sql)
        self.assertIn(
            f"v_task := '{worker.FILL_TASK}'; v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', p_doc_id); "
            "IF EXISTS ( SELECT 1 FROM public.procrastinate_jobs AS j "
            "WHERE j.status = 'todo' AND j.task_name = v_task AND j.args = v_args ) THEN RETURN 'waiting'; END IF; "
            "v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[ "
            f"ROW('{worker.BINDING_QUEUE}', v_task, {worker.FILL_PRIORITY}, p_doc_id, NULL, v_args, NULL) "
            "]::public.procrastinate_job_to_defer_v1[]))[1]; IF v_job_id IS NULL THEN RAISE EXCEPTION", self.sql,
        )
        self.assertIn("RETURN 'asked';", self.sql)

    def test_switch_asks_are_insert_only_and_keyed_by_promotion(self) -> None:
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS binding_switch_asks ( "
            f"gen_id text NOT NULL CHECK (gen_id ~ '^{worker.MATTERS_GENERATION_PATTERN}$'), "
            "promoted_at timestamptz NOT NULL, asked_at timestamptz NOT NULL DEFAULT now(), "
            "PRIMARY KEY (gen_id, promoted_at) );", self.sql,
        )
        self.assertNotIn("REFERENCES", self.sql)
        function = "public.binding_fill(text, text)"
        self.assertIn(f"ALTER FUNCTION {function} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC;", self.sql)
        self.assertIn("REVOKE ALL ON TABLE public.binding_switch_asks FROM PUBLIC;", self.sql)
        self.assertCountEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION {function} TO {worker.WORKER_ROLE};",
            f"GRANT SELECT, INSERT ON TABLE public.binding_switch_asks TO {worker.WORKER_ROLE};",
        ])


class Migration0100(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0100_matter_imports.sql"])

    def test_list_and_counts_share_the_outcomes_and_walk_reasons(self) -> None:
        listing = self.sql.split("FUNCTION public.import_list(")[1].split("$function$;")[0]
        counts = self.sql.split("FUNCTION public.import_counts(")[1].split("$function$;")[0]
        for body in (listing, counts):
            self.assertLess(body.index("IF p_import_id IS NULL"), body.index("RETURN QUERY"))
        self.assertLess(listing.index("IF p_all IS NULL"), listing.index("RETURN QUERY"))
        self.assertIn("LEFT JOIN public.documents AS d ON d.doc_id = f.doc_id", listing)
        self.assertIn("LEFT JOIN public.kb_documents AS b ON b.kb_id = i.kb_id AND b.doc_id = f.doc_id", listing)
        self.assertIn("d.failure_reason", listing)
        self.assertIn("ORDER BY rows.path, rows.position", listing)
        self.assertIn("FROM public.import_list(p_import_id, true) AS l GROUP BY l.outcome, l.reason", counts)
        outcomes = re.findall(r"THEN '([^']+)'", listing.split("END AS outcome")[0])
        self.assertCountEqual(matterimport.OUTCOMES, outcomes)
        reasons = self.sql.split("reason text CHECK (reason IN (")[1].split(")")[0]
        self.assertCountEqual(matterimport.REASONS, re.findall(r"'([^']+)'", reasons))

    def test_name_claim_and_batch_validation(self) -> None:
        for fragment in (
            "ON CONFLICT (name) DO NOTHING",
            "jsonb_typeof(p_rows) IS DISTINCT FROM 'array'",
            "item->>'path_key' !~ '^[0-9a-f]{64}$'",
            "item->>'sha256' !~ '^[0-9a-f]{64}$'",
            "FROM public.matter_imports WHERE import_id = p_import_id FOR UPDATE",
        ):
            self.assertIn(fragment, self.sql)
        self.assertLess(self.sql.index("RAISE EXCEPTION 'invalid import file'"), self.sql.index("INSERT INTO public.matter_import_files"))

    def test_file_identity_and_seal(self) -> None:
        for table in ("matter_imports", "matter_import_files"):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table} (", self.sql)
        for fragment in (
            "PRIMARY KEY (import_id, position)",
            "UNIQUE (import_id, path_key)",
            "CHECK ((sha256 IS NULL) <> (reason IS NULL))",
            "CHECK ((sha256 IS NULL) = (doc_id IS NULL))",
            "CREATE INDEX IF NOT EXISTS matter_import_files_doc_id ON public.matter_import_files (doc_id)",
            "ON CONFLICT (import_id, path_key) DO NOTHING",
            "IF inserted > 0 THEN UPDATE public.matter_imports SET walked_at = NULL",
            "SET walked_at = clock_timestamp()",
        ):
            self.assertIn(fragment, self.sql)
        upload = MIGRATIONS[f"{ROOT}/migrations/0076_pdf_pages.sql"]
        expression = upload.split("v_doc_id := ")[1].split(";")[0]
        self.assertIn(expression.replace("p_sha256", "(item->>'sha256')"), self.sql)
        known = self.sql.split("FUNCTION public.import_known(")[1].split("$function$;")[0]
        self.assertNotRegex(known, r"\bpath\b")

    def test_only_the_guarded_definers_are_granted_and_reasserted(self) -> None:
        role, = (spec for spec in ROLE_SPECS if spec.name == "gideon_import")
        self.assertIsNone(role.secret_name)
        self.assertEqual(role.memberships, ())
        self.assertEqual([spec.name for spec in ROLE_SPECS if spec.functions], [role.name])
        guard = self.sql.split("IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gideon_import') THEN ")[1]
        grants = guard.split("END IF;")[0]
        self.assertIn("GRANT USAGE ON SCHEMA public TO gideon_import;", grants)
        signatures = re.findall(r"GRANT EXECUTE ON FUNCTION (.*?) TO gideon_import;", grants)
        self.assertEqual(role.functions, tuple(signatures))
        self.assertEqual(
            [signature.split("(")[0] for signature in signatures],
            [
                "public.import_begin", "public.import_find", "public.import_known", "public.import_put",
                "public.import_seal", "public.import_list", "public.import_counts",
            ],
        )
        self.assertEqual(self.sql.count("GRANT "), len(signatures) + 1)
        self.assertEqual(self.sql.count("SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"), len(signatures))
        for signature in signatures:
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
            self.assertIn(f"CREATE OR REPLACE FUNCTION {signature.split('(')[0]}(", self.sql)


class Migration0083(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0083_matter_owners.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_columns_and_definer_can_be_applied_again(self) -> None:
        self.assertIn(
            "ALTER TABLE kb_registry "
            f"ADD COLUMN IF NOT EXISTS owner_user_id text CHECK (owner_user_id ~ '^{TRIP_CHAT_ID_PATTERN.pattern}$'), "
            "ADD COLUMN IF NOT EXISTS unowned_since timestamptz "
            "CHECK (unowned_since IS NULL OR retention_class = 'matter');",
            self.sql,
        )
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.matter_owners_record( "
            "p_run_id uuid, p_release text, p_owners jsonb, p_days integer ) "
            "RETURNS TABLE (kb_id text, event text, unowned_since timestamptz, expires_at timestamptz) "
            "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$",
            self.sql,
        )
        self.assertNotRegex(self.sql, r"\bDROP\b|\bDELETE\b")

    def test_passwordless_writer_and_readers_each_have_one_object(self) -> None:
        role, = (spec for spec in ROLE_SPECS if spec.name == "gideon_owners")
        self.assertIsNone(role.secret_name)
        self.assertFalse(role.no_login)
        self.assertEqual(role.memberships, ())
        signature = "public.matter_owners_record(uuid, text, jsonb, integer)"
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertIn("ALTER VIEW public.unowned_matters OWNER TO gideon;", self.sql)
        self.assertEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION {signature} TO {role.name};",
            f"GRANT USAGE ON SCHEMA public TO {role.name};",
            "GRANT SELECT ON TABLE public.unowned_matters TO gideon_ro_metrics, gideon_ro_session;",
        ])
        # The push smoke's installed release may predate the role (run 51948294734).
        self.assertIn(
            "DO $owners$ BEGIN "
            f"IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role.name}') THEN "
            f"GRANT EXECUTE ON FUNCTION {signature} TO {role.name}; "
            f"GRANT USAGE ON SCHEMA public TO {role.name}; "
            "END IF; END; $owners$;",
            self.sql,
        )

    def test_validation_precedes_locks_and_each_change_is_audited_before_return(self) -> None:
        body = self.sql.split("$function$")[1]
        before, after = body.split("PERFORM public.audit_log_ensure_partition(now());")
        self.assertNotRegex(before, r"\b(?:INSERT|UPDATE|DELETE)\b")
        for clause in (
            "p_run_id IS NULL", "p_release IS NULL", "p_days NOT BETWEEN 1 AND 3650",
            "jsonb_typeof(p_owners) IS DISTINCT FROM 'array'",
            "GROUP BY item->>'kb_id' HAVING count(*) > 1",
        ):
            self.assertIn(clause, before)
        self.assertIn(
            "ON o.kb_id = k.kb_id WHERE k.retention_class = 'matter' ORDER BY k.kb_id FOR UPDATE OF k",
            after,
        )
        events = after.split("RETURN NEXT;")
        self.assertEqual(len(events), 4)
        for block, kind in zip(events[:3], ("matter_owner_changed", "matter_unowned", "matter_unowned_ended"), strict=True):
            self.assertIn(
                f"event := '{kind}'; INSERT INTO public.audit_log (run_id, kind, user_id, kb_ids, release, detail) "
                "VALUES (p_run_id, event, reading.owner_user_id, ARRAY[kb_id], p_release,",
                block,
            )
        self.assertIn("reading.prior_owner IS NOT NULL AND reading.prior_owner <> reading.owner_user_id", events[0])
        self.assertIn("IF reading.unowned AND unowned_since IS NULL THEN", events[1])
        self.assertIn("expires_at := unowned_since + make_interval(days => p_days)", events[1])
        self.assertIn("ELSIF NOT reading.unowned AND unowned_since IS NOT NULL THEN", events[2])
        self.assertIn("CASE WHEN changed THEN 'reassigned' ELSE 'restored' END", events[2])
        self.assertIn("unowned_since := NULL; expires_at := NULL;", events[3])
        self.assertIn("WHERE k.kb_id = reading.kb_id;", events[3])

    def test_view_counts_bindings_only_for_marked_matters(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE VIEW public.unowned_matters AS "
            "SELECT k.kb_id, k.owner_user_id, k.unowned_since, k.expires_at, count(*) AS binding_count "
            "FROM public.kb_registry AS k JOIN public.kb_documents AS d ON d.kb_id = k.kb_id "
            "WHERE k.retention_class = 'matter' AND k.unowned_since IS NOT NULL GROUP BY k.kb_id;",
            self.sql,
        )


class Migration0084(unittest.TestCase):
    """The original five case-law tables share a row trigger and a final check."""

    TABLES = ("opinions", "section_authors", "section_forms", "citations", "citation_signals")

    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0084_case_law_only_rows.sql"])
        self.before_check, marker, self.check = self.sql.partition(" DO $check$ ")
        self.assertTrue(marker)
        self.assertRegex(self.check, r"^[^$]+ END; \$check\$;$")

    def test_every_statement_converges_under_a_new_stem(self) -> None:
        self.assertNotRegex(self.sql, r"(?i)\b(?:DROP TRIGGER|GRANT)\b")
        header, body = self.before_check.split(" AS $function$ ")
        self.assertEqual(header.split("; "), [
            "SET LOCAL lock_timeout = '5s'",
            "CREATE OR REPLACE FUNCTION public.case_law_only_row() RETURNS trigger LANGUAGE plpgsql "
            "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp",
        ])
        _, statements = body.split("$function$; ")
        owner, revoke, *triggers = statements.removesuffix(";").split("; ")
        self.assertEqual(owner, "ALTER FUNCTION public.case_law_only_row() OWNER TO gideon")
        self.assertEqual(revoke, "REVOKE ALL ON FUNCTION public.case_law_only_row() FROM PUBLIC")
        self.assertCountEqual(triggers, [
            "CREATE OR REPLACE TRIGGER case_law_only_row "
            f"BEFORE INSERT OR UPDATE OF doc_id ON public.{table} "
            "FOR EACH ROW EXECUTE FUNCTION public.case_law_only_row()"
            for table in self.TABLES
        ])
        self.assertNotRegex(self.check, r"(?i)\b(?:INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|EXECUTE|CALL)\b")

    def test_refusals_name_only_the_table_or_affected_counts(self) -> None:
        messages = re.findall(r"RAISE EXCEPTION (.*?) USING ERRCODE = '(\w+)';", self.sql)
        self.assertEqual(len(messages), 2)
        refusal, standing = messages
        self.assertEqual(refusal, ("'% requires a caselaw or authority document', TG_TABLE_NAME", "PGC01"))
        self.assertEqual(standing[1], "PGC02")
        self.assertEqual(standing[0].count("%"), 1)
        self.assertTrue(standing[0].endswith("', affected_tables"))
        self.assertIn("No row was changed.", standing[0])
        self.assertIn("The developer must trace these rows before applying the release.", standing[0])
        for message, _ in messages:
            self.assertNotRegex(message, r"(?i)\b(?:NEW|doc_id)\b")

    def test_the_last_block_counts_documents_once_per_affected_table(self) -> None:
        self.assertIn(f"WHERE (d.{Migration0064.PROFILES}) IS NOT TRUE", self.check)
        counts = re.findall(
            r"SELECT '(\w+)', count\(\*\) FROM outside_list AS d "
            r"WHERE EXISTS \(SELECT 1 FROM public\.(\w+) AS t WHERE t.doc_id = d.doc_id\)", self.check,
        )
        self.assertCountEqual(counts, [(table, table) for table in self.TABLES])
        self.assertIn(
            "SELECT string_agg(table_name || ' ' || documents, ', ' ORDER BY table_name) "
            "INTO affected_tables FROM counts AS c(table_name, documents) WHERE documents > 0; "
            "IF affected_tables IS NOT NULL THEN RAISE EXCEPTION", self.check,
        )


class Migration0085(unittest.TestCase):
    """The upload hook and the turn reader share only an agreed file name."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0085_owui_file_names.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_column_and_open_accept_the_same_name_range_as_the_hook(self) -> None:
        self.assertIn("ALTER TABLE owui_files ADD COLUMN IF NOT EXISTS name text;", self.sql)
        # PostgreSQL text excludes NUL. Compare both SQL sites with the hook on C0, DEL, C1 and their neighbours.
        controls = r"[\u0001-\u001f\u007f-\u009f]"
        prefix = b"abcdef01-2345-4678-9abc-def012345678_"
        for point in (*range(1, 0xa1), 0x2028):
            with self.subTest(point=point):
                char = chr(point)
                _, name = process._file_id([(b"x-filename", prefix + f"a{char}b".encode())])
                self.assertEqual(name is None, re.fullmatch(controls, char) is not None)
        self.assertIn(
            f"CHECK ( char_length(name) BETWEEN 1 AND {process.FILE_NAME_LIMIT} AND name = btrim(name) AND name !~ '{controls}' );",
            self.sql,
        )
        self.assertIn(
            f"IF p_name IS NOT NULL AND ( char_length(p_name) NOT BETWEEN 1 AND {process.FILE_NAME_LIMIT} "
            f"OR p_name <> btrim(p_name) OR p_name ~ '{controls}' ) THEN RAISE EXCEPTION 'invalid upload file name';",
            self.sql,
        )

    def test_open_inserts_once_and_the_old_signature_supplies_null(self) -> None:
        self.assertIn(
            "FUNCTION public.upload_open_file( p_sha256 text, p_deadline_seconds integer, p_file_id text, p_name text )",
            self.sql,
        )
        self.assertIn(
            "INSERT INTO public.owui_files (file_id, doc_id, name) SELECT p_file_id, d.doc_id, p_name "
            "FROM public.documents AS d WHERE d.doc_id = v_open.doc_id AND d.profile = 'matter' "
            "ON CONFLICT (file_id) DO NOTHING;", self.sql,
        )
        self.assertIn("SELECT * FROM public.upload_open_file(p_sha256, p_deadline_seconds, p_file_id, NULL);", self.sql)

    def test_only_agreed_names_with_a_live_learned_binding_are_returned(self) -> None:
        self.assertIn(
            "FUNCTION public.matter_document_names(p_kb_ids text[], p_doc_ids text[]) RETURNS TABLE (doc_id text, name text)",
            self.sql,
        )
        self.assertIn("WHERE d.profile = 'matter' AND d.doc_id = ANY(p_doc_ids)", self.sql)
        # Every asked document needs a live granted binding; its name needs a learned one and agreeing files.
        self.assertIn(
            "AND EXISTS ( SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id "
            "AND b.kb_id = ANY(p_kb_ids) AND b.state <> 'removing' ); $function$;", self.sql,
        )
        self.assertIn(
            "CASE WHEN f.files > 0 AND f.named = f.files AND f.names = 1 AND EXISTS ( SELECT 1 FROM public.kb_documents AS b "
            "WHERE b.doc_id = d.doc_id AND b.kb_id = ANY(p_kb_ids) AND b.learned AND b.state <> 'removing' ) THEN f.name END",
            self.sql,
        )

    def test_only_the_hook_opens_and_only_the_turn_reader_reads_names(self) -> None:
        self.assertIn("REVOKE SELECT ON TABLE public.owui_files FROM gideon_worker;", self.sql)
        grants = ["GRANT SELECT (file_id, doc_id, seen_at) ON TABLE public.owui_files TO gideon_worker;"]
        for signature, role in (
            ("public.upload_open_file(text, integer, text, text)", api.UPLOAD_ROLE),
            ("public.upload_open_file(text, integer, text)", api.UPLOAD_ROLE),
            ("public.matter_document_names(text[], text[])", "gideon_ro_turn"),
        ):
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {role};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)


class Migration0086(unittest.TestCase):
    def test_repeatable_insert_only_picks_per_edge_and_rule(self) -> None:
        sql = MIGRATIONS[f"{ROOT}/migrations/0086_citation_picks.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", sql).split())
        self.assertIn("CREATE TABLE IF NOT EXISTS citation_picks (", sql)
        self.assertIn("PRIMARY KEY (citation_id, pipeline, rule)", sql)
        self.assertIn("FOREIGN KEY (citation_id, pipeline) REFERENCES citations (citation_id, pipeline)", sql)
        self.assertIn("doc_id text NOT NULL REFERENCES documents(doc_id)", sql)
        self.assertIn("to_cluster bigint NOT NULL", sql)
        self.assertIn("picked_at timestamptz NOT NULL", sql)
        self.assertIn("rule text NOT NULL CHECK (rule ~", sql)
        for column in ("to_cluster", "doc_id"):
            self.assertIn(f"CREATE INDEX IF NOT EXISTS citation_picks_{column}_idx ON citation_picks ({column});", sql)
        forms = MIGRATIONS[f"{ROOT}/migrations/0071_section_forms.sql"]
        self.assertEqual(
            re.findall(r"GRANT [^;]+;", sql),
            re.findall(r"GRANT [^;]+;", forms.replace("section_forms", "citation_picks")),
        )

    def test_carries_the_case_law_function_so_it_stands_without_0084(self) -> None:
        def function(stem: str) -> str:
            text = " ".join(re.sub(r"--[^\n]*", "", MIGRATIONS[f"{ROOT}/migrations/{stem}.sql"]).split())
            start = text.index("CREATE OR REPLACE FUNCTION public.case_law_only_row()")
            return text[start:text.index("FROM PUBLIC;", start) + len("FROM PUBLIC;")]

        self.assertEqual(function("0086_citation_picks"), function("0084_case_law_only_rows"))


class Migration0087(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0087_session_bindings.sql"])

    def test_only_upload_can_execute_the_two_definers(self) -> None:
        self.assertEqual(self.sql.count("SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"), 2)
        grants = []
        for signature in ("public.session_bind(text, text, text)", "public.session_binding_states(text, text[])"):
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {api.UPLOAD_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)

    def test_only_a_ready_file_opens_one_session_binding_without_prior_row_locks(self) -> None:
        self.assertIn(
            "FROM public.owui_files AS f JOIN public.documents AS d ON d.doc_id = f.doc_id "
            "WHERE f.file_id = p_file_id AND d.profile = 'matter'; IF NOT FOUND THEN state := 'unrecorded'; "
            "ELSIF v_status = 'processing' THEN state := 'processing'; ELSIF v_status = 'ready' THEN BEGIN "
            "state := public.binding_open('session:' || p_chat_id, doc_id, p_added_by);", self.sql,
        )
        self.assertNotIn("FOR UPDATE", self.sql)
        self.assertIn(
            "WHEN raise_exception THEN IF SQLERRM <> 'binding room unread' THEN RAISE; END IF; "
            "state := 'unread'; END; ELSE state := 'failed'; END IF; RETURN NEXT;", self.sql,
        )

    def test_poll_reads_only_the_requested_bindings_in_one_chat(self) -> None:
        self.assertIn(
            "LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$ "
            "SELECT b.doc_id, b.state FROM public.kb_documents AS b "
            "WHERE b.kb_id = 'session:' || p_chat_id AND b.doc_id = ANY(p_doc_ids); $function$;", self.sql,
        )


class Migration0088(unittest.TestCase):
    execute = f"GRANT EXECUTE ON FUNCTION public.room_left(public.search_room) TO {worker.METRICS_ROLE};"

    def test_search_room_readers_and_metrics_only_execution(self) -> None:
        sql = MIGRATIONS[f"{ROOT}/migrations/0088_search_room_readers.sql"]
        self.assertEqual(re.findall(r"GRANT [^;]+;", sql), [
            f"GRANT SELECT ON TABLE public.search_room TO {worker.METRICS_ROLE}, gideon_ro_session;",
            self.execute,
        ])

    def test_only_metrics_can_execute_room_left_across_migrations(self) -> None:
        # The Grafana reader also runs it, for the "Search room low" rule.
        allowed = {self.execute.lower(), self.execute.replace(worker.METRICS_ROLE, "gideon_ro_grafana").lower()}
        for path in (ROOT / "migrations").glob("*.sql"):
            with self.subTest(migration=path.name):
                sql = re.sub(r"--[^\n]*|/\*.*?\*/", " ", path.read_text(encoding="utf-8"), flags=re.S)
                sql = " ".join(sql.replace('"', "").lower().split())
                for grant in re.findall(r"\bgrant [^;]+;", sql):
                    self.assertNotRegex(grant, r"\bon all functions in schema public\b")
                    if re.search(r"\broom_left\b", grant):
                        self.assertIn(grant, allowed)


class Migration0089(unittest.TestCase):
    """A matter's asserted citations belong to its document and pipeline."""

    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0089_document_citations.sql"])

    def test_spans_and_ordinals_leave_with_the_document(self) -> None:
        for clause in (
            "CREATE TABLE IF NOT EXISTS document_citations (",
            "doc_id text NOT NULL REFERENCES public.documents(doc_id) ON DELETE CASCADE",
            "pipeline text NOT NULL",
            "ordinal integer NOT NULL CHECK (ordinal >= 0)",
            "char_start integer NOT NULL CHECK (char_start >= 0)",
            "char_end integer NOT NULL CHECK (char_end > char_start)",
            "pattern_id text NOT NULL",
            "PRIMARY KEY (doc_id, pipeline, char_start)",
            "UNIQUE (doc_id, pipeline, ordinal)",
        ):
            self.assertIn(clause, self.sql)
        self.assertNotRegex(self.sql, r"\b(raw_cite|pincite|to_cluster|to_authority)\b")

    def test_coordinates_and_vocabulary_follow_citations(self) -> None:
        citations = Migration0064._sql((ROOT / "migrations/0013_citations.sql").read_text())
        for prefix in ("cite_type text NOT NULL CHECK", "cite_form text NOT NULL CHECK", "CHECK (key IS NULL"):
            start = citations.index(prefix)
            self.assertIn(citations[start:citations.index("))", start) + 2], self.sql)
        self.assertIn("CHECK (reporter_cite IS NULL OR cite_type = 'case_cite')", self.sql)
        for column in ("reporter_cite", "key"):
            self.assertIn(f"{column} text,", self.sql)
            self.assertRegex(self.sql, rf"char_length\({column}\) BETWEEN 1 AND [1-9]\d*")
            self.assertIn(rf"{column} !~ '[\u0001-\u001f\u007f-\u009f\u2028\u2029]'", self.sql)

    def test_only_matter_documents_and_only_the_worker_inserts(self) -> None:
        function = "public.matter_only_row()"
        self.assertIn(
            f"CREATE OR REPLACE FUNCTION {function} RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER "
            "SET search_path = pg_catalog, public, pg_temp AS $function$ BEGIN IF NOT EXISTS ( "
            "SELECT 1 FROM public.documents WHERE doc_id = NEW.doc_id AND profile = 'matter' ) THEN "
            "RAISE EXCEPTION '% requires a matter document', TG_TABLE_NAME USING ERRCODE = 'PGC03'; "
            "END IF; RETURN NEW; END; $function$;", self.sql,
        )
        self.assertIn(f"ALTER FUNCTION {function} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC;", self.sql)
        self.assertIn(
            "CREATE OR REPLACE TRIGGER matter_only_row BEFORE INSERT OR UPDATE OF doc_id "
            f"ON public.document_citations FOR EACH ROW EXECUTE FUNCTION {function};", self.sql,
        )
        self.assertEqual(re.findall(r"(?i)GRANT [^;]+;", self.sql), [
            f"GRANT INSERT ON TABLE public.document_citations TO {worker.WORKER_ROLE};",
        ])


class Migration0090(unittest.TestCase):
    """Word paragraph anchors widen the kind check and require a scheme and rule."""

    def test_only_the_kind_and_paragraph_checks_are_replaced_in_full(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0066_sheet_rows.sql"]
        match = re.search(r"kind IN \(([^)]+)\)", previous)
        assert match is not None
        kinds = [*re.findall(r"'([^']+)'", match[1]), "paragraph"]
        self.assertEqual(tuple(kinds), worker.ANCHOR_KINDS[:worker.ANCHOR_KINDS.index("paragraph") + 1])
        names = ", ".join(f"'{kind}'" for kind in kinds)
        text = MIGRATIONS[f"{ROOT}/migrations/0090_word_paragraphs.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, (
            "ALTER TABLE anchors DROP CONSTRAINT IF EXISTS anchors_kind_check, "
            "DROP CONSTRAINT IF EXISTS anchors_paragraph_attrs_check, "
            f"ADD CONSTRAINT anchors_kind_check CHECK (kind IN ( {names} )), "
            "ADD CONSTRAINT anchors_paragraph_attrs_check CHECK ( "
            "kind <> 'paragraph' OR COALESCE( jsonb_typeof(attrs -> 'scheme') = 'string' AND "
            "jsonb_typeof(attrs -> 'rule') = 'number', false ) );"
        ))


class Migration0091(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0091_member_bindings.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = {
            (name, parameters.count(",") + 1): body
            for name, parameters, body in re.findall(
                r"CREATE OR REPLACE FUNCTION public\.(\w+)\((.*?)\) RETURNS (.*?)\$function\$;", self.sql,
            )
        }

    def test_existing_bindings_keep_their_own_hold_and_learned_requires_it(self) -> None:
        self.assertIn(
            "ALTER TABLE kb_documents ADD COLUMN IF NOT EXISTS own boolean NOT NULL DEFAULT true, "
            "DROP CONSTRAINT IF EXISTS kb_documents_learned_own, "
            "ADD CONSTRAINT kb_documents_learned_own CHECK (NOT learned OR own);", self.sql,
        )

    def test_open_members_and_both_closes_are_granted_to_the_worker_and_the_internal_step_is_private(self) -> None:
        grants = []
        for name, parameters, result, language in (
            ("binding_members", "", "TABLE (opened integer, refused integer)", "plpgsql"),
            ("binding_open", "p_added_by text, p_learned boolean", "text", "plpgsql"),
            ("binding_open_members", "p_added_by text, p_learned boolean",
             "TABLE (root_state text, opened integer, refused integer)", "plpgsql"),
            ("binding_close", "p_guard text", "text", "plpgsql"),
            ("binding_close", "", "text", "sql"),
        ):
            arguments = "p_kb_id text, p_doc_id text"
            if parameters:
                arguments += f", {parameters}"
            self.assertIn(
                f"CREATE OR REPLACE FUNCTION public.{name}({arguments}) RETURNS {result} "
                f"LANGUAGE {language} SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$",
                self.sql.replace("( ", "(").replace(" )", ")"),
            )
            types = ", ".join(arg.split()[1] for arg in arguments.split(", "))
            signature = f"public.{name}({types})"
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
            if name != "binding_open_members":
                grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)

    def test_open_validates_and_rolls_back_the_registry_insert_on_refusal(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0073_binding_learned.sql"]
        validation = previous[previous.index("IF p_kb_id IS NULL"):previous.index("-- The subtransaction")]
        body = self.functions["binding_open", 4]
        self.assertIn(" ".join(validation.split()), body)
        self.assertIn("BEGIN INSERT INTO public.kb_registry", body)
        self.assertIn(
            "ON CONFLICT (kb_id) DO NOTHING; SELECT s.root_state INTO STRICT v_state "
            "FROM public.binding_open_members(p_kb_id, p_doc_id, p_added_by, p_learned) AS s; "
            "EXCEPTION WHEN SQLSTATE 'PGR01' THEN RETURN 'room'; END; RETURN v_state;", body,
        )

    def test_open_locks_all_documents_in_order_before_bindings_and_room(self) -> None:
        body = self.functions["binding_open_members", 4]
        locks = [
            "FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE",
            "ORDER BY d.doc_id FOR UPDATE OF d",
            "PERFORM 1 FROM unnest(v_locked) AS l(doc_id) "
            "JOIN public.kb_documents AS b ON b.kb_id = p_kb_id AND b.doc_id = l.doc_id ORDER BY b.doc_id FOR UPDATE OF b",
            "FROM public.search_room AS r WHERE r.id = 1 FOR UPDATE",
        ]
        self.assertEqual(body.count("FOR UPDATE"), len(locks))
        positions = [body.index(lock) for lock in locks]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("WITH RECURSIVE ready(doc_id) AS", body)
        self.assertNotRegex(self.sql, r"\b[a-z]\.(?:doc_id|container|member) = ANY\(v_")
        self.assertIn("AND d.status = 'ready' UNION SELECT d.doc_id FROM ready", body)
        self.assertIn("JOIN public.documents AS d ON d.doc_id = m.member", body)
        self.assertIn("FILTER (WHERE l.status = 'ready')", body)
        self.assertNotRegex(body, r"\b(?:depth|LIMIT)\b")
        self.assertLess(body.index("FROM public.search_room"), body.index("INSERT INTO public.kb_documents"))

    def test_only_accepted_parents_pass_on_holds_and_each_member_is_decided_once(self) -> None:
        body = self.functions["binding_open_members", 4]
        pending, _, removing = worker.BINDING_STATES
        self.assertIn("v_left := public.room_left(v_room)", body)
        self.assertIn("IF v_root THEN RAISE EXCEPTION SQLSTATE 'PGR01'", body)
        self.assertIn("refused := refused + 1; CONTINUE;", body)
        self.assertIn("reserved_chunks = r.reserved_chunks + v_chunks WHERE r.id = 1 RETURNING r.* INTO v_room", body)
        self.assertIn(f"VALUES (p_kb_id, v_id, v_adder, '{pending}', v_root AND p_learned, v_root)", body)
        self.assertIn(f"ELSIF v_state = '{removing}' THEN", body)
        self.assertIn("learned = v_root AND p_learned, own = v_root", body)
        self.assertIn("AND v_root AND NOT v_own THEN UPDATE public.kb_documents AS b SET own = true, learned = p_learned", body)
        self.assertIn("opened := opened + 1", body)
        self.assertIn(
            "SELECT m.member FROM unnest(v_parents) AS p(doc_id) JOIN public.document_members AS m "
            "ON m.container = p.doc_id INTERSECT SELECT unnest(v_ready) EXCEPT SELECT unnest(v_seen)", body,
        )
        # One read of the waiting binds, before the walk and never inside it.
        waiting = (
            "SELECT coalesce(jsonb_object_agg(j.args->>'doc_id', true), '{}'::jsonb) INTO v_waiting "
            f"FROM public.procrastinate_jobs AS j WHERE j.status = 'todo' AND j.task_name = '{worker.BIND_TASK}' "
            "AND j.args->>'doc_id' IS NOT NULL "
            "AND j.args = jsonb_build_object('kb_id', p_kb_id, 'doc_id', j.args->>'doc_id');"
        )
        self.assertEqual(body.count("FROM public.procrastinate_jobs"), 1)
        self.assertLess(body.index(waiting), body.index("WHILE cardinality(v_level) > 0 LOOP"))
        self.assertIn(f"IF v_state = '{pending}' AND (v_opened OR NOT (v_waiting ? v_id)) THEN", body)
        self.assertIn("v_opened := NOT FOUND OR v_state = 'removing';", body)
        self.assertIn("v_root_ready := p_doc_id = ANY(coalesce(v_ready, ARRAY[]::text[]));", body)
        self.assertIn("IF NOT v_root OR v_root_ready THEN", body)
        self.assertIn(
            f"ROW('{worker.BINDING_QUEUE}', '{worker.BIND_TASK}', {worker.BINDING_PRIORITY}, v_id, NULL, v_args, NULL)",
            body,
        )

    def test_members_validates_both_ids_and_returns_the_internal_counts_without_opening_the_root(self) -> None:
        body = self.functions["binding_members", 2]
        previous = MIGRATIONS[f"{ROOT}/migrations/0078_binding_reopen.sql"]
        validation = previous[previous.index("IF p_kb_id IS NULL"):previous.index("SELECT b.state")]
        self.assertIn(" ".join(validation.split()), body)
        self.assertIn(
            "RETURN QUERY SELECT s.opened, s.refused "
            "FROM public.binding_open_members(p_kb_id, p_doc_id, NULL, false) AS s;", body,
        )

    def test_two_argument_close_delegates_without_a_guard(self) -> None:
        self.assertIn(
            "AS $function$ SELECT public.binding_close(p_kb_id, p_doc_id, NULL);",
            self.functions["binding_close", 2],
        )

    def test_close_checks_the_guard_after_locking_the_tenant_then_its_bindings(self) -> None:
        body = self.functions["binding_close", 3]
        previous = MIGRATIONS[f"{ROOT}/migrations/0065_matter_bindings.sql"].split("FUNCTION public.binding_close(")[1]
        validation = previous[previous.index("IF p_kb_id IS NULL"):previous.index("PERFORM 1")]
        self.assertIn(" ".join(validation.split()), body)
        removing = worker.BINDING_STATES[2]
        self.assertIn(f"IF p_guard IS NOT NULL AND p_guard NOT IN ('learned', '{removing}') THEN RAISE EXCEPTION", body)
        steps = [
            "FROM public.kb_registry AS k WHERE k.kb_id = p_kb_id FOR UPDATE; IF NOT FOUND THEN RETURN 'absent'",
            "FROM unnest(v_level) AS l(doc_id) JOIN public.kb_documents AS b ON b.kb_id = p_kb_id AND b.doc_id = l.doc_id",
            "ORDER BY b.doc_id FOR UPDATE OF b",
            "IF (p_guard = 'learned' AND NOT v_binding.learned)",
            f"OR (p_guard = '{removing}' AND v_binding.state <> '{removing}') THEN RETURN 'changed'",
            "UPDATE public.kb_documents AS b SET own = false, learned = false",
            "RETURN 'held'",
            f"SET state = '{removing}', indexed_at = NULL",
        ]
        positions = [body.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(body.count("FOR UPDATE"), 2)
        self.assertNotIn("search_room", body)
        self.assertIn("v_answer text := 'absent'", body)
        self.assertIn("RETURN v_answer;", body)

    def test_release_rechecks_shared_members_when_their_other_container_leaves(self) -> None:
        body = self.functions["binding_close", 3]
        removing = worker.BINDING_STATES[2]
        self.assertIn("v_level text[] := ARRAY[p_doc_id]", body)
        self.assertIn("WHILE cardinality(v_level) > 0 LOOP", body)
        self.assertNotRegex(body, r"\b(?:depth|LIMIT)\b")
        self.assertIn(f"b.doc_id = p_doc_id OR (NOT b.own AND b.state <> '{removing}')", body)
        # Each holder is read by its keys, never through one join over the tenant.
        self.assertIn(
            f"v_held := false; IF v_binding.state <> '{removing}' THEN FOR v_holder IN "
            "SELECT m.container FROM public.document_members AS m WHERE m.member = v_id AND m.container <> v_id LOOP",
            body,
        )
        self.assertIn(
            "SELECT EXISTS ( SELECT 1 FROM public.kb_documents AS h "
            f"WHERE h.kb_id = p_kb_id AND h.doc_id = v_holder AND h.state <> '{removing}' ) AND EXISTS ( "
            "SELECT 1 FROM public.documents AS d WHERE d.doc_id = v_holder AND d.status = 'ready' ) INTO v_held; "
            "EXIT WHEN v_held; END LOOP; END IF; IF v_held THEN",
            body,
        )
        self.assertNotIn("JOIN public.kb_documents AS h", body)
        self.assertIn("IF v_id = p_doc_id THEN RETURN 'held'; END IF; CONTINUE;", body)
        self.assertIn(f"v_answer := '{removing}'; v_released := array_append(v_released, v_id)", body)
        self.assertIn(
            "v_level := ARRAY( SELECT DISTINCT m.member FROM unnest(v_released) AS r(doc_id) "
            "JOIN public.document_members AS m ON m.container = r.doc_id", body,
        )
        self.assertIn("WHERE m.member <> p_doc_id ORDER BY m.member", body)
        self.assertIn("v_args := jsonb_build_object('kb_id', p_kb_id, 'doc_id', v_id)", body)
        waiting = (
            "SELECT coalesce(jsonb_object_agg(j.args->>'doc_id', true), '{}'::jsonb) INTO v_waiting "
            f"FROM public.procrastinate_jobs AS j WHERE j.status = 'todo' AND j.task_name = '{worker.UNBIND_TASK}' "
            "AND j.args->>'doc_id' IS NOT NULL "
            "AND j.args = jsonb_build_object('kb_id', p_kb_id, 'doc_id', j.args->>'doc_id');"
        )
        self.assertEqual(body.count("FROM public.procrastinate_jobs"), 1)
        self.assertLess(body.index(waiting), body.index("WHILE cardinality(v_level) > 0 LOOP"))
        self.assertIn("IF NOT (v_waiting ? v_id) THEN", body)
        self.assertIn(
            f"ROW('{worker.BINDING_QUEUE}', '{worker.UNBIND_TASK}', {worker.BINDING_PRIORITY}, v_id, NULL, v_args, NULL)",
            body,
        )


def _grants(migration: str) -> str:
    text = MIGRATIONS[f"{ROOT}/migrations/{migration}.sql"]
    return " ".join(re.sub(r"--[^\n]*", "", text).split())


# The relations granted to the Grafana reader by a migration of their own,
# written after the first migration had been applied and so left unedited.
_GRAFANA_LATER_RELATIONS = {
    "0093_grafana_reader_matter_owners": ("unowned_matters",),
    "0094_grafana_reader_upload_deadline_hits": ("upload_deadline_hits",),
    "0095_grafana_reader_search_room": ("citation_picks", "search_room"),
}
# A relation created after 0092 is granted to the Grafana reader by its own migration.
_GRAFANA_LATER_TABLES = {name for names in _GRAFANA_LATER_RELATIONS.values() for name in names} | {"held_matters"}


class Migration0092(unittest.TestCase):
    def test_only_schema_usage_and_select_on_the_readable_tables_in_order(self) -> None:
        tables = [name for name in tablesread.READABLE_TABLES if name not in _GRAFANA_LATER_TABLES]
        self.assertEqual(
            _grants("0092_grafana_reader"),
            "GRANT USAGE ON SCHEMA public TO gideon_ro_grafana; "
            f"GRANT SELECT ON TABLE {', '.join(tables)} TO gideon_ro_grafana;",
        )


class Migration0093To0095(unittest.TestCase):
    def test_each_grants_the_grafana_reader_select_on_its_relations(self) -> None:
        for migration, relations in _GRAFANA_LATER_RELATIONS.items():
            with self.subTest(migration=migration):
                self.assertLessEqual(set(relations), set(tablesread.READABLE_TABLES))
                select = (
                    f"GRANT SELECT ON TABLE {', '.join(f'public.{name}' for name in relations)} "
                    "TO gideon_ro_grafana;"
                )
                executes = "".join(
                    f" GRANT EXECUTE ON FUNCTION {function} TO gideon_ro_grafana;"
                    for function in _GRAFANA_FUNCTIONS
                    if migration == "0095_grafana_reader_search_room"
                )
                self.assertEqual(_grants(migration), select + executes)


class Migration0096(unittest.TestCase):
    """Every change to a matter's indexed set leaves a job able to see its commit."""

    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0096_matter_regroup.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.functions = dict(re.findall(r"CREATE OR REPLACE FUNCTION public\.(\w+)\((.*?)\$function\$;", self.sql))

    def test_only_the_worker_can_ask_and_both_definers_have_a_fixed_path(self) -> None:
        self.assertEqual(set(self.functions), {"matter_regroup_ask", "matter_regroup_changed"})
        for name, arguments, result in (("matter_regroup_ask", "p_kb_id text", "void"), ("matter_regroup_changed", "", "trigger")):
            signature = f"public.{name}({'text' if arguments else ''})"
            self.assertTrue(self.functions[name].startswith(
                f"{arguments}) RETURNS {result} LANGUAGE plpgsql SECURITY DEFINER "
                "SET search_path = pg_catalog, public, pg_temp AS $function$",
            ))
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION public.matter_regroup_ask(text) TO {worker.WORKER_ROLE};",
        ])
        self.assertIn(f"IF p_kb_id IS NULL OR p_kb_id !~ '^{binding.TENANT_PATTERN}$' THEN RAISE EXCEPTION",
                      self.functions["matter_regroup_ask"])

    def test_only_a_locked_waiting_job_covers_the_ask(self) -> None:
        ask = self.functions["matter_regroup_ask"]
        self.assertNotIn("kb_documents", ask)
        self.assertNotIn("interval", self.sql.lower())
        self.assertEqual(self.sql.count("procrastinate_defer_jobs_v1"), 1)
        self.assertEqual(ask.count("procrastinate_defer_jobs_v1"), 1)
        self.assertIn(
            "v_args := jsonb_build_object('kb_id', p_kb_id); PERFORM 1 FROM public.procrastinate_jobs AS j "
            f"WHERE j.status = 'todo' AND j.task_name = '{regroup.REGROUP_TASK}' AND j.args = v_args "
            "ORDER BY j.id LIMIT 1 FOR UPDATE SKIP LOCKED; IF FOUND THEN RETURN; END IF; "
            "v_job_id := (public.procrastinate_defer_jobs_v1(ARRAY[ "
            f"ROW('{regroup.REGROUP_QUEUE}', '{regroup.REGROUP_TASK}', {regroup.REGROUP_PRIORITY}, "
            f"'{regroup.REGROUP_LOCK_PREFIX}' || p_kb_id, NULL, v_args, NULL) "
            "]::public.procrastinate_job_to_defer_v1[]))[1]; IF v_job_id IS NULL THEN RAISE EXCEPTION", ask,
        )

    def test_indexing_and_deletion_ask_in_the_binding_transaction_on_every_install(self) -> None:
        indexed = binding.BINDING_STATES[1]
        self.assertIn(
            "IF TG_OP = 'DELETE' THEN PERFORM public.matter_regroup_ask(OLD.kb_id); "
            f"ELSIF OLD.state IS DISTINCT FROM '{indexed}' AND NEW.state = '{indexed}' THEN "
            "PERFORM public.matter_regroup_ask(NEW.kb_id); END IF;",
            self.functions["matter_regroup_changed"],
        )
        self.assertIn(
            "DROP TRIGGER IF EXISTS matter_regroup_changed ON public.kb_documents; "
            "CREATE TRIGGER matter_regroup_changed AFTER UPDATE OR DELETE ON public.kb_documents "
            "FOR EACH ROW EXECUTE FUNCTION public.matter_regroup_changed();", self.sql,
        )


class Migration0097(unittest.TestCase):
    """Slide anchors carry the numbering rule and file position."""

    def test_only_the_kind_and_slide_checks_are_replaced_in_full(self) -> None:
        previous = MIGRATIONS[f"{ROOT}/migrations/0090_word_paragraphs.sql"]
        match = re.search(r"kind IN \(([^)]+)\)", previous)
        assert match is not None
        kinds = [*re.findall(r"'([^']+)'", match[1]), "slide"]
        self.assertEqual(tuple(kinds), worker.ANCHOR_KINDS[:worker.ANCHOR_KINDS.index("slide") + 1])
        names = ", ".join(f"'{kind}'" for kind in kinds)
        text = MIGRATIONS[f"{ROOT}/migrations/0097_slide_anchors.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, (
            "ALTER TABLE anchors DROP CONSTRAINT IF EXISTS anchors_kind_check, "
            "DROP CONSTRAINT IF EXISTS anchors_slide_attrs_check, "
            f"ADD CONSTRAINT anchors_kind_check CHECK (kind IN ( {names} )), "
            "ADD CONSTRAINT anchors_slide_attrs_check CHECK ( "
            "kind <> 'slide' OR COALESCE( jsonb_typeof(attrs -> 'scheme') = 'string' AND "
            "jsonb_typeof(attrs -> 'rule') = 'number' AND "
            "jsonb_typeof(attrs -> 'position') = 'number', false ) );"
        ))


class Migration0098(unittest.TestCase):
    """The sweep can reach session ids and outcomes only through its four entry points."""

    def test_definers_have_fixed_paths_and_exact_execute_grants(self) -> None:
        sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0098_session_ends.sql"])
        retention = (
            "public.session_file_claim(text, text[])",
            "public.session_tenants()",
            "public.session_end(text, jsonb, uuid, text)",
            "public.session_settle(text, jsonb, uuid, text, text[])",
        )
        bind = "public.session_bind(text, text, text)"
        check = "public.session_check_outcomes(text, jsonb, uuid, text)"
        for signature in (*retention, bind, check):
            with self.subTest(signature=signature):
                name = signature.partition("(")[0]
                self.assertRegex(
                    sql, rf"CREATE OR REPLACE FUNCTION {re.escape(name)}\([^$]+? "
                    r"SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS \$function\$",
                )
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", sql)
        self.assertCountEqual(re.findall(r"GRANT [^;]+;", sql), [
            f"GRANT EXECUTE ON FUNCTION {bind} TO {api.UPLOAD_ROLE};",
            *(f"GRANT EXECUTE ON FUNCTION {signature} TO gideon_retention;" for signature in retention),
        ])

    def test_end_reads_waiting_unbinds_once_and_closes_attached_rows_first(self) -> None:
        sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0098_session_ends.sql"])
        body = sql.split("FUNCTION public.session_end(")[1].split("$function$;")[0]
        removing = worker.BINDING_STATES[2]
        waiting = (
            "SELECT coalesce(jsonb_object_agg(j.args->>'doc_id', true), '{}'::jsonb) INTO v_waiting "
            f"FROM public.procrastinate_jobs AS j WHERE j.status = 'todo' AND j.task_name = '{worker.UNBIND_TASK}' "
            "AND j.args->>'doc_id' IS NOT NULL "
            "AND j.args = jsonb_build_object('kb_id', v_kb_id, 'doc_id', j.args->>'doc_id');"
        )
        loop = "FROM public.kb_documents WHERE kb_id = v_kb_id ORDER BY own DESC, doc_id LOOP"
        self.assertEqual(body.count("FROM public.procrastinate_jobs"), 1)
        self.assertLess(body.index(waiting), body.index(loop))
        self.assertIn(
            f"IF NOT FOUND THEN CONTINUE; ELSIF v_state <> '{removing}' THEN "
            "PERFORM public.binding_close(v_kb_id, v_row.doc_id); "
            f"ELSIF v_row.state = '{removing}' AND NOT (v_waiting ? v_row.doc_id) THEN "
            "v_requeue := array_append(v_requeue, v_row.doc_id); END IF; END LOOP;", body,
        )
        # Rows an earlier unbind left removing are queued again in one batch.
        self.assertEqual(body.count("procrastinate_defer_jobs_v1("), 1)
        self.assertIn(
            f"SELECT ROW('{worker.BINDING_QUEUE}', '{worker.UNBIND_TASK}', {worker.BINDING_PRIORITY}, r.doc_id, NULL, "
            "jsonb_build_object('kb_id', v_kb_id, 'doc_id', r.doc_id), NULL )::public.procrastinate_job_to_defer_v1 "
            "FROM unnest(v_requeue) AS r(doc_id) ORDER BY r.doc_id", body,
        )
        self.assertIn("RAISE EXCEPTION 'unbinding defer refused'", body)


class Migration0099(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0099_text_encodings.sql"]
        self.sql = " ".join(re.sub(r"--[^\n]*", "", text).split())

    def test_the_three_nullable_columns_have_one_complete_shape_check(self) -> None:
        grammar = re.search(r"text_encoding ~ '([^']+)'", self.sql)
        assert grammar is not None
        self.assertEqual(self.sql.split(";", 1)[0], (
            "ALTER TABLE documents ADD COLUMN IF NOT EXISTS text_encoding text, "
            "ADD COLUMN IF NOT EXISTS text_encoding_assumed boolean, ADD COLUMN IF NOT EXISTS text_replaced integer, "
            "DROP CONSTRAINT IF EXISTS documents_text_encoding_check, "
            "ADD CONSTRAINT documents_text_encoding_check CHECK ( "
            "(text_encoding IS NULL AND text_encoding_assumed IS NULL AND text_replaced IS NULL) OR ( "
            f"profile = 'matter' AND text_encoding IS NOT NULL AND text_encoding ~ '{grammar[1]}' "
            "AND text_encoding_assumed IS NOT NULL AND text_replaced IS NOT NULL AND text_replaced >= 0 ) )"
        ))
        for word in encoding.WORDS:
            self.assertRegex(word, grammar[1])
        for invalid in ("", "UTF-8", "two words", "x" * 1000):
            self.assertNotRegex(invalid, grammar[1])

    def test_only_the_worker_can_call_the_guarded_finish_step(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.upload_text_encoding( "
            "p_doc_id text, p_job_id bigint, p_encoding text, p_assumed boolean, p_replaced integer "
            ") RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp "
            "AS $function$ BEGIN UPDATE public.documents AS d SET text_encoding = p_encoding, "
            "text_encoding_assumed = p_assumed, text_replaced = p_replaced "
            "WHERE d.doc_id = p_doc_id AND d.profile = 'matter' AND d.status = 'ready' AND d.job_id = p_job_id; "
            "IF NOT FOUND THEN RAISE EXCEPTION 'upload text encoding refused'; END IF; END; $function$;",
            self.sql,
        )
        signature = "public.upload_text_encoding(text, bigint, text, boolean, integer)"
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};",
        ])


class Migration0108(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0108_document_properties.sql"])

    def test_one_matter_row_with_at_least_one_usable_value(self) -> None:
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS document_properties ( doc_id text PRIMARY KEY "
            "REFERENCES public.documents(doc_id) ON DELETE CASCADE, created date, author text );",
            self.sql,
        )
        for name, check in (
            ("present", "created IS NOT NULL OR author IS NOT NULL"),
            ("created_check", f"created > DATE '{propertywire.DAY_FLOOR.isoformat()}'"),
            ("author_check", f" char_length(author) BETWEEN 1 AND {propertywire.AUTHOR_LIMIT} "
             r"AND author = btrim(author) AND author !~ '[\u0001-\u001f\u007f-\u009f]' "),
        ):
            constraint = f"document_properties_{name}"
            self.assertIn(f"DROP CONSTRAINT IF EXISTS {constraint}, ADD CONSTRAINT {constraint} CHECK ({check})", self.sql)
        self.assertIn(
            "CREATE OR REPLACE TRIGGER matter_only_row BEFORE INSERT OR UPDATE OF doc_id "
            "ON public.document_properties FOR EACH ROW EXECUTE FUNCTION public.matter_only_row();",
            self.sql,
        )

    def test_finish_requires_the_ready_matter_and_its_job(self) -> None:
        self.assertIn(
            "FUNCTION public.upload_file_properties( p_doc_id text, p_job_id bigint, p_created date, p_author text ) "
            "RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp "
            "AS $function$ BEGIN PERFORM 1 FROM public.documents AS d WHERE d.doc_id = p_doc_id AND d.profile = 'matter' "
            "AND d.status = 'ready' AND d.job_id = p_job_id FOR UPDATE; IF NOT FOUND THEN "
            "RAISE EXCEPTION 'upload file properties refused'; END IF; "
            "INSERT INTO public.document_properties (doc_id, created, author) VALUES (p_doc_id, p_created, p_author) "
            "ON CONFLICT (doc_id) DO UPDATE SET created = EXCLUDED.created, author = EXCLUDED.author; END; $function$;",
            self.sql,
        )

    def test_any_live_granted_binding_reads_the_day_and_author_once(self) -> None:
        self.assertIn(
            "FUNCTION public.matter_document_properties(p_kb_ids text[], p_doc_ids text[]) "
            "RETURNS TABLE (doc_id text, created text, author text) LANGUAGE sql STABLE SECURITY DEFINER "
            "SET search_path = pg_catalog, public, pg_temp AS $function$ "
            "SELECT d.doc_id, to_char(p.created, 'YYYY-MM-DD'), p.author FROM public.documents AS d "
            "JOIN public.document_properties AS p ON p.doc_id = d.doc_id "
            "WHERE d.profile = 'matter' AND d.doc_id = ANY(p_doc_ids) "
            "AND EXISTS ( SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id "
            "AND b.kb_id = ANY(p_kb_ids) AND b.state <> 'removing' ); $function$;",
            self.sql,
        )

    def test_only_execute_is_granted_to_each_caller(self) -> None:
        grants = []
        for signature, role in (
            ("public.upload_file_properties(text, bigint, date, text)", worker.WORKER_ROLE),
            ("public.matter_document_properties(text[], text[])", "gideon_ro_turn"),
        ):
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {role};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), grants)


class Migration0101(unittest.TestCase):
    def test_both_ready_signatures_grant_execute_only_to_the_worker(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0101_document_file_types.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        grants = []
        for suffix, language in ((", p_file_type text", "plpgsql"), ("", "sql")):
            parameters = (
                "p_doc_id text, p_job_id bigint, p_sha256 text, p_canonical_text_sha256 text, "
                f"p_at timestamptz{suffix}"
            )
            self.assertIn(
                f"CREATE OR REPLACE FUNCTION public.upload_finish_ready( {parameters} ) RETURNS void "
                f"LANGUAGE {language} SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$",
                sql,
            )
            types = ", ".join(parameter.split()[1] for parameter in parameters.split(", "))
            signature = f"public.upload_finish_ready({types})"
            self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", sql)
            self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", sql)
            grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", sql), grants)


class Migration0102(unittest.TestCase):
    def test_only_adds_a_rerunnable_reporter_cites_index(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0102_opinions_reporter_cites_index.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, "CREATE INDEX IF NOT EXISTS opinions_reporter_cites_idx ON public.opinions USING gin (reporter_cites);")


class Migration0103(unittest.TestCase):
    def test_only_adds_a_rerunnable_case_digits_index(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0103_opinions_case_digits_index.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        self.assertEqual(sql, (
            "CREATE INDEX IF NOT EXISTS opinions_case_digits_idx ON public.opinions "
            "(court, decided_date, regexp_replace(COALESCE(docket, ''), '[^0-9]', '', 'g'));"
        ))


class Migration0104(unittest.TestCase):
    """Timed anchors carry the layout rule and the start in milliseconds."""

    def test_kinds_and_required_time_attributes(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0104_transcript_times.sql"]
        sql = " ".join(re.sub(r"--[^\n]*", "", text).split())
        names = ", ".join(f"'{kind}'" for kind in worker.ANCHOR_KINDS)
        prefix = (
            "ALTER TABLE anchors DROP CONSTRAINT IF EXISTS anchors_kind_check, "
            "DROP CONSTRAINT IF EXISTS anchors_tr_time_attrs_check, "
            f"ADD CONSTRAINT anchors_kind_check CHECK (kind IN ( {names} )), "
            "ADD CONSTRAINT anchors_tr_time_attrs_check CHECK "
        )
        self.assertTrue(sql.startswith(prefix))
        # Exercise the check with SQLite's JSON type names and the same missing-key NULL.
        check = sql.removeprefix(prefix).removesuffix(";")
        check = check.replace("jsonb_typeof", "json_type").replace("'string'", "'text'")
        check = check.replace("'number'", "'integer'")
        with closing(sqlite3.connect(":memory:")) as database:
            database.execute(f"CREATE TABLE anchors (kind TEXT, attrs TEXT, CHECK {check})")
            insert = "INSERT INTO anchors VALUES ('tr_time', ?)"
            with self.assertRaises(sqlite3.IntegrityError):
                database.execute(insert, ('{"scheme":"text","rule":7}',))
            database.execute(insert, ('{"scheme":"text","rule":7,"start_ms":43000}',))


class Migration0105(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0105_matter_holds.sql"])

    def test_column_and_definer_can_be_applied_again(self) -> None:
        self.assertIn(
            "ALTER TABLE kb_registry ADD COLUMN IF NOT EXISTS held_since timestamptz "
            "CHECK (held_since IS NULL OR retention_class = 'matter');",
            self.sql,
        )
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.matter_hold_record( "
            "p_run_id uuid, p_release text, p_kb_id text, p_act text, p_asked_by text ) "
            "RETURNS TABLE (outcome text, held_since timestamptz) "
            "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$",
            self.sql,
        )
        self.assertNotRegex(self.sql, r"\bDROP\b|\bDELETE\b")

    def test_passwordless_writer_has_only_the_function_and_readers_gain_only_the_view(self) -> None:
        role, = (spec for spec in ROLE_SPECS if spec.name == "gideon_holds")
        self.assertIsNone(role.secret_name)
        self.assertFalse(role.no_login)
        self.assertEqual(role.memberships, ())
        signature = "public.matter_hold_record(uuid, text, text, text, text)"
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertIn("ALTER VIEW public.held_matters OWNER TO gideon;", self.sql)
        execute = f"GRANT EXECUTE ON FUNCTION {signature} TO {role.name};"
        usage = f"GRANT USAGE ON SCHEMA public TO {role.name};"
        self.assertEqual(re.findall(r"\bGRANT [^;]+;", self.sql), [
            execute, usage,
            "GRANT SELECT ON TABLE public.held_matters TO gideon_ro_metrics, gideon_ro_session, gideon_ro_grafana;",
        ])
        self.assertIn(
            "DO $holds$ BEGIN "
            f"IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role.name}') THEN "
            f"{execute} {usage} END IF; END; $holds$;",
            self.sql,
        )

    def test_validation_and_row_lock_precede_the_decision(self) -> None:
        body = self.sql.split("$function$")[1]
        before, after = body.split(
            "SELECT k.held_since INTO held_since FROM public.kb_registry AS k "
            "WHERE k.kb_id = p_kb_id AND k.retention_class = 'matter' FOR UPDATE OF k;"
        )
        for clause in (
            "p_run_id IS NULL", "p_release IS NULL OR p_release !~",
            f"p_kb_id IS NULL OR p_kb_id !~ '^{TRIP_CHAT_ID_PATTERN.pattern}$'",
            "p_act IS NULL OR p_act NOT IN ('set', 'lift')", "p_asked_by IS NOT NULL AND p_asked_by !~",
        ):
            self.assertIn(clause, before)
        unchanged, changes = after.split("PERFORM public.audit_log_ensure_partition(now());")
        self.assertNotRegex(before + unchanged, r"\b(?:INSERT|UPDATE|DELETE)\b")
        self.assertIn("IF NOT FOUND THEN outcome := 'no_matter';", unchanged)
        self.assertIn("ELSIF p_act = 'set' AND held_since IS NOT NULL THEN outcome := 'already_held';", unchanged)
        self.assertIn("ELSIF p_act = 'lift' AND held_since IS NULL THEN outcome := 'not_held';", unchanged)
        self.assertIn(
            "IF p_act = 'set' THEN outcome := 'set'; event := 'matter_hold_set'; "
            "UPDATE public.kb_registry AS k SET held_since = now() WHERE k.kb_id = p_kb_id "
            "RETURNING k.held_since INTO held_since;",
            changes,
        )
        self.assertIn(
            "ELSE outcome := 'lifted'; event := 'matter_hold_lifted'; "
            "UPDATE public.kb_registry AS k SET held_since = NULL WHERE k.kb_id = p_kb_id; END IF;",
            changes,
        )
        self.assertIn(
            "INSERT INTO public.audit_log (run_id, kind, user_id, kb_ids, release, detail) "
            "VALUES (p_run_id, event, NULL, ARRAY[p_kb_id], p_release, "
            "jsonb_strip_nulls(jsonb_build_object('held_since', held_since, 'asked_by', p_asked_by))); "
            "END IF; RETURN NEXT;",
            changes,
        )

    def test_unowned_view_appends_the_hold_and_held_view_needs_no_binding(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE VIEW public.unowned_matters AS "
            "SELECT k.kb_id, k.owner_user_id, k.unowned_since, k.expires_at, count(*) AS binding_count, k.held_since "
            "FROM public.kb_registry AS k JOIN public.kb_documents AS d ON d.kb_id = k.kb_id "
            "WHERE k.retention_class = 'matter' AND k.unowned_since IS NOT NULL GROUP BY k.kb_id;",
            self.sql,
        )
        self.assertIn(
            "CREATE OR REPLACE VIEW public.held_matters AS "
            "SELECT k.kb_id, k.held_since FROM public.kb_registry AS k "
            "WHERE k.retention_class = 'matter' AND k.held_since IS NOT NULL;",
            self.sql,
        )


class Migration0106(unittest.TestCase):
    def test_document_figures_and_whole_pairs_are_read_only_and_private_to_turns(self) -> None:
        sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0106_matter_ready_counts.sql"])
        signatures = (
            ("matter_document_counts", "p_kb_ids text[]", "kb_id text, ready bigint, processing bigint, failed bigint"),
            ("matter_failed_documents", "p_kb_ids text[], p_limit integer",
             "kb_id text, doc_id text, name text, container boolean, reasons jsonb"),
            ("matter_whole_documents", "p_kb_ids text[], p_doc_ids text[]", "kb_id text, doc_id text"),
        )
        grants = []
        for name, parameters, columns in signatures:
            with self.subTest(name=name):
                self.assertIn(
                    f"CREATE OR REPLACE FUNCTION public.{name}({parameters}) RETURNS TABLE ({columns}) "
                    "LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$",
                    sql,
                )
                types = ", ".join(parameter.split()[1] for parameter in parameters.split(", "))
                signature = f"public.{name}({types})"
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", sql)
                grants.append(f"GRANT EXECUTE ON FUNCTION {signature} TO {api.TURN_READER_ROLE};")
        self.assertEqual(re.findall(r"GRANT [^;]+;", sql), grants)
        self.assertEqual(sql.count("NOT LIKE 'session:%'"), len(signatures))
        self.assertEqual(sql.count("state <> 'removing'"), 2)
        self.assertIn("GROUP BY GROUPING SETS ((i.kb_id, i.doc_id, i.refusal), (i.doc_id, i.refusal))", sql)
        self.assertIn("bool_or(i.whole)", sql)
        self.assertIn("count(*) FILTER (WHERE NOT i.whole AND NOT i.lost)", sql)
        self.assertIn("FROM public.matter_document_names(", sql)
        self.assertIn("CASE WHEN m.reason = 'nesting' THEN 'archive-nesting' ELSE m.reason END", sql)
        self.assertIn("SELECT DISTINCT ON (g.id, f.item, f.refusal)", sql)
        self.assertIn("dense_rank() OVER (PARTITION BY a.id ORDER BY a.label, a.entry)", sql)
        self.assertIn("CASE WHEN r.place <= p_limit THEN r.entry END", sql)
        self.assertIn("jsonb_object_agg(t.reason, t.amount)", sql)
        self.assertIn("cardinality(p_kb_ids) <> cardinality(p_doc_ids)", sql)
        self.assertIn("FROM unnest(p_kb_ids, p_doc_ids) AS asked(kb_id, doc_id)", sql)
        self.assertIn("b.kb_id = asked.kb_id AND b.doc_id = asked.doc_id", sql)
        self.assertIn("b.state = 'indexed' AND d.status = 'ready'", sql)


class Migration0110(unittest.TestCase):
    def setUp(self) -> None:
        self.sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0110_matter_claims.sql"])
        self.writer, self.counts, self.failures = re.split(
            r"(?=CREATE OR REPLACE FUNCTION public\.matter_(?:document_counts|failed_documents)\()", self.sql,
        )

    def test_claims_follow_file_deletion_and_can_precede_a_binding(self) -> None:
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS kb_claims ( kb_id text NOT NULL CHECK (kb_id NOT LIKE 'session:%'), "
            "file_id text NOT NULL REFERENCES public.owui_files(file_id) ON DELETE CASCADE, "
            "seen_at timestamptz NOT NULL DEFAULT clock_timestamp(), missed boolean NOT NULL DEFAULT false, "
            "PRIMARY KEY (kb_id, file_id) );", self.sql,
        )
        self.assertIn("ALTER TABLE kb_claims OWNER TO gideon;", self.sql)
        self.assertIn("REVOKE ALL ON TABLE public.kb_claims FROM PUBLIC;", self.sql)
        self.assertNotRegex(self.writer, r"\b(kb_registry|kb_documents|documents|search_room|binding_open|procrastinate_jobs)\b")
        self.assertNotRegex(self.sql, r"\bDROP\b|\bADD (?:COLUMN|CONSTRAINT)\b")

    def test_only_the_worker_can_call_the_writer_and_no_role_gets_the_table(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.matter_claims_record(p_kb_ids text[], p_file_ids text[], p_complete boolean) "
            "RETURNS TABLE (kept bigint, unrecorded bigint, removed bigint) "
            "LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $function$", self.sql,
        )
        signature = "public.matter_claims_record(text[], text[], boolean)"
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.writer), [
            f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};",
        ])

    def test_replace_only_the_two_count_readers_under_their_existing_contracts(self) -> None:
        previous = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0106_matter_ready_counts.sql"])
        readers = self.counts + self.failures
        headers = r"CREATE OR REPLACE FUNCTION .*?AS \$function\$"
        permissions = r"(?:ALTER FUNCTION|REVOKE ALL ON FUNCTION|GRANT) [^;]+;"
        for pattern in (headers, permissions):
            expected = [row for row in re.findall(pattern, previous) if "matter_whole_documents(" not in row]
            self.assertTrue(expected)
            self.assertEqual(re.findall(pattern, readers), expected)
        self.assertNotIn("matter_whole_documents(", self.sql)
        self.assertNotIn("matter_document_names(", self.sql)

    def test_claims_are_direct_matter_items_in_the_asked_groups_only(self) -> None:
        for sql in (self.counts, self.failures):
            with self.subTest(function=sql.split("(", 1)[0]):
                self.assertIn("SELECT DISTINCT k.id FROM unnest(p_kb_ids) AS k(id) WHERE k.id NOT LIKE 'session:%'", sql)
                self.assertIn("WHERE b.state <> 'removing'", sql)
                self.assertIn(
                    "FROM asked AS a JOIN public.kb_claims AS c ON c.kb_id = a.id "
                    "JOIN public.owui_files AS o ON o.file_id = c.file_id "
                    "JOIN public.documents AS d ON d.doc_id = o.doc_id AND d.profile = 'matter'", sql,
                )
                self.assertNotIn("c.missed", sql)
                self.assertIn("FROM bound AS b JOIN public.document_members AS m ON m.container = b.doc_id", sql)
        self.assertIn("SELECT c.kb_id, o.doc_id, NULL::integer, false, d.status IN ('failed', 'withdrawn')", self.counts)
        self.assertIn("b.state = 'indexed' AND b.status = 'ready' AS whole", self.counts)
        self.assertIn("bool_or(i.whole) AS whole, bool_or(i.lost) AS lost", self.counts)
        self.assertIn("GROUP BY GROUPING SETS ((i.kb_id, i.doc_id, i.refusal), (i.doc_id, i.refusal))", self.counts)
        self.assertIn("count(*) FILTER (WHERE NOT i.whole AND NOT i.lost)", self.counts)
        self.assertIn(
            "SELECT c.kb_id, o.doc_id, o.doc_id, NULL::integer, false, true, "
            "CASE WHEN d.status = 'withdrawn' THEN 'withdrawn' ELSE d.failure_reason END", self.failures,
        )
        self.assertIn("WHERE d.status IN ('failed', 'withdrawn') UNION ALL", self.failures)
        self.assertIn("CASE WHEN m.reason = 'nesting' THEN 'archive-nesting' ELSE m.reason END", self.failures)
        self.assertIn("SELECT DISTINCT ON (g.id, f.item, f.refusal)", self.failures)
        self.assertIn("ORDER BY g.id, f.item, f.refusal, f.archive, g.label, f.entry", self.failures)
        self.assertIn("CASE WHEN r.place <= p_limit THEN r.entry END", self.failures)
        self.assertIn("jsonb_object_agg(t.reason, t.amount)", self.failures)

    def test_failure_labels_require_the_same_agreement_as_matter_document_names(self) -> None:
        previous = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0085_owui_file_names.sql"])
        names = previous.split("FUNCTION public.matter_document_names(", 1)[1]

        def agreement(sql: str, access: str) -> tuple[str, str]:
            condition = sql.split("CASE WHEN ", 1)[1].split(access, 1)[0]
            files = sql.split("CROSS JOIN LATERAL ( ", 1)[1].split(" ) AS f", 1)[0]
            return condition, files

        labels = self.failures.split("), labels AS (", 1)[1].split("), named AS (", 1)[0]
        self.assertEqual(agreement(labels, " AND d.learned"), agreement(names, " AND EXISTS ("))
        self.assertIn("AND d.learned THEN f.name END", labels)
        self.assertIn("SELECT x.entry AS doc_id, bool_or(x.learned) AS learned FROM failures AS x GROUP BY x.entry", labels)
        self.assertIn("CASE WHEN f.learned THEN n.name END AS local_name, n.name AS shared_name", self.failures)
        self.assertIn("VALUES (f.kb_id, f.local_name), (NULL::text, f.shared_name)", self.failures)

    def test_every_refusal_precedes_the_first_write(self) -> None:
        upload = MIGRATIONS[f"{ROOT}/migrations/0085_owui_file_names.sql"]
        file_pattern = upload.split("p_file_id !~ '", 1)[1].split("'", 1)[0]
        checks = self.sql.split("INSERT INTO", 1)[0]
        self.assertIn(
            "IF p_kb_ids IS NULL OR p_file_ids IS NULL OR p_complete IS NULL "
            "OR cardinality(p_kb_ids) <> cardinality(p_file_ids) THEN RAISE EXCEPTION", checks,
        )
        self.assertIn(
            f"FROM unnest(p_kb_ids) AS k(kb_id) WHERE k.kb_id IS NULL OR k.kb_id !~ '^{worker.TENANT_PATTERN}$' "
            "OR k.kb_id LIKE 'session:%' ) THEN RAISE EXCEPTION", checks,
        )
        self.assertIn(
            f"FROM unnest(p_file_ids) AS f(file_id) WHERE f.file_id IS NULL OR f.file_id !~ '{file_pattern}' "
            ") THEN RAISE EXCEPTION", checks,
        )

    def test_returning_pairs_clear_the_mark_before_complete_reads_age_absent_pairs(self) -> None:
        self.assertIn("SELECT DISTINCT kb_id, file_id FROM unnest(p_kb_ids, p_file_ids)", self.sql)
        self.assertIn("JOIN public.owui_files AS f ON f.file_id = p.file_id FOR KEY SHARE OF f", self.sql)
        self.assertIn(
            "INSERT INTO public.kb_claims AS c (kb_id, file_id) SELECT kb_id, file_id FROM recorded "
            "ON CONFLICT (kb_id, file_id) DO UPDATE SET missed = false WHERE c.missed", self.sql,
        )
        self.assertIn(
            "SELECT count(*), (SELECT count(*) FROM pairs) - count(*) INTO kept, unrecorded FROM recorded;", self.sql,
        )
        before, complete = self.sql.split("removed := 0; IF p_complete THEN ")
        self.assertNotIn("DELETE FROM", before)
        self.assertNotIn("SET missed = true", before)
        self.assertIn(
            "DELETE FROM public.kb_claims WHERE missed; GET DIAGNOSTICS removed = ROW_COUNT; "
            "UPDATE public.kb_claims AS c SET missed = true WHERE NOT EXISTS ( "
            "SELECT 1 FROM unnest(p_kb_ids, p_file_ids) AS input(kb_id, file_id) "
            "WHERE input.kb_id = c.kb_id AND input.file_id = c.file_id ); END IF; RETURN NEXT;", complete,
        )


class Migration0107(unittest.TestCase):
    """The worker sees owed hashes only through the functions guarded by the drop id."""

    def test_definers_have_fixed_paths_and_exact_execute_grants(self) -> None:
        sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0107_document_removal.sql"])
        retention = (
            "public.document_candidates()",
            "public.document_remove(text, text[], uuid, text)",
            "public.document_drops_ask()",
        )
        drops = (
            "public.document_drop_read(text, uuid)",
            "public.document_drop_settle(text, uuid)",
        )
        bind = "public.session_bind(text, text, text)"
        for signature in (*retention, *drops, bind):
            with self.subTest(signature=signature):
                name = signature.partition("(")[0]
                self.assertRegex(
                    sql, rf"CREATE OR REPLACE FUNCTION {re.escape(name)}\([^$]+? "
                    r"SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS \$function\$",
                )
                self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", sql)
                self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", sql)
        self.assertCountEqual(re.findall(r"GRANT [^;]+;", sql), [
            f"GRANT EXECUTE ON FUNCTION {bind} TO {api.UPLOAD_ROLE};",
            *(f"GRANT EXECUTE ON FUNCTION {signature} TO {worker.WORKER_ROLE};" for signature in drops),
            *(f"GRANT EXECUTE ON FUNCTION {signature} TO gideon_retention;" for signature in retention),
        ])

    def test_removal_and_reask_defer_the_same_worker_job_and_refuse_a_missing_id(self) -> None:
        sql = Migration0064._sql(MIGRATIONS[f"{ROOT}/migrations/0107_document_removal.sql"])
        self.assertIn("CREATE TABLE IF NOT EXISTS document_home_drops (", sql)
        self.assertIn("ALTER TABLE document_home_drops OWNER TO gideon;", sql)
        self.assertNotRegex(sql, r"GRANT [^;]*document_home_drops")
        for function, doc, drop in (
            ("document_remove", "p_doc_id", "v_drop_id"),
            ("document_drops_ask", "v_drop.doc_id", "v_drop.drop_id"),
        ):
            with self.subTest(function=function):
                body = sql.split(f"FUNCTION public.{function}(")[1].split("$function$;")[0]
                args = f"jsonb_build_object('doc_id', {doc}, 'drop_id', {drop}::text)"
                self.assertIn(
                    f"ROW('{worker.BINDING_QUEUE}', '{worker.DROP_HOMES_TASK}', {worker.BINDING_PRIORITY}, "
                    f"{doc}, NULL, {args}, NULL", body,
                )
                self.assertIn("public.procrastinate_defer_jobs_v1(", body)
                self.assertIn("RAISE EXCEPTION 'home drop defer refused'", body)
        self.assertIn("IF v_job_id IS NULL THEN", sql)
        self.assertIn(
            "IF coalesce(cardinality(v_jobs), 0) <> cardinality(v_retry) OR array_position(v_jobs, NULL) IS NOT NULL",
            sql,
        )


class Migration0109(unittest.TestCase):
    def setUp(self) -> None:
        text = MIGRATIONS[f"{ROOT}/migrations/0109_matter_asserted_citations.sql"]
        self.sql = Migration0064._sql(text)

    def test_reporter_overlap_has_a_replayable_index(self) -> None:
        self.assertIn(
            "CREATE INDEX IF NOT EXISTS opinions_reporter_cites_idx ON public.opinions USING gin (reporter_cites);",
            self.sql,
        )

    def test_only_the_turn_reader_can_execute_the_definer(self) -> None:
        self.assertIn(
            "CREATE OR REPLACE FUNCTION public.matter_asserted_citations(p_kb_ids text[], p_chunk_ids text[]) "
            "RETURNS TABLE ( chunk_id text, state text, ordinal integer, char_start integer, char_end integer, "
            "cite_form text, reporter_cite text ) LANGUAGE sql STABLE SECURITY DEFINER "
            "SET search_path = pg_catalog, public, pg_temp AS $function$",
            self.sql,
        )
        signature = "public.matter_asserted_citations(text[], text[])"
        self.assertIn(f"ALTER FUNCTION {signature} OWNER TO gideon;", self.sql)
        self.assertIn(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC;", self.sql)
        self.assertEqual(re.findall(r"GRANT [^;]+;", self.sql), [
            f"GRANT EXECUTE ON FUNCTION {signature} TO gideon_ro_turn;",
        ])

    def test_only_granted_matter_chunks_return_a_state(self) -> None:
        self.assertIn("WHERE d.profile = 'matter' AND c.chunk_id = ANY(p_chunk_ids) AND EXISTS ( "
                      "SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id "
                      "AND b.kb_id = ANY(p_kb_ids) AND b.state <> 'removing' )", self.sql)
        self.assertIn("CASE WHEN d.citations_parsed_at IS NOT NULL THEN 'read' "
                      "WHEN d.manifest_sha256 IS NOT NULL THEN 'listing' ELSE 'unread' END", self.sql)

    def test_case_and_orphan_id_overlap_is_bounded_on_both_sides(self) -> None:
        self.assertIn(
            "LEFT JOIN public.document_citations AS a ON a.doc_id = c.doc_id AND a.pipeline = c.pipeline "
            "AND a.char_start >= COALESCE(( SELECT prior.char_start FROM public.document_citations AS prior "
            "WHERE prior.doc_id = c.doc_id AND prior.pipeline = c.pipeline AND prior.char_start <= c.char_start "
            "ORDER BY prior.char_start DESC LIMIT 1 ), c.char_start) "
            "AND a.char_start < c.char_end AND a.char_end > c.char_start "
            "AND (a.cite_type = 'case_cite' OR (a.cite_type = 'unknown' AND a.cite_form = 'id'))",
            self.sql,
        )
