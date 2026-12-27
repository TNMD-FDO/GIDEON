"""Upgrade and rollback progress through the CLI over a fictitious checkout."""

import argparse
import io
import os
import tempfile
import unittest
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime
from functools import partial
from typing import Any, TextIO, cast
from unittest.mock import patch

from forms_harness import command_form
from test_style import (
    FakeTerminal,
    Screen,
    assert_safe_screen,
    drawn_output,
    read_row,
    sgr_codes,
    strip_sgr,
)
from test_upgrade import (
    CHECKOUT,
    CURRENT,
    EXAMPLE,
    FORWARD_ROWS,
    FROM_COMMIT,
    HIGHER,
    LOWER_PRE,
    MARKER,
    NOW,
    PREVIOUS,
    PYTHON,
    ROLLBACK_ROWS,
    TARGET_COMMIT,
    FakeAudit,
    FakeHost,
    FakeRunners,
    FixedCheck,
    FixedStep,
    completed,
    current_preflight_runner,
    manifest_json,
    marker_json,
)

from gideon.cli import main
from gideon.host import preflight, report, style, upgrade
from gideon.host.checks import CheckReport, Severity
from gideon.host.steps import Disposition
from gideon.host.sysio import (
    Command,
    CommandStream,
    CompletedText,
    PathLike,
    StreamLine,
)

_IN_PROCESS_ROWS = (
    report.StageResult("preflight", True, "The fixture checked the old tree.", ""),
    report.StageResult("backup", True, "The fixture took a snapshot.", ""),
)
_CHILD_ROWS = {
    ("host", "provision"): report.StageResult("provision", True, "The child provisioned the fixture.", ""),
    ("preflight",): report.StageResult("preflight", True, "The child checked the fixture.", ""),
    ("apply",): report.StageResult("apply", True, "The child applied the fixture.", ""),
    ("worker", "verify"): report.StageResult("run", True, "The worker ran the fixture job.", ""),
    ("engine", "verify"): report.StageResult("engine-verify", True, "The child verified the engine fixture.", ""),
}
_CHILD_REFUSAL = report.StageResult("apply", False, "The fixture child refused.", "Inspect the example input.")
_CHECKOUT_PROBLEM = "The fixture checkout refused."
_ROLLBACK_SET = f"pre-{HIGHER}"
_RESTORE_ARGS = ("restore", "--from", "staging", "--set", _ROLLBACK_SET)
_RESTORE_ROW = report.StageResult("restore", True, "The child restored the fixture.", "")
_RESTORE_REFUSAL = report.StageResult("restore", False, "The fixture restore refused.", "Inspect the example set.")


class StreamingUpgradeHost(FakeHost):
    """The upgrade fixture with separate scripted streams for the new tree's commands."""

    def __init__(
        self, *, scripts: Mapping[tuple[str, ...], tuple[StreamLine | Exception, ...]] | None = None,
        failing_child: str | None = None, fail_checkout: bool = False, **host_options: Any,
    ) -> None:
        super().__init__(failing_child=failing_child, **host_options)
        self.scripts = (
            {args: (("stdout", report.stage_line(row)),) for args, row in _CHILD_ROWS.items()}
            if scripts is None else scripts
        )
        self.fail_checkout = fail_checkout
        self.streamed: list[tuple[tuple[str, ...], str]] = []

    def _git(self, command: tuple[str, ...], arguments: tuple[str, ...]) -> CompletedText:
        if self.fail_checkout and arguments[:2] == ("checkout", "--detach"):
            return completed(command, returncode=1, stderr=_CHECKOUT_PROBLEM)
        return super()._git(command, arguments)

    @contextmanager
    def stream_split(self, argv: Command, *, cwd: PathLike) -> Iterator[CommandStream[StreamLine]]:
        self.streamed.append((tuple(argv), os.fspath(cwd)))
        result = super().run(argv, cwd=cwd)

        def lines() -> Iterator[StreamLine]:
            for item in self.scripts.get(tuple(argv[3:]), ()):
                if isinstance(item, Exception):
                    raise item
                yield item

        yield CommandStream(lines(), lambda: (result.returncode, ""))


def printing_runner(runner: upgrade.Runner, row: report.StageResult) -> upgrade.Runner:
    def run(args: argparse.Namespace) -> int:
        report.start_stage(row.name)
        report.print_stage(row)
        return runner(args)

    return run


def current_fixture_checks(host: FakeHost, *, refuses: bool = False) -> upgrade.Runner:
    checks = (
        (FixedCheck("old-install-check", CheckReport(Severity.REFUSE, "The old check refused.", "Fix old input.")),)
        if refuses else ()
    )
    return current_preflight_runner(
        host,
        steps=(FixedStep("old-ready", Disposition.CONVERGED), FixedStep("old-drift", Disposition.DRIFT)),
        checks=checks,
    )


def target_fixture_checks(*, refuses: bool = False, summary: bool = True) -> tuple[StreamLine, ...]:
    rows = [
        "new-ready: pass — The child checked the sample.",
        "new-inert: inert — The child left the sample alone.",
        "new-warn: warn — The child found a warning. Fix: Check new input.",
    ]
    if refuses:
        rows.append("new-refuse: refuse — The child refused the sample. Fix: Fix new input.")
    if summary:
        states = "1 pass, 1 warn, 1 inert" + (", 1 refuse" if refuses else "")
        rows.append(f"{preflight.SUMMARY_LABEL} {len(rows)} check(s); {states}.")
    return tuple(("stdout", line) for line in rows)


def rollback_fixture(
    *, next_lines: tuple[str, ...] = (), checkout_only: bool = False, restored: bool = False,
    failing_stage: str | None = None,
) -> StreamingUpgradeHost:
    restore_row = _RESTORE_REFUSAL if failing_stage == "restore" else _RESTORE_ROW
    scripts: dict[tuple[str, ...], tuple[StreamLine, ...]] = {
        _RESTORE_ARGS: (("stdout", report.stage_line(restore_row)), *(("stdout", line) for line in next_lines)),
        ("apply",): (("stdout", report.stage_line(_CHILD_ROWS[("apply",)])),),
        ("worker", "verify"): (("stdout", report.stage_line(_CHILD_ROWS[("worker", "verify")])),),
    }
    host = StreamingUpgradeHost(
        scripts=scripts,
        failing_child=" ".join(_RESTORE_ARGS) if failing_stage == "restore" else failing_stage,
        head=FROM_COMMIT if restored else TARGET_COMMIT,
        tree_version=PREVIOUS,
        applied_release=PREVIOUS,
        render_release=PREVIOUS if checkout_only or restored else HIGHER.removeprefix("v"),
        points_at=(LOWER_PRE,),
        sets={_ROLLBACK_SET: manifest_json(_ROLLBACK_SET, release=PREVIOUS)},
    )
    if restored:
        host.files[MARKER] = marker_json(_ROLLBACK_SET, restored=True)
    return host


class UpgradeProgress(unittest.TestCase):
    def setUp(self) -> None:
        self.stdout = FakeTerminal()
        self.stderr = FakeTerminal(102, sink=self.stdout.writes)
        self.addCleanup(report.set_installed_form, report.installed_form())
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))))
        live_run = partial(style.live_run, clock=lambda: 0.0, threaded=False)
        self.enterContext(patch.object(style, "live_run", side_effect=live_run))

    def run_upgrade(
        self, host: FakeHost, *, stdout: TextIO | None = None, stderr: TextIO | None = None,
        preflight_runner: upgrade.Runner | None = None,
        nested_rows: bool = False, tag: str | None = None, rollback: bool = False, now: datetime = NOW,
    ) -> int:
        runners = FakeRunners()
        runners.host = host
        phases = runners.mapping()
        if nested_rows:
            for row in _IN_PROCESS_ROWS:
                phases[row.name] = printing_runner(phases[row.name], row)
        if preflight_runner is not None:
            phases["preflight"] = preflight_runner
        io_host = cast(upgrade.UpgradeHost, host)
        run = partial(
            upgrade.run_upgrade, host=io_host, site_path=EXAMPLE, checkout=CHECKOUT,
            runners=phases, audit=FakeAudit(), python=PYTHON, now=now,
        )
        with (
            patch.object(upgrade, "run_upgrade", side_effect=run),
            redirect_stdout(self.stdout if stdout is None else stdout),
            redirect_stderr(self.stderr if stderr is None else stderr),
        ):
            words = ("upgrade", "--rollback") if rollback else ("upgrade",)
            target = (tag,) if tag is not None else (() if rollback else (HIGHER,))
            return main((*words, *target), host=io_host)

    def test_success_times_each_parent_stage_and_draws_nested_rows_whole(self) -> None:
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    patch("os.get_terminal_size", return_value=os.terminal_size((width, 24))),
                    patch.dict(os.environ, {"NO_COLOR": "" if colour else "1"}),
                ):
                    host = StreamingUpgradeHost()
                    out, err = FakeTerminal(), FakeTerminal(102)
                    code = self.run_upgrade(host, stdout=out, stderr=err, nested_rows=True)
                    self.assertEqual(code, 0, err.getvalue())
                    self.assertEqual(err.getvalue(), "")
                    self.assertEqual(host.streamed, [
                        ((PYTHON, "-m", "gideon", *args), CHECKOUT) for args in _CHILD_ROWS
                    ])
                    self.assertFalse(any(passthrough for _, _, passthrough in host.calls))
                    self.assertIn(((PYTHON, "-m", "gideon", "--version"), CHECKOUT, False), host.calls)

                raw = out.getvalue()
                assert_safe_screen(self, raw, live=True)
                self.assertEqual(32 in sgr_codes(raw), colour)
                screen = Screen(raw)
                self.assertEqual(screen.partial, "")
                stages = upgrade.UPGRADE_STAGES
                rows = [line for line in screen.lines if line.startswith("  √ ") and line.endswith("  0s")]
                self.assertEqual(tuple(line.split()[1] for line in rows), stages)
                self.assertEqual(stages, tuple(FORWARD_ROWS))
                frames = [frame.split() for frame in screen.frames]
                counts = [tuple(map(int, frame[-2].split("/"))) for frame in frames]
                self.assertEqual({total for _, total in counts}, {len(upgrade.UPGRADE_STAGES)})
                done = [number for number, _ in counts]
                self.assertEqual(done, sorted(done))
                self.assertEqual(set(done), set(range(len(stages))))
                frames_by_place = {(frame[1], number) for frame, number in zip(frames, done, strict=True)}
                for position, name in enumerate(stages):
                    self.assertIn((name, position), frames_by_place)
                self.assertTrue(all(len(frame) < min(width, 100) for frame in screen.frames))
                transcript = "\n".join(screen.lines)
                for nested in (*_IN_PROCESS_ROWS, *_CHILD_ROWS.values()):
                    expected = drawn_output(report.stage_line(nested), width, colour=colour)
                    self.assertEqual(transcript.count(strip_sgr(expected)), 1, transcript)
                title, bottom = screen.lines[-2:]
                self.assertIn(f"√ upgraded {CURRENT} → {HIGHER} in 0s", title)
                self.assertIn("exit 0", title + bottom)
                self.assertTrue(bottom.startswith("└") and bottom.endswith("┘"))

    def test_plain_rows_match_the_stage_list_and_use_passthrough(self) -> None:
        out = io.StringIO()
        starts: list[tuple[str, int]] = []
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                out.seek(0)
                out.truncate()
                starts.clear()
                host = StreamingUpgradeHost()
                if resumed:
                    host.head = TARGET_COMMIT
                    host.add_set(f"pre-{HIGHER}", release=str(CURRENT))
                with report.observe_stages(lambda name: starts.append((name, len(out.getvalue().splitlines())))):
                    self.assertEqual(self.run_upgrade(host, stdout=out), 0, self.stderr.getvalue())
                rows = [read_row(line) for line in out.getvalue().splitlines()]
                self.assertTrue(all(row.kind == "stage" for row in rows))
                self.assertEqual(tuple(row.name for row in rows), upgrade.UPGRADE_STAGES)
                self.assertEqual(starts, [(row.name, index) for index, row in enumerate(rows)])
                self.assertEqual(host.streamed, [])
                self.assertEqual([call for call in host.calls if call[2]], [
                    ((PYTHON, "-m", "gideon", *args), CHECKOUT, True) for args in _CHILD_ROWS
                ])
                if resumed:
                    self.assertIn("checkout already at", out.getvalue())
                    self.assertIn("reused pre-", out.getvalue())

    def test_worker_timeout_row_stops_upgrade_before_engine_verify(self) -> None:
        timeout = report.StageResult(
            "run", False, "worker job did not finish before the bound; the worker may be busy",
            "Inspect the fixture queue.",
        )
        host = StreamingUpgradeHost(
            scripts={("worker", "verify"): (("stdout", report.stage_line(timeout)),)},
            failing_child="worker verify",
        )
        self.assertEqual(self.run_upgrade(host), 1)
        self.assertEqual(host.streamed[-1], ((PYTHON, "-m", "gideon", "worker", "verify"), CHECKOUT))
        screen = Screen(self.stdout.getvalue())
        visible = " ".join(" ".join(screen.lines).split())
        self.assertIn(timeout.detail, visible)
        self.assertIn("upgrade stopped at worker-verify", visible)
        self.assertIn("worker verify failed (exit 1)", visible)
        self.assertNotIn("engine-verify", visible)

    def test_parent_and_child_refusals_hold_the_parent_stage_through_audit_and_clear(self) -> None:
        for stage, detail in (
            ("checkout", f"git checkout failed: {_CHECKOUT_PROBLEM}"),
            ("apply", "apply failed (exit 1); its rows above carry the fix"),
        ):
            with self.subTest(stage=stage):
                child_line = report.stage_line(_CHILD_REFUSAL)
                host = StreamingUpgradeHost(
                    scripts={("apply",): (("stdout", child_line + "\n"),)},
                    failing_child="apply" if stage == "apply" else None,
                    fail_checkout=stage == "checkout",
                )
                out, err = FakeTerminal(), FakeTerminal(102)
                self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err), 1)
                self.assertEqual(err.getvalue(), "")
                screen = Screen(out.getvalue())
                self.assertEqual(screen.partial, "")
                top, = [index for index, line in enumerate(screen.lines) if line.startswith("┌")]
                self.assertIn(f"× upgrade stopped at {stage}", screen.lines[top])
                self.assertIn("exit 1", screen.lines[top])
                panel = " ".join(line.strip(" │") for line in screen.lines[top + 1:-1])
                self.assertEqual(panel.count(detail), 1)
                self.assertEqual(panel.count("Fix:"), 1)
                self.assertEqual(" ".join(line.strip(" │") for line in screen.lines).count(detail), 1)
                rows = screen.lines[:top]
                self.assertTrue(any(line.startswith("  √ audit-applied ") and line.endswith("  0s") for line in rows))
                self.assertTrue(any(line.startswith("  √ clear ") and line.endswith("  0s") for line in rows))
                closing = [frame.split() for frame in screen.frames if frame.split()[1] in ("audit-applied", "clear")]
                stopped = upgrade.UPGRADE_STAGES.index(stage)
                self.assertEqual([frame[1] for frame in closing], ["audit-applied", "clear"])
                self.assertTrue(all(frame[-2] == f"{stopped}/{len(upgrade.UPGRADE_STAGES)}" for frame in closing))
                if stage == "apply":
                    whole = strip_sgr(drawn_output(child_line, 100, colour=False)).splitlines()
                    child_at = rows.index(whole[0])
                    self.assertEqual(rows[child_at:child_at + len(whole)], whole)
                    self.assertIn("refused, below", rows[child_at + len(whole)])
                    self.assertNotIn(_CHILD_REFUSAL.detail, panel)

    def test_refusals_before_preconditions_draw_no_panel_or_frames(self) -> None:
        no_site = FakeHost()
        del no_site.files[os.fspath(EXAMPLE)]
        for host, tag, now, problem in (
            (FakeHost(euid=1000), HIGHER, NOW, "root is required"),
            (no_site, HIGHER, NOW, "site"),
            (FakeHost(), "fictitious-invalid-tag", NOW, "target tag is invalid"),
            (FakeHost(), HIGHER, NOW.replace(tzinfo=None), "clock value must be timezone-aware"),
        ):
            with self.subTest(problem=problem):
                out, err = FakeTerminal(), FakeTerminal(102)
                self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err, tag=tag, now=now), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(problem, err.getvalue())
                self.assertIn("Fix:", strip_sgr(err.getvalue()))

    def test_exception_during_child_output_erases_live_line_before_the_guard_prints(self) -> None:
        child_line = report.stage_line(_CHILD_ROWS[("host", "provision")])
        host = StreamingUpgradeHost(scripts={
            ("host", "provision"): (("stdout", child_line), RuntimeError("Fictitious child stream fault.")),
        })
        self.assertEqual(self.run_upgrade(host), 1)
        screen = Screen("".join(self.stdout.writes))
        self.assertEqual(screen.partial, "")
        self.assertFalse(any(line.startswith("┌") for line in screen.lines))
        self.assertEqual([frame.split()[1] for frame in screen.frames[-2:]], ["provision", "clear"])
        refusal = self.stderr.getvalue()
        self.assertIn("internal error: RuntimeError: Fictitious child stream fault.", refusal)
        self.assertNotIn("Traceback", refusal)
        self.assertEqual(screen.lines, Screen(self.stdout.getvalue()).lines + Screen(refusal).lines)

    def test_child_stderr_stays_in_its_file_with_styled_stdout(self) -> None:
        child_line = report.stage_line(_CHILD_REFUSAL) + "\n"
        host = StreamingUpgradeHost(scripts={("apply",): (("stderr", child_line),)}, failing_child="apply")
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as err:
            self.assertEqual(self.run_upgrade(host, stderr=err), 1)
            err.seek(0)
            self.assertEqual(err.read(), child_line)
        raw = self.stdout.getvalue()
        self.assertNotIn(_CHILD_REFUSAL.detail, raw)
        self.assertNotIn(_CHILD_REFUSAL.fix, raw)
        self.assertIn("× upgrade stopped at apply", raw)

    def test_headings_precede_their_stages_and_both_preflights_fold(self) -> None:
        headings = (
            ("Before the upgrade", "preconditions"),
            ("Preflight", "preflight"),
            ("Pre-upgrade backup", "backup"),
            (f"Switch to {HIGHER}", "audit-intent"),
            (f"Apply {HIGHER}", "provision"),
        )
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    patch("os.get_terminal_size", return_value=os.terminal_size((width, 24))),
                    patch.dict(os.environ, {"NO_COLOR": "" if colour else "1"}),
                ):
                    host = StreamingUpgradeHost(scripts={("preflight",): target_fixture_checks()})
                    out, err = FakeTerminal(), FakeTerminal(102)
                    code = self.run_upgrade(host, stdout=out, stderr=err, preflight_runner=current_fixture_checks(host))
                    self.assertEqual(code, 0, err.getvalue())
                    self.assertEqual(err.getvalue(), "")

                raw = out.getvalue()
                assert_safe_screen(self, raw, live=True)
                writes = [strip_sgr(write) for write in out.writes]
                cap = min(width, 100)
                rules = [index for index, write in enumerate(writes) if write.startswith("── ")]
                self.assertEqual(len(rules), len(headings))
                for index, (title, stage) in zip(rules, headings, strict=True):
                    self.assertEqual(writes[index], f"── {title} " + "─" * (cap - len(title) - 4) + "\n")
                    self.assertEqual(writes[index + 1].split()[1], stage)
                screen = Screen(raw)
                self.assertEqual(screen.partial, "")
                checks = " ".join(" ".join(line.removesuffix("  0s") for line in screen.lines).split())
                command = report.command("preflight")
                self.assertIn(f"2 checks: 1 pass, 1 warn · {command} lists them", checks)
                self.assertIn(f"3 checks: 1 pass, 1 inert, 1 warn · {command} lists them", checks)
                self.assertIn("! old-drift warn drift Fix:", checks)
                self.assertIn("! new-warn warn The child found a warning. Fix: Check new input.", checks)
                for hidden in ("old-ready", "new-ready", "new-inert", preflight.SUMMARY_LABEL):
                    self.assertNotIn(hidden, checks)

    def test_each_preflight_refusal_names_the_parent_stage_with_its_folded_count(self) -> None:
        for current, count, detail in (
            (True, "3 checks: 1 pass, 1 warn, 1 refuse", "preflight refused (exit 1)"),
            (False, "4 checks: 1 pass, 1 inert, 1 warn, 1 refuse",
             "preflight failed (exit 1); its rows above carry the fix"),
        ):
            with self.subTest(current=current):
                host = StreamingUpgradeHost(
                    scripts={("preflight",): target_fixture_checks(refuses=True)}, failing_child="preflight",
                )
                out, err = FakeTerminal(), FakeTerminal(102)
                code = self.run_upgrade(
                    host, stdout=out, stderr=err, preflight_runner=current_fixture_checks(host, refuses=current),
                )
                self.assertEqual(code, 1, err.getvalue())
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(bool(host.streamed), not current)
                screen = Screen(out.getvalue())
                top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                self.assertIn("× upgrade stopped at preflight", screen.lines[top])
                before = " ".join(" ".join(screen.lines[:top]).split())
                self.assertIn(f"{count} · refused, below", before)
                self.assertIn("The old check refused. Fix: Fix old input." if current else
                              "The child refused the sample. Fix: Fix new input.", before)
                self.assertNotIn("old-ready", before)
                self.assertNotIn("new-ready", before)
                panel = " ".join(line.strip(" │") for line in screen.lines[top + 1:-1])
                self.assertEqual(panel.count(detail), 1)
                self.assertEqual(panel.count("Fix:"), 1)

    def test_preflight_child_ending_without_a_summary_releases_its_passing_rows(self) -> None:
        host = StreamingUpgradeHost(
            scripts={("preflight",): target_fixture_checks(summary=False)}, failing_child="preflight",
        )
        self.assertEqual(self.run_upgrade(host, preflight_runner=current_fixture_checks(host)), 1)
        screen = Screen(self.stdout.getvalue())
        visible = " ".join(" ".join(screen.lines).split())
        warning = visible.index("! new-warn")
        passed = visible.index("√ new-ready")
        inert = visible.index("· new-inert")
        self.assertLess(warning, passed)
        self.assertLess(passed, inert)
        self.assertNotIn("3 checks:", visible)
        self.assertIn("× upgrade stopped at preflight", visible)
        self.assertIn("preflight failed (exit 1); its rows above carry the fix", visible)

    def test_current_and_target_versions_determine_first_run_and_rerun_titles(self) -> None:
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                host = StreamingUpgradeHost()
                version = HIGHER.removeprefix("v") if resumed else str(CURRENT)
                if resumed:
                    host.head = TARGET_COMMIT
                    host.add_set(f"pre-{HIGHER}", release=str(CURRENT))
                out, err = FakeTerminal(), FakeTerminal(102)
                with patch.object(upgrade.gideon, "__version__", version):
                    self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err), 0, err.getvalue())
                title = Screen(out.getvalue()).lines[-2]
                expected = f"upgraded to {HIGHER}" if resumed else f"upgraded {CURRENT} → {HIGHER}"
                self.assertIn(f"√ {expected} in 0s", title)

    def test_plain_upgrade_prints_all_check_rows_and_the_original_summaries(self) -> None:
        child_rows = target_fixture_checks()
        host = StreamingUpgradeHost(scripts={("preflight",): child_rows})
        run_child = host.run

        def echo_preflight(argv: Command, **kwargs: Any) -> CompletedText:
            result = run_child(argv, **kwargs)
            if kwargs.get("passthrough") and tuple(argv[3:]) == ("preflight",):
                for _, line in child_rows:
                    print(line)
            return result

        out = io.StringIO()
        with patch.object(host, "run", side_effect=echo_preflight):
            self.assertEqual(self.run_upgrade(host, stdout=out, preflight_runner=current_fixture_checks(host)), 0)
        lines = out.getvalue().splitlines()
        self.assertIn("old-ready: pass — converged Fix: step fix", lines)
        self.assertTrue(any(line.startswith("old-drift: warn — drift Fix: ") for line in lines))
        child_start = lines.index(child_rows[0][1])
        self.assertEqual(lines[child_start:child_start + len(child_rows)], [line for _, line in child_rows])
        self.assertEqual([line for line in lines if line.startswith(preflight.SUMMARY_LABEL)], [
            f"{preflight.SUMMARY_LABEL} 2 check(s); 1 pass, 1 warn.", child_rows[-1][1],
        ])
        self.assertTrue(any(line.startswith("preflight: ok — preflight completed; 1 unconverged provision step: old-drift")
                            for line in lines))
        self.assertFalse(any(line.startswith("──") for line in lines))
        self.assertEqual(host.streamed, [])

    def test_styled_rollback_heads_and_times_the_parent_stages(self) -> None:
        headings = (
            ("Before the rollback", "preconditions"),
            ("Safety backup", "safety"),
            (f"Switch back to {PREVIOUS}", "audit-intent"),
            ("Restore", "render"),
            (f"Apply {PREVIOUS}", "apply"),
        )
        for width in (40, 80, 120, 220):
            for colour in (False, True):
                with (
                    self.subTest(width=width, colour=colour),
                    patch("os.get_terminal_size", return_value=os.terminal_size((width, 24))),
                    patch.dict(os.environ, {"NO_COLOR": "" if colour else "1"}),
                ):
                    host = rollback_fixture()
                    out, err = FakeTerminal(), FakeTerminal(102)
                    self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err, rollback=True), 0, err.getvalue())
                    self.assertEqual(err.getvalue(), "")
                    self.assertEqual(host.streamed, [
                        ((PYTHON, "-m", "gideon", *args), CHECKOUT)
                        for args in (("render",), _RESTORE_ARGS, ("apply",), ("worker", "verify"), ("engine", "verify"))
                    ])
                    self.assertIn(((PYTHON, "-m", "gideon", "--version"), CHECKOUT, False), host.calls)

                    raw = out.getvalue()
                    assert_safe_screen(self, raw, live=True)
                    self.assertEqual(32 in sgr_codes(raw), colour)
                    writes = [strip_sgr(write) for write in out.writes]
                    cap = min(width, 100)
                    rules = [index for index, write in enumerate(writes) if write.startswith("── ")]
                    self.assertEqual(len(rules), len(headings))
                    for index, (title, stage) in zip(rules, headings, strict=True):
                        self.assertEqual(writes[index], f"── {title} " + "─" * (cap - len(title) - 4) + "\n")
                        self.assertEqual(writes[index + 1].split()[1], stage)

                    screen = Screen(raw)
                    self.assertEqual(screen.partial, "")
                    stages = upgrade.ROLLBACK_STAGES
                    rows = [line.split()[1] for line in screen.lines if line.startswith("  √ ") and line.endswith("  0s")]
                    self.assertEqual(tuple(rows), stages)
                    self.assertEqual(stages, tuple(ROLLBACK_ROWS))
                    self.assertTrue(all(len(frame) < cap for frame in screen.frames))
                    frames = [frame.split() for frame in screen.frames]
                    figures = [tuple(map(int, frame[-2].split("/"))) for frame in frames]
                    self.assertEqual({total for _, total in figures}, {len(upgrade.ROLLBACK_STAGES)})
                    counts = [done for done, _ in figures]
                    self.assertEqual(counts, sorted(counts))
                    self.assertEqual(set(counts), set(range(len(stages))))
                    positions = {(frame[1], done) for frame, done in zip(frames, counts, strict=True)}
                    self.assertEqual(positions, {(name, index) for index, name in enumerate(stages)})
                    transcript = "\n".join(screen.lines)
                    for row in (_RESTORE_ROW, _CHILD_ROWS[("apply",)], _CHILD_ROWS[("worker", "verify")]):
                        expected = strip_sgr(drawn_output(report.stage_line(row), width, colour=colour))
                        self.assertEqual(transcript.count(expected), 1)
                    top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                    panel = " ".join(line.strip("┌┐│└┘─ ") for line in screen.lines[top:])
                    self.assertIn(f"√ rolled back {CURRENT} → {PREVIOUS} in 0s", panel)
                    self.assertIn("exit 0", panel)
                    self.assertTrue(screen.lines[-1].endswith("┘"))

    def test_plain_rollback_starts_before_each_row_for_all_three_paths(self) -> None:
        out = io.StringIO()
        starts: list[tuple[str, int]] = []
        for path in ("restoring", "checkout-only", "resumed"):
            with self.subTest(path=path):
                out.seek(0)
                out.truncate()
                starts.clear()
                host = rollback_fixture(checkout_only=path == "checkout-only", restored=path == "resumed")
                with report.observe_stages(lambda name: starts.append((name, len(out.getvalue().splitlines())))):
                    self.assertEqual(self.run_upgrade(host, stdout=out, rollback=True), 0, self.stderr.getvalue())
                rows = [read_row(line) for line in out.getvalue().splitlines()]
                self.assertTrue(all(row.kind == "stage" for row in rows))
                self.assertEqual(tuple(row.name for row in rows), upgrade.ROLLBACK_STAGES)
                self.assertEqual(starts, [(row.name, index) for index, row in enumerate(rows)])
                self.assertEqual(host.streamed, [])
                expected_children = [("apply",), ("worker", "verify"), ("engine", "verify")]
                if path == "restoring":
                    expected_children[:0] = [("render",), _RESTORE_ARGS]
                self.assertEqual(
                    [argv[3:] for argv, _, passthrough in host.calls if passthrough], expected_children,
                )
                details = {row.name: row.detail for row in rows}
                self.assertEqual(details["wrappers"], "skipped (not the build box)")
                if path != "restoring":
                    self.assertTrue(details["stop"].startswith("skipped"))
                    self.assertTrue(details["render"].startswith("skipped"))
                    self.assertTrue(details["restore"].startswith("skipped"))
                if path == "checkout-only":
                    self.assertTrue(details["units"].startswith("skipped"))
                if path == "resumed":
                    self.assertIn("already restored", details["restore"])

    def test_restore_next_steps_follow_the_rollback_verdict_and_its_fix(self) -> None:
        for installed in (False, True):
            for failed in (False, True):
                with self.subTest(installed=installed, failed=failed), command_form(installed):
                    steps = tuple(report.next_step(path) for path in (
                        "host provision", "apply", "index build fixture", "index promote fixture", "backup run --full",
                    ))
                    host = rollback_fixture(next_lines=steps, failing_stage="apply" if failed else None)
                    out, err = FakeTerminal(), FakeTerminal(102)
                    code = self.run_upgrade(host, stdout=out, stderr=err, rollback=True)
                    self.assertEqual(code, int(failed), err.getvalue())
                    self.assertEqual(err.getvalue(), "")
                    screen = Screen(out.getvalue())
                    top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                    self.assertNotIn(report.NEXT_LABEL, "\n".join(screen.lines[:top]))
                    body = " ".join(line.strip("│ ") for line in screen.lines[top + 1:-1])
                    prefix, label, following = " ".join(body.split()).partition(report.NEXT_LABEL)
                    self.assertEqual(label + following, " ".join((steps[0], *steps[2:])))
                    self.assertNotIn(steps[1], body)
                    if failed:
                        self.assertIn("× upgrade --rollback stopped at apply", screen.lines[top])
                        self.assertIn("apply failed (exit 1)", prefix)
                        self.assertEqual(prefix.count(report.FIX_LABEL), 1)
                    else:
                        self.assertEqual(prefix, "")

    def test_old_restore_chains_keep_their_other_steps_and_the_provision_reason(self) -> None:
        for reason in (False, True):
            with self.subTest(reason=reason), command_form(False):
                commands = tuple(report.command(path) for path in (
                    "apply", "index build fixture", "index promote fixture", "backup run --full",
                ))
                provision = (
                    f"{report.command('host provision')} (the first provision's mode flags), "
                    "because this set records no gideon ids"
                )
                opening = (provision,) if reason else ()
                chain = report.write_row(report.Row("next", command=", then ".join((*opening, *commands))))
                out, err = FakeTerminal(), FakeTerminal(102)
                host = rollback_fixture(next_lines=(chain,))
                self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err, rollback=True), 0, err.getvalue())
                screen = Screen(out.getvalue())
                top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                body = " ".join(line.strip("│ ") for line in screen.lines[top + 1:-1])
                expected = " ".join(report.write_row(report.Row("next", command=step)) for step in (*opening, *commands[1:]))
                self.assertEqual(" ".join(body.split()), expected)

    def test_checkout_only_and_resumed_rollbacks_do_not_repeat_restore_steps(self) -> None:
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                next_lines = (report.next_step("apply"), report.next_step("backup run --full"))
                host = rollback_fixture(next_lines=next_lines, checkout_only=not resumed, restored=resumed)
                out, err = FakeTerminal(), FakeTerminal(102)
                version = PREVIOUS if resumed else str(CURRENT)
                with patch.object(upgrade.gideon, "__version__", version):
                    self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err, rollback=True), 0, err.getvalue())
                self.assertEqual(err.getvalue(), "")
                screen = Screen(out.getvalue())
                self.assertFalse(any(argv[3:4] == ("restore",) for argv, _ in host.streamed))
                self.assertFalse(any(line.startswith("── Restore ") for line in screen.lines))
                switch = next(index for index, line in enumerate(screen.lines) if line.startswith("── Switch back"))
                restore = next(index for index, line in enumerate(screen.lines) if line.startswith("  √ restore "))
                apply = next(index for index, line in enumerate(screen.lines) if line.startswith("── Apply "))
                self.assertLess(switch, restore)
                self.assertLess(restore, apply)
                self.assertNotIn(report.NEXT_LABEL, "\n".join(screen.lines))
                title = f"rolled back to {PREVIOUS}" if resumed else f"rolled back {CURRENT} → {PREVIOUS}"
                self.assertIn(f"√ {title} in 0s", screen.lines[-2])

    def test_unreadable_marker_and_refused_restore_stop_at_their_own_stages(self) -> None:
        for stage in ("select", "restore"):
            with self.subTest(stage=stage):
                host = rollback_fixture(failing_stage=stage)
                if stage == "select":
                    host.read_errors[MARKER] = PermissionError("The fixture marker is unreadable.")
                out, err = FakeTerminal(), FakeTerminal(102)
                self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err, rollback=True), 1)
                self.assertEqual(err.getvalue(), "")
                screen = Screen(out.getvalue())
                self.assertEqual(screen.partial, "")
                top = next(index for index, line in enumerate(screen.lines) if line.startswith("┌"))
                self.assertIn(f"× upgrade --rollback stopped at {stage}", screen.lines[top])
                body = " ".join(" ".join(line.strip("│ ") for line in screen.lines[top + 1:-1]).split())
                self.assertEqual(body.count(report.FIX_LABEL), 1)
                frames = [frame.split() for frame in screen.frames]
                self.assertTrue(any(frame[1] == stage for frame in frames))
                if stage == "select":
                    self.assertIn(f"cannot read {MARKER}: The fixture marker is unreadable.", body)
                    self.assertEqual([frame[1] for frame in frames], ["preconditions", "select"])
                    self.assertEqual(host.streamed, [])
                else:
                    exit_detail = f"{' '.join(_RESTORE_ARGS)} failed (exit 1); its rows above carry the fix"
                    self.assertIn(exit_detail, body)
                    whole = strip_sgr(drawn_output(report.stage_line(_RESTORE_REFUSAL), 100, colour=False))
                    self.assertIn(whole, "\n".join(screen.lines[:top]))
                    self.assertNotIn(_RESTORE_REFUSAL.detail, body)
                    count = f"{upgrade.ROLLBACK_STAGES.index(stage)}/{len(upgrade.ROLLBACK_STAGES)}"
                    self.assertEqual([(frame[1], frame[-2]) for frame in frames[-2:]], [
                        ("audit-applied", count), ("clear", count),
                    ])

    def test_rollback_refusals_before_preconditions_draw_no_stdout(self) -> None:
        no_site = FakeHost()
        del no_site.files[os.fspath(EXAMPLE)]
        for host, tag, now, problem in (
            (FakeHost(euid=1000), None, NOW, "root is required"),
            (no_site, None, NOW, "site"),
            (FakeHost(), "fictitious-invalid-tag", NOW, "target tag is invalid"),
            (FakeHost(), None, NOW.replace(tzinfo=None), "clock value must be timezone-aware"),
        ):
            with self.subTest(problem=problem):
                out, err = FakeTerminal(), FakeTerminal(102)
                self.assertEqual(self.run_upgrade(host, stdout=out, stderr=err, tag=tag, now=now, rollback=True), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(problem, err.getvalue())
                self.assertIn(report.FIX_LABEL, strip_sgr(err.getvalue()))

    def test_plain_rollback_echoes_every_restore_next_line_including_apply(self) -> None:
        next_lines = tuple(report.next_step(path) for path in ("apply", "index promote fixture", "backup run --full"))
        host = rollback_fixture(next_lines=next_lines)
        run_child = host.run

        def echo_restore(argv: Command, **kwargs: Any) -> CompletedText:
            result = run_child(argv, **kwargs)
            if kwargs.get("passthrough") and tuple(argv[3:]) == _RESTORE_ARGS:
                print(*next_lines, sep="\n")
            return result

        out = io.StringIO()
        with patch.object(host, "run", side_effect=echo_restore):
            self.assertEqual(self.run_upgrade(host, stdout=out, rollback=True), 0)
        self.assertEqual(host.streamed, [])
        lines = out.getvalue().splitlines()
        self.assertEqual(tuple(line for line in lines if line.startswith(report.NEXT_LABEL)), next_lines)
        self.assertLess(lines.index(next_lines[-1]), next(index for index, line in enumerate(lines) if line.startswith("apply:")))
