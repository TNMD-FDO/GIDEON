"""Court opinion ingest over fictitious staged files and a checked record."""

from __future__ import annotations

import bz2
import csv
import fcntl
import hashlib
import io
import json
import logging
import stat
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from dataclasses import astuple, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from unittest.mock import call, patch

import psycopg
from test_opinion_text import FICTIONAL_OPINION, cipher_text

from gideon.casecite.found import FoundCitation
from gideon.host import cas
from gideon.host.sysio import RealHost
from gideon.worker import (
    anchors,
    captionnames,
    caselaw,
    chunker,
    citations,
    enbanc,
    fetch,
    logs,
    opiniontext,
    pipeline,
    sectionauthors,
    sectionforms,
    sections,
    settings,
    staging,
    treatment,
    volumedates,
)
from gideon.worker.tokens import TokenizerProblem

DOCKET_COLUMNS = (
    "id", "date_created", "date_modified", "source", "appeal_from_str",
    "assigned_to_str", "referred_to_str", "panel_str", "date_last_index",
    "date_cert_granted", "date_cert_denied", "date_argued", "date_reargued",
    "date_reargument_denied", "date_filed", "date_terminated",
    "date_last_filing", "case_name_short", "case_name", "case_name_full", "slug",
    "docket_number", "docket_number_core", "pacer_case_id", "cause",
    "nature_of_suit", "jury_demand", "jurisdiction_type",
    "appellate_fee_status", "appellate_case_type_information", "mdl_status",
    "filepath_local", "filepath_ia", "filepath_ia_json", "ia_upload_failure_count",
    "ia_needs_upload", "ia_date_first_change", "view_count", "date_blocked",
    "blocked", "appeal_from_id", "assigned_to_id", "court_id", "idb_data_id",
    "originating_court_information_id", "referred_to_id", "federal_dn_case_type",
    "federal_dn_office_code", "federal_dn_judge_initials_assigned",
    "federal_dn_judge_initials_referred", "federal_defendant_number",
    "parent_docket_id", "docket_number_raw", "docket_number_source",
)
CLUSTER_COLUMNS = (
    "id", "date_created", "date_modified", "judges", "date_filed",
    "date_filed_is_approximate", "slug", "case_name_short", "case_name",
    "case_name_full", "scdb_id", "scdb_decision_direction", "scdb_votes_majority",
    "scdb_votes_minority", "source", "procedural_history", "attorneys",
    "nature_of_suit", "posture", "syllabus", "headnotes", "summary", "disposition",
    "history", "other_dates", "cross_reference", "correction", "citation_count",
    "precedential_status", "date_blocked", "blocked", "filepath_json_harvard",
    "filepath_pdf_harvard", "docket_id", "arguments", "headmatter",
)
CITATION_COLUMNS = (
    "id", "volume", "reporter", "page", "type", "cluster_id",
    "date_created", "date_modified",
)
OPINION_COLUMNS = (
    "id", "date_created", "date_modified", "author_str", "per_curiam",
    "joined_by_str", "type", "sha1", "page_count", "download_url", "local_path",
    "plain_text", "html", "html_lawbox", "html_columbia", "html_anon_2020",
    "xml_harvard", "xml_scan", "html_with_citations", "extracted_by_ocr",
    "author_id", "cluster_id",
)
EN_BANC_HEADMATTER = "The fictitious court is sitting en banc."
FICTITIOUS_CITATION_COUNT = 7
VOLUME_DATE_REPORTERS = ("F.3d", "F.2d")


def _cluster(**fields: str) -> dict[str, str]:
    return {
        "id": "100", "date_filed": "2099-01-01", "date_filed_is_approximate": "f",
        "precedential_status": "Published", "docket_id": "10",
        "case_name": "Fictitious Case", "case_name_full": "Fictitious Full Case",
        "case_name_short": "Fictitious", "judges": "", "other_dates": "", "headmatter": "",
        "citation_count": str(FICTITIOUS_CITATION_COUNT),
        **fields,
    }


def _opinion(opinion_id: str, cluster_id: str, **text: str) -> dict[str, str]:
    return {**dict.fromkeys(OPINION_COLUMNS, ""), "id": opinion_id,
            "cluster_id": cluster_id, "type": "020", "per_curiam": "f", **text}


def _doc_id(opinion_id: int, snapshot: date) -> str:
    return hashlib.sha256(f"caselaw\n{opinion_id}\n{snapshot.isoformat()}".encode()).hexdigest()


def _walk_citations(text: str) -> tuple[FoundCitation, ...]:
    fragment = "1 Example 2"
    start = text.index(fragment)
    return (FoundCitation(
        start, start + len(fragment), "full", "case", 0,
        "1", "Example", "2", fragment, None,
    ),)


@dataclass
class _Row:
    opinion_id: int
    court: str
    document: caselaw.NewDocument
    opinion: caselaw.NewOpinion | None
    status: str
    attempts: int
    sha256: str | None = None
    canonical_text_sha256: str | None = None
    failure_reason: str | None = None
    ingested_at: datetime | None = None
    anchored_at: datetime | None = None
    sections: dict[str, tuple[caselaw.NewSection, ...]] = field(default_factory=dict)
    section_authors: dict[str, dict[str, sectionauthors.SectionAuthorRow]] = field(default_factory=dict)
    section_forms: dict[str, dict[str, sectionforms.SectionFormRow]] = field(default_factory=dict)
    anchors: dict[str, tuple[caselaw.NewAnchor, ...]] = field(default_factory=dict)
    citations: dict[str, tuple[citations.NewCitation, ...]] = field(default_factory=dict)
    cited_at: datetime | None = None
    treatment_pattern_set: str | None = None
    treated_at: datetime | None = None
    treated_pipeline: str | None = None
    signals: dict[str, tuple[treatment.NewSignal, ...]] = field(default_factory=dict)
    chunks: tuple[chunker.NewChunk, ...] = field(default_factory=tuple)
    case_name: str | None = None
    per_curiam: bool | None = None
    author: str | None = field(default=None, repr=False)
    en_banc: bool | None = field(default=None, repr=False)
    citation_count: int | None = None
    caption_family_names: tuple[str | None, str | None] | None = field(default=None, repr=False)
    decided_date_contradicted: bool | None = None


class _Record:
    """Hold opinion rows while enforcing the record migrations' checks."""

    def __init__(self) -> None:
        self.rows: dict[int, _Row] = {}
        self.events: list[tuple[str, str]] = []
        self.present_calls: list[tuple[str, date, str, str]] = []
        self.volume_date_reads: list[tuple[str, date, str]] = []
        self.date_contradiction_writes: list[tuple[list[str], list[str]]] = []
        self.closed = 0
        self.fail_present: caselaw.CaselawFailure | None = None

    def _row(self, doc_id: str) -> _Row:
        return next(row for row in self.rows.values() if row.document.doc_id == doc_id)

    def _insert_signals(
        self, row: _Row, pipeline: str, signal_rows: tuple[treatment.NewSignal, ...],
    ) -> None:
        keys = {(signal.citation_id, signal.signal_source, signal.pattern_set)
                for rows in row.signals.values() for signal in rows}
        inserted = []
        for signal in signal_rows:
            key = signal.citation_id, signal.signal_source, signal.pattern_set
            if key not in keys:
                inserted.append(signal)
                keys.add(key)
        row.signals[pipeline] = row.signals.get(pipeline, ()) + tuple(inserted)

    def _check(self, row: _Row) -> None:
        assert 0 <= row.attempts <= caselaw.MAX_ATTEMPTS
        assert row.status in {"processing", "ready", "failed", "withdrawn"}
        assert (row.status == "processing") == (row.ingested_at is None)
        assert (row.status == "failed") == (row.failure_reason is not None)
        assert row.status == "ready" or row.canonical_text_sha256 is None
        assert row.status != "ready" or (
            row.sha256 is not None and row.canonical_text_sha256 is not None
        )
        assert row.status != "processing" or row.sha256 is None
        if row.failure_reason is not None:
            assert row.failure_reason in caselaw.DOCUMENT_FAILURE_REASONS
        if row.opinion is not None:
            assert row.opinion.doc_id == row.document.doc_id
        assert row.case_name is None or row.case_name == " ".join(row.case_name.split())
        assert row.author is None or row.author == " ".join(row.author.split())
        assert row.en_banc is None or type(row.en_banc) is bool
        assert row.status == "ready" or not row.sections
        assert row.status == "ready" or not row.anchors
        assert row.anchored_at is None or row.status == "ready"
        assert row.cited_at is None or row.status == "ready"
        assert (row.treatment_pattern_set is None) == (row.treated_at is None)
        assert (row.treatment_pattern_set is None) == (row.treated_pipeline is None)
        assert row.treated_at is None or row.cited_at is not None
        assert all(section.doc_id == row.document.doc_id
                   for rows in row.sections.values() for section in rows)
        assert all(anchor.doc_id == row.document.doc_id
                   for rows in row.anchors.values() for anchor in rows)
        assert all(citation.doc_id == row.document.doc_id
                   for rows in row.citations.values() for citation in rows)
        assert all(signal.doc_id == row.document.doc_id
                   for rows in row.signals.values() for signal in rows)
        assert all(chunk.doc_id == row.document.doc_id for chunk in row.chunks)

    def seed(
        self, opinion_id: int, status: str, attempts: int, *,
        court: str, source: str, snapshot: date, now: datetime,
        sectioned: bool | None = None, anchored: bool | None = None,
        cited: bool | None = None, chunked: bool | None = None,
        named: bool | None = None,
    ) -> _Row:
        document = caselaw.NewDocument(
            _doc_id(opinion_id, snapshot), "caselaw", source, snapshot, "plain_text", now,
        )
        if named is None:
            named = status == "ready"
        row = _Row(
            opinion_id, court, document, None, status, attempts,
            sha256="a" * 64 if status == "ready" else None,
            canonical_text_sha256="b" * 64 if status == "ready" else None,
            failure_reason="no-text" if status == "failed" else None,
            ingested_at=None if status == "processing" else now,
            anchored_at=now if (status == "ready" and anchored is not False) else None,
            case_name="" if named else None,
            per_curiam=False if status == "ready" else None,
            author="" if status == "ready" else None,
            en_banc=False if status in {"ready", "processing"} else None,
            citation_count=FICTITIOUS_CITATION_COUNT,
        )
        if sectioned is None:
            sectioned = status == "ready"
        if cited is None:
            cited = status == "ready" and sectioned
        if cited:
            row.cited_at = now
            row.treatment_pattern_set = treatment.PATTERN_SET_ID
            row.treated_at = now
            row.treated_pipeline = pipeline.PIPELINE_VERSION
        if sectioned:
            row.sections[pipeline.PIPELINE_VERSION] = (caselaw.NewSection(
                "c" * 64, document.doc_id, 0, "unknown", "none", 0, 1,
                None, None, None,
            ),)
        if chunked is None:
            chunked = status == "ready" and sectioned and anchored is not False and cited
        if chunked:
            row.chunks = (chunker.NewChunk(
                "d" * 64, document.doc_id, pipeline.PIPELINE_VERSION, 0,
                row.sections[pipeline.PIPELINE_VERSION][0].section_id,
                row.sections[pipeline.PIPELINE_VERSION][0].section_type,
                0, 1, hashlib.sha256(b"x").hexdigest(), 1,
            ),)
        self._check(row)
        self.rows[opinion_id] = row
        return row

    def present(
        self, source: str, snapshot_date: date, court: str, pipeline_version: str,
    ) -> dict[int, caselaw.PresentRow]:
        self.present_calls.append((source, snapshot_date, court, pipeline_version))
        if self.fail_present is not None:
            raise self.fail_present
        return {
            opinion_id: caselaw.PresentRow(
                row.document.doc_id, row.status, row.attempts, row.document.text_source,
                row.sha256, row.canonical_text_sha256, bool(row.sections.get(pipeline_version)),
                row.anchored_at is not None, row.cited_at is not None,
                row.treatment_pattern_set, row.treated_pipeline,
                any(chunk.pipeline == pipeline_version for chunk in row.chunks),
                row.case_name is not None,
                row.per_curiam is not None,
                row.author is not None,
                row.en_banc is not None,
                row.citation_count is not None,
                any(
                    section.typed_by in ("row", "line")
                    and section.section_type in {"concurrence", "dissent", "concurrence_dissent"}
                    and section.section_id not in row.section_authors.get(pipeline_version, {})
                    for section in row.sections.get(pipeline_version, ())
                ),
                any(
                    section.section_type in {"concurrence", "dissent", "concurrence_dissent"}
                    and section.section_id not in row.section_forms.get(pipeline_version, {})
                    for section in row.sections.get(pipeline_version, ())
                ),
                row.opinion.precedential if row.opinion is not None else "published",
                caption_family_names_read=row.caption_family_names is not None,
            )
            for opinion_id, row in self.rows.items()
            if row.document.source == source
            and row.document.source_snapshot == snapshot_date and row.court == court
        }

    def begin(self, document: caselaw.NewDocument, opinion: caselaw.NewOpinion) -> None:
        assert opinion.opinion_id not in self.rows
        row = _Row(
            opinion.opinion_id, opinion.court, document, opinion, "processing", 1,
            case_name=opinion.case_name, per_curiam=opinion.per_curiam, author=opinion.author,
            en_banc=opinion.en_banc, citation_count=opinion.citation_count,
            caption_family_names=opinion.caption_family_names,
        )
        self._check(row)
        self.rows[opinion.opinion_id] = row
        self.events.append(("begin", document.doc_id))

    def write_name(self, doc_id: str, case_name: str) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and row.case_name is None
        assert isinstance(case_name, str)
        row.case_name = case_name
        self._check(row)
        self.events.append(("named", doc_id))

    def write_flag(self, doc_id: str, per_curiam: bool) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and row.per_curiam is None
        row.per_curiam = per_curiam
        self._check(row)
        self.events.append(("flagged", doc_id))

    def write_author(self, doc_id: str, author: str) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and row.author is None
        assert isinstance(author, str)
        row.author = author
        self._check(row)
        self.events.append(("authored", doc_id))

    def write_en_banc(self, doc_id: str, en_banc: bool) -> None:
        row = self._row(doc_id)
        assert row.status in {"ready", "processing"} and row.en_banc is None
        assert type(en_banc) is bool
        row.en_banc = en_banc
        self._check(row)
        self.events.append(("en_banc", doc_id))

    def write_citation_count(self, doc_id: str, citation_count: int) -> None:
        row = self._row(doc_id)
        assert row.citation_count is None
        assert type(citation_count) is int
        row.citation_count = citation_count
        self._check(row)
        self.events.append(("citation_count", doc_id))

    def write_caption_family_names(self, doc_id: str, caption_family_names: tuple[str | None, str | None]) -> None:
        row = self._row(doc_id)
        assert row.caption_family_names is None
        assert len(caption_family_names) == 2 and any(caption_family_names)
        row.caption_family_names = caption_family_names
        self._check(row)
        self.events.append(("caption_family_names", doc_id))

    def write_precedential(self, doc_id: str, precedential: str) -> None:
        row = self._row(doc_id)
        assert row.status in {"ready", "processing"} and row.opinion is not None
        assert precedential in caselaw.PRECEDENTIAL_VALUES
        row.opinion = replace(row.opinion, precedential=precedential)
        self._check(row)
        self.events.append(("precedential", doc_id))

    def read_court_authors(self, court: str) -> tuple[str, ...]:
        self.events.append(("read_court_authors", court))
        return tuple(sorted({row.author for row in self.rows.values() if row.court == court and row.author}))

    def read_authored_section_ids(self, doc_id: str, pipeline: str) -> frozenset[str]:
        return frozenset(self._row(doc_id).section_authors.get(pipeline, {}))

    def write_section_authors(
        self, doc_id: str, pipeline: str, rows: tuple[sectionauthors.SectionAuthorRow, ...],
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "ready"
        section_ids = {section.section_id for section in row.sections[pipeline]}
        inserted = {section.section_id: section for section in rows}
        saved = row.section_authors.get(pipeline, {})
        assert rows and len(inserted) == len(rows)
        assert inserted.keys() <= section_ids and inserted.keys().isdisjoint(saved)
        assert all(section.author == " ".join(section.author.split()) and section.basis in sectionauthors.BASES
                   for section in rows)
        row.section_authors[pipeline] = saved | inserted
        self.events.append(("section_authored", doc_id))

    def read_formed_section_ids(self, doc_id: str, pipeline: str) -> frozenset[str]:
        return frozenset(self._row(doc_id).section_forms.get(pipeline, {}))

    def write_section_forms(
        self, doc_id: str, pipeline: str, rows: tuple[sectionforms.SectionFormRow, ...],
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "ready"
        section_ids = {section.section_id for section in row.sections[pipeline]
                       if section.section_type in {"concurrence", "dissent", "concurrence_dissent"}}
        inserted = {section.section_id: section for section in rows}
        saved = row.section_forms.get(pipeline, {})
        assert rows and len(inserted) == len(rows)
        assert inserted.keys() <= section_ids and inserted.keys().isdisjoint(saved)
        assert all(section.form is None or section.form in sectionforms.FORMS for section in rows)
        row.section_forms[pipeline] = saved | inserted
        self.events.append(("section_formed", doc_id))

    def read_volume_dates(
        self, source: str, snapshot_date: date, court: str,
    ) -> tuple[tuple[volumedates.VolumeDateRow, bool | None], ...]:
        self.volume_date_reads.append((source, snapshot_date, court))
        return tuple(
            (volumedates.VolumeDateRow(opinion.doc_id, opinion.cluster_id, opinion.decided_date, opinion.reporter_cites),
             row.decided_date_contradicted)
            for row in self.rows.values()
            if (opinion := row.opinion) is not None and opinion.court == court
            and row.document.source == source and row.document.source_snapshot == snapshot_date
        )

    def write_date_contradictions(self, contradicted: list[str], uncontradicted: list[str]) -> None:
        assert contradicted or uncontradicted
        self.date_contradiction_writes.append((contradicted.copy(), uncontradicted.copy()))
        for verdict, doc_ids in ((True, contradicted), (False, uncontradicted)):
            for doc_id in doc_ids:
                row = self._row(doc_id)
                assert row.opinion is not None and row.decided_date_contradicted is not verdict
                row.decided_date_contradicted = verdict

    def retry(self, doc_id: str) -> None:
        row = self._row(doc_id)
        assert row.status == "processing" and row.attempts < caselaw.MAX_ATTEMPTS
        row.attempts += 1
        self._check(row)
        self.events.append(("retry", doc_id))

    def give_back(self, doc_id: str) -> None:
        row = self._row(doc_id)
        assert row.status == "processing" and row.attempts > 0
        row.attempts -= 1
        self._check(row)
        self.events.append(("give_back", doc_id))

    def finish_ready(
        self, doc_id: str, pipeline: str, sha256: str, canonical_sha256: str, at: datetime,
        sections: tuple[caselaw.NewSection, ...], anchor_rows: tuple[caselaw.NewAnchor, ...],
        citation_rows: tuple[citations.NewCitation, ...],
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...],
        chunk_rows: tuple[chunker.NewChunk, ...],
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "processing"
        row.status = "ready"
        row.sha256 = sha256
        row.canonical_text_sha256 = canonical_sha256
        row.ingested_at = at
        row.anchored_at = at
        row.cited_at = at
        row.sections[pipeline] = sections
        row.anchors[pipeline] = anchor_rows
        row.citations[pipeline] = citation_rows
        self._insert_signals(row, pipeline, signal_rows)
        row.chunks += chunk_rows
        row.treatment_pattern_set = treatment.PATTERN_SET_ID
        row.treated_at = at
        row.treated_pipeline = pipeline
        self._check(row)
        self.events.append(("ready", doc_id))

    def write_walk(
        self, doc_id: str, pipeline: str,
        sections: tuple[caselaw.NewSection, ...], anchors: tuple[caselaw.NewAnchor, ...],
        citation_rows: tuple[citations.NewCitation, ...],
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...],
        chunk_rows: tuple[chunker.NewChunk, ...], at: datetime,
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and not row.sections.get(pipeline)
        row.sections[pipeline] = sections
        row.anchors[pipeline] = anchors
        row.citations[pipeline] = citation_rows
        self._insert_signals(row, pipeline, signal_rows)
        row.chunks += chunk_rows
        row.anchored_at = at
        row.cited_at = at
        row.treatment_pattern_set = treatment.PATTERN_SET_ID
        row.treated_at = at
        row.treated_pipeline = pipeline
        self._check(row)
        self.events.append(("walked", doc_id))

    def write_anchors(
        self, doc_id: str, pipeline: str, anchor_rows: tuple[caselaw.NewAnchor, ...], at: datetime,
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and row.anchored_at is None and not row.anchors.get(pipeline)
        row.anchors[pipeline] = anchor_rows
        row.anchored_at = at
        self._check(row)
        self.events.append(("anchored", doc_id))

    def read_sections(self, doc_id: str, pipeline: str) -> tuple[caselaw.NewSection, ...]:
        return self._row(doc_id).sections.get(pipeline, ())

    def write_citations(
        self, doc_id: str, pipeline: str,
        citation_rows: tuple[citations.NewCitation, ...], at: datetime,
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and row.sections.get(pipeline) and row.cited_at is None
        row.citations[pipeline] = citation_rows
        row.cited_at = at
        self._check(row)
        self.events.append(("cited", doc_id))

    def read_citations(self, doc_id: str, pipeline: str) -> tuple[citations.NewCitation, ...]:
        return self._row(doc_id).citations.get(pipeline, ())

    def write_signals(
        self, doc_id: str, pipeline: str,
        pick_rows: tuple[citations.NewPick, ...],
        signal_rows: tuple[treatment.NewSignal, ...], at: datetime,
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "ready" and row.cited_at is not None
        self._insert_signals(row, pipeline, signal_rows)
        row.treatment_pattern_set = treatment.PATTERN_SET_ID
        row.treated_at = at
        row.treated_pipeline = pipeline
        self._check(row)
        self.events.append(("treated", doc_id))

    def write_chunks(self, doc_id: str, chunk_rows: tuple[chunker.NewChunk, ...]) -> None:
        row = self._row(doc_id)
        assert row.status == "ready"
        assert not {chunk.pipeline for chunk in row.chunks} & {chunk.pipeline for chunk in chunk_rows}
        row.chunks += chunk_rows
        self._check(row)
        self.events.append(("chunked", doc_id))

    def finish_failed(
        self, doc_id: str, reason: str, at: datetime, sha256: str | None = None,
    ) -> None:
        row = self._row(doc_id)
        assert row.status == "processing"
        row.status = "failed"
        row.failure_reason = reason
        row.sha256 = sha256
        row.ingested_at = at
        self._check(row)
        self.events.append(("failed", doc_id))

    def close(self) -> None:
        self.closed += 1


class WorkerCaselaw(unittest.TestCase):
    """A staged court produces durable objects or named document and job failures."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.work_root = root / "work"
        self.store_root = root / "store"
        self.work_root.mkdir()
        self.store_root.mkdir(mode=cas.DIRECTORY_MODE)
        self.store_root.chmod(cas.DIRECTORY_MODE)
        self.label = "corpus-2099-01-01"
        self.snapshot = "fictional-dump-2099-01-02"
        self.snapshot_date = date(2099, 1, 2)
        self.source = "fictional-dump"
        self.court = "court1"
        self.staged_courts = [self.court]
        self.job = 41
        self.now = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
        self.whole = self.work_root / self.label / self.source
        self.court_dir = self.whole / self.court
        self.failure_path = self.whole / f"{self.court}.{caselaw.CASELAW_FAILURE_NAME}"
        self.lock_path = self.whole / f"{self.court}{caselaw.LOCK_SUFFIX}"
        self.record = _Record()
        self.pipeline = pipeline.PIPELINE_VERSION

    def _csv(
        self, table: str, columns: tuple[str, ...], rows: list[dict[str, str]],
        *, court_dir: Path | None = None,
    ) -> None:
        with ((court_dir or self.court_dir) / f"{table}.csv").open(
            "w", encoding="utf-8", newline="",
        ) as output:
            output.write(",".join(columns) + "\n")
            writer = csv.writer(
                output, delimiter=",", quotechar='"', escapechar="\\",
                doublequote=False, quoting=csv.QUOTE_ALL, lineterminator="\n",
            )
            for row in rows:
                writer.writerow([row.get(column, "") for column in columns])

    def stage(
        self, *, dockets: list[dict[str, str]] | None = None,
        clusters: list[dict[str, str]] | None = None,
        citations: list[dict[str, str]] | None = None,
        opinions: list[dict[str, str]] | None = None,
        record_courts: list[str] | None = None,
    ) -> None:
        if dockets is None:
            dockets = [{"id": "10", "docket_number": "23-A", "court_id": self.court}]
        if clusters is None:
            clusters = [_cluster()]
        if citations is None:
            citations = [{"id": "1", "cluster_id": "100", "volume": "1",
                          "reporter": "Example", "page": "2"}]
        if opinions is None:
            opinions = [_opinion("1", "100", xml_harvard="<opinion><p>Fiction.</p></opinion>")]
        self.court_dir.mkdir(parents=True, exist_ok=True)
        tables = {
            "dockets": (DOCKET_COLUMNS, dockets),
            "opinion-clusters": (CLUSTER_COLUMNS, clusters),
            "citations": (CITATION_COLUMNS, citations),
            "opinions": (OPINION_COLUMNS, opinions),
        }
        for table, (columns, rows) in tables.items():
            self._csv(table, columns, rows)
        counts = {table: len(rows) for table, (_, rows) in tables.items()}
        courts = [self.court] if record_courts is None else record_courts
        self.staged_courts = courts
        staging.write_record(self.whole / staging.STAGE_RECORD_NAME, staging.StageRecord(
            self.label, self.source, self.snapshot, courts,
            {table: {"path": f"{table}.csv.bz2", "sha256": "a" * 64, "size": 1}
             for table in staging.STAGE_TABLES},
            {"courts": len(courts), **counts},
            {court: dict(counts) for court in courts},
            self.job, 0.0, self.now.isoformat(),
        ))

    def run_ingest(self, *, limit: int | None = None, record: _Record | None = None,
                   monotonic: Callable[[], float] = time.monotonic,
                   find: Callable[[str], tuple[FoundCitation, ...]] = lambda _text: (),
                   courts: dict[str, dict[str, object]] | None = None,
                   pipeline_version: str | None = None,
                   map_input: dict[str, str] | None = None,
                   counter_loader: Callable[..., Callable[[str], int]] | None = None,
                   ) -> caselaw.IngestCounts:
        if courts is None:
            courts = {court: {"level": "circuit", "circuit": "ca6", "state": None}
                      for court in self.staged_courts}
        return caselaw.ingest(
            self.work_root, self.store_root,
            self.label, self.snapshot, self.court, limit, self.job,
            self.record if record is None else record,
            courts=courts, map_input=map_input, snapshots_root=self.work_root.parent,
            pipeline=self.pipeline if pipeline_version is None else pipeline_version,
            clock=lambda: self.now, monotonic=monotonic, find=find,
            counter_loader=counter_loader or (lambda _pin, _root: lambda text: len(text.split())),
        )

    def assert_failure(
        self, failure: caselaw.CaselawFailure, *, file: bool = True,
    ) -> None:
        caselaw.write_job_failure(
            self.work_root, self.label, self.snapshot, self.court, self.job,
            failure, clock=lambda: self.now,
        )
        if not file:
            self.assertFalse(self.failure_path.exists())
            return
        self.assertEqual(json.loads(self.failure_path.read_text()), {
            "schema": 1, "job": self.job, "court": self.court,
            "reason": failure.reason, "table": failure.table,
            "error": failure.error, "at": self.now.isoformat(),
        })
        self.assertEqual(stat.S_IMODE(self.failure_path.stat().st_mode), fetch.PARTIAL_MODE)

    def test_gated_court_requires_a_valid_map_before_writing(self) -> None:
        self.stage()
        before = set(self.whole.rglob("*"))
        with patch.object(citations, "PICK_COURTS", (self.court,)):
            for pin in (None, {"path": "../map", "sha256": "a" * 64}):
                with self.subTest(pin=pin), self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest(map_input=pin)
                self.assertEqual(raised.exception.reason, "invalid")
        self.assertEqual(set(self.whole.rglob("*")), before)
        self.assertEqual(self.record.rows, {})
        self.assertEqual(self.record.present_calls, [])

    def _map_input(self, rows: bytes) -> dict[str, str]:
        directory = self.work_root.parent / self.snapshot
        directory.mkdir()
        path = directory / "citation-map.csv.bz2"
        body = bz2.compress(b"citing_opinion_id,cited_opinion_id\n" + rows)
        digest = hashlib.sha256(body).hexdigest()
        path.write_bytes(body)
        fetch.write_record(path.with_name(path.name + fetch.RECORD_SUFFIX), fetch.FetchRecord(
            "whole", fetch.KEPT_FORM, "archive.example.test", f"/{path.name}",
            None, None, len(body), len(body), len(body), digest,
            self.now.isoformat(), 3, 0.0, 0,
        ))
        return {"path": path.name, "sha256": digest}

    def test_map_failures_name_the_map_before_tokenization_or_record_reads(self) -> None:
        self.stage()

        def refuse(reason: str, item: dict[str, str]) -> None:
            with self.assertRaises(caselaw.CaselawFailure) as raised:
                self.run_ingest(map_input=item, counter_loader=lambda *_: self.fail("tokenizer loaded"))
            failure = raised.exception
            self.assertEqual((failure.reason, failure.table), (reason, "citation-map"))
            self.assert_failure(failure)
            self.assertEqual(self.record.present_calls, [])
            self.assertEqual(self.record.rows, {})

        with patch.object(citations, "PICK_COURTS", (self.court,)):
            refuse("missing-input", {"path": "citation-map.csv.bz2", "sha256": "a" * 64})
            pin = self._map_input(b"1,broken\n")
            refuse("input-mismatch", {**pin, "sha256": "0" * 64})
            refuse("malformed", pin)

    def _stage_shared_cite(self, *, separate: bool = False) -> dict[str, str]:
        """Two clusters on one page: one case's on one docket, or two decisions on two."""

        self.stage(
            dockets=[
                {"id": "10", "docket_number": "23-A", "court_id": self.court},
                {"id": "11", "docket_number": "24-B", "court_id": self.court},
            ],
            opinions=[
                _opinion("1", "100", type="020lead", plain_text="We overruled 1 Example 2."),
                _opinion("2", "211", plain_text="Fictitious Quillmist."),
                _opinion("3", "322", plain_text="Imaginary Brookfern."),
            ],
            clusters=[
                _cluster(), _cluster(id="211", case_name="Quillmist"),
                _cluster(id="322", case_name="Brookfern", docket_id="11" if separate else "10"),
            ],
            citations=[
                {"id": "1", "cluster_id": "211", "volume": "1", "reporter": "Example", "page": "2"},
                {"id": "2", "cluster_id": "322", "volume": "1", "reporter": "Example", "page": "2"},
            ],
        )
        return self._map_input(b"1,3\n")

    def _assert_pick_write(self, arguments: tuple[object, ...]) -> None:
        row = self.record.rows[1]
        edge, = row.citations[self.pipeline]
        self.assertIsNone(edge.to_cluster)
        pick = citations.NewPick(edge.citation_id, row.document.doc_id, 322)
        hit, = (signal for signal in row.signals[self.pipeline] if signal.pattern_set == treatment.PATTERN_SET_ID)
        self.assertIn(((pick,), (hit,)), pairwise(arguments))
        self.assertEqual((hit.citation_id, hit.state, hit.no_state_reason), (edge.citation_id, "negative", None))

    def test_gated_ingest_refuses_without_map_then_picks_once_and_replays_without_writes(self) -> None:
        pin = self._stage_shared_cite()
        with patch.object(citations, "PICK_COURTS", (self.court,)):
            with self.assertRaises(caselaw.CaselawFailure) as raised:
                self.run_ingest(limit=1, find=_walk_citations)
            self.assertEqual(raised.exception.reason, "invalid")
            self.assertEqual(self.record.rows, {})
            self.assertEqual(self.record.events, [])
            self.assertEqual(self._objects(), set())
            with (
                patch.object(self.record, "finish_ready", wraps=self.record.finish_ready) as finish,
                self.assertLogs(caselaw.logger, level="INFO") as captured,
            ):
                counts = self.run_ingest(limit=1, find=_walk_citations, map_input=pin)
            finish.assert_called_once()
            self._assert_pick_write(finish.call_args.args)
            self.assertEqual((counts.ready, counts.picked, counts.signalled), (1, 1, 1))
            self.assertIn("action=caselaw_end", captured.output[-1])
            self.assertIn(f" picked={counts.picked} ", captured.output[-1])
            self.record.events.clear()
            again = self.run_ingest(limit=1, find=_walk_citations, map_input=pin)
            self.assertEqual((again.present, again.picked, again.treated, again.signalled), (1, 0, 0, 0))
            self.assertEqual(self.record.events, [])

    def test_separate_decisions_on_one_page_take_no_pick_though_the_map_credits_one(self) -> None:
        pin = self._stage_shared_cite(separate=True)
        with patch.object(citations, "PICK_COURTS", (self.court,)):
            counts = self.run_ingest(limit=1, find=_walk_citations, map_input=pin)
        row = self.record.rows[1]
        edge, = row.citations[self.pipeline]
        self.assertIsNone(edge.to_cluster)
        self.assertEqual((counts.ready, counts.picked), (1, 0))
        hit, = (signal for signal in row.signals[self.pipeline] if signal.pattern_set == treatment.PATTERN_SET_ID)
        self.assertEqual((hit.citation_id, hit.state, hit.no_state_reason), (edge.citation_id, None, "unresolved"))

    def test_unsectioned_backfill_writes_shared_pick_and_signal_with_walk(self) -> None:
        self._ready_from_original("We overruled 1 Example 2.", anchored=False)
        pin = self._stage_shared_cite()
        with (
            patch.object(citations, "PICK_COURTS", (self.court,)),
            patch.object(self.record, "write_walk", wraps=self.record.write_walk) as walk,
        ):
            counts = self.run_ingest(limit=1, find=_walk_citations, map_input=pin)
        self.assertEqual((counts.sectioned, counts.picked, counts.signalled), (1, 1, 1))
        walk.assert_called_once()
        self._assert_pick_write(walk.call_args.args)

    def test_unanchored_backfill_writes_pick_and_signal_together_after_rewalk(self) -> None:
        text = "We overruled 1 Example 2."
        row = self._ready_from_original(text, sectioned=True, anchored=False)
        row.cited_at = None
        row.treatment_pattern_set = None
        row.treated_at = None
        row.treated_pipeline = None
        row.sections[self.pipeline] = (caselaw.NewSection(
            "9" * 64, row.document.doc_id, 0, "majority", "line", 0, len(text), None, None, None,
        ),)
        pin = self._stage_shared_cite()
        with (
            patch.object(citations, "PICK_COURTS", (self.court,)),
            patch.object(self.record, "write_signals", wraps=self.record.write_signals) as write,
        ):
            counts = self.run_ingest(limit=1, find=_walk_citations, map_input=pin)
        self.assertEqual((counts.sectioned, counts.anchored, counts.cited, counts.picked), (0, 1, 1, 1))
        write.assert_called_once()
        self._assert_pick_write(write.call_args.args)

    def test_ungated_court_leaves_edge_unresolved_then_gated_backfill_reads_that_edge(self) -> None:
        pin = self._stage_shared_cite()
        with (
            patch.object(citations, "PICK_COURTS", ("othercourt",)),
            patch.object(treatment, "PATTERN_SET_ID", "fictional-treatment@12"),
            patch.object(caselaw, "_load_credits", side_effect=AssertionError("ungated map read")),
            patch.object(self.record, "finish_ready", wraps=self.record.finish_ready) as finish,
        ):
            counts = self.run_ingest(limit=1, find=_walk_citations, map_input=pin)
        row = self.record.rows[1]
        original = row.citations[self.pipeline]
        self.assertIsNone(original[0].to_cluster)
        self.assertEqual(counts.picked, 0)
        finish.assert_called_once()
        self.assertEqual(finish.call_args.args[8], ())
        self.assertEqual(row.signals[self.pipeline][0].no_state_reason, "unresolved")
        with (
            patch.object(citations, "PICK_COURTS", (self.court,)),
            patch.object(self.record, "read_citations", wraps=self.record.read_citations) as read,
            patch.object(self.record, "write_signals", wraps=self.record.write_signals) as write,
        ):
            counts = self.run_ingest(limit=1, find=lambda _: self.fail("adapter used"), map_input=pin)
        read.assert_called_once_with(row.document.doc_id, self.pipeline)
        self.assertIs(row.citations[self.pipeline], original)
        self.assertEqual((counts.cited, counts.picked, counts.signalled), (0, 1, 1))
        write.assert_called_once()
        self._assert_pick_write(write.call_args.args)

    def _objects(self) -> set[str]:
        return {path.name for path in self.store_root.rglob("*") if path.is_file()}

    def _ready_from_original(
        self, raw: str, *, column: str = "plain_text", sectioned: bool = False,
        anchored: bool = True,
    ) -> _Row:
        self.stage(opinions=[_opinion("1", "100", **{column: raw})])
        row = self.record.seed(
            1, "ready", 1, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now, sectioned=sectioned,
            anchored=anchored,
        )
        row.document = replace(row.document, text_source=column)
        original = cas.put(RealHost(), raw.encode(), root=self.store_root)
        assert isinstance(original, str)
        row.sha256 = original
        parsed = opiniontext.walk(column, raw)
        row.canonical_text_sha256 = hashlib.sha256(parsed.text.encode()).hexdigest()
        self.record._check(row)
        return row

    def _ready_without_citations(self, text: str) -> _Row:
        self.stage(opinions=[_opinion("1", "100", plain_text=text)])
        row = self.record.seed(
            1, "ready", 1, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now, cited=False,
        )
        canonical = cas.put(RealHost(), text.encode(), root=self.store_root)
        assert isinstance(canonical, str)
        row.canonical_text_sha256 = canonical
        row.sections[self.pipeline] = (caselaw.NewSection(
            "c" * 64, row.document.doc_id, 0, "majority", "line", 0, len(text),
            None, None, None,
        ),)
        self.record._check(row)
        return row

    def _ready_separate_opinions(self, *opinion_ids: int) -> tuple[_Row, ...]:
        self.stage(opinions=[
            _opinion(str(opinion_id), "100", type="020lead", author_str="Quillwhistle", plain_text=(
                "Fictitious majority.\n\nQUILLWHISTLE, J., dissenting.\n\nFictitious dissent."
                f"\n\nCONCURRENCE\n\nFictitious concurrence from opinion {opinion_id}."
            ))
            for opinion_id in opinion_ids
        ])
        counts = self.run_ingest()
        self.assertEqual((counts.section_authored, counts.section_formed, counts.section_forms_kept), (len(opinion_ids),) * 3)
        rows = tuple(self.record.rows[opinion_id] for opinion_id in opinion_ids)
        self.record.events.clear()
        return rows

    def _ready_without_section_authors(self, *opinion_ids: int) -> tuple[_Row, ...]:
        rows = self._ready_separate_opinions(*opinion_ids)
        for row in rows:
            row.section_authors.clear()
        self.assertTrue(all(row.section_forms for row in rows))
        return rows

    def _stage_volume_dates(self) -> None:
        middle = date.fromisoformat(_cluster()["date_filed"])
        late = middle + timedelta(days=volumedates.NEAR_DAYS + 1)
        floor = volumedates.VOLUME_FLOOR
        opinion_ids = range(1, floor + 1)
        self.stage(
            clusters=[_cluster(id=str(100 + i), date_filed=(late if i == 1 else middle).isoformat())
                      for i in opinion_ids],
            citations=[{"cluster_id": str(100 + i), "volume": "98765", "reporter": reporter, "page": str(i)}
                       for i in opinion_ids for reporter in VOLUME_DATE_REPORTERS],
            opinions=[_opinion(str(i), str(100 + i), plain_text="Fictitious opinion." if i < floor else "")
                      for i in opinion_ids],
        )

    def _stage_two_pipelines(
        self, *, opinion: dict[str, str] | None = None,
        clusters: list[dict[str, str]] | None = None,
        citations: list[dict[str, str]] | None = None,
    ) -> tuple[str, str]:
        current = caselaw.PIPELINES[self.pipeline]
        other = replace(current, version="1000.0.0")
        registry = patch.object(caselaw, "PIPELINES", {**caselaw.PIPELINES, other.version: other})
        registry.start()
        self.addCleanup(registry.stop)
        if opinion is None:
            opinion = _opinion(
                "1", "100", type="020lead", xml_harvard=(
                    '<opinion><p><page-number>*8</page-number>'
                    'We overruled 1 Example 2<footnotemark>1</footnotemark>.</p>'
                    '<footnote label="1"><p>Fictitious note.</p></footnote></opinion>'
                ),
            )
        self.stage(opinions=[opinion], clusters=clusters, citations=citations)
        return current.version, other.version

    def test_two_pipeline_walks_are_whole_isolated_and_have_distinct_ids(self) -> None:
        """Each pipeline owns a complete immutable walk."""

        first, second = self._stage_two_pipelines()
        self.assertEqual(self.run_ingest(find=_walk_citations).ready, 1)
        row = self.record.rows[1]
        first_walk = (row.sections[first], row.anchors[first], row.citations[first],
                      row.signals[first], tuple(row.chunks))
        before = row.status, row.attempts, row.sha256, row.canonical_text_sha256
        present = self.record.present(self.source, self.snapshot_date, self.court, second)[1]
        self.assertFalse(present.sectioned)
        self.assertFalse(present.chunked)
        self.assertFalse(present.treated_at(second))
        self.assertEqual(self.record.read_sections(row.document.doc_id, second), ())
        self.assertEqual(self.record.read_citations(row.document.doc_id, second), ())
        events = list(self.record.events)
        with patch.object(self.record, "write_walk", wraps=self.record.write_walk) as write_walk:
            counts = self.run_ingest(pipeline_version=second, find=_walk_citations)
        second_chunks = tuple(chunk for chunk in row.chunks if chunk.pipeline == second)
        write_walk.assert_called_once_with(
            row.document.doc_id, second, row.sections[second], row.anchors[second],
            row.citations[second], (), row.signals[second], second_chunks, self.now,
        )
        self.assertEqual((counts.ready, counts.retried, counts.sectioned, counts.anchored,
                          counts.cited, counts.treated, counts.chunked), (0, 0, 1, 1, 1, 1, 1))
        self.assertEqual(self.record.events, [*events, ("walked", row.document.doc_id)])
        self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256), before)
        self.assertEqual((row.sections[first], row.anchors[first], row.citations[first],
                          row.signals[first], tuple(chunk for chunk in row.chunks
                                                   if chunk.pipeline == first)), first_walk)
        self.assertEqual(set(row.sections), {first, second})
        self.assertEqual(set(row.anchors), {first, second})
        self.assertEqual(set(row.citations), {first, second})
        for version, other in ((first, second), (second, first)):
            with self.subTest(pipeline=version):
                present = self.record.present(self.source, self.snapshot_date, self.court, version)[1]
                self.assertTrue(present.sectioned and present.anchored and present.cited
                                and present.chunked and present.named and present.flagged)
                self.assertEqual(present.treated_at(version), version == second)
                section_rows = self.record.read_sections(row.document.doc_id, version)
                citation_rows = self.record.read_citations(row.document.doc_id, version)
                self.assertEqual(section_rows, row.sections[version])
                self.assertEqual(citation_rows, row.citations[version])
                self.assertEqual(len(section_rows), 2)
                self.assertEqual(len(citation_rows), 1)
                section_ids = {section.section_id for section in section_rows}
                self.assertTrue(section_ids.isdisjoint(
                    section.section_id for section in row.sections[other]
                ))
                self.assertTrue({cite.citation_id for cite in citation_rows}.isdisjoint(
                    cite.citation_id for cite in row.citations[other]
                ))
                self.assertTrue(row.anchors[version])
                self.assertTrue({anchor.anchor_id for anchor in row.anchors[version]}.isdisjoint(
                    anchor.anchor_id for anchor in row.anchors[other]
                ))
                self.assertEqual([(section.char_start, section.char_end) for section in section_rows],
                                 [(section.char_start, section.char_end) for section in row.sections[other]])
                self.assertEqual([(cite.char_start, cite.char_end) for cite in citation_rows],
                                 [(cite.char_start, cite.char_end) for cite in row.citations[other]])
                self.assertEqual([(anchor.char_start, anchor.char_end) for anchor in row.anchors[version]],
                                 [(anchor.char_start, anchor.char_end) for anchor in row.anchors[other]])
                self.assertTrue(all(section.parent_section_id in section_ids
                                    for section in section_rows if section.parent_section_id is not None))
                self.assertTrue(all(cite.section_id in section_ids for cite in citation_rows))
                chunks = tuple(chunk for chunk in row.chunks if chunk.pipeline == version)
                self.assertEqual({chunk.section_id for chunk in chunks}, section_ids)
                self.assertTrue(all(chunk.section_id in section_ids for chunk in chunks))

    def test_second_pipeline_text_mismatch_refuses_before_any_walk_write(self) -> None:
        """A new walk must reproduce the recorded canonical text."""

        first, second = self._stage_two_pipelines()
        self.run_ingest(find=_walk_citations)
        row = self.record.rows[1]
        changed = cas.put(RealHost(), b"Fictitious changed original.", root=self.store_root)
        assert isinstance(changed, str)
        row.sha256 = changed
        before = astuple(row)
        self.record.events.clear()
        with (patch.object(self.record, "write_walk", wraps=self.record.write_walk) as write_walk,
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest(pipeline_version=second, find=_walk_citations)
        self.assertEqual(raised.exception.reason, "text-mismatch")
        write_walk.assert_not_called()
        self.assertEqual(self.record.events, [])
        self.assertEqual(astuple(row), before)
        self.assertEqual(set(row.sections), {first})
        present = self.record.present(self.source, self.snapshot_date, self.court, second)[1]
        self.assertFalse(present.sectioned)
        self.assertFalse(present.chunked)

    def test_new_pattern_set_covers_both_versions_and_replay_inserts_no_signals(self) -> None:
        """Treatment completion belongs to both a set and a pipeline."""

        actor_reporter_cite = "3 Example 4"
        versions = self._stage_two_pipelines(
            opinion=_opinion("1", "100", type="020lead", plain_text=(
                f"Fictitious Quillwhistle, 1 Example 2 was overruled by Imaginary Moonquill, {actor_reporter_cite}."
            )),
            clusters=[_cluster(), _cluster(id="101", case_name="Imaginary Moonquill")],
            citations=[
                {"id": "1", "cluster_id": "100", "volume": "1", "reporter": "Example", "page": "2"},
                {"id": "2", "cluster_id": "101", "volume": "3", "reporter": "Example", "page": "4"},
            ],
        )

        def find(text: str) -> tuple[FoundCitation, ...]:
            start = text.index(actor_reporter_cite)
            return (*_walk_citations(text), FoundCitation(
                start, start + len(actor_reporter_cite), "full", "case", 1,
                "3", "Example", "4", actor_reporter_cite, None,
            ))

        for version in versions:
            self.run_ingest(pipeline_version=version, find=find)
        row = self.record.rows[1]
        original_signals = dict(row.signals)
        self.assertTrue(all(original_signals.values()))
        new_set = "fictional-treatment-patterns@1000"
        self.record.events.clear()
        with (patch.object(treatment, "PATTERN_SET_ID", new_set),
              patch.object(opiniontext, "canonical_text", side_effect=AssertionError("rewalk")),
              patch.object(self.record, "write_signals", wraps=self.record.write_signals) as write_signals):
            for version in versions:
                with self.subTest(pipeline=version):
                    present = self.record.present(self.source, self.snapshot_date, self.court, version)[1]
                    self.assertFalse(present.treated_at(version))
                    counts = self.run_ingest(
                        pipeline_version=version, find=lambda _text: self.fail("adapter used"),
                    )
                    self.assertEqual((counts.treated, counts.signalled, counts.sectioned), (1, 1, 0))
                    self.assertEqual(row.treated_pipeline, version)
                    self.assertEqual(row.treatment_pattern_set, new_set)
                    self.assertEqual(row.signals[version][:-1], original_signals[version])
                    signal = row.signals[version][-1]
                    cited, acting = row.citations[version]
                    self.assertEqual(signal.pattern_set, new_set)
                    self.assertEqual(signal.citation_id, cited.citation_id)
                    self.assertEqual(signal.actor_citation_id, acting.citation_id)
            before_replay = dict(row.signals)
            self.assertFalse(self.record.present(
                self.source, self.snapshot_date, self.court, versions[0],
            )[1].treated_at(versions[0]))
            self.assertEqual(self.run_ingest(pipeline_version=versions[0]).treated, 1)
            self.assertEqual(row.signals, before_replay)
            self.assertEqual(write_signals.call_count, 3)
            self.assertEqual(self.run_ingest(pipeline_version=versions[0]).treated, 0)
            self.assertEqual(write_signals.call_count, 3)
        self.assertEqual(self.record.events, [("treated", row.document.doc_id)] * 3)
        keys = [(signal.citation_id, signal.signal_source, signal.pattern_set)
                for signals in row.signals.values() for signal in signals]
        self.assertEqual(len(keys), len(set(keys)))

    def test_ready_null_flag_is_carried_from_dump_once_and_counted(self) -> None:
        """A carried false flag is distinct from an uncarried flag."""

        for value in ("t", "f"):
            with self.subTest(per_curiam=value):
                self.record = _Record()
                self.stage(opinions=[_opinion("1", "100", per_curiam=value)])
                row = self.record.seed(
                    1, "ready", 1, court=self.court, source=self.source,
                    snapshot=self.snapshot_date, now=self.now,
                )
                row.per_curiam = None
                self.assertFalse(self.record.present(
                    self.source, self.snapshot_date, self.court, self.pipeline,
                )[1].flagged)
                with (patch.object(self.record, "write_flag", wraps=self.record.write_flag) as write_flag,
                      self.assertLogs(caselaw.logger, level="INFO") as logged):
                    counts = self.run_ingest()
                    self.assertEqual((counts.flagged, counts.present, counts.ready), (1, 1, 0))
                    self.assertIs(row.per_curiam, value == "t")
                    self.assertEqual(self.run_ingest().flagged, 0)
                write_flag.assert_called_once_with(row.document.doc_id, value == "t")
                self.assertEqual(self.record.events, [("flagged", row.document.doc_id)])
                self.assertIn("flagged=1", logged.output[0])
                self.assertTrue(self.record.present(
                    self.source, self.snapshot_date, self.court, self.pipeline,
                )[1].flagged)

    def test_begun_opinion_carries_the_dump_flag(self) -> None:
        """The source flag is committed with a newly begun opinion."""

        for value in ("t", "f"):
            with self.subTest(per_curiam=value):
                self.record = _Record()
                self.stage(opinions=[_opinion(
                    "1", "100", per_curiam=value, plain_text="Fictitious opinion body.",
                )])
                with patch.object(self.record, "begin", wraps=self.record.begin) as begin:
                    counts = self.run_ingest()
                self.assertEqual((counts.ready, counts.flagged), (1, 0))
                begin.assert_called_once()
                self.assertIs(begin.call_args.args[1].per_curiam, value == "t")
                row = self.record.rows[1]
                assert row.opinion is not None
                self.assertIs(row.opinion.per_curiam, value == "t")

    def test_begun_opinions_carry_collapsed_and_blank_authors(self) -> None:
        self.stage(opinions=[
            _opinion("1", "100", author_str="  Judge  Fictícia\t", plain_text="Fictitious opinion."),
            _opinion("2", "100", author_str=" \t ", plain_text="Another fictitious opinion."),
        ])
        counts = self.run_ingest()
        self.assertEqual((counts.ready, counts.authored), (2, 0))
        for opinion_id, expected in ((1, "Judge Fictícia"), (2, "")):
            with self.subTest(opinion_id=opinion_id):
                row = self.record.rows[opinion_id]
                assert row.opinion is not None
                self.assertEqual(row.opinion.author, expected)
                self.assertEqual(row.author, expected)

    def test_separate_types_equal_the_segmenters(self) -> None:
        self.assertEqual(caselaw._SEPARATE_TYPES, sections._SEPARATE)

    def test_new_document_section_authors_use_the_courts_record_after_the_stream(self) -> None:
        name = "Quillwhistle"
        self.stage(opinions=[
            _opinion("1", "100", type="020lead", plain_text=(
                f"Fictitious court reasoning.\n\n{name.upper()}, J., dissenting.\n\nFictitious dissent."
                "\n\nCONCURRENCE\n\nFictitious concurrence."
            )),
            _opinion("2", "100", type="040dissent", author_str=f"  {name.upper()}\t", plain_text="Fictitious row dissent."),
            _opinion("3", "100", plain_text="Justice Mosswicket, concurring.\n\nFictitious reasoning."),
            _opinion("4", "100", type="030concurrence", author_str=name, plain_text="Fictitious row concurrence."),
            _opinion("5", "100", type="035concurrenceinpart", author_str=" \t ", plain_text="Fictitious separate opinion."),
        ])
        read_volume_dates = self.record.read_volume_dates

        def read_while_locked(
            source: str, snapshot_date: date, court: str,
        ) -> tuple[tuple[volumedates.VolumeDateRow, bool | None], ...]:
            self.assertEqual(self.record.closed, 0)
            self.assertEqual(set(self.record.rows), {1, 2, 3, 4, 5})
            self.assertTrue(all(self.record.rows[i].section_authors[self.pipeline] for i in (1, 2, 3, 4, 5)))
            self.assertTrue(all(self.record.rows[i].section_forms[self.pipeline] for i in (1, 2, 3, 4, 5)))
            with self.lock_path.open("r+") as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return read_volume_dates(source, snapshot_date, court)

        with patch.object(self.record, "read_volume_dates", side_effect=read_while_locked) as read:
            counts = self.run_ingest()
        read.assert_called_once_with(self.source, self.snapshot_date, self.court)
        self.assertEqual((counts.ready, counts.section_authored, counts.section_author_mismatched), (5, 5, 0))
        self.assertEqual((counts.section_formed, counts.section_forms_kept, counts.section_form_mismatched), (5, 2, 0))
        first, second, third, fourth, fifth = (self.record.rows[opinion_id] for opinion_id in (1, 2, 3, 4, 5))
        majority, dissent, concurrence = first.sections[self.pipeline]
        self.assertEqual((majority.typed_by, dissent.typed_by, concurrence.typed_by), ("row", "line", "line"))
        self.assertEqual(tuple(first.section_authors[self.pipeline].values()), (
            sectionauthors.SectionAuthorRow(dissent.section_id, name, "recorded"),
            sectionauthors.SectionAuthorRow(concurrence.section_id, "", "no_author_line"),
        ))
        self.assertEqual(tuple(first.section_forms[self.pipeline].values()), (
            sectionforms.SectionFormRow(dissent.section_id, "dissenting"),
            sectionforms.SectionFormRow(concurrence.section_id, None),
        ))
        for row, section_type, recorded_author, kept_author, basis in (
            (second, "dissent", name.upper(), name, "recorded"),
            (fourth, "concurrence", name, name, "written"),
            (fifth, "concurrence_dissent", "", "", "no_recorded_author"),
        ):
            with self.subTest(section_type=section_type):
                section, = row.sections[self.pipeline]
                self.assertEqual((section.section_type, section.typed_by, row.author), (section_type, "row", recorded_author))
                self.assertEqual(tuple(row.section_authors[self.pipeline].values()), (
                    sectionauthors.SectionAuthorRow(section.section_id, kept_author, basis),
                ))
                self.assertEqual(tuple(row.section_forms[self.pipeline].values()), (
                    sectionforms.SectionFormRow(section.section_id, None),
                ))
        third_section, = third.sections[self.pipeline]
        self.assertEqual(tuple(third.section_authors[self.pipeline].values()), (
            sectionauthors.SectionAuthorRow(third_section.section_id, "Mosswicket", "written"),
        ))
        self.assertEqual(tuple(third.section_forms[self.pipeline].values()), (
            sectionforms.SectionFormRow(third_section.section_id, "concurring"),
        ))
        self.assertEqual(self.record.events, [
            ("begin", first.document.doc_id), ("ready", first.document.doc_id),
            ("begin", second.document.doc_id), ("ready", second.document.doc_id),
            ("begin", third.document.doc_id), ("ready", third.document.doc_id),
            ("begin", fourth.document.doc_id), ("ready", fourth.document.doc_id),
            ("begin", fifth.document.doc_id), ("ready", fifth.document.doc_id),
            ("read_court_authors", self.court), ("section_authored", first.document.doc_id),
            ("section_authored", second.document.doc_id), ("section_authored", third.document.doc_id),
            ("section_authored", fourth.document.doc_id), ("section_authored", fifth.document.doc_id),
            ("section_formed", first.document.doc_id), ("section_formed", second.document.doc_id),
            ("section_formed", third.document.doc_id), ("section_formed", fourth.document.doc_id),
            ("section_formed", fifth.document.doc_id),
        ])
        self.assertEqual(self.record.closed, 1)

    def test_new_element_typed_forms_include_null_readings_and_skip_footnotes(self) -> None:
        form = "concurring in part and concurring in the judgment"
        self.stage(opinions=[_opinion("1", "100", xml_harvard=(
            '<casebody><opinion type="concurrence"><author>Justice Quillwhistle,</author>'
            f'<p>{form}. Fictitious reasoning.</p>'
            '<footnote label="1"><p>Fictitious note.</p></footnote><p>Fictitious reasoning resumes.</p></opinion>'
            '<opinion type="dissent"><p>Fictitious dissent.</p></opinion></casebody>'
        ))])
        with patch.object(self.record, "read_court_authors", side_effect=AssertionError("forms need no author index")):
            counts = self.run_ingest()
            row = self.record.rows[1]
            first, footnote, resumed, dissent = row.sections[self.pipeline]
            self.assertEqual([(section.section_type, section.typed_by) for section in (first, footnote, resumed, dissent)], [
                ("concurrence", "element"), ("footnote", "markup"), ("concurrence", "element"), ("dissent", "element"),
            ])
            self.assertEqual(tuple(row.section_forms[self.pipeline].values()), (
                sectionforms.SectionFormRow(first.section_id, form),
                sectionforms.SectionFormRow(resumed.section_id, form),
                sectionforms.SectionFormRow(dissent.section_id, None),
            ))
            self.assertEqual(row.section_authors, {})
            self.assertEqual((counts.section_formed, counts.section_forms_kept, counts.section_form_mismatched), (1, 2, 0))
            self.assertEqual(self.record.events, [
                ("begin", row.document.doc_id), ("ready", row.document.doc_id), ("section_formed", row.document.doc_id),
            ])
            self.record.events.clear()
            second = self.run_ingest()
            self.assertEqual((second.present, second.section_formed, second.section_forms_kept, second.section_form_mismatched),
                             (1, 0, 0, 0))
            self.assertEqual(self.record.events, [])
            del row.section_forms[self.pipeline][dissent.section_id]
            present = self.record.present(self.source, self.snapshot_date, self.court, self.pipeline)[row.opinion_id]
            self.assertFalse(present.section_authors_missing)
            self.assertTrue(present.section_forms_missing)
            third = self.run_ingest()
        self.assertEqual((third.present, third.section_formed, third.section_forms_kept, third.section_form_mismatched),
                         (1, 1, 0, 0))
        self.assertEqual(row.section_forms[self.pipeline][dissent.section_id], sectionforms.SectionFormRow(dissent.section_id, None))
        self.assertEqual(self.record.events, [("section_formed", row.document.doc_id)])

    def test_marks_an_installed_circuit_and_keeps_the_reporter_counts_on_replay(self) -> None:
        self._stage_volume_dates()
        self.run_ingest()
        rows = list(self.record.rows.values())
        opinions = [row.opinion for row in rows]
        for row in rows:
            row.decided_date_contradicted = None
        self.record.volume_date_reads.clear()
        self.record.date_contradiction_writes.clear()

        expected_counts = {volumedates.REPORTERS[reporter]: 1 for reporter in VOLUME_DATE_REPORTERS}
        with (
            patch.object(cas, "get", side_effect=AssertionError("no store read")),
            patch.object(opiniontext, "choose", side_effect=AssertionError("no staged text read")),
            self.assertLogs(caselaw.logger, level="INFO") as logged,
        ):
            first = self.run_ingest()
            replay = self.run_ingest()

        self.assertEqual(first.present, len(rows))
        self.assertEqual(first.date_contradiction_rows_written, len(rows))
        self.assertEqual(replay.date_contradiction_rows_written, 0)
        self.assertEqual(first.date_contradicted_by_reporter, expected_counts)
        self.assertEqual(replay.date_contradicted_by_reporter, expected_counts)
        self.assertEqual([row.decided_date_contradicted for row in rows], [True] + [False] * (len(rows) - 1))
        self.assertEqual([row.opinion for row in rows], opinions)
        self.assertEqual(rows[-1].status, "failed")
        self.assertEqual(self.record.volume_date_reads, [(self.source, self.snapshot_date, self.court)] * 2)
        self.assertEqual(self.record.date_contradiction_writes, [
            ([rows[0].document.doc_id], [row.document.doc_id for row in rows[1:]]),
        ])
        end_lines = [line for line in logged.output if "action=caselaw_end " in line]
        reporter_counts = ",".join(f"{reporter}={count}" for reporter, count in sorted(expected_counts.items()))
        for line, writes in zip(end_lines, (len(rows), 0), strict=True):
            self.assertIn(
                f"en_banc_by_rule=- date_contradiction_rows_written={writes} "
                f"date_contradicted_by_reporter={reporter_counts} ", line,
            )

    def test_leaves_the_supreme_courts_dates_unread(self) -> None:
        self._stage_volume_dates()
        counts = self.run_ingest(courts={self.court: {"level": "scotus", "circuit": None, "state": None}})

        self.assertEqual(counts.seen, volumedates.VOLUME_FLOOR)
        self.assertEqual(self.record.volume_date_reads, [])
        self.assertEqual(self.record.date_contradiction_writes, [])
        self.assertTrue(all(row.decided_date_contradicted is None for row in self.record.rows.values()))
        self.assertEqual((counts.date_contradiction_rows_written, counts.date_contradicted_by_reporter), (0, {}))

    def test_bounded_ingest_uses_the_record_as_its_volume_grows(self) -> None:
        self._stage_volume_dates()
        floor = volumedates.VOLUME_FLOOR
        partial = self.run_ingest(limit=floor - 1)
        late = self.record.rows[1]
        self.assertEqual(partial.seen, floor - 1)
        self.assertEqual(partial.date_contradiction_rows_written, floor - 1)
        self.assertEqual(partial.date_contradicted_by_reporter, {})
        self.assertIs(late.decided_date_contradicted, False)

        self.record.date_contradiction_writes.clear()
        at_floor = self.run_ingest(limit=floor)
        last = self.record.rows[floor]
        self.assertIs(late.decided_date_contradicted, True)
        self.assertIs(last.decided_date_contradicted, False)
        self.assertEqual(at_floor.date_contradiction_rows_written, 2)
        self.assertEqual(self.record.date_contradiction_writes, [([late.document.doc_id], [last.document.doc_id])])

        narrower = self.run_ingest(limit=1)
        self.assertEqual(narrower.seen, 1)
        self.assertEqual(narrower.date_contradiction_rows_written, 0)
        self.assertEqual(narrower.date_contradicted_by_reporter, at_floor.date_contradicted_by_reporter)
        self.assertIs(late.decided_date_contradicted, True)

    def test_unauthored_ready_row_is_authored_without_store_reads_or_an_attempt(self) -> None:
        for value, expected in (("  Fictícia  ", "Fictícia"), (" \t ", "")):
            with self.subTest(author_str=value):
                self.record = _Record()
                self.stage(opinions=[_opinion("1", "100", author_str=value)])
                row = self.record.seed(
                    1, "ready", 1, court=self.court, source=self.source,
                    snapshot=self.snapshot_date, now=self.now,
                )
                row.author = None
                original_state = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)
                self.assertEqual(self._objects(), set())
                with (
                    patch.object(cas, "get", side_effect=AssertionError("no store read")),
                    patch.object(opiniontext, "canonical_text", side_effect=AssertionError("no text walk")),
                ):
                    counts = self.run_ingest()
                    self.assertEqual((counts.authored, counts.present, counts.ready), (1, 1, 0))
                    self.assertEqual(row.author, expected)
                    self.assertEqual(self.record.events, [("authored", row.document.doc_id)])
                    self.record.events.clear()
                    replay = self.run_ingest()
                    self.assertEqual((replay.authored, replay.present, replay.ready), (0, 1, 0))
                self.assertEqual(self.record.events, [])
                self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256),
                                 original_state)
                self.assertEqual(self._objects(), set())

    def test_unauthored_ready_row_is_authored_before_its_missing_pass(self) -> None:
        row = self._ready_without_citations("Fictitious uncited opinion.")
        row.author = None
        attempts = row.attempts
        counts = self.run_ingest()
        self.assertEqual((counts.authored, counts.cited, counts.present), (1, 1, 0))
        self.assertEqual((row.author, row.attempts), ("", attempts))
        self.assertEqual(self.record.events, [
            (event, row.document.doc_id) for event in ("authored", "cited", "treated", "chunked")
        ])

    def test_circuit_opinions_in_an_admitted_cluster_begin_true(self) -> None:
        self.stage(clusters=[_cluster(headmatter=EN_BANC_HEADMATTER)], opinions=[
            _opinion("1", "100", type="020lead", plain_text="Fictitious lead opinion."),
            _opinion("2", "100", type="040dissent", plain_text="Fictitious separate opinion."),
        ])
        with patch.dict(enbanc.ENABLED, {self.court: ("headmatter_phrase",)}, clear=True):
            counts = self.run_ingest()
        self.assertEqual((counts.ready, counts.en_banc_backfilled, counts.en_banc_true), (2, 0, 2))
        self.assertEqual(counts.en_banc_by_rule, {"headmatter_phrase": 2})
        for row in self.record.rows.values():
            assert row.opinion is not None
            self.assertIs(row.opinion.en_banc, True)
            self.assertIs(row.en_banc, True)

    def test_scotus_opinion_begins_false_without_reading_the_cluster_fields(self) -> None:
        self.court = "scotus"
        self.court_dir = self.whole / self.court
        self.stage(clusters=[_cluster(headmatter=EN_BANC_HEADMATTER)])
        with (
            patch.dict(enbanc.ENABLED, {self.court: ("headmatter_phrase",)}, clear=True),
            patch.object(enbanc, "read_cluster", side_effect=AssertionError("no non-circuit read")),
            patch.object(citations, "PICK_COURTS", ()),
        ):
            counts = self.run_ingest(courts={self.court: {"level": "scotus", "circuit": None, "state": None}})
        self.assertEqual((counts.ready, counts.en_banc_backfilled, counts.en_banc_true), (1, 0, 0))
        self.assertEqual(counts.en_banc_by_rule, {})
        row = self.record.rows[1]
        assert row.opinion is not None
        self.assertIs(row.opinion.en_banc, False)
        self.assertIs(row.en_banc, False)

    def test_complete_ready_opinion_gets_en_banc_once_without_store_reads_or_an_attempt(self) -> None:
        for expected, headmatter in ((True, EN_BANC_HEADMATTER), (False, "Fictitious panel.")):
            with self.subTest(en_banc=expected):
                self.record = _Record()
                self.stage(clusters=[_cluster(headmatter=headmatter)])
                row = self.record.seed(
                    1, "ready", 1, court=self.court, source=self.source,
                    snapshot=self.snapshot_date, now=self.now,
                )
                row.en_banc = None
                original = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)
                self.assertEqual(self._objects(), set())
                with (
                    patch.dict(enbanc.ENABLED, {self.court: ("headmatter_phrase",)}, clear=True),
                    patch.object(cas, "get", side_effect=AssertionError("no store read")),
                    patch.object(opiniontext, "choose", side_effect=AssertionError("no staged text read")),
                    patch.object(opiniontext, "walk", side_effect=AssertionError("no walk")),
                ):
                    counts = self.run_ingest()
                    self.assertEqual((counts.present, counts.ready, counts.en_banc_backfilled), (1, 0, 1))
                    self.assertEqual(counts.en_banc_true, int(expected))
                    self.assertEqual(counts.en_banc_by_rule, {"headmatter_phrase": 1} if expected else {})
                    self.assertIs(row.en_banc, expected)
                    self.assertEqual(self.record.events, [("en_banc", row.document.doc_id)])
                    self.record.events.clear()
                    replay = self.run_ingest()
                self.assertEqual((replay.present, replay.ready, replay.en_banc_backfilled), (1, 0, 0))
                self.assertEqual((replay.en_banc_true, replay.en_banc_by_rule), (0, {}))
                self.assertEqual(self.record.events, [])
                self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256), original)
                self.assertEqual(self._objects(), set())

    def test_ready_opinion_gets_en_banc_after_author_and_before_missing_pass(self) -> None:
        row = self._ready_without_citations("Fictitious uncited opinion.")
        row.author = None
        row.en_banc = None
        attempts = row.attempts
        with patch.dict(enbanc.ENABLED, clear=True):
            counts = self.run_ingest()
        self.assertEqual((counts.authored, counts.en_banc_backfilled, counts.cited, counts.present), (1, 1, 1, 0))
        self.assertIs(row.en_banc, False)
        self.assertEqual(row.attempts, attempts)
        self.assertEqual(self.record.events, [
            (event, row.document.doc_id) for event in ("authored", "en_banc", "cited", "treated", "chunked")
        ])

    def test_retry_writes_en_banc_before_parsing_the_processing_opinion(self) -> None:
        self.stage(clusters=[_cluster(headmatter=EN_BANC_HEADMATTER)], opinions=[
            _opinion("1", "100", plain_text="Fictitious recovered opinion."),
        ])
        row = self.record.seed(
            1, "processing", 1, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now,
        )
        row.en_banc = None
        canonical_text = opiniontext.canonical_text

        def parse(column: str, raw: str) -> opiniontext.Parsed:
            self.assertIs(row.en_banc, True)
            self.assertEqual(self.record.events, [("retry", row.document.doc_id), ("en_banc", row.document.doc_id)])
            return canonical_text(column, raw)

        with (
            patch.dict(enbanc.ENABLED, {self.court: ("headmatter_phrase",)}, clear=True),
            patch.object(opiniontext, "canonical_text", side_effect=parse),
        ):
            counts = self.run_ingest()
        self.assertEqual((counts.retried, counts.ready, counts.en_banc_backfilled, counts.en_banc_true), (1, 1, 1, 1))
        self.assertEqual(counts.en_banc_by_rule, {"headmatter_phrase": 1})
        self.assertEqual((row.status, row.attempts), ("ready", 2))
        self.assertIs(row.en_banc, True)
        self.assertEqual(self.record.events, [
            (event, row.document.doc_id) for event in ("retry", "en_banc", "ready")
        ])

    def test_opinion_with_unread_en_banc_and_no_cluster_refuses_without_an_attempt(self) -> None:
        for status in ("ready", "processing"):
            with self.subTest(status=status):
                self.record = _Record()
                self.stage(clusters=[])
                row = self.record.seed(
                    1, status, 1, court=self.court, source=self.source,
                    snapshot=self.snapshot_date, now=self.now,
                )
                row.en_banc = None
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual((raised.exception.reason, raised.exception.table), ("stage-mismatch", "opinions"))
                self.assert_failure(raised.exception)
                self.assertEqual((row.status, row.attempts, row.en_banc), (status, 1, None))
                self.assertEqual(self.record.events, [])
                self.assertEqual(self._objects(), set())

    def test_citation_counts_are_begun_per_cluster_in_circuit_and_scotus_ingest(self) -> None:
        """Each sibling opinion is begun holding its staged cluster's count."""

        clusters = [
            _cluster(),
            _cluster(id="101", citation_count="0"),
            _cluster(id="102", citation_count=""),
            _cluster(id="103", citation_count=" \t"),
        ]
        opinions = [
            _opinion("1", "100", plain_text="Fictitious majority."),
            _opinion("2", "100", type="040", plain_text="Fictitious dissent."),
            _opinion("3", "101", plain_text="Fictitious uncited opinion."),
            _opinion("4", "102", plain_text="Fictitious opinion with a blank count."),
            _opinion("5", "103", plain_text="Fictitious opinion with a whitespace count."),
        ]
        for court, level, circuit in ((self.court, "circuit", "ca6"), ("scotus", "scotus", None)):
            with self.subTest(court=court), patch.object(citations, "PICK_COURTS", ()):
                self.court = court
                self.court_dir = self.whole / court
                self.record = _Record()
                self.stage(clusters=clusters, opinions=opinions)
                counts = self.run_ingest(courts={court: {"level": level, "circuit": circuit, "state": None}})
                self.assertEqual(counts.ready, len(opinions))
                self.assertEqual((counts.citation_count_backfilled, counts.citation_count_positive,
                                  counts.citation_count_zero, counts.citation_count_blank), (0, 1, 1, 2))
                for opinion_id, expected in enumerate((FICTITIOUS_CITATION_COUNT, FICTITIOUS_CITATION_COUNT,
                                                       0, None, None), start=1):
                    with self.subTest(opinion_id=opinion_id):
                        row = self.record.rows[opinion_id]
                        assert row.opinion is not None
                        self.assertEqual(row.opinion.citation_count, expected)
                        self.assertEqual(row.citation_count, expected)
                        self.assertIs(type(row.citation_count), type(expected))

    def test_citation_count_fills_ready_and_failed_rows_once_without_reading_text(self) -> None:
        """A recorded row lacking its count is filled in place, its text unread and no attempt spent."""

        self.stage(
            clusters=[_cluster(), _cluster(id="101", citation_count="0"), _cluster(id="102", citation_count="")],
            opinions=[_opinion(str(index), str(cluster_id), plain_text="Fictitious opinion.")
                      for index, cluster_id in enumerate((100, 101, 102), start=1)],
        )
        rows = [
            self.record.seed(index, status, 1, court=self.court, source=self.source,
                             snapshot=self.snapshot_date, now=self.now)
            for index, status in enumerate(("ready", "failed", "ready"), start=1)
        ]
        for row in rows:
            row.citation_count = None
        original = [replace(row) for row in rows]
        with (
            patch.object(cas, "get", side_effect=AssertionError("no store read")),
            patch.object(opiniontext, "choose", side_effect=AssertionError("no staged text read")),
        ):
            first = self.run_ingest()
            self.assertEqual((first.present, first.ready, first.failed, first.retried), (3, 0, 0, 0))
            self.assertEqual((first.citation_count_backfilled, first.citation_count_positive,
                              first.citation_count_zero, first.citation_count_blank), (2, 1, 1, 1))
            self.assertEqual(self.record.events, [("citation_count", row.document.doc_id) for row in rows[:2]])
            self.record.events.clear()
            replay = self.run_ingest()
        self.assertEqual(replay, replace(first, citation_count_backfilled=0))
        self.assertEqual(self.record.events, [])
        self.assertEqual(rows, [replace(original[0], citation_count=FICTITIOUS_CITATION_COUNT),
                                replace(original[1], citation_count=0), original[2]])
        self.assertEqual(self._objects(), set())

    def test_citation_count_is_filled_before_a_retry_or_interruption(self) -> None:
        """An unfinished row takes its count before its retry or its interruption."""

        self.stage(opinions=[
            _opinion("1", "100", plain_text="Fictitious recovered opinion."),
            _opinion("2", "100", plain_text="Fictitious interrupted opinion."),
        ])
        bound = caselaw.MAX_ATTEMPTS
        retry, interrupted = [
            self.record.seed(index, "processing", attempts, court=self.court, source=self.source,
                             snapshot=self.snapshot_date, now=self.now)
            for index, attempts in enumerate((bound - 1, bound), start=1)
        ]
        retry.citation_count = None
        interrupted.citation_count = None
        counts = self.run_ingest()
        self.assertEqual((counts.citation_count_backfilled, counts.retried, counts.ready,
                          counts.failed, counts.interrupted), (2, 1, 1, 1, 1))
        self.assertEqual((retry.status, retry.attempts, retry.citation_count),
                         ("ready", bound, FICTITIOUS_CITATION_COUNT))
        self.assertEqual((interrupted.status, interrupted.attempts, interrupted.failure_reason,
                          interrupted.citation_count), ("failed", bound, "interrupted", FICTITIOUS_CITATION_COUNT))
        self.assertEqual(self.record.events, [
            ("citation_count", retry.document.doc_id), ("retry", retry.document.doc_id),
            ("ready", retry.document.doc_id), ("citation_count", interrupted.document.doc_id),
            ("failed", interrupted.document.doc_id),
        ])

    def test_unread_citation_count_requires_its_staged_cluster_before_finishing(self) -> None:
        self.stage(clusters=[])
        row = self.record.seed(
            1, "processing", caselaw.MAX_ATTEMPTS, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now,
        )
        row.citation_count = None
        original = replace(row)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table), ("stage-mismatch", "opinions"))
        self.assert_failure(raised.exception)
        self.assertEqual(row, original)
        self.assertEqual(self.record.events, [])
        self.assertEqual(self._objects(), set())

    def test_caption_family_names_are_begun_per_cluster_at_each_court_level(self) -> None:
        clusters = [
            _cluster(case_name="Ada Quillwhistle v. Bea Mosswicket",
                     headmatter="<parties>Ada QUILLWHISTLE v. Bea MOSSWICKET</parties>"),
            _cluster(id="101", case_name="", case_name_full="Fictitious Company v. Cora Thistlewick",
                     headmatter="<parties>FICTITIOUS COMPANY v. Cora THISTLEWICK</parties>"),
            _cluster(id="102"),
            _cluster(id="103", case_name="Dora Frostwick v. Fictitious Company",
                     headmatter="<parties>Dora FROSTWICK v. FICTITIOUS COMPANY</parties>"),
        ]
        opinions = [
            _opinion("1", "100", plain_text="Fictitious majority."),
            _opinion("2", "100", type="040", plain_text="Fictitious dissent."),
            _opinion("3", "101"),
            _opinion("4", "102", plain_text="Fictitious opinion."),
        ]
        for level in sorted(treatment.LEVELS):
            with self.subTest(level=level):
                self.record = _Record()
                self.stage(clusters=clusters, opinions=opinions)
                counts = self.run_ingest(courts={self.court: {
                    "level": level, "circuit": "ca6" if level == "circuit" else None,
                    "state": "CA" if level.startswith("state_") else None,
                }})
                self.assertEqual((counts.caption_family_names_backfilled, counts.caption_family_names_read,
                                  counts.caption_family_names_none), (0, 3, 1))
                self.assertEqual((counts.ready, counts.failed), (3, 1))
                for opinion_id, expected in enumerate((
                    ("Quillwhistle", "Mosswicket"), ("Quillwhistle", "Mosswicket"), (None, "Thistlewick"), None,
                ), start=1):
                    row = self.record.rows[opinion_id]
                    assert row.opinion is not None
                    self.assertEqual(row.opinion.caption_family_names, expected)
                    self.assertEqual(row.caption_family_names, expected)
                self.assertFalse(any(event == "caption_family_names" for event, _ in self.record.events))

    def test_caption_family_names_fill_ready_and_failed_rows_once_without_reading_text(self) -> None:
        pair = ("Quillwhistle", None)
        self.stage(
            clusters=[_cluster(case_name="Ada Quillwhistle v. Fictitious Company",
                               headmatter="<parties>Ada QUILLWHISTLE v. FICTITIOUS COMPANY</parties>"),
                      _cluster(id="101")],
            opinions=[_opinion(str(index), str(cluster_id), plain_text="Fictitious opinion.")
                      for index, cluster_id in enumerate((100, 100, 100, 101), start=1)],
        )
        rows = [self.record.seed(index, status, 1, court=self.court, source=self.source,
                                 snapshot=self.snapshot_date, now=self.now)
                for index, status in enumerate(("ready", "failed", "ready", "ready"), start=1)]
        rows[2].caption_family_names = (None, "Mosswicket")
        original = [replace(row) for row in rows]
        with (
            patch.object(cas, "get", side_effect=AssertionError("no store read")),
            patch.object(opiniontext, "choose", side_effect=AssertionError("no staged text read")),
            self.assertLogs(caselaw.logger, level="INFO") as logged,
        ):
            first = self.run_ingest()
            self.assertEqual((first.present, first.ready, first.failed, first.retried), (4, 0, 0, 0))
            self.assertEqual((first.caption_family_names_backfilled, first.caption_family_names_read,
                              first.caption_family_names_none), (2, 1, 1))
            self.assertEqual(self.record.events, [("caption_family_names", row.document.doc_id) for row in rows[:2]])
            self.record.events.clear()
            replay = self.run_ingest()
        self.assertEqual(replay, replace(first, caption_family_names_backfilled=0))
        self.assertEqual(self.record.events, [])
        self.assertEqual(rows, [replace(original[0], caption_family_names=pair),
                                replace(original[1], caption_family_names=pair), *original[2:]])
        self.assertEqual(self._objects(), set())
        end_lines = [line for line in logged.output if "action=caselaw_end" in line]
        self.assertEqual(len(end_lines), 2)
        for line, filled in zip(end_lines, (2, 0), strict=True):
            self.assertIn(f"caption_family_names_backfilled={filled} caption_family_names_read=1 "
                          f"caption_family_names_none=1 caption_names_rule={captionnames.CAPTION_NAMES_RULE}", line)
        for line in logged.output:
            self.assertNotIn("Quillwhistle", line)
            self.assertNotIn("QUILLWHISTLE", line)
            self.assertNotIn("Mosswicket", line)

    def test_caption_family_names_fill_before_retry_or_interruption(self) -> None:
        pair = (None, "Thistlewick")
        self.stage(clusters=[_cluster(case_name="Fictitious Company v. Cora Thistlewick",
                                     headmatter="<parties>FICTITIOUS COMPANY v. Cora THISTLEWICK</parties>")],
                   opinions=[_opinion("1", "100", plain_text="Fictitious recovered opinion."),
                             _opinion("2", "100", plain_text="Fictitious interrupted opinion.")])
        bound = caselaw.MAX_ATTEMPTS
        retry, interrupted = [self.record.seed(index, "processing", attempts, court=self.court, source=self.source,
                                               snapshot=self.snapshot_date, now=self.now)
                              for index, attempts in enumerate((bound - 1, bound), start=1)]
        retry.case_name = "Fictitious Company v. Cora Thistlewick"
        retry.per_curiam = False
        retry.author = ""
        counts = self.run_ingest()
        self.assertEqual((counts.caption_family_names_backfilled, counts.retried, counts.ready,
                          counts.failed, counts.interrupted), (2, 1, 1, 1, 1))
        self.assertEqual((retry.status, retry.attempts, retry.caption_family_names), ("ready", bound, pair))
        self.assertEqual((interrupted.status, interrupted.failure_reason, interrupted.caption_family_names),
                         ("failed", "interrupted", pair))
        self.assertEqual(self.record.events, [
            ("caption_family_names", retry.document.doc_id), ("retry", retry.document.doc_id),
            ("ready", retry.document.doc_id), ("caption_family_names", interrupted.document.doc_id),
            ("failed", interrupted.document.doc_id),
        ])
        self.record.events.clear()
        self.assertEqual(self.run_ingest().caption_family_names_backfilled, 0)
        self.assertEqual(self.record.events, [])

    def test_unread_caption_family_names_require_the_staged_cluster_before_finishing(self) -> None:
        self.stage(clusters=[])
        row = self.record.seed(1, "failed", caselaw.MAX_ATTEMPTS, court=self.court, source=self.source,
                               snapshot=self.snapshot_date, now=self.now)
        original = replace(row)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table), ("stage-mismatch", "opinions"))
        self.assertEqual(row, original)
        self.assertEqual(self.record.events, [])

    def test_new_document_citations_finish_with_the_mark_and_failed_has_none(self) -> None:
        text = "We overruled 1 Example 2."
        self.stage(opinions=[
            _opinion("1", "100", plain_text=text, type="020lead"),
            _opinion("2", "100"),
        ])

        def find(source: str) -> tuple[FoundCitation, ...]:
            fragment = "1 Example 2"
            start = source.index(fragment)
            return (FoundCitation(
                start, start + len(fragment), "full", "case", 0,
                "1", "Example", "2", fragment, None,
            ),)

        counts = self.run_ingest(find=find)
        self.assertEqual((counts.ready, counts.failed, counts.cited,
                          counts.treated, counts.signalled), (1, 1, 1, 1, 1))
        ready, failed = self.record.rows[1], self.record.rows[2]
        self.assertEqual(ready.cited_at, self.now)
        self.assertEqual(len(ready.citations[self.pipeline]), 1)
        edge = ready.citations[self.pipeline][0]
        self.assertEqual((edge.raw_cite, edge.to_cluster, edge.doc_id),
                         ("1 Example 2", 100, ready.document.doc_id))
        self.assertEqual(edge.section_id, ready.sections[self.pipeline][0].section_id)
        self.assertEqual(ready.treatment_pattern_set, treatment.PATTERN_SET_ID)
        self.assertEqual(ready.treated_at, self.now)
        self.assertEqual(len(ready.signals[self.pipeline]), 1)
        self.assertEqual((ready.signals[self.pipeline][0].citation_id, ready.signals[self.pipeline][0].state),
                         (edge.citation_id, "negative"))
        self.assertEqual(text[ready.signals[self.pipeline][0].char_start:ready.signals[self.pipeline][0].char_end],
                         "overruled")
        self.assertIsNone(failed.cited_at)
        self.assertEqual(failed.citations.get(self.pipeline, ()), ())
        self.assertIsNone(failed.treated_at)

    def test_label_wide_map_resolves_other_court_and_counts_ambiguous_keys(self) -> None:
        text = "We overruled 5 Other 6 and 7 Shared 8."
        self.stage(
            opinions=[_opinion("1", "100", plain_text=text, type="020lead")],
            record_courts=[self.court, "court2"],
            citations=[{"id": "1", "cluster_id": "100", "volume": "7",
                        "reporter": "Shared", "page": "8"}],
        )
        second = self.whole / "court2"
        second.mkdir()
        self._csv("citations", CITATION_COLUMNS, [
            {"id": "2", "cluster_id": "200", "volume": "5",
             "reporter": "Other", "page": "6"},
            {"id": "3", "cluster_id": "201", "volume": "7",
             "reporter": "Shared", "page": "8"},
        ], court_dir=second)

        def find(source: str) -> tuple[FoundCitation, ...]:
            return tuple(
                FoundCitation(
                    source.index(fragment), source.index(fragment) + len(fragment),
                    "full", "case", index, volume, reporter, page, fragment, None,
                )
                for index, (fragment, volume, reporter, page) in enumerate((
                    ("5 Other 6", "5", "Other", "6"),
                    ("7 Shared 8", "7", "Shared", "8"),
                ))
            )

        with self.assertLogs(caselaw.logger, level="INFO") as captured:
            self.run_ingest(find=find, courts={
                self.court: {"level": "circuit", "circuit": "ca6", "state": None},
                "court2": {"level": "circuit", "circuit": "ca5", "state": None},
            })
        row = self.record.rows[1]
        self.assertEqual(tuple(edge.to_cluster for edge in row.citations.get(self.pipeline, ())), (200, None))
        self.assertEqual(tuple((signal.state, signal.no_state_reason)
                               for signal in row.signals.get(self.pipeline, ())),
                         (("caution", None), (None, "unresolved")))
        self.assertEqual(row.opinion.reporter_cites if row.opinion else None,
                         ("7 Shared 8",))
        self.assertIn("ambiguous=1", captured.output[-1])
        self.assertNotIn("Shared", captured.output[-1])
        second.joinpath("citations.csv").unlink()
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest(find=find)
        self.assertEqual(raised.exception.reason, "stage-mismatch")

    def test_citation_only_backfill_reads_canonical_without_rewalk(self) -> None:
        text = "We overruled 1 Example 2."
        row = self._ready_without_citations(text)

        def find(source: str) -> tuple[FoundCitation, ...]:
            fragment = "1 Example 2"
            start = source.index(fragment)
            return (FoundCitation(
                start, start + len(fragment), "full", "case", 0,
                "1", "Example", "2", fragment, None,
            ),)

        with patch.object(opiniontext, "canonical_text", side_effect=AssertionError("rewalk")):
            counts = self.run_ingest(find=find)
        self.assertEqual((counts.sectioned, counts.anchored, counts.cited, row.attempts),
                         (0, 0, 1, 1))
        self.assertEqual(self.record.events, [
            ("cited", row.document.doc_id), ("treated", row.document.doc_id),
            ("chunked", row.document.doc_id),
        ])
        self.assertEqual(row.cited_at, self.now)
        self.assertEqual(row.citations[self.pipeline][0].to_cluster, 100)
        self.assertEqual((counts.treated, counts.signalled), (1, 1))
        self.assertEqual(row.signals[self.pipeline][0].citation_id, row.citations[self.pipeline][0].citation_id)
        self.assertEqual(self.run_ingest(find=find).present, 1)
        self.assertEqual(self.record.events, [
            ("cited", row.document.doc_id), ("treated", row.document.doc_id),
            ("chunked", row.document.doc_id),
        ])

        second = _Record()
        self.record = second
        altered = self._ready_without_citations(text)
        with (patch("gideon.worker.caselaw.gideon.host.cas.get", return_value=b"altered"),
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest(find=find)
        self.assertEqual(raised.exception.reason, "text-mismatch")
        self.assertIsNone(altered.cited_at)
        self.assertEqual(self.record.events, [])

    def test_treatment_only_backfill_reads_recorded_edges_without_rewalk(self) -> None:
        text = "We overruled 1 Example 2."
        row = self._ready_from_original(text, sectioned=True)
        canonical = cas.put(RealHost(), text.encode(), root=self.store_root)
        assert isinstance(canonical, str)
        row.canonical_text_sha256 = canonical
        row.sections[self.pipeline] = (caselaw.NewSection(
            "d" * 64, row.document.doc_id, 0, "majority", "line", 0, len(text),
            None, None, None,
        ),)
        start = text.index("1 Example 2")
        row.citations[self.pipeline] = (citations.NewCitation(
            "e" * 64, row.document.doc_id, 0, start, start + len("1 Example 2"),
            row.sections[self.pipeline][0].section_id, "majority", "case_cite", "full",
            "1 Example 2", "1 Example 2", None, None, 100,
            "fictional-edges",
        ),)
        row.treatment_pattern_set = None
        row.treated_at = None
        row.treated_pipeline = None
        before = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)
        with patch.object(opiniontext, "canonical_text", side_effect=AssertionError("rewalk")):
            counts = self.run_ingest(find=lambda _text: self.fail("adapter used"))
        self.assertEqual((counts.cited, counts.treated, counts.signalled), (0, 1, 1))
        self.assertEqual((row.status, row.attempts, row.sha256,
                          row.canonical_text_sha256), before)
        self.assertEqual(self.record.events, [("treated", row.document.doc_id)])
        self.assertEqual((row.signals[self.pipeline][0].citation_id, row.signals[self.pipeline][0].state),
                         (row.citations[self.pipeline][0].citation_id, "negative"))
        self.assertEqual(self.run_ingest().present, 1)
        self.assertEqual(self.record.events, [("treated", row.document.doc_id)])

        row.treatment_pattern_set = "fictional-older-pattern"
        row.treated_at = self.now
        row.signals[self.pipeline] = ()
        self.assertEqual(self.run_ingest().treated, 1)
        self.assertEqual(row.treatment_pattern_set, treatment.PATTERN_SET_ID)

    def test_chunks_only_backfill_reads_stored_text_sections_and_citations(self) -> None:
        text = "Fictitious 1 Example 2 citation."
        row = self._ready_from_original(text, sectioned=True)
        canonical = cas.put(RealHost(), text.encode(), root=self.store_root)
        assert isinstance(canonical, str)
        row.canonical_text_sha256 = canonical
        row.sections[self.pipeline] = (replace(row.sections[self.pipeline][0], char_end=len(text)),)
        start = text.index("1 Example 2")
        row.citations[self.pipeline] = (citations.NewCitation(
            "e" * 64, row.document.doc_id, 0, start, start + len("1 Example 2"),
            row.sections[self.pipeline][0].section_id, row.sections[self.pipeline][0].section_type, "case_cite",
            "full", "1 Example 2", "1 Example 2", None, None, 100,
            "fictional-edges",
        ),)
        row.chunks = ()
        with (
            patch.object(opiniontext, "canonical_text", side_effect=AssertionError("rewalk")),
            patch.object(self.record, "read_sections", wraps=self.record.read_sections) as read_sections,
            patch.object(self.record, "read_citations", wraps=self.record.read_citations) as read_citations,
        ):
            counts = self.run_ingest(find=lambda _text: self.fail("adapter used"))
        read_sections.assert_called_once_with(row.document.doc_id, self.pipeline)
        read_citations.assert_called_once_with(row.document.doc_id, self.pipeline)
        self.assertEqual((counts.chunked, counts.ready, counts.retried, row.attempts),
                         (1, 0, 0, 1))
        self.assertEqual(self.record.events, [("chunked", row.document.doc_id)])
        self.assertTrue(row.chunks)
        self.assertEqual(next(iter(row.chunks)).content_hash,
                         hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(self.run_ingest().present, 1)
        self.assertEqual(self.record.events, [("chunked", row.document.doc_id)])

    def test_pipeline_and_tokenizer_refuse_before_any_record_read(self) -> None:
        self.stage()
        for version, reason in (("bad", "invalid"), ("9.9.9", "pipeline")):
            with self.subTest(version=version), self.assertRaises(caselaw.CaselawFailure) as raised:
                self.run_ingest(pipeline_version=version)
            self.assertEqual(raised.exception.reason, reason)
        calls: list[tuple[object, Path]] = []

        def refuse(pin: object, root: Path) -> Callable[[str], int]:
            calls.append((pin, root))
            raise TokenizerProblem("vocab.json", "mismatch")

        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest(counter_loader=refuse)
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("tokenizer", "mismatch"))
        self.assertEqual(calls, [(pipeline.PIPELINES[self.pipeline].tokenizer,
                                  caselaw.MODELS_ROOT)])
        self.assertEqual(self.record.present_calls, [])
        self.assertEqual(self.record.rows, {})

    def test_chunker_defect_gives_back_and_files_only_its_class(self) -> None:
        sentinel = "PRIVATE_CHUNKER_SENTINEL"
        self.stage(opinions=[_opinion("1", "100", plain_text=sentinel)])
        with (
            patch.object(chunker, "chunk", side_effect=RuntimeError(sentinel)),
            self.assertLogs(caselaw.logger, level="INFO") as logged,
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("chunker", "RuntimeError"))
        self.assertEqual(self.record.rows[1].attempts, 0)
        self.assertEqual([event for event, _ in self.record.events], ["begin", "give_back"])
        self.assert_failure(raised.exception)
        self.assertNotIn(sentinel, self.failure_path.read_text())
        self.assertNotIn(sentinel, "\n".join(logged.output))

    def test_counter_loads_once_for_the_court_and_chunks_bind_pipeline(self) -> None:
        self.stage(opinions=[
            _opinion("1", "100", plain_text="Fictitious first opinion."),
            _opinion("2", "100", plain_text="Fictitious second opinion."),
        ])
        calls: list[tuple[object, Path]] = []

        def load(pin: object, root: Path) -> Callable[[str], int]:
            calls.append((pin, root))
            return lambda text: len(text.split())

        with self.assertLogs(caselaw.logger, level="INFO") as logged:
            counts = self.run_ingest(counter_loader=load)
        self.assertEqual(calls, [(pipeline.PIPELINES[self.pipeline].tokenizer,
                                  caselaw.MODELS_ROOT)])
        self.assertEqual((counts.ready, counts.chunked), (2, 2))
        self.assertIn("chunked=2", logged.output[-1])
        for row in self.record.rows.values():
            self.assertEqual({chunk.pipeline for chunk in row.chunks}, {self.pipeline})
            self.assertEqual({chunk.section_id for chunk in row.chunks},
                             {section.section_id for section in row.sections.get(self.pipeline, ())})

    def test_treatment_defect_gives_back_and_files_only_its_class(self) -> None:
        sentinel = "PRIVATE_TREATMENT_SENTINEL"
        self.stage(opinions=[_opinion("1", "100", plain_text=sentinel)])
        with (patch.object(treatment, "signals", side_effect=RuntimeError(sentinel)),
              self.assertLogs(caselaw.logger, level="INFO") as logged,
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("treatment", "RuntimeError"))
        self.assertEqual((self.record.rows[1].status, self.record.rows[1].attempts),
                         ("processing", 0))
        self.assertEqual([event for event, _ in self.record.events],
                         ["begin", "give_back"])
        self.assert_failure(raised.exception)
        self.assertNotIn(sentinel, self.failure_path.read_text())
        self.assertNotIn(sentinel, "\n".join(logged.output))

    def test_unanchored_backfill_cites_over_the_recorded_sections(self) -> None:
        text = "We overruled 1 Example 2."
        row = self._ready_from_original(text, sectioned=True, anchored=False)
        row.cited_at = None
        row.treatment_pattern_set = None
        row.treated_at = None
        row.treated_pipeline = None
        recorded = (caselaw.NewSection(
            "9" * 64, row.document.doc_id, 0, "majority", "line", 0, len(text),
            None, None, None,
        ),)
        row.sections[self.pipeline] = recorded

        def find(source: str) -> tuple[FoundCitation, ...]:
            fragment = "1 Example 2"
            start = source.index(fragment)
            return (FoundCitation(
                start, start + len(fragment), "full", "case", 0,
                "1", "Example", "2", fragment, None,
            ),)

        counts = self.run_ingest(find=find)
        self.assertEqual((counts.sectioned, counts.anchored, counts.cited,
                          counts.treated, counts.signalled), (0, 1, 1, 1, 1))
        self.assertEqual(self.record.events, [
            ("anchored", row.document.doc_id), ("cited", row.document.doc_id),
            ("treated", row.document.doc_id), ("chunked", row.document.doc_id),
        ])
        self.assertEqual(row.sections.get(self.pipeline, ()), recorded)
        self.assertEqual(row.citations[self.pipeline][0].section_id, recorded[0].section_id)
        self.assertEqual(row.citations[self.pipeline][0].to_cluster, 100)
        self.assertEqual(row.signals[self.pipeline][0].state, "negative")

    def test_citation_defect_gives_back_and_missing_adapter_refuses_before_rows(self) -> None:
        sentinel = "PRIVATE_CITE_SENTINEL"
        self.stage(opinions=[_opinion("1", "100", plain_text=sentinel)])

        def fail(_text: str) -> tuple[FoundCitation, ...]:
            raise RuntimeError(sentinel)

        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest(find=fail)
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("citations", "RuntimeError"))
        self.assert_failure(raised.exception)
        self.assertNotIn(sentinel, self.failure_path.read_text())
        self.assertEqual((self.record.rows[1].status, self.record.rows[1].attempts),
                         ("processing", 0))
        self.assertEqual([event for event, _ in self.record.events], ["begin", "give_back"])

        fresh = _Record()
        with (patch.dict(sys.modules, {"gideon.casecite.adapter": None}),
              self.assertRaises(caselaw.CaselawFailure) as missing):
            caselaw.ingest(
                self.work_root, self.store_root,
                self.label, self.snapshot, self.court, None, self.job, fresh,
                courts={self.court: {"level": "circuit", "circuit": "ca6", "state": None}},
                pipeline=self.pipeline,
                clock=lambda: self.now,
            )
        self.assertEqual((missing.exception.reason, missing.exception.error),
                         ("citations", "ImportError"))
        self.assertEqual(fresh.rows, {})
        self.assertEqual(fresh.present_calls, [])

    def test_ready_failed_outcomes_and_stored_bytes(self) -> None:
        raw = "<opinion><p>Cafe\u0301<page-number>*3</page-number> wins.</p></opinion>"
        no_text = _opinion("2", "100", html_with_citations="<p>derived only</p>")
        unparseable = "<"
        empty = "<opinion><page-number>*3</page-number></opinion>"
        cipher = cipher_text(FICTIONAL_OPINION)
        self.stage(opinions=[
            _opinion("1", "100", xml_harvard=raw), no_text,
            _opinion("3", "100", xml_harvard=unparseable),
            _opinion("4", "100", xml_harvard=empty),
            _opinion("5", "100", plain_text=cipher),
        ])
        self.assertEqual(stat.S_IMODE(self.store_root.stat().st_mode), cas.DIRECTORY_MODE)
        counts = self.run_ingest()
        self.assertEqual(counts, caselaw.IngestCounts(
            5, 0, 1, 4, 0, 0, 0, 1, 0, 0, 1, 1, 0, 1, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=5, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.present_calls, [(self.source, self.snapshot_date, self.court, self.pipeline)])
        self.assertEqual(self.record.closed, 1)

        ready = self.record.rows[1]
        self.assertEqual(ready.document.doc_id, _doc_id(1, self.snapshot_date))
        self.assertEqual((ready.document.profile, ready.document.source,
                          ready.document.source_snapshot, ready.document.text_source),
                         ("caselaw", self.source, self.snapshot_date, "xml_harvard"))
        self.assertEqual((ready.status, ready.attempts, ready.ingested_at, ready.anchored_at),
                         ("ready", 1, self.now, self.now))
        self.assertEqual(cas.get(RealHost(), ready.sha256 or "", root=self.store_root), raw.encode())
        canonical = opiniontext.canonical_text("xml_harvard", raw).text.encode()
        self.assertEqual(canonical, "Café wins.".encode())
        self.assertEqual(ready.canonical_text_sha256, hashlib.sha256(canonical).hexdigest())
        self.assertEqual(cas.get(RealHost(), ready.canonical_text_sha256 or "",
                                 root=self.store_root), canonical)
        expected = sections.segment(
            opiniontext.canonical_text("xml_harvard", raw),
            opinion_type="020", per_curiam=False, column="xml_harvard",
        )
        self.assertEqual(len(ready.sections[self.pipeline]), len(expected))
        for index, (written, section) in enumerate(zip(ready.sections[self.pipeline], expected, strict=True)):
            self.assertEqual(written.ordinal, index)
            self.assertEqual(written.doc_id, ready.document.doc_id)
            self.assertEqual(written.section_id, hashlib.sha256(
                f"{ready.document.doc_id}\n{self.pipeline}\n{section.char_start}\n{section.char_end}".encode()
            ).hexdigest())
            self.assertEqual(
                (written.section_type, written.typed_by, written.char_start,
                 written.char_end, written.label, written.ref_offset,
                 written.parent_section_id),
                (section.section_type, section.typed_by, section.char_start,
                 section.char_end, section.label, section.ref_offset,
                 ready.sections[self.pipeline][section.parent].section_id
                 if section.parent is not None else None),
            )
        parsed = opiniontext.canonical_text("xml_harvard", raw)
        derived = anchors.anchor(parsed, expected)
        self.assertEqual(len(ready.anchors[self.pipeline]), len(derived.anchors))
        for written_anchor, derived_anchor in zip(ready.anchors[self.pipeline], derived.anchors, strict=True):
            scheme = dict(derived_anchor.attrs)["scheme"]
            self.assertEqual(written_anchor.anchor_id, hashlib.sha256(
                f"{ready.document.doc_id}\n{self.pipeline}\n{derived_anchor.kind}\n{scheme}\n"
                f"{derived_anchor.char_start}\n{derived_anchor.char_end}".encode()
            ).hexdigest())
            self.assertEqual((written_anchor.doc_id, written_anchor.kind, written_anchor.label,
                              written_anchor.char_start, written_anchor.char_end,
                              dict(written_anchor.attrs)),
                             (ready.document.doc_id, derived_anchor.kind, derived_anchor.label,
                              derived_anchor.char_start, derived_anchor.char_end,
                              dict(derived_anchor.attrs)))

        blank = self.record.rows[2]
        self.assertEqual((blank.status, blank.failure_reason, blank.document.text_source,
                          blank.sha256, blank.canonical_text_sha256, blank.anchored_at,
                          blank.anchors.get(self.pipeline, ())),
                         ("failed", "no-text", None, None, None, None, ()))
        for opinion_id, original, column, reason in (
            (3, unparseable, "xml_harvard", "unparseable"),
            (4, empty, "xml_harvard", "empty"),
            (5, cipher, "plain_text", "illegible"),
        ):
            with self.subTest(opinion_id=opinion_id):
                row = self.record.rows[opinion_id]
                self.assertEqual((row.status, row.failure_reason, row.document.text_source,
                                  row.canonical_text_sha256),
                                 ("failed", reason, column, None))
                self.assertEqual(row.sha256, hashlib.sha256(original.encode()).hexdigest())
                self.assertEqual(cas.get(RealHost(), row.sha256 or "", root=self.store_root),
                                 original.encode())
                self.assertEqual((row.sections.get(self.pipeline, ()),
                                  row.anchors.get(self.pipeline, ()),
                                  row.citations.get(self.pipeline, ()),
                                  row.signals.get(self.pipeline, ()), row.chunks,
                                  row.anchored_at, row.cited_at, row.treated_at),
                                 ((), (), (), (), (), None, None, None))

    def test_each_text_source_becomes_a_ready_document(self) -> None:
        examples = {
            "xml_harvard": "<opinion><p>Harvard text.</p></opinion>",
            "html_columbia": "<p>Columbia text.</p>",
            "html_lawbox": "<p>Lawbox text.</p>",
            "html_anon_2020": "<bodytext><p>Anonymous text.</p></bodytext>",
            "html": "<p>Generic text.</p>",
            "plain_text": "Plain text.",
        }
        self.stage(opinions=[
            _opinion(str(index), "100", html_with_citations="<p>derived only</p>",
                     **{column: examples[column]})
            for index, column in enumerate(opiniontext.TEXT_SOURCES, start=1)
        ])
        self.assertEqual(self.run_ingest().ready, len(opiniontext.TEXT_SOURCES))
        for index, column in enumerate(opiniontext.TEXT_SOURCES, start=1):
            with self.subTest(column=column):
                row = self.record.rows[index]
                self.assertEqual((row.status, row.document.text_source), ("ready", column))
                self.assertEqual(cas.get(RealHost(), row.sha256 or "", root=self.store_root),
                                 examples[column].encode())
                canonical = opiniontext.canonical_text(column, examples[column]).text.encode()
                self.assertEqual(row.canonical_text_sha256,
                                 hashlib.sha256(canonical).hexdigest())
                self.assertEqual(cas.get(RealHost(), row.canonical_text_sha256 or "",
                                         root=self.store_root), canonical)
                self.assertEqual((row.anchored_at, row.anchors.get(self.pipeline, ())), (self.now, ()))
        events = list(self.record.events)
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            6, 6, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.events, events)

    def test_unexpected_parse_exception_is_an_unparseable_document(self) -> None:
        raw = "<opinion><p>Fictitious body.</p></opinion>"
        self.stage(opinions=[_opinion("1", "100", xml_harvard=raw)])
        with patch.object(opiniontext, "canonical_text", side_effect=RecursionError("private text")):
            counts = self.run_ingest()
        self.assertEqual(counts, caselaw.IngestCounts(
            1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=1, date_contradicted_by_reporter={},
        ))
        row = self.record.rows[1]
        self.assertEqual((row.status, row.failure_reason, row.canonical_text_sha256),
                         ("failed", "unparseable", None))
        self.assertEqual(cas.get(RealHost(), row.sha256 or "", root=self.store_root),
                         raw.encode())

    def test_precedential_dockets_and_citations_keep_the_staged_metadata(self) -> None:
        statuses = ("Published", "Unpublished", "Errata", "")
        clusters = [{
            "id": str(100 + index), "date_filed": "2099-01-01",
            "date_filed_is_approximate": "t" if index == 0 else "f",
            "precedential_status": raw, "docket_id": str(10 + index),
            "case_name": f"Fictitious Case {index}",
        } for index, raw in enumerate(statuses)]
        dockets = [{"id": str(10 + index), "court_id": self.court,
                    "docket_number": "" if index == 0 else f"23-{index}"}
                   for index in range(len(statuses))]
        citations = [
            {"id": "1", "cluster_id": "100", "volume": "1", "reporter": "Example", "page": "2"},
            {"id": "2", "cluster_id": "100", "volume": "3", "reporter": "Example", "page": "4"},
        ]
        self.stage(
            dockets=dockets, clusters=clusters, citations=citations,
            opinions=[_opinion(str(index + 1), str(100 + index), plain_text="Fiction.")
                      for index in range(len(statuses))],
        )
        self.assertEqual(self.run_ingest().ready, len(statuses))
        for index, (raw, expected) in enumerate(zip(
            statuses, ("published", "unpublished", "unknown", "unknown"), strict=True,
        ), start=1):
            with self.subTest(raw=raw):
                opinion = self.record.rows[index].opinion
                assert opinion is not None
                self.assertEqual((opinion.precedential, opinion.precedential_raw), (expected, raw))
                self.assertEqual(opinion.opinion_type, "020")
                self.assertEqual(opinion.case_name, clusters[index - 1]["case_name"])
        first = self.record.rows[1].opinion
        second = self.record.rows[2].opinion
        assert first is not None and second is not None
        self.assertEqual((first.docket, first.reporter_cites, first.decided_date,
                          first.decided_date_is_approximate),
                         (None, ("1 Example 2", "3 Example 4"), date(2099, 1, 1), True))
        self.assertEqual(second.reporter_cites, ())

    def test_new_opinion_precedential_status_follows_federal_appendix_rule(self) -> None:
        cases = (
            ("circuit", ("F. App'x",), "U", "Published", "unpublished"),
            ("circuit", ("F. App’x",), "U", "Published", "unpublished"),
            ("circuit", ("Fed. Appx.",), "U", "Published", "unpublished"),
            ("circuit", ("F. App'x", "F.3d"), "U", "Published", "published"),
            ("circuit", ("F.3d",), "U", "Published", "published"),
            ("circuit", ("F. App'x",), "CU", "Published", "published"),
            ("scotus", ("F. App'x",), "U", "Published", "published"),
            ("circuit", ("F. App'x",), "U", "Unknown", "unpublished"),
        )
        for level, reporters, source, raw, expected in cases:
            with self.subTest(level=level, reporters=reporters, source=source, raw=raw):
                cluster = _cluster(source=source, precedential_status=raw)
                self.stage(clusters=[cluster], citations=[
                    {"id": str(index), "cluster_id": cluster["id"], "volume": "1",
                     "reporter": reporter, "page": "2"}
                    for index, reporter in enumerate(reporters, start=1)
                ])
                record = _Record()
                courts: dict[str, dict[str, object]] = {self.court: {
                    "level": level, "circuit": "ca6" if level == "circuit" else None, "state": None,
                }}
                self.assertEqual(self.run_ingest(record=record, courts=courts).ready, 1)
                row = record.rows[1]
                self.assertEqual(row.status, "ready")
                assert row.opinion is not None
                self.assertEqual(row.opinion.precedential, expected)
                self.assertEqual(row.opinion.precedential_raw, raw)

    def _seed_published_opinion(
        self, opinion_id: int, cluster: dict[str, str], status: str, *, attempts: int = 1,
    ) -> _Row:
        row = self.record.seed(
            opinion_id, status, attempts, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now,
        )
        row.opinion = caselaw.NewOpinion(
            opinion_id, row.document.doc_id, self.court, int(cluster["id"]), "23-A",
            date.fromisoformat(cluster["date_filed"]), False, "published",
            cluster["precedential_status"], (f"1 F. App'x {cluster['id']}",), "020", cluster["case_name"], False,
            author="", en_banc=False,
        )
        row.case_name = row.opinion.case_name
        row.per_curiam = row.opinion.per_curiam
        row.author = row.opinion.author
        row.en_banc = row.opinion.en_banc
        return row

    def test_ready_opinion_rewrites_precedential_once_without_reading_text(self) -> None:
        appendix = _cluster(source="U")
        court_copy = _cluster(id="101", source="CU")
        self.stage(
            clusters=[appendix, court_copy],
            citations=[{"id": str(index), "cluster_id": cluster["id"], "volume": "1",
                        "reporter": "F. App'x", "page": cluster["id"]}
                       for index, cluster in enumerate((appendix, court_copy), start=1)],
            opinions=[_opinion("1", appendix["id"]), _opinion("2", court_copy["id"])],
        )
        rewritten = self._seed_published_opinion(1, appendix, "ready")
        matching = self._seed_published_opinion(2, court_copy, "ready")
        original = (rewritten.status, rewritten.attempts, rewritten.sha256, rewritten.canonical_text_sha256)
        with (
            patch.object(cas, "get", side_effect=AssertionError("no store read")),
            patch.object(opiniontext, "choose", side_effect=AssertionError("no staged text read")),
            self.assertLogs(caselaw.logger, level="INFO") as logged,
        ):
            first = self.run_ingest()
            self.assertEqual(self.record.events, [("precedential", rewritten.document.doc_id)])
            self.record.events.clear()
            replay = self.run_ingest()

        self.assertEqual((first.present, first.precedential_rewritten), (2, 1))
        self.assertEqual((replay.present, replay.precedential_rewritten), (2, 0))
        self.assertEqual(self.record.events, [])
        self.assertEqual((rewritten.status, rewritten.attempts, rewritten.sha256, rewritten.canonical_text_sha256), original)
        assert rewritten.opinion is not None and matching.opinion is not None
        self.assertEqual((rewritten.opinion.precedential, rewritten.opinion.precedential_raw),
                         ("unpublished", appendix["precedential_status"]))
        self.assertEqual((matching.opinion.precedential, matching.opinion.precedential_raw),
                         ("published", court_copy["precedential_status"]))
        ends = [line for line in logged.output if "action=caselaw_end " in line]
        self.assertEqual(len(ends), 2)
        for line, count in zip(ends, (1, 0), strict=True):
            self.assertIn("section_author_mismatched=0 ", line)
            self.assertIn(f"precedential_rewritten={count} ", line)

    def test_retry_rewrites_precedential_before_parsing_and_skips_terminal_rows(self) -> None:
        cluster = _cluster(source="U")
        self.stage(
            clusters=[cluster],
            citations=[{"id": "1", "cluster_id": cluster["id"], "volume": "1",
                        "reporter": "F. App'x", "page": cluster["id"]}],
            opinions=[_opinion(str(index), cluster["id"], plain_text=f"Fictitious opinion {index}.")
                      for index in range(1, 4)],
        )
        retried = self._seed_published_opinion(1, cluster, "processing")
        failed = self._seed_published_opinion(2, cluster, "failed")
        spent = self._seed_published_opinion(3, cluster, "processing", attempts=caselaw.MAX_ATTEMPTS)
        canonical_text = opiniontext.canonical_text

        def parse(column: str, raw: str) -> opiniontext.Parsed:
            self.assertEqual(self.record.events, [
                ("retry", retried.document.doc_id), ("precedential", retried.document.doc_id),
            ])
            assert retried.opinion is not None
            self.assertEqual(retried.opinion.precedential, "unpublished")
            return canonical_text(column, raw)

        with patch.object(opiniontext, "canonical_text", side_effect=parse):
            counts = self.run_ingest()
        self.assertEqual((counts.retried, counts.ready, counts.interrupted, counts.precedential_rewritten), (1, 1, 1, 1))
        self.assertEqual((retried.status, retried.attempts), ("ready", 2))
        assert retried.opinion is not None and failed.opinion is not None and spent.opinion is not None
        self.assertEqual((retried.opinion.precedential, retried.opinion.precedential_raw),
                         ("unpublished", cluster["precedential_status"]))
        self.assertEqual((failed.opinion.precedential, spent.opinion.precedential), ("published", "published"))
        self.assertEqual((spent.status, spent.failure_reason), ("failed", "interrupted"))

        self.record.events.clear()
        replay = self.run_ingest()
        self.assertEqual((replay.present, replay.retried, replay.precedential_rewritten), (3, 0, 0))
        self.assertEqual(self.record.events, [])

    def test_precedential_rewrite_refuses_missing_cluster_before_spending_an_attempt(self) -> None:
        for status in ("ready", "processing"):
            with self.subTest(status=status):
                self.record = _Record()
                self.stage(clusters=[])
                row = self._seed_published_opinion(1, _cluster(), status)
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual((raised.exception.reason, raised.exception.table), ("stage-mismatch", "opinions"))
                self.assertEqual((row.status, row.attempts), (status, 1))
                self.assertEqual(self.record.events, [])

    def test_case_names_take_first_nonblank_cluster_column_and_collapse_whitespace(self) -> None:
        variants = (
            ({"case_name": " \t", "case_name_full": "  Fictitious\tFull\n Case  ",
              "case_name_short": "Ignored Short Case"}, "Fictitious Full Case"),
            ({"case_name": "", "case_name_full": "\n",
              "case_name_short": " Fictitious  Short\tCase "}, "Fictitious Short Case"),
            ({"case_name": "\t", "case_name_full": " ", "case_name_short": "\n"}, ""),
        )
        clusters = [{
            "id": str(100 + index), "date_filed": "2099-01-01",
            "date_filed_is_approximate": "f", "precedential_status": "Published",
            "docket_id": "10", **names,
        } for index, (names, _) in enumerate(variants)]
        self.stage(
            clusters=clusters,
            opinions=[_opinion(str(index + 1), cluster["id"], plain_text="Fiction.")
                      for index, cluster in enumerate(clusters)],
        )
        self.assertEqual(self.run_ingest().ready, len(variants))
        for index, (_, expected) in enumerate(variants, start=1):
            with self.subTest(opinion_id=index):
                row = self.record.rows[index]
                assert row.opinion is not None
                self.assertEqual(row.opinion.case_name, expected)
                self.assertEqual(row.case_name, expected)
        self.record.events.clear()
        counts = self.run_ingest()
        self.assertEqual((counts.named, counts.present), (0, len(variants)))
        self.assertEqual(self.record.events, [])

    def test_unnamed_ready_row_is_named_without_store_reads_or_an_attempt(self) -> None:
        self.stage()
        row = self.record.seed(
            1, "ready", 1, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now, named=False,
        )
        original_state = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)
        self.assertEqual(self._objects(), set())
        with (
            patch.object(cas, "get", side_effect=AssertionError("no store read")),
            patch.object(opiniontext, "canonical_text", side_effect=AssertionError("no text walk")),
        ):
            counts = self.run_ingest()
            self.assertEqual(counts, caselaw.IngestCounts(
                1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0,
                en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
                section_authored=0, section_author_mismatched=0,
                section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
                citation_count_backfilled=0, citation_count_positive=1,
                citation_count_zero=0, citation_count_blank=0,
                caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
                date_contradiction_rows_written=0, date_contradicted_by_reporter={},
            ))
            self.assertEqual(row.case_name, "Fictitious Case")
            self.assertEqual(self.record.events, [("named", row.document.doc_id)])
            self.record.events.clear()
            self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
                1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
                en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
                section_authored=0, section_author_mismatched=0,
                section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
                citation_count_backfilled=0, citation_count_positive=1,
                citation_count_zero=0, citation_count_blank=0,
                caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
                date_contradiction_rows_written=0, date_contradicted_by_reporter={},
            ))
        self.assertEqual(self.record.events, [])
        self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256),
                         original_state)
        self.assertEqual(self._objects(), set())

    def test_unnamed_ready_row_is_named_before_its_missing_pass(self) -> None:
        row = self._ready_without_citations("Fictitious uncited opinion.")
        row.case_name = None
        attempts = row.attempts
        with patch.object(opiniontext, "canonical_text", side_effect=AssertionError("no rewalk")):
            counts = self.run_ingest()
        self.assertEqual((counts.named, counts.cited, counts.present), (1, 1, 0))
        self.assertEqual((row.case_name, row.attempts), ("Fictitious Case", attempts))
        self.assertEqual(self.record.events, [
            (event, row.document.doc_id) for event in ("named", "cited", "treated", "chunked")
        ])

    def test_unnamed_ready_row_without_its_cluster_files_stage_mismatch(self) -> None:
        self.stage(clusters=[])
        row = self.record.seed(
            1, "ready", 1, court=self.court, source=self.source,
            snapshot=self.snapshot_date, now=self.now, named=False,
        )
        attempts = row.attempts
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table),
                         ("stage-mismatch", "opinions"))
        self.assert_failure(raised.exception)
        self.assertEqual((row.case_name, row.attempts), (None, attempts))
        self.assertEqual(self.record.events, [])
        self.assertEqual(self._objects(), set())

    def test_staged_rows_use_quoted_values_and_backslash_escapes(self) -> None:
        docket_number = 'Fiction "quoted" \\ path'
        self.stage(dockets=[{
            "id": "10", "docket_number": docket_number, "court_id": self.court,
        }])
        staged_bytes = (self.court_dir / "dockets.csv").read_bytes()
        self.assertIn(b'"Fiction \\"quoted\\" \\\\ path"', staged_bytes)
        self.assertIn(b'"1",', (self.court_dir / "opinions.csv").read_bytes())
        self.assertIn(b',"100"\n', (self.court_dir / "opinions.csv").read_bytes())
        self.assertEqual(self.run_ingest().ready, 1)
        opinion = self.record.rows[1].opinion
        assert opinion is not None
        self.assertEqual(opinion.docket, docket_number)

    def test_shared_staged_reader_keeps_missing_file_reason(self) -> None:
        self.stage()
        path = self.court_dir / "dockets.csv"
        path.unlink()
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table,
                          raised.exception.error), ("stage-mismatch", "dockets", None))
        self.assert_failure(raised.exception)

    def test_present_terminal_rows_are_skipped_without_writes(self) -> None:
        self.stage(opinions=[_opinion(str(index), "100", plain_text=f"Fiction {index}.")
                             for index in range(1, 4)])
        for index, status in enumerate(("ready", "failed", "withdrawn"), start=1):
            self.record.seed(index, status, 1, court=self.court, source=self.source,
                             snapshot=self.snapshot_date, now=self.now)
        counts = self.run_ingest()
        self.assertEqual(counts, caselaw.IngestCounts(
            3, 3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.events, [])
        self.assertEqual(self._objects(), set())

    def test_section_ids_depend_on_document_even_for_equal_text(self) -> None:
        body = "Fictitious opinion body."
        self.stage(opinions=[
            _opinion("1", "100", plain_text=body),
            _opinion("2", "100", plain_text=body),
        ])
        self.assertEqual(self.run_ingest().ready, 2)
        first, second = self.record.rows[1], self.record.rows[2]
        self.assertEqual(first.canonical_text_sha256, second.canonical_text_sha256)
        self.assertEqual(
            [(s.char_start, s.char_end) for s in first.sections[self.pipeline]],
            [(s.char_start, s.char_end) for s in second.sections[self.pipeline]],
        )
        self.assertTrue(first.sections[self.pipeline])
        self.assertNotEqual(first.sections[self.pipeline][0].section_id, second.sections[self.pipeline][0].section_id)

    def test_anchor_ids_bind_document_and_scheme_for_equal_text(self) -> None:
        raw = (
            '<opinion><p>A<page-number>*8</page-number>'
            '<page-number>**72</page-number>B</p></opinion>'
        )
        self.stage(opinions=[
            _opinion("1", "100", xml_harvard=raw),
            _opinion("2", "100", xml_harvard=raw),
        ])
        self.assertEqual(self.run_ingest().anchored, 2)
        first, second = self.record.rows[1], self.record.rows[2]
        self.assertEqual(first.canonical_text_sha256, second.canonical_text_sha256)
        self.assertEqual([dict(row.attrs)["scheme"] for row in first.anchors[self.pipeline]], ["1", "2"])
        self.assertEqual([row.char_start for row in first.anchors[self.pipeline]], [1, 1])
        self.assertEqual(len({row.anchor_id for row in (
            *first.anchors[self.pipeline], *second.anchors[self.pipeline],
        )}), 4)

    def test_footnote_section_writes_the_parent_id(self) -> None:
        raw = (
            '<opinion><p>Fictitious body<footnotemark>1</footnotemark>.</p>'
            '<footnote label="1"><p>Fictitious note.</p></footnote></opinion>'
        )
        self.stage(opinions=[_opinion("1", "100", xml_harvard=raw)])
        self.assertEqual(self.run_ingest().ready, 1)
        written = self.record.rows[1].sections.get(self.pipeline, ())
        footnote = next(section for section in written if section.section_type == "footnote")
        self.assertEqual(footnote.label, "1")
        self.assertEqual(footnote.parent_section_id, written[0].section_id)
        self.assertEqual(footnote.ref_offset,
                         opiniontext.canonical_text("xml_harvard", raw).text.index("body") + 4)

    def test_ready_backfill_reads_original_without_counting_an_attempt(self) -> None:
        row = self._ready_from_original("Fictitious recovered opinion.")
        original_state = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 0, 0, 0, 0, 0, 1, 1, 0, 0, 1, 1, 0, 1, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(
            (row.status, row.attempts, row.sha256, row.canonical_text_sha256),
            original_state,
        )
        self.assertTrue(row.sections.get(self.pipeline, ()))
        self.assertEqual((row.cited_at, row.citations.get(self.pipeline, ())), (self.now, ()))
        events = [("walked", row.document.doc_id)]
        self.assertEqual(self.record.events, events)
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.events, events)

    def test_ready_backfill_writes_only_missing_anchors_and_counts_pgmap(self) -> None:
        raw = '<opinion><p pgmap="1 2 3">A<page-number>*8</page-number>B</p></opinion>'
        row = self._ready_from_original(raw, column="xml_harvard", sectioned=True,
                                        anchored=False)
        original_state = (row.status, row.attempts, row.sha256, row.canonical_text_sha256,
                          row.sections.get(self.pipeline, ()))
        with self.assertLogs(caselaw.logger, level="INFO") as logged:
            counts = self.run_ingest()
        self.assertEqual(counts, caselaw.IngestCounts(
            1, 0, 0, 0, 0, 0, 0, 1, 1, 1, 0, 0, 0, 1, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        for token in ("anchored=1", "pgmap_checked=1", "pgmap_disagreeing=1"):
            self.assertIn(token, logged.output[-1])
        self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256,
                          row.sections.get(self.pipeline, ())), original_state)
        self.assertEqual(row.anchored_at, self.now)
        self.assertEqual([(anchor.label, dict(anchor.attrs)["scheme"])
                          for anchor in row.anchors.get(self.pipeline, ())], [("8", "1")])
        self.assertEqual(self.record.events, [("anchored", row.document.doc_id),
                                              ("chunked", row.document.doc_id)])
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.events, [("anchored", row.document.doc_id),
                                              ("chunked", row.document.doc_id)])

    def test_ready_cipher_backfill_completes_walk_without_changing_document(self) -> None:
        cipher = cipher_text(FICTIONAL_OPINION)
        parsed = opiniontext.walk("plain_text", cipher)
        row = self._ready_from_original(cipher, anchored=False)
        self.assertEqual(row.sha256, hashlib.sha256(cipher.encode()).hexdigest())
        self.assertEqual(row.canonical_text_sha256, hashlib.sha256(parsed.text.encode()).hexdigest())
        self.assertNotIn(self.pipeline, row.sections)
        self.assertEqual((row.anchors, row.citations, row.signals, row.chunks), ({}, {}, {}, ()))
        original_state = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)

        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 0, 0, 0, 0, 0, 1, 1, 0, 0, 1, 1, 0, 1, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256),
                         original_state)
        self.assertIsNone(row.failure_reason)
        self.assertFalse(self.failure_path.exists())
        self.assertEqual(
            [(section.char_start, section.char_end, section.section_type, section.typed_by)
             for section in row.sections[self.pipeline]],
            [(0, len(parsed.text), "unknown", "none")],
        )
        self.assertEqual((row.anchors[self.pipeline], row.citations[self.pipeline],
                          row.signals[self.pipeline]), ((), (), ()))
        self.assertEqual((row.anchored_at, row.cited_at, row.treated_at),
                         (self.now, self.now, self.now))
        self.assertEqual((row.treatment_pattern_set, row.treated_pipeline),
                         (treatment.PATTERN_SET_ID, self.pipeline))
        self.assertTrue(row.chunks)
        self.assertEqual("".join(parsed.text[chunk.char_start:chunk.char_end]
                                 for chunk in row.chunks), parsed.text)
        self.assertEqual({chunk.pipeline for chunk in row.chunks}, {self.pipeline})
        self.assertEqual(self.record.events, [("walked", row.document.doc_id)])
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.events, [("walked", row.document.doc_id)])

    def test_ready_backfill_writes_sections_and_anchors_from_one_parse(self) -> None:
        raw = ('<opinion><p>A<page-number>*8</page-number>B</p>'
               '<p>QUILLWHISTLE, J., dissenting.</p></opinion>')
        row = self._ready_from_original(raw, column="xml_harvard", anchored=False)
        row.author = "Quillwhistle"
        original_state = (row.status, row.attempts, row.sha256, row.canonical_text_sha256)
        with patch.object(opiniontext, "walk", wraps=opiniontext.walk) as walk:
            counts = self.run_ingest()
        self.assertEqual(walk.call_count, 1)
        self.assertEqual(counts, caselaw.IngestCounts(
            1, 0, 0, 0, 0, 0, 1, 1, 0, 0, 1, 1, 0, 1, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=1, section_author_mismatched=0,
            section_formed=1, section_forms_kept=1, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual((row.status, row.attempts, row.sha256, row.canonical_text_sha256),
                         original_state)
        self.assertTrue(row.sections.get(self.pipeline, ()))
        self.assertTrue(row.anchors.get(self.pipeline, ()))
        self.assertEqual(row.anchored_at, self.now)
        self.assertEqual(tuple(row.section_authors[self.pipeline].values()), (
            sectionauthors.SectionAuthorRow(row.sections[self.pipeline][-1].section_id, "Quillwhistle", "recorded"),
        ))
        self.assertEqual(tuple(row.section_forms[self.pipeline].values()), (
            sectionforms.SectionFormRow(row.sections[self.pipeline][-1].section_id, "dissenting"),
        ))
        events = [("walked", row.document.doc_id), ("read_court_authors", self.court),
                  ("section_authored", row.document.doc_id), ("section_formed", row.document.doc_id)]
        self.assertEqual(self.record.events, events)
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self.record.events, events)

    def test_section_author_backfill_writes_from_the_stage_and_recounts_only_the_mismatch(self) -> None:
        ready, mismatched = self._ready_without_section_authors(1, 2)
        for row in (ready, mismatched):
            row.section_forms.clear()
        mismatched.canonical_text_sha256 = hashlib.sha256(b"Fictitious different recorded text.").hexdigest()
        attempts = (ready.attempts, mismatched.attempts)
        with (
            patch.object(cas, "get", side_effect=AssertionError("no store object read")) as get,
            patch.object(opiniontext, "walk", wraps=opiniontext.walk) as walk,
            patch.object(self.record, "read_authored_section_ids", wraps=self.record.read_authored_section_ids) as read,
            patch.object(self.record, "read_formed_section_ids", wraps=self.record.read_formed_section_ids) as read_forms,
            patch.object(self.record, "read_sections", wraps=self.record.read_sections) as read_sections,
            self.assertLogs(caselaw.logger, level="INFO") as logged,
        ):
            first = self.run_ingest()
            self.assertEqual(walk.call_count, 2)
            walk.reset_mock()
            second = self.run_ingest()
            self.assertEqual(walk.call_count, 1)
            self.assertIn("opinion 2.", walk.call_args.args[1])
        get.assert_not_called()
        read.assert_called_once_with(ready.document.doc_id, self.pipeline)
        read_forms.assert_called_once_with(ready.document.doc_id, self.pipeline)
        read_sections.assert_called_once_with(ready.document.doc_id, self.pipeline)
        self.assertEqual((ready.attempts, mismatched.attempts), attempts)
        self.assertEqual((first.present, first.retried, first.section_authored, first.section_author_mismatched), (2, 0, 1, 1))
        self.assertEqual((second.present, second.retried, second.section_authored, second.section_author_mismatched), (2, 0, 0, 1))
        self.assertEqual((first.section_formed, first.section_forms_kept, first.section_form_mismatched), (1, 1, 1))
        self.assertEqual((second.section_formed, second.section_forms_kept, second.section_form_mismatched), (0, 0, 1))
        _, dissent, concurrence = ready.sections[self.pipeline]
        self.assertEqual(tuple(ready.section_authors[self.pipeline].values()), (
            sectionauthors.SectionAuthorRow(dissent.section_id, "Quillwhistle", "recorded"),
            sectionauthors.SectionAuthorRow(concurrence.section_id, "", "no_author_line"),
        ))
        self.assertEqual(mismatched.section_authors, {})
        self.assertEqual(tuple(ready.section_forms[self.pipeline].values()), (
            sectionforms.SectionFormRow(dissent.section_id, "dissenting"),
            sectionforms.SectionFormRow(concurrence.section_id, None),
        ))
        self.assertEqual(mismatched.section_forms, {})
        self.assertEqual(self.record.events, [("read_court_authors", self.court), ("section_authored", ready.document.doc_id),
                                              ("section_formed", ready.document.doc_id)])
        ends = [line for line in logged.output if "action=caselaw_end " in line]
        self.assertEqual(len(ends), 2)
        for line, count in zip(ends, (1, 0), strict=True):
            self.assertIn(f"section_authored={count} section_author_mismatched=1", line)
            self.assertIn(f"section_formed={count} section_forms_kept={count} section_form_mismatched=1 "
                          f"form_rule={sectionforms.FORM_RULE}", line)

    def test_section_readings_backfill_only_the_missing_rows_of_each_reading(self) -> None:
        both, forms_only, authors_only = self._ready_separate_opinions(1, 2, 3)
        _, dissent, concurrence = both.sections[self.pipeline]
        saved_null = both.section_forms[self.pipeline][concurrence.section_id]
        self.assertIsNone(saved_null.form)
        del both.section_forms[self.pipeline][dissent.section_id]
        both.section_authors.clear()
        forms_only.section_forms.clear()
        authors_only.section_authors.clear()
        held_authors = forms_only.section_authors[self.pipeline].copy()
        held_forms = authors_only.section_forms[self.pipeline].copy()
        with (
            patch.object(opiniontext, "walk", wraps=opiniontext.walk) as walk,
            patch.object(self.record, "read_authored_section_ids", wraps=self.record.read_authored_section_ids) as read_authors,
            patch.object(self.record, "read_formed_section_ids", wraps=self.record.read_formed_section_ids) as read_forms,
            patch.object(self.record, "write_section_forms", wraps=self.record.write_section_forms) as write_forms,
        ):
            first = self.run_ingest()
            self.assertEqual(walk.call_count, 3)
            walk.reset_mock()
            second = self.run_ingest()
            walk.assert_not_called()
        self.assertEqual(read_authors.call_args_list, [
            call(both.document.doc_id, self.pipeline), call(authors_only.document.doc_id, self.pipeline),
        ])
        self.assertEqual(read_forms.call_args_list, [
            call(both.document.doc_id, self.pipeline), call(forms_only.document.doc_id, self.pipeline),
        ])
        _, other_dissent, other_concurrence = forms_only.sections[self.pipeline]
        self.assertEqual(write_forms.call_args_list, [
            call(both.document.doc_id, self.pipeline, (sectionforms.SectionFormRow(dissent.section_id, "dissenting"),)),
            call(forms_only.document.doc_id, self.pipeline, (
                sectionforms.SectionFormRow(other_dissent.section_id, "dissenting"),
                sectionforms.SectionFormRow(other_concurrence.section_id, None),
            )),
        ])
        self.assertIs(both.section_forms[self.pipeline][concurrence.section_id], saved_null)
        self.assertEqual(forms_only.section_authors[self.pipeline], held_authors)
        self.assertEqual(authors_only.section_forms[self.pipeline], held_forms)
        self.assertEqual((first.section_authored, first.section_formed, first.section_forms_kept,
                          first.section_author_mismatched, first.section_form_mismatched), (2, 2, 2, 0, 0))
        self.assertEqual((second.present, second.section_authored, second.section_formed, second.section_forms_kept,
                          second.section_author_mismatched, second.section_form_mismatched), (3, 0, 0, 0, 0, 0))
        self.assertEqual(self.record.events, [
            ("read_court_authors", self.court), ("section_authored", both.document.doc_id),
            ("section_authored", authors_only.document.doc_id), ("section_formed", both.document.doc_id),
            ("section_formed", forms_only.document.doc_id),
        ])

    def test_section_form_backfill_counts_a_mismatch_without_counting_a_kept_author_reading(self) -> None:
        row, = self._ready_separate_opinions(1)
        held_authors = row.section_authors[self.pipeline].copy()
        first, dissent, concurrence = row.sections[self.pipeline]
        del row.section_forms[self.pipeline][dissent.section_id]
        held_forms = row.section_forms[self.pipeline].copy()
        recorded = (first, replace(dissent, typed_by="element"), concurrence)
        with patch.object(self.record, "read_sections", return_value=recorded):
            counts = self.run_ingest()
        self.assertEqual((counts.present, counts.section_authored, counts.section_author_mismatched,
                          counts.section_formed, counts.section_forms_kept, counts.section_form_mismatched), (1, 0, 0, 0, 0, 1))
        self.assertEqual(row.section_authors[self.pipeline], held_authors)
        self.assertEqual(row.section_forms[self.pipeline], held_forms)
        self.assertEqual(self.record.events, [])

    def test_section_form_backfill_resumes_after_a_document_write_fails(self) -> None:
        first, second = self._ready_without_section_authors(1, 2)
        for row in (first, second):
            row.section_forms.clear()
        write = self.record.write_section_forms

        def fail_second(doc_id: str, pipeline: str, rows: tuple[sectionforms.SectionFormRow, ...]) -> None:
            if doc_id == second.document.doc_id:
                raise caselaw.CaselawFailure("database", error="OperationalError")
            write(doc_id, pipeline, rows)

        with (
            patch.object(self.record, "write_section_forms", side_effect=fail_second),
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.assertTrue(first.section_authors[self.pipeline] and second.section_authors[self.pipeline])
        self.assertTrue(first.section_forms[self.pipeline])
        self.assertEqual(second.section_forms, {})
        saved = first.section_forms[self.pipeline].copy()
        self.record.events.clear()
        with (
            patch.object(self.record, "read_court_authors", side_effect=AssertionError("authors already read")),
            patch.object(opiniontext, "walk", wraps=opiniontext.walk) as walk,
        ):
            counts = self.run_ingest()
        walk.assert_called_once()
        self.assertEqual((counts.present, counts.retried, counts.section_authored, counts.section_formed,
                          counts.section_forms_kept, counts.section_form_mismatched), (2, 0, 0, 1, 1, 0))
        self.assertEqual(first.section_forms[self.pipeline], saved)
        self.assertEqual(self.record.events, [("section_formed", second.document.doc_id)])
        self.record.events.clear()
        self.assertEqual(self.run_ingest().section_formed, 0)
        self.assertEqual(self.record.events, [])

    def test_section_author_backfill_restores_missing_row_authors_and_keeps_saved_authors(self) -> None:
        name = "Quillwhistle"
        self.stage(opinions=[
            _opinion("1", "100", type="040dissent", author_str=name, plain_text="Fictitious dissent."),
            _opinion("2", "100", type="030concurrence", author_str=name, plain_text=(
                "Fictitious concurrence.\n\nDISSENT\n\nFictitious dissent."
            )),
        ])
        self.assertEqual(self.run_ingest().section_authored, 2)
        ready, partial = (self.record.rows[opinion_id] for opinion_id in (1, 2))
        row_dissent, = ready.sections[self.pipeline]
        row_concurrence, line_dissent = partial.sections[self.pipeline]
        self.assertEqual(
            (row_dissent.typed_by, row_concurrence.typed_by, line_dissent.typed_by), ("row", "row", "line"),
        )
        ready.section_authors.clear()
        del partial.section_authors[self.pipeline][row_concurrence.section_id]
        kept = partial.section_authors[self.pipeline][line_dissent.section_id]
        self.assertEqual((kept.author, kept.basis), ("", "no_author_line"))
        restored = sectionauthors.SectionAuthorRow(row_dissent.section_id, name, "written")
        added = sectionauthors.SectionAuthorRow(row_concurrence.section_id, name, "written")

        with (
            patch.object(cas, "get", side_effect=AssertionError("no store object read")) as get,
            patch.object(self.record, "write_section_authors", wraps=self.record.write_section_authors) as write,
        ):
            first = self.run_ingest()
            second = self.run_ingest()

        get.assert_not_called()
        self.assertEqual((first.present, first.section_authored, first.section_author_mismatched), (2, 2, 0))
        self.assertEqual((second.present, second.section_authored, second.section_author_mismatched), (2, 0, 0))
        self.assertEqual(write.call_args_list, [
            call(ready.document.doc_id, self.pipeline, (restored,)),
            call(partial.document.doc_id, self.pipeline, (added,)),
        ])
        self.assertEqual(ready.section_authors[self.pipeline], {restored.section_id: restored})
        self.assertEqual(partial.section_authors[self.pipeline], {kept.section_id: kept, added.section_id: added})
        self.assertIs(partial.section_authors[self.pipeline][kept.section_id], kept)

    def test_section_author_backfill_does_not_count_a_document_with_all_authors_held(self) -> None:
        row, = self._ready_without_section_authors(1)
        present = self.record.present(self.source, self.snapshot_date, self.court, self.pipeline)
        self.assertTrue(present[row.opinion_id].section_authors_missing)
        _, dissent, concurrence = row.sections[self.pipeline]
        held = {
            dissent.section_id: sectionauthors.SectionAuthorRow(dissent.section_id, "Quillwhistle", "recorded"),
            concurrence.section_id: sectionauthors.SectionAuthorRow(concurrence.section_id, "", "no_author_line"),
        }
        row.section_authors[self.pipeline] = held.copy()
        with patch.object(self.record, "present", return_value=present):
            counts = self.run_ingest()
        self.assertEqual((counts.present, counts.section_authored, counts.section_author_mismatched), (1, 0, 0))
        self.assertEqual(row.section_authors[self.pipeline], held)
        self.assertEqual(self.record.events, [])

    def test_section_author_backfill_counts_every_section_comparison_mismatch(self) -> None:
        row, = self._ready_without_section_authors(1)
        first, dissent, concurrence = row.sections[self.pipeline]
        end = first.char_end - 1
        moved = replace(first, char_end=end, section_id=caselaw._section_id(
            row.document.doc_id, self.pipeline, first.char_start, end,
        ))
        for mismatch, recorded in (
            ("boundary", (moved, dissent, concurrence)),
            ("type", (replace(first, section_type="plurality"), dissent, concurrence)),
            ("typing source", (first, replace(dissent, typed_by="element"), concurrence)),
            ("order", (first, concurrence, dissent)),
            ("length", (first, dissent)),
        ):
            with self.subTest(mismatch=mismatch), patch.object(self.record, "read_sections", return_value=recorded):
                counts = self.run_ingest()
                self.assertEqual((counts.present, counts.retried, counts.section_authored, counts.section_author_mismatched), (1, 0, 0, 1))
                self.assertEqual((counts.section_formed, counts.section_forms_kept, counts.section_form_mismatched), (0, 0, 0))
                self.assertEqual(row.section_authors, {})
                self.assertEqual(self.record.events, [])

    def test_section_author_backfill_counts_a_text_source_mismatch_before_the_walk(self) -> None:
        row, = self._ready_without_section_authors(1)
        row.document = replace(row.document, text_source="html")
        with patch.object(opiniontext, "walk", side_effect=AssertionError("walk after source mismatch")) as walk:
            counts = self.run_ingest()
        walk.assert_not_called()
        self.assertEqual((counts.present, counts.retried, counts.section_authored, counts.section_author_mismatched), (1, 0, 0, 1))
        self.assertEqual(row.section_authors, {})
        self.assertEqual(self.record.events, [])

    def test_section_author_backfill_counts_a_raising_walk_as_a_mismatch(self) -> None:
        row, = self._ready_without_section_authors(1)
        with patch.object(opiniontext, "walk", side_effect=RecursionError("fictitious walk error")) as walk:
            counts = self.run_ingest()
        walk.assert_called_once()
        self.assertEqual((counts.present, counts.retried, counts.section_authored, counts.section_author_mismatched), (1, 0, 0, 1))
        self.assertEqual(row.section_authors, {})
        self.assertEqual(self.record.events, [])

    def test_backfill_refuses_text_mismatch_and_missing_original(self) -> None:
        row = self._ready_from_original("Fictitious original opinion.")
        altered = cas.put(
            RealHost(), b"Fictitious altered opinion.", root=self.store_root,
        )
        assert isinstance(altered, str)
        row.sha256 = altered
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual(raised.exception.reason, "text-mismatch")
        self.assert_failure(raised.exception)
        self.assertEqual((row.status, row.attempts, row.sections.get(self.pipeline, ())), ("ready", 1, ()))

        row.document = replace(row.document, text_source="bad-column")
        with self.assertRaises(caselaw.CaselawFailure) as refused:
            self.run_ingest()
        self.assertEqual((refused.exception.reason, refused.exception.error),
                         ("text-mismatch", "ValueError"))
        self.assert_failure(refused.exception)
        row.document = replace(row.document, text_source="plain_text")
        row.sha256 = "f" * 64
        with self.assertRaises(caselaw.CaselawFailure) as missing:
            self.run_ingest()
        self.assertEqual(missing.exception.reason, "store")
        self.assert_failure(missing.exception)
        self.assertEqual(self.record.events, [])

    def test_segmenter_exception_refuses_new_and_backfill_without_spending_attempt(self) -> None:
        self.stage(opinions=[_opinion("1", "100", plain_text="Fictitious opinion.")])
        with (patch.object(sections, "segment", side_effect=RuntimeError("private body")),
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("segmenter", "RuntimeError"))
        self.assert_failure(raised.exception)
        row = self.record.rows[1]
        self.assertEqual((row.status, row.attempts, row.sections.get(self.pipeline, ())), ("processing", 0, ()))
        self.assertEqual([event for event, _ in self.record.events], ["begin", "give_back"])

        second = _Record()
        self.record = second
        backfill = self._ready_from_original("Fictitious recovered opinion.")
        with (patch.object(sections, "segment", side_effect=RuntimeError("private body")),
              self.assertRaises(caselaw.CaselawFailure) as refused):
            self.run_ingest()
        self.assertEqual((refused.exception.reason, refused.exception.error),
                         ("segmenter", "RuntimeError"))
        self.assert_failure(refused.exception)
        self.assertEqual((backfill.status, backfill.attempts, backfill.sections.get(self.pipeline, ())),
                         ("ready", 1, ()))
        self.assertEqual(self.record.events, [])

    def test_section_author_backfill_keeps_a_segmenter_exception_as_a_job_failure(self) -> None:
        row, = self._ready_without_section_authors(1)
        attempts = row.attempts
        with (patch.object(sections, "segment", side_effect=RuntimeError("fictitious segmenter error")),
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error), ("segmenter", "RuntimeError"))
        self.assert_failure(raised.exception)
        self.assertEqual(row.attempts, attempts)
        self.assertEqual(row.section_authors, {})
        self.assertEqual(self.record.events, [])

    def test_anchorer_exception_refuses_before_writes_and_gives_back_attempt(self) -> None:
        self.stage(opinions=[_opinion("1", "100", xml_harvard=(
            '<opinion><p>A<page-number>*8</page-number>B</p></opinion>'
        ))])
        with (patch.object(anchors, "anchor", side_effect=RuntimeError("private body")),
              self.assertLogs(caselaw.logger, level="INFO") as logged,
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("anchors", "RuntimeError"))
        self.assert_failure(raised.exception)
        row = self.record.rows[1]
        self.assertEqual((row.status, row.attempts, row.sections.get(self.pipeline, ()),
                          row.anchors.get(self.pipeline, ()), row.anchored_at),
                         ("processing", 0, (), (), None))
        self.assertEqual([event for event, _ in self.record.events], ["begin", "give_back"])
        self.assertIn("action=caselaw_failed", logged.output[-1])
        for token in ("anchored=0", "pgmap_checked=0", "pgmap_disagreeing=0"):
            self.assertIn(token, logged.output[-1])
        self.assertNotIn("private body", logged.output[-1])

        self.record = _Record()
        backfill = self._ready_from_original("Fictitious recovered opinion.", anchored=False)
        with (patch.object(anchors, "anchor", side_effect=RuntimeError("private body")),
              self.assertRaises(caselaw.CaselawFailure) as refused):
            self.run_ingest()
        self.assertEqual((refused.exception.reason, refused.exception.error),
                         ("anchors", "RuntimeError"))
        self.assertEqual((backfill.status, backfill.attempts, backfill.sections.get(self.pipeline, ()),
                          backfill.anchors.get(self.pipeline, ()), backfill.anchored_at),
                         ("ready", 1, (), (), None))
        self.assertEqual(self.record.events, [])

    def test_per_curiam_flag_is_read_and_bad_value_refuses_opinions(self) -> None:
        self.stage(opinions=[_opinion(
            "1", "100", per_curiam="t", plain_text="Fictitious body.",
        )])
        self.assertEqual(self.run_ingest().ready, 1)
        self.assertEqual(self.record.rows[1].sections[self.pipeline][0].section_type, "per_curiam")
        self.stage(opinions=[_opinion(
            "2", "100", per_curiam="maybe", plain_text="Fictitious body.",
        )])
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table),
                         ("malformed", "opinions"))
        self.assert_failure(raised.exception)
        self.assertNotIn(2, self.record.rows)

    def test_processing_attempts_retry_and_interrupt_at_the_bound(self) -> None:
        self.stage(opinions=[_opinion(str(index), "100", plain_text=f"Fiction {index}.")
                             for index in range(1, 4)])
        for index, attempts in enumerate((0, 1, caselaw.MAX_ATTEMPTS), start=1):
            self.record.seed(index, "processing", attempts, court=self.court,
                             source=self.source, snapshot=self.snapshot_date, now=self.now)
        counts = self.run_ingest()
        self.assertEqual(counts, caselaw.IngestCounts(
            3, 0, 2, 1, 2, 1, 0, 2, 0, 0, 2, 2, 0, 2, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual([(self.record.rows[index].status, self.record.rows[index].attempts)
                          for index in (1, 2)], [("ready", 1), ("ready", 2)])
        third = self.record.rows[3]
        self.assertEqual((third.status, third.failure_reason, third.sha256),
                         ("failed", "interrupted", None))
        self.assertNotIn(hashlib.sha256(b"Fiction 3.").hexdigest(), self._objects())
        self.assertEqual([event for event, _ in self.record.events],
                         ["retry", "ready", "retry", "ready", "failed"])

    def test_store_refusal_gives_back_then_retries_from_zero(self) -> None:
        self.stage()
        self.store_root.rmdir()
        self.store_root.write_text("occupied fictitious store root")
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual(raised.exception.reason, "store")
        first = self.record.rows[1]
        self.assertEqual((first.status, first.attempts, first.sha256),
                         ("processing", 0, None))
        self.assertEqual([event for event, _ in self.record.events], ["begin", "give_back"])
        self.assert_failure(raised.exception)
        self.store_root.unlink()
        self.store_root.mkdir(mode=cas.DIRECTORY_MODE)
        self.store_root.chmod(cas.DIRECTORY_MODE)
        self.assertEqual(self.run_ingest(), caselaw.IngestCounts(
            1, 0, 1, 0, 1, 0, 0, 1, 0, 0, 1, 1, 0, 1, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=1, date_contradicted_by_reporter={},
        ))
        self.assertEqual((first.status, first.attempts), ("ready", 1))
        self.assertEqual([event for event, _ in self.record.events],
                         ["begin", "give_back", "retry", "ready"])
        self.assertFalse(self.failure_path.exists())

    def test_limit_counts_seen_rows_and_repeat_changes_nothing(self) -> None:
        self.stage(opinions=[_opinion(str(index), "100", plain_text=f"Fiction {index}.")
                             for index in range(1, 4)])
        self.assertEqual(self.run_ingest(limit=2), caselaw.IngestCounts(
            2, 0, 2, 0, 0, 0, 0, 2, 0, 0, 2, 2, 0, 2, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=2, date_contradicted_by_reporter={},
        ))
        names = self._objects()
        events = list(self.record.events)
        self.assertEqual(self.run_ingest(limit=2), caselaw.IngestCounts(
            2, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            en_banc_backfilled=0, en_banc_true=0, en_banc_by_rule={},
            section_authored=0, section_author_mismatched=0,
            section_formed=0, section_forms_kept=0, section_form_mismatched=0, precedential_rewritten=0,
            citation_count_backfilled=0, citation_count_positive=1,
            citation_count_zero=0, citation_count_blank=0,
            caption_family_names_backfilled=0, caption_family_names_read=0, caption_family_names_none=1,
            date_contradiction_rows_written=0, date_contradicted_by_reporter={},
        ))
        self.assertEqual(self._objects(), names)
        self.assertEqual(self.record.events, events)
        self.assertNotIn(3, self.record.rows)

    def test_invalid_arguments_and_missing_stage_file_safe_reasons(self) -> None:
        self.stage()
        invalid = (
            ("bad", self.snapshot, self.court, None),
            (self.label, "fictional-dump-2099-99-02", self.court, None),
            (self.label, self.snapshot, "Bad Court", None),
            (self.label, self.snapshot, self.court, True),
            (self.label, self.snapshot, self.court, caselaw.LIMIT_MAX + 1),
            (self.label, self.snapshot, self.court, 0),
        )
        for label, snapshot, court, limit in invalid:
            with self.subTest(arguments=(label, snapshot, court, limit)):
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    caselaw.ingest(self.work_root, self.store_root,
                                   label, snapshot, court, limit, self.job, self.record,
                                   pipeline=self.pipeline)
                self.assertEqual(raised.exception.reason, "invalid")
                if label == self.label and snapshot == self.snapshot and court == self.court:
                    self.assert_failure(raised.exception)
        self.assertEqual(self.record.present_calls, [])
        (self.whole / staging.STAGE_RECORD_NAME).unlink()
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual(raised.exception.reason, "missing-stage")
        self.assert_failure(raised.exception)

    def test_courts_argument_is_validated_before_record_access(self) -> None:
        self.stage()
        invalid_values: tuple[dict[str, dict[str, object]], ...] = (
            {"Bad Court": {"level": "circuit", "circuit": "ca6", "state": None}},
            {self.court: {"level": "imaginary", "circuit": None, "state": None}},
            {self.court: {"level": "circuit", "circuit": "ca12", "state": None}},
            {self.court: {"level": "circuit", "circuit": "ca6", "state": "ZZ"}},
        )
        for courts in invalid_values:
            with self.subTest(courts=courts), self.assertRaises(caselaw.CaselawFailure) as raised:
                self.run_ingest(courts=courts)
            self.assertEqual(raised.exception.reason, "invalid")
        for mapping, expected in ((None, "invalid"), ({}, "stage-mismatch")):
            with self.subTest(courts=mapping), self.assertRaises(caselaw.CaselawFailure) as raised:
                caselaw.ingest(
                    self.work_root, self.store_root,
                    self.label, self.snapshot, self.court, None, self.job, self.record,
                    courts=mapping, pipeline=self.pipeline,
                )
            self.assertEqual(raised.exception.reason, expected)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest(courts={
                self.court: {"level": "circuit", "circuit": "ca6", "state": None},
                "court2": {"level": "circuit", "circuit": "ca5", "state": None},
            })
        self.assertEqual(raised.exception.reason, "stage-mismatch")
        self.assertEqual(self.record.present_calls, [])
        self.assertEqual(self.record.rows, {})

    def test_stage_chain_refusals_name_the_damaged_court(self) -> None:
        self.stage(record_courts=["othercourt"])
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual(raised.exception.reason, "stage-mismatch")
        self.assert_failure(raised.exception)
        cases: tuple[
            tuple[list[dict[str, str]] | None, list[dict[str, str]] | None], ...
        ] = (
            ([], None),
            (None, []),
            ([{"id": "10", "docket_number": "23-A", "court_id": "othercourt"}], None),
        )
        for dockets, clusters in cases:
            with self.subTest(dockets=dockets, clusters=clusters):
                self.stage(dockets=dockets, clusters=clusters)
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual((raised.exception.reason, raised.exception.table),
                                 ("stage-mismatch", "opinions"))
                self.assert_failure(raised.exception)
        self.assertEqual(self.record.rows, {})

    def test_malformed_header_id_date_and_boolean_name_the_table(self) -> None:
        cases: tuple[tuple[str, str, str], ...] = (
            ("opinions", "header", "ValueError"),
            ("opinions", "width", "StageFailure"),
            ("dockets", "id", "ValueError"),
            ("opinion-clusters", "date", "ValueError"),
            ("opinion-clusters", "boolean", "ValueError"),
        )
        for table, defect, error in cases:
            with self.subTest(table=table, defect=defect):
                self.stage()
                path = self.court_dir / f"{table}.csv"
                body = path.read_text()
                if defect == "header":
                    body = body.replace("type,", "missing_type,", 1)
                elif defect == "width":
                    body += '"extra"\n'
                elif defect == "id":
                    body = body.replace('"10"', '"zero"', 1)
                elif defect == "date":
                    body = body.replace('"2099-01-01"', '"2099-99-01"', 1)
                else:
                    body = body.replace('"f"', '"maybe"', 1)
                path.write_text(body)
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual((raised.exception.reason, raised.exception.table,
                                  raised.exception.error), ("malformed", table, error))
                self.assert_failure(raised.exception)

    def test_opinions_without_author_column_are_refused(self) -> None:
        self.stage()
        self._csv("opinions", tuple(column for column in OPINION_COLUMNS if column != "author_str"), [
            _opinion("1", "100", plain_text="Fictitious opinion."),
        ])
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table, raised.exception.error),
                         ("malformed", "opinions", "ValueError"))
        self.assert_failure(raised.exception)
        self.assertEqual(self.record.events, [])

    def test_malformed_cluster_citation_counts_refuse_before_writing(self) -> None:
        for cell in ("seven", "+7", "-7", "7.0", " 7", "7 ", str(1 << 31)):
            with self.subTest(cell=cell):
                self.stage(clusters=[_cluster(citation_count=cell)])
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual((raised.exception.reason, raised.exception.table, raised.exception.error),
                                 ("malformed", "opinion-clusters", "ValueError"))
                self.assert_failure(raised.exception)
                self.assertEqual(self.record.events, [])
                self.assertEqual(self.record.rows, {})
                self.assertEqual(self._objects(), set())

    def test_clusters_without_required_metadata_columns_are_refused(self) -> None:
        for missing in ("judges", "other_dates", "headmatter", "citation_count"):
            with self.subTest(missing=missing):
                self.stage()
                columns = tuple(column for column in CLUSTER_COLUMNS if column != missing)
                self._csv("opinion-clusters", columns, [_cluster()])
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual((raised.exception.reason, raised.exception.table, raised.exception.error),
                                 ("malformed", "opinion-clusters", "ValueError"))
                self.assert_failure(raised.exception)
                self.assertEqual(self.record.events, [])

    def test_database_and_local_failures_are_filed_with_classes(self) -> None:
        self.stage()
        self.record.fail_present = caselaw.CaselawFailure("database", error="OperationalError")
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("database", "OperationalError"))
        self.assert_failure(raised.exception)
        self.assertEqual(self.record.closed, 1)
        self.record.fail_present = None
        with (patch("gideon.worker.caselaw.os.open", side_effect=PermissionError("private path")),
              self.assertRaises(caselaw.CaselawFailure) as raised):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("local", "PermissionError"))
        self.assert_failure(raised.exception)

    def test_busy_lock_and_symbolic_links_refuse_without_following(self) -> None:
        self.stage()
        with self.lock_path.open("w") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    self.run_ingest()
                self.assertEqual(raised.exception.reason, "busy")
                self.assert_failure(raised.exception, file=False)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        self.lock_path.unlink()

        target = self.work_root / "outside-court"
        self.court_dir.rename(target)
        self.court_dir.symlink_to(target, target_is_directory=True)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual(raised.exception.reason, "stage-mismatch")
        self.court_dir.unlink()
        target.rename(self.court_dir)

        target = self.work_root / "outside-lock"
        target.write_text("fictitious lock target")
        self.lock_path.symlink_to(target)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            self.run_ingest()
        self.assertEqual(raised.exception.reason, "stage-mismatch")
        self.assertEqual(target.read_text(), "fictitious lock target")
        self.assertEqual(self.record.rows, {})

    def test_failed_log_reports_citation_counts_after_a_partial_fill(self) -> None:
        self.stage(
            clusters=[_cluster(case_name="Ada Quillwhistle v. Fictitious Company",
                               headmatter="<parties>Ada QUILLWHISTLE v. FICTITIOUS COMPANY</parties>"),
                      _cluster(id="101", citation_count=""), _cluster(id="102", citation_count=" ")],
            opinions=[
                _opinion("1", "100", plain_text="Fictitious recorded opinion."),
                _opinion("2", "100", per_curiam="maybe", plain_text="Fictitious malformed opinion."),
            ],
        )
        row = self.record.seed(
            1, "ready", 1, court=self.court, source=self.source, snapshot=self.snapshot_date, now=self.now,
        )
        row.citation_count = None
        with (
            self.assertLogs(caselaw.logger, level="INFO") as logged,
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            self.run_ingest()
        self.assertEqual((raised.exception.reason, raised.exception.table), ("malformed", "opinions"))
        self.assertIn("action=caselaw_failed", logged.output[-1])
        self.assertIn("citation_count_backfilled=1 citation_count_positive=1 "
                      "citation_count_zero=0 citation_count_blank=2", logged.output[-1])
        self.assertIn("caption_family_names_backfilled=1 caption_family_names_read=1 "
                      f"caption_family_names_none=2 caption_names_rule={captionnames.CAPTION_NAMES_RULE}", logged.output[-1])
        self.assertEqual(row.caption_family_names, ("Quillwhistle", None))
        self.assertNotIn("Quillwhistle", logged.output[-1])

    def test_logs_exclude_opinion_docket_citation_author_and_en_banc_field_text(self) -> None:
        sentinel = "PRIVATE_CASELAW_SENTINEL"
        author_sentinel = "PRIVATE_CASELAW_AUTHOR_SENTINEL"
        section_author_sentinel = "FictitiousQuillwhistle"
        en_banc_sentinel = "PRIVATE_CASELAW_EN_BANC_SENTINEL"
        self.stage(
            dockets=[{"id": "10", "docket_number": sentinel, "court_id": self.court}],
            clusters=[_cluster(
                case_name=sentinel, judges=en_banc_sentinel, other_dates=en_banc_sentinel,
                headmatter=f"{EN_BANC_HEADMATTER} {en_banc_sentinel}",
            )],
            citations=[{"id": "1", "cluster_id": "100", "volume": "1",
                        "reporter": sentinel, "page": "2"}],
            opinions=[_opinion(
                "1", "100", plain_text=f"Justice {section_author_sentinel}, dissenting.\n\n{sentinel}",
                author_str=author_sentinel,
            )],
        )
        output = io.StringIO()
        root_logger = logging.getLogger()
        previous_handlers = list(root_logger.handlers)
        previous_level = root_logger.level
        ticks = iter(range(0, 10000, fetch.LOG_INTERVAL_SECONDS + 1))
        logs.install_handler(output)
        try:
            with patch.dict(enbanc.ENABLED, {self.court: ("headmatter_phrase",)}, clear=True):
                self.run_ingest(
                    monotonic=lambda: float(next(ticks)),
                    find=lambda text: (FoundCitation(
                        text.index(sentinel), text.index(sentinel) + len(sentinel),
                        "reference", "unknown", None, None, None, None, None, None,
                    ),),
                )
        finally:
            root_logger.handlers[:] = previous_handlers
            root_logger.setLevel(previous_level)
        lines = output.getvalue().splitlines()
        self.assertTrue(any("action=caselaw_progress" in line for line in lines))
        self.assertIn("action=caselaw_end", lines[-1])
        self.assertIn("en_banc_backfilled=0 section_authored=1 section_author_mismatched=0 "
                      f"section_formed=1 section_forms_kept=1 section_form_mismatched=0 form_rule={sectionforms.FORM_RULE} "
                      "precedential_rewritten=0 en_banc_true=1 en_banc_by_rule=headmatter_phrase=1", lines[-1])
        self.assertIn("citation_count_backfilled=0 citation_count_positive=1 "
                      "citation_count_zero=0 citation_count_blank=0", lines[-1])
        self.assertIn("date_contradiction_rows_written=1 date_contradicted_by_reporter=- ", lines[-1])
        for line in lines[:-1]:
            self.assertNotIn("date_contradiction_rows_written=", line)
            self.assertNotIn("date_contradicted_by_reporter=", line)
        self.assertTrue(any("en_banc_true=0 en_banc_by_rule=-" in line for line in lines))
        for line in lines:
            self.assertNotIn(sentinel, line)
            self.assertNotIn(author_sentinel, line)
            self.assertNotIn(section_author_sentinel, line)
            self.assertNotIn("dissenting", line)
            self.assertNotIn(en_banc_sentinel, line)
            self.assertIn("sectioned=", line)
            self.assertIn("anchored=", line)
            self.assertIn("pgmap_checked=", line)
            self.assertIn("pgmap_disagreeing=", line)
            self.assertIn("cited=", line)
            self.assertIn("treated=", line)
            self.assertIn("picked=", line)
            self.assertIn("signalled=", line)
            self.assertIn("named=", line)
            self.assertRegex(line, r"\bflagged=\d+ authored=\d+\b")
            self.assertRegex(line, r"\ben_banc_backfilled=\d+ section_authored=\d+ section_author_mismatched=\d+ "
                             r"section_formed=\d+ section_forms_kept=\d+ section_form_mismatched=\d+ form_rule=\d+ "
                             r"precedential_rewritten=\d+ en_banc_true=\d+ en_banc_by_rule=\S+")
            self.assertRegex(line, r"\bcitation_count_backfilled=[0-9]+ citation_count_positive=[0-9]+ "
                             r"citation_count_zero=[0-9]+ citation_count_blank=[0-9]+\b")
            self.assertIn(f"en_banc_rule={enbanc.EN_BANC_RULE} ", line)
            self.assertIn("ambiguous=", line)
        self.assertEqual(self.record.rows[1].citations[self.pipeline][0].raw_cite, sentinel)
        self.assertEqual(self.record.rows[1].case_name, sentinel)
        section_author, = self.record.rows[1].section_authors[self.pipeline].values()
        self.assertEqual(section_author.author, section_author_sentinel)
        self.assertNotIn(section_author_sentinel, repr(self.record.rows[1]))
        opinion = self.record.rows[1].opinion
        assert opinion is not None
        self.assertEqual(opinion.author, author_sentinel)
        self.assertNotIn(author_sentinel, repr(opinion))
        self.assertNotIn(en_banc_sentinel, repr(opinion))
        self.assertNotIn("en_banc=", repr(opinion))


class _CapturedConnection:
    """Capture SQL calls and transaction boundaries without a database."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[object, ...]]] = []
        self.rows: list[tuple[object, ...]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.fail_execute = False
        self.fail_commit = False
        self.fail_close = False

    def cursor(self) -> _CapturedConnection:
        return self

    def __enter__(self) -> _CapturedConnection:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, statement: str, parameters: tuple[object, ...]) -> None:
        self.statements.append((statement, parameters))
        if self.fail_execute:
            raise psycopg.OperationalError("private database detail")

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows

    def commit(self) -> None:
        if self.fail_commit:
            raise psycopg.OperationalError("private database detail")
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        if self.fail_close:
            raise psycopg.OperationalError("private database detail")
        self.closed = True


class PsycopgDocumentRecord(unittest.TestCase):
    """The SQL record binds metadata and commits each transition once."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.password = Path(temporary.name) / "password"
        self.password.write_text("fictitious-secret")
        self.configuration = settings.Settings(
            "db.example.test", 5432, "gideon", "gideon_worker", self.password, 2,
            "http://store.example.test:9200", "example-user", self.password,
            "http://vectors.example.test:6333", self.password,
            "http://embed.example.test:8000", self.password,
            "corpus.example.test", 5432, "example-corpus", "example-reader", self.password,
        )
        self.connection = _CapturedConnection()
        self.connection_kwargs: dict[str, object] = {}

    def connect(self, **kwargs: object) -> _CapturedConnection:
        self.connection_kwargs = kwargs
        return self.connection

    def test_statements_bind_only_record_fields_and_commit_once_per_method(self) -> None:
        now = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
        snapshot = now.date()
        version = "1000.0.0"
        document = caselaw.NewDocument(
            "a" * 64, "caselaw", "fictional-dump", snapshot, "plain_text", now,
        )
        opinion = caselaw.NewOpinion(
            91, document.doc_id, "court1", 100, "23-A", snapshot, False,
            "published", "Published", ("1 Example 2", "3 Example 4"), "020",
            "PRIVATE_CASELAW_SENTINEL", False,
            author="Fictitious Author", en_banc=True, citation_count=FICTITIOUS_CITATION_COUNT,
            caption_family_names=("Quillwhistle", None),
        )
        self.connection.rows = [(
            91, document.doc_id, "processing", 0, "plain_text", None, None, False, False,
            False, None, None, False, True, True, False, False, False, False, False, False, opinion.precedential,
        )]
        section = caselaw.NewSection(
            "d" * 64, document.doc_id, 0, "footnote", "markup", 4, 9,
            "1", 2, None,
        )
        backfilled = replace(section, section_id="e" * 64)
        anchor = caselaw.NewAnchor(
            "f" * 64, document.doc_id, "reporter_page", "72", 4, 9,
            {"stars": "2", "scheme": "2"},
        )
        backfilled_anchor = replace(anchor, anchor_id="0" * 64)
        citation = citations.NewCitation(
            "1" * 64, document.doc_id, 0, 4, 9, section.section_id,
            section.section_type, "case_cite", "full", "1 U.S. 2",
            "1 U.S. 2", None, None, 100, "fictional-pattern@1",
        )
        backfilled_citation = replace(
            citation, citation_id="2" * 64, section_id=backfilled.section_id,
        )
        signal = treatment.NewSignal(
            "3" * 64, citation.citation_id, document.doc_id, "pattern",
            treatment.PATTERN_SET_ID, "overruled", "none", "majority",
            "negative", None, 1, 9,
        )
        backfilled_signal = replace(
            signal, signal_id="4" * 64, citation_id=backfilled_citation.citation_id,
            actor_citation_id=citation.citation_id,
        )
        chunk = chunker.NewChunk(
            "5" * 64, document.doc_id, version, 0,
            section.section_id, section.section_type, 4, 9,
            hashlib.sha256(b"text!").hexdigest(), 2,
        )
        backfilled_chunk = replace(chunk, chunk_id="6" * 64,
                                   section_id=backfilled.section_id)
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.assertEqual(record.present(document.source, snapshot, opinion.court,
                                        version), {
            91: caselaw.PresentRow(
                document.doc_id, "processing", 0, "plain_text", None, None, False, False,
                False, None, None, False, True, True, False, False, False, False, False, opinion.precedential,
            ),
        })
        record.begin(document, opinion)
        assert opinion.case_name is not None
        record.write_name(document.doc_id, opinion.case_name)
        record.write_flag(document.doc_id, opinion.per_curiam is True)
        assert opinion.author is not None
        record.write_author(document.doc_id, opinion.author)
        commits = self.connection.commits
        record.write_en_banc(document.doc_id, False)
        self.assertEqual(self.connection.commits, commits + 1)
        record.retry(document.doc_id)
        record.give_back(document.doc_id)
        record.finish_ready(
            document.doc_id, version, "b" * 64, "c" * 64, now, (section,), (anchor,), (citation,),
            (), (signal,), (chunk,),
        )
        commits = self.connection.commits
        record.write_walk(
            document.doc_id, version, (backfilled,), (backfilled_anchor,),
            (backfilled_citation,), (), (backfilled_signal,), (backfilled_chunk,), now,
        )
        self.assertEqual(self.connection.commits, commits + 1)
        record.write_anchors(document.doc_id, version, (backfilled_anchor,), now)
        self.connection.rows = [astuple(section)]
        self.assertEqual(record.read_sections(document.doc_id, version), (section,))
        record.write_citations(document.doc_id, version, (backfilled_citation,), now)
        self.connection.rows = [astuple(citation)]
        self.assertEqual(record.read_citations(document.doc_id, version), (citation,))
        record.write_signals(document.doc_id, version, (), (backfilled_signal,), now)
        record.write_chunks(document.doc_id, (backfilled_chunk,))
        record.finish_failed(document.doc_id, "unparseable", now, "b" * 64)
        record.close()
        self.assertTrue(self.connection.closed)
        self.assertEqual(self.connection.commits, 17)
        self.assertEqual(self.connection.rollbacks, 0)
        self.assertEqual(self.connection_kwargs, {
            **settings.connection_kwargs(self.configuration), "autocommit": False,
        })
        self.assertEqual(self.connection.statements, [
            (caselaw.PRESENT_SQL, (version, version, version, version,
                                   document.source, snapshot, opinion.court)),
            (caselaw.BEGIN_DOCUMENT_SQL, (
                document.doc_id, document.profile, document.source, snapshot,
                document.text_source, now,
            )),
            (caselaw.BEGIN_OPINION_SQL, (
                opinion.opinion_id, opinion.doc_id, opinion.court, opinion.cluster_id,
                opinion.docket, opinion.decided_date, opinion.decided_date_is_approximate,
                opinion.precedential, opinion.precedential_raw,
                ["1 Example 2", "3 Example 4"], opinion.opinion_type, opinion.case_name,
                opinion.per_curiam, opinion.author, opinion.en_banc, opinion.citation_count,
                ["Quillwhistle", None],
            )),
            (caselaw.NAME_SQL, (opinion.case_name, document.doc_id)),
            (caselaw.FLAG_SQL, (opinion.per_curiam, document.doc_id)),
            (caselaw.AUTHOR_SQL, (opinion.author, document.doc_id)),
            (caselaw.EN_BANC_SQL, (False, document.doc_id)),
            (caselaw.RETRY_SQL, (document.doc_id,)),
            (caselaw.GIVE_BACK_SQL, (document.doc_id,)),
            (caselaw.FINISH_READY_SQL, (
                "b" * 64, "c" * 64, now, now, now,
                treatment.PATTERN_SET_ID, now, version, document.doc_id,
            )),
            (caselaw.SECTION_SQL, (
                section.section_id, document.doc_id, version, 0, "footnote", "markup",
                4, 9, "1", 2, None,
            )),
            (caselaw.ANCHOR_SQL, (
                anchor.anchor_id, document.doc_id, version, "reporter_page", "72", 4, 9,
                '{"scheme": "2", "stars": "2"}',
            )),
            (caselaw.CITATION_SQL, (
                citation.citation_id, document.doc_id, version, citation.ordinal,
                citation.char_start, citation.char_end, citation.section_id,
                citation.section_type, citation.cite_type, citation.cite_form,
                citation.raw_cite, citation.reporter_cite, citation.pincite,
                citation.key, citation.to_cluster, citation.pattern_id,
            )),
            (caselaw.SIGNAL_SQL, (
                signal.signal_id, signal.citation_id, document.doc_id, version,
                signal.signal_source, signal.pattern_set, signal.treatment_signal,
                signal.qualifier, signal.effective_section, signal.state,
                signal.no_state_reason, signal.char_start, signal.char_end, now, None,
            )),
            (caselaw.CHUNK_SQL, (
                chunk.chunk_id, document.doc_id, chunk.pipeline, chunk.ordinal,
                chunk.section_id, chunk.section_type, chunk.char_start, chunk.char_end,
                chunk.content_hash, chunk.token_count,
            )),
            (caselaw.SECTION_SQL, (
                backfilled.section_id, document.doc_id, version, 0, "footnote", "markup",
                4, 9, "1", 2, None,
            )),
            (caselaw.ANCHOR_SQL, (
                backfilled_anchor.anchor_id, document.doc_id, version,
                "reporter_page", "72", 4, 9, '{"scheme": "2", "stars": "2"}',
            )),
            (caselaw.CITATION_SQL, (
                backfilled_citation.citation_id, document.doc_id, version,
                backfilled_citation.ordinal, backfilled_citation.char_start,
                backfilled_citation.char_end, backfilled_citation.section_id,
                backfilled_citation.section_type, backfilled_citation.cite_type,
                backfilled_citation.cite_form, backfilled_citation.raw_cite,
                backfilled_citation.reporter_cite, backfilled_citation.pincite,
                backfilled_citation.key, backfilled_citation.to_cluster,
                backfilled_citation.pattern_id,
            )),
            (caselaw.SIGNAL_SQL, (
                backfilled_signal.signal_id, backfilled_signal.citation_id,
                document.doc_id, version, backfilled_signal.signal_source,
                backfilled_signal.pattern_set, backfilled_signal.treatment_signal,
                backfilled_signal.qualifier, backfilled_signal.effective_section,
                backfilled_signal.state, backfilled_signal.no_state_reason,
                backfilled_signal.char_start, backfilled_signal.char_end, now, citation.citation_id,
            )),
            (caselaw.CHUNK_SQL, (
                backfilled_chunk.chunk_id, document.doc_id, backfilled_chunk.pipeline,
                backfilled_chunk.ordinal, backfilled_chunk.section_id,
                backfilled_chunk.section_type, backfilled_chunk.char_start,
                backfilled_chunk.char_end, backfilled_chunk.content_hash,
                backfilled_chunk.token_count,
            )),
            (caselaw.ANCHORED_SQL, (now, document.doc_id)),
            (caselaw.MARK_CITED_SQL, (now, document.doc_id)),
            (caselaw.MARK_TREATED_SQL, (treatment.PATTERN_SET_ID, now, version, document.doc_id)),
            (caselaw.ANCHOR_SQL, (
                backfilled_anchor.anchor_id, document.doc_id, version,
                "reporter_page", "72", 4, 9,
                '{"scheme": "2", "stars": "2"}',
            )),
            (caselaw.ANCHORED_SQL, (now, document.doc_id)),
            (caselaw.READ_SECTIONS_SQL, (document.doc_id, version)),
            (caselaw.CITATION_SQL, (
                backfilled_citation.citation_id, document.doc_id, version,
                backfilled_citation.ordinal, backfilled_citation.char_start,
                backfilled_citation.char_end, backfilled_citation.section_id,
                backfilled_citation.section_type, backfilled_citation.cite_type,
                backfilled_citation.cite_form, backfilled_citation.raw_cite,
                backfilled_citation.reporter_cite, backfilled_citation.pincite,
                backfilled_citation.key, backfilled_citation.to_cluster,
                backfilled_citation.pattern_id,
            )),
            (caselaw.MARK_CITED_SQL, (now, document.doc_id)),
            (caselaw.READ_CITATIONS_SQL, (document.doc_id, version)),
            (caselaw.SIGNAL_SQL, (
                backfilled_signal.signal_id, backfilled_signal.citation_id,
                document.doc_id, version, backfilled_signal.signal_source,
                backfilled_signal.pattern_set, backfilled_signal.treatment_signal,
                backfilled_signal.qualifier, backfilled_signal.effective_section,
                backfilled_signal.state, backfilled_signal.no_state_reason,
                backfilled_signal.char_start, backfilled_signal.char_end, now, citation.citation_id,
            )),
            (caselaw.MARK_TREATED_SQL, (treatment.PATTERN_SET_ID, now, version, document.doc_id)),
            (caselaw.CHUNK_SQL, (
                backfilled_chunk.chunk_id, document.doc_id, backfilled_chunk.pipeline,
                backfilled_chunk.ordinal, backfilled_chunk.section_id,
                backfilled_chunk.section_type, backfilled_chunk.char_start,
                backfilled_chunk.char_end, backfilled_chunk.content_hash,
                backfilled_chunk.token_count,
            )),
            (caselaw.FINISH_FAILED_SQL, ("unparseable", "b" * 64, now, document.doc_id)),
        ])
        for statement, parameters in self.connection.statements:
            self.assertNotIn("PRIVATE_CASELAW_SENTINEL", statement)
            self.assertIn("%s", statement)
            self.assertIsInstance(parameters, tuple)
            self.assertEqual(statement.count("%s"), len(parameters))
        self.assertIn("%s::jsonb", caselaw.ANCHOR_SQL)
        self.assertEqual(caselaw.FLAG_SQL, "UPDATE opinions SET per_curiam = %s WHERE doc_id = %s")
        self.assertIn("o.per_curiam IS NOT NULL AS flagged", caselaw.PRESENT_SQL)
        self.assertEqual(caselaw.EN_BANC_SQL, "UPDATE opinions SET en_banc = %s WHERE doc_id = %s")
        self.assertIn(
            "o.en_banc IS NOT NULL AS en_banc_read, o.citation_count IS NOT NULL AS citation_count_read, "
            "o.caption_family_names IS NOT NULL AS caption_family_names_read, EXISTS",
            caselaw.PRESENT_SQL,
        )
        self.assertIn("per_curiam, author, en_banc, citation_count, caption_family_names) VALUES (",
                      caselaw.BEGIN_OPINION_SQL)
        self.assertEqual(caselaw.BEGIN_OPINION_SQL.count("%s"), 17)
        self.assertEqual(caselaw.PRESENT_SQL.count("AND pipeline = %s"), 2)
        self.assertIn(
            "EXISTS (SELECT 1 FROM sections AS s WHERE s.doc_id = d.doc_id AND s.pipeline = %s "
            "AND s.typed_by IN ('row', 'line') AND s.section_type IN ('concurrence', 'dissent', 'concurrence_dissent') "
            "AND NOT EXISTS (SELECT 1 FROM section_authors AS sa WHERE sa.section_id = s.section_id "
            "AND sa.pipeline = s.pipeline)) AS section_authors_missing, "
            "EXISTS (SELECT 1 FROM sections AS s WHERE s.doc_id = d.doc_id AND s.pipeline = %s "
            "AND s.section_type IN ('concurrence', 'dissent', 'concurrence_dissent') "
            "AND NOT EXISTS (SELECT 1 FROM section_forms AS sf WHERE sf.section_id = s.section_id "
            "AND sf.pipeline = s.pipeline)) AS section_forms_missing, o.precedential FROM opinions AS o",
            self.connection.statements[0][0],
        )
        for statement in (caselaw.READ_SECTIONS_SQL, caselaw.READ_CITATIONS_SQL):
            self.assertIn("WHERE doc_id = %s AND pipeline = %s", statement)
        for statement in (caselaw.MARK_TREATED_SQL, caselaw.FINISH_READY_SQL):
            self.assertIn("treated_pipeline = %s", statement)
        self.assertIn("ON CONFLICT (citation_id, signal_source, pattern_set) DO NOTHING",
                      caselaw.SIGNAL_SQL)
        self.assertIn("found_at, actor_citation_id) VALUES (", caselaw.SIGNAL_SQL)
        for statement, position in (
            (caselaw.SECTION_SQL, 2), (caselaw.ANCHOR_SQL, 2), (caselaw.CITATION_SQL, 2),
            (caselaw.SIGNAL_SQL, 3), (caselaw.CHUNK_SQL, 2),
        ):
            with self.subTest(statement=statement):
                columns = statement.split("(", 1)[1].split(")", 1)[0].split(", ")
                self.assertEqual(columns[position], "pipeline")

    def test_section_author_statements_bind_the_court_document_and_pipeline(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        author = "Quillwhistle"
        court = "court1"
        self.connection.rows = [(author,), (author.upper(),)]
        self.assertEqual(record.read_court_authors(court), (author, author.upper()))
        self.assertEqual(self.connection.commits, 1)

        doc_id = "a" * 64
        version = "1000.0.0"
        first = sectionauthors.SectionAuthorRow("b" * 64, author, "recorded")
        second = sectionauthors.SectionAuthorRow("c" * 64, "", "two_judges")
        self.connection.rows = [(first.section_id,), (second.section_id,)]
        self.assertEqual(record.read_authored_section_ids(doc_id, version), frozenset((first.section_id, second.section_id)))
        self.assertEqual(self.connection.commits, 2)
        record.write_section_authors(doc_id, version, (first, second))
        insert = "INSERT INTO section_authors (section_id, doc_id, pipeline, author, basis) VALUES (%s, %s, %s, %s, %s)"
        self.assertEqual(self.connection.statements, [
            ("SELECT DISTINCT author FROM opinions WHERE court = %s AND author <> ''", (court,)),
            ("SELECT section_id FROM section_authors WHERE doc_id = %s AND pipeline = %s", (doc_id, version)),
            (insert, (first.section_id, doc_id, version, first.author, first.basis)),
            (insert, (second.section_id, doc_id, version, second.author, second.basis)),
        ])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (3, 0))

        with (
            patch.object(self.connection, "execute", side_effect=[None, psycopg.errors.UniqueViolation(author)]),
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            record.write_section_authors(doc_id, version, (first, second))
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "UniqueViolation"))
        self.assertNotIn(author, str(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (3, 1))

    def test_section_form_statements_bind_the_document_pipeline_and_nullable_form(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        doc_id = "a" * 64
        version = "1000.0.0"
        first = sectionforms.SectionFormRow("b" * 64, "concurring in the judgment")
        second = sectionforms.SectionFormRow("c" * 64, None)
        self.connection.rows = [(first.section_id,), (second.section_id,)]
        self.assertEqual(record.read_formed_section_ids(doc_id, version), frozenset((first.section_id, second.section_id)))
        self.assertEqual(self.connection.commits, 1)
        record.write_section_forms(doc_id, version, (first, second))
        insert = "INSERT INTO section_forms (section_id, doc_id, pipeline, form) VALUES (%s, %s, %s, %s)"
        self.assertEqual(self.connection.statements, [
            ("SELECT section_id FROM section_forms WHERE doc_id = %s AND pipeline = %s", (doc_id, version)),
            (insert, (first.section_id, doc_id, version, first.form)),
            (insert, (second.section_id, doc_id, version, second.form)),
        ])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (2, 0))

        with (
            patch.object(self.connection, "execute", side_effect=[None, psycopg.errors.UniqueViolation("fictitious detail")]),
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            record.write_section_forms(doc_id, version, (first, second))
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "UniqueViolation"))
        self.assertNotIn("fictitious detail", str(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (2, 1))

    def test_precedential_update_binds_status_and_document_and_commits_once(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        doc_id = "a" * 64
        record.write_precedential(doc_id, "unpublished")
        self.assertEqual(self.connection.statements, [
            ("UPDATE opinions SET precedential = %s WHERE doc_id = %s", ("unpublished", doc_id)),
        ])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))

        self.connection.fail_execute = True
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            record.write_precedential(doc_id, "unpublished")
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.assertNotIn("private database detail", str(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 1))

    def test_citation_count_update_binds_the_count_and_document_and_only_fills_null(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        doc_id = "a" * 64
        record.write_citation_count(doc_id, FICTITIOUS_CITATION_COUNT)
        self.assertEqual(self.connection.statements, [(
            "UPDATE opinions SET citation_count = %s WHERE doc_id = %s AND citation_count IS NULL",
            (FICTITIOUS_CITATION_COUNT, doc_id),
        )])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))

    def test_caption_family_names_update_binds_an_array_and_only_fills_null(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        doc_id = "a" * 64
        pair = (None, "Quillwhistle")
        record.write_caption_family_names(doc_id, pair)
        self.assertEqual(self.connection.statements, [(
            "UPDATE opinions SET caption_family_names = %s WHERE doc_id = %s AND caption_family_names IS NULL",
            ([None, "Quillwhistle"], doc_id),
        )])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))
        self.connection.fail_execute = True
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            record.write_caption_family_names(doc_id, pair)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.assertNotIn("private database detail", str(raised.exception))
        self.assertNotIn("Quillwhistle", str(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 1))

    def test_begin_binds_sql_null_when_no_family_names_are_read(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        now = datetime(2099, 1, 1, tzinfo=UTC)
        document = caselaw.NewDocument("a" * 64, "caselaw", "fictional-dump", now.date(), None, now)
        opinion = caselaw.NewOpinion(1, document.doc_id, "court1", 2, None, now.date(), False,
                                    "published", "Published", (), "020", None, False, None, None)
        record.begin(document, opinion)
        statement, parameters = self.connection.statements[-1]
        self.assertEqual(statement, caselaw.BEGIN_OPINION_SQL)
        self.assertEqual(len(parameters), statement.count("%s"))
        self.assertIsNone(parameters[-1])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))

    def test_volume_date_read_scopes_the_opinions_and_preserves_all_three_verdicts(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        source, snapshot, court = "fictional-dump", date(2099, 1, 2), "court1"
        cite = "98765 F.2d 1"
        rows = [(doc * 64, i, snapshot, [cite], stored)
                for i, (doc, stored) in enumerate(zip("abc", (None, False, True), strict=True), 1)]
        self.connection.rows = list(rows)

        self.assertEqual(record.read_volume_dates(source, snapshot, court), tuple(
            (volumedates.VolumeDateRow(doc_id, cluster_id, decided_date, tuple(cites)), stored)
            for doc_id, cluster_id, decided_date, cites, stored in rows
        ))
        self.assertEqual(self.connection.statements, [(
            "SELECT o.doc_id, o.cluster_id, o.decided_date, o.reporter_cites, o.decided_date_contradicted "
            "FROM opinions AS o JOIN documents AS d ON d.doc_id = o.doc_id "
            "WHERE d.source = %s AND d.source_snapshot = %s AND o.court = %s",
            (source, snapshot, court),
        )])

    def test_volume_date_read_refuses_malformed_rows_as_database_failures(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        at = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
        doc_id, cite = "a" * 64, "98765 F.2d 1"
        for row in (
            (doc_id, 1, at.date(), [cite]),
            (None, 1, at.date(), [cite], None),
            (doc_id, True, at.date(), [cite], None),
            (doc_id, 1, at, [cite], None),
            (doc_id, 1, at.date(), [None], None),
            (doc_id, 1, at.date(), [cite], 0),
        ):
            with self.subTest(row=row):
                self.connection.rows = [row]
                with self.assertRaises(caselaw.CaselawFailure) as raised:
                    record.read_volume_dates("fictional-dump", at.date(), "court1")
                self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "ValueError"))

    def test_date_contradiction_updates_commit_together_and_roll_back_on_the_second_failure(self) -> None:
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        contradicted, uncontradicted = ["a" * 64, "b" * 64], ["c" * 64]
        record.write_date_contradictions([], [])
        self.assertEqual((self.connection.statements, self.connection.commits), ([], 0))

        record.write_date_contradictions(contradicted, uncontradicted)
        update = "UPDATE opinions SET decided_date_contradicted = %s WHERE doc_id = ANY(%s)"
        self.assertEqual(self.connection.statements, [(update, (True, contradicted)), (update, (False, uncontradicted))])
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 0))

        with (
            patch.object(self.connection, "execute", side_effect=[None, psycopg.OperationalError("fictitious detail")]),
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            record.write_date_contradictions(contradicted, uncontradicted)
        self.assertEqual((raised.exception.reason, raised.exception.error), ("database", "OperationalError"))
        self.assertNotIn("fictitious detail", str(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (1, 1))

    def test_presence_decodes_the_treatment_pipeline_and_metadata_bits(self) -> None:
        """The stored set, pipeline, status, and metadata presence survive reads."""

        version = pipeline.PIPELINE_VERSION
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        self.addCleanup(record.close)
        for (flagged, en_banc_read, citation_count_read, caption_family_names_read,
             section_authors_missing, section_forms_missing) in (
            (False, False, False, True, True, False), (False, True, True, False, False, True),
            (True, False, True, True, False, False), (True, True, False, False, True, True),
            (True, True, True, True, True, False),
        ):
            with self.subTest(flagged=flagged, en_banc_read=en_banc_read, citation_count_read=citation_count_read,
                              caption_family_names_read=caption_family_names_read,
                              section_authors_missing=section_authors_missing, section_forms_missing=section_forms_missing):
                self.connection.rows = [(
                    91, "a" * 64, "ready", 1, "plain_text", "b" * 64, "c" * 64,
                    True, True, True, treatment.PATTERN_SET_ID, version, True, True, flagged, not flagged, en_banc_read,
                    citation_count_read, caption_family_names_read, section_authors_missing, section_forms_missing,
                    "unpublished",
                )]
                present = record.present("fictional-dump", date(2099, 1, 2), "court1", version)[91]
                self.assertEqual(present.treated_pipeline, version)
                self.assertTrue(present.treated_at(version))
                self.assertFalse(present.treated_at("1000.0.0"))
                self.assertIs(present.flagged, flagged)
                self.assertIs(present.authored, not flagged)
                self.assertIs(present.en_banc_read, en_banc_read)
                self.assertIs(present.citation_count_read, citation_count_read)
                self.assertIs(present.caption_family_names_read, caption_family_names_read)
                self.assertNotIn("caption_family_names_read", repr(present))
                self.assertIs(present.section_authors_missing, section_authors_missing)
                self.assertIs(present.section_forms_missing, section_forms_missing)
                self.assertEqual(present.precedential, "unpublished")
                self.assertFalse(replace(present, treated_under="fictional-older-set").treated_at(version))

    def test_footnote_parent_with_higher_ordinal_is_written_first(self) -> None:
        now = datetime(2099, 1, 2, 12, 34, tzinfo=UTC)
        doc_id = "a" * 64
        footnote = caselaw.NewSection(
            "d" * 64, doc_id, 0, "footnote", "markup", 0, 4, "1", 9, "f" * 64,
        )
        middle = caselaw.NewSection(
            "e" * 64, doc_id, 1, "majority", "row", 4, 8, None, None, None,
        )
        parent = caselaw.NewSection(
            "f" * 64, doc_id, 2, "concurrence", "line", 8, 12, None, None, None,
        )
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        record.finish_ready(
            doc_id, pipeline.PIPELINE_VERSION, "b" * 64, "c" * 64, now,
            (footnote, middle, parent), (), (), (), (), (),
        )
        record.write_walk(
            doc_id, pipeline.PIPELINE_VERSION, (footnote, middle, parent), (), (), (), (), (), now,
        )
        written = [parameters[0] for statement, parameters in self.connection.statements
                   if statement == caselaw.SECTION_SQL]
        self.assertEqual(written, [middle.section_id, parent.section_id, footnote.section_id] * 2)

    def test_psycopg_error_rolls_back_and_exposes_only_its_class(self) -> None:
        self.connection.fail_execute = True
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            record.retry("a" * 64)
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("database", "OperationalError"))
        self.assertNotIn("private database detail", str(raised.exception))
        self.assertEqual((self.connection.commits, self.connection.rollbacks), (0, 1))
        record.close()

    def test_connect_error_is_database_without_secret_text(self) -> None:
        def refuse(**_kwargs: object) -> _CapturedConnection:
            raise psycopg.OperationalError("private database detail")

        record = caselaw.PsycopgRecord(connect=refuse, worker_settings=self.configuration)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            record.present("fictional-dump", date(2099, 1, 2), "court1",
                           pipeline.PIPELINE_VERSION)
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("database", "OperationalError"))
        self.assertNotIn("private database detail", str(raised.exception))

    def test_commit_and_close_errors_roll_back_with_class_only(self) -> None:
        self.connection.fail_commit = True
        record = caselaw.PsycopgRecord(connect=self.connect, worker_settings=self.configuration)
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            record.retry("a" * 64)
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("database", "OperationalError"))
        self.assertEqual(self.connection.rollbacks, 1)
        self.assertNotIn("private database detail", str(raised.exception))

        self.connection.fail_commit = False
        self.connection.fail_close = True
        with self.assertRaises(caselaw.CaselawFailure) as raised:
            record.close()
        self.assertEqual((raised.exception.reason, raised.exception.error),
                         ("database", "OperationalError"))
        self.assertEqual(self.connection.rollbacks, 2)
        self.assertNotIn("private database detail", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
