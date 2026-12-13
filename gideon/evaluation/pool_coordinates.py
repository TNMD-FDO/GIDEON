"""Resolve pool coordinates, passage facts, and documents' courts and decision facts."""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final, TypeGuard

from gideon.evaluation import record
from gideon.evaluation.rankmetrics import Coordinates
from gideon.evaluation.results import RunContext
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
    WHERE chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb)){pipeline_filter}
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
_DECISION_FACTS_SQL: Final = """SELECT row_to_json(opinion) FROM (
    SELECT doc_id, cluster_id, court, docket, reporter_cites
    FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;"""
_PASSAGE_OPINIONS_SQL: Final = """SELECT row_to_json(opinion) FROM (
    SELECT doc_id, case_name, reporter_cites, docket, court, decided_date FROM public.opinions
    WHERE doc_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY doc_id
) AS opinion;"""
_MANIFEST_BY_SOURCE_SQL: Final = """SELECT row_to_json(manifest) FROM (
    SELECT source_id, doc_id, canonical_text_sha256 FROM public.generation_documents
    WHERE gen_id = :'v_name' AND source_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY source_id
) AS manifest;"""
_CHUNKS_BY_SPAN_SQL: Final = """SELECT row_to_json(chunk) FROM (
    SELECT chunks.chunk_id, chunks.doc_id, chunks.char_start, chunks.char_end FROM public.chunks AS chunks
    JOIN (
        SELECT split_part(span, ':', 1) AS doc_id, split_part(span, ':', 2)::integer AS char_start,
            split_part(span, ':', 3)::integer AS char_end
        FROM jsonb_array_elements_text(:'v_ids'::jsonb) AS span
    ) AS wanted USING (doc_id, char_start, char_end)
    ORDER BY chunks.chunk_id
) AS chunk;"""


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


@dataclass(frozen=True, slots=True)
class DecisionFacts:
    """An opinion's recorded cluster and the facts used to build a decision key."""

    cluster_id: int
    court: str
    docket: str | None = field(repr=False)
    reporter_cites: tuple[str, ...] = field(repr=False)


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


def _source_manifest_row(row: dict[str, object]) -> tuple[str, tuple[str, str]] | None:
    parsed = _manifest_row(row)
    if parsed is None:
        return None
    doc_id, (source_id, digest) = parsed
    return source_id, (doc_id, digest)


def _court_row(row: dict[str, object]) -> tuple[str, str] | None:
    doc_id, court = row.get("doc_id"), row.get("court")
    if (
        row.keys() != {"doc_id", "court"} or not _digest(doc_id)
        or not isinstance(court, str) or re.fullmatch(COURT_PATTERN, court) is None
    ):
        return None
    return doc_id, court


def _iso_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        decided = date.fromisoformat(value)
    except ValueError:
        return None
    return decided if decided.isoformat() == value else None


def decision_facts(value: object) -> DecisionFacts | None:
    """Parse the four opinion fields used to compare decisions."""

    if not isinstance(value, Mapping) or value.keys() != {"cluster_id", "court", "docket", "reporter_cites"}:
        return None
    cluster_id, court = value["cluster_id"], value["court"]
    docket, reporter_cites = value["docket"], value["reporter_cites"]
    # Cluster ids are positive PostgreSQL bigint values.
    if (
        type(cluster_id) is not int or not 0 < cluster_id < 2**63
        or not isinstance(court, str) or re.fullmatch(COURT_PATTERN, court) is None
        or (docket is not None and not isinstance(docket, str))
        or not isinstance(reporter_cites, list) or not all(isinstance(cite, str) for cite in reporter_cites)
    ):
        return None
    return DecisionFacts(cluster_id, court, docket, tuple(reporter_cites))


def _decision_facts_row(row: dict[str, object]) -> tuple[str, DecisionFacts] | None:
    fields = row.copy()
    doc_id = fields.pop("doc_id", None)
    if not _digest(doc_id):
        return None
    facts = decision_facts(fields)
    return (doc_id, facts) if facts is not None else None


def _passage_opinion_row(
    row: dict[str, object],
) -> tuple[str, tuple[str | None, tuple[str, ...], str | None, str, date]] | None:
    case_name, reporter_cites, docket = row.get("case_name"), row.get("reporter_cites"), row.get("docket")
    decided = _iso_date(row.get("decided_date"))
    court_row = _court_row({"doc_id": row.get("doc_id"), "court": row.get("court")})
    if (
        row.keys() != {"doc_id", "case_name", "reporter_cites", "docket", "court", "decided_date"}
        or court_row is None or decided is None
        or (case_name is not None and not isinstance(case_name, str))
        or (docket is not None and not isinstance(docket, str))
        or not isinstance(reporter_cites, list) or not all(isinstance(cite, str) for cite in reporter_cites)
    ):
        return None
    doc_id, court = court_row
    return doc_id, (case_name, tuple(reporter_cites), docket, court, decided)


def read_coordinates(
    name: str, pools: Mapping[str, Sequence[str]], context: RunContext,
) -> dict[str, tuple[Coordinates | None, ...]] | Problem:
    """Resolve every distinct chunk once, returning coordinates or None at each rank."""

    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    chunks = record.read_keyed_rows(
        context.host, context.production_dir, {chunk_id for pool in pools.values() for chunk_id in pool},
        label="pool chunk", statement=_CHUNKS_SQL, parse=_chunk_row, batch_size=BATCH_SIZE,
    )
    if isinstance(chunks, Problem):
        return chunks
    manifest = record.read_keyed_rows(
        context.host, context.turns_dir, {doc_id for doc_id, _, _ in chunks.values()},
        label="generation manifest", statement=_MANIFEST_SQL, parse=_manifest_row,
        header=bind("v_name", name), batch_size=BATCH_SIZE,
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
    pipeline: str | None = None,
) -> dict[str, PassageFacts | None] | Problem:
    """Read passage facts for distinct chunks, optionally limited to one pipeline.

    An id with a missing chunk, manifest, or opinion row resolves to None.
    """

    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    pipeline_filter = ""
    header = ""
    if pipeline is not None:
        pipeline_filter = "\n        AND pipeline = :'v_pipeline'"
        header = bind("v_pipeline", pipeline)
    chunks = record.read_keyed_rows(
        host, production_dir, chunk_ids, label="pool chunk",
        statement=_PASSAGE_CHUNKS_SQL.format(pipeline_filter=pipeline_filter),
        parse=_passage_chunk_row, header=header, batch_size=BATCH_SIZE,
    )
    if isinstance(chunks, Problem):
        return chunks
    document_ids = {doc_id for doc_id, _, _, _ in chunks.values()}
    manifest = record.read_keyed_rows(
        host, turns_dir, document_ids, label="generation manifest",
        statement=_MANIFEST_SQL, parse=_manifest_row, header=bind("v_name", name), batch_size=BATCH_SIZE,
    )
    if isinstance(manifest, Problem):
        return manifest
    opinions = record.read_keyed_rows(
        host, production_dir, document_ids, label="opinion caption",
        statement=_PASSAGE_OPINIONS_SQL, parse=_passage_opinion_row, batch_size=BATCH_SIZE,
    )
    if isinstance(opinions, Problem):
        return opinions

    resolved: dict[str, PassageFacts | None] = dict.fromkeys(sorted(chunk_ids))
    for chunk_id, (doc_id, start, end, content_hash) in chunks.items():
        document, opinion = manifest.get(doc_id), opinions.get(doc_id)
        if document is not None and opinion is not None:
            resolved[chunk_id] = PassageFacts((*document, start, end), content_hash, *opinion)
    return resolved


def _span_key(span: tuple[str, int, int]) -> str:
    doc_id, start, end = span
    return f"{doc_id}:{start}:{end}"


def read_chunk_ids(
    name: str, coordinates: set[Coordinates], host: Host, *, production_dir: PathLike, turns_dir: PathLike,
) -> dict[Coordinates, str | None] | Problem:
    """Resolve exact spans on the generation's canonical text to production chunk ids.

    Equal spans of one canonical text are equal text, so when multiple
    pipelines hold the span, take the lowest chunk id.
    """

    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    manifest = record.read_keyed_rows(
        host, turns_dir, {source_id for source_id, _, _, _ in coordinates},
        label="generation manifest", statement=_MANIFEST_BY_SOURCE_SQL, parse=_source_manifest_row,
        header=bind("v_name", name), batch_size=BATCH_SIZE,
    )
    if isinstance(manifest, Problem):
        return manifest

    spans: dict[Coordinates, tuple[str, int, int]] = {}
    for coordinate in coordinates:
        source_id, digest, start, end = coordinate
        document = manifest.get(source_id)
        if document is None:
            continue
        doc_id, canonical_digest = document
        if canonical_digest == digest:
            spans[coordinate] = (doc_id, start, end)
    # A span binds as one "doc_id:start:end" string: a document id is hex, so the
    # separator never occurs inside it.
    chunks = _read_span_chunks(host, production_dir, {_span_key(span) for span in spans.values()})
    if isinstance(chunks, Problem):
        return chunks

    lowest: dict[tuple[str, int, int], str] = {}
    for chunk_id, span in chunks.items():
        if span not in lowest or chunk_id < lowest[span]:
            lowest[span] = chunk_id
    resolved: dict[Coordinates, str | None] = dict.fromkeys(sorted(coordinates))
    resolved.update((coordinate, lowest.get(span)) for coordinate, span in spans.items())
    return resolved


def _read_span_chunks(
    host: Host, production_dir: PathLike, keys: set[str],
) -> dict[str, tuple[str, int, int]] | Problem:
    """Read chunks by bound span keys, each row's span held to one requested key."""

    if not keys:
        return {}
    ordered = sorted(keys)
    lines = []
    for start in range(0, len(ordered), BATCH_SIZE):
        lines.append(bind("v_ids", json.dumps(ordered[start:start + BATCH_SIZE], separators=(",", ":"))))
        lines.append(_CHUNKS_BY_SPAN_SQL)
    decoded = record.read_json_rows(
        host, production_dir, "\n".join(lines) + "\n", label="pool chunk", parse=_chunk_row,
    )
    if isinstance(decoded, Problem):
        return decoded

    rows: dict[str, tuple[str, int, int]] = {}
    for chunk_id, span in decoded:
        if _span_key(span) not in keys or chunk_id in rows:
            return Problem("pool chunk row is invalid", record.reader_logs_fix(production_dir))
        rows[chunk_id] = span
    return rows


def _read_opinion_facts[T](
    name: str, source_ids: set[str], context: RunContext, *,
    label: str, statement: str, parse: Callable[[dict[str, object]], tuple[str, T] | None],
) -> dict[str, T] | Problem:
    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("generation name is invalid", "Select a recorded generation, then retry.")

    documents = record.read_keyed_rows(
        context.host, context.turns_dir, source_ids,
        label="generation manifest", statement=_DOCUMENT_IDS_SQL, parse=_document_id_row,
        header=bind("v_name", name), batch_size=BATCH_SIZE,
    )
    if isinstance(documents, Problem):
        return documents
    facts = record.read_keyed_rows(
        context.host, context.production_dir, set(documents.values()),
        label=label, statement=statement, parse=parse, batch_size=BATCH_SIZE,
    )
    if isinstance(facts, Problem):
        return facts
    return {source_id: facts[doc_id] for source_id, doc_id in documents.items() if doc_id in facts}


def read_courts(name: str, source_ids: set[str], context: RunContext) -> dict[str, str] | Problem:
    """Map held source ids to courts via the selected manifest and production's opinions."""

    return _read_opinion_facts(
        name, source_ids, context, label="opinion court", statement=_COURTS_SQL, parse=_court_row,
    )


def read_decision_facts(name: str, source_ids: set[str], context: RunContext) -> dict[str, DecisionFacts] | Problem:
    """Map source ids to decision facts via the selected manifest and production's opinions."""

    return _read_opinion_facts(
        name, source_ids, context, label="opinion decision facts", statement=_DECISION_FACTS_SQL,
        parse=_decision_facts_row,
    )
