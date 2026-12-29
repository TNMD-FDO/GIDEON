"""Read generation records, manifests, cited opinions, and document scopes.

Write generation identities, footprints, state, and given gold.
"""

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Literal

from gideon.host import report, staging, worker
from gideon.host.corpus.record import database_fix
from gideon.host.index.generations import GenerationInputs, valid_generation_name
from gideon.host.index.sample import SOURCE_ID_MAX_LENGTH, SOURCE_ID_PATTERN, source_id
from gideon.host.render.worker import (
    GENERATION_FAILURE_REASONS,
    GENERATION_STATES,
    MATTERS_GENERATION_PATTERN,
    UPLOAD_COLLECTION_NAMES,
)
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike


@dataclass(frozen=True, slots=True)
class GenerationRow:
    """Every column of one generation's identity and lifecycle record."""

    gen_id: str
    collection: str
    corpus_lockfile: str | None
    lockfiles: tuple[str, ...]
    pipeline: str | None
    embedding_space: str
    inputs_hash: str
    state: str
    failure_reason: str | None
    counts: Mapping[str, int]
    bytes: int
    lexical_built_at: str | None
    dense_built_at: str | None
    built_at: str | None
    promoted_at: str | None
    retired_at: str | None
    created_at: str
    clustered_at: str | None = None


@dataclass(frozen=True, slots=True)
class PromotedRow:
    """One live generation's identity, collection, and measured bytes."""

    gen_id: str
    collection: str
    bytes: int


@dataclass(frozen=True, slots=True)
class BuildingOutcome:
    """Whether an identity was created or found, with its name and state."""

    outcome: Literal["created", "found"]
    name: str
    state: str


@dataclass(frozen=True, slots=True)
class PromotionOutcome:
    """The generations retired by a promotion and its recorded time."""

    retired: tuple[str, ...]
    promoted_at: str


@dataclass(frozen=True, slots=True)
class DemotionOutcome:
    """A demoted generation's prior state and the build halves cleared."""

    name: str
    previous_state: str
    lexical_cleared: bool
    dense_cleared: bool


@dataclass(frozen=True, slots=True)
class RetirementOutcome:
    """A retired generation's prior state and reason, and its recorded time."""

    name: str
    previous_state: str
    failure_reason: str | None
    retired_at: str


_WRITE_SQL = """BEGIN;
SELECT set_config('gideon.generation_payload', :'v_payload', true) AS stored \\gset
DO $generation$
DECLARE
    payload jsonb := current_setting('gideon.generation_payload')::jsonb;
    generation public.index_generations%ROWTYPE;
    created boolean;
    label text := payload->>'label';
BEGIN
    INSERT INTO public.index_generations (
        gen_id, collection, corpus_lockfile, lockfiles, pipeline,
        embedding_space, inputs_hash, state
    ) VALUES (
        payload->>'name', payload->>'collection', label, ARRAY[label],
        payload->>'pipeline', payload->>'embedding_space',
        payload->>'inputs_hash', 'building'
    ) ON CONFLICT (collection, inputs_hash) DO NOTHING
    RETURNING * INTO generation;
    created := FOUND;
    IF NOT created THEN
        SELECT * INTO STRICT generation FROM public.index_generations
        WHERE collection = payload->>'collection'
          AND inputs_hash = payload->>'inputs_hash'
        FOR UPDATE;
        IF NOT label = ANY(generation.lockfiles) THEN
            UPDATE public.index_generations
            SET lockfiles = array_append(lockfiles, label)
            WHERE gen_id = generation.gen_id
            RETURNING * INTO generation;
        END IF;
    END IF;
    RAISE NOTICE 'INDEX_GENERATION:%', jsonb_build_object(
        'outcome', CASE WHEN created THEN 'created' ELSE 'found' END,
        'name', generation.gen_id, 'state', generation.state
    );
END
$generation$;
COMMIT;
"""

_MATTERS_WRITE_SQL = """BEGIN;
SELECT set_config('gideon.generation_payload', :'v_payload', true) AS stored \\gset
DO $generation$
DECLARE
    payload jsonb := current_setting('gideon.generation_payload')::jsonb;
    generation public.index_generations%ROWTYPE;
    created boolean;
BEGIN
    INSERT INTO public.index_generations (
        gen_id, collection, corpus_lockfile, lockfiles, pipeline,
        embedding_space, inputs_hash, state
    ) VALUES (
        payload->>'name', payload->>'collection', NULL, ARRAY[]::text[], NULL,
        payload->>'embedding_space', payload->>'inputs_hash', 'building'
    ) ON CONFLICT (collection, inputs_hash) DO NOTHING
    RETURNING * INTO generation;
    created := FOUND;
    IF NOT created THEN
        SELECT * INTO STRICT generation FROM public.index_generations
        WHERE collection = payload->>'collection' AND inputs_hash = payload->>'inputs_hash';
    END IF;
    RAISE NOTICE 'INDEX_GENERATION:%', jsonb_build_object(
        'outcome', CASE WHEN created THEN 'created' ELSE 'found' END,
        'name', generation.gen_id, 'state', generation.state
    );
END
$generation$;
COMMIT;
"""

# The table lock serializes the absence check across different candidate names,
# including the case where there is no live row available to lock.
_MATTERS_LIVE_SQL = """\\set QUIET on
BEGIN ISOLATION LEVEL READ COMMITTED;
LOCK TABLE public.index_generations IN SHARE ROW EXCLUSIVE MODE;
UPDATE public.index_generations
SET state = 'live', lexical_built_at = COALESCE(lexical_built_at, now()),
    dense_built_at = COALESCE(dense_built_at, now()), built_at = now(), promoted_at = now()
WHERE gen_id = :'v_name' AND collection = 'matters' AND state = 'building'
  AND NOT EXISTS (
      SELECT 1 FROM public.index_generations WHERE collection = 'matters' AND state = 'live'
  );
SELECT row_to_json(generation) FROM public.index_generations AS generation
WHERE gen_id = :'v_name' AND collection = 'matters';
COMMIT;
"""

_MATTERS_BUILT_SQL = """\\set QUIET on
UPDATE public.index_generations AS generation
SET state = 'built', lexical_built_at = now(), dense_built_at = now(), built_at = now()
WHERE gen_id = :'v_name' AND collection = 'matters' AND state = 'building'
RETURNING row_to_json(generation);
"""

_FILL_SQL = """\\set QUIET on
UPDATE public.index_generations AS generation
SET counts = counts || :'v_figures'::jsonb || jsonb_build_object(
    'fill_checked_at', floor(extract(epoch FROM clock_timestamp()))::bigint
)
WHERE gen_id = :'v_name' AND collection = 'matters' AND state IN ('building', 'built')
RETURNING row_to_json(generation);
"""

_FILL_BEGUN_SQL = """\\set QUIET on
UPDATE public.index_generations AS generation
SET counts = counts || jsonb_build_object('fill_begun',
    CASE WHEN :'v_clear'::boolean THEN 0 ELSE coalesce((counts->>'fill_begun')::bigint, 0) + 1 END)
WHERE gen_id = :'v_name' AND collection = 'matters'
  AND (state IN ('building', 'built') OR (:'v_clear'::boolean AND state = 'live'))
RETURNING row_to_json(generation);
"""

_HOLD_MATTERS_SQL = """WITH target AS (
    SELECT * FROM public.index_generations
    WHERE gen_id = :'v_name' AND collection = 'matters'
    FOR UPDATE
), held AS (
    UPDATE public.index_generations AS g
    SET state = 'building', lexical_built_at = NULL, dense_built_at = NULL,
        built_at = NULL, promoted_at = NULL, clustered_at = NULL
    FROM target WHERE g.gen_id = target.gen_id AND target.state = 'live'
    RETURNING g.*
)
SELECT row_to_json(held) FROM held
UNION ALL
SELECT row_to_json(target) FROM target WHERE target.state = 'building';
"""

_FOOTPRINT_SQL = """WITH written AS (
    UPDATE public.index_generations
    SET counts = counts || jsonb_build_object(
            'lexical_bytes', CASE WHEN counts ? 'lexical_bytes'
                THEN (counts->>'lexical_bytes')::bigint ELSE bytes END,
            'dense_bytes', :'v_dense_bytes'::bigint
        ),
        bytes = CASE WHEN counts ? 'lexical_bytes'
            THEN (counts->>'lexical_bytes')::bigint ELSE bytes END
            + :'v_dense_bytes'::bigint
    WHERE gen_id = :'v_name'
    RETURNING counts, bytes
)
SELECT jsonb_build_object(
    'lexical_bytes', (counts->>'lexical_bytes')::bigint,
    'dense_bytes', (counts->>'dense_bytes')::bigint,
    'bytes', bytes
) FROM written;
"""


_NOT_BUILT = "generation is no longer built"
_PROMOTE_SQL = f"""\\set QUIET on
BEGIN;
SELECT set_config('gideon.promotion_payload', :'v_payload', true) AS stored \\gset
DO $promotion$
DECLARE
    payload jsonb := current_setting('gideon.promotion_payload')::jsonb;
    retired jsonb;
    promoted timestamptz;
BEGIN
    WITH retired_generations AS (
        UPDATE public.index_generations
        SET state = 'retired', retired_at = now()
        WHERE collection = payload->>'collection' AND state = 'live'
          AND gen_id <> payload->>'name'
        RETURNING gen_id
    )
    SELECT COALESCE(jsonb_agg(gen_id ORDER BY gen_id), '[]'::jsonb)
    INTO retired FROM retired_generations;

    UPDATE public.index_generations
    SET state = 'live', promoted_at = now()
    WHERE gen_id = payload->>'name' AND state = 'built'
    RETURNING promoted_at INTO promoted;
    IF NOT FOUND THEN
        RAISE EXCEPTION '{_NOT_BUILT}';
    END IF;
    PERFORM set_config('gideon.promotion_outcome', jsonb_build_object(
        'retired', retired, 'promoted_at', promoted
    )::text, true);
END
$promotion$;
SELECT current_setting('gideon.promotion_outcome')::jsonb;
COMMIT;
"""


_NOT_DEMOTABLE = "generation is no longer built or live"
_DEMOTE_SQL = f"""\\set QUIET on
BEGIN;
SELECT set_config('gideon.demotion_payload', :'v_payload', true) AS stored \\gset
DO $demotion$
DECLARE
    payload jsonb := current_setting('gideon.demotion_payload')::jsonb;
    demoted text;
    previous_state text;
BEGIN
    WITH previous AS (
        SELECT gen_id, state FROM public.index_generations
        WHERE gen_id = payload->>'name' AND state IN ('built', 'live')
        FOR UPDATE
    )
    UPDATE public.index_generations AS generation
    SET state = 'building', built_at = NULL, promoted_at = NULL,
        lexical_built_at = CASE WHEN (payload->>'lexical_short')::boolean
            THEN NULL ELSE generation.lexical_built_at END,
        dense_built_at = CASE WHEN (payload->>'dense_short')::boolean
            THEN NULL ELSE generation.dense_built_at END
    FROM previous
    WHERE generation.gen_id = previous.gen_id AND generation.state IN ('built', 'live')
    RETURNING generation.gen_id, previous.state INTO demoted, previous_state;
    IF NOT FOUND THEN
        RAISE EXCEPTION '{_NOT_DEMOTABLE}';
    END IF;
    PERFORM set_config('gideon.demotion_outcome', jsonb_build_object(
        'name', demoted, 'previous_state', previous_state,
        'lexical_cleared', (payload->>'lexical_short')::boolean,
        'dense_cleared', (payload->>'dense_short')::boolean
    )::text, true);
END
$demotion$;
SELECT current_setting('gideon.demotion_outcome')::jsonb;
COMMIT;
"""


_NOT_RETIRABLE = "generation is no longer building, built, or failed"
_RETIRE_SQL = f"""\\set QUIET on
BEGIN;
SELECT set_config('gideon.retirement_payload', :'v_payload', true) AS stored \\gset
DO $retirement$
DECLARE
    payload jsonb := current_setting('gideon.retirement_payload')::jsonb;
    retired text;
    previous_state text;
    previous_reason text;
    retired_time timestamptz;
BEGIN
    WITH previous AS (
        SELECT gen_id, state, failure_reason FROM public.index_generations
        WHERE gen_id = payload->>'name' AND state IN ('building', 'built', 'failed')
        FOR UPDATE
    )
    UPDATE public.index_generations AS generation
    SET state = 'retired', retired_at = now(), failure_reason = NULL
    FROM previous
    WHERE generation.gen_id = previous.gen_id
      AND generation.state IN ('building', 'built', 'failed')
    RETURNING generation.gen_id, previous.state, previous.failure_reason, generation.retired_at
    INTO retired, previous_state, previous_reason, retired_time;
    IF NOT FOUND THEN
        RAISE EXCEPTION '{_NOT_RETIRABLE}';
    END IF;
    PERFORM set_config('gideon.retirement_outcome', jsonb_build_object(
        'name', retired, 'previous_state', previous_state,
        'failure_reason', previous_reason, 'retired_at', retired_time
    )::text, true);
END
$retirement$;
SELECT current_setting('gideon.retirement_outcome')::jsonb;
COMMIT;
"""


def run_sql(
    host: Host, rendered_dir: PathLike, sql: str, command_path: str,
) -> subprocess.CompletedProcess[str] | Problem:
    """Run one stdin-fed statement as the worker role, refusing an unrunnable psql."""

    fix = f"Restore Docker Compose and psql, then run {report.command(command_path)} again."
    try:
        result = host.run(worker.psql_argv(rendered_dir), input=sql)
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(f"generation record command could not run ({type(exc).__name__})", fix)
    if result.returncode == 127:
        return Problem("generation record command is unavailable (exit 127)", fix)
    return result


def write_building(
    host: Host, rendered_dir: PathLike, inputs: GenerationInputs,
    *, command_path: str = "index build",
) -> BuildingOutcome | Problem:
    """Create an identity or append a label to its existing row atomically."""

    payload = {
        "name": inputs.name, "collection": inputs.collection, "label": inputs.label,
        "pipeline": inputs.pipeline, "embedding_space": inputs.embedding_space,
        "inputs_hash": inputs.inputs_hash,
    }
    return _building_write(host, rendered_dir, payload, _WRITE_SQL, command_path)


def write_matters_building(
    host: Host, rendered_dir: PathLike, name: str, inputs_hash: str, space_id: str,
    *, command_path: str = "apply",
) -> BuildingOutcome | Problem:
    """Create the release's upload-fed identity or find its existing row."""

    if not valid_generation_name(name) or re.fullmatch(MATTERS_GENERATION_PATTERN, name) is None:
        return Problem(
            "invalid matters generation name",
            f"Check the embedding space, then run {report.command(command_path)} again.",
        )
    payload = {
        "name": name, "collection": UPLOAD_COLLECTION_NAMES[0],
        "embedding_space": space_id, "inputs_hash": inputs_hash,
    }
    return _building_write(host, rendered_dir, payload, _MATTERS_WRITE_SQL, command_path)


def _building_write(
    host: Host, rendered_dir: PathLike, payload: dict[str, str], statement: str, command_path: str,
) -> BuildingOutcome | Problem:
    sql = worker.bind("v_payload", json.dumps(payload, separators=(",", ":"))) + "\n" + statement
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"generation record write failed (exit {result.returncode})", fix)
    notices = re.findall(r"INDEX_GENERATION:(\{[^\n]*\})", result.stderr)
    try:
        value = json.loads(notices[0]) if len(notices) == 1 else None
    except ValueError:
        value = None
    if (
        not isinstance(value, dict) or set(value) != {"outcome", "name", "state"}
        or value["outcome"] not in ("created", "found")
        or not isinstance(value["name"], str)
        or not valid_generation_name(value["name"])
        or not value["name"].startswith(payload["collection"] + "__")
        or value["state"] not in GENERATION_STATES
        or (value["outcome"] == "created" or payload["collection"] in UPLOAD_COLLECTION_NAMES)
        and value["name"] != payload["name"]
    ):
        return Problem("generation record write returned an invalid outcome", fix)
    return BuildingOutcome(value["outcome"], value["name"], value["state"])


def _parse_row(value: object) -> GenerationRow | None:
    if not isinstance(value, dict) or set(value) != {field.name for field in fields(GenerationRow)}:
        return None
    if (
        not all(isinstance(value[key], str) for key in (
            "gen_id", "collection", "embedding_space",
            "inputs_hash", "state", "created_at",
        ))
        or value["state"] not in GENERATION_STATES
        or not valid_generation_name(value["gen_id"])
        or not value["gen_id"].startswith(value["collection"] + "__")
        or not isinstance(value["lockfiles"], list)
        or not all(isinstance(label, str) for label in value["lockfiles"])
        or type(value["bytes"]) is not int or value["bytes"] < 0
        or not isinstance(value["counts"], dict)
        or any(not isinstance(key, str) or type(count) is not int or count < 0
               for key, count in value["counts"].items())
        or any(value[key] is not None and not isinstance(value[key], str) for key in (
            "failure_reason", "lexical_built_at", "dense_built_at", "built_at",
            "promoted_at", "retired_at", "clustered_at",
        ))
    ):
        return None
    if value["collection"] in UPLOAD_COLLECTION_NAMES:
        if value["corpus_lockfile"] is not None or value["pipeline"] is not None or value["lockfiles"]:
            return None
    elif (
        not isinstance(value["corpus_lockfile"], str)
        or not isinstance(value["pipeline"], str)
        or value["corpus_lockfile"] not in value["lockfiles"]
    ):
        return None
    if (
        (value["state"] == "failed") != (value["failure_reason"] is not None)
        or value["failure_reason"] is not None
        and value["failure_reason"] not in GENERATION_FAILURE_REASONS
        or (value["built_at"] is not None) != (
            value["lexical_built_at"] is not None and value["dense_built_at"] is not None
        )
        or value["promoted_at"] is not None and value["state"] not in {"live", "retired"}
        or (value["state"] == "retired") != (value["retired_at"] is not None)
    ):
        return None
    return GenerationRow(
        value["gen_id"], value["collection"], value["corpus_lockfile"],
        tuple(value["lockfiles"]), value["pipeline"], value["embedding_space"],
        value["inputs_hash"], value["state"], value["failure_reason"], value["counts"],
        value["bytes"], value["lexical_built_at"], value["dense_built_at"],
        value["built_at"], value["promoted_at"], value["retired_at"], value["created_at"],
        value["clustered_at"],
    )


def _read_row(
    host: Host, rendered_dir: PathLike, sql: str, command_path: str,
    matches: Callable[[GenerationRow], bool],
) -> GenerationRow | None | Problem:
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"generation record read failed (exit {result.returncode})", fix)
    if not result.stdout.strip():
        return None
    try:
        row = _parse_row(json.loads(result.stdout))
    except ValueError:
        row = None
    if row is None or not matches(row):
        return Problem("generation record row is invalid", fix)
    return row


def make_matters_live(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str = "apply",
) -> GenerationRow | Problem:
    """Make a building matters row live if none is live, returning its recorded state."""

    fix = database_fix(rendered_dir, command_path)
    if not valid_generation_name(name) or re.fullmatch(MATTERS_GENERATION_PATTERN, name) is None:
        return Problem("invalid matters generation name", fix)
    sql = worker.bind("v_name", name) + "\n" + _MATTERS_LIVE_SQL
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    if result.returncode != 0:
        return Problem(f"matters make-live write failed (exit {result.returncode})", fix)
    try:
        row = _parse_row(json.loads(result.stdout))
    except ValueError:
        row = None
    if row is None or row.gen_id != name:
        return Problem("matters make-live write returned an invalid row", fix)
    return row


def _write_candidate(
    host: Host, rendered_dir: PathLike, name: str, sql: str, command_path: str,
    matches: Callable[[GenerationRow], bool],
) -> GenerationRow | Problem:
    fix = database_fix(rendered_dir, command_path)
    if not valid_generation_name(name) or re.fullmatch(MATTERS_GENERATION_PATTERN, name) is None:
        return Problem("invalid matters generation name", fix)
    statement = worker.bind("v_name", name) + "\n" + sql
    row = _read_row(host, rendered_dir, statement, command_path, lambda row: row.gen_id == name and matches(row))
    if row is None:
        return Problem(f"{name} is absent or no longer a candidate", f"Run {report.command(f'index report {name}')} to read its state.")
    return row


def make_matters_built(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str = "apply",
) -> GenerationRow | Problem:
    """Finish both halves and release the build hold in the same update."""

    return _write_candidate(
        host, rendered_dir, name, _MATTERS_BUILT_SQL, command_path,
        lambda row: row.state == "built" and row.built_at is not None,
    )


def write_fill(
    host: Host, rendered_dir: PathLike, name: str, figures: Mapping[str, int], *, command_path: str = "apply",
) -> GenerationRow | Problem:
    """Merge a candidate pass's figures into its row's counts with the database's clock."""

    if (not figures or any(not key.startswith("fill_") for key in figures)
            or any(type(value) is not int or value < 0 for value in figures.values())):
        return Problem("invalid fill counts", database_fix(rendered_dir, command_path))
    sql = worker.bind("v_figures", json.dumps(dict(figures), separators=(",", ":"))) + "\n" + _FILL_SQL
    return _write_candidate(
        host, rendered_dir, name, sql, command_path,
        lambda row: row.state in ("building", "built") and "fill_checked_at" in row.counts
        and figures.items() <= row.counts.items(),
    )


def write_fill_begun(
    host: Host, rendered_dir: PathLike, name: str, *, clear: bool, command_path: str = "apply",
) -> GenerationRow | Problem:
    """Count a pass begun on a candidate or clear the count after a finished pass."""

    sql = worker.bind("v_clear", "true" if clear else "false") + "\n" + _FILL_BEGUN_SQL
    states = ("building", "built", "live") if clear else ("building", "built")
    return _write_candidate(
        host, rendered_dir, name, sql, command_path,
        lambda row: row.state in states and "fill_begun" in row.counts
        and (row.counts["fill_begun"] == 0) == clear,
    )


def hold_matters(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str = "index level --repair",
) -> GenerationRow | Problem:
    """Hold a live matters generation for checking, accepting an existing hold unchanged."""

    if not valid_generation_name(name) or re.fullmatch(MATTERS_GENERATION_PATTERN, name) is None:
        return Problem("invalid matters generation name", f"Run {report.command('index report')} to list the generations.")
    sql = worker.bind("v_name", name) + "\n" + _HOLD_MATTERS_SQL
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    if result.returncode != 0:
        return Problem(f"matters hold failed (exit {result.returncode})", database_fix(rendered_dir, command_path))
    state_fix = f"Run {report.command(f'index report {name}')} to read its state."
    if not result.stdout.strip():
        return Problem(f"{name} is absent or neither live nor building", state_fix)
    try:
        row = _parse_row(json.loads(result.stdout))
    except ValueError:
        row = None
    if row is None or row.gen_id != name:
        return Problem("matters hold returned an invalid row", database_fix(rendered_dir, command_path))
    if row.state != "building":
        return Problem(f"{name} is {row.state} after the hold", state_fix)
    return row


def read_generation(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str = "index build",
) -> GenerationRow | None | Problem:
    """Read one generation, including its half-build timestamps and counts."""

    sql = (
        worker.bind("v_name", name)
        + "\nSELECT row_to_json(generation) FROM public.index_generations AS generation "
        "WHERE gen_id = :'v_name';\n"
    )
    return _read_row(host, rendered_dir, sql, command_path, lambda row: row.gen_id == name)


def read_generation_by_inputs(
    host: Host, rendered_dir: PathLike, collection: str, inputs_hash: str,
    *, command_path: str = "index build",
) -> GenerationRow | None | Problem:
    """Read the generation whose collection and inputs match the requested build."""

    sql = (
        worker.bind("v_collection", collection) + "\n"
        + worker.bind("v_inputs_hash", inputs_hash)
        + "\nSELECT row_to_json(generation) FROM public.index_generations AS generation "
        "WHERE collection = :'v_collection' AND inputs_hash = :'v_inputs_hash';\n"
    )
    return _read_row(
        host, rendered_dir, sql, command_path,
        lambda row: row.collection == collection and row.inputs_hash == inputs_hash,
    )


def read_generations(
    host: Host, rendered_dir: PathLike, *, command_path: str,
) -> tuple[GenerationRow, ...] | Problem:
    """Read every generation in collection, creation time, and id order."""

    sql = (
        "SELECT row_to_json(generation) FROM public.index_generations AS generation "
        "ORDER BY collection, created_at, gen_id;\n"
    )
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"generation record read failed (exit {result.returncode})", fix)
    rows: list[GenerationRow] = []
    for line in result.stdout.splitlines():
        try:
            row = _parse_row(json.loads(line))
        except ValueError:
            row = None
        if row is None:
            return Problem("generation record row is invalid", fix)
        rows.append(row)
    return tuple(rows)


def read_promoted(
    host: Host, rendered_dir: PathLike, *, command_path: str,
) -> tuple[PromotedRow, ...] | Problem:
    """Read the live generations as one array in generation-name order."""

    sql = (
        "SELECT COALESCE(json_agg(promoted ORDER BY gen_id), '[]'::json) FROM (\n"
        "    SELECT gen_id, collection, bytes FROM public.index_generations\n"
        "    WHERE state = 'live'\n"
        ") AS promoted;\n"
    )
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"promoted generation read failed (exit {result.returncode})", fix)
    try:
        value = json.loads(result.stdout)
    except ValueError:
        value = None
    if not isinstance(value, list):
        return Problem("promoted generation rows are invalid", fix)
    rows: list[PromotedRow] = []
    for row in value:
        if (
            not isinstance(row, dict) or set(row) != {"gen_id", "collection", "bytes"}
            or not isinstance(row["gen_id"], str) or not row["gen_id"]
            or not isinstance(row["collection"], str) or not row["collection"]
            or type(row["bytes"]) is not int or row["bytes"] < 0
        ):
            return Problem("promoted generation rows are invalid", fix)
        rows.append(PromotedRow(row["gen_id"], row["collection"], row["bytes"]))
    return tuple(rows)


def write_footprint(
    host: Host, rendered_dir: PathLike, name: str, dense_bytes: int, *, command_path: str,
) -> dict[str, int] | Problem:
    """Record the dense footprint and recompute the whole from both halves."""

    sql = "\n".join((
        worker.bind("v_name", name),
        worker.bind("v_dense_bytes", str(dense_bytes)),
        _FOOTPRINT_SQL,
    ))
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"generation footprint write failed (exit {result.returncode})", fix)
    try:
        value = json.loads(result.stdout)
    except ValueError:
        value = None
    if (
        not isinstance(value, dict) or set(value) != {"lexical_bytes", "dense_bytes", "bytes"}
        or any(type(count) is not int or count < 0 for count in value.values())
        or value["dense_bytes"] != dense_bytes
        or value["bytes"] != value["lexical_bytes"] + value["dense_bytes"]
    ):
        return Problem("generation footprint write returned invalid byte counts", fix)
    return value


def promote_generation(
    host: Host, rendered_dir: PathLike, name: str, collection: str, *, command_path: str,
) -> PromotionOutcome | Problem:
    """Retire the collection's live rows and promote a built candidate atomically."""

    payload = {"name": name, "collection": collection}
    sql = worker.bind("v_payload", json.dumps(payload, separators=(",", ":"))) + "\n" + _PROMOTE_SQL
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        if _NOT_BUILT in result.stderr:
            return Problem(
                f"{name}: {_NOT_BUILT}; nothing was promoted or retired",
                f"Run {report.command(f'index report {name}')} to read its state, "
                f"then run {report.command(command_path)} again.",
            )
        return Problem(f"generation promotion failed (exit {result.returncode})", fix)
    try:
        value = json.loads(result.stdout)
    except ValueError:
        value = None
    if (
        not isinstance(value, dict) or set(value) != {"retired", "promoted_at"}
        or not isinstance(value["retired"], list)
        or any(
            not isinstance(retired, str)
            or not valid_generation_name(retired) or retired == name
            for retired in value["retired"]
        )
        or len(set(value["retired"])) != len(value["retired"])
        or not isinstance(value["promoted_at"], str) or not value["promoted_at"]
    ):
        return Problem("generation promotion returned an invalid outcome", fix)
    return PromotionOutcome(tuple(value["retired"]), value["promoted_at"])


def demote_generation(
    host: Host, rendered_dir: PathLike, name: str, *,
    lexical_short: bool, dense_short: bool, command_path: str,
) -> DemotionOutcome | Problem:
    """Demote a built or live row and clear only its short build halves atomically."""

    state_fix = (
        f"Run {report.command(f'index report {name}')} to read its state, "
        f"then run {report.command(command_path)} again."
    )
    if not valid_generation_name(name):
        return Problem("invalid generation name", state_fix)
    if not lexical_short and not dense_short:
        return Problem(f"{name}: demotion requires at least one short build half", state_fix)
    payload = {"name": name, "lexical_short": lexical_short, "dense_short": dense_short}
    sql = worker.bind("v_payload", json.dumps(payload, separators=(",", ":"))) + "\n" + _DEMOTE_SQL
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        if _NOT_DEMOTABLE in result.stderr:
            return Problem(f"{name}: {_NOT_DEMOTABLE}; nothing was demoted", state_fix)
        return Problem(f"generation demotion failed (exit {result.returncode})", fix)
    try:
        value = json.loads(result.stdout)
    except ValueError:
        value = None
    if (
        not isinstance(value, dict)
        or set(value) != {"name", "previous_state", "lexical_cleared", "dense_cleared"}
        or value["name"] != name
        or value["previous_state"] not in ("built", "live")
        or type(value["lexical_cleared"]) is not bool
        or type(value["dense_cleared"]) is not bool
        or value["lexical_cleared"] != lexical_short
        or value["dense_cleared"] != dense_short
    ):
        return Problem("generation demotion returned an invalid outcome", fix)
    return DemotionOutcome(
        value["name"], value["previous_state"], value["lexical_cleared"], value["dense_cleared"],
    )


def retire_generation(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str,
) -> RetirementOutcome | Problem:
    """Retire a building, built, or failed row and return its prior reason atomically."""

    if not valid_generation_name(name):
        return Problem("invalid generation name", database_fix(rendered_dir, command_path))
    payload = {"name": name}
    sql = worker.bind("v_payload", json.dumps(payload, separators=(",", ":"))) + "\n" + _RETIRE_SQL
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        if _NOT_RETIRABLE in result.stderr:
            return Problem(
                f"{name}: {_NOT_RETIRABLE}; nothing was retired",
                f"Run {report.command(f'index report {name}')} to read its state, "
                f"then run {report.command(command_path)} again.",
            )
        return Problem(f"generation retirement failed (exit {result.returncode})", fix)
    try:
        value = json.loads(result.stdout)
    except ValueError:
        value = None
    if (
        not isinstance(value, dict)
        or set(value) != {"name", "previous_state", "failure_reason", "retired_at"}
        or value["name"] != name
        or value["previous_state"] not in ("building", "built", "failed")
        or value["failure_reason"] is not None and (
            not isinstance(value["failure_reason"], str)
            or value["failure_reason"] not in GENERATION_FAILURE_REASONS
        )
        or (value["previous_state"] == "failed") != (value["failure_reason"] is not None)
        or not isinstance(value["retired_at"], str) or not value["retired_at"]
    ):
        return Problem("generation retirement returned an invalid outcome", fix)
    return RetirementOutcome(
        value["name"], value["previous_state"], value["failure_reason"], value["retired_at"],
    )


def _parse_manifest_row(line: str, *, with_doc_id: bool) -> dict[str, str] | None:
    """Validate a manifest projection's source id and content-addressed hashes."""

    try:
        value = json.loads(line)
    except ValueError:
        return None
    keys = {"source_id", "canonical_text_sha256"}
    if with_doc_id:
        keys.add("doc_id")
    if (
        not isinstance(value, dict) or set(value) != keys
        or not isinstance(value["source_id"], str)
        or not 1 <= len(value["source_id"]) <= SOURCE_ID_MAX_LENGTH
        or re.fullmatch(SOURCE_ID_PATTERN, value["source_id"]) is None
        or any(
            not isinstance(value[key], str)
            or staging.DIGEST_PATTERN.fullmatch(value[key]) is None
            for key in keys - {"source_id"}
        )
    ):
        return None
    return value


def read_manifest(
    host: Host, rendered_dir: PathLike, name: str, source_ids: Sequence[str], command_path: str,
) -> Mapping[str, str] | Problem:
    """Read recorded hashes for a generation's requested source ids."""

    sql = (
        worker.bind("v_name", name) + "\n"
        + worker.bind("v_source_ids", json.dumps(list(source_ids), separators=(",", ":")))
        + "\nSELECT row_to_json(manifest) FROM ("
        "SELECT source_id, canonical_text_sha256 FROM public.generation_documents "
        "WHERE gen_id = :'v_name' AND source_id IN "
        "(SELECT jsonb_array_elements_text(:'v_source_ids'::jsonb)) "
        "ORDER BY source_id) AS manifest;\n"
    )
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"generation manifest read failed (exit {result.returncode})", fix)
    requested = frozenset(source_ids)
    hashes: dict[str, str] = {}
    for line in result.stdout.splitlines():
        value = _parse_manifest_row(line, with_doc_id=False)
        if (
            value is None
            or value["source_id"] not in requested or value["source_id"] in hashes
        ):
            return Problem("generation manifest row is invalid", fix)
        hashes[value["source_id"]] = value["canonical_text_sha256"]
    return hashes


def _parse_cited_opinion(line: str) -> tuple[int, int, str] | None:
    """Validate a cited opinion's projection and derive its source id."""

    try:
        value = json.loads(line)
    except ValueError:
        return None
    if not isinstance(value, dict) or set(value) != {"cluster_id", "opinion_id", "source"}:
        return None
    cluster_id, opinion_id, source = value["cluster_id"], value["opinion_id"], value["source"]
    if type(cluster_id) is not int or type(opinion_id) is not int or not isinstance(source, str) or not source:
        return None
    identifier = source_id(source, opinion_id)
    if len(identifier) > SOURCE_ID_MAX_LENGTH or re.fullmatch(SOURCE_ID_PATTERN, identifier) is None:
        return None
    return cluster_id, opinion_id, identifier


def read_cited_opinions(
    host: Host, rendered_dir: PathLike, cluster_ids: Sequence[int], command_path: str,
) -> Mapping[int, tuple[str, ...]] | Problem:
    """Read every recorded opinion for the requested clusters, omitting missing clusters."""

    if not cluster_ids:
        return {}
    sql = worker.bind("v_cluster_ids", json.dumps(list(cluster_ids), separators=(",", ":"))) + """
SELECT row_to_json(opinion) FROM (
    SELECT o.cluster_id, o.opinion_id, d.source
    FROM public.opinions AS o
    JOIN public.documents AS d ON d.doc_id = o.doc_id
    WHERE o.cluster_id IN (
        SELECT value::bigint FROM jsonb_array_elements_text(:'v_cluster_ids'::jsonb) AS ids(value)
    )
) AS opinion;
"""
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"cited opinions read failed (exit {result.returncode})", fix)
    requested = frozenset(cluster_ids)
    opinions: set[int] = set()
    by_cluster: dict[int, list[str]] = {}
    for line in result.stdout.splitlines():
        row = _parse_cited_opinion(line)
        if row is None:
            return Problem("cited opinion row is invalid", fix)
        cluster_id, opinion_id, identifier = row
        if cluster_id not in requested or opinion_id in opinions:
            return Problem("cited opinion row is invalid", fix)
        opinions.add(opinion_id)
        by_cluster.setdefault(cluster_id, []).append(identifier)
    return {cluster_id: tuple(sorted(by_cluster[cluster_id])) for cluster_id in sorted(by_cluster)}


def read_scope(
    host: Host, rendered_dir: PathLike, collection: str, source: str,
    snapshot_date: str, courts: Sequence[str], command_path: str,
) -> tuple[tuple[str, str, int, str], ...] | Problem:
    """Read the worker's document scope in document id order, with canonical text names."""

    sql = "\n".join((
        worker.bind("v_collection", collection),
        worker.bind("v_source", source),
        worker.bind("v_snapshot_date", snapshot_date),
        worker.bind("v_courts", json.dumps(list(courts), separators=(",", ":"))),
        """SELECT row_to_json(document) FROM (
    SELECT d.doc_id, d.source, o.opinion_id, d.canonical_text_sha256
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.profile = :'v_collection' AND d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = ANY(ARRAY(SELECT jsonb_array_elements_text(:'v_courts'::jsonb)))
      AND d.status = 'ready' AND d.superseded_by IS NULL
    ORDER BY d.doc_id
) AS document;
""",
    ))
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"document scope read failed (exit {result.returncode})", fix)
    rows: list[tuple[str, str, int, str]] = []
    documents: set[str] = set()
    opinions: set[int] = set()
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            value = None
        if (
            not isinstance(value, dict)
            or set(value) != {"doc_id", "source", "opinion_id", "canonical_text_sha256"}
            or not isinstance(value["source"], str) or not value["source"]
            or type(value["opinion_id"]) is not int
            or any(
                not isinstance(value[key], str) or staging.DIGEST_PATTERN.fullmatch(value[key]) is None
                for key in ("doc_id", "canonical_text_sha256")
            )
        ):
            return Problem("document scope row is invalid", fix)
        doc_id, row_source, opinion_id, digest = (
            value["doc_id"], value["source"], value["opinion_id"], value["canonical_text_sha256"],
        )
        identifier = source_id(row_source, opinion_id)
        if (
            row_source != source or len(identifier) > SOURCE_ID_MAX_LENGTH
            or re.fullmatch(SOURCE_ID_PATTERN, identifier) is None
            or doc_id in documents or opinion_id in opinions
        ):
            return Problem("document scope row is invalid", fix)
        documents.add(doc_id)
        opinions.add(opinion_id)
        rows.append((doc_id, row_source, opinion_id, digest))
    return tuple(rows)


def read_manifest_rows(
    host: Host, rendered_dir: PathLike, name: str, command_path: str,
) -> tuple[tuple[str, str, str], ...] | Problem:
    """Read every source id, canonical text hash, and document id in source order."""

    sql = (
        worker.bind("v_name", name)
        + "\nSELECT row_to_json(manifest) FROM ("
        "SELECT source_id, canonical_text_sha256, doc_id FROM public.generation_documents "
        "WHERE gen_id = :'v_name' ORDER BY source_id) AS manifest;\n"
    )
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"generation manifest read failed (exit {result.returncode})", fix)
    rows: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for line in result.stdout.splitlines():
        value = _parse_manifest_row(line, with_doc_id=True)
        if value is None or value["source_id"] in seen:
            return Problem("generation manifest row is invalid", fix)
        seen.add(value["source_id"])
        rows.append((value["source_id"], value["canonical_text_sha256"], value["doc_id"]))
    return tuple(rows)


def write_gold(
    host: Host, rendered_dir: PathLike, name: str, source_ids: Sequence[str], command_path: str,
) -> None | Problem:
    """Record the gold source ids a sample build was given without replacing any."""

    sql = (
        worker.bind("v_name", name) + "\n"
        + worker.bind("v_source_ids", json.dumps(list(source_ids), separators=(",", ":")))
        + "\nINSERT INTO public.generation_gold (gen_id, source_id) "
        "SELECT :'v_name', jsonb_array_elements_text(:'v_source_ids'::jsonb) "
        "ON CONFLICT DO NOTHING;\n"
    )
    result = run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    if result.returncode != 0:
        return Problem(
            f"generation gold write failed (exit {result.returncode})",
            database_fix(rendered_dir, command_path),
        )
    return None
