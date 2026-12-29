"""Defer court opinion ingest and read its queue, failure, and count outcomes."""

import datetime
import json
import math
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from gideon.host import report, stack, staging, worker
from gideon.host.corpus.sources import data_file
from gideon.host.courts import CIRCUITS, LEVELS, STATE_CODES, CourtGeography, CourtMap
from gideon.host.render import worker as worker_identity
from gideon.host.render.worker import (
    AGREEMENT_TABLE,
    CASELAW_FAILURE_NAME,
    CASELAW_FAILURE_REASONS,
    CASELAW_LIMIT_MAX,
    CASELAW_QUEUE,
    CASELAW_TASK,
    CITE_FORMS,
    CITE_TYPES,
    COURT_PATTERN,
    DOCUMENT_FAILURE_REASONS,
    NO_STATE_REASONS,
    PATTERN_SET_ID,
    PIPELINE_CHUNK_SIZES,
    PRECEDENTIAL_VALUES,
    QUALIFIERS,
    RECORD_SUFFIX,
    SECTION_TYPES,
    SEGMENT_PATTERN,
    SNAPSHOTS_ROOT,
    STAGE_TABLES,
    TEXT_SOURCES,
    TREATMENT_SIGNALS,
    TREATMENT_STATES,
    WORK_ROOT,
    WORKER_SERVICE_NAME,
)
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

COMMAND_PATH = "corpus install"

# Null text sources and failure reasons are omitted from their maps.
CASELAW_COUNTS_SQL = """WITH selected AS (
    SELECT d.status, d.text_source, d.failure_reason, o.precedential
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = :'v_court'
)
SELECT jsonb_build_object(
    'opinions', (SELECT count(*) FROM selected),
    'by_status', COALESCE((
        SELECT jsonb_object_agg(status, n) FROM (
            SELECT status, count(*) AS n FROM selected GROUP BY status
        ) AS counts
    ), '{}'::jsonb),
    'by_text_source', COALESCE((
        SELECT jsonb_object_agg(text_source, n) FROM (
            SELECT text_source, count(*) AS n FROM selected
            WHERE text_source IS NOT NULL GROUP BY text_source
        ) AS counts
    ), '{}'::jsonb),
    'by_precedential', COALESCE((
        SELECT jsonb_object_agg(precedential, n) FROM (
            SELECT precedential, count(*) AS n FROM selected GROUP BY precedential
        ) AS counts
    ), '{}'::jsonb),
    'by_failure_reason', COALESCE((
        SELECT jsonb_object_agg(failure_reason, n) FROM (
            SELECT failure_reason, count(*) AS n FROM selected
            WHERE failure_reason IS NOT NULL GROUP BY failure_reason
        ) AS counts
    ), '{}'::jsonb)
);
"""

SECTION_COUNTS_SQL = """WITH ready_documents AS (
    SELECT d.doc_id
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = :'v_court'
      AND d.status = 'ready'
), typed AS (
    SELECT s.section_type, count(*) AS sections, sum(s.char_end - s.char_start) AS chars
    FROM public.sections AS s
    JOIN ready_documents AS d ON d.doc_id = s.doc_id
    WHERE s.pipeline = :'v_pipeline'
    GROUP BY s.section_type
)
SELECT jsonb_build_object(
    'ready', (SELECT count(*) FROM ready_documents),
    'sectioned', (
        SELECT count(DISTINCT s.doc_id)
        FROM public.sections AS s
        JOIN ready_documents AS d ON d.doc_id = s.doc_id
        WHERE s.pipeline = :'v_pipeline'
    ),
    'sections_by_type', COALESCE((
        SELECT jsonb_object_agg(section_type, sections) FROM typed
    ), '{}'::jsonb),
    'chars_by_type', COALESCE((
        SELECT jsonb_object_agg(section_type, chars) FROM typed
    ), '{}'::jsonb)
);
"""

ANCHOR_COUNTS_SQL = """WITH ready_documents AS (
    SELECT d.doc_id, COALESCE(d.text_source, '') AS text_source, d.anchored_at
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = :'v_court'
      AND d.status = 'ready'
), section_chars AS (
    SELECT s.doc_id, sum(s.char_end - s.char_start) AS chars
    FROM public.sections AS s
    JOIN ready_documents AS d ON d.doc_id = s.doc_id
    WHERE s.pipeline = :'v_pipeline'
    GROUP BY s.doc_id
), scheme_chars AS (
    SELECT a.doc_id, a.attrs ->> 'scheme' AS scheme,
           sum(a.char_end - a.char_start) AS chars
    FROM public.anchors AS a
    JOIN ready_documents AS d ON d.doc_id = a.doc_id
    WHERE a.kind = 'reporter_page' AND a.pipeline = :'v_pipeline'
    GROUP BY a.doc_id, a.attrs ->> 'scheme'
), anchor_chars AS (
    SELECT doc_id, max(chars) AS chars
    FROM scheme_chars
    GROUP BY doc_id
), by_source AS (
    SELECT d.text_source, count(*) AS documents, count(a.doc_id) AS with_anchors,
           sum(COALESCE(s.chars, 0)) AS chars,
           sum(COALESCE(a.chars, 0)) AS anchored_chars
    FROM ready_documents AS d
    LEFT JOIN section_chars AS s ON s.doc_id = d.doc_id
    LEFT JOIN anchor_chars AS a ON a.doc_id = d.doc_id
    GROUP BY d.text_source
)
SELECT jsonb_build_object(
    'ready', (SELECT count(*) FROM ready_documents),
    'anchored', (SELECT count(*) FROM ready_documents WHERE anchored_at IS NOT NULL),
    'by_text_source', COALESCE((
        SELECT jsonb_object_agg(text_source, jsonb_build_object(
            'documents', documents, 'with_anchors', with_anchors,
            'chars', chars, 'anchored_chars', anchored_chars
        )) FROM by_source
    ), '{}'::jsonb)
);
"""

CITATION_COUNTS_SQL = """WITH ready_documents AS (
    SELECT d.doc_id, d.citations_parsed_at
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = :'v_court'
      AND d.status = 'ready'
), edges AS (
    SELECT c.cite_type, c.cite_form, c.to_cluster
    FROM public.citations AS c
    JOIN ready_documents AS d ON d.doc_id = c.doc_id
    WHERE c.pipeline = :'v_pipeline'
)
SELECT jsonb_build_object(
    'ready', (SELECT count(*) FROM ready_documents),
    'cited', (SELECT count(*) FROM ready_documents WHERE citations_parsed_at IS NOT NULL),
    'edges', (SELECT count(*) FROM edges),
    'by_type', COALESCE((
        SELECT jsonb_object_agg(cite_type, n) FROM (
            SELECT cite_type, count(*) AS n FROM edges GROUP BY cite_type
        ) AS counts
    ), '{}'::jsonb),
    'by_form', COALESCE((
        SELECT jsonb_object_agg(cite_form, n) FROM (
            SELECT cite_form, count(*) AS n FROM edges
            WHERE cite_type = 'case_cite' GROUP BY cite_form
        ) AS counts
    ), '{}'::jsonb),
    'case_rows', (SELECT count(*) FROM edges WHERE cite_type = 'case_cite'),
    'case_resolved', (SELECT count(*) FROM edges
                     WHERE cite_type = 'case_cite' AND to_cluster IS NOT NULL)
);
"""

TREATMENT_COUNTS_SQL = """WITH ready_documents AS (
    SELECT d.doc_id, d.treatment_pattern_set, d.treated_pipeline
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = :'v_court'
      AND d.status = 'ready'
), signals AS (
    SELECT s.treatment_signal, s.qualifier, s.effective_section,
           COALESCE(s.state, s.no_state_reason) AS outcome
    FROM public.citation_signals AS s
    JOIN ready_documents AS d ON d.doc_id = s.doc_id
    WHERE s.pipeline = :'v_pipeline'
      AND s.pattern_set = :'v_pattern_set'
)
SELECT jsonb_build_object(
    'ready', (SELECT count(*) FROM ready_documents),
    'treated', (SELECT count(*) FROM ready_documents
                WHERE treatment_pattern_set = :'v_pattern_set'
                  AND treated_pipeline = :'v_pipeline'),
    'signalled', (SELECT count(*) FROM signals),
    'by_signal', COALESCE((
        SELECT jsonb_object_agg(treatment_signal, n) FROM (
            SELECT treatment_signal, count(*) AS n FROM signals GROUP BY treatment_signal
        ) AS counts
    ), '{}'::jsonb),
    'by_outcome', COALESCE((
        SELECT jsonb_object_agg(outcome, n) FROM (
            SELECT outcome, count(*) AS n FROM signals GROUP BY outcome
        ) AS counts
    ), '{}'::jsonb),
    'by_qualifier', COALESCE((
        SELECT jsonb_object_agg(qualifier, n) FROM (
            SELECT qualifier, count(*) AS n FROM signals GROUP BY qualifier
        ) AS counts
    ), '{}'::jsonb),
    'by_effective_section', COALESCE((
        SELECT jsonb_object_agg(effective_section, n) FROM (
            SELECT effective_section, count(*) AS n FROM signals GROUP BY effective_section
        ) AS counts
    ), '{}'::jsonb)
);
"""

CHUNK_COUNTS_SQL = """WITH ready_documents AS (
    SELECT d.doc_id
    FROM public.documents AS d
    JOIN public.opinions AS o ON o.doc_id = d.doc_id
    WHERE d.source = :'v_source'
      AND d.source_snapshot = :'v_snapshot_date'::date
      AND o.court = :'v_court'
      AND d.status = 'ready'
), selected_chunks AS (
    SELECT c.doc_id, c.section_type, c.token_count
    FROM public.chunks AS c
    JOIN ready_documents AS d ON d.doc_id = c.doc_id
    WHERE c.pipeline = :'v_pipeline'
)
SELECT jsonb_build_object(
    'ready', (SELECT count(*) FROM ready_documents),
    'chunked', (SELECT count(DISTINCT doc_id) FROM selected_chunks),
    'chunks', (SELECT count(*) FROM selected_chunks),
    'by_section_type', COALESCE((
        SELECT jsonb_object_agg(section_type, n) FROM (
            SELECT section_type, count(*) AS n FROM selected_chunks GROUP BY section_type
        ) AS counts
    ), '{}'::jsonb),
    'token_minimum', (SELECT min(token_count) FROM selected_chunks),
    'token_median', (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY token_count)
                     FROM selected_chunks),
    'token_p95', (SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY token_count)
                  FROM selected_chunks),
    'token_maximum', (SELECT max(token_count) FROM selected_chunks),
    'over_maximum', (SELECT count(*) FROM selected_chunks
                     WHERE token_count > :'v_maximum'::integer),
    'under_minimum', (SELECT count(*) FROM selected_chunks
                      WHERE token_count < :'v_minimum'::integer)
);
"""


@dataclass(frozen=True, slots=True)
class CaselawRead:
    """One queue row and its completed or failed court ingest."""

    job: worker.JobRow
    done: bool
    failure: Problem | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class CourtCounts:
    """Opinion totals and grouped counts for one source, snapshot, and court."""

    opinions: int
    by_status: dict[str, int]
    by_text_source: dict[str, int]
    by_precedential: dict[str, int]
    by_failure_reason: dict[str, int]


@dataclass(frozen=True, slots=True)
class SectionCounts:
    """Ready document coverage and section totals for one court."""

    ready: int
    sectioned: int
    sections_by_type: dict[str, int]
    chars_by_type: dict[str, int]


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """Ready document and reporter-page coverage for one text source."""

    documents: int
    with_anchors: int
    chars: int
    anchored_chars: int


@dataclass(frozen=True, slots=True)
class AnchorCounts:
    """Ready and anchored document counts with coverage by text source."""

    ready: int
    anchored: int
    by_text_source: dict[str, SourceCoverage]


@dataclass(frozen=True, slots=True)
class CitationCounts:
    """Ready document coverage and citation totals for one court."""

    ready: int
    cited: int
    edges: int
    by_type: dict[str, int]
    by_form: dict[str, int]
    case_rows: int
    case_resolved: int


@dataclass(frozen=True, slots=True)
class TreatmentCounts:
    """Current pattern set coverage and signal totals for one court."""

    ready: int
    treated: int
    signalled: int
    by_signal: dict[str, int]
    by_outcome: dict[str, int]
    by_qualifier: dict[str, int]
    by_effective_section: dict[str, int]


@dataclass(frozen=True, slots=True)
class ChunkCounts:
    """Pipeline chunk coverage and token distribution for one court."""

    ready: int
    chunked: int
    chunks: int
    by_section_type: dict[str, int]
    token_minimum: int | None
    token_median: float | None
    token_p95: float | None
    token_maximum: int | None
    over_maximum: int
    under_minimum: int


def court_problem(
    court: object, command_path: str, *, subject: str = "caselaw",
) -> Problem | None:
    """Validate a court id for a host job."""
    if isinstance(court, str) and re.fullmatch(COURT_PATTERN, court) is not None:
        return None
    return Problem(
        f"{subject} court is invalid",
        "Use a lowercase court id of one to 32 letters or digits, then run "
        f"{report.command(command_path)} again.",
    )


def _limit_problem(limit: object, command_path: str) -> Problem | None:
    if limit is None or (
        isinstance(limit, int) and not isinstance(limit, bool)
        and 1 <= limit <= CASELAW_LIMIT_MAX
    ):
        return None
    return Problem(
        "caselaw limit is invalid",
        f"Use an integer from 1 to {CASELAW_LIMIT_MAX} or omit it, then run "
        f"{report.command(command_path)} again.",
    )


def pipeline_problem(pipeline: object, command_path: str, *, subject: str = "caselaw") -> Problem | None:
    """Require a registered chunking pipeline for a host job."""

    if isinstance(pipeline, str) and pipeline in PIPELINE_CHUNK_SIZES:
        return None
    versions = ", ".join(sorted(PIPELINE_CHUNK_SIZES))
    return Problem(
        f"{subject} pipeline {pipeline!r} is not registered",
        f"Use a registered pipeline ({versions}) from a new "
        f"{report.command('corpus cut')}, then run {report.command(command_path)} again.",
    )


def court_geography(
    court_map: CourtMap, ids: Sequence[str],
) -> dict[str, CourtGeography] | Problem:
    """Select the staged courts' geography from the release court map."""

    result: dict[str, CourtGeography] = {}
    for identifier in ids:
        court = court_map.court(identifier)
        if court is None:
            return Problem(
                f"court {identifier} is missing from the court map",
                f"Run {report.command('corpus cut')} with the current court map, then "
                f"run {report.command(COMMAND_PATH)} with the new label.",
            )
        result[identifier] = CourtGeography(court.level, court.circuit, court.state)
    return result


def courts_problem(
    court: str, courts: Mapping[str, CourtGeography], command_path: str,
    *, subject: str = "caselaw",
) -> Problem | None:
    """Validate a selected court and the geography passed to a host job."""

    if not isinstance(courts, Mapping) or court not in courts or any(
        not isinstance(identifier, str)
        or re.fullmatch(COURT_PATTERN, identifier) is None
        or not isinstance(value, CourtGeography)
        or value.level not in LEVELS
        or value.circuit is not None and value.circuit not in CIRCUITS
        or value.state is not None and value.state not in STATE_CODES
        for identifier, value in courts.items()
    ):
        return Problem(
            f"{subject} courts are invalid",
            "Use court ids and geography from the court map, then run "
            f"{report.command(command_path)} again.",
        )
    return None


def map_pin_fix(path: str, command_path: str) -> str:
    """A new label can pin a map missing from the current label."""

    return (
        f"Run {report.command('corpus cut')} to pin {path}, then run "
        f"{report.command(command_path)} with the new label."
    )


def map_input_problem(
    courts: Sequence[str], snapshot: str, map_input: object, command_path: str,
) -> Problem | None:
    """Check all citing courts before a partial ingest can mark documents treated."""

    if map_input is not None:
        return staging.input_problem(map_input, command_path, subject="caselaw", kind="map")
    for court in courts:
        if court in worker_identity.PICK_COURTS:
            return Problem(
                f"{court}'s picks need the label's pinned citation map",
                map_pin_fix(data_file(AGREEMENT_TABLE, snapshot[-10:]), command_path),
            )
    return None


def defer_caselaw(
    host: Host, rendered_dir: PathLike, *, label: str, snapshot: str,
    court: str, courts: Mapping[str, CourtGeography], pipeline: str,
    limit: int | None = None, map_input: dict[str, str] | None = None,
    command_path: str = COMMAND_PATH,
) -> int | Problem:
    """Validate one court job and defer it under its label and court lock."""

    for problem in (
        staging.label_problem(label, command_path, subject="caselaw"),
        staging.snapshot_problem(snapshot, command_path, subject="caselaw"),
        court_problem(court, command_path),
        _limit_problem(limit, command_path),
        courts_problem(court, courts, command_path),
        pipeline_problem(pipeline, command_path),
    ):
        if problem is not None:
            return problem
    problem = map_input_problem((court,), snapshot, map_input, command_path)
    if problem is not None:
        return problem
    args: dict[str, object] = {
        "label": label, "snapshot": snapshot, "court": court, "pipeline": pipeline,
        "courts": {
            identifier: {"level": value.level, "circuit": value.circuit, "state": value.state}
            for identifier, value in courts.items()
        },
    }
    if limit is not None:
        args["limit"] = limit
    if map_input is not None:
        args["map_input"] = map_input
    return worker.defer(
        host, rendered_dir, task=CASELAW_TASK, queue=CASELAW_QUEUE,
        args=args, lock=f"caselaw-{label}-{court}",
    )


def map_input_failure(subject: str, reason: str, snapshot: str, command_path: str) -> Problem:
    """The existing pin lets fetch restore the map under the same label."""

    return Problem(
        f"{subject} {AGREEMENT_TABLE} input is {reason}",
        f"Remove the {AGREEMENT_TABLE} snapshot file and its {RECORD_SUFFIX} record "
        f"under {SNAPSHOTS_ROOT / snapshot}/, then run {report.command(command_path)} again with the same label.",
    )


def _failure_problem(
    reason: str, table: str | None, error: str | None,
    rendered_dir: PathLike, snapshot: str, work_dir: Path, command_path: str,
) -> Problem:
    install = report.command(command_path)
    if reason in {"missing-input", "input-mismatch"}:
        return map_input_failure("caselaw", reason, snapshot, command_path)
    if reason in {"missing-stage", "stage-mismatch"}:
        return Problem(
            f"caselaw stage is {reason}",
            f"Remove {work_dir}, then run {install} again.",
        )
    if reason == "malformed":
        return Problem(f"caselaw {table or 'stage'} file is malformed", worker.logs_fix(rendered_dir, command_path))
    if reason == "store":
        return Problem(
            "caselaw store failed",
            f"Run {report.command('host provision --only disk-layout')}, "
            f"then {report.command('apply')}, then {install} again.",
        )
    if reason in {"database", "local"}:
        return Problem(
            f"caselaw {reason} failure ({error or 'unknown error'})",
            f"Run {report.command('host provision')}, then {report.command('apply')}, "
            f"then {install} again.",
        )
    if reason == "busy":
        return Problem("caselaw is busy with another job", f"Wait, then run {install} again.")
    if reason in {"segmenter", "anchors", "treatment", "chunker"}:
        return Problem(
            f"caselaw {reason} failure ({error or 'unknown error'})",
            f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, report the defect, "
            f"then run {install} again after the fix.",
        )
    if reason == "citations":
        return Problem(
            f"caselaw citations failure ({error or 'unknown error'})",
            "Run python3 -m tools.imagebuild gideon --check and "
            f"{stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then run {install} again.",
        )
    if reason == "tokenizer":
        return Problem(
            f"caselaw tokenizer failure ({error or 'unknown error'})",
            f"Run {report.command('models pull')}, then {report.command('apply')}, "
            f"then {install} again.",
        )
    if reason == "pipeline":
        versions = ", ".join(sorted(PIPELINE_CHUNK_SIZES))
        return Problem(
            "caselaw pipeline is not registered",
            f"Use a registered pipeline ({versions}) from a new "
            f"{report.command('corpus cut')}, then run {install} for its new label.",
        )
    if reason == "text-mismatch":
        return Problem(
            "caselaw text no longer matches its recorded canonical text",
            f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, make a new corpus cut "
            f"with {report.command('corpus cut')}, then run {install} for its new label.",
        )
    return Problem(f"caselaw failed: {reason}", worker.logs_fix(rendered_dir, command_path))


def read_caselaw(
    host: Host, rendered_dir: PathLike, job_id: int, *, label: str,
    snapshot: str, court: str, work_root: PathLike = WORK_ROOT,
    command_path: str = COMMAND_PATH,
) -> CaselawRead | Problem:
    """Combine a queue row with this job's filed court failure."""

    for problem in (
        staging.label_problem(label, command_path, subject="caselaw"),
        staging.snapshot_problem(snapshot, command_path, subject="caselaw"),
        court_problem(court, command_path),
    ):
        if problem is not None:
            return problem
    row = worker.read_job(host, rendered_dir, job_id)
    if isinstance(row, Problem):
        return row
    if row.status in {"todo", "doing"}:
        return CaselawRead(row, False, None, None)
    if row.status == "succeeded":
        return CaselawRead(row, True, None, None)
    if row.status not in {"failed", "aborted", "cancelled"}:
        return Problem("caselaw job has an unknown status", worker.logs_fix(rendered_dir, command_path))
    source = snapshot[:-staging.DATE_SUFFIX_LENGTH]
    work_dir = staging.work_directory(label, source, work_root=work_root)
    path = work_dir / f"{court}.{CASELAW_FAILURE_NAME}"
    try:
        value: object = json.loads(host.read_text(path)) if host.exists(path) else None
    except (OSError, UnicodeError, ValueError):
        return Problem("caselaw failure file could not be read", worker.logs_fix(rendered_dir, command_path))
    if value is not None and not isinstance(value, dict):
        return Problem("caselaw failure file is invalid", worker.logs_fix(rendered_dir, command_path))
    # A prior job's file does not describe this queue row.
    if value is None or value.get("job") != job_id:
        reason = "local"
        failure = _failure_problem(reason, None, None, rendered_dir, snapshot, work_dir, command_path)
        return CaselawRead(row, False, failure, reason)
    if not staging.court_failure_valid(
        value, job_id, court, reasons=CASELAW_FAILURE_REASONS, tables=(*STAGE_TABLES, AGREEMENT_TABLE),
    ):
        return Problem("caselaw failure file is invalid", worker.logs_fix(rendered_dir, command_path))
    reason = value["reason"]
    assert isinstance(reason, str)
    failure = _failure_problem(
        reason, value["table"], value["error"], rendered_dir, snapshot, work_dir, command_path,
    )
    return CaselawRead(row, False, failure, reason)


def counts_map(value: object, allowed: frozenset[str]) -> dict[str, int] | None:
    """Return a by-key count map whose keys are allowed and values non-negative."""

    if not isinstance(value, dict) or any(
        not isinstance(key, str) or key not in allowed
        or type(count) is not int or count < 0
        for key, count in value.items()
    ):
        return None
    return value


def counts_from_json(value: object) -> CourtCounts | None:
    """Validate a court's opinion counts read from JSON."""

    if not isinstance(value, dict) or set(value) != {
        "opinions", "by_status", "by_text_source", "by_precedential", "by_failure_reason",
    } or type(value["opinions"]) is not int or value["opinions"] < 0:
        return None
    status = counts_map(value["by_status"], frozenset({
        "processing", "ready", "failed", "withdrawn",
    }))
    sources = counts_map(value["by_text_source"], frozenset(TEXT_SOURCES))
    precedential = counts_map(value["by_precedential"], frozenset(PRECEDENTIAL_VALUES))
    reasons = counts_map(value["by_failure_reason"], DOCUMENT_FAILURE_REASONS)
    if any(item is None for item in (status, sources, precedential, reasons)):
        return None
    assert status is not None and sources is not None and precedential is not None and reasons is not None
    return CourtCounts(value["opinions"], status, sources, precedential, reasons)


def _read_court_row(
    host: Host, rendered_dir: PathLike, statement: str, noun: str, *, source: str,
    snapshot_date: str, court: str, command_path: str,
    pattern_set: str | None = None,
    pipeline: str | None = None,
    maximum: int | None = None,
    minimum: int | None = None,
) -> object | Problem:
    if not isinstance(source, str) or re.fullmatch(SEGMENT_PATTERN, source) is None:
        return Problem("caselaw source is invalid", f"Use one source name, then run {report.command(command_path)} again.")
    try:
        if not isinstance(snapshot_date, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", snapshot_date) is None:
            raise ValueError("date form")
        datetime.date.fromisoformat(snapshot_date)
    except ValueError:
        return Problem(
            "caselaw snapshot date is invalid",
            f"Use a real YYYY-MM-DD date, then run {report.command(command_path)} again.",
        )
    problem = court_problem(court, command_path)
    if problem is not None:
        return problem
    binds = [
        worker.bind("v_source", source),
        worker.bind("v_snapshot_date", snapshot_date),
        worker.bind("v_court", court),
    ]
    if pattern_set is not None:
        binds.append(worker.bind("v_pattern_set", pattern_set))
    if pipeline is not None:
        binds.append(worker.bind("v_pipeline", pipeline))
    if maximum is not None:
        binds.append(worker.bind("v_maximum", str(maximum)))
    if minimum is not None:
        binds.append(worker.bind("v_minimum", str(minimum)))
    sql = "\n".join((*binds, statement))
    try:
        result = host.run(worker.psql_argv(rendered_dir), input=sql)
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(
            f"caselaw {noun} command could not run ({type(exc).__name__})",
            f"Run {report.command('host provision')}, then {report.command('apply')}, "
            f"then {report.command(command_path)} again.",
        )
    if result.returncode == 127:
        return Problem(
            f"caselaw {noun} command is unavailable (exit 127)",
            f"Run {report.command('host provision')}, then {report.command('apply')}, "
            f"then {report.command(command_path)} again.",
        )
    if result.returncode != 0:
        return Problem(
            f"caselaw {noun} read failed (exit {result.returncode}): "
            f"{report.command_detail(result)}",
            worker.logs_fix(rendered_dir, command_path),
        )
    try:
        value: object = json.loads(result.stdout.strip())
    except ValueError:
        return Problem(f"caselaw {noun} row is invalid", worker.logs_fix(rendered_dir, command_path))
    return value


def read_counts(
    host: Host, rendered_dir: PathLike, *, source: str, snapshot_date: str,
    court: str, command_path: str = COMMAND_PATH,
) -> CourtCounts | Problem:
    """Read one JSON count row; null text sources and reasons are omitted."""

    value = _read_court_row(
        host, rendered_dir, CASELAW_COUNTS_SQL, "counts", source=source,
        snapshot_date=snapshot_date, court=court, command_path=command_path,
    )
    if isinstance(value, Problem):
        return value
    counts = counts_from_json(value)
    if counts is None:
        return Problem("caselaw counts row is invalid", worker.logs_fix(rendered_dir, command_path))
    return counts


def _section_counts_from_json(value: object) -> SectionCounts | None:
    if not isinstance(value, dict) or set(value) != {
        "ready", "sectioned", "sections_by_type", "chars_by_type",
    }:
        return None
    ready, sectioned = value["ready"], value["sectioned"]
    if (type(ready) is not int or ready < 0 or type(sectioned) is not int
            or sectioned < 0 or sectioned > ready):
        return None
    allowed = frozenset(SECTION_TYPES)
    section_totals = counts_map(value["sections_by_type"], allowed)
    char_totals = counts_map(value["chars_by_type"], allowed)
    if section_totals is None or char_totals is None:
        return None
    return SectionCounts(ready, sectioned, section_totals, char_totals)


def read_section_counts(
    host: Host, rendered_dir: PathLike, *, source: str, snapshot_date: str,
    court: str, pipeline: str, command_path: str = COMMAND_PATH,
) -> SectionCounts | Problem:
    """Read ready document coverage and section totals for one court."""

    problem = pipeline_problem(pipeline, command_path)
    if problem is not None:
        return problem
    value = _read_court_row(
        host, rendered_dir, SECTION_COUNTS_SQL, "sections", source=source,
        snapshot_date=snapshot_date, court=court, command_path=command_path,
        pipeline=pipeline,
    )
    if isinstance(value, Problem):
        return value
    counts = _section_counts_from_json(value)
    if counts is None:
        return Problem("caselaw sections row is invalid", worker.logs_fix(rendered_dir, command_path))
    return counts


def anchor_counts_from_json(value: object) -> AnchorCounts | None:
    """Validate a court's anchor coverage counts read from JSON."""

    if not isinstance(value, dict) or set(value) != {
        "ready", "anchored", "by_text_source",
    }:
        return None
    ready, anchored = value["ready"], value["anchored"]
    if (type(ready) is not int or ready < 0 or type(anchored) is not int
            or anchored < 0 or anchored > ready):
        return None
    sources = value["by_text_source"]
    if not isinstance(sources, dict):
        return None
    coverage: dict[str, SourceCoverage] = {}
    for source, row in sources.items():
        if not isinstance(source, str) or source not in TEXT_SOURCES or not isinstance(row, dict):
            return None
        if set(row) != {"documents", "with_anchors", "chars", "anchored_chars"}:
            return None
        documents, with_anchors = row["documents"], row["with_anchors"]
        chars, anchored_chars = row["chars"], row["anchored_chars"]
        if any(type(number) is not int or number < 0 for number in (
            documents, with_anchors, chars, anchored_chars,
        )) or with_anchors > documents or anchored_chars > chars:
            return None
        coverage[source] = SourceCoverage(documents, with_anchors, chars, anchored_chars)
    return AnchorCounts(ready, anchored, coverage)


def read_anchor_counts(
    host: Host, rendered_dir: PathLike, *, source: str, snapshot_date: str,
    court: str, pipeline: str, command_path: str = COMMAND_PATH,
) -> AnchorCounts | Problem:
    """Read ready document anchoring and reporter-page coverage for one court."""

    problem = pipeline_problem(pipeline, command_path)
    if problem is not None:
        return problem
    value = _read_court_row(
        host, rendered_dir, ANCHOR_COUNTS_SQL, "anchors", source=source,
        snapshot_date=snapshot_date, court=court, command_path=command_path,
        pipeline=pipeline,
    )
    if isinstance(value, Problem):
        return value
    counts = anchor_counts_from_json(value)
    if counts is None:
        return Problem("caselaw anchors row is invalid", worker.logs_fix(rendered_dir, command_path))
    return counts


def _citation_counts_from_json(value: object) -> CitationCounts | None:
    if not isinstance(value, dict) or set(value) != {
        "ready", "cited", "edges", "by_type", "by_form", "case_rows", "case_resolved",
    }:
        return None
    ready, cited, edges = value["ready"], value["cited"], value["edges"]
    case_rows, case_resolved = value["case_rows"], value["case_resolved"]
    if (
        any(type(count) is not int or count < 0 for count in (
            ready, cited, edges, case_rows, case_resolved,
        ))
        or cited > ready or case_resolved > case_rows
    ):
        return None
    by_type = counts_map(value["by_type"], frozenset(CITE_TYPES))
    by_form = counts_map(value["by_form"], frozenset(CITE_FORMS))
    if by_type is None or by_form is None:
        return None
    return CitationCounts(ready, cited, edges, by_type, by_form, case_rows, case_resolved)


def read_citation_counts(
    host: Host, rendered_dir: PathLike, *, source: str, snapshot_date: str,
    court: str, pipeline: str, command_path: str = COMMAND_PATH,
) -> CitationCounts | Problem:
    """Read ready document coverage and citation totals for one court."""

    problem = pipeline_problem(pipeline, command_path)
    if problem is not None:
        return problem
    value = _read_court_row(
        host, rendered_dir, CITATION_COUNTS_SQL, "citations", source=source,
        snapshot_date=snapshot_date, court=court, command_path=command_path,
        pipeline=pipeline,
    )
    if isinstance(value, Problem):
        return value
    counts = _citation_counts_from_json(value)
    if counts is None:
        return Problem("caselaw citations row is invalid", worker.logs_fix(rendered_dir, command_path))
    return counts


def _treatment_counts_from_json(value: object) -> TreatmentCounts | None:
    if not isinstance(value, dict) or set(value) != {
        "ready", "treated", "signalled", "by_signal", "by_outcome",
        "by_qualifier", "by_effective_section",
    }:
        return None
    ready, treated, signalled = value["ready"], value["treated"], value["signalled"]
    if (
        any(type(count) is not int or count < 0 for count in (ready, treated, signalled))
        or treated > ready
    ):
        return None
    by_signal = counts_map(value["by_signal"], frozenset(TREATMENT_SIGNALS))
    by_outcome = counts_map(
        value["by_outcome"], frozenset((*TREATMENT_STATES, *NO_STATE_REASONS)),
    )
    by_qualifier = counts_map(value["by_qualifier"], frozenset(QUALIFIERS))
    by_effective_section = counts_map(
        value["by_effective_section"], frozenset(SECTION_TYPES),
    )
    if any(item is None for item in (
        by_signal, by_outcome, by_qualifier, by_effective_section,
    )):
        return None
    assert by_signal is not None and by_outcome is not None
    assert by_qualifier is not None and by_effective_section is not None
    return TreatmentCounts(
        ready, treated, signalled, by_signal, by_outcome, by_qualifier,
        by_effective_section,
    )


def read_treatment_counts(
    host: Host, rendered_dir: PathLike, *, source: str, snapshot_date: str,
    court: str, pipeline: str, command_path: str = COMMAND_PATH,
) -> TreatmentCounts | Problem:
    """Read current pattern set coverage and signal totals for one court."""

    problem = pipeline_problem(pipeline, command_path)
    if problem is not None:
        return problem
    value = _read_court_row(
        host, rendered_dir, TREATMENT_COUNTS_SQL, "treatment", source=source,
        snapshot_date=snapshot_date, court=court, command_path=command_path,
        pipeline=pipeline,
        pattern_set=PATTERN_SET_ID,
    )
    if isinstance(value, Problem):
        return value
    counts = _treatment_counts_from_json(value)
    if counts is None:
        return Problem("caselaw treatment row is invalid", worker.logs_fix(rendered_dir, command_path))
    return counts


def _chunk_counts_from_json(value: object) -> ChunkCounts | None:
    if not isinstance(value, dict) or set(value) != {
        "ready", "chunked", "chunks", "by_section_type", "token_minimum",
        "token_median", "token_p95", "token_maximum", "over_maximum",
        "under_minimum",
    }:
        return None
    ready, chunked, chunks = value["ready"], value["chunked"], value["chunks"]
    over, under = value["over_maximum"], value["under_minimum"]
    if any(type(number) is not int or number < 0 for number in (
        ready, chunked, chunks, over, under,
    )) or chunked > ready or chunked > chunks or over + under > chunks:
        return None
    by_type = counts_map(value["by_section_type"], frozenset(SECTION_TYPES))
    if by_type is None or sum(by_type.values()) != chunks:
        return None
    minimum, median = value["token_minimum"], value["token_median"]
    p95, maximum = value["token_p95"], value["token_maximum"]
    if chunks == 0:
        if chunked != 0 or over != 0 or under != 0 or any(
            item is not None for item in (minimum, median, p95, maximum)
        ):
            return None
    elif (
        chunked == 0
        or type(minimum) is not int or minimum <= 0
        or type(maximum) is not int or maximum < minimum
        or type(median) not in (int, float)
        or type(p95) not in (int, float)
        or not math.isfinite(median) or not math.isfinite(p95)
        or not minimum <= median <= p95 <= maximum
    ):
        return None
    return ChunkCounts(
        ready, chunked, chunks, by_type, minimum, median, p95, maximum, over, under,
    )


def read_chunk_counts(
    host: Host, rendered_dir: PathLike, *, source: str, snapshot_date: str,
    court: str, pipeline: str, command_path: str = COMMAND_PATH,
) -> ChunkCounts | Problem:
    """Read one court's chunk coverage and distribution under a pipeline."""

    problem = pipeline_problem(pipeline, command_path)
    if problem is not None:
        return problem
    _target, maximum, minimum = PIPELINE_CHUNK_SIZES[pipeline]
    value = _read_court_row(
        host, rendered_dir, CHUNK_COUNTS_SQL, "chunks", source=source,
        snapshot_date=snapshot_date, court=court, command_path=command_path,
        pipeline=pipeline, maximum=maximum, minimum=minimum,
    )
    if isinstance(value, Problem):
        return value
    counts = _chunk_counts_from_json(value)
    if counts is None:
        return Problem("caselaw chunks row is invalid", worker.logs_fix(rendered_dir, command_path))
    return counts
