"""Level restored derived stores with the generation record and its live aliases."""

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal

from gideon.host import derivedstores, report
from gideon.host.index import aliases, bindingcheck, record
from gideon.host.render.opensearch import OPENSEARCH_PASSWORD_SECRET_NAME
from gideon.host.render.qdrant import QDRANT_SECRET_NAME
from gideon.host.render.worker import UPLOAD_COLLECTION_NAMES
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

_NO_GENERATIONS = "level: no generation recorded"
_BUILDING_CLAUSE = "level {name}: building, left to its resume"
_LEFT_CLAUSE = "level {name}: {state}, left"
_ROWLESS_CLAUSE = "level {name}: no row, left"
_UNREADABLE_CLAUSE = "level {name}: {state}, counts unreadable, left"
_WHOLE_CLAUSE = (
    "level {name}: {state}, whole (opensearch {lexical_count} of {lexical_expected}, "
    "qdrant {dense_count} of {dense_expected})"
)
_ALIASED_CLAUSE = _WHOLE_CLAUSE + ", alias lexical {lexical_alias}, dense {dense_alias}"
_DEMOTED_CLAUSE = "level {name}: {state} -> building, {lexical_reading}, {dense_reading}{standing}"
_ABSENT_CLAUSE = "level {name}: absent in qdrant and opensearch, now building{standing}"
_UPLOAD_WHOLE_CLAUSE = (
    "level {name}: built, whole, present in both stores (opensearch {lexical_count}, qdrant {dense_count})"
)
_HELD_CLAUSE = (
    "level {name}: live -> building, held (opensearch {lexical_count}, qdrant {dense_count}), "
    "points checked at apply"
)
_UPLOAD_DEMOTED_CLAUSE = (
    "level {name}: {state} -> building, missing store object "
    "(opensearch {lexical_reading}, qdrant {dense_reading}){standing}"
)
_STORE_WHOLE = "whole in {store} ({count} of {expected})"
_STORE_SHORT = "short in {store} ({count} of {expected})"
_STORE_ABSENT = "absent in {store} (expected {expected})"
_ALIAS_STANDS = ", alias {store} stands"


@dataclass(frozen=True, slots=True)
class LevelOutcome:
    """A generation's prior state and store readings, with expected counts for corpus rows."""

    name: str
    collection: str | None
    state: str
    outcome: Literal["aliased", "whole", "demoted", "held", "left"]
    lexical_count: int | None
    lexical_expected: int | None
    dense_count: int | None
    dense_expected: int | None
    lexical_alias: str | None
    dense_alias: str | None
    corpus_lockfile: str | None


@dataclass(frozen=True, slots=True)
class LevelReport:
    """Ordered outcomes and the corpus builds and promotions needed after a restore."""

    outcomes: tuple[LevelOutcome, ...]
    next_builds: tuple[tuple[str, str], ...]
    next_promotes: tuple[str, ...]
    points: bindingcheck.BindingReport | None = None


def with_points(result: LevelReport, points: bindingcheck.BindingReport) -> LevelReport:
    """Attach the drill's one-matter reading to the held generation's report."""

    return replace(result, points=points)


def _short(count: int | None, expected: int | None) -> bool:
    return count is None or (expected is not None and count < expected)


def hold_uploads(io: Host, rendered_dir: PathLike, *, command_path: str) -> tuple[str, ...] | Problem:
    """Hold every live upload-fed generation before its stores are put back."""

    rows = record.read_generations(io, rendered_dir, command_path=command_path)
    if isinstance(rows, Problem):
        return rows
    held: list[str] = []
    for row in rows:
        if row.state == "live" and row.collection in UPLOAD_COLLECTION_NAMES:
            outcome = record.hold_matters(io, rendered_dir, row.gen_id, command_path=command_path)
            if isinstance(outcome, Problem):
                return outcome
            held.append(row.gen_id)
    return tuple(held)


def level_all(
    io: Host, rendered_dir: PathLike, *,
    recovered: Sequence[derivedstores.StoreRecovery], command_path: str,
    held: Collection[str] = (),
) -> LevelReport | Problem:
    """Finish every read, demote short rows and hold live uploads, then point corpus aliases.

    A name in ``held`` is an upload-fed row ``hold_uploads`` set building before
    the recovery; it is read as the live row it was.
    """

    rows = record.read_generations(io, rendered_dir, command_path=command_path)
    if isinstance(rows, Problem):
        return rows
    rows = tuple(
        replace(row, state="live")
        if row.gen_id in held and row.state == "building" and row.collection in UPLOAD_COLLECTION_NAMES
        else row
        for row in rows
    )
    if not rows:
        return LevelReport((), (), ())

    live_collections: set[str] = set()
    for row in rows:
        if row.state == "live":
            if row.collection in live_collections:
                return Problem(
                    f"collection {row.collection} has multiple live generations",
                    f"Run {report.command('index report')} and restore a single live generation "
                    f"for {row.collection}, then run {report.command(command_path)} again.",
                )
            live_collections.add(row.collection)

    targets: dict[str, aliases.AliasTargets] = {}
    for row in rows:
        if row.state in ("built", "live") and row.collection not in targets:
            current = aliases.read_aliases(io, rendered_dir, row.collection, command_path=command_path)
            if isinstance(current, Problem):
                return current
            targets[row.collection] = current

    outcomes: list[LevelOutcome] = []
    password: str | None = None
    key: str | None = None
    for row in rows:
        uploads = row.collection in UPLOAD_COLLECTION_NAMES
        lexical_expected = (
            row.counts["indexed"] + row.counts["present"]
            if not uploads and "indexed" in row.counts and "present" in row.counts else None
        )
        dense_expected = None if uploads else row.counts.get("dense_total")
        outcome = LevelOutcome(
            row.gen_id, row.collection, row.state, "left", None, lexical_expected,
            None, dense_expected, None, None, row.corpus_lockfile,
        )
        if row.state in ("built", "live") and (
            uploads or (lexical_expected is not None and dense_expected is not None)
        ):
            if password is None:
                secret = derivedstores.store_secret(io, OPENSEARCH_PASSWORD_SECRET_NAME)
                if isinstance(secret, Problem):
                    return secret
                password = secret
            if key is None:
                secret = derivedstores.store_secret(io, QDRANT_SECRET_NAME)
                if isinstance(secret, Problem):
                    return secret
                key = secret
            lexical = derivedstores.opensearch_document_count(io, rendered_dir, password, row.gen_id)
            if isinstance(lexical, Problem):
                return lexical
            dense = derivedstores.qdrant_point_count(io, rendered_dir, key, row.gen_id)
            if isinstance(dense, Problem):
                return dense
            short = _short(lexical, lexical_expected) or _short(dense, dense_expected)
            outcome = replace(outcome, lexical_count=lexical, dense_count=dense, outcome="whole")
            if short:
                current = targets[row.collection]
                outcome = replace(
                    outcome, outcome="demoted",
                    lexical_alias="stands" if row.gen_id in current.lexical else None,
                    dense_alias="stands" if row.gen_id in current.dense else None,
                )
            elif row.state == "live":
                outcome = replace(outcome, outcome="held" if uploads else "aliased")
        outcomes.append(outcome)

    known = {row.gen_id for row in rows}
    for recovery in recovered:
        for name in recovery.names:
            if name not in known:
                outcomes.append(LevelOutcome(
                    name, None, "none", "left", None, None, None, None, None, None, None,
                ))
                known.add(name)

    builds: list[tuple[str, str]] = []
    promotes: list[str] = []
    for outcome in outcomes:
        if outcome.outcome == "held":
            holding = record.hold_matters(io, rendered_dir, outcome.name, command_path=command_path)
            if isinstance(holding, Problem):
                return holding
            continue
        if outcome.outcome != "demoted":
            continue
        if outcome.name in held and outcome.collection in UPLOAD_COLLECTION_NAMES:
            continue  # held building before the recovery
        demoted = record.demote_generation(
            io, rendered_dir, outcome.name,
            lexical_short=_short(outcome.lexical_count, outcome.lexical_expected),
            dense_short=_short(outcome.dense_count, outcome.dense_expected),
            command_path=command_path,
        )
        if isinstance(demoted, Problem):
            return demoted
        if outcome.collection in UPLOAD_COLLECTION_NAMES:
            continue
        assert outcome.collection is not None and outcome.corpus_lockfile is not None
        build = (outcome.collection, outcome.corpus_lockfile)
        if build not in builds:
            builds.append(build)
        if outcome.state == "live":
            promotes.append(outcome.name)

    for index, outcome in enumerate(outcomes):
        if outcome.outcome != "aliased":
            continue
        assert outcome.collection is not None
        current = targets[outcome.collection]
        lexical_alias = aliases.point_alias(
            io, rendered_dir, "lexical", outcome.collection, outcome.name, current.lexical,
            command_path=command_path,
        )
        if isinstance(lexical_alias, Problem):
            return lexical_alias
        dense_alias = aliases.point_alias(
            io, rendered_dir, "dense", outcome.collection, outcome.name, current.dense,
            command_path=command_path,
        )
        if isinstance(dense_alias, Problem):
            return dense_alias
        outcomes[index] = replace(outcome, lexical_alias=lexical_alias, dense_alias=dense_alias)
    return LevelReport(tuple(outcomes), tuple(builds), tuple(promotes))


def _store_reading(store: str, count: int | None, expected: int | None) -> str:
    if expected is None:
        return "absent" if count is None else str(count)
    template = _STORE_ABSENT if count is None else _STORE_SHORT if count < expected else _STORE_WHOLE
    return template.format(store=store, count=count, expected=expected)


def level_clause(outcome: LevelOutcome) -> str:
    """Describe one outcome without the row's clause separator."""

    values = asdict(outcome)
    if outcome.outcome == "left":
        template = (
            _ROWLESS_CLAUSE if outcome.state == "none" else
            _BUILDING_CLAUSE if outcome.state == "building" else
            _UNREADABLE_CLAUSE if outcome.state in ("built", "live") else _LEFT_CLAUSE
        )
    elif outcome.outcome == "held":
        template = _HELD_CLAUSE
    elif outcome.outcome == "aliased":
        template = _ALIASED_CLAUSE
    elif outcome.outcome == "whole":
        template = _UPLOAD_WHOLE_CLAUSE if outcome.collection in UPLOAD_COLLECTION_NAMES else _WHOLE_CLAUSE
    else:
        template = (
            _UPLOAD_DEMOTED_CLAUSE if outcome.collection in UPLOAD_COLLECTION_NAMES else
            _ABSENT_CLAUSE if outcome.lexical_count is None and outcome.dense_count is None
            else _DEMOTED_CLAUSE
        )
        values.update(
            lexical_reading=_store_reading("opensearch", outcome.lexical_count, outcome.lexical_expected),
            dense_reading=_store_reading("qdrant", outcome.dense_count, outcome.dense_expected),
            standing="".join(
                _ALIAS_STANDS.format(store=store)
                for store, result in (("lexical", outcome.lexical_alias), ("dense", outcome.dense_alias))
                if result == "stands"
            ),
        )
    return template.format(**values)


def level_clauses(result: LevelReport) -> tuple[str, ...]:
    """Describe every outcome in order, or the empty record in one clause."""

    return tuple(level_clause(outcome) for outcome in result.outcomes) or (_NO_GENERATIONS,)


def level_clause_patterns() -> tuple[re.Pattern[str], ...]:
    """Derive full-clause matchers from the same templates the restore row uses."""

    def expression(template: str, **fields: str) -> str:
        escaped = re.escape(template)
        for field, pattern in fields.items():
            escaped = escaped.replace(re.escape("{" + field + "}"), pattern)
        return escaped

    name = r"[A-Za-z0-9._-]+"
    alias = rf"(?:unchanged|(?:none|{name}(?:, {name})*) -> {name})"
    standing = "".join(
        "(?:" + expression(_ALIAS_STANDS, store=store) + ")?"
        for store in ("lexical", "dense")
    )
    readings = {
        field: "(?:" + "|".join(
            expression(template, store=store, count=r"\d+", expected=r"\d+")
            for template in (_STORE_WHOLE, _STORE_SHORT, _STORE_ABSENT)
        ) + ")"
        for field, store in (("lexical_reading", "opensearch"), ("dense_reading", "qdrant"))
    }
    counts = dict.fromkeys(("lexical_count", "lexical_expected", "dense_count", "dense_expected"), r"\d+")
    upload_counts = dict.fromkeys(("lexical_count", "dense_count"), r"\d+")
    return tuple(re.compile(pattern) for pattern in (
        expression(_NO_GENERATIONS),
        expression(_BUILDING_CLAUSE, name=name),
        expression(_LEFT_CLAUSE, name=name, state="(?:retired|failed)"),
        expression(_ROWLESS_CLAUSE, name=name),
        expression(_UNREADABLE_CLAUSE, name=name, state="(?:built|live)"),
        expression(_WHOLE_CLAUSE, name=name, state="built", **counts),
        expression(_ALIASED_CLAUSE, name=name, state="live", lexical_alias=alias, dense_alias=alias, **counts),
        expression(_DEMOTED_CLAUSE, name=name, state="(?:built|live)", standing=standing, **readings),
        expression(_ABSENT_CLAUSE, name=name, standing=standing),
        expression(_UPLOAD_WHOLE_CLAUSE, name=name, **upload_counts),
        expression(_HELD_CLAUSE, name=name, **upload_counts),
        expression(
            _UPLOAD_DEMOTED_CLAUSE, name=name, state="(?:built|live)", standing=standing,
            lexical_reading="absent", dense_reading=r"(?:\d+|absent)",
        ),
        expression(
            _UPLOAD_DEMOTED_CLAUSE, name=name, state="(?:built|live)", standing=standing,
            lexical_reading=r"\d+", dense_reading="absent",
        ),
    ))


def level_audit(result: LevelReport) -> Mapping[str, object]:
    """Return ids, lifecycle outcomes, and store counts without clause prose."""

    entries: dict[str, object] = {}
    for outcome in result.outcomes:
        entry: dict[str, object] = {
            "collection": outcome.collection, "state": outcome.state, "outcome": outcome.outcome,
            "lexical_count": outcome.lexical_count, "lexical_expected": outcome.lexical_expected,
            "dense_count": outcome.dense_count, "dense_expected": outcome.dense_expected,
            "lexical_alias": outcome.lexical_alias, "dense_alias": outcome.dense_alias,
        }
        if outcome.outcome == "held" and result.points is not None:
            entry["points"] = bindingcheck.binding_audit(result.points)
        entries[outcome.name] = entry
    return entries


def next_commands(result: LevelReport) -> tuple[str, ...]:
    """Return corpus builds with their recorded lockfiles, then corpus promotions."""

    return (
        *(f"index build {collection} --lockfile {label}" for collection, label in result.next_builds),
        *(f"index promote {name}" for name in result.next_promotes),
    )
