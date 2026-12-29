"""Move a marked matter's frontend owner and record the intent and confirmed change."""

import argparse
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from typing import Final

from gideon.host import (
    audit,
    backuplock,
    keptturns,
    owui,
    owuiowner,
    report,
    site,
    stack,
    stores,
    users,
)
from gideon.host.owuifeedbackshapes import ID_SHAPE
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)
from gideon.host.report import Problem
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost

_COMMAND: Final = "matters reassign"
# exempt: the SMTP path limit minus its angle brackets, in octets.
_ADDRESS_LIMIT: Final = 254
_MARK: Final = "SELECT 1 FROM public.unowned_matters WHERE kb_id = $1::jsonb->>0"
_SQLSTATE: Final = re.compile(
    r"^(?:psql:<stdin>:[0-9]+: )?(?:ERROR|FATAL):[ \t]+([0-9A-Z]{5})[ \t]*$", re.MULTILINE,
)
# Connection startup can fail before psql applies its SQLSTATE verbosity.
_LOGIN_FAILURE: Final = re.compile(
    rf'FATAL:\s+role "{re.escape(owuiowner.CALLER)}" (?:does not exist|is not permitted to log in)\s*$',
    re.MULTILINE,
)


def _refuse(problem: Problem) -> int:
    print(report.refusal(_COMMAND, problem.problem, problem.fix), file=sys.stderr)
    return 1


def _valid_address(value: str) -> bool:
    if len(value) > _ADDRESS_LIMIT:
        return False
    local, _, domain = value.partition("@")
    return (
        bool(local and domain) and "@" not in domain and value.isprintable()
        and not any(char.isspace() for char in value)
        and len(value.encode("utf-8")) <= _ADDRESS_LIMIT
    )


def _marked(io: Host, rendered_dir: PathLike, matter_id: str) -> Problem | None:
    argv = stack.exec_argv(
        rendered_dir, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
        "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1",
        "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
    )
    fix = stack.logs_fix(rendered_dir, WORKER_DATABASE_HOST)
    try:
        result = io.run(argv, input=keptturns.bind_script(_MARK, [matter_id]))
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem("the unowned matter check could not run.", fix)
    if result.returncode != 0:
        if "42P01" in result.stderr.split():
            return Problem("the unowned matters view is missing.", report.apply_fix())
        return Problem(f"the unowned matter check failed: exit {result.returncode}.", fix)
    if not result.stdout:
        return Problem(
            "the matter is not marked unowned or holds no document.",
            f"Run {report.command('status')} and choose a marked matter.",
        )
    if result.stdout.removesuffix("\n") != "1":
        return Problem("the unowned matter check returned an invalid row.", fix)
    return None


def _owner(client: owui.Client, matter_id: str) -> str | Problem:
    try:
        bases = client.knowledge_all()
    except (owui.OwuiError, OSError) as exc:
        return Problem(*users.frontend_failure(exc))
    for base in bases:
        if base.id == matter_id:
            if ID_SHAPE.fullmatch(base.user_id):
                return base.user_id
            return Problem("the frontend returned an invalid owner id.", users.frontend_fix())
    return Problem("the frontend no longer holds this matter.", users.frontend_fix())


def _recipient(
    reading: users.RoleReading, config: site.Ldap, address: str, previous: str,
) -> str | Problem:
    matches = [user for user in reading.frontend_users if user.email.casefold() == address]
    if not matches:
        return Problem(
            "the frontend holds no account with that sign-in address.",
            "Have the person sign in once, then run the same command again.",
        )
    if len(matches) != 1:
        return Problem("more than one account matches that sign-in address.", users.frontend_fix())
    account, = matches
    if address not in reading.users_by_upn:
        return Problem("a machine identity cannot own a matter.", "Choose a person's active account, then retry.")
    if not ID_SHAPE.fullmatch(account.id):
        return Problem("the frontend returned an invalid account id.", users.frontend_fix())
    if account.id == previous:
        return Problem("that account is already the owner.", f"Run {report.command('users reconcile --now')}.")
    if account.role not in ("user", "admin") or users.departed(reading.final_role[account.id]):
        group = site.group_name(config.users_group)
        return Problem(
            "that account is not active.",
            f"Check membership in {group}, then run {report.command('users reconcile --now')} before retrying.",
        )
    return account.id


def _change(
    io: Host, rendered_dir: PathLike, client: owui.Client, matter_id: str, previous: str, new: str,
) -> Problem | None:
    argv = keptturns.psql_argv(
        rendered_dir, owuiowner.CALLER, keptturns.FRONTEND_DATABASE, "-v", "VERBOSITY=sqlstate",
    )
    sql = keptturns.bind_script(owuiowner.CALL, [matter_id, previous, new])
    try:
        result = io.run(argv, input=sql, timeout=stores.OWUI_READER_TRANSACTION_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        result = None

    if result is not None and result.returncode == 0:
        word = owuiowner.parse_reply(result.stdout)
        if word == "changed":
            return None
        if isinstance(word, str):
            return Problem(
                "the frontend's state changed since the read. Nothing was written.",
                "Run the same command again.",
            )
    elif result is not None and result.returncode in (1, 2, 3):
        state = _SQLSTATE.search(result.stderr)
        if _LOGIN_FAILURE.search(result.stderr) or (state and state[1] in {"28000", "3F000", "42883", "42501", "42704"}):
            return Problem("the frontend owner change is unavailable. Nothing was written.", report.apply_fix())
        if state and result.returncode == 3:
            return Problem(
                "the frontend statement rolled back. Nothing was written.",
                "Run the same command again.",
            )

    # Losing the child does not cancel a commit. Only the requested owner
    # confirms it; even the previous owner could be a read before that commit.
    if _owner(client, matter_id) == new:
        return None
    return Problem(
        "the owner change is unconfirmed. The intent row stands.",
        "Run the same command again. It will either report that the account is already the owner or make the change.",
    )


def _reassign(
    io: Host, rendered_dir: PathLike, config: site.Ldap, admin_client: Callable[[], owui.Client],
    matter_id: str, address: str,
) -> int:
    if audit.probe(io, rendered_dir) is not None:
        return _refuse(Problem("the audit writer is unavailable.", users.audit_fix()))
    mark = _marked(io, rendered_dir, matter_id)
    if mark is not None:
        return _refuse(mark)

    reading = users.read_roles(io, config, admin_client)
    if isinstance(reading, Problem):
        return _refuse(reading)
    client = admin_client()
    previous = _owner(client, matter_id)
    if isinstance(previous, Problem):
        return _refuse(previous)
    new = _recipient(reading, config, address, previous)
    if isinstance(new, Problem):
        return _refuse(new)

    run_id = str(uuid.uuid4())

    def record(kind: str) -> str | None:
        row = audit.AuditRow(
            run_id=run_id, kind=kind, actor_user_id=None, user_id=new, chat_id=None, kb_ids=(matter_id,),
            detail={"previous_owner_user_id": previous, "owner_user_id": new},
        )
        return audit.write_rows(io, rendered_dir, (row,))

    if record("matter_reassign") is not None:
        return _refuse(Problem("the intent audit write failed. Nothing was changed.", users.audit_fix()))
    change = _change(io, rendered_dir, client, matter_id, previous, new)
    if change is not None:
        return _refuse(change)
    if record("matter_reassigned") is not None:
        return _refuse(Problem(
            "the owner changed but the applied audit row is unconfirmed.",
            f"Run {report.command(f'audit query --kb {matter_id}')} to check for the row. "
            f"Run {report.command('users reconcile --now')} to clear the mark.",
        ))

    print(f"Matter {matter_id}: owner changed from {previous} to {new}.")
    print(
        "The mark and its delete date stand until users reconcile reads the new owner, "
        "so run this command again before then to correct a wrong owner."
    )
    print(report.next_step("users reconcile --now"))
    return 0


def run_matters_reassign(
    args: argparse.Namespace,
    *,
    host: LockingHost | None = None,
    rendered_dir: PathLike = users.RENDERED_DIR,
    site_path: PathLike = users.SITE_PATH,
    client_factory: Callable[..., owui.Client] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Move a marked matter to an active account under the reconcile lock."""
    io = host or RealHost()
    if not ID_SHAPE.fullmatch(args.matter_id):
        return _refuse(Problem("the matter id is invalid.", f"Choose a matter id from {report.command('status')}."))
    if not _valid_address(args.address):
        return _refuse(Problem("the sign-in address is invalid.", "Supply an address with one @ and no spaces or controls."))

    prepared = users.prepare_reconcile(io, _COMMAND, site_path, client_factory, sleep)
    if isinstance(prepared, Problem):
        return _refuse(prepared)
    config, admin_client = prepared
    claim = users.claim_reconcile(io, _COMMAND)
    if isinstance(claim, Problem):
        return _refuse(claim)
    try:
        return _reassign(io, rendered_dir, config, admin_client, args.matter_id, args.address.casefold())
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.RECONCILE_LOCK)
