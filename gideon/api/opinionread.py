"""Read ready case law and verify the cited span before marking it in the whole opinion."""

import asyncio
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.host.cas import get
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.turn import citation, opinions, tier
from gideon.turn.canonical import CANONICAL_TIMEOUT_SECONDS
from gideon.turn.generation import TURN_COLLECTION, Connect
from gideon.turn.scope import CourtFile
from gideon.turn.states import State, TurnFailure

_CHUNK_SQL: Final = (
    "SELECT c.chunk_id, c.doc_id, c.pipeline, c.section_id, c.section_type, "
    "c.char_start, c.char_end, c.content_hash, d.canonical_text_sha256 "
    "FROM public.chunks AS c JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "WHERE c.chunk_id = %s AND d.profile = 'caselaw' AND d.status = 'ready'"
)


@dataclass(frozen=True, slots=True)
class Opinion:
    """The whole text and the character offsets of its verified passage."""

    citation: str = field(repr=False)
    text: str = field(repr=False)
    start: int
    end: int


class OpinionReadFailure(Exception):
    """Carry only a failure state because driver diagnostics can include document text."""

    def __init__(self, state: Literal["unavailable", "invalid", "timeout"]) -> None:
        super().__init__(state)
        self.state = state


@dataclass(frozen=True, slots=True, repr=False)
class _Chunk:
    chunk_id: str
    doc_id: str
    pipeline: str
    section_id: str
    section_type: str
    start: int
    end: int
    content_hash: str
    canonical_hash: str


def _chunk(rows: list[tuple[object, ...]], passage_id: str) -> _Chunk | None:
    if not rows:
        return None
    if len(rows) != 1 or not isinstance(rows[0], tuple) or len(rows[0]) != 9:
        raise OpinionReadFailure("invalid")
    chunk_id, doc_id, pipeline, section_id, section_type, start, end, content_hash, canonical_hash = rows[0]
    if not (
        isinstance(chunk_id, str) and chunk_id == passage_id
        and isinstance(doc_id, str) and doc_id
        and isinstance(pipeline, str) and pipeline
        and isinstance(section_id, str) and section_id
        and isinstance(section_type, str) and section_type in citation.SECTION_LABELS
        and type(start) is int and type(end) is int and 0 <= start < end
        and isinstance(content_hash, str) and isinstance(canonical_hash, str)
    ):
        raise OpinionReadFailure("invalid")
    return _Chunk(chunk_id, doc_id, pipeline, section_id, section_type, start, end, content_hash, canonical_hash)


def _read_text(chunk: _Chunk, cas_root: Path) -> str:
    data = get(RealHost(), chunk.canonical_hash, root=cas_root)
    if isinstance(data, Problem):
        raise OpinionReadFailure("unavailable")
    text = data.decode("utf-8")
    if chunk.end > len(text) or sha256(text[chunk.start:chunk.end].encode()).hexdigest() != chunk.content_hash:
        raise OpinionReadFailure("invalid")
    return text


def _citation(
    chunk: _Chunk, evidence: opinions.EvidenceRecord, court_file: CourtFile, jurisdiction: tier.Jurisdiction,
) -> str:
    header = evidence.headers[chunk.doc_id]
    case = evidence.cases[chunk.doc_id]
    parent_type, parent_author, parent_form = evidence.footnote_parent(chunk.section_id)
    hit = citation.CitationHit(
        number=1, chunk_id=chunk.chunk_id, doc_id=chunk.doc_id, case_name=case.case_name,
        reporter_cites=case.reporter_cites, docket=header.docket,
        court_form=court_file.find_citation_form(header.court_id), decided_date=header.decided_date,
        section_type=chunk.section_type, footnote_label=evidence.footnote_labels.get(chunk.section_id),
        section_author=evidence.section_author(chunk.doc_id, chunk.section_id, chunk.section_type),
        section_form=evidence.section_form(chunk.section_id, chunk.section_type),
        parent_section_type=parent_type, parent_section_author=parent_author, parent_section_form=parent_form,
        en_banc=header.en_banc,
        authority_tier=tier.authority_tier(TURN_COLLECTION, header.court_id, case.precedential, jurisdiction),
        precedential=case.precedential, case_key=case.case_key, family_names=case.family_names,
    )
    return citation.build_citation_parts(hit).bare


async def _read_passage(
    record: RecordCoordinates, cas_root: Path, passage_id: str, connect: Connect, timeout: float,
) -> tuple[_Chunk, str] | None:
    connection: AsyncConnection[tuple[object, ...]] | None = None

    async def read_record_and_store() -> tuple[_Chunk, str] | None:
        nonlocal connection
        password = record.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise OpinionReadFailure("unavailable")
        connection = await connect(
            host=record.host, port=record.port, dbname=record.database_name,
            user=record.role, password=password, autocommit=True,
        )
        async with connection.cursor() as cursor:
            await cursor.execute(_CHUNK_SQL, (passage_id,))
            chunk = _chunk(await cursor.fetchall(), passage_id)
        if chunk is None:
            return None
        return chunk, await asyncio.to_thread(_read_text, chunk, cas_root)

    task = asyncio.create_task(read_record_and_store())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise OpinionReadFailure("timeout")
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        # Closing the socket first releases a stalled driver even when the browser disconnects.
        with anyio.CancelScope(shield=True):
            try:
                if connection is not None:
                    await connection.close()
            finally:
                await asyncio.gather(task, return_exceptions=True)


async def read_opinion(
    record: RecordCoordinates, cas_root: Path, court_file: CourtFile, jurisdiction: tier.Jurisdiction,
    passage_id: str, *, connect: Connect = AsyncConnection.connect, timeout: float = CANONICAL_TIMEOUT_SECONDS,
    opinions_timeout: float = opinions.OPINIONS_TIMEOUT_SECONDS,
) -> Opinion | None:
    """Return None when the record holds no ready case-law passage at this address."""
    try:
        passage = await _read_passage(record, cas_root, passage_id, connect, timeout)
        if passage is None:
            return None
        chunk, text = passage
        sections = (chunk.section_id,) if chunk.section_type in opinions.SECTION_READ_TYPES else ()
        evidence = await opinions.read_opinions(
            record, (chunk.doc_id,), sections, pipeline=chunk.pipeline, connect=connect, timeout=opinions_timeout,
        )
        return Opinion(_citation(chunk, evidence, court_file, jurisdiction), text, chunk.start, chunk.end)
    except TurnFailure as failure:
        if failure.state is State.RETRIEVAL_TIMEOUT:
            raise OpinionReadFailure("timeout") from None
        if failure.state is State.RECORD_REPLY_INVALID:
            raise OpinionReadFailure("invalid") from None
        raise OpinionReadFailure("unavailable") from None
    except (DataError, UnicodeDecodeError, KeyError):
        raise OpinionReadFailure("invalid") from None
    except (Error, OSError, ValueError):
        raise OpinionReadFailure("unavailable") from None
