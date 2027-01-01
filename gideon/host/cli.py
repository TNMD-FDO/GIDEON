"""Handlers for the bare-host commands."""

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path

from gideon.host import (
    alerts,
    announcesync,
    apply,
    archive,
    auditquery,
    backup,
    drill,
    drillretry,
    engine,
    install,
    logs,
    matterhold,
    matterimport,
    matterreassign,
    preflight,
    provision,
    registry,
    report,
    restore,
    retention,
    rotate,
    style,
    tablesread,
    tls,
    uninstall,
    unitstate,
    upgrade,
    users,
    weights,
    window,
    worker,
)
from gideon.host.corpus import cut, watch
from gideon.host.corpus import install as corpus_install
from gideon.host.index import (
    build,
    gc,
    inventory,
    levelcommand,
    promote,
    reseed,
    retire,
)
from gideon.host.render import command as render_command
from gideon.host.report import GIDEON_PASSTHROUGH_CHILD, refusal


def run_provision(args: argparse.Namespace) -> int:
    return provision.run_provision(args)


def run_preflight(args: argparse.Namespace) -> int:
    return preflight.run_preflight(args)


def run_render(args: argparse.Namespace) -> int:
    return render_command.run_render(args)


def run_apply(args: argparse.Namespace) -> int:
    with style.live_run(
        "apply", "applied", apply.STAGES, enabled=GIDEON_PASSTHROUGH_CHILD not in os.environ,
    ) as run:
        return run.finish(apply.run_apply(args))


def run_secrets_rotate(args: argparse.Namespace) -> int:
    return _guarded("secrets rotate", rotate.run_secrets_rotate, args)


def run_install(args: argparse.Namespace) -> int:
    return _guarded("install", install.run_install, args)


def run_upgrade(args: argparse.Namespace) -> int:
    if args.rollback:
        command, outcome, stages = "upgrade --rollback", "rolled back", upgrade.ROLLBACK_STAGES
    else:
        command, outcome, stages = "upgrade", "upgraded", upgrade.UPGRADE_STAGES
    return _guarded_live_run(
        command, outcome, stages, upgrade.run_upgrade, args, pass_live=True,
    )


def run_uninstall(args: argparse.Namespace) -> int:
    return _guarded("uninstall", uninstall.run_uninstall, args)


def run_registry_mirror(args: argparse.Namespace) -> int:
    return registry.run_registry_mirror(args)


def run_models_pull(args: argparse.Namespace) -> int:
    return _guarded("models pull", weights.run_models_pull, args)


def run_tls_reload(args: argparse.Namespace) -> int:
    return tls.run_tls_reload(args)


def run_users_reconcile(args: argparse.Namespace) -> int:
    return users.run_reconcile(args)


def run_retention_sweep(args: argparse.Namespace) -> int:
    return _guarded("retention sweep", retention.run_retention_sweep, args)


def run_matters_import(args: argparse.Namespace) -> int:
    """Keep private file names out of unexpected error messages."""
    return _guarded(matterimport.COMMAND_PATH, matterimport.run_matters_import, args, echo=False)


def run_matters_reassign(args: argparse.Namespace) -> int:
    """Run a matter transfer without exposing the address in a diagnostic."""
    return _guarded("matters reassign", matterreassign.run_matters_reassign, args, echo=False)
def run_matters_hold(args: argparse.Namespace) -> int:
    return _guarded(matterhold.COMMAND_PATH, matterhold.run_matters_hold, args)


def run_audit_query(args: argparse.Namespace) -> int:
    return _guarded("audit query", auditquery.run_audit_query, args)


def run_tables_read(args: argparse.Namespace) -> int:
    return _guarded("tables read", tablesread.run_tables_read, args)


def run_logs(args: argparse.Namespace) -> int:
    return _guarded("logs", logs.run_logs, args)


def run_window_set(args: argparse.Namespace) -> int:
    return _guarded("window set", window.run_window_set, args)


def run_window_withdraw(args: argparse.Namespace) -> int:
    return _guarded("window withdraw", window.run_window_withdraw, args)


def run_window_show(args: argparse.Namespace) -> int:
    return _guarded("window show", window.run_window_show, args)


def run_announcements_sync(args: argparse.Namespace) -> int:
    return _guarded("announcements sync", announcesync.run_announcements_sync, args)


def _guarded(
    command: str, run: Callable[[argparse.Namespace], int], args: argparse.Namespace, *, echo: bool = True,
) -> int:
    """The command boundary: an unexpected exception is one refusal line, never a traceback.

    ``echo=False`` keeps the exception's text out for a command whose arguments
    a message could quote, naming only its type.
    """

    try:
        return run(args)
    except Exception as exc:  # noqa: BLE001  # CLI boundary
        detail = type(exc).__name__
        if echo and not report.session_wrapper_invoked():
            detail += f": {exc}"
        print(
            refusal(
                command,
                f"internal error: {detail}",
                "Report this with the command's transcript, then retry.",
            ),
            file=sys.stderr,
        )
        return 1


def _guarded_live_run(
    command: str,
    outcome: str,
    stages: tuple[str, ...],
    runner: Callable[..., int],
    args: argparse.Namespace,
    *,
    pass_live: bool = False,
) -> int:
    def armed(args: argparse.Namespace) -> int:
        with style.live_run(
            command, outcome, stages, enabled=GIDEON_PASSTHROUGH_CHILD not in os.environ,
        ) as live:
            result = runner(args, live=live) if pass_live else runner(args)
            clear_unit = getattr(args, "clear_unit", None)
            if result != 0 or clear_unit is None:
                return live.finish(result)
            cleared: int = clear_unit()
            return live.finish(cleared, stopped_at=None if cleared == 0 else unitstate.STAGE)

    # The verdict includes the mode flag, while the command boundary names the command path.
    return _guarded(command.partition(" --")[0], armed, args)


def run_backup_run(args: argparse.Namespace) -> int:
    return _guarded_live_run("backup run", "backup taken", backup.RUN_STAGES, backup.run_backup_run, args)


def run_backup_push(args: argparse.Namespace) -> int:
    return _guarded_live_run("backup push", "backup pushed", backup.PUSH_STAGES, backup.run_backup_push, args)


def run_archive_push(args: argparse.Namespace) -> int:
    return _guarded("archive push", archive.run_archive_push, args)


def run_restore(args: argparse.Namespace) -> int:
    return _guarded("restore", restore.run_restore, args)


def run_backup_drill(args: argparse.Namespace) -> int:
    command = "backup drill"
    if args.retry:
        return _guarded(command, drillretry.run_backup_drill_retry, args)
    return _guarded_live_run(command, "drill passed", drill.STAGES, drill.run_backup_drill, args)


def run_alerts_test(args: argparse.Namespace) -> int:
    return _guarded("alerts test", alerts.run_alerts_test, args)


def run_engine_verify(args: argparse.Namespace) -> int:
    return _guarded("engine verify", engine.run_engine_verify, args)


def run_worker_verify(args: argparse.Namespace) -> int:
    return _guarded("worker verify", worker.run_worker_verify, args)


def run_corpus_cut(args: argparse.Namespace) -> int:
    return _guarded("corpus cut", cut.run_corpus_cut, args)


def run_corpus_watch(args: argparse.Namespace) -> int:
    return _guarded("corpus watch", watch.run_corpus_watch, args)


def run_corpus_install(args: argparse.Namespace) -> int:
    return _guarded("corpus install", corpus_install.run_corpus_install, args)


def run_index_build(args: argparse.Namespace) -> int:
    return _guarded("index build", build.run_index_build, args)


def run_index_promote(args: argparse.Namespace, *, run_gates: Callable[..., int]) -> int:
    return _guarded("index promote", lambda args: promote.run_index_promote(args, run_gates=run_gates), args)


def run_index_retire(args: argparse.Namespace) -> int:
    return _guarded(
        "index retire",
        lambda args: retire.run_index_retire(args, checkout=Path(__file__).parents[2], site_path="/etc/gideon/site.yaml"),
        args,
    )


def run_index_report(args: argparse.Namespace) -> int:
    return _guarded("index report", inventory.run_index_report, args)


def run_index_level(args: argparse.Namespace) -> int:
    return _guarded(levelcommand.COMMAND_PATH, levelcommand.run_index_level, args)


def run_index_gc(args: argparse.Namespace) -> int:
    return _guarded("index gc", gc.run_index_gc, args)


def run_index_reseed(args: argparse.Namespace) -> int:
    return _guarded(reseed.COMMAND_PATH, reseed.run_index_reseed, args)
