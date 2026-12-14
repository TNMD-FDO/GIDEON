"""Read and append claims panel sittings and compute claim-disagreement@1.

This docstring is claim-disagreement@1's one home. A landed definition id
is immutable and a changed rule takes the next id.

An item disagrees when the reader's verdict word differs from the judge's.
The audit's figure is the disagreeing share of the random part with its 95%
Wilson interval, undefined when that part is empty. The failure-enriched
part is drawn from the judge's unsupported verdicts, so its share is
reported separately without an interval and estimates no rate. Each part
reports its counts and a two-by-two table, with reader verdicts by row and
judge verdicts by column, supported then unsupported on both axes.

A rehearsal is recorded and may be summarized for the reader. No reading
counts it, and no gate, trigger, or board reads these figures.
"""

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Final, TypeGuard
from uuid import UUID

from gideon.evaluation import panel_record, record, span_grounding
from gideon.evaluation.kept_answers import KeptPin
from gideon.host import stack
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.staging import DIGEST_PATTERN
from gideon.host.sysio import Host, PathLike
from gideon.host.worker import bind

DEFINITION: Final = "claim-disagreement@1"
VERDICT_ORDER: Final = (span_grounding.SUPPORTED, span_grounding.UNSUPPORTED)

_PARTS: Final = (panel_record.RANDOM, panel_record.FAILURE_ENRICHED)
_KINDS: Final = (panel_record.SITTING, panel_record.REHEARSAL)

_RUN_SUPPORT_SQL: Final = """WITH selected_run AS (
    SELECT run_id, slice, stack, product_version, started_at, kept_lines, kept_sha256
    FROM public.eval_runs
    WHERE run_id IN (SELECT value::uuid FROM jsonb_array_elements_text(:'v_ids'::jsonb) AS ids(value))
    ORDER BY started_at DESC
    LIMIT 1
)
SELECT row_to_json(document) FROM (
    SELECT run.run_id, run.slice, run.stack, run.product_version, run.started_at,
           run.kept_lines, run.kept_sha256,
           COALESCE((
               SELECT json_agg(json_build_object(
                          'case_id', result.case_id,
                          'repeat', result.repeat,
                          'problem', result.metrics ? 'problem',
                          'support', result.support
                      ) ORDER BY result.case_id, result.repeat)
               FROM public.eval_results AS result
               WHERE result.run_id = run.run_id AND result.run_started_at = run.started_at
           ), '[]'::json) AS rows
    FROM selected_run AS run
) AS document;"""

_SITTING_SQL: Final = """SELECT row_to_json(document) FROM (
    SELECT sitting, kind, at, sat_on, packet_digest, run_id, run_started_at,
           product_version, stack, reader, support_prompt,
           json_agg(json_build_object('ordinal', ordinal, 'case_id', case_id, 'repeat', repeat,
                                     'claim', claim, 'part', part, 'reader_verdict', reader_verdict,
                                     'judge_verdict', judge_verdict) ORDER BY ordinal) AS verdicts
    FROM public.panel_claims
    WHERE packet_digest IN (SELECT jsonb_array_elements_text(:'v_ids'::jsonb))
    GROUP BY sitting, kind, at, sat_on, packet_digest, run_id, run_started_at,
             product_version, stack, reader, support_prompt
) AS document;"""

_INSERT_SQL: Final = """INSERT INTO public.panel_claims (
    sitting, kind, sat_on, packet_digest, ordinal, run_id, run_started_at, product_version,
    stack, case_id, repeat, claim, part, reader, reader_verdict, judge_verdict, support_prompt
) VALUES (
    :'sitting'::uuid, :'kind', :'sat_on'::date, :'packet_digest', :'ordinal'::integer,
    :'run_id'::uuid, :'run_started_at'::timestamptz, :'product_version', :'stack',
    :'case_id', :'repeat'::integer, :'claim'::integer, :'part', :'reader', :'reader_verdict', :'judge_verdict', :'support_prompt'
);"""


@dataclass(frozen=True, slots=True)
class ClaimVerdict:
    ordinal: int
    case_id: str
    repeat: int
    claim: int
    part: str
    reader_verdict: str
    judge_verdict: str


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
    support_prompt: str
    verdicts: tuple[ClaimVerdict, ...]
    at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunSupport:
    slice: str | None
    stack: str
    product_version: str
    started_at: datetime
    kept_pin: KeptPin | None
    rows: tuple[span_grounding.Row, ...]


@dataclass(frozen=True, slots=True)
class PartFigures:
    items: int
    disagreements: int
    table: tuple[tuple[int, ...], ...]
    interval: tuple[float, float] | None

    @property
    def share(self) -> float | None:
        """The disagreeing share of the part, undefined when empty."""

        return self.disagreements / self.items if self.items else None


def part_figures(verdicts: Iterable[ClaimVerdict]) -> dict[str, PartFigures]:
    """Summarize one packet's parts and give the random part its Wilson bounds."""

    indexes = {word: index for index, word in enumerate(VERDICT_ORDER)}
    counts = {part: [[0, 0], [0, 0]] for part in _PARTS}
    for verdict in verdicts:
        counts[verdict.part][indexes[verdict.reader_verdict]][indexes[verdict.judge_verdict]] += 1

    figures = {}
    for part, rows in counts.items():
        table = tuple(tuple(row) for row in rows)
        items = sum(map(sum, table))
        disagreements = table[0][1] + table[1][0]
        interval = panel_record.wilson_interval(disagreements, items) if part == panel_record.RANDOM else None
        figures[part] = PartFigures(items, disagreements, table, interval)
    return figures


def _text(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value)


def _digest(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and DIGEST_PATTERN.fullmatch(value) is not None


def _verdict_word(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and value in span_grounding.VERDICTS


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        return instant.astimezone(UTC) if instant.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _run_support(row: dict[str, object]) -> tuple[str, RunSupport | Problem] | None:
    if row.keys() != {"run_id", "slice", "stack", "product_version", "started_at", "kept_lines", "kept_sha256", "rows"}:
        return None
    run_id, slice_name, stack, version = row["run_id"], row["slice"], row["stack"], row["product_version"]
    started_at, raw_rows = _timestamp(row["started_at"]), row["rows"]
    if (
        not _text(run_id) or (slice_name is not None and not _text(slice_name))
        or not isinstance(stack, str) or stack not in (PRODUCTION_STACK, CI_STACK)
        or not _text(version) or started_at is None or not isinstance(raw_rows, list)
    ):
        return None
    lines, sha256 = row["kept_lines"], row["kept_sha256"]
    kept_pin = None
    if lines is not None or sha256 is not None:
        if type(lines) is not int or lines < 1 or not _digest(sha256):
            return None
        kept_pin = KeptPin(lines, sha256)

    rows: list[span_grounding.Row] = []
    unreadable = 0
    for raw in raw_rows:
        if not isinstance(raw, dict) or raw.keys() != {"case_id", "repeat", "problem", "support"}:
            return None
        case_id, repeat, problem, document = raw["case_id"], raw["repeat"], raw["problem"], raw["support"]
        if not _text(case_id) or type(repeat) is not int or repeat < 1 or type(problem) is not bool:
            return None
        support = span_grounding.read_document(document)
        unreadable += document is not None and support is None
        rows.append(span_grounding.Row(case_id, repeat, problem, support))
    if unreadable:
        return run_id, Problem(
            f"panel run has unreadable support documents ({unreadable})",
            "Use a recorded run with readable span-grounding support documents, then retry.",
        )
    return run_id, RunSupport(slice_name, stack, version, started_at, kept_pin, tuple(rows))


def read_run_support(host: Host, production_dir: PathLike, run_id: str) -> RunSupport | Problem | None:
    """Read a run's identity, kept pin, and support readings through the metrics role."""

    try:
        key = str(UUID(run_id))
    except (AttributeError, TypeError, ValueError):
        return Problem("panel run id is invalid", "Use the UUID of a recorded evaluation run, then retry.")
    rows = record.read_keyed_rows(
        host, production_dir, {key}, label="panel run support", statement=_RUN_SUPPORT_SQL, parse=_run_support,
    )
    return rows if isinstance(rows, Problem) else rows.get(key)


def _claim_verdict(row: object) -> ClaimVerdict | None:
    if not isinstance(row, dict) or row.keys() != {
        "ordinal", "case_id", "repeat", "claim", "part", "reader_verdict", "judge_verdict",
    }:
        return None
    ordinal, case_id, repeat, claim = row["ordinal"], row["case_id"], row["repeat"], row["claim"]
    part, reader, judge = row["part"], row["reader_verdict"], row["judge_verdict"]
    if (
        type(ordinal) is not int or ordinal < 1 or not _text(case_id) or type(repeat) is not int or repeat < 1
        or type(claim) is not int or claim < 1 or part not in _PARTS or not _verdict_word(reader) or not _verdict_word(judge)
    ):
        return None
    return ClaimVerdict(ordinal, case_id, repeat, claim, part, reader, judge)


def _sitting(row: dict[str, object]) -> tuple[str, Sitting] | None:
    if row.keys() != {
        "sitting", "kind", "at", "sat_on", "packet_digest", "run_id", "run_started_at",
        "product_version", "stack", "reader", "support_prompt", "verdicts",
    }:
        return None
    sitting, kind, sat_on, packet_digest = row["sitting"], row["kind"], row["sat_on"], row["packet_digest"]
    run_id, version, run_stack, reader, prompt = (
        row["run_id"], row["product_version"], row["stack"], row["reader"], row["support_prompt"],
    )
    at, started = _timestamp(row["at"]), _timestamp(row["run_started_at"])
    raw_verdicts = row["verdicts"]
    if (
        not _text(sitting) or not isinstance(kind, str) or kind not in _KINDS
        or not isinstance(sat_on, str) or not _digest(packet_digest) or not _text(run_id)
        or not _text(version) or not isinstance(run_stack, str) or run_stack not in (PRODUCTION_STACK, CI_STACK)
        or not _text(reader) or not _text(prompt) or at is None or started is None
        or not isinstance(raw_verdicts, list) or not raw_verdicts
    ):
        return None
    try:
        date_sat = date.fromisoformat(sat_on)
    except ValueError:
        return None
    verdicts: list[ClaimVerdict] = []
    for raw in raw_verdicts:
        verdict = _claim_verdict(raw)
        if verdict is None:
            return None
        verdicts.append(verdict)
    return packet_digest, Sitting(
        sitting, kind, date_sat, packet_digest, run_id, started, version, run_stack, reader, prompt, tuple(verdicts), at,
    )


def read_sitting(host: Host, production_dir: PathLike, packet_digest: str) -> Sitting | Problem | None:
    """Read the claims sitting for a packet digest in verdict ordinal order."""

    if not _digest(packet_digest):
        return Problem("claims packet digest is invalid", "Use the packet's full SHA-256 digest, then retry.")
    rows = record.read_keyed_rows(
        host, production_dir, {packet_digest}, label="claims sitting", statement=_SITTING_SQL, parse=_sitting,
    )
    return rows if isinstance(rows, Problem) else rows.get(packet_digest)


def write_sitting(host: Host, production_dir: PathLike, sitting: Sitting) -> Problem | None:
    """Append all verdicts in one eval-role transaction with a database-assigned instant."""

    if not sitting.verdicts or sitting.run_started_at.utcoffset() is None:
        return Problem(
            "claims sitting requires verdicts and a run start with a time zone",
            "Use the completed verdicts file and its recorded run start, then retry.",
        )
    if sitting.kind not in _KINDS:
        return Problem("claims sitting kind is invalid", "Use the packet's original manifest from the build, then retry.")
    if any(not _verdict_word(verdict.reader_verdict) or not _verdict_word(verdict.judge_verdict) for verdict in sitting.verdicts):
        return Problem(
            "claims sitting requires valid reader and judge verdicts",
            "Use the completed verdicts file and its matching packet manifest, then retry.",
        )
    metadata = {
        "sitting": sitting.sitting, "kind": sitting.kind, "sat_on": sitting.sat_on.isoformat(),
        "packet_digest": sitting.packet_digest, "run_id": sitting.run_id, "run_started_at": sitting.run_started_at.isoformat(),
        "product_version": sitting.product_version, "stack": sitting.stack, "reader": sitting.reader,
        "support_prompt": sitting.support_prompt,
    }
    items = [
        {
            "ordinal": str(verdict.ordinal), "case_id": verdict.case_id, "repeat": str(verdict.repeat),
            "claim": str(verdict.claim), "part": verdict.part, "reader_verdict": verdict.reader_verdict,
            "judge_verdict": verdict.judge_verdict,
        }
        for verdict in sorted(sitting.verdicts, key=lambda verdict: verdict.ordinal)
    ]
    if any(character in value for fields in (metadata, *items) for value in fields.values() for character in "\r\n\x00"):
        return Problem("claims row value contains CR, LF, or NUL", "Correct the packet identifiers and retry.")

    lines = [bind(name, value) for name, value in metadata.items()]
    lines.append("SELECT public.panel_claims_ensure_partition(:'run_started_at'::timestamptz);")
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
        return Problem("claims write could not run", record.reader_logs_fix(production_dir))
    if result.returncode != 0:
        return Problem(f"claims write failed (exit {result.returncode})", record.reader_logs_fix(production_dir))
    return None
