"""End session bindings after a chat's absence is confirmed and the intent is recorded."""

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field, replace
from typing import Final

import gideon
from gideon.host import (
    audit,
    keptexits,
    keptturns,
    owui,
    owuifeedbackshapes,
    partitiondrops,
    report,
    stack,
)
from gideon.host.render.worker import WORKER_SERVICE_NAME
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

SWEEP_KIND: Final = "session_sweep"
ENDED_KIND: Final = "session_ended"
SETTLED_KIND: Final = "session_settled"
# exempt: mechanics, expiry loses no work because the next sweep can close the tenant.
_SETTLE_WAIT_SECONDS: Final = 120
# exempt: mechanics, the poll interval only delays observing a worker's completed unbind.
_SETTLE_POLL_SECONDS: Final = 5
_FILE_ID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_TENANTS: Final = "SELECT row_to_json(t) FROM public.session_tenants() AS t;\n"
_CLAIM: Final = """SELECT public.session_file_claim(
    :'v_file_id', ARRAY(SELECT jsonb_array_elements_text(:'v_ending_chat_ids'::jsonb))
);
"""
_END: Final = "SELECT public.session_end(:'v_chat_id', :'v_files'::jsonb, :'v_run_id'::uuid, :'v_release');\n"
_SETTLE: Final = """SELECT public.session_settle(
    :'v_chat_id', :'v_files'::jsonb, :'v_run_id'::uuid, :'v_release',
    ARRAY(SELECT jsonb_array_elements_text(:'v_ending_chat_ids'::jsonb))
);
"""


@dataclass(frozen=True, slots=True, repr=False)
class Tenant:
    """A session's mark, bindings and recorded uploads at one reading."""

    chat_id: str
    created_by: str
    ended: bool
    ended_at: int | None
    bindings: int
    files: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class SessionResult:
    """Tenant and file counts and the first failure of each kind."""

    read: int = 0
    listed: int = 0
    kept: int = 0
    gone: int = 0
    ended: int = 0
    failed: int = 0
    holding: int = 0
    bindings_asked: int = 0
    files_deleted: int = 0
    files_gone: int = 0
    files_kept: int = 0
    files_failed: int = 0
    settled: int = 0
    changed: int = 0
    waiting: int = 0
    overdue: int = 0
    audit_written: int = 0
    problem: Problem | None = field(default=None, repr=False)
    audit_problem: Problem | None = field(default=None, repr=False)


def counts_text(result: SessionResult) -> str:
    """Render the sessions row independently of the expired chats' file counts."""

    return (
        f"read={result.read}, listed={result.listed}, kept={result.kept}, gone={result.gone}, "
        f"ended={result.ended}, failed={result.failed}, holding={result.holding}, "
        f"bindings-asked={result.bindings_asked}, files-deleted={result.files_deleted}, "
        f"files-gone={result.files_gone}, files-kept={result.files_kept}, files-failed={result.files_failed}, "
        f"settled={result.settled}, changed={result.changed}, waiting={result.waiting}, overdue={result.overdue}"
    )


def _logs_fix(rendered_dir: PathLike) -> str:
    return f"Run {stack.logs_fix(rendered_dir, keptturns.POSTGRES_SERVICE)}, then retry."


def _run_psql(host: Host, rendered_dir: PathLike, sql: str, action: str) -> str | Problem:
    argv = keptturns.psql_argv(
        rendered_dir, partitiondrops.RETENTION_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
    )
    fix = _logs_fix(rendered_dir)
    try:
        result = host.run(argv, input=sql)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem(f"session {action} command could not run", fix)
    if result.returncode != 0:
        states = result.stderr.split()
        if "42883" in states:
            return Problem(f"session {action} failed: a database function is missing", report.apply_fix())
        if "42P01" in states:
            return Problem(f"session {action} failed: a database table is missing", report.apply_fix())
        return Problem(f"session {action} failed with exit code {result.returncode}", fix)
    return result.stdout


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not owuifeedbackshapes.ID_SHAPE.fullmatch(value):
        raise ValueError
    return value


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _tenant(row: object) -> Tenant:
    if not isinstance(row, dict) or row.keys() != {
        "chat_id", "created_by", "ended", "ended_at", "bindings", "files",
    }:
        raise ValueError
    ended, ended_at, bindings = row["ended"], row["ended_at"], row["bindings"]
    if not isinstance(ended, bool) or ended != (ended_at is not None):
        raise ValueError
    if ended_at is not None and (type(ended_at) is not int or ended_at < 0):
        raise ValueError
    if type(bindings) is not int or bindings < 0 or not isinstance(row["files"], list):
        raise ValueError
    files: dict[str, str] = {}
    for item in row["files"]:
        if not isinstance(item, dict) or item.keys() != {"id", "added_by"}:
            raise ValueError
        identifier = item["id"]
        if not isinstance(identifier, str) or not _FILE_ID.fullmatch(identifier) or identifier in files:
            raise ValueError
        files[identifier] = _identifier(item["added_by"])
    return Tenant(
        _identifier(row["chat_id"]), _identifier(row["created_by"]), ended, ended_at, bindings, tuple(files.items()),
    )


def read_tenants(host: Host, rendered_dir: PathLike) -> dict[str, Tenant] | Problem:
    """Validate the entire reading before any chat can be ended."""

    result = _run_psql(host, rendered_dir, _TENANTS, "tenant read")
    if isinstance(result, Problem):
        return result
    tenants: dict[str, Tenant] = {}
    try:
        for line in result.splitlines():
            tenant = _tenant(json.loads(line, object_pairs_hook=_unique_fields))
            if tenant.chat_id in tenants:
                raise ValueError
            tenants[tenant.chat_id] = tenant
    except (ValueError, RecursionError):
        return Problem("session tenant read returned invalid rows", _logs_fix(rendered_dir))
    return tenants


def claim_file(host: Host, rendered_dir: PathLike, file_id: str, ending_chat_ids: Set[str]) -> str | Problem:
    """Claim an upload for deletion only when all its recorded chats are ending."""

    if not _FILE_ID.fullmatch(file_id) or any(
        not owuifeedbackshapes.ID_SHAPE.fullmatch(chat_id) for chat_id in ending_chat_ids
    ):
        return Problem("session file claim received an invalid id", _logs_fix(rendered_dir))
    sql = "\n".join((
        audit.set_variable("v_file_id", file_id),
        audit.set_variable("v_ending_chat_ids", json.dumps(sorted(ending_chat_ids))),
        _CLAIM,
    ))
    answer = _run_psql(host, rendered_dir, sql, "file claim")
    if isinstance(answer, Problem):
        return answer
    outcome = answer.strip()
    if outcome not in ("held", "claimed"):
        return Problem("session file claim returned an invalid outcome", _logs_fix(rendered_dir))
    return outcome


def file_detail(identifier: str, outcome: str) -> Mapping[str, object]:
    """Encode the file outcome shared by chat and session audit rows."""

    result: dict[str, object] = {"id": identifier, "outcome": outcome}
    if outcome.startswith("kept:"):
        result.update(outcome="kept", reason=outcome.partition(":")[2])
    return result


def _session_variables(chat_id: str, files: list[Mapping[str, object]], run_id: str) -> str:
    """Bind the same outcomes for the end and every close attempt in this sweep."""

    return "\n".join((
        audit.set_variable("v_chat_id", chat_id),
        audit.set_variable("v_files", json.dumps(files)),
        audit.set_variable("v_run_id", run_id),
        audit.set_variable("v_release", gideon.__version__),
    )) + "\n"


def _end(host: Host, rendered_dir: PathLike, variables: str) -> int | None | Problem:
    answer = _run_psql(host, rendered_dir, variables + _END, "end")
    if isinstance(answer, Problem):
        return answer
    outcome = answer.strip()
    if outcome == "absent":
        return None
    if not re.fullmatch(r"0|[1-9][0-9]{0,9}", outcome) or int(outcome) > 2**31 - 1:
        return Problem("session end returned an invalid count", _logs_fix(rendered_dir))
    return int(outcome)


def _settle(host: Host, rendered_dir: PathLike, variables: str) -> str | Problem:
    answer = _run_psql(host, rendered_dir, variables + _SETTLE, "settle")
    if isinstance(answer, Problem):
        return answer
    outcome = answer.strip()
    if outcome not in ("absent", "open", "waiting", "changed", "held", "settled"):
        return Problem("session settle returned an invalid outcome", _logs_fix(rendered_dir))
    return outcome


def _poll(
    host: Host, rendered_dir: PathLike, pending: dict[str, str], result: SessionResult,
    sleep: Callable[[float], None], clock: Callable[[], float],
) -> SessionResult:
    """Share one deadline across tenants because the worker closes their bindings concurrently."""

    if not pending:
        return result
    deadline = clock() + _SETTLE_WAIT_SECONDS
    # The sweep uses wall time, so cap the sleeps even if the clock moves back.
    for _ in range(0, _SETTLE_WAIT_SECONDS, _SETTLE_POLL_SECONDS):
        for chat_id in list(pending):
            if clock() >= deadline:
                return replace(result, waiting=len(pending))
            outcome = _settle(host, rendered_dir, pending[chat_id])
            if outcome in ("open", "waiting"):
                continue
            del pending[chat_id]
            if isinstance(outcome, Problem):
                result = replace(result, problem=result.problem or outcome)
            elif outcome == "settled":
                result = replace(result, settled=result.settled + 1, audit_written=result.audit_written + 1)
            elif outcome == "changed":
                result = replace(result, changed=result.changed + 1)
            elif outcome == "held":
                result = replace(result, holding=result.holding + 1)
        remaining = deadline - clock()
        if not pending or remaining <= 0:
            break
        sleep(min(_SETTLE_POLL_SECONDS, remaining))
    return replace(result, waiting=len(pending))


def _closing_read(
    host: Host, rendered_dir: PathLike, gone: Set[str], start_second: int, result: SessionResult,
) -> SessionResult:
    """A previous sweep's end mark makes a remaining binding overdue even for a held upload."""

    tenants = read_tenants(host, rendered_dir)
    if isinstance(tenants, Problem):
        return replace(result, problem=result.problem or tenants)
    overdue = sum(
        tenant.chat_id in gone and tenant.bindings > 0 and tenant.ended_at is not None and tenant.ended_at < start_second
        for tenant in tenants.values()
    )
    if not overdue:
        return result
    problem = Problem(
        "Session bindings remain after an earlier sweep.",
        f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then retry.",
    )
    return replace(result, overdue=overdue, problem=result.problem or problem)


def run(
    host: Host, rendered_dir: PathLike, client: owui.Client, *,
    run_id: str, actor_user_id: str, start_second: int, listed_chat_ids: Set[str],
    act_file: Callable[[str, str, Set[str]], str | Problem],
    sleep: Callable[[float], None], clock: Callable[[], float],
) -> SessionResult:
    """End confirmed missing chats, close handled tenants and check for overdue bindings."""

    tenants = read_tenants(host, rendered_dir)
    if isinstance(tenants, Problem):
        return SessionResult(problem=tenants)
    candidates = tenants.keys() - listed_chat_ids
    gone, read_problem = keptexits.gone_chats(client, candidates, rendered_dir)
    # The helper's sentence names the kept turns' stage, so this row says its own.
    problem = None if read_problem is None else Problem("Open WebUI session chat read failed.", read_problem.fix)
    result = SessionResult(
        read=len(tenants), listed=len(tenants) - len(candidates), kept=len(candidates) - len(gone),
        gone=len(gone), problem=problem,
    )
    if not gone:
        return result
    intent = audit.AuditRow(
        run_id=run_id, kind=SWEEP_KIND, actor_user_id=actor_user_id, user_id=None, chat_id=None, kb_ids=(),
        detail={"read": result.read, "listed": result.listed, "kept": result.kept, "gone": sorted(gone)},
    )
    try:
        failure = audit.write_rows(host, rendered_dir, (intent,))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        failure = "command could not run"
    if failure is not None:
        audit_problem = Problem("Retention session sweep intent audit write failed.", _logs_fix(rendered_dir))
        return replace(result, problem=result.problem or audit_problem, audit_problem=audit_problem)
    result = replace(result, audit_written=1)
    pending: dict[str, str] = {}
    # Tonight's gone chats hold none of each other's uploads open at the settle.
    ending = audit.set_variable("v_ending_chat_ids", json.dumps(sorted(gone))) + "\n"
    for chat_id in sorted(gone):
        tenant = tenants[chat_id]
        files = []
        deleted = False
        for identifier, added_by in tenant.files:
            outcome = act_file(added_by, identifier, gone)
            if outcome == "deleted":
                result = replace(result, files_deleted=result.files_deleted + 1)
                deleted = True
            elif outcome == "gone":
                result = replace(result, files_gone=result.files_gone + 1)
            elif outcome in ("kept:other-owner", "kept:still-named", "kept:knowledge", "kept:session"):
                result = replace(result, files_kept=result.files_kept + 1)
            else:
                file_problem = outcome if isinstance(outcome, Problem) else Problem(
                    "Open WebUI session upload read or deletion failed.",
                    f"Run {stack.logs_fix(rendered_dir, 'open-webui')}, then retry.",
                )
                result = replace(result, files_failed=result.files_failed + 1, problem=result.problem or file_problem)
                outcome = "failed"
            files.append(file_detail(identifier, outcome))
        variables = _session_variables(chat_id, files, run_id)
        asked = _end(host, rendered_dir, variables)
        if isinstance(asked, Problem):
            result = replace(result, failed=result.failed + 1, problem=result.problem or asked)
        elif asked is not None:
            wrote = not tenant.ended or asked > 0 or deleted
            result = replace(
                result, ended=result.ended + 1, bindings_asked=result.bindings_asked + asked,
                audit_written=result.audit_written + int(wrote),
            )
            # The settle answers held for a file another chat records under another reason.
            if any(item.get("reason") == "session" for item in files):
                result = replace(result, holding=result.holding + 1)
            elif all(item["outcome"] != "failed" for item in files):
                pending[chat_id] = variables + ending
    result = _poll(host, rendered_dir, pending, result, sleep, clock)
    return _closing_read(host, rendered_dir, gone, start_second, result)
