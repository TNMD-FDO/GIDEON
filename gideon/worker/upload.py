"""Process a queued upload into its canonical document and chunks."""

import hashlib
import logging
import re
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import gideon.host.cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost

from . import documents, sections, uploadtext
from .caselaw import MODELS_ROOT
from .pipeline import PIPELINE_VERSION, PIPELINES, TokenizerPin
from .tokens import Counter, TokenizerProblem, load_counter

UPLOAD_TASK: Final = "gideon.worker.tasks.upload"
UPLOAD_QUEUE: Final = "upload"
UPLOAD_PRIORITY: Final = 1  # exempt: uploads precede the default-priority corpus jobs.
DOC_ID_PREFIX: Final = b"matter\n"
HASH_PATTERN: Final = re.compile(r"[0-9a-f]{64}")
UPLOAD_FAILURE_REASONS: Final = frozenset({"invalid", "store", "database", "local", "chunker"})
ROW_FAILURE_REASONS: Final = uploadtext.TEXT_FAILURE_REASONS | {"deadline", "interrupted"}
START_STATES: Final = frozenset({"run", "skip", "closed"})

START_SQL: Final = "SELECT public.upload_start(%s, %s)"
FINISH_READY_SQL: Final = "SELECT public.upload_finish_ready(%s, %s, %s, %s, %s)"
FINISH_FAILED_SQL: Final = "SELECT public.upload_finish_failed(%s, %s, %s, %s)"
EXPIRE_SQL: Final = "SELECT * FROM public.upload_expire(%s)"

_LOGGER = logging.getLogger(__name__)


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


class PsycopgUploadRecord(documents.PsycopgDocumentRecord):
    """Use guarded upload transitions in the document writer's transactions."""

    def start(self, doc_id: str, job_id: int) -> str:
        rows = self._run(((START_SQL, (doc_id, job_id)),), read=True)
        if (len(rows) != 1 or len(rows[0]) != 1
                or not isinstance(rows[0][0], str) or rows[0][0] not in START_STATES):
            raise documents.DocumentFailure("database")
        return rows[0][0]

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
    store_root: Path, doc_id: str, sha256: str, job_id: int, record: PsycopgUploadRecord,
    *, counter_loader: Callable[[TokenizerPin, Path], Counter] = load_counter,
    clock: Callable[[], datetime] = _clock,
) -> None:
    """Read one upload and commit its guarded ready update and child rows."""

    validate_arguments(doc_id, sha256, job_id)
    started = time.monotonic()
    try:
        try:
            _ingest(store_root, doc_id, sha256, job_id, record, counter_loader, clock, started)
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
    store_root: Path, doc_id: str, sha256: str, job_id: int, record: PsycopgUploadRecord,
    counter_loader: Callable[[TokenizerPin, Path], Counter], clock: Callable[[], datetime],
    started: float,
) -> None:
    state = record.start(doc_id, job_id)
    if state != "run":
        _LOGGER.info("upload job_id=%d doc_id=%s state=%s seconds=%.3f",
                     job_id, doc_id, state, time.monotonic() - started)
        return

    original_name = None
    try:
        host = RealHost()
        original = gideon.host.cas.get(host, sha256, root=store_root)
        if isinstance(original, Problem):
            raise documents.DocumentFailure("store")
        original_name = sha256
        text = uploadtext.read_text(original)
        pipeline = PIPELINES[PIPELINE_VERSION]
        try:
            count = counter_loader(pipeline.tokenizer, MODELS_ROOT)
        except TokenizerProblem:
            raise documents.DocumentFailure("local") from None
        section_rows = documents.section_rows(
            doc_id, pipeline.version, (sections.Section("unknown", "none", 0, len(text), None, None, None),),
        )
        chunk_rows = documents.chunk_rows(doc_id, pipeline, text, section_rows, (), count)
        canonical = documents.put(host, store_root, text)
        at = clock()
        record.finish_document_ready(
            doc_id, pipeline.version, sha256, canonical, at, section_rows, (), chunk_rows,
            update=(FINISH_READY_SQL, (doc_id, job_id, sha256, canonical, at)),
        )
    except uploadtext.TextFailure as exc:
        reason = exc.reason
    except (documents.DocumentFailure, OSError) as exc:
        reason = "interrupted"
        _LOGGER.info("upload job_id=%d doc_id=%s reason=%s", job_id, doc_id,
                     exc.reason if isinstance(exc, documents.DocumentFailure) else "local")
    else:
        _LOGGER.info("upload job_id=%d doc_id=%s state=ready chars=%d sections=%d chunks=%d seconds=%.3f",
                     job_id, doc_id, len(text), len(section_rows), len(chunk_rows), time.monotonic() - started)
        return

    wrote = record.finish_upload_failed(doc_id, job_id, reason, original_name)
    _LOGGER.info("upload job_id=%d doc_id=%s state=%s requested_reason=%s seconds=%.3f",
                 job_id, doc_id, "failed" if wrote else "skip", reason, time.monotonic() - started)
