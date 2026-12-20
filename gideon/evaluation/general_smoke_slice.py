"""Run General's smoke set as managed turns through the frontend.

The ``general-smoke`` suite: each eligible active case is one managed turn as the
eval identity through Open WebUI's chat path, the frontend's adapter the thing
under test, replayed on the raw streaming route and judged by the turn
harness's own checks over the stored record. A turn passes iff the harness's
row holds — its expectation, ``must``, ``must_not``, ``block``, ``sources``,
``withheld``, and a clean stream — and its chat was identified and deleted;
nothing is graded, and no judge gates. A harness cut has the fixed problem
code ``turn-cut`` and fails the slice gate. Rows carry ids, classes, check
names, and fixed codes, never text.

On a stack meant to have web search off, searched cases are left out and
named by id with their reason. Only the remaining cases decide the gate and
bound, and a run with every case left out fails.

A turn the model declined against an answered expectation is retried within
``engine.py``'s ``SAMPLE_ATTEMPTS``. The row keeps the last attempt's verdict,
the attempt count, and the first class when retried. The report counts the
attempts that reached the post.
"""

import re
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, cast

from gideon.evaluation import bound
from gideon.evaluation.evalset import Case as EvalCase
from gideon.evaluation.evalset import LoadedSet, select_cases
from gideon.evaluation.results import (
    LEFT_OUT_REASONS,
    WEB_SEARCH_OFF,
    CaseResult,
    JSONValue,
    RunContext,
    SliceResult,
)
from gideon.evaluation.turns import cases, managed, run
from gideon.host import owui, owuiturn
from gideon.host.engine import SAMPLE_ATTEMPTS
from gideon.host.report import failure_lines

PROBLEMS: Final[frozenset[str]] = frozenset(
    {
        "turns-unavailable",
        "frontend-signin",
        "turn-error",
        "stream-error",
        "stream-leak",
        "check-failed",
    }
) | managed.PROBLEMS
"""Closed codes of a failed turn, including one cut by the harness bound."""
_CASES_PATH: Final[Path] = Path("general")
"""The General cases label used by the managed turn session."""


@dataclass(frozen=True, slots=True)
class _Outcome:
    """One turn's facts: a case at one repeat."""

    case_id: str
    repeat: int
    expected: str
    search: bool
    class_name: str | None = None
    stream: str | None = None
    pattern: str | None = None
    checks: Mapping[str, bool] = field(default_factory=dict)
    failed: tuple[str, ...] = ()
    elapsed: float | None = None
    problem: str | None = None
    attempts: int = 1
    sent_attempts: int = 0
    first_class: str | None = None

    @property
    def passed(self) -> bool:
        return self.problem is None


def _expected(record: EvalCase) -> dict[str, object]:
    return cast(dict[str, object], record["expected"])


def _base(record: EvalCase, repeat: int) -> _Outcome:
    expected = _expected(record)
    return _Outcome(
        cast(str, record["id"]),
        repeat,
        cast(str, expected["expect"]),
        cast(bool, expected["search"]),
    )


def _turn_case(record: EvalCase) -> cases.Case:
    expected = _expected(record)
    return cases.Case(
        cast(str, record["id"]),
        cast(str, record["question"]),
        cast(str, expected["expect"]),
        tuple(re.compile(pattern) for pattern in cast(list[str], expected["must"])),
        tuple(re.compile(pattern) for pattern in cast(list[str], expected["must_not"])),
        cast(str, expected["block"]),
        search=cast(bool, expected["search"]),
        sources=cast(str, expected["sources"]),
    )


def _turn_outcome(record: EvalCase, repeat: int, row: run.TurnRow) -> _Outcome:
    """The per-turn verdict: code over the row's facts, cleanup first.

    The harness's loop reads cleanup in its own row; a caller of the per-turn
    unit reads it through the managed reading, so a chat left behind fails its
    turn.
    """

    reading = managed.read(row)
    failed = tuple(name for name, ok in row.checks.items() if not ok)
    problem: str | None
    if reading.problem is not None:
        problem = reading.problem
    elif row.verdict_kind is None:
        problem = "turn-error"
    elif row.stream_kind == "leak":
        problem = "stream-leak"
    elif row.stream_kind != "clean":
        problem = "stream-error"
    elif failed:
        problem = "check-failed"
    else:
        problem = None
    base = _base(record, repeat)
    return _Outcome(
        base.case_id,
        repeat,
        base.expected,
        base.search,
        class_name=row.verdict_kind,
        stream=row.stream_kind,
        pattern=reading.pattern_id,
        checks=dict(row.checks),
        failed=failed,
        elapsed=row.elapsed,
        problem=problem,
    )


def _retry(outcome: _Outcome) -> bool:
    """Retry a decline against an answered expectation within the shared bound.

    ``check-failed`` is read only after cleanup, a class, and a clean stream, so
    a leak, a dirty stream, a cut, or a cleanup failure is never re-sent; the
    class and the expectation exclude a replacement and every other case.
    """

    return (
        outcome.problem == "check-failed"
        and outcome.class_name == "declined"
        and outcome.expected == "answered"
        and outcome.attempts < SAMPLE_ATTEMPTS
    )


def _metrics(outcome: _Outcome) -> dict[str, JSONValue]:
    metrics: dict[str, JSONValue] = {
        "expect": outcome.expected,
        "search": outcome.search,
        "attempts": outcome.attempts,
    }
    if outcome.first_class is not None:
        metrics["first_class"] = outcome.first_class
    if outcome.class_name is not None:
        metrics["class"] = outcome.class_name
    if outcome.stream is not None:
        metrics["stream"] = outcome.stream
    if outcome.pattern is not None:
        metrics["pattern"] = outcome.pattern
    if outcome.checks:
        metrics["checks"] = dict(outcome.checks)
    if outcome.problem is not None:
        assert outcome.problem in PROBLEMS, outcome.problem
        metrics["problem"] = outcome.problem
    if outcome.failed:
        metrics["failed"] = list(outcome.failed)
    return metrics


def _result(outcome: _Outcome) -> CaseResult:
    return CaseResult(
        outcome.case_id,
        outcome.repeat,
        "pass" if outcome.passed else "fail",
        _metrics(outcome),
        latency_ms=None if outcome.elapsed is None else outcome.elapsed * 1000,
    )


def _progress(outcome: _Outcome) -> str:
    checks = ", ".join(outcome.failed) or ("ok" if outcome.checks else "none")
    seconds = "unknown" if outcome.elapsed is None else f"{outcome.elapsed:.2f}"
    cut = outcome.problem == "turn-cut"
    class_detail = outcome.class_name or (run.CUT_AT if cut else "error")
    if outcome.problem == "turn-not-sent":
        class_detail = "not sent"
    # A classed turn that is cut was cut on its replay.
    stream = run.CUT_AT if cut and outcome.class_name is not None else outcome.stream or "none"
    detail = (
        f"general-smoke {outcome.case_id}#{outcome.repeat}: "
        f"{class_detail}; checks {checks}; "
        f"stream {stream}; seconds {seconds}"
    )
    if outcome.attempts > 1:
        detail += f"; attempt {outcome.attempts} of {SAMPLE_ATTEMPTS}"
    if _retry(outcome):
        detail += "; retrying"
    return detail


def _ids(values: tuple[str, ...]) -> str:
    return ", ".join(values) or "none"


def _case_line(case_id: str, rows: tuple[_Outcome, ...]) -> str:
    details = []
    for row in rows:
        detail = f"repeat {row.repeat} {row.class_name or 'error'}"
        if row.problem is not None:
            detail += f", {row.problem}"
            if row.failed:
                detail += f": {', '.join(row.failed)}"
        if row.attempts > 1:
            detail += f" (attempt {row.attempts} of {SAMPLE_ATTEMPTS}, first {row.first_class})"
        details.append(detail)
    verdict = "pass" if all(row.passed for row in rows) else "fail"
    return f"{case_id}: {verdict} — " + "; ".join(details)


def _left_out_line(case_id: str, reason: str) -> str:
    return f"{case_id}: not run, {LEFT_OUT_REASONS[reason]}"


def _slice_result(
    outcomes: tuple[_Outcome, ...],
    case_ids: tuple[str, ...],
    repeats: int,
    head: tuple[str, ...],
    *,
    left_out: Mapping[str, str],
    chats_deleted: int = 0,
    chat_count: str = "unknown",
) -> SliceResult:
    """The report over every counted case, and the gate: every turn sent passed."""

    sent_ids = tuple(case_id for case_id in case_ids if case_id not in left_out)
    by_case = {
        case_id: tuple(row for row in outcomes if row.case_id == case_id) for case_id in sent_ids
    }
    turns_made = sum(row.sent_attempts for row in outcomes)
    resent = sum(row.sent_attempts > 1 for row in outcomes)
    lines = [
        *head,
        *(
            _left_out_line(case_id, left_out[case_id]) if case_id in left_out
            else _case_line(case_id, by_case[case_id])
            for case_id in case_ids
        ),
    ]
    lines.append(
        f"chats: {turns_made} turns made, {chats_deleted} chats deleted; "
        f"the eval identity's chats at the end: {chat_count}"
    )
    cleanup_fix = managed.cleanup_fix(row.problem for row in outcomes)
    if cleanup_fix is not None:
        lines.extend(failure_lines(cleanup_fix))
    classes = Counter(row.class_name for row in outcomes if row.class_name is not None)
    class_detail = ", ".join(f"{name} {classes[name]}" for name in sorted(classes)) or "none"
    failed_ids = tuple(
        case_id for case_id in sent_ids if not all(row.passed for row in by_case[case_id])
    )
    passed = bool(outcomes) and all(row.passed for row in outcomes)
    gated_cases = len(sent_ids)
    left_out_detail = f"; left out: {_ids(tuple(left_out))}" if left_out else ""
    lines.append(
        f"general-smoke: {'pass' if passed else 'fail'}; {len(sent_ids)} cases at "
        f"{repeats} repeats, {turns_made} turns, {resent} re-sent; classes {class_detail}; "
        f"failed: {_ids(failed_ids)}{left_out_detail}; {bound.bound_text(gated_cases, passed)}"
    )
    report = "\n".join(lines) + "\n"
    return SliceResult(
        passed, report, tuple(_result(row) for row in outcomes),
        gated_cases=gated_cases, left_out=left_out,
    )


def run_general_smoke(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
    """Run the eligible active cases repeat-major in id order, gating each turn in code."""

    selected = select_cases(eval_set, slice_name)
    case_ids = selected.counted
    left_out = {
        case_id: WEB_SEARCH_OFF for case_id in case_ids
        if not context.web_search_enabled and _expected(eval_set.cases_by_id[case_id])["search"]
    }
    repeats = range(1, context.repeats + 1)

    def sent_records(repeat: int) -> Iterator[EvalCase]:
        """Yield the repeat's cases to send, naming each left-out case once, in its place."""

        for case_id in case_ids:
            if case_id not in left_out:
                yield eval_set.cases_by_id[case_id]
            elif repeat == 1:
                context.progress(f"general-smoke {_left_out_line(case_id, left_out[case_id])}")

    def failed_all(problem: str, head: tuple[str, ...]) -> SliceResult:
        outcomes = []
        for repeat in repeats:
            for record in sent_records(repeat):
                outcome = replace(_base(record, repeat), problem=problem)
                outcomes.append(outcome)
                context.progress(_progress(outcome))
        return _slice_result(tuple(outcomes), case_ids, context.repeats, head, left_out=left_out)

    if left_out and len(left_out) == len(case_ids):
        for case_id, reason in left_out.items():
            context.progress(f"general-smoke {_left_out_line(case_id, reason)}")
        return _slice_result((), case_ids, context.repeats, ("no case was run",), left_out=left_out)

    turns = context.turns
    if turns is None:
        # The tripwires' construction: no host call, one failed row per turn.
        return failed_all("turns-unavailable", ("turn access unavailable: the command supplies it",))

    session = managed.ManagedTurns(
        turns, cases=_CASES_PATH, repeat=context.repeats, stream=True, rendered_dir=context.turns_dir
    )
    try:
        signin_detail = session.signin()
    except owui.OwuiError as exc:
        return failed_all(
            "frontend-signin",
            failure_lines(exc.fix, f"frontend signin: {exc.problem}"),
        )

    collected: list[_Outcome] = []
    chats_deleted = 0
    for repeat in repeats:
        for record in sent_records(repeat):
            case = _turn_case(record)
            first_class: str | None = None
            sent_attempts = 0
            for attempt in range(1, SAMPLE_ATTEMPTS + 1):
                context.checkpoint()
                row = session.turn(case, row_name=f"{case.id}#{repeat}")
                outcome = _turn_outcome(record, repeat, row)
                chats_deleted += row.deleted
                sent_attempts += row.sent
                outcome = replace(
                    outcome, attempts=attempt, sent_attempts=sent_attempts, first_class=first_class
                )
                context.progress(_progress(outcome))
                if attempt == 1:
                    first_class = outcome.class_name
                if _retry(outcome):
                    continue
                collected.append(outcome)
                break

    # Reported and never gated: a chat another session holds is a person's.
    try:
        chat_count = str(len(owuiturn.chat_ids(session.client)))
    except owui.OwuiError:
        chat_count = "unknown"
    return _slice_result(
        tuple(collected),
        case_ids,
        context.repeats,
        (f"frontend signin: {signin_detail}",),
        left_out=left_out,
        chats_deleted=chats_deleted,
        chat_count=chat_count,
    )
