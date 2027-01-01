"""Read corpus facts under the generation's recorded pick rule and name each flagged case's signal."""

import asyncio
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Final, Literal, cast

import anyio
from psycopg import AsyncConnection, DataError, Error

from gideon.api.settings import RecordCoordinates
from gideon.turn.citation import (
    QUALIFIER_WORDS,
    SECTION_LABELS,
    SIGNAL_WORDS,
    FamilyNames,
    RiskState,
    read_family_names,
)
from gideon.turn.generation import Connect
from gideon.turn.states import State, TurnFailure

# exempt: a release switch for reading and displaying treatment.
RISK_DISPLAY: Final[bool] = True
# exempt: a starting bound, corrected by the treatment timing.
RISK_TIMEOUT_SECONDS: Final = 2.0

PATTERN_ELEMENT_KEYS: Final = frozenset({
    "source", "pattern_set", "signal", "qualifier", "state", "section",
    "citation_id", "doc_id", "citing_cluster", "court", "year", "actor_cluster",
})
EARLIER_PATTERN_ELEMENT_KEYS: Final = PATTERN_ELEMENT_KEYS - {"actor_cluster"}
LIST_ELEMENT_KEYS: Final = frozenset({
    "source", "row_id", "signal", "qualifier", "state", "overruling_name",
    "overruling_cite", "overruling_docket", "overruling_year",
    "overruling_cluster", "overruling_resolution",
})
NO_STATE_REASONS: Final = ("non_holding", "lineage_unverified")
_HOLDING_SECTIONS: Final = ("majority", "per_curiam")
_PATTERN_SET = re.compile(r"treatment/patterns@[1-9][0-9]*")
_PICK_RULE = re.compile(r"[a-z][a-z0-9_/-]*@[1-9][0-9]*")
_PIPELINE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")

_PIPELINE_SQL: Final = "SELECT pipeline FROM public.index_generations WHERE gen_id = %s"
_PATTERN_SET_SQL: Final = (
    "SELECT treatment IS NOT NULL, treatment->'pattern_set', treatment->'signal_pattern', treatment->'pick_rule' "
    "FROM public.build_reports "
    "WHERE gen_id = %s ORDER BY written_at DESC LIMIT 1"
)
_TREATMENT_SQL: Final = (
    "SELECT cluster_id, state, signals FROM public.cluster_treatment "
    "WHERE gen_id = %s AND cluster_id = ANY(%s)"
)
_CITATION_SCOPE: Final = "c.pipeline = %s AND c.to_cluster = ANY(%s::bigint[])"
OPINION_SCOPE: Final = (
    "d.status = 'ready' AND d.source_snapshot = ANY(%s::date[]) AND o.court = ANY(%s)"
)
_CITING_OPINIONS_JOIN: Final = (
    "JOIN public.documents AS d ON d.doc_id = c.doc_id "
    "JOIN public.opinions AS o ON o.doc_id = d.doc_id"
)
_COUNTS_SQL: Final = (
    "SELECT c.to_cluster, count(DISTINCT c.doc_id) FROM public.citations AS c "
    f"{_CITING_OPINIONS_JOIN} WHERE {_CITATION_SCOPE} AND {OPINION_SCOPE} GROUP BY c.to_cluster"
)
_FINDINGS_SQL: Final = (
    "SELECT c.to_cluster, s.no_state_reason, s.treatment_signal, s.qualifier, "
    "s.effective_section, s.citation_id, s.doc_id FROM public.citations AS c "
    "JOIN public.citation_signals AS s "
    "ON s.citation_id = c.citation_id AND s.doc_id = c.doc_id AND s.pipeline = c.pipeline "
    f"{_CITING_OPINIONS_JOIN} WHERE {_CITATION_SCOPE} AND {OPINION_SCOPE} "
    "AND s.pattern_set = %s AND s.signal_source = 'pattern' AND s.state IS NULL "
    "AND s.no_state_reason = ANY(%s) ORDER BY c.to_cluster, s.citation_id"
)
_SOURCES_SELECT: Final = (
    "SELECT o.doc_id, o.case_name, o.court, o.decided_date, o.decided_date_is_approximate, o.decided_date_contradicted, "
    "o.caption_family_names "
    "FROM public.opinions AS o JOIN public.documents AS d ON d.doc_id = o.doc_id "
)
_SOURCES_SQL: Final = (
    f"{_SOURCES_SELECT}WHERE o.doc_id = ANY(%s) AND EXISTS (SELECT 1 FROM public.citations AS c "
    f"WHERE c.doc_id = o.doc_id AND {_CITATION_SCOPE}) AND {OPINION_SCOPE}"
)
# Each arm can use its own target index. Carry the pipeline for the signal join.
_PICKED_EDGES: Final = f"""
    SELECT c.to_cluster, c.citation_id, c.doc_id, c.pipeline
    FROM public.citations AS c
    WHERE {_CITATION_SCOPE}
    UNION ALL
    SELECT pick.to_cluster, c.citation_id, c.doc_id, c.pipeline
    FROM public.citation_picks AS pick
    JOIN public.citations AS c ON c.citation_id = pick.citation_id AND c.pipeline = pick.pipeline
    WHERE pick.pipeline = %s AND pick.rule = %s AND pick.to_cluster = ANY(%s::bigint[])
      AND c.to_cluster IS NULL
"""
_PICKED_COUNTS_SQL: Final = f"""SELECT c.to_cluster, count(DISTINCT c.doc_id)
FROM ({_PICKED_EDGES}) AS c
{_CITING_OPINIONS_JOIN}
WHERE {OPINION_SCOPE}
GROUP BY c.to_cluster"""
_PICKED_FINDINGS_SQL: Final = f"""SELECT c.to_cluster, s.no_state_reason, s.treatment_signal, s.qualifier,
       s.effective_section, s.citation_id, s.doc_id
FROM ({_PICKED_EDGES}) AS c
JOIN public.citation_signals AS s
    ON s.citation_id = c.citation_id AND s.doc_id = c.doc_id AND s.pipeline = c.pipeline
{_CITING_OPINIONS_JOIN}
WHERE {OPINION_SCOPE}
  AND s.pattern_set = %s AND s.signal_source = 'pattern' AND s.state IS NULL
  AND s.no_state_reason = ANY(%s)
ORDER BY c.to_cluster, s.citation_id"""
_PICKED_SOURCES_SQL: Final = f"""{_SOURCES_SELECT}WHERE o.doc_id = ANY(%s)
  AND EXISTS (SELECT 1 FROM ({_PICKED_EDGES}) AS c WHERE c.doc_id = o.doc_id)
  AND {OPINION_SCOPE}"""
_ACTORS_SQL: Final = (
    "SELECT DISTINCT ON (o.cluster_id) o.cluster_id, o.case_name, o.court, "
    "o.decided_date, o.decided_date_is_approximate, o.decided_date_contradicted, o.caption_family_names "
    "FROM public.opinions AS o JOIN public.documents AS d ON d.doc_id = o.doc_id "
    f"WHERE o.cluster_id = ANY(%s::bigint[]) AND {OPINION_SCOPE} ORDER BY o.cluster_id, o.doc_id"
)


@dataclass(frozen=True, slots=True)
class TreatmentBinding:
    """The pinned generation and the corpus covered by its lockfiles."""

    gen_id: str
    court_ids: frozenset[str]
    snapshot_dates: frozenset[str]


@dataclass(frozen=True, slots=True)
class TreatmentSignal:
    """The named signal for a cluster, including whether it names the acting decision."""

    state: RiskState
    source: Literal["pattern", "list"]
    signal: str
    qualifier: str
    name: str | None = field(repr=False)
    court_id: str | None = field(repr=False)
    year: int | None = field(repr=False)
    actor: bool = False
    family_names: FamilyNames | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class CitingOpinion:
    """The citing document and its recorded citation facts."""

    doc_id: str
    name: str | None = field(repr=False)
    court_id: str
    year: int | None
    family_names: FamilyNames | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class PanelSignal:
    """A materialized pattern or list signal for the treatment panel."""

    source: Literal["pattern", "list"]
    state: RiskState
    signal: str
    qualifier: str
    section: str | None = None
    citation_id: str | None = None
    opinion: CitingOpinion | None = None
    overruling_name: str | None = field(default=None, repr=False)
    overruling_year: int | None = None


@dataclass(frozen=True, slots=True)
class NoStateFinding:
    """A pattern finding that sets no risk state."""

    reason: str
    signal: str
    qualifier: str
    section: str
    citation_id: str
    opinion: CitingOpinion


@dataclass(frozen=True, slots=True)
class TreatmentFacts:
    """The treatment facts for one requested case."""

    state: RiskState | Literal["unchecked"]
    citing_count: int
    signals: tuple[PanelSignal, ...]
    findings: tuple[NoStateFinding, ...]


@dataclass(frozen=True, slots=True)
class TreatmentRead:
    """The generation's treatment availability, named signals, and corpus facts under its recorded pick rule."""

    recorded: bool
    named_signals: Mapping[int, TreatmentSignal]
    facts: Mapping[int, TreatmentFacts]


def risk_cluster(treatment: TreatmentRead, cluster_ids: tuple[int, ...], rendered: int) -> int:
    """Choose the strongest named signal, preferring the rendered cluster and then the lowest id."""

    signals = treatment.named_signals
    return min(
        (cluster for cluster in cluster_ids if cluster in signals),
        key=lambda cluster: (signals[cluster].state != "negative", cluster != rendered, cluster),
        default=rendered,
    )


@dataclass(frozen=True, slots=True)
class _PatternSignal:
    state: RiskState
    signal: str
    qualifier: str
    section: str
    citation_id: str
    doc_id: str
    year: int
    actor_cluster: int | None


@dataclass(frozen=True, slots=True)
class _ClusterTreatment:
    state: RiskState
    signals: tuple[PanelSignal | _PatternSignal, ...]
    listed: PanelSignal | None
    patterns: tuple[_PatternSignal, ...]


@dataclass(frozen=True, slots=True)
class _ActorOpinion:
    name: str = field(repr=False)
    court_id: str
    year: int | None
    family_names: FamilyNames | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Finding:
    reason: str
    signal: str
    qualifier: str
    section: str
    citation_id: str
    doc_id: str


def _elements(row_state: RiskState, signals: object, pattern_set: str) -> _ClusterTreatment:
    if not isinstance(signals, list) or not signals:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    listed: PanelSignal | None = None
    elements: list[PanelSignal | _PatternSignal] = []
    patterns: list[_PatternSignal] = []
    for element in signals:
        if not isinstance(element, dict):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        state, source = element.get("state"), element.get("source")
        signal, qualifier = element.get("signal"), element.get("qualifier")
        if not (
            state in ("negative", "caution")
            and isinstance(signal, str) and signal in SIGNAL_WORDS
            and isinstance(qualifier, str) and qualifier in QUALIFIER_WORDS
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        if source == "list" and element.keys() == LIST_ELEMENT_KEYS:
            name, year = element["overruling_name"], element["overruling_year"]
            if (
                row_state != "negative" or state != row_state or not isinstance(name, str) or type(year) is not int
                or not isinstance(element["row_id"], str) or not element["row_id"].strip()
                or (element["overruling_cite"] is not None and not isinstance(element["overruling_cite"], str))
                or (element["overruling_docket"] is not None and not isinstance(element["overruling_docket"], str))
                or (element["overruling_cluster"] is not None and type(element["overruling_cluster"]) is not int)
                or element["overruling_resolution"] not in ("cite", "docket", "ambiguous", "absent")
            ):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
            list_signal = PanelSignal("list", row_state, signal, qualifier, overruling_name=name or None, overruling_year=year)
            elements.append(list_signal)
            if listed is None:
                listed = list_signal
        elif source == "pattern" and element.keys() in (PATTERN_ELEMENT_KEYS, EARLIER_PATTERN_ELEMENT_KEYS):
            citation_id, doc_id, year = element["citation_id"], element["doc_id"], element["year"]
            section = element["section"]
            actor_cluster = element.get("actor_cluster")
            if not (
                element["pattern_set"] == pattern_set and section in _HOLDING_SECTIONS
                and isinstance(citation_id, str) and citation_id.strip()
                and isinstance(doc_id, str) and doc_id.strip()
                and type(year) is int
                and type(element["citing_cluster"]) is int
                and isinstance(element["court"], str) and element["court"].strip()
                and (actor_cluster is None or type(actor_cluster) is int)
            ):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
            pattern = _PatternSignal(
                cast(RiskState, state), signal, qualifier, section, citation_id, doc_id, year, actor_cluster,
            )
            elements.append(pattern)
            if state == row_state:
                patterns.append(pattern)
        else:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    if listed is None and not patterns:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    return _ClusterTreatment(row_state, tuple(elements), listed, tuple(patterns))


def _treatments(
    rows: Sequence[tuple[object, ...]], requested: set[int], pattern_set: str,
) -> dict[int, _ClusterTreatment]:
    treatments: dict[int, _ClusterTreatment] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 3:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        cluster_id, state, signals = row
        if not (
            type(cluster_id) is int and cluster_id in requested and cluster_id not in treatments
            and state in ("negative", "caution")
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        treatments[cluster_id] = _elements(cast(RiskState, state), signals, pattern_set)
    return treatments


def _opinion_year(decided: object, approximate: object, contradicted: object) -> int | None:
    if not (
        type(decided) is date and isinstance(approximate, bool)
        and (contradicted is None or isinstance(contradicted, bool))
    ):
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    return None if approximate or contradicted else decided.year


def _source_opinions(
    rows: Sequence[tuple[object, ...]], requested: set[str],
) -> dict[str, CitingOpinion]:
    sources: dict[str, CitingOpinion] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 7:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        doc_id, name, court, decided, approximate, contradicted, family_names = row
        if not (
            isinstance(doc_id, str) and doc_id in requested and doc_id not in sources
            and (name is None or isinstance(name, str))
            and isinstance(court, str) and court.strip()
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        year = _opinion_year(decided, approximate, contradicted)
        try:
            names = read_family_names(family_names)
        except ValueError as exc:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment") from exc
        sources[doc_id] = CitingOpinion(doc_id, name or None, court, year, names)
    if sources.keys() != requested:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    return sources


def _actor_opinions(
    rows: Sequence[tuple[object, ...]], requested: set[int],
) -> dict[int, _ActorOpinion | None]:
    actors: dict[int, _ActorOpinion | None] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 7:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        cluster_id, name, court, decided, approximate, contradicted, family_names = row
        if not (
            type(cluster_id) is int and cluster_id in requested and cluster_id not in actors
            and (name is None or isinstance(name, str))
            and isinstance(court, str) and court.strip()
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        year = _opinion_year(decided, approximate, contradicted)
        try:
            names = read_family_names(family_names)
        except ValueError as exc:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment") from exc
        actors[cluster_id] = _ActorOpinion(name, court, year, names) if name and name.strip() else None
    return actors


def _citing_counts(rows: Sequence[tuple[object, ...]], requested: set[int]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 2:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        cluster_id, count = row
        if not (
            type(cluster_id) is int and cluster_id in requested and cluster_id not in counts
            and type(count) is int and count >= 0
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        counts[cluster_id] = count
    return counts


def _no_state_findings(rows: Sequence[tuple[object, ...]], requested: set[int]) -> dict[int, list[_Finding]]:
    findings: dict[int, list[_Finding]] = defaultdict(list)
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, tuple) or len(row) != 7:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        cluster_id, reason, signal, qualifier, section, citation_id, doc_id = row
        if not (
            type(cluster_id) is int and cluster_id in requested
            and isinstance(reason, str) and reason in NO_STATE_REASONS
            and isinstance(signal, str) and signal in SIGNAL_WORDS
            and isinstance(qualifier, str) and qualifier in QUALIFIER_WORDS
            and isinstance(section, str) and section in SECTION_LABELS
            and (section in _HOLDING_SECTIONS) == (reason == "lineage_unverified")
            and isinstance(citation_id, str) and citation_id.strip() and citation_id not in seen
            and isinstance(doc_id, str) and doc_id.strip()
        ):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        seen.add(citation_id)
        findings[cluster_id].append(_Finding(reason, signal, qualifier, section, citation_id, doc_id))
    return findings


def _pattern_set(rows: Sequence[tuple[object, ...]]) -> tuple[str, bool, str | None] | None:
    """Return the report's pattern set, pattern switch, and optional pick rule."""

    if not rows:
        return None
    if len(rows) != 1 or not isinstance(rows[0], tuple) or len(rows[0]) != 4:
        raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
    recorded, pattern_set, signal_pattern, pick_rule = rows[0]
    if recorded is False and pattern_set is None and signal_pattern is None and pick_rule is None:
        return None
    if (
        recorded is True and isinstance(pattern_set, str) and _PATTERN_SET.fullmatch(pattern_set)
        and isinstance(signal_pattern, bool)
        and (pick_rule is None or isinstance(pick_rule, str) and _PICK_RULE.fullmatch(pick_rule))
    ):
        return pattern_set, signal_pattern, pick_rule
    raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")


def _panel_signal(signal: PanelSignal | _PatternSignal, sources: Mapping[str, CitingOpinion]) -> PanelSignal:
    if isinstance(signal, _PatternSignal):
        return PanelSignal(
            "pattern", signal.state, signal.signal, signal.qualifier, signal.section, signal.citation_id,
            sources[signal.doc_id],
        )
    return signal


def _named_signal(
    treatment: _ClusterTreatment, sources: Mapping[str, CitingOpinion], actors: Mapping[int, _ActorOpinion | None],
) -> TreatmentSignal:
    if (listed := treatment.listed) is not None:
        return TreatmentSignal(listed.state, "list", listed.signal, listed.qualifier,
                               listed.overruling_name, None, listed.overruling_year)

    actor = None
    if treatment.state == "caution":
        signal = min(treatment.patterns, key=lambda pattern: (-pattern.year, pattern.citation_id))
    else:
        def act_order(candidate: tuple[_PatternSignal, _ActorOpinion | None]) -> tuple[int, int, str]:
            pattern, acting_opinion = candidate
            year = acting_opinion.year if acting_opinion is not None and acting_opinion.year is not None else pattern.year
            return -year, 0 if acting_opinion is not None else 1, pattern.citation_id

        candidates = (
            (pattern, actors.get(pattern.actor_cluster) if pattern.actor_cluster is not None else None)
            for pattern in treatment.patterns
        )
        signal, actor = min(candidates, key=act_order)

    opinion = actor if actor is not None else sources[signal.doc_id]
    return TreatmentSignal(signal.state, "pattern", signal.signal, signal.qualifier,
                           opinion.name, opinion.court_id, opinion.year, actor=actor is not None,
                           family_names=opinion.family_names)


async def read_treatment(
    record: RecordCoordinates, corpus_record: RecordCoordinates, binding: TreatmentBinding, cluster_ids: Iterable[int],
    *, connect: Connect = AsyncConnection.connect, timeout: float = RISK_TIMEOUT_SECONDS,
) -> TreatmentRead:
    """Read treatment and its citing and acting opinions under one deadline."""

    ids = list(dict.fromkeys(cluster_ids))
    requested = set(ids)
    connections = AsyncExitStack()

    async def open_record(
        coordinates: RecordCoordinates,
    ) -> tuple[AsyncConnection[tuple[object, ...]], Callable[[], Awaitable[None]]]:
        password = coordinates.password_file.read_text(encoding="utf-8").strip()
        if not password:
            raise TurnFailure(State.RECORD_UNAVAILABLE, "treatment")
        connection = await connect(
            host=coordinates.host, port=coordinates.port, dbname=coordinates.database_name,
            user=coordinates.role, password=password, autocommit=True,
        )
        closed = False

        async def close() -> None:
            # Once only: a pooled connection given back may already be another read's.
            nonlocal closed
            if not closed:
                closed = True
                await connection.close()

        connections.push_async_callback(close)
        return connection, close

    async def fetch(
        connection: AsyncConnection[tuple[object, ...]], sql: str, params: tuple[object, ...],
    ) -> list[tuple[object, ...]]:
        async with connection.cursor() as cursor:
            await cursor.execute(sql, params)
            try:
                return await cursor.fetchall()
            except DataError:
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment") from None

    async def read_rows() -> TreatmentRead:
        generation, close_generation = await open_record(record)
        pipeline_rows = await fetch(generation, _PIPELINE_SQL, (binding.gen_id,))
        if len(pipeline_rows) != 1 or not isinstance(pipeline_rows[0], tuple) or len(pipeline_rows[0]) != 1:
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        pipeline, = pipeline_rows[0]
        if not isinstance(pipeline, str) or not _PIPELINE.fullmatch(pipeline):
            raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
        report = _pattern_set(await fetch(generation, _PATTERN_SET_SQL, (binding.gen_id,)))
        if report is None:
            return TreatmentRead(False, MappingProxyType({}), MappingProxyType({}))
        pattern_set, signal_pattern, pick_rule = report
        treatments = _treatments(
            await fetch(generation, _TREATMENT_SQL, (binding.gen_id, ids)), requested, pattern_set,
        )
        if not signal_pattern:
            # Without materialized pattern signals no citing language was read, so no case gets panel facts;
            # a list element still names its signal.
            if any(isinstance(signal, _PatternSignal) for treatment in treatments.values() for signal in treatment.signals):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
            named_lists = {cluster_id: _named_signal(treatment, {}, {}) for cluster_id, treatment in treatments.items()}
            return TreatmentRead(True, MappingProxyType(named_lists), MappingProxyType({}))

        # The generation's reads are done; given back first, so no read waits on a second connection while holding one.
        await close_generation()
        corpus, _ = await open_record(corpus_record)
        scope = (sorted(binding.snapshot_dates), sorted(binding.court_ids))
        universe: tuple[object, ...]
        if pick_rule is None:
            counts_sql, findings_sql, sources_sql = _COUNTS_SQL, _FINDINGS_SQL, _SOURCES_SQL
            universe = (pipeline, ids, *scope)
        else:
            counts_sql, findings_sql, sources_sql = _PICKED_COUNTS_SQL, _PICKED_FINDINGS_SQL, _PICKED_SOURCES_SQL
            universe = (pipeline, ids, pipeline, pick_rule, ids, *scope)
        counts = _citing_counts(await fetch(corpus, counts_sql, universe), requested)
        findings = _no_state_findings(
            await fetch(corpus, findings_sql, (*universe, pattern_set, list(NO_STATE_REASONS))), requested,
        )
        # Check distinct documents per cluster before reading their attributions.
        documents: set[str] = set()
        for cluster_id in ids:
            treatment = treatments.get(cluster_id)
            cluster_docs = {finding.doc_id for finding in findings.get(cluster_id, ())}
            if treatment is not None:
                cluster_docs.update(signal.doc_id for signal in treatment.signals if isinstance(signal, _PatternSignal))
            if len(cluster_docs) > counts.get(cluster_id, 0):
                raise TurnFailure(State.RECORD_REPLY_INVALID, "treatment")
            documents.update(cluster_docs)
        sources = _source_opinions(
            await fetch(corpus, sources_sql, (sorted(documents), *universe)), documents,
        )
        # A list entry is always named, so a listed case's actors are never read.
        actor_clusters = {
            signal.actor_cluster for treatment in treatments.values()
            if treatment.state == "negative" and treatment.listed is None
            for signal in treatment.patterns if signal.actor_cluster is not None
        }
        actors = _actor_opinions(
            await fetch(corpus, _ACTORS_SQL, (sorted(actor_clusters), *scope)), actor_clusters,
        ) if actor_clusters else {}

        named: dict[int, TreatmentSignal] = {}
        facts: dict[int, TreatmentFacts] = {}
        for cluster_id in ids:
            treatment = treatments.get(cluster_id)
            signals: tuple[PanelSignal, ...] = ()
            if treatment is not None:
                named[cluster_id] = _named_signal(treatment, sources, actors)
                signals = tuple(_panel_signal(signal, sources) for signal in treatment.signals)
            facts[cluster_id] = TreatmentFacts(
                treatment.state if treatment is not None else "unchecked", counts.get(cluster_id, 0), signals,
                tuple(NoStateFinding(item.reason, item.signal, item.qualifier, item.section, item.citation_id,
                                     sources[item.doc_id]) for item in findings.get(cluster_id, ())),
            )
        return TreatmentRead(True, MappingProxyType(named), MappingProxyType(facts))

    task = asyncio.create_task(read_rows())
    try:
        done, _ = await asyncio.wait((task,), timeout=timeout)
        if not done:
            raise TurnFailure(State.RETRIEVAL_TIMEOUT, "treatment")
        return task.result()
    except (Error, OSError, ValueError):
        raise TurnFailure(State.RECORD_UNAVAILABLE, "treatment") from None
    finally:
        if not task.done():
            task.cancel()
        # Close the active socket before awaiting driver cancellation.
        with anyio.CancelScope(shield=True):
            try:
                await connections.aclose()
            finally:
                await asyncio.gather(task, return_exceptions=True)
