"""Compare recorded and regraded synthesis grades under judge-self-agreement@2.

This docstring is judge-self-agreement@2's one home. Landed definitions are
immutable, and a changed rule takes the next id.

A regrade is the answering generator's second grading of a kept answer using
the kept run's own judge prompt and inputs. It grades the kept answer without
its closing paragraphs, as the recorded grading read it. Pair gradings by case
and repeat over the answers the regrade attempted. A deadline leaves unattempted answers
outside the reading. Count pairs with no score on the recorded side alone,
on the regraded side alone, and on both sides separately.

Over pairs with two scores, report the share whose grades fall on the same
side of M18's cut, the count of exactly equal grades, and quadratic-weighted
kappa with recorded grades by rows. The share is undefined with no scored
pair. Count recorded gradings carrying retry_seed among attempted answers
alone, because those gradings were already sampled. Nothing reads these
figures: no gate, trigger, or board, and neither M18 nor the standing rule.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final
from uuid import UUID

from gideon.evaluation import kept_answers, panel_record, record, sampling
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind

# exempt: identifiers for the definition, run kind, overrides, and decodings.
DEFINITION_ID: Final = "judge-self-agreement@2"
KIND: Final = "self-agreement"
OVERRIDE_KEY: Final = "self_agreement"
SHIPPED: Final = "shipped"
SAMPLED: Final = "sampled"
DECODINGS: Final = (SHIPPED, SAMPLED)

_REGRADES_LABEL: Final = f"{KIND} regrades"
_REGRADES_SQL: Final = f"""WITH newest AS (
    SELECT DISTINCT ON (decoding) run_id, started_at, overrides -> '{OVERRIDE_KEY}' ->> 'decoding' AS decoding
    FROM public.eval_runs
    WHERE kind = '{KIND}' AND NOT partial
      AND overrides -> '{OVERRIDE_KEY}' ->> 'source_run' = :'source_run'
      AND overrides -> '{OVERRIDE_KEY}' ->> 'decoding' IN ({', '.join(repr(decoding) for decoding in DECODINGS)})
    ORDER BY decoding, started_at DESC, run_id DESC
)
SELECT row_to_json(document) FROM (
    SELECT run.run_id, run.decoding,
           COALESCE((
               SELECT json_agg(json_build_object(
                          'case_id', result.case_id, 'repeat', result.repeat,
                          'score', result.judge -> 'score', 'failed', result.judge ? 'failed'
                      ) ORDER BY result.case_id, result.repeat)
               FROM public.eval_results AS result
               WHERE result.run_id = run.run_id AND result.run_started_at = run.started_at
           ), '[]'::json) AS gradings
    FROM newest AS run
) AS document;"""


@dataclass(frozen=True, slots=True)
class Regrade:
    """A recorded regrade and its scores by case and repeat."""

    run_id: str
    decoding: str
    gradings: Mapping[tuple[str, int], int | None] = field(repr=False)


def _regrade(row: dict[str, object]) -> Regrade | None:
    if row.keys() != {"run_id", "decoding", "gradings"}:
        return None
    run_id, decoding, raw_gradings = row["run_id"], row["decoding"], row["gradings"]
    if not isinstance(run_id, str) or not isinstance(decoding, str) or decoding not in DECODINGS or not isinstance(raw_gradings, list):
        return None
    try:
        if str(UUID(run_id)) != run_id:
            return None
    except ValueError:
        return None

    gradings: dict[tuple[str, int], int | None] = {}
    for grading in raw_gradings:
        if not isinstance(grading, dict) or grading.keys() != {"case_id", "repeat", "score", "failed"}:
            return None
        case_id, repeat, score, failed = grading["case_id"], grading["repeat"], grading["score"], grading["failed"]
        if (
            not isinstance(case_id, str) or not case_id.strip() or any(char in case_id for char in "\r\n\x00")
            or type(repeat) is not int or repeat < 1 or (case_id, repeat) in gradings
        ):
            return None
        if failed is True and score is None:
            gradings[case_id, repeat] = None
        elif failed is False and type(score) is int and 0 <= score <= 3:
            gradings[case_id, repeat] = score
        else:
            return None
    return Regrade(run_id, decoding, MappingProxyType(gradings))


def read_regrades(host: Host, rendered_dir: PathLike, source_run: str) -> dict[str, Regrade] | Problem:
    """Read the newest complete regrade for each decoding through the metrics role."""

    try:
        key = str(UUID(source_run))
    except (AttributeError, TypeError, ValueError):
        return Problem("the source run id is not a UUID", "Use the UUID of a recorded evaluation run, then retry.")
    rows = record.read_json_rows(
        host, rendered_dir, f"{bind('source_run', key)}\n{_REGRADES_SQL}\n", label=_REGRADES_LABEL, parse=_regrade,
    )
    if isinstance(rows, Problem):
        return rows
    by_decoding = {row.decoding: row for row in rows}
    if len(by_decoding) != len(rows):
        return Problem(f"{_REGRADES_LABEL} row is invalid", record.reader_logs_fix(rendered_dir))
    return by_decoding


def seed_range(decoding: str) -> range:
    """Return admitted seeds, leaving room for the sampled retry to advance."""

    if decoding not in DECODINGS:
        raise ValueError("unknown self-agreement decoding")
    return range(1, sampling.MAX_SEED if decoding == SAMPLED else sampling.MAX_SEED + 1)


def held_sets(decoding: str, held: sampling.HeldSet) -> tuple[sampling.HeldSet | None, sampling.HeldSet]:
    """Return the first and retry sets for a checked set at an admitted seed."""

    if decoding == SHIPPED:
        return None, held
    if decoding == SAMPLED:
        return held, held.for_retry()
    raise ValueError("unknown self-agreement decoding")


def build_overrides(
    source_run: str, header: kept_answers.KeptHeader, pin: kept_answers.KeptPin, judge_pin: tuple[str, str],
    *, decoding: str, seed: int, retry_seed: int,
) -> dict[str, object]:
    """Describe the inputs to a recorded self-agreement regrade."""

    repository, revision = judge_pin
    return {OVERRIDE_KEY: {
        "definition": DEFINITION_ID,
        "source_run": source_run,
        "kept": {"lines": pin.lines, "sha256": pin.sha256},
        "judge_prompt": header.judge_prompt,
        "judge": {"repo": repository, "revision": revision},
        "decoding": decoding,
        "seed": seed,
        "retry_seed": retry_seed,
    }}


@dataclass(frozen=True, slots=True)
class Reading:
    """Counts and figures over recorded grades and their regrades."""

    paired: int
    recorded_failed_only: int
    regraded_failed_only: int
    both_failed: int
    same_side: int
    exact: int
    kappa: float | None
    retried: int

    @property
    def share(self) -> float | None:
        return self.same_side / self.paired if self.paired else None


def _same_side(recorded: int, regraded: int) -> bool:
    return (recorded >= panel_record.RIGHT_FLOOR) == (regraded >= panel_record.RIGHT_FLOOR)


def part_share(pairs: Sequence[tuple[int | None, int | None]]) -> tuple[int, int, int]:
    """Return agreements at the cut, scored pairs, and regrade failures for a part."""

    agreeing = scored = failures = 0
    for recorded, regraded in pairs:
        if regraded is None:
            failures += 1
        elif recorded is not None:
            scored += 1
            agreeing += _same_side(recorded, regraded)
    return agreeing, scored, failures


def compare_grades(pairs: Iterable[tuple[int | None, int | None]], *, retried: int) -> Reading:
    """Measure paired recorded and regraded scores for attempted answers."""

    recorded_failed_only = regraded_failed_only = both_failed = 0
    scored: list[tuple[int, int]] = []
    for recorded, regraded in pairs:
        if recorded is None and regraded is None:
            both_failed += 1
        elif recorded is None:
            recorded_failed_only += 1
        elif regraded is None:
            regraded_failed_only += 1
        else:
            scored.append((recorded, regraded))

    kappa, _ = panel_record.kappa_for_pairs(scored)
    return Reading(
        paired=len(scored),
        recorded_failed_only=recorded_failed_only,
        regraded_failed_only=regraded_failed_only,
        both_failed=both_failed,
        same_side=sum(_same_side(recorded, regraded) for recorded, regraded in scored),
        exact=sum(recorded == regraded for recorded, regraded in scored),
        kappa=kappa,
        retried=retried,
    )


def lines(reading: Reading) -> tuple[str, ...]:
    """Render the definition and its counts and figures."""

    share = reading.share
    agreement = "not measurable" if share is None else f"{share:.1%}"
    kappa = "not measurable" if reading.kappa is None else f"{reading.kappa:.3f}"
    return (
        DEFINITION_ID,
        f"paired {reading.paired}",
        f"grading failures (recorded only {reading.recorded_failed_only}, "
        f"regraded only {reading.regraded_failed_only}, both {reading.both_failed})",
        f"same side of M18's cut {agreement} ({reading.same_side}/{reading.paired})",
        f"exact agreement {reading.exact}",
        f"quadratic-weighted κ {kappa}",
        f"recorded gradings retried {reading.retried}",
    )
