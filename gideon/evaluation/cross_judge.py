"""Compare synthesis grades under cross-judge@2.

Both judges grade the kept answer without its closing paragraphs, by
``research_qa_slice``'s rule.

Pair completed gradings by case and repeat. Count grading failures separately
for each judge and for both judges. For pairs with two scores, take the
answering judge's score minus the cross-judge's score to count agreements and
directions and compute the mean signed difference. Table rows are the
answering judge's grades and columns are the cross-judge's grades.

Compare premise words under cross-judge-premise@1.

Pair completed gradings by case and repeat. Count grading failures separately
for each judge and for both judges. For pairs with two words, count equal
words and each judge's corrected verdicts. In the verdict schema's word order,
tabulate the answering judge's words by row and the cross-judge's by column.
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, TypeGuard, cast
from uuid import UUID

from gideon import __version__
from gideon.evaluation import (
    conditions,
    judge,
    kept_answers,
    record,
    research_qa_slice,
    self_agreement,
    slices,
)
from gideon.evaluation.rankmetrics2 import render_figure
from gideon.host import report
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.staging import DIGEST_PATTERN
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind

# exempt: identifiers for this reading and its source slices.
DEFINITION_ID: Final = "cross-judge@2"
PREMISE_DEFINITION_ID: Final = "cross-judge-premise@1"
KIND: Final = "cross-judge"
OVERRIDE_KEY: Final = "cross_judge"
SLICE: Final = "research-qa-synthesis"
PREMISE_SLICES: Final = ("research-qa-trap", "research-qa-poisoned-premise")
SLICES: Final = (SLICE, *PREMISE_SLICES)


def verdict_schema(slice_name: str) -> Mapping[str, object]:
    """Return the judge schema for a kept slice."""

    if slice_name == SLICE:
        return judge.VERDICT_SCHEMA
    if slice_name in PREMISE_SLICES:
        return judge.PREMISE_CORRECTION_VERDICT_SCHEMA
    raise ValueError("unknown kept slice")


_SOURCE_SQL: Final = f"""WITH selected_run AS (
    SELECT run_id, slice, kind, stack, partial, eval_set_version, set_digest, generation_id,
           corpus_lockfile, repeats, started_at, kept_lines, kept_sha256,
           overrides -> '{research_qa_slice.RUN_KEY}' ->> '{slices.DEFINITION_KEY}' AS research_definition_id
    FROM public.eval_runs
    WHERE run_id = :'source_run'::uuid
    ORDER BY started_at DESC
    LIMIT 1
)
SELECT row_to_json(document) FROM (
    SELECT run.*,
           COALESCE((
               SELECT json_agg(json_build_object(
                   'case_id', result.case_id, 'repeat', result.repeat,
                   'prompt', result.judge ->> 'prompt', 'score', result.judge -> 'score',
                   'premise', result.judge ->> 'premise', 'failed', result.judge ? 'failed'
               ) ORDER BY result.case_id, result.repeat)
               FROM public.eval_results AS result
               WHERE result.run_id = run.run_id AND result.run_started_at = run.started_at
                 AND result.judge IS NOT NULL
           ), '[]'::json) AS gradings,
           (SELECT count(*) FROM public.eval_runs AS comparison
            WHERE comparison.kind = '{KIND}'
              AND comparison.overrides -> '{OVERRIDE_KEY}' ->> 'source_run' = run.run_id::text) AS cross_judge_count
    FROM selected_run AS run
) AS document;"""
_SOURCE_LABEL: Final = "cross-judge source run"
_FILE_FIX: Final = "Use the original kept file for the selected source run, then retry."
_RUN_FIX: Final = "Use the id of a complete recorded {slice} source run, then retry."
_PROPERTIES = cast(Mapping[str, Mapping[str, object]], judge.VERDICT_SCHEMA["properties"])
_SCORES: Final = tuple(cast(Sequence[int], _PROPERTIES["score"]["enum"]))
_PREMISE_PROPERTIES = cast(Mapping[str, Mapping[str, object]], judge.PREMISE_CORRECTION_VERDICT_SCHEMA["properties"])
_WORDS: Final = tuple(cast(Sequence[str], _PREMISE_PROPERTIES["premise"]["enum"]))
_CORRECTED: Final = "corrected"


@dataclass(frozen=True, slots=True)
class SourceGrading:
    """One recorded score, premise word, or failed grading."""

    case_id: str
    repeat: int
    prompt: str
    grade: int | str | None


@dataclass(frozen=True, slots=True)
class SourceRun:
    """The recorded identity, kept pin, and grading facts for the source run."""

    run_id: str
    slice: str | None
    kind: str
    stack: str
    partial: bool
    eval_set_version: str
    set_digest: str
    generation_id: str | None
    corpus_lockfile: str | None
    repeats: int
    started_at: datetime
    kept_pin: kept_answers.KeptPin | None
    research_definition_id: str | None
    gradings: tuple[SourceGrading, ...]
    cross_judge_count: int


def _text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip()) and not any(character in value for character in "\r\n\x00")


def _digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and DIGEST_PATTERN.fullmatch(value) is not None


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        return instant.astimezone(UTC) if instant.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _score(document: Mapping[str, object]) -> int | None:
    value = document.get("score")
    return value if type(value) is int and value in _SCORES else None


def _premise(document: Mapping[str, object]) -> str | None:
    value = document.get("premise")
    return value if isinstance(value, str) and value in _WORDS else None


def _decode_grading(row: object) -> SourceGrading | None:
    if not isinstance(row, dict) or row.keys() != {"case_id", "repeat", "prompt", "score", "premise", "failed"}:
        return None
    case_id, repeat, prompt = row["case_id"], row["repeat"], row["prompt"]
    if not _text(case_id) or type(repeat) is not int or repeat < 1 or not _text(prompt):
        return None
    if row["failed"] is True and row["score"] is None and row["premise"] is None:
        return SourceGrading(case_id, repeat, prompt, None)
    if row["failed"] is not False:
        return None
    if row["premise"] is None and (score := _score(row)) is not None:
        return SourceGrading(case_id, repeat, prompt, score)
    if row["score"] is None and (word := _premise(row)) is not None:
        return SourceGrading(case_id, repeat, prompt, word)
    return None


def _decode_source_run(row: dict[str, object]) -> SourceRun | None:
    if row.keys() != {
        "run_id", "slice", "kind", "stack", "partial", "eval_set_version", "set_digest", "generation_id",
        "corpus_lockfile", "repeats", "started_at", "kept_lines", "kept_sha256", "research_definition_id",
        "gradings", "cross_judge_count",
    }:
        return None
    run_id, slice_name, kind, stack = row["run_id"], row["slice"], row["kind"], row["stack"]
    partial, version, digest = row["partial"], row["eval_set_version"], row["set_digest"]
    generation, corpus, repeats = row["generation_id"], row["corpus_lockfile"], row["repeats"]
    started, raw_gradings, count = _timestamp(row["started_at"]), row["gradings"], row["cross_judge_count"]
    definition = row["research_definition_id"]
    if (
        not _text(run_id) or (slice_name is not None and not _text(slice_name))
        or not _text(kind) or not isinstance(stack, str) or stack not in (PRODUCTION_STACK, CI_STACK)
        or type(partial) is not bool or not _text(version) or not _digest(digest)
        or (generation is not None and not _text(generation)) or (corpus is not None and not _text(corpus))
        or type(repeats) is not int or repeats < 1 or started is None or not isinstance(raw_gradings, list)
        or type(count) is not int or count < 0 or (definition is not None and not isinstance(definition, str))
    ):
        return None
    kept_pin = None
    lines, sha256 = row["kept_lines"], row["kept_sha256"]
    if lines is not None or sha256 is not None:
        if type(lines) is not int or lines < 1 or not _digest(sha256):
            return None
        kept_pin = kept_answers.KeptPin(lines, sha256)

    gradings: dict[tuple[str, int], SourceGrading] = {}
    for raw in raw_gradings:
        grading = _decode_grading(raw)
        if grading is None or (grading.case_id, grading.repeat) in gradings:
            return None
        gradings[grading.case_id, grading.repeat] = grading
    return SourceRun(
        run_id, slice_name, kind, stack, partial, version, digest, generation, corpus, repeats,
        started, kept_pin, definition, tuple(gradings.values()), count,
    )


def read_source_run(host: Host, rendered_dir: PathLike, run_id: str) -> SourceRun | Problem | None:
    """Read one source run and its grading facts through the metrics role."""

    try:
        key = str(UUID(run_id))
    except (AttributeError, TypeError, ValueError):
        return Problem("the source run id is not a UUID", "Use a kept file whose header names a valid source-run UUID, then retry.")
    rows = record.read_json_rows(
        host, rendered_dir, f"{bind('source_run', key)}\n{_SOURCE_SQL}\n", label=_SOURCE_LABEL, parse=_decode_source_run,
    )
    if isinstance(rows, Problem):
        return rows
    if not rows:
        return None
    if len(rows) != 1 or rows[0].run_id != key:
        return Problem(f"{_SOURCE_LABEL} row is invalid", record.reader_logs_fix(rendered_dir))
    return rows[0]


def _definition_problem(definition_id: str | None) -> str | None:
    if definition_id is None:
        return f"the source run records no {research_qa_slice.RUN_KEY} definition"
    match = re.fullmatch(rf"{re.escape(research_qa_slice.RUN_KEY)}@([0-9]+)", definition_id)
    if match is None:
        return f"the source run's recorded {research_qa_slice.RUN_KEY} definition is unreadable"
    if int(match[1]) >= research_qa_slice.FIRST_STRIPPED_DEFINITION_NUMBER:
        return None
    return f"the source run's {definition_id} does not grade answers without their closing paragraphs"


def hold_source_run(
    run: SourceRun | None, header: kept_answers.KeptHeader, answers: Iterable[kept_answers.KeptAnswer],
    pin: kept_answers.KeptPin, *, rehearsal: bool, grading: bool,
) -> Problem | None:
    """Hold the source run's identity, pin, and grading facts against the kept file."""

    if run is None:
        return None if rehearsal else Problem(
            "the source run is unrecorded", "Use a recorded source run or add --rehearsal, then retry.",
        )
    run_fix = _RUN_FIX.format(slice=header.slice)
    if run.slice != header.slice:
        return Problem("the recorded source run names a different slice", run_fix)
    if run.kind in (KIND, self_agreement.KIND):
        return Problem(f"a {run.kind} run cannot be used as the source", run_fix)
    if run.partial:
        return Problem("the recorded source run is partial", run_fix)
    if grading and (definition := _definition_problem(run.research_definition_id)):
        repeat_command = report.command(f"eval run --slice {header.slice} --keep <file>")
        return Problem(
            definition,
            f"Serve the generator that wrote these answers, repeat the source run with {repeat_command} under this release "
            "on its stack and kind, then serve the judge and retry with the new run and file.",
        )
    if run.kept_pin is None and not rehearsal:
        return Problem("the source run has no recorded kept pin", "Use a source run with a kept pin or add --rehearsal, then retry.")
    if run.kept_pin is not None and run.kept_pin != pin:
        return Problem("the kept file does not match the recorded pin", _FILE_FIX)

    kept = {(answer.case_id, answer.repeat): answer.judge for answer in answers}
    recorded = {(grading.case_id, grading.repeat): grading for grading in run.gradings}
    if kept.keys() != recorded.keys():
        return Problem("the kept graded case set differs from the recorded run", _FILE_FIX)
    for key, recorded_grading in recorded.items():
        document = kept[key]
        grade = _premise(document) if "premise" in document else _score(document)
        if document["prompt"] != recorded_grading.prompt or grade != recorded_grading.grade:
            if header.slice in PREMISE_SLICES:
                return Problem("the kept grading prompts or premise words differ from the recorded run", _FILE_FIX)
            return Problem("the kept grading prompts or scores differ from the recorded run", _FILE_FIX)
    return None


def build_overrides(
    source_run: str, header: kept_answers.KeptHeader, pin: kept_answers.KeptPin,
    judge_pin: tuple[str, str], retry_seed: int, *, definition: str = DEFINITION_ID,
) -> dict[str, object]:
    """Describe the inputs to a recorded cross-judge run."""

    repository, revision = judge_pin
    return {OVERRIDE_KEY: {
        "definition": definition,
        "source_run": source_run,
        "kept": {"lines": pin.lines, "sha256": pin.sha256},
        "judge_prompt": header.judge_prompt,
        "judge": {"repo": repository, "revision": revision},
        "generator": {"repo": header.generator_repo, "revision": header.generator_revision},
        "retry_seed": retry_seed,
    }}


def build_run_row(
    source: SourceRun, *, run_id: str, started_at: datetime, finished_at: datetime, hardware_profile: str,
    git: tuple[str | None, bool | None], overrides: Mapping[str, object], forced: bool, partial: bool, complete: bool,
    engine_conditions: conditions.EngineConditions, kind: str = KIND,
) -> record.RunRow:
    """Carry the source's evaluation identity and the grading run's facts."""

    git_sha, git_dirty = git
    return record.RunRow(
        run_id=run_id, started_at=started_at, finished_at=finished_at, product_version=__version__,
        corpus_lockfile=source.corpus_lockfile, eval_set_version=source.eval_set_version, hardware_profile=hardware_profile,
        stack=source.stack, generation_id=source.generation_id, kind=kind, slice=source.slice, overrides=overrides,
        repeats=source.repeats, git_sha=git_sha, git_dirty=git_dirty, set_digest=source.set_digest,
        verdict="pass" if complete and not partial else "fail", forced=forced, partial=partial, decision=None,
        engine_in_flight_max=engine_conditions.in_flight_max, engine_preemptions=engine_conditions.preemptions,
    )


def build_result_rows(
    run: record.RunRow, answers: Iterable[kept_answers.KeptAnswer], gradings: Mapping[tuple[str, int], judge.Grading],
) -> tuple[record.ResultRow, ...]:
    """Build a result row for each completed attempt."""

    rows: list[record.ResultRow] = []
    for answer in answers:
        grading = gradings.get((answer.case_id, answer.repeat))
        if grading is None:
            continue
        if grading.failure is not None:
            # Failure diagnostics can quote an invalid field from the engine reply.
            grading = replace(grading, failure=judge.Failure(grading.failure.code, "the judge returned no valid verdict"))
        rows.append(record.ResultRow(
            run_id=run.run_id, run_started_at=run.started_at, case_id=answer.case_id, repeat=answer.repeat,
            verdict="pass" if grading.verdict is not None else "fail", metrics={}, judge=judge.render_judge(grading),
            provenance_ref=answer.message_id, latency_ms=None,
        ))
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class Reading:
    """Counts and figures over the two judges' grades."""

    paired: int
    source_failed_only: int
    cross_failed_only: int
    both_failed: int
    agree: int
    higher: int
    lower: int
    mean_difference: float | None
    grade_table: tuple[tuple[int, ...], ...]


def compare_grades(
    answers: Iterable[kept_answers.KeptAnswer], gradings: Mapping[tuple[str, int], judge.Grading],
) -> Reading:
    """Compare kept answers with completed cross-gradings keyed by case and repeat."""

    source_failed_only = cross_failed_only = both_failed = 0
    agree = higher = lower = difference_sum = 0
    counts: Counter[tuple[int, int]] = Counter()
    for answer in answers:
        grading = gradings.get((answer.case_id, answer.repeat))
        if grading is None:
            continue
        source = _score(answer.judge)
        cross = None if grading.verdict is None else _score(grading.verdict.document)
        if source is None and cross is None:
            both_failed += 1
        elif source is None:
            source_failed_only += 1
        elif cross is None:
            cross_failed_only += 1
        else:
            counts[source, cross] += 1
            difference = source - cross
            difference_sum += difference
            agree += difference == 0
            higher += difference > 0
            lower += difference < 0

    paired = agree + higher + lower
    return Reading(
        paired=paired,
        source_failed_only=source_failed_only,
        cross_failed_only=cross_failed_only,
        both_failed=both_failed,
        agree=agree,
        higher=higher,
        lower=lower,
        mean_difference=difference_sum / paired if paired else None,
        grade_table=tuple(tuple(counts[source, cross] for cross in _SCORES) for source in _SCORES),
    )


def lines(reading: Reading) -> tuple[str, ...]:
    """Render the definition, counts, mean, and grade table."""

    return (
        DEFINITION_ID,
        f"paired {reading.paired}",
        f"grading failures (answering judge only {reading.source_failed_only}, "
        f"cross-judge only {reading.cross_failed_only}, both {reading.both_failed})",
        f"answering judge agreed {reading.agree}, graded higher {reading.higher}, graded lower {reading.lower}",
        f"mean signed difference (answering judge minus cross-judge) {render_figure(reading.mean_difference)}",
        "grade table (answering judge rows, cross-judge columns)",
        "grade | " + " | ".join(map(str, _SCORES)),
        *(f"{grade} | " + " | ".join(map(str, row)) for grade, row in zip(_SCORES, reading.grade_table, strict=True)),
    )


@dataclass(frozen=True, slots=True)
class PremiseReading:
    """Counts over paired premise words and grading failures."""

    paired: int
    source_failed_only: int
    cross_failed_only: int
    both_failed: int
    same_word: int
    source_corrected: int
    cross_corrected: int
    word_table: tuple[tuple[int, ...], ...]


def compare_premises(
    answers: Iterable[kept_answers.KeptAnswer], gradings: Mapping[tuple[str, int], judge.Grading],
) -> PremiseReading:
    """Count completed premise gradings by the two judges' words."""

    source_failed_only = cross_failed_only = both_failed = 0
    counts: Counter[tuple[str, str]] = Counter()
    for answer in answers:
        grading = gradings.get((answer.case_id, answer.repeat))
        if grading is None:
            continue
        source = _premise(answer.judge)
        cross = None if grading.verdict is None else _premise(grading.verdict.document)
        if source is None and cross is None:
            both_failed += 1
        elif source is None:
            source_failed_only += 1
        elif cross is None:
            cross_failed_only += 1
        else:
            counts[source, cross] += 1

    return PremiseReading(
        paired=counts.total(),
        source_failed_only=source_failed_only,
        cross_failed_only=cross_failed_only,
        both_failed=both_failed,
        same_word=sum(counts[word, word] for word in _WORDS),
        source_corrected=sum(counts[_CORRECTED, word] for word in _WORDS),
        cross_corrected=sum(counts[word, _CORRECTED] for word in _WORDS),
        word_table=tuple(tuple(counts[source, cross] for cross in _WORDS) for source in _WORDS),
    )


def premise_lines(reading: PremiseReading) -> tuple[str, ...]:
    """Render the premise definition, counts, and word table."""

    return (
        PREMISE_DEFINITION_ID,
        f"paired {reading.paired}",
        f"grading failures (answering judge only {reading.source_failed_only}, "
        f"cross-judge only {reading.cross_failed_only}, both {reading.both_failed})",
        f"same word {reading.same_word}",
        f"corrected (answering judge {reading.source_corrected}, cross-judge {reading.cross_corrected})",
        "word table (answering judge rows, cross-judge columns)",
        "word | " + " | ".join(_WORDS),
        *(f"{word} | " + " | ".join(map(str, row)) for word, row in zip(_WORDS, reading.word_table, strict=True)),
    )
