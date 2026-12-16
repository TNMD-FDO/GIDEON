"""Read opinion headers, case facts, and section metadata for a turn from the corpus record."""

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, AsyncCursor, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.citation import NAMED_SECTIONS, select_reporter_cite
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure
from gideon.turn.tier import PRECEDENTIAL_VALUES

# exempt: a starting bound, corrected by the opinions timing.
OPINIONS_TIMEOUT_SECONDS: Final = 2.0
# Keep this vocabulary in step with gideon.worker.sections.TYPED_BY.
TYPED_BY: Final = ("row", "flag", "element", "line", "markup", "none")
SECTION_READ_TYPES: Final = frozenset({"footnote", *NAMED_SECTIONS})
_OPINIONS_SQL: Final = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate, docket, precedential, "
    "reporter_cites, cluster_id, author, en_banc, decided_date_contradicted "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)
_SIBLINGS_SQL: Final = (
    "SELECT o.doc_id, s.cluster_id, s.case_name, s.precedential, s.reporter_cites "
    "FROM public.opinions AS o "
    "JOIN public.documents AS d ON d.doc_id = o.doc_id "
    "JOIN public.opinions AS s ON s.court = o.court AND s.docket = o.docket AND s.decided_date = o.decided_date "
    "JOIN public.documents AS sd ON sd.doc_id = s.doc_id "
    "AND sd.source = d.source AND sd.source_snapshot = d.source_snapshot AND sd.status = 'ready' "
    "WHERE o.doc_id = ANY(%s) "
    "AND NOT o.decided_date_is_approximate AND o.decided_date_contradicted IS NOT TRUE "
    "AND NOT s.decided_date_is_approximate AND s.decided_date_contradicted IS NOT TRUE"
)
_SECTIONS_SQL: Final = (
    "SELECT s.section_id, s.label, s.typed_by, sa.author FROM public.sections AS s "
    "LEFT JOIN public.section_authors AS sa ON sa.section_id = s.section_id AND sa.pipeline = s.pipeline "
    "WHERE s.section_id = ANY(%s)"
)


@dataclass(frozen=True, slots=True)
class OpinionHeader:
    """One opinion's recorded attribution and citation facts."""

    case_name: str | None = field(repr=False)
    court_id: str
    year: int | None
    docket: str | None = field(repr=False)
    precedential: str
    reporter_cites: tuple[str, ...] = field(repr=False)
    decided_date: date | None = field(repr=False)
    cluster_id: int
    author: str | None = field(repr=False)
    en_banc: bool | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class CaseFacts:
    """The cluster and citation facts used for an opinion's case."""

    case_key: str
    cluster_id: int
    case_name: str | None = field(repr=False)
    precedential: str
    reporter_cites: tuple[str, ...] = field(repr=False)
    borrowed: bool


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    """Opinion headers and cases by document id, section metadata by section id."""

    headers: Mapping[str, OpinionHeader]
    footnote_labels: Mapping[str, str | None] = field(repr=False)
    typed_by: Mapping[str, str]
    section_authors: Mapping[str, str] = field(repr=False)
    cases: Mapping[str, CaseFacts]

    def section_author(self, doc_id: str, section_id: str, section_type: str) -> str | None:
        """Return the author kept for a separate writing's section."""

        if section_type in NAMED_SECTIONS and self.typed_by.get(section_id) in ("row", "line"):
            return self.section_authors.get(section_id)
        return None


def _headers(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, OpinionHeader]:
    headers: dict[str, OpinionHeader] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 12:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        (
            doc_id, case_name, court_id, decided_date, approximate, docket,
            precedential, reporter_cites, cluster_id, author, en_banc, contradicted,
        ) = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in headers
            and (case_name is None or isinstance(case_name, str))
            and isinstance(court_id, str) and court_id.strip()
            and type(decided_date) is date
            and isinstance(approximate, bool)
            and (docket is None or isinstance(docket, str))
            and isinstance(precedential, str) and precedential in PRECEDENTIAL_VALUES
            and isinstance(reporter_cites, list)
            and all(isinstance(cite, str) and cite.strip() for cite in reporter_cites)
            and type(cluster_id) is int
            and (author is None or isinstance(author, str))
            and (en_banc is None or isinstance(en_banc, bool))
            and (contradicted is None or isinstance(contradicted, bool))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        omit_date = approximate or contradicted
        headers[doc_id] = OpinionHeader(
            case_name=case_name or None, court_id=court_id, year=None if omit_date else decided_date.year,
            docket=docket, precedential=precedential, reporter_cites=tuple(reporter_cites),
            decided_date=None if omit_date else decided_date, cluster_id=cluster_id,
            author=author if author and author.strip() else None,
            en_banc=en_banc,
        )
    if headers.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return headers


def _siblings(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, list[CaseFacts]]:
    siblings: dict[str, list[CaseFacts]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 5:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        doc_id, cluster_id, case_name, precedential, reporter_cites = row
        if not (
            isinstance(doc_id, str) and doc_id in requested
            and type(cluster_id) is int
            and (case_name is None or isinstance(case_name, str))
            and isinstance(precedential, str) and precedential in PRECEDENTIAL_VALUES
            and isinstance(reporter_cites, list)
            and all(isinstance(cite, str) and cite.strip() for cite in reporter_cites)
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        siblings[doc_id].append(
            CaseFacts(str(cluster_id), cluster_id, case_name or None, precedential, tuple(reporter_cites), True),
        )
    return siblings


def _cases(headers: Mapping[str, OpinionHeader], siblings: Mapping[str, list[CaseFacts]]) -> dict[str, CaseFacts]:
    cases = {
        doc_id: CaseFacts(
            str(header.cluster_id), header.cluster_id, header.case_name, header.precedential, header.reporter_cites, False,
        )
        for doc_id, header in headers.items()
    }
    for doc_id, candidates in siblings.items():
        clusters: dict[int, set[CaseFacts]] = defaultdict(set)
        for candidate in candidates:
            if candidate.cluster_id != headers[doc_id].cluster_id:
                clusters[candidate.cluster_id].add(candidate)
        cited = [
            facts for facts in clusters.values()
            if any(select_reporter_cite(row.reporter_cites) is not None for row in facts)
        ]
        if len(cited) == 1 and len(cited[0]) == 1:
            cases[doc_id] = next(iter(cited[0]))
    return cases


def _sections(
    rows: Sequence[tuple[object, ...]], requested: set[str],
) -> tuple[dict[str, str | None], dict[str, str], dict[str, str]]:
    labels: dict[str, str | None] = {}
    typed_by: dict[str, str] = {}
    authors: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 4:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        section_id, label, source, author = row
        if not (
            isinstance(section_id, str) and section_id in requested and section_id not in labels
            and (label is None or isinstance(label, str))
            and isinstance(source, str) and source in TYPED_BY
            and (author is None or isinstance(author, str))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        labels[section_id] = label
        typed_by[section_id] = source
        if author:
            authors[section_id] = author
    if labels.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return labels, typed_by, authors


async def _fetch_rows(cursor: AsyncCursor[tuple[object, ...]]) -> list[tuple[object, ...]]:
    try:
        return await cursor.fetchall()
    except DataError:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions") from None


async def read_opinions(
    record: RecordCoordinates, doc_ids: Iterable[str], section_ids: Iterable[str],
    *, connect: Connect = AsyncConnection.connect, timeout: float = OPINIONS_TIMEOUT_SECONDS,
) -> EvidenceRecord:
    """Read distinct opinions, their cases, and sections under one deadline."""

    ids = list(dict.fromkeys(doc_ids))
    distinct_section_ids = list(dict.fromkeys(section_ids))
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_rows() -> EvidenceRecord:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "opinions")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        labels: dict[str, str | None] = {}
        typed_by: dict[str, str] = {}
        authors: dict[str, str] = {}
        siblings: dict[str, list[CaseFacts]] = {}
        async with connection.cursor() as cursor:
            await cursor.execute(_OPINIONS_SQL, (ids,))
            headers = _headers(await _fetch_rows(cursor), set(ids))
            qualifying = [
                doc_id for doc_id in ids
                if (header := headers[doc_id]).decided_date is not None
                and header.docket and header.docket.strip()
                and select_reporter_cite(header.reporter_cites) is None
            ]
            if qualifying:
                await cursor.execute(_SIBLINGS_SQL, (qualifying,))
                siblings = _siblings(await _fetch_rows(cursor), set(qualifying))
            if distinct_section_ids:
                await cursor.execute(_SECTIONS_SQL, (distinct_section_ids,))
                labels, typed_by, authors = _sections(await _fetch_rows(cursor), set(distinct_section_ids))
        return EvidenceRecord(
            MappingProxyType(headers), MappingProxyType(labels), MappingProxyType(typed_by), MappingProxyType(authors),
            MappingProxyType(_cases(headers, siblings)),
        )

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "opinions")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "opinions") from None
    finally:
        if not task.done():
            task.cancel()
        # Close the socket before waiting for the driver, even on a caller disconnect.
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.close()
            finally:
                await asyncio.gather(task, return_exceptions=True)
