"""The status panels, progress, and plain output over the read-only host seam."""

import argparse
import io
import json
import os
import re
import unittest
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import test_status as fixture
import test_style as terminal
from forms_harness import command_form

from gideon import cli
from gideon.host import cli as host_cli
from gideon.host import grafana, menu, report, site, stack, style
from gideon.improvement import triggers
from gideon.improvement.sections import Row, Section, SectionReport
from gideon.status import attention, command

_HEADINGS = ("needs attention", "waiting on you", "at a glance", "developer")
_TITLES = ("Needs attention", "Waiting on you", "At a glance", "Developer")
_PANEL = re.compile(r"^┌[^\n]*\n(?:^│[^\n]*\n)*^└[^\n]*", re.MULTILINE)


def _panels(screen: terminal.Screen) -> list[list[str]]:
    return [panel.splitlines() for panel in _PANEL.findall("\n".join(screen.lines))]


def _body(panel: list[str]) -> list[str]:
    return [line.removeprefix("│ ").removesuffix("│").rstrip() for line in panel[1:-1]]


def _plain_blocks(plain: str) -> dict[str, list[str]]:
    lines = plain.splitlines()
    bounds = [i for i, line in enumerate(lines) if line in _HEADINGS] + [len(lines) - 1]
    return {lines[start]: lines[start:end] for start, end in zip(bounds[:-1], bounds[1:], strict=True)}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\w/][\w./#'-]*", text.casefold()))


@contextmanager
def _panel_fault(target: str) -> Iterator[None]:
    draw_panel = style.draw_panel

    def draw(
        title: str, right: str, body: Iterable[str], width: int, tone: report.Tone, *, colour: bool,
    ) -> str:
        if target in title:
            raise ValueError("Fixture panel could not be drawn")
        return draw_panel(title, right, body, width, tone, colour=colour)

    with patch.object(style, "draw_panel", side_effect=draw):
        yield


def _run(
    host: fixture.ReadOnlyHost, fake: fixture.FakeGrafana | None = None, *,
    sections: Sequence[Section] = (), guarded: bool = False, invalid_site: bool = False,
) -> int:
    client = fixture.FakeGrafana() if fake is None else fake
    run = partial(
        command.run_status,
        host=host, site_path=fixture.BAD_SITE_PATH if invalid_site else fixture.SITE_PATH,
        rendered_dir=fixture.RENDERED, staging=fixture.STAGING, checkout_root=fixture.CHECKOUT,
        triggers_path=fixture.TRIGGERS_PATH, client_factory=lambda **_: cast(grafana.Client, client),
        sections=sections, now=fixture.NOW,
    )
    args = argparse.Namespace(record=False)
    return host_cli._guarded("status", run, args) if guarded else run(args)


class StatusPanels(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(command_form(False))
        os.environ.pop(report.GIDEON_PASSTHROUGH_CHILD, None)
        self.enterContext(patch.object(style, "live_run", partial(style.live_run, threaded=False, clock=lambda: 0.0)))
        self.bound = partial(menu.display_command_bound, parser=cli.build_parser())
        self.enterContext(patch.object(terminal, "fixture_bound", self.bound))

    def _plain(
        self, host: fixture.ReadOnlyHost, fake: fixture.FakeGrafana | None = None,
    ) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = _run(host, fake)
        self.assertEqual(err.getvalue(), "")
        return code, out.getvalue()

    def _draw(
        self, host: fixture.ReadOnlyHost, fake: fixture.FakeGrafana | None = None, *,
        sections: Sequence[Section] = (), width: int = 100, colour: bool = True,
    ) -> tuple[int, str]:
        out, err = terminal.FakeTerminal(), terminal.FakeTerminal(102)
        with terminal.terminal_output(out, err, width=width, colour=colour):
            code = _run(host, fake, sections=sections)
        self.assertEqual(err.getvalue(), "")
        return code, out.getvalue()

    def test_status_panels_at_each_width_and_colour(self) -> None:
        host = fixture._host(build_box=True)
        config = site.load_site_text(fixture.SITE_TEXT).config
        assert config is not None
        started = (fixture.NOW - timedelta(minutes=30)).isoformat()
        firing = fixture._alert("Fixture page", started)
        silenced = fixture._alert("Fixture page", started, state="suppressed", silenced=True)
        cases = (
            (fixture.FakeGrafana(), "√ Needs attention (0)", "none", "√", 0),
            (fixture.FakeGrafana((firing,)), "× Needs attention (1)", "× Fixture page firing 30m", "×", 1),
            (fixture.FakeGrafana((silenced,)), "√ Needs attention (0)", "· Fixture page silenced, firing 30m", "√", 0),
            (fixture.FakeGrafana(error=grafana.GrafanaError("Fixture Grafana is unavailable.")),
             "? Needs attention", "could not check — Fixture Grafana is unavailable. Fix:", "?", 2),
        )
        for fake, title, detail, symbol, expected in cases:
            plain_code, plain = self._plain(host, fake)
            self.assertEqual(plain_code, expected)
            blocks = _plain_blocks(plain)
            closing = plain.splitlines()[-1]
            commands = {
                plain[run.prefix_start:run.word_ends[count - 1]]
                for run in report.positioned_command_runs(plain) if (count := self.bound(run.words))
            }
            for width, colour in product((40, 80, 120, 220), (True, False)):
                with self.subTest(title=title, detail=detail, width=width, colour=colour):
                    code, raw = self._draw(host, fake, width=width, colour=colour)
                    self.assertEqual(code, expected)
                    screen = terminal.Screen(raw)
                    self.assertEqual(screen.partial, "")
                    panels = _panels(screen)
                    self.assertEqual(len(panels), 4)
                    titles = (title, "√ Waiting on you (0)", "At a glance", "Developer")
                    for heading, expected_title, panel in zip(_HEADINGS, titles, panels, strict=True):
                        self.assertIn(f" {expected_title} ", panel[0])
                        self.assertLessEqual(_words("\n".join(blocks[heading][1:])), _words("\n".join(_body(panel))))
                    self.assertIn(detail, " ".join(" ".join(_body(panels[0])).split()))
                    if detail == "none":
                        self.assertEqual(_body(panels[0]), _body(panels[1]))
                    version = blocks["at a glance"][1].split(": ", 1)[1]
                    self.assertIn(f"{config.hostname} · {version}", "\n".join(panels[2]))
                    tail = screen.lines[screen.lines.index(panels[-1][0]) + len(panels[-1]):]
                    self.assertEqual(" ".join(" ".join(tail).split()), f"{symbol} {closing} exit {expected}")
                    shown = terminal.strip_sgr(raw).replace("\r\x1b[K", "")
                    self.assertLessEqual(set(Counter(shown) - Counter(plain)), terminal._SAFE_CHARACTERS)
                    self.assertEqual(any(30 <= code <= 37 for code in terminal.sgr_codes(raw)), colour)
                    self.assertTrue(all(len(frame) <= min(width, 100) for frame in screen.frames))
                    for line in screen.lines:
                        if len(line) > min(width, 100):
                            self.assertTrue(line.startswith("│ ") and not line.endswith("│"), line)
                            unit = line[2:].strip().removeprefix("Runbook: ").removeprefix("Fix: ")
                            self.assertTrue(unit in plain.split() or unit in commands, line)

    def test_fact_marks_follow_each_reader_outcome(self) -> None:
        def audit(verdict: str) -> str:
            return f"backup_drill|{fixture.NOW.isoformat()}|{verdict}\n"

        sibling = stack.declared_services(fixture._host(build_box=True), fixture.CI_ROOT)
        assert not isinstance(sibling, report.Problem)
        some_running = json.dumps([{"Service": sibling[0], "State": "running"}])
        cases: tuple[tuple[str, dict[str, Any], tuple[tuple[str, str, str], ...]], ...] = (
            ("no unowned matters", {}, (("unowned matters", "", "none"),)),
            ("marked matter", {"matters_reply": (0, fixture._matter_row(), "")},
             (("unowned matters", "×", "1 — fictitious-kb"),)),
            ("held matter", {"matters_reply": (0, fixture._matter_row(held=True), "")},
             (("unowned matters", "×", "held: would otherwise be deleted"),)),
            ("matters unread", {"matters_reply": (3, "", "")},
             (("unowned matters", "×", "could not read"),)),
            ("window unread", {"window_reply": OSError("Fixture window unavailable")},
             (("maintenance window", "×", "could not read"),)),
            ("services unread", {"compose_rc": 3}, (("services", "×", "could not read"),)),
            ("service down", {}, (("services", "×", "not running:"),)),
            ("backup unread", {}, (("backup set", "×", "could not read"),)),
            ("audit unread", {"psql_rc": 3},
             (("off-box push", "×", "could not read"), ("drill", "×", "could not read"))),
            ("drill failed", {"psql_stdout": audit("failed")}, (("drill", "×", "failed,"),)),
            ("drill passed", {"psql_stdout": audit("pass")}, (("drill", "", "pass,"),)),
            ("TLS unread", {"handshake_rc": 3}, (("TLS certificate", "×", "could not read"),)),
            ("data unread", {"df_rc": 3}, (("/data", "×", "could not read"),)),
            ("room fresh", {"room_stdout": "t|0|8|9|20"}, (("search room", "", "about 0 pages"),)),
            ("room expired", {"room_stdout": "f|12|8|9|780"}, (("search room", "×", "reading expired"),)),
            ("room never read", {"room_stdout": "f||0||"}, (("search room", "×", "no reading"),)),
            ("room unreadable", {"room_stdout": ""}, (("search room", "×", "could not read"),)),
            ("eval unread", {"eval_run_rc": 3}, (("eval run", "×", "could not read"),)),
            ("eval failed", {"eval_run_stdout": fixture._newest_run(verdict="fail")}, (("eval run", "×", "fail,"),)),
            ("eval passed", {"eval_run_stdout": fixture._newest_run()}, (("eval run", "", "pass,"),)),
            ("none yet", {"set_names": (), "psql_stdout": ""},
             tuple((name, "!", "none yet") for name in ("backup set", "off-box push", "drill", "eval run"))),
            ("sibling not converged", {}, (("sibling stack", "!", "down, not converged"),)),
            ("sibling unread", {"sibling_compose_rc": 3}, (("sibling stack", "×", "could not read"),)),
            ("sibling all down", {"sibling_compose_stdout": "[]"}, (("sibling stack", "×", "down, 0"),)),
            ("sibling some up", {"sibling_compose_stdout": some_running}, (("sibling stack", "×", "not running:"),)),
            ("sibling all up", {}, (("sibling stack", "", "up,"), ("version", "", ""))),
        )
        for case, overrides, expected in cases:
            with self.subTest(case=case):
                host = fixture._host(build_box=True, **overrides)
                if case == "sibling not converged":
                    del host.files[os.fspath(Path(fixture.CI_ROOT) / "compose.yaml")]
                fail_backup = patch.object(host, "listdir", side_effect=OSError("Fixture backup unavailable"))
                with fail_backup if case == "backup unread" else nullcontext():
                    code, raw = self._draw(host, colour=False)
                self.assertEqual(code, 0)
                *_, glance, developer = _panels(terminal.Screen(raw))
                for name, mark, detail in expected:
                    panel = developer if name in ("sibling stack", "eval run") else glance
                    body = [row.strip() for row in _body(panel)]
                    prefix = f"{mark} {name}".strip()
                    row = next((row for row in body if re.match(rf"^{re.escape(prefix)} {{2,}}", row)), "")
                    self.assertTrue(row, f"Expected {prefix!r} in {body}")
                    self.assertIn(detail, row)

    def test_proposal_marks_titles_and_registry_fixes(self) -> None:
        failure = report.Problem("Fixture reader is unavailable.", "Inspect the fixture reader.")
        office = fixture.FakeSection("fixture office", "office", failure)
        product_problem = fixture.FakeSection("fixture product", "product", failure)
        owed = SectionReport("Fixture actions", (Row("fixture action", "fired", "Check the fixture."),))
        office_owed = fixture.FakeSection("fixture office queue", "office", owed)
        product_owed = fixture.FakeSection("fixture product queue", "product", owed)
        cases = (
            ((), "√ Waiting on you (0)", ("none",), ("proposals none fired",)),
            ((office, product_problem), "? Waiting on you (0)", ("× fixture office",), ("× fixture product",)),
            ((office, office_owed, product_problem, product_owed), "! Waiting on you (1)",
             ("× fixture office", "! fixture action Check the fixture."),
             ("× fixture product", "! fixture product queue fixture action — Check the fixture.")),
        )
        for sections, title, office_rows, product_rows in cases:
            with self.subTest(title=title):
                _, raw = self._draw(fixture._host(build_box=True), sections=sections)
                _, waiting, _, developer = _panels(terminal.Screen(raw))
                self.assertIn(title, waiting[0])
                for panel, expected in ((waiting, office_rows), (developer, product_rows)):
                    body = [" ".join(row.split()) for row in _body(panel)]
                    for prefix in expected:
                        self.assertTrue(any(row.startswith(prefix) for row in body), body)
                    if sections:
                        failed = next(i for i, row in enumerate(body) if row.startswith("× "))
                        self.assertTrue(body[failed].endswith(f"could not read — {failure.problem}"))
                        self.assertEqual(body[failed + 1], f"Fix: {failure.fix}")

        host = fixture._host(build_box=True)
        del host.files[os.fspath(fixture.TRIGGERS_PATH)]
        _, raw = self._draw(host)
        _, waiting, _, developer = _panels(terminal.Screen(raw))
        self.assertIn("? Waiting on you (0)", waiting[0])
        problem, fix = fixture.REGISTRY_LINE.split(" Fix: ", 1)
        for panel in (waiting, developer):
            body = _body(panel)
            failures = [i for i, row in enumerate(body) if row.startswith("× ")]
            self.assertEqual(len(failures), 1)
            i = failures[0]
            self.assertEqual(body[i], f"× {problem}")
            self.assertEqual(" ".join(row.strip() for row in body[i + 1:]), f"Fix: {fix}")

    def test_live_frame_names_each_reader_and_is_erased_before_its_panel(self) -> None:
        for build_box in (False, True):
            with self.subTest(build_box=build_box):
                self._assert_live_run(build_box)

    def _assert_live_run(self, build_box: bool) -> None:
        host, grafana_client = fixture._host(build_box=build_box), fixture.FakeGrafana()
        empty = SectionReport("Fixture read completed", ())
        office = fixture.FakeSection("fixture office", "office", empty)
        developer = fixture.FakeSection("fixture product", "product", empty)
        out, err = terminal.FakeTerminal(), terminal.FakeTerminal(102)
        headings = _HEADINGS if build_box else _HEADINGS[:-1]
        seen: list[str] = []
        started: list[str] = []
        start_stage = report.start_stage

        def start(name: str) -> None:
            started.append(name)
            start_stage(name)

        def observe[**P, T](heading: str, read: Callable[P, T]) -> Callable[P, T]:
            def reading(*args: P.args, **kwargs: P.kwargs) -> T:
                screen = terminal.Screen(out.getvalue())
                done = headings.index(heading)
                self.assertEqual(len(_panels(screen)), done)
                self.assertRegex(screen.partial, rf"\b{heading}\s+.*\b{done}/{len(headings)}\b")
                seen.append(heading)
                return read(*args, **kwargs)

            return reading

        with (
            terminal.terminal_output(out, err),
            patch.object(report, "start_stage", side_effect=start),
            patch.object(grafana_client, "get_alerts", side_effect=observe(_HEADINGS[0], grafana_client.get_alerts)),
            patch.object(office, "render", side_effect=observe(_HEADINGS[1], office.render)),
            patch.object(host, "listdir", side_effect=observe(_HEADINGS[2], host.listdir)),
            patch.object(
                triggers, "load_trigger_registry", side_effect=observe(_HEADINGS[1], triggers.load_trigger_registry),
            ),
            patch.object(developer, "render", side_effect=observe(_HEADINGS[3], developer.render)),
        ):
            self.assertEqual(_run(host, grafana_client, sections=(office, developer)), 0)
        # A second start would set the block's clock back to zero.
        self.assertEqual(started, list(headings))
        self.assertEqual(seen, sorted((*headings, _HEADINGS[1]), key=headings.index))
        self.assertEqual(err.getvalue(), "")
        for index, write in enumerate(out.writes):
            if "┌" in write:
                self.assertEqual(terminal.Screen("".join(out.writes[:index])).partial, "")
        self.assertEqual(len(_panels(terminal.Screen(out.getvalue()))), len(headings))

    def test_reader_exception_and_interrupt_clear_live_frame_and_keep_output(self) -> None:
        host = fixture._host(build_box=True, eval_run_stdout=fixture._newest_run())
        baseline = _panels(terminal.Screen(self._draw(host)[1]))
        finished = [line for panel in baseline[:3] for line in panel]
        pipe = self._plain(host)[1].splitlines()
        pipe_prefix = pipe[:pipe.index("proposals: none fired")]
        for styled, error_type in product((False, True), (RuntimeError, KeyboardInterrupt)):
            with self.subTest(styled=styled, error=error_type.__name__):
                error = error_type("Fixture product reader stopped")
                section = fixture.FakeSection("fixture product", "product", SectionReport("unused", ()))
                out, err = terminal.FakeTerminal(), terminal.FakeTerminal(102)
                output = terminal.terminal_output(out, err) if styled else redirect_stdout(out)

                def stop_reader(_context: object, *, stdout: terminal.FakeTerminal = out,
                                live: bool = styled, failure: BaseException = error) -> None:
                    if not live:
                        self.assertEqual(stdout.getvalue().splitlines(), pipe_prefix)
                    raise failure

                with (
                    output, nullcontext() if styled else redirect_stderr(err),
                    patch.object(section, "render", side_effect=stop_reader),
                ):
                    if isinstance(error, KeyboardInterrupt):
                        with self.assertRaisesRegex(KeyboardInterrupt, str(error)):
                            _run(host, sections=(section,), guarded=True)
                    else:
                        self.assertEqual(_run(host, sections=(section,), guarded=True), 1)
                screen = terminal.Screen(out.getvalue())
                self.assertEqual(screen.lines, finished if styled else pipe_prefix)
                self.assertEqual(screen.partial, "")
                if styled:
                    self.assertRegex(screen.frames[-1], r"\bdeveloper\s+.*\b3/4\b")
                refusal = err.getvalue()
                if isinstance(error, KeyboardInterrupt):
                    self.assertEqual(refusal, "")
                else:
                    expected = report.refusal(
                        "status", f"internal error: RuntimeError: {error}",
                        "Report this with the command's transcript, then retry.",
                    )
                    shown = terminal.drawn_output(expected, 100, bound=self.bound) if styled else expected + "\n"
                    self.assertEqual(refusal, shown)

    def test_child_has_panels_and_refusals_have_no_live_frame_or_panel(self) -> None:
        with patch.dict(os.environ, {report.GIDEON_PASSTHROUGH_CHILD: "1"}):
            code, raw = self._draw(fixture._host(build_box=True))
        screen = terminal.Screen(raw)
        self.assertEqual((code, len(_panels(screen)), screen.frames, screen.partial), (0, 4, [], ""))

        for invalid_site in (False, True):
            with self.subTest(invalid_site=invalid_site):
                host = fixture._host(euid=0 if invalid_site else 1000)
                host.files[os.fspath(fixture.BAD_SITE_PATH)] = "hostname: []\n"
                out, err = terminal.FakeTerminal(), terminal.FakeTerminal(102)
                with terminal.terminal_output(out, err):
                    self.assertEqual(_run(host, invalid_site=invalid_site), 2)
                self.assertEqual(out.getvalue(), "")
                refusal = terminal.Screen(err.getvalue())
                self.assertEqual((refusal.frames, _panels(refusal), refusal.partial), ([], [], ""))
                joined = " ".join(" ".join(refusal.lines).split())
                self.assertIn("gideon status", joined)
                self.assertIn("Correct the site file" if invalid_site else "root privileges are required", joined)
                self.assertIn("Fix:", joined)

    def test_panel_fallbacks_preserve_plain_lines_and_keep_other_panels(self) -> None:
        cases = (
            ("narrow window", 19, _HEADINGS),
            ("drawing fault", 100, ("waiting on you",)),
            ("long hostname", 40, ("at a glance",)),
            ("control character", 100, ("needs attention",)),
        )
        for case, width, fallback in cases:
            with self.subTest(case=case):
                host = fixture._host(build_box=True)
                if case == "long hostname":
                    config = site.load_site_text(fixture.SITE_TEXT).config
                    assert config is not None
                    host.files[os.fspath(fixture.SITE_PATH)] = fixture.SITE_TEXT.replace(
                        config.hostname, "fixture-status-host-with-a-very-long-name.example.org",
                    )
                summary = "Fixture summary\x07 with a bell" if case == "control character" else "Fixture summary"
                fake = fixture.FakeGrafana((fixture._alert("Fixture page", fixture.NOW.isoformat(), summary=summary),))
                expected, plain = self._plain(host, fake)
                with _panel_fault("Waiting on you") if case == "drawing fault" else nullcontext():
                    code, raw = self._draw(host, fake, width=width)
                self.assertEqual(code, expected)
                screen = terminal.Screen(raw)
                panels = _panels(screen)
                self.assertEqual(len(panels), len(_HEADINGS) - len(fallback))
                blocks = _plain_blocks(plain)
                for heading, title in zip(_HEADINGS, _TITLES, strict=True):
                    if heading in fallback:
                        start = screen.lines.index(heading)
                        self.assertEqual(screen.lines[start:start + len(blocks[heading])], blocks[heading])
                    else:
                        self.assertTrue(any(f" {title} " in panel[0] for panel in panels))

    def test_hostname_line_break_and_control_character_never_split_the_edge(self) -> None:
        config = site.load_site_text(fixture.SITE_TEXT).config
        assert config is not None
        for suffix, drawn in (("\n", True), ("\x07", False)):
            with self.subTest(suffix=suffix):
                changed = replace(config, hostname=config.hostname + suffix)
                loaded = site.SiteLoadResult(config=changed)
                with patch.object(site, "load_site", return_value=loaded):
                    _, raw = self._draw(fixture._host())
                screen = terminal.Screen(raw)
                titles = [panel[0] for panel in _panels(screen)]
                self.assertEqual(any(" At a glance " in title and title.endswith("┐") for title in titles), drawn)
                self.assertEqual("at a glance" in screen.lines, not drawn)

    def test_stage_shaped_summary_stays_whole_inside_panel_and_in_fallback(self) -> None:
        summary = "Fixture check: ok — all well"
        fake = fixture.FakeGrafana((fixture._alert("Fixture page", fixture.NOW.isoformat(), summary=summary),))
        host = fixture._host()
        _, raw = self._draw(host, fake, colour=False)
        self.assertIn(summary, [line.strip() for line in _body(_panels(terminal.Screen(raw))[0])])

        with _panel_fault("Needs attention"):
            _, raw = self._draw(host, fake, colour=False)
        screen = terminal.Screen(raw)
        self.assertEqual(len(_panels(screen)), 2)
        plain = _plain_blocks(self._plain(host, fake)[1])["needs attention"]
        self.assertEqual(screen.lines[:len(plain)], plain)

    def test_pipe_prints_attention_heading_before_a_failed_page_read(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        fake = fixture.FakeGrafana(error=RuntimeError("Fixture pages read failed"))
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(_run(fixture._host(), fake, guarded=True), 1)
        self.assertEqual(out.getvalue(), "needs attention\n")
        self.assertIn("internal error: RuntimeError: Fixture pages read failed", err.getvalue())

    def test_firing_text_matches_the_last_parentheses_of_the_plain_page(self) -> None:
        started = (fixture.NOW - timedelta(minutes=30)).isoformat()
        for stamp, state in ((started, "active"), (started, "suppressed"), ("", "active")):
            with self.subTest(stamp=stamp, state=state):
                page, = attention.pages((fixture._alert("Fixture page (example)", stamp, state=state),))
                plain = attention.page_line(page, fixture.NOW, fixture.CHECKOUT)
                self.assertEqual(attention.firing_text(page, fixture.NOW), plain.rsplit("(", 1)[1][:-1])
