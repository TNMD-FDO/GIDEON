"""Print the box status report or record its firing page count."""

import argparse
import os
import sys
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Final

from gideon.host import backupset, grafana, nogpu, owui, report, site, style, tree
from gideon.host.render.ci import CI_ROOT
from gideon.host.report import Problem, one_line, refusal
from gideon.host.sysio import Host, PathLike, RealHost
from gideon.improvement import (
    candidatesfile,
    proposals,
    triggers,
)
from gideon.improvement import sections as improvement_sections
from gideon.improvement.sections.review import REVIEW_SECTION
from gideon.status import attention, developer, fired, glance, panels, record

_RENDERED_DIR: Final[Path] = Path("/etc/gideon/rendered")
_STAGING: Final[str] = backupset.STAGING
_HEADERS: Final[tuple[str, str, str, str]] = (
    "needs attention",
    "waiting on you",
    "at a glance",
    "developer",
)
_CLEAR_LINE: Final[str] = "status: nothing needs attention"
_ATTENTION_LINE: Final[str] = "status: {count} need attention"
_UNKNOWN_LINE: Final[str] = "status: could not check"
_REGISTRY_PROBLEM: Final[str] = "trigger registry could not be loaded"
# The review queue's counts belong to proposals, so status never reads the queue or prints its refusals.
_EXCLUDED_SECTIONS: Final[tuple[improvement_sections.Section, ...]] = (REVIEW_SECTION,)


def _print_block[T](
    heading: str,
    groups: Iterable[Iterable[T]],
    plain_line: Callable[[T], str],
    draw: Callable[[tuple[T, ...], int, bool, style.CommandBound], str],
) -> None:
    readings = chain.from_iterable(groups)
    if style.styled_stdout() is None:
        print(heading)
        for reading in readings:
            print(one_line(plain_line(reading)))
        return

    collected = tuple(readings)
    plain = (heading, *(one_line(plain_line(reading)) for reading in collected))
    style.draw_block(plain, lambda width, colour, bound: draw(collected, width, colour, bound))


def _problem_line(problem: Problem) -> str:
    return f"{attention.problem_text(problem)} {report.FIX_LABEL} {problem.fix}"


def _reading_line(reading: glance.Fact | fired.Line | Problem) -> str:
    if isinstance(reading, Problem):
        return _problem_line(reading)
    if isinstance(reading, glance.Fact):
        return glance.fact_line(reading)
    return reading.plain


def _status_context(
    host: candidatesfile.CandidatesHost,
    *,
    checkout_root: Path,
    rendered_dir: Path,
    triggers_path: PathLike | None,
    site_path: PathLike,
    candidates_path: PathLike,
    owui_client_factory: Callable[..., owui.Client] | None,
    now: Callable[[], float],
    build_box: bool,
) -> improvement_sections.Context | Problem:
    registry_path = (
        checkout_root / "config/triggers.yaml"
        if triggers_path is None
        else triggers_path
    )
    loaded = triggers.load_trigger_registry(registry_path, host=host)
    if loaded.errors or loaded.registry is None:
        return Problem(_REGISTRY_PROBLEM, triggers.REGISTRY_FIX)

    return proposals.report_context(
        host,
        checkout_root=checkout_root,
        rendered_dir=rendered_dir,
        registry=loaded.registry,
        build_box=build_box,
        site_path=site_path,
        candidates_path=candidates_path,
        client_factory=owui_client_factory,
        now=now,
    )


def _site_config(host: Host, path: PathLike, command: str) -> site.SiteConfig | Problem:
    loaded = site.load_site(Path(path), host=host)
    if loaded.errors or loaded.config is None:
        problem = site.render_errors(loaded.errors) or "site file could not be loaded."
        return Problem(problem, f"Correct the site file, then run {report.command(command)}.")
    return loaded.config


def _record_count(
    host: Host, site_path: PathLike, client_factory: Callable[..., grafana.Client] | None, now: datetime,
) -> int:
    try:
        config = _site_config(host, site_path, "status --record")
        if isinstance(config, Problem):
            # The loader's errors can quote the file's values, and this run's stderr is journalled every minute.
            config = Problem("site file could not be loaded.", f"Run {report.command('status')} to read its errors.")
        result = (
            config if isinstance(config, Problem)
            else attention.attention_result(host, config.hostname, client_factory=client_factory)
        )
    except Exception:  # noqa: BLE001  # a failed read must replace the previous count
        result = Problem("page read failed.", f"Run {report.command('status')} to check the box.")

    try:
        record.write(host, record.metrics(result, now))
    except OSError:
        print(refusal(
            "status --record", f"could not write {record.DIRECTORY / record.FILE_NAME}.",
            f"Check space and permissions in /run, then retry {report.command('status --record')}.",
        ), file=sys.stderr)
        return 1
    if isinstance(result, Problem):
        print(one_line(_problem_line(result)), file=sys.stderr)
        return 2
    return 0


def run_status(
    args: argparse.Namespace,
    *,
    host: candidatesfile.CandidatesHost | None = None,
    site_path: PathLike = attention.SITE_PATH,
    candidates_path: PathLike = candidatesfile.CANDIDATES_PATH,
    rendered_dir: PathLike = _RENDERED_DIR,
    ci_root: PathLike = CI_ROOT,
    staging: PathLike = _STAGING,
    checkout_root: PathLike | None = None,
    triggers_path: PathLike | None = None,
    client_factory: Callable[..., grafana.Client] | None = None,
    owui_client_factory: Callable[..., owui.Client] | None = None,
    sections: Sequence[improvement_sections.Section] | None = None,
    now: datetime | None = None,
) -> int:
    """Report box status or publish the page read alone."""

    io = RealHost() if host is None else host
    path = "status --record" if args.record else "status"
    if io.geteuid() != 0:
        print(refusal(path, "root privileges are required.", report.root_fix(path)), file=sys.stderr)
        return 2

    if args.record:
        return _record_count(io, site_path, client_factory, datetime.now(UTC) if now is None else now)

    config = _site_config(io, site_path, path)
    if isinstance(config, Problem):
        print(refusal(path, config.problem, config.fix), file=sys.stderr)
        return 2
    rendered = Path(rendered_dir)
    checkout = tree.tree_root() if checkout_root is None else Path(checkout_root)
    current = datetime.now(UTC) if now is None else now

    build_box = nogpu.is_build_box(io)
    firing: int | None = None

    def attention_groups() -> Iterator[tuple[attention.Page | Problem | None, ...]]:
        nonlocal firing
        result = attention.attention_result(io, config.hostname, client_factory=client_factory)
        if isinstance(result, Problem):
            yield (result,)
        else:
            firing = attention.firing_count(result)
            yield result or (None,)

    def attention_line(reading: attention.Page | Problem | None) -> str:
        if isinstance(reading, Problem):
            return _problem_line(reading)
        return "none" if reading is None else attention.page_line(reading, current, checkout)

    with style.live_run(
        "status", stages=_HEADERS if build_box else _HEADERS[:-1],
        enabled=report.GIDEON_PASSTHROUGH_CHILD not in os.environ,
    ):
        report.start_stage(_HEADERS[0])
        _print_block(
            _HEADERS[0], attention_groups(), attention_line,
            lambda readings, width, colour, bound: panels.needs_attention(
                readings, width, colour, bound, firing=firing or 0, now=current, root=checkout,
            ),
        )

        # The registry read belongs to this block, though a pipe prints the heading after it.
        report.start_stage(_HEADERS[1])
        registered = (
            tuple(section for section in proposals.SECTIONS if section not in _EXCLUDED_SECTIONS)
            if sections is None else tuple(sections)
        )
        context = _status_context(
            io,
            checkout_root=checkout,
            rendered_dir=rendered,
            triggers_path=triggers_path,
            site_path=site_path,
            candidates_path=candidates_path,
            owui_client_factory=owui_client_factory,
            now=lambda: current.timestamp(),
            build_box=build_box,
        )

        def waiting_groups() -> Iterator[tuple[fired.Line | Problem, ...]]:
            if isinstance(context, Problem):
                yield (context,)
                return
            yield fired.lines(
                context,
                registered,
                scope="office",
                failure="{section}: {problem} Fix: {fix}",
                row="{name}: {detail}",
                empty="none",
            )

        _print_block(_HEADERS[1], waiting_groups(), _reading_line, panels.waiting_on_you)

        def glance_groups() -> Iterator[tuple[glance.Fact, ...]]:
            yield (
                glance.version_fact(),
                glance.window_fact(io, rendered, config.office.timezone, current),
                glance.services_fact(io, rendered),
                glance.backup_set_fact(io, staging, current),
                *glance.record_facts(io, rendered, current),
                glance.tls_fact(io, config.hostname, current),
                glance.data_fact(io),
                glance.search_room_fact(io, rendered),
                glance.unowned_matters_fact(io, rendered, config.office.timezone, current),
            )

        report.start_stage(_HEADERS[2])
        _print_block(
            _HEADERS[2], glance_groups(), glance.fact_line, partial(panels.at_a_glance, hostname=config.hostname),
        )

        if build_box:
            def developer_groups() -> Iterator[tuple[glance.Fact | fired.Line | Problem, ...]]:
                yield (developer.sibling_fact(io, ci_root),)
                yield (developer.eval_run_fact(io, rendered, current),)
                yield (context,) if isinstance(context, Problem) else developer.proposal_lines(context, registered)

            report.start_stage(_HEADERS[3])
            _print_block(_HEADERS[3], developer_groups(), _reading_line, panels.developer)

        if firing is None:
            closing, exit_code = _UNKNOWN_LINE, 2
        elif firing:
            closing, exit_code = _ATTENTION_LINE.format(count=firing), 1
        else:
            closing, exit_code = _CLEAR_LINE, 0
        panels.closing_line(closing, exit_code)
        return exit_code
