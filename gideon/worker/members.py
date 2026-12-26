"""Store member links and build a sealed container's listing for the upload job."""

import logging
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Final

from gideon.host import cas
from gideon.host.report import Problem
from gideon.host.sysio import RealHost
from gideon.parse import allowlist, limits
from gideon.parse.members import MemberError, Splitter

from . import documents, listing

MEMBER_PUT_SQL: Final = "SELECT * FROM public.member_put(%s, %s, %s, %s, %s, %s)"
MEMBER_SEAL_SQL: Final = "SELECT public.member_seal(%s, %s, %s, %s, %s)"
MEMBER_CLOSE_START_SQL: Final = "SELECT public.member_close_start(%s, %s, %s, %s)"
# UNION ALL counts each occurrence of a shared document under its own top-level link.
MEMBER_READ_SQL: Final = """
WITH RECURSIVE links AS (
    SELECT m.position, m.reason, m.member, d.status, d.failure_reason, c.manifest_sha256
    FROM public.document_members AS m JOIN public.documents AS c ON c.doc_id = m.container
    LEFT JOIN public.documents AS d ON d.doc_id = m.member
    WHERE m.container = %s AND c.job_id = %s AND c.status = 'processing'
), descendants AS (
    SELECT l.position, m.member, d.status
    FROM links AS l JOIN public.document_members AS m ON m.container = l.member
    LEFT JOIN public.documents AS d ON d.doc_id = m.member
    WHERE l.status = 'ready'
    UNION ALL
    SELECT parent.position, m.member, d.status
    FROM descendants AS parent
    JOIN public.document_members AS m ON m.container = parent.member
    LEFT JOIN public.documents AS d ON d.doc_id = m.member
    WHERE parent.status = 'ready'
), files AS (
    SELECT position, count(*) AS total, count(*) FILTER (WHERE status IS DISTINCT FROM 'ready') AS unread
    FROM descendants AS f
    WHERE f.status IS DISTINCT FROM 'ready' OR NOT EXISTS (
        SELECT 1 FROM public.document_members AS child WHERE child.container = f.member
    )
    GROUP BY position
)
SELECT l.position, l.reason, l.status, l.failure_reason, l.manifest_sha256, files.total, files.unread
FROM links AS l LEFT JOIN files ON files.position = l.position
ORDER BY l.position
"""
MEMBER_CLOSE_FINISH_SQL: Final = "SELECT public.member_close_finish(%s, %s, %s::integer[], %s::integer[])"
# exempt: a short delay lets member jobs advance between checks of the same attempt.
CLOSE_WAIT_SECONDS: Final = 3
_CLOSE_STATES: Final = frozenset({"skip", "deadline", "wait", "room", "interrupted", "run"})
_PUT_STATES: Final = frozenset({"skip", "opened", "processing", "ready", "failed"})
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_WORD: Final = re.compile(r"[a-z][a-z-]*")
_LOGGER = logging.getLogger(__name__)


class MemberStatements(documents.PsycopgDocumentRecord):
    """Write each link and seal the manifest under the container's attempt lock."""

    def member_put(
        self, container: str, job_id: int, position: int, sha256: str | None,
        reason: str | None, depth: int,
    ) -> str:
        args = (container, job_id, position, sha256, reason, depth)
        rows = self._run(((MEMBER_PUT_SQL, args),), read=True)
        if len(rows) != 1 or len(rows[0]) != 5:
            raise documents.DocumentFailure("database")
        doc_id, state, failure, canonical, deadline = rows[0]
        if not isinstance(state, str) or state not in _PUT_STATES:
            raise documents.DocumentFailure("database")
        for digest in (doc_id, canonical):
            if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
                raise documents.DocumentFailure("database")
        if failure is not None and (not isinstance(failure, str) or not _WORD.fullmatch(failure)):
            raise documents.DocumentFailure("database")
        if deadline is not None and not isinstance(deadline, datetime):
            raise documents.DocumentFailure("database")
        return state

    def member_seal(
        self, container: str, job_id: int, count: int, manifest_sha256: str, sha256: str,
    ) -> str:
        args = (container, job_id, count, manifest_sha256, sha256)
        rows = self._run(((MEMBER_SEAL_SQL, args),), read=True)
        if (len(rows) != 1 or len(rows[0]) != 1
                or not isinstance(rows[0][0], str) or rows[0][0] not in {"skip", "sealed"}):
            raise documents.DocumentFailure("database")
        return rows[0][0]

    def member_close_start(self, container: str, attempt: int, sha256: str) -> str:
        args = (container, attempt, sha256, CLOSE_WAIT_SECONDS)
        rows = self._run(((MEMBER_CLOSE_START_SQL, args),), read=True)
        if (len(rows) != 1 or len(rows[0]) != 1
                or not isinstance(rows[0][0], str) or rows[0][0] not in _CLOSE_STATES):
            raise documents.DocumentFailure("database")
        return rows[0][0]

    def outcomes(self, container: str, attempt: int) -> tuple[str, list[listing.Outcome]]:
        rows = self._run(((MEMBER_READ_SQL, (container, attempt)),), read=True)
        if not rows or len(rows[0]) != 7:
            raise documents.DocumentFailure("database")
        name = rows[0][4]
        if not isinstance(name, str) or not _DIGEST.fullmatch(name):
            raise documents.DocumentFailure("database")
        outcomes = []
        for position, row in enumerate(rows):
            if len(row) != 7 or type(row[0]) is not int or row[0] != position or row[4] != name:
                raise documents.DocumentFailure("database")
            outcomes.append(listing.Outcome(*row[:4], *row[5:]))
        return name, outcomes


def closing_pass(
    host: RealHost, store_root: Path, doc_id: str, sha256: str, attempt: int, record: MemberStatements,
) -> tuple[str, listing.Listing | None]:
    """Only a settled attempt needs its manifest and final outcomes."""

    state = record.member_close_start(doc_id, attempt, sha256)
    if state != "run":
        return state, None
    name, outcomes = record.outcomes(doc_id, attempt)
    manifest = cas.get(host, name, root=store_root)
    if isinstance(manifest, Problem):
        raise documents.DocumentFailure("store")
    try:
        return state, listing.build(manifest.decode("utf-8"), outcomes)
    except ValueError:
        raise MemberError from None


def first_pass(
    host: RealHost, store_root: Path, destination: Path, doc_id: str, sha256: str,
    job_id: int, depth: int, record: MemberStatements, started: float,
) -> None:
    """Stream each accepted member once and seal only a complete wire.

    A refused wire, store, or record raises, and the job closes the attempt.
    """

    member_depth = depth + 1
    manifest = bytearray()
    refused: Counter[str] = Counter()
    count = carried = joined = directories = 0
    try:
        with destination.open("rb") as source:
            splitter = Splitter(source, limits.MEMBER_SIZE_BYTES)
            for member, blocks in splitter:
                reason = member.reason
                digest = None
                if member.key is not None:
                    accepted = allowlist.ACCEPTED_TYPES[member.key]
                    if accepted.container and member_depth >= limits.NESTING_DEPTH:
                        reason = "nesting"
                    else:
                        stored = cas.put_stream(host, blocks, limits.MEMBER_SIZE_BYTES, root=store_root)
                        if isinstance(stored, Problem):
                            raise documents.DocumentFailure("store")
                        digest = stored
                state = record.member_put(doc_id, job_id, member.position, digest, reason, member_depth)
                if state == "skip":
                    return
                if reason is not None:
                    refused[reason] += 1
                else:
                    carried += 1
                    if state != "opened":
                        joined += 1
                manifest.extend((member.path or "").encode("utf-8"))
                manifest.extend(b"\n")
                count += 1
            if splitter.closing is None:
                raise MemberError
            directories = splitter.closing.directories
        name = cas.put(host, bytes(manifest), root=store_root)
        if isinstance(name, Problem):
            raise documents.DocumentFailure("store")
        record.member_seal(doc_id, job_id, count, name, sha256)
    finally:
        _LOGGER.info(
            "upload job_id=%d doc_id=%s members=%d carried=%d joined=%d refused=%s directories=%d seconds=%.3f",
            job_id, doc_id, count, carried, joined, dict(refused), directories, time.monotonic() - started,
        )
