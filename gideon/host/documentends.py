"""Remove unheld matter documents in passes so containers can release their members."""

import json
import re
import subprocess
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Final

import gideon
from gideon.host import audit, keptturns, owui, partitiondrops, report, stack
from gideon.host.render.worker import WORKER_SERVICE_NAME
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

SWEEP_KIND: Final = "document_sweep"
REMOVED_KIND: Final = "document_removed"
_DOC_ID: Final = re.compile(r"[0-9a-f]{64}")
_FILE_ID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_ASK: Final = "SELECT waiting, asked FROM public.document_drops_ask();\n"
_CANDIDATES: Final = "SELECT row_to_json(d) FROM public.document_candidates() AS d;\n"
_REMOVE: Final = """SELECT public.document_remove(
    :'v_doc_id', ARRAY(SELECT jsonb_array_elements_text(:'v_gone_file_ids'::jsonb)),
    :'v_run_id'::uuid, :'v_release'
);
"""


@dataclass(frozen=True, slots=True, repr=False)
class Candidate:
    """One reading of a document's holders before the removal locks its row."""

    doc_id: str
    status: str
    is_member: bool
    file_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DocumentResult:
    """Count each document asked once, under the last answer its passes gave."""

    drops_waiting: int = 0
    drops_asked: int = 0
    read: int = 0
    file_held: int = 0
    unread: int = 0
    asked: int = 0
    removed: int = 0
    bound: int = 0
    held: int = 0
    member: int = 0
    processing: int = 0
    superseded: int = 0
    absent: int = 0
    failed: int = 0
    audit_written: int = 0
    problem: Problem | None = field(default=None, repr=False)
    audit_problem: Problem | None = field(default=None, repr=False)


def counts_text(result: DocumentResult) -> str:
    """Keep file decisions separate from holders found under the lock."""

    return (
        f"drops-waiting={result.drops_waiting}, drops-asked={result.drops_asked}, read={result.read}, "
        f"file-held={result.file_held}, unread={result.unread}, asked={result.asked}, "
        f"removed={result.removed}, bound={result.bound}, held={result.held}, member={result.member}, "
        f"processing={result.processing}, superseded={result.superseded}, absent={result.absent}, failed={result.failed}"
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
        return Problem(f"document {action} command could not run", fix)
    if result.returncode != 0:
        states = result.stderr.split()
        if "42883" in states:
            return Problem(f"document {action} failed: a database function is missing", report.apply_fix())
        if "42P01" in states:
            return Problem(f"document {action} failed: a database table is missing", report.apply_fix())
        return Problem(f"document {action} failed with exit code {result.returncode}", fix)
    return result.stdout


def _ask_drops(host: Host, rendered_dir: PathLike) -> DocumentResult:
    """Report a re-ask because a previous job ended with its cleanup still owed."""

    answer = _run_psql(host, rendered_dir, _ASK, "drops ask")
    if isinstance(answer, Problem):
        return DocumentResult(problem=answer)
    counts = answer.removesuffix("\n").split("|")
    if len(counts) != 2 or any(
        not re.fullmatch(r"0|[1-9][0-9]{0,18}", value) or int(value) > 2**63 - 1 for value in counts
    ):
        return DocumentResult(problem=Problem("document drops ask returned invalid counts", _logs_fix(rendered_dir)))
    waiting, asked = map(int, counts)
    problem = None
    if asked:
        problem = Problem(
            "A document's home points remain after an earlier run.",
            f"Run {stack.logs_fix(rendered_dir, WORKER_SERVICE_NAME)}, then retry.",
        )
    return DocumentResult(drops_waiting=waiting, drops_asked=asked, problem=problem)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _candidate(row: object) -> Candidate:
    if not isinstance(row, dict) or row.keys() != {"doc_id", "status", "is_member", "file_ids"}:
        raise ValueError
    doc_id, status, member, files = row["doc_id"], row["status"], row["is_member"], row["file_ids"]
    if not isinstance(doc_id, str) or not _DOC_ID.fullmatch(doc_id):
        raise ValueError
    if status not in ("ready", "failed", "withdrawn") or not isinstance(member, bool):
        raise ValueError
    if not isinstance(files, list) or any(not isinstance(item, str) or not _FILE_ID.fullmatch(item) for item in files):
        raise ValueError
    if files != sorted(set(files)):
        raise ValueError
    return Candidate(doc_id, status, member, tuple(files))


def _read(host: Host, rendered_dir: PathLike) -> dict[str, Candidate] | Problem:
    rows = _run_psql(host, rendered_dir, _CANDIDATES, "candidate read")
    if isinstance(rows, Problem):
        return rows
    candidates: dict[str, Candidate] = {}
    try:
        for line in rows.splitlines():
            candidate = _candidate(json.loads(line, object_pairs_hook=_unique_fields))
            if candidate.doc_id in candidates:
                raise ValueError
            candidates[candidate.doc_id] = candidate
    except (ValueError, RecursionError):
        return Problem("document candidate read returned invalid rows", _logs_fix(rendered_dir))
    return candidates


def _read_files(
    client: owui.Client, file_ids: set[str], rendered_dir: PathLike,
) -> tuple[set[str], set[str], Problem | None]:
    """Keep only ids so a frontend response cannot reach the record or report."""

    present: set[str] = set()
    gone: set[str] = set()
    problem: Problem | None = None
    fix = f"Run {stack.logs_fix(rendered_dir, 'open-webui')}, then retry."
    read_problem = Problem("Open WebUI document file read failed.", fix)
    for file_id in sorted(file_ids):
        try:
            # The status route answers presence alone; the file's own route carries its whole text.
            response = client.request("GET", f"/api/v1/files/{file_id}/process/status?stream=false")
        except (owui.OwuiError, OSError):
            problem = read_problem
            continue
        if response.status == 404:
            gone.add(file_id)
        elif (response.status == 200 and isinstance(response.body, Mapping)
              and isinstance(response.body.get("status"), str)):
            present.add(file_id)
        else:
            problem = read_problem
    # A lost sign-in can look like a missing file, so confirm the session after the last read.
    if gone:
        try:
            client.users_all()
        except (owui.OwuiError, OSError):
            gone.clear()
            problem = problem or Problem("Open WebUI document control read failed.", fix)
    return present, gone, problem


def _remove(host: Host, rendered_dir: PathLike, candidate: Candidate, run_id: str) -> str | Problem:
    sql = "\n".join((
        audit.set_variable("v_doc_id", candidate.doc_id),
        audit.set_variable("v_gone_file_ids", json.dumps(candidate.file_ids)),
        audit.set_variable("v_run_id", run_id),
        audit.set_variable("v_release", gideon.__version__),
        _REMOVE,
    ))
    answer = _run_psql(host, rendered_dir, sql, "removal")
    if isinstance(answer, Problem):
        return answer
    outcome = answer.removesuffix("\n")
    if outcome not in ("removed", "bound", "held", "member", "processing", "superseded", "absent"):
        return Problem("document removal returned an invalid outcome", _logs_fix(rendered_dir))
    return outcome


def run(
    host: Host, rendered_dir: PathLike, client: owui.Client, *, run_id: str, actor_user_id: str,
) -> DocumentResult:
    """Require a complete reading and a committed intent before asking for any removal."""

    result = _ask_drops(host, rendered_dir)
    candidates = _read(host, rendered_dir)
    if isinstance(candidates, Problem):
        return replace(result, problem=result.problem or candidates)
    file_ids = {file_id for candidate in candidates.values() for file_id in candidate.file_ids}
    present, gone, read_problem = _read_files(client, file_ids, rendered_dir)
    pending: list[Candidate] = []
    file_held = unread = 0
    for key in sorted(candidates):
        candidate = candidates[key]
        if not present.isdisjoint(candidate.file_ids):
            file_held += 1
        elif gone.issuperset(candidate.file_ids):
            pending.append(candidate)
        else:
            unread += 1
    result = replace(result, read=len(candidates), file_held=file_held, unread=unread, problem=result.problem or read_problem)
    if not pending:
        return result
    intent = audit.AuditRow(
        run_id=run_id, kind=SWEEP_KIND, actor_user_id=actor_user_id, user_id=None, chat_id=None, kb_ids=(),
        detail={
            "read": result.read, "file_held": result.file_held, "unread": result.unread,
            "asked": [candidate.doc_id for candidate in pending],
        },
    )
    try:
        failure = audit.write_rows(host, rendered_dir, (intent,))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        failure = "command could not run"
    if failure is not None:
        audit_problem = Problem("Retention document sweep intent audit write failed.", _logs_fix(rendered_dir))
        return replace(result, problem=result.problem or audit_problem, audit_problem=audit_problem)

    # Each document counts under its last answer, so the words sum to those asked.
    last: dict[str, str] = {}
    problem = result.problem
    asked = len(pending)
    while pending:
        members = []
        removed = 0
        for candidate in pending:
            outcome = _remove(host, rendered_dir, candidate, run_id)
            if isinstance(outcome, Problem):
                last[candidate.doc_id] = "failed"
                problem = problem or outcome
            else:
                last[candidate.doc_id] = outcome
                removed += outcome == "removed"
                if outcome == "member":
                    members.append(candidate)
        # Only a removal can release a member for the next pass.
        if not removed:
            break
        pending = members
    answers = Counter(last.values())
    return replace(
        result, asked=asked, removed=answers["removed"], bound=answers["bound"], held=answers["held"],
        member=answers["member"], processing=answers["processing"], superseded=answers["superseded"],
        absent=answers["absent"], failed=answers["failed"], audit_written=1 + answers["removed"], problem=problem,
    )
