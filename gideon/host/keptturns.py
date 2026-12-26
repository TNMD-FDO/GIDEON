"""Copy rated Legal turns from the frontend into GIDEON's record."""

import json
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from types import MappingProxyType
from typing import Final, TypeGuard

from gideon.host import owuifeedbackshapes, stack
from gideon.host.render import owui
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

POSTGRES_SERVICE: Final = "postgres"
SUPERUSER: Final = "postgres"
FRONTEND_DATABASE: Final = "openwebui"
KEEPER_ROLE: Final = "gideon_keeper"
KEEPER_DATABASE: Final = "gideon"
KEPT_TURNS_TABLE: Final = "kept_turns"
OUTCOMES: Final = ("new", "changed", "unchanged", "stale")
# exempt: an operational bound on one statement's size, deciding no answer.
BATCH_SIZE: Final = 100
# exempt: a safety margin over the frontend whole-second stamp, deciding no answer.
CONFIRMATION_MARGIN_SECONDS: Final = 5
# exempt: an operational starting value covering a weekly look at the counts, deciding no answer.
UNREADABLE_HOLD_NIGHTS: Final = 7
UNREADABLE_HOLD_SECONDS: Final = UNREADABLE_HOLD_NIGHTS * 24 * 60 * 60

_UNSAFE_TEXT: Final = re.compile(r"[\x00\ud800-\udfff]")
# PostgreSQL bigint is a signed 64-bit integer.
_BIGINT_LIMIT: Final = 1 << 63

_WRITE_STATEMENT: Final = f"""WITH incoming AS (
    SELECT *
    FROM jsonb_to_recordset($1::jsonb) AS turn (
        rating_id text, chat_id text, message_id text, model_id text, thumb text,
        reason text, question text, answer text, created_at bigint, updated_at bigint
    )
    WHERE rating_id IS NOT NULL
), written AS (
    INSERT INTO public.{KEPT_TURNS_TABLE} AS kept (
        rating_id, chat_id, message_id, model_id, thumb,
        reason, question, answer, created_at, updated_at
    )
    SELECT rating_id, chat_id, message_id, model_id, thumb,
        reason, question, answer, created_at, updated_at
    FROM incoming
    ON CONFLICT (rating_id) DO UPDATE SET
        updated_at = EXCLUDED.updated_at,
        chat_id = EXCLUDED.chat_id,
        message_id = EXCLUDED.message_id,
        thumb = CASE WHEN kept.thumb IS DISTINCT FROM EXCLUDED.thumb THEN EXCLUDED.thumb ELSE kept.thumb END,
        reason = CASE WHEN kept.reason IS DISTINCT FROM EXCLUDED.reason THEN EXCLUDED.reason ELSE kept.reason END,
        question = CASE
            WHEN kept.question IS DISTINCT FROM EXCLUDED.question THEN EXCLUDED.question ELSE kept.question
        END,
        answer = CASE WHEN kept.answer IS DISTINCT FROM EXCLUDED.answer THEN EXCLUDED.answer ELSE kept.answer END,
        content_changed_at = CASE
            WHEN (kept.thumb, kept.reason, kept.question, kept.answer)
                 IS DISTINCT FROM (EXCLUDED.thumb, EXCLUDED.reason, EXCLUDED.question, EXCLUDED.answer)
            THEN now()
            ELSE kept.content_changed_at
        END
    WHERE EXCLUDED.updated_at >= kept.updated_at
    RETURNING NEW.rating_id AS rating_id,
        CASE
            WHEN OLD.rating_id IS NULL THEN 'new'
            WHEN (OLD.thumb, OLD.reason, OLD.question, OLD.answer)
                 IS DISTINCT FROM (NEW.thumb, NEW.reason, NEW.question, NEW.answer)
            THEN 'changed'
            ELSE 'unchanged'
        END AS outcome
)
SELECT incoming.rating_id, COALESCE(written.outcome, 'stale')
FROM incoming
LEFT JOIN written USING (rating_id)"""


@dataclass(frozen=True, slots=True, repr=False)
class KeptTurn:
    """The content and coordinates of one rated Legal turn."""

    rating_id: str
    chat_id: str | None
    message_id: str | None
    model_id: str
    thumb: str
    reason: str | None
    question: str | None
    answer: str | None
    created_at: int
    updated_at: int

    def __repr__(self) -> str:
        return type(self).__name__


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """Capture counts, read completeness, and the coordinates used by retention."""

    read: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    stale: int = 0
    unreadable: int = 0
    uncopied: int = 0
    released: int = 0
    confirmed: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    uncopied_ids: frozenset[str] = field(default_factory=frozenset, repr=False)
    seen: frozenset[str] = field(default_factory=frozenset, repr=False)
    unrated: frozenset[str] = field(default_factory=frozenset, repr=False)
    complete: bool = field(default=False, repr=False)
    swept_chats: frozenset[str] = field(default_factory=frozenset, repr=False)
    problem: Problem | None = field(default=None, repr=False)
    released_stamps: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}), repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _Rating:
    """A stamped rating with an optional turn and its absent chat, if known."""

    updated_at: int
    absent_chat_id: str | None
    turn: KeptTurn | None
    readable: bool = True


def _json_object(line: str) -> Mapping[str, object] | None:
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(value) else None


def _is_epoch_second(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and -_BIGINT_LIMIT <= value < _BIGINT_LIMIT


def _valid_text(value: object) -> TypeGuard[str | None]:
    return value is None or (isinstance(value, str) and _UNSAFE_TEXT.search(value) is None)


def _decode_rating(row: Mapping[str, object], rating_id: str) -> _Rating | None:
    updated_at = row.get(owuifeedbackshapes.UPDATED_AT_KEY)
    if not _is_epoch_second(updated_at):
        return None
    if owuifeedbackshapes.UNREADABLE_KEY in row:
        return _Rating(updated_at, None, None, readable=False)
    if row.get(owuifeedbackshapes.MODEL_ID_KEY) != owui.LEGAL_PIPE_ID:
        return None
    raw_chat_id = row.get(owuifeedbackshapes.CHAT_ID_KEY)
    chat_id = _id(raw_chat_id)
    chat_present = row.get(owuifeedbackshapes.CHAT_PRESENT_KEY)
    if (
        owuifeedbackshapes.CHAT_PRESENT_KEY not in row
        or (chat_present is not None and not isinstance(chat_present, bool))
        or (raw_chat_id is None) != (chat_present is None)
        or (chat_present is False and chat_id is None)
    ):
        return _Rating(updated_at, None, None, readable=False)

    absent_chat_id = chat_id if chat_present is False else None
    thumb = owuifeedbackshapes.decode_rating(row.get(owuifeedbackshapes.RATING_KEY))
    if thumb is None:
        return _Rating(updated_at, absent_chat_id, None)

    created_at = row.get(owuifeedbackshapes.CREATED_AT_KEY)
    question = row.get(owuifeedbackshapes.QUESTION_KEY)
    answer = row.get(owuifeedbackshapes.ANSWER_KEY)
    if not _is_epoch_second(created_at) or not _valid_text(question) or not _valid_text(answer):
        return _Rating(updated_at, absent_chat_id, None, readable=False)
    turn = KeptTurn(
        rating_id=rating_id,
        chat_id=chat_id,
        message_id=_id(row.get(owuifeedbackshapes.MESSAGE_ID_KEY)),
        model_id=owui.LEGAL_PIPE_ID,
        thumb=thumb,
        reason=owuifeedbackshapes.decode_reason(thumb, row.get(owuifeedbackshapes.REASON_KEY)),
        question=question,
        answer=answer,
        created_at=created_at,
        updated_at=updated_at,
    )
    return _Rating(updated_at, absent_chat_id, turn)


def _decode_ratings(rows: Sequence[str]) -> tuple[dict[str, _Rating], frozenset[str], bool]:
    ratings: dict[str, _Rating] = {}
    seen: set[str] = set()
    complete = True
    for line in rows:
        row = _json_object(line)
        rating_id = _id(row.get(owuifeedbackshapes.ID_KEY)) if row is not None else None
        if row is None or rating_id is None:
            complete = False
            continue
        seen.add(rating_id)
        rating = _decode_rating(row, rating_id)
        if rating is None:
            continue
        previous = ratings.get(rating_id)
        # A batch can update each id only once. The last line wins a timestamp tie.
        if previous is None or rating.updated_at >= previous.updated_at:
            ratings[rating_id] = rating
    return ratings, frozenset(seen), complete


def psql_argv(rendered_dir: PathLike, role: str, database: str, *flags: str) -> list[str]:
    return stack.exec_argv(
        rendered_dir, POSTGRES_SERVICE, "psql",
        "-X", "-q", "-U", role, "-d", database,
        "-v", "ON_ERROR_STOP=1", "-tA", *flags, "-f", "-",
    )


def run_psql(host: Host, argv: Sequence[str], sql: str, action: str, fix: str) -> str | Problem:
    try:
        result = host.run(argv, input=sql)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem(f"kept turn {action} command could not run", fix)
    if result.returncode != 0:
        return Problem(f"kept turn {action} failed with exit code {result.returncode}", fix)
    return result.stdout


def bind_script(statement: str, payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    # psql unescapes each quoted argument before binding it to the statement.
    argument = encoded.replace("\\", "\\\\").replace("'", "''")
    statement = statement.removesuffix("\n")
    return f"{statement}\n\\bind '{argument}'\n\\g\n"


def _write_script(batch: Sequence[KeptTurn]) -> str:
    return bind_script(_WRITE_STATEMENT, [asdict(turn) for turn in batch])


def _write_outcomes(stdout: str, expected: Mapping[str, int]) -> dict[str, str] | None:
    outcomes: dict[str, str] = {}
    for line in stdout.splitlines():
        rating_id, _, outcome = line.partition("|")
        if rating_id not in expected or rating_id in outcomes or outcome not in OUTCOMES:
            return None
        outcomes[rating_id] = outcome
    return outcomes if outcomes.keys() == expected.keys() else None


def capture(
    host: Host,
    rendered_dir: PathLike,
    *,
    boundary: int,
    read_swept_chats: Callable[[frozenset[str]], frozenset[str] | Problem],
) -> CaptureResult:
    """Copy Legal ratings and confirm settled ratings.

    The copy boundary is the later of the interval cutoff and the switch.
    """

    fix = f"Run {stack.logs_fix(rendered_dir, POSTGRES_SERVICE)}, then retry."
    read_argv = psql_argv(rendered_dir, SUPERUSER, FRONTEND_DATABASE)
    source = run_psql(
        host, read_argv, owuifeedbackshapes.capture_statement(owui.LEGAL_PIPE_ID), "read", fix,
    )
    if isinstance(source, Problem):
        return CaptureResult(problem=source)

    # A line feed inside a projected string arrives escaped, but U+2028 and its
    # kin arrive raw, so lines split on the line feed alone, never splitlines.
    clock_line, *rows = source.removesuffix("\n").split("\n")
    clock = _json_object(clock_line)
    read_second = clock.get(owuifeedbackshapes.READ_SECOND_KEY) if clock is not None else None
    if not _is_epoch_second(read_second):
        return CaptureResult(problem=Problem("kept turn read returned no valid database clock", fix))
    confirm_before = read_second - CONFIRMATION_MARGIN_SECONDS
    release_before = read_second - UNREADABLE_HOLD_SECONDS
    ratings, seen, complete = _decode_ratings(rows)
    unrated = frozenset(
        rating_id for rating_id, rating in ratings.items() if rating.readable and rating.turn is None
    )
    absent_chats = frozenset(
        rating.absent_chat_id for rating in ratings.values() if rating.absent_chat_id is not None
    )
    swept = read_swept_chats(absent_chats) if absent_chats else frozenset()
    # A line with no rating id leaves the read partial, so no copy is judged by its
    # rating that night; the run says so rather than reading as whole.
    problem = None if complete else Problem("kept turn read returned a line with no rating id", fix)
    if isinstance(swept, Problem):
        problem = problem or swept
        swept_chats: frozenset[str] = frozenset()
    else:
        swept_chats = absent_chats & swept

    confirmed: dict[str, int] = {}
    released: dict[str, int] = {}
    uncopied_ids: set[str] = set()
    to_copy: list[KeptTurn] = []
    for rating_id, rating in ratings.items():
        absent_chat = rating.absent_chat_id
        # Without the swept-chat answer, a rating whose chat is gone waits for the next night.
        if absent_chat is not None and isinstance(swept, Problem):
            continue
        # An unreadable rating is never confirmed; once its stamp is past the hold,
        # the sweep's own rules decide it, so its row cannot outlive retention.
        if not rating.readable:
            if rating.updated_at < release_before:
                released[rating_id] = rating.updated_at
            continue
        turn = rating.turn
        if (
            turn is None
            or rating.updated_at < boundary
            or (absent_chat is not None and absent_chat not in swept_chats)
        ):
            uncopied_ids.add(rating_id)
            if rating.updated_at < confirm_before:
                confirmed[rating_id] = rating.updated_at
        else:
            to_copy.append(turn)

    write_argv = psql_argv(rendered_dir, KEEPER_ROLE, KEEPER_DATABASE, "--single-transaction", "-F", "|")
    counts: Counter[str] = Counter()
    for start in range(0, len(to_copy), BATCH_SIZE):
        batch = to_copy[start:start + BATCH_SIZE]
        written = run_psql(host, write_argv, _write_script(batch), "write", fix)
        if isinstance(written, Problem):
            problem = problem or written
            break
        stamps = {turn.rating_id: turn.updated_at for turn in batch}
        outcomes = _write_outcomes(written, stamps)
        if outcomes is None:
            problem = problem or Problem("kept turn write returned invalid batch outcomes", fix)
            break
        for rating_id, outcome in outcomes.items():
            counts[outcome] += 1
            updated_at = stamps[rating_id]
            if outcome != "stale" and updated_at < confirm_before:
                confirmed[rating_id] = updated_at

    return CaptureResult(
        read=len(rows), new=counts["new"], changed=counts["changed"], unchanged=counts["unchanged"],
        stale=counts["stale"], unreadable=len(rows) - sum(rating.readable for rating in ratings.values()),
        uncopied=len(uncopied_ids), released=len(released), confirmed=MappingProxyType(confirmed),
        uncopied_ids=frozenset(uncopied_ids), seen=seen, unrated=unrated, complete=complete,
        swept_chats=swept_chats, problem=problem, released_stamps=MappingProxyType(released),
    )
