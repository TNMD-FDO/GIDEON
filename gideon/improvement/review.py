"""Review kept rated turns at a terminal and adopt questions in the reviewer's words."""

import argparse
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol, TextIO

from gideon.host import agentsession, backuplock, report, site
from gideon.host.report import Problem
from gideon.host.sysio import LockingHost, PathLike, RealHost
from gideon.improvement import candidatesfile, keptreview, turnjoin

COMMAND_PATH: Final = "feedback review"
_TERMINAL_FIX: Final = "Run the review at a terminal on the box, outside any agent session."
_SITE_FIX: Final = "Correct the site file, then retry."
_CHOICES: Final = "Enter e to write a question, r to reject, s to skip, or q to quit."


class ReviewHost(candidatesfile.CandidatesHost, LockingHost, Protocol):
    """Host operations for the candidates file and the sitting's lock."""


class _EndReview(Exception):
    """The reviewer quit or stopped supplying input."""


def _refuse(problem: Problem) -> int:
    print(report.refusal(COMMAND_PATH, problem.problem, problem.fix), file=sys.stderr)
    return 1


@dataclass(slots=True, repr=False)
class _Sitting:
    host: ReviewHost
    stdin: TextIO
    stdout: TextIO
    rendered_dir: PathLike
    candidates_path: PathLike
    reviewer: str
    timezone: str
    now: Callable[[], float]
    reviewed: Counter[str] = field(default_factory=Counter, init=False)
    skipped: int = field(default=0, init=False)
    blocks_written: int = field(default=0, init=False)
    keepers_without_record: int = field(default=0, init=False)
    keepers_without_evidence: int = field(default=0, init=False)

    def _prompt(self, message: str) -> str:
        try:
            print(message, file=self.stdout, flush=True)
            answer = self.stdin.readline()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if not answer:
            print(file=self.stdout)
            raise _EndReview
        return answer.removesuffix("\r\n") if answer.endswith("\r\n") else answer.removesuffix("\n")

    def _acknowledge(self, missing: tuple[keptreview.MissingBlock, ...]) -> Problem | None:
        dates = Counter(block.adopted_on for block in missing)
        counts = ", ".join(f"{day.isoformat()} ({count})" for day, count in sorted(dates.items()))
        print(
            f"The candidates file is missing {len(missing)} adopted blocks. Adoptions by date were {counts}.",
            file=self.stdout,
        )
        print(
            "A review may have stopped before writing the block, the file may have been restored from an older "
            "copy, or someone may have removed a block by hand. The adopted words were kept only in the file. "
            "Turns that can still be reviewed appear below with a notice.",
            file=self.stdout,
        )
        while self._prompt("Press Enter to acknowledge the missing blocks."):
            pass
        return keptreview.remove_adopted_blocks(self.host, self.rendered_dir, [block.block_id for block in missing])

    def _display(
        self, turn: keptreview.WaitingTurn, position: int, total: int, record: turnjoin.TurnRecord | None,
    ) -> None:
        rated_at = datetime.fromtimestamp(turn.created_at, UTC).isoformat().replace("+00:00", "Z")
        reason = candidatesfile.display_text(turn.reason) if turn.thumb == "down" and turn.reason else "none"
        print(
            f"Turn {position} of {total} | {turn.thumb} | down reason {reason} | {rated_at} | {turn.rating_id}",
            file=self.stdout,
        )
        no_record = "No turn record for this rating."
        if turn.thumb == "down":
            refusal = turnjoin.read_refusal(record)
            if not refusal.joined:
                print(no_record, file=self.stdout)
            elif refusal.family is not None:
                print(f"The turn record shows a guardrail refusal, family {refusal.family}.", file=self.stdout)
        if turn.review is not None and turn.reviewed_at is not None:
            print(f"Previous review {turn.review} on {turn.reviewed_at[:10]} UTC.", file=self.stdout)
        if turn.wait_reason is keptreview.WaitReason.MISSING_BLOCK:
            print(
                "The adopted question is missing from the candidates file, as can happen after a restore. "
                "Write it again or reject the turn.",
                file=self.stdout,
            )
        if turn.thumb == "up":
            if record is None:
                print(no_record, file=self.stdout)
            elif not record.chunk_ids:
                print("The turn record holds no evidence.", file=self.stdout)
            else:
                print(f"The turn record holds {len(record.chunk_ids)} source IDs.", file=self.stdout)
        for label, text in (("Question", turn.question), ("Answer", turn.answer)):
            print(label, file=self.stdout)
            print("(absent)" if text is None else candidatesfile.display_text(text, multiline=True), file=self.stdout)

    def _edit(self, turn: keptreview.WaitingTurn, source_ids: tuple[str, ...]) -> tuple[str, str] | None:
        while True:
            line = self._prompt("Write the question on one line in your own words. Enter alone goes back.")
            if line == "":
                return None
            reason = candidatesfile.check_question(line, question=turn.question, answer=turn.answer)
            if reason is None:
                break
            print(reason, file=self.stdout)

        block_id = candidatesfile.new_block_id()
        on = candidatesfile.office_date(self.timezone, self.now())
        block = candidatesfile.format_block(self.reviewer, on, line.strip(), block_id, source_ids=source_ids)
        print(block, end="", file=self.stdout)
        while True:
            answer = self._prompt("Press Enter to write the block or b to go back.")
            if answer == "":
                return block_id, block
            if answer == "b":
                return None

    def _interrupted(self, written: list[str]) -> Problem:
        if "file" in written:
            detail = "after the block was written to the candidates file, so the verdict may not be recorded"
        elif "ledger" in written:
            detail = "after the block's ledger row and before or during its append, so the block may be missing"
        elif "adopting" in written:
            detail = "while the block's ledger row was being written, before its append and before any verdict"
        else:
            detail = "while the verdict was being recorded, so it may not be recorded"
        return Problem(
            f"the review was interrupted {detail}",
            "Run the review again: a turn whose verdict was not recorded waits, and a missing block is named.",
        )

    def _append(self, block_id: str, block: str, written: list[str]) -> Problem | None:
        problem = keptreview.record_adopted_block(self.host, self.rendered_dir, block_id)
        if problem is not None:
            return problem
        written.append("ledger")
        problem = candidatesfile.append_block(self.host, block, self.candidates_path)
        if problem is not None:
            removal = keptreview.remove_adopted_blocks(self.host, self.rendered_dir, (block_id,))
            if removal is not None:
                return Problem(
                    f"{problem.problem}. The block ledger entry could not be removed.",
                    f"{problem.fix} {removal.fix}",
                )
            return problem
        written.append("file")
        self.blocks_written += 1
        return None

    def _verdict(
        self, turn: keptreview.WaitingTurn, verdict: str, *, block_id: str | None = None, source_count: int = 0,
    ) -> Problem | None:
        result = keptreview.write_verdict(self.host, self.rendered_dir, turn, verdict, block_id=block_id)
        if isinstance(result, Problem):
            if block_id is not None:
                return Problem(f"{result.problem}. The block was written and the turn still waits.", result.fix)
            return result
        if result is keptreview.VerdictResult.NOT_RECORDED:
            detail = (
                f"{verdict} for {turn.rating_id} was not recorded. The turn changed, was reviewed, or left. "
                "A changed turn will be shown again."
            )
            if block_id is not None:
                detail += f" The block stays in the candidates file with {source_count} source IDs."
            print(detail, file=self.stdout)
            return None
        self.reviewed[verdict] += 1
        detail = f"{verdict} {turn.rating_id}"
        if block_id is not None:
            detail += f" (block written, {source_count} source IDs)"
        print(detail, file=self.stdout)
        return None

    def _review_turn(self, turn: keptreview.WaitingTurn, record: turnjoin.TurnRecord | None) -> Problem | None:
        while True:
            match self._prompt(_CHOICES).strip():
                case "q":
                    raise _EndReview
                case "s":
                    self.skipped += 1
                    return None
                case "r":
                    try:
                        return self._verdict(turn, "rejected")
                    except KeyboardInterrupt:
                        return self._interrupted([])
                case "e":
                    source_ids = record.chunk_ids if turn.thumb == "up" and record is not None else ()
                    draft = self._edit(turn, source_ids)
                    if draft is None:
                        continue
                    block_id, block = draft
                    # An interrupt between the writes is reported, never a quiet summary.
                    written: list[str] = ["adopting"]
                    try:
                        problem = self._append(block_id, block, written)
                        if problem is not None:
                            return problem
                        if turn.thumb == "up" and not source_ids:
                            if record is None:
                                self.keepers_without_record += 1
                            else:
                                self.keepers_without_evidence += 1
                        return self._verdict(turn, "edited", block_id=block_id, source_count=len(source_ids))
                    except KeyboardInterrupt:
                        return self._interrupted(written)

    def run(self) -> int:
        block_ids = candidatesfile.read_block_ids(self.host, self.candidates_path)
        if isinstance(block_ids, Problem):
            return _refuse(block_ids)
        queue = keptreview.read_queue(self.host, self.rendered_dir, block_ids)
        if isinstance(queue, Problem):
            return _refuse(queue)
        missing = keptreview.read_missing_blocks(self.host, self.rendered_dir, block_ids)
        if isinstance(missing, Problem):
            return _refuse(missing)
        records = turnjoin.read_records(
            self.host, self.rendered_dir, (turn.message_id for turn in queue.turns if turn.message_id is not None),
        )
        if isinstance(records, Problem):
            return _refuse(records)

        total = len(queue.turns)
        try:
            if missing:
                problem = self._acknowledge(missing)
                if problem is not None:
                    return _refuse(problem)
            for position, turn in enumerate(queue.turns, 1):
                record = turnjoin.match_record(records, turn.message_id, turn.chat_id)
                self._display(turn, position, total, record)
                problem = self._review_turn(turn, record)
                if problem is not None:
                    return _refuse(problem)
        except _EndReview:
            pass
        except KeyboardInterrupt:
            # An interrupt outside a prompt ends the sitting as q does.
            print(file=self.stdout)
        unrecorded = total - self.reviewed.total()
        print(
            f"Review summary: {self.reviewed['edited']} edited, {self.reviewed['rejected']} rejected, "
            f"{self.skipped} skipped, {unrecorded} without a verdict this sitting, "
            f"{self.blocks_written} blocks written, "
            f"keepers without sources ({self.keepers_without_record} no turn record, "
            f"{self.keepers_without_evidence} no evidence), "
            f"{queue.unreadable} unreadable rows.",
            file=self.stdout,
        )
        return 0


def run_review(
    args: argparse.Namespace,
    *,
    host: ReviewHost | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    is_terminal: Callable[[], bool] | None = None,
    in_session: Callable[[], bool] | None = None,
    rendered_dir: PathLike = "/etc/gideon/rendered",
    site_path: PathLike = "/etc/gideon/site.yaml",
    candidates_path: PathLike = candidatesfile.CANDIDATES_PATH,
    now: Callable[[], float] = time.time,
) -> int:
    """Check the operator and host before holding the lock for one review sitting."""

    try:
        io = RealHost() if host is None else host
        stdin = sys.stdin if stdin is None else stdin
        stdout = sys.stdout if stdout is None else stdout
        if io.geteuid() != 0:
            return _refuse(Problem("root is required", report.root_fix(f"{COMMAND_PATH} --reviewer <role-id>")))
        terminal = (stdin.isatty() and stdout.isatty()) if is_terminal is None else is_terminal()
        if not terminal:
            return _refuse(Problem("the review needs terminal input and output", _TERMINAL_FIX))
        active_session = agentsession.in_agent_session(io) if in_session is None else in_session()
        if active_session:
            return _refuse(Problem("the review cannot run from an agent session", _TERMINAL_FIX))
        reviewer = getattr(args, "reviewer", None)
        if not isinstance(reviewer, str) or candidatesfile.ROLE_PATTERN.fullmatch(reviewer) is None:
            return _refuse(Problem("the reviewer role ID is invalid", "Use a role ID such as CSA-1."))
        loaded = site.load_site(Path(site_path), host=io)
        if loaded.errors or loaded.config is None:
            return _refuse(Problem(site.render_errors(loaded.errors), _SITE_FIX))
        problem = candidatesfile.check_state(io, candidates_path)
        if problem is not None:
            return _refuse(problem)

        lock = backuplock.REVIEW_LOCK
        claim = backuplock.claim(
            io, command=report.command_name(COMMAND_PATH), now=datetime.fromtimestamp(now(), UTC), lock=lock,
        )
        if claim.refusal is not None:
            return _refuse(Problem(claim.refusal.detail, claim.refusal.fix))
        if not claim.taken:
            return _refuse(Problem("a review sitting is already open in this process", lock.wait_fix))
        try:
            return _Sitting(
                io, stdin, stdout, rendered_dir, candidates_path, reviewer, loaded.config.office.timezone, now,
            ).run()
        finally:
            backuplock.release_claim(io, claim, lock=lock)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001  # Never echo a transcript in an error.
        return _refuse(Problem(f"internal error: {type(exc).__name__}", "Retry the review or report the error class."))
