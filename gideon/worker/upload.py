"""Process a queued upload into its canonical document and chunks."""

import hashlib
import io
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final

import gideon.host.cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import allowlist, limits, table
from gideon.parse.client import ParseFailure

from . import dense, documents, parsing, room, sections, settings, sheets
from .caselaw import MODELS_ROOT
from .pipeline import PIPELINE_VERSION, PIPELINES, Pipeline, TokenizerPin
from .tokens import Counter, TokenizerProblem, load_counter

UPLOAD_TASK: Final = "gideon.worker.tasks.upload"
UPLOAD_QUEUE: Final = "upload"
UPLOAD_PRIORITY: Final = 1  # exempt: uploads precede the default-priority corpus jobs.
DOC_ID_PREFIX: Final = b"matter\n"
HASH_PATTERN: Final = re.compile(r"[0-9a-f]{64}")
UPLOAD_FAILURE_REASONS: Final = frozenset({"invalid", "store", "database", "local", "chunker"})
# The row's reason for each way a parse fails.
PARSE_ROW_REASONS: Final = MappingProxyType({
    **{reason: reason for reason in limits.BOUND_REASONS | limits.READER_REFUSAL_REASONS},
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

type _Output = tuple[str, tuple[documents.SectionSpan, ...], tuple[documents.AnchorSpan, ...], table.Closing]


def _text_output(path: Path, pipeline: Pipeline, count: Counter) -> _Output:
    del pipeline, count
    text = path.read_bytes().decode("utf-8")
    section = sections.Section("unknown", "none", 0, len(text), None, None, None)
    return text, (section,), (), table.Closing(0, 0, 0, 0, 0, 0)


def _sheet_output(path: Path, pipeline: Pipeline, count: Counter) -> _Output:
    with path.open("rb") as source:
        assembled = table.assemble(source, limits.SHEET_OUTPUT_BYTES)
    text, section_spans, anchor_spans = sheets.build(assembled, pipeline, count)
    return text, section_spans, anchor_spans, assembled.counts


OUTPUT_BUILDERS: Final[Mapping[str, Callable[[Path, Pipeline, Counter], _Output]]] = MappingProxyType({
    "text": _text_output,
    "sheet": _sheet_output,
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


def validate_arguments(doc_id: str, sha256: str, job_id: int) -> None:
    """Refuse malformed or mismatched identities before any I/O."""

    if (
        type(job_id) is not int or job_id < 1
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


def _clock() -> datetime:
    return datetime.now(UTC)


def ingest(
    store_root: Path, parse_sockets: tuple[Path, ...], parse_client_directory: Path,
    doc_id: str, sha256: str, job_id: int, record: PsycopgUploadRecord,
    *, parse_call: parsing.ParseFileCall = parsing.parse_file,
    counter_loader: Callable[[TokenizerPin, Path], Counter] = load_counter,
    clock: Callable[[], datetime] = _clock,
    monotonic: Callable[[], float] = time.monotonic,
    reading: Callable[[], None] | None = None,
) -> None:
    """Read one upload and commit its guarded ready update and child rows."""

    validate_arguments(doc_id, sha256, job_id)
    started = time.monotonic()
    try:
        try:
            _ingest(
                store_root, parse_sockets, parse_client_directory, doc_id, sha256, job_id,
                record, parse_call, counter_loader, clock, monotonic, started,
                record.read_room if reading is None else reading,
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


def _ingest(
    store_root: Path, parse_sockets: tuple[Path, ...], parse_client_directory: Path,
    doc_id: str, sha256: str, job_id: int, record: PsycopgUploadRecord,
    parse_call: parsing.ParseFileCall,
    counter_loader: Callable[[TokenizerPin, Path], Counter], clock: Callable[[], datetime],
    monotonic: Callable[[], float], started: float,
    reading: Callable[[], None],
) -> None:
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
        type_destination = staging / f"{doc_id}-{job_id}-{secrets.token_hex(8)}"
        try:
            with io.BytesIO(original) as source:
                parse_call(
                    parse_sockets, parse_client_directory, "filetype", source, type_destination,
                    deadline=deadline, clock=monotonic,
                )
            try:
                accepted = allowlist.ACCEPTED_TYPES[type_destination.read_bytes().decode("ascii")]
                build = OUTPUT_BUILDERS[accepted.reader_key]
            except (KeyError, UnicodeDecodeError):
                raise documents.DocumentFailure("local") from None
        finally:
            type_destination.unlink(missing_ok=True)
        destination = staging / f"{doc_id}-{job_id}-{secrets.token_hex(8)}"
        try:
            with io.BytesIO(original) as source:
                parse_call(
                    parse_sockets, parse_client_directory, accepted.reader_key, source, destination,
                    deadline=deadline, clock=monotonic,
                )
            pipeline = PIPELINES[PIPELINE_VERSION]
            try:
                count = counter_loader(pipeline.tokenizer, MODELS_ROOT)
            except TokenizerProblem:
                raise documents.DocumentFailure("local") from None
            text, section_spans, anchor_spans, counts = build(destination, pipeline, count)
        finally:
            destination.unlink(missing_ok=True)
        section_rows = documents.section_rows(doc_id, pipeline.version, section_spans)
        anchor_rows = documents.anchor_rows(doc_id, pipeline.version, anchor_spans)
        chunk_rows = documents.chunk_rows(doc_id, pipeline, text, section_rows, (), count)
        chunk_count = len(chunk_rows)
        reserve_answer = record.reserve(doc_id, job_id, chunk_count)
        if reserve_answer == "unread":
            reading()
            reserve_answer = record.reserve(doc_id, job_id, chunk_count)
        if reserve_answer == "skip":
            _LOGGER.info("upload job_id=%d doc_id=%s state=skip reserve=%s chunks=%d seconds=%.3f",
                         job_id, doc_id, reserve_answer, chunk_count, time.monotonic() - started)
            return
        if reserve_answer == "reserved":
            canonical = documents.put(host, store_root, text)
            at = clock()
            record.finish_document_ready(
                doc_id, pipeline.version, sha256, canonical, at, section_rows, anchor_rows, chunk_rows,
                update=(FINISH_READY_SQL, (doc_id, job_id, sha256, canonical, at)),
                closing_statements=((SETTLE_SQL, (doc_id, job_id)),),
            )
            _LOGGER.info(
                "upload job_id=%d doc_id=%s state=ready type=%s reserve=%s chars=%d sections=%d chunks=%d "
                "anchors=%d sheets=%d rows=%d formulas_without_cache=%d sheets_not_read=%d drawings_not_read=%d seconds=%.3f",
                job_id, doc_id, accepted.key, reserve_answer, len(text), len(section_rows), chunk_count,
                len(anchor_rows), counts.sheets, counts.rows, counts.formulas_without_cache,
                counts.sheets_not_read, counts.drawings_not_read, time.monotonic() - started,
            )
            return
        reason = room.ROOM_REASON if reserve_answer == room.ROOM_REASON else "interrupted"
    except ParseFailure as exc:
        parse_reason = exc.reason
        reason = PARSE_ROW_REASONS[parse_reason]
        if parse_reason == "cancelled" and monotonic() >= deadline:
            reason = "deadline"
    except (documents.DocumentFailure, room.RoomFailure, OSError, UnicodeDecodeError, table.TableError, limits.LimitExceeded) as exc:
        reason = "interrupted"
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s", job_id, doc_id,
                     exc.reason if isinstance(exc, (documents.DocumentFailure, room.RoomFailure)) else "local")

    wrote = record.finish_upload_failed(doc_id, job_id, reason, original_name)
    _LOGGER.info("upload job_id=%d doc_id=%s state=%s requested_reason=%s parse_reason=%s reserve=%s chunks=%s seconds=%.3f",
                 job_id, doc_id, "failed" if wrote else "skip", reason, parse_reason,
                 reserve_answer, chunk_count, time.monotonic() - started)
