"""Map canonical document spans to rows and write them in committed transactions."""

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Final, Protocol

import psycopg

import gideon.host.cas
from gideon.casecite.found import FoundCitation
from gideon.extraction import grammar
from gideon.host.report import Problem
from gideon.host.sysio import RealHost

from . import chunker, citations, settings
from .pipeline import Pipeline
from .tokens import Counter

BEGIN_DOCUMENT_SQL: Final = (
    "INSERT INTO documents (doc_id, profile, source, source_snapshot, text_source, "
    "status, attempts, begun_at) VALUES (%s, %s, %s, %s, %s, 'processing', 1, %s)"
)
RETRY_SQL: Final = "UPDATE documents SET attempts = attempts + 1 WHERE doc_id = %s"
GIVE_BACK_SQL: Final = (
    "UPDATE documents SET attempts = GREATEST(attempts - 1, 0) WHERE doc_id = %s"
)
FINISH_FAILED_SQL: Final = (
    "UPDATE documents SET status = 'failed', failure_reason = %s, sha256 = %s, "
    "ingested_at = %s WHERE doc_id = %s"
)
SECTION_SQL: Final = (
    "INSERT INTO sections (section_id, doc_id, pipeline, ordinal, section_type, typed_by, "
    "char_start, char_end, label, ref_offset, parent_section_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
ANCHOR_SQL: Final = (
    "INSERT INTO anchors (anchor_id, doc_id, pipeline, kind, label, char_start, char_end, attrs) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)"
)
CITATION_SQL: Final = (
    "INSERT INTO citations (citation_id, doc_id, pipeline, ordinal, char_start, char_end, "
    "section_id, section_type, cite_type, cite_form, raw_cite, reporter_cite, "
    "pincite, key, to_cluster, pattern_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
CHUNK_SQL: Final = (
    "INSERT INTO chunks (chunk_id, doc_id, pipeline, ordinal, section_id, "
    "section_type, char_start, char_end, content_hash, token_count) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
READY_DOCUMENT_SQL: Final = (
    "UPDATE documents SET status = 'ready', sha256 = %s, canonical_text_sha256 = %s, "
    "ingested_at = %s, anchored_at = %s WHERE doc_id = %s"
)
DOCUMENT_WRITE_FAILURE_REASONS: Final = frozenset({
    "store", "database", "local", "citations", "chunker",
})

type JSONValue = None | bool | int | float | str | list[JSONValue] | Mapping[str, JSONValue]


class DocumentFailure(Exception):
    """A document writer refusal carrying a reason and an optional error class."""

    def __init__(self, reason: str, *, error: str | None = None) -> None:
        if reason not in DOCUMENT_WRITE_FAILURE_REASONS:
            raise ValueError("unknown document write failure reason")
        self.reason = reason
        self.error = error
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class NewDocument:
    """The state fixed when a document begins processing."""

    doc_id: str
    profile: str
    source: str
    source_snapshot: date
    text_source: str | None
    begun_at: datetime


@dataclass(frozen=True, slots=True)
class NewSection:
    """A document's typed text span ready for the record."""

    section_id: str
    doc_id: str
    ordinal: int
    section_type: str
    typed_by: str
    char_start: int
    char_end: int
    label: str | None
    ref_offset: int | None
    parent_section_id: str | None


@dataclass(frozen=True, slots=True)
class NewAnchor:
    """An immutable anchor row ready for the record."""

    anchor_id: str
    doc_id: str
    kind: str
    label: str
    char_start: int
    char_end: int
    attrs: Mapping[str, JSONValue]


class SectionSpan(Protocol):
    """The section fields supplied by a document profile."""

    @property
    def section_type(self) -> str: ...

    @property
    def typed_by(self) -> str: ...

    @property
    def char_start(self) -> int: ...

    @property
    def char_end(self) -> int: ...

    @property
    def label(self) -> str | None: ...

    @property
    def ref_offset(self) -> int | None: ...

    @property
    def parent(self) -> int | None: ...


class AnchorSpan(Protocol):
    """The anchor fields supplied by a document profile."""

    @property
    def kind(self) -> str: ...

    @property
    def label(self) -> str: ...

    @property
    def char_start(self) -> int: ...

    @property
    def char_end(self) -> int: ...

    @property
    def attrs(self) -> Mapping[str, JSONValue] | Iterable[tuple[str, JSONValue]]: ...


def section_id(doc_id: str, pipeline: str, start: int, end: int) -> str:
    return hashlib.sha256(f"{doc_id}\n{pipeline}\n{start}\n{end}".encode()).hexdigest()


def anchor_id(doc_id: str, pipeline: str, kind: str, scheme: str, start: int, end: int) -> str:
    return hashlib.sha256(f"{doc_id}\n{pipeline}\n{kind}\n{scheme}\n{start}\n{end}".encode()).hexdigest()


def section_rows(
    doc_id: str, pipeline: str, spans: Sequence[SectionSpan],
) -> tuple[NewSection, ...]:
    """Assign section ids and ordinals and resolve parent positions."""

    ids = tuple(section_id(doc_id, pipeline, section.char_start, section.char_end)
                for section in spans)
    return tuple(
        NewSection(
            ids[ordinal], doc_id, ordinal, section.section_type,
            section.typed_by, section.char_start, section.char_end,
            section.label, section.ref_offset,
            ids[section.parent] if section.parent is not None else None,
        )
        for ordinal, section in enumerate(spans)
    )


def anchor_rows(
    doc_id: str, pipeline: str, spans: Sequence[AnchorSpan],
) -> tuple[NewAnchor, ...]:
    """Assign anchor ids and copy the profile's attributes."""

    rows: list[NewAnchor] = []
    for item in spans:
        attrs = dict(item.attrs)
        scheme = attrs["scheme"]
        if not isinstance(scheme, str):
            raise ValueError("anchor scheme must be a string")
        rows.append(NewAnchor(
            anchor_id(doc_id, pipeline, item.kind, scheme, item.char_start, item.char_end),
            doc_id, item.kind, item.label, item.char_start, item.char_end, attrs,
        ))
    return tuple(rows)


def citation_rows(
    doc_id: str, pipeline: str, text: str, section_rows: tuple[NewSection, ...],
    find: Callable[[str], tuple[FoundCitation, ...]],
    resolve: citations.Resolver,
) -> tuple[citations.NewCitation, ...]:
    """Build citation rows over the whole canonical text."""

    try:
        return citations.edges(
            doc_id, pipeline, text, section_rows, find(text), grammar.extract(text), resolve,
        )
    except Exception as exc:  # a citation defect fails the job, filed by class.
        raise DocumentFailure("citations", error=type(exc).__name__) from exc


def chunk_rows(
    doc_id: str, pipeline: Pipeline, text: str,
    section_rows: tuple[NewSection, ...],
    citation_rows: tuple[citations.NewCitation, ...], count: Counter,
    *, protected: tuple[tuple[int, int], ...] = (),
) -> tuple[chunker.NewChunk, ...]:
    """Build chunks with no edge inside a citation or a protected text range."""

    try:
        spans = tuple((row.char_start, row.char_end) for row in citation_rows)
        return chunker.chunk(doc_id, pipeline, text, section_rows, spans + protected, count)
    except Exception as exc:  # a chunker defect fails the job, filed by class.
        raise DocumentFailure("chunker", error=type(exc).__name__) from exc


def put(host: RealHost, root: Path, text: str) -> str:
    """Store UTF-8 text and return its content hash."""

    stored = gideon.host.cas.put(host, text.encode("utf-8"), root=root)
    if isinstance(stored, Problem):
        # The store's problem may contain a path or supplied content.
        raise DocumentFailure("store")
    return stored


def section_statements(
    doc_id: str, pipeline: str, rows: tuple[NewSection, ...],
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    # The parent key is checked per row, and a footnote's parent may follow it.
    return tuple(
        (SECTION_SQL, (
            row.section_id, doc_id, pipeline, row.ordinal, row.section_type, row.typed_by,
            row.char_start, row.char_end, row.label, row.ref_offset,
            row.parent_section_id,
        ))
        for row in sorted(rows, key=lambda row: row.parent_section_id is not None)
    )


def anchor_statements(
    doc_id: str, pipeline: str, rows: tuple[NewAnchor, ...],
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    return tuple(
        (ANCHOR_SQL, (
            row.anchor_id, doc_id, pipeline, row.kind, row.label, row.char_start, row.char_end,
            json.dumps(dict(row.attrs), sort_keys=True),
        ))
        for row in rows
    )


def citation_statements(
    doc_id: str, pipeline: str, rows: tuple[citations.NewCitation, ...],
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    return tuple(
        (CITATION_SQL, (
            row.citation_id, doc_id, pipeline, row.ordinal, row.char_start, row.char_end,
            row.section_id, row.section_type, row.cite_type, row.cite_form,
            row.raw_cite, row.reporter_cite, row.pincite, row.key,
            row.to_cluster, row.pattern_id,
        ))
        for row in rows
    )


def chunk_statements(
    doc_id: str, rows: tuple[chunker.NewChunk, ...],
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    return tuple(
        (CHUNK_SQL, (
            row.chunk_id, doc_id, row.pipeline, row.ordinal, row.section_id,
            row.section_type, row.char_start, row.char_end, row.content_hash,
            row.token_count,
        ))
        for row in rows
    )


def ready_statements(
    doc_id: str, pipeline: str,
    sections: tuple[NewSection, ...], anchors: tuple[NewAnchor, ...],
    citation_rows: tuple[citations.NewCitation, ...], chunk_rows: tuple[chunker.NewChunk, ...],
    *, update: tuple[str, tuple[object, ...]],
    extra_statements: tuple[tuple[str, tuple[object, ...]], ...] = (),
    closing_statements: tuple[tuple[str, tuple[object, ...]], ...] = (),
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    """Compose a ready update, profile rows, chunks, and closing statements in order."""

    return (
        update,
        *section_statements(doc_id, pipeline, sections),
        *anchor_statements(doc_id, pipeline, anchors),
        *citation_statements(doc_id, pipeline, citation_rows),
        *extra_statements,
        *chunk_statements(doc_id, chunk_rows),
        *closing_statements,
    )


class PsycopgDocumentRecord:
    """Write document transitions and versioned rows in committed transactions."""

    def __init__(
        self, *, connect: Callable[..., Any] = psycopg.connect,
        worker_settings: settings.Settings | None = None,
    ) -> None:
        self._connect = connect
        self._settings = worker_settings
        self._connection: Any | None = None

    def _get_connection(self) -> Any:
        if self._connection is None:
            try:
                configuration = self._settings or settings.load_settings()
                self._connection = self._connect(
                    **settings.connection_kwargs(configuration), autocommit=False,
                )
            except psycopg.Error as exc:
                raise DocumentFailure("database", error=type(exc).__name__) from exc
            except settings.WorkerSettingsError as exc:
                raise DocumentFailure("local", error=type(exc).__name__) from exc
        return self._connection

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...],
        *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        connection = self._get_connection()
        try:
            with connection.cursor() as cursor:
                for statement, parameters in statements:
                    cursor.execute(statement, parameters)
                rows: list[tuple[Any, ...]] = cursor.fetchall() if read else []
            connection.commit()
            return rows
        except psycopg.Error as exc:
            with suppress(psycopg.Error):
                connection.rollback()
            raise DocumentFailure("database", error=type(exc).__name__) from exc

    def begin_document(
        self, document: NewDocument,
        *, extra_statements: tuple[tuple[str, tuple[object, ...]], ...] = (),
    ) -> None:
        """Insert a processing document and any profile rows in one transaction."""

        self._run((
            (BEGIN_DOCUMENT_SQL, (
                document.doc_id, document.profile, document.source,
                document.source_snapshot, document.text_source, document.begun_at,
            )),
            *extra_statements,
        ))

    def retry(self, doc_id: str) -> None:
        """Count one more parse attempt for a processing document."""

        self._run(((RETRY_SQL, (doc_id,)),))

    def give_back(self, doc_id: str) -> None:
        """Undo an attempt counted before a clean job-level refusal."""

        self._run(((GIVE_BACK_SQL, (doc_id,)),))

    def finish_document_ready(
        self, doc_id: str, pipeline: str, sha256: str, canonical_sha256: str, at: datetime,
        sections: tuple[NewSection, ...], anchors: tuple[NewAnchor, ...],
        chunk_rows: tuple[chunker.NewChunk, ...],
        *, citation_rows: tuple[citations.NewCitation, ...] = (),
        update: tuple[str, tuple[object, ...]] | None = None,
        extra_statements: tuple[tuple[str, tuple[object, ...]], ...] = (),
        closing_statements: tuple[tuple[str, tuple[object, ...]], ...] = (),
    ) -> None:
        """Commit a document's ready update and all its rows together."""

        if update is None:
            update = (READY_DOCUMENT_SQL, (sha256, canonical_sha256, at, at, doc_id))
        self._run(ready_statements(
            doc_id, pipeline, sections, anchors, citation_rows, chunk_rows,
            update=update, extra_statements=extra_statements, closing_statements=closing_statements,
        ))

    def finish_failed(
        self, doc_id: str, reason: str, at: datetime, sha256: str | None = None,
    ) -> None:
        """Finish an accounted-for document with a named failure."""

        self._run(((FINISH_FAILED_SQL, (reason, sha256, at, doc_id)),))

    def close(self) -> None:
        """Close the document writer's connection, if one was opened."""

        if self._connection is not None:
            try:
                self._connection.close()
            except psycopg.Error as exc:
                with suppress(psycopg.Error):
                    self._connection.rollback()
                raise DocumentFailure("database", error=type(exc).__name__) from exc
            finally:
                self._connection = None
