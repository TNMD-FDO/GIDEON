"""Resolve pool coordinates, passage facts, and gold documents' courts from the record."""

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final, TypeGuard

from gideon.evaluation import record
from gideon.evaluation.rankmetrics import Coordinates
from gideon.evaluation.results import RunContext
from gideon.host import stack
from gideon.host.index.sample import SOURCE_ID_MAX_LENGTH, SOURCE_ID_PATTERN
from gideon.host.render.worker import COURT_PATTERN, GENERATION_PATTERN
from gideon.host.report import Problem
from gideon.host.staging import DIGEST_PATTERN
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind

# exempt: a bound on the number of identifiers in one psql variable.
BATCH_SIZE: Final = 500
_CHUNKS_SQL: Final = """SELECT row_to_json(chunk) FROM (
    SELECT chunk_id, doc_id, char_start, char_end FROM public.chunks
    WHERE chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY chunk_id
) AS chunk;"""
_PASSAGE_CHUNKS_SQL: Final = """SELECT row_to_json(chunk) FROM (
    SELECT chunk_id, doc_id, char_start, char_end, content_hash FROM public.chunks
    WHERE chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY chunk_id
) AS chunk;"""
_MANIFEST_SQL: Final = """SELECT row_to_json(manifest) FROM (
    SELECT doc_id, source_id, canonical_text_sha256 FROM public.generation_documents
    WHERE gen_id = :'v_name' AND doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id, source_id
) AS manifest;"""
_DOCUMENT_IDS_SQL: Final = """SELECT row_to_json(manifest) FROM (
    SELECT source_id, doc_id FROM public.generation_documents
    WHERE gen_id = :'v_name' AND source_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY source_id
) AS manifest;"""
_COURTS_SQL: Final = """SELECT row_to_json(opinion) FROM (
    SELECT doc_id, court FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;"""
_PASSAGE_OPINIONS_SQL: Final = """SELECT row_to_json(opinion) FROM (
    SELECT doc_id, case_name, reporter_cites, docket, court, decided_date FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;"""


@dataclass(frozen=True, slots=True)
class PassageFacts:
    """A chunk's coordinates, content hash, and recorded caption facts."""

    coordinates: Coordinates
    content_hash: str
    case_name: str | None = field(repr=False)
    reporter_cites: tuple[str, ...] = field(repr=False)
    docket: str | None = field(repr=False)
    court: str = field(repr=False)
    decided_date: date = field(repr=False)


def caption_for(facts: PassageFacts) -> str:
    """Compose the caption by gideon/worker/lexical.py's rule, held by tests/test_pool_coordinates.py."""

    parts = (facts.case_name, *facts.reporter_cites, facts.docket, facts.court, facts.decided_date.isoformat())
    return " ".join(" ".join(part.split()) for part in parts if part)


def _digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and DIGEST_PATTERN.fullmatch(value) is not None


def _source_id(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str) and 1 <= len(value) <= SOURCE_ID_MAX_LENGTH
        and re.fullmatch(SOURCE_ID_PATTERN, value) is not None
    )


def _chunk_row(row: dict[str, object]) -> tuple[str, tuple[str, int, int]] | None:
    chunk_id, doc_id = row.get("chunk_id"), row.get("doc_id")
    start, end = row.get("char_start"), row.get("char_end")
    if (
        row.keys() != {"chunk_id", "doc_id", "char_start", "char_end"}
        or not _digest(chunk_id) or not _digest(doc_id)
        or type(start) is not int or type(end) is not int or not 0 <= start < end
    ):
        return None
    return chunk_id, (doc_id, start, end)


def _passage_chunk_row(row: dict[str, object]) -> tuple[str, tuple[str, int, int, str]] | None:
    fields = row.copy()
    content_hash = fields.pop("content_hash", None)
    parsed = _chunk_row(fields)
    if parsed is None or not _digest(content_hash):
        return None
    chunk_id, (doc_id, start, end) = parsed
    return chunk_id, (doc_id, start, end, content_hash)


def _manifest_row(row: dict[str, object]) -> tuple[str, tuple[str, str]] | None:
    doc_id, source_id, digest = row.get("doc_id"), row.get("source_id"), row.get("canonical_text_sha256")
    if (
        row.keys() != {"doc_id", "source_id", "canonical_text_sha256"}
        or not _digest(doc_id) or not _digest(digest) or not _source_id(source_id)
    ):
        return None
    return doc_id, (source_id, digest)


def _document_id_row(row: dict[str, object]) -> tuple[str, str] | None:
    source_id, doc_id = row.get("source_id"), row.get("doc_id")
    if row.keys() != {"source_id", "doc_id"} or not _source_id(source_id) or not _digest(doc_id):
        return None
    return source_id, doc_id


def _court_row(row: dict[str, object]) -> tuple[str, str] | None:
    doc_id, court = row.get("doc_id"), row.get("court")
    if (
        row.keys() != {"doc_id", "court"} or not _digest(doc_id)
        or not isinstance(court, str) or re.fullmatch(COURT_PATTERN, court) is None
    ):
        return None
    return doc_id, court


def _passage_opinion_row(
    row: dict[str, object],
) -> tuple[str, tuple[str | None, tuple[str, ...], str | None, str, date]] | None:
    case_name, reporter_cites, docket = row.get("case_name"), row.get("reporter_cites"), row.get("docket")
    decided_date = row.get("decided_date")
    court_row = _court_row({"doc_id": row.get("doc_id"), "court": row.get("court")})
    if (
        row.keys() != {"doc_id", "case_name", "reporter_cites", "docket", "court", "decided_date"}
        or court_row is None or not isinstance(decided_date, str)
        or (case_name is not None and not isinstance(case_name, str))
        or (docket is not None and not isinstance(docket, str))
        or not isinstance(reporter_cites, list) or not all(isinstance(cite, str) for cite in reporter_cites)
    ):
        return None
    try:
        decided = date.fromisoformat(decided_date)
    except ValueError:
        return None
    if decided.isoformat() != decided_date:
        return None
    doc_id, court = court_row
    return doc_id, (case_name, tuple(reporter_cites), docket, court, decided)


def _read_rows[T](
    host: Host, rendered_dir: PathLike, ids: set[str], *,
    label: str, statement: str, parse: Callable[[dict[str, object]], tuple[str, T] | None],
    header: str = "",
) -> dict[str, T] | Problem:
    """Read bounded batches in one psql invocation and validate rows across them."""

    if not ids:
        return {}
    ordered = sorted(ids)
    lines = [header] if header else []
    for start in range(0, len(ordered), BATCH_SIZE):
        lines.append(bind("v_ids", json.dumps(ordered[start:start + BATCH_SIZE], separators=(",", ":"))))
        lines.append(statement)

    fix = f"Run {stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE)}, then retry."
    try:
        result = host.run(record.reader_argv(rendered_dir), input="\n".join(lines) + "\n")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem(f"{label} read could not run", fix)
    if result.returncode != 0:
        return Problem(f"{label} read failed (exit {result.returncode})", fix)

    rows: dict[str, T] = {}
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            return Problem(f"{label} row is invalid", fix)
        parsed = parse(value) if isinstance(value, dict) else None
        if parsed is None:
            return Problem(f"{label} row is invalid", fix)
        identifier, fields = parsed
        if identifier not in ids or identifier in rows:
            return Problem(f"{label} row is invalid", fix)
        rows[identifier] = fields
    return rows


def read_coordinates(
    name: str, pools: Mapping[str, Sequence[str]], context: RunContext,
) -> dict[str, tuple[Coordinates | None, ...]] | Problem:
    """Resolve every distinct chunk once, returning coordinates or None at each rank."""

    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    chunks = _read_rows(
        context.host, context.production_dir, {chunk_id for pool in pools.values() for chunk_id in pool},
        label="pool chunk", statement=_CHUNKS_SQL, parse=_chunk_row,
    )
    if isinstance(chunks, Problem):
        return chunks
    manifest = _read_rows(
        context.host, context.turns_dir, {doc_id for doc_id, _, _ in chunks.values()},
        label="generation manifest", statement=_MANIFEST_SQL, parse=_manifest_row, header=bind("v_name", name),
    )
    if isinstance(manifest, Problem):
        return manifest

    resolved: dict[str, Coordinates] = {}
    for chunk_id, (doc_id, start, end) in chunks.items():
        document = manifest.get(doc_id)
        if document is not None:
            source_id, digest = document
            resolved[chunk_id] = (source_id, digest, start, end)
    return {query: tuple(resolved.get(chunk_id) for chunk_id in pool) for query, pool in pools.items()}


def read_passage_facts(
    name: str, chunk_ids: set[str], host: Host, *, production_dir: PathLike, turns_dir: PathLike,
) -> dict[str, PassageFacts | None] | Problem:
    """Read passage facts for distinct chunks, with absence for any missing row."""

    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    chunks = _read_rows(
        host, production_dir, chunk_ids, label="pool chunk", statement=_PASSAGE_CHUNKS_SQL, parse=_passage_chunk_row,
    )
    if isinstance(chunks, Problem):
        return chunks
    document_ids = {doc_id for doc_id, _, _, _ in chunks.values()}
    manifest = _read_rows(
        host, turns_dir, document_ids, label="generation manifest",
        statement=_MANIFEST_SQL, parse=_manifest_row, header=bind("v_name", name),
    )
    if isinstance(manifest, Problem):
        return manifest
    opinions = _read_rows(
        host, production_dir, document_ids, label="opinion caption",
        statement=_PASSAGE_OPINIONS_SQL, parse=_passage_opinion_row,
    )
    if isinstance(opinions, Problem):
        return opinions

    resolved: dict[str, PassageFacts | None] = dict.fromkeys(sorted(chunk_ids))
    for chunk_id, (doc_id, start, end, content_hash) in chunks.items():
        document, opinion = manifest.get(doc_id), opinions.get(doc_id)
        if document is not None and opinion is not None:
            resolved[chunk_id] = PassageFacts((*document, start, end), content_hash, *opinion)
    return resolved


def read_courts(name: str, source_ids: set[str], context: RunContext) -> dict[str, str] | Problem:
    """Map held source ids to courts via the selected manifest and production's opinions."""

    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    documents = _read_rows(
        context.host, context.turns_dir, source_ids,
        label="generation manifest", statement=_DOCUMENT_IDS_SQL, parse=_document_id_row, header=bind("v_name", name),
    )
    if isinstance(documents, Problem):
        return documents
    courts = _read_rows(
        context.host, context.production_dir, set(documents.values()),
        label="opinion court", statement=_COURTS_SQL, parse=_court_row,
    )
    if isinstance(courts, Problem):
        return courts
    return {source_id: courts[doc_id] for source_id, doc_id in documents.items() if doc_id in courts}
