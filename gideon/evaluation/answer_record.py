"""Read the corpus and turn facts used to evaluate Research answers."""

import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from math import isfinite
from typing import Final, TypeGuard, cast, get_args

from gideon.evaluation import answer_gates, pool_coordinates, record, report_readings
from gideon.evaluation.results import RunContext
from gideon.guardrail.writer import bounded_id
from gideon.host.render.worker import (
    GENERATION_PATTERN,
    PRECEDENTIAL_VALUES,
    SECTION_TYPES,
)
from gideon.host.report import Problem
from gideon.host.staging import DIGEST_PATTERN
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind
from gideon.turn.events import EndWord

# exempt: a starting bound for the turn row to appear after the response.
WAIT_SECONDS: Final = 5.0
# exempt: a starting bound for the interval between turn row reads.
POLL_SECONDS: Final = 0.25

_PIPELINE_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_END_WORDS: Final = get_args(EndWord)
# The section words the turn log writes: case law's, and the upload builders' words outside them.
_SECTION_WORDS: Final = frozenset(SECTION_TYPES) | {"heading", "body", "table", "caption"}
_SIBLINGS_SQL: Final = """(SELECT json_agg(json_build_object(
                      'cluster_id', s.cluster_id, 'reporter_cites', s.reporter_cites,
                      'caption', s.case_name, 'precedential', s.precedential,
                      'family_names', s.caption_family_names,
                      'length', (SELECT max(sc.char_end) FROM public.chunks AS sc
                                 WHERE sc.doc_id = s.doc_id AND sc.pipeline = c.pipeline)))
                  FROM public.documents AS d
                  JOIN public.opinions AS s
                    ON s.court = o.court AND s.decided_date = o.decided_date
                    AND regexp_replace(COALESCE(s.docket, ''), '[^0-9]', '', 'g')
                      = regexp_replace(COALESCE(o.docket, ''), '[^0-9]', '', 'g')
                  JOIN public.documents AS sd ON sd.doc_id = s.doc_id
                    AND sd.source = d.source AND sd.source_snapshot = d.source_snapshot AND sd.status = 'ready'
                  WHERE d.doc_id = o.doc_id AND o.docket ~ '[0-9]'
                    AND NOT o.decided_date_is_approximate AND o.decided_date_contradicted IS NOT TRUE
                    AND NOT s.decided_date_is_approximate AND s.decided_date_contradicted IS NOT TRUE)"""
_PASSAGES_SQL: Final = f"""SELECT row_to_json(passage) FROM (
    SELECT c.chunk_id, c.doc_id, c.pipeline, c.char_start, c.char_end, c.content_hash,
        (SELECT json_build_object(
             'reporter_cites', o.reporter_cites, 'docket', o.docket, 'caption', o.case_name,
             'cluster_id', o.cluster_id, 'siblings', COALESCE(
                 {_SIBLINGS_SQL},
                 '[]'::json))
         FROM public.opinions AS o WHERE o.doc_id = c.doc_id) AS opinion,
        COALESCE(
            (SELECT json_agg(
                 json_build_object('label', a.label, 'char_start', a.char_start,
                                   'char_end', a.char_end, 'scheme', a.attrs ->> 'scheme')
                 ORDER BY a.char_start, a.attrs ->> 'scheme')
             FROM public.anchors AS a
             WHERE a.doc_id = c.doc_id AND a.pipeline = c.pipeline AND a.kind = 'reporter_page'
               AND a.char_start < c.char_end AND c.char_start < a.char_end),
            '[]'::json
        ) AS pages
    FROM public.chunks AS c
    WHERE c.chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY c.chunk_id
) AS passage;"""
_DISPLAYED_CHUNKS_SQL: Final = f"""SELECT row_to_json(chunk) FROM (
    SELECT c.chunk_id, c.section_type,
        CASE WHEN o.doc_id IS NULL THEN NULL ELSE json_build_object(
            'cluster_id', o.cluster_id, 'court', o.court,
            'docket', o.docket, 'reporter_cites', o.reporter_cites
        ) END AS opinion,
        COALESCE({_SIBLINGS_SQL}, '[]'::json) AS siblings
    FROM public.chunks AS c
    LEFT JOIN public.opinions AS o ON o.doc_id = c.doc_id
    WHERE c.chunk_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    ORDER BY c.chunk_id
) AS chunk;"""
_LISTED_CLUSTERS_SQL: Final = """SELECT row_to_json(cluster) FROM (
    SELECT t.cluster_id
    FROM public.cluster_treatment AS t
    WHERE t.gen_id = :'v_name'
      AND t.cluster_id IN (
          SELECT value::bigint FROM jsonb_array_elements_text(:'v_ids'::jsonb) AS ids(value)
      )
      AND EXISTS (
          SELECT 1 FROM jsonb_array_elements(t.signals) AS signals(signal)
          WHERE signal ->> 'source' = 'list'
      )
    ORDER BY t.cluster_id
) AS cluster;"""
_CLUSTER_STATES_SQL: Final = """SELECT row_to_json(cluster) FROM (
    SELECT t.cluster_id, t.state
    FROM public.cluster_treatment AS t
    WHERE t.gen_id = :'v_name'
      AND t.cluster_id IN (
          SELECT value::bigint FROM jsonb_array_elements_text(:'v_ids'::jsonb) AS ids(value)
      )
    ORDER BY t.cluster_id
) AS cluster;"""
_TURN_SQL: Final = """WITH matching AS (
    SELECT outcome, gate_report IS NULL AS report_is_null,
        CASE WHEN gate_report IS NOT NULL
             THEN COALESCE(gate_report #> '{hold,paraphrase_pincite}', '"off"'::jsonb) END AS arm,
        CASE WHEN jsonb_typeof(gate_report -> 'citations') = 'object'
             THEN gate_report -> 'citations' END AS citations
    FROM public.turn_log
    WHERE message_id = :'v_message_id' AND source = 'eval' AND at >= :'v_started'::timestamptz
    LIMIT 2
), counts AS (
    SELECT outcome, report_is_null, arm,
        citations -> 'full' AS full_count,
        citations -> 'short' AS short_count,
        CASE WHEN jsonb_typeof(citations -> 'pincites') = 'object'
             THEN COALESCE(citations #> '{pincites,pinned}', '0'::jsonb) END AS pinned_count,
        CASE WHEN jsonb_typeof(citations -> 'pincites') = 'object'
             THEN COALESCE(citations #> '{pincites,ranged}', '0'::jsonb) END AS ranged_count,
        citations -> 'unpinciteable_lines' AS unpinciteable_count,
        CASE WHEN jsonb_typeof(citations -> 'pincite_basis') = 'object'
             THEN COALESCE(citations #> '{pincite_basis,span}', '0'::jsonb) END AS span_count,
        CASE WHEN jsonb_typeof(citations -> 'pincite_basis') = 'object'
             THEN COALESCE(citations #> '{pincite_basis,passage}', '0'::jsonb) END AS passage_count,
        citations -> 'sections' AS sections,
        citations -> 'pincite_hits' AS pincite_hits
    FROM matching
)
SELECT row_to_json(turn_row) FROM (
    SELECT outcome, report_is_null,
        CASE WHEN jsonb_typeof(full_count) = 'number' THEN full_count END AS "full",
        CASE WHEN jsonb_typeof(short_count) = 'number' THEN short_count END AS short,
        CASE WHEN jsonb_typeof(pinned_count) = 'number' THEN pinned_count END AS pinned,
        CASE WHEN jsonb_typeof(ranged_count) = 'number' THEN ranged_count END AS ranged,
        CASE WHEN jsonb_typeof(unpinciteable_count) = 'number' THEN unpinciteable_count END AS unpinciteable_lines,
        CASE WHEN arm IN ('"off"'::jsonb, '"on"'::jsonb) THEN arm END AS paraphrase_pincite,
        CASE WHEN jsonb_typeof(span_count) = 'number' THEN span_count END AS span,
        CASE WHEN jsonb_typeof(passage_count) = 'number' THEN passage_count END AS passage,
        CASE WHEN jsonb_typeof(sections) = 'object' THEN sections END AS sections,
        CASE WHEN jsonb_typeof(pincite_hits) = 'array' THEN (
            SELECT COALESCE(jsonb_agg(
                jsonb_build_object('number', hit -> 'number', 'chunk_id', hit -> 'chunk_id') ORDER BY ordinal
            ), '[]'::jsonb)
            FROM jsonb_array_elements(pincite_hits) WITH ORDINALITY AS hits(hit, ordinal)
        ) END AS displayed_hits
    FROM counts
) AS turn_row;"""
_FIRST_TEXT_SQL: Final = """SELECT row_to_json(turn_row) FROM (
    SELECT message_id, timings_ms -> 'first_text' AS first_text
    FROM public.turn_log
    WHERE message_id IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
      AND source = 'eval' AND at >= :'v_started'::timestamptz
    ORDER BY message_id
) AS turn_row;"""


@dataclass(frozen=True, slots=True)
class TurnRow:
    """The recorded outcome and optional citation facts of a completed turn."""

    outcome: EndWord
    report: answer_gates.ReportCounts | None
    sections: Mapping[str, int] | None = None
    displayed_hits: tuple[report_readings.DisplayedHit, ...] = ()


@dataclass(frozen=True, slots=True)
class DisplayedChunkRow:
    """A displayed chunk's section type, opinion facts, and case membership."""

    section_type: str
    opinion: pool_coordinates.DecisionFacts | None
    rendered_cluster_id: int | None
    cluster_ids: tuple[int, ...]


def _family_names(value: object) -> tuple[str | None, str | None] | None:
    """Read the caption's two sides' family names, which a cluster's rows must agree on to join a case."""

    if value is None:
        return None
    if isinstance(value, list) and len(value) == 2:
        first, second = value
        if (first is not None or second is not None) and all(
            name is None or (isinstance(name, str) and name.strip()) for name in (first, second)
        ):
            return first, second
    raise ValueError("invalid caption family names")


def _sibling_rows(rows: object) -> list[answer_gates.CaseSibling] | None:
    if not isinstance(rows, list):
        return None
    siblings: list[answer_gates.CaseSibling] = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {
            "cluster_id", "reporter_cites", "caption", "precedential", "family_names", "length",
        }:
            return None
        cluster, cites, caption, status = row["cluster_id"], row["reporter_cites"], row["caption"], row["precedential"]
        length = row["length"]
        try:
            family_names = _family_names(row["family_names"])
        except ValueError:
            return None
        if (
            not _is_cluster_id(cluster)
            or not isinstance(cites, list) or not all(isinstance(cite, str) and cite.strip() for cite in cites)
            or (caption is not None and not isinstance(caption, str))
            or not isinstance(status, str) or status not in PRECEDENTIAL_VALUES
            or (length is not None and (type(length) is not int or length <= 0))
        ):
            return None
        siblings.append(answer_gates.CaseSibling(cluster, tuple(cites), caption, status, length, family_names))
    return siblings


def _opinion_row(row: object) -> answer_gates.OpinionFacts | None:
    if not isinstance(row, dict) or row.keys() != {"reporter_cites", "docket", "caption", "cluster_id", "siblings"}:
        return None
    cites, docket, caption = row["reporter_cites"], row["docket"], row["caption"]
    cluster = row["cluster_id"]
    if (
        not isinstance(cites, list) or not all(isinstance(cite, str) and cite.strip() for cite in cites)
        or (docket is not None and not isinstance(docket, str))
        or (caption is not None and not isinstance(caption, str))
        or not _is_cluster_id(cluster)
    ):
        return None
    siblings = _sibling_rows(row["siblings"])
    if siblings is None:
        return None
    opinion = answer_gates.OpinionFacts(tuple(cites), docket, caption if caption and caption.strip() else None)
    case = answer_gates.opinion_case(opinion, cluster, siblings)
    if (rendered := case.rendered_sibling) is not None:
        return replace(
            opinion, case_cites=rendered.reporter_cites, case_caption=rendered.caption, rendered_elsewhere=True,
        )
    return opinion


def _page_rows(rows: object, chunk_start: int, chunk_end: int) -> tuple[answer_gates.PageRow, ...] | None:
    if not isinstance(rows, list):
        return None
    pages: list[answer_gates.PageRow] = []
    seen: set[tuple[str, int]] = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"label", "char_start", "char_end", "scheme"}:
            return None
        label, start, end, scheme = row["label"], row["char_start"], row["char_end"], row["scheme"]
        if (
            not isinstance(label, str) or not label or not isinstance(scheme, str)
            or type(start) is not int or type(end) is not int or not 0 <= start < end
            or not (start < chunk_end and chunk_start < end) or (scheme, start) in seen
        ):
            return None
        seen.add((scheme, start))
        pages.append(answer_gates.PageRow(label, start, end, scheme))
    return tuple(pages)


def _chunk_row(row: dict[str, object]) -> tuple[str, answer_gates.ChunkFacts] | None:
    if row.keys() != {"chunk_id", "doc_id", "pipeline", "char_start", "char_end", "content_hash", "opinion", "pages"}:
        return None
    chunk_id, doc_id, pipeline = row["chunk_id"], row["doc_id"], row["pipeline"]
    start, end, content_hash = row["char_start"], row["char_end"], row["content_hash"]
    if (
        not isinstance(chunk_id, str) or DIGEST_PATTERN.fullmatch(chunk_id) is None
        or not isinstance(doc_id, str) or DIGEST_PATTERN.fullmatch(doc_id) is None
        or not isinstance(pipeline, str) or _PIPELINE_PATTERN.fullmatch(pipeline) is None
        or type(start) is not int or type(end) is not int or not 0 <= start < end
        or not isinstance(content_hash, str) or DIGEST_PATTERN.fullmatch(content_hash) is None
    ):
        return None
    opinion = None
    if row["opinion"] is not None:
        opinion = _opinion_row(row["opinion"])
        if opinion is None:
            return None
    pages = _page_rows(row["pages"], start, end)
    if pages is None:
        return None
    return chunk_id, answer_gates.ChunkFacts(doc_id, pipeline, start, end, content_hash, opinion, pages)


def read_passages(chunk_ids: Iterable[str], context: RunContext) -> dict[str, answer_gates.ChunkFacts] | Problem:
    """Read passage facts by chunk id from the production record."""

    return record.read_keyed_rows(
        context.host, context.production_dir, set(chunk_ids),
        label="answer passage", statement=_PASSAGES_SQL, parse=_chunk_row,
    )


def _displayed_chunk_row(row: dict[str, object]) -> tuple[str, DisplayedChunkRow] | None:
    if row.keys() != {"chunk_id", "section_type", "opinion", "siblings"}:
        return None
    chunk_id, section_type, opinion_row = row["chunk_id"], row["section_type"], row["opinion"]
    if (
        not isinstance(chunk_id, str) or DIGEST_PATTERN.fullmatch(chunk_id) is None
        or not isinstance(section_type, str) or section_type not in _SECTION_WORDS
    ):
        return None
    siblings = _sibling_rows(row["siblings"])
    if siblings is None:
        return None
    opinion = None
    rendered_cluster_id = None
    cluster_ids: tuple[int, ...] = ()
    if opinion_row is not None:
        opinion = pool_coordinates.decision_facts(opinion_row)
        if opinion is None:
            return None
        facts = answer_gates.OpinionFacts(opinion.reporter_cites, opinion.docket)
        case = answer_gates.opinion_case(facts, opinion.cluster_id, siblings)
        rendered_cluster_id = case.rendered_cluster_id
        cluster_ids = case.cluster_ids
    elif siblings:
        return None
    return chunk_id, DisplayedChunkRow(section_type, opinion, rendered_cluster_id, cluster_ids)


def read_displayed_chunks(chunk_ids: Iterable[str], context: RunContext) -> dict[str, DisplayedChunkRow] | Problem:
    """Read displayed chunk facts in bounded batches from the production record."""

    return record.read_keyed_rows(
        context.host, context.production_dir, set(chunk_ids), label="displayed chunk",
        statement=_DISPLAYED_CHUNKS_SQL, parse=_displayed_chunk_row, batch_size=pool_coordinates.BATCH_SIZE,
    )


def _is_cluster_id(value: object) -> TypeGuard[int]:
    # Cluster ids are positive PostgreSQL bigint values.
    return type(value) is int and 0 < value < 2**63


def _listed_cluster_row(row: dict[str, object]) -> tuple[str, int] | None:
    cluster_id = row.get("cluster_id")
    if row.keys() != {"cluster_id"} or not _is_cluster_id(cluster_id):
        return None
    return str(cluster_id), cluster_id


def read_listed_clusters(name: str, cluster_ids: set[int], context: RunContext) -> frozenset[int] | Problem:
    """Find requested clusters with a known-overruled signal on the turns stack."""

    directory = context.turns_dir
    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("listed cluster read has an invalid generation name", record.reader_logs_fix(directory))
    if not all(_is_cluster_id(cluster_id) for cluster_id in cluster_ids):
        return Problem("listed cluster read has an invalid cluster id", record.reader_logs_fix(directory))
    rows = record.read_keyed_rows(
        context.host, directory, {str(cluster_id) for cluster_id in cluster_ids}, label="listed cluster",
        statement=_LISTED_CLUSTERS_SQL, parse=_listed_cluster_row, header=bind("v_name", name),
        batch_size=pool_coordinates.BATCH_SIZE,
    )
    return rows if isinstance(rows, Problem) else frozenset(rows.values())


def _cluster_state_row(row: dict[str, object]) -> tuple[str, str] | None:
    if row.keys() != {"cluster_id", "state"}:
        return None
    cluster_id, state = row["cluster_id"], row["state"]
    if not _is_cluster_id(cluster_id) or not isinstance(state, str) or state not in ("negative", "caution"):
        return None
    return str(cluster_id), state


def read_cluster_states(name: str, cluster_ids: set[int], context: RunContext) -> dict[int, str] | Problem:
    """Read requested clusters' flagged states on the turns stack."""

    directory = context.turns_dir
    if re.fullmatch(GENERATION_PATTERN, name) is None:
        return Problem("cluster state read has an invalid generation name", record.reader_logs_fix(directory))
    if not all(_is_cluster_id(cluster_id) for cluster_id in cluster_ids):
        return Problem("cluster state read has an invalid cluster id", record.reader_logs_fix(directory))
    rows = record.read_keyed_rows(
        context.host, directory, {str(cluster_id) for cluster_id in cluster_ids}, label="cluster state",
        statement=_CLUSTER_STATES_SQL, parse=_cluster_state_row, header=bind("v_name", name),
        batch_size=pool_coordinates.BATCH_SIZE,
    )
    return rows if isinstance(rows, Problem) else {int(cluster_id): state for cluster_id, state in rows.items()}


def _displayed_hit_rows(rows: object) -> tuple[report_readings.DisplayedHit, ...] | None:
    if not isinstance(rows, list):
        return None
    hits: list[report_readings.DisplayedHit] = []
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"number", "chunk_id"}:
            return None
        number, chunk_id = row["number"], bounded_id(row["chunk_id"])
        if type(number) is not int or number <= 0 or number in seen or chunk_id is None:
            return None
        seen.add(number)
        hits.append(report_readings.DisplayedHit(number, chunk_id))
    return tuple(hits)


def _turn_row(row: dict[str, object]) -> TurnRow | None:
    count_keys = ("full", "short", "pinned", "ranged", "unpinciteable_lines", "span", "passage")
    if row.keys() != {"outcome", "report_is_null", *count_keys, "paraphrase_pincite", "sections", "displayed_hits"}:
        return None
    outcome, report_is_null = row["outcome"], row["report_is_null"]
    if outcome not in _END_WORDS or type(report_is_null) is not bool:
        return None
    end = cast(EndWord, outcome)
    values = tuple(row[key] for key in count_keys)
    arm = row["paraphrase_pincite"]
    sections, hits = row["sections"], row["displayed_hits"]
    if report_is_null:
        return TurnRow(end, None) if all(value is None for value in (*values, arm, sections, hits)) else None
    if (
        arm not in ("off", "on")
        or not all(type(value) is int and value >= 0 for value in values)
        or not isinstance(sections, dict)
        or not all(section in _SECTION_WORDS and type(count) is int and count >= 0 for section, count in sections.items())
    ):
        return None
    displayed_hits = _displayed_hit_rows(hits)
    if displayed_hits is None:
        return None
    full, short, pinned, ranged, lines, span, passage = cast(tuple[int, int, int, int, int, int, int], values)
    report = answer_gates.ReportCounts(
        full, short, pinned, ranged, lines, paraphrase_pincite=arm, span=span, passage=passage,
    )
    return TurnRow(end, report, sections, displayed_hits)


def read_turn(
    message_id: str, context: RunContext, *,
    wait: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
) -> TurnRow | Problem | None:
    """Poll for one bounded eval turn row. Return None when the wait expires."""

    directory = context.turns_dir
    started = context.started
    if started is None or started.utcoffset() is None:
        return Problem("answer turn read requires a run start with a time zone", record.reader_logs_fix(directory))
    if bounded_id(message_id) is None:
        return Problem("answer turn read has an invalid message id", record.reader_logs_fix(directory))
    sql = "\n".join((bind("v_message_id", message_id), bind("v_started", started.isoformat()), _TURN_SQL, ""))
    deadline = monotonic() + WAIT_SECONDS
    while deadline - monotonic() > 0:
        # Each read keeps the whole bound, so the deadline never cuts a healthy read short.
        rows = record.read_json_rows(context.host, directory, sql, label="answer turn", parse=_turn_row, timeout=WAIT_SECONDS)
        if isinstance(rows, Problem):
            return rows
        if len(rows) == 1:
            return rows[0]
        if rows:
            return Problem("answer turn row is invalid", record.reader_logs_fix(directory))
        if (remaining := deadline - monotonic()) > 0:
            wait(min(POLL_SECONDS, remaining))
    return None


def _first_text_row(row: dict[str, object]) -> tuple[str, float | None] | None:
    message_id = bounded_id(row.get("message_id"))
    if message_id is None or row.keys() - {"message_id", "first_text"}:
        return None
    value = row.get("first_text")
    if value is None:
        return message_id, None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        milliseconds = float(value)
    except OverflowError:
        return None
    return (message_id, milliseconds) if isfinite(milliseconds) and milliseconds >= 0 else None


def read_first_text(
    host: Host, rendered_dir: PathLike, message_ids: Iterable[str], started: datetime,
) -> dict[str, float | None] | Problem:
    """Read first-text milliseconds for finished eval turns at or after the run's start.

    The stack's record is read in bounded batches without polling. Each
    requested id appears once, with None for a missing row or measurement.
    Duplicate or unrequested result ids and invalid measurements refuse the read.
    """

    if started.utcoffset() is None:
        return Problem("first-text read requires a run start with a time zone", record.reader_logs_fix(rendered_dir))
    ids = set(message_ids)
    if any(bounded_id(message_id) is None for message_id in ids):
        return Problem("first-text read has an invalid message id", record.reader_logs_fix(rendered_dir))
    rows = record.read_keyed_rows(
        host, rendered_dir, ids, label="first-text", statement=_FIRST_TEXT_SQL, parse=_first_text_row,
        header=bind("v_started", started.isoformat()), batch_size=pool_coordinates.BATCH_SIZE,
    )
    if isinstance(rows, Problem):
        return rows
    return {message_id: rows.get(message_id) for message_id in sorted(ids)}
