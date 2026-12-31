"""Read opinion headers, case facts, and section metadata for a turn.

Within one court, exact date, source snapshot and sequence of docket digits,
cited clusters of equal status link through shared non-vendor cites. The
preferred reporter renders the case, ties going to the lowest cluster id.
Slips join the sole cited case by length against its rendered cluster.
Remaining uncited clusters link by equal status and length, the lowest id
rendering each connected case. Length is the largest passage end offset
under the pinned pipeline.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from types import MappingProxyType
from typing import Final

import anyio
from psycopg import AsyncConnection, AsyncCursor, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.citation import (
    NAMED_SECTIONS,
    SECTION_FORMS,
    SECTION_LABELS,
    FamilyNames,
    is_vendor_reporter,
    read_family_names,
    reporter_rank,
    select_reporter_cite,
)
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure
from gideon.turn.tier import PRECEDENTIAL_VALUES

# exempt: a starting bound, corrected by the opinions timing.
OPINIONS_TIMEOUT_SECONDS: Final = 2.0
# E70: the minimum share of the longer cluster's length needed to join.
CASE_LENGTH_SHARE: Final = 0.5
# Keep this vocabulary in step with gideon.worker.sections.TYPED_BY.
TYPED_BY: Final = ("row", "flag", "element", "line", "markup", "none")
SECTION_READ_TYPES: Final = frozenset({"footnote", *NAMED_SECTIONS})
_OPINIONS_SQL: Final = (
    "SELECT doc_id, case_name, court, decided_date, decided_date_is_approximate, docket, precedential, "
    "reporter_cites, cluster_id, author, en_banc, decided_date_contradicted, caption_family_names "
    "FROM public.opinions WHERE doc_id = ANY(%s)"
)
_SIBLINGS_SQL: Final = (
    "SELECT o.doc_id, s.cluster_id, s.case_name, s.precedential, s.reporter_cites, "
    "(SELECT max(c.char_end) FROM public.chunks AS c WHERE c.doc_id = s.doc_id AND c.pipeline = %s), "
    "s.caption_family_names "
    "FROM public.opinions AS o "
    "JOIN public.documents AS d ON d.doc_id = o.doc_id "
    "JOIN public.opinions AS s ON s.court = o.court AND s.decided_date = o.decided_date "
    "AND regexp_replace(COALESCE(s.docket, ''), '[^0-9]', '', 'g') "
    "= regexp_replace(COALESCE(o.docket, ''), '[^0-9]', '', 'g') "
    "JOIN public.documents AS sd ON sd.doc_id = s.doc_id "
    "AND sd.source = d.source AND sd.source_snapshot = d.source_snapshot AND sd.status = 'ready' "
    "WHERE o.doc_id = ANY(%s) "
    "AND NOT o.decided_date_is_approximate AND o.decided_date_contradicted IS NOT TRUE "
    "AND NOT s.decided_date_is_approximate AND s.decided_date_contradicted IS NOT TRUE"
)
_SECTIONS_SQL: Final = (
    "SELECT s.section_id, s.label, s.typed_by, sa.author, sf.form, p.section_type, p.typed_by, pa.author, pf.form "
    "FROM public.sections AS s "
    "LEFT JOIN public.section_authors AS sa ON sa.section_id = s.section_id AND sa.pipeline = s.pipeline "
    "LEFT JOIN public.section_forms AS sf ON sf.section_id = s.section_id AND sf.pipeline = s.pipeline "
    "LEFT JOIN public.sections AS p ON p.section_id = s.parent_section_id AND p.pipeline = s.pipeline "
    "LEFT JOIN public.section_authors AS pa ON pa.section_id = p.section_id AND pa.pipeline = p.pipeline "
    "LEFT JOIN public.section_forms AS pf ON pf.section_id = p.section_id AND pf.pipeline = p.pipeline "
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
    family_names: FamilyNames | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class CaseFacts:
    """The cluster and citation facts used for an opinion's case."""

    case_key: str
    cluster_id: int
    case_name: str | None = field(repr=False)
    precedential: str
    reporter_cites: tuple[str, ...] = field(repr=False)
    borrowed: bool
    cluster_ids: tuple[int, ...]
    family_names: FamilyNames | None = field(default=None, repr=False)


type _Sibling = tuple[CaseFacts, int | None]
type _SectionParent = tuple[str, str, str | None, str | None]


def _eligible_author(section_type: str, source: str | None, author: str | None) -> str | None:
    if section_type in NAMED_SECTIONS and source in ("row", "line"):
        return author
    return None


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    """Opinion headers and cases by document id, section metadata by section id."""

    headers: Mapping[str, OpinionHeader]
    footnote_labels: Mapping[str, str | None] = field(repr=False)
    typed_by: Mapping[str, str]
    section_authors: Mapping[str, str] = field(repr=False)
    section_forms: Mapping[str, str] = field(repr=False)
    cases: Mapping[str, CaseFacts]
    parents: Mapping[str, _SectionParent] = field(default_factory=lambda: MappingProxyType({}), repr=False)

    def section_author(self, doc_id: str, section_id: str, section_type: str) -> str | None:
        """Return the author kept for a separate writing's section."""

        return _eligible_author(section_type, self.typed_by.get(section_id), self.section_authors.get(section_id))

    def section_form(self, section_id: str, section_type: str) -> str | None:
        """Return the byline form kept for a separate writing's section."""

        return self.section_forms.get(section_id) if section_type in NAMED_SECTIONS else None

    def footnote_parent(self, section_id: str) -> tuple[str | None, str | None, str | None]:
        """Return a footnote's recorded parent type, eligible author, and form."""

        parent = self.parents.get(section_id)
        if parent is None:
            return None, None, None
        section_type, source, author, form = parent
        return section_type, _eligible_author(section_type, source, author), form if section_type in NAMED_SECTIONS else None


def _headers(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, OpinionHeader]:
    headers: dict[str, OpinionHeader] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 13:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        (
            doc_id, case_name, court_id, decided_date, approximate, docket,
            precedential, reporter_cites, cluster_id, author, en_banc, contradicted, family_names,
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
        try:
            names = read_family_names(family_names)
        except ValueError as exc:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions") from exc
        headers[doc_id] = OpinionHeader(
            case_name=case_name or None, court_id=court_id, year=None if omit_date else decided_date.year,
            docket=docket, precedential=precedential, reporter_cites=tuple(reporter_cites),
            decided_date=None if omit_date else decided_date, cluster_id=cluster_id,
            author=author if author and author.strip() else None,
            en_banc=en_banc,
            family_names=names,
        )
    if headers.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return headers


def _siblings(rows: Sequence[tuple[object, ...]], requested: set[str]) -> dict[str, list[_Sibling]]:
    siblings: dict[str, list[_Sibling]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 7:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        doc_id, cluster_id, case_name, precedential, reporter_cites, length, family_names = row
        if not (
            isinstance(doc_id, str) and doc_id in requested
            and type(cluster_id) is int
            and (case_name is None or isinstance(case_name, str))
            and isinstance(precedential, str) and precedential in PRECEDENTIAL_VALUES
            and isinstance(reporter_cites, list)
            and all(isinstance(cite, str) and cite.strip() for cite in reporter_cites)
            and (length is None or (type(length) is int and length > 0))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        try:
            names = read_family_names(family_names)
        except ValueError as exc:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions") from exc
        facts = CaseFacts(
            str(cluster_id), cluster_id, case_name or None, precedential, tuple(reporter_cites), False, (cluster_id,), names,
        )
        siblings[doc_id].append((facts, length))
    return siblings


def _component(start: int, candidates: set[int], linked: Callable[[int, int], bool]) -> set[int]:
    """Follow direct links until every reachable cluster is in the case."""

    members = {start}
    pending = [start]
    while pending:
        current = pending.pop()
        for other in candidates - members:
            if linked(current, other):
                members.add(other)
                pending.append(other)
    return members


def _lengths_match(left: int | None, right: int | None) -> bool:
    return left is not None and right is not None and min(left, right) / max(left, right) >= CASE_LENGTH_SHARE


def _case_clusters(
    clusters: Mapping[int, CaseFacts], lengths: Mapping[int, int], own: int, disputed: bool,
) -> tuple[CaseFacts, set[int]]:
    """Return the rendered cluster and all members of the requested document's case."""

    cites: dict[int, set[str]] = {}
    for cluster_id, facts in clusters.items():
        if select_reporter_cite(facts.reporter_cites) is not None:
            cites[cluster_id] = {
                " ".join(cite.split()) for cite in facts.reporter_cites
                if cite.split() and not is_vendor_reporter(cite.split()[1:-1])
            }

    def linked(left: int, right: int) -> bool:
        return clusters[left].precedential == clusters[right].precedential and not cites[left].isdisjoint(cites[right])

    uncited = clusters.keys() - cites.keys()
    if cites and (own in cites or not disputed):
        start = own if own in cites else next(iter(cites))
        members = _component(start, set(cites), linked)
        rendered = min(members, key=lambda key: (reporter_rank(clusters[key].reporter_cites), key))
        if not disputed and len(members) == len(cites):
            slips = {key for key in uncited if _lengths_match(lengths.get(key), lengths.get(rendered))}
            members.update(slips)
            uncited.difference_update(slips)
        if own in members:
            return clusters[rendered], members

    same_status = {key for key in uncited if clusters[key].precedential == clusters[own].precedential}
    members = _component(own, same_status, lambda left, right: _lengths_match(lengths.get(left), lengths.get(right)))
    return clusters[min(members)], members


def _cases(headers: Mapping[str, OpinionHeader], siblings: Mapping[str, list[_Sibling]]) -> dict[str, CaseFacts]:
    cases: dict[str, CaseFacts] = {}
    for doc_id, header in headers.items():
        own = header.cluster_id
        original = CaseFacts(
            str(own), own, header.case_name, header.precedential, header.reporter_cites, False, (own,), header.family_names,
        )
        cases[doc_id] = original
        if not siblings.get(doc_id):
            continue
        rows: dict[int, set[CaseFacts]] = defaultdict(set)
        rows[own].add(original)
        lengths: dict[int, int] = {}
        for candidate, length in siblings[doc_id]:
            rows[candidate.cluster_id].add(candidate)
            if length is not None:
                lengths[candidate.cluster_id] = max(lengths.get(candidate.cluster_id, 0), length)
        clusters = {key: next(iter(facts)) for key, facts in rows.items() if len(facts) == 1}
        if own not in clusters:
            continue
        # A cited cluster with disagreeing rows counts as a separate case and cannot lend its citation.
        disputed = any(
            len(facts) > 1 and any(select_reporter_cite(row.reporter_cites) is not None for row in facts)
            for facts in rows.values()
        )
        rendered, members = _case_clusters(clusters, lengths, own, disputed)
        shown = select_reporter_cite(rendered.reporter_cites)
        borrowed = shown is not None and all(shown.split() != cite.split() for cite in header.reporter_cites)
        cases[doc_id] = replace(rendered, cluster_ids=tuple(sorted(members)), borrowed=borrowed)
    return cases


def _sections(
    rows: Sequence[tuple[object, ...]], requested: set[str],
) -> tuple[dict[str, str | None], dict[str, str], dict[str, str], dict[str, str], dict[str, _SectionParent]]:
    labels: dict[str, str | None] = {}
    typed_by: dict[str, str] = {}
    authors: dict[str, str] = {}
    forms: dict[str, str] = {}
    parents: dict[str, _SectionParent] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 9:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        section_id, label, source, author, form, parent_type, parent_source, parent_author, parent_form = row
        if not (
            isinstance(section_id, str) and section_id in requested and section_id not in labels
            and (label is None or isinstance(label, str))
            and isinstance(source, str) and source in TYPED_BY
            and (author is None or isinstance(author, str))
            and (form is None or (isinstance(form, str) and form in SECTION_FORMS))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        if parent_type is None:
            if parent_source is not None or parent_author is not None or parent_form is not None:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        elif (
            not isinstance(parent_type, str) or parent_type not in SECTION_LABELS
            or not isinstance(parent_source, str) or parent_source not in TYPED_BY
            or (parent_author is not None and not isinstance(parent_author, str))
            or (parent_form is not None and (not isinstance(parent_form, str) or parent_form not in SECTION_FORMS))
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
        else:
            parents[section_id] = (parent_type, parent_source, parent_author or None, parent_form)
        labels[section_id] = label
        typed_by[section_id] = source
        if author:
            authors[section_id] = author
        if form is not None:
            forms[section_id] = form
    if labels.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions")
    return labels, typed_by, authors, forms, parents


async def _fetch_rows(cursor: AsyncCursor[tuple[object, ...]]) -> list[tuple[object, ...]]:
    try:
        return await cursor.fetchall()
    except DataError:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "opinions") from None


async def read_opinions(
    record: RecordCoordinates, doc_ids: Iterable[str], section_ids: Iterable[str],
    *, pipeline: str, connect: Connect = AsyncConnection.connect, timeout: float = OPINIONS_TIMEOUT_SECONDS,
) -> EvidenceRecord:
    """Read distinct opinions, their cases, and sections under one deadline.

    Exact dates and docket digits qualify cited opinions and slips alike.
    Cited clusters link transitively by status and shared non-vendor cites.
    Slips join the sole cited case by length against its rendered cluster.
    Remaining uncited clusters link transitively by matching status and length.
    Both length checks require the shorter to reach at least ``CASE_LENGTH_SHARE``
    of the longer, with both lengths present. Clusters whose rows disagree
    keep their own facts and lend nothing.
    """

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
        forms: dict[str, str] = {}
        parents: dict[str, _SectionParent] = {}
        siblings: dict[str, list[_Sibling]] = {}
        async with connection.cursor() as cursor:
            await cursor.execute(_OPINIONS_SQL, (ids,))
            headers = _headers(await _fetch_rows(cursor), set(ids))
            qualifying = [
                doc_id for doc_id in ids
                if (header := headers[doc_id]).decided_date is not None
                and header.docket and any("0" <= char <= "9" for char in header.docket)
            ]
            if qualifying:
                await cursor.execute(_SIBLINGS_SQL, (pipeline, qualifying))
                siblings = _siblings(await _fetch_rows(cursor), set(qualifying))
            if distinct_section_ids:
                await cursor.execute(_SECTIONS_SQL, (distinct_section_ids,))
                labels, typed_by, authors, forms, parents = _sections(await _fetch_rows(cursor), set(distinct_section_ids))
        return EvidenceRecord(
            MappingProxyType(headers), MappingProxyType(labels), MappingProxyType(typed_by), MappingProxyType(authors),
            MappingProxyType(forms), MappingProxyType(_cases(headers, siblings)), MappingProxyType(parents),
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
