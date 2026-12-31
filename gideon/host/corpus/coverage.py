"""Build Legal's coverage line from the live caselaw generation and the court map."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Final

from gideon.host import courts, report, stack
from gideon.host.corpus import lockfile
from gideon.host.index import generations, record, serving
from gideon.host.sysio import PathLike, ReadBytesHost

# exempt: the presentation threshold between court names and counts, not a measured figure.
_MAX_NAMED_COURTS: Final = 6
_MONTHS: Final = (
    "January", "February", "March", "April", "May", "June", "July", "August",
    "September", "October", "November", "December",
)
_COURT_GROUPS: Final[dict[tuple[str, ...], tuple[str, str | None]]] = {
    ("scotus",): ("the Supreme Court", None),
    ("circuit",): ("1 federal court of appeals", "{count} federal courts of appeals"),
    ("district",): ("1 federal district court", "{count} federal district courts"),
    ("state_supreme", "state_appellate"): ("1 state court", "{count} state courts"),
    ("other",): ("1 other court", "{count} other courts"),
}


@dataclass(frozen=True, slots=True)
class CoverageOutcome:
    """The line's display name and the coverage facts of its selected source, if any."""

    line: str
    sentence: str | None = None
    label: str | None = None
    court_count: int | None = None
    snapshot_date: str | None = None


def fixed_text_reason(line: str) -> str:
    """Say why Legal keeps its fixed description, for both writers' rows."""
    return (
        "Legal's description is its fixed text because no live case-law generation "
        f"names a lockfile on line {line!r} in this checkout"
    )


def build_coverage(source: lockfile.Lockfile, court_map: courts.CourtMap) -> str:
    """Render the courts and the pinned caselaw date from one lockfile."""
    pin = source.sources.get("caselaw")
    if pin is None:
        raise ValueError("lockfile has no caselaw pin")
    court_ids = source.courts
    if not court_ids:
        raise ValueError("lockfile has no courts")

    names_by_level: dict[str, list[str]] = {
        level: [] for group in _COURT_GROUPS for level in group
    }
    for court_id in court_ids:
        court = court_map.court(court_id)
        if court is None:
            raise ValueError(f"court {court_id!r} is missing from the court map")
        if court.level not in names_by_level:
            raise ValueError(f"court {court_id!r} has unsupported level {court.level!r}")
        names_by_level[court.level].append(court.name)

    if len(court_ids) <= _MAX_NAMED_COURTS:
        description = "; ".join(name for level in courts.LEVELS for name in names_by_level[level])
    else:
        description = _describe_counts(names_by_level)
    snapshot = date.fromisoformat(pin.snapshot_date)
    return (
        f"Covers: {description}. Case law as of "
        f"{_MONTHS[snapshot.month - 1]} {snapshot.day}, {snapshot.year:04d}."
    )


def _describe_counts(names_by_level: dict[str, list[str]]) -> str:
    phrases = []
    for levels, (singular, plural) in _COURT_GROUPS.items():
        count = sum(len(names_by_level[level]) for level in levels)
        if count:
            phrases.append(singular if count == 1 or plural is None else plural.format(count=count))
    if len(phrases) <= 2:
        return " and ".join(phrases)
    return f"{', '.join(phrases[:-1])}, and {phrases[-1]}"


def _artifact_problem(
    errors: Sequence[lockfile.LockfileError | courts.CourtsError], artifact: str, command_path: str,
) -> report.Problem:
    problems = "; ".join(report.one_line(error.problem) for error in errors)
    fixes = " ".join(dict.fromkeys(error.fix for error in errors))
    return report.Problem(
        f"{artifact}: {problems}", f"{fixes} Then run {report.command(command_path)} again.",
    )


def read_coverage(
    host: ReadBytesHost, rendered_dir: PathLike, checkout: Path, corpus_line: str | None, *, command_path: str,
) -> CoverageOutcome | report.Problem:
    """Read the live caselaw generation's newest committed lockfile on the profile's line."""
    rows = record.read_generations(host, rendered_dir, command_path=command_path)
    if isinstance(rows, report.Problem):
        return rows

    courts_result = courts.load_court_map(checkout / "courts.yaml", host=host)
    if courts_result.errors:
        return _artifact_problem(courts_result.errors, "court map", command_path)
    court_map = courts_result.court_map
    assert court_map is not None

    line = corpus_line or lockfile.DEFAULT_LINE_WORD
    lockfiles_path = checkout / "corpus/lockfiles"
    # The loader reads an absent directory as empty, which would clear a standing coverage line.
    if not host.exists(lockfiles_path):
        return report.Problem(
            f"corpus lockfiles: directory {lockfiles_path} is missing",
            f"Restore corpus/lockfiles/ from the release checkout. Then run {report.command(command_path)} again.",
        )
    directory = lockfile.read_lockfile_directory(lockfiles_path, host=host)
    if directory.errors:
        return _artifact_problem(directory.errors, "corpus lockfiles", command_path)

    live = [row for row in rows if row.state == "live"]
    current = serving.select_serving(live, generations.COLLECTIONS[0].name)
    if isinstance(current, serving.AmbiguousGeneration):
        return report.Problem(
            f"collection {current.collection} has multiple live generations",
            f"Run {stack.logs_fix(rendered_dir, 'postgres')}, "
            f"then run {report.command(command_path)} again.",
        )
    if current is None:
        return CoverageOutcome(line)
    labels = next(row.lockfiles for row in live if row.gen_id == current.gen_id)
    source = next((
        item for item in reversed(directory.lockfiles)
        if item.line == corpus_line and item.label in labels
    ), None)
    if source is None:
        return CoverageOutcome(line)
    try:
        sentence = build_coverage(source, court_map)
    except ValueError as exc:
        return report.Problem(
            f"coverage for {source.label}: {exc}",
            "Restore the lockfile and court map from the release checkout. "
            f"Then run {report.command(command_path)} again.",
        )
    return CoverageOutcome(
        line, sentence, source.label, len(source.courts), source.sources["caselaw"].snapshot_date,
    )
