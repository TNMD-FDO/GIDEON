"""Process a queued upload into its canonical document and chunks."""

import collections
import hashlib
import io
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final

import gideon.host.cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import allowlist, docwire, layoutwire, limits, pagewire, table
from gideon.parse.client import ParseFailure
from gideon.parse.members import MemberError

from . import (
    assertions,
    chunker,
    dense,
    documents,
    members,
    parsing,
    pdfpages,
    room,
    sections,
    settings,
    sheets,
    worddocs,
)
from .caselaw import MODELS_ROOT
from .pipeline import PIPELINE_VERSION, PIPELINES, Pipeline, TokenizerPin
from .tokens import Counter, TokenizerProblem, load_counter

UPLOAD_TASK: Final = "gideon.worker.tasks.upload"
UPLOAD_QUEUE: Final = "upload"
UPLOAD_PRIORITY: Final = 1  # exempt: uploads precede the default-priority corpus jobs.
# exempt: restates the five minutes E73 leaves for chunking, embedding and indexing.
LAYOUT_RESERVE_SECONDS: Final = 300
# exempt: the reader keys with a second pass over the same original.
LAYOUT_READERS: Final = MappingProxyType({"pdf": "layout"})
# exempt: a layout bound or a reader crash leaves the verified text usable.
LAYOUT_FALLBACK_REASONS: Final = frozenset({
    "memory", "cpu", "wall", "written", "scratch", "processes", "reader",
})
DOC_ID_PREFIX: Final = b"matter\n"
HASH_PATTERN: Final = re.compile(r"[0-9a-f]{64}")
UPLOAD_FAILURE_REASONS: Final = frozenset({"invalid", "store", "database", "local", "chunker"})
# The row's reason for each way a parse fails.
PARSE_ROW_REASONS: Final = MappingProxyType({
    **{reason: reason for reason in limits.BOUND_REASONS | limits.READER_REFUSAL_REASONS},
    "models": "interrupted",
    "reader": "unparseable",
    "busy": "deadline",
    "cancelled": "interrupted",
    "invalid": "interrupted",
    "local": "interrupted",
})
ROW_FAILURE_REASONS: Final = frozenset({*PARSE_ROW_REASONS.values(), room.ROOM_REASON})
START_STATES: Final = frozenset({"run", "skip", "closed"})
RESERVE_STATES: Final = frozenset({"reserved", room.ROOM_REASON, "unread", "skip"})

START_SQL: Final = "SELECT public.upload_start(%s, %s)"
SECONDS_LEFT_SQL: Final = (
    "SELECT EXTRACT(EPOCH FROM (deadline_at - clock_timestamp()))::double precision "
    "FROM public.documents WHERE doc_id = %s AND profile = 'matter' "
    "AND status = 'processing' AND job_id = %s"
)
FINISH_READY_SQL: Final = "SELECT public.upload_finish_ready(%s, %s, %s, %s, %s)"
RESERVE_SQL: Final = "SELECT public.upload_reserve(%s, %s, %s)"
SETTLE_SQL: Final = "SELECT public.upload_settle(%s, %s)"
FINISH_FAILED_SQL: Final = "SELECT public.upload_finish_failed(%s, %s, %s, %s)"
EXPIRE_SQL: Final = "SELECT * FROM public.upload_expire(%s)"

_LOGGER = logging.getLogger(__name__)

type _Rows = tuple[tuple[documents.NewSection, ...], tuple[documents.NewAnchor, ...], tuple[chunker.NewChunk, ...]]
type _Output = tuple[
    str, tuple[documents.SectionSpan, ...], tuple[documents.AnchorSpan, ...], tuple[tuple[str, int], ...],
    tuple[tuple[int, int], ...],
]


def _sheet_counts(counts: table.Closing) -> tuple[tuple[str, int], ...]:
    return (
        ("sheets", counts.sheets),
        ("rows", counts.rows),
        ("formulas_without_cache", counts.formulas_without_cache),
        ("sheets_not_read", counts.sheets_not_read),
        ("drawings_not_read", counts.drawings_not_read),
        ("formats_not_rendered", counts.formats_not_rendered),
    )


def _text_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout, pipeline, count
    return _plain_output(path.read_bytes().decode("utf-8"))


def _plain_output(text: str) -> _Output:
    section = sections.Section("unknown", "none", 0, len(text), None, None, None)
    return text, (section,), (), _sheet_counts(table.Closing(0, 0, 0, 0, 0, 0, 0)), ()


def _sheet_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout
    with path.open("rb") as source:
        assembled = table.assemble(source, limits.SHEET_OUTPUT_BYTES)
    text, section_spans, anchor_spans = sheets.build(assembled, pipeline, count)
    return text, section_spans, anchor_spans, _sheet_counts(assembled.counts), ()


def _word_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout
    with path.open("rb") as source:
        assembled = docwire.assemble(source, limits.WORD_OUTPUT_BYTES)
    return worddocs.build(assembled, pipeline, count, ceiling_bytes=limits.WORD_OUTPUT_BYTES)


def _pdf_result(
    result: tuple[str, tuple[sections.Section, ...], tuple[pdfpages.PageAnchor, ...], tuple[tuple[str, int], ...]],
) -> _Output:
    return *result, ()


def _pdf_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    with (
        path.open("rb") as source,
        layout.open("rb") if layout is not None else nullcontext() as layout_source,
    ):
        return _pdf_result(pdfpages.build(source, pipeline, count, layout_source))


OUTPUT_BUILDERS: Final[Mapping[str, Callable[[Path, Path | None, Pipeline, Counter], _Output]]] = MappingProxyType({
    "text": _text_output,
    "sheet": _sheet_output,
    "pdf": _pdf_output,
    "word": _word_output,
})


class UploadFailure(Exception):
    """An upload job refusal carrying a content-free reason."""

    def __init__(self, reason: str) -> None:
        if reason not in UPLOAD_FAILURE_REASONS:
            raise ValueError("unknown upload failure reason")
        self.reason = reason
        super().__init__(reason)


def document_id(sha256: str) -> str:
    """Derive the matter document's identity from its original object's name."""

    return hashlib.sha256(DOC_ID_PREFIX + sha256.encode("ascii")).hexdigest()


def validate_arguments(doc_id: str, sha256: str, job_id: int, depth: int = 1, attempt: int | None = None) -> None:
    """Validate the job, its optional attempt, depth and document identity before I/O."""

    if (
        type(job_id) is not int or job_id < 1
        or (attempt is not None and (type(attempt) is not int or attempt < 1))
        or type(depth) is not int or not 1 <= depth <= limits.NESTING_DEPTH
        or not isinstance(doc_id, str) or HASH_PATTERN.fullmatch(doc_id) is None
        or not isinstance(sha256, str) or HASH_PATTERN.fullmatch(sha256) is None
        or doc_id != document_id(sha256)
    ):
        raise UploadFailure("invalid")


class PsycopgUploadRecord(room.PsycopgRoomRecord):
    """Use guarded upload transitions in the document writer's transactions."""

    def start(self, doc_id: str, job_id: int) -> str:
        rows = self._run(((START_SQL, (doc_id, job_id)),), read=True)
        if (len(rows) != 1 or len(rows[0]) != 1
                or not isinstance(rows[0][0], str) or rows[0][0] not in START_STATES):
            raise documents.DocumentFailure("database")
        return rows[0][0]

    def seconds_left(self, doc_id: str, job_id: int) -> float:
        """The attempt's time left by the database's clock, none once the row is not this job's."""

        rows = self._run(((SECONDS_LEFT_SQL, (doc_id, job_id)),), read=True)
        if not rows:
            return 0.0
        if len(rows) != 1 or len(rows[0]) != 1:
            raise documents.DocumentFailure("database")
        seconds = rows[0][0]
        if type(seconds) not in (int, float) or not math.isfinite(seconds):
            raise documents.DocumentFailure("database")
        return float(seconds)

    def reserve(self, doc_id: str, job_id: int, chunks: int) -> str:
        """Reserve the attempt's chunk count and read its guarded answer."""

        rows = self._run(((RESERVE_SQL, (doc_id, job_id, chunks)),), read=True)
        if (len(rows) != 1 or len(rows[0]) != 1
                or not isinstance(rows[0][0], str) or rows[0][0] not in RESERVE_STATES):
            raise documents.DocumentFailure("database")
        return rows[0][0]

    def read_room(self) -> None:
        """Refresh the reading using this record's connection and worker settings."""

        try:
            configuration = self._settings or settings.load_settings()
            store = dense.HttpxVectorStore(configuration)
        except settings.WorkerSettingsError:
            raise room.RoomFailure("local") from None
        except dense.DenseFailure as exc:
            raise room.RoomFailure("local" if exc.reason == "local" else "store") from None
        try:
            room.take_reading(configuration, self, store)
        finally:
            with suppress(Exception):
                store.close()

    def finish_upload_failed(
        self, doc_id: str, job_id: int, reason: str, sha256: str | None,
    ) -> bool:
        if reason not in ROW_FAILURE_REASONS:
            raise ValueError("unknown upload row failure reason")
        rows = self._run(((FINISH_FAILED_SQL, (doc_id, job_id, reason, sha256)),), read=True)
        if len(rows) != 1 or len(rows[0]) != 1 or type(rows[0][0]) is not bool:
            raise documents.DocumentFailure("database")
        return bool(rows[0][0])

    def expire(self, doc_id: str) -> tuple[str, str | None, str | None, datetime] | None:
        rows = self._run(((EXPIRE_SQL, (doc_id,)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 4:
            raise documents.DocumentFailure("database")
        status, reason, canonical, checked_at = rows[0]
        return status, reason, canonical, checked_at


class PsycopgContainerRecord(PsycopgUploadRecord, members.MemberStatements):
    """The upload transitions with a container's member statements."""


def _clock() -> datetime:
    return datetime.now(UTC)


def ingest(
    store_root: Path, parse_sockets: tuple[Path, ...], parse_client_directory: Path,
    doc_id: str, sha256: str, job_id: int, record: PsycopgContainerRecord,
    *, depth: int = 1, attempt: int | None = None,
    parse_call: parsing.ParseFileCall = parsing.parse_file,
    counter_loader: Callable[[TokenizerPin, Path], Counter] = load_counter,
    clock: Callable[[], datetime] = _clock,
    monotonic: Callable[[], float] = time.monotonic,
    reading: Callable[[], None] | None = None,
    finder: assertions.Finder | None = None,
) -> None:
    """Process one upload under its job's guarded document transitions."""

    validate_arguments(doc_id, sha256, job_id, depth, attempt)
    started = time.monotonic()
    try:
        try:
            _ingest(
                store_root, parse_sockets, parse_client_directory, doc_id, sha256, job_id,
                record, depth, attempt, parse_call, counter_loader, clock, monotonic, started,
                record.read_room if reading is None else reading, finder,
            )
        except BaseException:
            with suppress(documents.DocumentFailure):
                record.close()
            raise
        else:
            record.close()
    except documents.DocumentFailure as exc:
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s seconds=%.3f",
                     job_id, doc_id, exc.reason, time.monotonic() - started)
        raise UploadFailure(exc.reason) from None


def _counter(pipeline: Pipeline, counter_loader: Callable[[TokenizerPin, Path], Counter]) -> Counter:
    try:
        return counter_loader(pipeline.tokenizer, MODELS_ROOT)
    except TokenizerProblem:
        raise documents.DocumentFailure("local") from None


def _finish_ready(
    host: RealHost, store_root: Path, record: PsycopgContainerRecord, doc_id: str, job_id: int,
    sha256: str, pipeline: Pipeline, text: str, rows: _Rows, clock: Callable[[], datetime],
    closing: tuple[tuple[str, tuple[object, ...]], ...] = (),
    *, asserted: tuple[assertions.AssertedCitation, ...] | None = None,
) -> None:
    """Store the canonical text and commit the reserved rows under the attempt's guarded update."""

    section_rows, anchor_rows, chunk_rows = rows
    canonical = documents.put(host, store_root, text)
    at = clock()
    record.finish_document_ready(
        doc_id, pipeline.version, sha256, canonical, at, section_rows, anchor_rows, chunk_rows,
        update=(FINISH_READY_SQL, (doc_id, job_id, sha256, canonical, at)),
        extra_statements=assertions.statements(doc_id, asserted, at) if asserted is not None else (),
        closing_statements=((SETTLE_SQL, (doc_id, job_id)), *closing),
    )


def _rows(doc_id: str, pipeline: Pipeline, count: Counter, output: _Output) -> _Rows:
    text, section_spans, anchor_spans, _, protected = output
    section_rows = documents.section_rows(doc_id, pipeline.version, section_spans)
    anchor_rows = documents.anchor_rows(doc_id, pipeline.version, anchor_spans)
    chunks = documents.chunk_rows(doc_id, pipeline, text, section_rows, (), count, protected=protected)
    return section_rows, anchor_rows, chunks


def _default_finder() -> assertions.Finder:
    try:
        from gideon.casecite.adapter import find_citations
    except ImportError:
        raise documents.DocumentFailure("citations") from None
    return find_citations


def _ingest(
    store_root: Path, parse_sockets: tuple[Path, ...], parse_client_directory: Path,
    doc_id: str, sha256: str, job_id: int, record: PsycopgContainerRecord, depth: int,
    attempt: int | None, parse_call: parsing.ParseFileCall,
    counter_loader: Callable[[TokenizerPin, Path], Counter], clock: Callable[[], datetime],
    monotonic: Callable[[], float], started: float,
    reading: Callable[[], None], finder: assertions.Finder | None,
) -> None:
    if attempt is not None:
        _close(store_root, doc_id, sha256, attempt, record, counter_loader, clock, started, reading)
        return
    state = record.start(doc_id, job_id)
    if state != "run":
        _LOGGER.info("upload job_id=%d doc_id=%s state=%s seconds=%.3f",
                     job_id, doc_id, state, time.monotonic() - started)
        return

    original_name = None
    parse_reason = None
    reserve_answer = None
    chunk_count = None
    # The clock is read before the query, so this deadline never falls after the row's.
    deadline = monotonic()
    try:
        deadline += record.seconds_left(doc_id, job_id)
        if monotonic() >= deadline:
            raise ParseFailure("cancelled")
        host = RealHost()
        original = gideon.host.cas.get(host, sha256, root=store_root)
        if isinstance(original, Problem):
            raise documents.DocumentFailure("store")
        original_name = sha256
        staging = gideon.host.cas.make_staging_directory(host, root=store_root)
        if isinstance(staging, Problem):
            raise documents.DocumentFailure("store")
        # A job the recovery reruns can overlap an execution still alive, so each
        # has its own outputs and removes no other's.
        @contextmanager
        def parsed(reader: str, until: float) -> Iterator[Path]:
            destination = staging / f"{doc_id}-{job_id}-{secrets.token_hex(8)}"
            try:
                with io.BytesIO(original) as source:
                    parse_call(
                        parse_sockets, parse_client_directory, reader, source, destination,
                        deadline=until, clock=monotonic,
                    )
                yield destination
            finally:
                destination.unlink(missing_ok=True)

        with parsed("filetype", deadline) as type_destination:
            try:
                accepted = allowlist.ACCEPTED_TYPES[type_destination.read_bytes().decode("ascii")]
                build = None if accepted.container else OUTPUT_BUILDERS[accepted.reader_key]
            except (KeyError, UnicodeDecodeError):
                raise documents.DocumentFailure("local") from None
        with parsed(accepted.reader_key, deadline) as destination, ExitStack() as extra:
            if build is None:
                members.first_pass(host, store_root, destination, doc_id, sha256, job_id, depth, record, started)
                return
            layout = None
            fallback = None
            if layout_reader := LAYOUT_READERS.get(accepted.reader_key):
                layout_deadline = deadline - LAYOUT_RESERVE_SECONDS
                if monotonic() >= layout_deadline:
                    fallback = "deadline"
                else:
                    try:
                        layout = extra.enter_context(parsed(layout_reader, layout_deadline))
                    except ParseFailure as exc:
                        # A wait can exhaust the layout budget while the row still has time.
                        if exc.reason in {"cancelled", "busy"}:
                            if monotonic() >= deadline:
                                raise
                        elif exc.reason not in LAYOUT_FALLBACK_REASONS:
                            raise
                        fallback = exc.reason
            pipeline = PIPELINES[PIPELINE_VERSION]
            count = _counter(pipeline, counter_loader)
            try:
                output = build(destination, layout, pipeline, count)
            except layoutwire.LayoutWireError:
                # Only the layout was refused. Recheck the page wire independently.
                fallback = "wire"
                with destination.open("rb") as source:
                    output = _pdf_result(pdfpages.build(source, pipeline, count, layout_refused=True))
            if fallback is not None:
                _LOGGER.info("upload job_id=%d doc_id=%s layout_fallback=%s", job_id, doc_id, fallback)
        rows = _rows(doc_id, pipeline, count, output)
        chunk_count = len(rows[2])
        if finder is None:
            finder = _default_finder()
        pass_started = time.monotonic()
        asserted = assertions.build(doc_id, pipeline.version, output[0], rows[0], finder)
        pass_seconds = time.monotonic() - pass_started
        by_type = collections.Counter(row.cite_type for row in asserted)
        counts_by_type = "".join(f" {name}={by_type[name]}" for name in sorted(by_type))
        _LOGGER.info(
            "upload job_id=%d doc_id=%s chars=%d citations=%d%s seconds=%.3f",
            job_id, doc_id, len(output[0]), len(asserted), counts_by_type, pass_seconds,
        )
        reserve_answer = record.reserve(doc_id, job_id, chunk_count)
        if reserve_answer == "unread":
            reading()
            reserve_answer = record.reserve(doc_id, job_id, chunk_count)
        if reserve_answer == "skip":
            _LOGGER.info("upload job_id=%d doc_id=%s state=skip reserve=%s chunks=%d seconds=%.3f",
                         job_id, doc_id, reserve_answer, chunk_count, time.monotonic() - started)
            return
        if reserve_answer == "reserved":
            _finish_ready(
                host, store_root, record, doc_id, job_id, sha256, pipeline, output[0], rows, clock,
                asserted=asserted,
            )
            counts = output[3]
            _LOGGER.info(
                "upload job_id=%d doc_id=%s state=ready type=%s reserve=%s chars=%d sections=%d chunks=%d "
                "anchors=%d %s seconds=%.3f",
                job_id, doc_id, accepted.key, reserve_answer, len(output[0]), len(rows[0]), chunk_count,
                len(rows[1]), " ".join(f"{name}={value}" for name, value in counts),
                time.monotonic() - started,
            )
            return
        reason = room.ROOM_REASON if reserve_answer == room.ROOM_REASON else "interrupted"
    except ParseFailure as exc:
        parse_reason = exc.reason
        reason = PARSE_ROW_REASONS[parse_reason]
        if parse_reason == "cancelled" and monotonic() >= deadline:
            reason = "deadline"
    except worddocs.WordOutputError:
        reason = "written"
    except (
        documents.DocumentFailure, room.RoomFailure, OSError, UnicodeDecodeError,
        table.TableError, pagewire.PageWireError, docwire.DocumentWireError, limits.LimitExceeded, MemberError,
    ) as exc:
        reason = "interrupted"
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s", job_id, doc_id,
                     exc.reason if isinstance(exc, (documents.DocumentFailure, room.RoomFailure)) else "local")

    wrote = record.finish_upload_failed(doc_id, job_id, reason, original_name)
    _LOGGER.info("upload job_id=%d doc_id=%s state=%s requested_reason=%s parse_reason=%s reserve=%s chunks=%s seconds=%.3f",
                 job_id, doc_id, "failed" if wrote else "skip", reason, parse_reason,
                 reserve_answer, chunk_count, time.monotonic() - started)


def _close(
    store_root: Path, doc_id: str, sha256: str, attempt: int, record: PsycopgContainerRecord,
    counter_loader: Callable[[TokenizerPin, Path], Counter], clock: Callable[[], datetime],
    started: float, reading: Callable[[], None],
) -> None:
    """Write a container's listing once every member has settled, under its first pass's attempt."""

    reserve_answer = None
    chunk_count = None
    try:
        host = RealHost()
        state, built = members.closing_pass(host, store_root, doc_id, sha256, attempt, record)
        if built is None:
            _LOGGER.info("upload job_id=%d doc_id=%s state=%s seconds=%.3f",
                         attempt, doc_id, state, time.monotonic() - started)
            return
        pipeline = PIPELINES[PIPELINE_VERSION]
        count = _counter(pipeline, counter_loader)
        rows = _rows(doc_id, pipeline, count, _plain_output(built.text))
        chunk_count = len(rows[2])
        reserve_answer = record.reserve(doc_id, attempt, chunk_count)
        if reserve_answer == "unread":
            reading()
            reserve_answer = record.reserve(doc_id, attempt, chunk_count)
        if reserve_answer == "skip":
            _LOGGER.info("upload job_id=%d doc_id=%s state=skip reserve=%s chunks=%d seconds=%.3f",
                         attempt, doc_id, reserve_answer, chunk_count, time.monotonic() - started)
            return
        if reserve_answer == "reserved":
            finish = (members.MEMBER_CLOSE_FINISH_SQL, (doc_id, attempt, built.starts, built.ends))
            _finish_ready(host, store_root, record, doc_id, attempt, sha256, pipeline, built.text, rows, clock, (finish,))
            _LOGGER.info(
                "upload job_id=%d doc_id=%s state=ready type=zip members=%d chars=%d chunks=%d seconds=%.3f",
                attempt, doc_id, len(built.starts), len(built.text), chunk_count, time.monotonic() - started,
            )
            return
        reason = room.ROOM_REASON if reserve_answer == room.ROOM_REASON else "interrupted"
    except (documents.DocumentFailure, room.RoomFailure, OSError, UnicodeDecodeError, MemberError) as exc:
        reason = "interrupted"
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s", attempt, doc_id,
                     exc.reason if isinstance(exc, (documents.DocumentFailure, room.RoomFailure)) else "local")

    wrote = record.finish_upload_failed(doc_id, attempt, reason, sha256)
    _LOGGER.info("upload job_id=%d doc_id=%s state=%s requested_reason=%s reserve=%s chunks=%s seconds=%.3f",
                 attempt, doc_id, "failed" if wrote else "skip", reason,
                 reserve_answer, chunk_count, time.monotonic() - started)
