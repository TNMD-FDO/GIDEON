"""The turn harness's browser form for a session driving the CI sibling."""

import argparse
import shlex
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from gideon import guardrail
from gideon.evaluation.turns import browser, cases, chromium, run, seat
from gideon.host import owui
from gideon.host.render.ci import CI_BASE_URL, CI_ROOT, CI_STACK
from gideon.host.report import Problem, StageResult, print_stage
from gideon.host.sysio import LockingHost, RealHost
from tools.turns import cli

_SEARCH_PROBLEM = "the CI sibling has no web search"
_SEARCH_FIX = (
    "Run with --stack production or use --case to select cases without search, then retry."
)

type LoopbackFactory = Callable[
    [str, chromium.RequestLog], tuple[browser.Page, Callable[[], None], Callable[[], tuple[bool, bool]]]
]


def _refuse(row: str, issue: Problem) -> int:
    print_stage(StageResult(row, False, issue.problem, issue.fix))
    return 1


def _flag_problem(options: argparse.Namespace) -> Problem | None:
    if options.unfiltered and (refused := cli._unfiltered_refusal(options, options.out)):
        return Problem(refused.detail, refused.fix)
    if options.out is None:
        return Problem("--out is required with --browser", cli._BROWSER_OUT_FIX)
    if options.stream:
        return Problem("--stream is not available with --browser", cli._BROWSER_STREAM_FIX)
    if options.concurrent > 1:
        # Production's fix points at --beside, which needs the engine lock this form never takes.
        return Problem("--concurrent is not available with --browser", "Drop --concurrent or set it to 1, then retry.")
    if options.trust_ca:
        return Problem("--trust-ca is unavailable on loopback HTTP", "Drop --trust-ca and retry.")
    if options.beside:
        return Problem("--beside requires an engine lock", "Drop --beside and retry.")
    return None


def _selection(options: argparse.Namespace) -> cases.CaseSet | Problem:
    loaded = cases.load_cases(options.cases)
    if isinstance(loaded, Problem):
        return loaded
    if options.case:
        loaded = cases.select_cases(loaded, options.case)
        if isinstance(loaded, Problem):
            return loaded
    if loaded.searched:
        return Problem(_SEARCH_PROBLEM, _SEARCH_FIX)
    if refused := cli._case_mode_refusal(options, loaded.cases):
        return Problem(refused.detail, refused.fix)
    return loaded


def main(
    options: argparse.Namespace,
    *,
    host: LockingHost | None,
    page_factory: cli.PageFactory | None,
    client_factory: Callable[..., owui.Client] | None,
    checkout: Path | None,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    now: Callable[[], datetime] | None,
    raise_signal: Callable[[int], None],
) -> int:
    """Prepare a caller-owned sibling seat and verify the worktree after the run."""

    io = host if host is not None else RealHost()
    if io.geteuid() == 0:
        return _refuse("preconditions", Problem(
            "The sibling seat refuses root", "Run the command as the session's own account.",
        ))
    if issue := _flag_problem(options):
        return _refuse("preconditions", issue)
    output = options.out.resolve()
    if (code := cli._out_refusal(io, output)) is not None:
        return code

    paths = seat.footprint(Path.home())
    secret = seat.password(cast(seat.SeatHost, io), paths)
    if isinstance(secret, Problem):
        return _refuse("preconditions", secret)
    if issue := seat.browser_problem(io, paths):
        return _refuse("preconditions", issue)
    loaded = _selection(options)
    if isinstance(loaded, Problem):
        return _refuse("preconditions", loaded)
    turns = len(loaded.cases) * options.repeat
    calls = turns * run.BROWSER_ENGINE_CALLS_PER_TURN
    call_detail = f"{calls} engine calls ({run.BROWSER_ENGINE_CALLS_PER_TURN} per browser turn)"
    window = f"no office clock read; any-hour allowance: {run.SMOKE_TURNS} engine calls"
    if options.force and calls > run.SMOKE_TURNS:
        window += "; allowance overridden by --force"
    detail = (
        f"stack: {CI_STACK}; loaded {loaded.origin}; {turns} turns; {call_detail}; "
        f"{window}; engine lock not taken"
    )
    if calls > run.SMOKE_TURNS and not options.force:
        return _refuse("preconditions", Problem(
            detail, "Select fewer cases or repeats, or pass --force for a deliberate larger run.",
        ))
    if not options.dry_run:
        # Made before the seat is set, so an unwritable --out refuses with nothing reset or launched.
        try:
            io.mkdir(output, mode=0o700, parents=True, exist_ok=True)
        except OSError:
            return _refuse("preconditions", Problem(
                f"--out {output} could not be created", "Choose an --out under a directory you can write, then retry.",
            ))
    print_stage(StageResult("preconditions", True, detail, ""))
    if options.dry_run:
        print("Turn harness dry run:")
        print(f"cases: {loaded.origin}")
        print(f"turns: {turns} ({options.repeat} × {len(loaded.cases)})")
        print(f"engine calls: {calls} ({run.BROWSER_ENGINE_CALLS_PER_TURN} per browser turn)")
        print(f"window: {window}")
        print("engine lock: not taken")
        print(f"model: {cli.GENERAL_MODEL_ID}")
        print(f"output directory: {output}")
        print("mode: browser")
        print(f"harness home: {paths.password.parent}")
        print(f"password file: {paths.password}")
        print(f"browsers directory: {paths.browsers}")
        print(f"browser home: {paths.home}")
        print(f"playwright: {chromium.PLAYWRIGHT_VERSION}")
        return 0

    worktree = checkout or Path(__file__).resolve().parents[2]
    initial = seat.set_seat(io, worktree, secret)
    if isinstance(initial, Problem):
        return _refuse("seat", initial)
    print_stage(StageResult("seat", True, f"{initial.tree}; {initial.account} {initial.group}; ignored lines {initial.ignored}", ""))

    log = chromium.RequestLog(monotonic)
    page: browser.Page
    try:
        if page_factory is None:
            page, close, cookie = chromium.launch_loopback(
                CI_BASE_URL, browsers_dir=paths.browsers, browser_home=paths.home, request_log=log,
                page_timeout=chromium.PAGE_TIMEOUT_SECONDS,
            )
        else:
            # The sibling factory's third result reads the cookie flags; the row detail is fixed here.
            page, close, cookie = cast(LoopbackFactory, page_factory)(CI_BASE_URL, log)
    except Exception as exc:  # noqa: BLE001 - the driver can quote environment values.
        return _refuse("browser", Problem(
            f"the sibling browser could not be launched: {type(exc).__name__}",
            f"Check the headless shell under {paths.browsers} with ldd, then retry.",
        ))
    setup = run.BrowserSetup(
        page=page, close=close, settle=close,
        detail=f"playwright {chromium.PLAYWRIGHT_VERSION}; chromium headless shell under {paths.browsers}; {CI_BASE_URL}",
        hostname=urlsplit(CI_BASE_URL).netloc, account=seat.NAME, request_log=log,
        page_timeout=chromium.PAGE_TIMEOUT_SECONDS, seat=run.SeatAccess(seat.EMAIL, cookie),
        footprint={"harness_home": paths.password.parent, "browsers_dir": paths.browsers, "browser_home": paths.home},
    )
    spec = run.RunSpec(
        cases=options.cases, repeat=options.repeat, stream=False, out=output, force=options.force,
        dry_run=False, sentinel=run.new_sentinel(), browser=True, stack=CI_STACK,
        case_ids=tuple(case.id for case in loaded.cases) if options.case else (),
    )
    # resolve_stack selects a secrets directory process-wide. Only its turns_dir is needed for fixes.
    code = run.run(
        spec, cases=loaded.cases, password=secret.value, guardrail=guardrail,
        client_factory=client_factory or owui.loopback_client_factory(CI_BASE_URL),
        now=now or cli._utc_now, monotonic=monotonic, sleep=sleep, host=io,
        origin=loaded.origin, family=loaded.family, window=window, browser_setup=setup,
        rendered_dir=Path(CI_ROOT), raise_signal=raise_signal,
    )
    final = seat.read_mount(io, worktree)
    if isinstance(final, Problem):
        return _refuse("mount", final)
    if final.tree != initial.tree:
        return _refuse("mount", Problem(
            "The sibling tree changed during the run",
            f"Run sudo {seat.UP_WRAPPER} --worktree {shlex.quote(str(worktree))} and retry.",
        ))
    print_stage(StageResult("mount", True, f"{final.tree}; {final.account}", ""))
    return code
