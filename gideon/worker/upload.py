"""Process a queued upload into its canonical document and chunks."""

import collections
import hashlib
import io
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import (
    AbstractContextManager,
    ExitStack,
    contextmanager,
    nullcontext,
    suppress,
)
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Final

import gideon.host.cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import (
    allowlist,
    blockwire,
    docwire,
    layoutwire,
    limits,
    pagewire,
    propertywire,
    table,
    textwire,
)
from gideon.parse.client import ParseFailure
from gideon.parse.members import MemberError

from . import (
    assertions,
    binding,
    chunker,
    dense,
    documents,
    homes,
    members,
    parsing,
    pdfpages,
    room,
    sections,
    settings,
    sheets,
    slidedecks,
    transcripts,
    webpages,
    worddocs,
)
from .caselaw import MODELS_ROOT
from .pipeline import PIPELINE_VERSION, PIPELINES, Pipeline, TokenizerPin
from .tokens import Counter, TokenizerProblem, load_counter

UPLOAD_TASK: Final = "gideon.worker.tasks.upload"
UPLOAD_QUEUE: Final = "upload"
UPLOAD_PRIORITY: Final = 1  # exempt: uploads precede the default-priority corpus jobs.
LOCK_CLASS: Final = binding.WRITER_LOCK_CLASS
LOCK_RETRY_SECONDS: Final = 1.0  # exempt: mechanics, a poll interval.
# exempt: restates the five minutes E73 leaves for chunking, embedding and indexing.
LAYOUT_RESERVE_SECONDS: Final = 300
# exempt: the PDF text layer can leave scanned pages unread.
OCR_READERS: Final = MappingProxyType({"pdf": "ocr"})
# exempt: an OCR bound or reader crash leaves the file's own text usable.
OCR_FALLBACK_REASONS: Final = frozenset({
    "memory", "cpu", "wall", "written", "scratch", "processes", "reader",
})
# exempt: the reader keys with a layout pass over the same original.
LAYOUT_READERS: Final = MappingProxyType({"pdf": "layout"})
# exempt: file types whose creation metadata has a dedicated reader.
PROPERTY_READERS: Final = MappingProxyType({
    "word": propertywire.PACKAGE_KIND,
    "excel": propertywire.PACKAGE_KIND,
    "powerpoint": propertywire.PACKAGE_KIND,
    "pdf": propertywire.PDF_KIND,
})
# exempt: file types without a creation metadata call.
NO_PROPERTIES: Final = frozenset({"text", "delimited", "html"})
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
LOCK_SQL: Final = "SELECT pg_try_advisory_lock(%s, hashtext(%s))"
SECONDS_LEFT_SQL: Final = (
    "SELECT EXTRACT(EPOCH FROM (deadline_at - clock_timestamp()))::double precision "
    "FROM public.documents WHERE doc_id = %s AND profile = 'matter' "
    "AND status = 'processing' AND job_id = %s"
)
BEGUN_AT_SQL: Final = (
    "SELECT begun_at FROM public.documents WHERE doc_id = %s AND profile = 'matter' "
    "AND status = 'processing' AND job_id = %s"
)
FINISH_READY_SQL: Final = "SELECT public.upload_finish_ready(%s, %s, %s, %s, %s, %s)"
TEXT_ENCODING_SQL: Final = "SELECT public.upload_text_encoding(%s, %s, %s, %s, %s)"
FILE_PROPERTIES_SQL: Final = "SELECT public.upload_file_properties(%s, %s, %s, %s)"
RESERVE_SQL: Final = "SELECT public.upload_reserve(%s, %s, %s)"
SETTLE_SQL: Final = "SELECT public.upload_settle(%s, %s)"
FINISH_FAILED_SQL: Final = "SELECT public.upload_finish_failed(%s, %s, %s, %s)"
EXPIRE_SQL: Final = "SELECT * FROM public.upload_expire(%s)"

_LOGGER = logging.getLogger(__name__)

type HomeFactory = Callable[
    [str, int, Sequence[chunker.NewChunk], str, float, Callable[[], float]], AbstractContextManager[homes.Handle],
]
type _Rows = tuple[tuple[documents.NewSection, ...], tuple[documents.NewAnchor, ...], tuple[chunker.NewChunk, ...]]
type _Output = tuple[
    str, tuple[documents.SectionSpan, ...], tuple[documents.AnchorSpan, ...], tuple[tuple[str, int], ...],
    tuple[tuple[int, int], ...], textwire.EncodingFacts | None,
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
    reading = textwire.read_text(path.read_bytes())
    text, sections, _, counts, protected, facts = _plain_output(reading.text, reading.facts)
    anchors, time_counts = transcripts.build_text(text)
    return text, sections, anchors, counts + time_counts, protected, facts


def _plain_output(text: str, facts: textwire.EncodingFacts | None = None) -> _Output:
    section = sections.Section("unknown", "none", 0, len(text), None, None, None)
    return text, (section,), (), _sheet_counts(table.Closing(0, 0, 0, 0, 0, 0, 0)), (), facts


def _sheet_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout
    with path.open("rb") as source:
        assembled = table.assemble(source, limits.SHEET_OUTPUT_BYTES)
    text, section_spans, anchor_spans = sheets.build(assembled, pipeline, count)
    return text, section_spans, anchor_spans, _sheet_counts(assembled.counts), (), assembled.facts


def _word_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout
    with path.open("rb") as source:
        assembled = docwire.assemble(source, limits.WORD_OUTPUT_BYTES)
    return *worddocs.build(assembled, pipeline, count, ceiling_bytes=limits.WORD_OUTPUT_BYTES), None


def _html_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout
    with path.open("rb") as source:
        page = blockwire.assemble(source, limits.HTML_OUTPUT_BYTES)
    return webpages.build(page, pipeline, count, ceiling_bytes=limits.HTML_OUTPUT_BYTES)


def _presentation_output(path: Path, layout: Path | None, pipeline: Pipeline, count: Counter) -> _Output:
    del layout
    with path.open("rb") as source:
        assembled = docwire.assemble(source, limits.PRESENTATION_OUTPUT_BYTES)
    return *slidedecks.build(assembled, pipeline, count, ceiling_bytes=limits.PRESENTATION_OUTPUT_BYTES), None


def _pdf_result(
    result: tuple[str, tuple[sections.Section, ...], tuple[pdfpages.PageAnchor, ...], tuple[tuple[str, int], ...]],
) -> _Output:
    return *result, (), None


def _pdf_output(
    path: Path, layout: Path | None, pipeline: Pipeline, count: Counter, *, ocr_fallback: str | None = None,
) -> _Output:
    with (
        path.open("rb") as source,
        layout.open("rb") if layout is not None else nullcontext() as layout_source,
    ):
        return _pdf_result(pdfpages.build(source, pipeline, count, layout_source, ocr_fallback=ocr_fallback))


OUTPUT_BUILDERS: Final[Mapping[str, Callable[[Path, Path | None, Pipeline, Counter], _Output]]] = MappingProxyType({
    "text": _text_output,
    "sheet": _sheet_output,
    "pdf": _pdf_output,
    "word": _word_output,
    "presentation": _presentation_output,
    "html": _html_output,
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

    def try_lock(self, doc_id: str) -> bool:
        """Hold the document across commits until this record's session closes."""

        rows = self._run(((LOCK_SQL, (LOCK_CLASS, doc_id)),), read=True)
        if len(rows) != 1 or len(rows[0]) != 1 or type(rows[0][0]) is not bool:
            raise documents.DocumentFailure("database")
        return bool(rows[0][0])

    def seconds_left(self, doc_id: str, job_id: int) -> float:
        """Give the parser no time when the attempt has already closed."""

        return self.time_left(doc_id, job_id) or 0.0

    def time_left(self, doc_id: str, job_id: int) -> float | None:
        """Distinguish a closed attempt from a processing row due for expiry."""

        rows = self._run(((SECONDS_LEFT_SQL, (doc_id, job_id)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 1:
            raise documents.DocumentFailure("database")
        seconds = rows[0][0]
        if type(seconds) not in (int, float) or not math.isfinite(seconds):
            raise documents.DocumentFailure("database")
        return float(seconds)

    def begun_at(self, doc_id: str, job_id: int) -> datetime | None:
        """Read the upload's start while this job still owns the processing row."""

        rows = self._run(((BEGUN_AT_SQL, (doc_id, job_id)),), read=True)
        if not rows:
            return None
        if len(rows) != 1 or len(rows[0]) != 1:
            raise documents.DocumentFailure("database")
        start = rows[0][0]
        if not isinstance(start, datetime) or start.utcoffset() is None:
            raise documents.DocumentFailure("database")
        return start

    def reserve(self, doc_id: str, job_id: int, chunks: int) -> str:
        """Reserve the attempt's chunk count and read its guarded answer."""

        rows = self._run(((RESERVE_SQL, (doc_id, job_id, chunks)),), read=True)
        if (len(rows) != 1 or len(rows[0]) != 1
                or not isinstance(rows[0][0], str) or rows[0][0] not in RESERVE_STATES):
            raise documents.DocumentFailure("database")
        return rows[0][0]

    def home_writer(self) -> homes.Homes:
        """Give the home its own clients over the upload's settings."""

        return homes.Homes(self._settings or settings.load_settings())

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
    home: HomeFactory | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Process one upload under its job's guarded document transitions."""

    validate_arguments(doc_id, sha256, job_id, depth, attempt)
    started = time.monotonic()
    try:
        try:
            # Keep the home open through both guarded outcomes, then release the session lock.
            with ExitStack() as stack:
                _ingest(
                    store_root, parse_sockets, parse_client_directory, doc_id, sha256, job_id,
                    record, depth, attempt, parse_call, counter_loader, clock, monotonic, started,
                    record.read_room if reading is None else reading, finder, home, sleep, stack,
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


def _properties(
    parsed: Callable[[str, float], AbstractContextManager[Path]], file_type: str | None,
    deadline: float, monotonic: Callable[[], float], record: PsycopgUploadRecord, doc_id: str, job_id: int,
) -> propertywire.Properties | None:
    """Read optional metadata within the parse budget and compare it to the upload start."""

    if file_type is None or file_type not in PROPERTY_READERS:
        return None
    reader = PROPERTY_READERS[file_type]
    until = deadline - LAYOUT_RESERVE_SECONDS
    if monotonic() >= until:
        fallback = "deadline"
    else:
        try:
            # One byte past the ceiling is enough for the wire's reader to refuse an oversized reply.
            with parsed(reader, until) as destination, destination.open("rb") as source:
                value = propertywire.read_wire(source.read(propertywire.MAX_WIRE_BYTES + 1), reader)
        except ParseFailure as exc:
            if exc.reason in {"cancelled", "busy"} and monotonic() >= deadline:
                raise
            fallback = exc.reason
        except propertywire.PropertyWireError:
            fallback = "wire"
        except OSError:
            # The text is already built, so a fault reading the optional reply fails no upload.
            fallback = "local"
        else:
            kept: propertywire.Properties | None = value
            if value.day is not None:
                start = record.begun_at(doc_id, job_id)
                kept = propertywire.at_upload(value, start) if start is not None else None
            _LOGGER.info("upload job_id=%d doc_id=%s properties=%s day=%d author=%d",
                         job_id, doc_id, reader, kept is not None and kept.day is not None,
                         kept is not None and kept.author is not None)
            return kept
    _LOGGER.info("upload job_id=%d doc_id=%s properties=%s properties_fallback=%s",
                 job_id, doc_id, reader, fallback)
    return None


def _finish_ready(
    host: RealHost, store_root: Path, record: PsycopgContainerRecord, doc_id: str, job_id: int,
    sha256: str, pipeline: Pipeline, text: str, rows: _Rows, clock: Callable[[], datetime],
    closing: tuple[tuple[str, tuple[object, ...]], ...] = (),
    *, file_type: str | None, asserted: tuple[assertions.AssertedCitation, ...] | None = None,
    facts: textwire.EncodingFacts | None = None,
    properties: propertywire.Properties | None = None,
) -> None:
    """Store the canonical text and commit the reserved rows under the attempt's guarded update."""

    section_rows, anchor_rows, chunk_rows = rows
    canonical = documents.put(host, store_root, text)
    at = clock()
    extra = assertions.statements(doc_id, asserted, at) if asserted is not None else ()
    if facts is not None:
        extra += ((TEXT_ENCODING_SQL, (doc_id, job_id, facts.word, facts.assumed, facts.replaced)),)
    if properties is not None and (properties.day is not None or properties.author is not None):
        extra += ((FILE_PROPERTIES_SQL, (doc_id, job_id, properties.day, properties.author)),)
    record.finish_document_ready(
        doc_id, pipeline.version, sha256, canonical, at, section_rows, anchor_rows, chunk_rows,
        update=(FINISH_READY_SQL, (doc_id, job_id, sha256, canonical, at, file_type)),
        extra_statements=extra,
        closing_statements=((SETTLE_SQL, (doc_id, job_id)), *closing),
    )


def _rows(doc_id: str, pipeline: Pipeline, count: Counter, output: _Output) -> _Rows:
    text, section_spans, anchor_spans, _, protected, _ = output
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


def _lock(
    record: PsycopgUploadRecord, doc_id: str, job_id: int, chunks: int | None,
    sleep: Callable[[float], None],
) -> bool:
    """Serialize competing layouts from the first reservation through the guarded finish."""

    while not record.try_lock(doc_id):
        sleep(LOCK_RETRY_SECONDS)
        left = record.time_left(doc_id, job_id)
        if left is None:
            _LOGGER.info("upload job_id=%d doc_id=%s state=busy chunks=%s", job_id, doc_id, chunks)
            return False
        if left <= 0:
            record.expire(doc_id)
            _LOGGER.info("upload job_id=%d doc_id=%s state=deadline chunks=%s", job_id, doc_id, chunks)
            return False
    return True


def _home(
    record: PsycopgUploadRecord, home: HomeFactory | None, doc_id: str, job_id: int,
    rows: _Rows, text: str, deadline: float, monotonic: Callable[[], float],
) -> AbstractContextManager[homes.Handle]:
    """Build the writer only for a reservation, with a content-free settings refusal."""

    if home is None:
        try:
            home = record.home_writer()
        except Exception:  # noqa: BLE001 - a failed settings load or writer construction cannot fail the upload.
            homes.logger.info("home job_id=%d doc_id=%s reason=local texts=0 embedded=0 held=0 points=0 seconds=0.000",
                              job_id, doc_id)
            return nullcontext(homes.Handle(homes.Counts(reason="local")))
    return home(doc_id, job_id, rows[2], text, deadline, monotonic)


def _finish_failed(
    record: PsycopgUploadRecord, doc_id: str, job_id: int, reason: str, original: str | None,
    written: homes.Handle | None,
) -> bool:
    """A waiter may have failed the row, or a concurrent finish may own its home."""

    wrote = record.finish_upload_failed(doc_id, job_id, reason, original)
    if written is None:
        return wrote
    if not wrote:
        try:
            status = record.expire(doc_id)
        except documents.DocumentFailure:
            homes.logger.info("home drop doc_id=%s reason=database", doc_id)
            return False
        if status is None or status[0] != "failed":
            return False
    written.drop()
    return wrote


def _ingest(
    store_root: Path, parse_sockets: tuple[Path, ...], parse_client_directory: Path,
    doc_id: str, sha256: str, job_id: int, record: PsycopgContainerRecord, depth: int,
    attempt: int | None, parse_call: parsing.ParseFileCall,
    counter_loader: Callable[[TokenizerPin, Path], Counter], clock: Callable[[], datetime],
    monotonic: Callable[[], float], started: float,
    reading: Callable[[], None], finder: assertions.Finder | None, home: HomeFactory | None,
    sleep: Callable[[float], None], stack: ExitStack,
) -> None:
    if attempt is not None:
        _close(store_root, doc_id, sha256, attempt, record, counter_loader, clock, started, reading, monotonic, home, sleep, stack)
        return
    state = record.start(doc_id, job_id)
    if state != "run":
        _LOGGER.info("upload job_id=%d doc_id=%s state=%s seconds=%.3f",
                     job_id, doc_id, state, time.monotonic() - started)
        return

    original_name = None
    parse_reason = None
    written = None
    reserve_answer = None
    chunk_count = None
    locked = False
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

        typed = True
        try:
            with parsed("detect", deadline) as type_destination:
                wire = type_destination.read_bytes()
        except ParseFailure as exc:
            if exc.reason != "invalid":
                raise
            # A server started with the older registry accepts only the bare-key reader.
            typed = False
            with parsed("filetype", deadline) as type_destination:
                wire = type_destination.read_bytes()
        try:
            if typed:
                accepted, file_type = allowlist.read_typed_wire(wire)
            else:
                accepted, file_type = allowlist.ACCEPTED_TYPES[wire.decode("ascii")], None
            build = None if accepted.container else OUTPUT_BUILDERS[accepted.reader_key]
        except (KeyError, ValueError):
            raise documents.DocumentFailure("local") from None
        if build is None:
            with parsed(accepted.reader_key, deadline) as listing:
                members.first_pass(host, store_root, listing, doc_id, sha256, job_id, depth, record, started)
            return

        with ExitStack() as extra:
            pass_deadline = deadline - LAYOUT_RESERVE_SECONDS

            def optional_pass(reader: str, reasons: frozenset[str]) -> tuple[Path | None, str | None]:
                """Draw each pass from the same budget, preserving the row's reserve."""
                if monotonic() >= pass_deadline:
                    return None, "deadline"
                try:
                    return extra.enter_context(parsed(reader, pass_deadline)), None
                except ParseFailure as exc:
                    if exc.reason in {"cancelled", "busy"}:
                        if monotonic() >= deadline:
                            raise
                    elif exc.reason not in reasons:
                        raise
                    return None, exc.reason

            ocr_reader = OCR_READERS.get(accepted.reader_key)
            destination: Path | None
            try:
                destination = extra.enter_context(parsed(accepted.reader_key, deadline))
            except ParseFailure as exc:
                if ocr_reader is None or exc.reason not in {"empty", "damaged"}:
                    raise
                destination = None

            ocr_fallback = None
            if ocr_reader is not None and destination is not None:
                with destination.open("rb") as source:
                    if not pdfpages.ocr_owed(source):
                        ocr_reader = None
            if ocr_reader is not None:
                recognised, ocr_fallback = optional_pass(ocr_reader, OCR_FALLBACK_REASONS)
                if recognised is not None:
                    destination = recognised
                else:
                    assert ocr_fallback is not None
                    if ocr_fallback in {"cancelled", "busy"}:
                        ocr_fallback = "deadline"
                    _LOGGER.info("upload job_id=%d doc_id=%s ocr_fallback=%s", job_id, doc_id, ocr_fallback)
                    if destination is None:
                        # A parse slot wait maps to the row's deadline through busy.
                        raise ParseFailure("busy" if ocr_fallback == "deadline" else ocr_fallback)
                    build = partial(_pdf_output, ocr_fallback=ocr_fallback)

            assert destination is not None
            layout = None
            fallback = None
            if layout_reader := LAYOUT_READERS.get(accepted.reader_key):
                layout, fallback = optional_pass(layout_reader, LAYOUT_FALLBACK_REASONS)
            pipeline = PIPELINES[PIPELINE_VERSION]
            count = _counter(pipeline, counter_loader)
            try:
                output = build(destination, layout, pipeline, count)
            except layoutwire.LayoutWireError:
                # Only the layout was refused. Recheck the page wire independently.
                fallback = "wire"
                with destination.open("rb") as source:
                    output = _pdf_result(pdfpages.build(
                        source, pipeline, count, layout_refused=True, ocr_fallback=ocr_fallback,
                    ))
            if fallback is not None:
                _LOGGER.info("upload job_id=%d doc_id=%s layout_fallback=%s", job_id, doc_id, fallback)
        properties = _properties(parsed, file_type, deadline, monotonic, record, doc_id, job_id)
        rows = _rows(doc_id, pipeline, count, output)
        text, _, _, counts, _, facts = output
        chunk_count = len(rows[2])
        if finder is None:
            finder = _default_finder()
        pass_started = time.monotonic()
        asserted = assertions.build(doc_id, pipeline.version, text, rows[0], finder)
        pass_seconds = time.monotonic() - pass_started
        by_type = collections.Counter(row.cite_type for row in asserted)
        counts_by_type = "".join(f" {name}={by_type[name]}" for name in sorted(by_type))
        _LOGGER.info(
            "upload job_id=%d doc_id=%s chars=%d citations=%d%s seconds=%.3f",
            job_id, doc_id, len(text), len(asserted), counts_by_type, pass_seconds,
        )
        locked = _lock(record, doc_id, job_id, chunk_count, sleep)
        if not locked:
            return
        reserve_answer = record.reserve(doc_id, job_id, chunk_count)
        if reserve_answer == "unread":
            reading()
            reserve_answer = record.reserve(doc_id, job_id, chunk_count)
        if reserve_answer == "skip":
            _LOGGER.info("upload job_id=%d doc_id=%s state=skip reserve=%s chunks=%d seconds=%.3f",
                         job_id, doc_id, reserve_answer, chunk_count, time.monotonic() - started)
            return
        if reserve_answer == "reserved":
            written = stack.enter_context(_home(record, home, doc_id, job_id, rows, output[0], deadline, monotonic))
            _finish_ready(
                host, store_root, record, doc_id, job_id, sha256, pipeline, text, rows, clock,
                file_type=file_type, asserted=asserted, facts=facts, properties=properties,
            )
            encoding = ""
            if facts is not None:
                encoding = f" encoding={facts.word} assumed={facts.assumed} replaced={facts.replaced}"
            _LOGGER.info(
                "upload job_id=%d doc_id=%s state=ready type=%s reserve=%s chars=%d sections=%d chunks=%d "
                "anchors=%d %s%s embedded=%d home_seconds=%.3f seconds=%.3f",
                job_id, doc_id, accepted.key, reserve_answer, len(text), len(rows[0]), chunk_count,
                len(rows[1]), " ".join(f"{name}={value}" for name, value in counts), encoding,
                written.counts.embedded, written.counts.seconds, time.monotonic() - started,
            )
            return
        reason = room.ROOM_REASON if reserve_answer == room.ROOM_REASON else "interrupted"
    except ParseFailure as exc:
        parse_reason = exc.reason
        reason = PARSE_ROW_REASONS[parse_reason]
        if parse_reason == "cancelled" and monotonic() >= deadline:
            reason = "deadline"
    except (worddocs.WordOutputError, webpages.WebPageOutputError):
        reason = "written"
    except (
        documents.DocumentFailure, room.RoomFailure, OSError, UnicodeDecodeError,
        table.TableError, pagewire.PageWireError, docwire.DocumentWireError, textwire.TextWireError,
        blockwire.BlockWireError,
        limits.LimitExceeded, MemberError,
    ) as exc:
        reason = "interrupted"
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s", job_id, doc_id,
                     exc.reason if isinstance(exc, (documents.DocumentFailure, room.RoomFailure)) else "local")

    if not locked and not _lock(record, doc_id, job_id, chunk_count, sleep):
        return
    wrote = _finish_failed(record, doc_id, job_id, reason, original_name, written)
    _LOGGER.info("upload job_id=%d doc_id=%s state=%s requested_reason=%s parse_reason=%s reserve=%s chunks=%s seconds=%.3f",
                 job_id, doc_id, "failed" if wrote else "skip", reason, parse_reason,
                 reserve_answer, chunk_count, time.monotonic() - started)


def _close(
    store_root: Path, doc_id: str, sha256: str, attempt: int, record: PsycopgContainerRecord,
    counter_loader: Callable[[TokenizerPin, Path], Counter], clock: Callable[[], datetime],
    started: float, reading: Callable[[], None], monotonic: Callable[[], float],
    home: HomeFactory | None, sleep: Callable[[float], None], stack: ExitStack,
) -> None:
    """Write a container's listing once every member has settled, under its first pass's attempt."""

    reserve_answer = None
    chunk_count = None
    locked = False
    written = None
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
        locked = _lock(record, doc_id, attempt, chunk_count, sleep)
        if not locked:
            return
        reserve_answer = record.reserve(doc_id, attempt, chunk_count)
        if reserve_answer == "unread":
            reading()
            reserve_answer = record.reserve(doc_id, attempt, chunk_count)
        if reserve_answer == "skip":
            _LOGGER.info("upload job_id=%d doc_id=%s state=skip reserve=%s chunks=%d seconds=%.3f",
                         attempt, doc_id, reserve_answer, chunk_count, time.monotonic() - started)
            return
        if reserve_answer == "reserved":
            deadline = monotonic()
            deadline += record.seconds_left(doc_id, attempt)
            written = stack.enter_context(_home(record, home, doc_id, attempt, rows, built.text, deadline, monotonic))
            finish = (members.MEMBER_CLOSE_FINISH_SQL, (doc_id, attempt, built.starts, built.ends))
            _finish_ready(
                host, store_root, record, doc_id, attempt, sha256, pipeline, built.text, rows, clock,
                (finish,), file_type=None,
            )
            _LOGGER.info(
                "upload job_id=%d doc_id=%s state=ready type=zip members=%d chars=%d chunks=%d "
                "embedded=%d home_seconds=%.3f seconds=%.3f",
                attempt, doc_id, len(built.starts), len(built.text), chunk_count,
                written.counts.embedded, written.counts.seconds, time.monotonic() - started,
            )
            return
        reason = room.ROOM_REASON if reserve_answer == room.ROOM_REASON else "interrupted"
    except (documents.DocumentFailure, room.RoomFailure, OSError, UnicodeDecodeError, MemberError) as exc:
        reason = "interrupted"
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s", attempt, doc_id,
                     exc.reason if isinstance(exc, (documents.DocumentFailure, room.RoomFailure)) else "local")

    if not locked and not _lock(record, doc_id, attempt, chunk_count, sleep):
        return
    wrote = _finish_failed(record, doc_id, attempt, reason, sha256, written)
    _LOGGER.info("upload job_id=%d doc_id=%s state=%s requested_reason=%s reserve=%s chunks=%s seconds=%.3f",
                 attempt, doc_id, "failed" if wrote else "skip", reason,
                 reserve_answer, chunk_count, time.monotonic() - started)
