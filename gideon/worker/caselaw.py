"""Turn staged case-law opinions into durable rows and walks under one pipeline."""

import fcntl
import hashlib
import itertools
import logging
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Protocol

import psycopg

import gideon.host.cas
from gideon.casecite.found import FoundCitation
from gideon.host.report import Problem
from gideon.host.sysio import RealHost

from . import (
    agreement,
    anchors,
    captionnames,
    chunker,
    citations,
    documents,
    enbanc,
    fetch,
    opiniontext,
    sectionauthors,
    sectionforms,
    sections,
    staging,
    treatment,
    volumedates,
)
from .documents import ANCHOR_SQL as ANCHOR_SQL
from .documents import BEGIN_DOCUMENT_SQL as BEGIN_DOCUMENT_SQL
from .documents import CHUNK_SQL as CHUNK_SQL
from .documents import CITATION_SQL as CITATION_SQL
from .documents import FINISH_FAILED_SQL as FINISH_FAILED_SQL
from .documents import GIVE_BACK_SQL as GIVE_BACK_SQL
from .documents import RETRY_SQL as RETRY_SQL
from .documents import SECTION_SQL as SECTION_SQL
from .documents import NewAnchor as NewAnchor
from .documents import NewDocument as NewDocument
from .documents import NewSection as NewSection
from .pipeline import PIPELINES, VERSION_PATTERN, Pipeline, TokenizerPin
from .tokens import Counter, TokenizerProblem, load_counter

_section_id = documents.section_id
_anchor_id = documents.anchor_id
_section_statements = documents.section_statements
_anchor_statements = documents.anchor_statements
_citation_statements = documents.citation_statements
_chunk_statements = documents.chunk_statements

CASELAW_TASK: Final = "gideon.worker.tasks.caselaw"
CASELAW_QUEUE: Final = "caselaw"
CASELAW_FAILURE_NAME: Final = "caselaw-failed.json"
LOCK_SUFFIX: Final = ".caselaw.lock"
CASELAW_FAILURE_REASONS: Final = frozenset({
    "invalid", "missing-stage", "stage-mismatch", "malformed", "store",
    "missing-input", "input-mismatch",
    "database", "local", "busy", "segmenter", "anchors", "text-mismatch",
    "citations", "treatment", "tokenizer", "chunker", "pipeline",
})
DOCUMENT_FAILURE_REASONS: Final = frozenset({
    "no-text", "unparseable", "empty", "illegible", "interrupted",
})
PRECEDENTIAL_VALUES: Final = ("published", "unpublished", "unknown")
# exempt: the Federal Appendix's spellings as the snapshot writes them; it prints unpublished opinions alone.
_FEDERAL_APPENDIX: Final = frozenset({"F. App'x", "F. App’x", "Fed. Appx."})
# exempt: the Federal Reporter's series, where a circuit's published opinions are reported.
_FEDERAL_REPORTER: Final = frozenset({"F.2d", "F.3d", "F.4th"})
# exempt: the letter of a cluster's source naming the court's own copy, whose status upstream reads right.
_COURT_COPY: Final = "C"
# The separate opinion types, held equal to the segmenter's by test.
_SEPARATE_TYPES: Final = frozenset({"concurrence", "dissent", "concurrence_dissent"})
# exempt: two attempts are a starting value; only a stopped parse spends one.
MAX_ATTEMPTS: Final = 2
# exempt: the bound limits a queue argument and exceeds any one court's rows.
LIMIT_MAX: Final = 10_000_000
# exempt: the largest value the PostgreSQL integer column can hold.
_CITATION_COUNT_MAX: Final = 2_147_483_647
MODELS_ROOT: Final = Path("/data/models")

_DOCKET_COLUMNS: Final = ("id", "docket_number", "court_id")
_NAME_COLUMNS: Final = ("case_name", "case_name_full", "case_name_short")
_CLUSTER_COLUMNS: Final = (
    "id", "date_filed", "date_filed_is_approximate", "precedential_status", "source", "docket_id",
    *_NAME_COLUMNS, "judges", "other_dates", "headmatter", "citation_count",
)
_CASE_FACT_COLUMNS: Final = ("id", "docket_id", "scdb_id", *_NAME_COLUMNS)
_CITATION_COLUMNS: Final = ("cluster_id", "volume", "reporter", "page")
_OPINION_COLUMNS: Final = ("id", "cluster_id", "type", "per_curiam", "author_str", *opiniontext.TEXT_SOURCES)
_POSITIVE_INTEGER: Final = re.compile(r"[0-9]+")
_ISO_DATE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

PRESENT_SQL: Final = (
    "SELECT o.opinion_id, d.doc_id, d.status, d.attempts, d.text_source, "
    "d.sha256, d.canonical_text_sha256, "
    "EXISTS (SELECT 1 FROM sections WHERE doc_id = d.doc_id AND pipeline = %s) AS sectioned, "
    "d.anchored_at IS NOT NULL AS anchored, "
    "d.citations_parsed_at IS NOT NULL AS cited, "
    "d.treatment_pattern_set AS treated_under, d.treated_pipeline, "
    "EXISTS (SELECT 1 FROM chunks WHERE doc_id = d.doc_id AND pipeline = %s) AS chunked, "
    "o.case_name IS NOT NULL AS named, o.per_curiam IS NOT NULL AS flagged, "
    "o.author IS NOT NULL AS authored, o.en_banc IS NOT NULL AS en_banc_read, "
    "o.citation_count IS NOT NULL AS citation_count_read, "
    "o.caption_family_names IS NOT NULL AS caption_family_names_read, "
    "EXISTS (SELECT 1 FROM sections AS s WHERE s.doc_id = d.doc_id AND s.pipeline = %s "
    "AND s.typed_by IN ('row', 'line') AND s.section_type IN ('concurrence', 'dissent', 'concurrence_dissent') "
    "AND NOT EXISTS (SELECT 1 FROM section_authors AS sa "
    "WHERE sa.section_id = s.section_id AND sa.pipeline = s.pipeline)) AS section_authors_missing, "
    "EXISTS (SELECT 1 FROM sections AS s WHERE s.doc_id = d.doc_id AND s.pipeline = %s "
    "AND s.section_type IN ('concurrence', 'dissent', 'concurrence_dissent') "
    "AND NOT EXISTS (SELECT 1 FROM section_forms AS sf "
    "WHERE sf.section_id = s.section_id AND sf.pipeline = s.pipeline)) AS section_forms_missing, "
    "o.precedential "
    "FROM opinions AS o JOIN documents AS d ON d.doc_id = o.doc_id "
    "WHERE d.source = %s AND d.source_snapshot = %s AND o.court = %s"
)
BEGIN_OPINION_SQL: Final = (
    "INSERT INTO opinions (opinion_id, doc_id, court, cluster_id, docket, decided_date, "
    "decided_date_is_approximate, precedential, precedential_raw, reporter_cites, "
    "opinion_type, case_name, per_curiam, author, en_banc, citation_count, caption_family_names) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
NAME_SQL: Final = "UPDATE opinions SET case_name = %s WHERE doc_id = %s"
FLAG_SQL: Final = "UPDATE opinions SET per_curiam = %s WHERE doc_id = %s"
AUTHOR_SQL: Final = "UPDATE opinions SET author = %s WHERE doc_id = %s"
EN_BANC_SQL: Final = "UPDATE opinions SET en_banc = %s WHERE doc_id = %s"
CITATION_COUNT_SQL: Final = "UPDATE opinions SET citation_count = %s WHERE doc_id = %s AND citation_count IS NULL"
CAPTION_FAMILY_NAMES_SQL: Final = (
    "UPDATE opinions SET caption_family_names = %s WHERE doc_id = %s AND caption_family_names IS NULL"
)
PRECEDENTIAL_SQL: Final = "UPDATE opinions SET precedential = %s WHERE doc_id = %s"
READ_COURT_AUTHORS_SQL: Final = "SELECT DISTINCT author FROM opinions WHERE court = %s AND author <> ''"
READ_VOLUME_DATES_SQL: Final = (
    "SELECT o.doc_id, o.cluster_id, o.decided_date, o.reporter_cites, o.decided_date_contradicted "
    "FROM opinions AS o JOIN documents AS d ON d.doc_id = o.doc_id "
    "WHERE d.source = %s AND d.source_snapshot = %s AND o.court = %s"
)
WRITE_DATE_CONTRADICTIONS_SQL: Final = (
    "UPDATE opinions SET decided_date_contradicted = %s WHERE doc_id = ANY(%s)"
)
READ_AUTHORED_SECTION_IDS_SQL: Final = "SELECT section_id FROM section_authors WHERE doc_id = %s AND pipeline = %s"
READ_FORMED_SECTION_IDS_SQL: Final = "SELECT section_id FROM section_forms WHERE doc_id = %s AND pipeline = %s"
FINISH_READY_SQL: Final = (
    "UPDATE documents SET status = 'ready', sha256 = %s, canonical_text_sha256 = %s, "
    "ingested_at = %s, anchored_at = %s, citations_parsed_at = %s, "
    "treatment_pattern_set = %s, treated_at = %s, treated_pipeline = %s WHERE doc_id = %s"
)
SECTION_AUTHOR_SQL: Final = (
    "INSERT INTO section_authors (section_id, doc_id, pipeline, author, basis) VALUES (%s, %s, %s, %s, %s)"
)
SECTION_FORM_SQL: Final = (
    "INSERT INTO section_forms (section_id, doc_id, pipeline, form) VALUES (%s, %s, %s, %s)"
)
ANCHORED_SQL: Final = "UPDATE documents SET anchored_at = %s WHERE doc_id = %s"
READ_SECTIONS_SQL: Final = (
    "SELECT section_id, doc_id, ordinal, section_type, typed_by, char_start, "
    "char_end, label, ref_offset, parent_section_id FROM sections "
    "WHERE doc_id = %s AND pipeline = %s ORDER BY ordinal"
)
MARK_CITED_SQL: Final = (
    "UPDATE documents SET citations_parsed_at = %s WHERE doc_id = %s"
)
READ_CITATIONS_SQL: Final = (
    "SELECT citation_id, doc_id, ordinal, char_start, char_end, section_id, "
    "section_type, cite_type, cite_form, raw_cite, reporter_cite, pincite, "
    "key, to_cluster, pattern_id FROM citations WHERE doc_id = %s AND pipeline = %s ORDER BY ordinal"
)
PICK_SQL: Final = (
    "INSERT INTO citation_picks (citation_id, pipeline, doc_id, to_cluster, rule, picked_at) "
    "VALUES (%s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (citation_id, pipeline, rule) DO NOTHING"
)
SIGNAL_SQL: Final = (
    "INSERT INTO citation_signals (signal_id, citation_id, doc_id, pipeline, signal_source, "
    "pattern_set, treatment_signal, qualifier, effective_section, state, "
    "no_state_reason, char_start, char_end, found_at, actor_citation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (citation_id, signal_source, pattern_set) DO NOTHING"
)
MARK_TREATED_SQL: Final = (
    "UPDATE documents SET treatment_pattern_set = %s, treated_at = %s, "
    "treated_pipeline = %s WHERE doc_id = %s"
)

logger = logging.getLogger(__name__)


def _clock() -> datetime:
    return datetime.now(UTC)


class CaselawFailure(Exception):
    """A safe job refusal with a reason from the closed vocabulary."""

    def __init__(
        self, reason: str, *, table: str | None = None, error: str | None = None,
    ) -> None:
        if reason not in CASELAW_FAILURE_REASONS:
            raise ValueError("unknown caselaw failure reason")
        self.reason = reason
        self.table = table
        self.error = error
        super().__init__(reason)


@contextmanager
def _as_caselaw_failure() -> Iterator[None]:
    # The shared writer's reasons are each one of the job's, with the same meaning.
    try:
        yield
    except documents.DocumentFailure as exc:
        raise CaselawFailure(exc.reason, error=exc.error) from exc


@dataclass(frozen=True, slots=True)
class PresentRow:
    """An opinion's existing document state."""

    doc_id: str
    status: str
    attempts: int
    text_source: str | None
    sha256: str | None
    canonical_text_sha256: str | None
    sectioned: bool
    anchored: bool
    cited: bool
    treated_under: str | None
    treated_pipeline: str | None
    chunked: bool
    named: bool
    flagged: bool
    authored: bool
    en_banc_read: bool
    citation_count_read: bool
    section_authors_missing: bool
    section_forms_missing: bool
    precedential: str
    caption_family_names_read: bool = field(default=False, repr=False)

    def treated_at(self, pipeline: str) -> bool:
        """Whether the current pattern set completed under this pipeline."""

        return (self.treated_under == treatment.PATTERN_SET_ID
                and self.treated_pipeline == pipeline)


@dataclass(frozen=True, slots=True)
class NewOpinion:
    """CourtListener metadata bound to one document."""

    opinion_id: int
    doc_id: str
    court: str
    cluster_id: int
    docket: str | None
    decided_date: date
    decided_date_is_approximate: bool
    precedential: str
    precedential_raw: str
    reporter_cites: tuple[str, ...]
    opinion_type: str
    case_name: str | None
    per_curiam: bool | None
    author: str | None = field(repr=False)
    en_banc: bool | None = field(repr=False)
    citation_count: int | None = None
    caption_family_names: tuple[str | None, str | None] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class IngestCounts:
    """Counts from one court ingest and its closing passes."""

    seen: int
    present: int
    ready: int
    failed: int
    retried: int
    interrupted: int
    sectioned: int
    anchored: int
    pgmap_checked: int
    pgmap_disagreeing: int
    cited: int
    treated: int
    signalled: int
    chunked: int
    named: int
    flagged: int
    authored: int
    en_banc_backfilled: int
    en_banc_true: int
    en_banc_by_rule: Mapping[enbanc.RuleName, int]
    section_authored: int
    section_author_mismatched: int
    section_formed: int  # documents given form rows
    section_forms_kept: int  # inserted rows with a non-null form
    section_form_mismatched: int
    precedential_rewritten: int
    citation_count_backfilled: int
    citation_count_positive: int
    citation_count_zero: int
    citation_count_blank: int
    caption_family_names_backfilled: int
    caption_family_names_read: int
    caption_family_names_none: int
    date_contradiction_rows_written: int
    date_contradicted_by_reporter: Mapping[volumedates.Reporter, int]
    picked: int = 0


class DocumentRecord(Protocol):
    """The row operations needed while ingesting one court."""

    def present(
        self, source: str, snapshot_date: date, court: str, pipeline: str,
    ) -> dict[int, PresentRow]: ...
    def begin(self, document: NewDocument, opinion: NewOpinion) -> None: ...
    def write_name(self, doc_id: str, case_name: str) -> None: ...
    def write_flag(self, doc_id: str, per_curiam: bool) -> None: ...
    def write_author(self, doc_id: str, author: str) -> None: ...
    def write_en_banc(self, doc_id: str, en_banc: bool) -> None: ...
    def write_citation_count(self, doc_id: str, citation_count: int) -> None: ...
    def write_caption_family_names(self, doc_id: str, caption_family_names: tuple[str | None, str | None]) -> None: ...
    def write_precedential(self, doc_id: str, precedential: str) -> None: ...
    def read_court_authors(self, court: str) -> tuple[str, ...]: ...
    def read_authored_section_ids(self, doc_id: str, pipeline: str) -> frozenset[str]: ...
    def write_section_authors(
        self, doc_id: str, pipeline: str, rows: tuple[sectionauthors.SectionAuthorRow, ...],
    ) -> None: ...
    def read_formed_section_ids(self, doc_id: str, pipeline: str) -> frozenset[str]: ...
    def write_section_forms(
        self, doc_id: str, pipeline: str, rows: tuple[sectionforms.SectionFormRow, ...],
    ) -> None: ...
    def read_volume_dates(
        self, source: str, snapshot_date: date, court: str,
    ) -> tuple[tuple[volumedates.VolumeDateRow, bool | None], ...]: ...
    def write_date_contradictions(self, contradicted: list[str], uncontradicted: list[str]) -> None: ...
    def retry(self, doc_id: str) -> None: ...
    def give_back(self, doc_id: str) -> None: ...
    def finish_ready(
        self, doc_id: str, pipeline: str, sha256: str, canonical_sha256: str, at: datetime,
        sections: tuple[NewSection, ...], anchors: tuple[NewAnchor, ...],
        citation_rows: tuple[citations.NewCitation, ...],
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...],
        chunk_rows: tuple[chunker.NewChunk, ...],
    ) -> None: ...
    def write_walk(
        self, doc_id: str, pipeline: str,
        sections: tuple[NewSection, ...], anchors: tuple[NewAnchor, ...],
        citation_rows: tuple[citations.NewCitation, ...],
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...],
        chunk_rows: tuple[chunker.NewChunk, ...], at: datetime,
    ) -> None: ...
    def write_anchors(
        self, doc_id: str, pipeline: str, anchors: tuple[NewAnchor, ...], at: datetime,
    ) -> None: ...
    def read_sections(self, doc_id: str, pipeline: str) -> tuple[NewSection, ...]: ...
    def write_citations(
        self, doc_id: str, pipeline: str,
        citation_rows: tuple[citations.NewCitation, ...], at: datetime,
    ) -> None: ...
    def read_citations(self, doc_id: str, pipeline: str) -> tuple[citations.NewCitation, ...]: ...
    def write_signals(
        self, doc_id: str, pipeline: str,
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...], at: datetime,
    ) -> None: ...
    def write_chunks(self, doc_id: str, chunk_rows: tuple[chunker.NewChunk, ...]) -> None: ...
    def finish_failed(
        self, doc_id: str, reason: str, at: datetime, sha256: str | None = None,
    ) -> None: ...
    def close(self) -> None: ...


def _treatment_statements(
    doc_id: str, pipeline: str, pick_rows: tuple[citations.NewPick, ...],
    rows: tuple[treatment.NewSignal, ...], at: datetime,
) -> tuple[tuple[str, tuple[object, ...]], ...]:
    picks = tuple(
        (PICK_SQL, (row.citation_id, pipeline, row.doc_id, row.to_cluster, citations.PICK_RULE_ID, at))
        for row in pick_rows
    )
    return picks + tuple(
        (SIGNAL_SQL, (
            row.signal_id, row.citation_id, doc_id, pipeline, row.signal_source,
            row.pattern_set, row.treatment_signal, row.qualifier,
            row.effective_section, row.state, row.no_state_reason,
            row.char_start, row.char_end, at, row.actor_citation_id,
        ))
        for row in rows
    )


class PsycopgRecord(documents.PsycopgDocumentRecord):
    """Write document transitions and versioned walks in committed transactions."""

    def _get_connection(self) -> Any:
        with _as_caselaw_failure():
            return super()._get_connection()

    def _run(
        self, statements: tuple[tuple[str, tuple[object, ...]], ...],
        *, read: bool = False,
    ) -> list[tuple[Any, ...]]:
        with _as_caselaw_failure():
            return super()._run(statements, read=read)

    def present(
        self, source: str, snapshot_date: date, court: str, pipeline: str,
    ) -> dict[int, PresentRow]:
        """Read existing opinion states for one source, snapshot, and court."""

        rows = self._run((
            (PRESENT_SQL, (pipeline, pipeline, pipeline, pipeline, source, snapshot_date, court)),
        ), read=True)
        return {
            int(opinion_id): PresentRow(
                str(doc_id), str(status), int(attempts),
                str(text_source) if text_source is not None else None,
                str(sha256) if sha256 is not None else None,
                str(canonical_sha256) if canonical_sha256 is not None else None,
                bool(sectioned), bool(anchored), bool(cited),
                str(treated_under) if treated_under is not None else None,
                str(treated_pipeline) if treated_pipeline is not None else None,
                bool(chunked), bool(named), bool(flagged), bool(authored), bool(en_banc_read),
                bool(citation_count_read), bool(section_authors_missing), bool(section_forms_missing), str(precedential),
                caption_family_names_read=bool(caption_family_names_read),
            )
            for opinion_id, doc_id, status, attempts, text_source, sha256,
            canonical_sha256, sectioned, anchored, cited, treated_under,
            treated_pipeline, chunked, named, flagged, authored, en_banc_read,
            citation_count_read, caption_family_names_read, section_authors_missing,
            section_forms_missing, precedential in rows
        }

    def begin(self, document: NewDocument, opinion: NewOpinion) -> None:
        """Insert a processing document and its opinion in one transaction."""

        self.begin_document(document, extra_statements=(
            (BEGIN_OPINION_SQL, (
                opinion.opinion_id, opinion.doc_id, opinion.court, opinion.cluster_id,
                opinion.docket, opinion.decided_date, opinion.decided_date_is_approximate,
                opinion.precedential, opinion.precedential_raw,
                list(opinion.reporter_cites), opinion.opinion_type, opinion.case_name,
                opinion.per_curiam, opinion.author, opinion.en_banc, opinion.citation_count,
                list(opinion.caption_family_names) if opinion.caption_family_names is not None else None,
            )),
        ))

    def write_name(self, doc_id: str, case_name: str) -> None:
        """Commit the case name for an already ready opinion."""

        self._run(((NAME_SQL, (case_name, doc_id)),))

    def write_flag(self, doc_id: str, per_curiam: bool) -> None:
        """Commit the source flag for an already ready opinion."""

        self._run(((FLAG_SQL, (per_curiam, doc_id)),))

    def write_author(self, doc_id: str, author: str) -> None:
        """Commit the author for an already ready opinion."""

        self._run(((AUTHOR_SQL, (author, doc_id)),))

    def write_en_banc(self, doc_id: str, en_banc: bool) -> None:
        """Commit the cluster's en banc verdict for an existing opinion."""

        self._run(((EN_BANC_SQL, (en_banc, doc_id)),))

    def write_citation_count(self, doc_id: str, citation_count: int) -> None:
        """Fill the cluster's citation count for an existing opinion."""

        self._run(((CITATION_COUNT_SQL, (citation_count, doc_id)),))

    def write_caption_family_names(self, doc_id: str, caption_family_names: tuple[str | None, str | None]) -> None:
        """Fill the cluster's family names for an existing opinion."""

        self._run(((CAPTION_FAMILY_NAMES_SQL, (list(caption_family_names), doc_id)),))

    def write_precedential(self, doc_id: str, precedential: str) -> None:
        """Commit the opinion's computed precedential status."""

        self._run(((PRECEDENTIAL_SQL, (precedential, doc_id)),))

    def read_court_authors(self, court: str) -> tuple[str, ...]:
        """Read the court's distinct recorded opinion author spellings."""

        rows = self._run(((READ_COURT_AUTHORS_SQL, (court,)),), read=True)
        return tuple(author for (author,) in rows)

    def read_authored_section_ids(self, doc_id: str, pipeline: str) -> frozenset[str]:
        """Read the section ids with an author row for this document and pipeline."""

        rows = self._run(((READ_AUTHORED_SECTION_IDS_SQL, (doc_id, pipeline)),), read=True)
        return frozenset(section_id for (section_id,) in rows)

    def write_section_authors(
        self, doc_id: str, pipeline: str, rows: tuple[sectionauthors.SectionAuthorRow, ...],
    ) -> None:
        """Commit one document's section author rows together."""

        self._run(tuple(
            (SECTION_AUTHOR_SQL, (row.section_id, doc_id, pipeline, row.author, row.basis))
            for row in rows
        ))

    def read_formed_section_ids(self, doc_id: str, pipeline: str) -> frozenset[str]:
        """Read the section ids with a form row for this document and pipeline."""

        rows = self._run(((READ_FORMED_SECTION_IDS_SQL, (doc_id, pipeline)),), read=True)
        return frozenset(section_id for (section_id,) in rows)

    def write_section_forms(
        self, doc_id: str, pipeline: str, rows: tuple[sectionforms.SectionFormRow, ...],
    ) -> None:
        """Commit one document's section form rows together."""

        self._run(tuple(
            (SECTION_FORM_SQL, (row.section_id, doc_id, pipeline, row.form))
            for row in rows
        ))

    def read_volume_dates(
        self, source: str, snapshot_date: date, court: str,
    ) -> tuple[tuple[volumedates.VolumeDateRow, bool | None], ...]:
        """Read the dates, cites, and stored verdicts for one source, snapshot, and court."""

        rows = self._run(((READ_VOLUME_DATES_SQL, (source, snapshot_date, court)),), read=True)
        recorded: list[tuple[volumedates.VolumeDateRow, bool | None]] = []
        for row in rows:
            if not isinstance(row, tuple) or len(row) != 5:
                raise CaselawFailure("database", error="ValueError")
            doc_id, cluster_id, decided_date, reporter_cites, contradicted = row
            if not (
                isinstance(doc_id, str) and doc_id
                and type(cluster_id) is int and cluster_id > 0
                and type(decided_date) is date
                and isinstance(reporter_cites, list) and all(isinstance(cite, str) for cite in reporter_cites)
                and (contradicted is None or isinstance(contradicted, bool))
            ):
                raise CaselawFailure("database", error="ValueError")
            opinion_date = volumedates.VolumeDateRow(doc_id, cluster_id, decided_date, tuple(reporter_cites))
            recorded.append((opinion_date, contradicted))
        return tuple(recorded)

    def write_date_contradictions(self, contradicted: list[str], uncontradicted: list[str]) -> None:
        """Commit both groups of changed date verdicts in one transaction."""

        statements = tuple(
            (WRITE_DATE_CONTRADICTIONS_SQL, (value, doc_ids))
            for value, doc_ids in ((True, contradicted), (False, uncontradicted))
            if doc_ids
        )
        if statements:
            self._run(statements)

    def finish_ready(
        self, doc_id: str, pipeline: str, sha256: str, canonical_sha256: str, at: datetime,
        sections: tuple[NewSection, ...], anchors: tuple[NewAnchor, ...],
        citation_rows: tuple[citations.NewCitation, ...],
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...],
        chunk_rows: tuple[chunker.NewChunk, ...],
    ) -> None:
        """Commit a ready document and all completed passes together."""

        self.finish_document_ready(
            doc_id, pipeline, sha256, canonical_sha256, at, sections, anchors, chunk_rows,
            citation_rows=citation_rows,
            update=(FINISH_READY_SQL, (
                sha256, canonical_sha256, at, at, at,
                treatment.PATTERN_SET_ID, at, pipeline, doc_id,
            )),
            extra_statements=_treatment_statements(doc_id, pipeline, pick_rows, signal_rows, at),
        )

    def write_walk(
        self, doc_id: str, pipeline: str,
        sections: tuple[NewSection, ...], anchors: tuple[NewAnchor, ...],
        citation_rows: tuple[citations.NewCitation, ...],
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...],
        chunk_rows: tuple[chunker.NewChunk, ...], at: datetime,
    ) -> None:
        """Commit one pipeline's whole walk and its completed marks together."""

        self._run((*_section_statements(doc_id, pipeline, sections),
                   *_anchor_statements(doc_id, pipeline, anchors),
                   *_citation_statements(doc_id, pipeline, citation_rows),
                   *_treatment_statements(doc_id, pipeline, pick_rows, signal_rows, at),
                   *_chunk_statements(doc_id, chunk_rows),
                   (ANCHORED_SQL, (at, doc_id)),
                   (MARK_CITED_SQL, (at, doc_id)),
                   (MARK_TREATED_SQL, (treatment.PATTERN_SET_ID, at, pipeline, doc_id))))

    def write_anchors(
        self, doc_id: str, pipeline: str, anchors: tuple[NewAnchor, ...], at: datetime,
    ) -> None:
        """Commit anchors and the anchoring mark for an already ready document."""

        self._run((*_anchor_statements(doc_id, pipeline, anchors),
                   (ANCHORED_SQL, (at, doc_id))))

    def read_sections(self, doc_id: str, pipeline: str) -> tuple[NewSection, ...]:
        """Read a ready document's recorded sections in ordinal order."""

        rows = self._run(((READ_SECTIONS_SQL, (doc_id, pipeline)),), read=True)
        return tuple(NewSection(*row) for row in rows)

    def write_citations(
        self, doc_id: str, pipeline: str,
        citation_rows: tuple[citations.NewCitation, ...], at: datetime,
    ) -> None:
        """Commit a ready document's citations and completed mark together."""

        self._run((*_citation_statements(doc_id, pipeline, citation_rows),
                   (MARK_CITED_SQL, (at, doc_id))))

    def read_citations(self, doc_id: str, pipeline: str) -> tuple[citations.NewCitation, ...]:
        """Read recorded citation edges in ordinal order."""

        rows = self._run(((READ_CITATIONS_SQL, (doc_id, pipeline)),), read=True)
        return tuple(citations.NewCitation(*row) for row in rows)

    def write_signals(
        self, doc_id: str, pipeline: str,
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...], at: datetime,
    ) -> None:
        """Commit treatment findings and the pattern-set and pipeline mark together."""

        self._run((*_treatment_statements(doc_id, pipeline, pick_rows, signal_rows, at),
                   (MARK_TREATED_SQL, (treatment.PATTERN_SET_ID, at, pipeline, doc_id))))

    def write_chunks(self, doc_id: str, chunk_rows: tuple[chunker.NewChunk, ...]) -> None:
        """Commit a ready document's chunks under their pipeline."""

        self._run(_chunk_statements(doc_id, chunk_rows))

    def close(self) -> None:
        """Close the court's connection, if one was opened."""

        with _as_caselaw_failure():
            super().close()


@dataclass(frozen=True, slots=True)
class _Docket:
    number: str | None
    court: str


@dataclass(frozen=True, slots=True)
class _Cluster:
    docket_id: int
    decided_date: date
    approximate: bool
    precedential_raw: str
    source: str
    case_name: str
    en_banc: bool
    en_banc_rule: enbanc.RuleName | None
    citation_count: int | None
    caption_family_names: tuple[str | None, str | None] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _PendingSectionAuthor:
    section_id: str
    author: str | None = field(repr=False)
    author_basis: str | None


_SectionAuthorQueue = dict[str, tuple[_PendingSectionAuthor, ...]]
_SectionFormQueue = dict[str, tuple[sectionforms.SectionFormRow, ...]]


@dataclass(slots=True)
class _Progress:
    job: int
    label: str
    court: str
    started: float
    last_log: float
    monotonic: Callable[[], float]
    seen: int = 0
    present: int = 0
    ready: int = 0
    failed: int = 0
    retried: int = 0
    interrupted: int = 0
    sectioned: int = 0
    anchored: int = 0
    pgmap_checked: int = 0
    pgmap_disagreeing: int = 0
    cited: int = 0
    treated: int = 0
    picked: int = 0
    signalled: int = 0
    chunked: int = 0
    named: int = 0
    flagged: int = 0
    authored: int = 0
    en_banc_backfilled: int = 0
    en_banc_true: int = 0
    en_banc_by_rule: dict[enbanc.RuleName, int] = field(default_factory=dict)
    ambiguous: int = 0
    error: str = "-"
    section_authored: int = 0
    section_author_mismatched: int = 0
    section_formed: int = 0
    section_forms_kept: int = 0
    section_form_mismatched: int = 0
    precedential_rewritten: int = 0
    citation_count_backfilled: int = 0
    citation_count_positive: int = 0
    citation_count_zero: int = 0
    citation_count_blank: int = 0
    caption_family_names_backfilled: int = 0
    caption_family_names_read: int = 0
    caption_family_names_none: int = 0
    date_contradiction_rows_written: int = 0
    date_contradicted_by_reporter: Mapping[volumedates.Reporter, int] = field(default_factory=dict)

    def count_en_banc(self, rule: enbanc.RuleName | None) -> None:
        if rule is not None:
            self.en_banc_true += 1
            self.en_banc_by_rule[rule] = self.en_banc_by_rule.get(rule, 0) + 1

    def counts(self) -> IngestCounts:
        return IngestCounts(
            self.seen, self.present, self.ready, self.failed,
            self.retried, self.interrupted, self.sectioned, self.anchored,
            self.pgmap_checked, self.pgmap_disagreeing, self.cited,
            self.treated, self.signalled, self.chunked, self.named, self.flagged, self.authored,
            self.en_banc_backfilled, self.en_banc_true, dict(self.en_banc_by_rule),
            self.section_authored, self.section_author_mismatched,
            self.section_formed, self.section_forms_kept, self.section_form_mismatched, self.precedential_rewritten,
            self.citation_count_backfilled, self.citation_count_positive,
            self.citation_count_zero, self.citation_count_blank,
            self.caption_family_names_backfilled, self.caption_family_names_read, self.caption_family_names_none,
            self.date_contradiction_rows_written, dict(self.date_contradicted_by_reporter),
            picked=self.picked,
        )


def _log(progress: _Progress, action: str) -> None:
    volume_dates = ""
    if action == "end":
        by_reporter = ",".join(
            f"{reporter}={count}" for reporter, count in sorted(progress.date_contradicted_by_reporter.items())
        ) or "-"
        volume_dates = (
            f" date_contradiction_rows_written={progress.date_contradiction_rows_written}"
            f" date_contradicted_by_reporter={by_reporter}"
        )
    logger.info(
        "action=caselaw_%s job_id=%d label=%s court=%s seen=%d present=%d "
        "ready=%d failed=%d retried=%d interrupted=%d sectioned=%d anchored=%d "
        "pgmap_checked=%d pgmap_disagreeing=%d cited=%d treated=%d "
        "picked=%d signalled=%d chunked=%d named=%d flagged=%d authored=%d "
        "en_banc_backfilled=%d section_authored=%d section_author_mismatched=%d "
        "section_formed=%d section_forms_kept=%d section_form_mismatched=%d form_rule=%d "
        "precedential_rewritten=%d en_banc_true=%d en_banc_by_rule=%s%s en_banc_rule=%d "
        "citation_count_backfilled=%d citation_count_positive=%d citation_count_zero=%d citation_count_blank=%d "
        "caption_family_names_backfilled=%d caption_family_names_read=%d caption_family_names_none=%d "
        "caption_names_rule=%d "
        "ambiguous=%d seconds=%.3f error=%s",
        action, progress.job, progress.label, progress.court, progress.seen,
        progress.present, progress.ready, progress.failed, progress.retried,
        progress.interrupted, progress.sectioned, progress.anchored,
        progress.pgmap_checked, progress.pgmap_disagreeing, progress.cited,
        progress.treated, progress.picked, progress.signalled, progress.chunked, progress.named,
        progress.flagged, progress.authored, progress.en_banc_backfilled,
        progress.section_authored, progress.section_author_mismatched,
        progress.section_formed, progress.section_forms_kept, progress.section_form_mismatched, sectionforms.FORM_RULE,
        progress.precedential_rewritten, progress.en_banc_true,
        ",".join(f"{rule}={count}" for rule, count in sorted(progress.en_banc_by_rule.items())) or "-",
        volume_dates, enbanc.EN_BANC_RULE,
        progress.citation_count_backfilled, progress.citation_count_positive,
        progress.citation_count_zero, progress.citation_count_blank,
        progress.caption_family_names_backfilled, progress.caption_family_names_read,
        progress.caption_family_names_none, captionnames.CAPTION_NAMES_RULE, progress.ambiguous,
        max(0.0, progress.monotonic() - progress.started),
        progress.error,
    )


def _log_progress(progress: _Progress) -> None:
    now = progress.monotonic()
    if now - progress.last_log >= fetch.LOG_INTERVAL_SECONDS:
        _log(progress, "progress")
        progress.last_log = now


def validate_arguments(
    label: object, snapshot: object, court: object, limit: object,
    courts: Mapping[str, Mapping[str, object]] | None, pipeline: object,
    map_input: object = None,
) -> dict[str, treatment.Geography]:
    """Refuse queue arguments outside the stage and geography grammars."""

    if (
        not staging.dated_name(label, staging.LABEL_PATTERN)
        or not staging.dated_name(snapshot, staging.SNAPSHOT_PATTERN)
        or not isinstance(court, str)
        or re.fullmatch(staging.COURT_PATTERN, court) is None
        or (map_input is not None and not staging.valid_input(map_input))
        or limit is not None and (type(limit) is not int or not 1 <= limit <= LIMIT_MAX)
        or not isinstance(courts, Mapping)
        or not isinstance(pipeline, str)
        or VERSION_PATTERN.fullmatch(pipeline) is None
    ):
        raise CaselawFailure("invalid")
    if pipeline not in PIPELINES:
        raise CaselawFailure("pipeline")
    parsed: dict[str, treatment.Geography] = {}
    for key, value in courts.items():
        if not isinstance(key, str) or re.fullmatch(staging.COURT_PATTERN, key) is None:
            raise CaselawFailure("invalid")
        try:
            parsed[key] = treatment.parse_geography(value)
        except ValueError as exc:
            raise CaselawFailure("invalid") from exc
    return parsed


def _positive_integer(value: str, table: str) -> int:
    if _POSITIVE_INTEGER.fullmatch(value) is None:
        raise CaselawFailure("malformed", table=table, error="ValueError")
    try:
        number = int(value)
    except ValueError as exc:
        raise CaselawFailure("malformed", table=table, error=type(exc).__name__) from exc
    if number < 1:
        raise CaselawFailure("malformed", table=table, error="ValueError")
    return number


def _citation_count(value: str, table: str) -> int | None:
    if not value.strip():
        return None
    if _POSITIVE_INTEGER.fullmatch(value) is None:
        raise CaselawFailure("malformed", table=table, error="ValueError")
    try:
        number = int(value)
    except ValueError as exc:
        raise CaselawFailure("malformed", table=table, error=type(exc).__name__) from exc
    if number > _CITATION_COUNT_MAX:
        raise CaselawFailure("malformed", table=table, error="ValueError")
    return number


def _date(value: str, table: str) -> date:
    if _ISO_DATE.fullmatch(value) is None:
        raise CaselawFailure("malformed", table=table, error="ValueError")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CaselawFailure("malformed", table=table, error=type(exc).__name__) from exc


@contextmanager
def _table_rows(
    court_dir: Path, table: str, columns: tuple[str, ...],
    progress: _Progress,
) -> Iterator[tuple[dict[str, int], Iterator[tuple[list[str], list[str]]]]]:
    path = court_dir / f"{table}.csv"
    try:
        with staging.staged_rows(
            path, table, columns, lambda _table: _log_progress(progress),
        ) as result:
            yield result
    except staging.StageFailure as exc:
        raise CaselawFailure(
            "stage-mismatch" if exc.reason == "invalid" else "malformed",
            table=table,
            error=None if exc.reason == "invalid" else exc.error or type(exc).__name__,
        ) from exc
    except OSError as exc:
        raise CaselawFailure("local", table=table, error=type(exc).__name__) from exc


def _load_dockets(court_dir: Path, progress: _Progress) -> dict[int, _Docket]:
    dockets: dict[int, _Docket] = {}
    table = "dockets"
    with _table_rows(court_dir, table, _DOCKET_COLUMNS, progress) as (columns, rows):
        for fields, _ in rows:
            docket_id = _positive_integer(fields[columns["id"]], table)
            number = fields[columns["docket_number"]]
            dockets[docket_id] = _Docket(
                number if number.strip() else None, fields[columns["court_id"]],
            )
    return dockets


def _case_name(fields: list[str], columns: dict[str, int]) -> str:
    for name in _NAME_COLUMNS:
        parts = fields[columns[name]].split()
        if parts:
            return " ".join(parts)
    return ""


def _load_case_facts(
    whole: Path, courts: list[str], candidates: set[int], progress: _Progress,
) -> dict[int, citations.CaseFacts]:
    """Read only the shared keys' clusters, in every staged court, for the one-case test."""

    clusters: dict[int, tuple[str, int, str | None, frozenset[str]]] = {}
    numbers: dict[int, str | None] = {}
    for staged_court in courts:
        court_dir = whole / staged_court
        table = "opinion-clusters"
        with _table_rows(court_dir, table, _CASE_FACT_COLUMNS, progress) as (columns, rows):
            for fields, _ in rows:
                cluster_id = _positive_integer(fields[columns["id"]], table)
                if cluster_id in candidates:
                    docket_id = _positive_integer(fields[columns["docket_id"]], table)
                    clusters[cluster_id] = (
                        staged_court, docket_id, fields[columns["scdb_id"]].strip() or None,
                        citations.caption_words(_case_name(fields, columns)),
                    )
                    numbers.setdefault(docket_id, None)
        table = "dockets"
        with _table_rows(court_dir, table, _DOCKET_COLUMNS, progress) as (columns, rows):
            for fields, _ in rows:
                docket_id = _positive_integer(fields[columns["id"]], table)
                if docket_id in numbers:
                    numbers[docket_id] = citations.docket_number(fields[columns["docket_number"]])
    return {
        cluster_id: citations.CaseFacts(court, docket_id, scdb_id, numbers[docket_id], words)
        for cluster_id, (court, docket_id, scdb_id, words) in clusters.items()
    }


def _load_clusters(court_dir: Path, court: str, level: str, progress: _Progress) -> dict[int, _Cluster]:
    clusters: dict[int, _Cluster] = {}
    table = "opinion-clusters"
    with _table_rows(court_dir, table, _CLUSTER_COLUMNS, progress) as (columns, rows):
        for fields, _ in rows:
            cluster_id = _positive_integer(fields[columns["id"]], table)
            approximate = fields[columns["date_filed_is_approximate"]]
            if approximate not in {"t", "f"}:
                raise CaselawFailure("malformed", table=table, error="ValueError")
            case_name = _case_name(fields, columns)
            rule = None
            if level == "circuit":
                reading = enbanc.read_cluster(
                    court, fields[columns["judges"]], fields[columns["other_dates"]],
                    fields[columns["headmatter"]],
                )
                rule = enbanc.admitting_rule(court, reading)
            citation_count = _citation_count(fields[columns["citation_count"]], table)
            caption_family_names = captionnames.read_cluster(fields[columns["headmatter"]], case_name)
            clusters[cluster_id] = _Cluster(
                _positive_integer(fields[columns["docket_id"]], table),
                _date(fields[columns["date_filed"]], table),
                approximate == "t", fields[columns["precedential_status"]],
                fields[columns["source"]], case_name, rule is not None, rule, citation_count,
                caption_family_names=caption_family_names,
            )
            if citation_count is None:
                progress.citation_count_blank += 1
            elif citation_count == 0:
                progress.citation_count_zero += 1
            else:
                progress.citation_count_positive += 1
            if caption_family_names is None:
                progress.caption_family_names_none += 1
            else:
                progress.caption_family_names_read += 1
    return clusters


def _load_cite_map(
    whole: Path, courts: list[str], court: str, progress: _Progress,
) -> tuple[
    dict[int, list[str]], dict[tuple[str, str, str], int | None], dict[int, str], frozenset[int],
    dict[str, set[int]],
]:
    shared: dict[str, set[int]] = {}
    citing_court: dict[int, list[str]] = {}
    by_key: dict[tuple[str, str, str], int | None] = {}
    cluster_court: dict[int, str] = {}
    appendix_clusters: set[int] = set()
    federal_reporter_clusters: set[int] = set()
    table = "citations"
    for staged_court in courts:
        court_dir = whole / staged_court
        if court_dir.is_symlink() or not court_dir.is_dir():
            raise CaselawFailure("stage-mismatch", table=table)
        with _table_rows(court_dir, table, _CITATION_COLUMNS, progress) as (columns, rows):
            for fields, _ in rows:
                cluster_id = _positive_integer(fields[columns["cluster_id"]], table)
                cluster_court[cluster_id] = staged_court
                reporter = fields[columns["reporter"]]
                key = (fields[columns["volume"]], reporter, fields[columns["page"]])
                if staged_court == court:
                    citing_court.setdefault(cluster_id, []).append(" ".join(key))
                    if reporter in _FEDERAL_APPENDIX:
                        appendix_clusters.add(cluster_id)
                    elif reporter in _FEDERAL_REPORTER:
                        federal_reporter_clusters.add(cluster_id)
                if key not in by_key:
                    by_key[key] = cluster_id
                else:
                    previous = by_key[key]
                    if previous is None:
                        shared[" ".join(key)].add(cluster_id)
                    elif previous != cluster_id:
                        shared[" ".join(key)] = {previous, cluster_id}
                        by_key[key] = None
                        progress.ambiguous += 1
    return citing_court, by_key, cluster_court, frozenset(appendix_clusters - federal_reporter_clusters), shared


def _load_credits(
    snapshots_root: Path, whole: Path, staged: staging.StageRecord, court: str,
    map_input: dict[str, str], shared: dict[str, set[int]], progress: _Progress,
    clock: Callable[[], datetime],
) -> dict[int, set[int]]:
    """Check the pin before indexing opinions so an unusable map fails early."""

    started = progress.monotonic()
    map_progress = staging.Progress(
        progress.job, progress.label, progress.monotonic, started, {}, started,
        fetch.LOG_INTERVAL_SECONDS, lambda _progress, _table: _log(progress, "progress"),
    )
    try:
        snapshot_dir = staging.snapshot_path(snapshots_root, staged.snapshot)
        staging.input_record(snapshot_dir, agreement.AGREEMENT_TABLE, map_input)
        opinions = agreement.load_opinions(whole, staged, map_progress)
        agreement.stage_map(snapshot_dir, whole, staged, map_input, opinions, map_progress, clock=clock)
        candidates = {cluster for holders in shared.values() for cluster in holders}
        return agreement.load_credited_clusters(whole, court, opinions, candidates, map_progress)
    except (staging.StageFailure, agreement.AgreementFailure) as exc:
        raise CaselawFailure(exc.reason, table=agreement.AGREEMENT_TABLE, error=exc.error) from exc


def _document_id(opinion_id: int, snapshot_date: date) -> str:
    payload = f"caselaw\n{opinion_id}\n{snapshot_date.isoformat()}".encode()
    return hashlib.sha256(payload).hexdigest()


def _section_rows(
    doc_id: str, pipeline: str, parsed: opiniontext.Parsed, *, opinion_type: str,
    per_curiam: bool, column: str,
) -> tuple[tuple[NewSection, ...], tuple[sections.Section, ...]]:
    try:
        result = sections.segment(
            parsed, opinion_type=opinion_type, per_curiam=per_curiam, column=column,
        )
        return documents.section_rows(doc_id, pipeline, result), result
    except Exception as exc:  # any segmenter exception is a defect, filed by class.
        raise CaselawFailure("segmenter", error=type(exc).__name__) from exc


def _queue_section_authors(
    queue: _SectionAuthorQueue, doc_id: str,
    section_rows: tuple[NewSection, ...], section_result: tuple[sections.Section, ...],
    row_author: str, *, authored_section_ids: frozenset[str] = frozenset(),
) -> None:
    pending: list[_PendingSectionAuthor] = []
    for row, section in zip(section_rows, section_result, strict=True):
        if row.section_id in authored_section_ids:
            continue
        if section.author_basis is not None:
            pending.append(_PendingSectionAuthor(row.section_id, section.author, section.author_basis))
        elif section.typed_by == "row" and section.section_type in _SEPARATE_TYPES:
            basis = None if row_author else "no_recorded_author"
            pending.append(_PendingSectionAuthor(row.section_id, row_author, basis))
    if pending:
        queue[doc_id] = tuple(pending)


def _queue_section_forms(
    queue: _SectionFormQueue, doc_id: str,
    section_rows: tuple[NewSection, ...], section_result: tuple[sections.Section, ...],
    *, formed_section_ids: frozenset[str] = frozenset(),
) -> None:
    pending = tuple(
        sectionforms.SectionFormRow(row.section_id, section.form)
        for row, section in zip(section_rows, section_result, strict=True)
        if section.section_type in _SEPARATE_TYPES and row.section_id not in formed_section_ids
    )
    if pending:
        queue[doc_id] = pending


def _anchor_rows(
    doc_id: str, pipeline: str, parsed: opiniontext.Parsed,
    section_result: tuple[sections.Section, ...],
) -> tuple[tuple[NewAnchor, ...], int, int]:
    try:
        result = anchors.anchor(parsed, section_result)
        rows = documents.anchor_rows(doc_id, pipeline, result.anchors)
        return rows, result.pgmap_checked, result.pgmap_disagreeing
    except Exception as exc:  # an anchorer defect is filed by class before this opinion's write.
        raise CaselawFailure("anchors", error=type(exc).__name__) from exc


def _reporter_overrules(level: str, appendix_only: bool, source: str) -> bool:
    # A circuit opinion the Federal Appendix alone reports is unpublished unless the cluster holds the court's copy.
    return level == "circuit" and appendix_only and _COURT_COPY not in source


def _precedential(raw: str, reporter_overrules: bool) -> str:
    if reporter_overrules:
        return "unpublished"
    # The two CourtListener values that state a status; every other is unknown.
    return {"Published": "published", "Unpublished": "unpublished"}.get(raw, "unknown")


def _cluster_precedential(cluster: _Cluster, level: str, appendix_only: bool) -> str:
    return _precedential(cluster.precedential_raw, _reporter_overrules(level, appendix_only, cluster.source))


def _put(host: RealHost, root: Path, text: str) -> str:
    with _as_caselaw_failure():
        return documents.put(host, root, text)


def _citation_rows(
    doc_id: str, pipeline: str, text: str, section_rows: tuple[NewSection, ...],
    find: Callable[[str], tuple[FoundCitation, ...]],
    resolve: citations.Resolver,
) -> tuple[citations.NewCitation, ...]:
    with _as_caselaw_failure():
        return documents.citation_rows(doc_id, pipeline, text, section_rows, find, resolve)


def _signal_rows(
    doc_id: str, text: str, section_rows: tuple[NewSection, ...],
    citation_rows: tuple[citations.NewCitation, ...],
    citing: treatment.Geography, cluster_court: Mapping[int, str],
    geography: Mapping[str, treatment.Geography],
) -> tuple[treatment.NewSignal, ...]:
    try:
        return treatment.signals(
            doc_id, text, section_rows, citation_rows, citing,
            cluster_court.get, geography.get,
        )
    except Exception as exc:  # a treatment defect fails the job, filed by class.
        raise CaselawFailure("treatment", error=type(exc).__name__) from exc


def _treatment_rows(
    doc_id: str, text: str, section_rows: tuple[NewSection, ...],
    citation_rows: tuple[citations.NewCitation, ...],
    shared: Mapping[str, set[int]], credited: set[int] | None,
    citing: treatment.Geography, cluster_court: Mapping[int, str],
    geography: Mapping[str, treatment.Geography],
) -> tuple[tuple[citations.NewPick, ...], tuple[treatment.NewSignal, ...]]:
    """Apply picks only to the treatment view so stored edges keep their original targets."""

    pick_rows = citations.picks(citation_rows, shared, credited)
    targets = citations.with_picks(citation_rows, pick_rows) if pick_rows else citation_rows
    return pick_rows, _signal_rows(doc_id, text, section_rows, targets, citing, cluster_court, geography)


def _chunk_rows(
    doc_id: str, pipeline: Pipeline, text: str,
    section_rows: tuple[NewSection, ...],
    citation_rows: tuple[citations.NewCitation, ...], count: Counter,
) -> tuple[chunker.NewChunk, ...]:
    with _as_caselaw_failure():
        return documents.chunk_rows(doc_id, pipeline, text, section_rows, citation_rows, count)


def _parse_opinion(
    record: DocumentRecord, host: RealHost, store_root: Path, doc_id: str,
    chosen: tuple[str, str] | None, opinion_type: str, per_curiam: bool,
    progress: _Progress,
    clock: Callable[[], datetime],
    find: Callable[[str], tuple[FoundCitation, ...]],
    resolve: citations.Resolver,
    shared: Mapping[str, set[int]], credited: set[int] | None,
    citing: treatment.Geography, cluster_court: Mapping[int, str],
    geography: Mapping[str, treatment.Geography],
    pipeline: Pipeline, count: Counter,
    *, author: str, section_author_queue: _SectionAuthorQueue, section_form_queue: _SectionFormQueue,
) -> None:
    if chosen is None:
        record.finish_failed(doc_id, "no-text", clock())
        progress.failed += 1
        return
    column, raw = chosen
    original = _put(host, store_root, raw)
    try:
        parsed = opiniontext.canonical_text(column, raw)
    except opiniontext.OpinionTextFailure as exc:
        record.finish_failed(doc_id, exc.reason, clock(), original)
        progress.failed += 1
        return
    except Exception as exc:  # noqa: BLE001 - one opinion's parse is accounted for.
        progress.error = type(exc).__name__
        record.finish_failed(doc_id, "unparseable", clock(), original)
        progress.failed += 1
        return
    section_rows, section_result = _section_rows(
        doc_id, pipeline.version, parsed, opinion_type=opinion_type,
        per_curiam=per_curiam, column=column,
    )
    anchor_rows, checked, disagreeing = _anchor_rows(doc_id, pipeline.version, parsed, section_result)
    citation_rows = _citation_rows(doc_id, pipeline.version, parsed.text, section_rows, find, resolve)
    pick_rows, signal_rows = _treatment_rows(
        doc_id, parsed.text, section_rows, citation_rows,
        shared, credited, citing, cluster_court, geography,
    )
    chunk_rows = _chunk_rows(
        doc_id, pipeline, parsed.text, section_rows, citation_rows, count,
    )
    canonical = _put(host, store_root, parsed.text)
    record.finish_ready(
        doc_id, pipeline.version, original, canonical, clock(), section_rows, anchor_rows, citation_rows,
        pick_rows, signal_rows, chunk_rows,
    )
    _queue_section_authors(section_author_queue, doc_id, section_rows, section_result, author)
    _queue_section_forms(section_form_queue, doc_id, section_rows, section_result)
    progress.ready += 1
    progress.anchored += 1
    progress.pgmap_checked += checked
    progress.pgmap_disagreeing += disagreeing
    progress.cited += 1
    progress.treated += 1
    progress.picked += len(pick_rows)
    progress.signalled += len(signal_rows)
    progress.chunked += 1


def _read_original(
    host: RealHost, store_root: Path, present: PresentRow,
) -> tuple[str, opiniontext.Parsed]:
    if present.sha256 is None or present.text_source is None:
        raise CaselawFailure("text-mismatch")
    original = gideon.host.cas.get(host, present.sha256, root=store_root)
    if isinstance(original, Problem):
        raise CaselawFailure("store")
    try:
        parsed = opiniontext.walk(present.text_source, original.decode("utf-8"))
    except Exception as exc:  # a walk that no longer reads its original is a corpus event.
        raise CaselawFailure("text-mismatch", error=type(exc).__name__) from exc
    if hashlib.sha256(parsed.text.encode("utf-8")).hexdigest() != present.canonical_text_sha256:
        raise CaselawFailure("text-mismatch")
    return present.text_source, parsed


def _backfill_section_readings(
    record: DocumentRecord, present: PresentRow, pipeline: str, staged_text: Mapping[str, str],
    *, opinion_type: str, per_curiam: bool, author: str,
    section_author_queue: _SectionAuthorQueue, section_form_queue: _SectionFormQueue,
) -> bool:
    """Queue missing author and form readings if the walk reproduces the recorded sections."""

    chosen = opiniontext.choose(staged_text)
    if chosen is None or chosen[0] != present.text_source:
        return False
    column, raw = chosen
    try:
        parsed = opiniontext.walk(column, raw)
    except Exception:  # noqa: BLE001 - a staged walk that raises counts as a mismatch.
        return False
    if hashlib.sha256(parsed.text.encode("utf-8")).hexdigest() != present.canonical_text_sha256:
        return False
    section_rows, section_result = _section_rows(
        present.doc_id, pipeline, parsed, opinion_type=opinion_type, per_curiam=per_curiam, column=column,
    )
    recorded = record.read_sections(present.doc_id, pipeline)
    if len(section_rows) != len(recorded) or any(
        (row.section_id, row.section_type, row.typed_by) != (saved.section_id, saved.section_type, saved.typed_by)
        for row, saved in zip(section_rows, recorded, strict=True)
    ):
        return False
    if present.section_authors_missing:
        authored_section_ids = record.read_authored_section_ids(present.doc_id, pipeline)
        _queue_section_authors(
            section_author_queue, present.doc_id, section_rows, section_result, author,
            authored_section_ids=authored_section_ids,
        )
    if present.section_forms_missing:
        formed_section_ids = record.read_formed_section_ids(present.doc_id, pipeline)
        _queue_section_forms(
            section_form_queue, present.doc_id, section_rows, section_result, formed_section_ids=formed_section_ids,
        )
    return True


def _backfill(
    record: DocumentRecord, host: RealHost, store_root: Path, present: PresentRow,
    *, opinion_type: str, per_curiam: bool, author: str, progress: _Progress,
    clock: Callable[[], datetime],
    find: Callable[[str], tuple[FoundCitation, ...]],
    resolve: citations.Resolver,
    shared: Mapping[str, set[int]], credited: set[int] | None,
    citing: treatment.Geography, cluster_court: Mapping[int, str],
    geography: Mapping[str, treatment.Geography],
    pipeline: Pipeline, count: Counter,
    section_author_queue: _SectionAuthorQueue,
    section_form_queue: _SectionFormQueue,
) -> None:
    if present.canonical_text_sha256 is None:
        raise CaselawFailure("text-mismatch")
    if not present.sectioned:
        column, parsed = _read_original(host, store_root, present)
        section_rows, section_result = _section_rows(
            present.doc_id, pipeline.version, parsed, opinion_type=opinion_type,
            per_curiam=per_curiam, column=column,
        )
        anchor_rows, checked, disagreeing = _anchor_rows(
            present.doc_id, pipeline.version, parsed, section_result,
        )
        citation_rows = _citation_rows(
            present.doc_id, pipeline.version, parsed.text, section_rows, find, resolve,
        )
        pick_rows, signal_rows = _treatment_rows(
            present.doc_id, parsed.text, section_rows, citation_rows,
            shared, credited, citing, cluster_court, geography,
        )
        chunk_rows = _chunk_rows(
            present.doc_id, pipeline, parsed.text, section_rows, citation_rows, count,
        )
        record.write_walk(
            present.doc_id, pipeline.version, section_rows, anchor_rows,
            citation_rows, pick_rows, signal_rows, chunk_rows, clock(),
        )
        _queue_section_authors(section_author_queue, present.doc_id, section_rows, section_result, author)
        _queue_section_forms(section_form_queue, present.doc_id, section_rows, section_result)
        progress.sectioned += 1
        progress.anchored += 1
        progress.pgmap_checked += checked
        progress.pgmap_disagreeing += disagreeing
        progress.cited += 1
        progress.treated += 1
        progress.picked += len(pick_rows)
        progress.signalled += len(signal_rows)
        progress.chunked += 1
        return
    if present.sectioned and present.anchored:
        canonical = gideon.host.cas.get(
            host, present.canonical_text_sha256, root=store_root,
        )
        if isinstance(canonical, Problem):
            raise CaselawFailure("store")
        if hashlib.sha256(canonical).hexdigest() != present.canonical_text_sha256:
            raise CaselawFailure("text-mismatch")
        try:
            text = canonical.decode("utf-8")
        except UnicodeError as exc:
            raise CaselawFailure("text-mismatch", error=type(exc).__name__) from exc
        section_rows = record.read_sections(present.doc_id, pipeline.version)
        citation_rows = (
            record.read_citations(present.doc_id, pipeline.version) if present.cited else
            _citation_rows(present.doc_id, pipeline.version, text, section_rows, find, resolve)
        )
        pick_rows, signal_rows = ((), ()) if present.treated_at(pipeline.version) else _treatment_rows(
            present.doc_id, text, section_rows, citation_rows,
            shared, credited, citing, cluster_court, geography,
        )
        chunk_rows = () if present.chunked else _chunk_rows(
            present.doc_id, pipeline, text, section_rows, citation_rows, count,
        )
        if not present.cited:
            record.write_citations(present.doc_id, pipeline.version, citation_rows, clock())
            progress.cited += 1
        if not present.treated_at(pipeline.version):
            record.write_signals(present.doc_id, pipeline.version, pick_rows, signal_rows, clock())
            progress.treated += 1
            progress.picked += len(pick_rows)
            progress.signalled += len(signal_rows)
        if not present.chunked:
            record.write_chunks(present.doc_id, chunk_rows)
            progress.chunked += 1
        return
    column, parsed = _read_original(host, store_root, present)
    section_rows, section_result = _section_rows(
        present.doc_id, pipeline.version, parsed, opinion_type=opinion_type,
        per_curiam=per_curiam, column=column,
    )
    anchor_rows, checked, disagreeing = _anchor_rows(
        present.doc_id, pipeline.version, parsed, section_result,
    )
    recorded_sections = record.read_sections(present.doc_id, pipeline.version)
    citation_rows = (
        record.read_citations(present.doc_id, pipeline.version) if present.cited else
        _citation_rows(present.doc_id, pipeline.version, parsed.text, recorded_sections, find, resolve)
    )
    pick_rows, signal_rows = ((), ()) if present.treated_at(pipeline.version) else _treatment_rows(
        present.doc_id, parsed.text, recorded_sections, citation_rows,
        shared, credited, citing, cluster_court, geography,
    )
    chunk_rows = () if present.chunked else _chunk_rows(
        present.doc_id, pipeline, parsed.text, recorded_sections, citation_rows, count,
    )
    if not present.anchored:
        record.write_anchors(present.doc_id, pipeline.version, anchor_rows, clock())
        progress.anchored += 1
    progress.pgmap_checked += checked
    progress.pgmap_disagreeing += disagreeing
    if not present.cited:
        record.write_citations(present.doc_id, pipeline.version, citation_rows, clock())
        progress.cited += 1
    if not present.treated_at(pipeline.version):
        record.write_signals(present.doc_id, pipeline.version, pick_rows, signal_rows, clock())
        progress.treated += 1
        progress.picked += len(pick_rows)
        progress.signalled += len(signal_rows)
    if not present.chunked:
        record.write_chunks(present.doc_id, chunk_rows)
        progress.chunked += 1


@contextmanager
def _court_lock(path: Path) -> Iterator[None]:
    if path.is_symlink():
        raise CaselawFailure("stage-mismatch")
    descriptor = os.open(
        path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, fetch.PARTIAL_MODE,
    )
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CaselawFailure("busy") from exc
        os.fchmod(descriptor, fetch.PARTIAL_MODE)
        yield
    finally:
        os.close(descriptor)


def _backfill_en_banc(record: DocumentRecord, doc_id: str, cluster: _Cluster, progress: _Progress) -> None:
    record.write_en_banc(doc_id, cluster.en_banc)
    progress.en_banc_backfilled += 1
    progress.count_en_banc(cluster.en_banc_rule)


def _rewrite_precedential(
    record: DocumentRecord, previous: PresentRow, precedential: str, progress: _Progress,
) -> None:
    if previous.precedential != precedential:
        record.write_precedential(previous.doc_id, precedential)
        progress.precedential_rewritten += 1


def _mark_date_contradictions(
    record: DocumentRecord, source: str, snapshot_date: date, progress: _Progress,
) -> None:
    recorded = record.read_volume_dates(source, snapshot_date, progress.court)
    result = volumedates.check_dates(row for row, _ in recorded)
    contradicted: list[str] = []
    uncontradicted: list[str] = []
    for row, stored in recorded:
        verdict = result.by_doc[row.doc_id]
        if stored is not verdict:
            (contradicted if verdict else uncontradicted).append(row.doc_id)
    if contradicted or uncontradicted:
        record.write_date_contradictions(contradicted, uncontradicted)
    progress.date_contradiction_rows_written = len(contradicted) + len(uncontradicted)
    progress.date_contradicted_by_reporter = result.by_reporter


def ingest(
    work_root: Path, store_root: Path,
    label: str, snapshot: str, court: str, limit: int | None, job: int,
    record: DocumentRecord,
    *, courts: Mapping[str, Mapping[str, object]] | None = None,
    pipeline: str,
    map_input: dict[str, str] | None = None,
    snapshots_root: Path = fetch.SNAPSHOTS_ROOT,
    clock: Callable[[], datetime] = _clock,
    monotonic: Callable[[], float] = time.monotonic,
    find: Callable[[str], tuple[FoundCitation, ...]] | None = None,
    counter_loader: Callable[[TokenizerPin, Path], Counter] = load_counter,
) -> IngestCounts:
    """Stream one staged court into document rows and stored text objects."""

    started = monotonic()
    progress = _Progress(job, label, court, started, started, monotonic)
    try:
        geography = validate_arguments(label, snapshot, court, limit, courts, pipeline, map_input)
        # The gate is the ingest's alone: the index jobs parse their scope through the
        # grammar above with no map, and a gated court there is no refusal.
        if map_input is None and court in citations.PICK_COURTS:
            raise CaselawFailure("invalid")
        selected_pipeline = PIPELINES[pipeline]
        try:
            whole = staging.work_path(work_root, label, snapshot)
            staged = staging.read_record(whole / staging.STAGE_RECORD_NAME)
        except staging.StageFailure as exc:
            reason = "local" if exc.reason == "local" else "stage-mismatch"
            raise CaselawFailure(reason, error=exc.error) from exc
        if staged is None or not whole.is_dir():
            raise CaselawFailure("missing-stage")
        if (staged.label != label or staged.snapshot != snapshot
                or court not in staged.courts or set(geography) != set(staged.courts)):
            raise CaselawFailure("stage-mismatch")
        court_dir = whole / court
        if court_dir.is_symlink() or not court_dir.is_dir():
            raise CaselawFailure("stage-mismatch")
        lock_path = whole / f"{court}{LOCK_SUFFIX}"
        failure_path = whole / f"{court}.{CASELAW_FAILURE_NAME}"
        with _court_lock(lock_path):
            if failure_path.is_symlink():
                raise CaselawFailure("stage-mismatch")
            failure_path.unlink(missing_ok=True)
            try:
                dockets = _load_dockets(court_dir, progress)
                level = geography[court].level
                clusters = _load_clusters(court_dir, court, level, progress)
                reporter_cites, cite_map, cluster_court, appendix_only_clusters, shared = _load_cite_map(
                    whole, staged.courts, court, progress,
                )
                credited: dict[int, set[int]] = {}
                if court in citations.PICK_COURTS and map_input is not None:
                    candidates = {cluster for holders in shared.values() for cluster in holders}
                    shared = citations.one_case_keys(
                        shared, _load_case_facts(whole, staged.courts, candidates, progress),
                    )
                    credited = _load_credits(
                        snapshots_root, whole, staged, court, map_input, shared, progress, clock,
                    )
                if find is None:
                    try:
                        from gideon.casecite.adapter import find_citations
                    except ImportError as exc:
                        raise CaselawFailure("citations", error="ImportError") from exc
                    find = find_citations
                try:
                    count = counter_loader(selected_pipeline.tokenizer, MODELS_ROOT)
                except TokenizerProblem as exc:
                    raise CaselawFailure("tokenizer", error=exc.kind) from exc
                snapshot_date = date.fromisoformat(snapshot[-10:])
                source = snapshot[:-staging.DATE_SUFFIX_LENGTH]
                present = record.present(source, snapshot_date, court, pipeline)
                host = RealHost()
                section_author_queue: _SectionAuthorQueue = {}
                section_form_queue: _SectionFormQueue = {}
                with _table_rows(court_dir, "opinions", _OPINION_COLUMNS, progress) as (columns, rows):
                    for fields, _ in itertools.islice(rows, limit):
                        progress.seen += 1
                        opinion_id = _positive_integer(fields[columns["id"]], "opinions")
                        cluster_id = _positive_integer(fields[columns["cluster_id"]], "opinions")
                        per_curiam_value = fields[columns["per_curiam"]]
                        if per_curiam_value not in {"t", "f"}:
                            raise CaselawFailure("malformed", table="opinions", error="ValueError")
                        per_curiam = per_curiam_value == "t"
                        author = " ".join(fields[columns["author_str"]].split())
                        opinion_type = fields[columns["type"]]
                        previous = present.get(opinion_id)
                        cluster = clusters.get(cluster_id)
                        if previous is not None and not previous.citation_count_read:
                            if cluster is None:
                                raise CaselawFailure("stage-mismatch", table="opinions")
                            if cluster.citation_count is not None:
                                record.write_citation_count(previous.doc_id, cluster.citation_count)
                                progress.citation_count_backfilled += 1
                        if previous is not None and not previous.caption_family_names_read:
                            if cluster is None:
                                raise CaselawFailure("stage-mismatch", table="opinions")
                            if cluster.caption_family_names is not None:
                                record.write_caption_family_names(previous.doc_id, cluster.caption_family_names)
                                progress.caption_family_names_backfilled += 1
                        appendix_only = cluster_id in appendix_only_clusters
                        if previous is not None and previous.status == "ready" and not previous.named:
                            if cluster is None:
                                raise CaselawFailure("stage-mismatch", table="opinions")
                            record.write_name(previous.doc_id, cluster.case_name)
                            progress.named += 1
                        if previous is not None and previous.status == "ready" and not previous.flagged:
                            record.write_flag(previous.doc_id, per_curiam)
                            progress.flagged += 1
                        if previous is not None and previous.status == "ready" and not previous.authored:
                            record.write_author(previous.doc_id, author)
                            progress.authored += 1
                        if previous is not None and previous.status == "ready":
                            if cluster is None:
                                raise CaselawFailure("stage-mismatch", table="opinions")
                            if not previous.en_banc_read:
                                _backfill_en_banc(record, previous.doc_id, cluster, progress)
                            _rewrite_precedential(
                                record, previous, _cluster_precedential(cluster, level, appendix_only), progress,
                            )
                        if (previous is not None and previous.status == "ready"
                                and previous.sectioned
                                and (previous.section_authors_missing or previous.section_forms_missing)):
                            staged_text = {name: fields[columns[name]] for name in opiniontext.TEXT_SOURCES}
                            if not _backfill_section_readings(
                                record, previous, pipeline, staged_text,
                                opinion_type=opinion_type, per_curiam=per_curiam, author=author,
                                section_author_queue=section_author_queue, section_form_queue=section_form_queue,
                            ):
                                progress.section_author_mismatched += int(previous.section_authors_missing)
                                progress.section_form_mismatched += int(previous.section_forms_missing)
                        if (previous is not None and previous.status == "ready"
                                and not (previous.sectioned and previous.anchored
                                         and previous.cited and previous.treated_at(pipeline)
                                         and previous.chunked)):
                            _backfill(
                                record, host, store_root, previous,
                                opinion_type=opinion_type, per_curiam=per_curiam, author=author,
                                progress=progress, clock=clock, find=find,
                                resolve=cite_map.get, shared=shared, credited=credited.get(opinion_id),
                                citing=geography[court], cluster_court=cluster_court,
                                geography=geography,
                                pipeline=selected_pipeline, count=count,
                                section_author_queue=section_author_queue,
                                section_form_queue=section_form_queue,
                            )
                            continue
                        # Only a processing row is unfinished; every other status is final here.
                        if previous is not None and previous.status != "processing":
                            progress.present += 1
                            continue
                        if previous is not None and previous.attempts >= MAX_ATTEMPTS:
                            record.finish_failed(previous.doc_id, "interrupted", clock())
                            progress.failed += 1
                            progress.interrupted += 1
                            continue
                        chosen = opiniontext.choose({
                            name: fields[columns[name]] for name in opiniontext.TEXT_SOURCES
                        })
                        active_doc: str | None = None
                        try:
                            if previous is not None:
                                if cluster is None:
                                    raise CaselawFailure("stage-mismatch", table="opinions")
                                record.retry(previous.doc_id)
                                active_doc = previous.doc_id
                                progress.retried += 1
                                if not previous.en_banc_read:
                                    _backfill_en_banc(record, active_doc, cluster, progress)
                                _rewrite_precedential(
                                    record, previous, _cluster_precedential(cluster, level, appendix_only), progress,
                                )
                            else:
                                docket = dockets.get(cluster.docket_id) if cluster else None
                                if cluster is None or docket is None or docket.court != court:
                                    raise CaselawFailure("stage-mismatch", table="opinions")
                                doc_id = _document_id(opinion_id, snapshot_date)
                                record.begin(
                                    NewDocument(
                                        doc_id, "caselaw", source, snapshot_date,
                                        chosen[0] if chosen else None, clock(),
                                    ),
                                    NewOpinion(
                                        opinion_id, doc_id, court, cluster_id, docket.number,
                                        cluster.decided_date, cluster.approximate,
                                        _cluster_precedential(cluster, level, appendix_only),
                                        cluster.precedential_raw,
                                        tuple(reporter_cites.get(cluster_id, ())),
                                        opinion_type, cluster.case_name, per_curiam, author=author,
                                        en_banc=cluster.en_banc, citation_count=cluster.citation_count,
                                        caption_family_names=cluster.caption_family_names,
                                    ),
                                )
                                active_doc = doc_id
                                progress.count_en_banc(cluster.en_banc_rule)
                            _parse_opinion(
                                record, host, store_root, active_doc, chosen,
                                opinion_type, per_curiam, progress, clock,
                                find, cite_map.get, shared, credited.get(opinion_id),
                                geography[court], cluster_court, geography,
                                selected_pipeline, count,
                                author=author, section_author_queue=section_author_queue, section_form_queue=section_form_queue,
                            )
                        except CaselawFailure as exc:
                            if active_doc is not None and exc.reason in {
                                "store", "database", "local", "segmenter", "anchors",
                                "citations", "treatment", "chunker",
                            }:
                                with suppress(CaselawFailure, psycopg.Error):
                                    record.give_back(active_doc)
                            raise
                        except OSError as exc:
                            if active_doc is not None:
                                with suppress(CaselawFailure, psycopg.Error):
                                    record.give_back(active_doc)
                            raise CaselawFailure("local", error=type(exc).__name__) from exc
                if section_author_queue:
                    author_index = sectionauthors.build_index(record.read_court_authors(court))
                    for doc_id, pending in section_author_queue.items():
                        author_rows = []
                        for section in pending:
                            author, basis = sectionauthors.resolve(section.author, section.author_basis, author_index)
                            author_rows.append(sectionauthors.SectionAuthorRow(section.section_id, author, basis))
                        record.write_section_authors(doc_id, pipeline, tuple(author_rows))
                        progress.section_authored += 1
                for doc_id, pending_forms in section_form_queue.items():
                    record.write_section_forms(doc_id, pipeline, pending_forms)
                    progress.section_formed += 1
                    progress.section_forms_kept += sum(row.form is not None for row in pending_forms)
                if level == "circuit":
                    _mark_date_contradictions(record, source, snapshot_date, progress)
            except BaseException:
                # A close failure must not replace the refusal that ended the run.
                with suppress(CaselawFailure, psycopg.Error, OSError):
                    record.close()
                raise
            else:
                record.close()
        _log(progress, "end")
        return progress.counts()
    except CaselawFailure as exc:
        progress.error = exc.error or exc.reason
        _log(progress, "failed")
        raise
    except OSError as exc:
        progress.error = type(exc).__name__
        _log(progress, "failed")
        raise CaselawFailure("local", error=type(exc).__name__) from exc


def write_job_failure(
    work_root: Path, label: str, snapshot: str, court: str, job: int,
    failure: CaselawFailure, *, clock: Callable[[], datetime] = _clock,
) -> None:
    """Atomically file a safe failure beside a staged court when possible."""

    staging.write_court_failure(
        work_root, label, snapshot, court, job, failure,
        filename=CASELAW_FAILURE_NAME, prefix_court=True, clock=clock,
    )
