"""Check kept paths, collect graded Research turns, and publish a pinned kept answers file."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

from gideon import __version__
from gideon.evaluation import kept_answers, pool_coordinates, sampling, span_grounding
from gideon.host import backupset, report
from gideon.host.sysio import Host, PathLike

if TYPE_CHECKING:
    from gideon.evaluation.research_door import Passage
    from gideon.evaluation.results import CaseResult

_KEPT_PATH_FIX: Final = "Name an absolute kept file outside backup roots, the install home, and every checkout, then retry."


def kept_path(io: Host, path: Path, checkout: Path) -> Path | report.Problem:
    """Resolve an absolute path outside backup roots and checkouts."""

    if not path.is_absolute():
        return report.Problem("the kept path must be absolute", _KEPT_PATH_FIX)
    try:
        resolved = path.resolve()
        if backupset.under_excluded_root(resolved, checkout):
            return report.Problem("the kept path is inside a backup root, staging, or the install home", _KEPT_PATH_FIX)
        if backupset.inside_checkout(resolved, io):
            return report.Problem("the kept path is inside a checkout", _KEPT_PATH_FIX)
    except (OSError, RuntimeError, ValueError):
        return report.Problem("the kept path could not be checked", _KEPT_PATH_FIX)
    return resolved


def new_kept_path(io: Host, path: Path, checkout: Path) -> Path | report.Problem:
    """Check a new kept file name and resolve the directory that will hold it."""

    if not path.is_absolute():
        return kept_path(io, path, checkout)
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, ValueError):
        return report.Problem("the kept path could not be checked", _KEPT_PATH_FIX)
    else:
        return report.Problem("the kept target is already occupied", "Name a new file with --keep <file>, then retry.")

    try:
        directory = path.parent.resolve(strict=True)
        if directory.is_dir():
            target = directory / path.name
            checked = kept_path(io, target, checkout)
            # Keep the final name so publication can refuse an entry that appeared after lstat.
            return checked if isinstance(checked, report.Problem) else target
    except (FileNotFoundError, NotADirectoryError):
        pass
    except (OSError, RuntimeError, ValueError):
        return report.Problem("the kept path could not be checked", _KEPT_PATH_FIX)
    return report.Problem(
        "the kept file's directory does not exist", "Name a new file in an existing directory with --keep <file>, then retry.",
    )


@dataclass(frozen=True, slots=True)
class KeptTurn:
    """The texts and identity of a single graded Research turn."""

    case_id: str
    message_id: str
    question: str = field(repr=False)
    reference: str = field(repr=False)
    answer: str = field(repr=False)
    passages: tuple[Passage, ...] = field(repr=False)
    claim_texts: Mapping[int, str] = field(default_factory=dict, repr=False)


@dataclass(slots=True)
class Collector:
    """Hold one graded turn per case for a run's resolved kept file path."""

    path: Path
    turns: dict[str, KeptTurn] = field(default_factory=dict, init=False)
    duplicates: int = field(default=0, init=False)

    def __repr__(self) -> str:
        return f"Collector(turns={len(self.turns)}, duplicates={self.duplicates})"

    def collect(self, turn: KeptTurn) -> None:
        """Take a graded turn, counting any additional hand-over for its case."""

        if turn.case_id in self.turns:
            self.duplicates += 1
        else:
            self.turns[turn.case_id] = turn


@dataclass(frozen=True, slots=True)
class KeepOutcome:
    """The published file's pin and the identity of its answering generator."""

    pin: kept_answers.KeptPin
    generator_repo: str
    generator_revision: str


def _kept_answer(
    row: CaseResult, turn: KeptTurn, captions: Mapping[str, str], reading: span_grounding.Reading | None,
) -> kept_answers.KeptAnswer:
    assert row.judge is not None
    passages = tuple(
        kept_answers.KeptPassage(
            passage.number, passage.chunk_id, passage.doc_id, captions[passage.chunk_id], passage.text, passage.attribution,
        )
        for passage in sorted(turn.passages, key=lambda passage: passage.number)
    )
    support = None if reading is None else kept_answers.KeptSupport(
        span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID,
        tuple(
            kept_answers.KeptClaim(claim.ordinal, claim.passages, claim.result, turn.claim_texts[claim.ordinal])
            for claim in reading.claims
        ),
    )
    return kept_answers.KeptAnswer(
        row.case_id, row.repeat, turn.message_id, turn.question, turn.reference, turn.answer, passages, row.judge, support,
    )


def write(
    collector: Collector, rows: Sequence[CaseResult], *, run_id: str, slice_name: str,
    judge_prompt_id: str, generation: str, host: Host, production_dir: PathLike, turns_dir: PathLike,
    checkout: Path, retry_command: str,
) -> KeepOutcome | report.Problem:
    """Join the graded rows to their texts, resolve captions, and publish once.

    ``retry_command`` is the run's own command with the path as a placeholder,
    so a retry keeps the stack, generation, and arm the failed run used.
    """

    # The texts end with this process, so a failed keep is retried by a new run.
    retry = f"The run's texts are gone; start a new run with {report.command(retry_command)} at a new path."
    judged = [row for row in rows if row.judge is not None]
    if not judged:
        return report.Problem("no judged rows (0)", retry)

    case_ids = {row.case_id for row in judged}
    duplicates = collector.duplicates + len(judged) - len(case_ids)
    if duplicates:
        return report.Problem(f"duplicate graded turns or rows ({duplicates})", retry)
    missing_turns = case_ids - collector.turns.keys()
    if missing_turns:
        return report.Problem(f"judged rows without kept turns ({len(missing_turns)})", retry)
    missing_rows = collector.turns.keys() - case_ids
    if missing_rows:
        return report.Problem(f"kept turns without judged rows ({len(missing_rows)})", retry)
    joined = [(row, collector.turns[row.case_id]) for row in judged]
    differing_messages = sum(row.provenance_ref != turn.message_id for row, turn in joined)
    if differing_messages:
        return report.Problem(f"kept message ids differ from judged rows ({differing_messages})", retry)

    readings = [(row, turn, span_grounding.read_document(row.support)) for row, turn in joined]
    unreadable = sum(row.support is not None and reading is None for row, _, reading in readings)
    if unreadable:
        return report.Problem(f"unreadable kept support documents ({unreadable})", retry)
    differing_claims = sum(
        reading is not None and {claim.ordinal for claim in reading.claims} != turn.claim_texts.keys()
        for _, turn, reading in readings
    )
    if differing_claims:
        return report.Problem(f"kept claim ordinals differ from support documents ({differing_claims})", retry)

    generator = sampling.running_pin(
        host, production_dir, f"Check that the production generator is running and can be inspected. {retry}",
    )
    if isinstance(generator, report.Problem):
        return report.Problem(f"answering generator pin unread (1): {generator.problem}", generator.fix)
    generator_repo, generator_revision = generator

    chunk_ids = {passage.chunk_id for _, turn in joined for passage in turn.passages}
    facts = pool_coordinates.read_passage_facts(
        generation, chunk_ids, host, production_dir=production_dir, turns_dir=turns_dir,
    )
    if isinstance(facts, report.Problem):
        return report.Problem(f"caption facts read refused (1): {facts.problem}", f"{facts.fix} {retry}")
    missing_facts = sum(facts.get(chunk_id) is None for chunk_id in chunk_ids)
    if missing_facts:
        return report.Problem(
            f"chunks without caption facts ({missing_facts})", f"Restore the missing record facts. {retry}",
        )
    captions = {chunk_id: pool_coordinates.caption_for(fact) for chunk_id, fact in facts.items() if fact is not None}

    header = kept_answers.KeptHeader(
        kept_answers.FORMAT, run_id, slice_name, judge_prompt_id, __version__, generator_repo, generator_revision,
    )
    answers = [_kept_answer(row, turn, captions, reading) for row, turn, reading in readings]
    # The directory was resolved and checked before the first turn; a run takes
    # hours, so it is held again to that resolution and the path rule before the link.
    try:
        moved = collector.path.parent.resolve(strict=True) != collector.path.parent
    except (OSError, RuntimeError, ValueError):
        moved = True
    if moved or isinstance(kept_path(host, collector.path, checkout), report.Problem):
        return report.Problem("the kept file's directory changed during the run (1)", f"{_KEPT_PATH_FIX} {retry}")
    try:
        pin = kept_answers.write(collector.path, header, answers)
    except kept_answers.KeptWriteError as exc:
        for finding in exc.findings:
            print(finding, file=sys.stderr)
        return report.Problem(f"kept answers write refused ({len(exc.findings)} findings)", f"{exc.fix} {retry}")
    return KeepOutcome(pin, generator_repo, generator_revision)
