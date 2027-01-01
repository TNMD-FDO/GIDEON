"""Office-wide chat, upload, feedback, operational partition, and audit archive retention.

The site's kept-turn policy controls capture and exits. The partitions and
archives stages expire operational records after capture and before sign-in. Exits run after
selection and before frontend deletion. Each owner's chats go before their
uploads, with surviving chats and knowledge bases protecting shared files.
The sweep finds ratings omitted from the listing through the ids route and reads them by id.
Feedback goes by age, with a swept chat, as a confirmed Legal orphan, or
when its chat is in no account's listing and a read by id finds it gone.
With keeping on, a Legal rating goes only once confirmed, once it has stood
unreadable past a bounded hold, or when it predates the switch to keeping and
no copy of it remains.
Audit writes carry identifiers, counts, ages, and outcome words.
"""

import re
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final, Literal, Protocol
from urllib.parse import quote

from gideon.host import (
    audit,
    auditarchives,
    backuplock,
    documentends,
    keepingrecord,
    keptexits,
    keptturns,
    owui,
    owuifeedbackshapes,
    owuiturn,
    partitiondrops,
    report,
    secrets,
    sessionends,
    site,
    stack,
    tls,
)
from gideon.host.render.owui import BREAK_GLASS, LEGAL_PIPE_ID, OWUI_DATA_DIR
from gideon.host.report import Problem, StageResult
from gideon.host.sysio import Host, LockingHost, LstatHost, PathLike, RealHost


class RetentionHost(LockingHost, LstatHost, Protocol):
    """The retention lock and the host's non-following archive metadata reads."""


_SITE_PATH: Final[str] = "/etc/gideon/site.yaml"
_RENDERED_DIR: Final[str] = "/etc/gideon/rendered"
# Exempt operational constant: the reboot catch-up wait, in attempts of 5 s.
_READY_ATTEMPTS: Final[int] = 12
# exempt: an operational bound, deciding no answer. A sync holds its lock for seconds.
_SYNC_LOCK_WAIT_SECONDS: Final = 60
# The admin chat listing's fixed page size.
_CHAT_PAGE_SIZE: Final[int] = 60
_DAY_SECONDS: Final = 24 * 60 * 60
RETENTION_DAYS: Final[Mapping[str, int]] = {
    "1d": 1,
    "7d": 7,
    "30d": 30,
    "60d": 60,
    "90d": 90,
    "180d": 180,
    "1y": 365,
}
# An audit row keeps a feedback row's chat reference only when it is id-shaped.
_CHAT_ID_SHAPE: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True, slots=True)
class SweepReport:
    """The run's counts and the first content-free problem of each kind."""

    accounts: int = 0
    chats_read: int = 0
    candidates: int = 0
    chats_swept: int = 0
    chats_vanished: int = 0
    chats_resumed: int = 0
    chats_failed: int = 0
    files_named: int = 0
    files_deleted: int = 0
    files_gone: int = 0
    files_kept: int = 0
    files_failed: int = 0
    feedback_read: int = 0
    feedback_unlisted: int = 0
    feedback_by_age: int = 0
    feedback_with_chat: int = 0
    feedback_orphaned: int = 0
    feedback_chat_deleted: int = 0
    feedback_held: int = 0
    feedback_gone: int = 0
    feedback_failed: int = 0
    sessions: sessionends.SessionResult = field(default_factory=sessionends.SessionResult)
    documents: documentends.DocumentResult = field(default_factory=documentends.DocumentResult)
    audit_written: int = 0
    chats_problem: Problem | None = None
    files_problem: Problem | None = None
    feedback_problem: Problem | None = None
    audit_problem: Problem | None = None


@dataclass(frozen=True, slots=True)
class SweptChat:
    """A deleted chat and the file outcomes and feedback ids swept with it."""

    owner_id: str
    chat_id: str
    files: tuple[tuple[str, str], ...]
    feedback: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _ListedChat:
    chat_id: str
    expired: bool
    idle_s: int


@dataclass(frozen=True, slots=True)
class _Feedback:
    feedback_id: str
    user_id: str
    chat_id: str | None
    model_id: str | None
    updated_at: int
    expired: bool


def cutoff(clock_now: float, value: str, *, key: str = "retention.chats") -> int:
    """The epoch-second boundary for an office retention interval."""

    if value not in RETENTION_DAYS:
        raise ValueError(f"{key} in the site file is invalid.")
    return int(clock_now) - RETENTION_DAYS[value] * _DAY_SECONDS


def _idle_bands(ages: Iterable[int]) -> dict[str, int]:
    """Count chats under the shortest interval that would keep them."""

    bands = dict.fromkeys((*RETENTION_DAYS, "older"), 0)
    for age in ages:
        for interval, days in RETENTION_DAYS.items():
            if age <= days * _DAY_SECONDS:
                bands[interval] += 1
                break
        else:
            bands["older"] += 1
    return bands


def _root_fix() -> str:
    return report.root_fix("retention sweep")


def _password_fix() -> str:
    return report.apply_fix()


def _audit_fix() -> str:
    return stack.logs_fix(_RENDERED_DIR, "postgres")


def _frontend_fix() -> str:
    return stack.logs_fix(_RENDERED_DIR, "open-webui")


def _refuse(problem: str, fix: str) -> int:
    print(report.refusal("retention sweep", problem, fix), file=sys.stderr)
    return 1


def _invalid() -> owui.OwuiError:
    return owui.OwuiError("Open WebUI returned an invalid retention response.", _frontend_fix())


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not value or any(char in value for char in "\r\n\x00"):
        raise _invalid()
    return value


def _updated_at(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid()
    return value


def _expired(updated_at: object, boundary: int) -> bool:
    return _updated_at(updated_at) < boundary


def _body(response: owui.Response) -> object:
    if response.status != 200:
        raise owui.OwuiError(
            f"Open WebUI retention request returned HTTP {response.status}.", _frontend_fix()
        )
    return response.body


@dataclass(frozen=True, slots=True)
class _ChatRecord:
    expired: bool
    files: tuple[str, ...]


def _chat_record(client: owui.Client, chat_id: str, boundary: int) -> _ChatRecord | None:
    """A chat's own expiry and file ids, read by id; None once it is gone."""

    response = client.request("GET", owuifeedbackshapes.chat_path(chat_id))
    if response.status in owuiturn.NOT_FOUND_STATUSES:
        return None
    body = _body(response)
    if not isinstance(body, Mapping):
        raise _invalid()
    # The listing may be minutes old: a chat resumed since is judged afresh.
    expired = _expired(body.get("updated_at"), boundary)
    chat = body.get("chat")
    if not isinstance(chat, Mapping):
        raise _invalid()
    sources: list[object] = [chat.get("files")]
    history = chat.get("history")
    if history is not None:
        if not isinstance(history, Mapping):
            raise _invalid()
        messages = history.get("messages", {})
        if not isinstance(messages, Mapping):
            raise _invalid()
        for message in messages.values():
            if not isinstance(message, Mapping):
                raise _invalid()
            sources.append(message.get("files"))
    identifiers: set[str] = set()
    for source in sources:
        if source is None:
            continue
        if not isinstance(source, list):
            raise _invalid()
        for item in source:
            if not isinstance(item, Mapping) or item.get("type") != "file":
                continue
            identifier = item.get("id")
            if isinstance(identifier, str) and identifier:
                identifiers.add(_identifier(identifier))
    return _ChatRecord(expired, tuple(sorted(identifiers)))


def _act_file(
    client: owui.Client, owner_id: str, identifier: str, references: Callable[[], set[str] | Problem],
    knowledge_files: set[str], ending_chat_ids: Set[str], claim: Callable[[str, Set[str]], str | Problem],
) -> str | Problem:
    """Claim a file only after the frontend reads establish that it can be deleted."""

    try:
        path = f"/api/v1/files/{quote(identifier, safe='')}"
        response = client.request("GET", path)
        if response.status == 404:
            return "gone"
        body = _body(response)
        if not isinstance(body, Mapping):
            raise _invalid()
        if _identifier(body.get("user_id")) != owner_id:
            return "kept:other-owner"
        protected = references()
        if isinstance(protected, Problem):
            return protected
        if identifier in protected:
            return "kept:still-named"
        if identifier in knowledge_files:
            return "kept:knowledge"
        decision = claim(identifier, ending_chat_ids)
        if isinstance(decision, Problem):
            return decision
        if decision == "held":
            return "kept:session"
        if decision != "claimed":
            return "failed"
        response = client.request("DELETE", path)
        if response.status == 404:
            return "gone"
        _body(response)
        return "deleted"
    except (owui.OwuiError, OSError):
        return "failed"


class _Sweep:
    """One selected run, retaining identifiers rather than chat records."""

    def __init__(
        self, client: owui.Client, io: Host, rendered_dir: PathLike, boundary: int,
        *, start_second: int, run_id: str, keeping: bool, capture: keptturns.CaptureResult,
        summary: SweepReport, since: int | None,
    ) -> None:
        self.client = client
        self.io = io
        self.rendered_dir = rendered_dir
        self.boundary = boundary
        self.start_second = start_second
        self.run_id = run_id
        self.keeping = keeping
        self.since = since
        self.capture = capture
        self.kept_ids: frozenset[str] | None = None
        self.summary = summary
        self.actor_user_id: str | None = None
        self.chats: dict[str, tuple[_ListedChat, ...]] = {}
        self.feedback: tuple[_Feedback, ...] = ()
        self.gone_chat_ids: set[str] = set()
        self.knowledge_files: set[str] = set()
        self.chats_complete = False
        self.knowledge_complete = False
        self.claim = partial(sessionends.claim_file, io, rendered_dir)

    def fail(
        self, stage: Literal["chats", "files", "feedback", "sessions", "audit"], problem: str
    ) -> None:
        failure = Problem(problem, _audit_fix() if stage == "audit" else _frontend_fix())
        if stage == "chats":
            self.summary = replace(
                self.summary, chats_failed=self.summary.chats_failed + 1,
                chats_problem=self.summary.chats_problem or failure,
            )
        elif stage == "files":
            self.summary = replace(
                self.summary, files_failed=self.summary.files_failed + 1,
                files_problem=self.summary.files_problem or failure,
            )
        elif stage == "feedback":
            self.summary = replace(
                self.summary, feedback_failed=self.summary.feedback_failed + 1,
                feedback_problem=self.summary.feedback_problem or failure,
            )
        elif stage == "sessions":
            self.summary = replace(self.summary, sessions=replace(
                self.summary.sessions, problem=self.summary.sessions.problem or failure,
            ))
        else:
            self.summary = replace(self.summary, audit_problem=self.summary.audit_problem or failure)

    def select(self) -> None:
        try:
            users = self.client.users_all()
            self.summary = replace(self.summary, accounts=len(users))
            self.actor_user_id = next(
                (
                    _identifier(user.id) for user in users
                    if user.email.casefold() == BREAK_GLASS.email.casefold()
                ),
                None,
            )
            if self.actor_user_id is None:
                raise _invalid()
            for user in users:
                self.chats[_identifier(user.id)] = self.list_chats(user.id)
            self.chats_complete = True
        except (owui.OwuiError, OSError):
            self.fail("chats", "Open WebUI accounts or chat listing could not be read.")

        try:
            for kb in self.client.knowledge_all():
                for item in self.client.paged_items(f"/api/v1/knowledge/{quote(kb.id, safe='')}/files"):
                    self.knowledge_files.add(_identifier(item.get("id")))
            self.knowledge_complete = True
        except (owui.OwuiError, OSError):
            self.fail("files", "Open WebUI knowledge file listing could not be read.")

        try:
            items = self.client.paged_items(owuifeedbackshapes.FEEDBACK_LIST_ROUTE)
            self.summary = replace(self.summary, feedback_read=len(items))
            feedback: dict[str, _Feedback] = {}
            for item in items:
                listed = owuifeedbackshapes.read_listed_item(item)
                identifier = _identifier(listed.id)
                feedback[identifier] = self._feedback_row(
                    identifier, _identifier(listed.user_id), _updated_at(listed.updated_at), listed,
                )
            self.feedback = tuple(feedback.values())
        except (owui.OwuiError, OSError):
            self.fail("feedback", "Open WebUI feedback listing could not be read.")
        else:
            self.read_unlisted_feedback()

    def _feedback_row(
        self, identifier: str, user_id: str, updated_at: int, record: owuifeedbackshapes.ListedItem,
    ) -> _Feedback:
        return _Feedback(
            feedback_id=identifier,
            user_id=user_id,
            chat_id=record.chat_id if isinstance(record.chat_id, str) else None,
            model_id=record.model_id if isinstance(record.model_id, str) else None,
            updated_at=updated_at,
            expired=updated_at < self.boundary,
        )

    def read_unlisted_feedback(self) -> None:
        try:
            response = self.client.request("GET", owuifeedbackshapes.FEEDBACK_IDS_ROUTE)
            rows = owuifeedbackshapes.read_ids(_body(response))
            if rows is None:
                raise _invalid()
            listed = {item.feedback_id for item in self.feedback}
            missing: dict[str, tuple[str, int]] = {}
            for row in rows:
                item = owuifeedbackshapes.read_listed_item(row)
                identifier = _identifier(item.id)
                owner = _identifier(item.user_id)
                updated_at = _updated_at(item.updated_at)
                if identifier not in listed:
                    missing.setdefault(identifier, (owner, updated_at))

            unlisted: list[_Feedback] = []
            for identifier, (owner, updated_at) in missing.items():
                response = self.client.request("GET", owuifeedbackshapes.delete_path(identifier))
                if response.status == 404:
                    self.summary = replace(self.summary, feedback_gone=self.summary.feedback_gone + 1)
                    continue
                record = owuifeedbackshapes.read_listed_item(_body(response))
                if record.id != identifier:
                    raise _invalid()
                unlisted.append(self._feedback_row(identifier, owner, updated_at, record))
        except (owui.OwuiError, OSError):
            self.fail("feedback", "Open WebUI unlisted feedback could not be read.")
            return
        self.feedback += tuple(unlisted)
        self.summary = replace(self.summary, feedback_unlisted=len(unlisted))

    def list_chats(self, user_id: str) -> tuple[_ListedChat, ...]:
        chats: dict[str, _ListedChat] = {}
        page = 1
        while True:
            body = _body(self.client.request(
                "GET", f"/api/v1/chats/list/user/{quote(user_id, safe='')}?page={page}"
            ))
            if not isinstance(body, list):
                raise _invalid()
            self.summary = replace(self.summary, chats_read=self.summary.chats_read + len(body))
            for item in body:
                if not isinstance(item, Mapping):
                    raise _invalid()
                chat_id = _identifier(item.get("id"))
                updated_at = _updated_at(item.get("updated_at"))
                chats[chat_id] = _ListedChat(
                    chat_id, expired=updated_at < self.boundary,
                    idle_s=max(0, self.start_second - updated_at),
                )
            if len(body) < _CHAT_PAGE_SIZE:
                self.summary = replace(
                    self.summary,
                    candidates=self.summary.candidates + sum(chat.expired for chat in chats.values()),
                )
                return tuple(chats.values())
            page += 1

    def row(
        self, kind: str, *, user_id: str | None = None, chat_id: str | None = None,
        detail: Mapping[str, object],
    ) -> audit.AuditRow:
        return audit.AuditRow(
            run_id=self.run_id, kind=kind, actor_user_id=self.actor_user_id,
            user_id=user_id, chat_id=chat_id, kb_ids=(), detail=detail,
        )

    def write(self, rows: tuple[audit.AuditRow, ...]) -> bool:
        if not rows:
            return True
        problem = audit.write_rows(self.io, self.rendered_dir, rows)
        if problem is not None:
            self.fail("audit", "Retention audit write failed.")
            return False
        self.summary = replace(self.summary, audit_written=self.summary.audit_written + len(rows))
        return True

    def exits(self, interval: str, boundary: int | None) -> keptexits.ExitsResult:
        result = keptexits.run(
            self.io, self.rendered_dir, self.client, boundary=boundary, capture=self.capture,
            listed_chat_ids={chat.chat_id for chats in self.chats.values() for chat in chats},
            chats_complete=self.chats_complete,
        )
        self.kept_ids = result.kept_ids
        counts = {
            "expired": result.expired,
            "withdrawn": result.withdrawn,
            "marked": result.marked,
            "dropped": result.dropped,
            "kept": result.kept,
        }
        _print_counted_stage("exits", result.problem, ", ".join(
            f"{key}={'unknown' if count is None else count}" for key, count in counts.items()
        ))
        self.write((self.row("kept_turns_exits", detail={
            **counts, "interval": interval, "outcome": "ok" if result.problem is None else "failed",
        }),))
        return result

    def read_deleted_feedback_chats(self) -> None:
        """Fill the set of unlisted chats that young, unorphaned ratings name and that read gone."""

        listed_chat_ids = {chat.chat_id for chats in self.chats.values() for chat in chats}
        unlisted_chat_ids = {
            item.chat_id for item in self.feedback
            if not item.expired and not self._feedback_orphaned(item)
            and item.chat_id is not None and item.chat_id not in listed_chat_ids
            and _CHAT_ID_SHAPE.fullmatch(item.chat_id) is not None
        }
        self.gone_chat_ids, problem = keptexits.gone_chats(
            self.client, unlisted_chat_ids, self.rendered_dir,
        )
        if problem is not None:
            self.fail("feedback", "Open WebUI deleted chat read failed.")

    def apply(self, interval: str) -> None:
        if self.actor_user_id is None:
            self.fail("audit", "Retention audit writer has no administrator id.")
            return
        if not self.chats_complete:
            return
        self.read_deleted_feedback_chats()
        candidate_owners = {
            chat.chat_id: owner_id
            for owner_id, chats in self.chats.items() for chat in chats if chat.expired
        }
        feedback_candidates = sum(
            item.expired or item.chat_id in candidate_owners or self._feedback_orphaned(item)
            or item.chat_id in self.gone_chat_ids
            for item in self.feedback
        )
        ages = [chat.idle_s for chats in self.chats.values() for chat in chats]
        # The insert, rather than the reachability probe, must succeed before
        # any delete. Applied rows follow each finished account's work.
        if not self.write((self.row("retention_sweep", detail={
            "interval": interval,
            "cutoff": self.boundary,
            "accounts": self.summary.accounts,
            "chats_read": self.summary.chats_read,
            "candidates": self.summary.candidates,
            "feedback_read": self.summary.feedback_read,
            "feedback_unlisted": self.summary.feedback_unlisted,
            "feedback_candidates": feedback_candidates,
            "feedback_unconfirmed": sum(self._feedback_unconfirmed(item) for item in self.feedback),
            "idle_bands": _idle_bands(ages),
            "oldest_idle_s": max(ages, default=None),
        }),)):
            return

        feedback_by_owner: dict[str, list[_Feedback]] = {owner_id: [] for owner_id in self.chats}
        # A rater may belong to another account. A candidate chat's feedback
        # waits for that chat's outcome so it is attributed to the right row.
        for item in self.feedback:
            owner_id = candidate_owners.get(item.chat_id or "", item.user_id)
            feedback_by_owner.setdefault(owner_id, []).append(item)
        for owner_id, feedback in feedback_by_owner.items():
            swept = self.sweep_chats(owner_id)
            feedback_ids, feedback_rows = self.sweep_feedback(feedback, {chat.chat_id for chat in swept})
            swept = tuple(replace(chat, feedback=tuple(feedback_ids.get(chat.chat_id, ()))) for chat in swept)
            self.write(tuple(
                self.row(
                    "chat_swept", user_id=chat.owner_id, chat_id=chat.chat_id,
                    detail={
                        "files": [sessionends.file_detail(identifier, outcome) for identifier, outcome in chat.files],
                        "feedback": list(chat.feedback),
                    },
                ) for chat in swept
            ) + feedback_rows)

    def sweep_chats(self, owner_id: str) -> tuple[SweptChat, ...]:
        discovered = self.discover(self.chats.get(owner_id, ()))
        if discovered is None:
            return ()
        candidates, protected = discovered
        swept: dict[str, tuple[str, ...]] = {}
        for chat_id, files in candidates.items():
            try:
                problem = owuiturn.delete_chat(self.client, chat_id)
            except (owui.OwuiError, OSError):
                problem = Problem("Open WebUI chat deletion failed.", _frontend_fix())
            if problem is not None:
                protected.update(files)
                self.fail("chats", "Open WebUI did not confirm chat deletion.")
                continue
            swept[chat_id] = files
            self.summary = replace(self.summary, chats_swept=self.summary.chats_swept + 1)

        targets = sorted({identifier for files in swept.values() for identifier in files})
        self.summary = replace(self.summary, files_named=self.summary.files_named + len(targets))
        outcomes = {
            identifier: self.sweep_file(owner_id, identifier, protected, swept.keys()) for identifier in targets
        }
        return tuple(
            SweptChat(owner_id, chat_id, tuple((identifier, outcomes[identifier]) for identifier in files), ())
            for chat_id, files in swept.items()
        )

    def discover(
        self, chats: tuple[_ListedChat, ...]
    ) -> tuple[dict[str, tuple[str, ...]], set[str]] | None:
        """An owner's deletable chats with their file ids, and the ids its other chats name.

        None leaves every chat of the owner for the next run: a chat deleted
        before its files' references are known would strand those files,
        since no later listing names that chat again.
        """

        candidates: dict[str, tuple[str, ...]] = {}
        protected: set[str] = set()
        complete = True
        for chat in chats:
            if not chat.expired:
                continue
            try:
                record = _chat_record(self.client, chat.chat_id, self.boundary)
            except (owui.OwuiError, OSError):
                complete = False
                self.fail("chats", "Open WebUI candidate chat could not be read.")
                continue
            if record is None:
                self.summary = replace(self.summary, chats_vanished=self.summary.chats_vanished + 1)
            elif not record.expired:
                protected.update(record.files)
                self.summary = replace(self.summary, chats_resumed=self.summary.chats_resumed + 1)
            else:
                candidates[chat.chat_id] = record.files
        if complete and any(candidates.values()):
            complete = self.knowledge_complete
            for chat in chats:
                if chat.expired or not complete:
                    continue
                try:
                    record = _chat_record(self.client, chat.chat_id, self.boundary)
                except (owui.OwuiError, OSError):
                    complete = False
                    self.fail("files", "Open WebUI surviving chat could not be read.")
                    continue
                if record is not None:
                    protected.update(record.files)
        if not complete:
            self.fail("chats", "An account's chats were left for the next run: their uploads' references could not be read.")
            return None
        return candidates, protected

    def _surviving_files(self, owner_id: str, ending_chat_ids: Set[str]) -> set[str] | Problem:
        """Include expired chats that survived deletion because they can still name uploads."""

        if not self.knowledge_complete:
            return Problem("Open WebUI knowledge file listing was incomplete.", _frontend_fix())
        protected: set[str] = set()
        for chat in self.chats.get(owner_id, ()):
            if chat.chat_id in ending_chat_ids:
                continue
            try:
                record = _chat_record(self.client, chat.chat_id, self.boundary)
            except (owui.OwuiError, OSError):
                return Problem("Open WebUI surviving chat could not be read.", _frontend_fix())
            if record is not None:
                protected.update(record.files)
        return protected

    def sessions(self, *, sleep: Callable[[float], None], clock: Callable[[], float]) -> None:
        """End only chats whose absence can be checked against a complete listing."""

        if not self.chats_complete or self.actor_user_id is None:
            self.fail("sessions", "Open WebUI chat listing was incomplete.")
            return
        listed = {chat.chat_id for chats in self.chats.values() for chat in chats if not chat.expired}

        by_owner: dict[str, set[str] | Problem] = {}

        def act_file(added_by: str, identifier: str, ending_chat_ids: Set[str]) -> str | Problem:
            def references() -> set[str] | Problem:
                # Cache failures too so every upload uses the same reading for this owner.
                if added_by not in by_owner:
                    by_owner[added_by] = self._surviving_files(added_by, ending_chat_ids)
                return by_owner[added_by]

            return _act_file(
                self.client, added_by, identifier, references, self.knowledge_files,
                ending_chat_ids, self.claim,
            )

        result = sessionends.run(
            self.io, self.rendered_dir, self.client, run_id=self.run_id, actor_user_id=self.actor_user_id,
            start_second=self.start_second, listed_chat_ids=listed, act_file=act_file, sleep=sleep, clock=clock,
        )
        self.summary = replace(
            self.summary, sessions=result, audit_written=self.summary.audit_written + result.audit_written,
            audit_problem=self.summary.audit_problem or result.audit_problem,
        )

    def documents(self) -> None:
        """The record rechecks holders under lock, so an incomplete chat list is safe here."""

        if self.actor_user_id is None:
            return
        result = documentends.run(
            self.io, self.rendered_dir, self.client, run_id=self.run_id, actor_user_id=self.actor_user_id,
        )
        self.summary = replace(
            self.summary, documents=result, audit_written=self.summary.audit_written + result.audit_written,
            audit_problem=self.summary.audit_problem or result.audit_problem,
        )

    def sweep_file(self, owner_id: str, identifier: str, protected: set[str], ending_chat_ids: Set[str]) -> str:
        outcome = _act_file(
            self.client, owner_id, identifier, lambda: protected, self.knowledge_files,
            ending_chat_ids, self.claim,
        )
        if isinstance(outcome, Problem):
            self.summary = replace(
                self.summary, files_failed=self.summary.files_failed + 1,
                files_problem=self.summary.files_problem or outcome,
            )
            return "failed"
        if outcome == "gone":
            self.summary = replace(self.summary, files_gone=self.summary.files_gone + 1)
        elif outcome == "deleted":
            self.summary = replace(self.summary, files_deleted=self.summary.files_deleted + 1)
        elif outcome.startswith("kept:"):
            self.summary = replace(self.summary, files_kept=self.summary.files_kept + 1)
        else:
            self.fail("files", "Open WebUI upload read or deletion failed.")
        return outcome

    def _feedback_unconfirmed(self, item: _Feedback) -> bool:
        if not self.keeping or item.model_id != LEGAL_PIPE_ID:
            return False
        rating_id = item.feedback_id
        if self.capture.released_stamps.get(rating_id) == item.updated_at:
            return False
        # A pre-notice rating needs no confirmation once its last copy is gone.
        if (
            self.since is not None and item.updated_at < self.since
            and self.kept_ids is not None and rating_id not in self.kept_ids
        ):
            return False
        return (
            self.capture.confirmed.get(rating_id) != item.updated_at
            or (
                rating_id in self.capture.uncopied_ids
                and (self.kept_ids is None or rating_id in self.kept_ids)
            )
        )

    def _feedback_orphaned(self, item: _Feedback) -> bool:
        return (
            self.keeping and item.model_id == LEGAL_PIPE_ID
            and item.chat_id in self.capture.swept_chats
        )

    def _feedback_delete_target(self, item: _Feedback) -> str | None:
        if self._feedback_unconfirmed(item):
            self.summary = replace(self.summary, feedback_held=self.summary.feedback_held + 1)
            return None

        path = owuifeedbackshapes.delete_path(item.feedback_id)
        if not self.keeping or item.model_id != LEGAL_PIPE_ID:
            return path
        try:
            response = self.client.request("GET", path)
            if response.status == 404:
                self.summary = replace(self.summary, feedback_gone=self.summary.feedback_gone + 1)
                return None
            body = _body(response)
            if not isinstance(body, Mapping):
                raise _invalid()
            updated_at = _updated_at(body.get(owuifeedbackshapes.UPDATED_AT_KEY))
        except (owui.OwuiError, OSError):
            self.fail("feedback", "Open WebUI feedback could not be read before deletion.")
        else:
            if updated_at == item.updated_at:
                return path
        self.summary = replace(self.summary, feedback_held=self.summary.feedback_held + 1)
        return None

    def sweep_feedback(
        self, feedback: list[_Feedback], swept_ids: set[str]
    ) -> tuple[dict[str, list[str]], tuple[audit.AuditRow, ...]]:
        with_chat: dict[str, list[str]] = {}
        rows: list[audit.AuditRow] = []
        for item in feedback:
            linked = item.chat_id in swept_ids
            orphaned = self._feedback_orphaned(item)
            if not (linked or item.expired or orphaned or item.chat_id in self.gone_chat_ids):
                continue
            path = self._feedback_delete_target(item)
            if path is None:
                continue
            try:
                response = self.client.request("DELETE", path)
                if _body(response) is not owuifeedbackshapes.FEEDBACK_DELETE_CONFIRMATION:
                    raise _invalid()
            except (owui.OwuiError, OSError):
                self.fail("feedback", "Open WebUI did not confirm feedback deletion.")
                continue
            if not orphaned and linked and item.chat_id is not None:
                with_chat.setdefault(item.chat_id, []).append(item.feedback_id)
                self.summary = replace(self.summary, feedback_with_chat=self.summary.feedback_with_chat + 1)
            else:
                chat_id = item.chat_id
                if chat_id is not None and _CHAT_ID_SHAPE.fullmatch(chat_id) is None:
                    chat_id = None
                rows.append(self.row(
                    "feedback_swept", user_id=item.user_id,
                    detail={"feedback_id": item.feedback_id, "chat_id": chat_id},
                ))
                if orphaned:
                    self.summary = replace(self.summary, feedback_orphaned=self.summary.feedback_orphaned + 1)
                elif item.expired:
                    self.summary = replace(self.summary, feedback_by_age=self.summary.feedback_by_age + 1)
                else:
                    self.summary = replace(
                        self.summary, feedback_chat_deleted=self.summary.feedback_chat_deleted + 1,
                    )
        return with_chat, tuple(rows)


def _print_counted_stage(name: str, problem: Problem | None, counts: str) -> None:
    report.print_stage(StageResult(
        name, problem is None,
        counts if problem is None else f"{counts}; {problem.problem}",
        "" if problem is None else problem.fix,
    ))


def _capture(
    io: Host, rendered_dir: PathLike, run_id: str, *, boundary: int | None, switch: int | None | Problem,
) -> tuple[keptturns.CaptureResult, SweepReport]:
    def read_swept_chats(chat_ids: frozenset[str]) -> frozenset[str] | Problem:
        swept = keptexits.read_swept(io, rendered_dir, rating_ids=frozenset(), chat_ids=chat_ids)
        return swept if isinstance(swept, Problem) else frozenset(swept.chats)

    since = switch if isinstance(switch, int) else None
    if boundary is None:
        capture = keptturns.CaptureResult()
    elif since is None:
        reason = switch.problem if isinstance(switch, Problem) else "No switch to keeping is recorded."
        fix = f"Run {report.command('announcements sync')}, then retry."
        capture = keptturns.CaptureResult(problem=Problem(reason, fix))
    else:
        capture = keptturns.capture(io, rendered_dir, boundary=boundary, read_swept_chats=read_swept_chats)
    counts = {
        "read": capture.read,
        "new": capture.new,
        "changed": capture.changed,
        "unchanged": capture.unchanged,
        "stale": capture.stale,
        "unreadable": capture.unreadable,
        "uncopied": capture.uncopied,
        "released": capture.released,
        "since": since,
    }
    counts_text = ", ".join(f"{key}={count if count is not None else 'null'}" for key, count in counts.items())
    outcome = "failed" if capture.problem is not None else "ok"
    if boundary is None:
        counts_text = f"off, {counts_text}"
        outcome = "off"
    _print_counted_stage("capture", capture.problem, counts_text)
    row = audit.AuditRow(
        run_id=run_id, kind="kept_turns_capture", actor_user_id=None,
        user_id=None, chat_id=None, kb_ids=(),
        detail={**counts, "outcome": outcome},
    )
    if audit.write_rows(io, rendered_dir, (row,)) is None:
        return capture, SweepReport(audit_written=1)
    return capture, SweepReport(audit_problem=Problem("Retention capture audit write failed.", _audit_fix()))


def _print_report(summary: SweepReport) -> int:
    rows = (
        ("chats", summary.chats_problem, (
            f"accounts={summary.accounts}, read={summary.chats_read}, candidates={summary.candidates}, "
            f"swept={summary.chats_swept}, vanished={summary.chats_vanished}, "
            f"resumed={summary.chats_resumed}, failed={summary.chats_failed}"
        )),
        ("files", summary.files_problem, (
            f"named={summary.files_named}, deleted={summary.files_deleted}, gone={summary.files_gone}, "
            f"kept={summary.files_kept}, failed={summary.files_failed}"
        )),
        ("feedback", summary.feedback_problem, (
            f"read={summary.feedback_read}, unlisted={summary.feedback_unlisted}, "
            f"swept-by-age={summary.feedback_by_age}, "
            f"swept-with-chat={summary.feedback_with_chat}, swept-orphaned={summary.feedback_orphaned}, "
            f"swept-chat-deleted={summary.feedback_chat_deleted}, held={summary.feedback_held}, "
            f"gone={summary.feedback_gone}, failed={summary.feedback_failed}"
        )),
        ("sessions", summary.sessions.problem, sessionends.counts_text(summary.sessions)),
        ("documents", summary.documents.problem, documentends.counts_text(summary.documents)),
        ("audit", summary.audit_problem, f"written={summary.audit_written}"),
    )
    for name, problem, counts in rows:
        _print_counted_stage(name, problem, counts)
    return int(any(problem is not None for _name, problem, _counts in rows))


def run_retention_sweep(
    args: object,
    *,
    host: RetentionHost | None = None,
    rendered_dir: PathLike = _RENDERED_DIR,
    site_path: PathLike = _SITE_PATH,
    archives_dir: PathLike = OWUI_DATA_DIR,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> int:
    """Sweep expired partitions, archives, chats, uploads, feedback, session bindings, and kept turns.

    The partitions and archives stages run after capture and before sign-in.
    The sweep finds omitted ratings through the ids route and reads them by id.
    Feedback also goes with a swept chat, as a confirmed Legal orphan, or when
    its user deleted its chat: no listing names it and a read by id finds it gone.
    """

    io = host or RealHost()
    if io.geteuid() != 0:
        return _refuse("root is required.", _root_fix())
    loaded = site.load_site(Path(site_path), host=io)
    if loaded.errors or loaded.config is None:
        return _refuse(site.render_errors(loaded.errors), "Correct the site file, then retry.")
    config = loaded.config
    started = clock()
    kept_interval = config.retention.kept_turns
    try:
        start_second = int(started)
        boundary = cutoff(start_second, config.retention.chats)
        kept_boundary = (
            None if site.kept_turns_off(kept_interval)
            else cutoff(start_second, kept_interval, key="retention.kept_turns")
        )
    except ValueError as exc:
        return _refuse(str(exc), "Correct the site file, then retry.")
    keeping = kept_boundary is not None

    password = secrets.read_secret(io, "gideon_admin_password")
    if not password.ok or password.value is None:
        if password.missing:
            return _refuse("the break-glass password is missing.", _password_fix())
        return _refuse(
            password.problem or "the break-glass password is unavailable.",
            password.fix or _password_fix(),
        )
    make_client = client_factory or owui.ingress_client_factory(config.hostname, ca_path=tls.CA_PATH)
    try:
        ready = owui.wait_ready(make_client(), attempts=_READY_ATTEMPTS, sleep=sleep)
    except (owui.OwuiError, OSError):
        return _refuse("Open WebUI readiness request failed.", _frontend_fix())
    if not ready.ok:
        return _refuse("Open WebUI is not ready.", _frontend_fix())
    audit_problem = audit.probe(io, rendered_dir)
    if audit_problem is not None:
        return _refuse(f"audit writer is unavailable: {audit_problem}", _audit_fix())

    claim = backuplock.claim(
        io, command=report.command_name("retention sweep"), now=datetime.fromtimestamp(started, UTC),
        lock=backuplock.RETENTION_LOCK,
    )
    if claim.refusal is not None:
        report.print_stage(claim.refusal)
        return 1
    if not claim.taken:
        report.print_stage(StageResult(
            "preconditions", False, "a retention sweep is already running in this process.",
            backuplock.RETENTION_LOCK.wait_fix,
        ))
        return 1
    try:
        run_id = str(uuid.uuid4())
        sync_lock = backuplock.ANNOUNCEMENTS_SYNC_LOCK
        sync_claim: backuplock.Claim | None = None
        switch: int | None | Problem = None
        if keeping:
            # No switch is recorded while the capture reads, so a rating given
            # after the notice came down is never copied under the earlier switch.
            sync_claim = backuplock.claim(
                io, command=report.command_name("retention sweep"), now=datetime.fromtimestamp(clock(), UTC),
                lock=sync_lock, wait_seconds=_SYNC_LOCK_WAIT_SECONDS, sleep=sleep,
            )
            switch = (
                keepingrecord.read(io, rendered_dir) if sync_claim.refusal is None
                else Problem(sync_claim.refusal.detail, sync_lock.wait_fix)
            )
        try:
            since = switch if isinstance(switch, int) else None
            if kept_boundary is not None and since is not None:
                kept_boundary = max(kept_boundary, since)
            capture, summary = _capture(io, rendered_dir, run_id, boundary=kept_boundary, switch=switch)
        finally:
            if sync_claim is not None:
                backuplock.release_claim(io, sync_claim, lock=sync_lock)
        partitions = partitiondrops.run(io, rendered_dir, run_id=run_id, start_second=start_second)
        _print_counted_stage("partitions", partitions.problem, partitiondrops.counts_text(partitions))
        summary = replace(
            summary, audit_written=summary.audit_written + partitions.audit_written,
            audit_problem=summary.audit_problem or partitions.audit_problem,
        )
        archives = auditarchives.run(io, rendered_dir, run_id=run_id, start_second=start_second, archives_dir=archives_dir)
        _print_counted_stage("archives", archives.problem, auditarchives.counts_text(archives))
        summary = replace(
            summary, audit_written=summary.audit_written + archives.audit_written,
            audit_problem=summary.audit_problem or archives.audit_problem,
        )
        try:
            token = owuiturn.signin(make_client, BREAK_GLASS.email, password.value)
            client = make_client(token=token)
        except (owui.OwuiError, OSError):
            report.print_stage(StageResult("signin", False, "Open WebUI sign-in failed.", _frontend_fix()))
            if summary.audit_problem is not None:
                _print_counted_stage("audit", summary.audit_problem, f"written={summary.audit_written}")
            return 1
        report.print_stage(StageResult("signin", True, "signed in as the break-glass administrator", ""))
        sweep = _Sweep(
            client, io, rendered_dir, boundary, start_second=start_second, run_id=run_id, keeping=keeping,
            capture=capture, summary=summary, since=since,
        )
        sweep.select()
        exits = sweep.exits(kept_interval, kept_boundary)
        sweep.apply(config.retention.chats)
        sweep.sessions(sleep=sleep, clock=clock)
        sweep.documents()
        sweep_status = _print_report(sweep.summary)
        return int(
            sweep_status != 0 or capture.problem is not None or partitions.problem is not None
            or archives.problem is not None or exits.problem is not None
        )
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.RETENTION_LOCK)
