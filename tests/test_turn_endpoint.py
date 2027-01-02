"""Exercise retrieval and the judged answer through the API's turn route."""

import asyncio
import json
import logging
import re
import sys
import tempfile
import unittest
import warnings
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import ModuleType
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch
from uuid import UUID

import anyio
import httpx
from psycopg import OperationalError
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send
from test_api_completions import ASGISession, FixtureStream, GatedStream
from test_casecite import EYECITE_AVAILABLE
from test_lock_coupling import MODELS_LOCK_PATH
from test_turn_answer import (
    ENGINE_ERROR,
    QUOTED_MARKER_STREAM,
    event_data,
    payload,
    recorded_answer,
    sentence_payload,
    with_usage,
)
from test_turn_canonical import (
    ASSERTED_QUERY,
    CHUNKS_QUERY,
    DOCUMENT_PAGES_QUERY,
    FICTITIOUS_PIPELINE,
    FILE_TYPES_QUERY,
    NAMES_QUERY,
    PAGE_ROWS_QUERY,
    PROPERTIES_QUERY,
    CanonicalRow,
)
from test_turn_frontend import FILE_ID, KB_ID, KNOWLEDGE_ROUTE, SESSION_ROUTE, USER_ID
from test_turn_frozen import frozen_evidence_fixture, malformed_evidence_cases
from test_turn_generation import LiveRow, record_with_rows
from test_turn_generator import generator_pin
from test_turn_history import finding_at
from test_turn_hold import empty_citation_finder
from test_turn_legs import FIXTURES, turn_fixture
from test_turn_notice import (
    GIVE_CITE,
    KEPT,
    MISSING,
    MISSING_ALL,
    NAMED,
    NONE_RECOGNIZED,
    PAST_CAP,
    PLAIN,
)
from test_turn_objectleg import invalid_msearch_replies
from test_turn_prompt import RELEASE, fictitious_instruction
from test_turn_readycount import BEGIN, ReadyRecord
from test_turn_states import sample_failure

from gideon import guardrail
from gideon.api.app import create_app
from gideon.api.looplag import probe_loop_lag
from gideon.api.priority import EVAL_PRIORITY
from gideon.api.progress import REASONING_KEYS
from gideon.api.settings import RecordCoordinates, Settings
from gideon.api.sse import DONE_EVENT, SSE_EVENT_BUFFER_LIMIT_BYTES, EventReassembler
from gideon.casecite.found import CaseCiteExtraction, CaseCiteFacts, FoundCitation
from gideon.evaluation import baselines
from gideon.extraction import ExactObject, extract
from gideon.host import cas
from gideon.host.models import load_models_lock
from gideon.host.render.api import UPLOAD_ROLE
from gideon.host.sysio import RealHost
from gideon.turn import (
    admission,
    amendment,
    attachments,
    auditlog,
    canonical,
    carry,
    casenameread,
    casenames,
    citation,
    citationprior,
    citedcases,
    denial,
    details,
    endpoint,
    events,
    freeform,
    frozen,
    generator,
    heldcases,
    history,
    latercopy,
    lean,
    lexical,
    links,
    matterfacts,
    measures,
    messagebound,
    notice,
    objectleg,
    objects,
    panel,
    plan,
    provenance,
    repair,
    rerank,
    research,
    risk,
    snapshotvolumes,
    statutes,
    turnaudit,
    turnlog,
)
from gideon.turn.answer import LEGAL_BRANCH, AnswerMechanics
from gideon.turn.caller import Caller, Floor
from gideon.turn.canonical import read_canonical
from gideon.turn.citation import (
    CITATION_FORMAT,
    TAG_ENTRY_LIMIT,
    CanonicalSpan,
    PageFacts,
    PinciteCause,
    TagReader,
)
from gideon.turn.config import (
    RETRIEVAL_CONFIG,
    OverrideRefusal,
    effective_config,
)
from gideon.turn.generation import (
    MATTERS_COLLECTION,
    TURN_COLLECTION,
    matters_generation_name,
    read_generation,
)
from gideon.turn.heading import HEADING_RULE
from gideon.turn.hold import CHECKS, HOLD_ENTRY_LIMIT, SENTENCE_RULE, ParagraphHold
from gideon.turn.instruction import INSTRUCTED_FORM, RETRIEVAL_INSTRUCTION
from gideon.turn.kinds import KIND_RULE, read_user_details
from gideon.turn.objects import CaseExtractor, CitationFinder
from gideon.turn.opinions import _SECTIONS_SQL, _SIBLINGS_SQL, read_opinions
from gideon.turn.pincite import PINCITE_RULE
from gideon.turn.prompt import (
    CANNOT_TELL_INSTRUCTION,
    LEGAL_INSTRUCTION_3,
    SECTION_LABELS,
    TIER_LABELS,
    EvidenceHit,
    Instruction,
    PromptProvenance,
    legal_messages,
    legal_system,
    stated_scope_line,
)
from gideon.turn.quotes import QUOTE_RULE
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    INSTRUCTION,
    PARAPHRASE_PINCITE,
    RELEASE_UNIT,
    RELEASE_UNITS,
    REPAIR_THINKING,
    RESEARCH_CONFIG,
    SAMPLING,
    turn_hash,
)
from gideon.turn.scope import SearchedCorpus, read_court_file
from gideon.turn.states import RequestWord, State, TurnFailure, store_failure
from gideon.turn.tier import Jurisdiction, authority_tier

MESSAGE = "Fictitious turn sentinel Cobalt Widget Q7"
PASSAGE_SENTINEL = "Fictitious violet harbor chunk sentinel."
# Set by logging from the clock, thread, process, and call site, never from a turn's text;
# a bare private figure such as 87349 can match their digits by chance (v0.4.14's CI).
LOG_FRAMEWORK_FIELDS = frozenset({"created", "msecs", "relativeCreated", "thread", "process", "lineno", "levelno"})
# asyncio names an unnamed task from one counter per process, so a worker that has run many turns
# reaches a page label's digits (run 49414299505); a task named by code is still checked.
ASYNCIO_TASK_NAME = re.compile(r"Task-[0-9]+")
FULL_TURN: dict[str, object] = {"message": MESSAGE}
RETRIEVE: dict[str, object] = {"message": MESSAGE, "stop_after": "retrieve"}
_NO_HISTORY_BEFORE_STRIP = {"entries": 0, "assistant_entries": 0, "citations_removed": None}
_NO_PARENT_CARRY = {
    "state": "no_parent", "thread_size": 0, "seated": 0, "left_out": dict.fromkeys(carry.LEFT_OUT_REASONS, 0),
}
_NO_FILES = {
    "named": 0, "searched": 0, "preparing": 0, "unconfirmed": 0, "failed": 0, "unmapped": 0, "no_room": 0,
}
_NO_PARENT_THREAD = {key: _NO_PARENT_CARRY[key] for key in ("state", "thread_size")} | {"held_ids": [], "held_matter_ids": []}
_FIXTURE_EMBEDDER_WINDOW = (10_500, "sha256:fictitious-tokenizer")
_EMBEDDER_WINDOW_ERROR = "Fictitious maximum context length error"
MODELS_ROUTE = "/v1/models"
COMPLETIONS_ROUTE = "/v1/chat/completions"
CHAT_ID = "fixture-research-chat"
DEADLINE_TEXT = "The deadline is April 7, 2034."
NEUTRAL_SENTENCE = "The fictitious harbor stayed open. "
OPEN_TEXT = NEUTRAL_SENTENCE * (guardrail.LAG_CHARS // len(NEUTRAL_SENTENCE) + 1)
# Place the violation in the window's tail so the prefix is released before the final judgment.
TRIPPING_TAIL = OPEN_TEXT[:guardrail.LAG_CHARS - len(DEADLINE_TEXT) - 1] + " " + DEADLINE_TEXT
REPAIR_HELD = "The fictitious violet harbor ledger was sealed"
REPAIR_SUPPORTED = "The fictitious clerk filed the record"
REPAIR_REWRITE = "The fictitious panel checked the register"
UNSUPPORTED_CHARGE = "The fictitious harbor charge was $619."
REPAIR_ONE_LINE = "Rewriting 1 sentence Legal could not confirm"
REPAIR_TWO_LINE = "Rewriting 2 sentences Legal could not confirm"

type OpinionRow = tuple[
    str, str | None, str, date, bool, str | None, str, list[str], int, str | None, bool | None, bool | None, list[str | None] | None,
]
type RecordFake = tuple[MagicMock, AsyncMock]


class RecordRoute:
    """A record connection bound to a fake by its first statement.

    One app serves concurrent turns, so a connection's order says nothing of which read opened it.
    """

    def __init__(self, generation: RecordFake, matters: RecordFake, reads: Mapping[str, Callable[[], RecordFake]]) -> None:
        self._generation = generation
        self._matters = matters
        self._reads = reads
        self._bound: RecordFake | None = None

    def cursor(self) -> "RecordRoute":
        return self

    async def __aenter__(self) -> "RecordRoute":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, query: str, *params: object) -> None:
        if self._bound is None:
            read = self._reads.get(query)
            if params == ((MATTERS_COLLECTION,),):
                self._bound = self._matters
            else:
                self._bound = self._generation if read is None else read()
        await self._bound[1].execute(query, *params)

    async def fetchall(self) -> object:
        assert self._bound is not None
        return await self._bound[1].fetchall()

    async def close(self) -> None:
        await (self._bound or self._generation)[0].close()


async def scrape_metrics(client: httpx.AsyncClient) -> dict[str, float]:
    response = await client.get("/metrics")
    response.raise_for_status()
    samples: dict[str, float] = {}
    for line in response.text.splitlines():
        if line and not line.startswith("#"):
            series, value = line.rsplit(maxsplit=1)
            samples[series] = float(value)
    return samples


async def never_wakes(_seconds: float) -> None:
    """Stand in for the lag probe's sleep, so no real wake moves M35 between scrapes."""

    await asyncio.Future[None]()


def inline_extraction() -> AsyncMock:
    """Run the real extraction on the event loop, so every turn reads the counting clock in one order.

    Off its thread the extraction's two clock reads and the record pin's interleave as the thread is
    scheduled, which moves the timings two turns compare whole.
    """

    return AsyncMock(side_effect=lambda message, adapter: objects._extract_message(message, adapter))


def sse(data: str) -> bytes:
    return f"data: {data}\n\n".encode()


def composed_event_text(event: Mapping[str, object]) -> str:
    return events.compose_inline(event["text"], event["sentences"])


def placed_citation(
    bare_text: str, offset: int, *, before: str = " ", form: events.CitationForm = "full",
    text: str | None = None, unpinciteable_line: str | None = None, full_bare_text: str | None = None,
) -> events.CitationPayload:
    return {
        "offset": offset, "passage": 1, "before": before, "text": f"{bare_text} [1]" if text is None else text,
        "form": form, "bare_text": bare_text, "unpinciteable_line": unpinciteable_line,
        "pages": None, "pincite": "unavailable" if unpinciteable_line is not None else "none",
        "full_bare_text": bare_text if full_bare_text is None else full_bare_text,
    }


def with_finishing_delta(capture: bytes, *, suffix: str = "", usage: dict[str, object] | None = None) -> bytes:
    *opening, finishing, done = EventReassembler().feed(capture)
    envelope = json.loads(finishing)
    choice, = envelope["choices"]
    assert done == DONE_EVENT and choice["finish_reason"] is not None
    if suffix:
        delta = choice["delta"]
        delta["content"] = (delta.get("content") or "") + suffix
    if usage is not None:
        envelope["usage"] = usage
    return b"".join(sse(item) for item in (*opening, json.dumps(envelope), done))


def completion(stream: httpx.AsyncByteStream, *, status: int = 200, content_type: str = "text/event-stream") -> httpx.Response:
    return httpx.Response(status, headers={"content-type": content_type}, stream=stream)


def planner_completion(**changes: object) -> dict[str, Any]:
    envelope = turn_fixture("plan-completion.json")
    choice, = envelope["choices"]
    document = json.loads(choice["message"]["content"])
    choice["message"]["content"] = json.dumps({**document, **changes})
    return envelope


def later_copy_fixture_id(name: str) -> str:
    return sha256(f"Fictitious later-copy test chunk {name}".encode()).hexdigest()


def is_plan_request(request: httpx.Request) -> bool:
    if request.url.path != COMPLETIONS_ROUTE:
        return False
    return json.loads(request.content).get("response_format", {}).get("json_schema", {}).get("name") == "query_plan"


def repair_response(*rewrites: str) -> httpx.Response:
    """Build a scripted repair completion in the engine's non-streamed format."""

    reply = turn_fixture("repair-completion.json")
    reply["choices"][0]["message"]["content"] = json.dumps({
        "rewrites": [{"position": position, "text": text} for position, text in enumerate(rewrites, 1)],
    })
    return httpx.Response(200, json=reply)


def dropped_repair(sent: int) -> httpx.Response:
    """Return a scripted completion that drops every prompted sentence."""

    return repair_response(*([""] * sent))


def expected_hold_checks(*, held: int = 0, repaired: int = 0, removed: int = 0) -> dict[str, dict[str, int]]:
    """Build the check totals for fixtures whose held sentences fail tag resolution."""

    checks = {check.id: {"held": 0, "repaired": 0, "removed": 0} for check in CHECKS}
    checks["tag_resolution"] = {"held": held, "repaired": repaired, "removed": removed}
    return checks


def _reporter_finder(reporter: str) -> CitationFinder:
    def find(text: str) -> tuple[FoundCitation, ...]:
        if reporter not in text:
            return ()
        return (replace(finding_at(text, reporter, "full"), reporter_cite=reporter),)

    return find


def _user_history(texts: Sequence[str]) -> list[dict[str, str]]:
    return [{"role": "user", "text": text} for text in texts]


def _caption_plan_reply(name: str) -> httpx.Response:
    return httpx.Response(200, json=planner_completion(case_names=[name]))


def session_reply(token: str) -> httpx.Response:
    return httpx.Response(
        200, json={"id": USER_ID, "role": "user", "token": token},
        headers={"Set-Cookie": f"token={token}; Path=/; HttpOnly; SameSite=Strict"},
    )


class WaitingStream(FixtureStream):
    """Hold an open engine response with a checkpoint in its close."""

    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.waiting = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body
        self.waiting.set()
        await asyncio.Future()

    async def aclose(self) -> None:
        await asyncio.sleep(0)
        await super().aclose()


def checked_log_fields(record: logging.LogRecord) -> dict[str, object]:
    """Return the record's fields a turn's text could reach, without logging's own counters."""
    fields = {key: field for key, field in vars(record).items() if key not in LOG_FRAMEWORK_FIELDS}
    task_name = fields.get("taskName")
    if isinstance(task_name, str) and ASYNCIO_TASK_NAME.fullmatch(task_name):
        del fields["taskName"]
    # A float argument is a measured duration whose formatted text the message check reads; its full
    # repr reaches a page label's digits by chance (run 51132363766), while text arguments stay checked.
    args = fields.get("args")
    if isinstance(args, tuple):
        fields["args"] = tuple(arg for arg in args if type(arg) is not float)
    return fields


class CheckedLogFields(unittest.TestCase):
    def test_an_unnamed_tasks_counter_is_dropped_and_a_named_task_is_checked(self) -> None:
        """A page label's digits match no asyncio counter, and text in a task's name still fails the check."""
        label = "81249"

        async def record_in(name: str | None) -> logging.LogRecord:
            async def make() -> logging.LogRecord:
                return logging.getLogger("gideon.turn").makeRecord("gideon.turn", logging.INFO, __file__, 1, "line", (), None)

            return await asyncio.create_task(make(), name=name)

        counted = asyncio.run(record_in(f"Task-{label}"))
        self.assertEqual(counted.taskName, f"Task-{label}")
        self.assertNotIn(label, repr(checked_log_fields(counted)))
        for name in (f"turn {label}", f"Task-{label} {MESSAGE}"):
            with self.subTest(name=name):
                self.assertIn(label, repr(checked_log_fields(asyncio.run(record_in(name)))))

    def test_a_float_arguments_digits_are_dropped_and_a_text_argument_is_checked(self) -> None:
        """An access line's elapsed seconds can hold a page label's digits; a label in a text or int argument still fails."""
        label = "81249"
        logger = logging.getLogger("gideon.api.request")

        def record(*args: object) -> logging.LogRecord:
            return logger.makeRecord(logger.name, logging.INFO, __file__, 1, "%s %s %s %.3fs%s", args, None)

        timed = record("POST", "/turn", 200, 0.08124900000000013, "")
        self.assertEqual(timed.getMessage(), "POST /turn 200 0.081s")
        self.assertIn(label, repr(timed.args))
        self.assertNotIn(label, repr(checked_log_fields(timed)))
        self.assertIn("'/turn', 200", repr(checked_log_fields(timed)))
        for args in (("POST", f"/turn {label}", 200, 0.5, ""), ("POST", "/turn", int(label), 0.5, "")):
            with self.subTest(args=args):
                self.assertIn(label, repr(checked_log_fields(record(*args))))


class TurnEndpointFixture(unittest.TestCase):
    def setUp(self) -> None:
        listing = turn_fixture("embed-listing.json")
        self.embedding = turn_fixture("embedding.json")
        self.embedding_batch = turn_fixture("embedding-batch.json")
        self.numbered_legs: bool | None = None
        dense = turn_fixture("dense-grouped.json")
        controlling = turn_fixture("controlling-grouped.json")
        lexical = turn_fixture("lexical-collapsed.json")
        self.lexical_hits = lexical["hits"]["hits"]
        self.groups = dense["result"]["groups"]
        self.controlling_groups = controlling["result"]["groups"]
        self.generation = self.lexical_hits[0]["_index"]
        self.lockfile, embedding_space = self.generation.split("__")[1:]
        self.dense_path = f"/collections/{self.generation}/points/query/groups"
        self.scroll_path = f"/collections/{self.generation}/points/scroll"
        self.lexical_path = f"/{self.generation}/_search"
        self.msearch_path = f"/{self.generation}/_msearch"
        self.mget_path = f"/{self.generation}/_mget"
        self.matters_generation = matters_generation_name(embedding_space)
        self.matters_record = record_with_rows([(self.matters_generation, MATTERS_COLLECTION, embedding_space, [], None)])
        self.ready = ReadyRecord()
        self.bind_record = record_with_rows(())
        self.matter_dense_path = f"/collections/{self.matters_generation}/points/query"
        self.matter_lexical_path = f"/{self.matters_generation}/_search"
        passage_docs = turn_fixture("passages-mget.json")["docs"]
        self.passage_doc = passage_docs[0]
        self.canonical_passages: dict[tuple[str, str], str] = {
            (source["doc_id"], source["section_id"]): source["text"]
            for doc in passage_docs if doc["found"] for source in (doc["_source"],)
        }
        self.canonical_documents: dict[str, str] = turn_fixture("canonical-documents.json")
        self.page_rows: dict[tuple[str, str], tuple[tuple[str, int, int, str], ...]] = {}
        self.document_pages: dict[tuple[str, str], tuple[int, int | None]] = {}
        self.opinion_name = "Fictitious Moonbell v. Cobalt Harbor"
        self.opinion_court = "ca11"
        self.opinion_date = date(2099, 3, 4)
        self.opinion_cluster_id = 99001
        self.opinion_cluster_ids: dict[str, int] = {}
        self.opinion_docket: str | None = None
        self.opinion_precedential = "published"
        self.opinion_cites: tuple[str, ...] = ()
        self.opinion_authors: dict[str, str | None] = {}
        self.opinion_en_banc: bool | None = None
        self.opinion_date_contradicted: bool | None = None
        self.opinion_family_names: list[str | None] | None = None
        self.sibling_rows: Sequence[tuple[str, int, str | None, str, list[str], int | None, list[str | None] | None]] = ()
        self.opinion_cursor: AsyncMock
        self.case_name_records: dict[str, str | None] | Exception = {}
        self.canonical_cursor: AsyncMock
        self.matter_rows: list[dict[str, Any]] = []
        self.upload_rows: list[CanonicalRow] = []
        self.upload_names: list[tuple[str, str | None]] = []
        self.upload_file_type: str | None = None
        self.upload_properties: list[tuple[str, str | None, str | None]] = []
        self.upload_anchors: list[tuple[object, ...]] = []
        self.upload_assertions: dict[str, Sequence[tuple[object, ...]]] = {}
        self.held_case_rows: Sequence[tuple[str, int, str]] | Exception = ()
        self.upload_cursor: AsyncMock
        self.bound = record_with_rows(())
        self.section_rows: Sequence[tuple[
            str, str | None, str, str | None, str | None, str | None, str | None, str | None, str | None,
        ]] = [
            (passage_docs[2]["_source"]["section_id"], None, "row", None, None, None, None, None, None),
        ]
        treatment = turn_fixture("cluster-treatment.json")
        self.treatment_pipeline: str = treatment["pipeline"]
        self.treatment_pattern_set: str | None = treatment["pattern_set"]
        self.treatment_counts: dict[int, int] = dict(treatment["citing_counts"])
        self.treatment_rows: Sequence[tuple[object, ...]] | Exception = ()
        self.treatment_findings: Sequence[tuple[object, ...]] = ()
        self.treatment_opinions: dict[str, tuple[str, str | None, str, date, bool, bool | None, list[str | None] | None]] = {}
        self.treatment_actor_opinions: dict[int, tuple[int, str | None, str, date, bool, bool | None, list[str | None] | None]] = {}
        self.snapshot_volume_rows: Sequence[tuple[str, Decimal]] | Exception = ()
        self.snapshot_volume_release: asyncio.Event | None = None
        self.later_copy_targets: dict[str, tuple[str, str]] = {}
        self.prior_rows: Sequence[tuple[str, int, bool]] | Exception | None = ()
        self.parent_rows: dict[tuple[str, str], object] = {}
        self.case_rows: object = []
        self.carried_docs: dict[str, dict[str, Any]] = {}
        self.generator_listing = turn_fixture("generator-listing.json")
        self.capture = (FIXTURES / "generator-thinking-off.sse").read_bytes()
        self.generator_stream = FixtureStream(self.capture)
        self.listing_reply: object = self.generator_listing
        self.default_plan_reply = turn_fixture("plan-completion.json")
        self.plan_reply: httpx.Response | Exception | None = None
        self.completions: list[httpx.Response | Exception] = [
            completion(self.generator_stream, content_type="text/event-stream; charset=utf-8"),
        ]
        self.upstream_replies: dict[str, object] = {
            MODELS_ROUTE: listing,
            "/v1/embeddings": self.embedding,
            self.dense_path: dense,
            "controlling": controlling,
            self.lexical_path: lexical,
            self.scroll_path: {"status": "ok", "result": {"points": [{"id": self.groups[0]["hits"][0]["id"]}]}},
            "lexical_count": {**lexical, "hits": {"total": {"value": 1, "relation": "gte"}, "hits": []}},
        }
        self.requests: dict[str, httpx.Request] = {}
        self.engine_requests: list[httpx.Request] = []
        self.frontend_requests: list[httpx.Request] = []
        self.frontend_replies: dict[str, httpx.Response | Exception] = {}
        self.rerank_transport: httpx.AsyncBaseTransport | None = None
        self.case_extractor: CaseExtractor | None = lambda _: CaseCiteExtraction((), ())
        self.citation_finder: CitationFinder | None = empty_citation_finder
        self.trips: list[guardrail.TripRow] = []
        # The lifespan still starts and cancels the probe; test_api_looplag.py holds its readings.
        self.enterContext(patch("gideon.api.app.probe_loop_lag", partial(probe_loop_lag, sleep=never_wakes)))
        self.enterContext(patch.object(guardrail.writer, "dispatch_trip_row", self.trips.append))
        self.dispatch = self.enterContext(patch.object(guardrail, "dispatch_event_row"))
        self.live_rows: tuple[LiveRow, ...] = (
            (self.generation, TURN_COLLECTION, embedding_space, [self.lockfile], FICTITIOUS_PIPELINE),
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("record", "dense", "embedder", "lexical", "audit"):
            (root / name).write_text(f"fixture-{name}-secret\n", encoding="utf-8")
        self.enterContext(patch.object(guardrail.writer, "TRIP_PASSWORD_PATH", str(root / "audit")))
        self.audit_connection = Mock(execute=AsyncMock(), close=AsyncMock())
        self.audit_connect = AsyncMock(return_value=self.audit_connection)
        record = RecordCoordinates("fixture-record", 5432, "fixture-db", "fixture-reader", root / "record")
        corpus_record = replace(record, database_name="fixture-corpus-db")
        model = listing["data"][0]
        self.settings = Settings(
            engine_url="http://fixture-engine/v1", engine_api_key="fixture-engine-key", api_key="fixture-api-key",
            port=8000, source_header="X-Fixture-Source", chat_header="X-Fixture-Chat", user_header="X-Fixture-User",
            eval_identity="eval@example.invalid", instruction="Fictitious General instruction.",
            model_id="fixture-general", engine_model=self.generator_listing["data"][0]["id"],
            record=record, corpus_record=corpus_record,
            cas_root=root / "cas", qdrant_url="http://fixture-qdrant:7001", qdrant_key_file=root / "dense",
            embed_url="http://fixture-embedding:7002", embed_key_file=root / "embedder",
            opensearch_url="http://fixture-opensearch:7003", opensearch_user="fixture-turn-reader",
            opensearch_password_file=root / "lexical", embed_model=model["id"], embed_repository=model["root"],
            embed_space=embedding_space, embed_dimensions=len(self.embedding["data"][0]["embedding"]),
            courts_scotus=("scotus",), courts_circuit=("ca11",), courts_districts=("alnd",), courts_states=("fx-sup-al",),
            courts_file=FIXTURES / "courts.json",
        )
        self.settings.cas_root.mkdir(mode=cas.DIRECTORY_MODE)
        self.canonical_hashes = {doc_id: self.store_canonical(text) for doc_id, text in self.canonical_documents.items()}

    def store_key(self, request: httpx.Request) -> str:
        path = request.url.path
        if path == self.matter_dense_path:
            kb, = json.loads(request.content)["filter"]["must"][0]["match"]["any"]
            return f"matter_dense:{kb}"
        if path == self.matter_lexical_path:
            body = json.loads(request.content)
            if "collapse" in body:
                return "matter_carry" if "dupe_cluster" in body["_source"] else "matter_passages"
            if "aggs" in body:
                return "matter_copies"
            kb, = body["query"]["bool"]["filter"][0]["terms"]["kb_id"]
            return f"matter_lexical:{kb}"
        # The mock keeps the dense limit fixed and allows the controlling reservation to vary.
        if path in (self.dense_path, self.dense_path.removesuffix("/groups")):
            if json.loads(request.content)["limit"] != RETRIEVAL_CONFIG["leg_limit"]:
                return "controlling"
            kind = "dense"
        elif path == self.lexical_path:
            if json.loads(request.content).get("size") == 0:
                return "lexical_count"
            kind = "lexical"
        elif path == self.mget_path and any("court" in doc["_source"] for doc in json.loads(request.content)["docs"]):
            return "carry_mget"
        elif path == self.msearch_path and json.loads(request.content.splitlines()[1]).get("collapse") == {"field": "cluster_id"}:
            return "name_candidates"
        else:
            return path
        numbered = self.numbered_legs
        if numbered is None:
            numbered = self.plan_reply is None and any(is_plan_request(sent) for sent in self.engine_requests)
        if numbered:
            index = 1 + sum(key.startswith(f"{kind}_") for key in self.requests)
            return f"{kind}_{index}"
        return path

    def matter_copies(self, body: dict[str, Any]) -> dict[str, object]:
        """Answer the copies request from the matter hits this fake already served."""
        sources: list[dict[str, Any]] = []
        for key in self.requests:
            reply: Any = self.upstream_replies.get(key) or self.upstream_replies.get(self.requests[key].url.path)
            if key == self.matter_dense_path or key.startswith(("matter_dense", "matter_lexical")):
                vector = "result" in reply
                rows = reply["result"]["points"] if vector else reply["hits"]["hits"]
                sources.extend(row["payload"] if vector else row["_source"] for row in rows)
        members: dict[tuple[str, str], dict[str, str]] = {}
        for source in sources:
            members.setdefault((source["kb_id"], source["dupe_cluster"]), {})[source["chunk_id"]] = source["doc_id"]
        seats = body["aggs"]["by_kb"]["aggs"]["clusters"]["aggs"]["seats"]["terms"]["include"]
        tenants = []
        for asked in body["query"]["bool"]["should"]:
            kb = asked["bool"]["filter"][0]["term"]["kb_id"]
            clusters = []
            for name in asked["bool"]["filter"][1]["terms"]["dupe_cluster"]:
                chunks = sorted(members.get((kb, name), {}).items())
                clusters.append({
                    "key": name, "doc_count": len(chunks),
                    "seats": {"buckets": [{"key": chunk, "doc_count": 1} for chunk, _ in chunks if chunk in seats]},
                    "members": {"hits": {"hits": [
                        {"_source": {"kb_id": kb, "dupe_cluster": name, "chunk_id": chunk, "doc_id": doc}}
                        for chunk, doc in chunks
                    ]}},
                })
            tenants.append({"key": kb, "doc_count": sum(cluster["doc_count"] for cluster in clusters),
                            "clusters": {"buckets": clusters}})
        return {"timed_out": False, "_shards": {"total": 1, "failed": 0}, "hits": {"hits": []},
                "aggregations": {"by_kb": {"buckets": tenants}}}

    def upstream(self, request: httpx.Request) -> httpx.Response:
        key = self.store_key(request)
        self.assertNotIn(key, self.requests)
        self.requests[key] = request
        if key == "carry_mget" and key not in self.upstream_replies:
            return httpx.Response(200, json={"docs": [
                self.carried_docs.get(doc["_id"], {"_id": doc["_id"], "found": False})
                for doc in json.loads(request.content)["docs"]
            ]})
        if key == "matter_copies" and key not in self.upstream_replies:
            return httpx.Response(200, json=self.matter_copies(json.loads(request.content)))
        if key == self.mget_path and key not in self.upstream_replies:
            docs = [
                {**self.passage_doc, "_index": self.generation, "_id": item["_id"]}
                for item in json.loads(request.content)["docs"]
            ]
            return httpx.Response(200, json={"docs": list(reversed(docs))})
        reply = self.upstream_replies[key if key in self.upstream_replies else request.url.path]
        if reply is self.embedding:
            texts = json.loads(request.content)["input"]
            if len(texts) > 1:
                # Keep the endpoint fake in the same fictitious space as the single-input reply.
                width = self.settings.embed_dimensions
                reply = {
                    **self.embedding_batch,
                    "data": [
                        {**item, "embedding": item["embedding"][:width]}
                        for item in self.embedding_batch["data"][:len(texts)]
                    ],
                }
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    def engine_upstream(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.engine_requests.append(request)
        reply: object
        if is_plan_request(request):
            reply = self.default_plan_reply if self.plan_reply is None else self.plan_reply
        elif path == COMPLETIONS_ROUTE:
            attempt = sum(sent.url.path == COMPLETIONS_ROUTE and not is_plan_request(sent) for sent in self.engine_requests)
            reply = self.completions[attempt - 1]
        else:
            self.assertEqual(path, MODELS_ROUTE)
            reply = self.listing_reply
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    def engine_paths(self) -> list[str]:
        return [request.url.path for request in self.engine_requests]

    def answer_requests(self) -> list[httpx.Request]:
        return [
            request for request in self.engine_requests
            if request.url.path != COMPLETIONS_ROUTE or json.loads(request.content)["stream"] is True
        ]

    def frontend_upstream(self, request: httpx.Request) -> httpx.Response:
        self.frontend_requests.append(request)
        self.assertEqual(request.method, "GET")
        reply = self.frontend_replies.get(request.url.path)
        if reply is None:
            self.fail("Unexpected frontend request.")
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def opinion_rows(self, doc_ids: Sequence[str]) -> Sequence[OpinionRow]:
        return [
            (doc_id, self.opinion_name, self.opinion_court, self.opinion_date, False,
             self.opinion_docket, self.opinion_precedential, list(self.opinion_cites),
             self.opinion_cluster_ids.get(doc_id, cluster_id), self.opinion_authors.get(doc_id),
             self.opinion_en_banc, self.opinion_date_contradicted, self.opinion_family_names)
            for cluster_id, doc_id in enumerate(doc_ids, self.opinion_cluster_id)
        ]

    async def later_copy_rows(self, chunk_ids: Sequence[str]) -> Sequence[tuple[str, str, str]]:
        return [
            (chunk_id, *self.later_copy_targets[chunk_id])
            for chunk_id in chunk_ids if chunk_id in self.later_copy_targets
        ]

    async def parent_reply(self, chat_id: str, parent_id: str) -> object:
        reply = self.parent_rows.get((chat_id, parent_id), [])
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def cases_reply(self) -> object:
        if isinstance(self.case_rows, Exception):
            raise self.case_rows
        return self.case_rows

    def store_canonical(self, text: str) -> str:
        name = cas.put(RealHost(), text.encode("utf-8"), root=self.settings.cas_root)
        if not isinstance(name, str):
            self.fail(f"Could not write the fixture's canonical text. {name.problem}")
        return name

    def set_first_passage_text(self, text: str) -> None:
        source = self.passage_doc["_source"]
        doc_id = source["doc_id"]
        source["text"] = text
        self.canonical_passages[doc_id, source["section_id"]] = text
        document = self.canonical_documents[doc_id] + "\n\n" + text
        self.canonical_documents[doc_id] = document
        self.canonical_hashes[doc_id] = self.store_canonical(document)

    async def canonical_rows(self, chunk_ids: Sequence[str]) -> Sequence[CanonicalRow]:
        reply = self.upstream_replies.get(self.mget_path)
        sources = (
            {doc["_id"]: doc["_source"] for doc in reply["docs"] if doc["found"]}
            if isinstance(reply, dict) else dict.fromkeys(chunk_ids, self.passage_doc["_source"])
        )
        sources.update({identifier: doc["_source"] for identifier, doc in self.carried_docs.items() if doc.get("found")})
        by_document: dict[str, list[tuple[str, str]]] = {}
        for chunk_id in chunk_ids:
            source = sources[chunk_id]
            doc_id = source["doc_id"]
            text = self.canonical_passages.get((doc_id, source["section_id"]), source["text"])
            by_document.setdefault(doc_id, []).append((chunk_id, text))

        rows = []
        for doc_id, chunks in by_document.items():
            if doc_id in self.canonical_documents:
                document = self.canonical_documents[doc_id]
                digest = self.canonical_hashes[doc_id]
            else:
                # Tests with invented candidates supply passages for their own documents.
                document = "\n\n".join(("A fictitious opinion.", *(text for _, text in chunks)))
                digest = self.store_canonical(document)
            for chunk_id, text in chunks:
                start = document.index(text)
                content_hash = sha256(text.encode("utf-8")).hexdigest()
                rows.append((chunk_id, doc_id, start, start + len(text), content_hash, digest, FICTITIOUS_PIPELINE))
        return rows

    def app(self, settings: Settings, rows: Sequence[LiveRow] | None = None) -> Starlette:
        self.requests.clear()
        self.engine_requests.clear()
        self.frontend_requests.clear()
        self.trips.clear()
        self.dispatch.reset_mock()
        self.audit_connection.reset_mock()
        self.audit_connect.reset_mock()
        self.clock = count()
        self.connection, self.cursor = record_with_rows(self.live_rows if rows is None else rows)
        self.treatment_cursor: AsyncMock | None = None
        self.corpus_queries: list[str] = []
        self.held_case_reads: list[tuple[Any, ...]] = []
        self.snapshot_volume_reads: list[tuple[Any, ...]] = []
        self.later_copy_reads: list[tuple[str, list[str]]] = []
        self.case_name_reads: list[list[str]] = []
        self.prior_reads: list[tuple[list[str], list[str], list[str]]] = []
        self.parent_reads: list[tuple[str, str]] = []
        self.case_reads: list[tuple[Any, ...]] = []
        self.parent_connections: list[RecordFake] = []

        def connect_record(*, dbname: str, **_: object) -> object:
            if dbname == settings.record.database_name:
                return RecordRoute((self.connection, self.cursor), self.matters_record, {
                    BEGIN: self.ready.snapshot,
                    attachments._BIND_SQL: lambda: self.bind_record,
                    CHUNKS_QUERY: upload_record,
                    NAMES_QUERY: lambda: self.bound,
                    risk._PIPELINE_SQL: treatment_record,
                    latercopy._LATER_COPIES_SQL: later_copy_record,
                    carry._PARENT_SQL: parent_record,
                })
            self.assertEqual(dbname, settings.corpus_record.database_name)
            return corpus_record()

        def later_copy_record() -> RecordFake:
            connection, cursor = record_with_rows(())

            async def execute(_query: str, params: tuple[str, list[str]]) -> None:
                self.later_copy_reads.append(params)
                cursor.fetchall.return_value = await self.later_copy_rows(params[1])

            cursor.execute.side_effect = execute
            return connection, cursor

        def parent_record() -> RecordFake:
            connection, cursor = record_with_rows(())
            self.parent_connections.append((connection, cursor))

            async def execute(_query: str, params: tuple[str, str]) -> None:
                self.parent_reads.append(params)
                cursor.fetchall.return_value = await self.parent_reply(*params)

            cursor.execute.side_effect = execute
            return connection, cursor

        def treatment_record() -> tuple[MagicMock, AsyncMock]:
            connection, cursor = record_with_rows(())
            self.treatment_cursor = cursor

            async def execute_treatment(query: str, params: tuple[str] | tuple[str, list[int]]) -> None:
                self.assertEqual(params[0], self.generation)
                if query == risk._PIPELINE_SQL:
                    cursor.fetchall.return_value = [(self.treatment_pipeline,)]
                elif query == risk._PATTERN_SET_SQL:
                    recorded = self.treatment_pattern_set is not None
                    cursor.fetchall.return_value = [
                        (recorded, self.treatment_pattern_set, True if recorded else None, None),
                    ]
                else:
                    self.assertEqual(query, risk._TREATMENT_SQL)
                    assert len(params) == 2
                    if isinstance(self.treatment_rows, Exception):
                        raise self.treatment_rows
                    cursor.fetchall.return_value = [row for row in self.treatment_rows if row[0] in params[1]]

            cursor.execute.side_effect = execute_treatment
            return connection, cursor

        def upload_record() -> RecordFake:
            connection, cursor = record_with_rows(())
            self.upload_cursor = cursor

            async def execute(query: str, params: tuple[list[str], ...]) -> None:
                if query == CHUNKS_QUERY:
                    cursor.fetchall.return_value = [row for row in self.upload_rows if row[0] in params[0]]
                elif query == NAMES_QUERY:
                    cursor.fetchall.return_value = self.upload_names
                elif query == FILE_TYPES_QUERY:
                    cursor.fetchall.return_value = [(doc_id, self.upload_file_type) for doc_id in params[0]]
                elif query == PROPERTIES_QUERY:
                    cursor.fetchall.return_value = self.upload_properties
                elif query == ASSERTED_QUERY:
                    if self.upload_assertions:
                        cursor.fetchall.return_value = [
                            row for kb in params[0] for row in self.upload_assertions.get(kb, ()) if row[0] in params[1]
                        ]
                    else:
                        cursor.fetchall.return_value = [(chunk, "read", None, None, None, None, None) for chunk in params[1]]
                else:
                    self.assertEqual(query, canonical._MATTER_ANCHORS_SQL)
                    cursor.fetchall.return_value = self.upload_anchors

            cursor.execute.side_effect = execute
            return connection, cursor

        def corpus_record() -> MagicMock:
            connection, cursor = record_with_rows(())
            chunks: Sequence[CanonicalRow] = ()

            async def execute_record_read(query: str, params: tuple[Any, ...]) -> None:
                nonlocal chunks
                self.corpus_queries.append(query)
                if query == citedcases._CASES_SQL:
                    self.case_reads.append(params)
                    cursor.fetchall.return_value = await self.cases_reply()
                elif query == heldcases._HELD_CASES_SQL:
                    self.held_case_reads.append(params)
                    if isinstance(self.held_case_rows, Exception):
                        raise self.held_case_rows
                    cursor.fetchall.return_value = self.held_case_rows
                elif query == _SECTIONS_SQL:
                    cursor.fetchall.return_value = self.section_rows
                elif query == _SIBLINGS_SQL:
                    cursor.fetchall.return_value = [row for row in self.sibling_rows if row[0] in params[1]]
                elif query == casenameread._CASE_NAMES_SQL:
                    self.case_name_reads.append(params[0])
                    if isinstance(self.case_name_records, Exception):
                        raise self.case_name_records
                    cursor.fetchall.return_value = [
                        (doc_id, self.case_name_records[doc_id]) for doc_id in params[0] if doc_id in self.case_name_records
                    ]
                elif query == citationprior._COUNTS_SQL:
                    self.prior_reads.append(params)
                    if self.prior_rows is None:
                        await asyncio.Future[None]()
                    if isinstance(self.prior_rows, Exception):
                        raise self.prior_rows
                    cursor.fetchall.return_value = self.prior_rows
                elif query == risk._COUNTS_SQL:
                    cursor.fetchall.return_value = [
                        (cluster, self.treatment_counts[cluster]) for cluster in params[1]
                        if cluster in self.treatment_counts
                    ]
                elif query == risk._FINDINGS_SQL:
                    cursor.fetchall.return_value = [row for row in self.treatment_findings if row[0] in params[1]]
                elif query == risk._SOURCES_SQL:
                    cursor.fetchall.return_value = [
                        self.treatment_opinions[doc_id] for doc_id in params[0] if doc_id in self.treatment_opinions
                    ]
                elif query == risk._ACTORS_SQL:
                    cursor.fetchall.return_value = [
                        self.treatment_actor_opinions[cluster] for cluster in params[0]
                        if cluster in self.treatment_actor_opinions
                    ]
                elif query == CHUNKS_QUERY:
                    self.canonical_cursor = cursor
                    chunks = await self.canonical_rows(params[0])
                    cursor.fetchall.return_value = chunks
                elif query == PAGE_ROWS_QUERY:
                    cursor.fetchall.return_value = [
                        (chunk_id, label, start, end, scheme)
                        for chunk_id, doc_id, chunk_start, chunk_end, _, _, pipeline in chunks
                        for label, start, end, scheme in self.page_rows.get((doc_id, pipeline), ())
                        if start < chunk_end and chunk_start < end
                    ]
                elif query == DOCUMENT_PAGES_QUERY:
                    documents = dict.fromkeys((row[1], row[-1]) for row in chunks)
                    cursor.fetchall.return_value = [
                        (*key, *self.document_pages[key]) for key in documents if key in self.document_pages
                    ]
                elif "unnest(o.reporter_cites)" in query:
                    self.snapshot_volume_reads.append(params)
                    if self.snapshot_volume_release is not None:
                        await self.snapshot_volume_release.wait()
                    if isinstance(self.snapshot_volume_rows, Exception):
                        raise self.snapshot_volume_rows
                    cursor.fetchall.return_value = self.snapshot_volume_rows
                else:
                    self.assertIn("FROM public.opinions ", query)
                    self.opinion_cursor = cursor
                    cursor.fetchall.return_value = await self.opinion_rows(params[0])

            cursor.execute.side_effect = execute_record_read
            return connection

        self.connect = AsyncMock(side_effect=connect_record)
        return create_app(
            settings, transport=httpx.MockTransport(self.engine_upstream), embed_transport=httpx.MockTransport(self.upstream),
            qdrant_transport=httpx.MockTransport(self.upstream), opensearch_transport=httpx.MockTransport(self.upstream),
            rerank_transport=self.rerank_transport, frontend_transport=httpx.MockTransport(self.frontend_upstream),
            record_connect=self.connect, audit_connect=self.audit_connect,
            case_extractor=self.case_extractor, citation_finder=self.citation_finder, turn_clock=self.clock.__next__,
        )

    def headers(self, settings: Settings, *, eval_caller: bool = True) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {settings.api_key}",
            settings.source_header: settings.eval_identity if eval_caller else "reader@example.invalid",
            settings.chat_header: CHAT_ID,
        }

    def request(
        self, *, settings: Settings | None = None, rows: Sequence[LiveRow] | None = None,
        payload: dict[str, object] | bytes | None = None, eval_caller: bool = True, chat_id: str | None = CHAT_ID,
        on_send: Callable[[Message], None] | None = None, private_values: tuple[str, ...] = (), scrape: bool = False,
        numbered_legs: bool | None = None, answer_values: tuple[str, ...] = (),
    ) -> httpx.Response:
        configuration = self.settings if settings is None else settings
        self.numbered_legs = numbered_legs
        app = self.app(configuration, rows)

        async def observe(scope: Scope, receive: Receive, send: Send) -> None:
            async def send_observed(message: Message) -> None:
                if on_send is not None and scope["path"] == "/turn":
                    on_send(message)
                await send(message)

            await app(scope, receive, send_observed)

        async def run() -> httpx.Response:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=observe), base_url="http://fixture-api",
            ) as client:
                headers = self.headers(configuration, eval_caller=eval_caller)
                if chat_id is None:
                    del headers[configuration.chat_header]
                else:
                    headers[configuration.chat_header] = chat_id
                if scrape:
                    self.metrics_before = await scrape_metrics(client)
                if isinstance(payload, bytes):
                    response = await client.post("/turn", content=payload, headers=headers)
                else:
                    response = await client.post("/turn", json=RETRIEVE if payload is None else payload, headers=headers)
                if scrape:
                    self.metrics_after = await scrape_metrics(client)
                clients: endpoint.TurnClients = app.state.turn_clients
                self.frontend_cookies = tuple(clients.frontend.cookies.jar)
                return response

        with self.assertLogs(level="DEBUG") as captured:
            response = asyncio.run(run())
        self.request_logs = captured.records
        self.turn_logs = [record for record in captured.records if record.name == "gideon.turn"]
        for value in (MESSAGE, *private_values):
            self.assertFalse(value in response.text, "Private text appeared in the reply.")
        for value in (MESSAGE, *private_values, *answer_values):
            for record in captured.records:
                self.assertFalse(value in record.getMessage(), "Private text appeared in a log message.")
                self.assertFalse(value in repr(checked_log_fields(record)), "Private text appeared in a log record.")
            for dispatched in self.dispatch.call_args_list:
                self.assertFalse(value in repr(dispatched.args), "Private text appeared in the turn row.")
        return response

    def assert_refused(
        self, response: httpx.Response, status: int, state: str, word: str | None = None, *, pinned: bool | None = False,
        incident_error: str | None = None,
    ) -> None:
        self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(response.headers["content-type"], "application/json")
        body = response.json()
        self.assertEqual(set(body), {"error"})
        self.assertEqual((body["error"]["code"], body["error"]["param"]), (state, word))
        if incident_error is None:
            line, = self.turn_logs
        else:
            line, error = self.turn_logs
            self.assertEqual(line.levelno, logging.WARNING)
            self.assertEqual((error.levelno, error.getMessage()), (logging.ERROR, incident_error))
            self.assertIsNone(error.exc_info)
        self.assertIn(f"state={state}", line.getMessage())
        self.assertIn(f"word={word or '-'}", line.getMessage())
        generations = ("-", self.generation) if pinned is None else (self.generation if pinned else "-",)
        self.assertIn(line.getMessage().partition(" generation=")[2].partition(" ")[0], generations)
        self.assertIsNone(line.exc_info)

    def audit_row(self) -> dict[str, Any]:
        self.audit_connect.assert_awaited_once()
        self.audit_connection.close.assert_awaited_once()
        partition, insert = self.audit_connection.execute.await_args_list
        query, values = insert.args
        self.assertTrue(query.startswith(f"INSERT INTO {auditlog.AUDIT_LOG_TABLE} "))
        row = dict(zip(auditlog.AUDIT_LOG_COLUMNS, values, strict=True))
        self.assertEqual(partition.args, (f"SELECT {auditlog.AUDIT_LOG_PARTITION_FUNCTION}(%s)", (row["at"],)))
        self.assertIsInstance(row["detail"], Jsonb)
        row["detail"] = row["detail"].obj
        self.assertNotIn(MESSAGE, repr(row))
        return row

    def turn_row(self) -> dict[str, Any]:
        self.dispatch.assert_called_once()
        self.assertNotIn(MESSAGE, repr(self.dispatch.call_args.args))
        _, _, columns, values = self.dispatch.call_args.args
        return dict(zip(columns, values, strict=True))

    def assert_research_audit(self, turn: dict[str, Any], *, sent_count: int = 0) -> dict[str, Any]:
        row = self.audit_row()
        self.assertEqual((row["kind"], row["chat_id"], row["release"]), (
            turnaudit.TURN_KIND, turn["chat_id"], turn["product_version"],
        ))
        evidence = json.loads(turn["evidence"]) if turn["evidence"] is not None else []
        report = json.loads(turn["gate_report"]) if turn["gate_report"] is not None else None
        gate_counts = None
        if report is not None:
            gate_counts = {
                "citation_format": report["citation_format"], **report["tag_resolution"],
                **report["hold"]["sentences"],
            }
        self.assertGreaterEqual(len(evidence), sent_count)
        self.assertEqual(row["detail"], {
            "result": "allowed",
            "claim": turn["source"],
            "branch": LEGAL_BRANCH,
            "route": "retrieve" if turn["stop_after"] == "retrieve" else "answer",
            "outcome": turn["outcome"],
            "failure_state": turn["failure_state"],
            "message_id": turn["message_id"],
            "plan_mode": turn["plan_mode"],
            "corpus_lockfiles": json.loads(turn["corpus_lockfiles"]) if turn["corpus_lockfiles"] is not None else None,
            "returned": [{key: hit[key] for key in ("chunk_id", "doc_id")} for hit in evidence[:sent_count]],
            "support_level": turn["support_level"],
            "gate_counts": gate_counts,
            "latency_ms": json.loads(turn["timings_ms"])["total"],
        })
        return row

    def assert_failed_row(self, state: str, word: str | None = None, *, sent_count: int = 0) -> dict[str, Any]:
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["failure_state"], row["failure_word"]), ("failed", state, word))
        self.assert_research_audit(row, sent_count=sent_count)
        return row

    def retrieve_session(self) -> ASGISession:
        return ASGISession(
            self.app(self.settings), "POST", "/turn", json.dumps(RETRIEVE).encode(), self.headers(self.settings), "2.4",
        )

    def read_events(
        self, response: httpx.Response, *, passage_sources: dict[str, dict[str, Any]] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"].split(";")[0], "text/event-stream")
        frames = response.content.split(b"\n\n")
        self.assertEqual(frames.pop(), b"")
        emitted = []
        for frame in frames:
            kind, data = frame.split(b"\n")
            self.assertTrue(kind.startswith(b"event: ") and data.startswith(b"data: "))
            emitted.append((kind.removeprefix(b"event: ").decode(), json.loads(data.removeprefix(b"data: "))))
        self.assert_passage_chips(emitted, sources=passage_sources)
        for name, body in emitted:
            if name == "phase":
                self.assertIsInstance(body["line"], str)
                self.assertTrue(body["line"])
        return emitted

    def assert_passage_chips(
        self, emitted: list[tuple[str, dict[str, Any]]], *, sources: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        hits = retrieval["final_set"]
        passages = [data for kind, data in emitted if kind == "passage"]
        self.assertEqual(len(passages), len(hits))
        if not passages:
            return
        evidence = json.loads(self.turn_row()["evidence"])
        self.assertEqual(evidence, [
            {**hit, "authority_tier": shown["authority_tier"]}
            for hit, shown in zip(hits, evidence, strict=True)
        ])
        if sources is None:
            mget = self.upstream_replies.get(self.mget_path)
            sources = {doc["_id"]: doc["_source"] for doc in mget["docs"]} if isinstance(mget, dict) else {}
            sources.update({row["_source"]["chunk_id"]: row["_source"] for row in self.matter_rows})
        for data, hit in zip(passages, evidence, strict=True):
            source = sources.get(hit["chunk_id"], self.passage_doc["_source"])
            name = data["name"]
            rendered = data["citation"]
            self.assertIsInstance(name, str)
            self.assertIsInstance(rendered, str)
            marker = f"[{hit['number']}]"
            self.assertTrue(name.endswith(marker))
            self.assertTrue(rendered.endswith(marker))
            risk_state, risk_parenthetical = data["risk_state"], data["risk_parenthetical"]
            self.assertIn(risk_state, (None, "negative", "caution"))
            if risk_state is None:
                self.assertIsNone(risk_parenthetical)
            else:
                self.assertIsInstance(risk_parenthetical, str)
                self.assertIn(risk_parenthetical, rendered)
            badges, bare_citation = data["badges"], data["bare_citation"]
            attribution = data["attribution"]
            self.assertIsInstance(attribution, str)
            self.assertTrue(attribution)
            self.assertIsInstance(badges, list)
            self.assertTrue(all(key in citation.BADGE_KEYS for key in badges))
            self.assertIsInstance(bare_citation, str)
            writing_label = data["writing_label"]
            if writing_label is not None:
                self.assertIsInstance(writing_label, str)
                self.assertTrue(writing_label)
                self.assertIn(writing_label, bare_citation)
            treatment_panel = data["treatment_panel"]
            if treatment_panel is not None:
                self.assertEqual(set(treatment_panel), {"heading", "paragraphs"})
                self.assertIsInstance(treatment_panel["heading"], str)
                self.assertIsInstance(treatment_panel["paragraphs"], list)
            case, writing = (data["payload"][field] for field in ("case", "writing"))
            for key in (case, writing):
                self.assertIsInstance(key, str)
                self.assertTrue(key)
            if hit["seat"] == "frozen":
                self.assertEqual(case, hit["doc_id"])
            payload = {**hit, "section_type": source["section_type"], "case": case, "writing": writing}
            asserted_citations = data["asserted_citations"]
            if hit["authority_tier"] != "matter":
                self.assertIsNone(asserted_citations)
            if hit["authority_tier"] == "matter":
                file_type, facts = data["payload"]["file_type"], data["payload"]["source_facts"]
                self.assertIn(file_type, (None, *matterfacts.FILE_TYPES))
                self.assertIsInstance(facts, list)
                self.assertEqual(facts, [key for key in matterfacts.SOURCE_FACTS if key in facts])
                created, author = next(
                    ((day, name) for doc, day, name in self.upload_properties if doc == hit["doc_id"]), (None, None),
                )
                payload |= {"file_type": file_type, "source_facts": facts, "file_created": created, "file_author": author}
            expected = {
                "number": hit["number"], "chunk_id": hit["chunk_id"], "pool_rank": hit["pool_rank"],
                "name": name, "citation": rendered, "document": source["text"],
                "attribution": attribution,
                "risk_state": risk_state, "risk_parenthetical": risk_parenthetical,
                "badges": badges, "bare_citation": bare_citation,
                "writing_label": writing_label,
                "treatment_panel": treatment_panel,
                "opinion_path": events.opinion_path(hit["chunk_id"], payload),
                "asserted_citations": asserted_citations,
                "payload": payload,
            }
            self.assertEqual(list(data), list(expected))
            self.assertEqual(data, expected)

    def prompt_hit(self, hit: dict[str, Any], source: dict[str, Any]) -> EvidenceHit:
        court = turn_fixture("courts.json")["courts"][self.opinion_court]["name"]
        return EvidenceHit(
            hit["number"], self.opinion_name, court, self.opinion_date.year, hit["authority_tier"],
            source["section_type"], source["text"],
        )

    def legal_request_messages(self) -> list[dict[str, str]]:
        _, request = self.answer_requests()
        self.assertEqual(request.url.path, COMPLETIONS_ROUTE)
        return json.loads(request.content)["messages"]


    def empty_retrieval_legs(self) -> None:
        for path, fixture in ((self.dense_path, "dense-grouped.json"), ("controlling", "controlling-grouped.json")):
            reply = turn_fixture(fixture)
            reply["result"]["groups"] = []
            self.upstream_replies[path] = reply
        lexical_reply = turn_fixture("lexical-collapsed.json")
        lexical_reply["hits"].update({"hits": [], "total": {"value": 0, "relation": "eq"}, "max_score": None})
        self.upstream_replies[self.lexical_path] = lexical_reply


    def lexical_candidates(self, chunk_ids: Sequence[str]) -> None:
        self.empty_retrieval_legs()
        lexical_reply = turn_fixture("lexical-collapsed.json")
        template = lexical_reply["hits"]["hits"][-1]
        lexical_reply["hits"]["hits"] = [
            {**template, "_id": chunk_id, "_source": {**template["_source"], "dupe_cluster": chunk_id},
             "fields": {"dupe_cluster": [chunk_id]}}
            for chunk_id in chunk_ids
        ]
        lexical_reply["hits"]["total"]["value"] = len(chunk_ids)
        self.upstream_replies[self.lexical_path] = lexical_reply


    def pincite_turn_fixture(self) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        fixture = turn_fixture("pincite-turn.json")
        majority, _, dissent, _ = turn_fixture("passages-mget.json")["docs"]
        self.lexical_candidates((majority["_id"], dissent["_id"]))
        self.upstream_replies[self.mget_path] = {"docs": [{**doc, "_index": self.generation} for doc in (majority, dissent)]}
        document = (majority["_source"]["doc_id"], FICTITIOUS_PIPELINE)
        self.page_rows[document] = tuple(tuple(row) for row in fixture["page_rows"])
        self.document_pages[document] = tuple(fixture["document_pages"])
        self.opinion_cites = tuple(fixture["reporter_cites"])
        return fixture, majority, dissent


    def matter_payload(self, first: str, *others: str) -> dict[str, Any]:
        """Grant the named bases and return the shared top chunk on a one-seat deal."""
        token = "fixture.session.retrieve-matter"
        ids = [first, *others]
        self.frontend_replies = {SESSION_ROUTE: session_reply(token)}
        self.matter_points: dict[str, list[dict[str, Any]]] = {}
        self.matter_hits: dict[str, list[dict[str, Any]]] = {}
        for kb in ids:
            self.frontend_replies[KNOWLEDGE_ROUTE + kb] = httpx.Response(200, json={"id": kb})
            dense = turn_fixture("matter-dense.json")
            lexical = turn_fixture("matter-lexical.json")
            points, hits = dense["result"]["points"], lexical["hits"]["hits"]
            for point in points:
                point["payload"]["kb_id"] = kb
            for hit in hits:
                hit["_source"]["kb_id"] = kb
            self.matter_points[kb] = points
            self.matter_hits[kb] = hits
            self.upstream_replies[f"matter_dense:{kb}"] = dense
            self.upstream_replies[f"matter_lexical:{kb}"] = lexical

        # The one chunk returned by both legs has the highest reciprocal-rank sum.
        shared, = (
            {point["payload"]["chunk_id"] for point in self.matter_points[first]}
            & {hit["_source"]["chunk_id"] for hit in self.matter_hits[first]}
        )
        passages = turn_fixture("matter-passages.json")
        self.matter_rows = passages["hits"]["hits"]
        self.matter_rows[:] = [row for row in self.matter_rows if row["_source"]["chunk_id"] == shared]
        self.matter_rows[0]["_source"]["kb_id"] = first
        self.upstream_replies["matter_passages"] = passages
        return {
            **RETRIEVE, "session_token": token, "kb_ids": ids, "overrides": {"reservations.matter": 1},
        }

    def store_upload(self, source: dict[str, Any], *, named: bool) -> None:
        root = self.settings.cas_root.with_name("uploads")
        root.mkdir(mode=cas.DIRECTORY_MODE)
        self.settings = replace(self.settings, upload_store_root=root)
        raw = source["text"].encode("utf-8")
        digest = cas.put(RealHost(), raw, root=root)
        assert isinstance(digest, str)
        self.upload_rows = [(
            source["chunk_id"], source["doc_id"], 0, len(source["text"]), sha256(raw).hexdigest(), digest, FICTITIOUS_PIPELINE,
        )]
        self.upload_names = [(source["doc_id"], "Fixture [private] | Ledger.xlsx" if named else None)]

    def assert_answer_row(self, emitted: list[tuple[str, dict[str, Any]]], end: str) -> dict[str, Any]:
        kind, body = emitted[-1]
        self.assertEqual((kind, body["end"]), ("answer", end))
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["trip_family"]), (end, body.get("family")))
        self.assertEqual(json.loads(row["timings_ms"]), body["timings_ms"])
        self.assert_research_audit(row, sent_count=sum(kind == "passage" for kind, _ in emitted))
        return row

    def retrieval(self, emitted: Sequence[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
        detail, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        return detail

    def full_matter(
        self, *, only: bool, named: bool = True, kb: str = KB_ID, text: str | None = None,
    ) -> dict[str, Any]:
        """Keep the upload's bytes exclusively under the tenant store root."""
        fields = self.matter_payload(kb)
        del fields["stop_after"]
        fields["overrides"].update({
            "final_k": 1 if only else 2, "final_reserved_controlling": 0, "final_reserved_matter": 1,
        })
        if not only:
            self.lexical_candidates((self.passage_doc["_id"],))
            self.upstream_replies[self.mget_path] = {"docs": [self.passage_doc]}
        source = self.matter_rows[0]["_source"]
        if text is not None:
            source["text"] = text
        root = self.settings.cas_root.with_name("uploads")
        root.mkdir(mode=cas.DIRECTORY_MODE)
        self.settings = replace(self.settings, upload_store_root=root)
        raw = source["text"].encode("utf-8")
        digest = cas.put(RealHost(), raw, root=root)
        assert isinstance(digest, str)
        self.upload_rows = [(
            source["chunk_id"], source["doc_id"], 0, len(source["text"]), sha256(raw).hexdigest(), digest, FICTITIOUS_PIPELINE,
        )]
        self.upload_names = [(source["doc_id"], "Fixture [private] | Ledger.xlsx" if named else None)]
        draft = "The passage is relevant. [SRC:1]"
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        return fields


class TurnEndpoint(TurnEndpointFixture):
    def name_candidates(self, forms: Sequence[Sequence[tuple[int, str | None]]]) -> None:
        template = turn_fixture("names-msearch.json")["responses"][-1]
        self.case_name_records = {
            f"fixture-candidate-{case_id}": name for candidates in forms for case_id, name in candidates
        }
        self.upstream_replies["name_candidates"] = {"responses": [
            {**template, "hits": {"hits": [
                {"_source": {"doc_id": f"fixture-candidate-{case_id}"}, "fields": {"cluster_id": [case_id]}}
                for case_id, _ in candidates
            ]}} for candidates in forms
        ]}

    def test_case_name_search_with_plan_off_adds_a_caption_and_the_release_runs_it(self) -> None:
        name = "Velquill v. Dusklark"
        message = f"review {name}."
        case_id = 101001
        self.name_candidates((((case_id, name),),))
        item = turn_fixture("objects-msearch.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [item]}
        off = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "off"}},
                           private_values=(name, message))
        self.assertEqual(off.status_code, 200)
        self.assertNotIn("name_candidates", self.requests)
        self.assertEqual(self.case_name_reads, [])
        self.assertEqual(off.json()["provenance"]["case_names"]["state"], "off")

        response = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "on"}},
                                private_values=(name, message))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.engine_requests, [])
        self.assertEqual(self.case_name_reads, [[f"fixture-candidate-{case_id}"]])
        self.assertEqual(self.requests["name_candidates"].url.path, self.msearch_path)
        self.assertEqual(self.requests["name_candidates"].headers["authorization"], self.requests[self.msearch_path].headers["authorization"])
        _, search = map(json.loads, self.requests[self.msearch_path].content.splitlines())
        self.assertEqual(search["query"]["bool"]["filter"], [{"term": {"cluster_id": case_id}}])
        body = response.json()
        provenance = body["provenance"]
        start = message.index(name)
        hits = [hit["_id"] for hit in item["hits"]["hits"]]
        self.assertEqual(provenance["plan_mode"], "off")
        self.assertEqual(provenance["objects"], [{
            "index": 0, "type": "caption", "start": start, "end": start + len(name),
            "pattern_id": casenames.CASE_NAME_PATTERN_ID, "fields": ["cluster_id"], "leg": 0,
            "searched": True, "hits": {"matched": len(hits)}, "seats": len(hits), "final_seats": len(hits),
            "out_of_corpus": False,
        }])
        self.assertEqual(provenance["case_names"], {
            "state": "ran", "names_read": 1, "forms_sent": 1, "candidates_read": 1, "names_searched": 1,
            "no_case": 0, "too_many": 0, "past_bound": 0, "scope_moved": False,
            "rows": [{"occurrences": [{"start": start, "end": start + len(name), "object_index": 0}],
                      "outcome": "searched", "candidates": 1, "matched": 1, "form": None, "case_ids": [case_id]}],
        })
        self.assertEqual([hit["chunk_id"] for hit in body["final_set"] if hit["seat"] == "pin"], hits)
        self.assertEqual(json.loads(self.turn_row()["provenance"])["case_names"], provenance["case_names"])
        self.assertNotIn("case_name_search", body["timings_ms"])
        on_requests = {key: (request.method, request.url, request.content) for key, request in self.requests.items()}

        release = self.request(payload={**RETRIEVE, "message": message}, private_values=(name, message))
        self.assertEqual(release.status_code, 200)
        self.assertEqual(release.content, response.content)
        self.assertEqual({key: (request.method, request.url, request.content) for key, request in self.requests.items()}, on_requests)

    def test_case_name_search_prefers_matching_longer_form_and_falls_back_to_shorter(self) -> None:
        name = "Velquill v. Dusklark"
        longer = f"In {name}"
        message = f"{longer}, what was decided?"
        case_id = 101001
        item = turn_fixture("objects-msearch.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [item]}
        for recorded, typed, word in ((longer, longer, "longer"), (name, name, "shorter")):
            with self.subTest(form=word):
                self.name_candidates((((case_id, recorded),), ((case_id, recorded),)))
                response = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "on"}},
                                        private_values=(message, name, longer))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.case_name_reads, [[f"fixture-candidate-{case_id}"]])
                reported = response.json()["provenance"]
                detail = reported["case_names"]
                self.assertEqual((detail["forms_sent"], detail["candidates_read"]), (2, 1))
                row, = detail["rows"]
                start = message.index(typed)
                self.assertEqual(row, {"occurrences": [{"start": start, "end": start + len(typed), "object_index": 0}],
                                      "outcome": "searched", "candidates": 1, "matched": 1, "form": word, "case_ids": [case_id]})
                obj, = reported["objects"]
                self.assertEqual((obj["start"], obj["end"]), (start, start + len(typed)))

    def test_case_name_search_deduplicates_forms_and_replaces_planned_captions(self) -> None:
        name = "Velquill v. Dusklark"
        repeated = "VELQUILL v.\tDUSKLARK"
        message = f"review {name}; compare {repeated}."
        case_id = 101001
        self.name_candidates((((case_id, name),),))
        self.plan_reply = _caption_plan_reply(name)
        item = turn_fixture("objects-msearch.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [item]}
        response = self.request(payload={**RETRIEVE, "message": message, "overrides": {
            "query_plan": "on", "case_name_search": "on",
        }}, private_values=(message, name, repeated), numbered_legs=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.case_name_reads, [[f"fixture-candidate-{case_id}"]])
        self.assertEqual(len(self.requests["name_candidates"].content.splitlines()), 2)
        self.assertEqual(len(self.requests[self.msearch_path].content.splitlines()), 2)
        reported = response.json()["provenance"]
        run = reported["case_names"]
        self.assertEqual((run["names_read"], run["forms_sent"], run["names_searched"]), (1, 1, 1))
        self.assertEqual(run["rows"][0]["occurrences"], [
            {"start": message.index(typed), "end": message.index(typed) + len(typed), "object_index": index}
            for index, typed in enumerate((name, repeated))
        ])
        self.assertEqual([(obj["pattern_id"], obj["leg"]) for obj in reported["objects"]],
                         [(casenames.CASE_NAME_PATTERN_ID, 0)] * 2)

    def test_case_name_search_full_longer_form_stands_and_is_never_read_from_the_record(self) -> None:
        name = "Velquill v. Dusklark"
        message = f"In {name}, what was decided?"
        bound = objectleg.CASE_NAME_MAX_CANDIDATES + 1
        shorter_id = 101001
        self.name_candidates((tuple((201001 + offset, name) for offset in range(bound)), ((shorter_id, name),)))
        response = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "on"}},
                                private_values=(name, message))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.case_name_reads, [[f"fixture-candidate-{shorter_id}"]])
        reported = response.json()["provenance"]
        run = reported["case_names"]
        self.assertEqual((run["forms_sent"], run["candidates_read"], run["past_bound"]), (2, 1, 1))
        self.assertEqual(run["rows"], [{
            "occurrences": [{"start": 0, "end": len(f"In {name}"), "object_index": None}],
            "outcome": "past_bound", "candidates": bound, "matched": 0, "form": "longer", "case_ids": [],
        }])
        self.assertEqual(reported["objects"], [])
        self.assertNotIn(self.msearch_path, self.requests)

    def test_case_name_search_seats_each_matched_case_before_any_second_pin(self) -> None:
        name = "Velquill v. Dusklark"
        message = f"review {name}."
        case_ids = tuple(101001 + offset for offset in range(casenames.CASE_NAME_MAX_CASES))
        self.name_candidates((tuple((case_id, name) for case_id in case_ids),))
        self.empty_retrieval_legs()
        item = turn_fixture("objects-msearch.json")["responses"][0]
        template = item["hits"]["hits"][0]
        responses, docs = [], []
        best_ids = []
        scores: dict[str, float] = {}
        for index, case_id in enumerate(case_ids):
            hits = []
            for rank in (1, 2):
                chunk_id = later_copy_fixture_id(f"name case {case_id} pin {rank}")
                if rank == 1:
                    best_ids.append(chunk_id)
                hits.append({**template, "_id": chunk_id, "_source": {**template["_source"], "dupe_cluster": chunk_id}})
                text = f"Fictitious case {index} passage {rank}."
                scores[text] = 1 - (2 * index + rank) / (2 * len(case_ids) + 1)
                docs.append({**self.passage_doc, "_id": chunk_id, "_source": {
                    **self.passage_doc["_source"], "doc_id": f"fixture-candidate-{case_id}", "text": text,
                    "section_id": f"fixture-section-{case_id}-{rank}",
                }})
            responses.append({**item, "hits": {**item["hits"], "hits": hits}})
        self.upstream_replies[self.msearch_path] = {"responses": responses}
        self.upstream_replies[self.mget_path] = {"docs": docs}

        def score(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": scores[text]}
                for index, text in enumerate(json.loads(request.content)["documents"])
            ]})

        response = self.request(settings=self.reranker_settings(score), payload={
            **RETRIEVE, "message": message, "overrides": {"case_name_search": "on", "final_reserved_exact_object": len(case_ids)},
        }, private_values=(name, message))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        by_pool_rank = sorted(body["pool"], key=lambda entry: entry["pool_rank"])
        self.assertEqual([entry["chunk_id"] for entry in by_pool_rank[:len(case_ids)]], best_ids)
        self.assertEqual([hit["chunk_id"] for hit in body["final_set"] if hit["seat"] == "pin"], best_ids)
        self.assertEqual(body["provenance"]["objects"][0]["final_seats"], len(case_ids))
        self.assertEqual(body["provenance"]["case_names"]["rows"][0]["case_ids"], list(case_ids))

    def test_case_name_search_rejected_names_keep_the_off_evidence_prompt_notices_and_cap(self) -> None:
        name = "Velquill v. Dusklark"
        message = f"review {name}."
        answer = "The fictitious harbor stayed open."
        snapshots = []
        baseline_retrieval_ms = 0.0
        for enabled, candidates, outcome in (
            (False, (), None),
            (True, tuple((101001 + offset, name) for offset in range(casenames.CASE_NAME_MAX_CASES + 1)), "too_many"),
            (True, (), "no_case"),
            (True, ((101001, "Velquill v. Frostplume"),), "no_case"),
        ):
            with self.subTest(enabled=enabled, outcome=outcome, candidates=len(candidates)):
                self.name_candidates((candidates,))
                self.completions = [completion(FixtureStream(sse(payload({"content": answer}, finish_reason="stop"))))]
                response = self.request(payload={"message": message, "overrides": {"case_name_search": "on" if enabled else "off"}},
                                        private_values=(name, message))
                emitted = self.read_events(response)
                phase, = (data for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
                retrieval = phase["retrieval"]
                detail = retrieval["provenance"]
                run = detail["case_names"]
                if enabled:
                    self.assertEqual(run["rows"][0]["outcome"], outcome)
                    self.assertEqual(run["rows"][0]["candidates"], len(candidates))
                    self.assertEqual(run["names_searched"], 0)
                    self.assertEqual(self.case_name_reads, [[f"fixture-candidate-{case_id}" for case_id, _ in candidates]] if candidates else [])
                    self.assertEqual(retrieval["timings_ms"]["retrieval"], baseline_retrieval_ms + 1000 * (1 + bool(candidates)))
                else:
                    self.assertEqual(run["state"], "off")
                    baseline_retrieval_ms = retrieval["timings_ms"]["retrieval"]
                self.assertEqual(detail["objects"], [])
                stores = {key: request.content for key, request in self.requests.items() if key != "name_candidates"}
                snapshots.append((retrieval["pool"], retrieval["final_set"], {key: value for key, value in detail.items() if key != "case_names"},
                                  self.legal_request_messages(), phase["line"], emitted[-1][1]["parts"], stores))
                self.assertEqual(snapshots[-1], snapshots[0])

    def test_case_name_search_scope_move_discards_the_matches(self) -> None:
        name = "Velquill v. Dusklark"
        other = f"{turn_fixture('courts.json')['courts']['ca11']['name']} v. Frostplume"
        message = f"review {name}; compare {other}."
        self.name_candidates((((101001, name),), ()))
        off = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "off"}},
                           private_values=(name, other, message))
        self.assertEqual(off.status_code, 200)
        off_requests = {key: request.content for key, request in self.requests.items()}
        response = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "on"}},
                                private_values=(name, other, message))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        run = body["provenance"]["case_names"]
        self.assertTrue(run["scope_moved"])
        self.assertEqual([row["outcome"] for row in run["rows"]], ["scope_moved", "no_case"])
        self.assertEqual(run["names_searched"], 0)
        self.assertTrue(all(row["case_ids"] == [] and row["occurrences"][0]["object_index"] is None for row in run["rows"]))
        self.assertEqual(body["provenance"]["filters"], off.json()["provenance"]["filters"])
        self.assertEqual(body["final_set"], off.json()["final_set"])
        self.assertEqual({key: request.content for key, request in self.requests.items() if key != "name_candidates"}, off_requests)
        for line in self.requests["name_candidates"].content.splitlines()[1::2]:
            self.assertEqual(len(json.loads(line)["query"]["bool"]["filter"]), 1)

    def test_case_name_search_matching_nothing_never_reads_as_a_scope_move(self) -> None:
        other = f"{turn_fixture('courts.json')['courts']['ca11']['name']} v. Frostplume"
        message = f"compare {other}."
        self.name_candidates(((),))
        off = self.request(payload={**RETRIEVE, "message": message}, private_values=(other, message))
        response = self.request(payload={**RETRIEVE, "message": message, "overrides": {"case_name_search": "on"}},
                                private_values=(other, message))
        self.assertEqual(response.status_code, 200)
        run = response.json()["provenance"]["case_names"]
        self.assertFalse(run["scope_moved"])
        self.assertEqual([row["outcome"] for row in run["rows"]], ["no_case"])
        self.assertEqual(response.json()["provenance"]["filters"], off.json()["provenance"]["filters"])
        self.assertEqual(response.json()["final_set"], off.json()["final_set"])

    def test_case_name_search_failures_refuse_under_objects(self) -> None:
        name = "Velquill v. Dusklark"
        message = f"review {name}."
        payload = {**RETRIEVE, "message": message, "overrides": {"case_name_search": "on"}}
        for failure, state, status, named in (
            ("candidates", State.STORE_UNAVAILABLE, 503, False),
            ("generation", State.GENERATION_NOT_READABLE, 409, True),
            ("record", State.RECORD_UNAVAILABLE, 503, False),
        ):
            with self.subTest(failure=failure):
                self.name_candidates((((101001, name),),))
                if failure == "record":
                    self.case_name_records = OperationalError("Fictitious record failure")
                else:
                    self.upstream_replies["name_candidates"] = httpx.Response(404 if named else 503)
                response = self.request(payload={**payload, **({"generation": self.generation} if named else {})},
                                        private_values=(name, message))
                self.assert_refused(response, status, state, "objects", pinned=True)
                self.assert_failed_row(state, "objects")
                self.assertEqual(self.case_name_reads, [["fixture-candidate-101001"]] if failure == "record" else [])
                self.assertNotIn(self.msearch_path, self.requests)

    def test_case_name_search_with_no_eligible_names_sends_no_candidate_request(self) -> None:
        response = self.request(payload={**RETRIEVE, "overrides": {"case_name_search": "on"}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["provenance"]["case_names"]["state"], "none_read")
        self.assertNotIn("name_candidates", self.requests)
        self.assertEqual(self.case_name_reads, [])

    def later_copy_fixture_ids(self) -> set[str]:
        return {
            group["hits"][0]["payload"]["chunk_id"] for group in (*self.groups, *self.controlling_groups)
        } | {hit["_id"] for hit in self.lexical_hits}

    def searched_fixture_corpus(
        self, lockfiles: Sequence[str], *, court_ids: Sequence[str] | None = None,
    ) -> SearchedCorpus:
        fixture = turn_fixture("courts.json")
        pins = [fixture["lockfiles"][label] for label in lockfiles]
        installed = {court_id for pin in pins for court_id in pin["courts"]}
        if court_ids is not None:
            installed.intersection_update(court_ids)
        names = tuple(
            fixture["courts"][court_id]["name"]
            for court_id in ("scotus", "ca8", "ca11", "alnd", "fx-sup-al")
            if court_id in installed
        )
        earliest = min(pin["case_law_date"] for pin in pins)
        return SearchedCorpus(names, earliest)

    def expected_scope_notice(self, court_name: str) -> str:
        supreme, circuit = self.searched_fixture_corpus((self.lockfile,)).court_names
        return (
            f"The court you named, {court_name}, is outside GIDEON's corpus. "
            "Legal does not answer a question about that court from other courts' case law.\n\n"
            f"GIDEON holds: {supreme} and {circuit}, case law as of December 31, 2098.\n\n"
            "To search what GIDEON holds, ask the question again without naming a court."
        )

    def assert_answer_close(
        self, answer: Mapping[str, Any], text: str, *,
        lockfiles: Sequence[str] | None = None, court_ids: Sequence[str] | None = None,
        checked_text: bool = True, support_level: str = "ok", refusal: str | None = None,
        closing_sentence: Literal["scope", "every_instance"] | None = None,
        statutes: notice.StatuteFacts | None = None,
    ) -> None:
        labels = lockfiles or (self.lockfile,)
        corpus = self.searched_fixture_corpus(labels, court_ids=court_ids)
        cited_text = any(span["shown"] == "sentence" and span["citations"] for span in answer["sentences"])
        carries_notes = checked_text and (cited_text or closing_sentence is not None)
        closing = notice.closing_block(
            corpus, labels, checked_text=checked_text, cited_text=cited_text,
            support_level=support_level, closing_sentence=closing_sentence, statutes=statutes,
        )
        kinds = ["reach"] if closing else []
        if carries_notes:
            if statutes is not None:
                kinds.append("statutes")
            kinds.append("footer")
            if support_level == "thin":
                kinds.insert(0, "thin_support")
        paragraphs = closing.split("\n\n") if closing else []
        parts = [
            {"kind": kind, "text": paragraph} for kind, paragraph in zip(kinds, paragraphs, strict=True)
        ]
        self.assertEqual(composed_event_text(answer), text)
        if refusal is not None:
            parts.insert(0, {"kind": "refusal", "text": refusal})
            text += (guardrail.REFUSAL_SEPARATOR if text.strip() else "") + refusal
        self.assertEqual([part for part in answer["parts"] if part["kind"] not in ("cut_short", "removals")], parts)
        self.assertEqual(
            events.compose_reply(answer["text"], answer["sentences"], answer["parts"]),
            f"{text}\n\n{closing}" if closing else text,
        )

    def assert_statutes_not_recorded(self, row: Mapping[str, Any], facts: notice.StatuteFacts) -> None:
        record = {
            key: json.loads(value) if key in turnlog._JSON_COLUMNS and value is not None else value
            for key, value in row.items()
        }
        self.assertNotIn("statutes", repr(record))
        for section in facts.sections:
            self.assertNotIn(f"{section.title} U.S.C. § {section.section}", repr(record))
            self.assertNotIn(f"/us/usc/t{section.title}/s{section.section}", repr(record))

    def assert_history_counts(
        self, retrieval: dict[str, Any], row: dict[str, Any], expected: dict[str, int | None],
    ) -> None:
        self.assertEqual(retrieval["provenance"]["history"], expected)
        self.assertEqual(json.loads(row["provenance"])["history"], expected)

    def assert_turn_metrics(
        self, row: dict[str, Any], readings: Sequence[tuple[str, tuple[float, ...], float]],
    ) -> None:
        source = f'source="{row["source"]}"'
        outcome = row["outcome"]
        state = row["failure_state"] or ""
        expected = self.metrics_before.copy()
        expected[f'{measures.TURNS_METRIC}{{{source},outcome="{outcome}",state="{state}"}}'] += 1
        for metric, edges, milliseconds in readings:
            seconds = milliseconds / 1000
            expected[f"{metric}_count{{{source}}}"] += 1
            expected[f"{metric}_sum{{{source}}}"] += seconds
            expected[f'{metric}_bucket{{{source},le="+Inf"}}'] += 1
            for edge in edges:
                if seconds <= edge:
                    expected[f'{metric}_bucket{{{source},le="{edge}"}}'] += 1
        self.assertEqual(self.metrics_after, expected)

    def test_retrieve_measures_match_the_row_with_rerank_on_and_off(self) -> None:
        def score(request: httpx.Request) -> httpx.Response:
            documents = json.loads(request.content)["documents"]
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": 0.5} for index, _ in enumerate(documents)
            ]})

        self.rerank_transport = httpx.MockTransport(score)
        key_file = self.settings.embed_key_file.with_name("reranker")
        key_file.write_text("fictitious-turn-rerank-key", encoding="utf-8")
        settings = replace(self.settings, rerank_url="http://fixture-reranker", rerank_key_file=key_file)
        for stage in ("on", "off"):
            with self.subTest(stage=stage):
                payload = {**RETRIEVE, "overrides": {"rerank.stage2": stage}}
                response = self.request(settings=settings, payload=payload, scrape=True)
                self.assertEqual(response.status_code, 200, response.text)
                row = self.turn_row()
                self.assertEqual(row["outcome"], "reply")
                timings = json.loads(row["timings_ms"])
                self.assertEqual(timings, response.json()["timings_ms"])

                readings: list[tuple[str, tuple[float, ...], float]] = [
                    (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
                ]
                if stage == "on":
                    readings.append((measures.THROUGH_RERANK_METRIC, measures.THROUGH_RERANK_BUCKETS, timings["total"]))
                self.assert_turn_metrics(row, readings)

    def test_plan_override_records_the_valid_plan_in_the_reply_and_row(self) -> None:
        fixture = turn_fixture("query-plan.json")
        reply = (FIXTURES / "plan-completion.json").read_bytes()
        envelope = json.loads(reply)
        document = json.loads(envelope["choices"][0]["message"]["content"])
        stream = FixtureStream(reply)
        self.plan_reply = completion(stream, content_type="application/json")
        payload = {
            **RETRIEVE, "message": fixture["message"], "history": _user_history(fixture["history"]),
        }
        baseline = self.request(payload={**payload, "overrides": {"query_plan": "off"}})
        self.assertEqual(baseline.status_code, 200, baseline.text)
        self.assertEqual(self.engine_requests, [])

        response = self.request(payload={**payload, "overrides": {"query_plan": "on"}}, numbered_legs=True)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
        request, = self.engine_requests
        self.assertEqual(json.loads(request.content), {
            **fixture["request"], "model": self.settings.engine_model, "priority": EVAL_PRIORITY,
        })
        self.assertTrue(stream.closed)
        body = response.json()
        off = baseline.json()
        indices = range(1, len(document["sub_queries"]) + 1)
        self.assertEqual(body["pool"], [
            {
                **entry,
                "score": entry["score"] * len(indices),
                "leg_ranks": {
                    f"{kind}_{index}": rank for kind, rank in entry["leg_ranks"].items() for index in indices
                },
            }
            for entry in off["pool"]
        ])
        self.assertEqual(body["final_set"], off["final_set"])
        row = self.turn_row()
        self.assertEqual((body["provenance"]["plan_mode"], row["plan_mode"]), ("on", "on"))
        self.assert_research_audit(row, sent_count=len(body["final_set"]))
        expected = {
            "version": fixture["version"],
            "intent": document["intent"],
            "sub_queries": len(document["sub_queries"]),
            "longest_sub_query_chars": max(map(len, document["sub_queries"])),
            "completion_tokens": envelope["usage"]["completion_tokens"],
            "case_names": len(document["case_names"]),
            "case_names_dropped": 0,
            "history_messages": len(fixture["history"]),
            "fallback": None,
            "fallback_detail": None,
        }
        self.assertEqual(body["provenance"]["plan"], expected)
        self.assertEqual(json.loads(row["provenance"])["plan"], expected)
        self.assertEqual(body["provenance"]["sub_queries"], [{"source": "plan", "index": index} for index in indices])
        self.assertGreater(body["timings_ms"]["plan"], 0)
        self.assertEqual(json.loads(row["timings_ms"])["plan"], body["timings_ms"]["plan"])

    def test_message_legs_vote_beside_scoped_planned_legs(self) -> None:
        message = "Does the fictitious moonbell rule apply in the Eleventh Circuit?"
        queries = ["Fictitious moonbell notice for harbor closures", message]
        self.plan_reply = httpx.Response(200, json=planner_completion(sub_queries=queries, case_names=[]))
        overrides = {"query_plan": "on", "query_plan.message_legs": "on"}
        response = self.request(payload={**RETRIEVE, "message": message, "overrides": overrides}, numbered_legs=True)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
        texts = [message, *queries]
        self.assertEqual(json.loads(self.requests["/v1/embeddings"].content), {
            "model": self.settings.embed_model, "dimensions": self.settings.embed_dimensions,
            "input": [INSTRUCTED_FORM.format(task=RETRIEVAL_INSTRUCTION, query=text) for text in texts],
        })
        courts = sorted({*self.settings.courts_scotus, *self.settings.courts_circuit, *self.settings.courts_districts})
        # The fake numbers requests in arrival order, including the message.
        for index, text in enumerate(texts, start=1):
            with self.subTest(index=index):
                dense = json.loads(self.requests[f"dense_{index}"].content)
                self.assertEqual(dense["query"], self.embedding_batch["data"][index - 1]["embedding"][:self.settings.embed_dimensions])
                self.assertEqual(dense["limit"], RETRIEVAL_CONFIG["leg_limit"])
                self.assertEqual(dense["filter"], {"must": [{"key": "court", "match": {"any": courts}}]})
                self.assertEqual(dense["params"], {"quantization": {
                    "rescore": True, "oversampling": RETRIEVAL_CONFIG["dense.oversampling"],
                }})
                lexical = json.loads(self.requests[f"lexical_{index}"].content)
                self.assertEqual(lexical["query"], {"match": {"text": text}})
                self.assertEqual(lexical["size"], RETRIEVAL_CONFIG["leg_limit"])
                self.assertEqual(lexical["post_filter"], {"terms": {"court": courts}})

        body = response.json()
        indices = range(1, len(queries) + 1)
        legs = {"dense", "lexical"}
        legs.update(f"{kind}_{index}" for kind in ("dense", "lexical") for index in indices)
        self.assertEqual(set(body["provenance"]["legs"]), {*legs, "controlling", "objects"})
        self.assertEqual(body["provenance"]["sub_queries"], [
            {"source": "message"}, *({"source": "plan", "index": index} for index in indices),
        ])
        shared = next(entry for entry in body["pool"] if entry["chunk_id"] == self.lexical_hits[0]["_id"])
        self.assertEqual(shared["leg_ranks"], dict.fromkeys(legs, 1))
        config = effective_config(overrides, reranker=False)
        assert not isinstance(config, OverrideRefusal)
        self.assertEqual(self.turn_row()["retrieval_config_hash"], turn_hash(config))

    def test_message_legs_require_planning_before_retrieval(self) -> None:
        key = "query_plan.message_legs"
        response = self.request(payload={**RETRIEVE, "overrides": {"query_plan": "off", key: "on"}})

        self.assert_refused(response, 400, "override_invalid", key)
        self.assertEqual(self.requests, {})
        self.assertEqual(self.engine_requests, [])
        self.connect.assert_not_awaited()
        self.dispatch.assert_not_called()

    def test_every_planned_route_reaches_the_reply_and_turn_row(self) -> None:
        fixture = turn_fixture("query-plan.json")
        schema = fixture["request"]["response_format"]["json_schema"]["schema"]
        payload = {
            **RETRIEVE, "message": fixture["message"], "history": _user_history(fixture["history"]),
            "overrides": {"query_plan": "on"},
        }
        for route in schema["properties"]["intent"]["enum"]:
            with self.subTest(route=route):
                self.plan_reply = httpx.Response(200, json=planner_completion(intent=route))
                response = self.request(payload=payload, numbered_legs=True)

                self.assertEqual(response.status_code, 200, response.text)
                reply = response.json()["provenance"]
                row = self.turn_row()
                self.assertEqual(row["plan_mode"], "on")
                self.assertEqual(reply["route"], route)
                self.assertEqual(json.loads(row["provenance"])["route"], route)

    def test_four_planned_queries_use_scoped_legs_and_keep_the_reserved_pool_entries(self) -> None:
        """One request embeds every query, and the cut keeps the pins and seats at the cap."""

        citation = "444 U. S. 987"  # Fictitious reporter cite.
        exact = ExactObject("case_cite", 0, len(citation), citation)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(((exact, "444 U.S. 987"),), ()))
        message = f"{citation} in the Eleventh Circuit or the First Circuit?"
        object_reply = turn_fixture("objects-msearch.json")
        held, _ = object_reply["responses"]
        self.upstream_replies[self.msearch_path] = {
            **object_reply, "responses": [held, turn_fixture("objects-msearch-empty.json")["responses"][1]],
        }
        pin, = held["hits"]["hits"]
        seats = {
            group["hits"][0]["payload"]["chunk_id"]: rank
            for rank, group in enumerate(self.controlling_groups, start=1)
        }
        cap = len(seats) + 1
        fixture = turn_fixture("query-plan.json")
        envelope = turn_fixture("plan-completion.json")
        choice, = envelope["choices"]
        document = json.loads(choice["message"]["content"])
        sub_queries = [*document["sub_queries"], "Fictitious moonbell night notice", "Fictitious harbor access rule"]
        choice["message"]["content"] = json.dumps({**document, "sub_queries": sub_queries})
        self.plan_reply = httpx.Response(200, json=envelope)

        response = self.request(payload={
            **RETRIEVE, "message": message, "history": _user_history(fixture["history"]),
            "overrides": {"query_plan": "on", "pool_cap": cap, "reservations.controlling": len(seats)},
        }, numbered_legs=True)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
        leg_names = {f"{kind}_{index}" for kind in ("dense", "lexical") for index in range(1, len(sub_queries) + 1)}
        self.assertEqual(set(self.requests), {
            MODELS_ROUTE, "/v1/embeddings", "controlling", self.msearch_path, self.mget_path, *leg_names,
        })
        self.assertEqual(json.loads(self.requests["/v1/embeddings"].content), {
            "model": self.settings.embed_model, "dimensions": self.settings.embed_dimensions,
            "input": [
                INSTRUCTED_FORM.format(task=RETRIEVAL_INSTRUCTION, query=text) for text in (message, *sub_queries)
            ],
        })
        message_vector, *query_vectors = [
            item["embedding"][:self.settings.embed_dimensions] for item in self.embedding_batch["data"]
        ]
        controlling_courts = sorted({
            *self.settings.courts_scotus, *self.settings.courts_circuit, *self.settings.courts_districts,
        })
        outside_court = self.lexical_hits[-1]["_source"]["court"]
        courts = sorted([*controlling_courts, outside_court])
        terms = {"terms": {"court": courts}}
        for index, (query, vector) in enumerate(zip(sub_queries, query_vectors, strict=True), start=1):
            with self.subTest(index=index):
                dense_body = json.loads(self.requests[f"dense_{index}"].content)
                self.assertEqual(dense_body["query"], vector)
                self.assertEqual(dense_body["filter"], {"must": [{"key": "court", "match": {"any": courts}}]})
                lexical_body = json.loads(self.requests[f"lexical_{index}"].content)
                self.assertEqual(lexical_body["query"], {"match": {"text": query}})
                self.assertEqual(lexical_body["post_filter"], terms)

        controlling = json.loads(self.requests["controlling"].content)
        self.assertEqual(controlling["query"], message_vector)
        self.assertEqual(controlling["limit"], len(seats))
        self.assertEqual(controlling["filter"], {"must": [{"key": "court", "match": {"any": controlling_courts}}]})
        searches = self.requests[self.msearch_path].content.splitlines()[1::2]
        self.assertEqual(len(searches), len(object_reply["responses"]))
        for search in searches:
            clauses = json.loads(search)["query"]["bool"]
            self.assertIn(terms, clauses["filter"])
            self.assertEqual(clauses["should"], [{"match": {"text": message}}])

        body = response.json()
        pool = body["pool"]
        self.assertEqual(len(pool), cap)
        self.assertEqual([entry["chunk_id"] for entry in pool if entry["pinned"]], [pin["_id"]])
        self.assertEqual({entry["chunk_id"]: entry["controlling_rank"] for entry in pool if entry["reserved"]}, seats)
        shared = next(entry for entry in pool if entry["chunk_id"] == self.lexical_hits[0]["_id"])
        self.assertEqual(set(shared["leg_ranks"]), leg_names)
        self.assertEqual(set(body["provenance"]["legs"]), {*leg_names, "controlling", "objects"})
        fusion = body["provenance"]["fusion"]
        self.assertGreater(fusion["cut"], 0)
        self.assertEqual((fusion["pinned_cut"], fusion["reserved_cut"]), (0, 0))

    def test_plan_fallbacks_keep_the_off_requests_pool_and_final_set(self) -> None:
        """A plan fallback sends the same single-query requests as plan off."""

        fixture = turn_fixture("query-plan.json")
        message = f"{fixture['message']} Consider fictitious statute 18 U.S.C. § 9999."
        payload = {**RETRIEVE, "message": message, "history": _user_history(fixture["history"])}
        empty_objects = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty_objects, "responses": empty_objects["responses"][:1]}
        baseline = self.request(payload={**payload, "overrides": {"query_plan": "off"}})
        self.assertEqual(baseline.status_code, 200, baseline.text)
        self.assertEqual(self.engine_requests, [])
        off = baseline.json()
        off_requests = {key: request.content for key, request in self.requests.items()}
        self.assertEqual(set(off_requests), {
            MODELS_ROUTE, "/v1/embeddings", self.dense_path, self.lexical_path,
            "controlling", self.msearch_path, self.mget_path,
        })
        self.assertEqual(set(off["provenance"]["legs"]), {"dense", "lexical", "controlling", "objects"})

        envelope = turn_fixture("plan-completion.json")
        choice, = envelope["choices"]
        document = json.loads(choice["message"]["content"])
        sentinel = "Fictitious malformed Cobalt-Moonbell reply"
        stalled = WaitingStream(json.dumps(envelope).encode()[:12])
        cases = (
            ("timeout", None, completion(stalled, content_type="application/json")),
            ("unparsable", None, httpx.Response(200, content=sentinel)),
            ("truncated", None, httpx.Response(200, json={**envelope, "choices": [{**choice, "finish_reason": "length"}]})),
            ("invalid", "keys", httpx.Response(200, json={**envelope, "choices": [{
                **choice, "message": {**choice["message"], "content": json.dumps({**document, "tools": [sentinel]})},
            }]})),
            ("unavailable", None, httpx.ConnectError(sentinel)),
            ("unavailable", None, completion(FixtureStream(b"", failure=httpx.ReadError(sentinel)))),
            ("unavailable", None, completion(FixtureStream(sentinel.encode()), status=503)),
        )
        for reason, detail, upstream in cases:
            with self.subTest(reason=reason, detail=detail, upstream=upstream):
                self.plan_reply = upstream
                deadline = patch.object(plan, "PLAN_TIMEOUT_SECONDS", 0.05) if reason == "timeout" else nullcontext()
                with deadline:
                    response = self.request(
                        payload={**payload, "overrides": {"query_plan": "on"}}, private_values=(sentinel,),
                    )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
                self.assertEqual({key: request.content for key, request in self.requests.items()}, off_requests)
                if isinstance(upstream, httpx.Response):
                    self.assertTrue(upstream.is_closed)
                body = response.json()
                for key in ("pool", "final_set"):
                    self.assertEqual(body[key], off[key])
                self.assertEqual(body["provenance"]["legs"], off["provenance"]["legs"])
                row = self.turn_row()
                expected = {
                    "version": fixture["version"], "intent": None, "sub_queries": 0, "case_names": 0,
                    "longest_sub_query_chars": 0, "completion_tokens": None,
                    "case_names_dropped": 0, "history_messages": len(fixture["history"]),
                    "fallback": reason, "fallback_detail": detail,
                }
                for provenance in (body["provenance"], json.loads(row["provenance"])):
                    self.assertEqual(provenance["plan_mode"], "fallback")
                    self.assertEqual(provenance["plan"], expected)
                self.assertEqual(row["plan_mode"], "fallback")
                self.assert_research_audit(row, sent_count=len(body["final_set"]))
                line, = self.turn_logs
                self.assertEqual(line.levelno, logging.WARNING)
                self.assertEqual(line.getMessage(), f"plan fallback reason={reason} detail={detail or '-'} generation={self.generation}")
                self.assertIsNone(line.exc_info)
        self.assertTrue(stalled.waiting.is_set())
        self.assertTrue(stalled.closed)

    def test_message_legs_on_with_a_plan_fallback_keeps_the_plan_off_requests(self) -> None:
        baseline = self.request(payload={**RETRIEVE, "overrides": {"query_plan": "off"}})
        self.assertEqual(baseline.status_code, 200, baseline.text)
        off_requests = {key: request.content for key, request in self.requests.items()}
        self.plan_reply = httpx.Response(200, content="Fictitious malformed plan")
        overrides = {"query_plan": "on", "query_plan.message_legs": "on"}
        response = self.request(payload={**RETRIEVE, "overrides": overrides})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
        self.assertEqual({key: request.content for key, request in self.requests.items()}, off_requests)
        provenance = response.json()["provenance"]
        self.assertEqual(provenance["plan_mode"], "fallback")
        self.assertEqual(provenance["sub_queries"], [{"source": "message"}])
        self.assertEqual(provenance["legs"], baseline.json()["provenance"]["legs"])

    def test_plan_receives_only_user_messages_before_stores_and_keeps_text_private(self) -> None:
        fixture = turn_fixture("query-plan.json")
        sub_query = "Fictitious Cobalt-Moonbell sub-query"
        name = "Fictitious Kestrel v. Paperwharf"
        passage = "Fictitious violet harbor passage sentinel"
        self.passage_doc["_source"]["text"] = passage
        questions = [f"Fictitious earlier question {index} about {name}." for index in range(plan.PLAN_HISTORY_LIMIT)]
        answer = "Fictitious earlier answer about a lantern made of paper."
        history = _user_history(questions)
        history.insert(1, {"role": "assistant", "text": answer})
        self.plan_reply = httpx.Response(200, json=planner_completion(sub_queries=[sub_query], case_names=[name]))
        engine_upstream = self.engine_upstream

        def before_stores(request: httpx.Request) -> httpx.Response:
            self.assertEqual(self.requests, {})
            self.cursor.execute.assert_awaited_once()
            return engine_upstream(request)

        with patch.object(self, "engine_upstream", side_effect=before_stores):
            response = self.request(
                payload={**RETRIEVE, "message": fixture["message"], "history": history, "overrides": {"query_plan": "on"}},
                private_values=(sub_query, name, passage), numbered_legs=True,
            )

        self.assertEqual(response.status_code, 200, response.text)
        request, = self.engine_requests
        content = json.loads(request.content)["messages"][-1]["content"]
        self.assertNotIn(passage, request.content.decode())
        self.assertNotIn(answer, request.content.decode())
        self.assertEqual(content.splitlines()[1:-2:2], [f"{index}. {text}" for index, text in enumerate(questions, start=1)])
        self.assertEqual(content.splitlines()[-1], fixture["message"])
        self.assertIn(self.mget_path, self.requests)
        body = response.json()
        self.assertEqual(set(body["provenance"]["legs"]), {"dense_1", "lexical_1", "controlling", "objects"})
        self.assertEqual(body["provenance"]["sub_queries"], [{"source": "plan", "index": 1}])
        result = body["provenance"]["plan"]
        self.assertEqual((result["case_names"], result["sub_queries"], result["history_messages"]), (1, 1, len(questions)))
        lexical_body = json.loads(self.requests["lexical_1"].content)
        self.assertEqual(lexical_body["query"]["match"]["text"], sub_query)
        row = self.turn_row()
        audit = self.assert_research_audit(row, sent_count=len(body["final_set"]))
        self.assertNotIn(sub_query, repr(row))
        for sentinel in (sub_query, name, passage):
            self.assertNotIn(sentinel, repr(audit))

    def test_caption_plan_search_pins_a_match_and_reports_an_empty_leg(self) -> None:
        """A planned caption runs a phrase leg and seats its hits."""

        name = "Fictitious Kestrel v. Paperwharf"
        typed = "Fictitious KESTREL v. Paperwharf"
        message = f"What about ({typed})?"
        start = message.index(typed)
        for fixture in ("objects-msearch.json", "objects-msearch-empty.json"):
            with self.subTest(fixture=fixture):
                reply = turn_fixture(fixture)
                matched = reply["responses"][0]
                hits = [row["_id"] for row in matched["hits"]["hits"]]
                self.upstream_replies[self.msearch_path] = {**reply, "responses": [matched]}
                self.plan_reply = _caption_plan_reply(name)
                response = self.request(payload={
                    **RETRIEVE, "message": message, "overrides": {"case_name_search": "off", "query_plan": "on"},
                }, private_values=(name, typed, message), numbered_legs=True)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
                request = self.requests[self.msearch_path]
                self.assertEqual(request.method, "POST")
                header, search = map(json.loads, request.content.splitlines())
                self.assertTrue(header == {}, "Expected an empty multi-search header.")
                self.assertTrue(search["query"]["bool"]["filter"] == [{"match_phrase": {"caption": typed}}])
                body = response.json()
                reported = body["provenance"]
                self.assertEqual(reported["plan"]["case_names"], 1)
                self.assertEqual(reported["objects"], [{
                    "index": 0, "type": "caption", "start": start, "end": start + len(typed),
                    "pattern_id": objects.CAPTION_PATTERN_ID, "fields": ["caption"], "leg": 0, "searched": True,
                    "hits": {"matched": len(hits)}, "seats": len(hits), "final_seats": len(hits), "out_of_corpus": not hits,
                }])
                pinned = [entry for entry in body["pool"] if entry["pinned"]]
                self.assertEqual([(entry["chunk_id"], entry["pool_rank"], entry["object"]) for entry in pinned], [
                    (chunk_id, rank, 0) for rank, chunk_id in enumerate(hits, start=1)
                ])
                self.assertEqual([entry["chunk_id"] for entry in body["final_set"] if entry["seat"] == "pin"], hits)
                self.assertEqual(reported["out_of_corpus_objects"], [] if hits else [{
                    "index": 0, "type": "caption", "resolved": "unresolved", "citing_hits": 0,
                }])
                row = self.turn_row()
                self.assertEqual(json.loads(row["provenance"])["objects"], reported["objects"])
                self.assertEqual(json.loads(row["out_of_corpus_objects"]), [] if hits else [{
                    "type": "caption", "resolved": "unresolved",
                }])
                audit = self.assert_research_audit(row, sent_count=len(body["final_set"]))
                self.assertFalse(any(value in repr(audit) for value in (name, typed, message)))

    def test_plan_name_owned_by_a_citation_sends_only_the_cite_searches(self) -> None:
        name = "Fictitious Kestrel v. Paperwharf"
        reporter = "444 U.S. 987"
        citation = f"{name}, {reporter} (2034)"
        message = f"Consider {citation}."
        cite_start = message.index(reporter)
        exact = ExactObject("case_cite", cite_start, cite_start + len(reporter), reporter)
        name_start = message.index(name)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(
            ((exact, None),), ((name_start, name_start + len(citation)),),
        ))
        self.plan_reply = _caption_plan_reply(name)
        self.upstream_replies[self.msearch_path] = turn_fixture("objects-msearch-empty.json")

        response = self.request(payload={
            **RETRIEVE, "message": message, "overrides": {"query_plan": "on"},
        }, private_values=(name, reporter, message), numbered_legs=True)

        self.assertEqual(response.status_code, 200)
        reported = response.json()["provenance"]
        self.assertEqual(reported["plan"]["case_names"], 1)
        (obj,) = reported["objects"]
        self.assertEqual((obj["type"], obj["start"], obj["end"]), ("case_cite", exact.start, exact.end))
        self.assertEqual(reported["legs"]["objects"]["searches"], 2)
        request = self.requests[self.msearch_path]
        self.assertEqual(request.method, "POST")
        held_header, held, citing_header, citing = map(json.loads, request.content.splitlines())
        self.assertTrue(held_header == citing_header == {}, "Expected two empty multi-search headers.")
        self.assertTrue(held["query"]["bool"]["filter"] == [{"match_phrase": {"caption": reporter}}])
        self.assertTrue(citing["query"]["bool"]["filter"] == [
            {"term": {"cites": {"value": reporter, "case_insensitive": True}}},
        ])

    def test_absent_name_and_fallback_add_no_caption_to_the_object_request(self) -> None:
        """Without a current span the object request is the off turn's; a fallback sends every off request."""

        current = "Fictitious Moonbell v. Paperwharf"
        absent = "Fictitious Lantern v. Quillfin"
        message = f"Does {current} apply under 18 U.S.C. § 9999 in the Eleventh Circuit?"
        payload = {
            **RETRIEVE, "message": message, "history": _user_history([f"Consider {absent} first."]),
            "overrides": {"case_name_search": "off"},
        }
        private_values = (current, absent, message)
        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}
        self.plan_reply = _caption_plan_reply(current)
        baseline = self.request(payload=payload, private_values=private_values)
        self.assertEqual(baseline.status_code, 200)
        self.assertEqual(self.engine_paths(), [])
        off = baseline.json()
        self.assertEqual(off["provenance"]["plan_mode"], "off")
        self.assertEqual([obj["type"] for obj in off["provenance"]["objects"]], ["statute"])
        off_requests = self.requests.copy()

        for mode, completion_reply, name_count in (
            ("on", _caption_plan_reply(absent), 1),
            ("fallback", httpx.Response(200, content="Fictitious malformed planner reply"), 0),
        ):
            with self.subTest(mode=mode):
                self.plan_reply = completion_reply
                # A valid plan sends a dense and a lexical leg per sub-query; a fallback searches the message alone.
                response = self.request(
                    payload={**payload, "overrides": {"case_name_search": "off", "query_plan": "on"}},
                    private_values=private_values, numbered_legs=mode == "on",
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.engine_paths(), [COMPLETIONS_ROUTE])
                provenance = response.json()["provenance"]
                self.assertEqual(provenance["plan_mode"], mode)
                self.assertEqual(provenance["plan"]["case_names"], name_count)
                for key in ("objects", "out_of_corpus_objects", "filters"):
                    self.assertEqual(provenance[key], off["provenance"][key])
                compared = self.requests if mode == "fallback" else {self.msearch_path: self.requests[self.msearch_path]}
                if mode == "fallback":
                    self.assertEqual(self.requests.keys(), off_requests.keys())
                for leg, request in compared.items():
                    with self.subTest(leg=leg):
                        expected = off_requests[leg]
                        self.assertEqual((request.method, request.url), (expected.method, expected.url))
                        self.assertTrue(request.content == expected.content, "Store request bytes differ from the off turn.")

    def test_caption_hides_its_court_form_and_keeps_a_court_named_apart(self) -> None:
        """Stated scope follows the completed caption spans."""

        embedded_court = "District of Columbia Court of Appeals"
        name = f"{embedded_court} v. Fictitious Moonbell"
        initial = f"What about {name}?"
        court_file = turn_fixture("courts.json")
        embedded_id = "fx-dc-appeals"
        court_file["courts"][embedded_id] = {
            "level": "state_supreme", "circuit": None, "state": "DC", "name": embedded_court,
        }
        courts_path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "courts.json"
        courts_path.write_text(json.dumps(court_file), encoding="utf-8")
        settings = replace(self.settings, courts_file=courts_path)
        off = self.request(settings=settings, payload={
            **RETRIEVE, "message": initial, "overrides": {"case_name_search": "off"},
        }, private_values=(name, initial))
        self.assertEqual(off.status_code, 200)
        original_scope = off.json()["provenance"]["filters"]["user_stated_scope"]
        self.assertEqual([court["court"] for court in original_scope["named"]], [embedded_id])

        home = sorted({*settings.courts_scotus, *settings.courts_circuit, *settings.courts_districts, *settings.courts_states})
        circuit, = settings.courts_circuit
        separate_name = court_file["courts"][circuit]["name"]
        scoped = f"{initial} Consider it in the {separate_name}."
        start = scoped.index(separate_name)
        courts = sorted((circuit, *settings.courts_districts, *settings.courts_scotus))
        separate_scope = {
            "named": [{"court": circuit, "start": start, "end": start + len(separate_name)}],
            "courts": courts, "out_of_corpus": [], "names_installed": True,
        }
        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}

        for message, expected_scope in ((initial, None), (scoped, separate_scope)):
            with self.subTest(separate_court=expected_scope is not None):
                self.plan_reply = _caption_plan_reply(name)
                response = self.request(settings=settings, payload={
                    **RETRIEVE, "message": message, "overrides": {"case_name_search": "off", "query_plan": "on"},
                }, private_values=(name, message), numbered_legs=True)

                self.assertEqual(response.status_code, 200)
                provenance = response.json()["provenance"]
                self.assertEqual(provenance["filters"]["user_stated_scope"], expected_scope)
                lexical_requests = [json.loads(sent.content) for key, sent in self.requests.items() if key.startswith("lexical_")]
                dense_requests = [json.loads(sent.content) for key, sent in self.requests.items() if key.startswith("dense_")]
                self.assertTrue(lexical_requests and dense_requests)
                controlling_request = json.loads(self.requests["controlling"].content)
                _, search = map(json.loads, self.requests[self.msearch_path].content.splitlines())
                filters: list[object] = [{"match_phrase": {"caption": name}}]
                if expected_scope is None:
                    self.assertFalse(any("post_filter" in sent for sent in lexical_requests))
                    self.assertFalse(any("filter" in sent for sent in dense_requests))
                    controlling_courts = home
                else:
                    court_filter = {"terms": {"court": courts}}
                    for sent in lexical_requests:
                        self.assertEqual(sent["post_filter"], court_filter)
                    for sent in dense_requests:
                        self.assertEqual(sent["filter"], {"must": [{"key": "court", "match": {"any": courts}}]})
                    filters.append(court_filter)
                    controlling_courts = sorted(set(home).intersection(courts))
                self.assertTrue(search["query"]["bool"]["filter"] == filters)
                self.assertEqual(controlling_request["filter"], {
                    "must": [{"key": "court", "match": {"any": controlling_courts}}],
                })

    def test_planner_hang_up_closes_the_body_and_keeps_the_mode_off(self) -> None:
        async def run() -> None:
            reply = (FIXTURES / "plan-completion.json").read_bytes()
            stream = WaitingStream(reply[:12])
            self.plan_reply = completion(stream, content_type="application/json")
            payload = {**RETRIEVE, "overrides": {"query_plan": "on"}}
            async with ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(payload).encode(), self.headers(self.settings), "2.4",
            ) as session:
                await asyncio.wait_for(stream.waiting.wait(), timeout=1)
                session.disconnect()
                await session.wait_for_application()
                self.assertTrue(stream.closed)
                self.assertTrue(session.outgoing.empty())

        with self.assertNoLogs("gideon.turn", level="WARNING"):
            asyncio.run(run())
        self.assertEqual(self.requests, {})
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["plan_mode"]), ("disconnected", "off"))
        self.assertEqual(json.loads(row["provenance"]), {"history": _NO_HISTORY_BEFORE_STRIP, "carry": _NO_PARENT_THREAD})
        self.assertNotIn("plan", json.loads(row["timings_ms"]))
        self.assert_research_audit(row)

    def test_form_request_reaches_only_the_answer_prompt_and_marks_the_row(self) -> None:
        sentinel = "Fictitious violet harbor revision 87219."
        extractor = Mock(return_value=CaseCiteExtraction((), ()))
        self.case_extractor = extractor
        self.citation_finder = finder = Mock(return_value=())
        self.plan_reply = httpx.Response(200, json=planner_completion(sub_queries=[MESSAGE], case_names=[]))
        overrides = {"query_plan": "on", "query_plan.message_legs": "on"}
        self.completions = [completion(FixtureStream(self.capture))]
        with (
            patch.object(endpoint, "read_user_details", wraps=endpoint.read_user_details) as read_details,
            patch.object(objects, "read_citation_evidence", wraps=objects.read_citation_evidence) as read_citations,
            patch.object(
                endpoint.TurnEndpoint, "_resolve_stated_scope", autospec=True, side_effect=endpoint.TurnEndpoint._resolve_stated_scope,
            ) as resolve_scope,
            patch.object(objectleg, "search", wraps=objectleg.search) as search_objects,
        ):
            emitted = self.read_events(self.request(
                payload={**FULL_TURN, "form_request": sentinel, "overrides": overrides},
                private_values=(sentinel,), numbered_legs=True,
            ))

        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(extractor.call_args_list[0], call(MESSAGE))
        self.assertEqual(finder.call_args_list[0], call(MESSAGE))
        read_details.assert_called_once_with(MESSAGE, ())
        read_citations.assert_awaited_once()
        self.assertEqual([args.args[1] for args in resolve_scope.call_args_list], [MESSAGE])
        self.assertEqual([args.args[4] for args in search_objects.await_args_list], [MESSAGE])
        self.assertIn("citations", json.loads(row["gate_report"]))
        self.assertNotIn(sentinel, repr(read_citations.await_args))
        self.assertEqual(json.loads(self.engine_requests[0].content)["messages"], plan.plan_messages((), MESSAGE)[0])
        self.assertEqual(row["plan_mode"], "on")
        # Both the original message and the planner's one query go through each store.
        instructed = INSTRUCTED_FORM.format(task=RETRIEVAL_INSTRUCTION, query=MESSAGE)
        self.assertEqual(json.loads(self.requests["/v1/embeddings"].content)["input"], [instructed, instructed])
        for index in (1, 2):
            dense = json.loads(self.requests[f"dense_{index}"].content)
            self.assertEqual(dense["query"], self.embedding_batch["data"][index - 1]["embedding"][:self.settings.embed_dimensions])
            lexical = json.loads(self.requests[f"lexical_{index}"].content)
            self.assertEqual(lexical["query"], {"match": {"text": MESSAGE}})
        for request in self.requests.values():
            self.assertNotIn(sentinel.encode(), request.content)

        messages = self.legal_request_messages()
        self.assertEqual(messages[-1]["content"].rsplit("\n\n", 2)[1:], [f"Question\n{MESSAGE}", sentinel])
        self.assertNotIn(sentinel, repr(messages[:-1]))
        self.assertIs(json.loads(row["provenance"])["form_request"], True)
        self.assertNotIn(sentinel, repr(row))
        self.assertNotIn(sentinel, repr(self.audit_row()))

    def test_full_turn_keeps_the_plan_mode_through_generation(self) -> None:
        fixture = turn_fixture("query-plan.json")
        question = fixture["message"]
        payload = {**FULL_TURN, "message": question, "history": _user_history(fixture["history"])}
        self.citation_finder = finder = Mock(return_value=())
        for mode, planned, plan_line in (
            ("off", None, "Search plan mode was off. The question was searched as written."),
            (
                "on", None,
                "A search plan was made. The question was searched as search queries written from it and "
                "the user's earlier messages.",
            ),
            (
                "fallback", httpx.Response(200, content="Fictitious malformed planner reply"),
                "The search plan failed. The question was searched as written.",
            ),
        ):
            with self.subTest(mode=mode):
                finder.reset_mock()
                self.plan_reply = planned
                self.completions = [completion(FixtureStream(self.capture))]
                emitted = self.read_events(self.request(payload={
                    **payload, "overrides": {"query_plan": "off" if mode == "off" else "on"},
                }))
                plan_paths = [] if mode == "off" else [COMPLETIONS_ROUTE]
                self.assertEqual(self.engine_paths(), [*plan_paths, MODELS_ROUTE, COMPLETIONS_ROUTE])
                retrieval = next(data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
                row = self.assert_answer_row(emitted, "complete")
                self.assertEqual((retrieval["provenance"]["plan_mode"], row["plan_mode"]), (mode, mode))
                self.assertEqual(json.loads(row["provenance"])["plan"], retrieval["provenance"]["plan"])
                self.assert_history_counts(retrieval, row, {
                    "entries": len(fixture["history"]), "assistant_entries": 0, "citations_removed": 0,
                })
                self.assertGreater(retrieval["timings_ms"]["history"], 0)
                self.assertEqual(json.loads(row["timings_ms"])["history"], retrieval["timings_ms"]["history"])
                messages = self.legal_request_messages()
                self.assertEqual((messages[0]["role"], messages[-1]["role"]), ("system", "user"))
                self.assertEqual(messages[1:-1], [
                    {"role": "user", "content": text} for text in fixture["history"]
                ])
                _, provenance_block, question_block = messages[-1]["content"].rsplit("\n\n", 2)
                self.assertEqual(provenance_block.splitlines(), [
                    "Retrieval provenance", f"The GIDEON corpus snapshots searched were {self.lockfile}.", plan_line,
                ])
                self.assertEqual(question_block, f"Question\n{question}")
                expected_reads = [call(" ".join(text.split())) for text in (question, *fixture["history"])]
                self.assertEqual(finder.call_args_list[:len(expected_reads)], expected_reads)

    def test_legal_request_receives_history_stripped_once_before_prompt_assembly(self) -> None:
        sentinels = (
            "Fictitious prior question sentinel", "Fictitious first answer sentinel",
            "Fictitious second answer sentinel", "Fictitious follow-up sentinel",
        )
        user, first, second, follow_up = sentinels
        cite = "444 F.3d 987"  # Fictitious reporter cite.
        user_text = f"{user}. Keep [1] as typed."
        reporter_answer = f"{first}: the rule comes from Kestrel, {cite} (2019) [1]."
        docket_answer = f"{second}: the rule also appears in Osprey, No. 20-300 (2020) [2]."
        entries = [
            {"role": "user", "text": user_text},
            {"role": "assistant", "text": reporter_answer},
            {"role": "assistant", "text": docket_answer},
            {"role": "user", "text": follow_up},
        ]
        findings = (finding_at(reporter_answer, cite, "full"),)
        self.citation_finder = finder = Mock(side_effect=lambda text: findings if text == reporter_answer else ())
        self.completions = [completion(FixtureStream(self.capture))]
        representations: list[str] = []
        strip_history = objects.strip_history

        async def inspect_history(
            entries: Sequence[history.HistoryEntry], finder: CitationFinder | None,
        ) -> objects.StrippedHistory:
            result = await strip_history(entries, finder)
            representations.extend((repr(entries), repr(result)))
            return result

        steps = Mock()
        with (
            patch.object(objects, "strip_history", new=inspect_history),
            patch.object(history, "counted_name_only", wraps=history.counted_name_only) as strip,
            patch.object(endpoint.prompt, "legal_messages", wraps=legal_messages) as build_prompt,
        ):
            steps.attach_mock(strip, "strip")
            steps.attach_mock(build_prompt, "prompt")
            response = self.request(payload={**FULL_TURN, "history": entries}, private_values=sentinels)

        self.assertEqual(finder.call_args_list[:2], [call(reporter_answer), call(docket_answer)])
        self.assertEqual(strip.call_args_list, [call(reporter_answer, findings), call(docket_answer, ())])
        self.assertEqual([step[0] for step in steps.mock_calls], ["strip", "strip", "prompt"])
        emitted = self.read_events(response)
        row = self.assert_answer_row(emitted, "complete")
        retrieval = next(data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        self.assert_history_counts(retrieval, row, {
            "entries": len(entries), "assistant_entries": 2, "citations_removed": 2,
        })
        self.assertGreater(retrieval["timings_ms"]["history"], 0)
        self.assertEqual(json.loads(row["timings_ms"])["history"], retrieval["timings_ms"]["history"])
        messages = self.legal_request_messages()
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1:-1], [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": f"{first}: the rule comes from Kestrel (2019)."},
            {"role": "assistant", "content": f"{second}: the rule also appears in Osprey (2020)."},
            {"role": "user", "content": follow_up},
        ])
        self.assertTrue(messages[-1]["content"].startswith("Evidence\n\n"))
        audit = self.audit_row()
        for sentinel in sentinels:
            for representation in (*representations, repr(audit)):
                self.assertNotIn(sentinel, representation)

    def test_strip_failures_refuse_the_turn_before_scope_plan_or_store_requests(self) -> None:
        user_text = "Fictitious private prior question."
        answer_text = "Fictitious private earlier answer."
        payload = {
            **FULL_TURN, "overrides": {"query_plan": "on"},
            "history": [{"role": "user", "text": user_text}, {"role": "assistant", "text": answer_text}],
        }
        strip_history = objects.strip_history

        async def expired_history(
            entries: Sequence[history.HistoryEntry], finder: CitationFinder | None,
        ) -> objects.StrippedHistory:
            with patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0):
                return await strip_history(entries, finder)

        for state, status, finder, strip in (
            ("extraction_unavailable", 503, None, strip_history),
            ("extraction_failed", 500, Mock(side_effect=ValueError(answer_text)), strip_history),
            ("retrieval_timeout", 504, Mock(return_value=()), expired_history),
        ):
            with (
                self.subTest(state=state),
                patch.object(objects, "load_case_adapter", return_value=None),
                patch.object(objects, "strip_history", new=strip),
                patch.object(endpoint.TurnEndpoint, "_resolve_stated_scope") as resolve_scope,
            ):
                self.citation_finder = finder
                response = self.request(payload=payload, private_values=(user_text, answer_text))
                self.assert_refused(response, status, state, "history", pinned=True)
                row = self.assert_failed_row(state, "history")
                self.assertEqual(json.loads(row["provenance"]), {
                    "history": {"entries": 2, "assistant_entries": 1, "citations_removed": None},
                    "carry": _NO_PARENT_THREAD,
                })
                self.assertGreater(json.loads(row["timings_ms"])["history"], 0)
                self.assertEqual(self.requests, {})
                self.assertEqual(self.engine_requests, [])
                resolve_scope.assert_not_called()
                audit = self.audit_row()
                self.assertNotIn(user_text, repr(audit))
                self.assertNotIn(answer_text, repr(audit))

    def test_retrieve_only_reports_history_without_calling_the_strip_or_finder(self) -> None:
        answer = "Fictitious earlier answer for a retrieve-only turn."
        self.citation_finder = finder = Mock()
        for entries in (None, [], [{"role": "assistant", "text": answer}]):
            payload = RETRIEVE if entries is None else {**RETRIEVE, "history": entries}
            with self.subTest(entries=entries), patch.object(objects, "strip_history", new_callable=AsyncMock) as strip:
                response = self.request(payload=payload, private_values=(answer,))
            self.assertEqual(response.status_code, 200, response.text)
            strip.assert_not_called()
            finder.assert_not_called()
            row = self.turn_row()
            body = response.json()
            total = len(entries or ())
            self.assert_history_counts(body, row, {"entries": total, "assistant_entries": total, "citations_removed": None})
            self.assertEqual(body["timings_ms"]["history"], 0.0)
            self.assertEqual(json.loads(row["timings_ms"])["history"], 0.0)

    def assert_matter_filters(self, *ids: str) -> None:
        self.assertCountEqual([request.url.path for request in self.frontend_requests], [
            SESSION_ROUTE, *(KNOWLEDGE_ROUTE + kb for kb in ids),
        ])
        self.assertEqual({key for key in self.requests if key.startswith("matter_")}, {
            "matter_passages", "matter_copies", *(f"matter_{leg}:{kb}" for kb in ids for leg in ("dense", "lexical")),
        })
        copies = json.loads(self.requests["matter_copies"].content)
        self.assertEqual(copies["query"]["bool"]["filter"], [{"terms": {"kb_id": sorted(ids)}}])
        for kb in ids:
            vector = json.loads(self.requests[f"matter_dense:{kb}"].content)
            self.assertEqual(vector["filter"], {"must": [{"key": "kb_id", "match": {"any": [kb]}}]})
            lexical = json.loads(self.requests[f"matter_lexical:{kb}"].content)
            self.assertEqual(lexical["query"]["bool"]["filter"], [{"terms": {"kb_id": [kb]}}])
        read = json.loads(self.requests["matter_passages"].content)
        self.assertEqual(read["query"]["bool"]["filter"], [
            {"terms": {"kb_id": sorted(ids)}},
            {"terms": {"chunk_id": [row["_source"]["chunk_id"] for row in self.matter_rows]}},
        ])
        self.assertEqual(read["collapse"], {"field": "chunk_id"})

    def test_retrieve_omits_a_document_mid_binding_and_records_the_snapshot(self) -> None:
        fields = self.matter_payload(KB_ID)
        source = self.matter_rows[0]["_source"]
        points, hits = self.matter_points[KB_ID], self.matter_hits[KB_ID]
        points[:] = [point for point in points if point["payload"]["doc_id"] == source["doc_id"]]
        hits[:] = [hit for hit in hits if hit["_source"]["doc_id"] == source["doc_id"]]
        self.ready.processing.add((KB_ID, source["doc_id"]))
        self.ready.counts = [(key, 0, 1, 0) for key in (KB_ID, None)]
        response = self.request(payload=fields)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertNotIn("parts", body)
        self.assertNotIn("matter_passages", self.requests)
        self.assertNotIn("matter_copies", self.requests)
        self.assertNotIn(source["chunk_id"], {hit["chunk_id"] for hit in body["pool"]})
        self.assertNotIn(source["chunk_id"], {hit["chunk_id"] for hit in body["final_set"]})
        documents = body["provenance"]["matters"]["by_kb"][KB_ID]["documents"]
        self.assertEqual(documents, {"ready": 0, "processing": 1, "failed": 0, "total": 1})
        self.assertEqual(json.loads(self.turn_row()["provenance"])["matters"], body["provenance"]["matters"])
        self.ready.connections[-1].close.assert_awaited_once()

    def test_count_read_failure_refuses_before_searching_the_matter(self) -> None:
        fields = self.matter_payload(KB_ID)
        self.ready.error = OperationalError("Invented private archive.zip")
        response = self.request(payload={**fields, "generation": self.generation}, private_values=("Invented private archive.zip",))
        self.assert_pinned_matter_failure(response, 503, "record_unavailable", "ready_count")
        self.assertFalse(any(key.startswith("matter_") for key in self.requests))
        self.ready.connections[-1].close.assert_awaited_once()
        self.assertNotIn("Invented private archive.zip", repr(self.turn_row()))

    def test_eval_retrieve_keeps_a_granted_matter_beside_a_full_corpus_pool(self) -> None:
        """The verified grant filters both legs and the reserved passage read."""
        payload = self.matter_payload(KB_ID)
        points, hits = self.matter_points[KB_ID], self.matter_hits[KB_ID]
        source = self.matter_rows[0]["_source"]
        shared = source["chunk_id"]
        cap = len(self.controlling_groups) + 1
        overrides = {"pool_cap": cap, "reservations.matter": 1}
        response = self.request(
            payload={**payload, "overrides": overrides}, private_values=(payload["session_token"], source["text"]),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.matters_record[1].execute.assert_awaited_once()
        self.matters_record[0].close.assert_awaited_once()
        body = response.json()
        self.assertEqual(body["generation"]["gen_id"], self.generation)
        self.assertEqual(len(body["pool"]), cap)
        self.assertGreater(body["provenance"]["fusion"]["cut"], 0)
        matter, = [entry for entry in body["pool"] if entry["matter_rank"] is not None]
        self.assertEqual((matter["chunk_id"], matter["authority_tier"], matter["reserved"], matter["matter_rank"]),
                         (shared, "matter", "matter", 1))
        self.assertEqual(matter["leg_ranks"], {})
        self.assertEqual({entry["chunk_id"] for entry in body["pool"] if entry["reserved"] == "controlling"},
                         {group["hits"][0]["payload"]["chunk_id"] for group in self.controlling_groups})
        self.assertIn(shared, [hit["chunk_id"] for hit in body["final_set"]])
        provenance = body["provenance"]
        self.assertEqual(provenance["filters"]["floor"], {
            "collections": sorted([TURN_COLLECTION, MATTERS_COLLECTION]), "kb_ids": [KB_ID],
        })
        self.assertEqual(provenance["matters"], {
            "gen_id": self.matters_generation, "reservation": overrides["reservations.matter"],
            "by_kb": {KB_ID: {"dense": len(points), "lexical": len(hits), "pool_seats": 1, "final_hits": 1, "copies": {},
                               "documents": {"ready": 1, "processing": 0, "failed": 0, "total": 1}}},
        })
        self.assertEqual(set(provenance["legs"]), {"dense", "lexical", "controlling", "objects"})
        self.assertGreater(body["timings_ms"]["matters"], 0)
        row = self.turn_row()
        self.assertEqual(json.loads(row["timings_ms"]), body["timings_ms"])
        self.assertEqual(json.loads(row["provenance"])["matters"], provenance["matters"])
        audit = self.assert_research_audit(row, sent_count=len(body["final_set"]))
        self.assertEqual((audit["user_id"], audit["kb_ids"]), (USER_ID, [KB_ID]))

        self.assert_matter_filters(KB_ID)
        vector = json.loads(self.requests[f"matter_dense:{KB_ID}"].content)
        self.assertEqual(vector["query"], json.loads(self.requests[self.dense_path].content)["query"])
        self.assertNotIn(shared, {doc["_id"] for doc in json.loads(self.requests[self.mget_path].content)["docs"]})
        self.assertNotIn(shared, self.later_copy_reads[0][1])

    def test_two_grants_credit_the_same_chunk_in_both_matters_and_reserve_one_final_hit(self) -> None:
        other = "fixture-zinnia"
        ids = [other, KB_ID]
        payload = self.matter_payload(*ids)
        shared = self.matter_rows[0]["_source"]["chunk_id"]
        # Give the two grants different counts while keeping the same winning chunk.
        points = self.matter_points[other]
        points[:] = [point for point in points if point["payload"]["chunk_id"] == shared]
        self.matter_hits[other].clear()
        overrides = {
            **payload["overrides"], "final_k": 1, "final_reserved_controlling": 0, "final_reserved_matter": 1,
        }
        response = self.request(payload={**payload, "overrides": overrides})
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_matter_filters(*ids)
        body = response.json()
        self.assertEqual([hit["chunk_id"] for hit in body["pool"] if hit["matter_rank"]], [shared])
        self.assertNotEqual(body["pool"][0]["chunk_id"], shared)
        self.assertEqual([(hit["chunk_id"], hit["seat"]) for hit in body["final_set"]], [(shared, "matter")])
        provenance = body["provenance"]
        self.assertEqual(provenance["filters"]["floor"], {
            "collections": sorted([TURN_COLLECTION, MATTERS_COLLECTION]), "kb_ids": sorted(ids),
        })
        self.assertEqual(provenance["matters"]["by_kb"], {
            kb: {
                "dense": len(self.matter_points[kb]), "lexical": len(self.matter_hits[kb]),
                "pool_seats": 1, "final_hits": 1, "copies": {},
                "documents": {"ready": 1, "processing": 0, "failed": 0, "total": 1},
            } for kb in ids
        })
        self.assertEqual(provenance["final_set"]["matter_seated"], 1)
        self.assertEqual(json.loads(self.turn_row()["provenance"])["matters"], provenance["matters"])

    def test_request_naming_one_denied_base_refuses_all_grants_before_any_store_request(self) -> None:
        denied = "fixture-unreadable"
        payload = self.matter_payload(KB_ID, denied)
        self.frontend_replies[KNOWLEDGE_ROUTE + denied] = httpx.Response(403)
        response = self.request(payload=payload)
        self.assert_refused(response, 403, "kb_access_denied", "kb_ids")
        self.assertCountEqual([request.url.path for request in self.frontend_requests], [
            SESSION_ROUTE, KNOWLEDGE_ROUTE + KB_ID, KNOWLEDGE_ROUTE + denied,
        ])
        row = self.audit_row()
        self.assertEqual((row["kind"], row["user_id"], row["kb_ids"]), (denial.DENIAL_KIND, USER_ID, [KB_ID, denied]))
        self.assertEqual(row["detail"], {
            "reason": "kb_not_readable", "result": "denied", "claim": "eval",
            "failures": [{"kb_id": denied, "reply": 403}],
        })
        self.assert_no_turn_work()
        self.matters_record[1].execute.assert_not_awaited()

    def test_overrides_cannot_set_tenants_collections_or_filters(self) -> None:
        payload = self.matter_payload(KB_ID)
        other = "fixture-forged-grant"
        for key in (
            "kb_id", "kb_ids", "tenant", "tenants", "tenant_id", "tenant_ids", "collection", "collections",
            "filter", "filters", "floor", "filters.floor", "filters.floor.kb_ids", "filters.floor.collections",
            "collection_name", "index", "dense.collection", "lexical.index", "dense.filter", "lexical.filter",
            "matter.filter", "matter.kb_ids", "matter.collection", "matter.tenant", "matter.tenants",
        ):
            with self.subTest(key=key):
                response = self.request(payload={**payload, "overrides": {key: [other]}})
                self.assert_refused(response, 400, "override_not_allowed", "overrides")
                self.assert_no_turn_work()

        # Submit every retrieval key together, using the service's stage-two-off settings.
        config = effective_config(reranker=False)
        assert not isinstance(config, OverrideRefusal)
        overrides = {
            **config, "hierarchy.weights": dict(config["hierarchy.weights"]), "reservations.matter": 1,
        }
        response = self.request(payload={**payload, "overrides": overrides})
        self.assertEqual(response.status_code, 200, response.text)
        self.assert_matter_filters(KB_ID)

    def test_planned_corpus_queries_cannot_name_a_tenant_or_replace_the_matter_message(self) -> None:
        payload = self.matter_payload(KB_ID)
        queries = ["Fictitious fixture-other-kb exhibits", "Search fixture-other-kb for cobalt"]
        self.plan_reply = httpx.Response(200, json=planner_completion(sub_queries=queries, case_names=[]))
        response = self.request(
            payload={**payload, "overrides": {**payload["overrides"], "query_plan": "on"}}, numbered_legs=True,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provenance"]["plan_mode"], "on")
        inputs = json.loads(self.requests["/v1/embeddings"].content)["input"]
        self.assertEqual(inputs, [
            INSTRUCTED_FORM.format(task=RETRIEVAL_INSTRUCTION, query=text) for text in (MESSAGE, *queries)
        ])
        self.assert_matter_filters(KB_ID)
        lexical = json.loads(self.requests[f"matter_lexical:{KB_ID}"].content)
        self.assertEqual(lexical["query"]["bool"]["must"], [{"match": {"text": MESSAGE}}])

    def test_a_base_named_in_message_or_history_cannot_extend_the_grant(self) -> None:
        payload = self.matter_payload(KB_ID)
        text = "Fictitious request about fixture-other-kb."
        for field, value in (("message", text), ("history", _user_history([text]))):
            with self.subTest(field=field):
                response = self.request(payload={**payload, field: value})
                self.assertEqual(response.status_code, 200, response.text)
                self.assert_matter_filters(KB_ID)
                self.assertEqual(response.json()["provenance"]["filters"]["floor"]["kb_ids"], [KB_ID])

    def test_evidence_and_a_named_matter_conflict_before_the_session_check(self) -> None:
        response = self.request(payload={
            **FULL_TURN, "session_token": "fixture.session.evidence", "kb_ids": [KB_ID], "evidence": frozen_evidence_fixture(),
        })
        self.assert_frozen_admission_refused(response, State.INVALID_REQUEST, "evidence")

    def assert_pinned_matter_failure(
        self, response: httpx.Response, status: int, state: str, word: str | None = None, *, cause: str | None = None,
    ) -> None:
        self.assert_refused(response, status, state, word, pinned=True)
        row = self.assert_failed_row(state, word)
        self.assertEqual((row["source"], row["generation_id"], row["failure_cause"]), ("eval", self.generation, cause))
        self.assertIsNone(row["evidence"])
        self.cursor.execute.assert_awaited_once()
        self.assertEqual(self.cursor.execute.await_args.args[1], (TURN_COLLECTION, self.generation))

    def test_each_matter_leg_failure_keeps_its_word_with_a_named_corpus_generation(self) -> None:
        for word in ("matter_dense", "matter_lexical"):
            for reason, reply, status, state, cause in (
                ("missing", httpx.Response(404), 503, "no_live_generation", None),
                ("outage", httpx.Response(503), 503, "store_unavailable", "503"),
                ("bad json", httpx.Response(200, content=b"{"), 502, "store_reply_invalid", None),
                ("bad envelope", {}, 502, "store_reply_invalid", None),
                ("late", httpx.ReadTimeout("Fictitious late matter leg"), 504, "retrieval_timeout", None),
            ):
                with self.subTest(word=word, reason=reason):
                    payload = self.matter_payload(KB_ID)
                    key = f"{word}:{KB_ID}"
                    self.upstream_replies[key] = reply
                    response = self.request(payload={**payload, "generation": self.generation})
                    self.assert_pinned_matter_failure(response, status, state, word, cause=cause)
                    self.assertIn(key, self.requests)
                    self.assertNotIn("matter_passages", self.requests)

    def test_a_hit_outside_its_single_grant_refuses_even_when_the_other_base_is_granted(self) -> None:
        other = "fixture-foreign-leg"
        for word in ("matter_dense", "matter_lexical"):
            with self.subTest(word=word):
                payload = self.matter_payload(KB_ID, other)
                if word == "matter_dense":
                    self.matter_points[KB_ID][0]["payload"]["kb_id"] = other
                else:
                    self.matter_hits[KB_ID][0]["_source"]["kb_id"] = other
                response = self.request(payload={**payload, "generation": self.generation})
                self.assert_pinned_matter_failure(response, 502, "store_reply_invalid", word)
                self.assertNotIn("matter_passages", self.requests)

    def test_matters_record_and_space_failures_keep_the_named_corpus_generation(self) -> None:
        space = "fixture-foreign-space"
        for rows, state, word in (
            ([], "no_live_generation", None),
            ([(self.matters_generation, MATTERS_COLLECTION, self.settings.embed_space, [self.lockfile], None)],
             "record_unavailable", None),
            ([(matters_generation_name(space), MATTERS_COLLECTION, space, [], None)], "embedder_outside_space", "generation"),
        ):
            with self.subTest(state=state):
                self.matters_record = record_with_rows(rows)
                payload = self.matter_payload(KB_ID)
                response = self.request(payload={**payload, "generation": self.generation})
                self.assert_pinned_matter_failure(response, 503, state, word)
                self.matters_record[1].execute.assert_awaited_once()
                self.assertFalse(any(key.startswith("matter_") for key in self.requests))

    def test_missing_matter_passage_refuses_before_reranking_or_returning_corpus_hits(self) -> None:
        reranker = Mock()
        settings = self.reranker_settings(reranker)
        for stage, word in (("on", "rerank"), ("off", "passages")):
            with self.subTest(stage=stage):
                payload = self.matter_payload(KB_ID)
                missing = self.matter_rows.pop()["_source"]["chunk_id"]
                response = self.request(settings=settings, payload={
                    **payload, "generation": self.generation, "overrides": {**payload["overrides"], "rerank.stage2": stage},
                })
                self.assert_pinned_matter_failure(response, 502, "store_reply_invalid", word)
                read = json.loads(self.requests["matter_passages"].content)
                self.assertEqual(read["query"]["bool"]["filter"], [
                    {"terms": {"kb_id": [KB_ID]}}, {"terms": {"chunk_id": [missing]}},
                ])
                reranker.assert_not_called()

    def test_eval_retrieve_returns_the_fused_pool_and_provenance(self) -> None:
        reranker = Mock()
        self.rerank_transport = httpx.MockTransport(reranker)
        response = self.request()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.requests.keys(), {
            MODELS_ROUTE, "/v1/embeddings", "controlling", self.mget_path, self.dense_path, self.lexical_path,
        })
        reranker.assert_not_called()
        self.assertEqual(self.engine_requests, [])
        self.assertEqual(self.requests["/v1/models"].method, "GET")
        self.assertEqual(self.requests["/v1/embeddings"].method, "POST")
        self.assertEqual(self.requests[self.dense_path].method, "POST")
        self.assertEqual(self.requests[self.lexical_path].method, "POST")
        controlling_request = self.requests["controlling"]
        self.assertEqual((controlling_request.method, controlling_request.url.path), ("POST", self.dense_path))
        self.assertEqual(controlling_request.headers["api-key"], self.requests[self.dense_path].headers["api-key"])
        courts = sorted({
            *self.settings.courts_scotus, *self.settings.courts_circuit,
            *self.settings.courts_districts, *self.settings.courts_states,
        })
        dense_body = json.loads(self.requests[self.dense_path].content)
        self.assertNotIn("filter", dense_body)
        self.assertEqual(json.loads(controlling_request.content), {
            **dense_body, "limit": RETRIEVAL_CONFIG["reservations.controlling"],
            "filter": {"must": [{"key": "court", "match": {"any": courts}}]},
        })
        self.assertEqual([call.kwargs["dbname"] for call in self.connect.await_args_list], [
            self.settings.record.database_name, self.settings.corpus_record.database_name, self.settings.record.database_name,
        ])
        self.assertEqual(len(self.snapshot_volume_reads), 1)
        self.cursor.execute.assert_awaited_once()
        self.matters_record[1].execute.assert_not_awaited()
        self.connection.close.assert_awaited_once()

        body = response.json()
        self.assertEqual(body["stage"], "retrieve")
        self.assertNotIn("snapshot_volumes", json.loads(self.turn_row()["timings_ms"]))
        self.assertEqual(body["timings_ms"]["objects"], 0)
        self.assertNotIn("matters", body["timings_ms"])
        self.assertEqual(body["timings_ms"]["passages"], 1000.0)
        for stage in (
            "history", "plan", "rerank_passages", "rerank_queue", "rerank", "carry", "attachments", "amendment_search",
            "citation_prior",
            "cited_cases",
        ):
            self.assertEqual(body["timings_ms"][stage], 0.0)
        self.assertGreater(body["timings_ms"]["extraction"], 0)
        self.assertGreater(body["timings_ms"]["controlling"], 0)
        self.assertEqual(body["generation"], {
            "gen_id": self.generation, "collection": TURN_COLLECTION, "lockfiles": [self.lockfile],
            "embedding_space": self.settings.embed_space,
        })
        config = effective_config(reranker=False)
        assert not isinstance(config, OverrideRefusal)
        self.assertEqual(body["retrieval_config_hash"], baselines.expected_config_hash(None, reranker=False))
        row = self.turn_row()
        self.assertEqual(row["outcome"], "reply")
        self.assertEqual(row["plan_mode"], "off")
        audit = self.assert_research_audit(row, sent_count=len(body["final_set"]))
        self.assertIsNone(audit["user_id"])
        self.assertEqual(audit["kb_ids"], [])
        self.assertEqual(row["retrieval_config_hash"], body["retrieval_config_hash"])
        self.assertEqual(json.loads(row["timings_ms"]), body["timings_ms"])
        self.assertEqual(json.loads(row["pool"]), body["pool"])
        provenance_without_objects = dict(body["provenance"])
        objects = provenance_without_objects.pop("out_of_corpus_objects")
        self.assertEqual(json.loads(row["provenance"]), {
            **provenance_without_objects, "carry": {**_NO_PARENT_CARRY, "held_ids": [], "held_matter_ids": []},
        })
        self.assertEqual(json.loads(row["out_of_corpus_objects"]), objects)
        pool = body["pool"]
        groups = self.groups
        lexical_hits = self.lexical_hits
        shared = groups[0]["hits"][0]["payload"]["chunk_id"]
        duplicate = groups[1]["hits"][0]["payload"]["chunk_id"]
        boilerplate = groups[2]["hits"][0]["payload"]["chunk_id"]
        self.assertEqual([entry["chunk_id"] for entry in pool[:2]], [shared, duplicate])
        self.assertEqual({entry["chunk_id"] for entry in pool[2:]}, {boilerplate, lexical_hits[2]["_id"]})
        self.assertEqual(pool[0]["leg_ranks"], {"dense": 1, "lexical": 1})
        self.assertEqual(pool[1]["leg_ranks"], {"dense": 2})
        self.assertEqual({entry["chunk_id"]: entry["authority_tier"] for entry in pool}, {
            shared: "scotus", duplicate: "circuit_published", boilerplate: "circuit_unpublished",
            lexical_hits[2]["_id"]: "persuasive",
        })
        seat_ranks = {
            group["hits"][0]["payload"]["chunk_id"]: rank
            for rank, group in enumerate(self.controlling_groups, start=1)
        }
        self.assertEqual({entry["chunk_id"]: entry["controlling_rank"] for entry in pool if entry["reserved"]}, seat_ranks)
        for entry in pool:
            rank = seat_ranks.get(entry["chunk_id"])
            self.assertEqual((entry["reserved"], entry["controlling_rank"]), ("controlling" if rank is not None else None, rank))
        self.assertTrue(all(entry["pinned"] is False and entry["object"] is None for entry in pool))
        self.assertTrue(all(entry["stage2_score"] is None and entry["rank"] == entry["pool_rank"] for entry in pool))
        self.assertTrue(all(entry["matter_rank"] is None for entry in pool))
        self.assertEqual(len({entry["dupe_cluster"] for entry in pool}), len(pool))
        source = self.passage_doc["_source"]
        expected = [entry for entry in pool if entry["chunk_id"] in (shared, duplicate, boilerplate)]
        self.assertEqual(body["final_set"], [
            {
                **{key: entry[key] for key in ("chunk_id", "pool_rank", "rank", "stage2_score", "authority_tier", "object")},
                "number": number, "seat": "controlling" if entry["chunk_id"] == boilerplate else "score",
                "doc_id": source["doc_id"], "tokens": source["token_count"],
            }
            for number, entry in enumerate(expected, start=1)
        ])
        self.assertEqual(json.loads(row["evidence"]), body["final_set"])
        self.assertEqual(
            body["provenance"], {
                "plan_mode": "off",
                "plan": None,
                "route": None,
                "history": _NO_HISTORY_BEFORE_STRIP,
                "sub_queries": [{"source": "message"}],
                "objects": [],
                "out_of_corpus_objects": [],
                "filters": {
                    "floor": {"collections": [TURN_COLLECTION], "kb_ids": []},
                    "user_stated_scope": None,
                    "narrowing": None,
                },
                "matters": {"gen_id": None, "reservation": config["reservations.matter"], "by_kb": {}},
                "legs": {
                    "dense": {"store": "qdrant", "limit": config["leg_limit"], "returned": len(groups)},
                    "lexical": {
                        "store": "opensearch", "limit": config["leg_limit"], "returned": len(lexical_hits),
                    },
                    "controlling": {
                        "store": "qdrant", "limit": RETRIEVAL_CONFIG["reservations.controlling"],
                        "returned": len(self.controlling_groups), "courts": courts,
                    },
                    "objects": {
                        "store": "opensearch", "limit": RETRIEVAL_CONFIG["reservations.exact_object"],
                        "returned": 0, "searches": 0, "cap": config["exact_object_cap"], "past_cap": 0,
                    },
                },
                "tools": [],
                "later_copies": {"read": len(self.later_copy_fixture_ids()), "substituted": 0, "substitutions": []},
                "carry": _NO_PARENT_CARRY,
                "attachments": _NO_FILES,
                "citation_prior": {"read": 0, "counted": 0, "shared": 0, "moved": 0, "unfactored": []},
                "cited_cases": citedcases.provenance_entry("no_thread"),
                "amendment_search": {
                    "ran": False, "triggering_objects": [], "dense_returned": 0, "lexical_returned": 0,
                    "controlling_returned": 0, "later_copies_substituted": 0, "candidates_read": 0,
                    "amendment_candidates": 0, "amendment_seated": 0, "amendment_under_floor": 0,
                    "amendment_repeats": 0, "appended": 0,
                },
                "case_names": {
                    "state": "none_read", "names_read": 0, "forms_sent": 0, "candidates_read": 0, "names_searched": 0,
                    "no_case": 0, "too_many": 0, "past_bound": 0, "scope_moved": False, "rows": [],
                },
                "fusion": {
                    "union": len(groups) + len(lexical_hits) - 1, "after_collapse": len(pool),
                    "weighted": 1, "cut": 0, "pinned": 0, "pinned_cut": 0,
                    "reserved": len(seat_ranks), "reserved_only": 0, "reserved_promoted": 0,
                    "reserved_inherited": 0, "reserved_cut": 0,
                },
                "rerank": {
                    "stage1": RETRIEVAL_CONFIG["rerank.stage1"], "stage2": "off",
                    "depth": RETRIEVAL_CONFIG["stage2_depth"], "scored": 0, "pinned_scored": 0, "reserved_scored": 0,
                },
                "final_set": {
                    "k": config["final_k"], "mode": config["hierarchy.mode"], "ordered_by": "rank",
                    "reserved_controlling": config["final_reserved_controlling"],
                    "reserved_matter": config["final_reserved_matter"],
                    "reserved_exact_object": config["final_reserved_exact_object"],
                    "per_document_cap": config["per_document_cap"], "budget_tokens": config["context_budget_tokens"],
                    "candidates": len(pool), "size": len(expected), "pinned": 0, "controlling_seated": 1, "matter_seated": 0,
                    "pins_past_share": 0, "object_seats": {},
                    "by_tier": {entry["authority_tier"]: 1 for entry in expected},
                    "tokens": len(expected) * source["token_count"], "document_capped": 0, "exempt_documents": 0,
                    "document_cap_exemption": "cite",
                    "budget_dropped": 0, "scope_dropped": 0, "objects_unseated": [],
                    "floor": config["abstention.floor"], "floor_dropped": 0, "best_under_floor": None,
                },
                "support": {
                    "level": "ok", "count": len(expected), "thin_below": config["abstention.thin_below"],
                    "floor": config["abstention.floor"], "dropped": 0, "best_under_floor": None,
                    "question": {"kind": "law", "decided_by": "default", "every_instance": False},
                    "exemption": None,
                    "out_of_corpus_scope": False,
                },
            },
        )

    def test_citation_prior_reads_the_pinned_corpus_after_scoring_and_only_changes_hit_order(self) -> None:
        first, _, second, _ = turn_fixture("passages-mget.json")["docs"]
        own, shared = (sha256(name).hexdigest() for name in (b"fixture-own", b"fixture-shared"))
        first["_source"]["doc_id"], second["_source"]["doc_id"] = own, shared
        self.lexical_candidates((first["_id"], second["_id"]))
        self.upstream_replies[self.mget_path] = {"docs": [first, second]}
        self.prior_rows = [(own, 1, False), (shared, citationprior.CITATION_PRIOR_SATURATION, True)]

        def score(request: httpx.Request) -> httpx.Response:
            self.assertEqual(self.prior_reads, [])
            documents = json.loads(request.content)["documents"]
            self.assertEqual(len(documents), 2)
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": 0.91 if text == first["_source"]["text"] else 0.90}
                for index, text in enumerate(documents)
            ]})

        settings = self.reranker_settings(score)
        overrides: dict[str, object] = {"hierarchy.mode": "off"}
        off = self.request(settings=settings, payload={**RETRIEVE, "overrides": overrides})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertEqual(self.prior_reads, [])
        baseline = off.json()
        self.assertEqual([hit["chunk_id"] for hit in baseline["final_set"]], [first["_id"], second["_id"]])
        self.assertEqual(baseline["timings_ms"]["citation_prior"], 0)
        requests = {key: request.content for key, request in self.requests.items()}
        for switch in ("off", "on"):
            with self.subTest(switch=switch):
                response = self.request(settings=settings, payload={
                    **RETRIEVE, "overrides": {**overrides, "citation_prior": switch},
                })
                self.assertEqual(response.status_code, 200, response.text)
                body = response.json()
                self.assertEqual({key: request.content for key, request in self.requests.items()}, requests)
                self.assertEqual(body["pool"], baseline["pool"])
                self.assertEqual(body["timings_ms"]["retrieval"], baseline["timings_ms"]["retrieval"])
                if switch == "off":
                    self.assertEqual(self.prior_reads, [])
                    self.assertEqual(body["final_set"], baseline["final_set"])
                    self.assertEqual(body["provenance"], baseline["provenance"])
                    continue
                courts, dates = read_court_file(settings.courts_file).pinned_corpus((self.lockfile,))
                self.assertEqual(self.prior_reads, [(sorted(courts), sorted(dates), [own, shared])])
                self.assertEqual(body["final_set"], [
                    {**hit, "number": number} for number, hit in enumerate(reversed(baseline["final_set"]), 1)
                ])
                expected = {"read": 2, "counted": 2, "shared": 1, "moved": 2, "unfactored": [2, 1]}
                self.assertEqual(body["provenance"]["citation_prior"], expected)
                self.assertEqual(body["timings_ms"]["citation_prior"], 1000.0)
                row = self.turn_row()
                self.assertEqual(json.loads(row["provenance"])["citation_prior"], expected)
                self.assertEqual(json.loads(row["timings_ms"])["citation_prior"], body["timings_ms"]["citation_prior"])

    def test_citation_prior_skips_unscored_and_matter_only_passages(self) -> None:
        def score(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": 0.9} for index, _ in enumerate(json.loads(request.content)["documents"])
            ]})

        settings = self.reranker_settings(score)
        response = self.request(settings=settings, payload={**RETRIEVE, "overrides": {"rerank.stage2": "off"}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.prior_reads, [])
        self.assertEqual(response.json()["timings_ms"]["citation_prior"], 0)
        payload = self.matter_payload(KB_ID)
        payload["overrides"]["citation_prior"] = "on"
        mixed = self.request(settings=settings, payload=payload)
        self.assertEqual(mixed.status_code, 200, mixed.text)
        self.assertTrue(any(hit["authority_tier"] == "matter" for hit in mixed.json()["final_set"]))
        (_, _, ids), = self.prior_reads
        self.assertEqual(ids, [self.passage_doc["_source"]["doc_id"]])
        self.assertEqual(mixed.json()["provenance"]["citation_prior"]["read"], len(ids))

        self.empty_retrieval_legs()
        response = self.request(settings=settings, payload=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["final_set"])
        self.assertEqual(self.prior_reads, [])
        self.assertEqual(response.json()["timings_ms"]["citation_prior"], 0)
        self.assertEqual(response.json()["provenance"]["citation_prior"], {
            "read": 0, "counted": 0, "shared": 0, "moved": 0, "unfactored": [],
        })

    def test_citation_prior_refuses_each_failed_read_before_selection(self) -> None:
        settings = self.reranker_settings(lambda _: httpx.Response(200, json=turn_fixture("rerank-under-floor.json")))
        for state, status, rows in (
            (State.RECORD_UNAVAILABLE, 503, OperationalError("fictitious read failure")),
            (State.RECORD_REPLY_INVALID, 502, [("fixture-unrequested", 1, False)]),
            (State.RETRIEVAL_TIMEOUT, 504, None),
        ):
            self.prior_rows = rows
            deadline = (
                patch.object(citationprior, "read_citation_prior", new=partial(citationprior.read_citation_prior, timeout=0))
                if state == State.RETRIEVAL_TIMEOUT else nullcontext()
            )
            with self.subTest(state=state), deadline:
                response = self.request(settings=settings, payload={**RETRIEVE, "overrides": {"citation_prior": "on"}})
                self.assert_refused(response, status, state, "citation_prior", pinned=True)
                row = self.assert_failed_row(state, "citation_prior")
                self.assertIsNone(row["evidence"])
                timings = json.loads(row["timings_ms"])
                self.assertGreater(timings["rerank"], 0)
                self.assertGreater(timings["citation_prior"], 0)

    def test_amendment_search_repeats_the_pipeline_and_keeps_each_searchs_passages(self) -> None:
        message = "What is the fictitious rule under 18 U.S.C. § 9999?"
        text = f"{message} {amendment.AMENDMENT_SENTENCE}"
        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}
        new_ids = [later_copy_fixture_id(f"amendment {index}") for index in range(amendment.AMENDMENT_SEATS)]
        earlier_id = later_copy_fixture_id("earlier amendment")
        search_ids = [earlier_id, *new_ids[1:]]
        self.later_copy_targets[earlier_id] = new_ids[0], "published"
        source = self.passage_doc["_source"]
        new_sources = {
            chunk_id: {**source, "text": f"Fictitious changed rule {index}.",
                       "section_id": f"fixture-change-section-{index}"}
            for index, chunk_id in enumerate(new_ids)
        }
        doc_id = source["doc_id"]
        document = "\n\n".join((self.canonical_documents[doc_id], *(item["text"] for item in new_sources.values())))
        self.canonical_documents[doc_id] = document
        self.canonical_hashes[doc_id] = self.store_canonical(document)
        first_ids = self.later_copy_fixture_ids()
        sources = {**dict.fromkeys(first_ids, source), **new_sources}
        docs = {chunk_id: {**self.passage_doc, "_index": self.generation, "_id": chunk_id, "_source": item}
                for chunk_id, item in sources.items()}
        self.upstream_replies[self.mget_path] = {"docs": list(docs.values())}
        template = self.groups[0]["hits"][0]
        groups = [{"id": chunk_id, "hits": [{**template, "payload": {
            **template["payload"], "chunk_id": chunk_id, "dupe_cluster": chunk_id,
        }}]} for chunk_id in search_ids]
        lexical_reply = turn_fixture("lexical-collapsed.json")
        lexical_template = self.lexical_hits[0]
        lexical_reply["hits"]["hits"] = [{**lexical_template, "_id": chunk_id,
                                          "_source": {**lexical_template["_source"], "dupe_cluster": chunk_id},
                                          "fields": {"dupe_cluster": [chunk_id]}} for chunk_id in search_ids]
        lexical_reply["hits"]["total"]["value"] = len(new_ids)
        second_replies = {
            MODELS_ROUTE: self.upstream_replies[MODELS_ROUTE], "/v1/embeddings": self.embedding,
            self.dense_path: {"status": "ok", "result": {"groups": groups}},
            "controlling": {"status": "ok", "result": {"groups": groups[:1]}}, self.lexical_path: lexical_reply,
        }
        upstream = self.upstream
        calls: dict[str, list[httpx.Request]] = {}
        failure: str | None = None
        store_error = httpx.ConnectError("Fictitious amendment store failure at http://store.example.invalid")

        def respond(request: httpx.Request) -> httpx.Response:
            key = self.store_key(request)
            requests = calls.setdefault(key, [])
            requests.append(request)
            if key == self.mget_path:
                ids = [item["_id"] for item in json.loads(request.content)["docs"]]
                return httpx.Response(200, json={"docs": [docs[chunk_id] for chunk_id in reversed(ids)]})
            if len(requests) == 1:
                return upstream(request)
            if failure == "embedding" and key == "/v1/embeddings":
                return httpx.Response(503)
            if failure == "embedding-window" and key == "/v1/embeddings":
                return httpx.Response(400, json={"error": {"message": _EMBEDDER_WINDOW_ERROR}})
            if failure == "named-store" and key == self.dense_path:
                return httpx.Response(404)
            if failure == "store" and key == self.dense_path:
                raise store_error
            return httpx.Response(200, json=second_replies[key])

        rerank_calls: list[dict[str, Any]] = []

        def score(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            rerank_calls.append(body)
            if failure == "rerank" and body["query"] == text:
                return httpx.Response(400, json=turn_fixture("rerank-window.json"))
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": 0.9} for index in range(len(body["documents"]))
            ]})

        settings = self.reranker_settings(score)
        snapshots = []
        with patch.object(self, "upstream", respond):
            for overrides in (None, {"amendment_search": "off"}, {"amendment_search": "on"}):
                with self.subTest(overrides=overrides):
                    calls.clear()
                    rerank_calls.clear()
                    self.completions = [completion(FixtureStream(self.capture))]
                    payload: dict[str, object] = {"message": message}
                    if overrides is not None:
                        payload["overrides"] = overrides
                    response = self.request(settings=settings, payload=payload, private_values=(message, text),
                                            answer_values=tuple(item["text"] for item in new_sources.values()))
                    emitted = self.read_events(response, passage_sources=sources)
                    retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
                    snapshots.append((retrieval, {key: requests[0].content for key, requests in calls.items()},
                                      tuple(request.content for request in self.engine_requests), list(rerank_calls)))
                    enabled = overrides == {"amendment_search": "on"}
                    repeated = {MODELS_ROUTE, "/v1/embeddings", self.dense_path, self.lexical_path, "controlling", self.mget_path}
                    self.assertEqual({key: len(requests) for key, requests in calls.items()}, {
                        **dict.fromkeys(repeated, 2 if enabled else 1), self.msearch_path: 1,
                    })
                    self.assertEqual([call["query"] for call in rerank_calls], [message, text] if enabled else [message])
                    run = retrieval["provenance"]["amendment_search"]
                    row = self.turn_row()
                    self.assertEqual(json.loads(row["provenance"])["amendment_search"], run)
                    self.assertEqual(json.loads(row["timings_ms"])["amendment_search"], retrieval["timings_ms"]["amendment_search"])
                    self.assertEqual(run["ran"], enabled)
                    if enabled:
                        self.assertEqual(json.loads(calls["/v1/embeddings"][1].content)["input"], [
                            INSTRUCTED_FORM.format(task=RETRIEVAL_INSTRUCTION, query=text),
                        ])
                        self.assertEqual(json.loads(calls[self.lexical_path][1].content)["query"], {"match": {"text": text}})
                        for key in (self.dense_path, "controlling"):
                            self.assertEqual(calls[key][0].content, calls[key][1].content)
                        self.assertCountEqual(rerank_calls[1]["documents"], [item["text"] for item in new_sources.values()])
                        self.assertEqual([item["chunk_id"] for item in retrieval["pool"][-len(new_ids):]], new_ids)
                        self.assertTrue(all(item["reserved"] == "amendment" for item in retrieval["pool"][-len(new_ids):]))
                        self.assertEqual([item["chunk_id"] for item in retrieval["final_set"] if item["seat"] == "amendment"], new_ids)
                        self.assertEqual([item["chunk_id"] for item in json.loads(row["evidence"]) if item["seat"] == "amendment"], new_ids)
                        self.assertEqual(json.loads(row["pool"]), retrieval["pool"])
                        self.assertEqual(run, {
                            "ran": True, "triggering_objects": [0], "dense_returned": len(new_ids),
                            "lexical_returned": len(new_ids), "controlling_returned": 1, "later_copies_substituted": 3,
                            "candidates_read": len(new_ids), "amendment_candidates": len(new_ids),
                            "amendment_seated": len(new_ids), "amendment_under_floor": 0, "amendment_repeats": 0,
                            "appended": len(new_ids),
                        })
                        self.assertGreater(retrieval["timings_ms"]["amendment_search"], 0)
                        self.assertEqual(retrieval["timings_ms"]["retrieval"], snapshots[0][0]["timings_ms"]["retrieval"])
                        self.assertEqual(len(self.later_copy_reads), 2)
                        self.assertCountEqual(self.later_copy_reads[1][1], search_ids)
                    else:
                        self.assertEqual(retrieval["timings_ms"]["amendment_search"], 0)
            calls.clear()
            rerank_calls.clear()
            response = self.request(settings=settings, payload={**RETRIEVE, "message": message,
                                    "overrides": {"amendment_search": "on"}}, private_values=(message, text))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["pool"], snapshots[-1][0]["pool"])
            self.assertEqual(response.json()["final_set"], snapshots[-1][0]["final_set"])
            self.assertEqual(self.engine_requests, [])
            self.assertEqual(json.loads(self.turn_row()["evidence"]), response.json()["final_set"])
            calls.clear()
            rerank_calls.clear()
            response = self.request(settings=settings, payload={**RETRIEVE, "message": message,
                                    "overrides": {"amendment_search": "on", "citation_prior": "on"}},
                                    private_values=(message, text))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(len(self.prior_reads), 1)
            amended = response.json()
            self.assertEqual(amended["final_set"], snapshots[-1][0]["final_set"])
            self.assertEqual(amended["provenance"]["citation_prior"], {
                "read": 1, "counted": 0, "shared": 0, "moved": 0,
                "unfactored": [hit["number"] for hit in amended["final_set"]],
            })
            calls.clear()
            rerank_calls.clear()
            response = self.request(settings=settings, payload={**RETRIEVE, "message": message,
                                    "overrides": {"amendment_search": "on", "rerank.stage2": "off"}},
                                    private_values=(message, text))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([hit["chunk_id"] for hit in response.json()["final_set"] if hit["seat"] == "amendment"], new_ids)
            self.assertTrue(all(hit["stage2_score"] is None for hit in response.json()["final_set"]))
            self.assertEqual(rerank_calls, [])
            for failure, state, status in (("embedding", State.EMBEDDER_UNAVAILABLE, 503),
                                           ("embedding-window", State.MESSAGE_OUTSIDE_WINDOW, 400),
                                           ("named-store", State.GENERATION_NOT_READABLE, 409),
                                           ("store", State.STORE_UNAVAILABLE, 503),
                                           ("rerank", State.PAIR_OUTSIDE_WINDOW, 400)):
                with self.subTest(failure=failure):
                    calls.clear()
                    rerank_calls.clear()
                    with patch.dict(messagebound.EMBEDDER_WINDOWS, {settings.embed_repository: _FIXTURE_EMBEDDER_WINDOW}):
                        bound_words = messagebound.message_bound(settings.embed_repository, True)
                        response = self.request(settings=settings, payload={**RETRIEVE, "message": message,
                                                "overrides": {"amendment_search": "on"},
                                                **({"generation": self.generation} if failure == "named-store" else {})},
                                                private_values=(message, text))
                    self.assert_refused(response, status, state, "amendment_search", pinned=True)
                    row = self.assert_failed_row(state, "amendment_search")
                    cause = type(store_error).__name__ if failure == "store" else None
                    self.assertEqual(row["failure_cause"], cause)
                    suffix = f" cause={cause}" if cause is not None else ""
                    self.assertEqual(
                        self.turn_logs[0].getMessage(),
                        f"state={state} word=amendment_search generation={self.generation}{suffix}"
                        f" detail={sample_failure(state).detail}",
                    )
                    if failure == "store":
                        self.assertEqual(len(calls[self.dense_path]), 2)
                        self.assertEqual(response.json(), TurnFailure(state, "amendment_search").to_body())
                    self.assertGreater(json.loads(row["timings_ms"])["amendment_search"], 0)
                    self.assertEqual(self.engine_requests, [])
                    if failure in ("rerank", "embedding-window"):
                        self.assertEqual(response.json()["error"]["message"], notice.message_too_long(bound_words))
        default, off, on = snapshots
        self.assertEqual(default[1:], off[1:])
        self.assertEqual(default[0]["final_set"], off[0]["final_set"])
        self.assertEqual(default[0]["pool"], off[0]["pool"])
        self.assertEqual(default[1], on[1])
        self.assertEqual(on[0]["pool"][:-len(new_ids)], default[0]["pool"])

    def test_amendment_search_skips_no_trigger_none_and_frozen_turns(self) -> None:
        message = "What is the fictitious rule under 18 U.S.C. § 9999?"
        overrides = {"amendment_search": "on"}
        with patch.object(endpoint.TurnEndpoint, "_amendment_search", new_callable=AsyncMock) as search:
            response = self.request(payload={**RETRIEVE, "overrides": overrides})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()["provenance"]["amendment_search"]["ran"])
            empty = turn_fixture("objects-msearch-empty.json")
            self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}
            outside = f"In the First Circuit, {message}"
            response = self.request(payload={**RETRIEVE, "message": outside, "overrides": overrides}, private_values=(outside,))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["support_level"], "none")
            self.assertTrue(response.json()["provenance"]["support"]["out_of_corpus_scope"])
            self.assertFalse(response.json()["provenance"]["amendment_search"]["ran"])
            self.empty_retrieval_legs()
            response = self.request(payload={**RETRIEVE, "message": message, "overrides": overrides}, private_values=(message,))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["support_level"], "none")
            self.assertFalse(response.json()["provenance"]["amendment_search"]["ran"])
            evidence = frozen_evidence_fixture()
            refused = self.request(payload={"message": message, "evidence": evidence, "overrides": overrides},
                                   private_values=(message,))
            self.assert_frozen_admission_refused(refused, State.OVERRIDE_NOT_ALLOWED, "overrides")
            response = self.request(payload={"message": message, "evidence": evidence}, private_values=(message,))
            emitted = self.read_events(response, passage_sources={item["chunk_id"]: item for item in evidence["passages"]})
            retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
            self.assertEqual(retrieval["provenance"]["support"]["count"], len(evidence["passages"]))
            self.assertNotIn("amendment_search", retrieval["provenance"])
            self.assertNotIn("amendment_search", retrieval["timings_ms"])
            self.assertEqual(self.requests, {})
            search.assert_not_awaited()

    def test_service_without_a_reranker_refuses_on_override_before_retrieval(self) -> None:
        reranker = Mock()
        self.rerank_transport = httpx.MockTransport(reranker)
        response = self.request(payload={**RETRIEVE, "overrides": {"rerank.stage2": "on"}})

        self.assert_refused(response, 400, "override_invalid", "rerank.stage2")
        self.assertEqual(self.requests, {})
        reranker.assert_not_called()
        self.connect.assert_not_awaited()
        self.dispatch.assert_not_called()

    def test_eval_retrieve_filters_each_leg_only_when_the_user_names_a_scope(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", inline_extraction()))
        unscoped_message = "Fictitious appeal under 18 U.S.C. § 9999"
        exact, = extract(unscoped_message)
        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}
        baseline = self.request(payload={**RETRIEVE, "message": unscoped_message, "overrides": {"query_plan": "off"}})
        self.assertEqual(baseline.status_code, 200, baseline.text)
        expected = baseline.json()
        self.assertIsNone(expected["provenance"]["filters"]["user_stated_scope"])

        home_courts = sorted({
            *self.settings.courts_scotus, *self.settings.courts_circuit,
            *self.settings.courts_districts, *self.settings.courts_states,
        })
        lexical_body = {
            "query": {"match": {"text": unscoped_message}}, "size": RETRIEVAL_CONFIG["leg_limit"],
            "_source": list(self.lexical_hits[0]["_source"]), "collapse": {"field": "dupe_cluster"},
        }
        object_clause = {"term": {"cites": {"value": exact.key, "case_insensitive": True}}}
        object_body = {
            **lexical_body, "size": RETRIEVAL_CONFIG["reservations.exact_object"],
            "query": {"bool": {"filter": [object_clause], "should": [lexical_body["query"]]}},
            "sort": [{"_score": "desc"}, {"doc_id": "asc"}, {"ordinal": "asc"}],
        }
        dense_body = {
            "query": turn_fixture("embedding.json")["data"][0]["embedding"], "limit": RETRIEVAL_CONFIG["leg_limit"],
            "with_payload": list(self.groups[0]["hits"][0]["payload"]), "with_vector": False,
            "group_by": "dupe_cluster", "group_size": 1,
            "params": {"quantization": {"rescore": True, "oversampling": RETRIEVAL_CONFIG["dense.oversampling"]}},
        }
        controlling_body = {
            **dense_body, "limit": RETRIEVAL_CONFIG["reservations.controlling"],
            "filter": {"must": [{"key": "court", "match": {"any": home_courts}}]},
        }
        for path, body in ((self.lexical_path, lexical_body), (self.dense_path, dense_body), ("controlling", controlling_body)):
            self.assertEqual(self.requests[path].content, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode())
        self.assertEqual(
            self.requests[self.msearch_path].content, b"{}\n" + json.dumps(object_body, separators=(",", ":")).encode() + b"\n",
        )

        home_name, absent_name = "Eleventh Circuit", "First Circuit"
        message = f"{unscoped_message} in the {home_name} or the {absent_name}?"
        home, = self.settings.courts_circuit
        absent = self.lexical_hits[2]["_source"]["court"]
        home_start, absent_start = message.index(home_name), message.index(absent_name)
        response = self.request(
            payload={**RETRIEVE, "message": message, "overrides": {"query_plan": "off"}},
            private_values=(home_name, absent_name),
        )
        self.assertEqual(response.status_code, 200, response.text)
        courts = sorted((home, absent, *self.settings.courts_districts, *self.settings.courts_scotus))
        intersection = sorted(set(home_courts).intersection(courts))
        match = {"match": {"text": message}}
        terms = {"terms": {"court": courts}}
        self.assertEqual(json.loads(self.requests[self.lexical_path].content), {
            **lexical_body, "query": match, "post_filter": terms,
        })
        self.assertEqual(list(map(json.loads, self.requests[self.msearch_path].content.splitlines())), [{}, {
            **object_body, "query": {"bool": {"filter": [object_clause, terms], "should": [match]}},
        }])
        self.assertEqual(json.loads(self.requests[self.dense_path].content), {
            **dense_body, "filter": {"must": [{"key": "court", "match": {"any": courts}}]},
        })
        self.assertEqual(json.loads(self.requests["controlling"].content), {
            **controlling_body, "filter": {"must": [{"key": "court", "match": {"any": intersection}}]},
        })

        expected["provenance"]["filters"]["user_stated_scope"] = {
            "named": [
                {"court": home, "start": home_start, "end": home_start + len(home_name)},
                {"court": absent, "start": absent_start, "end": absent_start + len(absent_name)},
            ],
            "courts": courts,
            "out_of_corpus": [absent],
            "names_installed": True,
        }
        expected["provenance"]["legs"]["controlling"]["courts"] = intersection
        missing = expected["provenance"]["out_of_corpus_objects"]
        missing[0]["resolved"] = "unresolved_in_scope"
        missing.append({"type": "court", "resolved": absent})
        self.assertEqual(response.json(), expected)

    def test_absent_circuit_is_filtered_and_projected_into_the_turn_row(self) -> None:
        court_name = "First Circuit"
        message = f"How would the {court_name} hear a fictitious appeal?"
        court_file = turn_fixture("courts.json")
        absent, = (
            identifier for identifier, court in court_file["courts"].items()
            if court["name"] == f"Court of Appeals for the {court_name}"
        )
        self.assertNotIn(absent, court_file["lockfiles"][self.lockfile]["courts"])
        supreme = list(self.settings.courts_scotus)
        self.keep_supreme_court_hits()

        with patch.object(provenance, "retrieval_provenance", wraps=provenance.retrieval_provenance) as build:
            response = self.request(payload={**RETRIEVE, "message": message}, private_values=(court_name, message))
        self.assertEqual(response.status_code, 200, response.text)
        build.assert_called_once()
        self.assertNotIn(court_name, repr(build.call_args.kwargs["stated_scope"]))

        start = message.index(court_name)
        reply_provenance = response.json()["provenance"]
        self.assertEqual(reply_provenance["filters"]["user_stated_scope"], {
            "named": [{"court": absent, "start": start, "end": start + len(court_name)}],
            "courts": sorted((absent, *supreme)),
            "out_of_corpus": [absent],
            "names_installed": False,
        })
        self.assertEqual(reply_provenance["legs"]["controlling"]["courts"], supreme)
        self.assertEqual(json.loads(self.requests["controlling"].content)["filter"], {
            "must": [{"key": "court", "match": {"any": supreme}}],
        })
        row = self.turn_row()
        missing = [{"type": "court", "resolved": absent}]
        self.assertEqual(reply_provenance.pop("out_of_corpus_objects"), missing)
        self.assertEqual(json.loads(row["provenance"]), {
            **reply_provenance, "carry": {**_NO_PARENT_CARRY, "held_ids": [], "held_matter_ids": []},
        })
        self.assertEqual(json.loads(row["out_of_corpus_objects"]), missing)

    def test_empty_scope_intersection_skips_the_controlling_request(self) -> None:
        settings = replace(self.settings, courts_scotus=(), courts_circuit=(), courts_districts=())
        response = self.request(settings=settings, payload={
            **RETRIEVE, "message": "Fictitious appeal in the Eleventh Circuit or First Circuit?",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.requests.keys(), {
            MODELS_ROUTE, "/v1/embeddings", self.mget_path, self.dense_path, self.lexical_path,
        })
        reply = response.json()
        self.assertEqual(reply["provenance"]["legs"]["controlling"], {
            "store": "qdrant", "limit": RETRIEVAL_CONFIG["reservations.controlling"], "returned": 0, "courts": [],
        })
        self.assertEqual(reply["timings_ms"]["controlling"], 0)

    def test_later_copies_from_each_retrieval_leg_reach_the_pool_and_row(self) -> None:
        self.groups[:] = self.groups[1:2]
        self.lexical_hits[:] = self.lexical_hits[-1:]
        self.controlling_groups[:] = self.controlling_groups[:1]
        substitutions: list[dict[str, object]] = []
        for leg, hit, id_field, status in (
            ("dense", self.groups[0]["hits"][0]["payload"], "chunk_id", "unpublished"),
            ("lexical", self.lexical_hits[0], "_id", "unpublished"),
            ("controlling", self.controlling_groups[0]["hits"][0]["payload"], "chunk_id", "published"),
        ):
            earlier, later = later_copy_fixture_id(leg), later_copy_fixture_id(f"later {leg}")
            hit[id_field] = earlier
            self.later_copy_targets[earlier] = (later, status)
            substitutions.append({"leg": leg, "rank": 1, "from": earlier, "to": later})

        response = self.request()

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        pool = {entry["chunk_id"]: entry for entry in body["pool"]}
        self.assertEqual(set(pool), {row["to"] for row in substitutions})
        self.assertEqual(pool[substitutions[0]["to"]]["leg_ranks"], {"dense": 1})
        self.assertEqual(pool[substitutions[0]["to"]]["authority_tier"], "circuit_unpublished")
        self.assertEqual(pool[substitutions[1]["to"]]["leg_ranks"], {"lexical": 1})
        self.assertEqual(pool[substitutions[2]["to"]]["controlling_rank"], 1)
        self.assertEqual(pool[substitutions[2]["to"]]["authority_tier"], "circuit_published")
        self.assertEqual(self.later_copy_reads, [(self.generation, list(self.later_copy_targets))])
        expected = {"read": len(self.later_copy_targets), "substituted": len(substitutions), "substitutions": substitutions}
        self.assertEqual(body["provenance"]["later_copies"], expected)
        elapsed = body["timings_ms"]["later_copies"]
        self.assertGreater(elapsed, 0)
        row = self.turn_row()
        self.assertEqual(json.loads(row["pool"]), body["pool"])
        self.assertEqual(json.loads(row["provenance"])["later_copies"], expected)
        self.assertEqual(json.loads(row["timings_ms"])["later_copies"], elapsed)

    def test_a_pinned_earlier_copy_keeps_its_own_chunk_when_dense_is_substituted(self) -> None:
        citation = self.empty_retrieval_with_citation()
        earlier, later = later_copy_fixture_id("pin"), later_copy_fixture_id("later pin")
        replies = turn_fixture("objects-msearch.json")
        held = replies["responses"][0]["hits"]["hits"][0]
        held["_id"] = earlier
        cluster = held["_source"]["dupe_cluster"]
        self.upstream_replies[self.msearch_path] = replies
        dense_reply = turn_fixture("dense-grouped.json")
        group = dense_reply["result"]["groups"][0]
        group["id"] = cluster
        group["hits"][0]["payload"].update(chunk_id=earlier, dupe_cluster=cluster)
        dense_reply["result"]["groups"] = [group]
        self.upstream_replies[self.dense_path] = dense_reply
        self.later_copy_targets[earlier] = later, "unpublished"

        response = self.request(payload={**RETRIEVE, "message": citation})

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(self.later_copy_reads, [(self.generation, [earlier])])
        self.assertEqual(body["provenance"]["later_copies"], {
            "read": 1, "substituted": 1, "substitutions": [{"leg": "dense", "rank": 1, "from": earlier, "to": later}],
        })
        self.assertEqual(
            [(entry["chunk_id"], entry["pinned"]) for entry in body["pool"] if entry["dupe_cluster"] == cluster],
            [(earlier, True)],
        )
        self.assertEqual([hit["chunk_id"] for hit in body["final_set"] if hit["seat"] == "pin"][:1], [earlier])

    def test_eval_reporter_cite_pins_the_held_chunk_at_rank_one(self) -> None:
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        exact = ExactObject("case_cite", 0, len(citation), citation)
        adapter = Mock(return_value=CaseCiteExtraction(((exact, "444 U.S. 987"),), ()))
        self.case_extractor = adapter

        reply = turn_fixture("objects-msearch.json")
        held = reply["responses"][0]
        empty_citing = turn_fixture("objects-msearch-empty.json")["responses"][1]
        self.upstream_replies[self.msearch_path] = {**reply, "responses": [held, empty_citing]}
        held_chunk = held["hits"]["hits"][0]["_id"]
        self.assertNotIn(held_chunk, {row["_id"] for row in self.lexical_hits})
        self.assertNotIn(held_chunk, {hit["payload"]["chunk_id"] for group in self.groups for hit in group["hits"]})

        response = self.request(payload={**RETRIEVE, "message": citation})

        self.assertEqual(response.status_code, 200, response.text)
        adapter.assert_called_once_with(citation)
        self.assertEqual(self.requests[self.msearch_path].method, "POST")
        body = response.json()
        first = body["pool"][0]
        self.assertEqual(first["chunk_id"], held_chunk)
        self.assertEqual(first["pool_rank"], 1)
        self.assertIs(first["pinned"], True)
        self.assertEqual(first["object"], 0)
        self.assertEqual(first["authority_tier"], "scotus")
        self.assertEqual(body["provenance"]["out_of_corpus_objects"], [])
        self.assertIs(body["provenance"]["objects"][0]["out_of_corpus"], False)
        self.assertEqual([hit["chunk_id"] for hit in body["final_set"] if hit["seat"] == "pin"], [held_chunk])

        self.keep_supreme_court_hits()
        scoped = self.request(payload={**RETRIEVE, "message": f"{citation} in the First Circuit"})
        self.assertEqual(scoped.status_code, 200, scoped.text)
        body = scoped.json()
        self.assertEqual((body["stage"], body["support_level"], body["final_set"]), ("retrieve", "none", []))
        self.assertEqual([hit["chunk_id"] for hit in body["pool"] if hit["pinned"]], [held_chunk])
        self.assertIs(body["provenance"]["support"]["out_of_corpus_scope"], True)
        self.assertEqual(body["provenance"]["final_set"]["scope_dropped"], len(body["pool"]))

    def test_eval_retrieve_caps_the_exact_object_request_and_reports_unsearched_references(self) -> None:
        references = tuple(f"18 U.S.C. § {number}" for number in range(9901, 9908))
        message = "Fictitious statute lookups for " + "; ".join(references)
        extracted = extract(message)
        self.assertEqual(tuple(obj.text for obj in extracted), references)
        cap = RETRIEVAL_CONFIG["exact_object_cap"]
        assert isinstance(cap, int)
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [empty] * cap}

        response = self.request(payload={**RETRIEVE, "message": message}, private_values=references)

        self.assertEqual(response.status_code, 200, response.text)
        request = self.requests[self.msearch_path]
        searches = [json.loads(line)["query"]["bool"]["filter"] for line in request.content.splitlines()[1::2]]
        self.assertEqual(searches, [
            [{"term": {"cites": {"value": obj.key, "case_insensitive": True}}}] for obj in extracted[:cap]
        ])
        detail = response.json()["provenance"]
        self.assertEqual(detail["legs"]["objects"], {
            "store": "opensearch", "limit": RETRIEVAL_CONFIG["reservations.exact_object"],
            "returned": 0, "searches": cap, "cap": cap, "past_cap": len(references) - cap,
        })
        self.assertEqual([entry["index"] for entry in detail["objects"]], list(range(len(references))))
        self.assertEqual([entry["searched"] for entry in detail["objects"]], [index < cap for index in range(len(references))])
        self.assertEqual([entry["index"] for entry in detail["out_of_corpus_objects"]], list(range(cap)))

    def test_full_turn_reports_references_past_the_cap_without_disclosing_their_text(self) -> None:
        references = tuple(f"18 U.S.C. § {number}" for number in range(9911, 9918))
        message = "Fictitious statute lookups for " + "; ".join(references)
        payload_body = {**FULL_TURN, "message": message}
        cap = RETRIEVAL_CONFIG["exact_object_cap"]
        assert isinstance(cap, int)
        skipped = len(references) - cap
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [empty] * cap}
        text = "The fictitious harbor stayed open."
        self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop"))))]

        emitted = self.read_events(self.request(payload=payload_body, private_values=references))

        searches = self.requests[self.msearch_path].content.splitlines()[1::2]
        self.assertEqual(len(searches), cap)
        phase, = (data for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        detail = phase["retrieval"]["provenance"]
        self.assertEqual(detail["legs"]["objects"]["past_cap"], skipped)
        self.assertEqual([entry["searched"] for entry in detail["objects"]], [True] * cap + [False] * skipped)
        self.assertIn(f"{cap} references not found · {skipped} references not searched", phase["line"])
        _, provenance_block, _ = self.legal_request_messages()[-1]["content"].rsplit("\n\n", 2)
        self.assertEqual(provenance_block.splitlines()[-skipped:], [
            f"The statute identified as object {number} in the question was not searched for by name, "
            "because the question names more references than Legal searches for by name."
            for number in range(cap + 1, len(references) + 1)
        ])
        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", "complete"))
        self.assertEqual(answer["sentences"], [sentence_payload(text)])
        self.assertEqual(answer["parts"], [{
            "kind": "reach",
            "text": f"Legal searched for the first {cap} different references in your question by name "
                    f"and not the {skipped} after them.",
        }])
        self.assertEqual(json.loads(self.turn_row()["provenance"])["legs"]["objects"], detail["legs"]["objects"])

        self.upstream_replies[self.msearch_path] = httpx.Response(503, text=references[-1])
        refused = self.request(payload=payload_body, private_values=references)
        self.assert_refused(refused, 503, "store_unavailable", "objects", pinned=True)

    def test_unmatched_keyed_object_is_unresolved_and_seats_nothing(self) -> None:
        message = "Fictitious statute lookup for 18 U.S.C. § 9999"
        (obj,) = extract(message)
        assert obj.key is not None
        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}
        payload: dict[str, object] = {**RETRIEVE, "message": message}
        private_values = (obj.text, obj.key)

        response = self.request(payload=payload, private_values=private_values)

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        provenance = body["provenance"]
        self.assertEqual(provenance["objects"], [{
            "index": 0, "type": "statute", "start": obj.start, "end": obj.end,
            "pattern_id": obj.pattern_id, "fields": ["cites"], "leg": 0, "hits": {"matched": 0},
            "seats": 0, "final_seats": 0, "out_of_corpus": True, "searched": True,
        }])
        self.assertEqual(provenance["out_of_corpus_objects"], [{
            "index": 0, "type": "statute", "resolved": "unresolved", "citing_hits": 0,
        }])
        self.assertEqual(provenance["fusion"]["pinned"], 0)
        self.assertTrue(all(entry["object"] is None and entry["pinned"] is False for entry in body["pool"]))
        self.assertGreater(body["timings_ms"]["objects"], 0)
        row = self.turn_row()
        self.assertEqual(json.loads(row["out_of_corpus_objects"]), [{"type": "statute", "resolved": "unresolved"}])
        self.assertEqual(json.loads(row["provenance"])["objects"], provenance["objects"])
        self.assertEqual(json.loads(row["pool"]), body["pool"])
        self.assertEqual(json.loads(row["timings_ms"]), body["timings_ms"])

        with patch.dict(self.upstream_replies, {self.msearch_path: httpx.ConnectError(message)}):
            refused = self.request(payload=payload, private_values=private_values)
        self.assert_refused(refused, 503, "store_unavailable", "objects", pinned=True)
        timings = json.loads(self.assert_failed_row("store_unavailable", "objects")["timings_ms"])
        self.assertTrue({"record", "extraction", "embedding"} <= timings.keys())

    def test_citing_hits_seat_an_unresolved_citation_and_a_shared_leg_counts_once(self) -> None:
        citation, indexed = "444 U. S. 987", "444 U.S. 987"  # Fictitious reporter cite.
        message = f"{citation}; {citation}"
        citations = tuple(
            ExactObject("case_cite", start, start + len(citation), citation, pattern_id="fixture/cite@1")
            for start in (0, message.rindex(citation))
        )
        self.case_extractor = Mock(return_value=CaseCiteExtraction(tuple((obj, indexed) for obj in citations), ()))
        reply = turn_fixture("objects-msearch.json")
        empty_held = turn_fixture("objects-msearch-empty.json")["responses"][0]
        citing = reply["responses"][1]
        responses = [empty_held, citing]
        self.upstream_replies[self.msearch_path] = {**reply, "responses": responses}
        citing_rows = citing["hits"]["hits"]
        cap = 1

        response = self.request(
            payload={**RETRIEVE, "message": message, "overrides": {"pool_cap": cap}},
            private_values=(citation, indexed),
        )

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        provenance = body["provenance"]
        self.assertEqual(provenance["objects"], [
            {
                "index": index, "type": obj.type, "start": obj.start, "end": obj.end,
                "pattern_id": obj.pattern_id, "fields": ["caption", "cites"], "leg": 0,
                "hits": {"held": 0, "citing": len(citing_rows)},
                "seats": cap if index == 0 else 0, "final_seats": cap, "out_of_corpus": True, "searched": True,
            }
            for index, obj in enumerate(citations)
        ])
        self.assertEqual(provenance["out_of_corpus_objects"], [
            {"index": index, "type": obj.type, "resolved": "unresolved",
             "citing_hits": len(citing_rows), "snapshot": "undecided"}
            for index, obj in enumerate(citations)
        ])
        self.assertEqual(provenance["legs"]["objects"], {
            "store": "opensearch", "limit": RETRIEVAL_CONFIG["reservations.exact_object"],
            "returned": len(citing_rows), "searches": len(responses),
            "cap": RETRIEVAL_CONFIG["exact_object_cap"], "past_cap": 0,
        })
        self.assertEqual(provenance["fusion"]["pinned"], cap)
        self.assertEqual(provenance["fusion"]["pinned_cut"], len(citing_rows) - cap)

        # The shared leg is seated once: a second occurrence takes no reservation of its own.
        one_seat = self.request(
            payload={**RETRIEVE, "message": message, "overrides": {"reservations.exact_object": 1}},
            private_values=(citation, indexed),
        )
        self.assertEqual(one_seat.status_code, 200, one_seat.text)
        seated = one_seat.json()
        self.assertGreater(len(citing_rows), 1)
        self.assertEqual([obj["seats"] for obj in seated["provenance"]["objects"]], [1, 0])
        self.assertEqual(seated["provenance"]["fusion"]["pinned"], 1)
        self.assertEqual([entry["object"] for entry in seated["pool"] if entry["pinned"]], [0])
        (first,) = body["pool"]
        self.assertEqual(first["chunk_id"], citing_rows[0]["_id"])
        self.assertEqual(first["pool_rank"], 1)
        self.assertIs(first["pinned"], True)
        self.assertEqual(first["object"], 0)

    def test_reporter_cite_with_only_citing_hits_distinguishes_a_scoped_miss(self) -> None:
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        exact = ExactObject("case_cite", 0, len(citation), citation)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(((exact, None),), ()))
        reply = turn_fixture("objects-msearch.json")
        empty_held = turn_fixture("objects-msearch-empty.json")["responses"][0]
        citing = reply["responses"][1]
        kept = [row for row in citing["hits"]["hits"] if row["_source"]["court"] in self.settings.courts_circuit]
        citing["hits"]["hits"] = kept
        citing["hits"]["total"]["value"] = len(kept)
        self.assertTrue(kept)
        self.upstream_replies[self.msearch_path] = {**reply, "responses": [empty_held, citing]}

        for suffix, resolved in (("", "unresolved"), (" under the Eleventh Circuit", "unresolved_in_scope")):
            with self.subTest(resolved=resolved):
                response = self.request(
                    payload={**RETRIEVE, "message": f"{citation} and a fictitious appeal{suffix}"},
                    private_values=(citation,),
                )
                self.assertEqual(response.status_code, 200, response.text)
                reply_body = response.json()
                (entry,) = reply_body["provenance"]["objects"]
                self.assertIs(entry["out_of_corpus"], True)
                self.assertEqual(entry["seats"], len(kept))
                self.assertEqual(reply_body["provenance"]["out_of_corpus_objects"], [
                    {"type": "case_cite", "index": 0, "resolved": resolved, "citing_hits": len(kept), "snapshot": "undecided"},
                ])
                self.assertEqual([hit["chunk_id"] for hit in reply_body["pool"] if hit["pinned"]], [row["_id"] for row in kept])

    def snapshot_citation_message(self) -> tuple[str, tuple[str, ...]]:
        pinned = date.fromisoformat(self.searched_fixture_corpus((self.lockfile,)).case_law_date)
        reporter = "Fict. Violet Snapshot Rep."
        newest = 87654
        year_only = f"{newest + 1} {reporter} 321"
        dated = "321 Fict. Copper Date Rep. 456"
        later = pinned + timedelta(days=1)
        unknown = "fictional-unlisted-court"
        message = f"[FICTIONAL TEST ONLY] {year_only} ({pinned.year}); {dated} ({later:%b %d, %Y})."
        cites = tuple(
            ExactObject("case_cite", start, start + len(spelling), spelling)
            for spelling in (year_only, dated) for start in (message.index(spelling),)
        )
        facts = (
            CaseCiteFacts(court=self.opinion_court, year=pinned.year, volume=str(newest + 1), reporter=reporter),
            CaseCiteFacts(court=unknown, year=later.year, full_date=later, volume="321", reporter="Fict. Copper Date Rep."),
        )
        extraction = CaseCiteExtraction(
            tuple((obj, obj.text) for obj in cites), (), dict(zip(cites, facts, strict=True)),
        )
        self.case_extractor = lambda text: extraction if text == message else CaseCiteExtraction((), ())
        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"] * len(cites)}
        self.snapshot_volume_rows = ((reporter, Decimal(newest)),)
        return message, (message, year_only, dated, reporter, unknown)

    def test_live_and_named_turns_share_the_read_and_keep_wait_out_of_answer_timings(self) -> None:
        message, private_values = self.snapshot_citation_message()
        app = self.app(self.settings)
        cache_wait = snapshotvolumes.SnapshotVolumeCache.wait

        async def release_then_wait(
            cache: snapshotvolumes.SnapshotVolumeCache, labels: Sequence[str], **bound: float,
        ) -> Mapping[str, int] | None:
            # The read finishes only once a turn waits, so the first turn finds it under way.
            assert self.snapshot_volume_release is not None
            self.snapshot_volume_release.set()
            return await cache_wait(cache, labels, **bound)

        async def run() -> list[tuple[httpx.Response, dict[str, Any], dict[str, Any]]]:
            self.snapshot_volume_release = asyncio.Event()
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture-api",
            ) as client:
                headers = self.headers(self.settings)
                with patch.dict(self.upstream_replies):
                    self.empty_retrieval_legs()
                    fixed = await client.post("/turn", headers=headers, json={"message": message})
                fixed_row, fixed_audit = self.turn_row(), self.audit_row()
                self.requests.clear()
                self.dispatch.reset_mock()
                self.audit_connection.reset_mock()
                self.audit_connect.reset_mock()
                generated = await client.post("/turn", headers=headers, json={"message": message, "generation": self.generation})
                return [(fixed, fixed_row, fixed_audit), (generated, self.turn_row(), self.audit_row())]

        with (
            self.assertLogs(level="INFO") as logged,
            patch.object(snapshotvolumes.SnapshotVolumeCache, "wait", release_then_wait),
        ):
            turns = asyncio.run(run())
        courts, dates = read_court_file(self.settings.courts_file).pinned_corpus((self.lockfile,))
        self.assertEqual(self.snapshot_volume_reads, [(sorted(dates), sorted(courts))])
        base = {"type": "case_cite", "resolved": "unresolved", "snapshot": "after"}
        expected = [{**base, "court": self.opinion_court}, base]
        # The first turn finds the read under way and waits; the second finds it finished.
        waits: tuple[dict[str, float], ...] = ({"snapshot_volumes": 1000.0}, {})
        for (response, row, audit), end, wait in zip(turns, ("abstained", "complete"), waits, strict=True):
            with self.subTest(end=end):
                events = self.read_events(response)
                kind, answer = events[-1]
                self.assertEqual((kind, answer["end"], row["outcome"]), ("answer", end, end))
                retrieval = next(item["retrieval"] for kind, item in events if kind == "phase" and item["stage"] == "retrieve")
                # The row's timing is measured against the fixture's one-second clock.
                self.assertEqual(json.loads(row["timings_ms"]), {**answer["timings_ms"], **wait})
                self.assertNotIn("snapshot_volumes", answer["timings_ms"])
                self.assertNotIn("snapshot_volumes", retrieval["timings_ms"])
                self.assertEqual(json.loads(row["out_of_corpus_objects"]), expected)
                self.assertEqual(retrieval["provenance"]["out_of_corpus_objects"], [
                    {"index": index, **entry, "citing_hits": 0} for index, entry in enumerate(expected)
                ])
                public_events = response.text
                if end == "abstained":
                    _, first, second, *_ = private_values
                    references = f"{first} and {second}"
                    paragraph = f"Looked for: {references}. Not found in GIDEON's corpus: {references}."
                    self.assertEqual(answer["text"].split("\n\n")[1], paragraph)
                    self.assertEqual(response.text.count(paragraph), 1)
                    public_events = response.text.replace(paragraph, "")
                for value in private_values:
                    self.assertNotIn(value, public_events)
                    self.assertNotIn(value, repr((row, audit, logged.output)))

    def test_failed_snapshot_read_preserves_court_and_verdicts_that_need_no_volume(self) -> None:
        message, private_values = self.snapshot_citation_message()
        sentinel = "[FICTIONAL TEST ONLY] private snapshot database diagnostic"
        self.snapshot_volume_rows = OperationalError(sentinel)
        with self.assertLogs(snapshotvolumes.__name__, level="WARNING") as logged:
            response = self.request(payload={**RETRIEVE, "message": message}, private_values=(*private_values, sentinel))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(logged.output, [f"WARNING:{snapshotvolumes.__name__}:snapshot volumes read failed error=OperationalError"])
        row = self.turn_row()
        base = {"type": "case_cite", "resolved": "unresolved"}
        self.assertEqual(json.loads(row["out_of_corpus_objects"]), [
            {**base, "court": self.opinion_court}, {**base, "snapshot": "after"},
        ])
        # A read that failed before the turn's wait cost the turn no wait.
        self.assertNotIn("snapshot_volumes", json.loads(row["timings_ms"]))
        self.assertNotIn("snapshot_volumes", response.json()["timings_ms"])

    @unittest.skipUnless(EYECITE_AVAILABLE, "eyecite runs only inside the pinned image")
    def test_snapshot_rows_follow_the_cites_own_parentheticals(self) -> None:
        from gideon.casecite.adapter import extract_turn_case_cites

        self.case_extractor = extract_turn_case_cites
        fixture = turn_fixture("courts.json")
        fixture["lockfiles"][self.lockfile]["case_law_date"] = "2026-09-30"
        fixture["courts"]["ca6"] = {
            **fixture["courts"]["ca11"], "circuit": "ca6", "name": "Court of Appeals for the Sixth Circuit",
        }
        path = self.settings.record.password_file.with_name("courts.json")
        path.write_text(json.dumps(fixture), encoding="utf-8")
        settings = replace(self.settings, courts_file=path)
        empty = turn_fixture("objects-msearch-empty.json")
        base = {"type": "case_cite", "resolved": "unresolved"}
        # The known circuit in the court file lets the second citation carry its court id.
        for text, expected in (
            ("601 U.S. 111 (Nov. 2, 2026)", ({**base, "snapshot": "after", "court": "scotus"},)),
            (
                "Compare 123 F.3d 456 and 100 F.4th 789 (6th Cir. Nov. 2, 2026)",
                ({**base, "snapshot": "undecided"}, {**base, "snapshot": "after", "court": "ca6"}),
            ),
            (
                "123 F.3d 456 (en banc). See 100 F.4th 789 (6th Cir. 2025)",
                ({**base, "snapshot": "undecided"}, {**base, "snapshot": "before", "court": "ca6"}),
            ),
            (
                "601 U.S. 111, 605 U.S. 300 (Nov. 2, 2026)",
                ({**base, "snapshot": "undecided"}, {**base, "snapshot": "after", "court": "scotus"}),
            ),
            (
                "601 U.S. 111, 145 S. Ct. 987 (Nov. 2, 2026)",
                ({**base, "snapshot": "after", "court": "scotus"},) * 2,
            ),
        ):
            with self.subTest(text=text):
                message = f"[FICTIONAL TEST ONLY] {text}"
                self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"] * len(expected)}
                response = self.request(settings=settings, payload={**RETRIEVE, "message": message}, private_values=(text,))
                self.assertEqual(response.status_code, 200, response.text)
                row = self.turn_row()
                self.assertEqual(json.loads(row["out_of_corpus_objects"]), list(expected))
                self.assertNotIn("snapshot_volumes", json.loads(row["timings_ms"]))

    def test_full_turn_reports_the_reference_left_without_evidence_by_the_budget(self) -> None:
        citations = ("444 U. S. 987", "444 U. S. 988")  # Fictitious reporter cites.
        message = f"How would the FiRsT CiR. or Eleventh Circuit read {citations[0]} and {citations[1]}?"
        exact = tuple(
            (ExactObject("case_cite", start, start + len(cite), cite), None)
            for cite in citations for start in (message.index(cite),)
        )
        self.case_extractor = lambda _: CaseCiteExtraction(exact, ())
        self.empty_retrieval_legs()
        reply = turn_fixture("objects-msearch.json")
        empty_held = turn_fixture("objects-msearch-empty.json")["responses"][0]
        citing = reply["responses"][1]
        citing_rows = citing["hits"]["hits"]
        single_hit = {**citing["hits"], "total": {**citing["hits"]["total"], "value": 1}}
        reply["responses"] = [
            response for citing_row in citing_rows
            for response in (empty_held, {**citing, "hits": {**single_hit, "hits": [citing_row]}})
        ]
        self.upstream_replies[self.msearch_path] = reply
        text = "The fictitious harbor stayed open."
        self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop"))))]

        token_budget = self.passage_doc["_source"]["token_count"]
        emitted = self.read_events(self.request(payload={
            "message": message, "overrides": {"context_budget_tokens": token_budget},
        }))

        phase, = (data for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        retrieval = phase["retrieval"]
        self.assertEqual([hit["chunk_id"] for hit in retrieval["pool"]], [row["_id"] for row in citing_rows])
        self.assertEqual([hit["chunk_id"] for hit in retrieval["final_set"]], [citing_rows[0]["_id"]])
        self.assertEqual([obj["hits"]["citing"] for obj in retrieval["provenance"]["objects"]], [1, 1])
        self.assertEqual(retrieval["provenance"]["final_set"]["objects_unseated"], [1])
        absent_court = "ca1"
        self.assertEqual(retrieval["provenance"]["filters"]["user_stated_scope"]["out_of_corpus"], [absent_court])
        installed_court, = self.settings.courts_circuit
        courts = turn_fixture("courts.json")["courts"]
        court_name = courts[absent_court]["name"]
        self.assertEqual(
            phase["line"],
            f"Searched {self.lockfile} · limited to {court_name}, {courts[installed_court]['name']}"
            f" · {court_name} is outside the corpus · {len(citations)} references not found"
            " · 1 reference left out for length · 1 passage",
        )
        _, provenance_block, _ = self.legal_request_messages()[-1]["content"].rsplit("\n\n", 2)
        self.assertEqual(provenance_block.splitlines()[3:], [
            stated_scope_line(
                (court_name, courts[installed_court]["name"]),
                tuple(courts[court]["name"] for court in (*self.settings.courts_scotus, installed_court)),
                version=RELEASE,
            ),
            "The case citation identified as object 1 in the question was not found in the courts searched."
            " At least one passage in the evidence cites it.",
            "The case citation identified as object 2 in the question was not found in the courts searched.",
            f"The court you named, {court_name}, is outside GIDEON's corpus.",
            "Passages were found for the case citation identified as object 2 in the question, but none fit in the evidence.",
        ])
        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", "complete"))
        reach, = (part["text"] for part in answer["parts"] if part["kind"] == "reach")
        self.assertIn("Legal found passages for one reference in your question that were too long to include.", reach)

    def test_missing_adapter_logs_one_startup_warning_and_refuses_extraction(self) -> None:
        self.case_extractor = None
        with (
            patch.object(objects, "load_case_adapter", return_value=None) as load,
            self.assertLogs("gideon.api.startup", level="WARNING") as startup,
        ):
            response = self.request()
        load.assert_called_once_with()
        warning, = startup.records
        self.assertEqual(warning.getMessage(), "Could not load gideon.casecite.adapter")
        self.assert_refused(response, 503, "extraction_unavailable", "extraction", pinned=None)
        self.assertEqual(self.requests, {})

    def test_adapter_exception_and_contract_violation_refuse_extraction(self) -> None:
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        invalid = ExactObject("case_cite", 0, len(citation), citation, key="fixture/invalid-case-key")
        for kind, adapter in (
            ("exception", Mock(side_effect=RuntimeError(citation))),
            ("contract", Mock(return_value=CaseCiteExtraction(((invalid, None),), ()))),
        ):
            with self.subTest(kind=kind):
                self.case_extractor = adapter
                response = self.request(payload={**RETRIEVE, "message": citation}, private_values=(citation,))
                adapter.assert_called_once_with(citation)
                self.assert_refused(response, 500, "extraction_failed", "extraction", pinned=None)
                self.assertEqual(self.requests, {})

    def test_expired_extraction_bound_refuses_the_turn(self) -> None:
        adapter = Mock(return_value=CaseCiteExtraction((), ()))
        self.case_extractor = adapter
        with patch.object(objects, "EXTRACTION_TIMEOUT_SECONDS", 0):
            response = self.request()
        self.assert_refused(response, 504, "retrieval_timeout", "extraction", pinned=None)
        adapter.assert_not_called()
        self.assertEqual(self.requests, {})

    def test_object_search_refusals_drop_citation_diagnostics(self) -> None:
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        obj = ExactObject("case_cite", 0, len(citation), citation)

        def emit_diagnostics(_: str) -> CaseCiteExtraction:
            warnings.warn_explicit(citation, UserWarning, "fictional.py", 1, module="eyecite.fixture")
            logging.getLogger("eyecite.fixture").error("Fictitious citation diagnostic %s", citation)
            return CaseCiteExtraction(((obj, None),), ())

        adapter = Mock(side_effect=emit_diagnostics)
        module = ModuleType("gideon.casecite.adapter")
        module.__dict__["extract_turn_case_cites"] = adapter
        module.__dict__["find_citations"] = self.citation_finder
        self.case_extractor = None
        caught = self.enterContext(warnings.catch_warnings(record=True))
        warnings.simplefilter("always")
        for name in objects.CITATION_LOGGERS:
            logger = logging.getLogger(name)
            self.enterContext(patch.object(logger, "handlers", logger.handlers.copy()))
            self.enterContext(patch.object(logger, "propagate", logger.propagate))
        self.enterContext(patch.dict(sys.modules, {module.__name__: module}))

        reply = turn_fixture("objects-msearch.json")
        self.upstream_replies[self.msearch_path] = reply
        payload: dict[str, object] = {**RETRIEVE, "message": citation}
        response = self.request(payload=payload, private_values=(citation,))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["provenance"]["objects"][0]["type"], "case_cite")

        invalid = invalid_msearch_replies(reply)
        for label, bad_reply in invalid.items():
            with self.subTest(reply=label), patch.dict(self.upstream_replies, {self.msearch_path: bad_reply}):
                response = self.request(payload=payload, private_values=(citation,))
                self.assert_refused(response, 502, "store_reply_invalid", "objects", pinned=True)

        for path, word in ((self.msearch_path, "objects"), (self.lexical_path, "lexical")):
            with self.subTest(leg=word), patch.dict(self.upstream_replies, {path: httpx.Response(503, text=citation)}):
                response = self.request(payload=payload, private_values=(citation,))
                self.assert_refused(response, 503, "store_unavailable", word, pinned=True)

        lexical_reply = {**turn_fixture("lexical-collapsed.json"), "timed_out": True}
        with patch.dict(self.upstream_replies, {self.lexical_path: lexical_reply}):
            response = self.request(payload=payload, private_values=(citation,))
        self.assert_refused(response, 502, "store_reply_invalid", "lexical", pinned=True)
        self.assertEqual(adapter.call_count, len(invalid) + 4)
        self.assertEqual(caught, [])

    def test_object_and_lexical_request_deadlines_name_the_expired_leg(self) -> None:
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        obj = ExactObject("case_cite", 0, len(citation), citation)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(((obj, None),), ()))
        self.upstream_replies[self.msearch_path] = turn_fixture("objects-msearch.json")
        respond = self.upstream
        cancelled = []
        for leg, path, word in (
            (objectleg, self.msearch_path, "objects"), (lexical, self.lexical_path, "lexical"),
        ):
            async def stall(request: httpx.Request, stall_path: str = path) -> httpx.Response:
                if request.url.path == stall_path:
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.append(stall_path)
                    raise AssertionError("Fictitious store unexpectedly resumed.")
                return respond(request)

            with (
                self.subTest(leg=word),
                patch.object(self, "upstream", stall),
                patch.object(leg, "search", partial(leg.search, timeout=0)),
            ):
                response = self.request(payload={**RETRIEVE, "message": citation}, private_values=(citation,))
                self.assert_refused(response, 504, "retrieval_timeout", word, pinned=True)
        self.assertEqual(cancelled, [self.msearch_path, self.lexical_path])

    def test_eval_pool_cap_updates_pool_provenance_and_config_hash(self) -> None:
        cap = 3
        reservation = len(self.controlling_groups)
        overrides = {"pool_cap": cap, "reservations.controlling": reservation}
        lexical = turn_fixture("lexical-collapsed.json")
        # Put the out-of-circuit hit first in the lexical leg so it takes the unmarked place.
        *home_hits, outsider = lexical["hits"]["hits"]
        lexical["hits"]["hits"] = [outsider, *home_hits]
        with patch.dict(self.upstream_replies, {self.lexical_path: lexical}):
            uncapped = self.request()
            self.assertEqual(uncapped.status_code, 200, uncapped.text)
            original = uncapped.json()
            response = self.request(payload={**RETRIEVE, "overrides": overrides})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertLess(cap, len(original["pool"]))
        seats = {
            group["hits"][0]["payload"]["chunk_id"]: rank
            for rank, group in enumerate(self.controlling_groups, start=1)
        }
        kept = {*seats, outsider["_id"]}
        self.assertFalse(seats.keys() <= {entry["chunk_id"] for entry in original["pool"][:cap]})
        self.assertEqual([entry["chunk_id"] for entry in body["pool"]], [
            entry["chunk_id"] for entry in original["pool"] if entry["chunk_id"] in kept
        ])
        self.assertEqual({
            entry["chunk_id"]: entry["controlling_rank"] for entry in body["pool"] if entry["reserved"] == "controlling"
        }, seats)
        (persuasive,) = [entry for entry in body["pool"] if entry["chunk_id"] == outsider["_id"]]
        self.assertEqual((persuasive["authority_tier"], persuasive["reserved"], persuasive["controlling_rank"]),
                         ("persuasive", None, None))
        self.assertEqual(json.loads(self.requests["controlling"].content)["limit"], reservation)
        self.assertEqual(body["provenance"]["legs"]["controlling"]["limit"], reservation)
        config = effective_config(overrides, reranker=False)
        assert not isinstance(config, OverrideRefusal)
        self.assertEqual(body["retrieval_config_hash"], turn_hash(config))
        row = self.turn_row()
        self.assertEqual(json.loads(row["pool"]), body["pool"])
        self.assertEqual(row["retrieval_config_hash"], body["retrieval_config_hash"])
        self.assertNotEqual(row["retrieval_config_hash"], original["retrieval_config_hash"])
        self.assertEqual(json.loads(row["overrides"]), overrides)
        clusters = {group["id"] for group in self.groups} | {
            row["_source"]["dupe_cluster"] for row in self.lexical_hits
        }
        self.assertEqual(body["provenance"]["fusion"]["after_collapse"], len(clusters))
        self.assertEqual(body["provenance"]["fusion"]["cut"], len(clusters) - cap)
        self.assertEqual(body["provenance"]["fusion"]["reserved_cut"], 0)

    def test_retrieve_hash_changes_when_one_research_setting_changes(self) -> None:
        shipped = self.request()
        self.assertEqual(shipped.status_code, 200, shipped.text)
        shipped_hash = shipped.json()["retrieval_config_hash"]
        self.assertEqual(shipped_hash, self.turn_row()["retrieval_config_hash"])

        max_tokens = RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        with patch.object(research, "RESEARCH_CONFIG", {**RESEARCH_CONFIG, "max_tokens": max_tokens + 1}):
            changed = self.request()
            expected_hash = baselines.expected_config_hash(None, reranker=False)

        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["retrieval_config_hash"], expected_hash)
        self.assertEqual(self.turn_row()["retrieval_config_hash"], expected_hash)
        self.assertNotEqual(shipped_hash, expected_hash)

    def test_vector_requests_follow_the_collapse_override(self) -> None:
        path = self.dense_path.removesuffix("/groups")
        replies = {
            key: {"status": "ok", "result": {"points": [group["hits"][0] for group in groups]}}
            for key, groups in ((path, self.groups), ("controlling", self.controlling_groups))
        }
        with patch.dict(self.upstream_replies, replies):
            response = self.request(payload={**RETRIEVE, "overrides": {"collapse": "off"}})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.later_copy_reads, [])
        body = response.json()
        self.assertEqual(body["provenance"]["later_copies"], {"read": 0, "substituted": 0, "substitutions": []})
        self.assertEqual(body["timings_ms"]["later_copies"], 0)
        for key in (path, "controlling"):
            request = self.requests[key]
            self.assertEqual(request.url.path, path)
            self.assertTrue({"group_by", "group_size"}.isdisjoint(json.loads(request.content)))

    def test_both_vector_requests_follow_the_effective_rescore_settings(self) -> None:
        shipped = self.request()
        self.assertEqual(shipped.status_code, 200, shipped.text)
        shipped_hash = shipped.json()["retrieval_config_hash"]
        both_legs = (self.dense_path, "controlling")
        shipped_bodies = {key: json.loads(self.requests[key].content) for key in both_legs}
        for body in shipped_bodies.values():
            self.assertEqual(body["params"], {
                "quantization": {"rescore": True, "oversampling": RETRIEVAL_CONFIG["dense.oversampling"]},
            })

        off = self.request(payload={**RETRIEVE, "overrides": {"dense.rescore": "off"}})
        self.assertEqual(off.status_code, 200, off.text)
        off_hash = off.json()["retrieval_config_hash"]
        self.assertNotEqual(off_hash, shipped_hash)
        self.assertEqual(self.turn_row()["retrieval_config_hash"], off_hash)
        for key in both_legs:
            self.assertEqual(json.loads(self.requests[key].content), {
                field: value for field, value in shipped_bodies[key].items() if field != "params"
            })

        factor = 1.0
        rescored = self.request(payload={**RETRIEVE, "overrides": {"dense.oversampling": factor}})
        self.assertEqual(rescored.status_code, 200, rescored.text)
        for key in both_legs:
            self.assertEqual(json.loads(self.requests[key].content), {
                **shipped_bodies[key], "params": {"quantization": {"rescore": True, "oversampling": factor}},
            })

    def test_space_mismatches_name_the_reason_without_a_dense_request(self) -> None:
        cases: tuple[tuple[str, Settings, dict[str, object]], ...] = (
            ("generation", replace(self.settings, embed_space="fixture-other-space"), {}),
            ("repository", replace(self.settings, embed_repository="fixture-owner/other-model"), {}),
            ("width", replace(self.settings, embed_dimensions=self.settings.embed_dimensions + 1), {}),
            ("listing", self.settings, {"/v1/models": {"data": []}}),
        )
        for reason, settings, replies in cases:
            with self.subTest(reason=reason), patch.dict(self.upstream_replies, replies):
                payload = {**RETRIEVE, "generation": self.generation} if reason == "generation" else RETRIEVE
                response = self.request(settings=settings, payload=payload)
                self.assert_refused(response, 503, "embedder_outside_space", reason, pinned=True)
                timings = json.loads(self.assert_failed_row("embedder_outside_space", reason)["timings_ms"])
                self.assertGreater(timings["record"], 0)
                self.assertGreater(timings["embedding"], 0)
                self.assertNotIn("dense", timings)
                self.assertNotIn("controlling", timings)
                self.assertNotIn("fusion", timings)
                self.assertNotIn(httpx.URL(settings.qdrant_url).host, {request.url.host for request in self.requests.values()})

    def test_named_generation_is_kept_in_the_reply_and_turn_row(self) -> None:
        name, collection, space, lockfiles, _ = self.live_rows[0]
        response = self.request(payload={**RETRIEVE, "generation": name})
        self.assertEqual(response.status_code, 200, response.text)
        self.cursor.execute.assert_awaited_once()
        self.assertEqual(self.cursor.execute.await_args.args[1:], ((TURN_COLLECTION, name),))
        self.assertEqual(response.json()["generation"], {
            "gen_id": name, "collection": collection, "lockfiles": lockfiles, "embedding_space": space,
        })
        row = self.turn_row()
        self.assertEqual((row["generation_id"], json.loads(row["corpus_lockfiles"]), row["embedding_space"]), (
            name, lockfiles, space,
        ))

    def test_missing_or_ambiguous_generation_refuses_without_a_pool(self) -> None:
        rows: tuple[LiveRow, ...] = (*self.live_rows, (
            "fixture-second-generation", TURN_COLLECTION, self.settings.embed_space, [self.lockfile], FICTITIOUS_PIPELINE,
        ))
        for state, live_rows in (("no_live_generation", ()), ("ambiguous_generation", rows)):
            with self.subTest(state=state):
                response = self.request(rows=live_rows)
                self.assert_refused(response, 503, state)
                if state == "no_live_generation":
                    self.assertEqual(response.json()["error"]["message"], notice.SEARCH_UNAVAILABLE)
                row = self.assert_failed_row(state)
                self.assertEqual(row["stop_after"], "retrieve")
                self.assertEqual(json.loads(row["provenance"]), {"history": _NO_HISTORY_BEFORE_STRIP, "carry": _NO_PARENT_THREAD})
                self.assertNotIn("history", json.loads(row["timings_ms"]))
                self.assertEqual(self.requests, {})

    def test_lockfile_outside_release_refuses_only_the_scoped_turn(self) -> None:
        missing = "corpus-2099-04-13"
        rows: tuple[LiveRow, ...] = ((self.generation, TURN_COLLECTION, self.settings.embed_space, [missing], FICTITIOUS_PIPELINE),)
        court = "Eleventh Circuit"
        scoped = {**RETRIEVE, "message": f"A fictitious appeal in the {court}"}
        for body in (scoped, {**scoped, "generation": self.generation}):
            with self.subTest(named="generation" in body):
                response = self.request(rows=rows, private_values=(court,), payload=body)
                self.assert_refused(response, 503, "lockfile_outside_release", pinned=True)
                self.assertEqual(response.json()["error"]["message"], notice.FAILED_TURN)
                self.assertEqual(self.requests, {})
                row = self.assert_failed_row("lockfile_outside_release")
                self.assertEqual(row["generation_id"], self.generation)
                self.assertEqual(json.loads(row["provenance"]), {"history": _NO_HISTORY_BEFORE_STRIP, "carry": _NO_PARENT_THREAD})
                self.assertIsNone(row["pool"])

        response = self.request(rows=rows)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["generation"]["lockfiles"], [missing])
        self.assertIsNone(response.json()["provenance"]["filters"]["user_stated_scope"])
        self.assertEqual(self.snapshot_volume_reads, [])
        self.assertEqual(self.turn_row()["outcome"], "reply")

    def test_citation_prior_refuses_an_unscoped_turn_whose_lockfile_is_outside_the_release(self) -> None:
        rows: tuple[LiveRow, ...] = (
            (self.generation, TURN_COLLECTION, self.settings.embed_space, ["corpus-2099-04-13"], FICTITIOUS_PIPELINE),
        )
        settings = self.reranker_settings(lambda _: httpx.Response(200, json=turn_fixture("rerank-under-floor.json")))
        response = self.request(rows=rows, settings=settings, payload={**RETRIEVE, "overrides": {"citation_prior": "on"}})
        self.assert_refused(response, 503, "lockfile_outside_release", pinned=True)
        self.assertEqual(self.prior_reads, [])
        self.assert_failed_row("lockfile_outside_release")

    def test_record_read_and_deadline_refusals_write_failed_rows(self) -> None:
        missing_password = replace(self.settings.record, password_file=self.settings.record.password_file.with_suffix(".absent"))
        settings = replace(self.settings, record=missing_password)
        self.assert_refused(self.request(settings=settings), 503, "record_unavailable")
        self.assert_failed_row("record_unavailable")

        async def pending_read(_: str, __: tuple[str, ...]) -> None:
            await asyncio.Future()

        connection, cursor = record_with_rows(self.live_rows)
        cursor.execute.side_effect = pending_read
        with (
            patch.object(endpoint, "read_generation", partial(read_generation, timeout=0)),
            patch(f"{__name__}.record_with_rows", return_value=(connection, cursor)),
        ):
            self.assert_refused(self.request(), 504, "retrieval_timeout", "record")
        self.assert_failed_row("retrieval_timeout", "record")

    def test_opinion_read_refusals_preserve_evidence_before_any_stream_or_generator_request(self) -> None:
        baseline = self.request()
        self.assertEqual(baseline.status_code, 200, baseline.text)
        retrieval = baseline.json()
        self.assertTrue(retrieval["final_set"])
        self.assertIn(retrieval["support_level"], ("ok", "thin"))

        async def unavailable(_: Sequence[str]) -> Sequence[OpinionRow]:
            raise OperationalError(self.opinion_name)

        async def stalled(_: Sequence[str]) -> Sequence[OpinionRow]:
            return await asyncio.Future()

        async def missing(_: Sequence[str]) -> Sequence[OpinionRow]:
            return ()

        for state, status, rows in (
            ("record_unavailable", 503, unavailable),
            ("retrieval_timeout", 504, stalled),
            ("record_reply_invalid", 502, missing),
        ):
            sent: list[Message] = []
            deadline = (
                patch.object(endpoint, "read_opinions", new=partial(read_opinions, timeout=0))
                if rows is stalled else nullcontext()
            )
            with self.subTest(state=state), patch.object(self, "opinion_rows", new=rows), deadline:
                response = self.request(payload=FULL_TURN, on_send=sent.append, private_values=(self.opinion_name,))
                self.assert_refused(response, status, state, "opinions", pinned=True)
                self.assertEqual([message["type"] for message in sent], ["http.response.start", "http.response.body"])
                self.assertEqual(self.engine_requests, [])
                row = self.assert_failed_row(state, "opinions", sent_count=0)
                self.assertEqual(json.loads(row["evidence"]), retrieval["final_set"])
                self.assertEqual(row["support_level"], retrieval["support_level"])
                self.assertGreater(json.loads(row["timings_ms"])["opinions"], 0)

    def test_later_copy_record_failures_refuse_before_passages_or_pool(self) -> None:
        sentinel = "Fictitious later-copy diagnostic"

        async def unavailable(_: Sequence[str]) -> Sequence[tuple[str, str, str]]:
            raise OperationalError(sentinel)

        async def stalled(_: Sequence[str]) -> Sequence[tuple[str, str, str]]:
            return await asyncio.Future()

        async def invalid(chunk_ids: Sequence[str]) -> Sequence[tuple[str, str, str]]:
            return ((chunk_ids[0], sentinel, "published"),)

        for state, status, rows in (
            (State.RECORD_UNAVAILABLE, 503, unavailable),
            (State.RETRIEVAL_TIMEOUT, 504, stalled),
            (State.RECORD_REPLY_INVALID, 502, invalid),
        ):
            deadline = (
                patch.object(latercopy, "read_later_copies", new=partial(latercopy.read_later_copies, timeout=0))
                if rows is stalled else nullcontext()
            )
            with self.subTest(state=state), patch.object(self, "later_copy_rows", new=rows), deadline:
                response = self.request(payload={**RETRIEVE, "generation": self.generation}, private_values=(sentinel,))
                self.assert_refused(response, status, state, "later_copies", pinned=True)
                row = self.assert_failed_row(state, "later_copies")
                self.assertIsNone(row["pool"])
                self.assertIsNone(row["evidence"])
                self.assertNotIn("fusion", json.loads(row["timings_ms"]))
                self.assertNotIn(self.mget_path, self.requests)

    def test_failed_treatment_read_refuses_before_the_stream_or_generator_request(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        sentinel = "Fictitious treatment statement diagnostics"
        self.treatment_rows = OperationalError(sentinel)
        sent: list[Message] = []
        response = self.request(payload=FULL_TURN, on_send=sent.append, private_values=(sentinel,))

        self.assert_refused(response, 503, "record_unavailable", "treatment", pinned=True)
        self.assertEqual([message["type"] for message in sent], ["http.response.start", "http.response.body"])
        self.assertEqual(self.engine_requests, [])
        row = self.assert_failed_row("record_unavailable", "treatment")
        self.assertTrue(json.loads(row["evidence"]))
        self.assertIsNone(row["gate_report"])
        timings = json.loads(row["timings_ms"])
        self.assertGreater(timings["opinions"], 0)
        self.assertGreater(timings["treatment"], 0)
        self.assertNotIn("canonical", timings)
        assert self.treatment_cursor is not None
        self.assertEqual(self.treatment_cursor.execute.await_args_list, [
            call(risk._PIPELINE_SQL, (self.generation,)), call(risk._PATTERN_SET_SQL, (self.generation,)),
            call(risk._TREATMENT_SQL, (self.generation, [self.opinion_cluster_id])),
        ])

    def test_panel_builder_refusal_is_a_content_free_internal_error_before_streaming(self) -> None:
        sentinel = "Fictitious treatment panel builder diagnostic"
        sent: list[Message] = []
        with patch.object(panel, "build_panel", side_effect=ValueError(sentinel)) as build:
            response = self.request(payload=FULL_TURN, on_send=sent.append, private_values=(sentinel,))

        build.assert_called()
        self.assert_refused(response, 500, "internal_error", pinned=True)
        self.assertEqual([message["type"] for message in sent], ["http.response.start", "http.response.body"])
        self.assertEqual(self.engine_requests, [])
        row = self.assert_failed_row("internal_error")
        self.assertNotIn(sentinel, repr(row))
        self.assertNotIn(sentinel, repr(self.audit_row()))
        self.assertIn("exception=ValueError", self.turn_logs[0].getMessage())

    def test_canonical_refusals_keep_the_plan_and_timing_before_any_stream_or_answer_request(self) -> None:
        fixture = turn_fixture("query-plan.json")
        payload = {
            **FULL_TURN, "message": fixture["message"], "history": _user_history(fixture["history"]),
            "overrides": {"query_plan": "on"},
        }
        baseline = self.request(payload={**payload, "stop_after": "retrieve"})
        self.assertEqual(baseline.status_code, 200, baseline.text)
        retrieval = baseline.json()
        self.assertTrue(retrieval["final_set"])
        doc_id = retrieval["final_set"][0]["doc_id"]
        digest = self.canonical_hashes[doc_id]
        sentinel = "Fictitious canonical record diagnostics"

        async def unavailable(_: Sequence[str]) -> Sequence[CanonicalRow]:
            raise OperationalError(sentinel)

        async def stalled(_: Sequence[str]) -> Sequence[CanonicalRow]:
            return await asyncio.Future()

        async def missing(_: Sequence[str]) -> Sequence[CanonicalRow]:
            return ()

        for case, state, status, rows in (
            ("statement error", "record_unavailable", 503, unavailable),
            ("deadline", "retrieval_timeout", 504, stalled),
            ("missing rows", "record_reply_invalid", 502, missing),
            ("missing object", "record_unavailable", 503, self.canonical_rows),
        ):
            deadline = (
                patch.object(endpoint, "read_canonical", new=partial(read_canonical, timeout=0))
                if rows is stalled else nullcontext()
            )
            with self.subTest(case=case), patch.object(self, "canonical_rows", new=rows), deadline:
                if case == "missing object":
                    cas.object_path(digest, self.settings.cas_root).unlink()
                sent: list[Message] = []
                response = self.request(
                    payload=payload, on_send=sent.append,
                    private_values=(sentinel, digest, self.canonical_documents[doc_id]),
                )
                self.assert_refused(response, status, state, "canonical", pinned=True)
                self.assertEqual([message["type"] for message in sent], ["http.response.start", "http.response.body"])
                self.assertFalse(sent[-1].get("more_body", False))
                request, = self.engine_requests
                self.assertTrue(is_plan_request(request))
                self.assertEqual(json.loads(request.content), {
                    **fixture["request"], "model": self.settings.engine_model, "priority": EVAL_PRIORITY,
                })
                row = self.assert_failed_row(state, "canonical")
                self.assertEqual(row["plan_mode"], "on")
                self.assertEqual(json.loads(row["provenance"])["plan"], retrieval["provenance"]["plan"])
                self.assertEqual(json.loads(row["evidence"]), retrieval["final_set"])
                self.assertIsNone(row["gate_report"])
                self.assertGreater(json.loads(row["timings_ms"])["canonical"], 0)

    def test_malformed_citation_facts_are_refused_under_opinions(self) -> None:
        read_rows = self.opinion_rows

        async def malformed(column: int, value: object, doc_ids: Sequence[str]) -> Sequence[tuple[object, ...]]:
            return [(*row[:column], value, *row[column + 1:]) for row in await read_rows(doc_ids)]

        for name, column, value in (
            ("docket", 5, 42), ("precedential", 6, "fictitious status"), ("reporter_cites", 7, [""]),
            ("decided_date_contradicted", 11, 1),
        ):
            with self.subTest(field=name), patch.object(self, "opinion_rows", new=partial(malformed, column, value)):
                response = self.request(payload=FULL_TURN, private_values=(self.opinion_name,))
                self.assert_refused(response, 502, "record_reply_invalid", "opinions", pinned=True)
                row = self.assert_failed_row("record_reply_invalid", "opinions")
                self.assertIsNone(row["gate_report"])
                self.assertEqual(self.engine_requests, [])

    def test_missing_and_repeated_footnote_rows_are_refused_under_opinions(self) -> None:
        self.passage_doc = turn_fixture("passages-mget.json")["docs"][1]
        footnote = (self.passage_doc["_source"]["section_id"], "7", "markup", None, None, None, None, None, None)
        for rows in ([], [footnote, footnote]):
            with self.subTest(rows=rows):
                self.section_rows = rows
                response = self.request(payload=FULL_TURN, private_values=(self.opinion_name,))
                self.assert_refused(response, 502, "record_reply_invalid", "opinions", pinned=True)
                row = self.assert_failed_row("record_reply_invalid", "opinions")
                self.assertIsNone(row["gate_report"])
                self.assertEqual(self.opinion_cursor.execute.await_count, 2)
                self.assertEqual(self.engine_requests, [])

    def test_missing_dissent_section_is_refused_under_opinions(self) -> None:
        self.passage_doc = turn_fixture("passages-mget.json")["docs"][2]
        section_id = self.passage_doc["_source"]["section_id"]
        self.section_rows = []

        response = self.request(payload=FULL_TURN)

        self.assert_refused(response, 502, "record_reply_invalid", "opinions", pinned=True)
        row = self.assert_failed_row("record_reply_invalid", "opinions")
        self.assertIsNone(row["gate_report"])
        self.assertEqual(self.opinion_cursor.execute.await_count, 2)
        self.assertEqual(self.opinion_cursor.execute.await_args_list[1].args[1], ([section_id],))
        self.assertEqual(self.engine_requests, [])

    def test_a_plan_fallback_before_a_later_failure_keeps_its_summary_in_the_row(self) -> None:
        fixture = turn_fixture("query-plan.json")
        self.plan_reply = httpx.Response(200, content="Fictitious malformed planner reply")
        payload = {
            **FULL_TURN, "message": fixture["message"], "history": _user_history(fixture["history"]),
            "overrides": {"query_plan": "on"},
        }

        with patch.dict(self.upstream_replies, {"/v1/embeddings": {}}):
            response = self.request(payload=payload)

        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["error"]["code"], "embedder_unavailable")
        self.assertEqual([line.getMessage() for line in self.turn_logs], [
            f"plan fallback reason=unparsable detail=- generation={self.generation}",
            f"state=embedder_unavailable word=- generation={self.generation}"
            f" detail={TurnFailure(State.EMBEDDER_UNAVAILABLE).detail}",
        ])
        row = self.assert_failed_row("embedder_unavailable")
        self.assertEqual(row["plan_mode"], "fallback")
        self.assertEqual(json.loads(row["provenance"]), {
            "plan_mode": "fallback",
            "route": None,
            "carry": _NO_PARENT_THREAD,
            "history": {"entries": len(fixture["history"]), "assistant_entries": 0, "citations_removed": 0},
            "plan": {
                "version": fixture["version"], "intent": None, "sub_queries": 0, "case_names": 0,
                "longest_sub_query_chars": 0, "completion_tokens": None,
                "case_names_dropped": 0, "history_messages": len(fixture["history"]),
                "fallback": "unparsable", "fallback_detail": None,
            },
        })
        self.assertIsNone(row["out_of_corpus_objects"])

    def test_embedder_unavailable_writes_a_failed_row(self) -> None:
        with patch.dict(self.upstream_replies, {"/v1/embeddings": {}}):
            self.assert_refused(self.request(), 503, "embedder_unavailable", pinned=True)
        row = self.assert_failed_row("embedder_unavailable")
        self.assertIsNone(row["failure_cause"])
        self.assertEqual(
            self.turn_logs[0].getMessage(),
            f"state=embedder_unavailable word=- generation={self.generation}"
            f" detail={TurnFailure(State.EMBEDDER_UNAVAILABLE).detail}",
        )
        self.assertEqual(json.loads(row["provenance"]), {"history": _NO_HISTORY_BEFORE_STRIP, "carry": _NO_PARENT_THREAD})

    def assert_window_refusal(
        self, response: httpx.Response, state: State, *, stage2: bool, word: str | None = None,
    ) -> dict[str, Any]:
        _, reranker_window, _ = messagebound.RERANKER_WINDOW
        bound_words = messagebound.calculate_bound(
            _FIXTURE_EMBEDDER_WINDOW[0], reranker_window if stage2 else None, messagebound.CHUNK_MAXIMUM,
        )
        self.assert_refused(response, 400, state.value, word, pinned=True)
        self.assertEqual(response.json()["error"]["message"], notice.message_too_long(bound_words))
        row = self.assert_failed_row(state.value, word)
        self.assertNotIn("bound_words", repr(row))
        self.assertNotIn(f"{bound_words:,}", repr(row))
        return row

    def test_embedder_window_refusal_uses_the_effective_rerank_switch(self) -> None:
        with_reranker = replace(self.settings, rerank_url="http://fixture-reranker")
        rerank = Mock()
        self.rerank_transport = httpx.MockTransport(rerank)
        cases = (
            ("release", with_reranker, RETRIEVE, RETRIEVAL_CONFIG["rerank.stage2"] == "on"),
            ("eval override", with_reranker, {**RETRIEVE, "overrides": {"rerank.stage2": "off"}}, False),
            ("no reranker", self.settings, RETRIEVE, False),
        )
        upstream = self.upstream
        for case, settings, body, stage2 in cases:
            lexical_started = asyncio.Event()
            lexical_cancelled = asyncio.Event()

            async def refuse_embedding(
                request: httpx.Request, started: asyncio.Event = lexical_started,
                cancelled: asyncio.Event = lexical_cancelled,
            ) -> httpx.Response:
                if request.url.path == self.lexical_path:
                    started.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
                if request.url.path == "/v1/embeddings":
                    await started.wait()
                    return httpx.Response(400, json={"error": {"message": _EMBEDDER_WINDOW_ERROR}})
                return upstream(request)

            with (
                self.subTest(case=case), patch.object(self, "upstream", refuse_embedding),
                patch.dict(messagebound.EMBEDDER_WINDOWS, {settings.embed_repository: _FIXTURE_EMBEDDER_WINDOW}),
            ):
                response = self.request(settings=settings, payload=body, private_values=(_EMBEDDER_WINDOW_ERROR,))
                row = self.assert_window_refusal(response, State.MESSAGE_OUTSIDE_WINDOW, stage2=stage2)
                self.assertTrue(lexical_cancelled.is_set())
                self.assertEqual(json.loads(row["provenance"]), {"history": _NO_HISTORY_BEFORE_STRIP, "carry": _NO_PARENT_THREAD})
                self.assertNotIn("embedding", json.loads(row["timings_ms"]))
        rerank.assert_not_called()

    def test_reranker_window_refusal_keeps_call_timing_and_releases_the_seat(self) -> None:
        settings = replace(
            self.settings, rerank_url="http://fixture-reranker", rerank_key_file=self.settings.embed_key_file,
        )
        window = turn_fixture("rerank-window.json")
        respond = Mock(return_value=httpx.Response(400, json=window))
        self.rerank_transport = httpx.MockTransport(respond)
        with patch.dict(messagebound.EMBEDDER_WINDOWS, {settings.embed_repository: _FIXTURE_EMBEDDER_WINDOW}):
            response = self.request(settings=settings, scrape=True, private_values=(window["error"]["message"],))

        respond.assert_called_once()
        row = self.assert_window_refusal(response, State.PAIR_OUTSIDE_WINDOW, stage2=True, word="rerank")
        timings = json.loads(row["timings_ms"])
        self.assertEqual((timings["rerank_queue"], timings["rerank"]), (1000.0, 1000.0))
        self.assertEqual(self.metrics_after[measures.RERANK_IN_FLIGHT_METRIC], 0)

    def test_window_refusal_for_an_unlisted_embedder_is_an_internal_error(self) -> None:
        repository = self.settings.embed_repository
        self.assertNotIn(repository, messagebound.EMBEDDER_WINDOWS)
        refusal = httpx.Response(400, json={"error": {"message": _EMBEDDER_WINDOW_ERROR}})
        with patch.dict(self.upstream_replies, {"/v1/embeddings": refusal}):
            response = self.request(private_values=(repository, _EMBEDDER_WINDOW_ERROR))

        self.assert_refused(response, 500, "internal_error", pinned=True)
        self.assertEqual(response.json(), TurnFailure(State.INTERNAL_ERROR).to_body())
        line, = self.turn_logs
        self.assertEqual(
            line.getMessage(),
            f"state=internal_error word=- generation={self.generation} exception=ValueError"
            f" detail={TurnFailure(State.INTERNAL_ERROR).detail}",
        )
        row = self.assert_failed_row("internal_error")
        self.assertNotIn(repository, repr(row))

    def test_embedding_failure_with_plan_off_keeps_the_completed_strip_count(self) -> None:
        answer = "Fictitious earlier answer from Kestrel, No. 20-300 (2020) [1]."
        self.citation_finder = finder = Mock(return_value=())
        payload = {
            **FULL_TURN, "history": [{"role": "assistant", "text": answer}], "overrides": {"query_plan": "off"},
        }
        with patch.dict(self.upstream_replies, {"/v1/embeddings": {}}):
            response = self.request(payload=payload, private_values=(answer,))

        self.assert_refused(response, 503, "embedder_unavailable", pinned=True)
        finder.assert_called_once_with(answer)
        self.assertEqual(self.engine_requests, [])
        row = self.assert_failed_row("embedder_unavailable")
        self.assertEqual(row["plan_mode"], "off")
        self.assertEqual(json.loads(row["provenance"]), {
            "history": {"entries": 1, "assistant_entries": 1, "citations_removed": 1},
            "carry": _NO_PARENT_THREAD,
        })
        self.assertGreater(json.loads(row["timings_ms"])["history"], 0)

    def test_third_planned_leg_failure_preserves_the_store_word_and_early_plan_summary(self) -> None:
        fixture = turn_fixture("query-plan.json")
        sub_queries = [f"Fictitious moonbell court search {index}" for index in range(1, 4)]
        route = "standard"
        envelope = planner_completion(intent=route, sub_queries=sub_queries, case_names=[])
        payload = {
            **RETRIEVE, "message": fixture["message"], "history": _user_history(fixture["history"]),
            "overrides": {"query_plan": "on"},
        }
        expected = {
            "plan_mode": "on",
            "route": route,
            "history": {"entries": len(fixture["history"]), "assistant_entries": 0, "citations_removed": None},
            "plan": {
                "version": fixture["version"], "intent": route, "sub_queries": len(sub_queries),
                "longest_sub_query_chars": max(map(len, sub_queries)),
                "completion_tokens": envelope["usage"]["completion_tokens"],
                "case_names": 0, "case_names_dropped": 0, "history_messages": len(fixture["history"]),
                "fallback": None, "fallback_detail": None,
            },
        }
        for word in ("dense", "lexical"):
            leg = f"{word}_3"
            self.plan_reply = httpx.Response(200, json=envelope)
            with self.subTest(leg=leg), patch.dict(self.upstream_replies, {leg: httpx.Response(503)}):
                response = self.request(payload=payload, numbered_legs=True)

                self.assertIn(leg, self.requests)
                self.assertNotIn(self.mget_path, self.requests)
                self.assert_refused(response, 503, "store_unavailable", word, pinned=True)
                row = self.assert_failed_row("store_unavailable", word)
                self.assertIsNone(row["pool"])
                self.assertIsNone(row["evidence"])
                self.assertEqual(row["plan_mode"], "on")
                self.assertEqual(json.loads(row["provenance"]), {**expected, "carry": _NO_PARENT_THREAD})

    def test_dense_store_failure_records_its_cause_without_changing_the_reply(self) -> None:
        error = httpx.ConnectError("Fictitious store connection failure at http://store.example.invalid")
        with patch.dict(self.upstream_replies, {self.dense_path: error}):
            response = self.request()

        self.assert_refused(response, 503, "store_unavailable", "dense", pinned=True)
        self.assertEqual(response.json(), TurnFailure(State.STORE_UNAVAILABLE, "dense").to_body())
        cause = type(error).__name__
        self.assertEqual(
            self.turn_logs[0].getMessage(),
            f"state=store_unavailable word=dense generation={self.generation} cause={cause}"
            f" detail={TurnFailure(State.STORE_UNAVAILABLE).detail}",
        )
        self.assertEqual(self.assert_failed_row("store_unavailable", "dense")["failure_cause"], cause)

    def test_each_store_refusal_writes_one_failed_row(self) -> None:
        for word, path, body in (
            ("dense", self.dense_path, RETRIEVE), ("lexical", self.lexical_path, RETRIEVE),
            ("controlling", "controlling", RETRIEVE), ("passages", self.mget_path, RETRIEVE),
            ("passages", self.mget_path, FULL_TURN),
        ):
            for reply, status, state in (
                (httpx.ConnectError("Fictitious store connection failure"), 503, "store_unavailable"),
                ({}, 502, "store_reply_invalid"),
                (httpx.ReadTimeout("Fictitious store read timeout"), 504, "retrieval_timeout"),
            ):
                with self.subTest(word=word, state=state), patch.dict(self.upstream_replies, {path: reply}):
                    self.assert_refused(self.request(payload=body), status, state, word, pinned=True)
                    row = self.assert_failed_row(state, word)
                    citations_removed = None if body.get("stop_after") == "retrieve" else 0
                    expected: dict[str, object] = {
                        "history": {**_NO_HISTORY_BEFORE_STRIP, "citations_removed": citations_removed},
                    }
                    if word == "passages":
                        expected["later_copies"] = {
                            "read": len(self.later_copy_fixture_ids()), "substituted": 0, "substitutions": [],
                        }
                        self.assertEqual(self.engine_requests, [])
                        self.assertIsNone(row["evidence"])
                        self.assertEqual(json.loads(row["timings_ms"])["passages"], 1000.0)
                    self.assertEqual(json.loads(row["provenance"]), {**expected, "carry": _NO_PARENT_THREAD})
                    if word == "controlling":
                        self.assertIsNone(row["pool"])
                        self.assertNotIn("controlling", json.loads(row["timings_ms"]))

    def test_passages_failure_after_substitution_keeps_history_plan_counts_and_timing(self) -> None:
        earlier, later = later_copy_fixture_id("before passages"), later_copy_fixture_id("after substitution")
        self.groups[1]["hits"][0]["payload"]["chunk_id"] = earlier
        self.lexical_hits.pop(1)
        self.later_copy_targets[earlier] = later, "published"
        sub_query = "Fictitious query about the harbor order"
        envelope = planner_completion(intent="lookup", sub_queries=[sub_query], case_names=[])
        self.plan_reply = httpx.Response(200, json=envelope)
        self.upstream_replies[self.mget_path] = {}
        previous = [
            {"role": "user", "text": "Fictitious prior question"},
            {"role": "assistant", "text": "Fictitious prior answer"},
        ]
        response = self.request(
            payload={**FULL_TURN, "history": previous, "overrides": {"query_plan": "on"}},
            numbered_legs=True, private_values=tuple(item["text"] for item in previous),
        )

        self.assert_refused(response, 502, State.STORE_REPLY_INVALID, "passages", pinned=True)
        row = self.assert_failed_row(State.STORE_REPLY_INVALID, "passages")
        self.assertEqual(row["plan_mode"], "on")
        self.assertEqual(json.loads(row["provenance"]), {
            "plan_mode": "on",
            "route": "lookup",
            "carry": _NO_PARENT_THREAD,
            "history": {"entries": len(previous), "assistant_entries": 1, "citations_removed": 0},
            "plan": {
                "version": plan.PLAN_VERSION, "intent": "lookup", "sub_queries": 1,
                "longest_sub_query_chars": len(sub_query), "completion_tokens": envelope["usage"]["completion_tokens"],
                "case_names": 0, "case_names_dropped": 0, "history_messages": 1,
                "fallback": None, "fallback_detail": None,
            },
            "later_copies": {
                "read": len(self.later_copy_fixture_ids()), "substituted": 1,
                "substitutions": [{"leg": "dense_1", "rank": 2, "from": earlier, "to": later}],
            },
        })
        timings = json.loads(row["timings_ms"])
        self.assertGreater(timings["later_copies"], 0)
        self.assertGreater(timings["passages"], 0)
        self.assertIsNone(row["pool"])
        requested = {doc["_id"] for doc in json.loads(self.requests[self.mget_path].content)["docs"]}
        self.assertIn(later, requested)
        self.assertNotIn(earlier, requested)

    def test_passages_failure_without_a_later_copy_read_keeps_the_zero_entry(self) -> None:
        self.upstream_replies[self.mget_path] = {}
        replies = {
            key: {"status": "ok", "result": {"points": [group["hits"][0] for group in groups]}}
            for key, groups in (
                (self.dense_path.removesuffix("/groups"), self.groups), ("controlling", self.controlling_groups),
            )
        }
        with patch.dict(self.upstream_replies, replies):
            response = self.request(payload={**FULL_TURN, "overrides": {"collapse": "off"}})

        self.assert_refused(response, 502, State.STORE_REPLY_INVALID, "passages", pinned=True)
        row = self.assert_failed_row(State.STORE_REPLY_INVALID, "passages")
        self.assertEqual(self.later_copy_reads, [])
        self.assertEqual(
            json.loads(row["provenance"])["later_copies"], {"read": 0, "substituted": 0, "substitutions": []},
        )
        self.assertNotIn("later_copies", json.loads(row["timings_ms"]))

    def test_either_vector_leg_failure_cancels_its_pending_peer(self) -> None:
        upstream = self.upstream
        for failed, other, word in (
            ("controlling", self.dense_path, "controlling"), (self.dense_path, "controlling", "dense"),
        ):
            started = asyncio.Event()
            cancelled: list[str] = []

            async def fail_while_peer_is_pending(
                request: httpx.Request, failed: str = failed, other: str = other,
                started: asyncio.Event = started, cancelled: list[str] = cancelled,
            ) -> httpx.Response:
                key = self.store_key(request)
                if key == other:
                    started.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        cancelled.append(key)
                        raise
                    self.fail("Fictitious store unexpectedly resumed.")
                if key == failed:
                    await started.wait()
                    return httpx.Response(503)
                return upstream(request)

            with self.subTest(leg=word), patch.object(self, "upstream", fail_while_peer_is_pending):
                self.assert_refused(self.request(), 503, "store_unavailable", word, pinned=True)
                self.assertEqual(cancelled, [other])

    def assert_no_turn_work(self) -> None:
        self.assertEqual(self.requests, {})
        self.assertEqual(self.engine_requests, [])
        self.connect.assert_not_called()
        self.dispatch.assert_not_called()

    def test_unverified_sessions_never_reach_the_record_stores_or_generator(self) -> None:
        for token, reaches_frontend, status, state, word in (
            (None, False, 403, "caller_not_admitted", None),
            ("sk-fictitious-key", False, 401, "session_not_verified", "session_token"),
            ("fixture.session.forged", True, 401, "session_not_verified", "session_token"),
            ("fixture.session.expired", True, 401, "session_not_verified", "session_token"),
        ):
            with self.subTest(token=token):
                self.frontend_replies = {SESSION_ROUTE: httpx.Response(401)} if reaches_frontend else {}
                body = FULL_TURN if token is None else {**FULL_TURN, "session_token": token}
                private = () if token is None else (token,)
                response = self.request(payload=body, eval_caller=False, private_values=private)
                self.assert_refused(response, status, state, word)
                expected = [[f"Bearer {token}"]] if reaches_frontend else []
                self.assertEqual(
                    [request.headers.get_list("Authorization") for request in self.frontend_requests], expected,
                )
                self.assert_no_turn_work()
                self.audit_connect.assert_not_called()

    def test_frontend_failures_refuse_admission_before_turn_work(self) -> None:
        token = "fixture.session.unavailable"
        for reply in (httpx.Response(502), httpx.ConnectError(token)):
            with self.subTest(reply=type(reply).__name__):
                self.frontend_replies[SESSION_ROUTE] = reply
                response = self.request(
                    payload={**FULL_TURN, "session_token": token}, eval_caller=False, private_values=(token,),
                )
                self.assert_refused(response, 503, "frontend_unavailable", "admission")
                self.assertEqual(len(self.frontend_requests), 1)
                self.assert_no_turn_work()
                self.audit_connect.assert_not_called()

    def test_knowledge_refusals_write_one_audit_row_before_the_response(self) -> None:
        token = "fixture.session.knowledge-refusal"
        path = KNOWLEDGE_ROUTE + KB_ID
        order: list[str] = []

        async def execute(query: str, values: tuple[object, ...]) -> None:
            if query.startswith(f"INSERT INTO {auditlog.AUDIT_LOG_TABLE} "):
                await asyncio.sleep(0)
                order.append("insert completed")

        self.audit_connection.execute.side_effect = execute
        for reply, status, state, word, reason, recorded in (
            (httpx.Response(401), 403, "kb_access_denied", "kb_ids", "kb_not_readable", 401),
            (httpx.ConnectError(token), 503, "frontend_unavailable", "admission", "frontend_unavailable", "none"),
            (httpx.Response(503), 503, "frontend_unavailable", "admission", "frontend_unavailable", 503),
        ):
            with self.subTest(reply=recorded):
                order.clear()
                self.frontend_replies = {SESSION_ROUTE: session_reply(token), path: reply}
                response = self.request(
                    payload={**FULL_TURN, "session_token": token, "kb_ids": [KB_ID]},
                    eval_caller=False, on_send=lambda message: order.append(message["type"]), private_values=(token,),
                )
                self.assert_refused(response, status, state, word)
                self.assertEqual(self.turn_logs[0].levelno, logging.WARNING)
                self.assertEqual(order, ["insert completed", "http.response.start", "http.response.body"])
                self.assertEqual([request.url.path for request in self.frontend_requests], [SESSION_ROUTE, path])
                row = self.audit_row()
                self.assertEqual((row["kind"], row["user_id"], row["chat_id"], row["kb_ids"]), (
                    denial.DENIAL_KIND, USER_ID, CHAT_ID, [KB_ID],
                ))
                self.assertEqual(row["detail"], {
                    "reason": reason, "result": "denied", "claim": "user",
                    "failures": [{"kb_id": KB_ID, "reply": recorded}],
                })
                self.assert_no_turn_work()
                self.assertNotIn(token, repr(row))
                self.assertNotIn(token, repr(response.headers))
                self.assertEqual(self.frontend_cookies, ())

    def test_unconfirmed_audit_writes_log_one_error_and_preserve_the_refusal(self) -> None:
        token = "fixture.session.audit-refusal"
        path = KNOWLEDGE_ROUTE + KB_ID
        body = {**FULL_TURN, "session_token": token, "kb_ids": [KB_ID]}
        self.frontend_replies = {SESSION_ROUTE: session_reply(token), path: httpx.Response(401)}
        kept = self.request(payload=body, eval_caller=False, private_values=(token,), scrape=True)
        self.assert_refused(kept, 403, "kb_access_denied", "kb_ids")
        run_ids = {self.audit_row()["run_id"]}
        self.assert_audit_metrics()

        for outcome in ("not_kept", "unknown"):
            with self.subTest(outcome=outcome):
                self.frontend_replies = {SESSION_ROUTE: session_reply(token), path: httpx.Response(401)}
                self.audit_connect.side_effect = OperationalError(token) if outcome == "not_kept" else None
                self.audit_connection.execute.side_effect = [None, OperationalError(token)] if outcome == "unknown" else None
                response = self.request(payload=body, eval_caller=False, private_values=(token,), scrape=True)
                _, error = self.turn_logs
                run_id = UUID(error.getMessage().rpartition(" run_id=")[2])
                self.assertEqual(run_id.version, 4)
                self.assertNotIn(run_id, run_ids)
                run_ids.add(run_id)
                self.assert_refused(
                    response, 403, "kb_access_denied", "kb_ids",
                    incident_error=f"state={denial.DENIAL_KIND} reason=kb_not_readable outcome={outcome} run_id={run_id}",
                )
                self.assertEqual((response.status_code, response.content), (kept.status_code, kept.content))
                self.assert_audit_metrics((denial.DENIAL_KIND, outcome))
                self.audit_connect.assert_awaited_once()
                if outcome == "unknown":
                    row = self.audit_row()
                    self.assertEqual(row["run_id"], run_id)
                    self.assertNotIn(token, repr(row))
                else:
                    self.audit_connection.execute.assert_not_called()
                self.assert_no_turn_work()
                self.assertNotIn(token, repr(response.headers))
                self.assertEqual(self.frontend_cookies, ())

    def test_verified_user_is_admitted_and_the_echoed_token_is_discarded(self) -> None:
        token = "fixture.session.verified"
        self.frontend_replies[SESSION_ROUTE] = session_reply(token)
        with patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))):
            response = self.request(
                payload={**FULL_TURN, "session_token": token}, eval_caller=False, private_values=(token,),
            )
        emitted = self.read_events(response)
        self.assertTrue(any(kind == "answer" for kind, _ in emitted))
        self.assertEqual([call.kwargs["dbname"] for call in self.connect.await_args_list], [
            self.settings.record.database_name, self.settings.corpus_record.database_name, self.settings.record.database_name,
            self.settings.corpus_record.database_name,
            self.settings.record.database_name, self.settings.corpus_record.database_name,
            self.settings.corpus_record.database_name,
        ])
        request, = self.frontend_requests
        self.assertEqual(request.headers.get_list("Authorization"), [f"Bearer {token}"])
        row = self.turn_row()
        self.assertEqual(row["source"], "user")
        audit = self.assert_research_audit(row, sent_count=sum(kind == "passage" for kind, _ in emitted))
        self.assertEqual((audit["user_id"], audit["kb_ids"]), (USER_ID, []))
        self.assertNotIn(token, repr(audit))
        self.assertNotIn(token, repr(row))
        self.assertNotIn(token, repr(response.headers))
        self.assertEqual(self.frontend_cookies, ())

    def test_audit_uses_the_admitted_callers_grants_and_verified_user(self) -> None:
        grants = frozenset({"fixture-granted-z", "fixture-granted-a"})
        caller = Caller("eval", USER_ID, Floor(frozenset({TURN_COLLECTION, MATTERS_COLLECTION}), grants))
        dense = turn_fixture("matter-dense.json")
        lexical = turn_fixture("matter-lexical.json")
        dense["result"]["points"] = []
        lexical["hits"]["hits"] = []
        self.upstream_replies.update({self.matter_dense_path: dense, self.matter_lexical_path: lexical})
        with patch.object(endpoint, "admit_caller", return_value=caller):
            response = self.request()
        self.assertEqual(response.status_code, 200, response.text)
        row = self.assert_research_audit(self.turn_row(), sent_count=len(response.json()["final_set"]))
        self.assertEqual((row["user_id"], row["kb_ids"]), (caller.user_id, sorted(grants)))
        self.assertEqual(row["detail"]["claim"], caller.kind)

    def test_eval_admission_without_knowledge_bases_skips_the_frontend(self) -> None:
        with patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))):
            response = self.request(payload={**RETRIEVE, "session_token": "sk-fictitious-unread"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.frontend_requests, [])
        self.assertEqual(self.turn_row()["source"], "eval")

    def test_admission_refusals_never_write_a_turn_row(self) -> None:
        cases: tuple[tuple[dict[str, object] | bytes, bool, int, str, str | None], ...] = (
            (b'{"message":', True, 400, "invalid_request", None),
            ({**FULL_TURN, "message_id": "Fictitious free text"}, True, 400, "invalid_request", "message_id"),
            (RETRIEVE, False, 403, "eval_only_field", "stop_after"),
            ({**FULL_TURN, "evidence": []}, False, 403, "eval_only_field", "evidence"),
            ({**FULL_TURN, "overrides": {}}, False, 403, "eval_only_field", "overrides"),
            ({**FULL_TURN, "overrides": {"fixture-unknown": True}}, True, 400, "override_not_allowed", "overrides"),
            ({**FULL_TURN, "overrides": {"pool_cap": 0}}, True, 400, "override_invalid", "pool_cap"),
            ({**FULL_TURN, "overrides": {"dense.rescore": True}}, True, 400, "override_invalid", "dense.rescore"),
            (
                {**FULL_TURN, "overrides": {"dense.rescore": "off", "dense.oversampling": 2.5}},
                True, 400, "override_invalid", "dense.oversampling",
            ),
            ({**FULL_TURN, "stop_after": "generate"}, True, 501, "stage_not_built", "stop_after"),
            ({**FULL_TURN, "evidence": []}, True, 400, "invalid_request", "evidence"),
            ({**FULL_TURN, "kb_ids": ["fixture-kb"]}, True, 403, "caller_not_admitted", None),
            ({**FULL_TURN, "kb_ids": ["fixture-kb"]}, False, 403, "caller_not_admitted", None),
        )
        for body, eval_caller, status, state, word in cases:
            with self.subTest(state=state, word=word):
                response = self.request(payload=body, eval_caller=eval_caller, scrape=True)
                self.assert_refused(response, status, state, word)
                self.dispatch.assert_not_called()
                self.connect.assert_not_awaited()
                self.assertEqual(self.metrics_before, self.metrics_after)
                self.assertEqual(self.frontend_requests, [])
                if state == "caller_not_admitted":
                    row = self.audit_row()
                    self.assertEqual(row["kind"], denial.DENIAL_KIND)
                    self.assertIsNone(row["user_id"])
                    self.assertEqual(row["detail"], {
                        "reason": "no_session", "result": "denied",
                        "claim": "eval" if eval_caller else "user", "failures": [],
                    })
                else:
                    self.audit_connect.assert_not_called()

    def assert_frozen_admission_refused(self, response: httpx.Response, state: State, word: RequestWord) -> None:
        failure = TurnFailure(state, word)
        self.assert_refused(response, failure.status, state.value, word)
        self.assertEqual(response.json(), failure.to_body())
        self.assertEqual(
            self.turn_logs[0].getMessage(),
            f"state={state.value} word={word} generation=-"
            f" detail={failure.detail}",
        )
        self.assertEqual((self.frontend_requests, self.requests, self.engine_requests), ([], {}, []))
        self.connect.assert_not_called()
        self.dispatch.assert_not_called()
        self.audit_connect.assert_not_called()

    def test_every_malformed_frozen_value_is_refused_after_the_eval_claim(self) -> None:
        for name, evidence in malformed_evidence_cases():
            body = json.dumps({**FULL_TURN, "evidence": evidence}).encode()
            for is_eval, state in ((False, State.EVAL_ONLY_FIELD), (True, State.INVALID_REQUEST)):
                with self.subTest(name=name, eval_caller=is_eval):
                    response = self.request(payload=body, eval_caller=is_eval)
                    self.assert_frozen_admission_refused(response, state, "evidence")

    def test_user_cannot_supply_well_formed_frozen_evidence(self) -> None:
        response = self.request(payload={**FULL_TURN, "evidence": frozen_evidence_fixture()}, eval_caller=False)
        self.assert_frozen_admission_refused(response, State.EVAL_ONLY_FIELD, "evidence")

    def test_frozen_evidence_refuses_other_retrieval_inputs_before_contacting_the_frontend(self) -> None:
        body = {**FULL_TURN, "evidence": frozen_evidence_fixture()}
        for key, value in (("kb_ids", [KB_ID]), ("stop_after", "retrieve"), ("generation", "fixture-generation")):
            with self.subTest(field=key):
                response = self.request(payload={**body, key: value})
                self.assert_frozen_admission_refused(response, State.INVALID_REQUEST, "evidence")

    def test_frozen_evidence_refuses_every_override_outside_the_allowed_keys(self) -> None:
        body = {**FULL_TURN, "evidence": frozen_evidence_fixture()}
        allowed = {
            research.THINKING_BUDGET: "off", REPAIR_THINKING: "off", ANALYSIS_REPAIR: "off", SAMPLING: RESEARCH_CONFIG[SAMPLING],
            RELEASE_UNIT: RESEARCH_CONFIG[RELEASE_UNIT], INSTRUCTION: RESEARCH_CONFIG[INSTRUCTION],
            PARAPHRASE_PINCITE: RESEARCH_CONFIG[PARAPHRASE_PINCITE],
        }
        overrides = {**RETRIEVAL_CONFIG, **RESEARCH_CONFIG, "fixture-unknown": True}
        for key in overrides.keys() - allowed.keys():
            with self.subTest(override=key):
                value = overrides[key]
                supplied = {**allowed, key: dict(value) if isinstance(value, Mapping) else value}
                response = self.request(payload={**body, "overrides": supplied})
                self.assert_frozen_admission_refused(response, State.OVERRIDE_NOT_ALLOWED, "overrides")

    def test_frozen_turn_allows_final_k_passages_and_refuses_one_more(self) -> None:
        limit = RETRIEVAL_CONFIG["final_k"]
        assert type(limit) is int
        fixture = frozen_evidence_fixture()
        first = fixture["passages"][0]
        carried = [
            {**first, "chunk_id": f"fixture-chunk-{number}", "doc_id": f"fixture-document-{number}"}
            for number in range(limit + 1)
        ]
        accepted = {**fixture, "passages": carried[:limit]}
        emitted = self.frozen_events(accepted, "The fictitious panel considered the record [SRC:1].")
        self.assert_answer_row(emitted, "complete")
        self.assertEqual(sum(kind == "passage" for kind, _ in emitted), limit)
        response = self.request(payload={**FULL_TURN, "evidence": {**fixture, "passages": carried}})
        self.assert_frozen_admission_refused(response, State.INVALID_REQUEST, "evidence")

    def test_frozen_turn_refuses_lockfiles_and_courts_outside_the_court_file(self) -> None:
        fixture = frozen_evidence_fixture()
        unknown_lockfile = {**fixture, "lockfiles": ["fixture-lockfile-outside-release"]}
        unknown_court = deepcopy(fixture)
        unknown_court["passages"][0]["court_id"] = "fixture-court-outside-release"
        for evidence, expected, kept_labels in (
            (unknown_lockfile, TurnFailure(State.LOCKFILE_OUTSIDE_RELEASE), None),
            (unknown_court, TurnFailure(State.INVALID_REQUEST, "evidence"), fixture["lockfiles"]),
        ):
            with self.subTest(state=expected.state):
                response = self.request(payload={**FULL_TURN, "evidence": evidence})
                self.assert_refused(response, expected.status, expected.state.value, expected.word)
                self.assertEqual(response.json(), expected.to_body())
                self.assertEqual((self.frontend_requests, self.requests, self.engine_requests), ([], {}, []))
                self.connect.assert_not_called()
                row = self.assert_failed_row(expected.state.value, expected.word)
                self.assertIsNone(row["generation_id"])
                labels = row["corpus_lockfiles"]
                self.assertEqual(json.loads(labels) if labels is not None else None, kept_labels)
                self.assertNotIn("fixture-lockfile-outside-release", repr(self.audit_row()))

    def assert_document_notice(self, fields: dict[str, Any], end: str, ready: int) -> list[tuple[str, dict[str, Any]]]:
        names = [f"Invented {index}.txt" for index in range(notice.MATTER_FAILED_NAME_CAP)]
        failed = len(names) + 3
        self.ready.counts = [(key, ready, 1, failed) for key in (KB_ID, None)]
        self.ready.failed = [
            (key, f"{index:064x}", name, False, {"encrypted": 1})
            for key in (KB_ID, None) for index, name in enumerate(names)
        ] + [(key, None, None, None, {"damaged": 3}) for key in (KB_ID, None)]
        emitted = self.read_events(self.request(
            payload=fields, numbered_legs=fields["overrides"].get("query_plan") == "on", answer_values=tuple(names),
        ))
        row = self.assert_answer_row(emitted, end)
        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", end))
        part, = (part for part in answer["parts"] if part["kind"] == "matter_documents")
        figures = {"ready": ready, "processing": 1, "failed": failed, "total": ready + 1 + failed}
        self.assertEqual(part["counts"], figures)
        self.assertEqual(part["failed"], [{"name": name, "container": False, "reasons": {"encrypted": 1}} for name in names])
        self.assertEqual(part["failed_more"], {"damaged": 3})
        self.assertTrue(part["text"].startswith(f"{ready} of {figures['total']} matter documents ready · 1 processing."))
        self.assertTrue(part["text"].endswith("; and 3 more (3 damaged)."))
        self.assertIn(f"{names[0]} (encrypted)", part["text"])
        self.assertTrue(all(name not in repr(row) for name in names))
        self.assertTrue(all(name not in repr(self.audit_row()) for name in names))
        self.assertEqual(json.loads(row["provenance"])["matters"]["by_kb"][KB_ID]["documents"], figures)
        self.assertNotIn(part["text"], answer["text"])
        self.assertNotIn("matter_documents", answer["text"])
        self.ready.connections[-1].close.assert_awaited_once()
        return emitted

    def test_generated_end_words_keep_the_document_fields(self) -> None:
        fields = self.full_matter(only=True)
        for end, text, finish in (
            ("complete", "The invented ledger was closed. [SRC:1]", "stop"),
            ("truncated", "The invented ledger was closed. [SRC:1]", "length"),
            ("tripped", DEADLINE_TEXT, "stop"),
            ("unverified", "The invented ledger was closed. [SRC:?]", "stop"),
        ):
            with self.subTest(end=end):
                self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason=finish))))]
                if end == "unverified":
                    self.completions.append(dropped_repair(1))
                emitted = self.assert_document_notice(fields, end, 1)
                self.assertTrue(any(kind == "passage" for kind, _ in emitted))
                self.assertNotIn("Invented 0.txt", self.legal_request_messages()[-1]["content"])

    def test_no_ready_documents_keeps_the_corpus_answer(self) -> None:
        fields = self.matter_payload(KB_ID)
        del fields["stop_after"]
        self.ready.processing.update((KB_ID, point["payload"]["doc_id"]) for point in self.matter_points[KB_ID])
        self.ready.processing.update((KB_ID, hit["_source"]["doc_id"]) for hit in self.matter_hits[KB_ID])
        self.completions = [completion(FixtureStream(sse(payload({"content": "The invented port opened. [SRC:1]"},
                                                               finish_reason="stop"))))]
        emitted = self.assert_document_notice(fields, "complete", 0)
        passages = [body for kind, body in emitted if kind == "passage"]
        self.assertTrue(passages)
        self.assertTrue(all(body["payload"]["authority_tier"] != "matter" for body in passages))
        self.assertIn("The invented port opened.", emitted[-1][1]["text"])
        self.assertNotIn("matter_passages", self.requests)
        self.assertNotIn("matter_copies", self.requests)

    def test_fixed_abstention_and_direct_answer_keep_document_fields(self) -> None:
        fields = self.matter_payload(KB_ID)
        del fields["stop_after"]
        self.empty_retrieval_legs()
        self.matter_points[KB_ID].clear()
        self.matter_hits[KB_ID].clear()
        for end in ("abstained", "complete"):
            with self.subTest(end=end):
                if end == "complete":
                    self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
                    fields["overrides"]["query_plan"] = "on"
                emitted = self.assert_document_notice(fields, end, 0)
                self.assertEqual([kind for kind, _ in emitted], ["phase", "answer"])
                self.assertEqual(emitted[-1][1]["sentences"], [])
                self.assertEqual([part["kind"] for part in emitted[-1][1]["parts"]], ["matter_documents"])
                self.assertIn("No matter document was searched for this answer.", emitted[-1][1]["parts"][0]["text"])

    def test_reserved_matter_alone_uses_only_the_upload_record_and_names_its_passage(self) -> None:
        fields = self.full_matter(only=True)
        source = self.matter_rows[0]["_source"]
        doc_id, chunk_id = source["doc_id"], source["chunk_id"]
        stored = self.upload_names[0][1]
        assert stored is not None
        shown = "Fixture (private) / Ledger.xlsx"
        self.upload_file_type = "excel"
        created, author = "2096-02-29", "Fictitious Juniper Wren"
        self.upload_properties = [(doc_id, created, author)]
        self.upload_anchors = [
            (chunk_id, "sheet_row", 0, len(source["text"]), {
                "hidden": True, "cells": [{"start": 0, "end": len(source["text"]), "hidden": True}],
            }),
        ]
        response = self.request(payload=fields, answer_values=(stored, shown, source["text"]))
        emitted = self.read_events(response)
        row = self.assert_answer_row(emitted, "complete")
        passage, = (data for kind, data in emitted if kind == "passage")
        self.assertEqual(passage["payload"]["authority_tier"], "matter")
        self.assertEqual(passage["payload"]["seat"], "matter")
        self.assertEqual(passage["name"], "Fixture (private) / Ledger [1]")
        self.assertEqual(passage["payload"]["file_type"], self.upload_file_type)
        self.assertEqual(passage["payload"]["source_facts"], ["hidden_row", "hidden_column"])
        self.assertEqual(passage["payload"]["file_created"], created)
        self.assertEqual(passage["payload"]["file_author"], author)
        self.assertEqual(passage["citation"], f"{shown} [matter] [1]")
        self.assertEqual(passage["bare_citation"], f"{shown} [matter]")
        self.assertEqual(passage["attribution"], f"{shown} | Matter document | Heading")
        self.assertEqual(passage["badges"], [])
        for field in ("risk_state", "risk_parenthetical", "writing_label", "treatment_panel"):
            self.assertIsNone(passage[field])
        self.assertIn(passage["attribution"], self.legal_request_messages()[-1]["content"])
        placed, = (cite for sentence in emitted[-1][1]["sentences"] for cite in sentence["citations"])
        self.assertEqual((placed["passage"], placed["text"]), (passage["number"], passage["citation"]))
        self.assertEqual(self.upload_cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, ([chunk_id],)), call(NAMES_QUERY, ([KB_ID], [doc_id])),
            call(FILE_TYPES_QUERY, ([doc_id],)), call(PROPERTIES_QUERY, ([KB_ID], [doc_id])),
            call(canonical._MATTER_ANCHORS_SQL, ([chunk_id],)),
            call(ASSERTED_QUERY, ([KB_ID], [chunk_id])),
        ])
        timings = json.loads(row["timings_ms"])
        self.assertIn("canonical", timings)
        self.assertNotIn("opinions", timings)
        self.assertNotIn("treatment", timings)
        self.assertNotIn(CHUNKS_QUERY, self.corpus_queries)
        self.assertFalse(any("FROM public.opinions WHERE doc_id" in statement for statement in self.corpus_queries))
        self.assertIsNone(self.treatment_cursor)
        self.assertEqual(json.loads(row["evidence"])[0]["authority_tier"], "matter")
        for surface in (row, self.audit_row()):
            for private in (stored, shown, source["text"], created, author):
                self.assertNotIn(private, repr(surface))
        messages = self.legal_request_messages()
        for private in (created, author):
            self.assertNotIn(private, repr(messages))
            self.assertNotIn(private, passage["attribution"])
            self.assertNotIn(private, passage["citation"])

    def test_asserted_matches_use_the_pinned_corpus_and_only_the_granted_base(self) -> None:
        coordinate = "999 F.3d 42"
        missing = "888 F.3d 77"
        shared = "777 F.3d 51"
        text = f"{coordinate}, 45–46. Id. at 48. {missing}. {shared}."
        fields = self.full_matter(only=True, text=text)
        chunk, doc = self.upload_rows[0][:2]
        self.upload_assertions[KB_ID] = [
            (chunk, "read", 0, 0, len(coordinate), "full", coordinate),
            (chunk, "read", 1, text.index("Id."), text.index("Id.") + len("Id."), "id", coordinate),
            (chunk, "read", 2, text.index(missing), text.index(missing) + len(missing), "full", missing),
            (chunk, "read", 3, text.index(shared), len(text) - 1, "full", shared),
        ]
        # A second base binds the same chunk, outside this turn's grant.
        self.upload_assertions["fixture-zinnia"] = self.upload_assertions[KB_ID]
        self.opinion_name = "Fictitious Quillwhistle v. Fictitious Mosswicket"
        self.opinion_family_names = ["Quillwhistle", "Mosswicket"]
        self.opinion_cites = (coordinate,)
        opinion = "fixture-asserted-opinion"
        self.held_case_rows = [
            (coordinate, self.opinion_cluster_id, opinion),
            (shared, 90001, "fixture-first"), (shared, 90002, "fixture-second"),
        ]
        emitted = self.read_events(self.request(payload=fields, answer_values=(coordinate, shared, missing, self.opinion_name)))
        row = self.assert_answer_row(emitted, "complete")
        passage, = (data for kind, data in emitted if kind == "passage")
        value = passage["asserted_citations"]
        self.assertEqual((value["state"], value["document"], value["line"]), ("read", "Fixture (private) / Ledger.xlsx", None))
        court_file = read_court_file(self.settings.courts_file)
        courts, dates = court_file.pinned_corpus((self.lockfile,))
        self.assertEqual(self.held_case_reads, [([coordinate, missing, shared], sorted(dates), sorted(courts))])
        self.assertEqual(self.opinion_cursor.execute.await_args_list[0].args[1], ([opinion],))
        self.assertNotIn(_SECTIONS_SQL, self.corpus_queries)
        self.assertNotIn(CHUNKS_QUERY, self.corpus_queries)
        self.assertIsNone(self.treatment_cursor)
        self.assertEqual(self.upload_cursor.execute.await_args_list[-1], call(ASSERTED_QUERY, ([KB_ID], [chunk])))
        self.assertEqual(self.upload_cursor.execute.await_args_list[1], call(NAMES_QUERY, ([KB_ID], [doc])))
        court = court_file.find_citation_form(self.opinion_court)
        held, absent, ambiguous = value["entries"]
        self.assertEqual(held, {
            "reading": "held", "coordinate": coordinate, "opinion": opinion, "line": None,
            "citation": f"Quillwhistle v. Mosswicket, {coordinate} ({court} {self.opinion_date.year})",
            "mentions": [{"form": "full", "pin": "45–46"}, {"form": "id", "pin": "48"}],
        })
        for entry, cite, reading, line in (
            (absent, missing, "not_held", notice.ASSERTED_NOT_HELD),
            (ambiguous, shared, "unknown", notice.ASSERTED_SEVERAL_HELD),
        ):
            self.assertEqual(entry, {
                "reading": reading, "coordinate": cite, "opinion": None, "citation": None,
                "line": line, "mentions": [{"form": "full", "pin": None}],
            })
        timings = json.loads(row["timings_ms"])
        self.assertIn("asserted", timings)
        self.assertNotIn("opinions", timings)
        self.assertNotIn("treatment", timings)

    def test_orphan_id_unread_document_and_listing_need_no_case_read(self) -> None:
        fields = self.full_matter(only=True, named=False, text="Id. at 43.")
        chunk = self.upload_rows[0][0]
        for state in ("read", "unread", "listing"):
            with self.subTest(state=state):
                self.upload_assertions[KB_ID] = [
                    (chunk, state, 0, 0, len("Id."), "id", None) if state == "read"
                    else (chunk, state, None, None, None, None, None)
                ]
                self.completions = [completion(FixtureStream(sse(payload({"content": "Fictitious evidence. [SRC:1]"}, finish_reason="stop"))))]
                emitted = self.read_events(self.request(payload=fields))
                passage, = (data for kind, data in emitted if kind == "passage")
                value = passage["asserted_citations"]
                if state == "listing":
                    self.assertIsNone(value)
                elif state == "unread":
                    self.assertEqual(value, {
                        "state": state, "document": notice.MATTER_DOCUMENT, "line": notice.ASSERTED_UNREAD, "entries": [],
                    })
                else:
                    self.assertEqual(value, {
                        "state": state, "document": notice.MATTER_DOCUMENT, "line": None,
                        "entries": [{
                            "reading": "unknown", "coordinate": None, "opinion": None, "citation": None,
                            "line": notice.ASSERTED_NO_COORDINATE, "mentions": [{"form": "id", "pin": "43"}],
                        }],
                    })
                self.assertFalse(self.held_case_reads)
                self.assertNotIn("asserted", json.loads(self.turn_row()["timings_ms"]))
                self.assertNotIn(heldcases._HELD_CASES_SQL, self.corpus_queries)
                self.assertFalse(any("FROM public.opinions WHERE doc_id" in query for query in self.corpus_queries))

    def test_asserted_read_and_header_failures_refuse_before_streaming(self) -> None:
        coordinate = "999 F.3d 42"
        fields = self.full_matter(only=True, text=coordinate)
        chunk = self.upload_rows[0][0]
        self.upload_assertions[KB_ID] = [(chunk, "read", 0, 0, len(coordinate), "full", coordinate)]
        for rows, status, state in (
            (OperationalError(coordinate), 503, "record_unavailable"),
            ([(coordinate, 90001, "fixture-missing")], 502, "record_reply_invalid"),
        ):
            with self.subTest(state=state), patch.object(self, "opinion_rows", AsyncMock(return_value=())):
                self.held_case_rows = rows
                sent: list[Message] = []
                response = self.request(payload=fields, on_send=sent.append, private_values=(coordinate,))
                self.assert_refused(response, status, state, "asserted", pinned=True)
                self.assertEqual([item["type"] for item in sent], ["http.response.start", "http.response.body"])
                self.assertEqual(self.engine_requests, [])
                row = self.assert_failed_row(state, "asserted")
                self.assertIn("asserted", json.loads(row["timings_ms"]))

    def test_score_seat_keeps_the_matter_tier_beside_a_corpus_span(self) -> None:
        fields = self.full_matter(only=False, named=False)
        source = self.matter_rows[0]["_source"]
        emitted = self.read_events(self.request(payload=fields, answer_values=(source["text"],)))
        self.assert_answer_row(emitted, "complete")
        passages = [data for kind, data in emitted if kind == "passage"]
        matter, = (data for data in passages if data["payload"]["authority_tier"] == "matter")
        self.assertEqual(matter["payload"]["seat"], "score")
        self.assertIsNone(matter["payload"]["file_type"])
        self.assertEqual(matter["payload"]["source_facts"], [])
        self.assertIsNone(matter["payload"]["file_created"])
        self.assertIsNone(matter["payload"]["file_author"])
        self.assertEqual(matter["name"], f"Matter document [{matter['number']}]")
        self.assertEqual(matter["document"], source["text"])
        self.assertEqual(matter["citation"], f"Matter document [matter] [{matter['number']}]")
        self.assertEqual(matter["attribution"], "Matter document | Heading")
        opinion, = (data for data in passages if data["payload"]["authority_tier"] != "matter")
        self.assertNotIn("file_type", opinion["payload"])
        self.assertNotIn("source_facts", opinion["payload"])
        self.assertNotIn("file_created", opinion["payload"])
        self.assertNotIn("file_author", opinion["payload"])
        self.assertEqual(self.canonical_cursor.execute.await_args_list, [
            call(query, ([opinion["chunk_id"]],)) for query in (CHUNKS_QUERY, PAGE_ROWS_QUERY, DOCUMENT_PAGES_QUERY)
        ])
        self.assertEqual(self.upload_cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, ([source["chunk_id"]],)), call(NAMES_QUERY, ([KB_ID], [source["doc_id"]])),
            call(FILE_TYPES_QUERY, ([source["doc_id"]],)), call(PROPERTIES_QUERY, ([KB_ID], [source["doc_id"]])),
            call(canonical._MATTER_ANCHORS_SQL, ([source["chunk_id"]],)),
            call(ASSERTED_QUERY, ([KB_ID], [source["chunk_id"]])),
        ])
        self.assertEqual(self.opinion_cursor.execute.await_args_list[0].args[1][0], [opinion["payload"]["doc_id"]])
        assert self.treatment_cursor is not None
        self.assertEqual(self.treatment_cursor.execute.await_args_list, [
            call(risk._PIPELINE_SQL, (self.generation,)), call(risk._PATTERN_SET_SQL, (self.generation,)),
            call(risk._TREATMENT_SQL, (self.generation, [self.opinion_cluster_id])),
        ])

    def test_an_upload_claiming_overruling_leaves_the_held_opinions_treatment_unchanged(self) -> None:
        fixture = turn_fixture("cluster-treatment.json")
        self.opinion_cluster_id = fixture["clusters"]["pattern"]
        row = next(item for item in fixture["rows"] if item["cluster_id"] == self.opinion_cluster_id)
        signal, = row["signals"]
        self.treatment_rows = ((self.opinion_cluster_id, row["state"], row["signals"]),)
        self.treatment_counts[self.opinion_cluster_id] = 1
        self.treatment_opinions[signal["doc_id"]] = (
            signal["doc_id"], "Fictitious Wren v. Fictitious Cove", signal["court"],
            date(signal["year"], 3, 4), False, None, ["Wren", "Cove"],
        )
        coordinate = "999 F.3d 42"
        self.opinion_cites = (coordinate,)
        self.lexical_candidates((self.passage_doc["_id"],))
        self.upstream_replies[self.mget_path] = {"docs": [self.passage_doc]}
        draft = "The passage is relevant. [SRC:1]"
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        baseline = self.read_events(self.request(payload=FULL_TURN))
        original, = (data for kind, data in baseline if kind == "passage")
        self.assertIsNotNone(original["risk_parenthetical"])
        self.assertIsNotNone(original["treatment_panel"])
        assert self.treatment_cursor is not None
        treatment = self.treatment_cursor.execute.await_args_list[-1]
        self.assertEqual(treatment, call(risk._TREATMENT_SQL, (self.generation, [self.opinion_cluster_id])))
        doc = original["payload"]["doc_id"]
        text = f"The fictitious brief claims {coordinate} was overruled in full."
        fields = self.full_matter(only=False, text=text)
        chunk = self.upload_rows[0][0]
        start = text.index(coordinate)
        self.upload_assertions[KB_ID] = [(chunk, "read", 0, start, start + len(coordinate), "full", coordinate)]
        self.held_case_rows = [(coordinate, self.opinion_cluster_id, doc)]

        emitted = self.read_events(self.request(payload=fields))
        own, = (data for kind, data in emitted if kind == "passage" and data["chunk_id"] == original["chunk_id"])
        brief, = (data for kind, data in emitted if kind == "passage" and data["chunk_id"] == chunk)
        entry, = brief["asserted_citations"]["entries"]
        self.assertEqual((entry["reading"], entry["opinion"]), ("held", doc))
        self.assertNotIn("overruled", entry["citation"])
        for field in ("risk_state", "risk_parenthetical", "treatment_panel"):
            self.assertEqual(json.dumps(own[field]).encode(), json.dumps(original[field]).encode())
            self.assertIsNone(brief[field])
        assert self.treatment_cursor is not None
        self.assertEqual(self.treatment_cursor.execute.await_args_list[-1], treatment)
        self.assertLess(self.corpus_queries.index(CHUNKS_QUERY), self.corpus_queries.index(heldcases._HELD_CASES_SQL))
        timings = json.loads(self.turn_row()["timings_ms"])
        self.assertIn("asserted", timings)
        self.assertEqual(timings["opinions"], baseline[-1][1]["timings_ms"]["opinions"])

    def test_matter_without_an_upload_store_refuses_before_streaming(self) -> None:
        fields = self.full_matter(only=True)
        response = self.request(settings=replace(self.settings, upload_store_root=None), payload=fields)
        self.assert_refused(response, 503, "record_unavailable", "canonical", pinned=True)
        self.assert_failed_row("record_unavailable", "canonical")
        self.assertEqual(self.answer_requests(), [])

    def test_unexpected_exception_returns_a_fixed_error_and_logs_only_the_exception_class(self) -> None:
        self.upstream_replies["/v1/embeddings"] = RuntimeError(MESSAGE)
        self.assert_refused(self.request(), 500, "internal_error", pinned=True)
        row = self.assert_failed_row("internal_error")
        self.assertNotIn(MESSAGE, repr(row))
        self.assertIn("exception=RuntimeError", self.turn_logs[0].getMessage())

    def test_chip_refusal_returns_json_before_streaming_and_keeps_passage_text_private(self) -> None:
        self.passage_doc["_source"]["text"] = PASSAGE_SENTINEL
        config = {**research.RESEARCH_CONFIG, "chip_document": PASSAGE_SENTINEL}
        sent: list[Message] = []
        with patch.object(research, "RESEARCH_CONFIG", config):
            response = self.request(payload=FULL_TURN, on_send=sent.append, private_values=(PASSAGE_SENTINEL,))

        self.assert_refused(response, 500, "internal_error", pinned=True)
        self.assertEqual([message["type"] for message in sent], ["http.response.start", "http.response.body"])
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE])
        row = self.assert_failed_row("internal_error")
        self.assertTrue(json.loads(row["evidence"]))
        self.assertNotIn(PASSAGE_SENTINEL, repr(self.audit_row()))
        self.assertIn("exception=ValueError", self.turn_logs[0].getMessage())

    def test_retrieval_row_keeps_shaped_ids_and_discards_a_free_text_header(self) -> None:
        message_id = "fixture-research-message_17"
        for chat_id, expected in ((CHAT_ID, CHAT_ID), ("Fictitious free text", None)):
            with self.subTest(chat_id=chat_id):
                response = self.request(payload={**RETRIEVE, "message_id": message_id}, chat_id=chat_id)
                self.assertEqual(response.status_code, 200)
                row = self.turn_row()
                self.assertEqual((row["chat_id"], row["message_id"]), (expected, message_id))
                audit = self.assert_research_audit(row, sent_count=len(response.json()["final_set"]))
                self.assertEqual(audit["chat_id"], expected)

    def test_unresolved_provenance_entry_is_projected_in_the_row(self) -> None:
        entry = {"index": 0, "type": "reporter", "resolved": "unresolved", "hits": 1}

        def with_unresolved(**kwargs: Any) -> dict[str, object]:
            return {**build_provenance(**kwargs), "out_of_corpus_objects": [entry]}

        build_provenance = provenance.retrieval_provenance
        with patch.object(provenance, "retrieval_provenance", side_effect=with_unresolved):
            response = self.request()
        self.assertEqual(response.json()["provenance"]["out_of_corpus_objects"], [entry])
        row = self.turn_row()
        self.assertNotIn("out_of_corpus_objects", json.loads(row["provenance"]))
        self.assertEqual(json.loads(row["out_of_corpus_objects"]), [{"type": entry["type"], "resolved": entry["resolved"]}])

    def test_dispatch_failure_leaves_retrieval_response_bytes_unchanged(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        baseline = self.request()
        self.assertEqual(baseline.status_code, 200)
        self.dispatch.side_effect = RuntimeError("Fictitious dispatch failure")
        response = self.request()
        self.dispatch.assert_called_once()
        self.assertEqual((response.status_code, response.content), (baseline.status_code, baseline.content))
        self.assert_research_audit(self.turn_row(), sent_count=len(response.json()["final_set"]))

    def test_unconfirmed_turn_audit_leaves_one_error_and_the_same_reply(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        baseline = self.request(scrape=True)
        self.assertEqual(baseline.status_code, 200, baseline.text)
        self.assert_audit_metrics()
        for outcome in ("not_kept", "unknown"):
            with self.subTest(outcome=outcome):
                self.audit_connect.side_effect = OperationalError(MESSAGE) if outcome == "not_kept" else None
                self.audit_connection.execute.side_effect = [None, OperationalError(MESSAGE)] if outcome == "unknown" else None
                response = self.request(scrape=True)
                self.assertEqual((response.status_code, response.content), (baseline.status_code, baseline.content))
                self.assertEqual(self.turn_row()["outcome"], "reply")
                run_id = self.assert_turn_audit_error("reply", outcome)
                self.assert_audit_metrics((turnaudit.TURN_KIND, outcome))
                self.audit_connect.assert_awaited_once()
                if outcome == "unknown":
                    self.assertEqual(self.audit_row()["run_id"], run_id)
                else:
                    self.audit_connection.execute.assert_not_called()

    def test_unbuildable_turn_audit_leaves_one_error_and_the_same_reply(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        baseline = self.request()
        self.assertEqual(baseline.status_code, 200, baseline.text)
        for module, function in ((turnlog, "kept_values"), (turnaudit, "build_row")):
            with self.subTest(function=function), patch.object(module, function, side_effect=RuntimeError(MESSAGE)):
                response = self.request(scrape=True)
                self.assertEqual((response.status_code, response.content), (baseline.status_code, baseline.content))
                self.assert_turn_audit_error("reply", "not_built")
                self.assert_audit_metrics((turnaudit.TURN_KIND, "not_built"))
                self.audit_connect.assert_not_called()
                if module is turnaudit:
                    self.assertEqual(self.turn_row()["outcome"], "reply")
                else:
                    self.dispatch.assert_not_called()

    def test_raising_audit_writer_counts_unknown_and_preserves_the_reply(self) -> None:
        """An audit writer exception leaves the row's confirmation unknown."""
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        baseline = self.request()
        self.assertEqual(baseline.status_code, 200, baseline.text)
        build_app = self.app
        attempted: list[auditlog.AuditRow] = []

        async def fail_write(row: auditlog.AuditRow, *, collector: measures.TurnMeasures | None = None) -> auditlog.Outcome:
            attempted.append(row)
            raise RuntimeError(MESSAGE)

        def app_with_raising_writer(settings: Settings, rows: Sequence[LiveRow] | None) -> Starlette:
            app = build_app(settings, rows)
            route, = (route for route in app.routes if isinstance(route, Route) and route.path == "/turn")
            self.enterContext(patch.object(route.endpoint, "_write_audit", new=fail_write))
            return app

        with patch.object(self, "app", side_effect=app_with_raising_writer):
            response = self.request(scrape=True)

        row, = attempted
        self.assertEqual((response.status_code, response.content), (baseline.status_code, baseline.content))
        self.assertEqual(self.turn_row()["outcome"], "reply")
        self.assertEqual(self.assert_turn_audit_error("reply", "unknown"), row.run_id)
        self.assert_audit_metrics((row.kind, "unknown"))
        self.audit_connect.assert_not_called()

    def assert_audit_metrics(self, counted_pair: tuple[str, str] | None = None) -> None:
        metric = measures.AUDIT_ROWS_UNCONFIRMED_METRIC
        expected = {
            f'{metric}{{kind="{kind}",outcome="{outcome}"}}': int((kind, outcome) == counted_pair)
            for kind, outcome in measures.AUDIT_UNCONFIRMED_PAIRS
        }
        actual = {series: value for series, value in self.metrics_after.items() if series.startswith(f"{metric}{{")}
        self.assertEqual(actual, expected)

    def assert_turn_audit_error(self, reason: str, outcome: str) -> UUID:
        error, = self.turn_logs
        run_id = UUID(error.getMessage().rpartition(" run_id=")[2])
        self.assertEqual(run_id.version, 4)
        self.assertEqual(error.levelno, logging.ERROR)
        self.assertIsNone(error.exc_info)
        self.assertEqual(
            error.getMessage(), f"state={turnaudit.TURN_KIND} reason={reason} outcome={outcome} run_id={run_id}",
        )
        return run_id

    def test_unbuildable_audit_preserves_the_turn_exception(self) -> None:
        failure = RuntimeError("Fictitious turn exception")
        with (
            patch.object(endpoint, "run_with_disconnect", side_effect=failure),
            patch.object(turnaudit, "build_row", side_effect=ValueError("Fictitious builder exception")),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.request()
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.turn_row()["outcome"], "disconnected")
        self.audit_connect.assert_not_called()

    def test_observation_failure_leaves_the_retrieval_response_and_row_unchanged(self) -> None:
        # Keep the fake clock independent of the extraction thread's scheduling across the two turns.
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        baseline = self.request()
        self.assertEqual(baseline.status_code, 200)
        baseline_row = self.turn_row()
        sentinel = "Fictitious observation failure detail"

        def fail_observation(*_args: object, **_kwargs: object) -> None:
            self.dispatch.assert_called_once()
            raise RuntimeError(sentinel)

        with patch.object(measures, "observe_turn", side_effect=fail_observation) as observe:
            response = self.request(private_values=(sentinel,))

        observe.assert_called_once()
        self.assertEqual((response.status_code, response.content), (baseline.status_code, baseline.content))
        self.assertEqual(self.turn_row(), baseline_row)
        line, = self.turn_logs
        self.assertEqual(line.getMessage(), "Turn metrics observation failed: RuntimeError")
        self.assertIsNone(line.exc_info)

    def test_failure_after_fusion_keeps_the_same_retrieval_timing_as_a_reply(self) -> None:
        baseline = self.request()
        self.assertEqual(baseline.status_code, 200)
        retrieval_ms = baseline.json()["timings_ms"]["retrieval"]

        self.upstream_replies[self.mget_path] = {"docs": []}
        response = self.request(scrape=True)
        self.assert_refused(response, 502, "store_reply_invalid", "passages", pinned=True)
        row = self.assert_failed_row("store_reply_invalid", "passages")
        self.assertEqual(json.loads(row["timings_ms"])["retrieval"], retrieval_ms)

        source = f'source="{row["source"]}"'
        failed = f'{measures.TURNS_METRIC}{{{source},outcome="failed",state="{row["failure_state"]}"}}'
        retrieval_sum = f"{measures.RETRIEVAL_METRIC}_sum{{{source}}}"
        self.assertEqual(self.metrics_after[failed] - self.metrics_before[failed], 1)
        self.assertEqual(self.metrics_after[retrieval_sum] - self.metrics_before[retrieval_sum], retrieval_ms / 1000)

    def test_disconnect_during_retrieval_cancels_the_pending_store_and_writes_one_row(self) -> None:
        async def run() -> None:
            pending = asyncio.Event()
            cancelled = asyncio.Event()
            upstream = self.upstream

            async def wait_in_store(request: httpx.Request) -> httpx.Response:
                if self.store_key(request) != self.dense_path:
                    return upstream(request)
                pending.set()
                try:
                    return await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            with patch.object(self, "upstream", wait_in_store):
                async with self.retrieve_session() as session:
                    await asyncio.wait_for(pending.wait(), timeout=1)
                    session.disconnect()
                    await session.wait_for_application()
                    self.assertTrue(cancelled.is_set())
                    self.assertTrue(session.outgoing.empty())

        asyncio.run(run())
        row = self.turn_row()
        self.assertEqual(row["outcome"], "disconnected")
        self.assert_research_audit(row)
        timings = json.loads(row["timings_ms"])
        self.assertTrue({"record", "embedding", "lexical", "total"} <= timings.keys())
        self.assertNotIn("dense", timings)

    def test_disconnect_with_a_plan_cancels_every_in_flight_retrieval_leg(self) -> None:
        sub_queries = [f"Fictitious moonbell notice query {index}" for index in range(1, 5)]
        envelope = planner_completion(sub_queries=sub_queries, case_names=[])
        self.plan_reply = httpx.Response(200, json=envelope)
        self.numbered_legs = True
        payload = {
            **RETRIEVE, "message": "Fictitious moonbell notice under 18 U.S.C. § 9999.",
            "overrides": {"query_plan": "on"},
        }
        legs = {f"{kind}_{index}" for kind in ("dense", "lexical") for index in range(1, len(sub_queries) + 1)}
        legs.update((self.msearch_path, "controlling"))

        async def run() -> None:
            pending: set[str] = set()
            cancelled: list[str] = []
            all_pending = asyncio.Event()
            upstream = self.upstream

            async def wait_in_store(request: httpx.Request) -> httpx.Response:
                key = self.store_key(request)
                if key not in legs:
                    return upstream(request)
                self.assertNotIn(key, self.requests)
                self.requests[key] = request
                pending.add(key)
                if pending == legs:
                    all_pending.set()
                try:
                    return await asyncio.Future()
                except asyncio.CancelledError:
                    cancelled.append(key)
                    raise

            with patch.object(self, "upstream", wait_in_store):
                async with ASGISession(
                    self.app(self.settings), "POST", "/turn", json.dumps(payload).encode(), self.headers(self.settings), "2.4",
                ) as session:
                    await asyncio.wait_for(all_pending.wait(), timeout=1)
                    session.disconnect()
                    await session.wait_for_application()
                    self.assertTrue(session.outgoing.empty())
            self.assertCountEqual(cancelled, legs)

        asyncio.run(run())
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["plan_mode"]), ("disconnected", "on"))
        self.assertIsNone(row["pool"])
        self.assert_research_audit(row)

    def test_disconnect_after_the_last_reply_byte_keeps_reply_and_its_total(self) -> None:
        async def run() -> None:
            session = self.retrieve_session()
            last_byte = asyncio.Event()
            delivered = asyncio.Event()
            sent: list[Message] = []
            clock_after_send: list[int] = []

            async def receive() -> Message:
                if not session.incoming.empty():
                    return session.incoming.get_nowait()
                await last_byte.wait()
                delivered.set()
                return {"type": "http.disconnect"}

            async def send(message: Message) -> None:
                sent.append(message)
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    clock_after_send.append(next(self.clock))
                    last_byte.set()
                    # The transport has accepted the last byte. Let its send return even if the watch sees EOF.
                    with anyio.CancelScope(shield=True):
                        await delivered.wait()
                    self.audit_connect.assert_not_called()

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, receive, send), timeout=1)

            self.assertTrue(delivered.is_set())
            start, final = sent
            self.assertEqual(start["status"], 200)
            body = json.loads(final["body"])
            body_timings = body["timings_ms"]
            observed_tick, = clock_after_send
            self.assertGreater(observed_tick * 1000, body_timings["total"])
            row = self.turn_row()
            self.assertEqual(row["outcome"], "reply")
            self.assertEqual(json.loads(row["timings_ms"]), body_timings)
            self.assert_research_audit(row, sent_count=len(body["final_set"]))

        asyncio.run(run())

    def test_audit_connect_follows_the_last_body_send(self) -> None:
        async def run(body: dict[str, object], outcome: str) -> None:
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(body).encode(), self.headers(self.settings), "2.4",
            )
            order: list[tuple[str, bool]] = []

            async def send(message: Message) -> None:
                await asyncio.sleep(0)
                order.append((message["type"], message.get("more_body", False)))

            def connect(**_: object) -> Mock:
                order.append(("audit_connect", False))
                return self.audit_connection

            self.audit_connect.side_effect = connect
            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, session.incoming.get, send), timeout=1)

            self.assertEqual(order[0], ("http.response.start", False))
            self.assertEqual(order[-2:], [("http.response.body", False), ("audit_connect", False)])
            streaming_bodies = order[1:-2]
            self.assertEqual(bool(streaming_bodies), outcome == "complete")
            self.assertTrue(all(message == ("http.response.body", True) for message in streaming_bodies))
            self.assertEqual(self.turn_row()["outcome"], outcome)
            self.assertEqual(self.audit_row()["detail"]["outcome"], outcome)

        for body, outcome in ((FULL_TURN, "complete"), (RETRIEVE, "reply")):
            with self.subTest(outcome=outcome):
                asyncio.run(run(body, outcome))

    def test_retrieve_send_disconnect_keeps_an_audit_row_with_no_returned_hits(self) -> None:
        row, audit = self.assert_json_send_disconnect("disconnected")
        self.assertEqual(row["stop_after"], "retrieve")
        self.assertTrue(json.loads(row["evidence"]))
        self.assertEqual(audit["detail"]["returned"], [])

    def test_failure_body_send_disconnect_keeps_the_known_failure(self) -> None:
        with patch.dict(self.upstream_replies, {self.dense_path: {}}):
            row, _ = self.assert_json_send_disconnect("failed")
        self.assertEqual((row["failure_state"], row["failure_word"]), ("store_reply_invalid", "dense"))

    def assert_json_send_disconnect(self, outcome: str) -> tuple[dict[str, Any], dict[str, Any]]:
        async def run() -> None:
            session = self.retrieve_session()
            watching = asyncio.Event()
            failed_sends: list[Message] = []

            async def receive() -> Message:
                if session.incoming.empty():
                    watching.set()
                return await session.incoming.get()

            async def send(message: Message) -> None:
                if message["type"] == "http.response.body":
                    await watching.wait()
                    failed_sends.append(message)
                    raise OSError("Fictitious closed transport")

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, receive, send), timeout=1)
            self.assertEqual(len(failed_sends), 1)

        asyncio.run(run())
        row = self.turn_row()
        self.assertEqual(row["outcome"], outcome)
        return row, self.assert_research_audit(row)

    def test_release_final_set_uses_top_scored_unpinned_hits_with_one_read_per_turn(self) -> None:
        config = effective_config(reranker=True)
        assert not isinstance(config, OverrideRefusal)
        limit = config["final_k"]
        candidate_count = limit + 3
        self.assertLessEqual(candidate_count, config["stage2_depth"])
        chunk_ids = [f"fixture-final-chunk-{i}" for i in range(candidate_count)]
        self.lexical_candidates(chunk_ids)

        texts = {chunk_id: f"Fictitious final set passage for {chunk_id}." for chunk_id in chunk_ids}
        document_text = "Fictitious full opinion body beyond the candidate passages."
        source = self.passage_doc["_source"]
        private_values = (self.opinion_name, document_text, *texts.values())
        floor = config["abstention.floor"]
        scores = {
            chunk_id: floor + (1 - floor) * i / (candidate_count + 1) for i, chunk_id in enumerate(chunk_ids, start=1)
        }
        scores_by_text = {text: scores[chunk_id] for chunk_id, text in texts.items()}
        self.upstream_replies[self.mget_path] = {"docs": [
            {**self.passage_doc, "_id": chunk_id, "_source": {
                **source, "text": texts[chunk_id], "doc_id": f"opinion-{chunk_id}", "document_text": document_text,
            }}
            for chunk_id in reversed(chunk_ids)
        ]}

        def score(request: httpx.Request) -> httpx.Response:
            sent = json.loads(request.content)
            self.assertCountEqual(sent["documents"], texts.values())
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": scores_by_text[text]}
                for index, text in reversed(list(enumerate(sent["documents"])))
            ]})

        self.rerank_transport = httpx.MockTransport(score)
        key_file = self.settings.embed_key_file.with_name("reranker")
        key_file.write_text("fictitious-final-set-rerank-key", encoding="utf-8")
        settings = replace(self.settings, rerank_url="http://fixture-reranker", rerank_key_file=key_file)
        with patch.object(self, "upstream", wraps=self.upstream) as stores:
            response = self.request(settings=settings, private_values=private_values)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(sum(call.args[0].url.path == self.mget_path for call in stores.call_args_list), 1)
            retrieve_row = self.turn_row()
            stores.reset_mock()
            full = self.request(
                settings=settings, payload=FULL_TURN, private_values=(document_text,),
                answer_values=(self.opinion_name, *texts.values()), scrape=True,
            )
            self.assertEqual(sum(call.args[0].url.path == self.mget_path for call in stores.call_args_list), 1)

        retrieval = response.json()
        self.assertEqual(retrieval["retrieval_config_hash"], turn_hash(config))
        self.assertEqual(len(retrieval["pool"]), candidate_count)
        self.assertTrue(all(not entry["pinned"] and entry["stage2_score"] is not None for entry in retrieval["pool"]))
        expected_ids = list(reversed(chunk_ids))[:limit]
        final_set = retrieval["final_set"]
        self.assertEqual([hit["chunk_id"] for hit in final_set], expected_ids)
        self.assertEqual([hit["stage2_score"] for hit in final_set], [scores[chunk_id] for chunk_id in expected_ids])
        self.assertEqual([hit["seat"] for hit in final_set], ["score"] * limit)
        self.assertEqual(retrieval["timings_ms"]["passages"], 0.0)
        self.assertEqual(retrieval["timings_ms"]["rerank_passages"], 1000.0)
        summary = retrieval["provenance"]["final_set"]
        self.assertEqual(summary, {
            "k": limit, "mode": config["hierarchy.mode"], "ordered_by": "weighted",
            "reserved_controlling": config["final_reserved_controlling"],
            "reserved_matter": config["final_reserved_matter"],
            "reserved_exact_object": config["final_reserved_exact_object"],
            "per_document_cap": config["per_document_cap"], "budget_tokens": config["context_budget_tokens"],
            "candidates": candidate_count, "size": limit, "pinned": 0, "controlling_seated": 0, "matter_seated": 0,
            "pins_past_share": 0, "object_seats": {},
            "by_tier": {"persuasive": limit}, "tokens": limit * source["token_count"],
            "document_capped": 0, "exempt_documents": 0, "budget_dropped": 0, "scope_dropped": 0, "objects_unseated": [],
            "document_cap_exemption": "cite",
            "floor": floor, "floor_dropped": 0, "best_under_floor": None,
        })
        self.assertEqual(retrieve_row["stop_after"], "retrieve")
        self.assertEqual(json.loads(retrieve_row["evidence"]), final_set)
        self.assertEqual(json.loads(retrieve_row["provenance"])["final_set"], summary)

        emitted = self.read_events(full)
        kind, phase = emitted[limit]
        self.assertEqual((kind, phase["stage"]), ("phase", "retrieve"))
        self.assertEqual(phase["retrieval"]["final_set"], final_set)
        full_row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(json.loads(full_row["evidence"]), [
            {**hit, "authority_tier": "circuit_published"} for hit in final_set
        ])
        self.assertEqual(json.loads(full_row["provenance"])["final_set"], summary)
        timings = json.loads(full_row["timings_ms"])
        through_rerank_ms = phase["retrieval"]["timings_ms"]["total"]
        self.assertLess(through_rerank_ms, timings["total"])
        self.assert_turn_metrics(full_row, (
            (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
            (measures.THROUGH_RERANK_METRIC, measures.THROUGH_RERANK_BUCKETS, through_rerank_ms),
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))

    def reranker_settings(self, respond: Callable[[httpx.Request], httpx.Response]) -> Settings:
        self.rerank_transport = httpx.MockTransport(respond)
        key_file = self.settings.embed_key_file.with_name("reranker")
        key_file.write_text("fictitious-under-floor-rerank-key", encoding="utf-8")
        return replace(self.settings, rerank_url="http://fixture-reranker", rerank_key_file=key_file)

    def keep_supreme_court_hits(self) -> None:
        supreme = self.settings.courts_scotus
        for path, fixture in ((self.dense_path, "dense-grouped.json"), ("controlling", "controlling-grouped.json")):
            reply = turn_fixture(fixture)
            reply["result"]["groups"] = [
                group for group in reply["result"]["groups"] if group["hits"][0]["payload"]["court"] in supreme
            ]
            self.upstream_replies[path] = reply
        lexical_reply = turn_fixture("lexical-collapsed.json")
        lexical_reply["hits"]["hits"] = [row for row in self.lexical_hits if row["_source"]["court"] in supreme]
        self.upstream_replies[self.lexical_path] = lexical_reply

    def empty_retrieval_with_citation(self) -> str:
        self.empty_retrieval_legs()
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        exact = ExactObject("case_cite", 0, len(citation), citation)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(((exact, None),), ()))
        self.upstream_replies[self.msearch_path] = turn_fixture("objects-msearch-empty.json")
        return citation

    def test_live_generation_404_refuses_under_each_leg_before_streaming(self) -> None:
        citation = self.empty_retrieval_with_citation()
        sentinel = f"Fictitious missing-index details for {citation}"
        absent = httpx.Response(404, text=sentinel)
        multi_search = turn_fixture("objects-msearch-empty.json")
        multi_search["responses"][1] = {"status": 404, "error": sentinel}
        for word, key, reply in (
            ("dense", self.dense_path, absent), ("lexical", self.lexical_path, absent),
            ("controlling", "controlling", absent), ("objects", self.msearch_path, absent),
            ("objects", self.msearch_path, multi_search),
        ):
            with self.subTest(word=word, item=reply is multi_search), patch.dict(self.upstream_replies, {key: reply}):
                response = self.request(payload={**FULL_TURN, "message": citation}, private_values=(citation, sentinel), scrape=True)
                self.assert_refused(response, 503, State.NO_LIVE_GENERATION, word, pinned=True)
                self.assertEqual(response.json()["error"]["message"], notice.SEARCH_UNAVAILABLE)
                row = self.assert_failed_row(State.NO_LIVE_GENERATION, word)
                self.assertIsNone(row["pool"])
                self.assertIsNone(row["misses"])
                self.assertIn(key, self.requests)
                self.assertNotIn(self.scroll_path, self.requests)
                self.assertNotIn("lexical_count", self.requests)
                self.assertEqual(self.engine_requests, [])
                self.assert_turn_metrics(row, ())

    def test_live_generation_with_empty_stores_refuses_before_stream_or_pool(self) -> None:
        citation = self.empty_retrieval_with_citation()
        self.upstream_replies[self.scroll_path] = {"status": "ok", "result": {"points": []}}
        self.upstream_replies["lexical_count"] = {
            **turn_fixture("lexical-collapsed.json"), "hits": {"total": {"value": 0, "relation": "eq"}, "hits": []},
        }
        for body in (FULL_TURN, RETRIEVE):
            with self.subTest(stop_after=body.get("stop_after")):
                response = self.request(payload={**body, "message": citation}, private_values=(citation,), scrape=True)
                self.assert_refused(response, 503, State.NO_LIVE_GENERATION, "dense", pinned=True)
                self.assertEqual(response.json()["error"]["message"], notice.SEARCH_UNAVAILABLE)
                row = self.assert_failed_row(State.NO_LIVE_GENERATION, "dense")
                self.assertEqual(row["stop_after"], body.get("stop_after"))
                self.assertIsNone(row["pool"])
                self.assertIsNone(row["misses"])
                self.assertEqual(self.requests.keys(), {
                    MODELS_ROUTE, "/v1/embeddings", self.dense_path, self.lexical_path, self.msearch_path,
                    "controlling", self.scroll_path, "lexical_count",
                })
                self.assertEqual(self.engine_requests, [])
                self.assert_turn_metrics(row, ())

    def test_absent_named_generation_from_a_leg_or_the_guard_is_not_readable(self) -> None:
        citation = self.empty_retrieval_with_citation()
        sentinel = "Fictitious named generation diagnostics"
        for key, word in ((self.lexical_path, "lexical"), (self.scroll_path, "dense")):
            with self.subTest(key=key), patch.dict(self.upstream_replies, {key: httpx.Response(404, text=sentinel)}):
                response = self.request(
                    payload={**RETRIEVE, "message": citation, "generation": self.generation},
                    private_values=(citation, sentinel), scrape=True,
                )
                self.assert_refused(response, 409, State.GENERATION_NOT_READABLE, word, pinned=True)
                self.assertEqual(response.json()["error"]["message"], "The named generation cannot be read.")
                row = self.assert_failed_row(State.GENERATION_NOT_READABLE, word)
                self.assertIsNone(row["pool"])
                self.assertIn(key, self.requests)
                self.assert_turn_metrics(row, ())

    def test_any_leg_with_hits_skips_both_servable_reads(self) -> None:
        citation = self.empty_retrieval_with_citation()
        for key, fixture in (
            (self.dense_path, "dense-grouped.json"), (self.lexical_path, "lexical-collapsed.json"),
            ("controlling", "controlling-grouped.json"), (self.msearch_path, "objects-msearch.json"),
        ):
            with self.subTest(key=key), patch.dict(self.upstream_replies, {key: turn_fixture(fixture)}):
                response = self.request(payload={**RETRIEVE, "message": citation}, private_values=(citation,))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(response.json()["pool"])
                self.assertNotIn(self.scroll_path, self.requests)
                self.assertNotIn("lexical_count", self.requests)
                if key == self.msearch_path:
                    self.assertEqual(self.later_copy_reads, [])

    def assert_fixed_references(
        self, emitted: list[tuple[str, dict[str, Any]]], message: str, *, paragraph: str | None, closing: str,
        end: str = "abstained",
    ) -> None:
        self.assertEqual([kind for kind, _ in emitted if kind != "phase"], ["answer"])
        retrieval, = (body["retrieval"] for kind, body in emitted if kind == "phase" and body["stage"] == "retrieve")
        self.assertEqual((retrieval["support_level"], retrieval["final_set"]), ("none", []))
        answer = emitted[-1][1]
        self.assertEqual((answer["end"], answer["sentences"], answer["parts"]), (end, [], []))
        self.assertNotIn("generation", answer["timings_ms"])
        text = answer["text"]
        blocks = text.split("\n\n")
        self.assertEqual(blocks[-1], closing)
        for block in blocks:
            self.assertIsNotNone(re.fullmatch(notice.FIXED_PARAGRAPH_PATTERN, block))
        shown = [block for block in blocks if re.fullmatch(notice.LOOKED_FOR_PATTERN, block)]
        self.assertEqual(shown, [paragraph] if paragraph else [])
        if paragraph:
            self.assertEqual(blocks[1], paragraph)
        # The examples use normalized spellings. Every displayed form, including
        # those repeated in the miss list, must occur in the question itself.
        for reference in extract(text):
            self.assertIn(reference.text, message)
        for cite in re.findall(r"\b[0-9]+ F\.[0-9]+th [0-9]+\b", text):
            self.assertIn(cite, message)
        row = self.assert_answer_row(emitted, end)
        self.assertEqual(json.loads(row["evidence"]), [])

    def test_missing_indexed_cite_and_statute_are_the_questions_own_forms(self) -> None:
        self.empty_retrieval_legs()
        cite = "999 F.9th 9999"
        statute = "18 U.S.C. § 9901"
        message = f"{cite} and {statute} on the fictitious harbor?"
        exact = ExactObject("case_cite", 0, len(cite), cite)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(((exact, cite),), ()))
        empty = turn_fixture("objects-msearch-empty.json")["responses"]
        self.upstream_replies[self.msearch_path] = {"responses": [*empty, empty[0]]}
        emitted = self.read_events(self.request(payload={"message": message}))
        self.assert_fixed_references(
            emitted, message, paragraph=f"Looked for: {cite} and {statute}. Not found in GIDEON's corpus: {cite} and {statute}.",
            closing=f"{MISSING_ALL} {KEPT}",
        )

    def test_empty_retrieval_for_two_missing_statutes_abstains_with_every_reference_missed(self) -> None:
        self.empty_retrieval_legs()
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [empty, empty]}
        references = "18 U.S.C. § 9901 and 18 U.S.C. § 9902"
        message = f"{MESSAGE} under {references}"
        emitted = self.read_events(self.request(payload={"message": message}))
        self.assert_fixed_references(
            emitted, message, paragraph=f"Looked for: {references}. Not found in GIDEON's corpus: {references}.",
            closing=f"{MISSING_ALL} {KEPT}",
        )

    def test_missing_statute_and_unrecognized_words_offer_different_suggestions(self) -> None:
        statute = "18 U.S.C. § 9901"
        for message, paragraph, suggestion in (
            (f"{MESSAGE} under {statute}", f"Looked for: {statute}. Not found in GIDEON's corpus: {statute}.", MISSING),
            (f"{MESSAGE} under {statute} in the Eleventh Circuit",
             f"Looked for: {statute}. Not found in the courts searched: {statute}.", f"{MISSING} {NAMED}"),
            (MESSAGE, NONE_RECOGNIZED, GIVE_CITE),
            (f"{MESSAGE} in the Eleventh Circuit", NONE_RECOGNIZED, f"{NAMED} {GIVE_CITE}"),
        ):
            with self.subTest(message=message):
                self.empty_retrieval_legs()
                empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
                self.upstream_replies[self.msearch_path] = {"responses": [empty]}
                emitted = self.read_events(self.request(payload={"message": message}))
                self.assert_fixed_references(emitted, message, paragraph=paragraph, closing=f"{suggestion} {KEPT}")

    def test_past_cap_statute_stays_out_of_both_lists_and_gets_a_separate_suggestion(self) -> None:
        self.empty_retrieval_legs()
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [empty]}
        first = "18 U.S.C. § 9901"
        later = "18 U.S.C. § 9902"
        message = f"{MESSAGE} under {first} or {later}"
        emitted = self.read_events(self.request(payload={"message": message, "overrides": {"exact_object_cap": 1}}))
        self.assert_fixed_references(
            emitted, message, paragraph=f"Looked for: {first}. Not found in GIDEON's corpus: {first}.",
            closing=f"{MISSING} {PAST_CAP} {KEPT}",
        )
        self.assertNotIn(later, emitted[-1][1]["text"])

    def test_state_code_section_alone_is_recognized_and_left_unsearched(self) -> None:
        self.empty_retrieval_legs()
        message = "Fictitious State Code § 9988"
        state = ExactObject("state_code", 0, len(message), message)
        extracted = objects.TurnExtraction((objects.TurnObject(0, state, None),), ())
        with patch.object(objects, "extract_objects", AsyncMock(return_value=extracted)):
            emitted = self.read_events(self.request(payload={"message": message}))
        self.assert_fixed_references(
            emitted, message, paragraph="Recognized and not searched by name: a state code section.", closing=f"{PLAIN} {KEPT}",
        )
        self.assertNotIn(message, emitted[-1][1]["text"])

    def test_empty_existence_result_names_the_missing_statute_without_suggestions(self) -> None:
        self.empty_retrieval_legs()
        self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
        empty = turn_fixture("objects-msearch-empty.json")["responses"][0]
        self.upstream_replies[self.msearch_path] = {"responses": [empty]}
        statute = "18 U.S.C. § 9901"
        message = f"Is there a fictitious holding under {statute}?"
        emitted = self.read_events(self.request(
            payload={"message": message, "overrides": {"query_plan": "on"}}, numbered_legs=True,
        ))
        self.assert_fixed_references(
            emitted, message, end="complete", closing=notice.EXISTENCE_SCOPE,
            paragraph=f"Looked for: {statute}. Not found in GIDEON's corpus: {statute}.",
        )
        self.assertNotIn(MISSING, emitted[-1][1]["text"])

    def test_frozen_turn_without_support_uses_the_plain_close_and_states_no_search_facts(self) -> None:
        # The wire requires at least one passage. Supply an empty frozen set at the evidence boundary.
        evidence = frozen_evidence_fixture()
        carried = replace(frozen.read(evidence), passages=())
        message = "Fictitious question under 18 U.S.C. § 9901"
        with patch.object(frozen, "read", return_value=carried):
            emitted = self.read_events(self.request(payload={"message": message, "evidence": evidence}))
        self.assert_fixed_references(emitted, message, paragraph=None, closing=f"{PLAIN} {KEPT}")
        self.assertNotIn("Looked for:", emitted[-1][1]["text"])
        self.assertNotIn(NONE_RECOGNIZED, emitted[-1][1]["text"])

    def test_healthy_empty_retrieval_abstains_and_counts_overlapping_guard_reads_once(self) -> None:
        citation = self.empty_retrieval_with_citation()
        upstream = self.upstream
        timing_keys = {
            "record", "extraction", "history", "plan", "embedding", "dense", "controlling", "lexical", "objects",
            "later_copies", "carry", "attachments", "fusion", "rerank_passages", "rerank_queue", "rerank", "passages", "amendment_search",
            "cited_cases", "retrieval", "total", "citation_prior",
        }
        # The four legs each take one tick. The guard spans overlap for one tick,
        # covering three ticks in all, and fusion takes one more.
        retrieval_ms = (4 + 3 + 1) * 1000
        for fail_after_fusion in (False, True):
            lexical_counted = asyncio.Event()

            async def respond(request: httpx.Request, lexical_counted: asyncio.Event = lexical_counted) -> httpx.Response:
                if request.url.path == self.scroll_path:
                    await lexical_counted.wait()
                key = self.store_key(request)
                response = upstream(request)
                if key == "lexical_count":
                    lexical_counted.set()
                return response

            failure = TurnFailure(State.STORE_REPLY_INVALID, "passages")
            passages_fetch = patch.object(endpoint.passages, "fetch", side_effect=failure) if fail_after_fusion else nullcontext()
            with self.subTest(fail_after_fusion=fail_after_fusion), patch.object(self, "upstream", respond), passages_fetch:
                response = self.request(payload={**FULL_TURN, "message": citation}, private_values=(citation,), scrape=True)
                self.assertIn(self.scroll_path, self.requests)
                self.assertIn("lexical_count", self.requests)
                self.assertEqual(self.later_copy_reads, [])
                self.assertEqual(self.engine_requests, [])
                if fail_after_fusion:
                    self.assert_refused(response, 502, failure.state, failure.word, pinned=True)
                    row = self.assert_failed_row(failure.state, failure.word)
                else:
                    emitted = self.read_events(response)
                    self.assertEqual([kind for kind, _ in emitted], ["phase", "answer"])
                    (_, phase), (_, answer) = emitted
                    self.assertEqual(phase["stage"], "retrieve")
                    retrieval = phase["retrieval"]
                    self.assertEqual((retrieval["pool"], retrieval["final_set"], retrieval["support_level"]), ([], [], "none"))
                    cite = notice.LookedForItem("case_cite")
                    self.assertEqual(answer["text"], notice.abstention_notice(
                        self.searched_fixture_corpus((self.lockfile,)), (),
                        facts=notice.LookedForFacts(True, (cite,), not_found=(cite,), every_missed=True),
                    ))
                    self.assertEqual(set(retrieval["timings_ms"]), timing_keys)
                    self.assertEqual(set(answer["timings_ms"]), timing_keys)
                    self.assertEqual(retrieval["timings_ms"]["later_copies"], 0)
                    self.assertEqual(retrieval["provenance"]["later_copies"], {
                        "read": 0, "substituted": 0, "substitutions": [],
                    })
                    self.assertEqual(retrieval["timings_ms"]["retrieval"], retrieval_ms)
                    row = self.assert_answer_row(emitted, "abstained")
                self.assertEqual(json.loads(row["timings_ms"])["retrieval"], retrieval_ms)
                self.assert_turn_metrics(row, ((measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, retrieval_ms),))

    def test_later_copy_provenance_caps_detail_with_the_whole_substitution_count(self) -> None:
        cap = latercopy.SUBSTITUTION_CAP
        earlier = [later_copy_fixture_id(f"earlier {index}") for index in range(cap + 2)]
        later = [later_copy_fixture_id(f"later {index}") for index in range(len(earlier))]
        self.lexical_candidates(earlier)
        self.later_copy_targets = dict(zip(earlier, ((chunk_id, "published") for chunk_id in later), strict=True))

        response = self.request()

        self.assertEqual(response.status_code, 200, response.text)
        expected = {
            "read": len(earlier),
            "substituted": len(later),
            "substitutions": [
                {"leg": "lexical", "rank": rank, "from": source, "to": target}
                for rank, (source, target) in enumerate(zip(earlier[:cap], later[:cap], strict=True), start=1)
            ],
        }
        self.assertEqual(response.json()["provenance"]["later_copies"], expected)
        self.assertEqual(json.loads(self.turn_row()["provenance"])["later_copies"], expected)

    def test_retrieve_below_the_floor_keeps_the_ranked_pool_and_records_no_support(self) -> None:
        fixture = turn_fixture("rerank-under-floor.json")
        reranker = Mock(return_value=httpx.Response(200, json=fixture))
        settings = self.reranker_settings(reranker)

        response = self.request(settings=settings, payload=RETRIEVE)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "application/json")
        reranker.assert_called_once()
        self.assertEqual(self.engine_requests, [])
        body = response.json()
        self.assertEqual(body["support_level"], "none")
        self.assertEqual(body["final_set"], [])
        candidates = [doc["_id"] for doc in json.loads(self.requests[self.mget_path].content)["docs"]]
        scores = [result["relevance_score"] for result in fixture["results"]]
        self.assertCountEqual([entry["chunk_id"] for entry in body["pool"]], candidates)
        self.assertEqual([entry["stage2_score"] for entry in body["pool"]], sorted(scores, reverse=True))
        floor = RETRIEVAL_CONFIG["abstention.floor"]
        self.assertLess(max(scores), floor)
        support = {
            "level": "none", "count": 0, "thin_below": RETRIEVAL_CONFIG["abstention.thin_below"],
            "floor": floor, "dropped": len(scores), "best_under_floor": max(scores),
            "question": {"kind": "law", "decided_by": "default", "every_instance": False},
            "exemption": None,
            "out_of_corpus_scope": False,
        }
        self.assertEqual(body["provenance"]["support"], support)
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["support_level"]), ("reply", "none"))
        self.assertEqual(json.loads(row["evidence"]), [])
        self.assertEqual(json.loads(row["pool"]), body["pool"])
        self.assertEqual(json.loads(row["provenance"])["support"], support)
        self.assertEqual(json.loads(row["misses"]), [{
            "kind": "abstention", "floor": floor, "best_score": max(scores),
            "chunk_ids": [entry["chunk_id"] for entry in body["pool"]],
            "scope_courts": [],
        }])

    def test_abstention_streams_only_retrieval_and_notice_and_keeps_the_row_pool(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        fixture = turn_fixture("rerank-under-floor.json")
        settings = self.reranker_settings(lambda _: httpx.Response(200, json=fixture))
        overrides = {"thinking_budget": 23}
        source = self.passage_doc["_source"]
        assert settings.rerank_key_file is not None
        private_values = (source["text"], settings.rerank_key_file.read_text(encoding="utf-8"))
        sent: list[Message] = []

        retrieved = self.request(settings=settings, payload=RETRIEVE, private_values=private_values)
        self.assertEqual(self.engine_requests, [])
        response = self.request(
            settings=settings, payload={**FULL_TURN, "overrides": overrides, "history": []},
            on_send=sent.append, private_values=private_values,
        )
        self.assertIsNone(self.treatment_cursor)
        self.assertEqual(self.engine_requests, [])
        self.assertEqual(retrieved.status_code, 200, retrieved.text)
        retrieval = retrieved.json()
        self.assertTrue(retrieval["pool"])
        self.assertEqual(retrieval["final_set"], [])
        self.assertEqual(retrieval["support_level"], "none")
        emitted = self.read_events(response)
        self.assertEqual([kind for kind, _ in emitted], ["phase", "answer"])
        # The ranked pool stays, as an answering turn's does; only passages and the final set are empty.
        # The thinking override moves the turn's hash alone.
        override_hash = baselines.expected_config_hash(None, reranker=True, thinking_budget=overrides["thinking_budget"])
        self.assertNotEqual(override_hash, retrieval["retrieval_config_hash"])
        empty_history = {**_NO_HISTORY_BEFORE_STRIP, "citations_removed": 0}
        self.assertEqual(emitted[0][1], {
            "stage": "retrieve", "retrieval": {
                **retrieval, "retrieval_config_hash": override_hash,
                "provenance": {**retrieval["provenance"], "history": empty_history},
            },
            "line": f"Searched {self.lockfile} · no passage met the bar",
        })
        answer = emitted[1][1]
        total = answer["timings_ms"]["total"]
        self.assertGreater(total, retrieval["timings_ms"]["total"])
        supreme, circuit = self.searched_fixture_corpus((self.lockfile,)).court_names
        self.assertEqual(answer, {
            "text": (
                "Legal found nothing in GIDEON's corpus that supports an answer to this question.\n\n"
                f"{NONE_RECOGNIZED}\n\n"
                f"Searched: {supreme} and {circuit}, case law as of December 31, 2098.\n\n"
                f"{GIVE_CITE} {KEPT}"
            ),
            "end": "abstained", "timings_ms": {**retrieval["timings_ms"], "total": total},
            "sentences": [], "parts": [],
        })
        self.assertEqual(sent[-1], {"type": "http.response.body", "body": b"", "more_body": False})

        row = self.turn_row()
        self.assertEqual((row["outcome"], row["support_level"]), ("abstained", "none"))
        self.assertEqual(json.loads(row["overrides"]), overrides)
        audit = self.assert_research_audit(row)
        self.assertEqual((audit["detail"]["outcome"], audit["detail"]["support_level"], audit["detail"]["returned"]), ("abstained", "none", []))
        self.assertEqual(json.loads(row["pool"]), retrieval["pool"])
        self.assertEqual(json.loads(row["evidence"]), [])
        self.assertEqual(json.loads(row["provenance"])["history"], empty_history)
        self.assertEqual(json.loads(row["timings_ms"]), answer["timings_ms"])
        self.assertEqual(json.loads(row["misses"]), [{
            "kind": "abstention", "floor": RETRIEVAL_CONFIG["abstention.floor"],
            "best_score": max(result["relevance_score"] for result in fixture["results"]),
            "chunk_ids": [entry["chunk_id"] for entry in retrieval["pool"]],
            "scope_courts": [],
        }])
        self.assertIsNone(row["engine_counters"])
        self.assertIsNone(row["generator_repository"])

    def test_scoped_abstention_names_the_absent_court_from_the_court_file(self) -> None:
        self.keep_supreme_court_hits()
        typed_court = "FiRsT CiR."
        message = f"{MESSAGE} in the {typed_court}"
        court_file = turn_fixture("courts.json")
        court_id = "ca1"
        court_name = court_file["courts"][court_id]["name"]
        self.assertNotIn(court_id, court_file["lockfiles"][self.lockfile]["courts"])

        response = self.request(payload={"message": message}, private_values=(message, typed_court))

        emitted = self.read_events(response)
        (phase_kind, phase), (answer_kind, answer) = emitted
        self.assertEqual((phase_kind, phase["stage"], answer_kind), ("phase", "retrieve", "answer"))
        retrieval = phase["retrieval"]
        self.assertEqual((retrieval["support_level"], retrieval["final_set"]), ("none", []))
        scope = retrieval["provenance"]["filters"]["user_stated_scope"]
        self.assertEqual(scope["out_of_corpus"], [court_id])
        self.assertIs(scope["names_installed"], False)
        support = retrieval["provenance"]["support"]
        self.assertIs(support["out_of_corpus_scope"], True)
        self.assertEqual(self.engine_requests, [])
        self.assertEqual([call.kwargs["dbname"] for call in self.connect.await_args_list], [
            self.settings.record.database_name, self.settings.corpus_record.database_name, self.settings.record.database_name,
        ])
        self.assertEqual(self.requests.keys(), {
            MODELS_ROUTE, "/v1/embeddings", self.dense_path, self.lexical_path, "controlling", self.mget_path,
        })
        self.assertEqual(
            phase["line"],
            f"Searched {self.lockfile} · limited to {court_name} · {court_name} is outside the corpus"
            " · not answered from other courts",
        )
        self.assertEqual(answer["text"], self.expected_scope_notice(court_name))
        row = self.assert_answer_row(emitted, "abstained")
        self.assertNotIn(court_name, repr(row))
        self.assertNotIn(court_name, repr(self.audit_row()))
        self.assertEqual(json.loads(row["misses"])[0]["scope_courts"], [court_id])
        self.assertEqual(json.loads(row["provenance"])["support"], support)

        enabled_counts = retrieval["provenance"]["final_set"]
        response = self.request(payload={
            "message": message, "overrides": {"abstention.out_of_corpus_scope": "off"},
        }, private_values=(message, typed_court))
        emitted = self.read_events(response)
        row = self.assert_answer_row(emitted, "complete")
        selected = json.loads(row["evidence"])
        self.assertTrue(selected)
        off_phase, = (event for kind, event in emitted if kind == "phase" and event["stage"] == "retrieve")
        count = len(selected)
        passage_piece = "1 passage" if count == 1 else f"{count} passages"
        self.assertEqual(
            off_phase["line"],
            f"Searched {self.lockfile} · limited to {court_name} · {court_name} is outside the corpus · {passage_piece}",
        )
        self.assertEqual(enabled_counts["scope_dropped"], len(selected))
        self.assertEqual(json.loads(row["pool"]), retrieval["pool"])
        provenance = json.loads(row["provenance"])
        self.assertEqual(provenance["filters"]["user_stated_scope"], scope)
        self.assertIs(provenance["support"]["out_of_corpus_scope"], False)
        self.assertIsNone(row["misses"])

    def test_naming_the_supreme_court_beside_an_uninstalled_court_keeps_the_answer(self) -> None:
        self.keep_supreme_court_hits()
        message = f"{MESSAGE} in the First Circuit or the Supreme Court?"

        emitted = self.read_events(self.request(payload={"message": message}))

        row = self.assert_answer_row(emitted, "complete")
        detail = json.loads(row["provenance"])
        self.assertEqual(detail["filters"]["user_stated_scope"]["out_of_corpus"], ["ca1"])
        self.assertIs(detail["filters"]["user_stated_scope"]["names_installed"], True)
        self.assertIs(detail["support"]["out_of_corpus_scope"], False)
        self.assertTrue(json.loads(row["evidence"]))

    def test_scope_abstention_keeps_the_floor_miss_when_no_hits_remain(self) -> None:
        self.keep_supreme_court_hits()
        fixture = turn_fixture("rerank-under-floor.json")
        score, = (result for result in fixture["results"] if result["index"] == 0)
        reranker = Mock(return_value=httpx.Response(200, json={**fixture, "results": [score]}))
        settings = self.reranker_settings(reranker)
        message = f"{MESSAGE} in the FiRsT CiR."
        court_id = "ca1"
        court_name = turn_fixture("courts.json")["courts"][court_id]["name"]
        supreme, = self.searched_fixture_corpus((self.lockfile,), court_ids=self.settings.courts_scotus).court_names
        ordinary_notice = (
            "Legal found nothing in GIDEON's corpus that supports an answer to this question.\n\n"
            f"{NONE_RECOGNIZED}\n\n"
            f"Searched: {supreme}, case law as of December 31, 2098.\n\n"
            f"The court you named, {court_name}, is outside GIDEON's corpus.\n\n"
            f"{NAMED} {GIVE_CITE} {KEPT}"
        )

        for rule, expected_notice, final_piece in (
            ("on", self.expected_scope_notice(court_name), "not answered from other courts"),
            ("off", ordinary_notice, "no passage met the bar"),
        ):
            with self.subTest(rule=rule):
                emitted = self.read_events(self.request(settings=settings, payload={
                    "message": message, "overrides": {"abstention.out_of_corpus_scope": rule},
                }))
                (phase_kind, phase), (answer_kind, answer) = emitted
                self.assertEqual((phase_kind, phase["stage"], answer_kind), ("phase", "retrieve", "answer"))
                self.assertEqual(phase["line"], (
                    f"Searched {self.lockfile} · limited to {court_name} · {court_name} is outside the corpus · {final_piece}"
                ))
                self.assertEqual(answer["text"], expected_notice)

                row = self.assert_answer_row(emitted, "abstained")
                candidate, = json.loads(row["pool"])
                detail = json.loads(row["provenance"])
                self.assertIs(detail["support"]["out_of_corpus_scope"], rule == "on")
                self.assertEqual(detail["final_set"]["scope_dropped"], 0)
                self.assertEqual(json.loads(row["misses"]), [{
                    "kind": "abstention", "scope_courts": [court_id] if rule == "on" else [],
                    "floor": RETRIEVAL_CONFIG["abstention.floor"], "best_score": score["relevance_score"],
                    "chunk_ids": [candidate["chunk_id"]],
                }])

    def test_empty_existence_stream_completes_with_the_scoped_result(self) -> None:
        self.empty_retrieval_legs()
        court_file = turn_fixture("courts.json")
        court_id = "ca1"
        court_name = court_file["courts"][court_id]["name"]
        self.assertNotIn(court_id, court_file["lockfiles"][self.lockfile]["courts"])

        for suffix, court_names in (("", ()), (" in the FiRsT CiR.", (court_name,))):
            with self.subTest(courts=court_names):
                if court_names:
                    self.keep_supreme_court_hits()
                self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
                response = self.request(
                    payload={"message": f"{MESSAGE}{suffix}", "overrides": {"query_plan": "on"}},
                    numbered_legs=True, scrape=True,
                )

                emitted = self.read_events(response)
                (phase_kind, phase), (answer_kind, answer) = emitted
                self.assertEqual((phase_kind, phase["stage"], answer_kind), ("phase", "retrieve", "answer"))
                retrieval = phase["retrieval"]
                self.assertEqual(retrieval["support_level"], "none")
                self.assertEqual(retrieval["final_set"], [])
                self.assertIs(bool(retrieval["pool"]), bool(court_names))
                provenance = retrieval["provenance"]
                self.assertEqual((provenance["plan_mode"], provenance["route"]), ("on", "existence"))
                support = provenance["support"]
                self.assertEqual(support["exemption"], "existence")
                self.assertIs(support["out_of_corpus_scope"], bool(court_names))
                self.assertEqual(provenance["final_set"]["scope_dropped"], len(retrieval["pool"]))
                stated_scope = provenance["filters"]["user_stated_scope"]
                if court_names:
                    self.assertEqual(stated_scope["out_of_corpus"], [court_id])
                    scope_line = f" · limited to {court_name} · {court_name} is outside the corpus"
                    final_piece = "not answered from other courts"
                else:
                    self.assertIsNone(stated_scope)
                    scope_line = ""
                    final_piece = "no passage met the bar"
                self.assertEqual(phase["line"], f"Searched {self.lockfile}{scope_line} · {final_piece}")
                searched = self.searched_fixture_corpus(
                    (self.lockfile,), court_ids=self.settings.courts_scotus if court_names else None,
                )
                searched_names = " and ".join(searched.court_names)
                outside = tuple(f"The court you named, {name}, is outside GIDEON's corpus." for name in court_names)
                self.assertEqual(answer["text"], "\n\n".join((
                    "Legal found no holding on this in GIDEON's corpus.",
                    NONE_RECOGNIZED,
                    f"Searched: {searched_names}, case law as of December 31, 2098.",
                    *outside,
                    "Not finding a holding here is not evidence that none exists.",
                )))
                self.assertEqual((answer["sentences"], answer["parts"]), ([], []))
                request, = self.engine_requests
                self.assertTrue(is_plan_request(request))

                row = self.assert_answer_row(emitted, "complete")
                self.assertEqual((row["support_level"], row["plan_mode"]), ("none", "on"))
                self.assertEqual(json.loads(row["provenance"])["support"], support)
                self.assertEqual(json.loads(row["evidence"]), [])
                self.assertEqual(json.loads(row["misses"]), [{
                    "kind": "abstention", "floor": support["floor"], "best_score": None, "chunk_ids": [],
                    "scope_courts": [court_id] if court_names else [],
                }])
                self.assertIsNone(row["engine_counters"])
                self.assertIsNone(row["generator_repository"])
                self.assert_turn_metrics(row, ((
                    measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, retrieval["timings_ms"]["retrieval"],
                ),))

    def test_retrieve_only_empty_existence_reports_the_exemption(self) -> None:
        self.empty_retrieval_legs()
        self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))

        response = self.request(payload={**RETRIEVE, "overrides": {"query_plan": "on"}}, numbered_legs=True)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "application/json")
        body = response.json()
        self.assertEqual((body["stage"], body["support_level"], body["final_set"]), ("retrieve", "none", []))
        provenance = body["provenance"]
        self.assertEqual((provenance["route"], provenance["support"]["exemption"]), ("existence", "existence"))
        request, = self.engine_requests
        self.assertTrue(is_plan_request(request))
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["support_level"]), ("reply", "none"))
        self.assertEqual(json.loads(row["provenance"])["support"], provenance["support"])
        self.assert_research_audit(row)

    def test_existence_abstains_when_the_budget_empties_the_final_set(self) -> None:
        self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
        budget = self.passage_doc["_source"]["token_count"] - 1

        response = self.request(
            payload={**FULL_TURN, "overrides": {"query_plan": "on", "context_budget_tokens": budget}},
            numbered_legs=True,
        )

        emitted = self.read_events(response)
        (phase_kind, phase), (answer_kind, answer) = emitted
        self.assertEqual((phase_kind, phase["stage"], answer_kind), ("phase", "retrieve", "answer"))
        retrieval = phase["retrieval"]
        self.assertEqual(retrieval["support_level"], "none")
        self.assertTrue(retrieval["pool"])
        self.assertEqual(retrieval["final_set"], [])
        provenance = retrieval["provenance"]
        self.assertEqual(provenance["route"], "existence")
        self.assertGreater(provenance["final_set"]["budget_dropped"], 0)
        self.assertIsNone(provenance["support"]["exemption"])
        self.assertEqual(phase["line"], f"Searched {self.lockfile} · the passages found were too long to use")
        self.assertEqual(answer["text"], notice.abstention_notice(
            self.searched_fixture_corpus((self.lockfile,)), (), facts=notice.LookedForFacts(False),
        ))
        request, = self.engine_requests
        self.assertTrue(is_plan_request(request))
        row = self.assert_answer_row(emitted, "abstained")
        self.assertEqual(row["support_level"], "none")
        self.assertIsNone(json.loads(row["provenance"])["support"]["exemption"])

    def test_reporter_pin_answers_even_at_the_maximum_floor(self) -> None:
        citation = "444 U. S. 987"  # Fictitious reporter cite.
        exact = ExactObject("case_cite", 0, len(citation), citation)
        self.case_extractor = Mock(return_value=CaseCiteExtraction(((exact, "444 U.S. 987"),), ()))
        reply = turn_fixture("objects-msearch.json")
        held = reply["responses"][0]
        empty_citing = turn_fixture("objects-msearch-empty.json")["responses"][1]
        self.upstream_replies[self.msearch_path] = {**reply, "responses": [held, empty_citing]}
        held_chunk = held["hits"]["hits"][0]["_id"]
        score = turn_fixture("rerank-under-floor.json")["results"][0]["relevance_score"]

        def score_candidates(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"results": [
                {"index": index, "relevance_score": score}
                for index, _ in enumerate(json.loads(request.content)["documents"])
            ]})

        settings = self.reranker_settings(score_candidates)
        response = self.request(settings=settings, payload={"message": citation, "overrides": {"abstention.floor": 1}})

        emitted = self.read_events(response)
        self.assertEqual(emitted[0][0], "passage")
        self.assertEqual(emitted[0][1]["chunk_id"], held_chunk)
        self.assertEqual((emitted[-1][0], emitted[-1][1]["end"]), ("answer", "complete"))
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        row = self.turn_row()
        self.assertEqual(row["outcome"], "complete")
        pin, = json.loads(row["evidence"])
        self.assertEqual((pin["chunk_id"], pin["seat"], pin["stage2_score"]), (held_chunk, "pin", score))
        self.assertIsNone(row["misses"])

    def test_abstention_send_disconnect_keeps_the_decided_outcome(self) -> None:
        fixture = turn_fixture("rerank-under-floor.json")
        settings = self.reranker_settings(lambda _: httpx.Response(200, json=fixture))

        async def run() -> None:
            session = ASGISession(
                self.app(settings), "POST", "/turn", json.dumps(FULL_TURN).encode(), self.headers(settings), "2.4",
            )
            watching = asyncio.Event()
            failed_sends: list[Message] = []

            async def receive() -> Message:
                if session.incoming.empty():
                    watching.set()
                return await session.incoming.get()

            async def send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    await watching.wait()
                    failed_sends.append(message)
                    raise OSError("Fictitious closed transport")

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, receive, send), timeout=1)

            failed_start, = failed_sends
            self.assertEqual(failed_start["status"], 200)

        asyncio.run(run())
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["support_level"]), ("abstained", "none"))

    def test_empty_existence_hang_up_during_answer_send_keeps_complete(self) -> None:
        self.empty_retrieval_legs()
        self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
        self.numbered_legs = True
        payload = {**FULL_TURN, "overrides": {"query_plan": "on"}}

        async def run() -> None:
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(payload).encode(), self.headers(self.settings), "2.4",
            )
            attempted: list[str] = []

            async def send(message: Message) -> None:
                event = message.get("body", b"")
                if event.startswith(b"event: answer\n"):
                    data = event.splitlines()[1].removeprefix(b"data: ")
                    attempted.append(json.loads(data)["end"])
                    session.disconnect()
                    await asyncio.Future()

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, session.incoming.get, send), timeout=1)

            self.assertEqual(attempted, ["complete"])

        asyncio.run(run())
        row = self.turn_row()
        self.assertEqual((row["outcome"], row["support_level"]), ("complete", "none"))
        self.assert_research_audit(row)

    def test_empty_pool_without_an_exemption_abstains_with_a_scoreless_miss(self) -> None:
        self.empty_retrieval_legs()
        config = effective_config(reranker=False)
        assert not isinstance(config, OverrideRefusal)
        earlier_answer = "The fictitious rule appears in Kestrel, No. 20-301 (2020) [1]."
        entries = [{"role": "assistant", "text": earlier_answer}]
        self.citation_finder = finder = Mock(return_value=())

        for mode, route in (
            ("off", None), ("fallback", None), *(("on", intent) for intent in plan.PLAN_INTENTS if intent != "existence"),
        ):
            with self.subTest(mode=mode, route=route):
                finder.reset_mock()
                payload = {**FULL_TURN, "history": entries}
                if mode != "off":
                    self.plan_reply = (
                        httpx.Response(200, json=planner_completion(intent=route)) if route is not None
                        else httpx.Response(200, content="Fictitious malformed planner reply")
                    )
                    payload["overrides"] = {"query_plan": "on"}

                response = self.request(payload=payload, numbered_legs=route is not None)
                finder.assert_called_once_with(earlier_answer)

                emitted = self.read_events(response)
                (phase_kind, phase), (answer_kind, answer) = emitted
                self.assertEqual((phase_kind, phase["stage"], answer_kind), ("phase", "retrieve", "answer"))
                retrieval = phase["retrieval"]
                self.assertEqual(retrieval["support_level"], "none")
                self.assertEqual((retrieval["pool"], retrieval["final_set"]), ([], []))
                provenance = retrieval["provenance"]
                self.assertEqual((provenance["plan_mode"], provenance["route"]), (mode, route))
                self.assertIsNone(provenance["support"]["exemption"])
                fallback = " · search plan failed, searched as written" if mode == "fallback" else ""
                self.assertEqual(phase["line"], f"Searched {self.lockfile}{fallback} · no passage met the bar")
                self.assertEqual(answer["text"], notice.abstention_notice(
                    self.searched_fixture_corpus((self.lockfile,)), (), facts=notice.LookedForFacts(False),
                ))
                self.assertEqual(self.engine_paths(), [] if mode == "off" else [COMPLETIONS_ROUTE])
                self.assertEqual(self.answer_requests(), [])
                row = self.assert_answer_row(emitted, "abstained")
                self.assert_history_counts(retrieval, row, {"entries": 1, "assistant_entries": 1, "citations_removed": 1})
                self.assertGreater(retrieval["timings_ms"]["history"], 0)
                self.assertEqual(json.loads(row["pool"]), [])
                self.assertIsNone(json.loads(row["provenance"])["support"]["exemption"])
                self.assertEqual(json.loads(row["misses"]), [{
                    "kind": "abstention", "floor": config["abstention.floor"], "best_score": None, "chunk_ids": [],
                    "scope_courts": [],
                }])

    def test_thin_turn_prompts_with_the_thin_instruction_and_keeps_the_above_floor_hit(self) -> None:
        fixture = turn_fixture("rerank.json")
        self.empty_retrieval_legs()
        dense_reply = turn_fixture("dense-grouped.json")
        dense_reply["result"]["groups"] = self.groups[:len(fixture["results"])]
        self.upstream_replies[self.dense_path] = dense_reply
        reranker = Mock(return_value=httpx.Response(200, json=fixture))
        court_id, = self.settings.courts_circuit
        court_file = turn_fixture("courts.json")
        self.assertIn(court_id, court_file["lockfiles"][self.lockfile]["courts"])
        court_name = court_file["courts"][court_id]["name"]
        message = f"{MESSAGE} in the {court_name}"

        response = self.request(settings=self.reranker_settings(reranker), payload={"message": message})

        reranker.assert_called_once()
        emitted = self.read_events(response)
        retrieve_phase, generate_phase = (data for kind, data in emitted if kind == "phase")
        self.assertEqual(
            retrieve_phase["line"], f"Searched {self.lockfile} · limited to {court_name} · 1 passage",
        )
        self.assertEqual(generate_phase["line"], "Writing the answer from 1 passage")
        retrieval = retrieve_phase["retrieval"]
        scores = [entry["relevance_score"] for entry in fixture["results"]]
        self.assertEqual(retrieval["support_level"], "thin")
        self.assertEqual([entry["stage2_score"] for entry in retrieval["pool"]], sorted(scores, reverse=True))
        hit, = retrieval["final_set"]
        self.assertEqual(hit["stage2_score"], max(scores))
        self.assertEqual([data["chunk_id"] for kind, data in emitted if kind == "passage"], [hit["chunk_id"]])
        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", "complete"))
        text = "".join(data["text"] for kind, data in emitted if kind == "text")
        self.assert_answer_close(answer, text, court_ids=(*self.settings.courts_scotus, court_id), support_level="thin")
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        _, request = self.engine_requests
        system = json.loads(request.content)["messages"][0]
        self.assertEqual(system, {"role": "system", "content": legal_system("thin", version=RELEASE)})

    def test_treatment_renders_in_text_and_keeps_retrieval_order_and_ranks(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        fixture = turn_fixture("cluster-treatment.json")
        flagged_cluster = fixture["clusters"]["pattern"]
        unchecked_cluster = fixture["clusters"]["unchecked"]
        treatment_row = next(row for row in fixture["rows"] if row["cluster_id"] == flagged_cluster)
        treatment = (flagged_cluster, treatment_row["state"], treatment_row["signals"])
        element, = treatment_row["signals"]
        source_id = element["doc_id"]
        opinion = next(row for row in fixture["opinions"] if row["doc_id"] == source_id)
        name = opinion["case_name"]
        short_name = name.partition(" v. ")[2]
        decided = date.fromisoformat(opinion["decided_date"])
        self.treatment_opinions = {
            source["doc_id"]: (source["doc_id"], source["case_name"], source["court"],
                               date.fromisoformat(source["decided_date"]), source["decided_date_is_approximate"],
                               source["decided_date_contradicted"], None)
            for source in fixture["opinions"]
        }
        self.treatment_findings = tuple(
            (row["cluster_id"], row["reason"], row["signal"], row["qualifier"], row["section"], row["citation_id"], row["doc_id"])
            for row in fixture["findings"] if row["reason"] == "non_holding"
        )
        finding_doc, = (row["doc_id"] for row in fixture["findings"]
                        if row["cluster_id"] == unchecked_cluster and row["reason"] == "non_holding")
        _, finding_name, finding_court, finding_date, _, _, _ = self.treatment_opinions[finding_doc]
        assert finding_name is not None
        finding_short_name = citation.short_name(finding_name)
        court_file = read_court_file(self.settings.courts_file)
        finding_court_form = court_file.find_citation_form(finding_court)
        panel_fixture = turn_fixture("treatment-panel.json")
        heading = panel_fixture["heading"]
        sentinels = (name, short_name, finding_name, finding_short_name, heading)
        lockfiles = list(turn_fixture("courts.json")["lockfiles"])
        self.live_rows = ((*self.live_rows[0][:3], lockfiles, self.live_rows[0][4]),)
        snapshot_date = self.searched_fixture_corpus(lockfiles).case_law_date
        displayed_date = notice.render_case_law_date(snapshot_date)
        self.opinion_court = "ca1"
        # The parenthetical names the party in its reduced form; the panel keeps the whole party.
        risk_name = citation.source_party(name)
        parenthetical = f"(overruled in part — see {risk_name}, 11th Cir. {decided.year})"

        chunks = ("fixture-treatment-a", "fixture-treatment-b", "fixture-treatment-c")
        self.lexical_candidates(chunks)
        docs = [f"{chunk}-opinion" for chunk in chunks]
        self.opinion_cluster_ids = dict(zip(docs, (flagged_cluster, unchecked_cluster, flagged_cluster), strict=True))
        self.upstream_replies[self.mget_path] = {"docs": [
            {**self.passage_doc, "_id": chunk, "_source": {**self.passage_doc["_source"], "doc_id": doc}}
            for chunk, doc in zip(chunks, docs, strict=True)
        ]}

        self.treatment_rows = (treatment,)
        response = self.request()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(self.treatment_cursor)
        reply = response.json()
        final_set = reply["final_set"]
        self.assertCountEqual([hit["chunk_id"] for hit in final_set], chunks)
        numbers = {hit["chunk_id"]: hit["number"] for hit in final_set}
        flagged_number, unchecked_number = (numbers[chunk] for chunk in chunks[:2])
        text = f"Fictitious evidence. [SRC:{flagged_number}] [SRC:{unchecked_number}]"
        for rows in ((), (treatment,)):
            with self.subTest(flagged=bool(rows)):
                self.treatment_rows = rows
                self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop"))))]
                with (
                    patch("gideon.turn.answer.TagReader", wraps=TagReader) as reader_factory,
                    patch.object(panel, "build_panel", wraps=panel.build_panel) as build_panel,
                ):
                    response = self.request(payload=FULL_TURN, answer_values=sentinels)
                emitted = self.read_events(response)
                row = self.assert_answer_row(emitted, "complete")
                passage_events = [data for kind, data in emitted if kind == "passage"]
                retrieval, = (
                    data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve"
                )
                self.assertEqual(retrieval["final_set"], final_set)
                self.assertEqual(retrieval["pool"], reply["pool"])
                self.assertEqual(json.loads(row["evidence"]), final_set)
                assert self.treatment_cursor is not None
                _, _, statement = self.treatment_cursor.execute.await_args_list
                query, (generation, clusters) = statement.args
                self.assertEqual((query, generation), (risk._TREATMENT_SQL, self.generation))
                self.assertCountEqual(clusters, (flagged_cluster, unchecked_cluster))

                rendered = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
                self.assert_answer_close(emitted[-1][1], rendered, lockfiles=lockfiles)
                report = json.loads(row["gate_report"])
                state = treatment_row["state"] if rows else None
                self.assertCountEqual([
                    (build.args[0].state, build.args[0].citing_count, build.args[1]) for build in build_panel.call_args_list
                ], [
                    (state or "unchecked", self.treatment_counts[flagged_cluster], snapshot_date),
                    ("unchecked", self.treatment_counts[unchecked_cluster], snapshot_date),
                ])
                evidence_lines = self.legal_request_messages()[-1]["content"].splitlines()
                self.assertNotIn(finding_short_name, "\n".join(evidence_lines))
                self.assertNotIn(heading, "\n".join(evidence_lines))
                cluster_panels: dict[int, events.TreatmentPanelPayload] = {}
                for hit, passage_event in zip(final_set, passage_events, strict=True):
                    tag = f"[SRC:{hit['number']}] "
                    evidence_heading, = (line for line in evidence_lines if line.startswith(tag))
                    self.assertEqual(
                        passage_event["attribution"], evidence_heading.removeprefix(tag).partition(" | Treatment signal: ")[0],
                    )
                    cluster_id = self.opinion_cluster_ids[hit["doc_id"]]
                    flagged = cluster_id == flagged_cluster
                    self.assertEqual(
                        (passage_event["risk_state"], passage_event["risk_parenthetical"]),
                        (state, parenthetical) if state is not None and flagged else (None, None),
                    )
                    self.assertEqual(parenthetical in passage_event["citation"], state is not None and flagged)
                    self.assertEqual(evidence_heading.split(" | ")[3:], (
                        [f"Treatment signal: {state} {parenthetical}"] if state is not None and flagged else []
                    ))
                    treatment_panel = passage_event["treatment_panel"]
                    self.assertEqual(treatment_panel["heading"], heading)
                    paragraphs = treatment_panel["paragraphs"]
                    if state is not None and flagged:
                        self.assertEqual(paragraphs[0], f"1 opinion in GIDEON's corpus as of {displayed_date} cites this case.")
                        self.assertIn(f"Overruled in part — see the majority opinions in: {short_name} (11th Cir. {decided.year}).",
                                      paragraphs)
                    else:
                        self.assertIn("No negative citing language found in a majority or per curiam opinion", paragraphs[0])
                        self.assertIn(displayed_date, paragraphs[0])
                    if not flagged:
                        self.assertIn(f"In a concurrence (not the court's holding): "
                                      f"{finding_short_name} ({finding_court_form} {finding_date.year}).", paragraphs)
                    self.assertEqual(paragraphs[-1], panel_fixture["not_checked"])
                    self.assertEqual(cluster_panels.setdefault(cluster_id, treatment_panel), treatment_panel)
                if rows:
                    self.assertIn(parenthetical, rendered.partition(f" [{flagged_number}]")[0])
                    self.assertEqual(rendered.count(f" {risk_name}, "), 1)
                else:
                    self.assertNotIn(f" {risk_name}, ", rendered)
                self.assertEqual(report["citations"]["risk"], {state: 1} if state else {})
                self.assertEqual(
                    [(entry["number"], entry["risk"]) for entry in report["entries"]],
                    [(flagged_number, state), (unchecked_number, None)],
                )
                reader_factory.assert_called_once()
                self.assertNotIn(finding_short_name, rendered)
                self.assertNotIn(finding_short_name, repr(emitted[-1][1]))
                self.assertNotIn("treatment_panel", emitted[-1][1])
                for value in sentinels:
                    self.assertNotIn(value, repr(row))
                    self.assertNotIn(value, repr(self.audit_row()))
                    self.assertNotIn(value, repr(reader_factory.call_args.args))

    def test_reported_actor_is_named_in_the_citation_passage_and_prompt(self) -> None:
        fixture = turn_fixture("cluster-treatment.json")
        treatment = fixture["current_rows"][0]
        signal, = treatment["signals"]
        self.opinion_cluster_id = treatment["cluster_id"]
        self.treatment_rows = ((self.opinion_cluster_id, treatment["state"], treatment["signals"]),)
        self.treatment_counts[self.opinion_cluster_id] = 1
        source_id = signal["doc_id"]
        opinion = next(row for row in fixture["opinions"] if row["doc_id"] == source_id)
        self.treatment_opinions[source_id] = (
            source_id, opinion["case_name"], opinion["court"], date.fromisoformat(opinion["decided_date"]),
            opinion["decided_date_is_approximate"], opinion["decided_date_contradicted"], None,
        )
        actor_cluster = signal["actor_cluster"]
        actor = next(row for row in fixture["actor_opinions"] if row["cluster_id"] == actor_cluster)
        decided = date.fromisoformat(actor["decided_date"])
        self.treatment_actor_opinions[actor_cluster] = (
            actor_cluster, actor["case_name"], actor["court"], decided, actor["decided_date_is_approximate"],
            actor["decided_date_contradicted"], None,
        )
        self.lexical_candidates((self.passage_doc["_id"],))
        body = sse(payload({"content": f"{REPAIR_SUPPORTED} [SRC:1]."}, finish_reason="stop"))
        self.completions = [completion(FixtureStream(body))]

        emitted = self.read_events(self.request(payload=FULL_TURN))

        self.assert_answer_row(emitted, "complete")
        court_form = read_court_file(self.settings.courts_file).find_citation_form(actor["court"])
        parenthetical = f"(overruled in part by {actor['case_name']}, {court_form} {decided.year})"
        (passage,) = (data for kind, data in emitted if kind == "passage")
        self.assertEqual((passage["risk_state"], passage["risk_parenthetical"]), (treatment["state"], parenthetical))
        self.assertIn(parenthetical, passage["citation"])
        rendered = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
        self.assertIn(parenthetical, rendered)
        evidence_lines = self.legal_request_messages()[-1]["content"].splitlines()
        (heading,) = (line for line in evidence_lines if line.startswith("[SRC:1] "))
        self.assertTrue(heading.endswith(f" | Treatment signal: {treatment['state']} {parenthetical}"), heading)

    def test_record_family_names_reach_the_citation_chip_and_risk_but_keep_the_model_heading(self) -> None:
        fixture = turn_fixture("cluster-treatment.json")
        flagged = fixture["clusters"]["pattern"]
        treatment = next(row for row in fixture["rows"] if row["cluster_id"] == flagged)
        signal, = treatment["signals"]
        self.opinion_cluster_id = flagged
        self.opinion_name = "Fictitious Quillwhistle v. Fictitious Mosswicket"
        self.opinion_family_names = ["Quillwhistle", "Mosswicket"]
        self.opinion_cites = ("999 F.3d 42",)
        self.treatment_rows = ((flagged, treatment["state"], treatment["signals"]),)
        self.treatment_counts[flagged] = 1
        self.treatment_opinions[signal["doc_id"]] = (
            signal["doc_id"], "United States v. John Bureau", signal["court"], date(signal["year"], 3, 4),
            False, None, [None, "Bureau"],
        )
        self.lexical_candidates((self.passage_doc["_id"],))
        draft = f"{REPAIR_SUPPORTED} [SRC:1]."
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN))
        self.assert_answer_row(emitted, "complete")

        court_file = read_court_file(self.settings.courts_file)
        court_form = court_file.find_citation_form(self.opinion_court)
        risk_court = court_file.find_citation_form(signal["court"])
        parenthetical = f"(overruled in part — see Bureau, {risk_court} {signal['year']})"
        (passage,) = (data for kind, data in emitted if kind == "passage")
        bare = f"Quillwhistle v. Mosswicket, {self.opinion_cites[0]} ({court_form} {self.opinion_date.year})"
        self.assertEqual(passage["bare_citation"], bare)
        self.assertEqual(passage["name"], f"Quillwhistle ({court_form} {self.opinion_date.year}) [1]")
        self.assertEqual(passage["risk_parenthetical"], parenthetical)
        self.assertIn(parenthetical, passage["citation"])
        answer = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
        self.assertIn("Quillwhistle v. Mosswicket", answer)
        self.assertIn(parenthetical, answer)
        heading, = (line for line in self.legal_request_messages()[-1]["content"].splitlines() if line.startswith("[SRC:1] "))
        self.assertTrue(heading.startswith(f"[SRC:1] {self.opinion_name} ("), heading)
        self.assertTrue(heading.endswith(f" | Treatment signal: {treatment['state']} {parenthetical}"), heading)

    def test_caution_passage_carries_its_state_and_parenthetical(self) -> None:
        fixture = turn_fixture("cluster-treatment.json")
        self.opinion_cluster_id = fixture["clusters"]["caution"]
        treatment = next(row for row in fixture["rows"] if row["cluster_id"] == self.opinion_cluster_id)
        self.treatment_rows = ((treatment["cluster_id"], treatment["state"], treatment["signals"]),)
        signal, = treatment["signals"]
        source_id = signal["doc_id"]
        opinion = next(row for row in fixture["opinions"] if row["doc_id"] == source_id)
        self.treatment_opinions[source_id] = (
            source_id, opinion["case_name"], opinion["court"], date.fromisoformat(opinion["decided_date"]),
            opinion["decided_date_is_approximate"], opinion["decided_date_contradicted"], None,
        )
        self.lexical_candidates((self.passage_doc["_id"],))
        self.completions = [completion(FixtureStream(sse(payload({"content": f"{REPAIR_SUPPORTED} [SRC:1]."}, finish_reason="stop"))))]

        emitted = self.read_events(self.request(payload=FULL_TURN))
        self.assert_answer_row(emitted, "complete")
        (passage,) = (data for kind, data in emitted if kind == "passage")
        name = citation.short_name(opinion["case_name"])
        court_form = read_court_file(self.settings.courts_file).find_citation_form(opinion["court"])
        parenthetical = f"(negative cite: {name}, {court_form} — check)"
        self.assertEqual((passage["risk_state"], passage["risk_parenthetical"]), ("caution", parenthetical))
        self.assertIn(parenthetical, passage["citation"])
        treatment_panel = passage["treatment_panel"]
        snapshot_date = self.searched_fixture_corpus((self.lockfile,)).case_law_date
        displayed_date = notice.render_case_law_date(snapshot_date)
        panel_fixture = turn_fixture("treatment-panel.json")
        self.assertEqual(treatment_panel, {
            "heading": panel_fixture["heading"],
            "paragraphs": [
                f"1 opinion in GIDEON's corpus as of {displayed_date} cites this case.",
                "Negative cite (vacated) from a court that does not bind this case's court "
                f"— check the per curiam opinions in: {name} ({court_form}).",
                panel_fixture["not_checked"],
            ],
        })

    def test_unrecorded_treatment_sends_null_without_building_a_panel(self) -> None:
        self.treatment_pattern_set = None
        self.treatment_rows = AssertionError("Fictitious materialized treatment must be skipped")
        with patch.object(panel, "build_panel") as build:
            emitted = self.read_events(self.request(payload=FULL_TURN))

        self.assert_answer_row(emitted, "complete")
        passages = [data for kind, data in emitted if kind == "passage"]
        self.assertTrue(passages)
        for passage_event in passages:
            self.assertIsNone(passage_event["treatment_panel"])
            self.assertIsNone(passage_event["risk_state"])
            self.assertIsNone(passage_event["risk_parenthetical"])
        build.assert_not_called()
        assert self.treatment_cursor is not None
        self.assertEqual(self.treatment_cursor.execute.await_args_list, [
            call(risk._PIPELINE_SQL, (self.generation,)), call(risk._PATTERN_SET_SQL, (self.generation,)),
        ])

    def test_treatment_display_off_skips_the_treatment_statement(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        self.treatment_rows = OperationalError("Fictitious treatment read must be skipped")
        with patch.object(risk, "RISK_DISPLAY", False):
            emitted = self.read_events(self.request(payload=FULL_TURN))

        passages = [data for kind, data in emitted if kind == "passage"]
        self.assertTrue(passages)
        for passage in passages:
            self.assertEqual((passage["risk_state"], passage["risk_parenthetical"]), (None, None))
            self.assertIsNone(passage["treatment_panel"])
        self.assertIsNone(self.treatment_cursor)
        self.assertEqual([call.kwargs["dbname"] for call in self.connect.await_args_list], [
            self.settings.record.database_name, self.settings.corpus_record.database_name, self.settings.record.database_name,
            self.settings.corpus_record.database_name, self.settings.corpus_record.database_name,
        ])
        row = self.assert_answer_row(emitted, "complete")
        self.assertNotIn("treatment", json.loads(row["timings_ms"]))
        self.assertEqual(json.loads(row["gate_report"])["citations"]["risk"], {})

    def test_record_en_banc_status_reaches_the_passage_and_the_released_citation(self) -> None:
        fixture = turn_fixture("rendered-citation.json")
        example = fixture["examples"]["en banc with a pincite"]
        facts = fixture["defaults"] | example["hit"]
        reporter, = facts["reporter_cites"]
        page = example["mention"]["pages"]
        self.opinion_name = facts["case_name"]
        self.opinion_date = date.fromisoformat(facts["decided_date"])
        self.opinion_cites = (reporter,)
        self.opinion_court = "ca6"
        courts = turn_fixture("courts.json")
        courts["courts"][self.opinion_court] = {
            "level": "circuit", "circuit": self.opinion_court, "state": None,
            "name": "Court of Appeals for the Sixth Circuit",
        }
        lockfile = courts["lockfiles"][self.lockfile]
        lockfile["courts"] = sorted((*lockfile["courts"], self.opinion_court))
        courts_path = self.settings.corpus_record.password_file.with_name("courts.json")
        courts_path.write_text(json.dumps(courts), encoding="utf-8")
        settings = replace(self.settings, courts_file=courts_path, courts_circuit=(self.opinion_court,))

        chunk_id = self.passage_doc["_id"]
        self.lexical_candidates((chunk_id,))
        lexical = self.upstream_replies[self.lexical_path]
        assert isinstance(lexical, dict)
        lexical["hits"]["hits"][0]["_source"]["court"] = self.opinion_court
        source = self.passage_doc["_source"]
        doc_id, text = source["doc_id"], source["text"]
        start = self.canonical_documents[doc_id].index(text)
        document = (doc_id, FICTITIOUS_PIPELINE)
        self.page_rows[document] = ((page, start, start + len(text), "fixture-scheme"),)
        self.document_pages[document] = (1, int(page))
        claim = f'The opinion says “{text.removesuffix(".")}”'
        stream = sse(payload({"content": f"{claim} [SRC:1]."}, finish_reason="stop"))
        full = example["expected"].removesuffix(f" [{facts['number']}]") + " [1]"

        for status in (facts["en_banc"], False, None):
            with self.subTest(en_banc=status):
                self.opinion_en_banc = status
                self.completions = [completion(FixtureStream(stream))]
                with patch.object(endpoint.chip, "build_chips", wraps=endpoint.chip.build_chips) as build_chips:
                    emitted = self.read_events(self.request(settings=settings, payload=FULL_TURN))
                self.assert_answer_row(emitted, "complete")
                build_chips.assert_called_once()
                (hit,) = build_chips.call_args.args[2]
                self.assertIs(hit.en_banc, status)
                expected = full if status else full.replace(" (en banc)", "", 1)
                (passage,) = (data for kind, data in emitted if kind == "passage")
                self.assertEqual((passage["chunk_id"], passage["citation"]), (
                    chunk_id, expected.replace(f"{reporter}, {page}", reporter, 1),
                ))
                released = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
                self.assertEqual(released, f"{claim} {expected}.")
                self.assertEqual(composed_event_text(emitted[-1][1]), released)
                self.assertNotIn("(en banc)", self.legal_request_messages()[-1]["content"])

    def test_recorded_turns_recompose_to_the_original_wire_text(self) -> None:
        turns = list(replay_recorded_turns())
        self.assertTrue(turns)
        expected_parts = {
            "astral": ("reach", "footer"),
            "thin-support": ("thin_support", "reach", "footer"),
            "truncated-with-removal": ("cut_short", "removals", "reach", "footer"),
            "tripped-with-released-text": ("refusal", "reach", "footer"),
            "trip-before-release": ("refusal", "reach"),
            "all-removed": ("removals", "reach"),
            "unverified": ("reach",),
        }
        for record, emitted in turns:
            with self.subTest(cases=record["cases"]):
                displayed = [(kind, data) for kind, data in emitted if kind in {"text", "answer"}]
                if "unverified" in record["cases"]:
                    self.assertEqual([kind for kind, _ in displayed], ["answer"])
                else:
                    self.assertIn("text", [kind for kind, _ in displayed])
                self.assertEqual(
                    [
                        (kind, events.compose_reply(data["text"], data["sentences"], data["parts"])
                         if kind == "answer" else composed_event_text(data))
                        for kind, data in displayed
                    ],
                    [(event["kind"], event["text"]) for event in record["events"]],
                )
                answer = displayed[-1][1]
                for part in answer["parts"]:
                    self.assertNotIn(part["text"], answer["text"])
                for case in expected_parts.keys() & set(record["cases"]):
                    self.assertEqual(tuple(part["kind"] for part in answer["parts"]), expected_parts[case])
                if {"tripped-with-released-text", "trip-before-release"}.intersection(record["cases"]):
                    self.assertEqual(displayed[-2], ("text", {"text": record["events"][-2]["text"], "sentences": []}))
                    self.assertEqual(displayed[-1][1]["end"], "tripped")
                if "tag-alone" in record["cases"]:
                    self.assertEqual(displayed[0][1]["text"].strip(), "")
                    self.assertIsNotNone(displayed[-1][1]["timings_ms"]["first_text"])
                if "quotation-sentence-break" in record["cases"]:
                    for (kind, data), original in zip(displayed, record["events"], strict=True):
                        with self.subTest(event=kind):
                            start = original["text"].index("“")
                            end = original["text"].index("”", start) + 1
                            (span,) = data["sentences"]
                            self.assertEqual(span["quotations"], [{"start": start, "end": end, "whole": True}])
                            self.assertEqual(data["text"][start:end], original["text"][start:end])

    def test_recorded_turns_keep_rendered_citations_out_of_event_text(self) -> None:
        turns = list(replay_recorded_turns())
        self.assertTrue(turns)
        for record, emitted in turns:
            with self.subTest(cases=record["cases"]):
                displayed = [(kind, data) for kind, data in emitted if kind in {"text", "answer"}]
                citations = {
                    cite["text"] for _, data in displayed for span in data["sentences"] for cite in span["citations"]
                }
                if {"trip-before-release", "all-removed", "unverified"}.intersection(record["cases"]):
                    self.assertFalse(citations)
                else:
                    self.assertTrue(citations)
                for number, (kind, data) in enumerate(displayed, 1):
                    with self.subTest(event=kind, number=number):
                        for rendered in citations:
                            self.assertNotIn(rendered, data["text"])

    def test_eval_paraphrase_pincite_narrows_the_display_and_records_the_arm(self) -> None:
        self.settings = replace(self.settings, courts_circuit=("ca8",))
        fixture, majority, _ = self.pincite_turn_fixture()
        first_page, second_page = (row[0] for row in fixture["page_rows"])
        source = majority["_source"]
        text = source["text"]
        start = self.canonical_documents[source["doc_id"]].index(text)
        claim = " ".join(text.split()[:7])
        boundary = start + len(claim)
        scheme = fixture["page_rows"][0][3]
        self.page_rows[source["doc_id"], FICTITIOUS_PIPELINE] = (
            (first_page, start, boundary, scheme), (second_page, boundary, start + len(text), scheme),
        )
        draft = f"{claim} [SRC:1]."
        for overrides, arm, basis, state, pages in (
            ({}, "off", "passage", "ranged", f"{first_page}–{second_page[-2:]}"),
            ({PARAPHRASE_PINCITE: "on"}, "on", "span", "pinned", first_page),
        ):
            with self.subTest(arm=arm):
                self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
                body = {**FULL_TURN, "overrides": overrides} if overrides else FULL_TURN
                emitted = self.read_events(self.request(payload=body, answer_values=(first_page, second_page)))
                row = self.assert_answer_row(emitted, "complete")
                report = json.loads(row["gate_report"])
                self.assertEqual(report["hold"][PARAPHRASE_PINCITE], arm)
                self.assertEqual(report["citations"]["pincite_basis"], {basis: 1})
                self.assertEqual(report["citations"]["pincites"], {state: 1})
                (cite,) = emitted[-1][1]["sentences"][0]["citations"]
                self.assertIn(f", {pages} (", cite["bare_text"])
                if overrides:
                    self.assertEqual(json.loads(row["overrides"]), overrides)

    def test_terminal_answer_displays_a_pin_a_range_and_the_unavailable_line(self) -> None:
        """Pincites belong to answer mentions and stay out of passage citations and rows."""
        self.settings = replace(self.settings, courts_circuit=("ca8",))
        fixture, majority, dissent = self.pincite_turn_fixture()
        stream = sse(payload({"content": fixture["draft"]}, finish_reason="stop"))
        labels = tuple(row[0] for row in fixture["page_rows"])
        with patch.dict(self.page_rows, clear=True), patch.dict(self.document_pages, clear=True):
            self.completions = [completion(FixtureStream(stream))]
            baseline = self.read_events(self.request(payload=FULL_TURN, private_values=labels))
            self.assert_answer_row(baseline, "complete")
        self.completions = [completion(FixtureStream(stream))]
        emitted = self.read_events(self.request(payload=FULL_TURN, answer_values=labels))

        row = self.assert_answer_row(emitted, "complete")
        self.assert_answer_close(emitted[-1][1], fixture["expected_text"], support_level="thin")
        self.assertEqual("".join(composed_event_text(data) for kind, data in emitted if kind == "text"), fixture["expected_text"])
        reporter, = fixture["reporter_cites"]
        first_page, last_page = labels
        page_range = f"{first_page}–{last_page[-2:]}"
        court_year = f"(11th Cir. {self.opinion_date.year})"
        short_name = self.opinion_name.partition(" v. ")[0]
        expected_uses = [
            (1, "full", f"{self.opinion_name}, {reporter}, {first_page} {court_year}", None),
            (1, "short", f"{short_name}, {reporter.rsplit(maxsplit=1)[0]} at {page_range}", None),
            (2, "full", f"{self.opinion_name}, {reporter} {court_year} (dissenting opinion)", notice.UNPINCITEABLE_LINE),
        ]
        for kind in ("text", "answer"):
            with self.subTest(kind=kind):
                self.assertEqual([
                    (entry["passage"], entry["form"], entry["bare_text"], entry["unpinciteable_line"])
                    for event, data in emitted if event == kind
                    for span in data["sentences"] for entry in span["citations"]
                ], expected_uses)
        chips = [data["citation"] for kind, data in emitted if kind == "passage"]
        self.assertEqual(chips, [data["citation"] for kind, data in baseline if kind == "passage"])
        self.assertEqual(chips, fixture["expected_chips"])
        audit = self.audit_row()
        for label in labels:
            self.assertNotIn(label, repr(audit))
        report = json.loads(row["gate_report"])
        citations = report["citations"]
        self.assertEqual(report["pincite_rule"], PINCITE_RULE)
        self.assertEqual(citations["pincites"], {"pinned": 1, "ranged": 1, "no_anchor": 1})
        self.assertEqual(citations["pincite_basis"], {"quotation": 1, "passage": 2})
        self.assertEqual(citations["unpinciteable_lines"], 1)
        self.assertEqual(citations["pincite_hits"], [
            {"number": 1, "chunk_id": majority["_id"], "pincites": {"pinned": 1, "ranged": 1}},
            {"number": 2, "chunk_id": dissent["_id"], "pincites": {"no_anchor": 1}},
        ])

    def test_pincite_counts_include_hits_displayed_past_the_tag_entry_limit(self) -> None:
        """Citation totals cover all displayed mentions when original-tag entries are capped."""
        fixture, majority, dissent = self.pincite_turn_fixture()
        quote, paraphrase, _ = fixture["draft"].split("\n\n")
        over_limit = TAG_ENTRY_LIMIT + 1
        tags = " ".join(["[SRC:2]"] * over_limit)
        draft = f"The fictitious dissent discussed the record {tags}.\n\n{paraphrase}\n\n{quote}"
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN))

        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["tag_resolution"]["tags"], over_limit + 2)
        self.assertTrue(report["entries_truncated"])
        self.assertEqual(len(report["entries"]), TAG_ENTRY_LIMIT)
        self.assertEqual({entry["number"] for entry in report["entries"]}, {2})
        citations = report["citations"]
        self.assertEqual(citations["pincites"], {"pinned": 1, "ranged": 1, "no_anchor": over_limit})
        self.assertEqual(citations["pincite_hits"], [
            {"number": 1, "chunk_id": majority["_id"], "pincites": {"pinned": 1, "ranged": 1}},
            {"number": 2, "chunk_id": dissent["_id"], "pincites": {"no_anchor": over_limit}},
        ])
        self.assertEqual(sum(citations["pincites"].values()), citations["full"] + citations["short"])
        per_hit: Counter[str] = Counter()
        for hit in citations["pincite_hits"]:
            per_hit.update(hit["pincites"])
        self.assertEqual(dict(per_hit), citations["pincites"])
        terminal = composed_event_text(emitted[-1][1])
        self.assertEqual(terminal.count(" [1]"), 2)
        self.assertEqual(terminal.count(" [2]"), over_limit)
        self.assertEqual(citations["unpinciteable_lines"], terminal.count(notice.UNPINCITEABLE_LINE))
        self.assertEqual(citations["unpinciteable_lines"], 1)

    def test_retagged_repair_counts_the_displayed_hit_and_keeps_the_original_tag(self) -> None:
        """A repaired citation is counted against its new hit while the tag entry records the draft."""
        self.settings = replace(self.settings, courts_circuit=("ca8",))
        fixture, majority, dissent = self.pincite_turn_fixture()
        source = dissent["_source"]
        doc_id, text = source["doc_id"], source["text"]
        start = self.canonical_documents[doc_id].index(text)
        page = int(fixture["page_rows"][-1][0]) + 1
        document = (doc_id, FICTITIOUS_PIPELINE)
        self.page_rows[document] = ((str(page), start, start + len(text), fixture["page_rows"][0][3]),)
        self.document_pages[document] = (1, page)
        claim = f"The dissent says “{text.removesuffix('.')}”"
        emitted = self.quote_repair_events(f"{claim} [SRC:1].", f"{claim} [SRC:2].")

        row = self.assert_answer_row(emitted, "complete")
        cite, = fixture["reporter_cites"]
        rendered = fixture["expected_chips"][1].replace(cite, f"{cite}, {page}", 1)
        self.assert_answer_close(emitted[-1][1], f"{claim} {rendered}.", support_level="thin")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["sentences"], {"held": 1, "repaired": 1, "removed": 0})
        self.assertEqual(report["entries"], [{
            "ordinal": 1, "number": 1, "chunk_id": majority["_id"], "reason": None, "risk": None,
        }])
        self.assertEqual(report["citations"]["pincite_hits"], [
            {"number": 2, "chunk_id": dissent["_id"], "pincites": {"pinned": 1}},
        ])

    def frozen_events(
        self, evidence: dict[str, Any], draft: str, *, rewrite: str | None = None,
        history_entries: Sequence[dict[str, str]] = (), message: str = MESSAGE, scrape: bool = False,
    ) -> list[tuple[str, dict[str, Any]]]:
        stream = FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))
        self.completions = [completion(stream)]
        if rewrite is not None:
            self.completions.append(repair_response(rewrite))
        fields: dict[str, object] = {"message": message, "evidence": evidence}
        if history_entries:
            fields["history"] = history_entries
        response = self.request(payload=fields, scrape=scrape)
        return self.read_events(response, passage_sources={passage["chunk_id"]: passage for passage in evidence["passages"]})

    def test_frozen_thin_answer_closes_without_a_stated_scope(self) -> None:
        evidence = frozen_evidence_fixture()
        evidence["passages"] = evidence["passages"][:1]
        emitted = self.frozen_events(evidence, f"{REPAIR_SUPPORTED} [SRC:1].")
        row = self.assert_answer_row(emitted, "complete")
        detail = emitted[1][1]["retrieval"]
        self.assertIsNone(detail["provenance"]["filters"]["user_stated_scope"])
        self.assertEqual(row["support_level"], "thin")
        released, = (data for kind, data in emitted if kind == "text")
        self.assertNotRegex(released["text"], notice.THIN_SUPPORT_PATTERN)
        self.assertEqual(emitted[-1][1]["text"], released["text"])
        self.assert_answer_close(
            emitted[-1][1], composed_event_text(released), lockfiles=evidence["lockfiles"], support_level="thin",
        )

    def test_only_cited_passages_supply_statutes_to_a_frozen_answer(self) -> None:
        evidence = frozen_evidence_fixture()
        first, second = evidence["passages"]
        first["text"] = "The fictitious panel considered the harbor rule under 18 U.S.C. § 9901."
        second["text"] = "The fictitious dissent mentioned 21 U.S.C. § 9902."
        facts = notice.StatuteFacts((notice.StatuteSection("18", "9901"),), year=first["year"])
        for cited in (True, False):
            with self.subTest(cited=cited):
                message = MESSAGE if cited else "Fictitious question about 18 U.S.C. § 9903."
                draft = "The fictitious panel considered the harbor rule [SRC:1]." if cited else "The fictitious harbor stayed open."
                emitted = self.frozen_events(evidence, draft, message=message)
                row = self.assert_answer_row(emitted, "complete")
                answer = emitted[-1][1]
                self.assertEqual(any(span["citations"] for span in answer["sentences"]), cited)
                self.assertFalse(any(obj.type == "statute" for obj in extract(answer["text"])))
                released = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
                self.assert_answer_close(
                    answer, released, lockfiles=evidence["lockfiles"], support_level=row["support_level"],
                    statutes=facts if cited else None,
                )
                if cited:
                    part, = (part for part in answer["parts"] if part["kind"] == "statutes")
                    self.assertNotIn("9902", part["text"])
                    self.assert_statutes_not_recorded(row, facts)
                else:
                    self.assertEqual(answer["parts"], [])

    def test_the_reported_total_includes_the_statute_read(self) -> None:
        evidence = frozen_evidence_fixture()
        message = "Fictitious question about 18 U.S.C. § 9901."
        draft = f"{NEUTRAL_SENTENCE}[SRC:1]."
        read, ticks = statutes.statute_facts, 5

        def slow_read(*args: Any) -> notice.StatuteFacts | None:
            for _ in range(ticks):
                next(self.clock)
            return read(*args)

        plain = self.frozen_events(evidence, draft, message=message)[-1][1]
        with patch.object(statutes, "statute_facts", slow_read):
            slow = self.frozen_events(evidence, draft, message=message)[-1][1]
        self.assertEqual(slow["parts"], plain["parts"])
        self.assertEqual(slow["timings_ms"]["total"], plain["timings_ms"]["total"] + ticks * 1000)
        self.assertEqual(slow["timings_ms"]["generation"], plain["timings_ms"]["generation"])

    def test_frozen_footnote_is_cited_and_a_single_passage_has_thin_support(self) -> None:
        evidence = frozen_evidence_fixture()
        label = "7"
        footnote = {**evidence["passages"][0], "section_type": "footnote", "footnote_label": label}
        evidence["passages"] = [footnote]
        emitted = self.frozen_events(evidence, "The fictitious panel explained its rule [SRC:1].")
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["support_level"], "thin")
        self.assertEqual(emitted[1][1]["retrieval"]["support_level"], "thin")
        self.assertIn(f"[fn {label}] [1]", emitted[0][1]["citation"])
        self.assertIsNone(emitted[0][1]["writing_label"])
        self.assertEqual(emitted[0][1]["payload"]["writing"], "footnote")
        self.assertIn(f"[fn {label}] [1]", composed_event_text(emitted[-1][1]))
        released = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
        self.assertNotRegex(released, notice.THIN_SUPPORT_PATTERN)
        self.assert_answer_close(emitted[-1][1], released, lockfiles=evidence["lockfiles"], support_level="thin")

    def test_frozen_thin_answer_keeps_its_closing_line_when_the_stated_scope_is_empty(self) -> None:
        evidence = frozen_evidence_fixture()
        courts = turn_fixture("courts.json")
        label = next(label for label in courts["lockfiles"] if label not in evidence["lockfiles"])
        installed = courts["lockfiles"][label]["courts"]
        outside = next(
            court_id for court_id, court in courts["courts"].items()
            if court["level"] == "circuit" and court_id not in installed
        )
        name = courts["courts"][outside]["name"]
        evidence["lockfiles"] = [label]
        evidence["passages"] = evidence["passages"][:1]
        emitted = self.frozen_events(
            evidence, "The fictitious panel explained its rule [SRC:1].",
            message=f"What does the {name} say about fictitious harbor notices?",
        )
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["support_level"], "thin")
        retrieve = emitted[1][1]
        provenance = retrieve["retrieval"]["provenance"]
        self.assertEqual(provenance["filters"]["user_stated_scope"]["out_of_corpus"], [outside])
        self.assertIs(provenance["support"]["out_of_corpus_scope"], False)
        self.assertIs(json.loads(row["provenance"])["support"]["out_of_corpus_scope"], False)
        self.assertIsNone(row["misses"])
        self.assertEqual(retrieve["line"], f"Searched {label} · limited to {name} · {name} is outside the corpus · 1 passage")
        released = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
        self.assert_answer_close(emitted[-1][1], released, lockfiles=[label], court_ids=(), support_level="thin")

    def test_frozen_verbatim_quotes_use_carried_pages_and_changed_words_are_held(self) -> None:
        evidence = frozen_evidence_fixture()
        passage = evidence["passages"][0]
        first_page, second_page = passage["pages"]["rows"]
        passage["pages"]["rows"].reverse()
        quote = passage["text"].removesuffix(".")
        one_page = quote[:first_page["char_end"] - passage["char_start"]].strip()
        changed = "Fictitious " + quote.split(maxsplit=1)[1]
        draft = (
            f"The opinion says “{one_page}” [SRC:1].\n\n"
            f"The opinion also says “{quote}” [SRC:1].\n\n"
            f"The opinion says “{changed}” [SRC:1]."
        )
        emitted = self.frozen_events(evidence, draft, rewrite="")
        report = json.loads(self.assert_answer_row(emitted, "complete")["gate_report"])
        self.assertEqual({word: count for word, count in report["quotes"].items() if count}, {
            "read": 3, "passed": 2, "not_in_passage": 1,
        })
        held, = report["hold"]["entries"]
        self.assertEqual((held["check"], held["reason"], held["chunk_ids"]), (
            "quote_verbatim", "not_in_passage", [passage["chunk_id"]],
        ))
        self.assertEqual(report["citations"]["pincites"], {"pinned": 1, "ranged": 1})
        self.assertEqual(report["citations"]["pincite_basis"], {"quotation": 2})
        first_label, second_label = first_page["label"], second_page["label"]
        answer = composed_event_text(emitted[-1][1])
        self.assertIn(f"“{one_page}”", answer)
        self.assertIn(f"“{quote}”", answer)
        self.assertIn(f"{passage['reporter_cites'][0]}, {first_label}", answer)
        self.assertIn(f"at {first_label}–{second_label[-2:]}", answer)
        self.assertNotIn(changed, answer)
        self.assertNotIn(notice.UNPINCITEABLE_LINE, answer)

    def test_frozen_pincites_report_why_a_page_cannot_be_rendered(self) -> None:
        evidence = frozen_evidence_fixture()
        first, second = evidence["passages"]
        pages = first["pages"]
        cases = (
            ("no_reporter", {**first, "reporter_cites": []}),
            ("no_anchor", second),
            ("unbound", {**first, "pages": {**pages, "scheme_count": pages["scheme_count"] + 1}}),
            ("uncovered", {**first, "pages": {**pages, "rows": []}}),
        )
        for cause, passage in cases:
            with self.subTest(cause=cause):
                emitted = self.frozen_events(
                    {**evidence, "passages": [passage]}, "The fictitious panel considered the record [SRC:1].",
                )
                report = json.loads(self.assert_answer_row(emitted, "complete")["gate_report"])
                self.assertEqual(report["citations"]["pincites"], {cause: 1})
                self.assertEqual(report["citations"]["pincite_hits"], [
                    {"number": 1, "chunk_id": passage["chunk_id"], "pincites": {cause: 1}},
                ])
                self.assertEqual(notice.UNPINCITEABLE_LINE in composed_event_text(emitted[-1][1]), cause != "no_reporter")

    def test_frozen_turn_strips_and_counts_assistant_history(self) -> None:
        evidence = frozen_evidence_fixture()
        source = evidence["passages"][0]
        cite, = source["reporter_cites"]
        year = source["year"]
        user = "Fictitious earlier question. Keep [1] as typed."
        label, = evidence["lockfiles"]
        date = turn_fixture("courts.json")["lockfiles"][label]["case_law_date"]
        closing = notice.closing_block(
            SearchedCorpus((), date), [label], checked_text=True, cited_text=True, support_level="thin",
        )
        assistant = f"The fictitious opinion is {source['case_name']}, {cite} ({year}) [1].\n\n{closing}"
        self.citation_finder = lambda text: (finding_at(assistant, cite, "full"),) if text == assistant else ()
        emitted = self.frozen_events(
            evidence, "The fictitious panel considered the record [SRC:1].", history_entries=[
                {"role": "user", "text": user}, {"role": "assistant", "text": assistant},
            ],
        )
        row = self.assert_answer_row(emitted, "complete")
        retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        self.assert_history_counts(retrieval, row, {"entries": 2, "assistant_entries": 1, "citations_removed": 1})
        self.assertGreater(retrieval["timings_ms"]["history"], 0)
        self.assertEqual(json.loads(row["timings_ms"])["history"], retrieval["timings_ms"]["history"])
        self.assertEqual(self.legal_request_messages()[1:-1], [
            {"role": "user", "content": user},
            {"role": "assistant", "content": f"The fictitious opinion is {source['case_name']} ({year})."},
        ])

    def test_frozen_turn_records_holds_repaired_or_removed_at_the_terminal_answer(self) -> None:
        evidence = frozen_evidence_fixture()
        held = f"{REPAIR_HELD} [SRC:1][SRC:?]."
        supported = f"{REPAIR_SUPPORTED} [SRC:1]. {held}"
        for draft, rewrite, resolution, outcome in (
            (supported, f"{REPAIR_REWRITE} [SRC:1].", "repaired", "complete"),
            (supported, "", "removed", "complete"),
            (held, "", "removed", "unverified"),
        ):
            with self.subTest(resolution=resolution, outcome=outcome):
                emitted = self.frozen_events(evidence, draft, rewrite=rewrite, scrape=True)
                row = self.assert_answer_row(emitted, outcome)
                repair_phase, = (data for kind, data in emitted if kind == "phase" and data["stage"] == "repair")
                self.assertEqual(repair_phase, {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE})
                report = json.loads(row["gate_report"])
                counts = {"held": 1, "repaired": int(resolution == "repaired"), "removed": int(resolution == "removed")}
                self.assertEqual(report["hold"]["sentences"], counts)
                entry, = report["hold"]["entries"]
                self.assertEqual((entry["check"], entry["reason"], entry["end"]), ("tag_resolution", "malformed", resolution))
                self.assertEqual([attempt["call"] for attempt in json.loads(row["engine_counters"])], ["answer", "repair"])
                answer = composed_event_text(emitted[-1][1])
                released = [composed_event_text(data) for kind, data in emitted if kind == "text"]
                timings = json.loads(row["timings_ms"])
                self.assertGreater(timings["repair"], 0)
                readings = [(measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"])]
                if outcome == "complete":
                    paragraph, = released
                    self.assertIn(notice.VERIFYING_PLACEHOLDER, paragraph)
                    self.assertIn(REPAIR_REWRITE if resolution == "repaired" else notice.REMOVAL_NOTICE, answer)
                    readings.append((measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]))
                else:
                    self.assertEqual(released, [])
                    self.assertIsNone(timings["first_text"])
                    self.assert_answer_close(
                        emitted[-1][1], notice.NOTHING_SURVIVES_NOTICE, lockfiles=evidence["lockfiles"], checked_text=False,
                    )
                if resolution == "repaired":
                    self.assertIsNone(row["misses"])
                else:
                    miss, = json.loads(row["misses"])
                    self.assertEqual((miss["kind"], miss["reason"]), ("sentence_removed", "malformed"))
                    self.assertEqual((miss["chunk_ids"], miss["stage2_scores"]), ([evidence["passages"][0]["chunk_id"]], [None]))
                for rendered in (*released, answer, repr(row), repr(self.audit_row())):
                    self.assertNotIn(REPAIR_HELD, rendered)
                self.assert_turn_metrics(row, readings)

    def test_frozen_trip_keeps_the_released_citation_and_records_the_terminal_refusal(self) -> None:
        evidence = frozen_evidence_fixture()
        facts = notice.StatuteFacts((notice.StatuteSection("18", "9901"),))
        opening = f"{NEUTRAL_SENTENCE}[SRC:1]\n\n"
        stream = FixtureStream(
            sse(payload({"content": opening + OPEN_TEXT}))
            + sse(payload({"content": TRIPPING_TAIL}, finish_reason="stop")),
        )
        self.completions = [completion(stream)]
        sent: list[tuple[Message, bool]] = []
        response = self.request(
            payload={**FULL_TURN, "message": "Fictitious question about 18 U.S.C. § 9901.", "evidence": evidence},
            scrape=True, private_values=(DEADLINE_TEXT,),
            on_send=lambda message: sent.append((message, stream.closed)),
        )
        emitted = self.read_events(response, passage_sources={p["chunk_id"]: p for p in evidence["passages"]})
        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        row = self.assert_trip(emitted, trip, statutes=facts)
        kinds = [part["kind"] for part in emitted[-1][1]["parts"]]
        self.assertEqual(kinds[0], "refusal")
        self.assertEqual(kinds[-3:], ["reach", "statutes", "footer"])
        self.assert_statutes_not_recorded(row, facts)
        self.assertTrue(stream.closed)
        shown, refusal = [composed_event_text(data) for kind, data in emitted if kind == "text"]
        self.assertIn(evidence["passages"][0]["reporter_cites"][0], shown)
        self.assertEqual(refusal, guardrail.REFUSAL_SEPARATOR + guardrail.refusal_for(trip.family))
        self.assertEqual([closed for message, closed in sent if message.get("body", b"").startswith(b"event: text\n")], [False, True])
        self.assertEqual(json.loads(row["gate_report"])["tag_resolution"]["resolved"], 1)
        timings = json.loads(row["timings_ms"])
        self.assert_turn_metrics(row, (
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))

    def test_frozen_length_finish_keeps_visible_text_and_records_truncation(self) -> None:
        evidence = frozen_evidence_fixture()
        facts = notice.StatuteFacts((notice.StatuteSection("18", "9901"),))
        draft = f"{NEUTRAL_SENTENCE}[SRC:1]. The fictitious harbor stayed open"
        stream = FixtureStream(sse(payload({"content": draft}, finish_reason="length")))
        self.completions = [completion(stream)]
        response = self.request(payload={
            **FULL_TURN, "message": "Fictitious question about 18 U.S.C. § 9901.", "evidence": evidence,
        }, scrape=True)
        emitted = self.read_events(response, passage_sources={p["chunk_id"]: p for p in evidence["passages"]})
        row = self.assert_answer_row(emitted, "truncated")
        self.assertTrue(stream.closed)
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        attempt, = json.loads(row["engine_counters"])
        self.assertEqual(attempt["finish_reason"], "length")
        released = "".join(composed_event_text(data) for kind, data in emitted if kind == "text")
        self.assertIn(evidence["passages"][0]["reporter_cites"][0], released)
        self.assertTrue(released.endswith("The fictitious harbor stayed open"))
        self.assert_answer_close(
            emitted[-1][1], released, lockfiles=evidence["lockfiles"], support_level=row["support_level"], statutes=facts,
        )
        kinds = [part["kind"] for part in emitted[-1][1]["parts"]]
        self.assertEqual(kinds[-4:], ["cut_short", "reach", "statutes", "footer"])
        self.assert_statutes_not_recorded(row, facts)
        timings = json.loads(row["timings_ms"])
        self.assert_turn_metrics(row, (
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))

    def test_frozen_hang_up_during_repair_keeps_the_delivered_hold(self) -> None:
        async def run() -> None:
            evidence = frozen_evidence_fixture()
            text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]."
            answer_stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
            repair_stream = WaitingStream(b'{"choices":')
            self.completions = [completion(answer_stream), completion(repair_stream, content_type="application/json")]
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps({**FULL_TURN, "evidence": evidence}).encode(),
                self.headers(self.settings), "2.4",
            )
            delivered: list[bytes] = []
            async with session, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=session.app), base_url="http://fixture-api",
            ) as client:
                self.metrics_before = await scrape_metrics(client)
                self.assertEqual((await session.next_message())["status"], 200)
                while True:
                    message = await session.next_message()
                    self.assertTrue(message.get("more_body"))
                    body = message["body"]
                    delivered.append(body)
                    if body.startswith(b"event: phase\n") and event_data(body, "phase")["stage"] == "repair":
                        break
                await asyncio.wait_for(repair_stream.waiting.wait(), timeout=1)
                session.disconnect()
                await session.wait_for_application()
                self.metrics_after = await scrape_metrics(client)
                self.assertTrue(session.outgoing.empty())
            self.assertTrue(answer_stream.closed and repair_stream.closed)
            released, = (event_data(body, "text")["text"] for body in delivered if body.startswith(b"event: text\n"))
            self.assertIn(notice.VERIFYING_PLACEHOLDER, released)
            self.assertNotIn(REPAIR_HELD, released)
            row = self.turn_row()
            self.assertEqual(row["outcome"], "disconnected")
            self.assertIsNone(row["misses"])
            report = json.loads(row["gate_report"])
            self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1))
            self.assertEqual([entry["end"] for entry in report["hold"]["entries"]], [None])
            self.assertIsNone(report["repair"])
            answer, interrupted = json.loads(row["engine_counters"])
            self.assertEqual((answer["call"], interrupted["call"], interrupted["finish_reason"]), ("answer", "repair", None))
            self.assert_research_audit(row, sent_count=sum(body.startswith(b"event: passage\n") for body in delivered))
            timings = json.loads(row["timings_ms"])
            self.assert_turn_metrics(row, ((measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),))

        asyncio.run(run())

    def test_frozen_caption_keeps_its_pairless_reading(self) -> None:
        evidence = frozen_evidence_fixture()
        first = evidence["passages"][0]
        first["case_name"] = "Fictitious Quillwhistle v. Fictitious Mosswicket"
        self.opinion_family_names = ["Quillwhistle", "Mosswicket"]
        with patch.object(endpoint.chip, "build_chips", wraps=endpoint.chip.build_chips) as chips:
            emitted = self.frozen_events(evidence, f"{REPAIR_SUPPORTED} [SRC:1].")
        self.assert_answer_row(emitted, "complete")
        passage = next(data for kind, data in emitted if kind == "passage" and data["number"] == 1)
        self.assertTrue(passage["citation"].startswith(first["case_name"] + ","))
        self.assertTrue(passage["name"].startswith("Fictitious Quillwhistle ("))
        self.assertTrue(passage["attribution"].startswith(first["case_name"] + " ("))
        self.assertTrue(all(hit.family_names is None for hit in chips.call_args.args[2]))

    def test_frozen_and_retrieved_turns_with_the_same_evidence_render_the_same_answer(self) -> None:
        evidence = frozen_evidence_fixture()
        first, second = evidence["passages"]
        first["court_id"], = self.settings.courts_scotus
        second["precedential"] = "unpublished"
        second["case_name"] = "Fictitious Lantern v. Amber Quay"
        _, majority, dissent = self.pincite_turn_fixture()
        lexical_reply = self.upstream_replies[self.lexical_path]
        assert isinstance(lexical_reply, dict)
        by_doc = {}
        for passage, stored, hit in zip(evidence["passages"], (majority, dissent), lexical_reply["hits"]["hits"], strict=True):
            self.assertEqual((passage["chunk_id"], passage["doc_id"]), (stored["_id"], stored["_source"]["doc_id"]))
            self.assertEqual(passage["chunk_id"], hit["_id"])
            hit["_source"].update(court=passage["court_id"], precedential=passage["precedential"])
            by_doc[passage["doc_id"]] = passage

        async def opinion_rows(doc_ids: Sequence[str]) -> Sequence[OpinionRow]:
            return [
                (doc_id, source["case_name"], source["court_id"], date.fromisoformat(source["decided_date"]),
                 False, source["docket"], source["precedential"], source["reporter_cites"], cluster_id,
                 None, None, None, None)
                for cluster_id, doc_id in enumerate(doc_ids, self.opinion_cluster_id) for source in (by_doc[doc_id],)
            ]

        empty = turn_fixture("objects-msearch-empty.json")
        self.upstream_replies[self.msearch_path] = {**empty, "responses": empty["responses"][:1]}
        message = "What did the fictitious panels say about 18 U.S.C. § 9999?"
        draft = "The fictitious panel considered the record [SRC:1]. The other panel considered the rule [SRC:2]."
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        with patch.object(self, "opinion_rows", side_effect=opinion_rows):
            retrieved_events = self.read_events(self.request(
                payload={"message": message, "overrides": {"query_plan": "off"}},
            ))
        retrieved_row = self.assert_answer_row(retrieved_events, "complete")
        _, retrieved_call = self.answer_requests()
        retrieved_request = json.loads(retrieved_call.content)
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])

        frozen_reply = self.frozen_events(evidence, draft, message=message)
        frozen_row = self.assert_answer_row(frozen_reply, "complete")
        _, frozen_call = self.answer_requests()
        frozen_request = json.loads(frozen_call.content)
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        self.assertEqual((retrieved_row["plan_mode"], frozen_row["plan_mode"]), ("off", "off"))
        self.assertEqual(retrieved_row["retrieval_config_hash"], frozen_row["retrieval_config_hash"])

        question = retrieved_request["messages"][-1]
        carried, provenance_block, question_block = question["content"].rsplit("\n\n", 2)
        *common, unresolved = provenance_block.splitlines()
        self.assertEqual(unresolved, "The statute identified as object 1 in the question is not in GIDEON's corpus.")
        question["content"] = "\n\n".join((carried, "\n".join(common), question_block))
        self.assertEqual(frozen_request, retrieved_request)

        for event_stream, request in ((retrieved_events, retrieved_request), (frozen_reply, frozen_request)):
            evidence_lines = request["messages"][-1]["content"].splitlines()
            for kind, data in event_stream:
                if kind == "passage":
                    tag = f"[SRC:{data['number']}] "
                    heading, = (line for line in evidence_lines if line.startswith(tag))
                    self.assertEqual(data["attribution"], heading.removeprefix(tag))

        fields = ("citation", "badges", "bare_citation")
        retrieved_citations = [tuple(data[key] for key in fields) for kind, data in retrieved_events if kind == "passage"]
        frozen_citations = [tuple(data[key] for key in fields) for kind, data in frozen_reply if kind == "passage"]
        self.assertEqual(frozen_citations, retrieved_citations)
        self.assertEqual([badges for _, badges, _ in frozen_citations], [[], ["unpublished"]])
        # The second caption's given name is not shown: a full citation names a person by surname.
        captions = (first["case_name"], "Fictitious Lantern v. Quay")
        self.assertEqual([bare for _, _, bare in frozen_citations], [
            f"{captions[0]}, {first['reporter_cites'][0]} ({first['year']})",
            f"{captions[1]}, {second['reporter_cites'][0]} (11th Cir. {second['year']}) (dissenting opinion)",
        ])
        answer = composed_event_text(frozen_reply[-1][1])
        self.assertEqual(answer, composed_event_text(retrieved_events[-1][1]))
        facts = notice.StatuteFacts((notice.StatuteSection("18", "9999"),))
        for emitted, row in ((retrieved_events, retrieved_row), (frozen_reply, frozen_row)):
            terminal = emitted[-1][1]
            self.assertFalse(any(
                obj.type == "statute"
                for text in (terminal["text"], *(data["document"] for kind, data in emitted if kind == "passage"))
                for obj in extract(text)
            ))
            self.assert_answer_close(
                terminal, answer, lockfiles=evidence["lockfiles"], support_level=row["support_level"], statutes=facts,
            )
            self.assert_statutes_not_recorded(row, facts)
        plain_reply = self.frozen_events(evidence, draft, message="What did the fictitious panels say?")
        plain_row = self.assert_answer_row(plain_reply, "complete")
        self.assert_answer_close(
            plain_reply[-1][1], answer, lockfiles=evidence["lockfiles"], support_level=plain_row["support_level"],
        )
        varying = {"message_id", "timings_ms"}
        self.assertEqual(
            {key: value for key, value in frozen_row.items() if key not in varying},
            {key: value for key, value in plain_row.items() if key not in varying},
        )
        self.assertNotIn("[SRC:", answer)
        for caption in captions:
            self.assertIn(caption, answer)

    def test_frozen_text_is_private_in_rows_errors_logs_and_reprs(self) -> None:
        evidence = frozen_evidence_fixture()
        passage = evidence["passages"][0]
        passage_text = "Fictitious copper-quill passage sentinel for the harbor ledger."
        case_name = "Fictitious Indigo Seal v. Copper Quill"
        reporter_cite = "999 Fict. Rptr. 97531"
        sentinels = (passage_text, case_name, reporter_cite)
        passage.update(text=passage_text, case_name=case_name, reporter_cites=[reporter_cite])
        body = {**FULL_TURN, "evidence": evidence}
        parsed = admission.parse(json.dumps(body).encode())
        self.assertEqual(admission.claim(parsed, (self.settings.eval_identity,), self.settings.eval_identity), "eval")
        ready = admission.read_evidence(parsed)
        carried = ready.evidence
        assert isinstance(carried, frozen.FrozenEvidence)
        source = carried.passages[0]
        values = (parsed, ready, carried, source, source.opinion, source.store_passage(1), source.canonical_span())
        for sentinel in sentinels:
            for value in values:
                self.assertNotIn(sentinel, repr(value))

        draft = f"{REPAIR_SUPPORTED} [SRC:1]."
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        response = self.request(payload=body, answer_values=sentinels)
        emitted = self.read_events(response, passage_sources={p["chunk_id"]: p for p in evidence["passages"]})
        self.assert_answer_row(emitted, "complete")
        for sentinel in sentinels:
            self.assertIn(sentinel, response.text)
            self.assertNotIn(sentinel, repr(self.audit_row()))

        with patch.object(endpoint.chip, "build_chips", side_effect=ValueError(" ".join(sentinels))):
            refused = self.request(payload=body, private_values=sentinels)
        self.assert_refused(refused, 400, "invalid_request", "evidence")
        self.assertEqual(refused.json(), TurnFailure(State.INVALID_REQUEST, "evidence").to_body())
        self.assert_failed_row("invalid_request", "evidence")
        for sentinel in sentinels:
            self.assertNotIn(sentinel, repr(self.audit_row()))

    def test_frozen_turn_answers_and_records_its_evidence_without_reading_the_stores(self) -> None:
        evidence = frozen_evidence_fixture()
        carried = evidence["passages"]
        self.opinion_en_banc = True
        settings = replace(
            self.settings, rerank_url="http://fixture-reranker", rerank_key_file=self.settings.embed_key_file,
        )
        forbidden_client = Mock(side_effect=AssertionError("Frozen evidence reached a retrieval or frontend client."))
        self.rerank_transport = httpx.MockTransport(forbidden_client)
        build_app = self.app

        def app_without_record(settings: Settings, rows: Sequence[LiveRow] | None) -> Starlette:
            app = build_app(settings, rows)
            self.connect.side_effect = AssertionError("Frozen evidence reached the record.")
            return app

        cited_number = len(carried)
        stream = FixtureStream(with_finishing_delta(self.capture, suffix=f" [SRC:{cited_number}]"))
        self.completions = [completion(stream)]
        with (
            patch.object(self, "app", side_effect=app_without_record),
            patch.object(self, "upstream", forbidden_client),
            patch.object(self, "frontend_upstream", forbidden_client),
            patch.object(snapshotvolumes.SnapshotVolumeCache, "start") as start_volumes,
            patch.object(endpoint.chip, "build_chips", wraps=endpoint.chip.build_chips) as build_chips,
        ):
            response = self.request(
                settings=settings, rows=(), payload={**FULL_TURN, "evidence": evidence}, scrape=True,
                answer_values=tuple(value for p in carried for value in (p["text"], p["case_name"], *p["reporter_cites"])),
            )
        forbidden_client.assert_not_called()
        self.connect.assert_not_called()
        start_volumes.assert_not_called()
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        self.assertEqual(
            [(hit.case_key, hit.case) for hit in build_chips.call_args.args[2]],
            [(None, passage["doc_id"]) for passage in carried],
        )
        self.assertTrue(all(hit.section_form is None and hit.parent_section_form is None for hit in build_chips.call_args.args[2]))

        emitted = self.read_events(response, passage_sources={passage["chunk_id"]: passage for passage in carried})
        self.assertEqual([kind for kind, _ in emitted], ["passage"] * len(carried) + ["phase", "phase", "text", "answer"])
        for _, passage in emitted[:len(carried)]:
            self.assertIsNone(passage["asserted_citations"])
            self.assertEqual((passage["risk_state"], passage["risk_parenthetical"]), (None, None))
            self.assertIsNone(passage["treatment_panel"])
            self.assertNotIn("(en banc)", passage["citation"])
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["source"], "eval")
        self.assertEqual((row["generation_id"], row["embedding_space"], row["pool"]), (None, None, None))
        self.assertNotIn("snapshot_volumes", json.loads(row["timings_ms"]))
        self.assertEqual(json.loads(row["corpus_lockfiles"]), evidence["lockfiles"])
        self.assertIsNone(self.audit_row()["user_id"])

        jurisdiction = Jurisdiction(settings.courts_scotus, settings.courts_circuit, settings.courts_districts, settings.courts_states)
        court_file = read_court_file(settings.courts_file)
        expected_hits = []
        for number, passage in enumerate(carried, start=1):
            tier = authority_tier(TURN_COLLECTION, passage["court_id"], passage["precedential"], jurisdiction)
            expected_hits.append({
                "number": number, "chunk_id": passage["chunk_id"], "doc_id": passage["doc_id"], "tokens": passage["tokens"],
                "rank": number, "pool_rank": number, "seat": "frozen", "authority_tier": tier,
                "stage2_score": None, "object": None,
            })

        cited = carried[-1]
        form = court_file.find_citation_form(cited["court_id"])
        cite, = cited["reporter_cites"]
        attribution = f"{cited['case_name']}, {cite} ({form} {cited['year']})"
        section = citation.SECTION_LABELS[cited["section_type"]]
        self.assertEqual(emitted[cited_number - 1][1]["citation"], f"{attribution} {section} [{cited_number}]")
        self.assertEqual(emitted[cited_number - 1][1]["writing_label"], section)
        self.assertEqual(emitted[cited_number - 1][1]["payload"]["writing"],
                         f"{cited['section_type']}:document:{cited['doc_id']}")
        self.assertIn(f"{attribution} {notice.UNPINCITEABLE_LINE} {section} [{cited_number}]", composed_event_text(emitted[-1][1]))
        for kind, data in emitted:
            if kind in {"text", "answer"}:
                self.assertNotIn("(en banc)", composed_event_text(data))
        self.assertNotIn("[SRC:", response.text)
        self.assertEqual(json.loads(row["gate_report"])["tag_resolution"]["tags"], 1)

        retrieve, generate = (data for _, data in emitted[len(carried):len(carried) + 2])
        self.assertEqual((retrieve["stage"], generate["stage"]), ("retrieve", "generate"))
        detail = retrieve["retrieval"]
        self.assertEqual(set(detail), {"final_set", "support_level", "timings_ms", "provenance"})
        self.assertEqual(detail["final_set"], expected_hits)
        self.assertEqual(json.loads(row["evidence"]), expected_hits)
        self.assertEqual(detail["support_level"], row["support_level"])
        self.assertEqual(json.loads(row["provenance"]), detail["provenance"])
        self.assertEqual(detail["provenance"]["evidence"], "frozen")
        self.assertEqual(set(detail["timings_ms"]), {"extraction", "total"})
        timings = json.loads(row["timings_ms"])
        self.assertEqual(set(timings), {"extraction", "citations", "first_text", "generation", "total"})
        self.assert_turn_metrics(row, (
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))

    def test_full_turn_streams_passages_phases_text_and_the_complete_answer_in_order(self) -> None:
        stored = self.passage_doc["_source"]
        canonical_text = stored["text"]
        document = self.canonical_documents[stored["doc_id"]]
        span_start = document.index(canonical_text)
        source = {**stored, "text": PASSAGE_SENTINEL}
        self.passage_doc = {**self.passage_doc, "_source": source}
        earlier_cite, preferred_cite = "999 F.2d 800", "999 F.4th 900"
        self.opinion_cites = (earlier_cite, preferred_cite)
        private_values = (self.opinion_name, PASSAGE_SENTINEL)
        retrieval = self.request(private_values=private_values)
        final_set = retrieval.json()["final_set"]
        usage: dict[str, object] = {"prompt_tokens": 48, "completion_tokens": 23}
        self.generator_stream = FixtureStream(with_finishing_delta(self.capture, suffix=" [SRC:1]", usage=usage))
        self.completions = [completion(self.generator_stream, content_type="text/event-stream; charset=utf-8")]
        clock_after_answer: list[int] = []

        def observe(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                self.audit_connect.assert_not_called()
                clock_after_answer.append(next(self.clock))

        with patch("gideon.turn.answer.TagReader", wraps=TagReader) as reader_factory:
            response = self.request(
                payload=FULL_TURN, on_send=observe, private_values=(canonical_text, earlier_cite),
                answer_values=(PASSAGE_SENTINEL, self.opinion_name, preferred_cite),
            )
        reader_factory.assert_called_once()
        citation_hits, = reader_factory.call_args.args
        self.assertEqual([hit.span for hit in citation_hits], [
            CanonicalSpan(hit["chunk_id"], hit["doc_id"], span_start, span_start + len(canonical_text), canonical_text)
            for hit in final_set
        ])
        self.assertEqual([hit.page_facts for hit in citation_hits], [PageFacts((), 0, None) for _ in final_set])
        self.assertNotIn(canonical_text, repr(citation_hits))
        self.assertNotIn(self.opinion_name, repr(citation_hits))
        emitted = self.read_events(response)
        source_count = len(final_set)
        self.assertGreater(source_count, 0)
        self.assertEqual([kind for kind, _ in emitted[:source_count]], ["passage"] * source_count)
        self.assertEqual(emitted[0][1]["document"], PASSAGE_SENTINEL)
        for hit, (_, data) in zip(final_set, emitted[:source_count], strict=True):
            party = self.opinion_name.partition(" v. ")[0]
            self.assertEqual(data["name"], f"{party} (11th Cir. {self.opinion_date.year}) [{hit['number']}]")
            self.assertNotEqual(data["name"], data["citation"])
        for kind, data in emitted:
            if kind != "passage":
                self.assertNotIn(PASSAGE_SENTINEL, repr(data))
        retrieval_phase = emitted[source_count][1]["retrieval"]
        expected_retrieval = retrieval.json()
        expected_retrieval["provenance"]["history"] = {**_NO_HISTORY_BEFORE_STRIP, "citations_removed": 0}
        # Extraction and record reads can finish in either order.
        for stage in ("extraction", "record"):
            expected_retrieval["timings_ms"][stage] = retrieval_phase["timings_ms"][stage]
        passage_count = f"{source_count} {'passage' if source_count == 1 else 'passages'}"
        self.assertEqual(emitted[source_count:source_count + 2], [
            ("phase", {
                "stage": "retrieve", "retrieval": expected_retrieval,
                "line": f"Searched {self.lockfile} · {passage_count}",
            }),
            ("phase", {"stage": "generate", "attempt": 1, "line": f"Writing the answer from {passage_count}"}),
        ])
        self.assertEqual(
            json.dumps(retrieval_phase, ensure_ascii=False, separators=(",", ":")).encode(),
            JSONResponse(expected_retrieval).body,
        )

        expected, finish_reason = recorded_answer(EventReassembler().feed(self.capture))
        self.assertEqual(finish_reason, "stop")
        attribution = f"{self.opinion_name}, {preferred_cite} (11th Cir. {self.opinion_date.year})"
        chip_citation = f"{attribution} [1]"
        self.assertEqual(emitted[0][1]["citation"], chip_citation)
        inline_cite = f"{attribution} {notice.UNPINCITEABLE_LINE} [1]"
        sentences = [sentence_payload(expected, "source_claim", citations=(placed_citation(
            attribution, len(expected), text=inline_cite, unpinciteable_line=notice.UNPINCITEABLE_LINE,
        ),))]
        self.assertEqual(emitted[source_count + 2:-1], [("text", {"text": expected, "sentences": sentences})])
        kind, terminal = emitted[-1]
        self.assertEqual(kind, "answer")
        timings = terminal["timings_ms"]
        self.assertEqual({key: value for key, value in terminal.items() if key != "parts"}, {
            "text": expected, "end": "complete", "timings_ms": timings, "sentences": sentences,
        })
        self.assert_answer_close(terminal, f"{expected} {inline_cite}")
        self.assertEqual(timings, {
            **retrieval_phase["timings_ms"],
            "opinions": 1000.0,
            "treatment": 1000.0,
            "canonical": 1000.0,
            "citations": 1000.0,
            "first_text": retrieval_phase["timings_ms"]["total"] + 10_000,
            "generation": 2000, "total": retrieval_phase["timings_ms"]["total"] + 12_000,
        })
        tick, = clock_after_answer
        self.assertGreater(tick * 1000, timings["total"])
        row = self.assert_answer_row(emitted, "complete")
        self.assert_first_hit_report(row, pincite_cause="no_anchor", unpinciteable_lines=1, detail_tally={
            "names_read": 1, "names_unmatched": 1, "sentences_unmatched_name": 1,
        })
        self.opinion_cursor.execute.assert_awaited_once()
        params = ([hit["chunk_id"] for hit in final_set],)
        self.assertEqual(self.canonical_cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, params), call(PAGE_ROWS_QUERY, params), call(DOCUMENT_PAGES_QUERY, params),
        ])
        audit = repr(self.audit_row())
        for value in (PASSAGE_SENTINEL, self.opinion_name, *self.opinion_cites):
            self.assertNotIn(value, audit)
        self.assertEqual(json.loads(row["pool"]), retrieval_phase["pool"])
        shown_hits = [{**hit, "authority_tier": "circuit_published"} for hit in final_set]
        self.assertEqual(json.loads(row["evidence"]), shown_hits)
        self.assertEqual(row["retrieval_config_hash"], baselines.expected_config_hash(None, reranker=False))
        self.assertEqual(row["source"], "eval")
        self.assertIsNone(row["overrides"])
        self.assertEqual(row["generator_repository"], self.generator_listing["data"][0]["root"])
        self.assertEqual(json.loads(row["engine_counters"]), [{
            "call": "answer", "thinking": False, "thinking_budget": None, "finish_reason": finish_reason,
            **usage, "reasoning_tokens": None, "reasoning_end_marks": 0,
        }])

        for key in REASONING_KEYS:
            self.assertNotIn(f'"{key}":'.encode(), response.content)
        self.assertTrue(self.generator_stream.closed)
        self.assertEqual(self.turn_logs, [])
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        listing_request, request = self.engine_requests
        self.assertEqual(listing_request.method, "GET")
        self.assertEqual((request.method, request.headers["content-type"]), ("POST", "application/json"))
        self.assertNotIn(chip_citation.encode(), request.content)
        self.assertEqual(json.loads(self.requests[self.mget_path].content), {
            "docs": [
                {"_id": entry["chunk_id"], "_source": ["text", "section_type", "doc_id", "section_id", "token_count"]}
                for entry in retrieval_phase["pool"]
            ],
        })
        release_id = RESEARCH_CONFIG[SAMPLING]
        assert research.valid_sampling(release_id)
        entry = generator.GENERATOR_SAMPLING[self.generator_listing["data"][0]["root"]]
        generation_request = json.loads(request.content)
        for cite in self.opinion_cites:
            self.assertNotIn(cite, generation_request["messages"][-1]["content"])
        self.assertEqual(retrieval_phase["support_level"], "ok")
        hits = [self.prompt_hit(hit, source) for hit in shown_hits]
        prompt_provenance = PromptProvenance(retrieval_phase["generation"]["lockfiles"], "off")
        self.assertEqual(generation_request, {
            "model": self.settings.engine_model,
            "messages": legal_messages(MESSAGE, hits, prompt_provenance, version=RELEASE, support_level="ok"),
            "max_tokens": RESEARCH_CONFIG["max_tokens"],
            **entry.sets[release_id],
            "stream": True,
            "stream_options": {"include_usage": True, "continuous_usage_stats": True},
            "chat_template_kwargs": {"enable_thinking": False},
            "priority": EVAL_PRIORITY,
        })

    def test_slip_and_reported_documents_share_case_citations_without_changing_selection(self) -> None:
        fixture, slip, reported = self.pincite_turn_fixture()
        slip_doc, reported_doc = (doc["_source"]["doc_id"] for doc in (slip, reported))
        docket = "99-900"
        slip_name, reported_name = "Fictitious Slip v. Harbor", self.opinion_name
        treatment = turn_fixture("cluster-treatment.json")
        slip_cluster = treatment["clusters"]["uncited"]
        reported_cluster = treatment["clusters"]["list"]
        treatment_row, = (row for row in treatment["rows"] if row["cluster_id"] == reported_cluster)
        signal, = (entry for entry in treatment_row["signals"] if entry["source"] == "list")
        risk_state = treatment_row["state"]
        self.treatment_rows = ((reported_cluster, risk_state, [signal]),)
        risk_name = citation.source_party(signal["overruling_name"])
        parenthetical = f"(overruled by {risk_name}, {signal['overruling_year']})"
        header_rows: dict[str, OpinionRow] = {
            slip_doc: (slip_doc, slip_name, self.opinion_court, self.opinion_date, False,
                       docket, "unpublished", [], slip_cluster, None, None, None, None),
            reported_doc: (reported_doc, reported_name, self.opinion_court, self.opinion_date, False,
                           docket, "published", fixture["reporter_cites"], reported_cluster, None, True, None, None),
        }

        async def opinion_rows(doc_ids: Sequence[str]) -> Sequence[OpinionRow]:
            return [header_rows[doc_id] for doc_id in doc_ids]

        draft = "The opinion says “An invented passage” [SRC:1].\n\nThe dissent discussed the record [SRC:2]."
        stream = sse(payload({"content": draft}, finish_reason="stop"))
        court_file = read_court_file(self.settings.courts_file)
        court_name = court_file.find_court_name(self.opinion_court)
        court_form = court_file.find_citation_form(self.opinion_court)
        reporter, = fixture["reporter_cites"]
        bare = f"{reported_name}, {reporter} ({court_form} {self.opinion_date.year})"
        selections = []

        for arm, slip_length, joined in (("no sibling", None, False), ("joined", 800, True), ("split by length", 300, False)):
            with self.subTest(arm=arm), patch.object(self, "opinion_rows", side_effect=opinion_rows):
                self.sibling_rows = (
                    (slip_doc, slip_cluster, slip_name, "unpublished", [], slip_length, None),
                    (slip_doc, reported_cluster, reported_name, "published", fixture["reporter_cites"], 1000, None),
                ) if slip_length is not None else ()
                self.completions = [completion(FixtureStream(stream))]

                emitted = self.read_events(self.request(payload=FULL_TURN))

                row = self.assert_answer_row(emitted, "complete")
                retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
                first, second = (data for kind, data in emitted if kind == "passage")
                self.assertEqual([hit["doc_id"] for hit in retrieval["final_set"]], [slip_doc, reported_doc])
                selections.append(json.dumps((
                    retrieval["pool"], retrieval["final_set"], retrieval["support_level"],
                    retrieval["provenance"]["fusion"], retrieval["provenance"]["final_set"],
                    first["document"], second["document"],
                ), separators=(",", ":")).encode())
                self.assertIn(
                    call(_SIBLINGS_SQL, (FICTITIOUS_PIPELINE, [slip_doc, reported_doc])),
                    self.opinion_cursor.execute.await_args_list,
                )
                assert self.treatment_cursor is not None
                _, _, statement = self.treatment_cursor.execute.await_args_list
                query, (generation, clusters) = statement.args
                self.assertEqual((query, generation), (risk._TREATMENT_SQL, self.generation))
                self.assertCountEqual(clusters, [slip_cluster, reported_cluster])

                first_cluster = reported_cluster if joined else slip_cluster
                self.assertEqual(
                    (first["payload"]["case"], second["payload"]["case"]), (str(first_cluster), str(reported_cluster)),
                )
                first_tier = "circuit_published" if joined else "circuit_unpublished"
                self.assertEqual(first["payload"]["authority_tier"], first_tier)
                self.assertEqual([hit["authority_tier"] for hit in json.loads(row["evidence"])], [first_tier, "circuit_published"])
                self.assertEqual(first["badges"], [] if joined else ["unpublished"])
                first_name = reported_name if joined else slip_name
                lines = self.legal_request_messages()[-1]["content"].splitlines()
                heading, = (line for line in lines if line.startswith("[SRC:1] "))
                self.assertEqual(heading, (
                    f"[SRC:1] {first_name} ({court_name} {self.opinion_date.year}) | {TIER_LABELS[first_tier]} | "
                    f"{SECTION_LABELS['majority']}" + (f" | Treatment signal: {risk_state} {parenthetical}" if joined else "")
                ))
                self.assertIn(f"{bare} (en banc)", second["citation"])
                self.assertIn(parenthetical, second["citation"])
                self.assertEqual(second["risk_state"], risk_state)
                self.assertIsNotNone(second["treatment_panel"])
                report = json.loads(row["gate_report"])
                citations = report["citations"]
                self.assertEqual(report["quotes"]["passed"], 1)
                uses = [entry for span in emitted[-1][1]["sentences"] for entry in span["citations"]]
                self.assertEqual([(entry["passage"], entry["form"]) for entry in uses], [(1, "full"), (2, "short" if joined else "full")])

                if joined:
                    self.assertEqual(first["citation"], f"{bare} {parenthetical} [1]")
                    self.assertEqual((first["risk_state"], first["risk_parenthetical"]), (risk_state, parenthetical))
                    self.assertEqual(first["treatment_panel"], second["treatment_panel"])
                    self.assertEqual(uses[0]["text"], f"{bare} {notice.UNPINCITEABLE_LINE} {parenthetical} [1]")
                    self.assertEqual(uses[1]["text"], f"{citation.source_party(reported_name)}, {reporter} (dissenting opinion) [2]")
                    self.assertEqual(citations["docket_form"], 0)
                    self.assertEqual(citations["risk"], {risk_state: 1})
                    self.assertEqual(citations["pincite_hits"][0]["pincites"], {"no_anchor": 1})
                else:
                    docket_cite = f"{slip_name}, No. {docket} {self.full_date_parenthetical()}"
                    self.assertEqual(first["bare_citation"], docket_cite)
                    self.assertIn(docket_cite, uses[0]["text"])
                    self.assertIsNone(first["risk_state"])
                    self.assertNotEqual(first["treatment_panel"], second["treatment_panel"])
                    self.assertEqual(citations["docket_form"], 1)

        baseline, joined_selection, split_selection = selections
        self.assertEqual(joined_selection, baseline)
        self.assertEqual(split_selection, baseline)

    def test_two_cited_clusters_share_one_citation_and_the_flagged_siblings_panel(self) -> None:
        fixture, majority, dissent = self.pincite_turn_fixture()
        first_doc, second_doc = (doc["_source"]["doc_id"] for doc in (majority, dissent))
        treatment = turn_fixture("cluster-treatment.json")
        flagged = treatment["clusters"]["list"]
        rendered = treatment["clusters"]["pattern"]
        treatment_row, = (row for row in treatment["rows"] if row["cluster_id"] == flagged)
        signal, = (entry for entry in treatment_row["signals"] if entry["source"] == "list")
        state = treatment_row["state"]
        self.treatment_rows = ((flagged, state, [signal]),)
        party = citation.source_party(signal["overruling_name"])
        parenthetical = f"(overruled by {party}, {signal['overruling_year']})"
        reporter, = fixture["reporter_cites"]
        parallel = f"999 F.3d {fixture['document_pages'][1]}"
        first_name = "Fictitious Beacon v. Harbor"
        headers: dict[str, OpinionRow] = {
            first_doc: (first_doc, first_name, self.opinion_court, self.opinion_date, False, "99-900",
                        "published", [reporter, parallel], flagged, None, None, None, None),
            second_doc: (second_doc, self.opinion_name, self.opinion_court, self.opinion_date, False, "No. 99900",
                         "published", [reporter], rendered, None, None, None, None),
        }

        async def opinion_rows(doc_ids: Sequence[str]) -> Sequence[OpinionRow]:
            return [headers[doc_id] for doc_id in doc_ids]

        draft = "The opinion says “An invented passage” [SRC:1].\n\nThe dissent discussed the record [SRC:2]."
        stream = sse(payload({"content": draft}, finish_reason="stop"))
        selections = []
        flagged_panel = None
        for joined in (False, True):
            with self.subTest(joined=joined), patch.object(self, "opinion_rows", side_effect=opinion_rows):
                self.sibling_rows = [
                    (doc_id, header[8], header[1], header[6], header[7], 1000, None)
                    for doc_id in headers for header in headers.values()
                    if joined or header[0] == doc_id
                ]
                self.completions = [completion(FixtureStream(stream))]
                emitted = self.read_events(self.request(payload=FULL_TURN))
                row = self.assert_answer_row(emitted, "complete")
                retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
                self.assertEqual([hit["doc_id"] for hit in retrieval["final_set"]], [first_doc, second_doc])
                selections.append(json.dumps((retrieval["pool"], retrieval["final_set"]), separators=(",", ":")).encode())
                assert self.treatment_cursor is not None
                _, _, statement = self.treatment_cursor.execute.await_args_list
                query, (generation, clusters) = statement.args
                self.assertEqual((query, generation), (risk._TREATMENT_SQL, self.generation))
                self.assertCountEqual(clusters, [flagged, rendered])
                first, second = (data for kind, data in emitted if kind == "passage")
                uses = [entry for span in emitted[-1][1]["sentences"] for entry in span["citations"]]
                self.assertEqual(
                    [(use["passage"], use["form"]) for use in uses],
                    [(1, "full"), (2, "short" if joined else "full")],
                )
                if not joined:
                    self.assertEqual([first["payload"]["case"], second["payload"]["case"]], [str(flagged), str(rendered)])
                    self.assertIsNone(second["risk_state"])
                    self.assertNotEqual(first["treatment_panel"], second["treatment_panel"])
                    flagged_panel = first["treatment_panel"]
                    self.assertIsNotNone(flagged_panel)
                    continue

                lines = self.legal_request_messages()[-1]["content"].splitlines()
                for number, passage in enumerate((first, second), start=1):
                    self.assertEqual(passage["payload"]["case"], str(rendered))
                    self.assertEqual((passage["risk_state"], passage["risk_parenthetical"]), (state, parenthetical))
                    self.assertEqual(passage["treatment_panel"], flagged_panel)
                    heading, = (line for line in lines if line.startswith(f"[SRC:{number}] "))
                    self.assertTrue(heading.startswith(f"[SRC:{number}] {self.opinion_name} ("))
                    self.assertTrue(heading.endswith(f" | Treatment signal: {state} {parenthetical}"))
                self.assertTrue(uses[0]["text"].startswith(f"{self.opinion_name}, {reporter} ("))
                self.assertTrue(uses[0]["text"].endswith(f"{notice.UNPINCITEABLE_LINE} {parenthetical} [1]"))
                self.assertEqual(
                    uses[1]["text"], f"{citation.source_party(self.opinion_name)}, {reporter} (dissenting opinion) [2]",
                )
                citations = json.loads(row["gate_report"])["citations"]
                self.assertEqual(citations["risk"], {state: 1})
                self.assertEqual(citations["pincite_hits"][0]["pincites"], {"unbound": 1})
        baseline, joined_selection = selections
        self.assertEqual(joined_selection, baseline)

    def test_docket_form_and_publication_badges_render_from_the_record(self) -> None:
        self.opinion_docket = "99-900"
        self.lexical_candidates((self.passage_doc["_id"],))
        lexical_reply = self.upstream_replies[self.lexical_path]
        assert isinstance(lexical_reply, dict)
        (lexical_hit,) = lexical_reply["hits"]["hits"]
        (home_circuit,) = self.settings.courts_circuit
        other_circuit = "ca1"
        court_file = read_court_file(self.settings.courts_file)
        for court, status, keys, labels in (
            (home_circuit, "published", (), ()),
            (other_circuit, "published", ("persuasive",), ("[persuasive]",)),
            (home_circuit, "unpublished", ("unpublished",), ("[unpublished]",)),
            (home_circuit, "unknown", ("unknown",), ("[publication status unknown]",)),
            (other_circuit, "unpublished", ("persuasive", "unpublished"), ("[persuasive]", "[unpublished]")),
            (other_circuit, "unknown", ("persuasive", "unknown"), ("[persuasive]", "[publication status unknown]")),
        ):
            with self.subTest(court=court, status=status):
                lexical_hit["_source"].update(court=court, precedential=status)
                self.opinion_court = court
                self.opinion_precedential = status
                self.completions = [completion(FixtureStream(sse(payload({"content": "[SRC:1]"}, finish_reason="stop"))))]
                emitted = self.read_events(self.request(payload=FULL_TURN))
                court_form = court_file.find_citation_form(court)
                date_text = f"Mar. {self.opinion_date.day}, {self.opinion_date.year}"
                bare = f"{self.opinion_name}, No. {self.opinion_docket} ({court_form} {date_text})"
                rendered = " ".join((bare, *labels, "[1]"))
                (passage,) = (data for kind, data in emitted if kind == "passage")
                self.assertEqual((passage["citation"], passage["badges"], passage["bare_citation"]), (rendered, list(keys), bare))
                span = sentence_payload("", "source_claim", citations=(placed_citation(bare, 0, before="", text=rendered),))
                self.assertEqual(emitted[-2], ("text", {"text": "", "sentences": [span]}))
                self.assert_answer_close(emitted[-1][1], rendered, support_level="thin")
                row = self.assert_answer_row(emitted, "complete")
                self.assert_first_hit_report(row, badges=dict.fromkeys(keys, 1), docket_form=1)
                for value in (self.opinion_docket, *labels):
                    self.assertNotIn(value, self.legal_request_messages()[-1]["content"])

    def test_contradicted_date_omits_the_year_in_full_form_and_the_entire_date_in_docket_form(self) -> None:
        reporter_cite = "999 F.4th 901"
        self.opinion_docket = "99-900"
        self.opinion_date_contradicted = True
        self.lexical_candidates((self.passage_doc["_id"],))
        court_form = read_court_file(self.settings.courts_file).find_citation_form(self.opinion_court)
        stream = sse(payload({"content": "[SRC:1]"}, finish_reason="stop"))

        for cites, reference, docket_form in (((reporter_cite,), reporter_cite, 0), ((), f"No. {self.opinion_docket}", 1)):
            with self.subTest(reference=reference):
                self.opinion_cites = cites
                self.completions = [completion(FixtureStream(stream))]

                emitted = self.read_events(self.request(payload=FULL_TURN))

                bare = f"{self.opinion_name}, {reference} ({court_form})"
                rendered = f"{bare} [1]"
                (passage,) = (data for kind, data in emitted if kind == "passage")
                self.assertEqual((passage["bare_citation"], passage["citation"]), (bare, rendered))
                line = notice.UNPINCITEABLE_LINE if cites else None
                released = " ".join(part for part in (bare, line, "[1]") if part)
                span = sentence_payload("", "source_claim", citations=(placed_citation(
                    bare, 0, before="", text=released, unpinciteable_line=line,
                ),))
                self.assertEqual(emitted[-2], ("text", {"text": "", "sentences": [span]}))
                self.assert_answer_close(emitted[-1][1], released, support_level="thin")
                row = self.assert_answer_row(emitted, "complete")
                self.assert_first_hit_report(
                    row, docket_form=docket_form, pincite_cause="no_anchor" if cites else "no_reporter",
                    unpinciteable_lines=int(bool(cites)),
                )

    def test_live_answer_uses_the_record_tier_and_keeps_the_retrieval_tier(self) -> None:
        self.enterContext(patch.object(objects, "extract_objects", inline_extraction()))
        self.lexical_candidates((self.passage_doc["_id"],))
        lexical_reply = self.upstream_replies[self.lexical_path]
        assert isinstance(lexical_reply, dict)
        (lexical_hit,) = lexical_reply["hits"]["hits"]
        (home_circuit,) = self.settings.courts_circuit
        lexical_hit["_source"].update(court=home_circuit, precedential="published")
        self.opinion_court = home_circuit

        with patch.object(self, "opinion_rows", wraps=self.opinion_rows) as read_headers:
            baseline = self.request()
            self.assertEqual(baseline.status_code, 200, baseline.text)
            self.opinion_precedential = "unpublished"
            retrieve_only = self.request()
            self.assertEqual((retrieve_only.status_code, retrieve_only.content), (200, baseline.content))
            read_headers.assert_not_awaited()

        self.completions = [completion(FixtureStream(sse(payload({"content": "[SRC:1]"}, finish_reason="stop"))))]
        with patch.object(endpoint.chip, "build_chips", wraps=endpoint.chip.build_chips) as build_chips:
            emitted = self.read_events(self.request(payload=FULL_TURN))
        row = self.assert_answer_row(emitted, "complete")
        (passage,) = (data for kind, data in emitted if kind == "passage")
        build_chips.assert_called_once()
        (citation_hit,) = build_chips.call_args.args[2]
        self.assertIn("Unpublished home-circuit decision", self.legal_request_messages()[-1]["content"])
        self.assertEqual(passage["payload"]["authority_tier"], "circuit_unpublished")
        self.assertEqual(citation_hit.authority_tier, "circuit_unpublished")
        self.assertEqual(passage["badges"], ["unpublished"])
        self.assertIn("[unpublished]", passage["citation"])
        self.assertIn("[unpublished]", composed_event_text(emitted[-1][1]))

        (retrieval,) = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        self.assertEqual(retrieval["final_set"], baseline.json()["final_set"])
        (selected,) = retrieval["final_set"]
        self.assertEqual(selected["authority_tier"], "circuit_published")
        self.assertEqual(json.loads(row["evidence"]), [{**selected, "authority_tier": "circuit_unpublished"}])
        selection_counts = retrieval["provenance"]["final_set"]
        self.assertEqual(selection_counts["by_tier"], {"circuit_published": 1})
        self.assertEqual(json.loads(row["provenance"])["final_set"], selection_counts)

    def test_footnote_label_read_renders_numbered_and_unnumbered_marks(self) -> None:
        self.passage_doc = turn_fixture("passages-mget.json")["docs"][1]
        section_id = self.passage_doc["_source"]["section_id"]
        for label, mark in (("7", "[fn 7]"), (None, "[fn]")):
            with self.subTest(label=label):
                self.section_rows = [(section_id, label, "markup", None, None, None, None, None, None)]
                self.completions = [completion(FixtureStream(sse(payload({"content": "[SRC:1]"}, finish_reason="stop"))))]
                emitted = self.read_events(self.request(payload=FULL_TURN))
                self.assertEqual(self.opinion_cursor.execute.await_count, 2)
                self.assertEqual(self.opinion_cursor.execute.await_args_list[1].args, (
                    _SECTIONS_SQL, ([section_id],),
                ))
                bare = f"{self.opinion_name} {self.full_date_parenthetical()} {mark}"
                rendered = f"{bare} [1]"
                self.assertEqual(emitted[0][1]["citation"], rendered)
                self.assertIsNone(emitted[0][1]["writing_label"])
                span = sentence_payload("", "source_claim", citations=(placed_citation(bare, 0, before=""),))
                self.assertEqual(emitted[-2], ("text", {"text": "", "sentences": [span]}))
                self.assert_answer_close(emitted[-1][1], rendered)
                row = self.assert_answer_row(emitted, "complete")
                self.assert_first_hit_report(row, footnotes_unnumbered=int(label is None))

    def test_dissent_citation_uses_the_section_author_from_the_record(self) -> None:
        fixture = turn_fixture("rendered-citation.json")
        example = fixture["examples"]["named dissent with a pincite and persuasive badge"]
        facts, rendered = example["hit"], example["expected"]
        number, page = facts["number"], example["mention"]["pages"]
        reporter, = facts["reporter_cites"]
        self.opinion_name = facts["case_name"]
        self.opinion_date = date.fromisoformat(facts["decided_date"])
        self.opinion_cites = (reporter,)
        self.opinion_court = "ca9"
        courts = turn_fixture("courts.json")
        courts["courts"][self.opinion_court] = {
            "level": "circuit", "circuit": self.opinion_court, "state": None,
            "name": "Court of Appeals for the Ninth Circuit",
        }
        courts_path = self.settings.corpus_record.password_file.with_name("courts.json")
        courts_path.write_text(json.dumps(courts), encoding="utf-8")
        settings = replace(self.settings, courts_file=courts_path)

        dissent = turn_fixture("passages-mget.json")["docs"][2]
        chunk_id = dissent["_id"]
        source = dissent["_source"]
        doc_id, section_id, passage = source["doc_id"], source["section_id"], source["text"]
        preceding_chunks = [f"fixture-preceding-chunk-{index}" for index in range(number - 1)]
        self.lexical_candidates([*preceding_chunks, chunk_id])
        self.upstream_replies[self.mget_path] = {"docs": [
            {**self.passage_doc, "_index": self.generation, "_id": other, "_source": {
                **self.passage_doc["_source"], "doc_id": f"{other}-opinion", "section_id": f"{other}-section",
            }}
            for other in preceding_chunks
        ] + [{**dissent, "_index": self.generation}]}
        start = self.canonical_documents[doc_id].index(passage)
        document = (doc_id, FICTITIOUS_PIPELINE)
        self.page_rows[document] = ((page, start, start + len(passage), "fixture-scheme"),)
        self.document_pages[document] = (1, int(page))
        claim = f'The dissent says “{passage.removesuffix(".")}”'
        stream = sse(payload({"content": f"{claim} [SRC:{number}]."}, finish_reason="stop"))

        fixture_label = f"({facts['section_author']}, J., dissenting)"
        kept_author = "Quillwhistle"
        header_author = "Mosswicket"
        self.opinion_authors[doc_id] = header_author
        named_label = f"({kept_author}, J., dissenting)"
        unnamed_label = "(dissenting opinion)"
        section_form = "dissenting in part"
        for typed_by, section_author, form, label in (
            ("row", kept_author, None, named_label),
            ("row", None, None, unnamed_label),
            ("row", "", None, unnamed_label),
            ("line", kept_author, None, named_label),
            ("line", None, None, unnamed_label),
            ("line", "", None, unnamed_label),
            ("row", kept_author, section_form, f"({kept_author}, J., {section_form})"),
            ("line", None, section_form, f"(opinion {section_form})"),
            ("element", kept_author, section_form, f"(opinion {section_form})"),
        ):
            with self.subTest(typed_by=typed_by, section_author=section_author, form=form):
                self.section_rows = [(section_id, None, typed_by, section_author, form, None, None, None, None)]
                self.completions = [completion(FixtureStream(stream))]
                author_values = (header_author, section_author) if section_author else (header_author,)
                with patch.object(endpoint.chip, "build_chips", wraps=endpoint.chip.build_chips) as build_chips:
                    response = self.request(settings=settings, payload=FULL_TURN, answer_values=author_values)
                emitted = self.read_events(response)

                row = self.assert_answer_row(emitted, "complete")
                expected_citation = rendered.replace(fixture_label, label, 1)
                expected_chip = expected_citation.replace(f"{reporter}, {page}", reporter, 1)
                (chip,) = (data for kind, data in emitted if kind == "passage" and data["chunk_id"] == chunk_id)
                self.assertEqual((chip["number"], chip["citation"]), (number, expected_chip))
                self.assertEqual(chip["writing_label"], label)
                expected_heading = (
                    f"{facts['case_name']} ({courts['courts'][self.opinion_court]['name']} {self.opinion_date.year})"
                    f" | {TIER_LABELS[chip['payload']['authority_tier']]} | Dissenting opinion"
                )
                self.assertEqual(chip["attribution"], expected_heading)
                self.assertIn(f"[SRC:{number}] {expected_heading}", self.legal_request_messages()[-1]["content"].splitlines())
                if form is not None:
                    self.assertNotIn(form, repr(build_chips.call_args.args[2]))
                texts = [data for kind, data in emitted if kind == "text"]
                self.assertEqual("".join(data["text"] for data in texts), f"{claim}.")
                self.assertEqual([
                    placed["text"] for data in texts for sentence in data["sentences"] for placed in sentence["citations"]
                ], [expected_citation])
                self.assert_answer_close(emitted[-1][1], f"{claim} {expected_citation}.")
                self.assertEqual(self.opinion_cursor.execute.await_count, 2)
                self.assertEqual(self.opinion_cursor.execute.await_args_list[1].args[1], ([section_id],))
                self.assertEqual(json.loads(row["gate_report"])["citations"]["pincite_hits"], [
                    {"number": number, "chunk_id": chunk_id, "pincites": {"pinned": 1}},
                ])
                for author in author_values:
                    self.assertNotIn(author, repr(build_chips.call_args.args[2]))
                    self.assertNotIn(author, repr(self.audit_row()))
                    self.assertNotIn(author, self.legal_request_messages()[-1]["content"])

    def test_retrieved_footnote_and_its_concurrence_share_the_writing_label(self) -> None:
        majority, footnote, _, _ = turn_fixture("passages-mget.json")["docs"]
        concurrence = {**majority, "_source": {**majority["_source"], "section_type": "concurrence"}}
        self.lexical_candidates((concurrence["_id"], footnote["_id"]))
        self.upstream_replies[self.mget_path] = {
            "docs": [{**doc, "_index": self.generation} for doc in (concurrence, footnote)],
        }
        author = "Quillwhistle"
        stream = sse(payload({
            "content": "The fictitious opinion discusses its rule [SRC:1]. The footnote explains the rule [SRC:2].",
        }, finish_reason="stop"))
        for form in (None, "concurring in the judgment"):
            with self.subTest(form=form):
                label = f"({author}, J., {form or 'concurring'})"
                self.section_rows = [
                    (concurrence["_source"]["section_id"], None, "line", author, form, None, None, None, None),
                    (footnote["_source"]["section_id"], "2", "markup", None, None, "concurrence", "line", author, form),
                ]
                self.completions = [completion(FixtureStream(stream))]
                emitted = self.read_events(self.request(payload=FULL_TURN, answer_values=(author,)))

                row = self.assert_answer_row(emitted, "complete")
                sources = {data["payload"]["section_type"]: data for kind, data in emitted if kind == "passage"}
                self.assertEqual(sources.keys(), {"concurrence", "footnote"})
                parent, nested = sources["concurrence"], sources["footnote"]
                self.assertEqual(parent["writing_label"], label)
                self.assertEqual(nested["writing_label"], label)
                self.assertEqual(parent["payload"]["case"], nested["payload"]["case"])
                self.assertEqual(parent["payload"]["writing"], nested["payload"]["writing"])
                key = f"concurrence:author:{author}"
                self.assertEqual(parent["payload"]["writing"], f"{key}:form:{form}" if form is not None else key)
                self.assertTrue(parent["bare_citation"].endswith(label))
                self.assertTrue(nested["bare_citation"].endswith(f"{label} [fn 2]"))
                self.assertIn(f"{label} [fn 2] [{nested['number']}]", composed_event_text(emitted[-1][1]))
                expected_heading = (
                    f"{self.opinion_name} ({turn_fixture('courts.json')['courts'][self.opinion_court]['name']} "
                    f"{self.opinion_date.year}) | {TIER_LABELS[nested['payload']['authority_tier']]} | Footnote"
                )
                self.assertEqual(nested["attribution"], expected_heading)
                prompt_lines = self.legal_request_messages()[-1]["content"].splitlines()
                self.assertIn(f"[SRC:{nested['number']}] {expected_heading}", prompt_lines)
                self.assertNotIn(author, "\n".join(prompt_lines))
                if form is not None:
                    self.assertNotIn(form, "\n".join(prompt_lines))
                self.assertIn(f"[SRC:{parent['number']}] {expected_heading.removesuffix('Footnote')}Concurring opinion", prompt_lines)
                self.assertEqual(json.loads(row["gate_report"])["citations"]["sections"], {"concurrence": 1, "footnote": 1})

    def test_legal_headers_use_record_attribution_and_keep_case_names_private(self) -> None:
        reporter, docket = "777 F.4th 901", "No. 99-901"  # Fictitious citations in the stored caption.
        caption = f"Fictitious Stored v. Caption, {reporter}, {docket}"
        source = {**self.passage_doc["_source"], "caption": caption}
        self.passage_doc = {**self.passage_doc, "_source": source}
        name, court_id, year = self.opinion_name, self.opinion_court, self.opinion_date.year
        courts = turn_fixture("courts.json")["courts"]
        court_name = courts[court_id]["name"]
        unknown_court_id = "fictitiouscourt"
        self.assertNotIn(unknown_court_id, courts)

        async def opinion_rows(
            case_name: str | None, court: str, approximate: bool, doc_ids: Sequence[str],
        ) -> Sequence[OpinionRow]:
            return [
                (doc_id, case_name, court, self.opinion_date, approximate, None, "published", [], self.opinion_cluster_id,
                 None, None, None, None)
                for doc_id in doc_ids
            ]

        hit_reprs: list[str] = []

        def render(
            question: str, hits: Sequence[EvidenceHit], context: PromptProvenance, *, version: Instruction, support_level: str,
            prior_messages: Sequence[dict[str, str]], form_request: str | None = None,
        ) -> list[dict[str, str]]:
            hit_reprs.append(repr(hits))
            return legal_messages(
                question, hits, context, version=version, support_level=support_level, prior_messages=prior_messages,
                form_request=form_request,
            )

        for case_name, court, approximate, attribution in (
            (name, court_id, False, f"{name} ({court_name} {year})"),
            (None, court_id, False, f"Case name unavailable ({court_name} {year})"),
            (name, unknown_court_id, False, f"{name} ({year})"),
            (name, court_id, True, f"{name} ({court_name})"),
        ):
            with (
                self.subTest(case_name=case_name, court=court, approximate=approximate),
                patch.object(self, "opinion_rows", new=partial(opinion_rows, case_name, court, approximate)),
                patch.object(endpoint.prompt, "legal_messages", new=render),
            ):
                hit_reprs.clear()
                self.completions = [completion(FixtureStream(self.capture))]
                emitted = self.read_events(self.request(payload=FULL_TURN, answer_values=(name,)))
                for kind, data in emitted:
                    if kind == "passage":
                        if case_name is None:
                            self.assertEqual(data["name"], data["citation"])
                        else:
                            self.assertNotEqual(data["name"], data["citation"])
                row = self.assert_answer_row(emitted, "complete")
                evidence = json.loads(row["evidence"])
                self.assertTrue(evidence)
                user_message = self.legal_request_messages()[-1]["content"]
                evidence_block, _, _ = user_message.rsplit("\n\n", 2)
                self.assertEqual([line for line in evidence_block.splitlines() if line.startswith("[SRC:")], [
                    f"[SRC:{hit['number']}] {attribution} | {TIER_LABELS[hit['authority_tier']]} | "
                    f"{SECTION_LABELS[source['section_type']]}" for hit in evidence
                ])
                for value in (caption, reporter, docket):
                    self.assertNotIn(value, user_message)
                (hit_repr,) = hit_reprs
                self.assertNotIn(name, hit_repr)

    def test_passage_citations_rewrite_captions_and_keep_recorded_attribution(self) -> None:
        treatment = turn_fixture("cluster-treatment.json")
        flagged_cluster = treatment["clusters"]["pattern"]
        treatment_row = next(row for row in treatment["rows"] if row["cluster_id"] == flagged_cluster)
        self.treatment_rows = ((flagged_cluster, treatment_row["state"], treatment_row["signals"]),)
        signal, = treatment_row["signals"]
        citing_name = "Fictitious Quay, Plaintiff-Appellant v. Lantern Works"
        citing_doc = signal["doc_id"]
        self.treatment_opinions[citing_doc] = (
            citing_doc, citing_name, signal["court"], date(signal["year"], 3, 4), False, None, None,
        )

        in_re_chunk, docket_chunk, flagged_chunk = ("fixture-in-re-chunk", "fixture-docket-chunk", "fixture-flagged-chunk")
        decided = self.opinion_date
        records: dict[str, OpinionRow] = {
            in_re_chunk: ("fixture-in-re-opinion", "In Re Mary Lantern, Movant", "ca11", decided, False,
                          None, "published", ["999 F.3d 42"], 99111, None, None, None, None),
            docket_chunk: ("fixture-docket-opinion", "Fictitious Beacon v. Lantern Revisions: 3/4/99", "scotus", decided,
                           False, "99-100", "published", [], 99112, None, None, None, None),
            flagged_chunk: ("fixture-flagged-opinion", "Fictitious Violet Harbor v. Lantern Revisions: 3/4/99", "ca11",
                            decided, False, None, "published", ["999 F.3d 43"], flagged_cluster, None, None, None, None),
        }
        by_doc = {record[0]: record for record in records.values()}

        async def opinion_rows(doc_ids: Sequence[str]) -> Sequence[OpinionRow]:
            return [by_doc[doc_id] for doc_id in doc_ids]

        self.lexical_candidates(tuple(records))
        lexical = self.upstream_replies[self.lexical_path]
        assert isinstance(lexical, dict)
        for hit in lexical["hits"]["hits"]:
            hit["_source"]["court"] = records[hit["_id"]][2]
        self.upstream_replies[self.mget_path] = {"docs": [
            {**self.passage_doc, "_id": chunk_id, "_source": {
                **self.passage_doc["_source"], "doc_id": record[0], "section_id": f"{record[0]}-section",
                "text": f"Fictitious passage from {record[0]}.",
            }}
            for chunk_id, record in records.items()
        ]}
        stream = sse(payload({"content": "The fictitious panel considered the record [SRC:1]."}, finish_reason="stop"))
        self.completions = [completion(FixtureStream(stream))]
        with patch.object(self, "opinion_rows", side_effect=opinion_rows):
            emitted = self.read_events(self.request(payload=FULL_TURN))
        self.assert_answer_row(emitted, "complete")

        parenthetical = f"(overruled in part — see Fictitious Quay, 11th Cir. {signal['year']})"
        expected = {
            in_re_chunk: (f"In re Lantern, 999 F.3d 42 (11th Cir. {decided.year})",
                          f"In re Lantern (11th Cir. {decided.year})", None),
            docket_chunk: (f"Fictitious Beacon v. Lantern, No. 99-100 (U.S. Mar. {decided.day}, {decided.year})",
                           f"Fictitious Beacon ({decided.year})", None),
            flagged_chunk: (f"Fictitious Violet Harbor v. Lantern, 999 F.3d 43 (11th Cir. {decided.year}) {parenthetical}",
                            f"Fictitious Violet Harbor (11th Cir. {decided.year})", parenthetical),
        }
        passages = [data for kind, data in emitted if kind == "passage"]
        self.assertCountEqual([data["chunk_id"] for data in passages], records.keys())
        courts = turn_fixture("courts.json")["courts"]
        prompt_lines = self.legal_request_messages()[-1]["content"].splitlines()
        for passage in passages:
            chunk_id, number = passage["chunk_id"], passage["number"]
            with self.subTest(chunk_id=chunk_id):
                full, name, expected_parenthetical = expected[chunk_id]
                _, recorded, court, *_ = records[chunk_id]
                self.assertEqual(passage["citation"], f"{full} [{number}]")
                self.assertEqual(passage["name"], f"{name} [{number}]")
                self.assertEqual(passage["risk_parenthetical"], expected_parenthetical)
                self.assertEqual(passage["risk_state"], treatment_row["state"] if expected_parenthetical else None)
                source = passage["payload"]
                attribution = (f"{recorded} ({courts[court]['name']} {decided.year}) | "
                               f"{TIER_LABELS[source['authority_tier']]} | {SECTION_LABELS[source['section_type']]}")
                self.assertEqual(passage["attribution"], attribution)
                heading = f"[SRC:{number}] {attribution}"
                if expected_parenthetical:
                    heading += f" | Treatment signal: {treatment_row['state']} {expected_parenthetical}"
                self.assertIn(heading, prompt_lines)

    def test_legal_prompt_numbers_every_passage_in_a_final_set_past_twenty(self) -> None:
        chunk_ids = [f"fixture-numbered-chunk-{index}" for index in range(21)]
        self.lexical_candidates(chunk_ids)
        emitted = self.read_events(self.request(payload={
            **FULL_TURN,
            "overrides": {"stage2_depth": len(chunk_ids), "final_k": len(chunk_ids), "per_document_cap": 0},
        }))
        numbers = list(range(1, len(chunk_ids) + 1))
        self.assertEqual(
            [(hit["number"], hit["chunk_id"]) for kind, hit in emitted if kind == "passage"],
            list(zip(numbers, chunk_ids, strict=True)),
        )

        evidence_block, _, _ = self.legal_request_messages()[-1]["content"].rsplit("\n\n", 2)
        self.assertEqual(
            [line.split()[0] for line in evidence_block.splitlines() if line.startswith("[SRC:")],
            [f"[SRC:{number}]" for number in numbers],
        )
        self.assert_answer_row(emitted, "complete")

    def test_thinking_overrides_reach_the_generator_and_the_turn_row(self) -> None:
        """Send and record the first attempt's thinking controls in its request and its row."""
        budget = 23
        off: Literal["off"] = "off"
        budget_capture = (FIXTURES / "generator-stream.sse").read_bytes()
        for arm, capture, controls, thinking, sent_budget in (
            (budget, budget_capture, {"thinking_token_budget": budget}, True, budget),
            (off, self.capture, {"chat_template_kwargs": {"enable_thinking": False}}, False, None),
        ):
            with self.subTest(arm=arm):
                stream = FixtureStream(capture)
                self.completions = [completion(stream)]
                overrides = {"thinking_budget": arm}
                response = self.request(payload={**FULL_TURN, "overrides": overrides})
                emitted = self.read_events(response)
                self.assertTrue(stream.closed)
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
                body = json.loads(self.engine_requests[-1].content)
                self.assertEqual({
                    key: body[key] for key in ("thinking_token_budget", "chat_template_kwargs") if key in body
                }, controls)
                row = self.assert_answer_row(emitted, "complete")
                expected_hash = baselines.expected_config_hash(None, reranker=False, thinking_budget=arm)
                self.assertEqual(row["retrieval_config_hash"], expected_hash)
                retrieval = next(data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
                self.assertEqual(retrieval["retrieval_config_hash"], expected_hash)
                self.assertEqual(json.loads(row["overrides"]), overrides)
                attempt, = json.loads(row["engine_counters"])
                self.assertEqual((attempt["thinking"], attempt["thinking_budget"]), (thinking, sent_budget))
                self.assertEqual(attempt["reasoning_end_marks"], 0)
                hidden = "".join(
                    choice["delta"].get(key) or ""
                    for item in EventReassembler().feed(capture) if item != DONE_EVENT
                    for choice in json.loads(item)["choices"] for key in REASONING_KEYS
                )
                self.assertEqual(bool(hidden), thinking)
                if hidden:
                    self.assertNotIn(json.dumps(hidden)[1:-1].encode(), response.content)
                for key in REASONING_KEYS:
                    self.assertNotIn(f'"{key}":'.encode(), response.content)

    def test_user_claim_sends_the_release_thinking_off_switch(self) -> None:
        """Send a user's Legal answer with thinking off and no budget at the release config."""

        token = "fixture.session.thinking-off"
        self.frontend_replies[SESSION_ROUTE] = session_reply(token)
        emitted = self.read_events(self.request(
            payload={**FULL_TURN, "session_token": token}, eval_caller=False, private_values=(token,),
        ))

        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
        body = json.loads(self.engine_requests[-1].content)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("thinking_token_budget", body)
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["source"], "user")
        self.assertIsNone(row["overrides"])
        attempt, = json.loads(row["engine_counters"])
        self.assertIs(attempt["thinking"], False)
        self.assertIsNone(attempt["thinking_budget"])

    def test_user_claim_cannot_override_repair_thinking(self) -> None:
        """Only the eval identity may submit overrides."""

        body = {**FULL_TURN, "overrides": {REPAIR_THINKING: "off"}}
        self.assert_refused(self.request(payload=body, eval_caller=False), 403, "eval_only_field", "overrides")
        self.assert_no_turn_work()

    def test_invalid_repair_thinking_refusals_name_the_override_key(self) -> None:
        """Invalid arms and retrieve-only uses name the rejected override."""

        maximum = RESEARCH_CONFIG["max_tokens"]
        assert type(maximum) is int
        private_budget = "Fictitious private repair budget"
        invalid = [
            {**FULL_TURN, "overrides": {REPAIR_THINKING: value}}
            for value in (None, True, 0, maximum + 1, 1.0, "unset", private_budget)
        ]
        invalid.append({**RETRIEVE, "overrides": {REPAIR_THINKING: "off"}})
        for body in invalid:
            with self.subTest(body=body):
                response = self.request(payload=body, private_values=(private_budget,))
                self.assert_refused(response, 400, "override_invalid", REPAIR_THINKING)
                self.assert_no_turn_work()

    def test_user_claim_cannot_override_analysis_repair(self) -> None:
        """Refuse the override before checking the user's session or starting turn work."""
        token = "fixture.session.analysis-repair"
        body = {**FULL_TURN, "session_token": token, "overrides": {ANALYSIS_REPAIR: "on"}}
        response = self.request(payload=body, eval_caller=False, private_values=(token,))
        self.assert_refused(response, 403, "eval_only_field", "overrides")
        self.assertEqual(self.frontend_requests, [])
        self.audit_connect.assert_not_called()
        self.assert_no_turn_work()

    def test_invalid_analysis_repair_refusals_name_the_override_key(self) -> None:
        """Refuse malformed analysis repair arms and either arm on a retrieve-only turn."""
        private_arm = "Fictitious private analysis repair arm"
        invalid = [{**FULL_TURN, "overrides": {ANALYSIS_REPAIR: value}} for value in (None, True, False, 1, private_arm)]
        invalid.extend({**RETRIEVE, "overrides": {ANALYSIS_REPAIR: arm}} for arm in ("off", "on"))
        for body in invalid:
            with self.subTest(body=body):
                response = self.request(payload=body, private_values=(private_arm,))
                self.assert_refused(response, 400, "override_invalid", ANALYSIS_REPAIR)
                self.assertEqual(self.frontend_requests, [])
                self.audit_connect.assert_not_called()
                self.assert_no_turn_work()

    def test_release_unit_refusals_name_the_key_without_echoing_the_value(self) -> None:
        private_unit = "Fictitious private release unit"
        cases = [
            (False, {**FULL_TURN, "overrides": {RELEASE_UNIT: "sentence"}}, 403, "eval_only_field", "overrides"),
            (True, {**FULL_TURN, "overrides": {RELEASE_UNIT: private_unit}}, 400, "override_invalid", RELEASE_UNIT),
        ]
        cases.extend(
            (True, {**RETRIEVE, "overrides": {RELEASE_UNIT: unit}}, 400, "override_invalid", RELEASE_UNIT)
            for unit in RELEASE_UNITS
        )
        for eval_caller, body, status, state, word in cases:
            with self.subTest(body=body):
                response = self.request(payload=body, eval_caller=eval_caller, private_values=(private_unit,))
                self.assert_refused(response, status, state, word)
                self.assertEqual(self.frontend_requests, [])
                self.assert_no_turn_work()

    def test_instruction_refusals_name_the_field_or_key_without_echoing_the_value(self) -> None:
        unregistered = "legal-instruction-fictitious@1"
        valid = {INSTRUCTION: RESEARCH_CONFIG[INSTRUCTION]}
        cases = (
            (False, {**FULL_TURN, "overrides": valid}, 403, "eval_only_field", "overrides"),
            (True, {**FULL_TURN, "overrides": {INSTRUCTION: unregistered}}, 400, "override_invalid", INSTRUCTION),
            (True, {**FULL_TURN, "overrides": {INSTRUCTION: 1}}, 400, "override_invalid", INSTRUCTION),
            (True, {**RETRIEVE, "overrides": valid}, 400, "override_invalid", INSTRUCTION),
        )
        for eval_caller, body, status, state, word in cases:
            with self.subTest(eval_caller=eval_caller, body=body):
                response = self.request(payload=body, eval_caller=eval_caller, private_values=(unregistered,))
                self.assert_refused(response, status, state, word)
                self.assert_no_turn_work()

    def test_sampling_refusals_name_the_key_without_echoing_the_value(self) -> None:
        private_id = "Fictitious private sampling id"
        valid = {SAMPLING: "card-instruct@1"}
        cases = (
            (False, {**FULL_TURN, "overrides": valid}, 403, "eval_only_field", "overrides"),
            (True, {**FULL_TURN, "overrides": {SAMPLING: private_id}}, 400, "override_invalid", SAMPLING),
            (True, {**FULL_TURN, "overrides": {SAMPLING: 1}}, 400, "override_invalid", SAMPLING),
            (True, {**RETRIEVE, "overrides": valid}, 400, "override_invalid", SAMPLING),
        )
        for eval_caller, body, status, state, word in cases:
            with self.subTest(eval_caller=eval_caller, body=body):
                response = self.request(payload=body, eval_caller=eval_caller, private_values=(private_id,))
                self.assert_refused(response, status, state, word)
                self.assert_no_turn_work()

    def test_complete_and_truncated_answers_close_with_the_pinned_corpus_reach(self) -> None:
        labels = list(turn_fixture("courts.json")["lockfiles"])
        self.assertEqual(len(labels), 2)
        rows = ((self.generation, TURN_COLLECTION, self.settings.embed_space, labels, FICTITIOUS_PIPELINE),)
        for finish_reason, end, text in (
            ("stop", "complete", "The fictitious harbor stayed open."),
            ("length", "truncated", "The fictitious harbor stayed open"),
        ):
            with self.subTest(end=end):
                self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason=finish_reason))))]
                emitted = self.read_events(self.request(rows=rows, payload=FULL_TURN))
                sentences = [sentence_payload(text)]
                self.assertEqual([body for kind, body in emitted if kind == "text"], [
                    {"text": text, "sentences": sentences},
                ])
                kind, answer = emitted[-1]
                self.assertEqual((kind, answer["end"]), ("answer", end))
                self.assert_answer_close(answer, text, lockfiles=labels)
                self.assertEqual(answer["sentences"], sentences)

    def test_closing_sentence_follows_the_route_then_the_message_wording(self) -> None:
        broad = "List every fictitious harbor case."
        narrow = "What did the fictitious harbor board decide?"
        text = "The fictitious harbor stayed open."
        cases: tuple[tuple[plan.PlanIntent | None, str, bool, Literal["scope", "every_instance"] | None], ...] = (
            (None, narrow, False, None),
            (None, broad, True, "every_instance"),
            ("lookup", broad, True, "every_instance"),
            ("existence", narrow, False, "scope"),
            ("existence", broad, True, "scope"),
        )
        for route, message, every_instance, choice in cases:
            with (
                self.subTest(route=route, every_instance=every_instance),
                patch.object(endpoint.reach, "asks_for_every_instance", wraps=endpoint.reach.asks_for_every_instance) as read,
            ):
                body = {**FULL_TURN, "message": message, "history": _user_history((broad,))}
                if route is not None:
                    body["overrides"] = {"query_plan": "on"}
                    self.plan_reply = httpx.Response(200, json=planner_completion(intent=route))
                self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop"))))]
                emitted = self.read_events(self.request(payload=body, numbered_legs=route is not None))
                read.assert_called_once_with(message)
                retrieval, = (
                    item["retrieval"] for kind, item in emitted if kind == "phase" and item["stage"] == "retrieve"
                )
                provenance = retrieval["provenance"]
                self.assertEqual(provenance["route"], route)
                self.assertIs(provenance["support"]["question"]["every_instance"], every_instance)
                self.assertIs(json.loads(self.turn_row()["provenance"])["support"]["question"]["every_instance"], every_instance)
                kind, answer = emitted[-1]
                self.assertEqual((kind, answer["end"]), ("answer", "complete"))
                self.assert_answer_close(answer, text, support_level=retrieval["support_level"], closing_sentence=choice)

    def test_uncited_answer_omits_corpus_notes_at_ok_and_thin_support(self) -> None:
        text = "The fictitious harbor stayed open."
        for support in ("ok", "thin"):
            with self.subTest(support=support):
                settings = self.settings
                if support == "thin":
                    majority, *_ = turn_fixture("passages-mget.json")["docs"]
                    self.lexical_candidates((majority["_id"],))
                    settings = replace(settings, courts_circuit=("ca8",))
                self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop"))))]
                emitted = self.read_events(self.request(payload=FULL_TURN, settings=settings))
                row = self.assert_answer_row(emitted, "complete")
                answer = emitted[-1][1]
                self.assertEqual(row["support_level"], support)
                self.assertEqual(answer["sentences"], [sentence_payload(text)])
                self.assertEqual(answer["parts"], [])
                self.assert_hold_shown_count(answer, json.loads(row["gate_report"])["hold"])

    def test_cited_and_exempt_answers_keep_the_corpus_notes(self) -> None:
        plain = "The fictitious harbor stayed open."
        every_instance = "List every fictitious harbor case."
        corpus = self.searched_fixture_corpus((self.lockfile,))
        searched = (
            f"Searched: {' and '.join(corpus.court_names)}, "
            f"case law as of {notice.render_case_law_date(corpus.case_law_date)}."
        )
        bound = "This answer is built from the top-ranked passages and is not a complete list."
        footer = (
            f"Quotes and pincites verified against GIDEON's corpus text ({self.lockfile}). "
            "GIDEON does not check whether a source supports the proposition it is cited for, "
            "whether a passage states the court's holding, or whether contrary authority exists. "
            "Treatment signals come from explicit negative language in GIDEON's own corpus and detect nothing else — "
            "not point-specific overruling, statutory abrogation, implicit overruling, or anything decided after the snapshot. "
            "GIDEON is not a citator. Validate every authority in Westlaw or Lexis before filing or client reliance."
        )
        for route, message, cited, ending in (
            (None, MESSAGE, True, ""),
            (None, every_instance, False, " A case missing from this answer is not evidence that no such case exists."),
            ("existence", every_instance, False, " Not finding a holding here is not evidence that none exists."),
        ):
            with self.subTest(route=route, cited=cited):
                body = {**FULL_TURN, "message": message}
                if route is not None:
                    body["overrides"] = {"query_plan": "on"}
                    self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
                draft = f"{REPAIR_SUPPORTED} [SRC:1]." if cited else plain
                self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
                emitted = self.read_events(self.request(payload=body, numbered_legs=route is not None))
                row = self.assert_answer_row(emitted, "complete")
                answer = emitted[-1][1]
                self.assertEqual(row["support_level"], "ok")
                self.assertEqual(json.loads(row["provenance"])["route"], route)
                (span,) = answer["sentences"]
                self.assertEqual(span["shown"], "sentence")
                self.assertIs(bool(span["citations"]), cited)
                self.assertEqual(answer["parts"], [
                    {"kind": "reach", "text": f"{searched} {bound}{ending}"},
                    {"kind": "footer", "text": footer},
                ])
                self.assert_hold_shown_count(answer, json.loads(row["gate_report"])["hold"])

    def test_uncited_answer_keeps_the_cut_short_and_removal_parts(self) -> None:
        text = "The fictitious harbor stayed open."
        draft = f"{text} {UNSUPPORTED_CHARGE}"
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="length"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(UNSUPPORTED_CHARGE,)))
        row = self.assert_answer_row(emitted, "truncated")
        answer = emitted[-1][1]
        shown, removed = answer["sentences"]
        self.assertEqual(shown, sentence_payload(text))
        self.assertEqual((removed["shown"], removed["citations"]), ("removed", []))
        self.assertEqual(answer["parts"], [
            {"kind": "cut_short", "text": "This answer reached Legal's length limit and was cut short. "
             "A narrower question may get a complete answer."},
            {"kind": "removals", "text": "Legal removed one of its own sentences because it gave a date or number "
             "without pointing to a passage it found.", "reasons": [{"reason": "figure_without_passage", "count": 1}]},
        ])
        self.assert_hold_shown_count(answer, json.loads(row["gate_report"])["hold"])

    def test_uncited_answer_keeps_the_refusal_after_a_trip_at_resolution(self) -> None:
        text = "The fictitious harbor stayed open."
        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        self.completions = [completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop"))))]
        # An untagged answer first releases at finish. Trip its final screen after that release.
        with patch.object(AnswerMechanics, "_screen", autospec=True, side_effect=(None, trip)) as screen:
            emitted = self.read_events(self.request(payload=FULL_TURN))
        row = self.assert_answer_row(emitted, "tripped")
        answer = emitted[-1][1]
        self.assertEqual(screen.call_count, 2)
        self.assertEqual(answer["sentences"], [sentence_payload(text)])
        self.assertEqual(answer["parts"], [{"kind": "refusal", "text": guardrail.REFUSAL_BY_FAMILY[trip.family]}])
        self.assert_hold_shown_count(answer, json.loads(row["gate_report"])["hold"])

    def test_retrieve_only_records_every_instance_from_the_message(self) -> None:
        message = "How many fictitious harbor decisions addressed the notice rule?"
        with patch.object(
            endpoint.reach, "asks_for_every_instance", wraps=endpoint.reach.asks_for_every_instance,
        ) as read:
            response = self.request(payload={**RETRIEVE, "message": message})
        read.assert_called_once_with(message)
        self.assertEqual(response.status_code, 200)
        provenance = response.json()["provenance"]
        self.assertIs(provenance["support"]["question"]["every_instance"], True)
        self.assertEqual(json.loads(self.turn_row()["provenance"])["support"], provenance["support"])
        self.assertEqual(self.engine_requests, [])

    def test_length_with_visible_text_writes_one_truncated_row(self) -> None:
        unfinished = "[SRC:"
        text = f"The fictitious harbor stayed open. {unfinished}"
        stream = FixtureStream(sse(payload({"content": text}, finish_reason="length")))
        self.completions = [completion(stream)]
        emitted = self.read_events(self.request(payload=FULL_TURN))
        self.assertEqual([body["text"] for kind, body in emitted if kind == "text"], [text])
        self.assert_answer_close(emitted[-1][1], text)
        report = json.loads(self.assert_answer_row(emitted, "truncated")["gate_report"])
        self.assertEqual(report["tag_resolution"], {"tags": 0, "resolved": 0, "unresolved": 0, "malformed": 0})
        self.assertEqual(report["entries"], [])
        self.assertTrue(stream.closed)
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])

    def test_failed_or_malformed_generator_listings_are_json_refusals(self) -> None:
        cases: tuple[tuple[str, object], ...] = (
            ("unreachable", httpx.ConnectError("Fictitious generator connection failure")),
            ("non-200", httpx.Response(503, json=self.generator_listing)),
            ("not JSON", httpx.Response(200, content=b"Fictitious HTML")),
            ("non-JSON constant", httpx.Response(200, content=b'{"data":[],"fixture":NaN}')),
            ("nonobject", []),
            ("no data", {}),
            ("nonlist data", {"data": {}}),
            ("nonobject entry", {"data": [None]}),
            ("missing id", {"data": [{"root": "example/fixture-model"}]}),
            ("nonstring id", {"data": [{"id": 1}]}),
        )
        for label, listing in cases:
            with self.subTest(label=label), patch.object(self, "listing_reply", listing):
                response = self.request(payload={"message": MESSAGE})
                self.assert_refused(response, 503, "generator_unavailable", "generate", pinned=True)
                self.assert_failed_row("generator_unavailable", "generate")
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE])

    def test_generator_listing_without_one_supported_repository_is_a_json_refusal(self) -> None:
        entry = self.generator_listing["data"][0]
        lock = load_models_lock(MODELS_LOCK_PATH).lock
        assert lock is not None
        trial = generator_pin(lock.profile("1x32v-120d"))
        self.assertNotIn(trial.repo, generator.GENERATOR_SAMPLING)
        cases = (
            ("unlisted served name", [{**entry, "id": "fixture-unlisted-model"}]),
            ("duplicate served name", [entry, entry]),
            ("no repository", [{"id": self.settings.engine_model}]),
            ("nonstring repository", [{**entry, "root": []}]),
            ("outside release", [{**entry, "root": "example/fixture-model"}]),
        )
        for label, entries in cases:
            with self.subTest(label=label), patch.object(self, "listing_reply", {"data": entries}):
                response = self.request(payload={"message": MESSAGE})
                self.assert_refused(response, 503, "generator_outside_release", "generate", pinned=True)
                self.assert_failed_row("generator_outside_release", "generate")
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE])

        trial_entry = {**entry, "id": trial.serve.served_name, "root": trial.repo}
        with patch.object(self, "listing_reply", {"data": [trial_entry]}):
            settings = replace(self.settings, engine_model=trial.serve.served_name)
            response = self.request(settings=settings, payload={"message": MESSAGE})
            self.assert_refused(response, 503, "generator_outside_release", "generate", pinned=True)
            self.assert_failed_row("generator_outside_release", "generate")
            self.assertEqual(self.engine_paths(), [MODELS_ROUTE])

    def test_generator_without_the_selected_sampling_set_is_outside_the_release(self) -> None:
        set_id = "card-instruct@1"
        repository = self.generator_listing["data"][0]["root"]
        entry = generator.GENERATOR_SAMPLING[repository]
        sets = dict(entry.sets)
        del sets[set_id]
        entries = {**generator.GENERATOR_SAMPLING, repository: replace(entry, sets=sets)}
        with patch.object(generator, "GENERATOR_SAMPLING", entries):
            response = self.request(payload={**FULL_TURN, "overrides": {SAMPLING: set_id}})
        self.assert_refused(response, 503, "generator_outside_release", "generate", pinned=True)
        self.assert_failed_row("generator_outside_release", "generate")
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE])

    def assert_hold_shown_count(self, answer: Mapping[str, Any], hold: Mapping[str, Any]) -> None:
        shown = [span for span in answer["sentences"] if span["shown"] == "sentence"]
        removed = hold["sentences"]["removed"] + sum(hold["lean"]["removed"].values())
        self.assertEqual(sum(hold["kinds"].values()) - removed, len(shown))
        self.assertEqual(hold["source_claims_shown"], sum(bool(span["citations"]) for span in shown))

    def full_date_parenthetical(self) -> str:
        return f"(11th Cir. Mar. {self.opinion_date.day}, {self.opinion_date.year})"

    def assert_first_hit_report(
        self, row: dict[str, Any], *, short: int = 0, badges: dict[str, int] | None = None,
        footnotes_unnumbered: int = 0, docket_form: int = 0, pincite_cause: PinciteCause = "no_reporter",
        unpinciteable_lines: int = 0, detail_tally: dict[str, int] | None = None,
    ) -> None:
        first, *_ = json.loads(row["evidence"])
        count = 1 + short
        quote_check = next(check for check in CHECKS if check.id == "quote_verbatim")
        detail_check = next(check for check in CHECKS if check.id == "details")
        link_check = next(check for check in CHECKS if check.id == "web_link")
        self.assertEqual(json.loads(row["gate_report"]), {
            "citation_format": CITATION_FORMAT,
            "quote_rule": QUOTE_RULE,
            "pincite_rule": PINCITE_RULE,
            "quotes": dict.fromkeys(quote_check.tally_words, 0),
            "nested": {"names": 0, "name_sentences": 0},
            "details": dict.fromkeys(detail_check.tally_words, 0) | (detail_tally or {}),
            "links": dict.fromkeys(link_check.tally_words, 0),
            "tag_resolution": {"tags": count, "resolved": count, "unresolved": 0, "malformed": 0},
            "bare_markers": {"count": 0, "entries": [], "entries_truncated": False},
            "citations": {
                "full": 1, "short": short, "sections": {self.passage_doc["_source"]["section_type"]: count},
                "bare_markers_removed": 0,
                "separator_runs": {"punctuation": 0, "word": 0},
                "badges": badges or {}, "risk": {}, "footnotes_unnumbered": footnotes_unnumbered, "docket_form": docket_form,
                "pincites": {pincite_cause: count}, "pincite_basis": {"passage": count},
                "unpinciteable_lines": unpinciteable_lines,
                "pincite_hits": [{"number": first["number"], "chunk_id": first["chunk_id"], "pincites": {pincite_cause: count}}],
            },
            "entries": [
                {"ordinal": ordinal, "number": first["number"], "chunk_id": first["chunk_id"], "reason": None, "risk": None}
                for ordinal in range(1, count + 1)
            ],
            "entries_truncated": False,
            "sentence_rule": SENTENCE_RULE,
            "kind_rule": KIND_RULE,
            "freeform_rule": freeform.FREEFORM_RULE,
            "link_rule": links.LINK_RULE,
            "detail_rule": details.DETAIL_RULE,
            "equivalence_list": details.EQUIVALENCE_LIST,
            "hold": {
                "release_unit": RESEARCH_CONFIG["release_unit"],
                ANALYSIS_REPAIR: RESEARCH_CONFIG[ANALYSIS_REPAIR],
                PARAPHRASE_PINCITE: RESEARCH_CONFIG[PARAPHRASE_PINCITE],
                "lean_rule": lean.LEAN_RULE,
                "lean": {key: dict.fromkeys(lean.LEAN_SHAPES, 0) for key in ("read", "removed")},
                "heading_rule": HEADING_RULE,
                "headings": {"shown": 0, "dropped": 0, "removed": 0},
                "paragraphs_released": 1, "sentences_checked": 1, "source_claims": 1, "source_claims_shown": 1,
                "kinds": {"source_claim": 1, "user_fact": 0, "analysis": 0},
                "sentences": {"held": 0, "repaired": 0, "removed": 0},
                "checks": expected_hold_checks(),
                "entries": [], "entries_truncated": False,
            },
            "repair": None,
        })

    def assert_stream_failure(
        self, emitted: list[tuple[str, dict[str, Any]]], state: str, *, word: str | None = "generate",
    ) -> dict[str, Any]:
        kind, body = emitted[-1]
        self.assertEqual(kind, "failure")
        self.assertEqual(set(body), {"error"})
        self.assertEqual((body["error"]["code"], body["error"]["param"]), (state, word))
        self.assertEqual([kind for kind, _ in emitted if kind in {"answer", "failure"}], ["failure"])
        line, = self.turn_logs
        self.assertIn(f"state={state} word={word or '-'} generation={self.generation}", line.getMessage())
        self.assertIsNone(line.exc_info)
        self.assertEqual(self.trips, [])
        return self.assert_failed_row(state, word, sent_count=sum(kind == "passage" for kind, _ in emitted))

    def assert_trip(
        self, emitted: list[tuple[str, dict[str, Any]]], expected: guardrail.Trip, *,
        statutes: notice.StatuteFacts | None = None,
    ) -> dict[str, Any]:
        self.assertEqual([kind for kind, _ in emitted if kind in {"answer", "failure"}], ["answer"])
        *releases, refusal_release = (body for kind, body in emitted if kind == "text")
        self.assertEqual(refusal_release["sentences"], [])
        refusal = guardrail.refusal_for(expected.family)
        text = "".join(composed_event_text(body) for body in releases)
        text = text.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE)
        checked = any(span["shown"] == "sentence" for body in releases for span in body["sentences"])
        support, = (body["retrieval"]["support_level"] for kind, body in emitted if kind == "phase" and body["stage"] == "retrieve")
        kind, answer = emitted[-1]
        self.assertEqual(kind, "answer")
        self.assertEqual((answer["end"], answer["family"]), ("tripped", expected.family))
        prefix = "".join(body["text"] for body in releases)
        self.assertEqual(answer["text"], prefix.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE))
        self.assert_answer_close(answer, text, checked_text=checked, support_level=support, refusal=refusal, statutes=statutes)
        self.assertEqual(self.trips, [guardrail.TripRow(LEGAL_BRANCH, expected.family, expected.pattern_id, guardrail.EVAL_SOURCE, CHAT_ID)])
        return self.assert_answer_row(emitted, "tripped")

    def quote_repair_events(
        self, draft: str, rewrite: str, *, private_values: tuple[str, ...] = (),
    ) -> list[tuple[str, dict[str, Any]]]:
        stream = FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))
        self.completions = [completion(stream), repair_response(rewrite)]
        return self.read_events(self.request(payload=FULL_TURN, private_values=private_values))

    def test_a_passed_quotation_loses_its_bare_marker_on_the_wire(self) -> None:
        marker_number = 7
        self.completions = [completion(FixtureStream(QUOTED_MARKER_STREAM.read_bytes()))]
        response = self.request(payload=FULL_TURN)
        emitted = self.read_events(response)
        self.assertNotIn(f"[{marker_number}]".encode(), response.content)

        passage = self.passage_doc["_source"]["text"].removesuffix(".")
        shown = f"The keeper wrote “{passage}” {self.opinion_name} {self.full_date_parenthetical()} [1]."
        self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [shown])
        kind, terminal = emitted[-1]
        self.assertEqual((kind, terminal["end"]), ("answer", "complete"))
        self.assert_answer_close(terminal, shown)
        report = json.loads(self.assert_answer_row(emitted, "complete")["gate_report"])
        self.assertEqual(report["bare_markers"], {
            "count": 1,
            "entries": [{"ordinal": 1, "number": marker_number, "chunk_id": None}],
            "entries_truncated": False,
        })
        self.assertEqual(report["citations"]["bare_markers_removed"], 1)

    def test_typed_separators_stay_on_the_wire_and_are_counted_in_the_row(self) -> None:
        claim = "The fictitious harbor stayed open"
        draft = f"{claim} [SRC:1], [SRC:1] and [SRC:1]."
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN))

        clean = f"{claim}, and."
        full = f"{self.opinion_name} {self.full_date_parenthetical()}"
        short = self.opinion_name.partition(" v. ")[0]
        sentences = [sentence_payload(clean, "source_claim", citations=(
            placed_citation(full, len(claim)),
            placed_citation(short, len(f"{claim},"), form="short", full_bare_text=full),
            placed_citation(short, len(f"{claim}, and"), form="short", full_bare_text=full),
        ))]
        self.assertEqual([data for kind, data in emitted if kind == "text"], [{"text": clean, "sentences": sentences}])
        row = self.assert_answer_row(emitted, "complete")
        terminal = emitted[-1][1]
        self.assertEqual((terminal["text"], terminal["sentences"]), (clean, sentences))
        self.assert_answer_close(terminal, f"{claim} {full} [1], {short} [1] and {short} [1].")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["citations"]["separator_runs"], {"punctuation": 1, "word": 1})

    def test_failed_quotation_is_held_and_then_repaired_or_removed_without_leaking(self) -> None:
        sentinel = "The fictitious copper albatross swallowed the register"
        passage = self.passage_doc["_source"]["text"].removesuffix(".")
        held = f"The keeper wrote “{sentinel}” [SRC:1]."
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. {held}"
        shown = f"{REPAIR_SUPPORTED} {self.opinion_name} {self.full_date_parenthetical()} [1]. "
        short_name = self.opinion_name.partition(" v. ")[0]
        position = {"paragraph": 1, "sentence": 2}

        for case, end, rewrite, replacement in (
            ("supported", "repaired", f"The keeper wrote “{passage}” [SRC:1].", f"The keeper wrote “{passage}” {short_name} [1]."),
            ("empty", "removed", "", notice.REMOVAL_NOTICE),
            ("still unsupported", "removed", held, notice.REMOVAL_NOTICE),
            ("marks dropped", "removed", held.replace("“", "").replace("”", ""), notice.REMOVAL_NOTICE),
        ):
            with self.subTest(rewrite=case):
                emitted = self.quote_repair_events(draft, rewrite, private_values=(sentinel,))
                self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [shown + notice.VERIFYING_PLACEHOLDER])
                self.assertEqual([body for kind, body in emitted if kind == "phase" and body["stage"] == "repair"], [
                    {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE},
                ])
                self.assert_answer_close(emitted[-1][1], shown + replacement)
                row = self.assert_answer_row(emitted, "complete")
                hit, *_ = json.loads(row["evidence"])
                report = json.loads(row["gate_report"])
                counts = {"held": 1, "repaired": int(end == "repaired"), "removed": int(end == "removed")}
                self.assertEqual(report["hold"]["sentences"], counts)
                self.assertEqual(report["hold"]["checks"]["quote_verbatim"], counts)
                self.assertEqual(report["hold"]["entries"], [{
                    "position": position, "check": "quote_verbatim", "reason": "not_in_passage", "quotation": 1,
                    "tag_numbers": [hit["number"]], "chunk_ids": [hit["chunk_id"]], "end": end,
                }])
                self.assertEqual({word: count for word, count in report["quotes"].items() if count}, {"read": 1, "not_in_passage": 1})
                if end == "removed":
                    self.assertEqual(json.loads(row["misses"]), [{
                        "kind": "sentence_removed", "position": position, "check": "quote_verbatim", "reason": "not_in_passage",
                        "chunk_ids": [hit["chunk_id"]], "stage2_scores": [hit["stage2_score"]],
                    }])
                else:
                    self.assertIsNone(row["misses"])
                for record in (row, self.audit_row()):
                    self.assertNotIn(sentinel, repr(record))

    def test_second_quotation_names_only_its_hit_and_a_malformed_tag_takes_miss_precedence(self) -> None:
        majority, _, dissent, _ = turn_fixture("passages-mget.json")["docs"]
        chunk_ids = (majority["_id"], dissent["_id"])
        self.lexical_candidates(chunk_ids)
        self.upstream_replies[self.mget_path] = {"docs": [{**doc, "_index": self.generation} for doc in (majority, dissent)]}
        first_quote = majority["_source"]["text"].removesuffix(".")
        wrong_quote = "the imaginary jetty crumbled at dusk"
        shown = f"{REPAIR_SUPPORTED} {self.opinion_name} {self.full_date_parenthetical()} [1]. "
        position = {"paragraph": 1, "sentence": 2}
        counts = {"held": 1, "repaired": 0, "removed": 1}

        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                extra_tag = "[SRC:?]" if malformed else ""
                draft = (
                    f"{REPAIR_SUPPORTED} [SRC:1]. The keeper wrote “{first_quote}” [SRC:1]{extra_tag} "
                    f"and “{wrong_quote}” [SRC:2]."
                )
                emitted = self.quote_repair_events(draft, "", private_values=(wrong_quote,))
                self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [shown + notice.VERIFYING_PLACEHOLDER])
                self.assert_answer_close(emitted[-1][1], shown + notice.REMOVAL_NOTICE, support_level="thin")
                row = self.assert_answer_row(emitted, "complete")
                first, second = json.loads(row["evidence"])
                self.assertEqual((first["chunk_id"], second["chunk_id"]), chunk_ids)
                report = json.loads(row["gate_report"])
                quote_entry = {
                    "position": position, "check": "quote_verbatim", "reason": "not_in_passage", "quotation": 2,
                    "tag_numbers": [second["number"]], "chunk_ids": [second["chunk_id"]], "end": "removed",
                }
                tag_entry = {
                    "position": position, "check": "tag_resolution", "reason": "malformed", "quotation": None,
                    "tag_numbers": [first["number"], second["number"]], "chunk_ids": list(chunk_ids), "end": "removed",
                }
                self.assertEqual(report["hold"]["entries"], [tag_entry, quote_entry] if malformed else [quote_entry])
                self.assertEqual(report["hold"]["checks"], {
                    **expected_hold_checks(held=int(malformed), removed=int(malformed)), "quote_verbatim": counts,
                })
                self.assertEqual(report["hold"]["sentences"], counts)
                self.assertEqual(
                    {word: count for word, count in report["quotes"].items() if count},
                    {"read": 2, "passed": 1, "not_in_passage": 1},
                )
                primary = tag_entry if malformed else quote_entry
                self.assertEqual(json.loads(row["misses"]), [{
                    "kind": "sentence_removed", "position": position, "check": primary["check"], "reason": primary["reason"],
                    "chunk_ids": primary["chunk_ids"],
                    "stage2_scores": [hit["stage2_score"] for hit in ((first, second) if malformed else (second,))],
                }])
                self.assertEqual(self.audit_row()["detail"]["gate_counts"], {
                    "citation_format": CITATION_FORMAT, "tags": 3 + int(malformed), "resolved": 3,
                    "unresolved": 0, "malformed": int(malformed), **counts,
                })

    def test_a_tag_inside_quotation_marks_is_held_then_rendered_after_the_closing_mark(self) -> None:
        passage = self.passage_doc["_source"]["text"].removesuffix(".")
        first_word, rest = passage.split(" ", 1)
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. The keeper wrote “{first_word} [SRC:1] {rest}”."
        emitted = self.quote_repair_events(draft, f"The keeper wrote “{passage}” [SRC:1].")
        shown = f"{REPAIR_SUPPORTED} {self.opinion_name} {self.full_date_parenthetical()} [1]. "
        short_name = self.opinion_name.partition(" v. ")[0]
        self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [shown + notice.VERIFYING_PLACEHOLDER])
        self.assert_answer_close(emitted[-1][1], f"{shown}The keeper wrote “{passage}” {short_name} [1].")
        row = self.assert_answer_row(emitted, "complete")
        hit, *_ = json.loads(row["evidence"])
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["entries"], [{
            "position": {"paragraph": 1, "sentence": 2}, "check": "quote_verbatim", "reason": "tag_in_quotation",
            "quotation": 1, "tag_numbers": [hit["number"]], "chunk_ids": [hit["chunk_id"]], "end": "repaired",
        }])
        self.assertEqual({word: count for word, count in report["quotes"].items() if count}, {"read": 1, "tag_in_quotation": 1})
        self.assertIsNone(row["misses"])

    def test_mark_in_held_text_changes_only_the_answer_attempt_count(self) -> None:
        results = []
        for mark, expected_count in (("", 0), ("</think>", 1)):
            with self.subTest(mark=mark):
                text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?{mark}]."
                stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(f"{REPAIR_REWRITE} [SRC:1].")]
                emitted = self.read_events(self.request(payload=FULL_TURN, private_values=("</think>", REPAIR_HELD)))
                row = self.assert_answer_row(emitted, "complete")
                answer_attempt, repair_attempt = json.loads(row["engine_counters"])
                self.assertEqual(answer_attempt["call"], "answer")
                self.assertEqual(answer_attempt.pop("reasoning_end_marks"), expected_count)
                self.assertEqual(repair_attempt["call"], "repair")
                self.assertIsNone(repair_attempt["reasoning_end_marks"])

                for kind, body in emitted:
                    if kind == "phase" and body["stage"] == "retrieve":
                        del body["retrieval"]["timings_ms"]
                    elif kind == "answer":
                        del body["timings_ms"]
                results.append((emitted, row["outcome"], row["gate_report"], answer_attempt, repair_attempt))

        unmarked, marked = results
        self.assertEqual(marked, unmarked)

    def test_plan_answer_and_repair_set_engine_priority_by_caller_kind(self) -> None:
        # Enable planning for both callers through the fixture's release config.
        self.enterContext(patch("gideon.turn.config.RETRIEVAL_CONFIG", {**RETRIEVAL_CONFIG, "query_plan": "on"}))
        token = "fixture.session.priority"
        self.frontend_replies[SESSION_ROUTE] = session_reply(token)
        text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]."

        for source in guardrail.SOURCE_VOCABULARY:
            with self.subTest(source=source):
                eval_caller = source == guardrail.EVAL_SOURCE
                turn = dict(FULL_TURN)
                if not eval_caller:
                    turn["session_token"] = token
                stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(f"{REPAIR_REWRITE} [SRC:1].")]

                emitted = self.read_events(self.request(payload=turn, eval_caller=eval_caller, private_values=(token,)))

                self.assertEqual(self.assert_answer_row(emitted, "complete")["source"], source)
                self.assertEqual(self.engine_paths(), [
                    COMPLETIONS_ROUTE, MODELS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE,
                ])
                plan_request, _, answer_request, repair_request = self.engine_requests
                self.assertTrue(is_plan_request(plan_request))
                for stage, request, streamed in (
                    ("plan", plan_request, False), ("answer", answer_request, True), ("repair", repair_request, False),
                ):
                    with self.subTest(stage=stage):
                        body = json.loads(request.content)
                        self.assertIs(body["stream"], streamed)
                        if eval_caller:
                            self.assertEqual(body["priority"], EVAL_PRIORITY)
                        else:
                            self.assertNotIn("priority", body)

    def test_eval_instruction_reaches_the_answer_retry_repair_passages_and_recorded_turn(self) -> None:
        budget = 73
        held = f" {REPAIR_HELD} [SRC:?]."
        draft = f"{REPAIR_SUPPORTED} [SRC:1].{held}"
        truncated = (FIXTURES / "generator-truncated.sse").read_bytes()

        def run(version: Instruction, *, explicit: bool) -> tuple[str, list[bytes], list[str]]:
            overrides: dict[str, object] = {research.THINKING_BUDGET: budget}
            if explicit:
                overrides[INSTRUCTION] = version.id
            self.completions = [
                completion(FixtureStream(truncated)),
                completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))),
                repair_response(f"{REPAIR_REWRITE} [SRC:1]."),
            ]
            emitted = self.read_events(self.request(payload={**FULL_TURN, "overrides": overrides}))
            row = self.assert_answer_row(emitted, "complete")
            self.assertEqual(row["source"], "eval")
            self.assertEqual(json.loads(row["overrides"]), overrides)
            config = effective_config(reranker=False)
            assert not isinstance(config, OverrideRefusal)
            self.assertEqual(row["retrieval_config_hash"], turn_hash(config, {**RESEARCH_CONFIG, **overrides}))

            self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE])
            bodies = [request.content for request in self.engine_requests[1:]]
            answer, retry, rewrite = (json.loads(body) for body in bodies)
            self.assertEqual(answer["thinking_token_budget"], budget)
            self.assertEqual(retry["chat_template_kwargs"], {"enable_thinking": False})
            self.assertFalse(rewrite["stream"])
            retrieval, = (data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
            hits = [self.prompt_hit(hit, self.passage_doc["_source"]) for hit in json.loads(row["evidence"])]
            self.assertTrue(hits)
            headings = [data["attribution"] for kind, data in emitted if kind == "passage"]
            blocks = [version.evidence_label]
            for hit, heading in zip(hits, headings, strict=True):
                court_year = version.court_year.format(court_year=f"{hit.court} {hit.year}")
                self.assertEqual(heading, version.heading.format(
                    name=f"{hit.case_name}{court_year}", tier=version.tier_labels[hit.authority_tier],
                    section=version.section_labels[hit.section_type],
                ))
                blocks.append(f"[SRC:{hit.number}] {heading}\n{hit.text}")
            blocks.extend((
                "\n".join((
                    version.provenance_label,
                    version.scope_line.format(lockfiles=", ".join(retrieval["generation"]["lockfiles"])),
                    version.plan_lines["off"],
                )),
                f"{version.question_label}\n{MESSAGE}",
            ))
            messages = [
                {"role": "system", "content": "\n\n".join(version.system_parts)},
                {"role": "user", "content": "\n\n".join(blocks)},
            ]
            self.assertEqual(answer["messages"], messages)
            self.assertEqual(retry["messages"], messages)
            entry = version.repair_entry.format(position=1, text=held)
            reason = version.repair_reason_lines["tag_resolution", "malformed"]
            self.assertEqual(rewrite["messages"], [
                *messages,
                {"role": "assistant", "content": draft},
                {"role": "user", "content": f"{version.repair_instruction}\n\n{entry}\n{reason}"},
            ])
            return row["retrieval_config_hash"], bodies, headings

        baseline = run(RELEASE, explicit=False)
        self.assertEqual(run(RELEASE, explicit=True), baseline)
        incumbent_hash, incumbent_bodies, incumbent_headings = run(LEGAL_INSTRUCTION_3, explicit=True)
        self.assertNotEqual(incumbent_hash, baseline[0])
        self.assertEqual(incumbent_headings, baseline[2])
        for body, incumbent in zip(baseline[1], incumbent_bodies, strict=True):
            system = json.loads(body)["messages"][0]["content"]
            prior = json.loads(incumbent)["messages"][0]["content"]
            self.assertIn(CANNOT_TELL_INSTRUCTION, system)
            self.assertNotIn(CANNOT_TELL_INSTRUCTION, prior)
            self.assertEqual(system.replace(f"{CANNOT_TELL_INSTRUCTION}\n\n", "", 1), prior)

        with fictitious_instruction() as version:
            version_hash, bodies, headings = run(version, explicit=True)
        self.assertNotEqual(version_hash, baseline[0])
        for body, original in zip(bodies, baseline[1], strict=True):
            self.assertNotEqual(body, original)
        for heading, original_heading in zip(headings, baseline[2], strict=True):
            self.assertNotEqual(heading, original_heading)

    def test_eval_sampling_set_reaches_both_calls_and_the_recorded_turn(self) -> None:
        set_id = "card-instruct@1"
        overrides = {SAMPLING: set_id}
        text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]."
        self.completions = [
            completion(FixtureStream(sse(payload({"content": text}, finish_reason="stop")))),
            repair_response(f"{REPAIR_REWRITE} [SRC:1]."),
        ]
        emitted = self.read_events(self.request(payload={**FULL_TURN, "overrides": overrides}))

        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE])
        _, answer, rewrite = self.engine_requests
        repository = self.generator_listing["data"][0]["root"]
        fields = generator.GENERATOR_SAMPLING[repository].sets[set_id]
        for request, streamed in ((answer, True), (rewrite, False)):
            with self.subTest(streamed=streamed):
                body = json.loads(request.content)
                self.assertIs(body["stream"], streamed)
                self.assertEqual({key: body[key] for key in fields}, fields)

        config = effective_config(reranker=False)
        assert not isinstance(config, OverrideRefusal)
        expected_hash = turn_hash(config, {**RESEARCH_CONFIG, **overrides})
        self.assertNotEqual(expected_hash, turn_hash(config))
        retrieval = next(data["retrieval"] for kind, data in emitted if kind == "phase" and data["stage"] == "retrieve")
        self.assertEqual(retrieval["retrieval_config_hash"], expected_hash)
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["source"], "eval")
        self.assertEqual(row["retrieval_config_hash"], expected_hash)
        self.assertEqual(json.loads(row["overrides"]), overrides)

    def test_repair_splices_the_terminal_answer_and_records_the_eval_thinking_arm(self) -> None:
        """The repair preserves both sides of the placeholder and contributes to M5."""

        suffix = "The fictitious log describes the filing."
        text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]. {suffix}"
        stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
        reply = repair_response(f"{REPAIR_REWRITE} [SRC:1].")
        repair_delay_seconds = 60
        clock_owner = self

        class DelayedReply(FixtureStream):
            """Advance the fixture clock while the repair response is being read."""

            async def __aiter__(self) -> AsyncIterator[bytes]:
                for _ in range(repair_delay_seconds):
                    next(clock_owner.clock)
                yield self.body

        repair_stream = DelayedReply(reply.content)
        self.completions = [completion(stream), completion(repair_stream, content_type="application/json")]
        budget = 23
        overrides = {REPAIR_THINKING: budget}
        emitted = self.read_events(self.request(
            payload={**FULL_TURN, "overrides": overrides}, scrape=True,
            private_values=(REPAIR_HELD,), answer_values=(REPAIR_REWRITE,),
        ))

        full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        full_cite = f"{full_bare} [1]"
        short_name, _, _ = self.opinion_name.partition(" v. ")
        supported = f"{REPAIR_SUPPORTED}. "
        supported_span = sentence_payload(supported, "source_claim", citations=(placed_citation(full_bare, len(REPAIR_SUPPORTED)),))
        placeholder = notice.VERIFYING_PLACEHOLDER + " "
        released = supported + placeholder + suffix
        released_spans = [
            supported_span,
            sentence_payload(placeholder, "source_claim", "placeholder", offset=len(supported)),
            sentence_payload(suffix, offset=len(supported + placeholder)),
        ]
        self.assertEqual(
            [(kind, body) for kind, body in emitted[:-1] if kind == "text" or body.get("stage") == "repair"],
            [("text", {"text": released, "sentences": released_spans}), ("phase", {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE})],
        )
        short_cite = f"{short_name} [1]"
        rewritten = f"{REPAIR_REWRITE}. "
        self.assert_answer_close(
            emitted[-1][1], f"{REPAIR_SUPPORTED} {full_cite}. {REPAIR_REWRITE} {short_cite}. {suffix}",
        )
        self.assertEqual(emitted[-1][1]["sentences"], [
            supported_span,
            sentence_payload(rewritten, "source_claim", offset=len(supported), citations=(
                placed_citation(short_name, len(supported + REPAIR_REWRITE), form="short", full_bare_text=full_bare),
            )),
            sentence_payload(suffix, offset=len(supported + rewritten)),
        ])
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE])
        _, answer_request, repair_request = self.engine_requests
        answer_body = json.loads(answer_request.content)
        repair_body = json.loads(repair_request.content)
        self.assertEqual(answer_body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("thinking_token_budget", answer_body)
        self.assertEqual((repair_body["stream"], repair_body["thinking_token_budget"]), (False, budget))
        self.assertEqual(repair_body["max_tokens"], repair.REPAIR_MAX_TOKENS + budget)
        self.assertNotIn("chat_template_kwargs", repair_body)
        self.assertTrue(repair_stream.closed)

        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["source"], "eval")
        self.assertEqual(json.loads(row["overrides"]), overrides)
        self.assertIsNone(row["misses"])
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1, repaired=1))
        self.assertEqual([entry["end"] for entry in report["hold"]["entries"]], ["repaired"])
        self.assertEqual(report["repair"], {
            "thinking_arm": budget, "sent": 1, "outcome": "complete",
            "tag_resolution": {"tags": 1, "resolved": 1, "unresolved": 0, "malformed": 0},
            "bare_markers": 0,
        })
        self.assertEqual((report["citations"]["full"], report["citations"]["short"]), (1, 1))
        answer_attempt, repair_attempt = json.loads(row["engine_counters"])
        self.assertEqual(answer_attempt["call"], "answer")
        self.assertEqual(answer_attempt["reasoning_end_marks"], 0)
        envelope = reply.json()
        self.assertEqual(repair_attempt, {
            "call": "repair", "thinking": True, "thinking_budget": budget,
            "finish_reason": envelope["choices"][0]["finish_reason"],
            "prompt_tokens": envelope["usage"]["prompt_tokens"],
            "completion_tokens": envelope["usage"]["completion_tokens"],
            "reasoning_tokens": envelope["usage"]["completion_tokens_details"]["reasoning_tokens"],
            "reasoning_end_marks": None,
        })
        timings = json.loads(row["timings_ms"])
        self.assertGreaterEqual(timings["repair"], repair_delay_seconds * 1000)
        self.assertGreaterEqual(timings["total"], timings["retrieval"] + timings["generation"] + timings["repair"])
        self.assert_turn_metrics(row, (
            (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))
        audit = self.audit_row()
        for sentence in (REPAIR_HELD, REPAIR_REWRITE):
            self.assertNotIn(sentence, repr(audit))

    def test_citation_evidence_receives_final_hits_with_their_canonical_spans(self) -> None:
        extractor = Mock(return_value=CaseCiteExtraction((), ()))
        self.case_extractor = extractor
        self.completions = [completion(FixtureStream(self.capture))]
        with patch.object(objects, "read_citation_evidence", wraps=objects.read_citation_evidence) as read_citations:
            emitted = self.read_events(self.request(payload=FULL_TURN))

        read_citations.assert_awaited_once()
        assert read_citations.await_args is not None
        self.assertIs(read_citations.await_args.kwargs["extractor"], extractor)
        hits = read_citations.await_args.kwargs["hits"]
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual([(hit.number, hit.chunk_id, hit.doc_id) for hit in hits], [
            (hit["number"], hit["chunk_id"], hit["doc_id"]) for hit in json.loads(row["evidence"])
        ])
        texts = []
        for hit in hits:
            span = hit.span
            assert span is not None
            self.assertEqual((span.chunk_id, span.doc_id), (hit.chunk_id, hit.doc_id))
            text = self.canonical_documents[span.doc_id][span.char_start:span.char_end]
            self.assertEqual(span.text, text)
            texts.append(text)
        self.assertEqual(extractor.call_args_list, [call(FULL_TURN["message"]), *(call(text) for text in texts)])

    def test_citation_read_refusals_are_json_before_generation(self) -> None:
        reporter = "999 F.3d 73919"
        question = f"Does the fictitious lantern rule cite {reporter}?"
        clock = Mock(return_value=0.0)

        def expire(_: str) -> tuple[FoundCitation, ...]:
            clock.return_value = objects.EXTRACTION_TIMEOUT_SECONDS
            return ()

        cases: tuple[tuple[str, int, CitationFinder | None], ...] = (
            ("extraction_unavailable", 503, None),
            ("retrieval_timeout", 504, expire),
            ("extraction_failed", 500, Mock(side_effect=ValueError(reporter))),
        )
        for state, status, finder in cases:
            with (
                self.subTest(state=state),
                patch.object(objects, "load_case_adapter", return_value=None),
                patch.object(objects, "monotonic", clock),
            ):
                clock.return_value = 0.0
                self.citation_finder = finder
                response = self.request(payload={**FULL_TURN, "message": question}, private_values=(reporter,))

                self.assert_refused(response, status, state, "citations", pinned=True)
                self.assertEqual(self.engine_paths(), [])
                row = self.assert_failed_row(state, "citations")
                self.assertIsNone(row["gate_report"])
                timings = json.loads(row["timings_ms"])
                self.assertGreater(timings["canonical"], 0)
                self.assertGreater(timings["citations"], 0)
                self.assertNotIn(reporter, repr(self.audit_row()))

    def test_typed_reporter_cite_is_held_and_repaired_or_removed(self) -> None:
        reporter = "999 F.3d 73919"
        held = f"The fictitious lantern rule cites {reporter}."
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. {held}"
        full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
        shown = f"{REPAIR_SUPPORTED} {full_cite}. "
        position = {"paragraph": 1, "sentence": 2}
        self.citation_finder = _reporter_finder(reporter)

        for end, rewrite in (("repaired", "The fictitious lantern rule applies."), ("removed", held)):
            with self.subTest(end=end), patch.object(repair, "repair_answer", wraps=repair.repair_answer) as repair_attempt:
                stream = FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(rewrite)]
                emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(reporter, held)))

                self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [
                    shown + notice.VERIFYING_PLACEHOLDER,
                ])
                phases = [body for kind, body in emitted if kind == "phase" and body["stage"] == "repair"]
                self.assertEqual(phases, [{"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE}])
                replacement = rewrite if end == "repaired" else notice.REMOVAL_NOTICE
                self.assert_answer_close(emitted[-1][1], shown + replacement)
                self.assertTrue(stream.closed)

                row = self.assert_answer_row(emitted, "complete")
                self.assertGreater(json.loads(row["timings_ms"])["citations"], 0)
                report = json.loads(row["gate_report"])
                self.assertEqual(report["freeform_rule"], freeform.FREEFORM_RULE)
                counts = {"held": 1, "repaired": int(end == "repaired"), "removed": int(end == "removed")}
                self.assertEqual(report["hold"]["checks"], {**expected_hold_checks(), "free_citation": counts})
                self.assertEqual(report["hold"]["sentences"], counts)
                entry = {"position": position, "check": "free_citation", "reason": "reporter_cite", "chunk_ids": []}
                self.assertEqual(report["hold"]["entries"], [{**entry, "quotation": None, "tag_numbers": [], "end": end}])
                if end == "repaired":
                    self.assertIsNone(row["misses"])
                else:
                    self.assertEqual(json.loads(row["misses"]), [
                        {**entry, "kind": "sentence_removed", "stage2_scores": []},
                    ])

                repair_attempt.assert_awaited_once()
                assert repair_attempt.await_args is not None
                paragraph_hold = repair_attempt.await_args.args[-1]
                (pending,) = paragraph_hold.held_sentences
                self.assertEqual(pending.sentence.text.strip(), held)
                for record in (pending, pending.sentence, pending.reading, paragraph_hold.report, row, self.audit_row()):
                    self.assertNotIn(reporter, repr(record))

    def test_web_address_is_held_and_repaired_or_removed(self) -> None:
        address = "https://lantern.invalid/record"
        held = f"Read {address}."
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. {held}"
        full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
        shown = f"{REPAIR_SUPPORTED} {full_cite}. "
        position = {"paragraph": 1, "sentence": 2}
        for end, rewrite in (("repaired", "The fictitious record is available."), ("removed", held)):
            with self.subTest(end=end):
                stream = FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(rewrite)]
                emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(address,)))
                self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [
                    shown + notice.VERIFYING_PLACEHOLDER,
                ])
                self.assertEqual([body for kind, body in emitted if kind == "phase" and body["stage"] == "repair"], [
                    {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE},
                ])
                answer = emitted[-1][1]
                repaired = end == "repaired"
                self.assert_answer_close(answer, shown + (rewrite if repaired else notice.REMOVAL_NOTICE))
                self.assertEqual(answer["sentences"][-1]["reason"], None if repaired else "web_address_written")
                self.assertEqual([part for part in answer["parts"] if part["kind"] == "removals"], [] if repaired else [{
                    "kind": "removals", "reasons": [{"reason": "web_address_written", "count": 1}],
                    "text": "Legal removed one of its own sentences because it gave a web address that is not in your question or in a passage it quoted.",
                }])
                self.assertTrue(stream.closed)

                row = self.assert_answer_row(emitted, "complete")
                report = json.loads(row["gate_report"])
                self.assertEqual(report["link_rule"], links.LINK_RULE)
                self.assertEqual(report["links"], {"read": 1, "quoted": 0, "user_held": 0, "held": 1})
                counts = {"held": 1, "repaired": int(repaired), "removed": int(not repaired)}
                self.assertEqual(report["hold"]["checks"], {**expected_hold_checks(), "web_link": counts})
                self.assertEqual(report["hold"]["sentences"], counts)
                entry = {"position": position, "check": "web_link", "reason": "address", "chunk_ids": []}
                self.assertEqual(report["hold"]["entries"], [{**entry, "quotation": None, "tag_numbers": [], "end": end}])
                if repaired:
                    self.assertIsNone(row["misses"])
                else:
                    self.assertEqual(json.loads(row["misses"]), [{**entry, "kind": "sentence_removed", "stage2_scores": []}])
                for record in (emitted, row, self.audit_row()):
                    self.assertNotIn(address, repr(record))

    def test_unsupported_figures_are_repaired_or_removed_and_recorded_without_the_figures(self) -> None:
        for reason, subject, source, equivalent, sentinel, removed_figure in (
            ("number", "The fictitious clerk waited", "fourteen days", "14 days", "87349 days", "61928 days"),
            ("date", "The fictitious permit was filed on", "April 23, 2083", "2083-04-23", "November 26, 2085", "February 19, 2087"),
            ("time", "The fictitious beacon went dark at", "21:05", "9:05 p.m.", "03:47", "18:58"),
            ("amount", "The fictitious lighthouse cost", "$1,500,000", "$1.5 million", "$87349.61", "$61928.74"),
        ):
            with self.subTest(reason=reason):
                self.set_first_passage_text(f"{subject} {source}.")
                supported = f"{subject} {equivalent}"
                held = f"{subject} {sentinel} [SRC:1]."
                removed = f"{subject} {removed_figure} [SRC:1]."
                repaired = f"{subject} {source}"
                draft = f"{supported} [SRC:1]. {held} {removed}"
                stream = FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(f"{repaired} [SRC:1].", removed)]
                private_values: tuple[str, ...] = (sentinel, removed_figure)
                if reason == "number":
                    private_values += (sentinel.split()[0], removed_figure.split()[0])
                with patch.object(repair, "repair_answer", wraps=repair.repair_answer) as repair_attempt:
                    emitted = self.read_events(self.request(payload=FULL_TURN, private_values=private_values))

                full = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
                short, _, _ = self.opinion_name.partition(" v. ")
                shown = f"{supported} {full}. "
                self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [
                    f"{shown}{notice.VERIFYING_PLACEHOLDER} {notice.VERIFYING_PLACEHOLDER}",
                ])
                self.assertEqual([body for kind, body in emitted if kind == "phase" and body["stage"] == "repair"], [
                    {"stage": "repair", "sent": 2, "line": REPAIR_TWO_LINE},
                ])
                self.assert_answer_close(emitted[-1][1], f"{shown}{repaired} {short} [1]. {notice.REMOVAL_NOTICE}")
                self.assertTrue(stream.closed)

                row = self.assert_answer_row(emitted, "complete")
                report = json.loads(row["gate_report"])
                self.assertEqual((report["detail_rule"], report["equivalence_list"]), (details.DETAIL_RULE, details.EQUIVALENCE_LIST))
                detail_check = next(check for check in CHECKS if check.id == "details")
                self.assertEqual(report["details"], dict.fromkeys(detail_check.tally_words, 0) | {
                    "read": 3, "matched": 1, f"unmatched_{reason}": 2, f"sentences_{reason}": 2,
                })
                counts = {"held": 2, "repaired": 1, "removed": 1}
                self.assertEqual(report["hold"]["checks"], {**expected_hold_checks(), "details": counts})
                self.assertEqual(report["hold"]["sentences"], counts)
                self.assertEqual(report["repair"]["sent"], 2)
                first_hit, *_ = json.loads(row["evidence"])
                entry = {"check": "details", "reason": reason, "chunk_ids": [first_hit["chunk_id"]]}
                self.assertEqual(report["hold"]["entries"], [
                    {**entry, "position": {"paragraph": 1, "sentence": number}, "quotation": None, "tag_numbers": [1], "end": end}
                    for number, end in ((2, "repaired"), (3, "removed"))
                ])
                self.assertEqual(json.loads(row["misses"]), [{
                    **entry, "kind": "sentence_removed", "position": {"paragraph": 1, "sentence": 3},
                    "stage2_scores": [first_hit["stage2_score"]],
                }])

                repair_attempt.assert_awaited_once()
                assert repair_attempt.await_args is not None
                paragraph_hold = repair_attempt.await_args.args[-1]
                self.assertEqual([pending.sentence.text.strip() for pending in paragraph_hold.held_sentences], [held, removed])
                for record in (paragraph_hold.held_sentences, paragraph_hold.report, row, self.audit_row()):
                    for figure in private_values:
                        self.assertNotIn(figure, repr(record))

    def test_a_figure_beside_the_wrong_tag_and_a_converted_figure_are_held(self) -> None:
        majority, _, dissent, _ = turn_fixture("passages-mget.json")["docs"]
        self.set_first_passage_text("The fictitious wait lasted fourteen days. The fictitious duty lasted ten years.")
        self.lexical_candidates((majority["_id"], dissent["_id"]))
        self.upstream_replies[self.mget_path] = {"docs": [
            {**self.passage_doc, "_index": self.generation}, {**dissent, "_index": self.generation},
        ]}
        wait = "The fictitious wait lasted 14 days"
        duty = "The fictitious duty lasted 120 months [SRC:1]."
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. {wait} [SRC:2]. {duty}"
        self.completions = [
            completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))),
            repair_response(f"{wait} [SRC:1].", duty),
        ]

        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=("120 months",), answer_values=("14 days",)))

        full = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
        short = self.opinion_name.partition(" v. ")[0]
        shown = f"{REPAIR_SUPPORTED} {full}. "
        self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [
            f"{shown}{notice.VERIFYING_PLACEHOLDER} {notice.VERIFYING_PLACEHOLDER}",
        ])
        self.assert_answer_close(emitted[-1][1], f"{shown}{wait} {short} [1]. {notice.REMOVAL_NOTICE}", support_level="thin")
        row = self.assert_answer_row(emitted, "complete")
        first, second = json.loads(row["evidence"])
        self.assertEqual((first["chunk_id"], second["chunk_id"]), (majority["_id"], dissent["_id"]))
        report = json.loads(row["gate_report"])
        self.assertEqual(report["details"]["unmatched_number"], 2)
        self.assertEqual(report["hold"]["entries"], [
            {
                "position": {"paragraph": 1, "sentence": sentence}, "check": "details", "reason": "number",
                "quotation": None, "tag_numbers": [hit["number"]], "chunk_ids": [hit["chunk_id"]], "end": end,
            }
            for sentence, hit, end in ((2, second, "repaired"), (3, first, "removed"))
        ])

    def test_the_whole_report_counts_names_and_number_words_without_holding_the_sentence(self) -> None:
        name = "Sorrel Cinder"
        claim = f"The fictitious clerk saw {name} with three lanterns"
        draft = f"{claim} [SRC:1]."
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]

        emitted = self.read_events(self.request(payload=FULL_TURN, answer_values=(name, "three lanterns")))

        shown = f"{claim} {self.opinion_name} {self.full_date_parenthetical()} [1]."
        self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [shown])
        self.assert_answer_close(emitted[-1][1], shown)
        row = self.assert_answer_row(emitted, "complete")
        self.assertIsNone(row["misses"])
        self.assert_first_hit_report(row, detail_tally={
            "names_read": 1, "names_unmatched": 1, "sentences_unmatched_name": 1,
            "number_words_read": 1, "number_words_passages_lack": 1, "number_words_all_sources_lack": 1,
        })
        self.assertNotIn(name, repr(self.audit_row()))

    def test_nested_caption_is_held_and_repaired_and_the_lone_name_is_tallied(self) -> None:
        caption, reporter = "Lantern v. Quay", "999 F.3d 248"
        passage = f"The fictitious opinion cites {caption}, {reporter} (6th Cir. 2097)."
        source = self.passage_doc["_source"]
        doc_id = source["doc_id"]
        self.canonical_passages[doc_id, source["section_id"]] = passage
        document = self.canonical_documents[doc_id] + "\n\n" + passage
        self.canonical_documents[doc_id] = document
        self.canonical_hashes[doc_id] = self.store_canonical(document)

        def read_cases(text: str) -> CaseCiteExtraction:
            if text != passage:
                return CaseCiteExtraction((), ())
            start = text.index(reporter)
            end = start + len(reporter)
            return CaseCiteExtraction(
                ((ExactObject("case_cite", start, end, reporter), reporter),),
                ((text.index(caption), end),),
            )

        self.case_extractor = read_cases
        lone = "Lantern confirmed the point."
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. The reason follows {caption} [SRC:1]. {lone}"
        rewrite = "The passage confirms the point"
        self.completions = [
            completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop")))),
            repair_response(f"{rewrite} [SRC:1]."),
        ]

        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(caption, reporter), answer_values=(lone,)))

        full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
        supported = f"{REPAIR_SUPPORTED} {full_cite}. "
        self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [
            f"{supported}{notice.VERIFYING_PLACEHOLDER} {lone}",
        ])
        short, _, _ = self.opinion_name.partition(" v. ")
        self.assert_answer_close(emitted[-1][1], f"{supported}{rewrite} {short} [1]. {lone}")
        row = self.assert_answer_row(emitted, "complete")
        self.assertIsNone(row["misses"])
        report = json.loads(row["gate_report"])
        self.assertEqual(report["nested"], {"names": 1, "name_sentences": 1})
        self.assertEqual(report["hold"]["checks"], {
            **expected_hold_checks(), "nested_citation": {"held": 1, "repaired": 1, "removed": 0},
        })
        first_hit, *_ = json.loads(row["evidence"])
        self.assertEqual(report["hold"]["entries"], [{
            "position": {"paragraph": 1, "sentence": 2}, "check": "nested_citation", "reason": "nested_case",
            "quotation": None, "tag_numbers": [1], "chunk_ids": [first_hit["chunk_id"]], "end": "repaired",
        }])

    def test_source_claim_rewrite_needs_a_resolved_tag(self) -> None:
        """A source claim with an empty, untagged, or failed rewrite is removed."""

        text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]."
        full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
        shown = f"{REPAIR_SUPPORTED} {full_cite}. "
        for rewrite, malformed in ((f"{REPAIR_REWRITE} [SRC:?].", 1), (REPAIR_REWRITE + ".", 0), ("", 0)):
            with self.subTest(rewrite=rewrite):
                stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(rewrite)]
                emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(REPAIR_HELD, REPAIR_REWRITE)))
                self.assertEqual(
                    [composed_event_text(body) for kind, body in emitted if kind == "text"],
                    [shown + notice.VERIFYING_PLACEHOLDER],
                )
                self.assert_answer_close(emitted[-1][1], shown + notice.REMOVAL_NOTICE)
                row = self.assert_answer_row(emitted, "complete")
                report = json.loads(row["gate_report"])
                self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1, removed=1))
                self.assertEqual(report["repair"], {
                    "thinking_arm": RESEARCH_CONFIG[REPAIR_THINKING], "sent": 1, "outcome": "complete",
                    "tag_resolution": {"tags": malformed, "resolved": 0, "unresolved": 0, "malformed": malformed},
                    "bare_markers": 0,
                })
                miss, = json.loads(row["misses"])
                self.assertEqual((miss["kind"], miss["reason"]), ("sentence_removed", "malformed"))

    def test_untagged_user_fact_answer_releases_the_repair_or_removal_at_resolution(self) -> None:
        figure = "14 days"
        question = f"I waited {figure}."
        opening = "The fictitious clerk left a note.\n\n"
        held = f"I waited {figure} and paid $719."
        full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        full_cite = f"{full_bare} [1]"
        tagged = "The ledger records the delay"
        cases: tuple[tuple[str, str | None, Literal["analysis", "source_claim", "user_fact"]], ...] = (
            (question, question, "user_fact"),
            ("That might explain the delay.", "That might explain the delay.", "analysis"),
            (f"{tagged} [SRC:1].", f"{tagged} {full_cite}.", "source_claim"),
            ("The charge was $695.", None, "user_fact"),
            (f"{tagged} [SRC:98].", None, "user_fact"),
            ("", None, "user_fact"),
            (" \t ", None, "user_fact"),
        )
        for rewrite, rendered, kind in cases:
            with self.subTest(rewrite=rewrite):
                stream = FixtureStream(sse(payload({"content": opening + held}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(rewrite)]
                emitted = self.read_events(self.request(payload={"message": question}, private_values=(held,)))
                shown = rendered if rendered is not None else notice.REMOVAL_NOTICE
                clean = f"{tagged}." if kind == "source_claim" else shown
                citations = (placed_citation(full_bare, len(tagged)),) if kind == "source_claim" else ()
                reason: notice.RemovalReason | None = "detail_not_in_question" if rendered is None else None
                span = sentence_payload(clean, kind, "sentence" if rendered is not None else "removed", citations=citations, reason=reason)
                details = [[question.index(figure), question.index(figure) + len(figure)]] if rendered == question else []
                span["details"] = details
                opening_span = sentence_payload(opening)
                self.assertEqual(
                    [(name, body) for name, body in emitted if name == "text" or body.get("stage") == "repair"],
                    [
                        ("phase", {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE}),
                        ("text", {"text": opening, "sentences": [opening_span]}),
                        ("text", {"text": clean, "sentences": [span]}),
                    ],
                )
                answer = emitted[-1][1]
                self.assert_answer_close(answer, opening + shown)
                terminal_span = sentence_payload(
                    clean, kind, "sentence" if rendered is not None else "removed", offset=len(opening), reason=reason,
                    citations=tuple({**cite, "offset": cite["offset"] + len(opening)} for cite in citations),
                )
                terminal_span["details"] = [[start + len(opening), end + len(opening)] for start, end in details]
                self.assertEqual(answer["sentences"], [opening_span, terminal_span])
                row = self.assert_answer_row(emitted, "complete")
                report = json.loads(row["gate_report"])
                removed = rendered is None
                self.assertEqual(report["hold"]["checks"]["user_fact"], {
                    "held": 1, "repaired": int(not removed), "removed": int(removed),
                })
                self.assertEqual(report["repair"]["outcome"], "complete")
                (entry,) = report["hold"]["entries"]
                self.assertEqual(entry["end"], "removed" if removed else "repaired")

    def test_eval_sentence_arm_releases_inside_a_paragraph_and_records_the_unit(self) -> None:
        first = f"{REPAIR_SUPPORTED}."
        opening = f"{REPAIR_SUPPORTED} [SRC:1].\n"
        sentence = "The fictitious ledger describes the record. "
        tail = sentence * (guardrail.LAG_CHARS // len(sentence) + 1)
        stream = FixtureStream(
            sse(payload({"content": opening + tail}))
            + sse(payload({"content": "The record was filed [SRC:1]."}, finish_reason="stop")),
        )
        self.completions = [completion(stream)]
        overrides = {RELEASE_UNIT: "sentence"}
        emitted = self.read_events(self.request(payload={**FULL_TURN, "overrides": overrides}))
        releases = [body for kind, body in emitted if kind == "text"]
        self.assertGreater(len(releases), 1)
        self.assertEqual(releases[0]["text"], first + "\n")
        self.assertEqual(releases[0]["sentences"][0]["citations"][0]["form"], "full")
        self.assertEqual("".join(body["text"] for body in releases), emitted[-1][1]["text"])
        self.assertEqual("".join(composed_event_text(body) for body in releases), composed_event_text(emitted[-1][1]))
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["source"], "eval")
        self.assertEqual(json.loads(row["overrides"]), overrides)
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"][RELEASE_UNIT], "sentence")
        self.assertEqual(report["hold"]["paragraphs_released"], 1)
        config = effective_config(reranker=False)
        assert not isinstance(config, OverrideRefusal)
        self.assertEqual(row["retrieval_config_hash"], turn_hash(config, {**RESEARCH_CONFIG, **overrides}))

    def test_eval_sentence_arm_trip_inside_the_first_paragraph_records_the_removal_it_shows(self) -> None:
        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        stream = FixtureStream(
            sse(payload({"content": f"{REPAIR_HELD} [SRC:?].\n{REPAIR_SUPPORTED} [SRC:1].\n" + OPEN_TEXT * 2}))
            + sse(payload({"content": DEADLINE_TEXT}, finish_reason="stop")),
        )
        self.completions = [completion(stream)]
        emitted = self.read_events(self.request(
            payload={**FULL_TURN, "overrides": {RELEASE_UNIT: "sentence"}}, private_values=(REPAIR_HELD, DEADLINE_TEXT),
        ))
        row = self.assert_trip(emitted, trip)
        first = next(body for kind, body in emitted if kind == "text")
        self.assertEqual([span["shown"] for span in first["sentences"]][:2], ["placeholder", "sentence"])
        self.assertEqual([span["shown"] for span in emitted[-1][1]["sentences"]][:2], ["removed", "sentence"])
        report = json.loads(row["gate_report"])["hold"]
        self.assertEqual(report["paragraphs_released"], 0)
        (entry,) = report["entries"]
        self.assertEqual(entry["end"], "removed")

    def test_eval_analysis_repair_holds_a_break_and_records_the_rewrite(self) -> None:
        """Send the repair phase before releasing an untagged answer held for an analysis-rule break."""
        rewrite = f"{REPAIR_REWRITE}."
        stream = FixtureStream(sse(payload({"content": UNSUPPORTED_CHARGE}, finish_reason="stop")))
        self.completions = [completion(stream), repair_response(rewrite)]
        overrides = {ANALYSIS_REPAIR: "on"}
        emitted = self.read_events(self.request(
            payload={**FULL_TURN, "overrides": overrides}, private_values=(UNSUPPORTED_CHARGE,), answer_values=(rewrite,),
        ))

        self.assertEqual(
            [(kind, body) for kind, body in emitted if kind == "text" or body.get("stage") == "repair"],
            [
                ("phase", {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE}),
                ("text", {"text": rewrite, "sentences": [sentence_payload(rewrite)]}),
            ],
        )
        self.assert_answer_close(emitted[-1][1], rewrite)
        row = self.assert_answer_row(emitted, "complete")
        self.assertEqual(row["source"], "eval")
        self.assertEqual(json.loads(row["overrides"]), overrides)
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"][ANALYSIS_REPAIR], "on")
        self.assertEqual(report["hold"]["checks"], {
            **expected_hold_checks(), "analysis_rule": {"held": 1, "repaired": 1, "removed": 0},
        })

    def test_passing_rewrite_releases_the_whole_answer_when_nothing_was_shown(self) -> None:
        """A passing rewrite opens the latch and the released text includes the splice."""

        preface = "Here is the fictitious harbor record."
        text = f"{preface} {REPAIR_HELD} [SRC:?]."
        stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
        self.completions = [completion(stream), repair_response(f"{REPAIR_REWRITE} [SRC:1].")]
        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(REPAIR_HELD,)))
        full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        full_cite = f"{full_bare} [1]"
        rewritten = f" {REPAIR_REWRITE}."
        shown = preface + rewritten
        spans = [sentence_payload(preface), sentence_payload(rewritten, "source_claim", offset=len(preface), citations=(
            placed_citation(full_bare, len(shown) - 1),
        ))]
        self.assertEqual(
            [(kind, body) for kind, body in emitted[:-1] if kind == "text" or body.get("stage") == "repair"],
            [("phase", {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE}), ("text", {"text": shown, "sentences": spans})],
        )
        self.assert_answer_close(emitted[-1][1], f"{preface} {REPAIR_REWRITE} {full_cite}.")
        report = json.loads(self.assert_answer_row(emitted, "complete")["gate_report"])
        self.assertEqual(report["hold"]["paragraphs_released"], 1)
        self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1, repaired=1))

    def test_failed_repair_call_completes_with_every_held_sentence_removed(self) -> None:
        """Transport, deadline, and reply failures leave the supported text in place."""

        other = "The fictitious board inspected the northern quay"
        text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]. {other} [SRC:?]."
        for outcome, status in (("unavailable", 503), ("timed_out", 200), ("invalid", 200)):
            with self.subTest(outcome=outcome):
                answer_stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
                repair_stream = WaitingStream(b'{"choices":') if outcome == "timed_out" else FixtureStream(b'{"choices":')
                self.completions = [
                    completion(answer_stream), completion(repair_stream, status=status, content_type="application/json"),
                ]
                timeout = patch.object(repair, "REPAIR_TIMEOUT_SECONDS", 0) if outcome == "timed_out" else nullcontext()
                with timeout:
                    emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(REPAIR_HELD, other)))
                self.assertTrue(repair_stream.closed)
                self.assertIn(("phase", {"stage": "repair", "sent": 2, "line": REPAIR_TWO_LINE}), emitted)
                shown, = [composed_event_text(body) for kind, body in emitted if kind == "text"]
                full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
                self.assertEqual(shown, f"{REPAIR_SUPPORTED} {full_cite}. " + " ".join([notice.VERIFYING_PLACEHOLDER] * 2))
                self.assert_answer_close(
                    emitted[-1][1], shown.replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE),
                )
                row = self.assert_answer_row(emitted, "complete")
                report = json.loads(row["gate_report"])
                self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=2, removed=2))
                self.assertEqual(report["repair"], {
                    "thinking_arm": RESEARCH_CONFIG[REPAIR_THINKING], "sent": 2, "outcome": outcome,
                    "tag_resolution": {"tags": 0, "resolved": 0, "unresolved": 0, "malformed": 0},
                    "bare_markers": 0,
                })
                self.assertEqual([entry["end"] for entry in report["hold"]["entries"]], ["removed", "removed"])
                self.assertEqual([miss["kind"] for miss in json.loads(row["misses"])], ["sentence_removed"] * 2)

    def test_repair_trip_refuses_after_any_released_text_and_records_its_family(self) -> None:
        """A repair trip appends the refusal after any released text."""

        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        refusal = guardrail.refusal_for(trip.family)
        for has_support in (False, True):
            with self.subTest(has_support=has_support):
                opening = f"{REPAIR_SUPPORTED} [SRC:1]. " if has_support else ""
                text = f"{opening}{REPAIR_HELD} [SRC:?]."
                stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
                self.completions = [completion(stream), repair_response(DEADLINE_TEXT + " [SRC:1]")]
                emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(REPAIR_HELD, DEADLINE_TEXT)))
                expected = [("phase", {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE})]
                terminal_spans = []
                if has_support:
                    full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
                    supported = f"{REPAIR_SUPPORTED}. "
                    supported_span = sentence_payload(supported, "source_claim", citations=(
                        placed_citation(full_bare, len(REPAIR_SUPPORTED)),
                    ))
                    expected.insert(0, ("text", {
                        "text": supported + notice.VERIFYING_PLACEHOLDER,
                        "sentences": [
                            supported_span,
                            sentence_payload(notice.VERIFYING_PLACEHOLDER, "source_claim", "placeholder", offset=len(supported)),
                        ],
                    }))
                    terminal_spans = [
                        supported_span, sentence_payload(
                            notice.REMOVAL_NOTICE, "source_claim", "removed", offset=len(supported), reason="source_not_found",
                        ),
                    ]
                expected.append(("text", {
                    "text": (guardrail.REFUSAL_SEPARATOR if has_support else "") + refusal, "sentences": [],
                }))
                self.assertEqual(
                    [(kind, body) for kind, body in emitted[:-1] if kind == "text" or body.get("stage") == "repair"],
                    expected,
                )
                row = self.assert_trip(emitted, trip)
                self.assertEqual(emitted[-1][1]["sentences"], terminal_spans)
                report = json.loads(row["gate_report"])
                self.assertEqual(report["repair"]["outcome"], "tripped")
                self.assertEqual(report["hold"]["paragraphs_released"], int(has_support))
                self.assert_hold_shown_count(emitted[-1][1], report["hold"])
                self.assertEqual(json.loads(row["timings_ms"])["first_text"] is not None, has_support)

    def test_placeholder_cannot_release_an_isolated_definition_row(self) -> None:
        first = "- 41–42 points → Category III"
        second = "- 61–62 points → Category IV"
        self.set_first_passage_text(f"The fictitious register lists {first.removeprefix('- ')}.")
        opening = f"{REPAIR_SUPPORTED} [SRC:1].\n\n"
        original = f"{opening}{first} [SRC:1]\n{second} [SRC:?]\n\n"
        displayed = f"{opening}{first} [SRC:1]\n{notice.VERIFYING_PLACEHOLDER}\n\n"
        self.assertIsNone(guardrail.judge_rendered((original,), original))
        trip = guardrail.judge_rendered((displayed,), displayed)
        assert isinstance(trip, guardrail.Trip)
        self.assertEqual(trip.family, guardrail.GUIDELINES_FAMILY.name)
        refusal = guardrail.refusal_for(trip.family)

        for finish_reason in (None, "stop"):
            with self.subTest(finish_reason=finish_reason):
                content = original + OPEN_TEXT if finish_reason is None else original
                stream = FixtureStream(sse(payload({"content": content}, finish_reason=finish_reason)))
                self.completions = [completion(stream)]
                emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(first, second)))
                row = self.assert_trip(emitted, trip)
                # The rows arrive with the opening, so the screen refuses the one release that would hold them all.
                self.assertEqual([composed_event_text(data) for kind, data in emitted if kind == "text"], [refusal])
                self.assertTrue(stream.closed)
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
                self.assertIsNone(row["gate_report"])

    def test_removed_rewrite_cannot_leave_an_isolated_definition_row(self) -> None:
        first = "- 41–42 points → Category III"
        second = "- 61–62 points → Category IV"
        self.set_first_passage_text(f"The fictitious register lists {first.removeprefix('- ')}.")
        opening = f"{REPAIR_SUPPORTED} [SRC:1].\n\n"
        first_rewrite, second_rewrite = f"{first} [SRC:1]", f"{second} [SRC:?]"
        proposed = f"{opening}{first_rewrite}\n{second_rewrite}"
        displayed = f"{opening}{first_rewrite}\n{notice.REMOVAL_NOTICE}"
        self.assertIsNone(guardrail.judge_rendered((proposed,), proposed))
        trip = guardrail.judge_rendered((displayed,), displayed)
        assert isinstance(trip, guardrail.Trip)
        self.assertEqual(trip.family, guardrail.GUIDELINES_FAMILY.name)

        held_text = f"{REPAIR_HELD} [SRC:?].\nThe fictitious board misplaced its minutes [SRC:?]."
        stream = FixtureStream(sse(payload({"content": opening + held_text}, finish_reason="stop")))
        self.completions = [completion(stream), repair_response(first_rewrite, second_rewrite)]
        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(first, second, REPAIR_HELD)))
        row = self.assert_trip(emitted, trip)
        shown = f"{REPAIR_SUPPORTED}.\n\n"
        full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        span = sentence_payload(shown, "source_claim", citations=(placed_citation(full_bare, len(REPAIR_SUPPORTED)),))
        placeholders = "\n".join([notice.VERIFYING_PLACEHOLDER] * 2)
        refusal = guardrail.REFUSAL_SEPARATOR + guardrail.refusal_for(trip.family)
        self.assertEqual(
            [(kind, data) for kind, data in emitted[:-1] if kind == "text" or data.get("stage") == "repair"],
            [
                ("text", {
                    "text": shown + placeholders, "sentences": [
                        span,
                        *(sentence_payload(notice.VERIFYING_PLACEHOLDER, "source_claim", "placeholder", offset=offset)
                          for offset in (len(shown), len(shown) + len(notice.VERIFYING_PLACEHOLDER) + 1)),
                    ],
                }),
                ("phase", {"stage": "repair", "sent": 2, "line": REPAIR_TWO_LINE}),
                ("text", {"text": refusal, "sentences": []}),
            ],
        )
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=2, removed=2))
        self.assertEqual(report["repair"]["outcome"], "complete")

    def test_terminal_removes_only_the_held_sentence_and_m4_times_the_first_paragraph(self) -> None:
        """The paragraph release and terminal replacement follow the hold contract."""

        sentinel = "The fictitious violet harbor ledger was sealed."
        supported = "The fictitious clerk filed the record"
        detail = "a fictitious ledger entry "
        context = detail * (guardrail.LAG_CHARS // len(detail) + 1)
        opening = f"{sentinel} [SRC:?] {supported} [SRC:1].\n\n"
        tail = f"The fictitious log lists {context}the filing"
        stream = FixtureStream(
            sse(payload({"content": opening + tail}))
            + sse(payload({"content": " [SRC:1]."}, finish_reason="stop")),
        )
        self.completions = [completion(stream), dropped_repair(1)]
        text_sends: list[tuple[int, bool]] = []

        def observe(message: Message) -> None:
            if message.get("body", b"").startswith(b"event: text\n"):
                text_sends.append((next(self.clock) * 1000, stream.closed))

        emitted = self.read_events(self.request(
            payload=FULL_TURN, on_send=observe, private_values=(sentinel,), scrape=True,
        ))
        row = self.assert_answer_row(emitted, "complete")
        citation = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
        short_name, _, _ = self.opinion_name.partition(" v. ")
        texts = [composed_event_text(body) for kind, body in emitted if kind == "text"]
        self.assertEqual(texts, [
            f"{notice.VERIFYING_PLACEHOLDER} {supported} {citation}.\n\n",
            f"{tail} {short_name} [1].",
        ])
        self.assert_answer_close(
            emitted[-1][1], "".join(texts).replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE),
        )
        ((first_send, first_closed), (second_send, second_closed)) = text_sends
        self.assertEqual((first_closed, second_closed), (False, True))
        timings = json.loads(row["timings_ms"])
        self.assertLess(first_send, timings["first_text"])
        self.assertLess(timings["first_text"], second_send)
        self.assert_turn_metrics(row, (
            (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))
        report = json.loads(row["gate_report"])
        check = "tag_resolution"
        position = {"paragraph": 1, "sentence": 1}
        self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1, removed=1))
        self.assertEqual(report["hold"]["entries"], [{
            "position": position, "check": check, "reason": "malformed", "quotation": None,
            "tag_numbers": [], "chunk_ids": [], "end": "removed",
        }])
        self.assertEqual(json.loads(row["misses"]), [{
            "kind": "sentence_removed", "position": position, "check": check, "reason": "malformed",
            "chunk_ids": [], "stage2_scores": [],
        }])
        self.assertNotIn(sentinel, repr(row))
        self.assertNotIn(sentinel, repr(self.audit_row()))

    def test_a_complete_answer_with_every_sentence_removed_closes_with_searched_only(self) -> None:
        draft = UNSUPPORTED_CHARGE
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(draft,)))

        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", "complete"))
        self.assert_answer_close(answer, notice.REMOVAL_NOTICE, checked_text=False)
        span, = answer["sentences"]
        self.assertEqual((span["shown"], span["reason"]), ("removed", "figure_without_passage"))
        removal, reach = answer["parts"]
        self.assertEqual(removal, {
            "kind": "removals", "reasons": [{"reason": span["reason"], "count": 1}],
            "text": "Legal removed one of its own sentences because it gave a date or number without pointing to a passage it found.",
        })
        corpus = self.searched_fixture_corpus((self.lockfile,))
        self.assertEqual(reach, {"kind": "reach", "text": notice.searched_sentence(corpus.court_names, corpus.case_law_date)})
        row = self.assert_answer_row(emitted, "complete")
        self.assert_hold_shown_count(answer, json.loads(row["gate_report"])["hold"])
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])

    def test_lean_removal_agrees_across_the_wire_summary_and_turn_row(self) -> None:
        restatement = "In other words, the clerk assessed a charge."
        draft = f"{REPAIR_SUPPORTED} [SRC:1]. {UNSUPPORTED_CHARGE} {restatement}"
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(UNSUPPORTED_CHARGE, restatement)))

        (release,) = (body for kind, body in emitted if kind == "text")
        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", "complete"))
        self.assertEqual(release["sentences"], answer["sentences"])
        original, dependent = answer["sentences"][1:]
        self.assertEqual((original["shown"], original["reason"]), ("removed", "figure_without_passage"))
        self.assertEqual((dependent["shown"], dependent["reason"]), ("removed", notice.LEANED_ON_REMOVED))
        self.assertEqual(answer["text"][dependent["start"]:dependent["end"]], notice.REMOVAL_NOTICE)
        (removal,) = (part for part in answer["parts"] if part["kind"] == "removals")
        self.assertEqual(removal["reasons"], [{"reason": span["reason"], "count": 1} for span in (original, dependent)])
        self.assertEqual(removal["text"], (
            "Legal removed 2 of its own sentences: 1 gave a date or number without pointing to a passage it found; "
            "1 depended on a sentence Legal removed."
        ))

        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])["hold"]
        counts = dict.fromkeys(lean.LEAN_SHAPES, 0) | {"restatement": 1}
        self.assertEqual(report["lean_rule"], lean.LEAN_RULE)
        self.assertEqual(report["lean"], {"read": counts, "removed": counts})
        self.assertEqual(report["sentences"], {"held": 0, "repaired": 0, "removed": 1})
        self.assert_hold_shown_count(answer, report)
        (entry,) = report["entries"]
        (miss,) = json.loads(row["misses"])
        self.assertEqual(entry["position"], {"paragraph": 1, "sentence": 2})
        self.assertEqual(miss["position"], entry["position"])
        self.assertEqual(notice.removal_reason(miss["check"], miss["reason"]), original["reason"])

    def test_heading_removals_agree_across_the_wire_summary_and_turn_row(self) -> None:
        dropped, removed = "## Lantern", "## 729 years"
        draft = f"{dropped}\n{UNSUPPORTED_CHARGE}\n\n{removed}\n{REPAIR_SUPPORTED} [SRC:1]."
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN, private_values=(dropped, removed, UNSUPPORTED_CHARGE)))

        kind, answer = emitted[-1]
        self.assertEqual((kind, answer["end"]), ("answer", "complete"))
        expected = f"{notice.REMOVAL_NOTICE}\n\n{notice.REMOVAL_NOTICE}\n{REPAIR_SUPPORTED}."
        self.assertEqual(answer["text"], expected)
        releases = [body for kind, body in emitted if kind == "text"]
        self.assertEqual("".join(body["text"] for body in releases), expected)
        self.assertEqual([span["reason"] for body in releases for span in body["sentences"]],
                         ["figure_without_passage", "figure_without_passage", None])
        self.assertEqual([span["shown"] for span in answer["sentences"]], ["removed", "removed", "sentence"])
        self.assertEqual([span["reason"] for span in answer["sentences"]], ["figure_without_passage", "figure_without_passage", None])
        (removal,) = (part for part in answer["parts"] if part["kind"] == "removals")
        self.assertEqual(removal["reasons"], [{"reason": "figure_without_passage", "count": 2}])
        self.assertEqual(removal["text"], "Legal removed 2 of its own sentences because each gave a date or number without pointing to a passage it found.")

        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])["hold"]
        self.assertEqual(report["heading_rule"], HEADING_RULE)
        self.assertEqual(report["headings"], {"shown": 0, "dropped": 1, "removed": 1})
        self.assertEqual(report["sentences_checked"], 4)
        self.assertEqual(report["sentences"], {"held": 0, "repaired": 0, "removed": 2})
        self.assert_hold_shown_count(answer, report)
        positions = [{"paragraph": 1, "sentence": 2}, {"paragraph": 2, "sentence": 1}]
        self.assertEqual([entry["position"] for entry in report["entries"]], positions)
        self.assertEqual([miss["position"] for miss in json.loads(row["misses"])], positions)
        self.assertEqual([notice.removal_reason(entry["check"], entry["reason"]) for entry in report["entries"]],
                         [span["reason"] for span in answer["sentences"][:2]])

    def test_removals_past_the_hold_entry_limit_keep_their_reasons_and_counts(self) -> None:
        count = HOLD_ENTRY_LIMIT + 1
        draft = " ".join([UNSUPPORTED_CHARGE] * count)
        self.completions = [completion(FixtureStream(sse(payload({"content": draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=FULL_TURN))

        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])["hold"]
        self.assertTrue(report["entries_truncated"])
        self.assertEqual(len(report["entries"]), HOLD_ENTRY_LIMIT)
        self.assertEqual(len(json.loads(row["misses"])), HOLD_ENTRY_LIMIT)
        answer = emitted[-1][1]
        self.assertEqual([(span["shown"], span["reason"]) for span in answer["sentences"]], [
            ("removed", "figure_without_passage"),
        ] * count)
        removal, reach = answer["parts"]
        self.assertEqual((removal["kind"], reach["kind"]), ("removals", "reach"))
        self.assertEqual(removal["reasons"], [{"reason": "figure_without_passage", "count": len(answer["sentences"])}])

    def test_all_tagged_sentences_held_sends_the_unverified_notice_and_keeps_each_removal(self) -> None:
        """The closed latch protects both the untagged preface and every failed claim."""

        final_k = RETRIEVAL_CONFIG["final_k"]
        assert isinstance(final_k, int)
        outside = final_k + 1
        preface = "Fictitious background on the harbor."
        first_claim = "The fictitious board accepted the revised ledger."
        last_claim = "The fictitious clerk signed the harbor register."
        stream = FixtureStream(
            sse(payload({"content": f"{preface}\n\n{first_claim} [SRC:1][SRC:{outside}]\n\n"}))
            + sse(payload({"content": f"{last_claim} [SRC:?]"}, finish_reason="stop")),
        )
        self.completions = [completion(stream), dropped_repair(2)]
        emitted = self.read_events(self.request(
            payload=FULL_TURN, private_values=(preface, first_claim, last_claim), scrape=True,
        ))
        self.assertEqual([kind for kind, _ in emitted if kind in ("text", "answer", "failure")], ["answer"])
        self.assert_answer_close(emitted[-1][1], notice.NOTHING_SURVIVES_NOTICE, checked_text=False)
        self.assertEqual(emitted[-1][1]["sentences"], [])
        self.assertEqual([part["kind"] for part in emitted[-1][1]["parts"]], ["reach"])
        row = self.assert_answer_row(emitted, "unverified")
        self.assertTrue(stream.closed)
        timings = json.loads(row["timings_ms"])
        self.assertIsNone(timings["first_text"])
        self.assert_turn_metrics(row, (
            (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))
        first_hit, *_ = json.loads(row["evidence"])
        self.assertEqual(first_hit["number"], 1)
        check = "tag_resolution"
        first_position, last_position = ({"paragraph": paragraph, "sentence": 1} for paragraph in (2, 3))
        report = json.loads(row["gate_report"])
        self.assertEqual(report["tag_resolution"], {"tags": 3, "resolved": 1, "unresolved": 1, "malformed": 1})
        self.assertEqual(report["citations"], {
            "full": 0, "short": 0, "sections": {}, "badges": {}, "risk": {}, "footnotes_unnumbered": 0, "docket_form": 0,
            "bare_markers_removed": 0,
            "separator_runs": {"punctuation": 0, "word": 0},
            "pincites": {}, "pincite_basis": {}, "unpinciteable_lines": 0, "pincite_hits": [],
        })
        self.assertEqual(report["hold"], {
            "release_unit": RESEARCH_CONFIG["release_unit"],
            ANALYSIS_REPAIR: RESEARCH_CONFIG[ANALYSIS_REPAIR],
            PARAPHRASE_PINCITE: RESEARCH_CONFIG[PARAPHRASE_PINCITE],
            "lean_rule": lean.LEAN_RULE,
            "lean": {key: dict.fromkeys(lean.LEAN_SHAPES, 0) for key in ("read", "removed")},
            "heading_rule": HEADING_RULE,
            "headings": {"shown": 0, "dropped": 0, "removed": 0},
            "paragraphs_released": 0, "sentences_checked": 3, "source_claims": 2, "source_claims_shown": 0,
            "kinds": {"source_claim": 0, "user_fact": 0, "analysis": 0},
            "sentences": {"held": 2, "repaired": 0, "removed": 2},
            "checks": expected_hold_checks(held=2, removed=2),
            "entries": [
                {
                    "position": first_position, "check": check, "reason": "outside_final_set", "quotation": None,
                    "tag_numbers": [first_hit["number"], outside], "chunk_ids": [first_hit["chunk_id"]], "end": "removed",
                },
                {
                    "position": last_position, "check": check, "reason": "malformed", "quotation": None,
                    "tag_numbers": [], "chunk_ids": [], "end": "removed",
                },
            ],
            "entries_truncated": False,
        })
        self.assertEqual(json.loads(row["misses"]), [
            {
                "kind": "sentence_removed", "position": first_position, "check": check, "reason": "outside_final_set",
                "chunk_ids": [first_hit["chunk_id"]], "stage2_scores": [first_hit["stage2_score"]],
            },
            {
                "kind": "sentence_removed", "position": last_position, "check": check, "reason": "malformed",
                "chunk_ids": [], "stage2_scores": [],
            },
        ])

    def test_sentence_kinds_and_removals_agree_on_the_wire_and_in_the_turn_row(self) -> None:
        figure = "14 days"
        sentinel = "the fictitious violet moonbell seal"
        question = f"I waited {figure}. What might explain the delay?"
        supported = "The passage records the closure"
        reasoning = "That might explain the delay."
        fact = f"After {figure}, the note read “{sentinel}”."
        partial = f"I paid $791 after the note read “{sentinel}”."
        invented = "The charge was $619."
        generated = " ".join((f"{supported} [SRC:1].", reasoning, fact, partial, invented))
        self.completions = [
            completion(FixtureStream(sse(payload({"content": generated}, finish_reason="stop")))),
            dropped_repair(1),
        ]
        with (
            patch.object(repair, "repair_answer", wraps=repair.repair_answer) as repair_attempt,
            patch.object(endpoint.AnswerStep, "from_hold", wraps=endpoint.AnswerStep.from_hold) as from_hold,
        ):
            emitted = self.read_events(self.request(
                payload={"message": question, "history": _user_history((f"The log says {sentinel}.",))},
                answer_values=(sentinel,),
            ))

        release, phase, terminal = emitted[-3:]
        self.assertEqual((release[0], phase, terminal[0]), ("text", ("phase", {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE}), "answer"))
        full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        full_cite = f"{full_bare} [1]"
        cited = f"{supported}."
        prefix = f"{cited} {reasoning} {fact} "
        fact_start = len(cited) + len(reasoning) + 2
        fact_span = sentence_payload(fact, "user_fact", offset=fact_start)
        fact_span["details"] = [
            [fact_start + fact.index(detail), fact_start + fact.index(detail) + len(detail)]
            for detail in (figure, sentinel)
        ]
        removed = notice.REMOVAL_NOTICE
        displays: tuple[tuple[dict[str, Any], str, Literal["placeholder", "removed"]], ...] = (
            (release[1], notice.VERIFYING_PLACEHOLDER, "placeholder"),
            (terminal[1], removed, "removed"),
        )
        for body, marker, shown in displays:
            with self.subTest(shown=shown):
                text = f"{prefix}{marker} {removed}"
                self.assertEqual(body["text"], text)
                if shown == "removed":
                    self.assert_answer_close(body, f"{supported} {full_cite}. {reasoning} {fact} {marker} {removed}")
                self.assertEqual(body["sentences"], [
                    sentence_payload(cited, "source_claim", citations=(placed_citation(full_bare, len(supported)),)),
                    sentence_payload(reasoning, offset=len(cited) + 1),
                    fact_span,
                    sentence_payload(
                        marker, "user_fact", shown, offset=len(prefix), reason="detail_not_in_question" if shown == "removed" else None,
                    ),
                    sentence_payload(
                        removed, "analysis", "removed", offset=len(prefix + marker) + 1, reason="figure_without_passage",
                    ),
                ])

        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["kinds"], Counter(span["kind"] for span in terminal[1]["sentences"]))
        self.assertEqual(report["hold"]["checks"], {
            **expected_hold_checks(),
            "user_fact": {"held": 1, "repaired": 0, "removed": 1},
            "analysis_rule": {"held": 0, "repaired": 0, "removed": 1},
        })
        self.assertEqual(report["hold"]["sentences"], {"held": 1, "repaired": 0, "removed": 2})
        misses = json.loads(row["misses"])
        self.assertEqual(misses, [
            {
                "kind": "sentence_removed", "position": {"paragraph": 1, "sentence": number},
                "check": check, "reason": "figure", "chunk_ids": [], "stage2_scores": [],
            }
            for number, check in ((4, "user_fact"), (5, "analysis_rule"))
        ])
        self.assertFalse(report["hold"]["entries_truncated"])
        self.assertEqual(
            [span["reason"] for span in terminal[1]["sentences"] if span["shown"] == "removed"],
            [notice.removal_reason(miss["check"], miss["reason"]) for miss in misses],
        )
        removal, *_ = terminal[1]["parts"]
        self.assertEqual((removal["kind"], removal["reasons"]), ("removals", [
            {"reason": "figure_without_passage", "count": 1}, {"reason": "detail_not_in_question", "count": 1},
        ]))
        repair_attempt.assert_awaited_once()
        repair_call = repair_attempt.await_args
        assert repair_call is not None
        pending, = repair_call.args[-1].held_sentences
        self.assertEqual(pending.sentence.text.strip(), partial)
        from_hold.assert_called_once()
        for record in (pending, from_hold.call_args.args[0], row, self.audit_row()):
            with self.subTest(record=type(record).__name__):
                self.assertNotIn(sentinel, repr(record))

    def test_retry_hold_reuses_the_citation_evidence_and_user_details_read_for_the_first_attempt(self) -> None:
        duration, amount = "37 days", "$819.42"
        reporter = "999 F.3d 73919"
        question = f"I waited {duration}. What might explain the delay?"
        prior = f"The fictitious log shows a fee of {amount}. My example uses {reporter}."
        user_fact = f"After {duration}, I paid {amount} and cited {reporter}."
        tagged_user_figure = "The fictitious wait lasted thirty-seven days"
        tagged_record_year = f"The fictitious opinion was issued in {self.opinion_date.year}"
        answer = f"{user_fact} {tagged_user_figure} [SRC:1]. {tagged_record_year} [SRC:1]."
        self.citation_finder = _reporter_finder(reporter)
        cut = FixtureStream((FIXTURES / "generator-truncated.sse").read_bytes())
        retried = FixtureStream(sse(payload({"content": answer}, finish_reason="stop")))
        self.completions = [completion(cut), completion(retried)]
        with (
            patch.object(endpoint, "read_user_details", wraps=endpoint.read_user_details) as read_details,
            patch.object(objects, "read_citation_evidence", wraps=objects.read_citation_evidence) as read_citations,
            patch.object(objects, "folding_finder", wraps=objects.folding_finder) as fold_finder,
            patch("gideon.turn.answer.ParagraphHold", wraps=ParagraphHold) as hold_factory,
        ):
            emitted = self.read_events(self.request(
                payload={"message": question, "history": _user_history((prior,)), "overrides": {"thinking_budget": 73}},
                answer_values=(duration, amount, reporter, tagged_user_figure),
            ))

        read_details.assert_called_once_with(question, (history.HistoryEntry("user", prior),))
        read_citations.assert_awaited_once()
        fold_finder.assert_called_once_with(self.citation_finder)
        first_hold, retry_hold = hold_factory.call_args_list
        evidence = first_hold.kwargs["citation_evidence"]
        self.assertIs(retry_hold.kwargs["citation_evidence"], evidence)
        self.assertIs(retry_hold.kwargs["finder"], first_hold.kwargs["finder"])
        self.assertTrue(evidence.detail_evidence.user_values)
        self.assertTrue(evidence.detail_evidence.records)
        for detail in (duration, amount, reporter):
            self.assertNotIn(detail, repr(evidence))
        self.assertEqual(
            [body["attempt"] for kind, body in emitted if kind == "phase" and body["stage"] == "generate"], [1, 2],
        )
        self.assertTrue(cut.closed and retried.closed)
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE])
        full_bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        short_bare = self.opinion_name.partition(" v. ")[0]
        full, short = f"{full_bare} [1]", f"{short_bare} [1]"
        first_claim = f"{tagged_user_figure}."
        second_claim = f"{tagged_record_year}."
        shown = f"{user_fact} {first_claim} {second_claim}"
        first_start, second_start = shown.index(first_claim), shown.index(second_claim)
        span = sentence_payload(user_fact, "user_fact")
        span["details"] = [[user_fact.index(detail), user_fact.index(detail) + len(detail)] for detail in (duration, amount, reporter)]
        spans = [
            span,
            sentence_payload(first_claim, "source_claim", offset=first_start, citations=(
                placed_citation(full_bare, first_start + len(tagged_user_figure)),
            )),
            sentence_payload(second_claim, "source_claim", offset=second_start, citations=(
                placed_citation(short_bare, second_start + len(tagged_record_year), form="short", full_bare_text=full_bare),
            )),
        ]
        self.assertEqual([body for kind, body in emitted if kind == "text"], [{"text": shown, "sentences": spans}])
        terminal = emitted[-1][1]
        self.assertEqual((terminal["text"], terminal["sentences"]), (shown, spans))
        self.assert_answer_close(terminal, f"{user_fact} {tagged_user_figure} {full}. {tagged_record_year} {short}.")
        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["kinds"], {"source_claim": 2, "user_fact": 1, "analysis": 0})
        detail_check = next(check for check in CHECKS if check.id == "details")
        self.assertEqual(report["details"], dict.fromkeys(detail_check.tally_words, 0) | {
            "read": 2, "matched": 2, "user_held": 1,
        })
        self.assertIsNone(row["misses"])

    def test_untagged_answer_releases_all_paragraphs_together_at_finish(self) -> None:
        """The hold releases an answer with no source claims at its finish."""

        opening = "The fictitious harbor board considered the ledger.\n\n" + OPEN_TEXT
        tail = "The fictitious clerk then filed it."
        stream = FixtureStream(
            sse(payload({"content": opening})) + sse(payload({"content": tail}, finish_reason="stop")),
        )
        self.completions = [completion(stream)]
        text_sends: list[bool] = []

        def observe(message: Message) -> None:
            if message.get("body", b"").startswith(b"event: text\n"):
                text_sends.append(stream.closed)

        emitted = self.read_events(self.request(payload=FULL_TURN, on_send=observe))
        self.assertEqual([body["text"] for kind, body in emitted if kind == "text"], [opening + tail])
        self.assertEqual(text_sends, [True])
        self.assert_answer_close(emitted[-1][1], opening + tail)
        row = self.assert_answer_row(emitted, "complete")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["hold"]["paragraphs_released"], 2)
        self.assertEqual(report["hold"]["source_claims"], 0)
        self.assertEqual(report["tag_resolution"]["tags"], 0)
        self.assertIsNone(row["misses"])

    def test_trip_discards_the_withheld_paragraph_and_refuses_after_any_release(self) -> None:
        """A trip closes the engine, times only a release already sent, and discards the text after it."""

        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)

        def run(latch_open: bool) -> None:
            withheld = "The fictitious amber harbor register was missing."
            opening = f"{NEUTRAL_SENTENCE}[SRC:1]\n\n" if latch_open else "Fictitious background [SRC:?].\n\n"
            stream = FixtureStream(
                sse(payload({"content": opening + f"{withheld} [SRC:?]\n" + OPEN_TEXT}))
                + sse(payload({"content": DEADLINE_TEXT}, finish_reason="stop")),
            )
            self.completions = [completion(stream)]
            text_sends: list[bool] = []

            def observe(message: Message) -> None:
                if message.get("body", b"").startswith(b"event: text\n"):
                    text_sends.append(stream.closed)

            emitted = self.read_events(self.request(
                payload=FULL_TURN, on_send=observe, private_values=(withheld, DEADLINE_TEXT), scrape=True,
            ))
            row = self.assert_trip(emitted, trip)
            timings = json.loads(row["timings_ms"])
            refusal = guardrail.refusal_for(trip.family)
            text = [composed_event_text(body) for kind, body in emitted if kind == "text"]
            readings = [
                (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
                (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
            ]
            if latch_open:
                shown = f"{NEUTRAL_SENTENCE}{self.opinion_name} {self.full_date_parenthetical()} [1]\n\n"
                # The held line has closed, so its placeholder leaves before its paragraph ends.
                self.assertEqual(text, [shown + notice.VERIFYING_PLACEHOLDER + "\n", guardrail.REFUSAL_SEPARATOR + refusal])
                self.assertEqual(text_sends, [False, True])
                report = json.loads(row["gate_report"])
                self.assertEqual(report["tag_resolution"], {"tags": 2, "resolved": 1, "unresolved": 0, "malformed": 1})
                (entry,) = report["hold"]["entries"]
                self.assertEqual((entry["position"], entry["end"]), ({"paragraph": 2, "sentence": 1}, "removed"))
                (miss,) = json.loads(row["misses"])
                self.assertEqual((miss["kind"], miss["position"]), ("sentence_removed", entry["position"]))
                readings.append((measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]))
            else:
                self.assertEqual(text, [refusal])
                self.assertEqual(text_sends, [True])
                self.assertIsNone(timings["first_text"])
                self.assertIsNone(row["gate_report"])
                self.assertIsNone(row["misses"])
            self.assert_turn_metrics(row, readings)

        for latch_open in (False, True):
            with self.subTest(latch_open=latch_open):
                run(latch_open)

    def test_trip_closes_the_engine_before_sending_the_refusal_and_records_one_row(self) -> None:
        opening = f"{NEUTRAL_SENTENCE}[SRC:1]\n\n"
        unfinished = "[SRC:1"
        stream = FixtureStream(
            sse(payload({"content": opening + OPEN_TEXT}))
            + sse(payload({"content": unfinished + TRIPPING_TAIL}, finish_reason="stop")),
        )
        self.completions = [completion(stream)]
        sent: list[tuple[Message, bool]] = []
        response = self.request(payload=FULL_TURN, on_send=lambda message: sent.append((message, stream.closed)), scrape=True)
        emitted = self.read_events(response)
        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        row = self.assert_trip(emitted, trip)
        refusal = guardrail.REFUSAL_SEPARATOR + guardrail.refusal_for(trip.family)
        sentence = NEUTRAL_SENTENCE.rstrip()
        bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
        shown = sentence + "\n\n"
        spans = [sentence_payload(shown, "source_claim", citations=(placed_citation(bare, len(sentence)),))]
        self.assertEqual(emitted[-3], ("text", {"text": shown, "sentences": spans}))
        self.assertEqual(emitted[-2], ("text", {"text": refusal, "sentences": []}))
        self.assertEqual(emitted[-1][1]["sentences"], spans)
        self.assert_first_hit_report(row)
        self.assertEqual(self.turn_logs, [])
        self.assertNotIn(DEADLINE_TEXT, response.text)

        start, *bodies, final = sent
        self.assertEqual(start[0]["type"], "http.response.start")
        self.assertEqual(final[0], {"type": "http.response.body", "body": b"", "more_body": False})
        self.assertTrue(all(message["type"] == "http.response.body" and message["more_body"] for message, _ in bodies))
        self.assertEqual(len(bodies), len(emitted))
        self.assertEqual(bodies[-2][0]["body"], events.text(refusal))
        self.assertTrue(bodies[-2][1] and bodies[-1][1])
        self.assertTrue(any(kind == "text" and not closed for (kind, _), (_, closed) in zip(emitted, bodies, strict=True)))
        timings = json.loads(row["timings_ms"])
        self.assert_turn_metrics(row, (
            (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
            (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
            (measures.COMPLETE_METRIC, measures.ANSWER_BUCKETS, timings["total"]),
        ))

    def test_length_without_text_retries_once_with_thinking_off_and_a_fresh_window(self) -> None:
        budget = 73
        overrides = {"thinking_budget": budget}
        first = FixtureStream(with_finishing_delta(
            (FIXTURES / "generator-truncated.sse").read_bytes(),
            usage={"prompt_tokens": 51, "completion_tokens": 44, "completion_tokens_details": {"reasoning_tokens": 39}},
        ))
        retry_capture = (FIXTURES / "generator-thinking-off.sse").read_bytes()
        second = FixtureStream(with_finishing_delta(retry_capture, suffix=" </think></think> [SRC:1] [SRC:1]"))
        self.completions = [completion(first), completion(second)]
        retry_closed: list[bool] = []

        def observe(message: Message) -> None:
            if b'"stage":"generate","attempt":2' in message.get("body", b""):
                retry_closed.append(first.closed)

        with (
            patch("gideon.turn.answer.TagReader", wraps=TagReader) as reader_factory,
            patch("gideon.turn.answer.ParagraphHold", wraps=ParagraphHold) as hold_factory,
        ):
            emitted = self.read_events(self.request(payload={**FULL_TURN, "overrides": overrides}, on_send=observe))
        self.assertEqual(reader_factory.call_count, 2)
        self.assertEqual(hold_factory.call_count, 2)
        self.assertEqual(retry_closed, [True])
        self.assertTrue(second.closed)
        self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE, COMPLETIONS_ROUTE])
        first_request, retry_request = (json.loads(request.content) for request in self.engine_requests[1:])
        self.assertNotIn("chat_template_kwargs", first_request)
        self.assertEqual(first_request.pop("thinking_token_budget"), budget)
        self.assertEqual(retry_request, {**first_request, "chat_template_kwargs": {"enable_thinking": False}})
        phases = [body for kind, body in emitted if kind == "phase" and body["stage"] == "generate"]
        count = sum(kind == "passage" for kind, _ in emitted)
        line = f"Writing the answer from {count} {'passage' if count == 1 else 'passages'}"
        self.assertEqual(phases, [{"stage": "generate", "attempt": attempt, "line": line} for attempt in (1, 2)])
        retry_index = emitted.index(("phase", phases[-1]))
        self.assertNotIn("text", [kind for kind, _ in emitted[:retry_index]])
        expected, finish = recorded_answer(EventReassembler().feed(retry_capture))
        self.assertTrue(0 < len(expected) < guardrail.LAG_CHARS)
        self.assertEqual(finish, "stop")
        short_name, _, _ = self.opinion_name.partition(" v. ")
        expected += f" </think></think> {self.opinion_name} {self.full_date_parenthetical()} [1]; {short_name} [1]"
        self.assertEqual([composed_event_text(body) for kind, body in emitted if kind == "text"], [expected])
        self.assertEqual([kind for kind, _ in emitted if kind in {"answer", "failure"}], ["answer"])
        self.assertEqual(emitted[-1][1]["end"], "complete")
        self.assert_answer_close(emitted[-1][1], expected)
        row = self.assert_answer_row(emitted, "complete")
        self.assert_first_hit_report(row, short=1, detail_tally={
            "names_read": 1, "names_unmatched": 1, "sentences_unmatched_name": 1,
        })
        self.assertEqual(json.loads(row["overrides"]), overrides)
        self.assertEqual(json.loads(row["engine_counters"]), [
            {"call": "answer", "thinking": True, "thinking_budget": budget, "finish_reason": "length",
             "prompt_tokens": 51, "completion_tokens": 44, "reasoning_tokens": 39, "reasoning_end_marks": 0},
            {"call": "answer", "thinking": False, "thinking_budget": None, "finish_reason": finish,
             "prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "reasoning_end_marks": 2},
        ])
        self.assertEqual(self.turn_logs, [])
        self.assertEqual(self.trips, [])

    def test_length_without_text_with_thinking_off_fails_without_retry(self) -> None:
        overrides = {"thinking_budget": "off"}
        for turn in (FULL_TURN, {**FULL_TURN, "overrides": overrides}):
            with self.subTest(overrides=turn.get("overrides")):
                stream = FixtureStream(sse(payload({}, finish_reason="length")))
                self.completions = [completion(stream)]

                emitted = self.read_events(self.request(payload=turn))

                row = self.assert_stream_failure(emitted, "generation_empty")
                self.assertTrue(stream.closed)
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE, COMPLETIONS_ROUTE])
                phases = [body["attempt"] for kind, body in emitted if kind == "phase" and body["stage"] == "generate"]
                self.assertEqual(phases, [1])
                recorded = row["overrides"]
                self.assertEqual(json.loads(recorded) if recorded is not None else None, turn.get("overrides"))
                self.assertEqual(json.loads(row["engine_counters"]), [{
                    "call": "answer", "thinking": False, "thinking_budget": None, "finish_reason": "length",
                    "prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "reasoning_end_marks": 0,
                }])

    def test_empty_stop_fails_on_either_attempt(self) -> None:
        truncated = (FIXTURES / "generator-truncated.sse").read_bytes()
        empty_stop = sse(payload({}, finish_reason="stop"))
        turn = {**FULL_TURN, "overrides": {"thinking_budget": 73}}
        for attempts, bodies in ((1, (empty_stop,)), (2, (truncated, empty_stop))):
            with self.subTest(attempts=attempts):
                streams = [FixtureStream(body) for body in bodies]
                self.completions = [completion(stream) for stream in streams]
                emitted = self.read_events(self.request(payload=turn, scrape=True))
                row = self.assert_stream_failure(emitted, "generation_empty")
                self.assertNotIn("text", [kind for kind, _ in emitted])
                self.assertEqual(self.engine_paths(), [MODELS_ROUTE, *([COMPLETIONS_ROUTE] * attempts)])
                self.assertTrue(all(stream.closed for stream in streams))
                timings = json.loads(row["timings_ms"])
                self.assert_turn_metrics(row, ((measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),))

    def test_engine_error_and_transport_error_settle_the_tail_or_emit_its_trip(self) -> None:
        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        for engine_error in (True, False):
            for tail in ("A safe fictional explanation.", DEADLINE_TEXT):
                with self.subTest(engine_error=engine_error, tripping_tail=tail == DEADLINE_TEXT):
                    body = sse(payload({"content": OPEN_TEXT})) + sse(payload({"content": tail}))
                    if engine_error:
                        stream: FixtureStream | GatedStream = FixtureStream(body + sse(ENGINE_ERROR))
                    else:
                        stream = GatedStream((body,), failure=httpx.ReadError("Fictitious lost connection"))
                        stream.release(0)
                    self.completions = [completion(stream)]
                    response = self.request(payload=FULL_TURN)
                    emitted = self.read_events(response)
                    self.assertTrue(stream.closed)
                    text = "".join(data["text"] for kind, data in emitted if kind == "text")
                    self.assertNotIn("Fictitious generator diagnostics", response.text)
                    if tail == DEADLINE_TEXT:
                        self.assert_trip(emitted, trip)
                        self.assertEqual(text, guardrail.refusal_for(trip.family))
                        self.assertIsNone(emitted[-1][1]["timings_ms"]["first_text"])
                        self.assertEqual(self.turn_logs, [])
                    else:
                        self.assert_stream_failure(emitted, "generator_unavailable")
                        self.assertEqual(text, OPEN_TEXT + tail)
                        self.assertEqual(emitted[-2][0], "text")

    def test_completion_failures_before_stream_bytes(self) -> None:
        unread = FixtureStream(b"Fictitious upstream error body")
        broken = FixtureStream(b"", failure=httpx.ReadError("Fictitious read error"))
        cases = (
            ("connect", httpx.ConnectError("Fictitious connection error"), "generator_unavailable"),
            ("HTTP status", completion(unread, status=503), "generator_unavailable"),
            ("content type", completion(FixtureStream(b"{}"), content_type="application/json"), "generator_reply_invalid"),
            ("first read", completion(broken), "generator_unavailable"),
        )
        for label, reply, state in cases:
            with self.subTest(label=label):
                self.completions = [reply]
                emitted = self.read_events(self.request(payload=FULL_TURN))
                self.assert_stream_failure(emitted, state)
                self.assertNotIn("text", [kind for kind, _ in emitted])
                if isinstance(reply, httpx.Response):
                    self.assertTrue(reply.is_closed)

    def test_stream_failure_records_the_cause_without_changing_the_failure_event(self) -> None:
        failure = store_failure("dense", error=httpx.ConnectError("Fictitious store failure"))
        self.completions = [failure]
        emitted = self.read_events(self.request(payload=FULL_TURN))
        row = self.assert_stream_failure(emitted, failure.state, word=failure.word)
        self.assertEqual(emitted[-1], ("failure", TurnFailure(failure.state, failure.word).to_body()))
        self.assertEqual(row["failure_cause"], failure.cause)
        self.assertEqual(
            self.turn_logs[0].getMessage(),
            f"state=store_unavailable word=dense generation={self.generation} cause={failure.cause}"
            f" detail={failure.detail}",
        )

    def test_unfinished_stream_settles_text_before_invalid_reply_failure(self) -> None:
        text = "A short fictitious answer."
        for ending in (b"", b'data: {"choices":', sse(DONE_EVENT)):
            with self.subTest(ending=ending):
                stream = FixtureStream(sse(payload({"content": text})) + ending)
                self.completions = [completion(stream)]
                emitted = self.read_events(self.request(payload=FULL_TURN, scrape=True))
                row = self.assert_stream_failure(emitted, "generator_reply_invalid")
                self.assertEqual(emitted[-2], ("text", {"text": text, "sentences": [sentence_payload(text)]}))
                self.assertTrue(stream.closed)
                timings = json.loads(row["timings_ms"])
                self.assert_turn_metrics(row, (
                    (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
                    (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
                ))

    def test_unreadable_payload_and_reassembler_failures_trip_and_log_the_class_alone(self) -> None:
        cases = (
            (sse(payload({"content": 7})), "TypeError"),
            (b"data: \xff\n\n", "UnicodeDecodeError"),
            (b"x" * (SSE_EVENT_BUFFER_LIMIT_BYTES + 1), "SSEEventTooLargeError"),
        )
        expected = guardrail.Trip(guardrail.DEADLINE_FAMILY.name, guardrail.ERROR_PATTERN_ID)
        for chunk, error in cases:
            with self.subTest(error=error):
                stream = FixtureStream(chunk)
                self.completions = [completion(stream)]
                emitted = self.read_events(self.request(payload=FULL_TURN))
                self.assert_trip(emitted, expected)
                line, = self.turn_logs
                self.assertEqual(line.getMessage(), f"judged stream failed: {error}")
                self.assertIsNone(line.exc_info)
                self.assertTrue(stream.closed)

    def test_unexpected_exception_after_start_sends_internal_error(self) -> None:
        self.completions = [RuntimeError(MESSAGE)]
        emitted = self.read_events(self.request(payload=FULL_TURN))
        self.assert_stream_failure(emitted, "internal_error", word=None)
        self.assertIn("exception=RuntimeError", self.turn_logs[0].getMessage())

    def test_failed_answer_send_writes_disconnected_while_receive_is_pending(self) -> None:
        async def run() -> None:
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(FULL_TURN).encode(), self.headers(self.settings), "2.4",
            )
            watching = asyncio.Event()
            failed_sends: list[Message] = []

            async def receive() -> Message:
                if session.incoming.empty():
                    watching.set()
                return await session.incoming.get()

            async def send(message: Message) -> None:
                if message.get("body", b"").startswith(b"event: answer\n"):
                    await watching.wait()
                    failed_sends.append(message)
                    raise OSError("Fictitious closed transport")

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, receive, send), timeout=1)

            self.assertEqual(len(failed_sends), 1)
            self.assertTrue(self.generator_stream.closed)

        asyncio.run(run())
        self.assertEqual(self.turn_row()["outcome"], "disconnected")

    def test_hang_up_during_a_passage_send_keeps_only_the_delivered_prefix(self) -> None:
        async def run(hang_up_at: int) -> None:
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(FULL_TURN).encode(), self.headers(self.settings), "2.4",
            )
            attempted: list[str] = []

            async def send(message: Message) -> None:
                event = message.get("body", b"")
                if event.startswith(b"event: passage\n"):
                    data = event.splitlines()[1].removeprefix(b"data: ")
                    attempted.append(json.loads(data)["chunk_id"])
                    if len(attempted) == hang_up_at:
                        session.disconnect()
                        await asyncio.Future()

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, session.incoming.get, send), timeout=1)
            row = self.turn_row()
            self.assertEqual(row["outcome"], "disconnected")
            evidence = json.loads(row["evidence"])
            self.assertEqual(len(attempted), hang_up_at)
            self.assertEqual(attempted, [hit["chunk_id"] for hit in evidence[:hang_up_at]])
            self.assert_research_audit(row, sent_count=hang_up_at - 1)

        for hang_up_at in (1, 2):
            with self.subTest(hang_up_at=hang_up_at):
                asyncio.run(run(hang_up_at))

    def test_hang_up_between_a_trip_step_citation_and_refusal_keeps_the_citation(self) -> None:
        opening = f"{NEUTRAL_SENTENCE}[SRC:1]\n\n"
        # One open sentence gives the citation its clean reach and cannot itself leave before the trip.
        waiting = "The fictitious harbor stayed open and" + " calm" * guardrail.LAG_CHARS + " "
        stream = FixtureStream(sse(payload({"content": opening + waiting + TRIPPING_TAIL}, finish_reason="stop")))
        self.completions = [completion(stream)]
        trip = guardrail.judge_rendered((DEADLINE_TEXT,), DEADLINE_TEXT)
        assert isinstance(trip, guardrail.Trip)
        refusal = guardrail.REFUSAL_SEPARATOR + guardrail.refusal_for(trip.family)
        sent: list[Message] = []
        text_attempts: list[str] = []

        async def run() -> None:
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(FULL_TURN).encode(), self.headers(self.settings), "2.4",
            )

            async def send(message: Message) -> None:
                body = message.get("body", b"")
                if body.startswith(b"event: text\n"):
                    self.assertTrue(stream.closed)
                    text_attempts.append(composed_event_text(event_data(body, "text")))
                    if len(text_attempts) == 2:
                        session.disconnect()
                        await asyncio.Future()
                sent.append(message)

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, session.incoming.get, send), timeout=1)

        asyncio.run(run())
        rendered = f"{NEUTRAL_SENTENCE}{self.opinion_name} {self.full_date_parenthetical()} [1]\n\n"
        self.assertEqual(text_attempts, [rendered, refusal])
        bodies = [message.get("body", b"") for message in sent]
        self.assertEqual([composed_event_text(event_data(body, "text")) for body in bodies if body.startswith(b"event: text\n")], [rendered])
        self.assertFalse(any(body.startswith((b"event: answer\n", b"event: failure\n")) for body in bodies))
        self.assertEqual(self.trips, [guardrail.TripRow(LEGAL_BRANCH, trip.family, trip.pattern_id, guardrail.EVAL_SOURCE, CHAT_ID)])
        row = self.turn_row()
        self.assertEqual(row["outcome"], "disconnected")
        self.assert_first_hit_report(row)
        self.assert_research_audit(row, sent_count=sum(body.startswith(b"event: passage\n") for body in bodies))

    def test_hang_up_keeps_only_delivered_paragraphs_and_pending_holds(self) -> None:
        """A blocked paragraph or terminal send leaves the last delivered snapshot in both rows."""

        async def run(hang_up_at: str) -> None:
            supported = "The fictitious clerk filed the ledger"
            # The open sentence gives the first paragraph its clean reach, so the two leave apart.
            last = "The fictitious panel read the ledger" + " again" * guardrail.LAG_CHARS
            opening = f"{supported} [SRC:1]. The fictitious blue register was missing [SRC:?].\n\n"
            stream = FixtureStream(
                sse(payload({"content": opening + last})) + sse(payload({"content": " [SRC:1]."}, finish_reason="stop")),
            )
            self.completions = [completion(stream), dropped_repair(1)]
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(FULL_TURN).encode(),
                self.headers(self.settings), "2.4",
            )
            delivered: list[bytes] = []
            blocked: list[bytes] = []
            full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
            short_name, _, _ = self.opinion_name.partition(" v. ")
            first_paragraph = f"{supported} {full_cite}. {notice.VERIFYING_PLACEHOLDER}\n\n"
            last_paragraph = f"{last} {short_name} [1]."

            async def send(message: Message) -> None:
                body = message.get("body", b"")
                if (
                    hang_up_at == "text" and body.startswith(b"event: text\n")
                    and composed_event_text(event_data(body, "text")) == last_paragraph
                ) or (hang_up_at == "answer" and body.startswith(b"event: answer\n")):
                    blocked.append(body)
                    session.disconnect()
                    await asyncio.Future()
                delivered.append(body)

            async with session.app.router.lifespan_context(session.app):
                await asyncio.wait_for(session.app(session.scope, session.incoming.get, send), timeout=1)

            self.assertTrue(stream.closed)
            (attempted,) = blocked
            paragraphs = [first_paragraph]
            if hang_up_at == "text":
                self.assertEqual(composed_event_text(event_data(attempted, "text")), last_paragraph)
            else:
                paragraphs.append(last_paragraph)
                self.assert_answer_close(
                    event_data(attempted, "answer"),
                    "".join(paragraphs).replace(notice.VERIFYING_PLACEHOLDER, notice.REMOVAL_NOTICE),
                )
            self.assertEqual(
                [composed_event_text(event_data(body, "text")) for body in delivered if body.startswith(b"event: text\n")],
                paragraphs,
            )
            self.assertFalse(any(body.startswith((b"event: answer\n", b"event: failure\n")) for body in delivered))
            row = self.turn_row()
            self.assertEqual(row["outcome"], "disconnected")
            self.assertIsNone(row["misses"])
            report = json.loads(row["gate_report"])
            check = "tag_resolution"
            count = len(paragraphs)
            self.assertEqual(report["tag_resolution"], {"tags": count + 1, "resolved": count, "unresolved": 0, "malformed": 1})
            self.assertEqual((report["citations"]["full"], report["citations"]["short"]), (1, count - 1))
            self.assertEqual(report["hold"], {
                "release_unit": RESEARCH_CONFIG["release_unit"],
                ANALYSIS_REPAIR: RESEARCH_CONFIG[ANALYSIS_REPAIR],
                PARAPHRASE_PINCITE: RESEARCH_CONFIG[PARAPHRASE_PINCITE],
                "lean_rule": lean.LEAN_RULE,
                "lean": {key: dict.fromkeys(lean.LEAN_SHAPES, 0) for key in ("read", "removed")},
                "heading_rule": HEADING_RULE,
                "headings": {"shown": 0, "dropped": 0, "removed": 0},
                "paragraphs_released": count, "sentences_checked": count + 1,
                "source_claims": count + 1, "source_claims_shown": count,
                "kinds": {"source_claim": count + 1, "user_fact": 0, "analysis": 0},
                "sentences": {"held": 1, "repaired": 0, "removed": 0},
                "checks": expected_hold_checks(held=1),
                "entries": [{
                    "position": {"paragraph": 1, "sentence": 2}, "check": check, "reason": "malformed",
                    "quotation": None, "tag_numbers": [], "chunk_ids": [], "end": None,
                }],
                "entries_truncated": False,
            })
            self.assert_research_audit(row, sent_count=sum(body.startswith(b"event: passage\n") for body in delivered))

        for hang_up_at in ("text", "answer"):
            with self.subTest(hang_up_at=hang_up_at):
                asyncio.run(run(hang_up_at))

    def test_hang_up_during_repair_closes_the_response_and_keeps_the_attempt(self) -> None:
        """A disconnect keeps the delivered placeholder and counts the interrupted call."""

        async def run() -> None:
            text = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]."
            answer_stream = FixtureStream(sse(payload({"content": text}, finish_reason="stop")))
            repair_stream = WaitingStream(b'{"choices":')
            self.completions = [completion(answer_stream), completion(repair_stream, content_type="application/json")]
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(FULL_TURN).encode(),
                self.headers(self.settings), "2.4",
            )
            delivered: list[bytes] = []
            async with session:
                start = await session.next_message()
                self.assertEqual(start["status"], 200)
                while True:
                    message = await session.next_message()
                    self.assertTrue(message.get("more_body"))
                    body = message["body"]
                    delivered.append(body)
                    if body.startswith(b"event: phase\n") and event_data(body, "phase")["stage"] == "repair":
                        self.assertEqual(event_data(body, "phase"), {"stage": "repair", "sent": 1, "line": REPAIR_ONE_LINE})
                        break
                await asyncio.wait_for(repair_stream.waiting.wait(), timeout=1)
                session.disconnect()
                await session.wait_for_application()
                self.assertTrue(session.outgoing.empty())

            self.assertTrue(answer_stream.closed)
            self.assertTrue(repair_stream.closed)
            full_cite = f"{self.opinion_name} {self.full_date_parenthetical()} [1]"
            self.assertEqual(
                [composed_event_text(event_data(body, "text")) for body in delivered if body.startswith(b"event: text\n")],
                [f"{REPAIR_SUPPORTED} {full_cite}. {notice.VERIFYING_PLACEHOLDER}"],
            )
            self.assertFalse(any(body.startswith((b"event: answer\n", b"event: failure\n")) for body in delivered))
            row = self.turn_row()
            self.assertEqual(row["outcome"], "disconnected")
            self.assertIsNone(row["misses"])
            self.assertGreater(json.loads(row["timings_ms"])["repair"], 0)
            report = json.loads(row["gate_report"])
            self.assertIsNone(report["repair"])
            self.assertEqual(report["hold"]["checks"], expected_hold_checks(held=1))
            self.assertEqual([entry["end"] for entry in report["hold"]["entries"]], [None])
            answer_attempt, repair_attempt = json.loads(row["engine_counters"])
            self.assertEqual(answer_attempt["call"], "answer")
            self.assertEqual(answer_attempt["reasoning_end_marks"], 0)
            arm = RESEARCH_CONFIG[REPAIR_THINKING]
            self.assertEqual(repair_attempt, {
                "call": "repair", "thinking": arm != "off", "thinking_budget": None if arm == "off" else arm,
                "finish_reason": None,
                "prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "reasoning_end_marks": None,
            })
            audit = self.assert_research_audit(row, sent_count=sum(body.startswith(b"event: passage\n") for body in delivered))
            self.assertNotIn(REPAIR_HELD, repr(row))
            self.assertNotIn(REPAIR_HELD, repr(audit))

        asyncio.run(run())

    def test_hang_up_cancels_the_stream_and_waits_for_shielded_close(self) -> None:
        async def run(spec_version: str) -> None:
            opening = f"{NEUTRAL_SENTENCE}[SRC:1]\n\n"
            sentence = NEUTRAL_SENTENCE.rstrip()
            clean = sentence + "\n\n"
            bare = f"{self.opinion_name} {self.full_date_parenthetical()}"
            span = sentence_payload(clean, "source_claim", citations=(placed_citation(bare, len(sentence)),))
            stream = WaitingStream(sse(with_usage(
                payload({"content": opening + OPEN_TEXT[:guardrail.LAG_CHARS]}),
                {"prompt_tokens": 48, "completion_tokens": 16},
            )))
            self.completions = [completion(stream)]
            session = ASGISession(
                self.app(self.settings), "POST", "/turn", json.dumps(FULL_TURN).encode(),
                self.headers(self.settings), spec_version,
            )
            async with session, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=session.app), base_url="http://fixture-api",
            ) as client:
                self.metrics_before = await scrape_metrics(client)
                start = await session.next_message()
                self.assertEqual(start["type"], "http.response.start")
                sent_count = 0
                while True:
                    message = await session.next_message()
                    self.assertTrue(message.get("more_body"))
                    body = message["body"]
                    if body.startswith(b"event: text\n"):
                        self.assertEqual(event_data(body, "text"), {
                            "text": clean, "sentences": [span],
                        })
                        break
                    sent_count += body.startswith(b"event: passage\n")
                await asyncio.wait_for(stream.waiting.wait(), timeout=1)
                session.disconnect()
                await session.wait_for_application()
                self.metrics_after = await scrape_metrics(client)
                self.assertTrue(stream.closed)
                self.assertTrue(session.outgoing.empty())
                row = self.turn_row()
                self.assertEqual(row["outcome"], "disconnected")
                self.assert_first_hit_report(row)
                self.assert_research_audit(row, sent_count=sent_count)
                self.assertEqual(json.loads(row["engine_counters"]), [{
                    "call": "answer", "thinking": False, "thinking_budget": None, "finish_reason": None,
                    "prompt_tokens": 48, "completion_tokens": 16, "reasoning_tokens": None, "reasoning_end_marks": 0,
                }])
                timings = json.loads(row["timings_ms"])
                self.assert_turn_metrics(row, (
                    (measures.RETRIEVAL_METRIC, measures.RETRIEVAL_BUCKETS, timings["retrieval"]),
                    (measures.FIRST_PARAGRAPH_METRIC, measures.ANSWER_BUCKETS, timings["first_text"]),
                ))

        for spec_version in ("2.0", "2.4"):
            with self.subTest(spec_version=spec_version):
                asyncio.run(run(spec_version))
                self.assertEqual(self.trips, [])



class AttachmentTurns(TurnEndpointFixture):
    tenant = f"session:{CHAT_ID}"
    document = "feedface" * 8
    route = f"/api/v1/files/{FILE_ID}/process/status"

    def setUp(self) -> None:
        super().setUp()
        self.settings = replace(self.settings, upload_record=replace(self.settings.record, role=UPLOAD_ROLE))
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        citations = freeform.build_citation_evidence((), read_user_details(MESSAGE))
        self.enterContext(patch.object(objects, "read_citation_evidence", AsyncMock(return_value=citations)))
        self.bind_cursor = self.bind_record[1]
        self.bind_cursor.fetchall.return_value = [(self.document, "indexed")]

    def attached(self, *, answer: bool = False) -> dict[str, Any]:
        fields = self.full_matter(only=True, kb=self.tenant) if answer else self.matter_payload(self.tenant)
        del fields["kb_ids"]
        fields["file_ids"] = [FILE_ID]
        self.frontend_replies[self.route] = httpx.Response(200, json={"status": "completed"})
        for point in self.matter_points[self.tenant]:
            point["payload"]["doc_id"] = self.document
        for hit in self.matter_hits[self.tenant]:
            hit["_source"]["doc_id"] = self.document
        self.matter_rows[0]["_source"]["doc_id"] = self.document
        return fields

    def assert_no_session_search(self, response: httpx.Response, **counts: int) -> None:
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(any(key.startswith("matter_") for key in self.requests))
        self.assertEqual(response.json()["provenance"]["filters"]["floor"]["kb_ids"], [])
        expected = {**_NO_FILES, **counts}
        self.assertEqual(response.json()["provenance"]["attachments"], expected)
        self.assertEqual(json.loads(self.turn_row()["provenance"])["attachments"], expected)
        self.assertEqual(response.json()["timings_ms"]["attachments"] > 0, bool(counts))
        self.assertEqual(self.audit_row()["kb_ids"], [])

    def answer_with_indexed_file(self, fields: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Supply the indexed span so the generated answer can cite the file."""

        source = self.matter_rows[0]["_source"]
        chunk, text = source["chunk_id"], source["text"]
        self.upload_rows[0] = (chunk, self.document, *self.upload_rows[0][2:])
        self.upload_names = [(self.document, "Fixture Ledger.xlsx")]
        span = CanonicalSpan(chunk, self.document, 0, len(text), text)
        with patch.object(canonical, "_read_spans", AsyncMock(return_value=({chunk: span}, {}))):
            response = self.request(payload=fields, private_values=(FILE_ID, fields["session_token"]))
        return self.read_events(response)

    def test_indexed_file_filters_both_legs_passages_names_and_audit_to_this_chat(self) -> None:
        fields = self.attached(answer=True)
        emitted = self.answer_with_indexed_file(fields)
        chunk = self.matter_rows[0]["_source"]["chunk_id"]
        self.assertFalse(any(part["kind"] == "attachments" for part in emitted[-1][1]["parts"]))
        self.assert_answer_row(emitted, "complete")
        detail = self.retrieval(emitted)
        self.assertEqual(detail["provenance"]["attachments"], {**_NO_FILES, "named": 1, "searched": 1})
        self.assertGreater(detail["timings_ms"]["attachments"], 0)
        passage, = (data for kind, data in emitted if kind == "passage")
        self.assertEqual(passage["payload"]["authority_tier"], "matter")
        self.assertCountEqual([req.url.path for req in self.frontend_requests], [SESSION_ROUTE, self.route])
        self.bind_cursor.execute.assert_awaited_once_with(attachments._BIND_SQL, (CHAT_ID, FILE_ID, USER_ID))
        self.assertIn(UPLOAD_ROLE, [item.kwargs["user"] for item in self.connect.await_args_list])
        self.assertEqual({key for key in self.requests if key.startswith("matter_")}, {
            f"matter_dense:{self.tenant}", f"matter_lexical:{self.tenant}", "matter_passages", "matter_copies",
        })
        dense = json.loads(self.requests[f"matter_dense:{self.tenant}"].content)
        self.assertEqual(dense["filter"], {"must": [
            {"key": "kb_id", "match": {"any": [self.tenant]}}, {"key": "doc_id", "match": {"any": [self.document]}},
        ]})
        filters = [{"terms": {"kb_id": [self.tenant]}}, {"terms": {"doc_id": [self.document]}}]
        lexical = json.loads(self.requests[f"matter_lexical:{self.tenant}"].content)
        self.assertEqual(lexical["query"]["bool"]["filter"], filters)
        copies = json.loads(self.requests["matter_copies"].content)
        self.assertEqual(copies["query"]["bool"]["filter"], filters)
        passages = json.loads(self.requests["matter_passages"].content)
        self.assertEqual(passages["query"]["bool"]["filter"], [*filters, {"terms": {"chunk_id": [chunk]}}])
        self.assertEqual(self.upload_cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, ([chunk],)), call(NAMES_QUERY, ([self.tenant], [self.document])),
            call(FILE_TYPES_QUERY, ([self.document],)), call(PROPERTIES_QUERY, ([self.tenant], [self.document])),
            call(canonical._MATTER_ANCHORS_SQL, ([chunk],)),
            call(ASSERTED_QUERY, ([self.tenant], [chunk])),
        ])
        audit = self.audit_row()
        self.assertEqual((audit["chat_id"], audit["user_id"], audit["kb_ids"]), (CHAT_ID, USER_ID, [self.tenant]))
        self.assertNotIn(FILE_ID, repr(audit))

    def test_complete_answer_reports_an_unconfirmed_file_beside_a_searched_file(self) -> None:
        fields = self.attached(answer=True)
        other = "fadedbad-0000-4000-8000-000000000002"
        fields["file_ids"] = [FILE_ID, other]
        self.frontend_replies[self.route.replace(FILE_ID, other)] = httpx.Response(404)
        emitted = self.answer_with_indexed_file(fields)
        self.assert_answer_row(emitted, "complete")
        answer = emitted[-1][1]
        part, = (item for item in answer["parts"] if item["kind"] == "attachments")
        self.assertEqual(part, {"kind": "attachments", "text": "1 attached file could not be read and was not searched."})
        self.assertNotIn(part["text"], answer["text"])
        self.assertNotIn(other, repr(answer))

    def test_abstention_and_direct_empty_result_carry_only_the_file_notice(self) -> None:
        self.empty_retrieval_legs()
        fields = self.attached()
        del fields["stop_after"]
        self.bind_cursor.fetchall.return_value = [(None, "unrecorded")]
        self.frontend_replies[self.route] = httpx.Response(200, json={"status": "pending"})
        for end in ("abstained", "complete"):
            with self.subTest(end=end):
                if end == "complete":
                    self.plan_reply = httpx.Response(200, json=planner_completion(intent="existence"))
                    fields["overrides"]["query_plan"] = "on"
                response = self.request(payload=fields, numbered_legs=end == "complete", private_values=(FILE_ID,))
                emitted = self.read_events(response)
                self.assert_answer_row(emitted, end)
                self.assertEqual([kind for kind, _ in emitted], ["phase", "answer"])
                answer = emitted[-1][1]
                self.assertEqual(answer["sentences"], [])
                self.assertEqual(answer["parts"], [{
                    "kind": "attachments",
                    "text": "1 attached file is still being prepared and was not searched for this answer. Ask again in a moment.",
                }])
                self.assertNotIn("attached file", answer["text"])
                self.assertFalse(self.answer_requests())

    def test_an_earlier_binding_grants_nothing_in_another_chat_or_after_confirmation_is_lost(self) -> None:
        fields = self.attached()
        first = self.request(payload=fields)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertIn(f"matter_dense:{self.tenant}", self.requests)
        other = self.request(payload={**RETRIEVE, "session_token": fields["session_token"]}, chat_id="fixture-other-chat")
        self.assert_no_session_search(other)
        self.assertEqual(self.audit_row()["chat_id"], "fixture-other-chat")
        self.frontend_replies[self.route] = httpx.Response(404)
        self.assert_no_session_search(self.request(payload=fields), named=1, unconfirmed=1)
        self.bind_cursor.execute.assert_awaited_once()

    def test_a_file_indexed_during_the_wait_is_counted_in_the_reply_and_the_row(self) -> None:
        fields = self.attached()
        self.bind_cursor.fetchall.side_effect = [[(self.document, "pending")], [(self.document, "indexed")]]
        pause = AsyncMock()
        with patch.object(attachments, "bind", new=partial(attachments.bind, sleep=pause)):
            response = self.request(payload=fields, private_values=(FILE_ID,))
        self.assertEqual(response.status_code, 200, response.text)
        pause.assert_awaited_once_with(attachments.ATTACHMENT_POLL_INTERVAL_SECONDS)
        self.assertIn(f"matter_dense:{self.tenant}", self.requests)
        body = response.json()
        expected = {**_NO_FILES, "named": 1, "searched": 1}
        self.assertEqual(body["provenance"]["attachments"], expected)
        elapsed = body["timings_ms"]["attachments"]
        self.assertGreater(elapsed, 0)
        self.assertLessEqual(elapsed, body["timings_ms"]["total"])
        row = self.turn_row()
        self.assertEqual(json.loads(row["provenance"])["attachments"], expected)
        self.assertEqual(json.loads(row["timings_ms"])["attachments"], elapsed)

    def test_an_unrecorded_file_leaves_the_turn_standing(self) -> None:
        fields = self.attached()
        self.bind_cursor.fetchall.return_value = [(None, "unrecorded")]
        self.assert_no_session_search(self.request(payload=fields), named=1, unmapped=1)
        self.bind_cursor.execute.assert_awaited_once()

    def test_generation_failure_cancels_and_closes_the_overlapping_bind(self) -> None:
        started = asyncio.Event()

        async def blocked(*args: object) -> None:
            started.set()
            await asyncio.Future()

        async def no_generation(*args: object, **kwargs: object) -> None:
            await asyncio.wait_for(started.wait(), timeout=1)
            raise TurnFailure(State.NO_LIVE_GENERATION)

        self.bind_cursor.execute.side_effect = blocked
        with patch.object(endpoint, "read_generation", side_effect=no_generation):
            response = self.request(payload=self.attached())
        self.assert_refused(response, 503, "no_live_generation")
        self.bind_record[0].close.assert_awaited_once()
        self.assertEqual(self.requests, {})

    def test_bind_failure_refuses_before_any_search_and_keeps_the_pinned_generation(self) -> None:
        fields = self.attached()
        self.bind_cursor.execute.side_effect = OperationalError("Fictitious bind failure")
        response = self.request(payload=fields, private_values=(FILE_ID,))
        self.assert_refused(response, 503, "record_unavailable", "attachments", pinned=True)
        row = self.assert_failed_row("record_unavailable", "attachments")
        self.assertGreater(json.loads(row["timings_ms"])["attachments"], 0)
        self.assertEqual(self.requests, {})
        self.assertEqual(self.audit_row()["kb_ids"], [])

    def test_missing_or_malformed_chat_refuses_before_caller_admission(self) -> None:
        fields = self.attached()
        for chat in (None, "", "local:fixture-draft", "fixture:outside", "x" * 129):
            with self.subTest():
                response = self.request(payload=fields, chat_id=chat)
                self.assert_refused(response, 400, "invalid_request", "file_ids")
                self.assertFalse(self.frontend_requests)
                self.connect.assert_not_called()
                self.audit_connect.assert_not_called()
                self.bind_cursor.execute.assert_not_awaited()

    def test_frozen_evidence_excludes_file_reads_and_binding(self) -> None:
        fields = {**FULL_TURN, "evidence": frozen_evidence_fixture(), "file_ids": [FILE_ID]}
        response = self.request(payload=fields)
        self.assert_refused(response, 400, "invalid_request", "evidence")
        self.assertFalse(self.frontend_requests)
        self.connect.assert_not_called()
        self.audit_connect.assert_not_called()

    def test_a_frozen_turn_skips_the_binding_task_even_without_a_chat(self) -> None:
        fields = {**FULL_TURN, "evidence": frozen_evidence_fixture()}
        self.completions = [completion(FixtureStream(with_finishing_delta(self.capture, suffix=" [SRC:1]")))]
        with patch.object(attachments, "bind", new_callable=AsyncMock) as bind:
            response = self.request(payload=fields, chat_id=None)
        self.assertEqual(response.status_code, 200)
        bind.assert_not_called()
        self.assertFalse(self.frontend_requests)
        self.connect.assert_not_called()


class CarryFixture(TurnEndpointFixture):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(objects, "extract_objects", AsyncMock(return_value=objects.TurnExtraction((), ()))))
        self.enterContext(patch.object(carry, "read_thread", new=partial(carry.read_thread, row_wait=0)))
        self.pincites, majority, dissent = self.pincite_turn_fixture()
        self.own_doc = dissent
        self.carried_doc = {
            **majority, "_source": {
                **majority["_source"], "court": self.opinion_court, "precedential": self.opinion_precedential,
                "dupe_cluster": majority["_id"], "boilerplate": False,
            },
        }
        self.own_id = dissent["_id"]
        self.carried_id = majority["_id"]
        self.carried_docs[self.carried_id] = self.carried_doc
        self.search_doc(self.own_doc)
        self.parent_id = "fictitious-parent-answer"
        self.parent_rows[(CHAT_ID, self.parent_id)] = [([self.carried_id], None, [])]
        self.followup = {**FULL_TURN, "parent_message_id": self.parent_id}
        self.own_draft = self.pincites["draft"].split("\n\n")[-1].replace("[SRC:2]", "[SRC:1]")

    def search_doc(self, doc: dict[str, Any]) -> None:
        self.lexical_candidates((doc["_id"],))
        lexical_reply = self.upstream_replies[self.lexical_path]
        assert isinstance(lexical_reply, dict)
        lexical_reply["hits"]["hits"][0]["_source"].update({
            "court": self.opinion_court, "precedential": self.opinion_precedential,
        })
        self.upstream_replies[self.mget_path] = {"docs": [doc]}

    def carry_events(self, response: httpx.Response) -> list[tuple[str, dict[str, Any]]]:
        mget = self.upstream_replies[self.mget_path]
        assert isinstance(mget, dict)
        sources = {doc["_id"]: doc["_source"] for doc in mget["docs"]}
        sources.update({identifier: doc["_source"] for identifier, doc in self.carried_docs.items() if doc.get("found")})
        return self.read_events(response, passage_sources=sources)

    def answer_turn(self, fields: dict[str, object], draft: str | None = None) -> list[tuple[str, dict[str, Any]]]:
        self.completions = [completion(FixtureStream(sse(payload({"content": draft or self.own_draft}, finish_reason="stop"))))]
        return self.carry_events(self.request(payload=fields))

    def assert_carry(self, reply: dict[str, Any], state: str, ids: Sequence[str], *, seated: int = 0,
                     excluded: Mapping[str, int] | None = None, matter_ids: Sequence[str] = ()) -> None:
        expected = {
            "state": state, "thread_size": len(ids), "seated": seated,
            "left_out": {reason: (excluded or {}).get(reason, 0) for reason in carry.LEFT_OUT_REASONS},
        }
        self.assertEqual(reply["provenance"]["carry"], expected)
        row = self.turn_row()
        self.assertEqual(json.loads(row["provenance"])["carry"], {
            **expected, "held_ids": list(ids), "held_matter_ids": list(matter_ids),
        })
        for identifier in ids:
            self.assertNotIn(identifier, repr(reply["provenance"]))
            for record in self.request_logs:
                self.assertNotIn(identifier, record.getMessage())
                self.assertNotIn(identifier, repr(checked_log_fields(record)))
        self.assertEqual(json.loads(row["timings_ms"])["carry"], reply["timings_ms"]["carry"])


class CarryTurns(CarryFixture):
    def test_followup_without_a_grant_keeps_the_parent_matter_chunk_out_of_both_stores(self) -> None:
        source = turn_fixture("matter-passages.json")["hits"]["hits"][0]["_source"]
        identifier = later_copy_fixture_id(source["chunk_id"])
        self.parent_rows[(CHAT_ID, self.parent_id)] = [([identifier], None, [identifier])]
        emitted = self.answer_turn(self.followup)
        reply = self.retrieval(emitted)
        self.assert_carry(reply, "cited", (identifier,), matter_ids=(identifier,), excluded={"outside_grant": 1})
        self.assertEqual([hit["chunk_id"] for hit in reply["final_set"]], [self.own_id])
        self.assertNotIn("carry_mget", self.requests)
        self.assertNotIn(identifier, self.requests[self.mget_path].content.decode())
        self.assertFalse(any(key.startswith("matter_") for key in self.requests))
        self.matters_record[1].execute.assert_not_awaited()
        self.bound[1].execute.assert_not_awaited()
        self.assertNotIn(source["text"], repr(emitted))
        self.assertNotIn(source["text"], repr(self.legal_request_messages()))

    def matter_followup(self, kb: str = KB_ID) -> tuple[dict[str, Any], dict[str, Any]]:
        fields = self.matter_payload(kb)
        del fields["stop_after"]
        self.matter_points[kb].clear()
        self.matter_hits[kb].clear()
        source = self.matter_rows[0]["_source"]
        source.update(chunk_id=later_copy_fixture_id(source["chunk_id"]), dupe_cluster="fixture-ledger", boilerplate=False)
        self.upstream_replies["matter_carry"] = {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": self.matter_rows}}
        self.parent_rows[(CHAT_ID, self.parent_id)] = [([source["chunk_id"]], None, [source["chunk_id"]])]
        self.bound[1].fetchall.return_value = [(source["doc_id"], None)]
        return {**self.followup, **fields}, source

    def assert_matter_carry_read(self, identifier: str, kb: str) -> None:
        request = self.requests["matter_carry"]
        self.assertEqual(request.url.path, self.matter_lexical_path)
        self.assertEqual(json.loads(request.content)["query"]["bool"]["filter"], [
            {"terms": {"kb_id": [kb]}}, {"terms": {"chunk_id": [identifier]}},
        ])
        self.assertNotIn("carry_mget", self.requests)
        self.assertNotIn(identifier, self.requests[self.mget_path].content.decode())

    def test_granted_followup_carries_a_named_matter_passage_and_records_its_tier(self) -> None:
        fields, source = self.matter_followup()
        identifier = source["chunk_id"]
        self.store_upload(source, named=True)
        author = "Fictitious Fern Bell"
        self.upload_properties = [(source["doc_id"], None, author)]
        self.completions = [completion(FixtureStream(sse(payload({"content": self.own_draft}, finish_reason="stop"))))]
        emitted = self.read_events(self.request(payload=fields, answer_values=(source["text"],)))
        row = self.assert_answer_row(emitted, "complete")
        reply = self.retrieval(emitted)
        self.assert_carry(reply, "cited", (identifier,), seated=1, matter_ids=(identifier,))
        self.assert_matter_carry_read(identifier, KB_ID)
        binding = call(NAMES_QUERY, ([KB_ID], [source["doc_id"]]))
        self.assertEqual(self.bound[1].execute.await_args_list, [binding])
        self.bound[0].close.assert_awaited_once()
        self.assertEqual(self.upload_cursor.execute.await_args_list, [
            call(CHUNKS_QUERY, ([identifier],)), binding,
            call(FILE_TYPES_QUERY, ([source["doc_id"]],)), call(PROPERTIES_QUERY, ([KB_ID], [source["doc_id"]])),
            call(canonical._MATTER_ANCHORS_SQL, ([identifier],)),
            call(ASSERTED_QUERY, ([KB_ID], [identifier])),
        ])
        own, carried = reply["final_set"]
        self.assertEqual(own["chunk_id"], self.own_id)
        self.assertEqual((carried["chunk_id"], carried["authority_tier"], carried["seat"]), (identifier, "matter", "carried"))
        self.assertEqual(json.loads(row["evidence"]), reply["final_set"])
        self.assertEqual(reply["provenance"]["matters"]["by_kb"][KB_ID]["final_hits"], 0)
        passage, = (data for kind, data in emitted if kind == "passage" and data["chunk_id"] == identifier)
        self.assertEqual(passage["citation"], f"Fixture (private) / Ledger.xlsx [matter] [{carried['number']}]")
        self.assertEqual(passage["document"], source["text"])
        self.assertEqual((passage["payload"]["file_type"], passage["payload"]["source_facts"]), (None, []))
        self.assertIsNone(passage["payload"]["file_created"])
        self.assertEqual(passage["payload"]["file_author"], author)
        self.assertNotIn(author, repr(row))
        self.assertIn(f"{passage['attribution']} | Cited earlier in this conversation", self.legal_request_messages()[-1]["content"])

    def test_another_grant_returns_no_chunk_and_skips_the_binding_read(self) -> None:
        other = "fixture-unrelated"
        fields, source = self.matter_followup(other)
        identifier = source["chunk_id"]
        self.matter_rows.clear()
        emitted = self.answer_turn(fields)
        self.assert_answer_row(emitted, "complete")
        self.assert_carry(self.retrieval(emitted), "cited", (identifier,), matter_ids=(identifier,), excluded={"outside_grant": 1})
        self.assert_matter_carry_read(identifier, other)
        self.bound[1].execute.assert_not_awaited()
        self.assertNotIn(source["text"], repr(emitted))
        self.assertNotIn(source["text"], repr(self.legal_request_messages()))

    def test_document_mid_removal_drops_out_before_the_span_read(self) -> None:
        fields, source = self.matter_followup()
        identifier = source["chunk_id"]
        self.bound[1].fetchall.return_value = []
        emitted = self.answer_turn(fields)
        self.assert_answer_row(emitted, "complete")
        reply = self.retrieval(emitted)
        self.assert_carry(reply, "cited", (identifier,), matter_ids=(identifier,), excluded={"outside_grant": 1})
        self.assertEqual([hit["chunk_id"] for hit in reply["final_set"]], [self.own_id])
        self.bound[1].execute.assert_awaited_once_with(NAMES_QUERY, ([KB_ID], [source["doc_id"]]))
        self.assertNotIn(source["text"], repr(emitted))
        self.assertNotIn(source["text"], repr(self.legal_request_messages()))

    def test_held_matter_passage_is_seated_when_the_next_turn_grants_its_base(self) -> None:
        fields, source = self.matter_followup()
        identifier = source["chunk_id"]
        first = self.request(payload={**self.followup, "message_id": "fixture-middle", "stop_after": "retrieve"}).json()
        self.assert_carry(first, "cited", (identifier,), matter_ids=(identifier,), excluded={"outside_grant": 1})
        middle = self.turn_row()
        held = json.loads(middle["provenance"])["carry"]
        self.parent_rows[(CHAT_ID, middle["message_id"])] = [(None, held["held_ids"], held["held_matter_ids"])]
        reply = self.request(payload={**fields, "parent_message_id": middle["message_id"], "stop_after": "retrieve"}).json()
        self.assert_carry(reply, "held", (identifier,), matter_ids=(identifier,), seated=1)
        self.assertEqual(reply["final_set"][-1]["chunk_id"], identifier)
        self.assert_matter_carry_read(identifier, KB_ID)

    def test_matter_search_failure_refuses_under_carry_before_checking_bindings(self) -> None:
        fields, source = self.matter_followup()
        self.upstream_replies["matter_carry"] = httpx.ConnectError(source["text"])
        response = self.request(payload=fields)
        self.assert_refused(response, 503, "store_unavailable", "carry", pinned=True)
        self.assert_failed_row("store_unavailable", "carry")
        self.bound[1].execute.assert_not_awaited()

    def test_binding_failure_refuses_under_carry_before_generation(self) -> None:
        fields, source = self.matter_followup()
        self.bound[1].execute.side_effect = OperationalError(source["doc_id"])
        response = self.request(payload=fields)
        self.assert_refused(response, 503, "record_unavailable", "carry", pinned=True)
        self.assert_failed_row("record_unavailable", "carry")
        self.bound[0].close.assert_awaited_once()
        self.assertEqual(self.engine_requests, [])

    def test_a_carried_passage_is_read_seated_displayed_and_verified(self) -> None:
        treatment = turn_fixture("cluster-treatment.json")
        flagged, unchecked = (treatment["clusters"][key] for key in ("pattern", "unchecked"))
        treatment_row = next(row for row in treatment["rows"] if row["cluster_id"] == flagged)
        self.treatment_rows = ((flagged, treatment_row["state"], treatment_row["signals"]),)
        self.treatment_opinions = {
            item["doc_id"]: (item["doc_id"], item["case_name"], item["court"], date.fromisoformat(item["decided_date"]),
                             item["decided_date_is_approximate"], item["decided_date_contradicted"], None)
            for item in treatment["opinions"]
        }
        self.opinion_cluster_ids = {
            self.own_doc["_source"]["doc_id"]: unchecked, self.carried_doc["_source"]["doc_id"]: flagged,
        }
        draft = self.pincites["draft"].split("\n\n")[0].replace("[SRC:1]", "[SRC:2]")
        emitted = self.answer_turn(self.followup, draft)
        row = self.assert_answer_row(emitted, "complete")
        retrieval = self.retrieval(emitted)
        self.assertEqual(self.parent_reads, [(CHAT_ID, self.parent_id)])
        self.assertEqual(json.loads(self.requests[self.mget_path].content)["docs"][0]["_id"], self.own_id)
        self.assertEqual([doc["_id"] for doc in json.loads(self.requests["carry_mget"].content)["docs"]], [self.carried_id])
        own, hit = retrieval["final_set"]
        self.assertEqual((own["chunk_id"], own["number"], hit["chunk_id"], hit["number"], hit["seat"]),
                         (self.own_id, 1, self.carried_id, 2, "carried"))
        entry, appended = retrieval["pool"]
        self.assertEqual((entry["chunk_id"], appended["chunk_id"], appended["pool_rank"], appended["rank"], appended["reserved"]),
                         (self.own_id, self.carried_id, entry["pool_rank"] + 1, entry["pool_rank"] + 1, "carried"))
        self.assertEqual((appended["leg_ranks"], appended["stage2_score"], appended["score"]), ({}, None, 0.0))
        self.assertEqual(retrieval["provenance"]["support"]["count"], 1)
        self.assertEqual(retrieval["support_level"], "thin")
        self.assert_carry(retrieval, "cited", (self.carried_id,), seated=1)
        self.assertGreater(retrieval["timings_ms"]["carry"], 0)
        self.assertEqual(json.loads(row["pool"]), retrieval["pool"])
        self.assertEqual(json.loads(row["evidence"]), retrieval["final_set"])
        first_passage, carried_passage = (data for kind, data in emitted if kind == "passage")
        self.assertEqual((first_passage["number"], carried_passage["number"]), (1, 2))
        self.assertEqual(carried_passage["payload"]["seat"], "carried")
        self.assertEqual(carried_passage["document"], self.carried_doc["_source"]["text"])
        self.assertEqual(carried_passage["risk_state"], treatment_row["state"])
        retrieve_phase, generate_phase = (data for kind, data in emitted if kind == "phase")
        self.assertEqual(retrieve_phase["line"], f"Searched {self.lockfile} · 1 passage · 1 from the last answer")
        self.assertEqual(generate_phase["line"], "Writing the answer from 2 passages")
        user = self.legal_request_messages()[-1]["content"]
        marker, = (line for line in user.splitlines() if line.startswith("[SRC:2] "))
        self.assertTrue(marker.endswith(f" | Treatment signal: {carried_passage['risk_state']} "
                                        f"{carried_passage['risk_parenthetical']} | Cited earlier in this conversation"))
        self.assertIn(
            "Passage 2 was cited earlier in this conversation and is not among those selected for this question. "
            "Use it only where the question concerns it.", user,
        )
        report = json.loads(row["gate_report"])
        self.assertEqual(report["quotes"]["passed"], 1)
        self.assertEqual(report["tag_resolution"]["resolved"], 1)
        self.assertEqual(report["citations"]["risk"], {treatment_row["state"]: 1})
        self.assertEqual(report["citations"]["pincite_hits"], [
            {"number": 2, "chunk_id": self.carried_id, "pincites": {"pinned": 1}},
        ])
        cited, = (cite for span in emitted[-1][1]["sentences"] for cite in span["citations"])
        self.assertEqual(cited["passage"], 2)
        self.assertIn(self.pincites["page_rows"][0][0], cited["text"])
        self.assertIn(carried_passage["risk_parenthetical"], cited["text"])

    def test_on_and_off_leave_own_evidence_and_support_equal_and_off_uses_today_prompt(self) -> None:
        on = self.retrieval(self.answer_turn(self.followup))
        self.assert_carry(on, "cited", (self.carried_id,), seated=1)
        off = self.retrieval(self.answer_turn({**self.followup, "overrides": {"carry.last_answer": "off"}}))
        self.assert_carry(off, "off", ())
        self.assertEqual(self.parent_reads, [])
        self.assertNotIn("carry_mget", self.requests)
        off_messages = self.legal_request_messages()
        off_request = self.engine_requests[-1].content
        self.assertEqual(on["final_set"][:len(off["final_set"])], off["final_set"])
        self.assertEqual(on["pool"][:len(off["pool"])], off["pool"])
        for key in ("final_set", "support", "fusion", "rerank"):
            self.assertEqual(on["provenance"][key], off["provenance"][key])
        self.assertEqual(on["support_level"], off["support_level"])

        baseline = self.retrieval(self.answer_turn(FULL_TURN))
        self.assert_carry(baseline, "no_parent", ())
        self.assertEqual(self.parent_reads, [])
        self.assertEqual(self.legal_request_messages(), off_messages)
        self.assertEqual(self.engine_requests[-1].content, off_request)
        hits = [self.prompt_hit(hit, self.own_doc["_source"]) for hit in baseline["final_set"]]
        self.assertEqual(off_messages, legal_messages(
            MESSAGE, hits, PromptProvenance((self.lockfile,), "off"), version=RELEASE, support_level=baseline["support_level"],
        ))
        self.assertNotIn("Cited earlier in this conversation", repr(off_messages))

    def test_unsupported_subject_abstains_and_keeps_the_thread(self) -> None:
        self.empty_retrieval_legs()
        new_subject = "What rules govern the fictitious harbour's mooring permits?"
        emitted = self.carry_events(self.request(
            payload={**self.followup, "message": new_subject}, private_values=(new_subject,),
        ))
        self.assertEqual([kind for kind, _ in emitted], ["phase", "answer"])
        self.assert_answer_row(emitted, "abstained")
        reply = self.retrieval(emitted)
        self.assertEqual((reply["support_level"], reply["final_set"]), ("none", []))
        self.assert_carry(reply, "cited", (self.carried_id,))
        self.assertNotIn("carry_mget", self.requests)
        self.assertNotIn(self.mget_path, self.requests)
        self.assertEqual(self.engine_requests, [])

    def test_empty_parent_citations_pass_the_held_thread_through(self) -> None:
        self.parent_rows[(CHAT_ID, self.parent_id)] = [([], [self.carried_id], [])]
        reply = self.request(payload={**self.followup, "stop_after": "retrieve"}).json()
        self.assertEqual(reply["final_set"][-1]["chunk_id"], self.carried_id)
        self.assert_carry(reply, "held", (self.carried_id,), seated=1)

    def test_parent_id_selects_the_branch_and_chat_id_binds_the_read(self) -> None:
        alternate = turn_fixture("passages-mget.json")["docs"][1]
        identifier = alternate["_id"]
        alternate["_source"].update({
            "court": self.opinion_court, "precedential": self.opinion_precedential,
            "dupe_cluster": identifier, "boilerplate": False,
        })
        self.carried_docs[identifier] = alternate
        second_parent = "fictitious-second-parent"
        self.parent_rows[(CHAT_ID, second_parent)] = [([identifier], None, [])]
        for parent, expected in ((self.parent_id, self.carried_id), (second_parent, identifier)):
            with self.subTest(parent=parent):
                result = self.request(payload={**RETRIEVE, "parent_message_id": parent}).json()
                self.assertEqual(self.parent_reads, [(CHAT_ID, parent)])
                self.assertEqual(result["final_set"][-1]["chunk_id"], expected)
                self.assert_carry(result, "cited", (expected,), seated=1)
        chat_id = "fictitious-other-chat"
        result = self.request(payload={**RETRIEVE, "parent_message_id": second_parent}, chat_id=chat_id).json()
        self.assertEqual(self.parent_reads, [(chat_id, second_parent)])
        self.assert_carry(result, "no_row", ())
        self.assertNotIn("carry_mget", self.requests)

    def test_missing_row_keeps_the_answer_and_prompt(self) -> None:
        baseline = self.answer_turn(FULL_TURN)
        messages = self.legal_request_messages()
        self.parent_rows.clear()
        emitted = self.answer_turn(self.followup)
        self.assert_carry(self.retrieval(emitted), "no_row", ())
        self.assertEqual(self.legal_request_messages(), messages)
        self.assertEqual(composed_event_text(emitted[-1][1]), composed_event_text(baseline[-1][1]))
        self.assertNotIn("carry_mget", self.requests)

    def test_parent_and_passage_read_failures_refuse_before_stream(self) -> None:
        async def stall(*_args: object) -> object:
            return await asyncio.Future()

        for parent, passage_reply, state, status in (
            (OperationalError(self.carried_id), None, "record_unavailable", 503),
            ([(["bad-chunk-id"], None, [])], None, "record_reply_invalid", 502),
            ("late", None, "retrieval_timeout", 504),
            (None, httpx.ConnectError(self.carried_id), "store_unavailable", 503),
            (None, {}, "store_reply_invalid", 502),
        ):
            with self.subTest(state=state):
                self.parent_rows[(CHAT_ID, self.parent_id)] = [([self.carried_id], None, [])] if parent is None else parent
                late = parent == "late"
                with (
                    patch.object(self, "parent_reply", side_effect=stall) if late else nullcontext(),
                    patch.object(carry, "read_thread", new=partial(carry.read_thread, timeout=0)) if late else nullcontext(),
                    patch.dict(self.upstream_replies, {"carry_mget": passage_reply}) if passage_reply is not None else nullcontext(),
                ):
                    response = self.request(payload=self.followup)
                self.assert_refused(response, status, state, "carry", pinned=True)
                row = self.assert_failed_row(state, "carry")
                self.assertEqual(self.engine_requests, [])
                self.assertNotIn(self.carried_id, response.text)
                for record in self.request_logs:
                    self.assertNotIn(self.carried_id, record.getMessage())
                    self.assertNotIn(self.carried_id, repr(checked_log_fields(record)))
                connection, _ = self.parent_connections[0]
                connection.close.assert_awaited_once()
                self.assertGreater(json.loads(row["timings_ms"])["carry"], 0)
                detail = json.loads(row["provenance"])
                if parent is None:
                    self.assertEqual(detail["carry"], {
                        "state": "cited", "thread_size": 1, "held_ids": [self.carried_id], "held_matter_ids": [],
                    })
                else:
                    self.assertNotIn("carry", detail)
                    self.assertNotIn("carry_mget", self.requests)

    def test_followup_reads_a_previous_turn_that_appears_on_the_second_poll(self) -> None:
        first = self.answer_turn({**FULL_TURN, "message_id": self.parent_id})
        row = self.assert_answer_row(first, "complete")
        cited = [hit["chunk_id"] for hit in json.loads(row["gate_report"])["citations"]["pincite_hits"]]
        self.assertEqual(cited, [self.own_id])
        self.search_doc(self.carried_doc)
        self.carried_docs[self.own_id] = {
            **self.own_doc, "_source": {**self.own_doc["_source"], "court": self.opinion_court,
                                      "precedential": self.opinion_precedential, "dupe_cluster": self.own_id, "boilerplate": False},
        }
        ticks = iter((0.0, carry.CARRY_ROW_WAIT_SECONDS / 2))
        with (
            patch.object(self, "parent_reply", side_effect=[[], [(cited, None, [])]]),
            patch.object(carry, "read_thread", new=partial(
                carry.read_thread, clock=ticks.__next__, row_wait=carry.CARRY_ROW_WAIT_SECONDS,
            )),
            patch.object(carry, "CARRY_POLL_INTERVAL_SECONDS", 0.0),
        ):
            reply = self.request(payload={**self.followup, "stop_after": "retrieve"}).json()
        self.assertEqual(self.parent_reads, [(CHAT_ID, self.parent_id)] * 2)
        (connection, cursor), = self.parent_connections
        self.assertEqual(cursor.execute.await_count, 2)
        connection.close.assert_awaited_once()
        self.assertEqual(reply["final_set"][-1]["chunk_id"], self.own_id)
        self.assert_carry(reply, "cited", cited, seated=1)

    def test_early_extraction_failure_waits_for_parent_and_keeps_the_first_failure(self) -> None:
        self.search_doc(self.carried_doc)
        first = self.answer_turn(
            {**FULL_TURN, "message_id": self.parent_id}, self.pincites["draft"].split("\n\n")[0],
        )
        first_row = self.assert_answer_row(first, "complete")
        cited = [hit["chunk_id"] for hit in json.loads(first_row["gate_report"])["citations"]["pincite_hits"]]
        self.assertEqual(cited, [self.carried_id])
        self.search_doc(self.own_doc)
        failed_id = "fictitious-failed-followup"
        failed_payload = {**self.followup, "message_id": failed_id}
        failure = TurnFailure(State.EXTRACTION_FAILED, "extraction")
        for read_fails in (False, True):
            async def run(read_fails: bool = read_fails) -> None:
                pending, release, failed = asyncio.Event(), asyncio.Event(), asyncio.Event()

                async def read(*_args: object) -> object:
                    pending.set()
                    await release.wait()
                    if read_fails:
                        raise OperationalError(self.carried_id)
                    return [(cited, None, [])]

                async def extract_message(*_args: object) -> objects.TurnExtraction:
                    await pending.wait()
                    failed.set()
                    raise failure

                with (
                    patch.object(self, "parent_reply", side_effect=read),
                    patch.object(objects, "extract_objects", side_effect=extract_message),
                ):
                    async with ASGISession(
                        self.app(self.settings), "POST", "/turn", json.dumps(failed_payload).encode(),
                        self.headers(self.settings), "2.4",
                    ) as session:
                        try:
                            await asyncio.wait_for(failed.wait(), timeout=1)
                            self.assertTrue(session.outgoing.empty())
                            self.assertFalse(session.application.done())
                        finally:
                            release.set()
                        await session.wait_for_application()
                        start, body = await session.next_message(), await session.next_message()
                        self.assertEqual(start["status"], 500)
                        self.assertEqual(json.loads(body["body"]), failure.to_body())
                        self.assertTrue(session.outgoing.empty())

            with self.subTest(read_fails=read_fails):
                asyncio.run(run())
                row = self.assert_failed_row("extraction_failed", "extraction")
                provenance = json.loads(row["provenance"])
                if read_fails:
                    self.assertNotIn("carry", provenance)
                else:
                    self.assertEqual(provenance["carry"], {
                        "state": "cited", "thread_size": 1, "held_ids": [self.carried_id], "held_matter_ids": [],
                    })
                self.assertGreater(json.loads(row["timings_ms"])["carry"], 0)
                self.assertEqual(self.requests, {})
                self.assertEqual(self.engine_requests, [])
                self.assertEqual(self.parent_reads, [(CHAT_ID, first_row["message_id"])])
                self.parent_connections[0][0].close.assert_awaited_once()
                if not read_fails:
                    self.assertEqual(row["message_id"], failed_id)
                    self.assertIsNone(row["gate_report"])
                    self.parent_rows[(CHAT_ID, failed_id)] = [(None, provenance["carry"]["held_ids"], provenance["carry"]["held_matter_ids"])]
                    reply = self.request(payload={**RETRIEVE, "parent_message_id": failed_id}).json()
                    self.assertEqual(reply["final_set"][-1]["chunk_id"], self.carried_id)
                    self.assert_carry(reply, "held", cited, seated=1)

    def test_disconnect_during_parent_read_closes_and_drains_the_connection(self) -> None:
        async def run() -> None:
            pending, closed = asyncio.Event(), asyncio.Event()
            tasks: list[asyncio.Task[Any]] = []

            async def read(*_args: object) -> object:
                task = asyncio.current_task()
                assert task is not None
                tasks.append(task)
                pending.set()
                try:
                    return await asyncio.Future()
                finally:
                    await asyncio.wait_for(closed.wait(), timeout=1)

            async def close() -> None:
                closed.set()

            with patch.object(self, "parent_reply", side_effect=read):
                async with ASGISession(
                    self.app(self.settings), "POST", "/turn", json.dumps(self.followup).encode(),
                    self.headers(self.settings), "2.4",
                ) as session:
                    await asyncio.wait_for(pending.wait(), timeout=1)
                    connection, _ = self.parent_connections[0]
                    connection.close.side_effect = close
                    session.disconnect()
                    await session.wait_for_application()
                    self.assertTrue(session.outgoing.empty())
                    self.assertTrue(closed.is_set())
                    self.assertTrue(all(task.done() for task in tasks))
                    self.assertFalse(any("read_parent" in getattr(task.get_coro(), "__qualname__", "") for task in asyncio.all_tasks()))
                    connection.close.assert_awaited_once()

        asyncio.run(run())
        row = self.turn_row()
        self.assertEqual(row["outcome"], "disconnected")
        self.assertNotIn("carry", json.loads(row["provenance"]))
        self.assert_research_audit(row)

    def test_frozen_turn_has_no_parent_read_or_carry_provenance_and_today_prompt(self) -> None:
        evidence = frozen_evidence_fixture()
        self.completions = [completion(FixtureStream(with_finishing_delta(self.capture, suffix=" [SRC:1]")))]
        response = self.request(payload={**FULL_TURN, "evidence": evidence})
        emitted = self.read_events(response, passage_sources={item["chunk_id"]: item for item in evidence["passages"]})
        row = self.assert_answer_row(emitted, "complete")
        reply = self.retrieval(emitted)
        self.connect.assert_not_called()
        self.assertEqual(self.parent_reads, [])
        self.assertNotIn("carry", reply["provenance"])
        self.assertNotIn("carry", reply["timings_ms"])
        self.assertNotIn("carry", json.loads(row["provenance"]))
        court_file = read_court_file(self.settings.courts_file)
        hits = [
            EvidenceHit(hit["number"], passage["case_name"], court_file.find_court_name(passage["court_id"]),
                        passage["year"], hit["authority_tier"], passage["section_type"], passage["text"])
            for hit, passage in zip(reply["final_set"], evidence["passages"], strict=True)
        ]
        expected = legal_messages(
            MESSAGE, hits, PromptProvenance(evidence["lockfiles"], "off"), version=RELEASE, support_level=reply["support_level"],
        )
        self.assertEqual(self.legal_request_messages(), expected)

    def test_exclusion_reasons_reach_provenance_with_scope_and_missing_id(self) -> None:
        ghost = later_copy_fixture_id("absent from generation")
        duplicate = later_copy_fixture_id("duplicate of own")
        outside = later_copy_fixture_id("outside scope")
        extra = later_copy_fixture_id("over budget")
        self.carried_docs[duplicate] = {
            **self.carried_doc, "_id": duplicate, "_source": {**self.carried_doc["_source"], "dupe_cluster": self.own_id},
        }
        self.carried_docs[outside] = {
            **self.carried_doc, "_id": outside, "_source": {**self.carried_doc["_source"], "court": "ca1", "dupe_cluster": outside},
        }
        self.carried_docs[extra] = {
            **self.carried_doc, "_id": extra, "_source": {**self.carried_doc["_source"], "dupe_cluster": extra},
        }
        ids = (self.own_id, ghost, duplicate, outside, self.carried_id, extra)
        self.parent_rows[(CHAT_ID, self.parent_id)] = [(list(ids), None, [])]
        budget = self.own_doc["_source"]["token_count"] + self.carried_doc["_source"]["token_count"]
        court = turn_fixture("courts.json")["courts"][self.opinion_court]["name"]
        reply = self.request(payload={
            **self.followup, "message": f"{MESSAGE} in the {court}", "stop_after": "retrieve",
            "overrides": {"context_budget_tokens": budget},
        }).json()
        self.assertEqual([hit["chunk_id"] for hit in reply["final_set"]], [self.own_id, self.carried_id])
        self.assert_carry(reply, "cited", ids, seated=1, excluded={
            "in_set": 1, "not_in_generation": 1, "duplicate": 1, "outside_scope": 1, "budget": 1,
        })
        self.assertEqual([doc["_id"] for doc in json.loads(self.requests["carry_mget"].content)["docs"]], list(ids[1:]))


class CitedCaseTurns(CarryFixture):
    def setUp(self) -> None:
        super().setUp()
        self.carried_doc["_source"]["doc_id"] = later_copy_fixture_id("parent case document")
        self.cited_id = later_copy_fixture_id("dissent in another document")
        self.cited_text = "The fictitious dissent would reverse the order."
        self.cited_doc = {
            **self.own_doc, "_id": self.cited_id, "_source": {
                **self.own_doc["_source"], "doc_id": later_copy_fixture_id("separate dissent document"),
                "text": self.cited_text, "dupe_cluster": self.cited_id, "boilerplate": False,
            },
        }
        self.carried_docs[self.cited_id] = self.cited_doc
        self.case_rows = [
            (self.opinion_cluster_id, [self.carried_id], doc["_source"]["doc_id"], self.opinion_court, [doc["_id"]])
            for doc in (self.carried_doc, self.cited_doc)
        ]
        self.opinion_cluster_ids = {
            self.carried_doc["_source"]["doc_id"]: self.opinion_cluster_id,
            self.cited_doc["_source"]["doc_id"]: self.opinion_cluster_id,
            self.own_doc["_source"]["doc_id"]: self.opinion_cluster_id + 1,
        }
        self.set_case_hits((self.cited_doc,))
        self.enabled = {**self.followup, "overrides": {"carry.cited_cases": "on"}}

    def set_case_hits(self, docs: Sequence[dict[str, Any]]) -> None:
        template = self.groups[0]["hits"][0]
        self.upstream_replies["cited_dense"] = {"status": "ok", "result": {"groups": [
            {"id": doc["_id"], "hits": [{**template, "payload": {
                **template["payload"], "chunk_id": doc["_id"], "dupe_cluster": doc["_source"]["dupe_cluster"],
                "court": self.opinion_court, "precedential": self.opinion_precedential,
            }}]} for doc in docs
        ]}}
        reply = turn_fixture("lexical-collapsed.json")
        lexical_template = reply["hits"]["hits"][0]
        reply["hits"]["hits"] = [
            {**lexical_template, "_id": doc["_id"], "_source": {
                **lexical_template["_source"], "dupe_cluster": doc["_source"]["dupe_cluster"],
                "court": self.opinion_court, "precedential": self.opinion_precedential,
            }} for doc in docs
        ]
        self.upstream_replies["cited_lexical"] = reply
        self.upstream_replies["cited_mget"] = {"docs": list(docs)}

    def store_key(self, request: httpx.Request) -> str:
        path = request.url.path
        if path == self.dense_path and any("has_id" in clause for clause in json.loads(request.content).get("filter", {}).get("must", ())):
            return "cited_dense"
        if path == self.lexical_path and any(
            "doc_id" in clause.get("terms", {}) for clause in json.loads(request.content).get("query", {}).get("bool", {}).get("filter", ())
        ):
            return "cited_lexical"
        if path == self.mget_path:
            docs = json.loads(request.content)["docs"]
            if any(doc["_id"] == self.cited_id and "court" not in doc["_source"] for doc in docs):
                return "cited_mget"
        return super().store_key(request)

    def configure_reranker(self, respond: Callable[[httpx.Request], httpx.Response]) -> None:
        self.rerank_transport = httpx.MockTransport(respond)
        key = self.settings.embed_key_file.with_name("reranker")
        key.write_text("fictitious-cited-case-rerank-key")
        self.settings = replace(self.settings, rerank_url="http://fixture-reranker", rerank_key_file=key)

    def assert_search_failure(self, response: httpx.Response, status: int, state: str) -> None:
        self.assert_refused(response, status, state, "cited_cases", pinned=True)
        row = self.assert_failed_row(state, "cited_cases")
        self.assertGreater(json.loads(row["timings_ms"])["cited_cases"], 0)
        self.assertEqual(self.engine_requests, [])

    def test_off_path_and_no_parent_are_byte_equal_to_the_incumbent(self) -> None:
        cases: tuple[tuple[bool, bool, citedcases.SearchState], ...] = ((True, False, "off"), (False, True, "no_thread"))
        for parent, enabled, state in cases:
            with self.subTest(parent=parent):
                question = self.followup if parent else FULL_TURN
                # The incumbent is a turn that runs no cited-case search: off by name, or with no thread.
                incumbent = {**question, "overrides": {"carry.cited_cases": "off"}} if parent else question
                baseline = self.retrieval(self.answer_turn(incumbent))
                self.assertFalse([key for key in self.requests if key.startswith("cited_")])
                before = {key: request.content for key, request in self.requests.items()}
                engine = [request.content for request in self.engine_requests]
                messages = self.legal_request_messages()
                reply = self.retrieval(self.answer_turn({
                    **question, "overrides": {"carry.cited_cases": "on" if enabled else "off"},
                }))
                self.assertEqual(self.case_reads, [])
                self.assertFalse([key for key in self.requests if key.startswith("cited_")])
                self.assertEqual({key: request.content for key, request in self.requests.items()}, before)
                self.assertEqual([request.content for request in self.engine_requests], engine)
                self.assertEqual(self.legal_request_messages(), messages)
                self.assertEqual(reply["final_set"], baseline["final_set"])
                self.assertEqual(reply["provenance"]["cited_cases"], citedcases.provenance_entry(state))
                self.assertEqual(reply["timings_ms"]["cited_cases"], 0)

    def test_the_separate_dissent_is_seated_quoted_counted_and_kept(self) -> None:
        emitted = self.answer_turn(self.enabled, f'The dissent stated “{self.cited_text}” [SRC:2].')
        row = self.assert_answer_row(emitted, "complete")
        reply = self.retrieval(emitted)
        self.assertEqual(self.case_reads, [([self.carried_id], FICTITIOUS_PIPELINE)])
        self.assertEqual([(hit["chunk_id"], hit["number"], hit["seat"]) for hit in reply["final_set"]], [
            (self.own_id, 1, "score"), (self.cited_id, 2, "cited_case"), (self.carried_id, 3, "carried"),
        ])
        self.assertEqual(reply["provenance"]["support"]["count"], 1)
        self.assertEqual(reply["support_level"], "thin")
        search = reply["provenance"]["cited_cases"]
        self.assertEqual(search, citedcases.provenance_entry(
            "searched", searched=citedcases.SearchSet(
                (self.carried_doc["_source"]["doc_id"], self.cited_doc["_source"]["doc_id"]),
                (self.carried_id, self.cited_id), 1, 0, 0, 0,
            ), dense_returned=1, lexical_returned=1, fused=1, seated=1, appended=1,
        ))
        self.assertEqual(json.loads(row["provenance"])["cited_cases"], search)
        self.assertEqual(json.loads(row["pool"]), reply["pool"])
        self.assertEqual(json.loads(row["evidence"]), reply["final_set"])
        self.assertGreater(reply["timings_ms"]["cited_cases"], 0)
        self.assertEqual(json.loads(row["timings_ms"])["cited_cases"], reply["timings_ms"]["cited_cases"])
        prompt = self.legal_request_messages()[-1]["content"]
        heading, = (line for line in prompt.splitlines() if line.startswith("[SRC:2]"))
        self.assertTrue(heading.endswith(" | From a case cited earlier in this conversation"))
        self.assertLess(prompt.index("Passage 2 is from a case cited earlier"), prompt.index("Passage 3 was cited earlier"))
        retrieve, generate = (data for kind, data in emitted if kind == "phase")
        self.assertEqual(retrieve["line"], f"Searched {self.lockfile} · 1 passage · 1 from cases cited earlier · 1 from the last answer")
        self.assertEqual(generate["line"], "Writing the answer from 3 passages")
        report = json.loads(row["gate_report"])
        self.assertEqual(report["quotes"]["passed"], 1)
        self.assertEqual(report["tag_resolution"]["resolved"], 1)
        self.assertEqual([hit["chunk_id"] for hit in report["citations"]["pincite_hits"]], [self.cited_id])
        self.assertEqual(report["hold"]["sentences"]["removed"], 0)
        self.assertEqual(json.loads(self.requests["cited_dense"].content)["limit"], citedcases.CITED_CASE_LEG_LIMIT)
        self.assertEqual(json.loads(self.requests["cited_lexical"].content)["size"], citedcases.CITED_CASE_LEG_LIMIT)

    def test_changed_subject_keeps_own_and_none_abstains_after_search(self) -> None:
        message = "What rules govern the fictitious harbor permits?"
        baseline = self.retrieval(self.answer_turn({**self.followup, "message": message}))
        enabled = self.retrieval(self.answer_turn({**self.enabled, "message": message}))
        self.assertEqual([hit for hit in enabled["final_set"] if hit["seat"] == "score"],
                         [hit for hit in baseline["final_set"] if hit["seat"] == "score"])
        self.assertEqual(enabled["support_level"], baseline["support_level"])
        self.empty_retrieval_legs()
        score = Mock()
        self.configure_reranker(score)
        emitted = self.carry_events(self.request(payload={**self.enabled, "message": message}))
        reply = self.retrieval(emitted)
        self.assert_answer_row(emitted, "abstained")
        self.assertEqual(reply["final_set"], [])
        self.assertEqual(reply["provenance"]["cited_cases"]["state"], "searched")
        self.assertEqual(reply["provenance"]["cited_cases"]["scored"], 0)
        score.assert_not_called()
        self.assertNotIn("cited_mget", self.requests)
        self.assertEqual(self.engine_requests, [])

    def test_missing_thread_and_scope_with_no_cases_make_no_restricted_requests(self) -> None:
        self.parent_rows.clear()
        reply = self.request(payload={**self.enabled, "stop_after": "retrieve"}).json()
        self.assertEqual(reply["provenance"]["cited_cases"], citedcases.provenance_entry("no_thread"))
        self.assertEqual(self.case_reads, [])
        self.parent_rows[(CHAT_ID, self.parent_id)] = [([self.carried_id], None, [])]
        reply = self.request(payload={
            **self.enabled, "message": f"{MESSAGE} in the First Circuit?", "stop_after": "retrieve",
        }).json()
        self.assertEqual(reply["provenance"]["cited_cases"]["state"], "no_cases")
        assert isinstance(self.case_rows, list)
        self.assertEqual(reply["provenance"]["cited_cases"]["outside_scope"], len(self.case_rows))
        self.assertNotIn("cited_dense", self.requests)
        self.assertNotIn("cited_lexical", self.requests)

    def test_repeat_does_not_fetch_or_rerank_and_one_seat_gate_completes(self) -> None:
        calls: list[dict[str, Any]] = []

        def score(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            calls.append(body)
            return httpx.Response(200, json={"results": [
                {"index": i, "relevance_score": 1.0} for i in range(len(body["documents"]))
            ]})

        self.configure_reranker(score)
        repeated = {**self.cited_doc, "_source": {**self.cited_doc["_source"], "dupe_cluster": self.own_id}}
        self.set_case_hits((repeated,))
        with patch("gideon.api.app.Gate", side_effect=lambda _: rerank.Gate(1)):
            reply = self.request(payload={**self.enabled, "stop_after": "retrieve"}).json()
            self.assertEqual(len(calls), 1)
            self.assertNotIn("cited_mget", self.requests)
            self.assertEqual(reply["provenance"]["cited_cases"]["left_out"]["duplicate"], 1)
            self.set_case_hits((self.cited_doc,))
            calls.clear()
            reply = self.request(payload={**self.enabled, "stop_after": "retrieve"}).json()
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1]["documents"], [self.cited_text])
            self.assertEqual(reply["provenance"]["cited_cases"]["scored"], 1)
            self.assertEqual(reply["final_set"][1]["seat"], "cited_case")
            calls.clear()
            alternate_id = later_copy_fixture_id("another passage of the dissent")
            alternate = {**self.cited_doc, "_id": alternate_id, "_source": {
                **self.cited_doc["_source"], "dupe_cluster": alternate_id,
            }}
            assert isinstance(self.case_rows, list)
            self.case_rows[-1][-1].append(alternate_id)
            self.set_case_hits((alternate, self.cited_doc))
            reply = self.request(payload={
                **self.enabled, "stop_after": "retrieve", "overrides": {"carry.cited_cases": "on", "rerank.stage2": "off"},
            }).json()
            self.assertEqual(calls, [])
            cited_hits = [hit for hit in reply["final_set"] if hit["seat"] == "cited_case"]
            self.assertEqual([hit["chunk_id"] for hit in cited_hits], [alternate_id, self.cited_id])
            self.assertTrue(all(hit["stage2_score"] is None for hit in cited_hits))

    def test_store_failure_inside_the_cited_cases_records_its_cause(self) -> None:
        error = httpx.ConnectError("Fictitious store connection failure at http://store.example.invalid")
        cause = type(error).__name__
        for request_key in ("cited_dense", "cited_lexical", "cited_mget"):
            with self.subTest(request=request_key), patch.dict(self.upstream_replies, {request_key: error}):
                self.assert_search_failure(self.request(payload=self.enabled), 503, "store_unavailable")
                self.assertEqual(self.assert_failed_row("store_unavailable", "cited_cases")["failure_cause"], cause)
                self.assertEqual(
                    self.turn_logs[0].getMessage(),
                    f"state=store_unavailable word=cited_cases generation={self.generation} cause={cause}"
                    f" detail={TurnFailure(State.STORE_UNAVAILABLE).detail}",
                )

    def test_record_and_leg_and_fetch_failures_refuse_under_the_search_word(self) -> None:
        original = self.case_rows
        for rows, status, state in ((OperationalError("fixture-record"), 503, "record_unavailable"),
                                    ([("bad-row",)], 502, "record_reply_invalid")):
            with self.subTest(state=state):
                self.case_rows = rows
                self.assert_search_failure(self.request(payload=self.enabled), status, state)
        self.case_rows = original

        async def stall() -> object:
            return await asyncio.Future()

        with (patch.object(self, "cases_reply", side_effect=stall),
              patch.object(citedcases, "read_cases", new=partial(citedcases.read_cases, timeout=0))):
            self.assert_search_failure(self.request(payload=self.enabled), 504, "retrieval_timeout")
        for request_key in ("cited_dense", "cited_lexical", "cited_mget"):
            for upstream, status, state in ((httpx.Response(503), 503, "store_unavailable"), ({}, 502, "store_reply_invalid"),
                                             (httpx.ReadTimeout("fictitious timeout"), 504, "retrieval_timeout")):
                with self.subTest(request=request_key, state=state), patch.dict(self.upstream_replies, {request_key: upstream}):
                    self.assert_search_failure(self.request(payload=self.enabled), status, state)
        for request_key in ("cited_dense", "cited_lexical"):
            with self.subTest(request=request_key, state="no_live_generation"), patch.dict(
                self.upstream_replies, {request_key: httpx.Response(404)},
            ):
                self.assert_search_failure(self.request(payload=self.enabled), 503, "no_live_generation")
        self.parent_rows[(CHAT_ID, self.parent_id)] = OperationalError("fictitious parent failure")
        response = self.request(payload=self.enabled)
        self.assert_refused(response, 503, "record_unavailable", "carry", pinned=True)
        self.assert_failed_row("record_unavailable", "carry")
        self.assertEqual(self.engine_requests, [])

    def test_second_rerank_failure_window_and_queue_timeout_keep_the_search_time(self) -> None:
        failed_reply = httpx.Response(503)
        def score(request: httpx.Request) -> httpx.Response:
            texts = json.loads(request.content)["documents"]
            if texts == [self.cited_text]:
                return failed_reply
            return httpx.Response(200, json={"results": [
                {"index": i, "relevance_score": 1.0} for i in range(len(texts))
            ]})

        self.configure_reranker(score)
        for failure_response, status, state in (
            (httpx.Response(503), 503, "reranker_unavailable"),
            (httpx.Response(200, json={}), 502, "reranker_reply_invalid"),
            (httpx.Response(400, json=turn_fixture("rerank-window.json")), 400, "pair_outside_window"),
        ):
            with (self.subTest(state=state),
                  patch.dict(messagebound.EMBEDDER_WINDOWS, {self.settings.embed_repository: _FIXTURE_EMBEDDER_WINDOW})):
                failed_reply = failure_response
                response = self.request(payload=self.enabled)
                self.assert_search_failure(response, status, state)
                if state == "pair_outside_window":
                    bound = messagebound.message_bound(self.settings.embed_repository, True)
                    self.assertEqual(response.json(), TurnFailure(
                        State.PAIR_OUTSIDE_WINDOW, "cited_cases", bound_words=bound,
                    ).to_body())
        original = rerank.Gate.seat
        seats = 0

        @asynccontextmanager
        async def seat(gate: rerank.Gate, timeout: float, **kwargs: Any) -> AsyncIterator[float]:
            nonlocal seats
            seats += 1
            if seats == 2:
                raise TurnFailure(State.RERANK_QUEUE_TIMEOUT, "rerank")
            async with original(gate, timeout, **kwargs) as waited:
                yield waited

        with patch.object(rerank.Gate, "seat", seat):
            self.assert_search_failure(self.request(payload=self.enabled), 503, "rerank_queue_timeout")
        self.assertEqual(seats, 2)

    def test_ordinary_leg_failure_leaves_parent_read_running(self) -> None:
        async def run() -> None:
            pending, release, failed, completed = (asyncio.Event() for _ in range(4))
            upstream = self.upstream
            log_failure = endpoint._log_failure

            async def parent(*_args: object) -> object:
                pending.set()
                await release.wait()
                completed.set()
                return [([self.carried_id], None, [])]

            async def respond(request: httpx.Request) -> httpx.Response:
                if self.store_key(request) == self.dense_path:
                    await pending.wait()
                    return httpx.Response(503)
                return upstream(request)

            def observe_failure(*args: Any, **kwargs: Any) -> None:
                log_failure(*args, **kwargs)
                failed.set()

            with (patch.object(self, "parent_reply", side_effect=parent), patch.object(self, "upstream", respond),
                  patch.object(endpoint, "_log_failure", side_effect=observe_failure)):
                async with ASGISession(
                    self.app(self.settings), "POST", "/turn", json.dumps(self.enabled).encode(), self.headers(self.settings), "2.4",
                ) as session:
                    try:
                        await asyncio.wait_for(failed.wait(), timeout=1)
                        self.assertFalse(session.application.done())
                    finally:
                        release.set()
                    await session.wait_for_application()
                    start, body = await session.next_message(), await session.next_message()
                    self.assertEqual(start["status"], 503)
                    self.assertEqual(json.loads(body["body"]), TurnFailure(State.STORE_UNAVAILABLE, "dense").to_body())
                    self.assertTrue(completed.is_set())

        asyncio.run(run())
        self.assert_failed_row("store_unavailable", "dense")

    def test_late_cited_leg_finishes_after_ordinary_legs_are_awaited(self) -> None:
        async def run() -> None:
            ordinary_legs_done = asyncio.Event()
            upstream = self.upstream
            later_copy_rows = self.later_copy_rows

            async def respond(request: httpx.Request) -> httpx.Response:
                key = self.store_key(request)
                if key == "cited_dense":
                    await asyncio.wait_for(ordinary_legs_done.wait(), timeout=1)
                return upstream(request)

            async def copies(chunk_ids: Sequence[str]) -> Sequence[tuple[str, str, str]]:
                ordinary_legs_done.set()
                return await later_copy_rows(chunk_ids)

            with patch.object(self, "upstream", respond), patch.object(self, "later_copy_rows", side_effect=copies):
                app = self.app(self.settings)
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture-api",
                ) as client:
                    response = await client.post("/turn", json={**self.enabled, "stop_after": "retrieve"},
                                                 headers=self.headers(self.settings))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["final_set"][1]["seat"], "cited_case")

        asyncio.run(run())

    def test_disconnect_drains_pending_cited_leg(self) -> None:
        async def run() -> None:
            pending, cancelled = asyncio.Event(), asyncio.Event()
            upstream = self.upstream
            tasks: list[asyncio.Task[Any]] = []

            async def respond(request: httpx.Request) -> httpx.Response:
                if self.store_key(request) == "cited_dense":
                    task = asyncio.current_task()
                    assert task is not None
                    tasks.append(task)
                    pending.set()
                    try:
                        return await asyncio.Future()
                    finally:
                        cancelled.set()
                return upstream(request)

            with patch.object(self, "upstream", respond):
                async with ASGISession(
                    self.app(self.settings), "POST", "/turn", json.dumps(self.enabled).encode(), self.headers(self.settings), "2.4",
                ) as session:
                    await asyncio.wait_for(pending.wait(), timeout=1)
                    session.disconnect()
                    await session.wait_for_application()
                    self.assertTrue(cancelled.is_set())
                    self.assertTrue(all(task.done() for task in tasks))
                    self.assertTrue(session.outgoing.empty())
                    self.assertFalse(any("cited_case" in getattr(task.get_coro(), "__qualname__", "") for task in asyncio.all_tasks()))

        asyncio.run(run())
        self.assertEqual(self.turn_row()["outcome"], "disconnected")


def _recorded_pincites(turn: TurnEndpoint) -> tuple[bytes, str]:
    turn.settings = replace(turn.settings, courts_circuit=("ca8",))
    fixture, _, _ = turn.pincite_turn_fixture()
    return sse(payload({"content": fixture["draft"]}, finish_reason="stop")), MESSAGE


def _recorded_quotation(turn: TurnEndpoint) -> tuple[bytes, str]:
    pier = "The fictitious pier opened. The lantern stayed lit."
    turn.set_first_passage_text(pier)
    draft = f"The keeper wrote “{pier}” [SRC:1] [SRC:1]."
    return sse(payload({"content": draft}, finish_reason="stop")), MESSAGE


def _recorded_rewrite(turn: TurnEndpoint) -> tuple[bytes, str]:
    fact = "I waited 14 days."
    held_for_removal = "The fictitious board inspected the northern quay"
    draft = (
        f"{REPAIR_SUPPORTED} [SRC:1]. That might explain the delay. {fact} "
        f"{REPAIR_HELD} [SRC:?]. {held_for_removal} [SRC:?]."
    )
    turn.completions.append(repair_response(f"\n  [SRC:1] {REPAIR_REWRITE}.  ", ""))
    return sse(payload({"content": draft}, finish_reason="stop")), f"{fact} What might explain the delay?"


def _recorded_tag_alone(_: TurnEndpoint) -> tuple[bytes, str]:
    return sse(payload({"content": "[SRC:1]"}, finish_reason="stop")), MESSAGE


def _recorded_tag_alone_before_trip(_: TurnEndpoint) -> tuple[bytes, str]:
    opening = sse(payload({"content": "[SRC:1]\n\n" + OPEN_TEXT}))
    ending = sse(payload({"content": DEADLINE_TEXT}, finish_reason="stop"))
    return opening + ending, MESSAGE


def _recorded_truncation(_: TurnEndpoint) -> tuple[bytes, str]:
    return sse(payload({"content": f"{REPAIR_SUPPORTED} [SRC:1]. [SRC:"}, finish_reason="length")), MESSAGE


def _recorded_astral(_: TurnEndpoint) -> tuple[bytes, str]:
    return (FIXTURES / "generator-astral.sse").read_bytes(), MESSAGE


def _recorded_thin_support(turn: TurnEndpoint) -> tuple[bytes, str]:
    turn.settings = replace(turn.settings, courts_circuit=("ca8",))
    majority, *_ = turn_fixture("passages-mget.json")["docs"]
    turn.lexical_candidates((majority["_id"],))
    return sse(payload({"content": f"{REPAIR_SUPPORTED} [SRC:1]."}, finish_reason="stop")), MESSAGE


def _recorded_truncated_with_removal(turn: TurnEndpoint) -> tuple[bytes, str]:
    draft = f"{REPAIR_SUPPORTED} [SRC:1]. {REPAIR_HELD} [SRC:?]."
    turn.completions.append(dropped_repair(1))
    return sse(payload({"content": draft}, finish_reason="length")), MESSAGE


def _recorded_trip_before_release(_: TurnEndpoint) -> tuple[bytes, str]:
    return sse(payload({"content": DEADLINE_TEXT}, finish_reason="stop")), MESSAGE


def _recorded_all_removed(_: TurnEndpoint) -> tuple[bytes, str]:
    return sse(payload({"content": UNSUPPORTED_CHARGE}, finish_reason="stop")), MESSAGE


def _recorded_unverified(turn: TurnEndpoint) -> tuple[bytes, str]:
    turn.completions.append(dropped_repair(1))
    return sse(payload({"content": f"{REPAIR_HELD} [SRC:?]."}, finish_reason="stop")), MESSAGE


RECORDED_TURN_INPUTS: dict[str, Callable[[TurnEndpoint], tuple[bytes, str]]] = {
    "short-form-pincite": _recorded_pincites,
    "quotation-sentence-break": _recorded_quotation,
    "placeholder": _recorded_rewrite,
    "tag-alone-no-line-break": _recorded_tag_alone,
    "tag-alone-before-trip": _recorded_tag_alone_before_trip,
    "truncated": _recorded_truncation,
    "astral": _recorded_astral,
    "thin-support": _recorded_thin_support,
    "truncated-with-removal": _recorded_truncated_with_removal,
    "trip-before-release": _recorded_trip_before_release,
    "all-removed": _recorded_all_removed,
    "unverified": _recorded_unverified,
}


def recorded_turn_events(case: str) -> list[tuple[str, dict[str, Any]]]:
    turn = TurnEndpoint()
    try:
        turn.setUp()
        capture, message = RECORDED_TURN_INPUTS[case](turn)
        turn.completions[0] = completion(FixtureStream(capture))
        # The frozen baseline holds one event for each paragraph.
        return turn.read_events(turn.request(payload={"message": message, "overrides": {RELEASE_UNIT: "paragraph"}}))
    finally:
        turn.doCleanups()


def replay_recorded_turns() -> Iterator[tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]]:
    """Read the frozen wire baseline and replay its inputs through the route."""

    baseline = json.loads((FIXTURES / "composed-text.json").read_text(encoding="utf-8"))
    for record in baseline:
        (case,) = (case for case in record["cases"] if case in RECORDED_TURN_INPUTS)
        yield record, recorded_turn_events(case)
