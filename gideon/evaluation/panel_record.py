"""Read and append synthesis panel sittings and compute panel-disagreement@1.

This docstring is panel-disagreement@1's one home; a landed definition id is
never edited, and a changed rule takes the next id.

The item rule: an item disagrees when one grade is 2 or 3 and the other is
0 or 1. M18 is the share of disagreements in the random part and is
undefined when that part is empty. The failure-enriched part is reported
apart and never enters M18. The 95% Wilson score interval accompanies M18.
Quadratic-weighted kappa and a 4×4 grade table accompany each part's counts
of differing grades and of grades two or more apart. These figures are
reported beside the counts and read by nothing.

The standing rule: the newest recorded sitting for a product version stands
for that whole release. Sittings are ordered by recording instant, the
sitting id breaking a tie. Each older sitting for the release counts as one
superseded sitting, and nothing pools two sittings. Rehearsals contribute to
neither the standing selection nor its count.

Only the trigger reader in ``gideon/improvement/panelsittings.py`` reads
the whole-record statement.
"""

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from math import sqrt
from typing import Final, TypeGuard
from uuid import UUID

from gideon.evaluation import record
from gideon.evaluation.kept_answers import KeptPin
from gideon.host import stack
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.staging import DIGEST_PATTERN
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind

DEFINITION: Final = "panel-disagreement@1"
RIGHT_FLOOR: Final = 2  # exempt: panel-disagreement@1's own constant
WILSON_Z: Final = 1.96  # exempt: panel-disagreement@1's own constant
RANDOM: Final = "random"
FAILURE_ENRICHED: Final = "failure-enriched"
SITTING: Final = "sitting"
REHEARSAL: Final = "rehearsal"
SECOND_READER: Final = "second-reader"
KINDS: Final = (SITTING, REHEARSAL, SECOND_READER)
ARMS: Final = ("shown", "blind")
BASES: Final = ("gold", "evidence")
WRONG_OR_INCOMPLETE: Final = "wrong-or-incomplete"
REFERENCE_CHECKS: Final = ("holds", WRONG_OR_INCOMPLETE)
REASON_CODES: Final = ("reference", "answer", "evidence", "rubric", "reader")

_GRADINGS_SQL: Final = """WITH selected_run AS (
    SELECT run_id, slice, stack, product_version, started_at, set_digest, kept_lines, kept_sha256
    FROM public.eval_runs
    WHERE run_id IN (SELECT value::uuid FROM jsonb_array_elements_text(:'v_ids'::jsonb) AS ids(value))
    ORDER BY started_at DESC
    LIMIT 1
)
SELECT row_to_json(document) FROM (
    SELECT run.run_id, run.slice, run.stack, run.product_version, run.started_at,
           run.set_digest, run.kept_lines, run.kept_sha256,
           COALESCE((
               SELECT json_agg(json_build_object(
                          'case_id', result.case_id,
                          'repeat', result.repeat,
                          'prompt', result.judge ->> 'prompt',
                          'score', result.judge -> 'score',
                          'failed', result.judge ? 'failed'
                      ) ORDER BY result.case_id, result.repeat)
               FROM public.eval_results AS result
               WHERE result.run_id = run.run_id AND result.run_started_at = run.started_at
                 AND result.judge IS NOT NULL
           ), '[]'::json) AS gradings
    FROM selected_run AS run
) AS document;"""

_SITTINGS_TEMPLATE: Final = """SELECT row_to_json(document) FROM (
    SELECT sitting, kind, at, sat_on, packet_digest, first_packet_digest, run_id, run_started_at,
           product_version, stack, reader, judge_prompt,
           json_agg(json_build_object('ordinal', ordinal, 'case_id', case_id, 'repeat', repeat,
                                     'part', part, 'reader_grade', reader_grade, 'judge_grade', judge_grade,
                                     'arm', arm, 'reference_check', reference_check, 'reason_code', reason_code)
                    ORDER BY ordinal) AS grades
    FROM public.panel_grades{packet_filter}
    GROUP BY sitting, kind, at, sat_on, packet_digest, first_packet_digest, run_id, run_started_at,
             product_version, stack, reader, judge_prompt
) AS document;"""

SITTINGS_SQL: Final = _SITTINGS_TEMPLATE.format(packet_filter="")
_SITTING_SQL: Final = _SITTINGS_TEMPLATE.format(
    packet_filter="\n    WHERE packet_digest IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))",
)

_INSERT_SQL: Final = """INSERT INTO public.panel_grades (
    sitting, kind, sat_on, packet_digest, first_packet_digest, ordinal, run_id, run_started_at, product_version,
    stack, case_id, repeat, part, reader, reader_grade, judge_grade, judge_prompt,
    arm, reference_check, reason_code
) VALUES (
    :'sitting'::uuid, :'kind', :'sat_on'::date, :'packet_digest', NULLIF(:'first_packet_digest', ''), :'ordinal'::integer,
    :'run_id'::uuid, :'run_started_at'::timestamptz, :'product_version', :'stack',
    :'case_id', :'repeat'::integer, :'part', :'reader', :'reader_grade'::integer,
    :'judge_grade'::integer, :'judge_prompt', :'arm', :'reference_check', NULLIF(:'reason_code', '')
);"""


@dataclass(frozen=True, slots=True)
class PanelGrade:
    ordinal: int
    case_id: str
    repeat: int
    part: str
    reader_grade: int
    judge_grade: int
    arm: str | None = None
    reference_check: str | None = None
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class PartFigures:
    items: int
    disagreements: int
    differing: int
    two_apart: int

    @property
    def share(self) -> float | None:
        """The disagreeing share of this part, undefined for an empty part."""

        return self.disagreements / self.items if self.items else None


@dataclass(frozen=True, slots=True)
class ArmFigures:
    items: int
    disagreements: int


@dataclass(frozen=True, slots=True)
class PartCheckFigures:
    arms: dict[str, ArmFigures]
    wrong_or_incomplete: tuple[str, ...]
    reason_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class AgreementFigures:
    items: int
    disagreements: int
    differing: int
    two_apart: int
    kappa: float | None
    table: tuple[tuple[int, ...], ...]


@dataclass(frozen=True, slots=True)
class Sitting:
    sitting: str
    kind: str
    sat_on: date
    packet_digest: str
    run_id: str
    run_started_at: datetime
    product_version: str
    stack: str
    reader: str
    judge_prompt: str
    grades: tuple[PanelGrade, ...]
    at: datetime | None = None
    first_packet_digest: str | None = None


@dataclass(frozen=True, slots=True)
class RunGrading:
    """The recorded judge fields for one case and repeat. A failed grading has no score."""

    case_id: str
    repeat: int
    prompt: str
    score: int | None


@dataclass(frozen=True, slots=True)
class RunGradings:
    slice: str | None
    stack: str
    product_version: str
    started_at: datetime
    set_digest: str
    kept_pin: KeptPin | None
    gradings: tuple[RunGrading, ...]


def part_figures(grades: Iterable[PanelGrade]) -> dict[str, PartFigures]:
    """Count the two parts. The random part's share is M18."""

    figures = {RANDOM: PartFigures(0, 0, 0, 0), FAILURE_ENRICHED: PartFigures(0, 0, 0, 0)}
    for grade in grades:
        counts = figures[grade.part]
        distance = abs(grade.reader_grade - grade.judge_grade)
        disagrees = (grade.reader_grade >= RIGHT_FLOOR) != (grade.judge_grade >= RIGHT_FLOOR)
        figures[grade.part] = PartFigures(
            counts.items + 1, counts.disagreements + disagrees,
            counts.differing + (distance != 0), counts.two_apart + (distance >= 2),
        )
    return figures


def check_figures(grades: Iterable[PanelGrade]) -> dict[str, PartCheckFigures]:
    """Count items and disagreements by arm, list distinct flagged case ids, and count codes per part.

    Both parts include every arm and code even when their counts are zero.
    Older grades with no check fields contribute to none of these figures.
    Nothing reads these figures.
    """

    by_part: dict[str, list[PanelGrade]] = {RANDOM: [], FAILURE_ENRICHED: []}
    for grade in grades:
        by_part[grade.part].append(grade)

    figures: dict[str, PartCheckFigures] = {}
    for part, items in by_part.items():
        arms = {}
        for arm in ARMS:
            counts = part_figures(grade for grade in items if grade.arm == arm)[part]
            arms[arm] = ArmFigures(counts.items, counts.disagreements)
        figures[part] = PartCheckFigures(
            arms,
            tuple(sorted({grade.case_id for grade in items if grade.reference_check == WRONG_OR_INCOMPLETE})),
            {code: sum(grade.reason_code == code for grade in items) for code in REASON_CODES},
        )
    return figures


def wilson_interval(successes: int, trials: int) -> tuple[float, float] | None:
    """Return the 95% Wilson score bounds for a count out of trials."""

    if trials == 0:
        return None
    share = successes / trials
    z_squared = WILSON_Z ** 2
    denominator = 1 + z_squared / trials
    center = (share + z_squared / (2 * trials)) / denominator
    radius = WILSON_Z * sqrt((share * (1 - share) + z_squared / (4 * trials)) / trials) / denominator
    return (0.0 if successes == 0 else center - radius, 1.0 if successes == trials else center + radius)


def quadratic_weighted_kappa(grades: Iterable[PanelGrade]) -> tuple[float | None, tuple[tuple[int, ...], ...]]:
    """Return kappa for one part and its table of reader rows by judge columns."""

    return kappa_for_pairs((grade.reader_grade, grade.judge_grade) for grade in grades)


def kappa_for_pairs(pairs: Iterable[tuple[int, int]]) -> tuple[float | None, tuple[tuple[int, ...], ...]]:
    """Return quadratic-weighted kappa and the table of first grades by second grades."""

    scale = range(4)
    counts = [[0 for _ in scale] for _ in scale]
    for row, column in pairs:
        counts[row][column] += 1
    table = tuple(tuple(row) for row in counts)
    row_totals = [sum(row) for row in table]
    column_totals = [sum(column) for column in zip(*table, strict=True)]
    observed = sum((row - column) ** 2 * table[row][column] for row in scale for column in scale)
    expected = sum((row - column) ** 2 * row_totals[row] * column_totals[column]
                   for row in scale for column in scale)
    # The common scale factor cancels. Chance counts use marginal products divided by the item count.
    kappa = 1 - observed * sum(row_totals) / expected if expected else None
    return kappa, table


def agreement_figures(first_grades: Iterable[PanelGrade], second_grades: Iterable[PanelGrade]) -> AgreementFigures:
    """Count paired items, disagreements, differing grades, and grades at least two apart.

    Pair by case and repeat. Disagreements cross the 2–3 versus 0–1 cut.
    Quadratic-weighted kappa is None when undefined. The 4×4 table has the
    first reader by rows and the second by columns. A second reader's item
    without a first reader's grade raises ValueError. The intake reports
    these figures once. Nothing reads them, and they enter neither M18 nor
    the standing rule.
    """

    first_by_item = {(grade.case_id, grade.repeat): grade.reader_grade for grade in first_grades}
    pairs = []
    for grade in second_grades:
        first_grade = first_by_item.get((grade.case_id, grade.repeat))
        if first_grade is None:
            raise ValueError("second reader's item has no first reader's grade")
        pairs.append((first_grade, grade.reader_grade))

    kappa, table = kappa_for_pairs(pairs)
    return AgreementFigures(
        len(pairs),
        sum((first >= RIGHT_FLOOR) != (second >= RIGHT_FLOOR) for first, second in pairs),
        sum(first != second for first, second in pairs),
        sum(abs(first - second) >= 2 for first, second in pairs),
        kappa, table,
    )


def standing_sittings(sittings: Iterable[Sitting]) -> dict[str, tuple[Sitting, int]]:
    """Return each release's standing sitting and superseded count."""

    standing: dict[str, tuple[Sitting, int]] = {}
    for sitting in sittings:
        if sitting.kind != SITTING or sitting.at is None:
            continue
        release = sitting.product_version
        current = standing.get(release)
        if current is None:
            standing[release] = sitting, 0
        else:
            winner, superseded = current
            assert winner.at is not None
            if (sitting.at, sitting.sitting) > (winner.at, winner.sitting):
                winner = sitting
            standing[release] = winner, superseded + 1
    return standing


def _text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value)


def _digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and DIGEST_PATTERN.fullmatch(value) is not None


def _score(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= 3


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        return instant.astimezone(UTC) if instant.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _run_grading(row: object) -> RunGrading | None:
    if not isinstance(row, dict) or row.keys() != {"case_id", "repeat", "prompt", "score", "failed"}:
        return None
    case_id, repeat, prompt = row["case_id"], row["repeat"], row["prompt"]
    if not _text(case_id) or type(repeat) is not int or repeat < 1 or not _text(prompt):
        return None
    score, failed = row["score"], row["failed"]
    if failed is True and score is None:
        return RunGrading(case_id, repeat, prompt, None)
    if failed is False and _score(score):
        return RunGrading(case_id, repeat, prompt, score)
    return None


def _run_gradings(row: dict[str, object]) -> tuple[str, RunGradings] | None:
    if row.keys() != {
        "run_id", "slice", "stack", "product_version", "started_at", "set_digest", "kept_lines", "kept_sha256", "gradings",
    }:
        return None
    run_id, slice_name, run_stack, version = row["run_id"], row["slice"], row["stack"], row["product_version"]
    started_at, raw_gradings = _timestamp(row["started_at"]), row["gradings"]
    set_digest = row["set_digest"]
    if (
        not _text(run_id) or (slice_name is not None and not _text(slice_name))
        or not isinstance(run_stack, str) or run_stack not in (PRODUCTION_STACK, CI_STACK)
        or not _text(version) or started_at is None or not _digest(set_digest) or not isinstance(raw_gradings, list)
    ):
        return None
    kept_lines, kept_sha256 = row["kept_lines"], row["kept_sha256"]
    kept_pin = None
    if kept_lines is not None or kept_sha256 is not None:
        if type(kept_lines) is not int or kept_lines < 1 or not _digest(kept_sha256):
            return None
        kept_pin = KeptPin(kept_lines, kept_sha256)

    gradings: list[RunGrading] = []
    for raw in raw_gradings:
        grading = _run_grading(raw)
        if grading is None:
            return None
        gradings.append(grading)
    return run_id, RunGradings(slice_name, run_stack, version, started_at, set_digest, kept_pin, tuple(gradings))


def read_gradings(host: Host, production_dir: PathLike, run_id: str) -> RunGradings | Problem | None:
    """Read a run's identity, set digest, kept pin, and grading facts from production's record."""

    try:
        key = str(UUID(run_id))
    except (AttributeError, TypeError, ValueError):
        return Problem("panel run id is invalid", "Use the UUID of a recorded evaluation run, then retry.")
    rows = record.read_keyed_rows(
        host, production_dir, {key}, label="panel run gradings", statement=_GRADINGS_SQL, parse=_run_gradings,
    )
    return rows if isinstance(rows, Problem) else rows.get(key)


def _panel_grade(row: object) -> PanelGrade | None:
    if not isinstance(row, dict) or row.keys() != {
        "ordinal", "case_id", "repeat", "part", "reader_grade", "judge_grade",
        "arm", "reference_check", "reason_code",
    }:
        return None
    ordinal, case_id, repeat = row["ordinal"], row["case_id"], row["repeat"]
    part, reader_grade, judge_grade = row["part"], row["reader_grade"], row["judge_grade"]
    if (
        type(ordinal) is not int or ordinal < 1 or not _text(case_id) or type(repeat) is not int or repeat < 1
        or part not in (RANDOM, FAILURE_ENRICHED) or not _score(reader_grade) or not _score(judge_grade)
    ):
        return None
    arm, reference_check, reason_code = row["arm"], row["reference_check"], row["reason_code"]
    if (arm, reference_check, reason_code) != (None, None, None) and (
        arm not in ARMS or reference_check not in REFERENCE_CHECKS
        or (reason_code is not None and reason_code not in REASON_CODES)
    ):
        return None
    return PanelGrade(ordinal, case_id, repeat, part, reader_grade, judge_grade, arm, reference_check, reason_code)


def parse_sitting(row: dict[str, object]) -> tuple[str, Sitting] | None:
    """Parse a sitting document and return it keyed by packet digest."""

    if row.keys() != {
        "sitting", "kind", "at", "sat_on", "packet_digest", "first_packet_digest", "run_id", "run_started_at",
        "product_version", "stack", "reader", "judge_prompt", "grades",
    }:
        return None
    sitting, kind, sat_on, packet_digest = row["sitting"], row["kind"], row["sat_on"], row["packet_digest"]
    run_id, version, run_stack, reader, prompt = (
        row["run_id"], row["product_version"], row["stack"], row["reader"], row["judge_prompt"],
    )
    at, started = _timestamp(row["at"]), _timestamp(row["run_started_at"])
    raw_grades = row["grades"]
    first_packet_digest = row["first_packet_digest"]
    if (
        not _text(sitting) or not isinstance(kind, str) or kind not in KINDS
        or not isinstance(sat_on, str) or not _digest(packet_digest) or not _text(run_id)
        or not _text(version) or not isinstance(run_stack, str) or run_stack not in (PRODUCTION_STACK, CI_STACK)
        or not _text(reader) or not _text(prompt) or at is None or started is None
        or not isinstance(raw_grades, list) or not raw_grades
        or (first_packet_digest is not None and not _digest(first_packet_digest))
        or (kind == SECOND_READER) != (first_packet_digest is not None)
    ):
        return None
    try:
        date_sat = date.fromisoformat(sat_on)
    except ValueError:
        return None
    grades: list[PanelGrade] = []
    for raw in raw_grades:
        grade = _panel_grade(raw)
        if grade is None:
            return None
        grades.append(grade)
    return packet_digest, Sitting(
        sitting, kind, date_sat, packet_digest, run_id, started, version, run_stack, reader, prompt, tuple(grades), at,
        first_packet_digest=first_packet_digest,
    )


def read_sitting(host: Host, production_dir: PathLike, packet_digest: str) -> Sitting | Problem | None:
    """Read the sitting for a packet digest, with its grades in ordinal order."""

    if not _digest(packet_digest):
        return Problem("panel packet digest is invalid", "Use the packet's full SHA-256 digest, then retry.")
    rows = record.read_keyed_rows(
        host, production_dir, {packet_digest}, label="panel sitting", statement=_SITTING_SQL, parse=parse_sitting,
    )
    return rows if isinstance(rows, Problem) else rows.get(packet_digest)


def write_sitting(host: Host, production_dir: PathLike, sitting: Sitting) -> Problem | None:
    """Append all grades in one eval-role transaction with a database-assigned instant."""

    if not sitting.grades or sitting.run_started_at.utcoffset() is None:
        return Problem(
            "panel sitting requires grades and a run start with a time zone",
            "Use the graded packet and its recorded run start, then retry.",
        )
    manifest_fix = "Use the packet's original manifest from the build, then retry."
    if sitting.kind not in KINDS:
        return Problem("panel sitting kind is invalid", manifest_fix)
    first_packet_digest = sitting.first_packet_digest
    if sitting.kind == SECOND_READER and not _digest(first_packet_digest):
        return Problem("second-reader sitting requires the first packet's full SHA-256 digest", manifest_fix)
    if sitting.kind != SECOND_READER and first_packet_digest is not None:
        return Problem("only a second-reader sitting can carry a first packet digest", manifest_fix)
    if first_packet_digest == sitting.packet_digest:
        return Problem("the first packet digest must differ from the sitting's packet digest", manifest_fix)
    metadata = {
        "sitting": sitting.sitting, "kind": sitting.kind, "sat_on": sitting.sat_on.isoformat(),
        "packet_digest": sitting.packet_digest, "first_packet_digest": first_packet_digest or "", "run_id": sitting.run_id,
        "run_started_at": sitting.run_started_at.isoformat(), "product_version": sitting.product_version,
        "stack": sitting.stack, "reader": sitting.reader, "judge_prompt": sitting.judge_prompt,
    }
    items = [
        {
            "ordinal": str(grade.ordinal), "case_id": grade.case_id, "repeat": str(grade.repeat),
            "part": grade.part, "reader_grade": str(grade.reader_grade), "judge_grade": str(grade.judge_grade),
            "arm": grade.arm or "", "reference_check": grade.reference_check or "",
            "reason_code": grade.reason_code or "",
        }
        for grade in sorted(sitting.grades, key=lambda grade: grade.ordinal)
    ]
    if any(
        character in value for fields in (metadata, *items) for value in fields.values() for character in "\r\n\x00"
    ):
        return Problem("panel row value contains CR, LF, or NUL", "Correct the packet identifiers and retry.")
    if any(
        grade.arm not in ARMS or grade.reference_check not in REFERENCE_CHECKS
        or (grade.reason_code is not None and grade.reason_code not in REASON_CODES)
        for grade in sitting.grades
    ):
        return Problem(
            "panel grades require a valid arm and reference check and, if supplied, a valid reason code",
            "Use the completed grades file and its matching packet manifest, then retry.",
        )

    lines = [bind(name, value) for name, value in metadata.items()]
    lines.append("SELECT public.panel_grades_ensure_partition(:'run_started_at'::timestamptz);")
    for values in items:
        lines.extend(bind(name, value) for name, value in values.items())
        lines.append(_INSERT_SQL)

    argv = stack.exec_argv(
        production_dir, record.POSTGRES_SERVICE, "psql", "-U", record.EVAL_ROLE, "-d", record.EVAL_DATABASE,
        "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-",
    )
    try:
        result = host.run(argv, input="\n".join(lines) + "\n")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return Problem("panel write could not run", record.reader_logs_fix(production_dir))
    if result.returncode != 0:
        return Problem(f"panel write failed (exit {result.returncode})", record.reader_logs_fix(production_dir))
    return None
