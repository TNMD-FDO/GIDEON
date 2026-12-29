"""Live progress for backup run, push, and drill on a terminal, their plain rows unchanged on a pipe."""

import io
import os
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from functools import partial
from typing import Any, cast
from unittest.mock import patch

import test_backup_push
import test_drill
from test_backup import CHECKOUT, NOW, RENDERED, FakeHost, _host, result
from test_index_level import generation
from test_style import FakeTerminal, Screen, read_row, strip_sgr

from gideon.cli import main
from gideon.host import (
    backup,
    backuplock,
    backuproots,
    backupset,
    drill,
    owui,
    pgbackrest,
    report,
    style,
)
from gideon.host.render.opensearch import OPENSEARCH_SNAPSHOTS_ROOT
from gideon.host.render.qdrant import QDRANT_SNAPSHOTS_ROOT
from gideon.host.sysio import Command, CompletedText


class BackupRunProgress(unittest.TestCase):
    def setUp(self) -> None:
        self.stdout = FakeTerminal()
        self.stderr = FakeTerminal(102, sink=self.stdout.writes)
        self.now = 0.0
        self.addCleanup(report.set_installed_form, report.installed_form())
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))))
        live_run = partial(style.live_run, clock=lambda: self.now, threaded=False)
        self.enterContext(patch.object(style, "live_run", side_effect=live_run))

    def run_backup(self, host: FakeHost, *, stdout: io.StringIO | None = None) -> int:
        run_backup = partial(backup.run_backup_run, host=host, root=CHECKOUT, now=NOW)
        with (
            patch.object(backup, "run_backup_run", side_effect=run_backup),
            redirect_stdout(self.stdout if stdout is None else stdout),
            redirect_stderr(self.stderr),
        ):
            return main(("backup", "run", "--full"), host=host)

    def test_success_times_every_declared_stage_and_closes_with_a_verdict(self) -> None:
        self.assertEqual(self.run_backup(_host()), 0, self.stderr.getvalue())
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        rows = [line for line in screen.lines if line.startswith("  √ ")]
        self.assertEqual(tuple(line.split()[1] for line in rows), backup.RUN_STAGES)
        self.assertEqual(tuple(frame.split()[1] for frame in screen.frames), backup.RUN_STAGES)
        for row in rows:
            self.assertTrue(row.endswith("  0s"), row)
        title, bottom = screen.lines[-2:]
        self.assertIn("√ backup taken in", title)
        self.assertIn("exit 0", title)
        self.assertTrue(bottom.startswith("└") and bottom.endswith("┘"), bottom)

    def test_plain_rows_match_the_stage_list_with_each_start_before_its_row(self) -> None:
        out = io.StringIO()
        starts: list[tuple[str, int]] = []
        with report.observe_stages(lambda name: starts.append((name, len(out.getvalue().splitlines())))):
            self.assertEqual(self.run_backup(_host(), stdout=out), 0, self.stderr.getvalue())
        rows = [read_row(line) for line in out.getvalue().splitlines()]
        self.assertTrue(all(row.kind == "stage" for row in rows), rows)
        self.assertEqual(tuple(row.name for row in rows), backup.RUN_STAGES)
        self.assertEqual(starts, [(row.name, index) for index, row in enumerate(rows)])

    def test_refusal_before_the_first_stage_draws_no_panel(self) -> None:
        self.assertEqual(self.run_backup(_host(euid=1000)), 1)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertIn("root is required", self.stderr.getvalue())
        self.assertIn("Fix:", self.stderr.getvalue())
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual((screen.frames, screen.partial), ([], ""))
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)

    def test_stage_refusal_names_the_stage_in_the_verdict(self) -> None:
        host = _host()
        command = tuple(pgbackrest.backup_argv(RENDERED, "full"))
        problem = "Fictitious backup write failed."
        host.commands[command] = [result(command, returncode=1, stderr=problem)]
        self.assertEqual(self.run_backup(host), 1)
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        title, = [line for line in screen.lines if line.startswith("┌")]
        self.assertIn("× backup run stopped at postgres", title)
        self.assertIn("exit 1", title)
        body = " ".join(line.strip(" │") for line in screen.lines if line.startswith("│"))
        self.assertEqual(body.count(problem), 1)
        self.assertEqual(body.count("Fix:"), 1)
        self.assertEqual("\n".join(screen.lines).count(problem), 1)
        self.assertTrue(screen.lines[-1].startswith("└"), screen.lines[-1])

    def test_exception_erases_the_live_line_before_the_guard_prints(self) -> None:
        with patch.object(backuproots, "taking", side_effect=RuntimeError("Fictitious root binding error.")):
            self.assertEqual(self.run_backup(_host()), 1)
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual(screen.partial, "")
        self.assertIn(" files ", screen.frames[-1])
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)
        refusal = self.stderr.getvalue()
        self.assertIn("internal error: RuntimeError: Fictitious root binding error.", refusal)
        self.assertIn("Fix:", refusal)
        self.assertNotIn("Traceback", refusal)
        self.assertEqual(screen.lines, Screen(self.stdout.getvalue()).lines + Screen(refusal).lines)

    def test_files_is_already_running_when_the_roots_are_first_read(self) -> None:
        host = _host()
        inventory_roots = backupset.inventory_roots

        def read_roots(checkout: str) -> tuple[backupset.InventoryRoot, ...]:
            frame = Screen(self.stdout.getvalue()).partial
            self.assertIn(" files ", frame)
            self.now += 12.0
            return inventory_roots(checkout)

        with patch.object(backupset, "inventory_roots", side_effect=read_roots):
            self.assertEqual(self.run_backup(host), 0, self.stderr.getvalue())
        row, = [line for line in Screen(self.stdout.getvalue()).lines if line.startswith("  √ files ")]
        self.assertTrue(row.endswith("  12s"), row)


class BackupPushProgress(unittest.TestCase):
    def setUp(self) -> None:
        self.stdout = FakeTerminal()
        self.stderr = FakeTerminal(102, sink=self.stdout.writes)
        self.addCleanup(report.set_installed_form, report.installed_form())
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))))

    def run_push(self, host: test_backup_push.FakeHost, *, stdout: io.StringIO | None = None) -> int:
        run_push = partial(
            backup.run_backup_push, host=host, now=test_backup_push.NOW, clock=host.clock, environ=host.environ,
        )
        live_run = partial(style.live_run, clock=host.clock, threaded=False)
        with (
            patch.object(backup, "run_backup_push", side_effect=run_push),
            patch.object(style, "live_run", side_effect=live_run),
            redirect_stdout(self.stdout if stdout is None else stdout),
            redirect_stderr(self.stderr),
        ):
            return main(("backup", "push"), host=host)

    def test_success_times_every_declared_stage_and_closes_with_a_verdict(self) -> None:
        self.assertEqual(self.run_push(test_backup_push.host()), 0, self.stderr.getvalue())
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        rows = [line for line in screen.lines if line.startswith("  √ ")]
        self.assertEqual(tuple(line.split()[1] for line in rows), backup.PUSH_STAGES)
        self.assertEqual(tuple(frame.split()[1] for frame in screen.frames), backup.PUSH_STAGES)
        for row in rows:
            self.assertTrue(row.endswith("  0s"), row)
        title, bottom = screen.lines[-2:]
        self.assertIn("√ backup pushed in", title)
        self.assertIn("exit 0", title)
        self.assertTrue(bottom.startswith("└") and bottom.endswith("┘"), bottom)

    def test_plain_rows_match_the_stage_list_with_each_start_before_its_row(self) -> None:
        out = io.StringIO()
        starts: list[tuple[str, int]] = []
        fake = test_backup_push.host(
            protected_path=test_backup_push.PROTECTED_PATH,
            protected_replies={"listing": (0, f"copy\tfictitious\t1\nsnapshot\tfictitious\t{test_backup_push.PUSH_LABEL}\t1\n")},
        )
        with report.observe_stages(lambda name: starts.append((name, len(out.getvalue().splitlines())))):
            self.assertEqual(self.run_push(fake, stdout=out), 0, self.stderr.getvalue())
        rows = [read_row(line) for line in out.getvalue().splitlines()]
        self.assertTrue(all(row.kind == "stage" for row in rows), rows)
        self.assertEqual(tuple(row.name for row in rows), backup.PUSH_STAGES)
        self.assertEqual(starts, [(row.name, index) for index, row in enumerate(rows)])

    def assert_prune_updates(self, *, timeout: bool) -> None:
        first, second = test_backup_push.OLD_SNAPSHOTS[:2]
        first_removing = first + backupset.REMOVING_SUFFIX
        second_removing = second + backupset.REMOVING_SUFFIX
        host = test_backup_push.host(
            remote_listing=f"{first}\t1\n{second}\t1\n",
            removal_seconds={first_removing: 3, second_removing: 5},
            removal_exits={second_removing: 124} if timeout else {},
        )
        self.assertEqual(self.run_push(host), 0, self.stderr.getvalue())
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        writes = self.stdout.writes
        first_row, second_row, summary = [i for i, write in enumerate(writes) if write.startswith("  √ prune ")]
        second_detail = f"left remote snapshot {second} at the deadline" if timeout else f"removed remote snapshot {second}"
        progress = f"{len(backup.PUSH_STAGES) - 1}/{len(backup.PUSH_STAGES)}"
        for index, detail, elapsed in (
            (first_row, f"removed remote snapshot {first}", 3), (second_row, second_detail, 8),
        ):
            row = strip_sgr(writes[index]).rstrip("\n")
            self.assertIn(detail, row)
            self.assertNotRegex(row, r"  \d+s$")
            frame = Screen(writes[index + 1]).partial
            self.assertIn(" prune ", frame)
            self.assertIn(progress, frame)
            self.assertTrue(frame.endswith(f"  {elapsed}s"), frame)
        detail = "pruned 1 remote snapshot(s), 1 left, deadline reached" if timeout else "pruned 2 remote snapshot(s), 0 left"
        closing = strip_sgr(writes[summary])
        self.assertIn(detail, closing)
        self.assertTrue(closing.splitlines()[0].endswith("  8s"), closing)

    def test_two_removals_leave_prune_running_until_its_timed_summary(self) -> None:
        self.assert_prune_updates(timeout=False)

    def test_deadline_update_leaves_prune_running_until_its_timed_summary(self) -> None:
        self.assert_prune_updates(timeout=True)

    def test_refusal_before_the_first_stage_draws_no_panel(self) -> None:
        self.assertEqual(self.run_push(test_backup_push.host(fail_target=True)), 1)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertIn("Fix:", self.stderr.getvalue())
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual((screen.frames, screen.partial), ([], ""))
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)

    def test_exception_erases_the_live_line_before_the_guard_prints(self) -> None:
        host = test_backup_push.host(remote_listing=test_backup_push.OLD_LISTING)
        with patch.object(backup, "read_push_record", side_effect=RuntimeError("Fictitious record error.")):
            self.assertEqual(self.run_push(host), 1)
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual(screen.partial, "")
        self.assertIn(" push ", screen.frames[-1])
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)
        refusal = self.stderr.getvalue()
        self.assertIn("internal error: RuntimeError: Fictitious record error.", refusal)
        self.assertIn("Fix:", refusal)
        self.assertNotIn("Traceback", refusal)
        self.assertEqual(screen.lines, Screen(self.stdout.getvalue()).lines + Screen(refusal).lines)

    def test_stage_clocks_include_the_previous_record_and_deadline_reads(self) -> None:
        previous = backupset.nightly_label(test_backup_push.NOW - timedelta(days=1))
        unit = "gideon-fictitious-backup.service"
        host = test_backup_push.host(
            remote_listing=f"{previous}\t1\n",
            environ={"INVOCATION_ID": "fictitious"},
            cgroup=f"0::/system.slice/{unit}\n",
        )
        run = host.run

        def reply(argv: Command, **kwargs: Any) -> CompletedText:
            if argv[0] == "ssh" and argv[-2] == "cat" and argv[-1].endswith(f"/{previous}/{backupset.PUSH_RECORD_NAME}"):
                self.assertIn(" push ", Screen(self.stdout.getvalue()).partial)
                host.clock.advance(12)
            elif tuple(argv) == ("systemctl", "show", "-p", "InactiveExitTimestampMonotonic", "--value", unit):
                self.assertIn(" prune ", Screen(self.stdout.getvalue()).partial)
                host.clock.advance(17)
            return run(argv, **kwargs)

        with patch.object(host, "run", side_effect=reply):
            self.assertEqual(self.run_push(host), 0, self.stderr.getvalue())
        screen = Screen(self.stdout.getvalue())
        for name, elapsed in (("push", 12), ("prune", 17)):
            row, = [line for line in screen.lines if line.startswith(f"  √ {name} ")]
            self.assertTrue(row.endswith(f"  {elapsed}s"), row)


class BackupDrillProgress(unittest.TestCase):
    def setUp(self) -> None:
        self.stdout = FakeTerminal()
        self.stderr = FakeTerminal(102, sink=self.stdout.writes)
        self.now = 0.0
        self.addCleanup(report.set_installed_form, report.installed_form())
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))))
        live_run = partial(style.live_run, clock=lambda: self.now, threaded=False)
        self.enterContext(patch.object(style, "live_run", side_effect=live_run))

    def live_host(self) -> test_drill.FakeHost:
        return test_drill.FakeHost(
            manifest=test_drill.make_manifest(snapshots=(QDRANT_SNAPSHOTS_ROOT, OPENSEARCH_SNAPSHOTS_ROOT)),
            generations=(generation("live"),),
        )

    def run_drill(
        self, host: test_drill.FakeHost, *, stdout: io.StringIO | None = None,
        sleep: Callable[[float], None] = lambda seconds: None,
    ) -> int:
        run_drill = partial(
            drill.run_backup_drill, host=host, root=test_drill.ROOT, now=test_drill.NOW,
            clock=lambda: self.now, sleep=sleep, client_factory=lambda: cast(owui.Client, test_drill.FakeClient(True)),
        )
        with (
            patch.object(drill, "run_backup_drill", side_effect=run_drill),
            redirect_stdout(self.stdout if stdout is None else stdout),
            redirect_stderr(self.stderr),
        ):
            return main(("backup", "drill"), host=host)

    def test_success_times_every_declared_stage_and_closes_with_a_verdict(self) -> None:
        self.assertEqual(self.run_drill(self.live_host()), 0, self.stderr.getvalue())
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        rows = [line for line in screen.lines if line.startswith("  √ ")]
        self.assertEqual(tuple(line.split()[1] for line in rows), drill.STAGES)
        self.assertEqual(len(rows), 14)
        self.assertEqual(drill.STAGES[-3:], ("teardown", "protected", "audit"))
        self.assertEqual(tuple(frame.split()[1] for frame in screen.frames), drill.STAGES)
        for row in rows:
            self.assertTrue(row.endswith("  0s"), row)
        title, bottom = screen.lines[-2:]
        self.assertIn("√ drill passed in", title)
        self.assertIn("exit 0", title)
        self.assertTrue(bottom.startswith("└") and bottom.endswith("┘"), bottom)

    def test_plain_rows_match_the_stage_list_with_each_start_before_its_row(self) -> None:
        out = io.StringIO()
        starts: list[tuple[str, int]] = []
        with report.observe_stages(lambda name: starts.append((name, len(out.getvalue().splitlines())))):
            self.assertEqual(self.run_drill(self.live_host(), stdout=out), 0, self.stderr.getvalue())
        rows = [read_row(line) for line in out.getvalue().splitlines()]
        self.assertTrue(all(row.kind == "stage" for row in rows), rows)
        self.assertEqual(tuple(row.name for row in rows), drill.STAGES)
        self.assertIn("protected: ok", out.getvalue())
        self.assertEqual(starts, [(row.name, index) for index, row in enumerate(rows)])

    def test_counts_refusal_holds_five_of_fourteen_through_teardown_and_audit(self) -> None:
        self.assertEqual(self.run_drill(test_drill.FakeHost(fail_counts=True)), 1)
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        names = (*drill.STAGES[:drill.STAGES.index("counts") + 1], "teardown", "protected", "audit")
        self.assertEqual(tuple(frame.split()[1] for frame in screen.frames), names)
        for frame in screen.frames[-4:]:
            self.assertIn("5/14", frame)
        for name in ("teardown", "protected", "audit"):
            row, = [line for line in screen.lines if line.startswith(f"  √ {name} ")]
            self.assertTrue(row.endswith("  0s"), row)
        title, = [line for line in screen.lines if line.startswith("┌")]
        self.assertIn("× backup drill stopped at counts", title)
        self.assertIn("exit 1", title)

    def test_engine_lock_wait_leaves_put_back_running_and_counts_in_its_time(self) -> None:
        host = self.live_host()
        holder = backuplock.Record("fictitious running evaluation", os.getpid() + 1, test_drill.NOW)
        host.locks[backuplock.ENGINE_LOCK.path] = holder.to_json()
        message = f"put-back: waiting for the engine lock held by {holder.command} (pid {holder.pid})"

        def sleep(seconds: float) -> None:
            screen = Screen(self.stdout.getvalue())
            self.assertIn(message, screen.lines)
            self.assertIn(" put-back ", screen.partial)
            self.assertIn("9/14", screen.partial)
            self.now += seconds

        with patch.object(drill, "DRILL_ENGINE_WAIT_SECONDS", 45):
            self.assertEqual(self.run_drill(host, sleep=sleep), 1)
        self.assertEqual(self.stderr.getvalue(), "")
        self.assertEqual(self.now, 45)
        screen = Screen(self.stdout.getvalue())
        self.assertEqual(screen.partial, "")
        row, = [line for line in screen.lines if line.startswith("  × put-back ")]
        self.assertTrue(row.endswith("  45s"), row)
        self.assertLess(screen.lines.index(message), screen.lines.index(row))
        self.assertEqual(screen.lines.count(message), 1)
        title, = [line for line in screen.lines if line.startswith("┌")]
        self.assertIn("× backup drill stopped at put-back", title)
        self.assertIn("exit 1", title)
        body = " ".join(line.strip(" │") for line in screen.lines if line.startswith("│"))
        self.assertIn(holder.command, body)
        self.assertIn(f"ps -p {holder.pid}", body)

    def test_teardown_refusal_adds_its_problem_and_fix_once_after_the_counts_refusal(self) -> None:
        def failed_host() -> test_drill.FakeHost:
            host = test_drill.FakeHost(fail_inventory=True)
            host.fail_down = True
            return host

        plain = io.StringIO()
        self.assertEqual(self.run_drill(failed_host(), stdout=plain), 1)
        refused = [read_row(line) for line in plain.getvalue().splitlines() if ": refuse — " in line]
        self.assertEqual([row.name for row in refused], ["counts", "teardown"])
        self.assertEqual(self.run_drill(failed_host()), 1)
        self.assertEqual(self.stderr.getvalue(), "")
        screen = Screen(self.stdout.getvalue())
        title, = [line for line in screen.lines if line.startswith("┌")]
        self.assertIn("× backup drill stopped at counts", title)
        readable = " ".join(" ".join(line.strip(" │") for line in screen.lines).split())
        body = " ".join(" ".join(line.strip(" │") for line in screen.lines if line.startswith("│")).split())
        for row in refused:
            assert row.fix is not None
            for text in (row.detail, f"Fix: {row.fix}"):
                self.assertIn(text, body)
                self.assertEqual(readable.count(text), 1)
        self.assertLess(body.index(refused[0].detail), body.index(refused[1].detail))

    def test_no_gpu_drill_keeps_fourteen_stages_and_skips_the_served_turn(self) -> None:
        self.assertEqual(self.run_drill(test_drill.FakeHost(no_gpu=True)), 0, self.stderr.getvalue())
        screen = Screen(self.stdout.getvalue())
        expected = tuple(name for name in drill.STAGES if name != "served-turn")
        self.assertEqual(tuple(frame.split()[1] for frame in screen.frames), expected)
        rows = [line for line in screen.lines if line.startswith("  √ ")]
        self.assertEqual(tuple(line.split()[1] for line in rows), expected)
        self.assertIn("11/14", screen.frames[-3])
        self.assertIn("12/14", screen.frames[-2])
        self.assertIn("13/14", screen.frames[-1])
        put_back, = [row for row in rows if row.startswith("  √ put-back ")]
        self.assertIn("skipped: a no-GPU host", put_back)
        self.assertIn("√ drill passed in", screen.lines[-2])

    def test_refusal_before_the_first_stage_draws_no_panel(self) -> None:
        host = test_drill.FakeHost()
        del host.files["/usr/bin/bash"]
        self.assertEqual(self.run_drill(host), 1)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertIn("backup drill tool is missing", self.stderr.getvalue())
        self.assertIn("Fix:", self.stderr.getvalue())
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual((screen.frames, screen.partial), ([], ""))
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)

    def test_exception_runs_teardown_and_erases_the_line_before_the_guard_prints(self) -> None:
        with patch.object(drill, "_verify_stage", side_effect=RuntimeError("Fictitious verification error.")):
            self.assertEqual(self.run_drill(test_drill.FakeHost()), 1)
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual(screen.partial, "")
        self.assertEqual([frame.split()[1] for frame in screen.frames[-2:]], ["verify", "teardown"])
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)
        refusal = self.stderr.getvalue()
        self.assertIn("internal error: RuntimeError: Fictitious verification error.", refusal)
        self.assertIn("Fix:", refusal)
        self.assertNotIn("Traceback", refusal)
        self.assertEqual(screen.lines, Screen(self.stdout.getvalue()).lines + Screen(refusal).lines)
