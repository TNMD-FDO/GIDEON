"""Read record rows and opinion facts through the session reader."""

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final

from gideon.evaluation import evalset, record
from gideon.host import report, stack
from gideon.host.index.sample import source_id
from gideon.host.render.worker import PRECEDENTIAL_VALUES
from gideon.host.sysio import Host, PathLike
from tools.kits import DraftError

SOURCE_ID: Final[re.Pattern[str]] = re.compile(r"([A-Za-z0-9._/-]+):opinion:([1-9][0-9]*)")
COURT: Final[re.Pattern[str]] = re.compile(r"[a-z0-9]+")
DOCUMENTS_SQL: Final[str] = """SELECT COALESCE(jsonb_agg(jsonb_build_object(
    'opinion_id', o.opinion_id,
    'doc_id', d.doc_id,
    'source', d.source,
    'status', d.status,
    'canonical_sha256', d.canonical_text_sha256,
    'court', o.court,
    'decided_date', o.decided_date,
    'reporter_cites', o.reporter_cites,
    'precedential', o.precedential,
    'case_name', o.case_name
)), '[]'::jsonb)::text
FROM opinions o
JOIN documents d ON d.doc_id = o.doc_id
WHERE o.opinion_id IN (
    SELECT value::bigint FROM jsonb_array_elements_text(:'opinion_ids'::jsonb) AS value
);
"""


@dataclass(frozen=True, slots=True)
class OpinionFacts:
    """Production's opinion identity, readiness, and sampling metadata."""

    opinion_id: int
    source: str
    doc_id: str
    status: str
    sha256: str | None
    court: str
    decided: date
    cites: tuple[str, ...] = field(repr=False)
    precedential: str
    case_name: str | None = field(repr=False)


def opinion_caption(opinion: OpinionFacts) -> str:
    """Join the opinion's name, cites, court, and date with normalized whitespace."""

    parts = (opinion.case_name or "", *opinion.cites, opinion.court, opinion.decided.isoformat())
    return " ".join(" ".join(parts).split())


def record_fix(rendered_dir: PathLike) -> str:
    return f"Run {report.command('apply')}, then {stack.logs_fix(rendered_dir, record.POSTGRES_SERVICE)}, then retry."


def read_rows(io: Host, rendered_dir: PathLike, stage: str, sql: str) -> list[object]:
    fix = record_fix(rendered_dir)
    try:
        result = io.run(record.reader_argv(rendered_dir), input=sql)
    except (OSError, subprocess.SubprocessError) as error:
        raise DraftError(stage, "record read could not run", fix) from error
    if result.returncode != 0:
        raise DraftError(stage, f"record read exited {result.returncode}", fix)
    try:
        value = json.loads(result.stdout)
    except ValueError as error:
        raise DraftError(stage, "record reply is not JSON", fix) from error
    if not isinstance(value, list):
        raise DraftError(stage, "record reply is not a list", fix)
    return value


def opinion_facts(
    io: Host, rendered_dir: PathLike, rows: Sequence[tuple[str, str, str]], *, source_id_fix: str,
) -> Mapping[int, OpinionFacts]:
    requested: dict[int, str] = {}
    for identifier, _, _ in rows:
        found = SOURCE_ID.fullmatch(identifier)
        if found is None or int(found[2]) in requested:
            raise DraftError("facts", "generation source id is not an opinion identity", source_id_fix)
        requested[int(found[2])] = identifier
    sql = f"\\set opinion_ids '{json.dumps(sorted(requested))}'\n{DOCUMENTS_SQL}"
    fix = record_fix(rendered_dir)
    value = read_rows(io, rendered_dir, "facts", sql)
    facts: dict[int, OpinionFacts] = {}
    for row in value:
        if not isinstance(row, dict) or set(row) != {
            "opinion_id", "doc_id", "source", "status", "canonical_sha256", "court", "decided_date", "reporter_cites",
            "precedential", "case_name",
        }:
            raise DraftError("facts", "record reply has invalid document fields", fix)
        opinion_id, doc_id, source, status, sha256, court, decided, cites = (
            row["opinion_id"], row["doc_id"], row["source"], row["status"], row["canonical_sha256"],
            row["court"], row["decided_date"], row["reporter_cites"] if row["reporter_cites"] is not None else [],
        )
        precedential, case_name = row["precedential"], row["case_name"]
        if (
            type(opinion_id) is not int or opinion_id not in requested or opinion_id in facts
            or not isinstance(source, str) or source_id(source, opinion_id) != requested[opinion_id]
            or not isinstance(doc_id, str) or evalset.SHA256_PATTERN.fullmatch(doc_id) is None
            or status not in ("processing", "ready", "failed", "withdrawn")
            or (sha256 is not None and (not isinstance(sha256, str) or evalset.SHA256_PATTERN.fullmatch(sha256) is None))
            or (status == "ready" and sha256 is None)
            or not isinstance(court, str) or COURT.fullmatch(court) is None
            or not evalset.valid_iso_date(decided)
            or not isinstance(cites, list) or not all(isinstance(cite, str) for cite in cites)
            or precedential not in PRECEDENTIAL_VALUES
            or (case_name is not None and not isinstance(case_name, str))
        ):
            raise DraftError("facts", "record reply has invalid document facts", fix)
        facts[opinion_id] = OpinionFacts(
            opinion_id, source, doc_id, status, sha256, court, date.fromisoformat(decided),
            tuple(cites), precedential, case_name,
        )
    return facts
