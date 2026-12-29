"""CLI surface and preconditions for the turn harness."""

import argparse
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from gideon import guardrail
from gideon.evaluation import stacks, window
from gideon.evaluation.turns import (
    access,
    browser,
    browserseat,
    cases,
    chromium,
    imageframes,
)
from gideon.evaluation.turns.run import (
    BROWSER_ENGINE_CALLS_PER_TURN,
    FRONTEND_SESSIONS_CEILING,
    LEGAL_ENGINE_CALLS_PER_TURN,
    SEARCH_ADDED_ENGINE_CALLS,
    SIGNIN_WINDOW_SECONDS,
    SMOKE_TURNS,
    TURN_TIMEOUT_SECONDS,
    BrowserSetup,
    RunSpec,
    new_sentinel,
    run,
    signin_batches,
)
from gideon.host import backuplock, models, nogpu, owui, report, site
from gideon.host.engine import CONCURRENT_SESSIONS_CEILING
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK, STACKS
from gideon.host.render.owui import GENERAL_MODEL_ID, LEGAL_PIPE_ID
from gideon.host.report import Problem, StageResult, print_stage
from gideon.host.sysio import Host, LockingHost, PathLike, RealHost
from tools.ownership import restore_ownership, sudo_ids

DEFAULT_SITE_PATH: Final[Path] = Path("/etc/gideon/site.yaml")
_RENDERED_DIR: Final[str] = "/etc/gideon/rendered"
_SITE_FIX: Final[str] = "Correct /etc/gideon/site.yaml, then retry."
_ROOT_FIX: Final[str] = "Run sudo python3 -m tools.turns <cases>, then retry."
_BROWSER_ROOT_FIX: Final[str] = (
    "Run sudo .venv/bin/python -m tools.turns --browser <cases>, then retry."
)
_MODELS_FIX: Final[str] = (
    "Correct models.lock so the site's hardware_profile names a profile with a generator pin, then retry."
)
_OUT_FIX: Final[str] = "Name a new or empty directory for the run's transcripts."
_BROWSER_OUT_FIX: Final[str] = "Pass --out <dir> when using --browser, then retry."
_BROWSER_ANSWERS_FIX: Final[str] = "Drop --browser to print answers, then retry."
_BROWSER_STREAM_FIX: Final[str] = "Browser mode captures the live screen; drop --stream, then retry."
_BROWSER_CONCURRENT_FIX: Final[str] = (
    "Run the API mode with --concurrent, and one --browser case with --beside for the "
    "screen under load, then retry."
)
_SERVICE_CONCURRENT_FIX: Final[str] = (
    f"Run with --concurrent {CONCURRENT_SESSIONS_CEILING} or below with --service, "
    f"or --concurrent {FRONTEND_SESSIONS_CEILING} or below without --service, then retry."
)
_FRONTEND_CONCURRENT_FIX: Final[str] = (
    f"Run with --concurrent {FRONTEND_SESSIONS_CEILING} or below, then retry."
)
_UNFILTERED_BROWSER_FIX: Final[str] = (
    "Drop --browser when using --unfiltered, then retry."
)
_UNFILTERED_STREAM_FIX: Final[str] = "Drop --stream when using --unfiltered, then retry."
_UNFILTERED_CONCURRENT_FIX: Final[str] = (
    "Drop --concurrent or set it to 1 when using --unfiltered, then retry."
)
_UNFILTERED_OUT_FIX: Final[str] = "Pass --out <dir> or --answers when using --unfiltered, then retry."
_UNFILTERED_SEARCH_FIX: Final[str] = (
    "Select the file's other cases with --case, then retry."
)
_SERVICE_BROWSER_FIX: Final[str] = (
    "Drop --browser when using --service, then retry."
)
_SERVICE_TRUST_FIX: Final[str] = (
    "Drop --trust-ca when using --service, then retry."
)
_SERVICE_UNFILTERED_FIX: Final[str] = (
    "Drop --unfiltered when using --service, then retry."
)
_SERVICE_NO_INSTRUCTION_FIX: Final[str] = (
    "Drop --no-instruction when using --service, then retry."
)
_NO_INSTRUCTION_FIX: Final[str] = (
    "Pass --unfiltered with --no-instruction, then retry."
)
_DIRECT_SEARCH_FIX: Final[str] = (
    "Select cases without search, then retry."
)
_LEGAL_SEARCH_FIX: Final[str] = (
    "Select cases without search or use --model general, then retry."
)
_DIRECT_SOURCES_FIX: Final[str] = (
    "Select cases without a sources expectation, then retry."
)
_GPU_MODE_FIX: Final[str] = (
    f"Remove {nogpu.NO_GPU_PATH} on a GPU host, then retry."
)
_CI_RENDERED_FIX: Final[str] = (
    "Run sudo python3 -m tools.cistack up, then retry."
)
_BROWSER_ONLY_FIX: Final[str] = "Pass --browser with this flag, then retry."
_CI_UNFILTERED_FIX: Final[str] = "Use --stack production without --unfiltered, then retry."
# The directory account is a person-shaped users-group seat, not a product secret.
TEST_ACCOUNT: Final[str] = "gideon-test-user"

# The browser mode's launcher seam: the hostname and the request log in, the
# page, its teardown, and the browser row's detail out.
type PageFactory = Callable[
    [str, chromium.RequestLog], tuple[browser.Page, Callable[[], None], str]
]


def _rendered_fix() -> str:
    return f"Run {report.command('render')}, then retry."


def _positive(value: str, name: str = "repeat") -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{name} must be positive") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError(f"{name} must be positive")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m tools.turns")
    parser.add_argument("cases", type=Path, help="a cases or seed file, or - for standard input")
    parser.add_argument("--repeat", type=_positive, default=1, metavar="N")
    parser.add_argument(
        "--concurrent",
        type=lambda value: _positive(value, "concurrent"),
        default=1,
        metavar="N",
    )
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--images", action="store_true")
    parser.add_argument("--trust-ca", action="store_true")
    parser.add_argument("--out", type=Path, metavar="DIR")
    parser.add_argument("--answers", action="store_true", help="print each turn's answer after its case row")
    parser.add_argument("--case", action="append", default=[], metavar="ID")
    parser.add_argument("--unfiltered", action="store_true")
    parser.add_argument("--service", action="store_true")
    parser.add_argument(
        "--model", choices=("general", "legal"), default="general",
        help="chat to address (default: general)",
    )
    parser.add_argument("--no-instruction", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--beside", action="store_true", help="run beside the engine lock's holder, naming it"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--stack", choices=STACKS, default=PRODUCTION_STACK)
    return parser


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _out_refusal(io: Host, output: Path) -> int | None:
    if not io.exists(output):
        return None
    try:
        occupied = bool(io.listdir(output))
    except OSError as exc:
        print(
            f"tools.turns: --out {output} is not a usable directory ({exc}). "
            f"Fix: {_OUT_FIX}",
            file=sys.stderr,
        )
        return 1
    if occupied:
        print(
            f"tools.turns: --out {output} exists and is not empty. Fix: {_OUT_FIX}",
            file=sys.stderr,
        )
        return 1
    return None


def _unfiltered_refusal(
    options: argparse.Namespace, output: Path | None
) -> StageResult | None:
    """The first incompatible flag or the absence of an output for the answer."""

    conflicts = (
        (options.browser, "--browser", _UNFILTERED_BROWSER_FIX),
        (options.stream, "--stream", _UNFILTERED_STREAM_FIX),
        (options.concurrent > 1, "--concurrent above 1", _UNFILTERED_CONCURRENT_FIX),
    )
    for present, flag, fix in conflicts:
        if present:
            return StageResult(
                "preconditions", False, f"--unfiltered is not available with {flag}", fix
            )
    if output is None and not options.answers:
        return StageResult(
            "preconditions", False, "--out or --answers is required with --unfiltered", _UNFILTERED_OUT_FIX
        )
    return None


def _service_refusal(options: argparse.Namespace) -> StageResult | None:
    """Refuse service-only conflicts before reading host state or case files."""

    if options.service:
        conflicts = (
            (options.browser, "--browser", _SERVICE_BROWSER_FIX),
            (options.trust_ca, "--trust-ca", _SERVICE_TRUST_FIX),
            (options.unfiltered, "--unfiltered", _SERVICE_UNFILTERED_FIX),
            (options.no_instruction, "--no-instruction", _SERVICE_NO_INSTRUCTION_FIX),
        )
        for present, flag, fix in conflicts:
            if present:
                return StageResult(
                    "preconditions", False, f"--service is not available with {flag}", fix
                )
        return None
    if options.no_instruction and not options.unfiltered:
        return StageResult(
            "preconditions",
            False,
            "--no-instruction requires --unfiltered",
            _NO_INSTRUCTION_FIX,
        )
    return None


def _model_refusal(options: argparse.Namespace) -> StageResult | None:
    """Refuse modes incompatible with Legal before reading host state."""

    if options.model != "legal":
        return None
    for present, flag in (
        (options.unfiltered, "--unfiltered"),
        (options.browser, "--browser"),
        (options.stream, "--stream"),
    ):
        if present:
            if flag == "--stream" and options.service:
                return StageResult(
                    "preconditions", False, "the Legal service turn already streams",
                    "Drop --stream, then retry.",
                )
            return StageResult(
                "preconditions",
                False,
                f"--model legal is not available with {flag}",
                f"Drop --model legal or {flag}, then retry.",
            )
    return None


def _case_mode_refusal(options: argparse.Namespace, selected: Sequence[cases.Case]) -> StageResult | None:
    """Refuse the first selected case whose inputs the run's mode cannot take."""

    for case in selected:
        if case.follows or case.regenerates:
            relation = "follows" if case.follows else "regenerates"
            for present, flag in (
                (options.service, "--service"), (options.unfiltered, "--unfiltered"),
                (options.browser, "--browser"), (options.stream, "--stream"),
                (options.concurrent > 1, "--concurrent above 1"),
            ):
                if present:
                    return StageResult(
                        "preconditions", False, f"case {case.id!r} carries {relation}, which is unavailable with {flag}",
                        f"Run in the managed API mode with one session and without --stream, or select cases without {relation}, then retry.",
                    )
        if not (options.service and options.model == "legal"):
            for key, present in (("overrides", case.overrides is not None), ("stop_after", case.stop_after is not None)):
                if present:
                    return StageResult(
                        "preconditions", False, f"case {case.id!r} requires --service --model legal for {key}",
                        "Run with --service --model legal or select cases without this field, then retry.",
                    )
    return None


def _lock_command(options: argparse.Namespace) -> str:
    """Name the run's mode, sessions, stack, and Legal selection in the engine lock."""

    words = ["tools.turns"]
    for present, flag in (
        (options.browser, "--browser"),
        (options.service, "--service"),
        (options.unfiltered, "--unfiltered"),
    ):
        if present:
            words.append(flag)
    if options.concurrent > 1:
        words.extend(("--concurrent", str(options.concurrent)))
    if options.stack == CI_STACK:
        words.extend(("--stack", CI_STACK))
    if options.model == "legal":
        words.extend(("--model", "legal"))
    return " ".join(words)


def main(
    argv: Sequence[str] | None = None,
    *,
    host: LockingHost | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    page_factory: PageFactory | None = None,
    now: Callable[[], datetime] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    checkout: Path | None = None,
    site_path: PathLike = DEFAULT_SITE_PATH,
    raise_signal: Callable[[int], None] = signal.raise_signal,
) -> int:
    """Parse the command, judge the preconditions as one row, then run the cases."""

    options = _parser().parse_args(argv)
    if options.images and (not options.browser or options.out is not None or options.stack == CI_STACK):
        print_stage(StageResult(
            "preconditions", False, "--images requires --browser on production without --out",
            "Use --browser --images on production, or drop --images and pass --out <dir>.",
        ))
        return 1

    def execute() -> int:
        return _execute(
            options, host=host, client_factory=client_factory, page_factory=page_factory,
            now=now, monotonic=monotonic, sleep=sleep, checkout=checkout, site_path=site_path, raise_signal=raise_signal,
        )

    if not options.images:
        return execute()
    with tempfile.TemporaryDirectory(prefix="gideon-turns-") as temporary:
        options.out = Path(temporary)
        code = execute()
        sys.stdout.flush()
        try:
            imageframes.write_images(sorted(options.out.glob("*.png")), code, sys.stdout.buffer)
        except (imageframes.FrameError, OSError):
            print_stage(StageResult("images", False, "turn images could not be framed", "Check the screenshots, then retry."))
            sys.stdout.flush()
            imageframes.write_images((), 1, sys.stdout.buffer)
            return 1
        return code


def _execute(
    options: argparse.Namespace,
    *,
    host: LockingHost | None,
    client_factory: Callable[..., owui.Client] | None,
    page_factory: PageFactory | None,
    now: Callable[[], datetime] | None,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    checkout: Path | None,
    site_path: PathLike,
    raise_signal: Callable[[int], None],
) -> int:
    if options.browser and options.answers:
        print_stage(
            StageResult("preconditions", False, "--answers is not available with --browser", _BROWSER_ANSWERS_FIX)
        )
        return 1
    refusal = _model_refusal(options) or _service_refusal(options)
    if refusal is not None:
        print_stage(refusal)
        return 1
    if options.stack == CI_STACK and options.browser:
        from tools.turns import seatform

        return seatform.main(
            options, host=host, page_factory=page_factory, client_factory=client_factory,
            checkout=checkout, monotonic=monotonic, sleep=sleep, now=now, raise_signal=raise_signal,
        )
    if options.stack == CI_STACK and options.unfiltered:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "--unfiltered is not available with --stack ci",
                _CI_UNFILTERED_FIX,
            )
        )
        return 1
    stack_paths = stacks.resolve_stack(options.stack, _RENDERED_DIR)
    io = host or RealHost()
    root = checkout or Path(__file__).resolve().parents[2]
    output = options.out.resolve() if options.out is not None else None
    # Direct modes need no frontend eval password. Unfiltered reads the engine's
    # served name and General's instruction.
    direct_mode = options.service or options.unfiltered
    rendered_dir = stack_paths.turns_dir
    rendered_fix = _CI_RENDERED_FIX if stack_paths.name == CI_STACK else _rendered_fix()
    if options.unfiltered:
        refused_flag = _unfiltered_refusal(options, output)
        if refused_flag is not None:
            print_stage(refused_flag)
            return 1
    if options.browser and output is None:
        print_stage(StageResult("preconditions", False, "--out is required with --browser", _BROWSER_OUT_FIX))
        return 1
    if options.browser and options.stream:
        print_stage(StageResult("preconditions", False, "--stream is not available with --browser", _BROWSER_STREAM_FIX))
        return 1
    if options.browser and options.concurrent > 1:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "--concurrent is not available with --browser",
                _BROWSER_CONCURRENT_FIX,
            )
        )
        return 1
    if options.service and options.concurrent > CONCURRENT_SESSIONS_CEILING:
        print_stage(
            StageResult(
                "preconditions",
                False,
                f"--concurrent above {CONCURRENT_SESSIONS_CEILING} exceeds GIDEON's widest batch at the service door",
                _SERVICE_CONCURRENT_FIX,
            )
        )
        return 1
    if not direct_mode and options.concurrent > FRONTEND_SESSIONS_CEILING:
        print_stage(
            StageResult(
                "preconditions",
                False,
                f"--concurrent above {FRONTEND_SESSIONS_CEILING} exceeds the frontend load's session ceiling",
                _FRONTEND_CONCURRENT_FIX,
            )
        )
        return 1
    if options.trust_ca and not options.browser:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "--trust-ca requires --browser",
                _BROWSER_ONLY_FIX,
            )
        )
        return 1
    if output is not None and not options.images:
        refused = _out_refusal(io, output)
        if refused is not None:
            return refused

    if io.geteuid() != 0:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "root is required",
                _BROWSER_ROOT_FIX if options.browser else _ROOT_FIX,
            )
        )
        return 1

    loaded_site = site.load_site(Path(site_path), host=io)
    if loaded_site.errors or loaded_site.config is None:
        detail = "; ".join(error.problem for error in loaded_site.errors)
        print_stage(StageResult("preconditions", False, detail, _SITE_FIX))
        return 1

    if direct_mode and nogpu.is_no_gpu_host(io):
        print_stage(
            StageResult(
                "preconditions",
                False,
                "direct service modes are unavailable on a no-GPU host",
                _GPU_MODE_FIX,
            )
        )
        return 1
    if direct_mode and not io.exists(rendered_dir / "compose.yaml"):
        print_stage(
            StageResult(
                "preconditions",
                False,
                "the rendered tree is unavailable",
                rendered_fix,
            )
        )
        return 1

    # The model a run addresses: General's id or Legal's, or the engine's served
    # name when --unfiltered asks the engine directly.
    legal = options.model == "legal"
    run_model = LEGAL_PIPE_ID if legal else GENERAL_MODEL_ID
    if options.unfiltered:
        models_result = models.load_models_lock(root / "models.lock", host=io)
        if models_result.errors or models_result.lock is None:
            fix = models_result.errors[0].fix if models_result.errors else _MODELS_FIX
            print_stage(
                StageResult(
                    "preconditions",
                    False,
                    models.render_errors(models_result.errors),
                    fix,
                )
            )
            return 1
        selected = models.select_profile(
            models_result.lock, loaded_site.config.hardware_profile
        )
        if isinstance(selected, Problem):
            print_stage(
                StageResult("preconditions", False, selected.problem, selected.fix)
            )
            return 1
        generator = selected.model("generator")
        if generator is None:
            print_stage(
                StageResult(
                    "preconditions",
                    False,
                    f"models.lock profile '{selected.name}' has no generator pin",
                    _MODELS_FIX,
                )
            )
            return 1
        run_model = generator.serve.served_name

    instruction: str | None = None
    if options.unfiltered and not options.no_instruction:
        resolved_instruction = access.load_general_instruction(
            io,
            site_path=site_path,
            root=root,
            stack=options.stack,
            command="tools.turns",
        )
        if isinstance(resolved_instruction, Problem):
            print_stage(
                StageResult(
                    "preconditions",
                    False,
                    resolved_instruction.problem,
                    resolved_instruction.fix,
                )
            )
            return 1
        instruction = resolved_instruction

    if options.browser:
        password_problem = chromium.password_file_problem(io)
        if password_problem is not None:
            print_stage(
                StageResult(
                    "preconditions",
                    False,
                    password_problem.problem,
                    password_problem.fix,
                )
            )
            return 1
        password_value = chromium.read_password(io)
        browser_checks = (
            chromium.playwright_problem(),
            chromium.browser_problem(io, chromium.BROWSERS_DIR),
        )
        for problem in browser_checks:
            if problem is not None:
                print_stage(StageResult("preconditions", False, problem.problem, problem.fix))
                return 1
    elif direct_mode:
        password_value = ""
    else:
        resolved_password = access.read_eval_password(io)
        if isinstance(resolved_password, Problem):
            print_stage(
                StageResult(
                    "preconditions",
                    False,
                    resolved_password.problem,
                    resolved_password.fix,
                )
            )
            return 1
        password_value = resolved_password

    loaded_cases = cases.load_cases(options.cases)
    if not isinstance(loaded_cases, cases.CaseSet):
        print_stage(
            StageResult("preconditions", False, loaded_cases.problem, loaded_cases.fix)
        )
        return 1
    if options.case:
        selected_cases = cases.select_cases(loaded_cases, options.case)
        if not isinstance(selected_cases, cases.CaseSet):
            print_stage(
                StageResult(
                    "preconditions", False, selected_cases.problem, selected_cases.fix
                )
            )
            return 1
        loaded_cases = selected_cases
    if legal and not options.service and loaded_cases.searched:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "search cases are not available with --model legal",
                _LEGAL_SEARCH_FIX,
            )
        )
        return 1
    if options.unfiltered and loaded_cases.searched:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "search cases run in the managed API mode",
                _UNFILTERED_SEARCH_FIX,
            )
        )
        return 1
    if options.service and loaded_cases.searched:
        print_stage(
            StageResult(
                "preconditions",
                False,
                "search cases are not available with --service",
                _DIRECT_SEARCH_FIX,
            )
        )
        return 1
    # The door's own refusal, not every direct mode's: a searched case and a
    # sources expectation both read the frontend's record, which it never has.
    if options.service and any(case.sources != "any" for case in loaded_cases.cases):
        print_stage(
            StageResult(
                "preconditions",
                False,
                "sources expectations are not available with --service",
                _DIRECT_SOURCES_FIX,
            )
        )
        return 1

    case_values = loaded_cases.cases
    refused_case = _case_mode_refusal(options, case_values)
    if refused_case is not None:
        print_stage(refused_case)
        return 1
    selected_now = now or _utc_now
    stream_turns = 1 if options.service else (2 if options.stream else 1)
    turns = len(case_values) * options.repeat * options.concurrent * stream_turns
    engine_calls = turns
    engine_call_fragment = ""
    if options.browser:
        engine_calls *= BROWSER_ENGINE_CALLS_PER_TURN
        rates = f"{BROWSER_ENGINE_CALLS_PER_TURN} per browser turn"
        if loaded_cases.searched:
            searched_turns = loaded_cases.searched * options.repeat * options.concurrent
            engine_calls += searched_turns * SEARCH_ADDED_ENGINE_CALLS
            rates += f", {BROWSER_ENGINE_CALLS_PER_TURN + SEARCH_ADDED_ENGINE_CALLS} per searched browser turn"
        engine_call_fragment = f" ({rates})"
    elif legal:
        engine_calls *= LEGAL_ENGINE_CALLS_PER_TURN
        engine_call_fragment = f" ({LEGAL_ENGINE_CALLS_PER_TURN} per Legal turn)"
    elif loaded_cases.searched:
        engine_calls += loaded_cases.searched * options.repeat * options.concurrent
        engine_call_fragment = " (2 per searched case)"
    engine_call_detail = f"{engine_calls} engine calls{engine_call_fragment}"
    shows_calls = bool(engine_call_fragment)
    legal_door_detail = f"mode: service; model: {run_model}; " if legal and options.service else ""
    turns_detail = f"{turns} turns" + (
        f" ({options.concurrent} sessions)" if options.concurrent > 1 else ""
    )
    current = selected_now()
    timezone_name = loaded_site.config.office.timezone
    judgement = window.window_judgement(current, timezone_name)
    office_hours = not judgement.inside
    wide_frontend_load = not direct_mode and options.concurrent > CONCURRENT_SESSIONS_CEILING
    if (engine_calls > SMOKE_TURNS or wide_frontend_load) and office_hours and not options.force:
        local_time = current.astimezone(ZoneInfo(timezone_name))
        detail = (
            legal_door_detail + turns_detail
            + (f", {engine_call_detail}" if shows_calls else "")
            + (f", a load past {CONCURRENT_SESSIONS_CEILING} sessions" if wide_frontend_load else "")
            + f" during office hours ({local_time:%H:%M} {timezone_name})"
        )
        print_stage(
            StageResult(
                "preconditions",
                False,
                detail,
                f"Run between 19:00 and 06:00 {timezone_name} or on a weekend, "
                "or pass --force for a deliberate daytime run.",
            )
        )
        return 1
    window_detail = judgement.description
    if options.force and office_hours:
        window_detail += "; window overridden by --force"
    precondition_detail = (
        f"stack: {options.stack}; "
        if stack_paths.name == CI_STACK
        else ""
    )
    claim: backuplock.Claim | None = None
    lock_detail = "engine lock not taken (dry run)"
    if not options.dry_run:
        claim = backuplock.claim(io, command=_lock_command(options), now=current)
        if claim.refusal is not None:
            if options.beside and claim.holder is not None:
                holder = claim.holder
                lock_detail = (
                    f"beside the engine lock's holder: {holder.command} since "
                    f"{holder.started.isoformat()} (pid {holder.pid})"
                )
            else:
                print_stage(claim.refusal)
                return 1
        else:
            lock_detail = claim.detail
    print_stage(
        StageResult(
            "preconditions",
            True,
            precondition_detail
            + legal_door_detail
            + f"loaded {loaded_cases.origin}; {turns_detail}; "
            + (f"{engine_call_detail}; " if shows_calls else "")
            + window_detail
            + f"; {lock_detail}",
            "",
        )
    )

    try:
        if options.trust_ca:
            trust_detail, trust_problem = chromium.trust_ca(io)
            if trust_problem is not None:
                print_stage(
                    StageResult(
                        "trust-ca",
                        False,
                        trust_problem.problem,
                        trust_problem.fix,
                    )
                )
                return 1
            print_stage(StageResult("trust-ca", True, trust_detail, ""))

        if options.dry_run:
            print("Turn harness dry run:")
            streamed = ", streamed" if options.stream else ""
            print(f"cases: {loaded_cases.origin}")
            sessions = f"{options.concurrent} sessions × " if options.concurrent > 1 else ""
            print(
                f"turns: {turns} ({sessions}{options.repeat} × {len(case_values)}"
                f"{streamed})"
            )
            if options.concurrent > 1:
                print(f"sessions: {options.concurrent} in flight")
                if not direct_mode:
                    batches = signin_batches(options.concurrent)
                    if batches > 1:
                        print(
                            f"sign-in batches: {batches}; "
                            f"{(batches - 1) * SIGNIN_WINDOW_SECONDS} s wait before the first turn"
                        )
            if shows_calls:
                print(f"engine calls: {engine_calls}{engine_call_fragment}")
            print(f"window: {window_detail}")
            print("engine lock: not taken (dry run)")
            if direct_mode:
                instruction_state = (
                    "service" if options.service else "on" if instruction is not None else "off"
                )
                print(f"model: {run_model} (instruction: {instruction_state})")
            else:
                print(f"model: {run_model}")
            print(f"output directory: {output if output is not None else 'none'}")
            if options.browser:
                print("mode: browser")
                print(f"harness home: {chromium.HARNESS_HOME}")
                print(f"password file: {chromium.PASSWORD_FILE}")
                print(f"browsers directory: {chromium.BROWSERS_DIR}")
                print(f"browser home: {chromium.BROWSER_HOME}")
                print(f"playwright: {chromium.PLAYWRIGHT_VERSION}")
            elif options.unfiltered:
                print("mode: unfiltered")
            elif options.service:
                print("mode: service")
            return 0

        if client_factory is not None:
            chosen_factory = client_factory
        else:
            chosen_factory = access.make_client_factory(
                loaded_site.config.hostname,
                stack=options.stack,
                timeout=TURN_TIMEOUT_SECONDS,
            )
        browser_setup: BrowserSetup | None = None
        if options.browser:
            request_log = chromium.RequestLog(monotonic)
            try:
                if page_factory is None:
                    page, close, detail = _launch_page(loaded_site.config.hostname, request_log, io)
                else:
                    page, close, detail = page_factory(loaded_site.config.hostname, request_log)
            except browserseat.SeatFailure as exc:
                print_stage(StageResult("browser", False, exc.problem.problem, exc.problem.fix))
                return 1
            except Exception as exc:  # noqa: BLE001 - a launch that fails is a row, never a traceback.
                print_stage(
                    StageResult(
                        "browser",
                        False,
                        f"the browser could not be launched: {type(exc).__name__}",
                        chromium.browser_fix(),
                    )
                )
                return 1
            browser_setup = BrowserSetup(
                page=page,
                close=close,
                detail=detail,
                hostname=loaded_site.config.hostname,
                account=TEST_ACCOUNT,
                request_log=request_log,
                page_timeout=chromium.PAGE_TIMEOUT_SECONDS,
            )
        spec = RunSpec(
            cases=options.cases,
            repeat=options.repeat,
            stream=options.stream,
            out=output,
            force=options.force,
            dry_run=options.dry_run,
            sentinel=new_sentinel(),
            concurrent=options.concurrent,
            browser=options.browser,
            trust_ca=options.trust_ca,
            model=run_model,
            unfiltered=options.unfiltered,
            case_ids=tuple(case.id for case in case_values) if options.case else (),
            service=options.service,
            instruction=not options.no_instruction,
            stack=options.stack,
            beside=options.beside,
            answers=options.answers,
            images=options.images,
        )
        selected_now = now or _utc_now

        def hand_back(host: Host, output: Path) -> None:
            owner = sudo_ids()
            if owner is not None:
                restore_ownership(host, output, owner, checkout=root)

        return run(
            spec,
            cases=case_values,
            password=password_value,
            guardrail=guardrail,
            client_factory=chosen_factory,
            now=selected_now,
            monotonic=monotonic,
            sleep=sleep,
            host=io,
            instruction_text=instruction,
            origin=loaded_cases.origin,
            family=loaded_cases.family,
            window=window_detail,
            browser_setup=browser_setup,
            hand_back=None if options.images else hand_back,
            rendered_dir=rendered_dir,
            raise_signal=raise_signal,
        )
    finally:
        if claim is not None:
            backuplock.release_claim(io, claim)


def _launch_page(
    hostname: str, request_log: chromium.RequestLog, host: Host
) -> tuple[browser.Page, Callable[[], None], str]:
    """The production page factory: the pinned headless shell in the footprint."""

    page, close = chromium.launch(
        hostname,
        host=host,
        browsers_dir=chromium.BROWSERS_DIR,
        browser_home=chromium.BROWSER_HOME,
        request_log=request_log,
        page_timeout=chromium.PAGE_TIMEOUT_SECONDS,
    )
    detail = (
        f"playwright {chromium.PLAYWRIGHT_VERSION}; chromium headless shell under "
        f"{chromium.BROWSERS_DIR}; {hostname} mapped to loopback; trust store "
        f"{chromium.TRUST_STORE_PATH}"
    )
    return page, close, detail
