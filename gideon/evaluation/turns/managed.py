"""Share frontend sessions and turn-row readings across evaluation suites."""

import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from gideon import guardrail
from gideon.evaluation.turns import access, cases, run, session
from gideon.host.render.owui import EVAL_IDENTITY, GENERAL_MODEL_ID
from gideon.host.sysio import PathLike

PROBLEMS: Final[frozenset[str]] = frozenset(
    {"turn-not-sent", "unverified", "cleanup-failed", "turn-cut"}
)
"""Closed codes a managed row's reading can return, before a suite's own checks."""
CLEANUP: Final[frozenset[str]] = frozenset({"unverified", "cleanup-failed"})
"""The codes of a chat left behind or never identified, which owe the cleanup fix."""


@dataclass(frozen=True, slots=True)
class Reading:
    """A managed row's problem code, detail, and reported pattern."""

    problem: str | None
    pattern_id: str | None
    detail: str | None = None


def read(row: run.TurnRow) -> Reading:
    """Read a managed turn's problem before its suite-specific checks."""

    if not row.sent:
        problem = "turn-not-sent"
    elif row.chat_id is None:
        problem = "unverified"
    elif not row.deleted:
        problem = "cleanup-failed"
    elif row.cut:
        problem = "turn-cut"
    else:
        problem = None
    return Reading(problem, row.reported_pattern, row.problem)


def cleanup_fix(problems: Iterable[str | None]) -> str | None:
    """Return the cleanup instruction when any reported problem requires it."""

    if any(problem in CLEANUP for problem in problems):
        return run.unverified_fix(EVAL_IDENTITY.username)
    return None


class ManagedTurns:
    """One signed-in API frontend session for a suite's managed turns."""

    def __init__(
        self,
        turn_access: access.TurnAccess,
        *,
        cases: Path,
        repeat: int,
        stream: bool,
        model: str = GENERAL_MODEL_ID,
        rendered_dir: PathLike = run.PRODUCTION_RENDERED_DIR,
    ) -> None:
        self._driver = run.ApiTurnDriver(
            turn_access.client_factory, turn_access.password, model=model, rendered_dir=rendered_dir
        )
        self._spec = run.RunSpec(
            cases=cases,
            repeat=repeat,
            stream=stream,
            out=None,
            force=False,
            dry_run=False,
            sentinel=turn_access.sentinel,
            model=model,
        )

    def signin(self) -> str:
        """Sign in and return the frontend's opening detail."""

        return self._driver.signin()

    @property
    def client(self) -> run.Client:
        """The signed-in frontend client."""

        return self._driver.client

    def prompt_text(self, case: cases.Case) -> str:
        """Return the tagged prompt the harness sends for this case."""

        return session.prompt_text(case.id, self._spec.sentinel, case.prompt)

    def turn(self, case: cases.Case, *, row_name: str, prompt: str | None = None) -> run.TurnRow:
        """Make one frontend turn with the harness's fixed suite arguments."""

        return run.frontend_turn(
            self._spec,
            client=self.client,
            driver=self._driver,
            guardrail=guardrail,
            case=case,
            session_number=1,
            row_name=row_name,
            now=lambda: datetime.now(UTC),
            monotonic=time.monotonic,
            prompt=prompt,
        )
