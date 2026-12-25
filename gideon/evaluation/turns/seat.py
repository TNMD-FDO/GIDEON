"""The calling account's browser footprint and seat on the CI sibling."""

import re
import secrets
import shlex
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from gideon.evaluation.evalset import SHA256_PATTERN
from gideon.evaluation.turns import browser, chromium
from gideon.host import owui, owuiturn
from gideon.host.render.ci import CI_BASE_URL, CI_STACK
from gideon.host.render.owui import LEGAL_PIPE_ID, SERVICE_GROUP
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.report import Problem, read_row
from gideon.host.steps.devwrappers import WRAPPER_HOME, WRAPPERS
from gideon.host.sysio import BytesHost, Host, LstatHost, RealHost

EMAIL: Final = "gideon-seat@gideon.invalid"
NAME: Final = "gideon-seat"
ROLE: Final = "user"
PROGRAM: Final = Path(__file__).with_name("seatprogram.txt")


def _wrapper(grammar: str) -> Path:
    """The installed wrapper of one grammar, named by the provision step's own list."""

    return WRAPPER_HOME / next(spec.name for spec in WRAPPERS if spec.grammar == grammar)


WRAPPER: Final = _wrapper("ci-program")
UP_WRAPPER: Final = _wrapper("ci-up")
SIBLING_LOGS_FIX: Final = f"Run sudo {_wrapper('logs')} {OpenWebuiService.name} --stack {CI_STACK} and retry."
COOKIE_PROBLEM: Final = "The email form did not establish a Secure session cookie"
COOKIE_FIX: Final = (
    "Chromium keeps a Secure cookie on loopback HTTP only for the address the page was opened on; "
    "check that the sibling's WEBUI_URL names its own loopback origin, then retry."
)
# exempt: a development tool's bound, never a product figure.
PASSWORD_BYTES: Final[int] = 32
# exempt: a development tool's bound, never a product figure. Allow both mount reads.
WRAPPER_TIMEOUT_SECONDS: Final[int] = 360
ACCOUNT_WORDS: Final = ("created", "reset")
GROUP_WORDS: Final = ("joined", "member")
READ_WORDS: Final = ("present", "absent")
FAILURE_WORDS: Final = (
    "environment", "algorithm", "grants", "service", "groups", "lookup",
    "hash", "create", "password", "role", "membership", "join", "verify-user", "verify-group",
)
# Every word the seat program may print; any other line is counted and never shown.
PROGRAM_WORDS: Final = ACCOUNT_WORDS + GROUP_WORDS + READ_WORDS + FAILURE_WORDS


class SeatHost(BytesHost, LstatHost, Protocol):
    """Exclusive creation and a check of the file itself, including a dangling link."""


@dataclass(frozen=True, slots=True)
class Footprint:
    password: Path
    browsers: Path
    home: Path


def footprint(home: Path) -> Footprint:
    """Locate the seat's private files under the calling account's home."""

    directory = home / ".config" / NAME
    return Footprint(directory / "seat.password", directory / "browsers", directory / "home")


@dataclass(frozen=True, slots=True)
class Password:
    value: str = field(repr=False)


def password(host: SeatHost, paths: Footprint) -> Password | Problem:
    """Read a caller-owned password, creating it exclusively when absent."""

    path = paths.password
    directory = path.parent
    try:
        host.mkdir(directory, mode=0o700, parents=True, exist_ok=True)
        info = host.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != host.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return Problem(f"Unsafe seat directory {directory}", f"Move {directory} aside and run again.")
    except OSError:
        return Problem(f"Cannot prepare {directory}", f"Check your write access to {directory.parent} and run again.")

    fix = f"Remove {path} and run again."
    try:
        try:
            info = host.lstat(path)
        except FileNotFoundError:
            host.create_exclusive(path, secrets.token_urlsafe(PASSWORD_BYTES).encode(), mode=0o600)
            info = host.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != host.geteuid() or info.st_mode & 0o077:
            return Problem(f"Unsafe seat password file {path}", fix)
        value = host.read_text(path).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            return Problem(f"Invalid seat password file {path}", fix)
        return Password(value)
    except (OSError, UnicodeError):
        return Problem(f"Cannot prepare seat password file {path}", fix)


def browser_problem(host: Host, paths: Footprint) -> Problem | None:
    """Check the caller's Playwright package and installed shell."""

    if issue := chromium.playwright_problem():
        return Problem(issue.problem, "Install the pinned Playwright into this checkout's virtual environment, then retry.")
    if issue := chromium.browser_problem(host, paths.browsers):
        return Problem(
            issue.problem,
            f"Run PLAYWRIGHT_BROWSERS_PATH={shlex.quote(str(paths.browsers))} "
            ".venv/bin/python -m playwright install --only-shell chromium and retry.",
        )
    return None


@dataclass(frozen=True, slots=True)
class SeatState:
    tree: str
    account: str
    group: str
    ignored: int
    origin: str = CI_BASE_URL


@dataclass(frozen=True, slots=True)
class ProgramResult:
    tree: str
    status: int
    lines: tuple[str, ...]
    ignored: int


def _result(
    worktree: Path, status: int, output: str, words: tuple[str, ...], counts: tuple[str, ...],
) -> ProgramResult | Problem:
    rows = output.splitlines()
    up = UP_WRAPPER
    if not rows:
        return Problem(f"Seat wrapper status {status}", f"Check sudo -n -l {WRAPPER} and retry.")
    first, last = read_row(rows[0]), read_row(rows[-1])
    if any(row and row.name == "mount" and row.state == "refuse" for row in (first, last)):
        return Problem("The sibling mount check failed", f"Run sudo {up} --worktree {shlex.quote(str(worktree))}.")
    # The wrapper's own refusal, a worktree it does not admit among them, is one fixed row and its fix.
    if len(rows) == 1 and first and first.state == "refuse" and first.fix:
        return Problem(first.detail or f"Seat wrapper status {status}", first.fix)

    fix = SIBLING_LOGS_FIX
    failure = Problem(f"Seat wrapper status {status}", fix)
    if len(rows) < 4 or not first or first.name != "mount" or first.state != "ok" or first != last:
        return failure
    mount = re.fullmatch(rf"the sibling mounts ([\w.-]+/{SHA256_PATTERN.pattern})", first.detail)
    program = read_row(rows[-2])
    if not mount or not program or program.name != "program":
        return failure
    summary = re.fullmatch(
        rf"{re.escape(OpenWebuiService.name)}: status (-?\d+); \d+ bytes", program.detail,
    )
    if not summary or status != int(summary[1]) or program.state != ("refuse" if status else "ok"):
        return failure
    lines = rows[1:-2]
    known = []
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        first_word = parts[0]
        if all(word in words for word in parts):
            known.append(" ".join(parts))
        elif first_word in counts and re.fullmatch(r"\S+ [0-9]{1,9}", line):
            known.append(line)
        elif status and first_word in words:
            # An exception may follow a fixed failure step. Keep the step alone.
            known.append(first_word)
    return ProgramResult(mount[1], status, tuple(known), len(lines) - len(known))


def run_program(
    host: Host, worktree: Path, source: str, *, words: tuple[str, ...], counts: tuple[str, ...] = (),
) -> ProgramResult | Problem:
    """Send a sibling program on stdin and retain only declared words and bounded counts."""

    try:
        result = host.run(
            ["sudo", "-n", str(WRAPPER), "--worktree", str(worktree), OpenWebuiService.name],
            input=source, timeout=WRAPPER_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return Problem("Seat wrapper did not complete", f"Check sudo -n -l {WRAPPER} and retry when the sibling is available.")
    # The wrapper writes its own single refusal to stderr before starting the program.
    output = result.stdout
    if result.returncode and not output and result.stderr and len(result.stderr.splitlines()) == 1:
        refusal = result.stderr.strip().removeprefix(f"{WRAPPER.name}: ")
        detail, separator, fix = refusal.rpartition(" Fix: ")
        if refusal != result.stderr.strip() and separator and detail and fix:
            return Problem(detail, fix)
    return _result(worktree, result.returncode, output, words, counts)


def _call(host: Host, worktree: Path, verb: str, facts: dict[str, str]) -> SeatState | Problem:
    try:
        source = host.read_text(PROGRAM)
        if not source.strip():
            raise ValueError
    except (OSError, ValueError):
        return Problem("Cannot read the seat program", f"Restore {PROGRAM.name} in the worktree and retry.")
    call = f"raise SystemExit(asyncio.run(main({verb!r}, {facts!r})))"
    result = run_program(host, worktree, f"{source.rstrip()}\n{call}\n", words=PROGRAM_WORDS, counts=("groups",))
    if isinstance(result, Problem):
        return result
    known = result.lines
    if result.status:
        step = ""
        if known:
            word, _, count = known[-1].partition(" ")
            if word in FAILURE_WORDS:
                step = f" at {word}"
                if word == "groups" and count.isdigit():
                    step += f" ({count})"
        return Problem(
            f"Seat program status {result.status}{step}; wrapper status {result.status}; ignored lines {result.ignored}",
            SIBLING_LOGS_FIX,
        )
    failure = Problem(f"Seat wrapper status {result.status}", SIBLING_LOGS_FIX)
    reading = verb == "read"
    if len(known) != 1:
        return failure
    words = known[0].split()
    if reading and known[0] in READ_WORDS:
        return SeatState(result.tree, known[0], "", result.ignored)
    if not reading and len(words) == 2 and words[0] in ACCOUNT_WORDS and words[1] in GROUP_WORDS:
        return SeatState(result.tree, words[0], words[1], result.ignored)
    return failure


def set_seat(host: Host, worktree: Path, secret: Password) -> SeatState | Problem:
    """Set the sibling account and verify its role and group membership."""

    return _call(host, worktree, "set", {
        "email": EMAIL, "name": NAME, "role": ROLE, "password": secret.value,
        "legal": LEGAL_PIPE_ID, "service": SERVICE_GROUP,
    })


def read_mount(host: Host, worktree: Path) -> SeatState | Problem:
    """Check the sibling's tree and account presence without changing either."""

    return _call(host, worktree, "read", {"email": EMAIL})


@dataclass(frozen=True, slots=True)
class ScriptSession:
    """The signed-in page, independent API client and request evidence for one script."""

    page: chromium.PlaywrightPage
    client: owui.Client = field(repr=False)
    request_log: chromium.RequestLog
    close: Callable[[], Problem | None]


def _signin(
    page: browser.Page, cookie: Callable[[], tuple[bool, bool]], secret: Password, origin: str,
) -> owui.Client | Problem:
    if issue := browser.open_loopback_auth(page, fix=SIBLING_LOGS_FIX):
        return issue
    if issue := browser.form_signin(
        page, EMAIL, secret.value, timeout=chromium.PAGE_TIMEOUT_SECONDS, fix=SIBLING_LOGS_FIX,
    ):
        return issue
    held, secure = cookie()
    if not held or not secure:
        return Problem(
            COOKIE_PROBLEM, COOKIE_FIX,
        )
    factory = owui.loopback_client_factory(origin)
    token = owuiturn.signin(factory, EMAIL, secret.value)
    return factory(token=token)


def script_session(
    worktree: Path, output: Path, *, locale: str | None = None, host: SeatHost | None = None, home: Path | None = None,
) -> ScriptSession | Problem:
    """Open a sibling session whose close settles requests and checks the same worktree."""

    io = host if host is not None else RealHost()
    if io.geteuid() == 0:
        return Problem("The sibling seat refuses root", "Run the script as the session's own account.")
    paths = footprint(home if home is not None else Path.home())
    secret = password(io, paths)
    if isinstance(secret, Problem):
        return secret
    if issue := browser_problem(io, paths):
        return issue
    initial = set_seat(io, worktree, secret)
    if isinstance(initial, Problem):
        return initial
    log = chromium.RequestLog()
    try:
        page, close_browser, cookie = chromium.launch_loopback(
            initial.origin, browsers_dir=paths.browsers, browser_home=paths.home, request_log=log,
            page_timeout=chromium.PAGE_TIMEOUT_SECONDS, locale=locale,
        )
    except Exception:  # noqa: BLE001 - Playwright errors can include the browser environment.
        return Problem(
            "The sibling browser could not start",
            f"Check the shell under {paths.browsers} with ldd as in the kit's install stage and retry.",
        )

    closed = False
    failure: Problem | None = None

    def close() -> Problem | None:
        nonlocal closed, failure
        if closed:
            return failure
        closed = True
        try:
            close_browser()
        except Exception:  # noqa: BLE001 - even a driver failure still owes the mount check.
            failure = Problem("The sibling browser did not close cleanly", "Check the shell processes and rerun the script.")
        final = read_mount(io, worktree)
        if isinstance(final, Problem):
            failure = final
        elif final.tree != initial.tree:
            up = UP_WRAPPER
            failure = Problem(
                "The sibling tree changed during the session",
                f"Run sudo {up} --worktree {shlex.quote(str(worktree))} and retry.",
            )
        try:
            io.mkdir(output, mode=0o700, parents=True, exist_ok=True)
            io.write_text(output / "requests.log", log.render() + "\n", mode=0o600)
        except OSError:
            failure = failure or Problem("Cannot write the request log", f"Check your write access to {output} and retry.")
        return failure

    try:
        client = _signin(page, cookie, secret, initial.origin)
    except Exception:  # noqa: BLE001 - a browser or client exception may contain the submitted form.
        client = Problem("The sibling sign-in failed", SIBLING_LOGS_FIX)
    if isinstance(client, Problem):
        # The sign-in's failure is the first and the one reported; the close still reads the mount.
        close()
        return client
    return ScriptSession(page, client, log, close)
