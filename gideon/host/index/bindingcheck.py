"""Compare matter points with the binding record and repair a held generation."""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, fields, replace
from itertools import batched
from typing import Any, Final, Literal
from uuid import UUID

from gideon.host import derivedstores, report, stack, staging, worker
from gideon.host.corpus.record import database_fix
from gideon.host.corpus.snapshots import retry_fix
from gideon.host.index import record
from gideon.host.index.generations import valid_generation_name
from gideon.host.render.opensearch import (
    OPENSEARCH_PASSWORD_SECRET_NAME,
    OPENSEARCH_SERVICE_NAME,
)
from gideon.host.render.qdrant import QDRANT_SECRET_NAME, QDRANT_SERVICE_NAME
from gideon.host.render.worker import (
    BIND_TASK,
    BINDING_QUEUE,
    BINDING_STATES,
    FILL_TASK,
    MATTERS_GENERATION_PATTERN,
    TENANT_PATTERN,
    UNBIND_TASK,
)
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

PAGE_SIZE: Final = 512  # exempt: mechanics
MATTER_LIMIT: Final = 20  # exempt: mechanics
REOPEN_BATCH: Final = 256  # exempt: mechanics
_KEYS = ("kb_id", "doc_id")

_REOPEN = """
SELECT count(*) FILTER (WHERE public.binding_reopen(b.kb_id, b.doc_id) = 'reopened')
FROM jsonb_to_recordset(:'pairs'::jsonb) AS b(kb_id text, doc_id text);
"""
_FILL = """
SELECT count(*) FILTER (WHERE public.binding_fill(b.kb_id, b.doc_id) = 'asked')
FROM jsonb_to_recordset(:'pairs'::jsonb) AS b(kb_id text, doc_id text);
"""
_SWITCH_ASK = """\\set QUIET on
BEGIN;
WITH live AS (
    SELECT gen_id, promoted_at FROM public.index_generations
    WHERE gen_id = :'v_name' AND collection = 'matters' AND state = 'live'
), inserted AS (
    INSERT INTO public.binding_switch_asks (gen_id, promoted_at)
    SELECT gen_id, promoted_at FROM live
    ON CONFLICT (gen_id, promoted_at) DO NOTHING
    RETURNING gen_id
), regrouped AS (
    SELECT count(public.matter_regroup_ask(t.kb_id)) AS tenants
    FROM (SELECT DISTINCT kb_id FROM public.kb_documents WHERE state = 'indexed') AS t
    WHERE EXISTS (SELECT 1 FROM inserted)
)
SELECT CASE WHEN EXISTS (SELECT 1 FROM inserted) THEN (
    SELECT count(*) FILTER (WHERE public.binding_ask(b.kb_id, b.doc_id) = 'asked')
    FROM public.kb_documents AS b
    WHERE b.state IN ('pending', 'removing')
)::text ELSE 'null' END
FROM live, regrouped;
COMMIT;
"""
_ASK = """
SELECT count(*) FILTER (WHERE public.binding_ask(b.kb_id, b.doc_id) = 'asked')
FROM public.kb_documents AS b
WHERE b.state IN ('pending', 'removing') AND (:'tenant' = '' OR b.kb_id = :'tenant');
"""

_BINDINGS = """
SELECT json_build_array(b.kb_id, b.doc_id, b.state,
    (SELECT count(*) FROM public.chunks c WHERE c.doc_id = b.doc_id))
FROM public.kb_documents b
WHERE (:'tenant' = '' OR b.kb_id = :'tenant');
"""
_SWITCH_RECORDED = """
SELECT to_json(EXISTS (
    SELECT 1 FROM public.binding_switch_asks AS a
    JOIN public.index_generations AS g USING (gen_id, promoted_at)
    WHERE g.gen_id = :'v_name' AND g.collection = 'matters' AND g.state = 'live'
));
"""
_HELD = """
SELECT to_json(d.doc_id)
FROM public.documents AS d
WHERE d.doc_id IN (SELECT jsonb_array_elements_text(:'doc_ids'::jsonb))
  AND d.profile = 'matter' AND d.status IN ('processing', 'ready')
  AND NOT EXISTS (
      SELECT 1 FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id AND b.state = 'indexed'
  );
"""
_JOBS = f"""
SELECT json_build_array(args->>'kb_id', args->>'doc_id', task_name)
FROM public.procrastinate_jobs
WHERE queue_name = '{BINDING_QUEUE}' AND status IN ('todo', 'doing')
  AND task_name IN ('{BIND_TASK}', '{UNBIND_TASK}', '{FILL_TASK}')
  AND (:'tenant' = '' OR args->>'kb_id' = :'tenant')
"""
_FAILED_FILLS = f"""
SELECT json_build_array(kb_id, doc_id, '{FILL_TASK}', status)
FROM (
    SELECT DISTINCT ON (args->>'kb_id', args->>'doc_id')
        args->>'kb_id' AS kb_id, args->>'doc_id' AS doc_id, status
    FROM public.procrastinate_jobs
    WHERE queue_name = '{BINDING_QUEUE}' AND task_name = '{FILL_TASK}'
      AND (:'tenant' = '' OR args->>'kb_id' = :'tenant')
    ORDER BY args->>'kb_id', args->>'doc_id', id DESC
) AS newest
WHERE status = 'failed';
"""
_SELECTION = """
SELECT coalesce(to_json((SELECT kb_id FROM public.kb_documents
    ORDER BY greatest(added_at, indexed_at) DESC, kb_id COLLATE "C" LIMIT 1)), 'null'::json);
"""


@dataclass(frozen=True, slots=True, order=True)
class Pair:
    kb_id: str
    doc_id: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoreCounts:
    pairs: Counter[Pair] = field(default_factory=Counter, repr=False)
    unkeyed: int = 0
    keyless: Counter[str] = field(default_factory=Counter, repr=False)


@dataclass(frozen=True, slots=True)
class Reading:
    dense: StoreCounts
    lexical: StoreCounts
    bindings: dict[Pair, tuple[str, int]] = field(repr=False)
    jobs: Counter[tuple[Pair, str]] = field(repr=False)
    failed_fills: set[Pair] = field(default_factory=set, repr=False)
    held: frozenset[str] = field(default_factory=frozenset, repr=False)


def _tenant(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(TENANT_PATTERN, value) is not None


def _store_key(kb: Any, doc: Any, tenant: str | None) -> tuple[str | None, str | None]:
    if (tenant is not None and tenant != kb) or (kb is not None and not _tenant(kb)):
        raise ValueError
    if doc is not None and (not isinstance(doc, str) or not staging.DIGEST_PATTERN.fullmatch(doc)):
        raise ValueError
    return kb, doc


def _pair(kb: str, doc: str, tenant: str | None) -> Pair:
    if None in _store_key(kb, doc, tenant):
        raise ValueError
    return Pair(kb, doc)


def _count(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _record_rows(
    host: Host, rendered_dir: PathLike, sql: str, command_path: str,
) -> list[Any] | Problem:
    result = record.run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"binding read failed (exit {result.returncode})", fix)
    try:
        return [json.loads(line) for line in result.stdout.splitlines()]
    except ValueError:
        return Problem("invalid binding record reply", fix)


def select_matter(host: Host, rendered_dir: PathLike, *, command_path: str) -> str | None | Problem:
    """Select the drill's most recently changed tenant, if any."""

    rows = _record_rows(host, rendered_dir, _SELECTION, command_path)
    if isinstance(rows, Problem):
        return rows
    if len(rows) != 1 or not (rows[0] is None or _tenant(rows[0])):
        return Problem("invalid drill matter selection", database_fix(rendered_dir, command_path))
    return rows[0]


def outstanding_jobs(host: Host, rendered_dir: PathLike, *, command_path: str) -> int | Problem:
    """Count queued and running binding jobs across all tenants."""

    sql = worker.bind("tenant", "") + "\nSELECT count(*) FROM (" + _JOBS + ") AS outstanding;"
    rows = _record_rows(host, rendered_dir, sql, command_path)
    if isinstance(rows, Problem):
        return rows
    if len(rows) != 1 or type(rows[0]) is not int or rows[0] < 0:
        return Problem("invalid binding job count", database_fix(rendered_dir, command_path))
    return rows[0]


def switch_recorded(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str,
) -> bool | Problem:
    """Check whether the live promotion already recorded its switch ask."""

    fix = database_fix(rendered_dir, command_path)
    if not valid_generation_name(name) or not re.fullmatch(MATTERS_GENERATION_PATTERN, name):
        return Problem("invalid matters generation", fix)
    sql = worker.bind("v_name", name) + "\n" + _SWITCH_RECORDED
    rows = _record_rows(host, rendered_dir, sql, command_path)
    if isinstance(rows, Problem):
        return rows
    if len(rows) != 1 or type(rows[0]) is not bool:
        return Problem("invalid switch ask reply", fix)
    return rows[0]


def _record(
    host: Host, rendered_dir: PathLike, tenant: str | None, command_path: str,
) -> tuple[dict[Pair, tuple[str, int]], Counter[tuple[Pair, str]], set[Pair]] | Problem:
    prefix = worker.bind("tenant", tenant or "") + "\n"
    bindings: dict[Pair, tuple[str, int]] = {}
    jobs: Counter[tuple[Pair, str]] = Counter()
    failed_fills: set[Pair] = set()
    try:
        rows = _record_rows(host, rendered_dir, prefix + _BINDINGS, command_path)
        if isinstance(rows, Problem):
            return rows
        for row in rows:
            if not isinstance(row, list) or len(row) != 4 or row[2] not in BINDING_STATES:
                raise ValueError
            pair = _pair(row[0], row[1], tenant)
            if pair in bindings:
                raise ValueError
            bindings[pair] = row[2], _count(row[3])
        rows = _record_rows(host, rendered_dir, prefix + _JOBS + "UNION ALL" + _FAILED_FILLS, command_path)
        if isinstance(rows, Problem):
            return rows
        for row in rows:
            if not isinstance(row, list):
                raise ValueError
            if len(row) == 4 and row[2:] == [FILL_TASK, "failed"]:
                failed_fills.add(_pair(row[0], row[1], tenant))
                continue
            if len(row) != 3 or row[2] not in (BIND_TASK, UNBIND_TASK, FILL_TASK):
                raise ValueError
            jobs[_pair(row[0], row[1], tenant), row[2]] += 1
    except ValueError:
        return Problem("invalid binding or job row", database_fix(rendered_dir, command_path))
    return bindings, jobs, failed_fills


def _held(
    host: Host, rendered_dir: PathLike, keyless: Counter[str], command_path: str,
) -> frozenset[str] | Problem:
    """Only the record can protect a listed document's keyless points."""

    held: set[str] = set()
    for batch in batched(sorted(keyless), REOPEN_BATCH):
        sql = worker.bind("doc_ids", json.dumps(batch, separators=(",", ":"))) + "\n" + _HELD
        rows = _record_rows(host, rendered_dir, sql, command_path)
        if isinstance(rows, Problem):
            return rows
        asked = set(batch)
        for doc_id in rows:
            if (not isinstance(doc_id, str) or not staging.DIGEST_PATTERN.fullmatch(doc_id)
                    or doc_id not in asked or doc_id in held):
                return Problem("invalid binding record reply", database_fix(rendered_dir, command_path))
            held.add(doc_id)
    return frozenset(held)


def _point_order(value: object) -> tuple[int, int]:
    """Qdrant scrolls unsigned numbers first, then UUIDs."""

    if type(value) is int and 0 <= value < 2**64:
        return 0, value
    if isinstance(value, str):
        return 1, UUID(value).int
    raise ValueError


def _dense(host: Host, rendered_dir: PathLike, name: str, tenant: str | None) -> StoreCounts | Problem:
    key = derivedstores.store_secret(host, QDRANT_SECRET_NAME)
    if isinstance(key, Problem):
        return key
    body: dict[str, object] = {"limit": PAGE_SIZE, "with_payload": _KEYS, "with_vector": False}
    if tenant is not None:
        body["filter"] = {"must": [{"key": "kb_id", "match": {"value": tenant}}]}
    counts: Counter[Pair] = Counter()
    keyless: Counter[str] = Counter()
    missing = 0
    previous: tuple[int, int] | None = None
    while True:
        reply = derivedstores.qdrant_request(
            host, rendered_dir, key, "POST", f"/collections/{name}/points/scroll", body=body, diagnostics=False,
        )
        if isinstance(reply, Problem):
            return reply
        try:
            data: Any = reply.data
            result = data["result"]
            points = result["points"]
            offset = result["next_page_offset"]
            if not isinstance(points, list) or len(points) > PAGE_SIZE:
                raise ValueError
            for point in points:
                order = _point_order(point["id"])
                if previous is not None and order <= previous:
                    raise ValueError
                previous = order
                payload = point["payload"]
                if not isinstance(payload, dict):
                    raise ValueError
                kb, doc = _store_key(payload.get("kb_id"), payload.get("doc_id"), tenant)
                if doc is None:
                    missing += 1
                elif kb is None:
                    keyless[doc] += 1
                else:
                    counts[Pair(kb, doc)] += 1
            if offset is None:
                return StoreCounts(counts, missing, keyless)
            if not points or previous is None or _point_order(offset) <= previous:
                raise ValueError
            body["offset"] = offset
        except (KeyError, TypeError, ValueError):
            return Problem("invalid qdrant scroll", stack.logs_fix(rendered_dir, QDRANT_SERVICE_NAME))


def _shards(data: Any) -> None:
    if _count(data["_shards"]["failed"]) != 0:
        raise ValueError


def _refresh(host: Host, rendered_dir: PathLike, name: str, password: str) -> Problem | None:
    refresh = derivedstores.opensearch_request(
        host, rendered_dir, password, "POST", f"/{name}/_refresh", diagnostics=False,
    )
    if isinstance(refresh, Problem):
        return refresh
    try:
        _shards(refresh.data)
    except (KeyError, TypeError, ValueError):
        return Problem("invalid opensearch refresh or failed shard", stack.logs_fix(rendered_dir, OPENSEARCH_SERVICE_NAME))
    return None


def _lexical(host: Host, rendered_dir: PathLike, name: str, tenant: str | None) -> StoreCounts | Problem:
    password = derivedstores.store_secret(host, OPENSEARCH_PASSWORD_SECRET_NAME)
    if isinstance(password, Problem):
        return password
    problem = _refresh(host, rendered_dir, name, password)
    if problem is not None:
        return problem
    fix = stack.logs_fix(rendered_dir, OPENSEARCH_SERVICE_NAME)

    # The missing bucket keeps a document missing both fields in the count just once.
    composite: dict[str, Any] = {
        "size": PAGE_SIZE,
        "sources": [{key: {"terms": {"field": key, "missing_bucket": True}}} for key in _KEYS],
    }
    body: dict[str, object] = {"size": 0, "aggs": {"pairs": {"composite": composite}}}
    if tenant is not None:
        body["query"] = {"term": {"kb_id": tenant}}
    counts: Counter[Pair] = Counter()
    missing = 0
    previous: tuple[str, str] | None = None
    while True:
        reply = derivedstores.opensearch_request(
            host, rendered_dir, password, "POST", f"/{name}/_search", body=body, diagnostics=False,
        )
        if isinstance(reply, Problem):
            return reply
        try:
            data: Any = reply.data
            _shards(data)
            if data["timed_out"] is not False:
                raise ValueError
            page = data["aggregations"]["pairs"]
            buckets = page["buckets"]
            if not isinstance(buckets, list) or len(buckets) > PAGE_SIZE:
                raise ValueError
            for bucket in buckets:
                key = bucket["key"]
                kb, doc = _store_key(key["kb_id"], key["doc_id"], tenant)
                count = _count(bucket["doc_count"])
                if not count or set(key) != set(_KEYS):
                    raise ValueError
                if kb is None or doc is None:
                    missing += count
                else:
                    counts[Pair(kb, doc)] = count
                order = (kb or "", doc or "")
                if previous is not None and order <= previous:
                    raise ValueError
                previous = order
            if "after_key" not in page:
                return StoreCounts(counts, missing)
            after = page["after_key"]
            if not buckets or not isinstance(after, dict) or set(after) != set(_KEYS):
                raise ValueError
            kb, doc = _store_key(after["kb_id"], after["doc_id"], tenant)
            if previous is None or (kb or "", doc or "") < previous:
                raise ValueError
            composite["after"] = after
        except (KeyError, TypeError, ValueError):
            return Problem("invalid opensearch aggregation or failed shard", fix)


def read(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str, tenant: str | None = None,
) -> Reading | Problem:
    """Read stores before the record so a completed unbind leaves no writer."""

    if not valid_generation_name(name) or not re.fullmatch(MATTERS_GENERATION_PATTERN, name):
        return Problem("invalid matters generation", database_fix(rendered_dir, command_path))
    if tenant is not None and not _tenant(tenant):
        return Problem("invalid matter selection", database_fix(rendered_dir, command_path))
    dense = _dense(host, rendered_dir, name, tenant)
    if isinstance(dense, Problem):
        return dense
    lexical = _lexical(host, rendered_dir, name, tenant)
    if isinstance(lexical, Problem):
        return lexical
    rows = _record(host, rendered_dir, tenant, command_path)
    if isinstance(rows, Problem):
        return rows
    held = _held(host, rendered_dir, dense.keyless, command_path)
    if isinstance(held, Problem):
        return held
    # Include strays in the census total while retaining their individual delete scopes.
    unkeyed = dense.unkeyed + sum(count for doc, count in dense.keyless.items() if doc not in held)
    return Reading(replace(dense, unkeyed=unkeyed), lexical, *rows, held=held)


@dataclass(frozen=True, slots=True)
class Judgement:
    verdicts: dict[Pair, str] = field(repr=False)
    dense_unkeyed: int
    lexical_unkeyed: int
    strays: Counter[str] = field(default_factory=Counter, repr=False)


def judge(reading: Reading) -> Judgement:
    """Over takes precedence even when the other store is short."""

    verdicts: dict[Pair, str] = {}
    for pair in reading.bindings.keys() | reading.dense.pairs.keys() | reading.lexical.pairs.keys():
        binding = reading.bindings.get(pair)
        if binding is None:
            verdicts[pair] = "unbound"
            continue
        state, expected = binding
        if state != "indexed":
            task = BIND_TASK if state == "pending" else UNBIND_TASK
            verdicts[pair] = "in_flight" if (pair, task) in reading.jobs else "stalled"
            continue
        counts = reading.dense.pairs[pair], reading.lexical.pairs[pair]
        if max(counts) > expected:
            verdicts[pair] = "over"
        elif min(counts) < expected:
            verdicts[pair] = "short"
        else:
            verdicts[pair] = "whole"
    strays = Counter({doc: count for doc, count in reading.dense.keyless.items() if doc not in reading.held})
    return Judgement(verdicts, reading.dense.unkeyed, reading.lexical.unkeyed, strays)


@dataclass(frozen=True, slots=True, kw_only=True)
class Counts:
    whole: int = 0
    short: int = 0
    over: int = 0
    in_flight: int = 0
    stalled: int = 0
    unbound: int = 0


@dataclass(frozen=True, slots=True)
class BindingReport(Counts):
    tenants: int
    dense_unkeyed: int
    lexical_unkeyed: int
    agrees: bool
    matters: tuple[tuple[str, Counts], ...]
    settled: int = 0
    dense_deleted: int = 0
    lexical_deleted: int = 0
    reopened: int = 0
    asked: int = 0


_CLAUSE = (
    "points: {tenants} matters, {whole} whole, {short} short, {over} over, "
    "{in_flight} in flight, {stalled} stalled, {unbound} unbound, "
    "unkeyed qdrant {dense_unkeyed} opensearch {lexical_unkeyed}, "
    "deleted qdrant {dense_deleted} opensearch {lexical_deleted}, "
    "{reopened} reopened, {asked} asked, {settled} settled between reads"
)


def binding_audit(report: BindingReport) -> dict[str, int]:
    return {item.name: getattr(report, item.name) for item in fields(report) if item.name not in ("matters", "agrees")}


def binding_clause(report: BindingReport) -> str:
    return _CLAUSE.format(**binding_audit(report))


def binding_clause_pattern() -> re.Pattern[str]:
    return re.compile(_CLAUSE.format_map(defaultdict(lambda: r"[0-9]+")))


def matter_lines(report: BindingReport) -> tuple[str, ...]:
    lines = [
        f"matter {kb}: {counts.short} short, {counts.over} over, "
        f"{counts.stalled} stalled, {counts.unbound} unbound"
        for kb, counts in report.matters[:MATTER_LIMIT]
    ]
    if len(report.matters) > MATTER_LIMIT:
        lines.append(f"{len(report.matters) - MATTER_LIMIT} more matters disagree")
    return tuple(lines)


def summarize(first: Judgement, second: Judgement | None = None) -> BindingReport:
    """Keep the first census, discounting disagreements that did not persist."""

    totals: Counter[str] = Counter()
    matters: dict[str, Counter[str]] = defaultdict(Counter)
    settled = 0
    for pair, verdict in first.verdicts.items():
        if verdict not in ("whole", "in_flight"):
            if second is not None and second.verdicts.get(pair) != verdict:
                settled += 1
                continue
            matters[pair.kb_id][verdict] += 1
        totals[verdict] += 1
    dense, lexical = first.dense_unkeyed, first.lexical_unkeyed
    if second is not None:
        if not second.dense_unkeyed:
            settled += dense
            dense = 0
        if not second.lexical_unkeyed:
            settled += lexical
            lexical = 0
    return BindingReport(
        **totals, tenants=len({pair.kb_id for pair in first.verdicts}),
        dense_unkeyed=dense, lexical_unkeyed=lexical, agrees=not (matters or dense or lexical),
        matters=tuple((kb, Counts(**counts)) for kb, counts in sorted(matters.items())), settled=settled,
    )


def confirmed_read(host: Host, rendered_dir: PathLike, name: str, *, command_path: str) -> BindingReport | Problem:
    """Repeat a disagreeing census once, including its record reads."""

    reading = read(host, rendered_dir, name, command_path=command_path)
    if isinstance(reading, Problem):
        return reading
    first = judge(reading)
    report = summarize(first)
    if report.agrees:
        return report
    again = read(host, rendered_dir, name, command_path=command_path)
    if isinstance(again, Problem):
        return again
    return summarize(first, judge(again))


def _dense_filter(target: Pair | str | None, tenant: str | None) -> dict[str, object]:
    """A pair, one listed keyless document, or points with no document at all."""

    if isinstance(target, Pair):
        return {"must": [
            {"key": "kb_id", "match": {"value": target.kb_id}},
            {"key": "doc_id", "match": {"value": target.doc_id}},
        ]}
    if target is not None:
        return {"must": [
            {"key": "doc_id", "match": {"value": target}},
            {"is_empty": {"key": "kb_id"}},
        ]}
    conditions: list[dict[str, object]] = [{"is_empty": {"key": "doc_id"}}]
    if tenant is not None:
        conditions.append({"key": "kb_id", "match": {"value": tenant}})
    return {"must": conditions}


def _lexical_query(pair: Pair | None, tenant: str | None) -> dict[str, object]:
    if pair is not None:
        return {"bool": {"filter": [{"term": {"kb_id": pair.kb_id}}, {"term": {"doc_id": pair.doc_id}}]}}
    # Negate the conjunction so a document missing both keys is deleted only once.
    present = {"bool": {"filter": [{"exists": {"field": key}} for key in _KEYS]}}
    missing: dict[str, object] = {"must_not": [present]}
    if tenant is not None:
        missing["filter"] = [{"term": {"kb_id": tenant}}]
    return {"bool": missing}


@dataclass(frozen=True, slots=True, repr=False)
class _Stores:
    host: Host
    rendered_dir: PathLike
    name: str
    key: str
    password: str

    def delete_dense(self, target: Pair | str | None, tenant: str | None) -> Problem | None:
        reply = derivedstores.qdrant_request(
            self.host, self.rendered_dir, self.key, "POST", f"/collections/{self.name}/points/delete?wait=true",
            body={"filter": _dense_filter(target, tenant)}, diagnostics=False,
        )
        if isinstance(reply, Problem):
            return reply
        data = reply.data
        if (not isinstance(data, dict) or data.get("status") != "ok"
                or not isinstance(data.get("result"), dict) or data["result"].get("status") != "completed"):
            return Problem("incomplete qdrant delete", stack.logs_fix(self.rendered_dir, QDRANT_SERVICE_NAME))
        return None

    def delete_lexical(self, pair: Pair | None, tenant: str | None) -> int | Problem:
        # A delete matching nothing skips its own refresh, hiding an in-progress write.
        problem = _refresh(self.host, self.rendered_dir, self.name, self.password)
        if problem is not None:
            return problem
        reply = derivedstores.opensearch_request(
            self.host, self.rendered_dir, self.password, "POST", f"/{self.name}/_delete_by_query?refresh=true",
            body={"query": _lexical_query(pair, tenant)}, diagnostics=False,
        )
        if isinstance(reply, Problem):
            return reply
        try:
            data: Any = reply.data
            if data["timed_out"] is not False or data["failures"] != []:
                raise ValueError
            if "_shards" in data:
                _shards(data)
            return _count(data["deleted"])
        except (KeyError, TypeError, ValueError):
            return Problem("incomplete opensearch delete", stack.logs_fix(self.rendered_dir, OPENSEARCH_SERVICE_NAME))

    def remaining(self, target: Pair | str) -> tuple[int, int] | Problem:
        dense = derivedstores.qdrant_request(
            self.host, self.rendered_dir, self.key, "POST", f"/collections/{self.name}/points/count",
            body={"filter": _dense_filter(target, None), "exact": True}, diagnostics=False,
        )
        if isinstance(dense, Problem):
            return dense
        try:
            data: Any = dense.data
            if data["status"] != "ok":
                raise ValueError
            points = _count(data["result"]["count"])
        except (KeyError, TypeError, ValueError):
            return Problem("invalid qdrant pair count", stack.logs_fix(self.rendered_dir, QDRANT_SERVICE_NAME))
        if isinstance(target, str):
            return points, 0
        lexical = derivedstores.opensearch_request(
            self.host, self.rendered_dir, self.password, "POST", f"/{self.name}/_count",
            body={"query": _lexical_query(target, None)}, diagnostics=False,
        )
        if isinstance(lexical, Problem):
            return lexical
        try:
            _shards(lexical.data)
            data = lexical.data
            return points, _count(data["count"])
        except (KeyError, TypeError, ValueError):
            return Problem("invalid opensearch pair count", stack.logs_fix(self.rendered_dir, OPENSEARCH_SERVICE_NAME))


def _progress(problem: Problem, counts: BindingReport, command_path: str) -> Problem:
    fix = problem.fix
    if report.command(command_path) not in fix:
        fix = retry_fix(fix, command_path=command_path)
    return replace(problem, problem=f"{problem.problem}; {binding_clause(counts)}", fix=fix)


def _change_count(
    host: Host, rendered_dir: PathLike, sql: str, command_path: str,
) -> int | Problem:
    result = record.run_sql(host, rendered_dir, sql, command_path)
    if isinstance(result, Problem):
        return result
    fix = database_fix(rendered_dir, command_path)
    if result.returncode != 0:
        return Problem(f"binding command failed (exit {result.returncode})", fix)
    try:
        return _count(json.loads(result.stdout))
    except ValueError:
        return Problem("invalid binding command count", fix)


def _delete_points(
    stores: _Stores, reading: Reading, pairs: list[Pair], tenant: str | None,
    strays: Counter[str], counts: BindingReport, command_path: str,
) -> BindingReport | Problem:
    # Qdrant reports completion, not a number. Start with the census and
    # discount survivors before crediting any second delete.
    targets: Counter[Pair | str] = Counter({pair: reading.dense.pairs[pair] for pair in pairs})
    targets.update(strays)
    missing_doc = counts.dense_unkeyed - strays.total()
    for attempt in range(2):
        for target, count in targets.items():
            problem = stores.delete_dense(target, tenant)
            if problem is not None:
                return _progress(problem, counts, command_path)
            counts = replace(counts, dense_deleted=counts.dense_deleted + count)
            if isinstance(target, Pair):
                deleted = stores.delete_lexical(target, tenant)
                if isinstance(deleted, Problem):
                    return _progress(deleted, counts, command_path)
                counts = replace(counts, lexical_deleted=counts.lexical_deleted + deleted)

        if attempt == 0:
            if missing_doc:
                problem = stores.delete_dense(None, tenant)
                if problem is not None:
                    return _progress(problem, counts, command_path)
                counts = replace(counts, dense_deleted=counts.dense_deleted + missing_doc)
            if reading.lexical.unkeyed:
                deleted = stores.delete_lexical(None, tenant)
                if isinstance(deleted, Problem):
                    return _progress(deleted, counts, command_path)
                counts = replace(counts, lexical_deleted=counts.lexical_deleted + deleted)

        survivors: Counter[Pair | str] = Counter()
        for target, count in targets.items():
            left = stores.remaining(target)
            if isinstance(left, Problem):
                return _progress(left, counts, command_path)
            points, documents = left
            if points or documents:
                survivors[target] = points
                counts = replace(counts, dense_deleted=counts.dense_deleted - min(points, count))
        if not survivors:
            return counts
        targets = survivors
    kind = "pairs" if all(isinstance(target, Pair) for target in targets) else "targets"
    return Problem(
        f"{len(targets)} {kind} still have points after two deletes; {binding_clause(counts)}",
        f"Run {report.command(command_path)} again.",
    )


def _clean(
    host: Host, rendered_dir: PathLike, name: str, reading: Reading, tenant: str | None, command_path: str,
) -> tuple[BindingReport, list[Pair]] | Problem:
    """Delete and verify stray points before asking for any indexed pair to be written."""

    judgement = judge(reading)
    counts = summarize(judgement)
    deletes: list[Pair] = []
    marks: list[Pair] = []
    for pair, verdict in judgement.verdicts.items():
        if verdict in ("unbound", "over") or reading.bindings[pair][0] == "removing":
            deletes.append(pair)
        if verdict in ("short", "over"):
            marks.append(pair)

    if deletes or counts.dense_unkeyed or counts.lexical_unkeyed:
        key = derivedstores.store_secret(host, QDRANT_SECRET_NAME)
        if isinstance(key, Problem):
            return _progress(key, counts, command_path)
        password = derivedstores.store_secret(host, OPENSEARCH_PASSWORD_SECRET_NAME)
        if isinstance(password, Problem):
            return _progress(password, counts, command_path)
        stores = _Stores(host, rendered_dir, name, key, password)
        outcome = _delete_points(stores, reading, sorted(deletes), tenant, judgement.strays, counts, command_path)
        if isinstance(outcome, Problem):
            return outcome
        counts = outcome

    return counts, sorted(marks)


def _batches(
    host: Host, rendered_dir: PathLike, marks: list[Pair], counts: BindingReport, command_path: str,
    operation: Literal["reopen", "fill"],
) -> int | Problem:
    statement = _REOPEN if operation == "reopen" else _FILL
    changed = 0
    for batch in batched(marks, REOPEN_BATCH):
        payload = [{"kb_id": pair.kb_id, "doc_id": pair.doc_id} for pair in batch]
        sql = worker.bind("pairs", json.dumps(payload, separators=(",", ":"))) + "\n" + statement
        answered = _change_count(host, rendered_dir, sql, command_path)
        if isinstance(answered, Problem):
            return _progress(answered, counts, command_path)
        if answered > len(batch):
            return _progress(Problem(f"invalid {operation} count", database_fix(rendered_dir, command_path)), counts, command_path)
        changed += answered
        if operation == "reopen":
            counts = replace(counts, reopened=changed)
    return changed


def repair(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str, tenant: str | None = None,
) -> BindingReport | Problem:
    """Repair one fresh reading while the caller holds the generation building."""

    reading = read(host, rendered_dir, name, command_path=command_path, tenant=tenant)
    if isinstance(reading, Problem):
        return reading
    cleaned = _clean(host, rendered_dir, name, reading, tenant, command_path)
    if isinstance(cleaned, Problem):
        return cleaned
    counts, marks = cleaned
    reopened = _batches(host, rendered_dir, marks, counts, command_path, "reopen")
    if isinstance(reopened, Problem):
        return reopened
    return replace(counts, reopened=reopened)


@dataclass(frozen=True, slots=True)
class CandidatePass:
    """One candidate census and the work it leaves for a later pass."""

    report: BindingReport
    fills: int
    jobs: int
    whole: bool
    failed: int = 0


def check_candidate(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str, unattended: bool = False,
) -> CandidatePass | Problem:
    """Check the candidate once, filling indexed pairs without changing their state."""

    reading = read(host, rendered_dir, name, command_path=command_path)
    if isinstance(reading, Problem):
        return reading
    cleaned = _clean(host, rendered_dir, name, reading, None, command_path)
    if isinstance(cleaned, Problem):
        return cleaned
    counts, marks = cleaned
    failed = 0
    if unattended:
        eligible = [pair for pair in marks if pair not in reading.failed_fills]
        failed = len(marks) - len(eligible)
        marks = eligible
    fills = _batches(host, rendered_dir, marks, counts, command_path, "fill")
    if isinstance(fills, Problem):
        return fills
    jobs = reading.jobs.total()
    whole = not (counts.dense_deleted or counts.lexical_deleted or marks or jobs or failed)
    return CandidatePass(counts, fills, jobs, whole, failed)


def fill_figures(
    candidate: CandidatePass | None, *, room_refused: bool = False, build_busy: bool = False,
) -> dict[str, int]:
    """Name a pass's figures for the row, zero where the room stopped it before the check."""

    counts = candidate.report if candidate is not None else BindingReport(
        tenants=0, dense_unkeyed=0, lexical_unkeyed=0, agrees=True, matters=(),
    )
    return {
        "fill_indexed": counts.whole + counts.short + counts.over,
        "fill_whole": counts.whole,
        "fill_short": counts.short,
        "fill_over": counts.over,
        "fill_unbound": counts.unbound,
        "fill_dense_unkeyed": counts.dense_unkeyed,
        "fill_lexical_unkeyed": counts.lexical_unkeyed,
        "fill_dense_deleted": counts.dense_deleted,
        "fill_lexical_deleted": counts.lexical_deleted,
        "fill_asked": candidate.fills if candidate is not None else 0,
        "fill_jobs": candidate.jobs if candidate is not None else 0,
        "fill_failed": candidate.failed if candidate is not None else 0,
        "fill_room_refused": int(room_refused),
        "fill_build_busy": int(build_busy),
    }


def switch_ask(
    host: Host, rendered_dir: PathLike, name: str, *, command_path: str,
) -> int | None | Problem:
    """Ask for binding and regroup jobs once per live promotion."""

    fix = database_fix(rendered_dir, command_path)
    if not valid_generation_name(name) or not re.fullmatch(MATTERS_GENERATION_PATTERN, name):
        return Problem("invalid matters generation", fix)
    sql = worker.bind("v_name", name) + "\n" + _SWITCH_ASK
    rows = _record_rows(host, rendered_dir, sql, command_path)
    if isinstance(rows, Problem):
        return rows
    if not rows:
        return Problem(f"{name} is no longer live", f"Run {report.command(f'index report {name}')} to read its state.")
    if rows == [None]:
        return None
    if len(rows) != 1 or type(rows[0]) is not int or rows[0] < 0:
        return Problem("invalid switch ask count", fix)
    return rows[0]


def ask(
    host: Host, rendered_dir: PathLike, counts: BindingReport, *, command_path: str, tenant: str | None = None,
) -> BindingReport | Problem:
    """Ask after promotion, selecting jobs owed by the current record alone."""

    if tenant is not None and not _tenant(tenant):
        return Problem("invalid matter selection", database_fix(rendered_dir, command_path))
    sql = worker.bind("tenant", tenant or "") + "\n" + _ASK
    asked = _change_count(host, rendered_dir, sql, command_path)
    if isinstance(asked, Problem):
        return _progress(asked, counts, command_path)
    return replace(counts, asked=asked)
