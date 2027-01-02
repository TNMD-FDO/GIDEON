"""Retrieve candidates and stream a judged answer for an admitted research turn."""

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from http import HTTPStatus
from typing import Any, Final, Literal, cast
from uuid import uuid4

import anyio
import httpx
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from gideon import guardrail
from gideon.api import judged
from gideon.api.relay import run_with_disconnect
from gideon.api.settings import Settings
from gideon.api.sse import (
    DONE_EVENT,
    EVENT_STREAM_MEDIA_TYPE,
    EventReassembler,
    is_event_stream,
)
from gideon.api.upstream import EngineClient
from gideon.extraction import ExactObject
from gideon.turn import (
    amendment,
    asserted,
    attachments,
    auditlog,
    carry,
    casenameread,
    casenames,
    chip,
    citationprior,
    citedcases,
    denial,
    dense,
    events,
    finalset,
    judging,
    latercopy,
    lexical,
    matterlegs,
    measures,
    messagebound,
    notice,
    objectleg,
    objects,
    panel,
    passages,
    plan,
    prompt,
    reach,
    readycount,
    repair,
    rerank,
    risk,
    scope,
    servable,
    snapshot,
    statusline,
    statutes,
    turnaudit,
)
from gideon.turn.admission import claim, parse, read_evidence, settle
from gideon.turn.answer import (
    LEGAL_BRANCH,
    AnswerMechanics,
    AnswerStep,
    AnswerText,
    TokenUsage,
    stream_state,
)
from gideon.turn.caller import CallerRefusal, Floor, admit_caller
from gideon.turn.canonical import read_bound_documents, read_canonical
from gideon.turn.citation import (
    CitationHit,
    RiskSignal,
    build_citation_parts,
    matter_name,
    render_risk,
)
from gideon.turn.config import RetrievalConfig
from gideon.turn.embedder import (
    EmbeddingSpace,
    WindowExceeded,
    check_space,
    embed_query,
    listing_repository,
)
from gideon.turn.frozen import FrozenEvidence
from gideon.turn.fusion import LegHit, PinnedHit, PoolEntry, fuse
from gideon.turn.generation import (
    TURN_COLLECTION,
    Connect,
    PinnedGeneration,
    read_generation,
)
from gideon.turn.generator import GeneratorSampling, request_body, sampling_for
from gideon.turn.heldcases import read_held_cases
from gideon.turn.history import ASSISTANT_ROLE, USER_ROLE, HistoryCounts, HistoryEntry
from gideon.turn.hold import ParagraphHold
from gideon.turn.kinds import read_user_details
from gideon.turn.matterfacts import MatterFacts
from gideon.turn.opinions import SECTION_READ_TYPES, read_opinions
from gideon.turn.passagevalue import MatterPassage
from gideon.turn.provenance import (
    AmendmentRun,
    CaseCiteOutcome,
    CaseNameOccurrenceRecord,
    CaseNameRow,
    CaseNameRun,
    ControllingLegRun,
    LegRun,
    RequestSpan,
    TurnTimings,
    frozen_reply_body,
    looked_for_facts,
    out_of_corpus_case_cites,
    plan_provenance,
    prompt_provenance,
    reply_body,
    retrieval_milliseconds,
    span_union_seconds,
    status_line_facts,
)
from gideon.turn.repair import ShieldedBodyStream
from gideon.turn.research import (
    INSTRUCTION,
    REPAIR_THINKING,
    SAMPLING,
    ThinkingArm,
    turn_hash,
    valid_sampling,
    valid_thinking_budget,
)
from gideon.turn.scope import LockfileOutsideRelease
from gideon.turn.snapshotvolumes import SnapshotVolumeCache
from gideon.turn.states import LegWord, StageWord, State, TurnFailure
from gideon.turn.tier import Jurisdiction, authority_tier
from gideon.turn.turnlog import (
    AbstentionMiss,
    AttemptCounters,
    EngineCall,
    TurnLog,
    record_turn,
)

_LOG = logging.getLogger("gideon.turn")
# exempt: a starting bound, corrected by the M1 reading.
_BODY_LIMIT_BYTES: Final = 256 * 1024


@dataclass(frozen=True, slots=True)
class TurnClients:
    """The keyless HTTP clients held for the service lifespan."""

    embedder: httpx.AsyncClient
    dense: httpx.AsyncClient
    lexical: httpx.AsyncClient
    frontend: httpx.AsyncClient
    reranker: httpx.AsyncClient | None = None


@dataclass(frozen=True, slots=True)
class _Retrieval:
    body: dict[str, object]
    final_set: finalset.FinalSet
    selected: tuple[passages.Passage | MatterPassage, ...]
    object_leg: objectleg.ObjectLegResult
    through_rerank_ms: float | None
    exemption: finalset.SupportExemption | None
    out_of_corpus_scope: bool
    ready_facts: readycount.Facts | None = field(repr=False)


@dataclass(frozen=True, repr=False, slots=True)
class _AmendmentSearch:
    """The amendment search's ranked pool, read passages, counts, and elapsed seconds."""

    entries: tuple[PoolEntry, ...]
    passages: Mapping[str, passages.Passage]
    run: AmendmentRun
    seconds: float


@dataclass(frozen=True, repr=False, slots=True)
class _CitedCaseLegs:
    """The cited-case search's state, the set it searched, and each leg's hits."""

    state: citedcases.SearchState
    searched: citedcases.SearchSet | None = None
    dense_hits: tuple[LegHit, ...] = ()
    lexical_hits: tuple[LegHit, ...] = ()


@dataclass(frozen=True, repr=False, slots=True)
class _CitedCaseSearch:
    """The cited-case search's selection, seated passages by chunk id, and counts."""

    selection: citedcases.Selection
    passages: Mapping[str, passages.Passage]
    fused: int
    scored: int


@dataclass(frozen=True, repr=False, slots=True)
class _AnswerEvidence:
    """The prompt hits, citation hits, passages, and panels in final-set order."""

    prompt_hits: tuple[prompt.EvidenceHit, ...]
    citation_hits: tuple[CitationHit, ...]
    passages: tuple[passages.Passage | MatterPassage, ...]
    treatment_panels: tuple[panel.Panel | None, ...]
    matter_facts: Mapping[str, MatterFacts] = field(default_factory=dict)
    asserted: Mapping[str, events.AssertedCitationsPayload | None] = field(default_factory=dict, repr=False)


async def _cancel_pending(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _keyed_pool(entries: Iterable[PoolEntry]) -> tuple[PoolEntry, ...]:
    """Prefix each matter entry's cluster, a content hash in a key space of its own, so it never reads as a corpus duplicate."""

    return tuple(
        replace(entry, dupe_cluster=carry.matter_cluster(entry.dupe_cluster)) if entry.matter_rank is not None else entry
        for entry in entries
    )


async def read_body(request: Request) -> bytearray:
    """Bound the incoming body even when the sender omits its length."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _BODY_LIMIT_BYTES:
            raise TurnFailure(State.INVALID_REQUEST)
        body.extend(chunk)
    return body


async def _generator_sampling(engine: EngineClient, served_name: str, set_id: str) -> tuple[GeneratorSampling, str]:
    listing = await engine.list_models()
    if listing is None or listing.status_code != HTTPStatus.OK:
        raise TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")
    try:
        # Reject non-JSON numeric constants such as NaN.
        reply = json.loads(listing.content, parse_constant=int)
        repository = listing_repository(reply, served_name)
    except (ValueError, RecursionError, TurnFailure):
        raise TurnFailure(State.GENERATOR_UNAVAILABLE, "generate") from None
    if any(
        not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip()
        for entry in reply["data"]
    ):
        raise TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")
    if repository is not None and (sampling := sampling_for(repository, set_id)) is not None:
        return sampling, repository
    raise TurnFailure(State.GENERATOR_OUTSIDE_RELEASE, "generate")


def _log_failure(failure: TurnFailure, generation_id: str | None) -> None:
    _LOG.warning(
        "state=%s word=%s generation=%s%s detail=%s", failure.state, failure.word or "-",
        generation_id if generation_id is not None else "-",
        f" cause={failure.cause}" if failure.cause is not None else "", failure.detail,
    )


def _internal_failure(error: Exception, generation_id: str | None) -> TurnFailure:
    failure = TurnFailure(State.INTERNAL_ERROR)
    _LOG.error(
        "state=%s word=- generation=%s exception=%s detail=%s", failure.state,
        generation_id if generation_id is not None else "-", type(error).__name__, failure.detail,
    )
    return failure


async def refusal_response(
    error: Exception, claimed: str | None, chat_id: str | None,
    write_audit: Callable[[auditlog.AuditRow], Awaitable[auditlog.Outcome]],
) -> JSONResponse:
    """Record a denied grant before sending the content-free refusal."""
    if isinstance(error, TurnFailure):
        failure = error
        _log_failure(failure, None)
    else:
        failure = _internal_failure(error, None)
    if isinstance(failure, CallerRefusal) and (incident := failure.denial) is not None:
        assert claimed is not None
        # An outcome other than kept leaves the write's own count and error line.
        await write_audit(denial.build_row(incident, claimed, chat_id))
    return JSONResponse(failure.to_body(), status_code=failure.status)


async def _read_attempt(
    upstream: httpx.Response, mechanics: AnswerMechanics, send_text: Callable[[tuple[AnswerText, ...]], Awaitable[None]],
) -> tuple[AnswerStep, State | None]:
    """Send open steps and return the terminal step for upstream cleanup before delivery."""

    reassembler = EventReassembler()
    incoming = upstream.aiter_raw()
    while True:
        try:
            chunk = await anext(incoming)
        except StopAsyncIteration:
            # EOF before a finish is invalid, including an incomplete last event.
            return await judging.run(mechanics.settle, cleanup=upstream.aclose), State.GENERATOR_REPLY_INVALID
        except httpx.HTTPError:
            return await judging.run(mechanics.settle, cleanup=upstream.aclose), State.GENERATOR_UNAVAILABLE
        try:
            payloads = reassembler.feed(chunk)
        except Exception as error:  # noqa: BLE001 - unreadable events use the mechanics' fail-closed path.
            return await judging.run(partial(mechanics.fail_closed, error), cleanup=upstream.aclose), None
        for payload in payloads:
            step = await judging.run(partial(mechanics.process, payload), cleanup=upstream.aclose)
            if step.outcome == "engine-error":
                return step, State.GENERATOR_UNAVAILABLE
            if step.outcome != "open":
                return step, None
            if payload == DONE_EVENT:
                return step, State.GENERATOR_REPLY_INVALID
            await send_text(step.events)


class TurnEndpoint:
    """Serve retrieval and generation as an ASGI endpoint instance."""

    def __init__(
        self, settings: Settings, *, connect: Connect | None = None, audit_connect: Connect | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._read_generation = read_generation if connect is None else partial(read_generation, connect=connect)
        self._search_matters = matterlegs.search if connect is None else partial(matterlegs.search, connect=connect)
        self._read_later_copies = (
            latercopy.read_later_copies if connect is None else partial(latercopy.read_later_copies, connect=connect)
        )
        self._read_case_names = (
            casenameread.read_case_names if connect is None else partial(casenameread.read_case_names, connect=connect)
        )
        self._read_citation_prior = (
            citationprior.read_citation_prior if connect is None else partial(citationprior.read_citation_prior, connect=connect)
        )
        self._read_thread = carry.read_thread if connect is None else partial(carry.read_thread, connect=connect)
        self._bind = attachments.bind if connect is None else partial(attachments.bind, connect=connect)
        self._read_cases = citedcases.read_cases if connect is None else partial(citedcases.read_cases, connect=connect)
        self._read_opinions = read_opinions if connect is None else partial(read_opinions, connect=connect)
        self._read_held_cases = read_held_cases if connect is None else partial(read_held_cases, connect=connect)
        self._read_treatment = risk.read_treatment if connect is None else partial(risk.read_treatment, connect=connect)
        self._read_bound_documents = read_bound_documents if connect is None else partial(read_bound_documents, connect=connect)
        self._read_canonical = read_canonical if connect is None else partial(read_canonical, connect=connect)
        self._snapshot_volumes = (
            SnapshotVolumeCache(settings.corpus_record) if connect is None
            else SnapshotVolumeCache(settings.corpus_record, connect=connect)
        )
        self._write_audit = (
            auditlog.write_row if audit_connect is None else partial(auditlog.write_row, connect=audit_connect)
        )
        self._clock = clock
        self._space = EmbeddingSpace(
            settings.embed_model, settings.embed_repository, settings.embed_space, settings.embed_dimensions,
        )
        self._jurisdiction = Jurisdiction(
            settings.courts_scotus, settings.courts_circuit, settings.courts_districts, settings.courts_states,
        )
        try:
            self._court_file = scope.read_court_file(settings.courts_file)
        except scope.CourtFileError as exc:
            raise scope.CourtFileError(f"{settings.courts_file}: {exc}") from None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        collector: measures.TurnMeasures | None = getattr(request.app.state, "turn_measures", None)
        settings = self._settings
        started = self._clock()
        claimed: str | None = None
        chat_id: str | None = None
        try:
            turn = parse(await read_body(request))
            claimed = claim(turn, request.headers.getlist(settings.source_header), settings.eval_identity)
            turn = read_evidence(turn)
            chat_id = judged.id_for_header(request.headers.getlist(settings.chat_header))
            bounded_chat = guardrail.bounded_id(chat_id)
            if turn.file_ids and bounded_chat is None:
                raise TurnFailure(State.INVALID_REQUEST, "file_ids")
            clients: TurnClients = request.app.state.turn_clients
            caller = await admit_caller(claimed, turn.session_token, turn.kb_ids, clients.frontend, file_ids=turn.file_ids)
            engine: EngineClient = request.app.state.engine.with_source(caller.kind)
            settled = settle(turn, reranker=settings.rerank_url is not None)
            turn = turn.without_token()
        except ClientDisconnect:
            return
        except Exception as error:  # noqa: BLE001 - unexpected failures disclose the exception class alone.
            response = await refusal_response(error, claimed, chat_id, partial(self._write_audit, collector=collector))
            await response(scope, receive, send)
            return

        config = settled.retrieval_config
        frozen = turn.evidence if isinstance(turn.evidence, FrozenEvidence) else None
        history_entries = turn.history or ()
        history_counts = HistoryCounts(len(history_entries), sum(entry.role == ASSISTANT_ROLE for entry in history_entries))
        initial_provenance: dict[str, object] = {"history": history_counts.to_wire()}
        if frozen is not None:
            initial_provenance["evidence"] = "frozen"
        floor = caller.floor
        turn_log = TurnLog(
            source=caller.kind,
            chat_id=chat_id,
            message_id=turn.message_id, stop_after=turn.stop_after,
            retrieval_config_hash=turn_hash(config, settled.research_config),
            overrides=turn.overrides, plan_mode="off",
            provenance=initial_provenance, has_form_request=turn.form_request is not None,
        )
        through_rerank_ms: float | None = None
        generator_reached = False

        def mark_generator_reached() -> None:
            nonlocal generator_reached
            generator_reached = True

        async def send_message(message: Message) -> None:
            try:
                await send(message)
            except OSError:
                raise ClientDisconnect() from None

        async def work() -> None:
            nonlocal floor, history_counts, through_rerank_ms
            generation: PinnedGeneration | None = None
            stream = None
            carry_task: asyncio.Task[None] | None = None
            bind_task: asyncio.Task[attachments.BindResult] | None = None
            attachment_seconds = 0.0
            try:
                try:
                    async def read_parent(chat_id: str, parent_message_id: str) -> None:
                        carry_started = self._clock()
                        try:
                            turn_log.thread = await self._read_thread(settings.record, chat_id, parent_message_id)
                        finally:
                            turn_log.timings_ms["carry"] = (self._clock() - carry_started) * 1000

                    async def bind_files(chat_id: str, user_id: str) -> attachments.BindResult:
                        nonlocal attachment_seconds
                        bind_started = self._clock()
                        try:
                            return await self._bind(
                                settings.upload_record, chat_id, caller.confirmed, caller.unconfirmed, user_id, clock=self._clock,
                            )
                        finally:
                            attachment_seconds = self._clock() - bind_started
                            turn_log.timings_ms["attachments"] = attachment_seconds * 1000

                    if frozen is None:
                        turn_log.timings_ms["carry"] = 0.0
                        turn_log.timings_ms["attachments"] = 0.0
                        if config["carry.last_answer"] == "off":
                            turn_log.thread = carry.Thread("off")
                        elif bounded_chat is None or turn.parent_message_id is None:
                            turn_log.thread = carry.Thread("no_parent")
                        else:
                            carry_task = asyncio.create_task(read_parent(bounded_chat, turn.parent_message_id))
                        if turn.file_ids:
                            assert bounded_chat is not None and caller.user_id is not None
                            bind_task = asyncio.create_task(bind_files(bounded_chat, caller.user_id))

                    async def pin_generation() -> tuple[float, snapshot.SnapshotDates | None]:
                        nonlocal generation
                        record_started = self._clock()
                        generation = await self._read_generation(settings.record, name=turn.generation)
                        record_seconds = self._clock() - record_started
                        turn_log.timings_ms["record"] = record_seconds * 1000
                        turn_log.generation_id = generation.gen_id
                        turn_log.corpus_lockfiles = generation.lockfiles
                        turn_log.embedding_space = generation.embedding_space
                        return record_seconds, self._start_snapshot_read(generation.lockfiles)

                    case_extractor: objects.CaseExtractor | None = request.app.state.case_extractor

                    async def extract_message() -> tuple[objects.TurnExtraction, float]:
                        extraction_started = self._clock()
                        extraction = await objects.extract_objects(turn.message, case_extractor)
                        extraction_seconds = self._clock() - extraction_started
                        turn_log.timings_ms["extraction"] = extraction_seconds * 1000
                        return extraction, extraction_seconds

                    counts = attachments.Counts()
                    if frozen is not None:
                        extraction, _ = await extract_message()
                        lockfiles = frozen.lockfiles
                    else:
                        extraction_task = asyncio.create_task(extract_message())
                        record_task = asyncio.create_task(pin_generation())
                        try:
                            (extraction, extraction_seconds), (record_seconds, snapshot_dates) = await asyncio.gather(
                                extraction_task, record_task,
                            )
                        finally:
                            with anyio.CancelScope(shield=True):
                                await _cancel_pending(extraction_task, record_task)
                        assert generation is not None
                        lockfiles = generation.lockfiles

                    prior_messages: Sequence[dict[str, str]] = ()
                    history_seconds = 0.0
                    if turn.stop_after != "retrieve":
                        citations_removed = 0
                        if history_entries:
                            citation_finder: objects.CitationFinder | None = request.app.state.citation_finder
                            history_started = self._clock()
                            try:
                                stripped = await objects.strip_history(history_entries, citation_finder)
                            finally:
                                history_seconds = self._clock() - history_started
                                turn_log.timings_ms["history"] = history_seconds * 1000
                            prior_messages = stripped.messages
                            citations_removed = stripped.citations_removed
                        history_counts = replace(history_counts, citations_removed=citations_removed)
                        turn_log.provenance = {**initial_provenance, "history": history_counts.to_wire()}

                    extracted = extraction.objects
                    stated_scope = self._resolve_stated_scope(turn.message, extracted, lockfiles)
                    plan_outcome = None
                    route: plan.PlanIntent | None = None
                    plan_seconds = 0.0
                    if frozen is None and config["query_plan"] == "on":
                        assert generation is not None
                        user_history = [entry.text for entry in history_entries if entry.role == USER_ROLE]
                        plan_outcome, plan_seconds = await self._plan(engine, generation, user_history, turn.message)
                        route = plan_outcome.intent if isinstance(plan_outcome, plan.QueryPlan) else None
                        turn_log.timings_ms["plan"] = plan_seconds * 1000
                        turn_log.plan_mode = plan_outcome.mode
                        # Keep the plan's summary if retrieval fails before a reply replaces it.
                        turn_log.provenance = {
                            "plan_mode": plan_outcome.mode, "plan": plan_provenance(plan_outcome), "route": route,
                            "history": history_counts.to_wire(),
                        }
                    if isinstance(plan_outcome, plan.QueryPlan) and plan_outcome.case_names:
                        completed = objects.add_captions(turn.message, plan_outcome.case_names, extraction)
                        if len(completed) > len(extracted):
                            stated_scope = self._resolve_stated_scope(turn.message, completed, lockfiles)
                        extracted = completed
                    case_name_run = CaseNameRun()
                    if frozen is None and config["case_name_search"] == "on":
                        assert generation is not None
                        extracted, stated_scope, case_name_run = await self._case_name_search(
                            clients, generation, turn.message, replace(extraction, objects=extracted), stated_scope,
                        )
                    searched_corpus = (
                        self._searched_corpus(lockfiles, stated_scope) if turn.stop_after != "retrieve" else None
                    )
                    every_instance = reach.asks_for_every_instance(turn.message)
                    if frozen is not None:
                        # The carried labels reach the row only once the court file has accepted them.
                        turn_log.corpus_lockfiles = lockfiles
                        final_set, answer_evidence = self._frozen_answer_evidence(frozen, config)
                        turn_log.evidence = final_set.hits
                        turn_log.support_level = final_set.support_level
                        turn_log.timings_ms["total"] = (self._clock() - started) * 1000
                        retrieval_detail = frozen_reply_body(
                            final_set, lockfiles=lockfiles, config=config, stated_scope=stated_scope,
                            timings_ms=turn_log.timings_ms, history_counts=history_counts, every_instance=every_instance,
                        )
                        turn_log.provenance = cast(dict[str, object], retrieval_detail["provenance"])
                        extracted = ()
                        object_leg = objectleg.ObjectLegResult(
                            {}, None, 0, returned=0, searches=0, owners={}, cap=0, past_cap=(), past_cap_legs=0,
                        )
                        exemption = None
                        out_of_corpus_scope = False
                        ready_facts = None
                    else:
                        assert generation is not None
                        if bind_task is not None:
                            bound = await asyncio.shield(bind_task)
                            counts = bound.counts
                            if bound.doc_ids:
                                assert bounded_chat is not None
                                floor = floor.with_session(bounded_chat, bound.doc_ids)
                        cited_case_tasks: list[asyncio.Task[Any]] = []
                        try:
                            retrieval = await self._retrieve(
                                clients, generation, turn.message, extracted, config, started, record_seconds,
                                extraction_seconds, turn_log, rerank_gate=request.app.state.rerank_gate,
                                attachment_entry=attachments.provenance_entry(counts),
                                attachment_seconds=attachment_seconds,
                                snapshot_dates=snapshot_dates, stated_scope=stated_scope,
                                plan_outcome=plan_outcome, route=route, plan_seconds=plan_seconds,
                                history_counts=history_counts, history_seconds=history_seconds,
                                every_instance=every_instance, carry_task=carry_task, floor=floor,
                                case_name_run=case_name_run, cited_case_tasks=cited_case_tasks,
                            )
                        finally:
                            # These outlive the ordinary legs, so an early exit stops them here.
                            with anyio.CancelScope(shield=True):
                                await _cancel_pending(*cited_case_tasks)
                        through_rerank_ms = retrieval.through_rerank_ms
                        final_set = retrieval.final_set
                        retrieval_detail = retrieval.body
                        object_leg = retrieval.object_leg
                        exemption = retrieval.exemption
                        out_of_corpus_scope = retrieval.out_of_corpus_scope
                        ready_facts = retrieval.ready_facts
                    if turn.stop_after == "retrieve":
                        response = JSONResponse(retrieval_detail)
                    else:
                        assert searched_corpus is not None
                        attachment = notice.attachment_part(counts)
                        matter_documents = notice.matter_documents_part(ready_facts.all if ready_facts is not None else None)
                        facts = status_line_facts(
                            lockfiles=lockfiles, plan_outcome=plan_outcome, objects=extracted,
                            object_leg=object_leg, stated_scope=stated_scope, final_set=final_set,
                            court_file=self._court_file, out_of_corpus_scope=out_of_corpus_scope,
                        )
                        retrieve_line = statusline.retrieve(
                            lockfiles=facts.lockfiles, named_courts=facts.named_courts,
                            out_of_corpus_courts=facts.out_of_corpus_courts,
                            out_of_corpus_object_count=facts.out_of_corpus_object_count, fallback=facts.fallback,
                            passage_count=facts.passage_count, cited_case_count=facts.cited_case_count,
                            carried_count=facts.carried_count,
                            budget_emptied=facts.budget_emptied, scope_emptied=facts.scope_emptied,
                            not_searched_count=facts.overflow.past_cap, unseated_count=facts.overflow.unseated,
                        )
                        if final_set.support_level == "none":
                            # An existence route's empty result is its answer; every other turn at none abstains.
                            # Neither sends an answer request, though the turn may have planned earlier.
                            exempt = exemption == "existence"
                            end: events.EndWord = "complete" if exempt else "abstained"
                            # A frozen turn searched nothing, so it states no looked-for facts.
                            looked_for = None if frozen is not None else looked_for_facts(
                                objects=extracted, object_leg=object_leg, stated_scope=stated_scope,
                            )
                            if exempt:
                                text = notice.empty_result(
                                    searched_corpus, facts.out_of_corpus_courts, overflow=facts.overflow, facts=looked_for,
                                )
                            elif facts.scope_emptied:
                                text = notice.scope_notice(self._searched_corpus(lockfiles, None), facts.out_of_corpus_courts)
                            else:
                                text = notice.abstention_notice(
                                    searched_corpus, facts.out_of_corpus_courts, overflow=facts.overflow, facts=looked_for,
                                )
                            turn_log.outcome = end
                            stream = self._fixed_answer(
                                text, retrieval_detail, started, send_message, turn_log, end=end,
                                retrieve_line=retrieve_line, attachment=attachment, matter_documents=matter_documents,
                            )
                        else:
                            if frozen is None:
                                assert generation is not None
                                final_set, answer_evidence = await self._read_answer_evidence(
                                    generation, retrieval, turn_log, case_law_date=searched_corpus.case_law_date,
                                    kb_ids=tuple(sorted(floor.granted)),
                                )
                                turn_log.evidence = final_set.hits
                            stream = await self._prepare_answer(
                                request, engine, turn.message, answer_evidence, final_set, retrieval_detail,
                                started, send_message, turn_log,
                                lockfiles=lockfiles, generation_id=turn_log.generation_id, frozen=frozen is not None,
                                extracted=extracted, question_objects=extraction.objects, object_leg=object_leg,
                                stated_scope=stated_scope, plan_outcome=plan_outcome,
                                searched_corpus=searched_corpus,
                                route=route, every_instance=every_instance,
                                prior_messages=prior_messages, history=history_entries,
                                form_request=turn.form_request,
                                research_config=settled.research_config, thinking_arm=settled.thinking_arm,
                                mark_generator_reached=mark_generator_reached, retrieve_line=retrieve_line,
                                generate_line=statusline.generate(
                                    facts.passage_count + facts.cited_case_count + facts.carried_count,
                                ),
                                overflow=facts.overflow, attachment=attachment, matter_documents=matter_documents,
                            )
                except ClientDisconnect:
                    raise
                except TurnFailure as error:
                    failure = error
                    _log_failure(failure, turn_log.generation_id)
                except Exception as error:  # noqa: BLE001 - unexpected failures disclose the exception class alone.
                    failure = _internal_failure(error, turn_log.generation_id)
                else:
                    if stream is not None:
                        await stream()
                    else:
                        await response(scope, receive, send_message)
                        turn_log.sent_count = len(final_set.hits)
                        turn_log.outcome = "reply"
                    return

                # A known failure stays the row's outcome even if the caller leaves during its send.
                turn_log.failure_state = failure.state
                turn_log.failure_word = failure.word
                turn_log.failure_cause = failure.cause
                turn_log.outcome = "failed"
                if carry_task is not None:
                    # Keep the first failure, while allowing the parent read to finish under its own deadline.
                    with suppress(Exception):
                        await asyncio.shield(carry_task)
                await JSONResponse(failure.to_body(), status_code=failure.status)(scope, receive, send_message)
            except ClientDisconnect:
                pass
            finally:
                if carry_task is not None or bind_task is not None:
                    with anyio.CancelScope(shield=True):
                        await _cancel_pending(*(task for task in (carry_task, bind_task) if task is not None))

        try:
            await run_with_disconnect(work, receive)
        finally:
            row = None
            with suppress(Exception):
                values = record_turn(turn_log, elapsed_ms=lambda: (self._clock() - started) * 1000)
                if values is not None:
                    row = turnaudit.build_row(
                        values, sent_count=turn_log.sent_count, claim=caller.kind, branch=LEGAL_BRANCH,
                        user_id=caller.user_id, kb_ids=floor.granted,
                    )
            try:
                measures.observe_turn(
                    request.app.state.turn_measures, turn_log.source, turn_log.outcome or "disconnected",
                    turn_log.failure_state, turn_log.timings_ms, through_rerank_ms,
                    generator_reached=generator_reached,
                )
            except Exception as error:  # noqa: BLE001 - observation cannot affect the response.
                _LOG.error("Turn metrics observation failed: %s", type(error).__name__)
            if row is None:
                measures.count_unconfirmed_audit_row(collector, turnaudit.TURN_KIND, "not_built")
                _LOG.error(auditlog.error_line(turnaudit.TURN_KIND, turn_log.outcome or "disconnected", "not_built", uuid4()))
            else:
                try:
                    await self._write_audit(row, collector=collector)
                except Exception:  # noqa: BLE001 - an unexpected writer failure leaves confirmation unknown.
                    measures.count_unconfirmed_audit_row(collector, row.kind, "unknown")
                    _LOG.error(auditlog.error_line(row.kind, row.log_reason, "unknown", row.run_id))

    def _resolve_stated_scope(
        self, message: str, extracted: tuple[objects.TurnObject, ...], lockfiles: Sequence[str],
    ) -> scope.StatedScope | None:
        named, supreme_court_named = self._court_file.read_names(message, tuple(obj.exact for obj in extracted))
        try:
            return self._court_file.resolve(named, lockfiles, supreme_court_named=supreme_court_named)
        except LockfileOutsideRelease:
            raise TurnFailure(State.LOCKFILE_OUTSIDE_RELEASE) from None

    def _searched_corpus(
        self, lockfiles: Sequence[str], stated_scope: scope.StatedScope | None,
    ) -> scope.SearchedCorpus:
        try:
            return self._court_file.searched_corpus(lockfiles, stated_scope)
        except LockfileOutsideRelease:
            raise TurnFailure(State.LOCKFILE_OUTSIDE_RELEASE) from None

    async def _case_name_search(
        self, clients: TurnClients, generation: PinnedGeneration, message: str,
        extraction: objects.TurnExtraction, stated_scope: scope.StatedScope | None,
    ) -> tuple[tuple[objects.TurnObject, ...], scope.StatedScope | None, CaseNameRun]:
        """Count candidate names in a provisional scope and add the matches if that scope stands."""

        extracted = extraction.objects
        names = objects.case_names_for_search(message, extraction)
        if not names:
            return extracted, stated_scope, CaseNameRun(state="none_read")

        def form_key(form: casenames.CaseNameForm) -> tuple[str, str]:
            return (" ".join(form.left.casefold().split()), " ".join(form.right.casefold().split()))

        forms: dict[tuple[str, str], casenames.CaseNameForm] = {}
        masks: list[objects.TurnObject] = []
        for name in names:
            for occurrence in name.occurrences:
                longer = occurrence.forms[0]
                masks.append(objects.TurnObject(len(extracted) + len(masks), ExactObject(
                    "caption", longer.start, longer.end, message[longer.start:longer.end],
                    pattern_id=casenames.CASE_NAME_PATTERN_ID,
                ), None))
                for form in occurrence.forms:
                    forms.setdefault(form_key(form), form)
        counting_scope = self._resolve_stated_scope(message, (*extracted, *masks), generation.lockfiles)
        courts = counting_scope.courts if counting_scope is not None else None
        settings = self._settings
        try:
            candidates = await objectleg.search_candidates(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, tuple(forms.values()), courts=courts, clock=self._clock,
            )
            doc_ids = tuple(dict.fromkeys(
                doc_id for pairs in candidates.by_form if pairs is not None for _, doc_id in pairs
            ))
            record = await self._read_case_names(settings.corpus_record, doc_ids, clock=self._clock) if doc_ids else None
        except TurnFailure as failure:
            raise servable.for_pin(failure, generation) from None

        recorded = record.rows if record is not None else {}
        by_form = dict(zip(forms, candidates.by_form, strict=True))
        matched = {
            key: None if pairs is None else tuple(
                case_id for case_id, doc_id in pairs
                if (recorded_name := recorded[doc_id]) is not None and casenames.matches(forms[key], recorded_name)
            )
            for key, pairs in by_form.items()
        }
        accepted = []
        rows = []
        for name in names:
            first_row = None
            occurrences = []
            for occurrence in name.occurrences:
                standing = occurrence.forms[0]
                key = form_key(standing)
                form_word: Literal["longer", "shorter"] | None = None
                if len(occurrence.forms) == 2:
                    form_word = "longer"
                    if matched[key] == ():
                        standing = occurrence.forms[1]
                        key = form_key(standing)
                        form_word = "shorter"
                case_ids = matched[key]
                pairs = by_form[key]
                outcome: Literal["searched", "no_case", "too_many", "past_bound"]
                if case_ids is None:
                    outcome = "past_bound"
                elif not case_ids:
                    outcome = "no_case"
                elif len(case_ids) > casenames.CASE_NAME_MAX_CASES:
                    outcome = "too_many"
                else:
                    outcome = "searched"
                    accepted.append((standing, case_ids))
                occurrences.append(CaseNameOccurrenceRecord(standing.start, standing.end))
                if first_row is None:
                    first_row = CaseNameRow(
                        (), outcome, objectleg.CASE_NAME_MAX_CANDIDATES + 1 if pairs is None else len(pairs),
                        len(case_ids or ()), form_word, case_ids if outcome == "searched" and case_ids is not None else (),
                    )
            assert first_row is not None
            rows.append(replace(first_row, occurrences=tuple(occurrences)))

        completed, completed_scope, scope_moved = extracted, stated_scope, False
        if accepted:
            completed = objects.add_case_names(message, accepted, extracted)
            completed_scope = self._resolve_stated_scope(message, completed, generation.lockfiles)
            # A dropped name that held a court form leaves the kept names counted in a scope the turn will not search.
            scope_moved = (completed_scope.courts if completed_scope is not None else None) != courts
        if scope_moved:
            completed, completed_scope = extracted, stated_scope
            rows = [replace(row, outcome="scope_moved", case_ids=()) if row.outcome == "searched" else row for row in rows]
        else:
            indices = {
                (obj.exact.start, obj.exact.end): obj.index for obj in completed
                if obj.exact.pattern_id == casenames.CASE_NAME_PATTERN_ID
            }
            rows = [replace(row, occurrences=tuple(
                replace(occurrence, object_index=indices.get((occurrence.start, occurrence.end)))
                for occurrence in row.occurrences
            )) for row in rows]
        counts = Counter(row.outcome for row in rows)
        return completed, completed_scope, CaseNameRun(
            state="ran", names_read=len(names), forms_sent=len(forms), candidates_read=len(doc_ids),
            names_searched=counts["searched"], no_case=counts["no_case"], too_many=counts["too_many"],
            past_bound=counts["past_bound"], scope_moved=scope_moved,
            candidates_span=candidates.span, record_span=record.span if record is not None else None, rows=tuple(rows),
        )

    def _start_snapshot_read(self, lockfiles: Sequence[str]) -> snapshot.SnapshotDates | None:
        dates = None
        try:
            courts, case_law_dates = self._court_file.pinned_corpus(lockfiles)
            dates = snapshot.pinned_dates(case_law_dates)
            self._snapshot_volumes.start(lockfiles, snapshot_dates=case_law_dates, court_ids=courts)
        except LockfileOutsideRelease:
            # The existing scope and answer checks decide whether an unknown label refuses the turn.
            return None
        except Exception as error:  # noqa: BLE001 - a missing snapshot reading must leave retrieval available.
            _LOG.warning("snapshot volume start failed error=%s", type(error).__name__)
        return dates

    async def _case_cite_outcomes(
        self, extracted: Sequence[objects.TurnObject], object_leg_result: objectleg.ObjectLegResult,
        stated_scope: scope.StatedScope | None, lockfiles: Sequence[str], dates: snapshot.SnapshotDates | None,
        turn_log: TurnLog,
    ) -> dict[int, CaseCiteOutcome]:
        outcomes: dict[int, CaseCiteOutcome] = {}
        pending = []
        for obj in out_of_corpus_case_cites(extracted, object_leg_result, stated_scope):
            try:
                cite = obj.case_cite_facts
                court = cite.court if cite is not None else None
                if court is not None and self._court_file.find_court_name(court) is None:
                    court = None
                outcomes[obj.index] = CaseCiteOutcome(None, court)
                if dates is not None:
                    if snapshot.needs_volumes(cite, dates):
                        pending.append(obj)
                    else:
                        outcomes[obj.index] = CaseCiteOutcome(snapshot.snapshot_verdict(cite, dates), court)
            except Exception as error:  # noqa: BLE001 - a failed verdict leaves the cite unresolved.
                _LOG.warning("snapshot verdict failed error=%s", type(error).__name__)
        if dates is None or not pending:
            return outcomes

        # Only a turn that found the read under way waited on it; a finished or failed read costs none.
        waited = self._snapshot_volumes.running(lockfiles)
        wait_started = self._clock()
        try:
            volumes = await self._snapshot_volumes.wait(lockfiles)
        except Exception as error:  # noqa: BLE001 - a failed wait leaves the pending verdicts unavailable.
            _LOG.warning("snapshot volume wait failed error=%s", type(error).__name__)
            return outcomes
        finally:
            if waited:
                turn_log.snapshot_volumes_ms = (self._clock() - wait_started) * 1000
        if volumes is not None:
            for obj in pending:
                try:
                    verdict = snapshot.snapshot_verdict(obj.case_cite_facts, dates, volumes)
                    outcomes[obj.index] = replace(outcomes[obj.index], snapshot=verdict)
                except Exception as error:  # noqa: BLE001 - a failed verdict leaves the cite unresolved.
                    _LOG.warning("snapshot verdict failed error=%s", type(error).__name__)
        return outcomes

    async def _plan(
        self, engine: EngineClient, generation: PinnedGeneration, history: Sequence[str], message: str,
    ) -> tuple[plan.PlanOutcome, float]:
        started = self._clock()
        messages, shown = plan.plan_messages(history, message)
        body = plan.request_body(self._settings.engine_model, messages)
        encoded = json.dumps(body, separators=(",", ":")).encode()
        upstream = None
        reply = None
        deadline = anyio.move_on_after(plan.PLAN_TIMEOUT_SECONDS)
        try:
            with deadline:
                upstream = await engine.completion(encoded, "application/json")
                if upstream is not None and upstream.status_code == HTTPStatus.OK:
                    upstream.stream = ShieldedBodyStream(cast(httpx.AsyncByteStream, upstream.stream))
                    reply = await upstream.aread()
        except httpx.HTTPError:
            reply = None
        finally:
            if upstream is not None:
                with anyio.CancelScope(shield=True):
                    try:
                        await upstream.aclose()
                    except httpx.HTTPError:
                        reply = None
        await anyio.lowlevel.checkpoint_if_cancelled()

        outcome: plan.PlanOutcome
        if deadline.cancelled_caught:
            outcome = plan.PlanFallback("timeout", len(shown))
        elif reply is None:
            outcome = plan.PlanFallback("unavailable", len(shown))
        else:
            outcome = plan.read_plan(reply, shown, message)
        if isinstance(outcome, plan.PlanFallback):
            _LOG.warning(
                "plan fallback reason=%s detail=%s generation=%s", outcome.reason, outcome.detail or "-", generation.gen_id,
            )
        return outcome, self._clock() - started

    async def _amendment_search(
        self, clients: TurnClients, generation: PinnedGeneration, message: str, config: RetrievalConfig,
        turn_log: TurnLog, *, rerank_gate: rerank.Gate, courts: tuple[str, ...] | None,
        controlling_courts: frozenset[str], triggering_objects: tuple[int, ...],
    ) -> _AmendmentSearch:
        settings = self._settings
        started = self._clock()
        collapse = config["collapse"] == "on"
        stage_scored = config["rerank.stage2"] == "on"
        try:
            text = amendment.search_text(message)
            try:
                embedded = await embed_query(clients.embedder, settings.embed_key_file, self._space, (text,))
            except WindowExceeded:
                bound_words = messagebound.message_bound(settings.embed_repository, stage_scored)
                raise TurnFailure(State.MESSAGE_OUTSIDE_WINDOW, bound_words=bound_words) from None
            reason = check_space(self._space, generation.embedding_space, embedded)
            if reason is not None:
                raise TurnFailure(State.EMBEDDER_OUTSIDE_SPACE, reason)

            dense_search = partial(
                dense.search, clients.dense, settings.qdrant_key_file, generation.stores.dense_collection,
                embedded.vectors[0], collapse=collapse, rescore=config["dense.rescore"] == "on",
                oversampling=config["dense.oversampling"], clock=self._clock,
            )
            dense_task = asyncio.create_task(dense_search(
                config["leg_limit"], courts=frozenset(courts) if courts is not None else None, leg="dense",
            ))
            lexical_task = asyncio.create_task(lexical.search(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, text, config["leg_limit"],
                collapse=collapse, courts=courts, clock=self._clock,
            ))
            store_tasks = [dense_task, lexical_task]
            controlling_task = None
            if courts is None or controlling_courts:
                controlling_task = asyncio.create_task(dense_search(
                    config["reservations.controlling"], courts=controlling_courts, leg="controlling",
                ))
                store_tasks.append(controlling_task)
            try:
                await asyncio.gather(*store_tasks)
                dense_hits, _ = dense_task.result()
                lexical_hits, _ = lexical_task.result()
                controlling_hits = controlling_task.result()[0] if controlling_task is not None else ()
            finally:
                with anyio.CancelScope(shield=True):
                    await _cancel_pending(*store_tasks)

            leg_hits = {"dense": dense_hits, "lexical": lexical_hits, "controlling": controlling_hits}
            substituted = 0
            if collapse and (chunk_ids := tuple(dict.fromkeys(hit.chunk_id for hits in leg_hits.values() for hit in hits))):
                copies = await self._read_later_copies(settings.record, generation.gen_id, chunk_ids, clock=self._clock)
                for name, hits in leg_hits.items():
                    leg_hits[name], records = latercopy.substitute(name, hits, copies.rows)
                    substituted += len(records)
            fused_controlling_hits = leg_hits.pop("controlling")
            fusion = fuse(
                leg_hits, rrf_k=config["rrf.k"], boilerplate_weight=config["boilerplate_weight"],
                collapse=collapse, pool_cap=config["pool_cap"], controlling_hits=fused_controlling_hits,
                controlling_reservation=config["reservations.controlling"],
                tier_for=lambda hit: authority_tier(TURN_COLLECTION, hit.court, hit.precedential, self._jurisdiction),
            )
            candidates = rerank.select(fusion.entries, config["stage2_depth"])
            documents = await passages.fetch(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, candidates, word="rerank" if stage_scored else "passages",
            )
            ranked = fusion.entries
            if stage_scored and candidates:
                reranker = cast(httpx.AsyncClient, clients.reranker)
                async with rerank_gate.seat(config["rerank.timeout_s"], clock=self._clock):
                    try:
                        scores = await rerank.score(reranker, settings.rerank_key_file, text, documents)
                    except WindowExceeded:
                        bound_words = messagebound.message_bound(settings.embed_repository, stage_scored)
                        raise TurnFailure(State.PAIR_OUTSIDE_WINDOW, "rerank", bound_words=bound_words) from None
                ranked = rerank.order(fusion.entries, scores)
            run = AmendmentRun(
                ran=True, triggering_objects=triggering_objects, dense_returned=len(dense_hits),
                lexical_returned=len(lexical_hits), controlling_returned=len(controlling_hits),
                later_copies_substituted=substituted, candidates_read=len(documents),
            )
        except TurnFailure as failure:
            raise servable.for_pin(
                TurnFailure(failure.state, "amendment_search", bound_words=failure.bound_words, cause=failure.cause), generation,
            ) from None
        finally:
            seconds = self._clock() - started
            turn_log.timings_ms["amendment_search"] = seconds * 1000
        return _AmendmentSearch(ranked, {document.chunk_id: document for document in documents}, run, seconds)

    @contextmanager
    def _cited_case_step(self, generation: PinnedGeneration, turn_log: TurnLog) -> Iterator[None]:
        """Add one step's elapsed time to the cited-case search's, and name the search in its failure."""

        started = self._clock()
        try:
            yield
        except TurnFailure as failure:
            raise servable.for_pin(
                TurnFailure(failure.state, "cited_cases", bound_words=failure.bound_words, cause=failure.cause),
                generation,
            ) from None
        finally:
            elapsed_ms = (self._clock() - started) * 1000
            turn_log.timings_ms["cited_cases"] = (turn_log.timings_ms.get("cited_cases") or 0.0) + elapsed_ms

    async def _read_cited_cases(
        self, generation: PinnedGeneration, turn_log: TurnLog, carry_task: asyncio.Task[None],
        *, courts: Sequence[str] | None,
    ) -> citedcases.SearchSet | None:
        """Wait for the parent's thread and list its cases' passages, or return None for a thread with no id."""

        # A failing turn still waits for the parent read, so cancelling this task must leave it running.
        await asyncio.shield(carry_task)
        thread = turn_log.thread
        assert thread is not None
        if not thread.chunk_ids:
            return None
        with self._cited_case_step(generation, turn_log):
            read = await self._read_cases(
                self._settings.corpus_record, thread.chunk_ids, generation.pipeline, clock=self._clock,
            )
        return citedcases.search_set(thread.chunk_ids, read, courts=courts)

    async def _search_cited_cases(
        self, clients: TurnClients, generation: PinnedGeneration, message: str, vector: Sequence[float],
        config: RetrievalConfig, turn_log: TurnLog, cases_task: asyncio.Task[citedcases.SearchSet | None],
    ) -> _CitedCaseLegs:
        """Run a dense and a lexical leg inside the cited cases once their passages are listed."""

        searched = await cases_task
        if searched is None:
            return _CitedCaseLegs("no_thread")
        if not searched.doc_ids:
            return _CitedCaseLegs("no_cases", searched)
        settings = self._settings
        collapse = config["collapse"] == "on"
        with self._cited_case_step(generation, turn_log):
            dense_task = asyncio.create_task(dense.search(
                clients.dense, settings.qdrant_key_file, generation.stores.dense_collection, vector,
                citedcases.CITED_CASE_LEG_LIMIT, collapse=collapse, rescore=config["dense.rescore"] == "on",
                oversampling=config["dense.oversampling"], point_ids=frozenset(map(dense.point_id, searched.chunk_ids)),
                clock=self._clock,
            ))
            lexical_task = asyncio.create_task(lexical.search(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, message, citedcases.CITED_CASE_LEG_LIMIT,
                collapse=collapse, doc_ids=searched.doc_ids, clock=self._clock,
            ))
            try:
                (dense_hits, _), (lexical_hits, _) = await asyncio.gather(dense_task, lexical_task)
            finally:
                with anyio.CancelScope(shield=True):
                    await _cancel_pending(dense_task, lexical_task)
        return _CitedCaseLegs("searched", searched, dense_hits, lexical_hits)

    async def _seat_cited_cases(
        self, clients: TurnClients, generation: PinnedGeneration, message: str, config: RetrievalConfig,
        turn_log: TurnLog, legs: _CitedCaseLegs, own: finalset.FinalSet, pool: Sequence[PoolEntry],
        *, rerank_gate: rerank.Gate,
    ) -> _CitedCaseSearch:
        """Fuse and score the cited cases' passages the own set lacks, and seat the best after it."""

        settings = self._settings
        stage_scored = config["rerank.stage2"] == "on"
        with self._cited_case_step(generation, turn_log):
            fusion = fuse(
                {"dense": legs.dense_hits, "lexical": legs.lexical_hits}, rrf_k=config["rrf.k"],
                boilerplate_weight=config["boilerplate_weight"], collapse=config["collapse"] == "on",
                pool_cap=2 * citedcases.CITED_CASE_LEG_LIMIT,
                tier_for=lambda hit: authority_tier(TURN_COLLECTION, hit.court, hit.precedential, self._jurisdiction),
            )
            candidates = citedcases.candidates_to_read(fusion.entries, own, pool)
            documents = await passages.fetch(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, candidates.entries, word="cited_cases",
            )
            ranked = candidates.entries
            scored = 0
            if stage_scored and documents:
                reranker = cast(httpx.AsyncClient, clients.reranker)
                # The first search has released its rerank seat, so one turn never holds two.
                async with rerank_gate.seat(config["rerank.timeout_s"], clock=self._clock):
                    try:
                        scores = await rerank.score(reranker, settings.rerank_key_file, message, documents)
                    except WindowExceeded:
                        bound_words = messagebound.message_bound(settings.embed_repository, stage_scored)
                        raise TurnFailure(State.PAIR_OUTSIDE_WINDOW, "rerank", bound_words=bound_words) from None
                ranked = rerank.order(ranked, scores)
                scored = len(scores)
            selection = citedcases.select(
                own, pool, ranked, {document.chunk_id: document for document in documents},
                budget=config["context_budget_tokens"], stage_scored=stage_scored, left_out=candidates.left_out,
            )
        return _CitedCaseSearch(
            selection, {passage.chunk_id: passage for passage in selection.passages}, len(fusion.entries), scored,
        )

    async def _retrieve(
        self, clients: TurnClients, generation: PinnedGeneration, message: str,
        extracted: tuple[objects.TurnObject, ...], config: RetrievalConfig, started: float, record_seconds: float,
        extraction_seconds: float, turn_log: TurnLog, *, rerank_gate: rerank.Gate,
        snapshot_dates: snapshot.SnapshotDates | None, stated_scope: scope.StatedScope | None,
        plan_outcome: plan.PlanOutcome | None, route: plan.PlanIntent | None,
        plan_seconds: float, history_counts: HistoryCounts, history_seconds: float, every_instance: bool,
        carry_task: asyncio.Task[None] | None, floor: Floor, cited_case_tasks: list[asyncio.Task[Any]],
        attachment_entry: dict[str, int], attachment_seconds: float,
        case_name_run: CaseNameRun,
    ) -> _Retrieval:
        settings = self._settings
        limit = config["leg_limit"]
        reservation = config["reservations.exact_object"]
        controlling_reservation = config["reservations.controlling"]
        matter_reservation = config["reservations.matter"]
        tenants = floor.tenants
        courts = stated_scope.courts if stated_scope is not None else None
        controlling_courts = self._jurisdiction.controlling_courts
        if courts is not None:
            controlling_courts = controlling_courts.intersection(courts)
        collapse = config["collapse"] == "on"
        rescore = config["dense.rescore"] == "on"
        oversampling = config["dense.oversampling"]
        planned = plan_outcome if isinstance(plan_outcome, plan.QueryPlan) else None
        sub_queries = () if planned is None else planned.sub_queries
        # The message votes on an unplanned turn, and beside a valid plan's sub-queries when its legs are seated.
        message_votes = planned is None or config["query_plan.message_legs"] == "on"
        query_indices = range(1, len(sub_queries) + 1)
        texts = (message, *sub_queries)
        queries = texts if message_votes else sub_queries
        suffixes = (*(("",) if message_votes else ()), *(f"_{index}" for index in query_indices))
        leg_spans: dict[LegWord, list[RequestSpan]] = {"dense": [], "lexical": []}

        async def measure_leg(
            leg: LegWord, search: Callable[[], Awaitable[tuple[tuple[LegHit, ...], RequestSpan]]],
        ) -> tuple[LegHit, ...]:
            hits, span = await search()
            spans = leg_spans[leg]
            spans.append(span)
            turn_log.timings_ms[leg] = span_union_seconds(spans) * 1000
            return hits

        lexical_tasks = {
            f"lexical{suffix}": asyncio.create_task(measure_leg(
                "lexical", partial(
                    lexical.search, clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                    generation.stores.lexical_index, text, limit, collapse=collapse, courts=courts, clock=self._clock,
                ),
            ))
            for suffix, text in zip(suffixes, queries, strict=True)
        }

        async def measure_objects() -> objectleg.ObjectLegResult:
            result = await objectleg.search(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, message, extracted, reservation, config["exact_object_cap"],
                collapse=collapse, courts=courts, clock=self._clock,
            )
            if result.span is not None:
                turn_log.timings_ms["objects"] = result.span.seconds * 1000
            return result

        objects_task = asyncio.create_task(measure_objects())
        cases_task: asyncio.Task[citedcases.SearchSet | None] | None = None
        cited_legs_task: asyncio.Task[_CitedCaseLegs] | None = None
        if config["carry.cited_cases"] == "on" and carry_task is not None:
            cases_task = asyncio.create_task(self._read_cited_cases(generation, turn_log, carry_task, courts=courts))
            cited_case_tasks.append(cases_task)
        store_tasks: list[asyncio.Task[Any]] = [*lexical_tasks.values(), objects_task]
        servable_spans: tuple[RequestSpan, ...] = ()
        matter_task: asyncio.Task[matterlegs.MatterSearch] | None = None
        matter_seconds: float | None = None
        try:
            # The embedder and the space check are awaited first, so their refusal wins over a store's.
            embedding_started = self._clock()
            embedded = await embed_query(clients.embedder, settings.embed_key_file, self._space, texts)
            embedding_seconds = self._clock() - embedding_started
            turn_log.timings_ms["embedding"] = embedding_seconds * 1000
            reason = check_space(self._space, generation.embedding_space, embedded)
            if reason is not None:
                raise TurnFailure(State.EMBEDDER_OUTSIDE_SPACE, reason)

            if tenants is not None:
                async def measure_matters() -> matterlegs.MatterSearch:
                    nonlocal matter_seconds
                    began = self._clock()
                    try:
                        return await self._search_matters(
                            clients.dense, clients.lexical, settings.record, dense_key_file=settings.qdrant_key_file,
                            lexical_user=settings.opensearch_user, lexical_password_file=settings.opensearch_password_file,
                            message=message, embedded=embedded, space=self._space, leg_limit=limit, rrf_k=config["rrf.k"],
                            rescore=rescore, oversampling=oversampling, collapse=collapse, reservation=matter_reservation,
                            clock=self._clock, tenants=tenants,
                        )
                    finally:
                        matter_seconds = self._clock() - began
                        turn_log.timings_ms["matters"] = matter_seconds * 1000

                matter_task = asyncio.create_task(measure_matters())
                store_tasks.append(matter_task)

            message_vector = embedded.vectors[0]
            if cases_task is not None:
                cited_legs_task = asyncio.create_task(self._search_cited_cases(
                    clients, generation, message, message_vector, config, turn_log, cases_task,
                ))
                cited_case_tasks.append(cited_legs_task)
            query_vectors = embedded.vectors if message_votes else embedded.vectors[1:]
            dense_courts = frozenset(courts) if courts is not None else None
            dense_tasks = {
                f"dense{suffix}": asyncio.create_task(measure_leg(
                    "dense", partial(
                        dense.search, clients.dense, settings.qdrant_key_file, generation.stores.dense_collection,
                        vector, limit, collapse=collapse, rescore=rescore, oversampling=oversampling,
                        courts=dense_courts, leg="dense", clock=self._clock,
                    ),
                ))
                for suffix, vector in zip(suffixes, query_vectors, strict=True)
            }
            store_tasks.extend(dense_tasks.values())

            async def measure_controlling() -> tuple[tuple[LegHit, ...], RequestSpan | None]:
                if courts is not None and not controlling_courts:
                    return (), None
                hits, span = await dense.search(
                    clients.dense, settings.qdrant_key_file, generation.stores.dense_collection,
                    message_vector, controlling_reservation, collapse=collapse, rescore=rescore, oversampling=oversampling,
                    courts=controlling_courts, leg="controlling", clock=self._clock,
                )
                turn_log.timings_ms["controlling"] = span.seconds * 1000
                return hits, span

            controlling_task = asyncio.create_task(measure_controlling())
            store_tasks.append(controlling_task)
            await asyncio.gather(*store_tasks)

            matters = matter_task.result() if matter_task is not None else None
            matter_spans = matters.spans if matters is not None else ()

            object_leg = objects_task.result()
            controlling_hits, controlling_span = controlling_task.result()
            dense_legs = {name: task.result() for name, task in dense_tasks.items()}
            lexical_legs = {name: task.result() for name, task in lexical_tasks.items()}
            if not (any(dense_legs.values()) or any(lexical_legs.values()) or object_leg.returned or controlling_hits):
                servable_spans = await servable.check(
                    clients.dense, clients.lexical, generation, dense_key_file=settings.qdrant_key_file,
                    lexical_user=settings.opensearch_user, lexical_password_file=settings.opensearch_password_file,
                    clock=self._clock,
                )
        except WindowExceeded:
            bound_words = messagebound.message_bound(settings.embed_repository, config["rerank.stage2"] == "on")
            raise TurnFailure(State.MESSAGE_OUTSIDE_WINDOW, bound_words=bound_words) from None
        except TurnFailure as failure:
            # A named corpus pin cannot change a failure of the live matters generation.
            if (
                matter_task is not None and matter_task.done() and not matter_task.cancelled()
                and matter_task.exception() is failure
            ):
                raise
            raise servable.for_pin(failure, generation) from None
        finally:
            with anyio.CancelScope(shield=True):
                await _cancel_pending(*store_tasks)

        leg_hits = {**dense_legs, **lexical_legs, "controlling": controlling_hits}
        later_copies: dict[str, object] = {"read": 0, "substituted": 0, "substitutions": []}
        later_copies_span = None
        if collapse and (chunk_ids := tuple(dict.fromkeys(hit.chunk_id for hits in leg_hits.values() for hit in hits))):
            copies = await self._read_later_copies(settings.record, generation.gen_id, chunk_ids, clock=self._clock)
            later_copies_span = copies.span
            turn_log.timings_ms["later_copies"] = later_copies_span.seconds * 1000
            substitutions: list[latercopy.Substitution] = []
            for name, hits in leg_hits.items():
                leg_hits[name], records = latercopy.substitute(name, hits, copies.rows)
                substitutions.extend(records)
            later_copies = {
                "read": len(chunk_ids),
                "substituted": len(substitutions),
                "substitutions": [
                    {"leg": row.leg, "rank": row.rank, "from": row.chunk_id, "to": row.later_chunk_id}
                    for row in substitutions[:latercopy.SUBSTITUTION_CAP]
                ],
            }
        # Merged now, read or not, so a turn failing at a later stage keeps the entry.
        turn_log.provenance = {**(turn_log.provenance or {}), "later_copies": later_copies}
        fused_controlling_hits = leg_hits.pop("controlling")

        fusion_started = self._clock()
        # A leg two objects share is seated once, by the first object that names it.
        pins = tuple(
            PinnedHit(hit, obj.index)
            for obj in extracted
            if object_leg.owners.get(obj.index) == obj.index
            for hit in objectleg.pin_order(obj, object_leg.by_object[obj.index])
        )
        fusion = fuse(
            leg_hits, rrf_k=config["rrf.k"],
            boilerplate_weight=config["boilerplate_weight"], collapse=collapse, pool_cap=config["pool_cap"],
            pins=pins, reservation=reservation,
            controlling_hits=fused_controlling_hits, controlling_reservation=controlling_reservation,
            matter_seats=matters.seats if matters is not None else (), matter_reservation=matter_reservation,
            tier_for=lambda hit: authority_tier(TURN_COLLECTION, hit.court, hit.precedential, self._jurisdiction),
        )
        fusion_seconds = self._clock() - fusion_started
        turn_log.timings_ms["fusion"] = fusion_seconds * 1000
        dense_spans, lexical_spans = tuple(leg_spans["dense"]), tuple(leg_spans["lexical"])
        case_name_spans = tuple(span for span in (case_name_run.candidates_span, case_name_run.record_span) if span is not None)
        turn_log.timings_ms["retrieval"] = retrieval_milliseconds(
            (
                *dense_spans, controlling_span, *lexical_spans, object_leg.span, *servable_spans, later_copies_span,
                *matter_spans, *case_name_spans,
            ),
            fusion_seconds,
        )

        ranked = fusion
        rerank_passages = rerank_queue = rerank_seconds = passages_seconds = 0.0
        stage_scored = config["rerank.stage2"] == "on"
        candidates = rerank.select(fusion.entries, config["stage2_depth"])
        corpus_entries = tuple(entry for entry in candidates if entry.matter_rank is None)
        matter_entries = tuple(entry for entry in candidates if entry.matter_rank is not None)
        run_rerank = stage_scored and bool(candidates)
        passages_started = self._clock() if candidates else None
        try:
            word: StageWord = "rerank" if stage_scored else "passages"
            corpus_documents = await passages.fetch(
                clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                generation.stores.lexical_index, corpus_entries, word=word,
            )
            corpus_by_id = {doc.chunk_id: doc for doc in corpus_documents}
            by_chunk_id: dict[str, passages.Passage | MatterPassage] = dict(corpus_by_id)
            if matter_entries:
                assert matters is not None and tenants is not None
                by_chunk_id.update(await matterlegs.fetch(
                    clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                    matters.generation.stores.lexical_index, matter_entries, tenants=tenants, word=word,
                ))
            documents = tuple(by_chunk_id[entry.chunk_id] for entry in candidates)
        finally:
            if passages_started is not None:
                read_seconds = self._clock() - passages_started
                if stage_scored:
                    rerank_passages = read_seconds
                    turn_log.timings_ms["rerank_passages"] = read_seconds * 1000
                else:
                    passages_seconds = read_seconds
                    turn_log.timings_ms["passages"] = read_seconds * 1000

        if run_rerank:
            # Admission and the lifespan both use the configured reranker URL.
            reranker = cast(httpx.AsyncClient, clients.reranker)

            def record_queue(seconds: float) -> None:
                turn_log.timings_ms["rerank_queue"] = seconds * 1000

            async with rerank_gate.seat(
                config["rerank.timeout_s"], clock=self._clock, on_wait=record_queue,
            ) as rerank_queue:
                call_started = self._clock()
                try:
                    scores = await rerank.score(reranker, settings.rerank_key_file, message, documents)
                except WindowExceeded:
                    bound_words = messagebound.message_bound(settings.embed_repository, stage_scored)
                    raise TurnFailure(State.PAIR_OUTSIDE_WINDOW, "rerank", bound_words=bound_words) from None
                finally:
                    rerank_seconds = self._clock() - call_started
                    turn_log.timings_ms["rerank"] = rerank_seconds * 1000
            ranked = replace(fusion, entries=rerank.order(fusion.entries, scores))

        prior_span = None
        prior_factors = None
        prior_counts = None
        if config["citation_prior"] == "on" and run_rerank and corpus_by_id:
            prior_started = self._clock()
            try:
                try:
                    court_ids, pinned_dates = self._court_file.pinned_corpus(generation.lockfiles)
                except LockfileOutsideRelease:
                    raise TurnFailure(State.LOCKFILE_OUTSIDE_RELEASE) from None
                prior = await self._read_citation_prior(
                    settings.corpus_record, (doc.doc_id for doc in corpus_by_id.values()), court_ids, pinned_dates,
                    clock=self._clock,
                )
                prior_span = prior.span
            finally:
                turn_log.timings_ms["citation_prior"] = (self._clock() - prior_started) * 1000
            prior_factors, prior_counts = citationprior.chunk_factors(corpus_by_id.values(), prior.rows)

        held_chunk_ids = {
            obj.index: frozenset(
                hit.chunk_id for result in object_leg.by_object.get(obj.index, ())
                if result.search.name == "held" for hit in result.hits
            )
            for obj in extracted if obj.exact.type == "case_cite"
        }
        found_chunk_ids = {
            index: frozenset(hit.chunk_id for result in results for hit in result.hits)
            for index, results in object_leg.by_object.items() if object_leg.owners[index] == index
        }
        case_groups = {
            obj.index: tuple(frozenset(hit.chunk_id for hit in result.hits) for result in sorted(
                object_leg.by_object[obj.index], key=lambda result: int(result.search.values[0]),
            ))
            for obj in extracted if obj.case_ids and object_leg.owners.get(obj.index) == obj.index
        }
        if carry_task is not None:
            await asyncio.shield(carry_task)
        cited_legs = _CitedCaseLegs("off" if config["carry.cited_cases"] == "off" else "no_thread")
        if cited_legs_task is not None:
            cited_legs = await cited_legs_task
        final_set = finalset.choose(
            ranked.entries, by_chunk_id, config, held_chunk_ids, found_chunk_ids, stage_scored=stage_scored, route=route,
            case_groups=case_groups,
            prior_factors=prior_factors,
        )
        out_of_corpus_scope = False
        scope_courts: tuple[str, ...] = ()
        if (
            config["abstention.out_of_corpus_scope"] == "on"
            and stated_scope is not None and not stated_scope.names_installed
        ):
            final_set = finalset.emptied_by_scope(final_set)
            out_of_corpus_scope = True
            scope_courts = stated_scope.out_of_corpus
        amendment_run = None
        amendment_passages: Mapping[str, passages.Passage] = {}
        amendment_seconds = 0.0
        if (
            config["amendment_search"] == "on" and final_set.support_level != "none"
            and amendment.triggered(obj.exact for obj in extracted)
        ):
            search = await self._amendment_search(
                clients, generation, message, config, turn_log, rerank_gate=rerank_gate,
                courts=courts, controlling_courts=controlling_courts,
                triggering_objects=tuple(obj.index for obj in extracted if obj.exact.type in amendment.TRIGGER_TYPES),
            )
            amendment_run = search.run
            amendment_passages = search.passages
            amendment_seconds = search.seconds
            final_set = finalset.choose(
                ranked.entries, by_chunk_id, config, held_chunk_ids, found_chunk_ids, stage_scored=stage_scored, route=route,
                amendment_entries=search.entries, amendment_passages=amendment_passages,
                amendment_seats=amendment.AMENDMENT_SEATS,
                case_groups=case_groups, prior_factors=prior_factors,
            )
        exemption = finalset.support_exemption(route, final_set)
        turn_log.evidence = final_set.hits
        turn_log.support_level = final_set.support_level
        if final_set.support_level == "none":
            turn_log.miss = AbstentionMiss(
                floor=cast(float, final_set.counts["floor"]),
                best_score=cast(float | None, final_set.counts["best_under_floor"]),
                chunk_ids=final_set.floor_dropped,
                scope_courts=scope_courts,
            )

        cited_search: _CitedCaseSearch | None = None
        if final_set.support_level != "none" and (cited_legs.dense_hits or cited_legs.lexical_hits):
            cited_search = await self._seat_cited_cases(
                clients, generation, message, config, turn_log, cited_legs, final_set,
                _keyed_pool((*ranked.entries, *final_set.appended_entries)), rerank_gate=rerank_gate,
            )
            final_set = cited_search.selection.final_set
            turn_log.evidence = final_set.hits

        thread = turn_log.thread
        assert thread is not None
        left_out: Mapping[carry.LeftOutReason, int] | None = None
        if thread.chunk_ids and final_set.support_level != "none":
            own_ids = {hit.chunk_id for hit in final_set.hits}
            pending = tuple(chunk_id for chunk_id in thread.chunk_ids if chunk_id not in own_ids)
            corpus_ids = tuple(chunk_id for chunk_id in pending if chunk_id not in thread.matter_ids)
            matter_ids = tuple(chunk_id for chunk_id in pending if tenants is not None and chunk_id in thread.matter_ids)
            read = passages.PassageRead({}, frozenset())
            matter_read: dict[str, matterlegs.MatterPassageWithMetadata] = {}
            if corpus_ids or matter_ids:
                carry_started = self._clock()
                try:
                    if corpus_ids:
                        read = await passages.fetch_by_id(
                            clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                            generation.stores.lexical_index, corpus_ids, word="carry",
                        )
                    if matter_ids:
                        assert matters is not None and tenants is not None
                        matter_read = await matterlegs.fetch_by_id(
                            clients.lexical, settings.opensearch_user, settings.opensearch_password_file,
                            matters.generation.stores.lexical_index, matter_ids, tenants=tenants, word="carry",
                        )
                        if matter_read:
                            bound = await self._read_bound_documents(
                                settings.record, (item.passage.doc_id for item in matter_read.values()),
                                kb_ids=tenants.ids, word="carry",
                            )
                            matter_read = {
                                chunk_id: item for chunk_id, item in matter_read.items() if item.passage.doc_id in bound
                            }
                finally:
                    passage_read_ms = (self._clock() - carry_started) * 1000
                    turn_log.timings_ms["carry"] = (turn_log.timings_ms.get("carry") or 0.0) + passage_read_ms
            # The whole pool sets the carried tail's ranks.
            selection = carry.select(
                thread, final_set, _keyed_pool((*ranked.entries, *final_set.appended_entries)), read.found, read.missing_ids,
                matter=matter_read, courts=courts,
                tier_for=lambda court, precedential: authority_tier(TURN_COLLECTION, court, precedential, self._jurisdiction),
                budget=config["context_budget_tokens"],
            )
            final_set = selection.final_set
            left_out = selection.left_out
            for passage in selection.passages:
                if isinstance(passage, MatterPassage):
                    by_chunk_id[passage.chunk_id] = passage
                else:
                    corpus_by_id[passage.chunk_id] = passage
            turn_log.evidence = final_set.hits

        case_cite_outcomes = await self._case_cite_outcomes(
            extracted, object_leg, stated_scope, generation.lockfiles, snapshot_dates, turn_log,
        )
        finished = self._clock()
        body = reply_body(
            generation, ranked, final_set, config=config, plan_outcome=plan_outcome, route=route, exemption=exemption,
            out_of_corpus_scope=out_of_corpus_scope, history_counts=history_counts, every_instance=every_instance,
            later_copies=later_copies, amendment_run=amendment_run, prior_counts=prior_counts,
            matter_run=matters.provenance(matter_reservation) if matters is not None else None,
            floor_collections=floor.collections, granted=floor.granted, case_name_run=case_name_run,
            attachments=attachment_entry,
            carry=carry.provenance_entry(thread, seated=final_set.carried_count, left_out=left_out),
            cited_cases=citedcases.provenance_entry(
                cited_legs.state, searched=cited_legs.searched,
                dense_returned=len(cited_legs.dense_hits), lexical_returned=len(cited_legs.lexical_hits),
                fused=cited_search.fused if cited_search is not None else 0,
                scored=cited_search.scored if cited_search is not None else 0,
                seated=final_set.cited_case_count,
                appended=sum(entry.cited_case for entry in final_set.appended_entries),
                left_out=cited_search.selection.left_out if cited_search is not None else None,
            ),
            sub_queries=([{"source": "message"}] if message_votes else []) + [
                {"source": "plan", "index": index} for index in query_indices
            ],
            legs={
                **{name: LegRun("qdrant", limit, len(hits)) for name, hits in dense_legs.items()},
                **{name: LegRun("opensearch", limit, len(hits)) for name, hits in lexical_legs.items()},
                "controlling": ControllingLegRun(
                    "qdrant", controlling_reservation, len(controlling_hits), tuple(sorted(controlling_courts)),
                ),
            },
            objects=extracted, object_leg=object_leg, stated_scope=stated_scope,
            case_cite_outcomes=case_cite_outcomes,
            retrieval_config_hash=turn_log.retrieval_config_hash,
            timings=TurnTimings(
                record=record_seconds, extraction=extraction_seconds, history=history_seconds, embedding=embedding_seconds,
                dense=dense_spans, lexical=lexical_spans, objects=object_leg.span, controlling=controlling_span,
                fusion=fusion_seconds, rerank_passages=rerank_passages, rerank_queue=rerank_queue,
                rerank=rerank_seconds, passages=passages_seconds, total=finished - started, plan=plan_seconds,
                servable=servable_spans, later_copies=later_copies_span, citation_prior=prior_span,
                matters=matter_seconds, matter_spans=matter_spans, case_name_spans=case_name_spans,
                attachments=attachment_seconds,
                carry=(turn_log.timings_ms.get("carry") or 0.0) / 1000, amendment_search=amendment_seconds,
                cited_cases=(turn_log.timings_ms.get("cited_cases") or 0.0) / 1000,
            ),
        )
        # A copy: later stages add their timings here, never to the reply's own mapping.
        timings_ms = cast(dict[str, float], body["timings_ms"])
        turn_log.timings_ms = dict(timings_ms)
        turn_log.provenance = cast(dict[str, object], body["provenance"])
        turn_log.pool = cast(list[dict[str, object]], body["pool"])
        through_rerank_ms = timings_ms["total"] if run_rerank else None
        seat_passages: Mapping[str, Mapping[str, passages.Passage]] = {
            "amendment": amendment_passages, "cited_case": cited_search.passages if cited_search is not None else {},
        }
        selected = tuple(
            by_chunk_id[hit.chunk_id] if hit.authority_tier == "matter"
            else seat_passages.get(hit.seat, corpus_by_id)[hit.chunk_id]
            for hit in final_set.hits
        )
        return _Retrieval(
            body, final_set, selected, object_leg, through_rerank_ms, exemption, out_of_corpus_scope,
            ready_facts=matters.facts if matters is not None else None,
        )

    def _fixed_answer(
        self, text: str, retrieval: dict[str, object], started: float, send: Send, turn_log: TurnLog,
        *, end: events.EndWord, retrieve_line: str, attachment: notice.ClosingPart | None,
        matter_documents: notice.ClosingPart | None,
    ) -> Callable[[], Awaitable[None]]:
        async def work() -> None:
            await send({
                "type": "http.response.start", "status": HTTPStatus.OK,
                "headers": [(b"content-type", EVENT_STREAM_MEDIA_TYPE.encode())],
            })
            await send({
                "type": "http.response.body", "body": events.phase("retrieve", retrieval, line=retrieve_line),
                "more_body": True,
            })
            turn_log.timings_ms["total"] = (self._clock() - started) * 1000
            parts = [events.closing_part_payload(part) for part in (attachment, matter_documents) if part is not None]
            await send({
                "type": "http.response.body",
                "body": events.answer(text, end, turn_log.timings_ms, parts=parts),
                "more_body": True,
            })
            await send({"type": "http.response.body", "body": b"", "more_body": False})

        return work

    def _build_treatment_panel(self, facts: risk.TreatmentFacts, case_law_date: str) -> panel.Panel:
        def citing_opinion(opinion: risk.CitingOpinion) -> panel.CitingOpinion:
            return panel.CitingOpinion(
                opinion.doc_id, opinion.name, self._court_file.find_citation_form(opinion.court_id), opinion.year,
            )

        signals = tuple(
            panel.PanelSignal(
                signal.source, signal.state, signal.signal, signal.qualifier,
                section=signal.section, citation_id=signal.citation_id,
                opinion=citing_opinion(signal.opinion) if signal.opinion is not None else None,
                overruling_name=signal.overruling_name, overruling_year=signal.overruling_year,
            )
            for signal in facts.signals
        )
        findings = tuple(
            panel.NoStateFinding(
                finding.reason, finding.signal, finding.qualifier, finding.section, finding.citation_id,
                citing_opinion(finding.opinion),
            )
            for finding in facts.findings
        )
        return panel.build_panel(panel.PanelInputs(facts.state, facts.citing_count, signals, findings), case_law_date)

    async def _asserted_matches(
        self, generation: PinnedGeneration, coordinates: Sequence[str], turn_log: TurnLog,
    ) -> dict[str, tuple[asserted.HeldCase, ...]]:
        """Render only unambiguous matches, independently of the answer's treatment evidence."""

        started = self._clock()
        try:
            courts, dates = self._court_file.pinned_corpus(generation.lockfiles)
            binding = risk.TreatmentBinding(generation.gen_id, frozenset(courts), frozenset(dates))
            record = self._settings.corpus_record
            held = await self._read_held_cases(record, binding, coordinates)
            doc_ids = list(dict.fromkeys(cases[0][1] for cases in held.matches.values() if len(cases) == 1))
            leads: dict[str, str] = {}
            if doc_ids:
                try:
                    evidence = await self._read_opinions(record, doc_ids, (), pipeline=generation.pipeline)
                except TurnFailure as failure:
                    raise TurnFailure(
                        failure.state, "asserted", bound_words=failure.bound_words, cause=failure.cause,
                    ) from None
                for doc_id in doc_ids:
                    header = evidence.headers[doc_id]
                    case = evidence.cases[doc_id]
                    # Only the lead is shown. An asserted case has no passage or marker of its own.
                    hit = CitationHit(
                        number=0, chunk_id="", doc_id=doc_id, case_name=case.case_name,
                        reporter_cites=case.reporter_cites, docket=header.docket,
                        court_form=self._court_file.find_citation_form(header.court_id), decided_date=header.decided_date,
                        section_type="majority", footnote_label=None, en_banc=header.en_banc,
                        authority_tier=authority_tier(TURN_COLLECTION, header.court_id, case.precedential, self._jurisdiction),
                        precedential=case.precedential, case_key=case.case_key, family_names=case.family_names,
                    )
                    leads[doc_id] = build_citation_parts(hit).lead
            # For a shared coordinate only the count survives the builder.
            return {
                coordinate: tuple(
                    asserted.HeldCase(doc_id, leads[doc_id] if len(cases) == 1 else "") for _, doc_id in cases
                )
                for coordinate, cases in held.matches.items()
            }
        finally:
            turn_log.timings_ms["asserted"] = (self._clock() - started) * 1000

    async def _read_answer_evidence(
        self, generation: PinnedGeneration, retrieval: _Retrieval, turn_log: TurnLog, *, case_law_date: str,
        kb_ids: tuple[str, ...],
    ) -> tuple[finalset.FinalSet, _AnswerEvidence]:
        settings = self._settings
        corpus_hits = tuple(hit for hit in retrieval.final_set.hits if hit.authority_tier != "matter")
        matter_hits = tuple(hit for hit in retrieval.final_set.hits if hit.authority_tier == "matter")
        evidence_record = None
        if corpus_hits:
            opinions_started = self._clock()
            try:
                evidence_record = await self._read_opinions(
                    settings.corpus_record, (hit.doc_id for hit in corpus_hits),
                    (passage.section_id for passage in retrieval.selected
                     if isinstance(passage, passages.Passage) and passage.section_type in SECTION_READ_TYPES),
                    pipeline=generation.pipeline,
                )
            finally:
                turn_log.timings_ms["opinions"] = (self._clock() - opinions_started) * 1000

        treatment = None
        panels_by_cluster: dict[int, panel.Panel] = {}
        if evidence_record is not None and risk.RISK_DISPLAY:
            treatment_started = self._clock()
            try:
                court_ids, snapshot_dates = self._court_file.pinned_corpus(generation.lockfiles)
                binding = risk.TreatmentBinding(generation.gen_id, frozenset(court_ids), frozenset(snapshot_dates))
                treatment = await self._read_treatment(
                    settings.record, settings.corpus_record, binding,
                    {cluster for case in evidence_record.cases.values() for cluster in case.cluster_ids},
                )
            finally:
                turn_log.timings_ms["treatment"] = (self._clock() - treatment_started) * 1000
            if treatment.recorded:
                panels_by_cluster = {
                    cluster_id: self._build_treatment_panel(facts, case_law_date)
                    for cluster_id, facts in treatment.facts.items()
                }

        canonical_started = self._clock()
        try:
            canonical = None
            matter = None
            if corpus_hits:
                canonical = await self._read_canonical(
                    settings.corpus_record, ((hit.chunk_id, hit.doc_id) for hit in corpus_hits), settings.cas_root,
                )
            if matter_hits:
                if settings.upload_store_root is None:
                    raise TurnFailure(State.RECORD_UNAVAILABLE, "canonical")
                matter = await self._read_canonical(
                    settings.record, ((hit.chunk_id, hit.doc_id) for hit in matter_hits),
                    settings.upload_store_root, kb_ids=kb_ids,
                )
        finally:
            turn_log.timings_ms["canonical"] = (self._clock() - canonical_started) * 1000

        matches: dict[str, tuple[asserted.HeldCase, ...]] = {}
        assertions: dict[str, events.AssertedCitationsPayload | None] = {}
        if matter is not None:
            coordinates = dict.fromkeys(
                row.coordinate for passage in matter.asserted.values() for row in passage.rows if row.coordinate is not None
            )
            if coordinates:
                matches = await self._asserted_matches(generation, list(coordinates), turn_log)

        hits = []
        prompt_hits = []
        citation_hits = []
        treatment_panels: list[panel.Panel | None] = []
        for hit, passage in zip(retrieval.final_set.hits, retrieval.selected, strict=True):
            if hit.authority_tier == "matter":
                assert matter is not None
                name = matter.names.get(hit.doc_id)
                shown = matter_name(name) if name is not None else None
                assertions[hit.chunk_id] = asserted.build_asserted(
                    matter.asserted[hit.chunk_id], shown or notice.MATTER_DOCUMENT, matches,
                    not_held=notice.ASSERTED_NOT_HELD, several_held=notice.ASSERTED_SEVERAL_HELD,
                    no_coordinate=notice.ASSERTED_NO_COORDINATE, unread=notice.ASSERTED_UNREAD,
                )
                hits.append(hit)
                treatment_panels.append(None)
                prompt_hits.append(prompt.EvidenceHit(
                    number=hit.number, case_name=shown, court=None, year=None, authority_tier="matter",
                    section_type=passage.section_type, text=passage.text, carried=hit.seat == "carried",
                ))
                citation_hits.append(CitationHit(
                    number=hit.number, chunk_id=hit.chunk_id, doc_id=hit.doc_id, case_name=shown,
                    reporter_cites=(), docket=None, court_form=None, decided_date=None,
                    section_type=passage.section_type, footnote_label=None, authority_tier="matter",
                    precedential="unknown", span=matter.spans[hit.chunk_id],
                ))
                continue

            assert evidence_record is not None and canonical is not None and isinstance(passage, passages.Passage)
            header = evidence_record.headers[hit.doc_id]
            case = evidence_record.cases[hit.doc_id]
            cluster = case.cluster_id
            if treatment is not None:
                cluster = risk.risk_cluster(treatment, case.cluster_ids, case.cluster_id)
            treatment_panels.append(panels_by_cluster.get(cluster))
            tier = authority_tier(TURN_COLLECTION, header.court_id, case.precedential, self._jurisdiction)
            hits.append(replace(hit, authority_tier=tier))
            citation_risk = None
            if treatment is not None and (signal := treatment.named_signals.get(cluster)) is not None:
                court_form = self._court_file.find_citation_form(signal.court_id) if signal.court_id is not None else None
                citation_risk = RiskSignal(
                    signal.state, signal.source, signal.signal, signal.qualifier, signal.name, court_form, signal.year,
                    actor=signal.actor, family_names=signal.family_names,
                )
            prompt_hits.append(prompt.EvidenceHit(
                number=hit.number, case_name=case.case_name, court=self._court_file.find_court_name(header.court_id),
                year=header.year, authority_tier=tier, section_type=passage.section_type, text=passage.text,
                risk_state=citation_risk.state if citation_risk is not None else None,
                risk_parenthetical=render_risk(citation_risk) if citation_risk is not None else None,
                carried=hit.seat == "carried",
                cited_case=hit.seat == "cited_case",
            ))
            parent_type, parent_author, parent_form = evidence_record.footnote_parent(passage.section_id)
            citation_hits.append(CitationHit(
                number=hit.number, chunk_id=hit.chunk_id, doc_id=hit.doc_id, case_name=case.case_name,
                reporter_cites=case.reporter_cites, docket=header.docket,
                own_cites=header.reporter_cites,
                court_form=self._court_file.find_citation_form(header.court_id), decided_date=header.decided_date,
                section_type=passage.section_type, footnote_label=evidence_record.footnote_labels.get(passage.section_id),
                section_author=evidence_record.section_author(hit.doc_id, passage.section_id, passage.section_type),
                section_form=evidence_record.section_form(passage.section_id, passage.section_type),
                parent_section_type=parent_type, parent_section_author=parent_author,
                parent_section_form=parent_form,
                en_banc=header.en_banc,
                authority_tier=tier, precedential=case.precedential, risk=citation_risk, case_key=case.case_key,
                span=canonical.spans[hit.chunk_id], page_facts=None if case.borrowed else canonical.page_facts[hit.chunk_id],
                family_names=case.family_names,
            ))
        final_set = replace(retrieval.final_set, hits=tuple(hits))
        return final_set, _AnswerEvidence(
            tuple(prompt_hits), tuple(citation_hits), retrieval.selected, tuple(treatment_panels),
            matter_facts=matter.matter_facts if matter is not None else {},
            asserted=assertions,
        )

    def _frozen_answer_evidence(
        self, frozen: FrozenEvidence, config: RetrievalConfig,
    ) -> tuple[finalset.FinalSet, _AnswerEvidence]:
        hits: list[finalset.FinalHit] = []
        prompt_hits: list[prompt.EvidenceHit] = []
        citation_hits: list[CitationHit] = []
        store_passages: list[passages.Passage] = []
        for number, passage in enumerate(frozen.passages, start=1):
            header = passage.opinion
            court_name = self._court_file.find_court_name(header.court_id)
            if court_name is None:
                raise TurnFailure(State.INVALID_REQUEST, "evidence")
            tier = authority_tier(TURN_COLLECTION, header.court_id, header.precedential, self._jurisdiction)
            hits.append(passage.final_hit(number, tier))
            store_passages.append(passage.store_passage(number))
            prompt_hits.append(prompt.EvidenceHit(
                number=number, case_name=header.case_name, court=court_name, year=header.year,
                authority_tier=tier, section_type=passage.section_type, text=passage.text,
            ))
            citation_hits.append(CitationHit(
                number=number, chunk_id=passage.chunk_id, doc_id=passage.doc_id, case_name=header.case_name,
                reporter_cites=header.reporter_cites, docket=header.docket,
                court_form=self._court_file.find_citation_form(header.court_id), decided_date=header.decided_date,
                section_type=passage.section_type, footnote_label=passage.footnote_label, authority_tier=tier,
                precedential=header.precedential, span=passage.canonical_span(), page_facts=passage.pages,
            ))
        size = len(hits)
        final_set = finalset.FinalSet(
            tuple(hits), {
                "size": size, "own_hits": size, "tokens": sum(hit.tokens for hit in hits), "budget_dropped": 0,
                "floor": None, "floor_dropped": 0, "best_under_floor": None,
            }, finalset.support_level(size, config["abstention.thin_below"]), (),
        )
        return final_set, _AnswerEvidence(tuple(prompt_hits), tuple(citation_hits), tuple(store_passages), (None,) * size)

    async def _prepare_answer(
        self, request: Request, engine: EngineClient, question: str, evidence: _AnswerEvidence,
        final_set: finalset.FinalSet, retrieval_detail: dict[str, object], started: float, send: Send, turn_log: TurnLog,
        *, lockfiles: Sequence[str], generation_id: str | None, frozen: bool, extracted: tuple[objects.TurnObject, ...],
        question_objects: tuple[objects.TurnObject, ...],
        object_leg: objectleg.ObjectLegResult, stated_scope: scope.StatedScope | None,
        searched_corpus: scope.SearchedCorpus,
        plan_outcome: plan.PlanOutcome | None, prior_messages: Sequence[dict[str, str]], history: Sequence[HistoryEntry],
        form_request: str | None,
        route: plan.PlanIntent | None, every_instance: bool,
        research_config: Mapping[str, object], thinking_arm: ThinkingArm, mark_generator_reached: Callable[[], None],
        retrieve_line: str, generate_line: str, overflow: notice.OverflowCounts,
        attachment: notice.ClosingPart | None, matter_documents: notice.ClosingPart | None,
    ) -> Callable[[], Awaitable[None]]:
        citations_started = self._clock()
        try:
            citation_finder: objects.CitationFinder | None = request.app.state.citation_finder
            finder = objects.folding_finder(citation_finder) if citation_finder is not None else None
            citation_evidence = await objects.read_citation_evidence(
                question, history, read_user_details(question, history), finder,
                hits=evidence.citation_hits, extractor=request.app.state.case_extractor,
            )
        finally:
            turn_log.timings_ms["citations"] = (self._clock() - citations_started) * 1000
        assert finder is not None
        held_finder = objects.locked_finder(finder)

        settings = self._settings
        version = prompt.instruction_for(research_config.get(INSTRUCTION))
        set_id = research_config.get(SAMPLING)
        if not valid_sampling(set_id):
            raise ValueError("unsupported sampling")
        sampling, repository = await _generator_sampling(engine, settings.engine_model, set_id)
        turn_log.generator_repository = repository
        try:
            chips = chip.build_chips(
                final_set.hits, evidence.passages, evidence.citation_hits, evidence.treatment_panels, research_config,
                matter_facts=evidence.matter_facts,
            )
        except ValueError:
            # Carried passages can collide in their chip names; the request, not the service, caused it.
            if frozen:
                raise TurnFailure(State.INVALID_REQUEST, "evidence") from None
            raise
        provenance = prompt_provenance(
            version=version, lockfiles=lockfiles, plan_outcome=plan_outcome, objects=extracted,
            object_leg=object_leg, stated_scope=stated_scope, final_set=final_set,
            court_file=self._court_file, searched_corpus=searched_corpus,
        )
        messages = prompt.legal_messages(
            question, evidence.prompt_hits, provenance, version=version,
            support_level=final_set.support_level, prior_messages=prior_messages, form_request=form_request,
        )

        def make_attempt(thinking_off: bool, thinking_budget: int | None) -> tuple[bytes, AnswerMechanics]:
            body = request_body(
                settings.engine_model, messages, sampling, thinking_off=thinking_off, thinking_budget=thinking_budget,
            )
            mechanics = AnswerMechanics(
                stream_state(question, turn_log.source, turn_log.chat_id), evidence.citation_hits, research_config,
                citation_evidence=citation_evidence, finder=held_finder,
            )
            return json.dumps(body, separators=(",", ":")).encode(), mechanics

        repair_attempt = partial(
            repair.repair_answer, engine, settings.engine_model, messages, sampling,
            question=question, source=turn_log.source, chat_id=turn_log.chat_id, config=research_config,
        )

        async def work() -> None:
            await self._generate(
                engine, make_attempt, final_set.hits, chips, evidence.prompt_hits, retrieval_detail, turn_log, started, send,
                lockfiles=lockfiles, generation_id=generation_id,
                thinking_arm=thinking_arm, mark_generator_reached=mark_generator_reached,
                repair_attempt=repair_attempt, research_config=research_config, version=version,
                searched_corpus=searched_corpus, support_level=final_set.support_level,
                route=route, every_instance=every_instance,
                retrieve_line=retrieve_line, generate_line=generate_line, overflow=overflow,
                attachment=attachment, matter_documents=matter_documents,
                question_objects=question_objects, citation_hits=evidence.citation_hits,
                asserted_citations=evidence.asserted,
            )

        return work

    async def _generate(
        self, engine: EngineClient,
        make_attempt: Callable[[bool, int | None], tuple[bytes, AnswerMechanics]],
        hits: tuple[finalset.FinalHit, ...], chips: tuple[chip.Chip, ...], prompt_hits: tuple[prompt.EvidenceHit, ...],
        retrieval_detail: dict[str, object], turn_log: TurnLog, started: float, send: Send,
        *, lockfiles: Sequence[str], generation_id: str | None,
        thinking_arm: ThinkingArm, mark_generator_reached: Callable[[], None],
        repair_attempt: Callable[[ParagraphHold[guardrail.Trip]], Awaitable[repair.RepairOutcome]],
        research_config: Mapping[str, object], version: prompt.Instruction, retrieve_line: str, generate_line: str,
        searched_corpus: scope.SearchedCorpus, support_level: finalset.SupportLevel,
        route: plan.PlanIntent | None, every_instance: bool,
        overflow: notice.OverflowCounts,
        attachment: notice.ClosingPart | None, matter_documents: notice.ClosingPart | None,
        question_objects: tuple[objects.TurnObject, ...], citation_hits: tuple[CitationHit, ...],
        asserted_citations: Mapping[str, events.AssertedCitationsPayload | None],
    ) -> None:
        async def send_event(event: bytes) -> None:
            await send({"type": "http.response.body", "body": event, "more_body": True})

        async def send_text(releases: tuple[AnswerText, ...]) -> None:
            for release in releases:
                await send_event(release.event)
                if release.is_paragraph:
                    turn_log.gate_report = release.report
                    if "first_text" not in turn_log.timings_ms:
                        turn_log.timings_ms["first_text"] = (self._clock() - started) * 1000

        def keep_attempt(
            call: EngineCall, arm: ThinkingArm, finish_reason: str | None, usage: TokenUsage | None,
            reasoning_end_marks: int | None,
        ) -> None:
            turn_log.engine_counters.append(AttemptCounters(
                call=call, thinking=arm != "off", thinking_budget=arm if isinstance(arm, int) else None,
                finish_reason=finish_reason,
                prompt_tokens=usage.prompt_tokens if usage is not None else None,
                completion_tokens=usage.completion_tokens if usage is not None else None,
                reasoning_tokens=usage.reasoning_tokens if usage is not None else None,
                reasoning_end_marks=reasoning_end_marks,
            ))

        await send({
            "type": "http.response.start", "status": HTTPStatus.OK,
            "headers": [(b"content-type", EVENT_STREAM_MEDIA_TYPE.encode())],
        })
        failure: TurnFailure | None = None
        try:
            for hit, source, prompt_hit in zip(hits, chips, prompt_hits, strict=True):
                treatment_panel: events.TreatmentPanelPayload | None = None
                if source.treatment_panel is not None:
                    treatment_panel = {
                        "heading": source.treatment_panel.heading, "paragraphs": list(source.treatment_panel.paragraphs),
                    }
                await send_event(events.passage(
                    hit.number, hit.chunk_id, hit.pool_rank, name=source.name,
                    citation=source.citation, document=source.document, payload=source.payload,
                    attribution=prompt.attribution_heading(prompt_hit, version=version),
                    risk_state=source.risk_state, risk_parenthetical=source.risk_parenthetical,
                    badges=source.badge_keys, bare_citation=source.bare_citation,
                    writing_label=source.writing_label,
                    treatment_panel=treatment_panel,
                    asserted_citations=asserted_citations.get(hit.chunk_id),
                ))
                turn_log.sent_count = hit.number
            await send_event(events.phase("retrieve", retrieval_detail, line=retrieve_line))
            await send_event(events.phase("generate", 1, line=generate_line))
            mark_generator_reached()
            generating = self._clock()

            # The first attempt takes the turn's arm; the one retry is thinking off with no budget.
            answer_arms: tuple[ThinkingArm, ...] = (thinking_arm, "off")
            for arm in answer_arms:
                thinking_off = arm == "off"
                thinking_budget = arm if isinstance(arm, int) else None
                body, mechanics = make_attempt(thinking_off, thinking_budget)
                finish_reason: str | None = None
                try:
                    try:
                        upstream = await engine.completion(body, "application/json")
                    except httpx.HTTPError:
                        raise TurnFailure(State.GENERATOR_UNAVAILABLE, "generate") from None
                    if upstream is None:
                        raise TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")
                    try:
                        if upstream.status_code != HTTPStatus.OK:
                            raise TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")
                        if not is_event_stream(upstream.headers.get("content-type")):
                            raise TurnFailure(State.GENERATOR_REPLY_INVALID, "generate")
                        step, failure_state = await _read_attempt(upstream, mechanics, send_text)
                        finish_reason = step.finish_reason
                    finally:
                        with anyio.CancelScope(shield=True):
                            await upstream.aclose()
                finally:
                    keep_attempt("answer", arm, finish_reason, mechanics.usage, mechanics.reasoning_end_marks)

                if mechanics.failure is not None:
                    _LOG.warning("judged stream failed: %s", mechanics.failure)
                await send_text(step.events)
                if step.outcome in ("finished", "tripped"):
                    turn_log.timings_ms["generation"] = (self._clock() - generating) * 1000
                    if (hold := step.pending_hold) is not None:
                        repair_arm = research_config.get(REPAIR_THINKING)
                        if not valid_thinking_budget(repair_arm):
                            raise ValueError("unsupported repair_thinking")
                        sent = min(len(hold.repairable_sentences), repair.REPAIR_SENTENCE_LIMIT)
                        await send_event(events.phase("repair", sent, line=statusline.repair(sent)))
                        repairing = self._clock()
                        repair_outcome = None
                        try:
                            repair_outcome = await repair_attempt(hold)
                        finally:
                            turn_log.timings_ms["repair"] = (self._clock() - repairing) * 1000
                            if repair_outcome is None:
                                keep_attempt("repair", repair_arm, None, None, None)
                            else:
                                keep_attempt(
                                    "repair", repair_outcome.thinking_arm, repair_outcome.finish_reason, repair_outcome.usage, None,
                                )
                        turn_log.repair = repair_outcome
                        resolved = await judging.run(partial(hold.resolve, repair_outcome.ends)) if repair_outcome.trip is None else None
                        if (trip := repair_outcome.trip or hold.refusal) is not None:
                            step = AnswerStep.from_trip(hold, trip, finish_reason=step.finish_reason)
                        else:
                            assert resolved is not None
                            step = AnswerStep.from_hold(resolved, finish_reason=step.finish_reason)
                        await send_text(step.events)
                    statute_facts = None
                    if step.has_cited_text:
                        cited = set(step.cited_passages)
                        statute_facts = statutes.statute_facts(
                            tuple(obj.exact for obj in question_objects), step.shown_sentences,
                            tuple(hit for hit in citation_hits if hit.number in cited),
                        )
                    parts = notice.closing_parts(
                        searched_corpus, lockfiles, checked_text=step.has_checked_text, cited_text=step.has_cited_text,
                        support_level=support_level, refusal=step.refusal,
                        closing_sentence="scope" if route == "existence" else "every_instance" if every_instance else None,
                        truncated=step.end == "truncated", removal_reasons=step.removal_reasons, overflow=overflow,
                        statutes=statute_facts, attachments=attachment, matter_documents=matter_documents,
                    )
                    # The close reads the cited passages, so the total is measured after it.
                    terminal_timings = {
                        **turn_log.timings_ms, "first_text": turn_log.timings_ms.get("first_text"),
                        "total": (self._clock() - started) * 1000,
                    }
                    terminal = step.answer_event(terminal_timings, parts=parts)
                    assert terminal is not None and step.end is not None
                    break
                if failure_state is not None:
                    raise TurnFailure(failure_state, "generate")
                if not thinking_off and step.outcome == "empty" and step.finish_reason == "length":
                    await send_event(events.phase("generate", 2, line=generate_line))
                    continue
                raise TurnFailure(State.GENERATION_EMPTY, "generate")
        except ClientDisconnect:
            raise
        except TurnFailure as error:
            failure = error
            _log_failure(failure, generation_id)
        except Exception as error:  # noqa: BLE001 - the stream discloses the exception class alone in the log.
            failure = _internal_failure(error, generation_id)
        else:
            await send_event(cast(bytes, terminal))
            turn_log.timings_ms = dict(terminal_timings)
            turn_log.outcome = step.end
            if step.report is not None and (step.end != "tripped" or step.report.sentences_checked or turn_log.repair is not None):
                turn_log.gate_report = step.report
            if step.end == "tripped":
                turn_log.trip_family = step.family

        if failure is not None:
            turn_log.failure_state = failure.state
            turn_log.failure_word = failure.word
            turn_log.failure_cause = failure.cause
            turn_log.outcome = "failed"
            await send_event(events.failure(failure))
        await send({"type": "http.response.body", "body": b"", "more_body": False})
