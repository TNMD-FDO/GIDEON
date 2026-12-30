"""The matters census, its refusals and the confirmed, tenant-only report."""

import json
import subprocess
import unittest
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from derivedstores_fake import LayoutStores
from test_host_import_boundary import violations
from test_index_level import FakeHost
from test_index_matters import RENDERED, ROOT, SITE_PATH, MattersHost

from gideon.host import report, worker
from gideon.host.index import bindingcheck, level, matters, serving
from gideon.host.render.opensearch import OPENSEARCH_SERVICE_NAME
from gideon.host.render.qdrant import QDRANT_SERVICE_NAME
from gideon.host.render.worker import BIND_TASK, FILL_TASK, UNBIND_TASK
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike

NAME = matters.generation_name("fictitious-space")
DOC = "a" * 64
OTHER = "b" * 64
KB = "invented-tenant"
PAYLOAD = {"kb_id": KB, "doc_id": DOC}


class CensusStores(LayoutStores):
    """Apply scoped empty-field conditions to the in-memory point payloads."""

    def _dense_match(self, body: dict[str, Any], *, delete: bool) -> dict[str, object]:
        selector = body["filter"]
        assert "should" not in selector
        if not any("is_empty" in condition for condition in selector["must"]):
            return super()._dense_match(body, delete=delete)
        terms: dict[str, Any] = {}
        for condition in selector["must"]:
            if "is_empty" in condition:
                terms[condition["is_empty"]["key"]] = None
            else:
                terms[condition["key"]] = condition["match"]["value"]
        count = self._matching(QDRANT_SERVICE_NAME, self.points, terms, unkeyed=True, delete=delete)
        if delete:
            return {"status": "ok", "result": {"status": "completed"}}
        assert body["exact"] is True
        return {"status": "ok", "result": {"count": count}}


class CensusHost(MattersHost):
    def __init__(self) -> None:
        super().__init__()
        self.stores = CensusStores()
        self.documents: dict[str, tuple[str, str]] = {}
        self.home_batches: list[list[str]] = []
        self.rows_by_read: dict[str, list[object]] = {
            "bindings": [], "jobs": [], "selection": [None], "outstanding": [0], "recorded": [False],
        }
        self.statements: list[str] = []
        self.fail = ""
        self.bad: dict[str, object] = {}
        self.reopens: list[list[dict[str, str]]] = []
        self.fills: list[list[dict[str, str]]] = []
        self.owed: list[tuple[str, str, str]] = []
        self.arrivals: list[dict[str, str]] = []

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        assert input is not None and DOC not in str(argv) and KB not in str(argv) and OTHER not in str(argv)
        record_query = "public.index_generations" in input or "FROM public.search_room" in input
        ask_read = "SELECT to_json(EXISTS" in input and "binding_switch_asks" in input
        if list(argv) == worker.psql_argv(RENDERED) and (ask_read or not record_query):
            self.statements.append(input)
            if "binding_reopen(" in input or "binding_fill(" in input:
                step = "fill" if "binding_fill(" in input else "reopen"
                first = input.splitlines()[0]
                payload = first.removeprefix("\\set pairs '").removesuffix("'")
                assert first == worker.bind("pairs", payload)
                batch = json.loads(payload)
                (self.fills if step == "fill" else self.reopens).append(batch)
                pairs = {(entry["kb_id"], entry["doc_id"]) for entry in batch}
                assert len(pairs) == len(batch)
                changed = 0
                for row in self.rows_by_read["bindings"]:
                    assert isinstance(row, list)
                    if (row[0], row[1]) in pairs and row[2] == "indexed":
                        if step == "reopen":
                            row[2] = "pending"
                        changed += 1
                values: list[object] = [changed]
            elif "FROM public.documents AS d" in input and input.startswith("\\set doc_ids "):
                step = "held"
                first = input.splitlines()[0]
                payload = first.removeprefix("\\set doc_ids '").removesuffix("'")
                assert first == worker.bind("doc_ids", payload)
                ids = json.loads(payload)
                self.home_batches.append(ids)
                indexed = {row[1] for row in self.rows_by_read["bindings"] if isinstance(row, list) and row[2] == "indexed"}
                values = self.rows_by_read.get("held", [
                    doc for doc in ids if self.documents.get(doc) in (("matter", "processing"), ("matter", "ready"))
                    and doc not in indexed
                ])
            elif "binding_ask(" in input:
                step = "ask"
                tenant = input.splitlines()[0].removeprefix("\\set tenant '").removesuffix("'")
                self.owed = [
                    (row[0], row[1], row[2]) for row in self.rows_by_read["bindings"]
                    if isinstance(row, list) and row[2] in ("pending", "removing") and (not tenant or row[0] == tenant)
                ]
                values = [len(self.owed)]
            else:
                if "binding_switch_asks" in input:
                    step = "recorded"
                elif "SELECT count(*) FROM (" in input and "procrastinate_jobs" in input:
                    step = "outstanding"
                elif "greatest(" in input:
                    step = "selection"
                elif "procrastinate_jobs" in input:
                    step = "jobs"
                else:
                    step = "bindings"
                    self.stores.points.extend(self.arrivals)
                    self.stores.documents.extend(self.arrivals)
                values = self.rows_by_read[step]
            self.stores.events.append(step)
            reply = subprocess.CompletedProcess(list(argv), 0, "".join(
                json.dumps(row) + "\n" for row in values
            ), "")
        else:
            reply = super().run(argv, input=input)
            step = self.stores.events[-1].split("/")[-1]
        if step == self.fail:
            reply.returncode = 3
            reply.stderr = DOC
        if step in self.bad:
            raw = json.dumps(self.bad[step])
            if step in ("scroll", "delete?wait=true", "count"):
                raw = f"HTTP/1.0 200 OK\r\ncontent-length: {len(raw)}\r\n\r\n{raw}"
            elif step.startswith("_"):
                raw += "\ngideon-status:200\n"
            reply.stdout = raw
        return reply


def scan(host: CensusHost, tenant: str | None = None) -> bindingcheck.Reading:
    result = bindingcheck.read(host, RENDERED, NAME, command_path="index level", tenant=tenant)
    assert isinstance(result, bindingcheck.Reading), result
    return result


def confirm(host: CensusHost) -> bindingcheck.BindingReport:
    report = bindingcheck.confirmed_read(host, RENDERED, NAME, command_path="index level")
    assert isinstance(report, bindingcheck.BindingReport), report
    return report


class Reads(unittest.TestCase):
    def test_queue_count_reads_all_tenants_and_the_ask_belongs_to_the_live_promotion(self) -> None:
        host = CensusHost()
        host.rows_by_read["outstanding"] = [17]
        self.assertEqual(bindingcheck.outstanding_jobs(host, RENDERED, command_path="index promote"), 17)
        for recorded in (False, True):
            host.rows_by_read["recorded"] = [recorded]
            self.assertIs(bindingcheck.switch_recorded(host, RENDERED, NAME, command_path="index promote"), recorded)
        jobs, first, second = host.statements
        self.assertTrue(jobs.startswith(worker.bind("tenant", "") + "\nSELECT count(*)"))
        self.assertIn("status IN ('todo', 'doing')", jobs)
        self.assertIn("queue_name = 'binding'", jobs)
        for task in (BIND_TASK, UNBIND_TASK, FILL_TASK):
            self.assertIn(task, jobs)
        self.assertEqual(first, second)
        self.assertTrue(first.startswith(worker.bind("v_name", NAME) + "\n"))
        self.assertIn("FROM public.binding_switch_asks", first)
        self.assertIn("JOIN public.index_generations", first)
        self.assertIn("USING (gen_id, promoted_at)", first)
        self.assertIn("g.state = 'live'", first)
        self.assertIn("g.gen_id = :'v_name'", first)
        self.assertNotIn("INSERT", first)
        self.assertEqual(host.stores.events, ["outstanding", "recorded", "recorded"])

    def test_queue_and_switch_reads_refuse_command_failures_and_ambiguous_answers(self) -> None:
        for step, valid, invalid in (("outstanding", 0, [-1, True, "1", None]), ("recorded", True, [1, "true", None])):
            replies: list[list[object]] = [[], [valid, valid], *[[value] for value in invalid]]
            for values in [None, *replies]:
                with self.subTest(step=step, values=values):
                    host = CensusHost()
                    if values is None:
                        host.fail = step
                        host.rows_by_read[step] = [valid]
                    else:
                        host.rows_by_read[step] = values
                    if step == "outstanding":
                        answer = bindingcheck.outstanding_jobs(host, RENDERED, command_path="index promote")
                    else:
                        answer = bindingcheck.switch_recorded(host, RENDERED, NAME, command_path="index promote")
                    assert isinstance(answer, Problem), answer
                    self.assertIn("exit 3" if host.fail else "invalid", answer.problem)
                    self.assertIn("index promote", answer.fix)
                    self.assertNotIn(DOC, answer.problem + answer.fix)
        host = CensusHost()
        self.assertIsInstance(bindingcheck.switch_recorded(host, RENDERED, "bad/name", command_path="apply"), Problem)
        self.assertEqual(host.statements, [])

    def test_imports(self) -> None:
        self.assertEqual(violations(frozenset({Path(bindingcheck.__file__).resolve()}), module_level_only=False), [])

    def test_empty_agreement_reads_once_in_order(self) -> None:
        host = CensusHost()
        self.assertTrue(confirm(host).agrees)
        self.assertEqual(host.stores.events, [
            f"qdrant POST /collections/{NAME}/points/scroll",
            f"opensearch POST /{NAME}/_refresh", f"opensearch POST /{NAME}/_search", "bindings", "jobs",
        ])
        self.assertIn("count(*) FROM public.chunks", host.statements[0])
        self.assertIn("c.doc_id = b.doc_id", host.statements[0])
        self.assertIn("status IN ('todo', 'doing')", host.statements[1])
        self.assertIn("queue_name = 'binding'", host.statements[1])
        self.assertIn(BIND_TASK, host.statements[1])
        self.assertIn(UNBIND_TASK, host.statements[1])

    def test_all_three_binding_tasks_are_read_without_changing_indexed_verdicts(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        tasks = (BIND_TASK, UNBIND_TASK, FILL_TASK)
        host.rows_by_read["jobs"] = [[KB, DOC, task] for task in tasks]
        reading = scan(host)
        pair = bindingcheck.Pair(KB, DOC)
        self.assertCountEqual(reading.jobs, [(pair, task) for task in tasks])
        self.assertEqual(bindingcheck.judge(reading).verdicts[pair], "short")
        for task in tasks:
            self.assertIn(task, host.statements[1])

    def test_pages_and_missing_both_counted_once(self) -> None:
        host = CensusHost()
        host.stores.points = [{}, PAYLOAD, PAYLOAD, {"kb_id": KB}, {"doc_id": DOC}]
        host.stores.documents = [*host.stores.points, {"kb_id": KB, "doc_id": OTHER}]
        with patch.object(bindingcheck, "PAGE_SIZE", 2):
            reading = scan(host)
        self.assertEqual(reading.dense.pairs, {bindingcheck.Pair(KB, DOC): 2})
        self.assertEqual(reading.lexical.pairs, {bindingcheck.Pair(KB, DOC): 2, bindingcheck.Pair(KB, OTHER): 1})
        self.assertEqual((reading.dense.unkeyed, reading.lexical.unkeyed), (3, 3))
        self.assertEqual(sum(event.endswith("/scroll") for event in host.stores.events), 3)
        self.assertEqual(sum(event.endswith("/_search") for event in host.stores.events), 4)

    def test_held_read_follows_jobs_and_batches_distinct_ids_on_worker_stdin(self) -> None:
        host = CensusHost()
        ids = [f"{number:064x}" for number in range(5)]
        host.stores.points = [{"doc_id": doc} for doc in [*ids, *ids]]
        host.documents = dict.fromkeys(ids, ("matter", "ready"))
        with patch.object(bindingcheck, "REOPEN_BATCH", 2), patch.object(bindingcheck, "PAGE_SIZE", 3):
            reading = scan(host)
        self.assertEqual(host.home_batches, [ids[:2], ids[2:4], ids[4:]])
        self.assertEqual(host.stores.events[-4:], ["jobs", "held", "held", "held"])
        self.assertEqual(reading.held, frozenset(ids))
        self.assertEqual(reading.dense.keyless, Counter(dict.fromkeys(ids, 2)))
        self.assertFalse(reading.lexical.keyless)
        for sql, batch in zip(host.statements[2:], host.home_batches, strict=True):
            self.assertTrue(sql.startswith(worker.bind("doc_ids", json.dumps(batch, separators=(",", ":"))) + "\n"))
            self.assertIn("jsonb_array_elements_text(:'doc_ids'::jsonb)", sql)
            self.assertIn("d.profile = 'matter' AND d.status IN ('processing', 'ready')", sql)
            self.assertIn("NOT EXISTS", sql)
            self.assertIn("FROM public.kb_documents AS b WHERE b.doc_id = d.doc_id AND b.state = 'indexed'", sql)
            self.assertNotIn("SELECT *", sql)

    def test_scoped_scan_never_asks_about_keyless_points(self) -> None:
        host = CensusHost()
        host.stores.points = [{"doc_id": DOC}, PAYLOAD, {"kb_id": KB}]
        host.stores.documents = [{"doc_id": OTHER}]
        reading = scan(host, KB)
        self.assertFalse(reading.dense.keyless)
        self.assertFalse(reading.lexical.keyless)
        self.assertFalse(reading.held)
        self.assertEqual(host.home_batches, [])
        self.assertEqual(len(host.statements), 2)

    def test_bad_or_unasked_held_id_refuses_before_any_repair(self) -> None:
        for rows in ([DOC, DOC], [OTHER], [DOC.upper()], [None], [[DOC]], [{"doc_id": DOC}], [True]):
            host = CensusHost()
            host.stores.points = [{"doc_id": DOC}, PAYLOAD]
            host.rows_by_read["held"] = list(rows)
            with self.subTest(rows=rows):
                result = bindingcheck.repair(host, RENDERED, NAME, command_path="apply")
                assert isinstance(result, Problem), result
                self.assertEqual(result.problem, "invalid binding record reply")
                self.assertNotIn(DOC, repr(result))
                self.assertNotIn(OTHER, repr(result))
                self.assertFalse(host.stores.writes)
        host = CensusHost()
        host.stores.points = [{"doc_id": DOC}, {"doc_id": OTHER}]
        host.rows_by_read["held"] = [OTHER]
        with patch.object(bindingcheck, "REOPEN_BATCH", 1):
            self.assertIsInstance(bindingcheck.read(host, RENDERED, NAME, command_path="apply"), Problem)
        self.assertEqual(host.home_batches, [[DOC]])

    def test_held_read_command_or_json_failure_stops_before_any_write(self) -> None:
        for failure in ("exit", "invalid-json"):
            host = CensusHost()
            host.stores.points = [{"doc_id": DOC}, {}]
            if failure == "exit":
                host.fail = "held"
            else:
                host.bad["held"] = "invented"
            with self.subTest(failure=failure):
                result = bindingcheck.repair(host, RENDERED, NAME, command_path="apply")
                assert isinstance(result, Problem), result
                self.assertIn("logs", result.fix)
                self.assertNotIn(DOC, repr(result))
                self.assertFalse(host.stores.writes)

    def test_tenant_filters_and_record_arguments(self) -> None:
        host = CensusHost()
        host.stores.points = host.stores.documents = [
            PAYLOAD, {}, {"kb_id": KB}, {"kb_id": "elsewhere", "doc_id": DOC},
        ]
        host.rows_by_read["bindings"] = [[KB, DOC, "pending", 1]]
        host.rows_by_read["jobs"] = [[KB, DOC, BIND_TASK]]
        reading = scan(host, KB)
        for store in (reading.dense, reading.lexical):
            self.assertEqual(store.pairs, {bindingcheck.Pair(KB, DOC): 1})
            self.assertEqual(store.unkeyed, 1)
        for sql in host.statements:
            self.assertTrue(sql.startswith(worker.bind("tenant", KB)))
            self.assertIn("= :'tenant'", sql)
        self.assertEqual(bindingcheck.summarize(bindingcheck.judge(reading)).in_flight, 1)

    def test_drill_selection(self) -> None:
        host = CensusHost()
        for answer in (None, KB):
            host.rows_by_read["selection"] = [answer]
            self.assertEqual(bindingcheck.select_matter(host, RENDERED, command_path="backup drill"), answer)
        self.assertIn('greatest(added_at, indexed_at) DESC, kb_id COLLATE "C"', host.statements[0])
        for rows in ([], [KB, KB], ["bad tenant"], [False]):
            host.rows_by_read["selection"] = list(rows)
            self.assertIsInstance(bindingcheck.select_matter(host, RENDERED, command_path="backup drill"), Problem)

    def test_failed_commands_and_off_shape_replies_stop_the_read(self) -> None:
        for step in ("scroll", "_refresh", "_search", "bindings", "jobs"):
            for failure in ("exit", "shape"):
                with self.subTest(step=step, failure=failure):
                    host = CensusHost()
                    if failure == "exit":
                        host.fail = step
                    else:
                        host.bad[step] = {"private": DOC}
                    result = bindingcheck.read(host, RENDERED, NAME, command_path="index level")
                    assert isinstance(result, Problem), result
                    self.assertIn("logs", result.fix)
                    self.assertNotIn(DOC, repr(result))
                    self.assertTrue(host.stores.events[-1].endswith(step))

    def test_invalid_rows_and_wrong_scope(self) -> None:
        for step, row in (
            ("bindings", [KB, DOC, "invented", 1]), ("bindings", [KB, DOC, "indexed", True]),
            ("bindings", [KB, DOC, "indexed", -1]), ("bindings", ["other", DOC, "pending", 1]),
            ("jobs", [KB, None, BIND_TASK]), ("jobs", [KB, DOC, "other"]),
        ):
            host = CensusHost()
            host.rows_by_read[step] = [row]
            result = bindingcheck.read(host, RENDERED, NAME, tenant=KB, command_path="index level")
            self.assertIsInstance(result, Problem)
            self.assertNotIn(DOC, repr(result))

    def test_invalid_scope_stops_before_store_or_sql(self) -> None:
        host = CensusHost()
        for name, tenant in ((NAME, "not a tenant"), ("bad/path", KB)):
            result = bindingcheck.read(host, RENDERED, name, tenant=tenant, command_path="index level")
            self.assertIsInstance(result, Problem)
        self.assertEqual(host.stores.events, [])

    def test_selection_exit_and_unavailable_psql_have_fixes(self) -> None:
        host = CensusHost()
        host.fail = "selection"
        result = bindingcheck.select_matter(host, RENDERED, command_path="backup drill")
        assert isinstance(result, Problem)
        self.assertIn("backup drill", result.fix)
        with patch.object(host, "run", side_effect=FileNotFoundError(DOC)) as run:
            result = bindingcheck.select_matter(host, RENDERED, command_path="backup drill")
        assert isinstance(result, Problem)
        self.assertNotIn(DOC, repr(result))
        self.assertIn("psql", result.fix)
        run.assert_called_once()

    def test_bad_cursor_payload_shards_and_counts(self) -> None:
        search: dict[str, Any] = {"_shards": {"failed": 0}, "timed_out": False}
        for step, data in (
            ("scroll", {"result": {"points": []}}),
            ("scroll", {"result": {"points": [{}], "next_page_offset": None}}),
            ("scroll", {"result": {"points": [{"id": 1, "payload": {}}], "next_page_offset": False}}),
            ("scroll", {"result": {"points": [{"id": 1, "payload": PAYLOAD}], "next_page_offset": 1}}),
            ("scroll", {"result": {"points": [{"id": 1, "payload": False}], "next_page_offset": None}}),
            ("scroll", {"result": {"points": [{"id": DOC, "payload": PAYLOAD}], "next_page_offset": None}}),
            ("_refresh", {"_shards": {"failed": 1}}),
            ("_search", {**search, "timed_out": True, "aggregations": {"pairs": {"buckets": []}}}),
            ("_search", {**search, "_shards": {"failed": 1}, "aggregations": {"pairs": {"buckets": []}}}),
            ("_search", {**search, "aggregations": {"pairs": {"buckets": [], "after_key": PAYLOAD}}}),
            ("_search", {**search, "aggregations": {"pairs": {
                "buckets": [{"key": PAYLOAD, "doc_count": 1}], "after_key": {"kb_id": KB, "doc_id": None},
            }}}),
            *(("_search", {**search, "aggregations": {"pairs": {"buckets": [
                {"key": PAYLOAD, "doc_count": count},
            ]}}}) for count in (True, -1, 0.5, None)),
        ):
            with self.subTest(step=step, data=data):
                host = CensusHost()
                host.bad[step] = data
                result = bindingcheck.read(host, RENDERED, NAME, command_path="index level")
                assert isinstance(result, Problem), result
                self.assertIn("logs", result.fix)
                self.assertNotIn(DOC, repr(result))


class Judgement(unittest.TestCase):
    def test_table(self) -> None:
        pair = bindingcheck.Pair(KB, DOC)
        for state, dense, lexical, job, verdict in (
            (None, 0, 1, None, "unbound"), (None, 1, 0, BIND_TASK, "unbound"),
            ("indexed", 2, 2, None, "whole"), ("indexed", 2, 1, None, "short"),
            ("indexed", 0, 2, None, "short"), ("indexed", 1, 3, None, "over"),
            ("indexed", 3, 2, None, "over"), ("pending", 3, 0, BIND_TASK, "in_flight"),
            ("pending", 0, 0, UNBIND_TASK, "stalled"), ("removing", 1, 0, UNBIND_TASK, "in_flight"),
            ("removing", 0, 0, BIND_TASK, "stalled"), ("removing", 0, 1, None, "stalled"),
        ):
            with self.subTest(state=state, dense=dense, lexical=lexical, job=job):
                reading = bindingcheck.Reading(
                    bindingcheck.StoreCounts(Counter({pair: dense})),
                    bindingcheck.StoreCounts(Counter({pair: lexical})),
                    {} if state is None else {pair: (state, 2)}, Counter() if job is None else Counter({(pair, job): 1}),
                )
                result = bindingcheck.judge(reading)
                self.assertEqual(result.verdicts, {pair: verdict})
                self.assertEqual(bindingcheck.summarize(result).agrees, verdict in ("whole", "in_flight"))
                for value in (pair, reading, reading.dense, result):
                    self.assertNotIn(DOC, repr(value))

    def test_completed_unbind_drops_out_and_missing_keys_confirm_per_store(self) -> None:
        host = CensusHost()
        host.stores.points = [PAYLOAD, {}]
        host.stores.documents = [{}]
        original = host.run

        def finish(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            reply = original(*args, **kwargs)
            if host.stores.events[-1] == "jobs":
                host.stores.points.clear()
            return reply

        with patch.object(host, "run", finish):
            result = confirm(host)
        self.assertFalse(result.agrees)
        self.assertEqual((result.unbound, result.dense_unkeyed, result.lexical_unkeyed), (0, 0, 1))
        self.assertEqual(result.settled, 2)
        self.assertEqual(host.stores.events.count("jobs"), 2)

    def test_same_tenant_different_pair_or_changed_verdict_settles(self) -> None:
        pair = bindingcheck.Pair(KB, DOC)
        first = bindingcheck.Judgement({pair: "short"}, 1, 0)
        second = bindingcheck.Judgement({pair: "over", bindingcheck.Pair(KB, OTHER): "short"}, 0, 1)
        result = bindingcheck.summarize(first, second)
        self.assertTrue(result.agrees)
        self.assertEqual(result.settled, 2)

    def test_second_read_failure_refuses_instead_of_reporting_agreement(self) -> None:
        host = CensusHost()
        host.stores.points = [PAYLOAD]
        with patch.object(bindingcheck, "read", side_effect=[scan(host), Problem("failed", "retry")]) as read:
            result = bindingcheck.confirmed_read(host, RENDERED, NAME, command_path="index level")
        self.assertEqual(result, Problem("failed", "retry"))
        self.assertEqual(read.call_count, 2)

    def test_clause_pattern_audit_and_bounded_matter_lines(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        host.stores.documents = [
            {"kb_id": f"fictitious-{i:03}", "doc_id": OTHER} for i in range(bindingcheck.MATTER_LIMIT + 2)
        ]
        report = confirm(host)
        self.assertEqual(report.short, 1)
        self.assertEqual(report.unbound, len(host.stores.documents))
        clause = bindingcheck.binding_clause(report)
        audit = bindingcheck.binding_audit(report)
        self.assertEqual(audit["tenants"], report.unbound + 1)
        self.assertTrue(all(type(value) is int for value in audit.values()))
        pattern = bindingcheck.binding_clause_pattern()
        self.assertIsNotNone(pattern.fullmatch(clause))
        self.assertIsNone(pattern.fullmatch(clause.replace("1 short", "-1 short")))
        lines = bindingcheck.matter_lines(report)
        self.assertEqual(len(lines), bindingcheck.MATTER_LIMIT + 1)
        self.assertIn("3 more", lines[-1])
        self.assertIn("fictitious-000", lines[0])
        self.assertNotIn(KB, str(audit) + clause)
        for value in (lines, audit, report, clause):
            self.assertNotIn(DOC, repr(value))
            self.assertNotIn(OTHER, repr(value))


def repair(host: CensusHost, tenant: str | None = None) -> bindingcheck.BindingReport:
    result = bindingcheck.repair(host, RENDERED, NAME, command_path="index level --repair", tenant=tenant)
    assert isinstance(result, bindingcheck.BindingReport), result
    return result


class Repair(unittest.TestCase):
    def test_held_points_have_no_verdict_count_or_delete_in_either_pass(self) -> None:
        host = CensusHost()
        host.documents = {DOC: ("matter", "processing"), OTHER: ("matter", "ready")}
        points = [{"doc_id": DOC}, {"doc_id": OTHER}, {"doc_id": OTHER}]
        host.stores.points = list(points)
        reading = scan(host)
        self.assertEqual(reading.held, {DOC, OTHER})
        self.assertEqual(reading.dense.keyless, {DOC: 1, OTHER: 2})
        self.assertEqual(reading.dense.unkeyed, 0)
        result = bindingcheck.judge(reading)
        self.assertEqual((result.verdicts, result.strays, result.dense_unkeyed), ({}, {}, 0))
        host.stores.events.clear()
        confirmed = confirm(host)
        self.assertTrue(confirmed.agrees)
        self.assertEqual(host.stores.events.count("held"), 1)
        self.assertEqual(repair(host), confirmed)
        candidate = bindingcheck.check_candidate(host, RENDERED, NAME, command_path="apply")
        assert isinstance(candidate, bindingcheck.CandidatePass), candidate
        self.assertTrue(candidate.whole)
        self.assertEqual(candidate.report, confirmed)
        self.assertFalse(any(bindingcheck.fill_figures(candidate).values()))
        self.assertEqual(host.stores.points, points)
        self.assertEqual(host.stores.writes, [])
        self.assertFalse(host.fills)
        for value in (reading, result, confirmed, bindingcheck.binding_audit(confirmed), bindingcheck.binding_clause(confirmed),
                      bindingcheck.matter_lines(confirmed), candidate):
            self.assertNotIn(DOC, repr(value))
            self.assertNotIn(OTHER, repr(value))

    def test_pending_binding_keeps_the_document_home_through_repair_and_fill(self) -> None:
        host = CensusHost()
        host.documents[DOC] = ("matter", "ready")
        host.rows_by_read["bindings"] = [[KB, DOC, "pending", 2]]
        host.rows_by_read["jobs"] = [[KB, DOC, BIND_TASK]]
        host.stores.points = [{"doc_id": DOC}, {"doc_id": DOC}]
        result = repair(host)
        self.assertEqual((result.in_flight, result.dense_unkeyed, result.dense_deleted), (1, 0, 0))
        candidate = bindingcheck.check_candidate(host, RENDERED, NAME, command_path="apply")
        assert isinstance(candidate, bindingcheck.CandidatePass), candidate
        self.assertFalse(candidate.whole)
        self.assertEqual(candidate.jobs, 1)
        self.assertEqual(host.stores.points, [{"doc_id": DOC}] * 2)
        self.assertFalse(host.stores.writes)

    def test_unheld_documents_are_deleted_and_verified_by_document_without_touching_serving_points(self) -> None:
        for state in ("absent", "failed", "indexed", "other-profile"):
            host = CensusHost()
            host.stores.points = [{"doc_id": DOC}, {"doc_id": DOC}]
            keep: list[dict[str, str]] = []
            if state != "absent":
                host.documents[DOC] = ("matter", "failed" if state == "failed" else "ready")
            if state == "other-profile":
                host.documents[DOC] = ("fictional", "ready")
            if state == "indexed":
                host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
                keep.append(PAYLOAD)
                host.stores.points.extend(keep)
                host.stores.documents.extend(keep)
            with self.subTest(state=state):
                result = repair(host)
                self.assertEqual((result.dense_unkeyed, result.dense_deleted, result.lexical_deleted), (2, 2, 0))
                self.assertEqual(host.stores.points, keep)
                self.assertEqual(host.stores.documents, keep)
                self.assertEqual([event.split("/")[-1] for event in host.stores.events[-3:]], ["held", "delete?wait=true", "count"])
                self.assertEqual(host.stores.writes, [(QDRANT_SERVICE_NAME, "POST", f"/collections/{NAME}/points/delete?wait=true", {
                    "filter": {"must": [{"key": "doc_id", "match": {"value": DOC}}, {"is_empty": {"key": "kb_id"}}]},
                })])
                self.assertNotIn(DOC, repr(bindingcheck.binding_audit(result)))
                self.assertNotIn(DOC, repr(bindingcheck.matter_lines(result)))

    def test_delete_of_stray_and_missing_document_leaves_a_home_written_after_the_scan(self) -> None:
        host = CensusHost()
        host.stores.points = [{}, {"doc_id": DOC}]
        host.documents[OTHER] = ("matter", "processing")
        host.arrivals = [{"doc_id": OTHER}]
        result = repair(host)
        self.assertEqual(host.home_batches, [[DOC]])
        self.assertEqual(host.stores.points, host.arrivals)
        self.assertEqual((result.dense_unkeyed, result.dense_deleted), (2, 2))
        self.assertEqual(len(host.stores.writes), 2)
        self.assertNotIn(OTHER, repr(host.stores.writes))
        self.assertIn({"filter": {"must": [{"is_empty": {"key": "doc_id"}}]}}, [request[-1] for request in host.stores.writes])

    def test_stray_retries_discount_survivors_and_a_second_miss_blocks_reopen(self) -> None:
        for misses in (1, 2):
            host = CensusHost()
            host.stores.ignored_deletes[QDRANT_SERVICE_NAME] = misses
            host.stores.points = [{"doc_id": DOC}] * 3
            host.rows_by_read["bindings"] = [[KB, OTHER, "indexed", 1]]
            with self.subTest(misses=misses):
                result = bindingcheck.repair(host, RENDERED, NAME, command_path="apply")
                self.assertEqual(len(host.stores.writes), 2)
                self.assertEqual(host.stores.writes[0], host.stores.writes[1])
                self.assertEqual(sum(event.endswith("/count") for event in host.stores.events), 2)
                if misses == 1:
                    assert isinstance(result, bindingcheck.BindingReport), result
                    self.assertEqual((result.dense_deleted, result.reopened), (3, 1))
                    self.assertFalse(host.stores.points)
                else:
                    assert isinstance(result, Problem), result
                    self.assertIn("still have points after two deletes", result.problem)
                    self.assertIn("deleted qdrant 0", result.problem)
                    self.assertNotIn(DOC, repr(result))
                    self.assertIn(report.command("apply"), result.fix)
                    self.assertFalse(host.reopens)

    def test_one_scan_deletes_then_counts_then_reopens_only_short_and_over(self) -> None:
        host = CensusHost()
        over = {**PAYLOAD, "doc_id": OTHER}
        removing = {**PAYLOAD, "kb_id": "removing-tenant"}
        short = {**PAYLOAD, "kb_id": "short-tenant"}
        pending = {**PAYLOAD, "kb_id": "pending-tenant"}
        whole = {**PAYLOAD, "kb_id": "whole-tenant"}
        host.stores.points = [PAYLOAD, over, over, removing, short, whole]
        host.stores.documents = [over, removing, removing, whole]
        host.rows_by_read["bindings"] = [
            [KB, OTHER, "indexed", 1], [removing["kb_id"], DOC, "removing", 1],
            [short["kb_id"], DOC, "indexed", 2], [pending["kb_id"], DOC, "pending", 1],
            [whole["kb_id"], DOC, "indexed", 1],
        ]
        host.rows_by_read["jobs"] = [[removing["kb_id"], DOC, UNBIND_TASK]]
        host.arrivals = [pending]
        result = repair(host)
        self.assertEqual((result.unbound, result.short, result.over, result.reopened), (1, 1, 1, 2))
        self.assertEqual((result.dense_deleted, result.lexical_deleted), (4, 3))
        self.assertEqual(result.asked, 0)
        self.assertCountEqual(host.stores.points, [short, whole, pending])
        self.assertCountEqual(host.stores.documents, [whole, pending])
        self.assertEqual(host.reopens, [[over, short]])
        events = [event.split("/")[-1] for event in host.stores.events]
        self.assertEqual(events, [
            "scroll", "_refresh", "_search", "_search", "bindings", "jobs",
            *(["delete?wait=true", "_refresh", "_delete_by_query?refresh=true"] * 3),
            *(["count", "_count"] * 3), "reopen",
        ])
        for value in (result, bindingcheck.binding_clause(result), bindingcheck.matter_lines(result)):
            self.assertNotIn(DOC, repr(value))
            self.assertNotIn(OTHER, repr(value))

    def test_empty_removing_pair_is_deleted_and_read_back_even_with_an_unbind(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, DOC, "removing", 1]]
        host.rows_by_read["jobs"] = [[KB, DOC, UNBIND_TASK]]
        result = repair(host)
        self.assertEqual((result.dense_deleted, result.lexical_deleted), (0, 0))
        self.assertEqual([event.split("/")[-1] for event in host.stores.events[-5:]], [
            "delete?wait=true", "_refresh", "_delete_by_query?refresh=true", "count", "_count",
        ])
        self.assertEqual(host.reopens, [])

    def test_missing_fields_once_per_affected_store_with_and_without_tenant(self) -> None:
        for tenant in (None, KB):
            for vectors, documents in ((True, False), (False, True), (True, True)):
                with self.subTest(tenant=tenant, vectors=vectors, documents=documents):
                    host = CensusHost()
                    absent = [{}, {"kb_id": KB}, {"doc_id": DOC}, {"kb_id": "another"}]
                    host.stores.points = list(absent) if vectors else []
                    host.stores.documents = list(absent) if documents else []
                    result = repair(host, tenant)
                    left = [] if tenant is None else [item for item in absent if item.get("kb_id") != tenant]
                    self.assertEqual(host.stores.points, left if vectors else [])
                    self.assertEqual(host.stores.documents, left if documents else [])
                    stray = vectors and tenant is None
                    self.assertEqual(len(host.stores.writes), int(vectors) + int(stray) + int(documents))
                    self.assertEqual(result.dense_deleted, len(absent) - len(left) if vectors else 0)
                    self.assertEqual(result.lexical_deleted, len(absent) - len(left) if documents else 0)
                    self.assertFalse(any(event.endswith("/_count") for event in host.stores.events))
                    self.assertEqual(sum(event.endswith("/count") for event in host.stores.events), int(stray))

    def test_other_tenant_and_other_document_survive_one_matter_repair(self) -> None:
        host = CensusHost()
        keep = [{**PAYLOAD, "kb_id": "other"}, {**PAYLOAD, "doc_id": OTHER}]
        host.rows_by_read["bindings"] = [[KB, OTHER, "pending", 1]]
        host.stores.points = [*keep, PAYLOAD]
        host.stores.documents = [*keep, PAYLOAD]
        result = repair(host, KB)
        self.assertEqual((result.dense_deleted, result.lexical_deleted), (1, 1))
        self.assertEqual(host.stores.points, keep)
        self.assertEqual(host.stores.documents, keep)
        self.assertEqual(host.reopens, [])

    def test_retry_both_stores_once_for_a_survivor_only(self) -> None:
        for store in (QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME):
            with self.subTest(store=store):
                host = CensusHost()
                host.stores.ignored_deletes[store] = 1
                host.stores.points = [PAYLOAD, {**PAYLOAD, "doc_id": OTHER}]
                host.stores.documents = list(host.stores.points)
                result = repair(host)
                self.assertEqual((result.dense_deleted, result.lexical_deleted), (2, 2))
                self.assertEqual(host.stores.points, [])
                self.assertEqual(host.stores.documents, [])
                self.assertEqual(len(host.stores.writes), 6)
                self.assertEqual(host.stores.writes[:2], host.stores.writes[-2:])
                self.assertEqual(sum(event.endswith("/count") for event in host.stores.events), 3)
                self.assertEqual(sum(event.endswith("/_count") for event in host.stores.events), 3)

    def test_second_nonzero_refuses_before_marks_with_counts_and_retry(self) -> None:
        for store in (QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME):
            with self.subTest(store=store):
                host = CensusHost()
                host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
                host.stores.points = [PAYLOAD, PAYLOAD]
                host.stores.documents = [PAYLOAD]
                host.stores.ignored_deletes[store] = 2
                problem = bindingcheck.repair(host, RENDERED, NAME, command_path="apply")
                assert isinstance(problem, Problem), problem
                self.assertEqual(host.reopens, [])
                self.assertEqual(len(host.stores.writes), 4)
                self.assertEqual(sum(event.endswith("/_count") for event in host.stores.events), 2)
                self.assertIn(report.command("apply"), problem.fix)
                self.assertIn("1 over", problem.problem)
                self.assertNotIn(DOC, repr(problem))
                self.assertEqual(repair(host).reopened, 1)

    def test_read_refusal_precedes_all_writes_and_partial_store_failure_stops_marks(self) -> None:
        for step in ("jobs", "delete?wait=true", "_delete_by_query?refresh=true", "count", "_count", "reopen"):
            with self.subTest(step=step):
                host = CensusHost()
                host.stores.points = [PAYLOAD, PAYLOAD]
                host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
                host.fail = step
                problem = bindingcheck.repair(host, RENDERED, NAME, command_path="apply")
                assert isinstance(problem, Problem), problem
                self.assertIn(report.command("apply"), problem.fix)
                self.assertNotIn(DOC, repr(problem))
                self.assertTrue(host.stores.events[-1].endswith(step))
                if step == "jobs":
                    self.assertEqual(host.stores.writes, [])
                elif step != "delete?wait=true":
                    self.assertIn("deleted qdrant 2", problem.problem)

    def test_incomplete_delete_and_bad_counts_refuse_without_retry(self) -> None:
        for step, data in (
            ("delete?wait=true", {"status": "ok", "result": {"status": "acknowledged"}}),
            ("_delete_by_query?refresh=true", {"failures": [DOC], "timed_out": False, "deleted": 0}),
            ("_delete_by_query?refresh=true", {"failures": [], "timed_out": True, "deleted": 1}),
            ("count", {"status": "ok", "result": {"count": False}}),
            ("_count", {"_shards": {"failed": 1}, "count": 0}),
            ("_count", {"_shards": {"failed": 0}, "count": -1}),
        ):
            with self.subTest(step=step):
                host = CensusHost()
                host.stores.documents = [PAYLOAD]
                host.bad[step] = data
                result = bindingcheck.repair(host, RENDERED, NAME, command_path="index level --repair")
                assert isinstance(result, Problem), result
                self.assertIn("logs", result.fix)
                self.assertNotIn(DOC, repr(result))
                self.assertTrue(host.stores.events[-1].endswith(step))
                self.assertLessEqual(len(host.stores.writes), 2)

    def test_batches_use_one_stdin_json_value_and_count_reopened_answers_only(self) -> None:
        host = CensusHost()
        ids = [f"{index:064x}" for index in range(5)]
        host.rows_by_read["bindings"] = [[KB, doc, "indexed", 1] for doc in ids]
        with patch.object(bindingcheck, "REOPEN_BATCH", 2):
            result = repair(host)
        self.assertEqual(result.reopened, len(ids))
        self.assertEqual([len(batch) for batch in host.reopens], [2, 2, 1])
        self.assertEqual([pair["doc_id"] for batch in host.reopens for pair in batch], ids)
        for sql in host.statements[2:]:
            self.assertIn("jsonb_to_recordset(:'pairs'::jsonb)", sql)
            self.assertIn("binding_reopen(b.kb_id, b.doc_id) = 'reopened'", sql)
        self.assertEqual(host.stores.writes, [])

    def test_reopen_counts_only_rows_still_indexed_when_the_batch_runs(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, doc, "indexed", 1] for doc in (DOC, OTHER)]
        original = host.run

        def close_one(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "binding_reopen(" in kwargs["input"]:
                host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1], [KB, OTHER, "removing", 1]]
            return original(*args, **kwargs)

        with patch.object(host, "run", close_one):
            result = repair(host)
        self.assertEqual((result.short, result.reopened), (2, 1))
        self.assertEqual(host.rows_by_read["bindings"], [[KB, DOC, "pending", 1], [KB, OTHER, "removing", 1]])

    def test_second_batch_refuses_with_first_batch_counted(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, doc, "indexed", 1] for doc in (DOC, OTHER)]
        original = host.run

        def fail_second(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if host.reopens:
                host.fail = "reopen"
            return original(*args, **kwargs)

        with patch.object(host, "run", fail_second), patch.object(bindingcheck, "REOPEN_BATCH", 1):
            result = bindingcheck.repair(host, RENDERED, NAME, command_path="apply")
        assert isinstance(result, Problem), result
        self.assertIn("1 reopened", result.problem)
        self.assertNotIn(DOC, repr(result))
        self.assertNotIn(OTHER, repr(result))


class Candidate(unittest.TestCase):
    """A candidate owes indexed pairs alone and must wait for the queue."""

    def test_only_the_latest_failed_fill_blocks_a_timer_and_a_person_can_retry_it(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1], [KB, OTHER, "indexed", 1]]
        host.rows_by_read["jobs"] = [[KB, DOC, FILL_TASK, "failed"]]
        result = bindingcheck.check_candidate(host, RENDERED, NAME, command_path="index promote", unattended=True)
        assert isinstance(result, bindingcheck.CandidatePass), result
        self.assertFalse(result.whole)
        self.assertEqual((result.failed, result.fills, result.jobs), (1, 1, 0))
        self.assertEqual(bindingcheck.fill_figures(result)["fill_failed"], 1)
        self.assertEqual(host.fills, [[{**PAYLOAD, "doc_id": OTHER}]])
        jobs = next(sql for sql in host.statements if "procrastinate_jobs" in sql)
        self.assertIn("UNION ALL", jobs)
        self.assertIn("DISTINCT ON (args->>'kb_id', args->>'doc_id')", jobs)
        self.assertIn(f"task_name = '{FILL_TASK}'", jobs)
        self.assertIn("ORDER BY args->>'kb_id', args->>'doc_id', id DESC", jobs)
        self.assertLess(jobs.index("id DESC"), jobs.index("WHERE status = 'failed'"))
        manual = self.check(host)
        self.assertEqual((manual.failed, manual.fills), (0, 2))
        self.assertIn(PAYLOAD, host.fills[-1])

    def test_newest_failure_does_not_block_an_already_whole_pair(self) -> None:
        host = CensusHost()
        host.rows_by_read["jobs"] = [[KB, DOC, FILL_TASK, "failed"]]
        host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
        host.stores.points = [PAYLOAD]
        host.stores.documents = [PAYLOAD]
        answer = bindingcheck.check_candidate(host, RENDERED, NAME, command_path="index promote", unattended=True)
        assert isinstance(answer, bindingcheck.CandidatePass), answer
        self.assertTrue(answer.whole)
        self.assertEqual(answer.failed, 0)
        self.assertFalse(host.fills)

    def check(self, host: CensusHost) -> bindingcheck.CandidatePass:
        result = bindingcheck.check_candidate(host, RENDERED, NAME, command_path="apply")
        assert isinstance(result, bindingcheck.CandidatePass), result
        return result

    def test_stray_requires_another_pass_beside_a_held_home(self) -> None:
        host = CensusHost()
        host.documents[DOC] = ("matter", "ready")
        host.stores.points = [{"doc_id": DOC}, {"doc_id": OTHER}, {"doc_id": OTHER}]
        first = self.check(host)
        self.assertFalse(first.whole)
        self.assertEqual((first.report.dense_unkeyed, first.report.dense_deleted), (2, 2))
        self.assertEqual(host.stores.points, [{"doc_id": DOC}])
        self.assertTrue(self.check(host).whole)
        self.assertEqual(len(host.stores.writes), 1)

    def test_deletes_and_reads_back_before_batched_fills_without_reopening(self) -> None:
        host = CensusHost()
        over = {**PAYLOAD, "doc_id": OTHER}
        removing = {**PAYLOAD, "kb_id": "removing-tenant"}
        pending = {**PAYLOAD, "kb_id": "pending-tenant"}
        whole = {**PAYLOAD, "kb_id": "whole-tenant"}
        short = [{**PAYLOAD, "kb_id": f"short-{number}"} for number in range(3)]
        host.stores.points = [PAYLOAD, {}, over, over, removing, pending, whole]
        host.stores.documents = [over, removing, pending, whole, {"kb_id": KB}]
        rows = [
            [KB, OTHER, "indexed", 1], [removing["kb_id"], DOC, "removing", 1],
            [pending["kb_id"], DOC, "pending", 1], [whole["kb_id"], DOC, "indexed", 1],
            *[[entry["kb_id"], DOC, "indexed", 1] for entry in short],
        ]
        host.rows_by_read["bindings"] = [row.copy() for row in rows]
        with patch.object(bindingcheck, "REOPEN_BATCH", 2):
            result = self.check(host)
        counts = result.report
        self.assertEqual((counts.whole, counts.short, counts.over, counts.unbound), (1, len(short), 1, 1))
        self.assertEqual((counts.dense_unkeyed, counts.lexical_unkeyed), (1, 1))
        self.assertEqual((counts.dense_deleted, counts.lexical_deleted), (5, 3))
        self.assertCountEqual(host.stores.points, [pending, whole])
        self.assertCountEqual(host.stores.documents, [pending, whole])
        self.assertEqual((result.fills, result.jobs, result.whole), (len(short) + 1, 0, False))
        self.assertEqual(host.fills, [[over, short[0]], short[1:]])
        self.assertEqual((host.reopens, counts.reopened, counts.asked), ([], 0, 0))
        self.assertEqual(host.rows_by_read["bindings"], rows)
        events = [item.split("/")[-1] for item in host.stores.events]
        self.assertEqual(events.count("bindings"), 1)
        self.assertEqual(events.count("_count"), 3)
        self.assertEqual(events[-3:], ["_count", "fill", "fill"])
        for sql in host.statements[2:]:
            self.assertIn("jsonb_to_recordset(:'pairs'::jsonb)", sql)
            self.assertIn("binding_fill(b.kb_id, b.doc_id) = 'asked'", sql)

    def test_pending_and_empty_removing_wait_for_the_switch_but_any_job_blocks_it(self) -> None:
        host = CensusHost()
        host.rows_by_read["bindings"] = [[KB, DOC, "pending", 1], [KB, OTHER, "removing", 0]]
        result = self.check(host)
        self.assertTrue(result.whole)
        self.assertEqual(result.report.stalled, 2)
        self.assertFalse(result.report.agrees)
        self.assertFalse(host.fills)
        for task in (BIND_TASK, UNBIND_TASK, FILL_TASK):
            with self.subTest(task=task):
                host.rows_by_read["jobs"] = [[KB, DOC, task]]
                result = self.check(host)
                self.assertFalse(result.whole)
                self.assertEqual(result.jobs, 1)
        host.rows_by_read["jobs"] = [[KB, DOC, FILL_TASK]] * 2
        self.assertEqual(self.check(host).jobs, 2)
        host.rows_by_read["bindings"] = []
        host.rows_by_read["jobs"] = []
        self.assertTrue(self.check(host).whole)

    def test_deletion_alone_requires_another_pass(self) -> None:
        for point in (PAYLOAD, {}):
            with self.subTest(point=point):
                host = CensusHost()
                host.stores.points = [point]
                self.assertFalse(self.check(host).whole)
                self.assertTrue(self.check(host).whole)
                self.assertFalse(host.fills)

    def test_short_or_over_still_blocks_when_no_fill_is_newly_asked(self) -> None:
        for points in ([], [PAYLOAD, PAYLOAD]):
            with self.subTest(points=points):
                host = CensusHost()
                host.stores.points = list(points)
                host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
                host.bad["fill"] = 0
                result = self.check(host)
                self.assertEqual((result.fills, result.jobs, result.whole), (0, 0, False))
                self.assertEqual(host.fills, [[PAYLOAD]])

    def test_read_back_failure_stops_the_fill_and_bad_fill_counts_refuse(self) -> None:
        for step in ("count", "fill", "bad count"):
            with self.subTest(step=step):
                host = CensusHost()
                host.stores.points = [PAYLOAD, PAYLOAD]
                host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
                if step == "bad count":
                    host.bad["fill"] = 2
                else:
                    host.fail = step
                result = bindingcheck.check_candidate(host, RENDERED, NAME, command_path="apply")
                self.assertIsInstance(result, Problem)
                if step == "count":
                    self.assertFalse(host.fills)
                self.assertNotIn(DOC, repr(result))


class Ask(unittest.TestCase):
    def test_switch_asks_once_per_promotion_even_within_the_same_second(self) -> None:
        """The mark, binding jobs and tenant regroups commit together."""
        host = CensusHost()
        stamp = "2099-02-03T12:00:00.000001+00:00"
        marks: set[tuple[str, str]] = set()
        asked: list[str] = []

        def run(argv: Command, *, input: str) -> subprocess.CompletedProcess[str]:
            self.assertEqual(list(argv), worker.psql_argv(RENDERED))
            self.assertNotIn(NAME, str(argv))
            self.assertTrue(input.startswith(worker.bind("v_name", NAME) + "\n"))
            self.assertNotIn(stamp, input)
            self.assertNotIn(DOC, input)
            self.assertIn("SELECT gen_id, promoted_at FROM public.index_generations", input)
            self.assertIn("gen_id = :'v_name' AND collection = 'matters' AND state = 'live'", input)
            self.assertIn("INSERT INTO public.binding_switch_asks (gen_id, promoted_at)", input)
            self.assertIn("SELECT gen_id, promoted_at FROM live", input)
            self.assertIn("ON CONFLICT (gen_id, promoted_at) DO NOTHING", input)
            self.assertIn("CASE WHEN EXISTS (SELECT 1 FROM inserted) THEN", input)
            self.assertIn("FROM public.kb_documents AS b", input)
            self.assertIn("b.state IN ('pending', 'removing')", input)
            self.assertIn("binding_ask(b.kb_id, b.doc_id) = 'asked'", input)
            self.assertNotIn(":'tenant'", input)
            self.assertIn(
                "), regrouped AS ( SELECT count(public.matter_regroup_ask(t.kb_id)) AS tenants "
                "FROM (SELECT DISTINCT kb_id FROM public.kb_documents WHERE state = 'indexed') AS t "
                "WHERE EXISTS (SELECT 1 FROM inserted) ) SELECT CASE",
                " ".join(input.split()),
            )
            self.assertEqual(input.count("matter_regroup_ask("), 1)
            self.assertTrue(input.strip().endswith("FROM live, regrouped;\nCOMMIT;"))
            self.assertNotIn("FOR UPDATE", input)
            self.assertNotIn("FOR SHARE", input)
            self.assertNotIn("LOCK TABLE", input)
            self.assertLess(input.index("BEGIN;"), input.index("INSERT INTO"))
            self.assertLess(input.index("INSERT INTO"), input.index("binding_ask("))
            self.assertLess(input.index("INSERT INTO"), input.index("matter_regroup_ask("))
            key = NAME, stamp
            if key in marks:
                return subprocess.CompletedProcess(list(argv), 0, "null\n", "")
            marks.add(key)
            asked.append(stamp)
            return subprocess.CompletedProcess(list(argv), 0, f"{len(asked)}\n", "")

        with patch.object(host, "run", side_effect=run) as request:
            for expected in (1, None, 2, None):
                if expected == 2:
                    stamp = "2099-02-03T12:00:00.000002+00:00"
                result = bindingcheck.switch_ask(host, RENDERED, NAME, command_path="apply")
                self.assertEqual(result, expected)
            self.assertEqual(request.call_count, 4)
        self.assertEqual(len(asked), 2)

    def test_switch_distinguishes_zero_from_a_repeat_and_refuses_invalid_replies(self) -> None:
        host = CensusHost()
        for code, stdout in ((0, "0"), (0, ""), (0, "-1"), (0, "true"), (0, "0\n0"), (0, "invalid"), (3, "0"), (127, "null")):
            with self.subTest(code=code, stdout=stdout), patch.object(
                host, "run", return_value=subprocess.CompletedProcess([], code, stdout, DOC),
            ) as request:
                result = bindingcheck.switch_ask(host, RENDERED, NAME, command_path="apply")
                if code == 0 and stdout == "0":
                    self.assertEqual(result, 0)
                else:
                    self.assertIsInstance(result, Problem)
                    self.assertNotIn(DOC, repr(result))
                self.assertEqual(request.call_count, 1)
        with patch.object(host, "run") as request:
            self.assertIsInstance(bindingcheck.switch_ask(host, RENDERED, "invalid/name", command_path="apply"), Problem)
            request.assert_not_called()

    def test_live_ask_uses_fresh_rows_in_one_statement_without_scan_ids(self) -> None:
        for tenant in (None, KB):
            host = CensusHost()
            host.rows_by_read["bindings"] = [[KB, DOC, "indexed", 1]]
            counts = repair(host, tenant)
            host.rows_by_read["bindings"] = [
                [KB, DOC, "indexed", 1], [KB, OTHER, "removing", 0], ["different", OTHER, "pending", 1],
            ]
            host.stores.events.clear()
            result = bindingcheck.ask(host, RENDERED, counts, command_path="apply", tenant=tenant)
            assert isinstance(result, bindingcheck.BindingReport), result
            self.assertEqual(result.asked, 2 if tenant is None else 1)
            self.assertEqual(result.reopened, counts.reopened)
            self.assertEqual(host.stores.events, ["ask"])
            sql = host.statements[-1]
            self.assertTrue(sql.startswith(worker.bind("tenant", tenant or "")))
            self.assertIn("FROM public.kb_documents AS b", sql)
            self.assertIn("b.state IN ('pending', 'removing')", sql)
            self.assertIn("b.kb_id = :'tenant'", sql)
            self.assertIn("binding_ask(b.kb_id, b.doc_id) = 'asked'", sql)
            self.assertNotIn(DOC, sql)
            self.assertNotIn(OTHER, sql)
            self.assertNotIn(DOC, repr(result))

    def test_ask_rejects_bad_scope_and_failed_or_invalid_counts(self) -> None:
        host = CensusHost()
        report_before = repair(host)
        for step in ("invalid", "failed", "wrong reply"):
            with self.subTest(step=step):
                host.stores.events.clear()
                if step == "failed":
                    host.fail = "ask"
                if step == "wrong reply":
                    host.fail = ""
                    host.bad["ask"] = True
                result = bindingcheck.ask(
                    host, RENDERED, report_before, command_path="apply", tenant="bad selection" if step == "invalid" else KB,
                )
                assert isinstance(result, Problem), result
                self.assertEqual(host.stores.events, [] if step == "invalid" else ["ask"])
                self.assertIn(report.command("apply"), result.fix)


class RestoreThenApply(unittest.TestCase):
    def setUp(self) -> None:
        # Seed the release layout before restoring the record and the two store snapshots.
        seed = MattersHost()
        created = matters.ensure_generation(seed, RENDERED, ROOT, SITE_PATH)
        self.assertEqual(created.outcome, "created")
        live, = seed.rows.values()
        self.name = live.gen_id
        self.host = CensusHost()
        self.host.stores = seed.stores
        stores = self.host.stores
        stores.events.clear()
        stores.writes.clear()
        stores.aliases.clear()
        removing = {"kb_id": KB, "doc_id": OTHER}
        self.short = "c" * 64
        self.whole = {"kb_id": KB, "doc_id": "d" * 64}
        self.host.rows_by_read["bindings"] = [
            [KB, OTHER, "removing", 1], [KB, self.short, "indexed", 1], [KB, self.whole["doc_id"], "indexed", 1],
        ]
        stores.points = [PAYLOAD, removing, self.whole]
        stores.documents = list(stores.points)

        restored = FakeHost([live])
        restored.counts[QDRANT_SERVICE_NAME][self.name] = len(stores.points)
        restored.counts[OPENSEARCH_SERVICE_NAME][self.name] = len(stores.documents)
        result = level.level_all(restored, RENDERED, recovered=(), command_path="restore")
        assert isinstance(result, level.LevelReport), result
        self.assertEqual(result.outcomes[0].outcome, "held")
        self.host.rows[self.name] = restored.rows[0]
        self.assert_held()

    def assert_held(self) -> None:
        self.assertEqual(self.host.rows[self.name].state, "building")
        live = [row for row in self.host.rows.values() if row.state == "live"]
        self.assertIsNone(serving.select_serving(live, "matters"))

    def apply(self) -> matters.EnsureResult:
        return matters.ensure_generation(self.host, RENDERED, ROOT, SITE_PATH, carry_check=False)

    def test_repair_precedes_promotion_aliases_and_job_requests(self) -> None:
        result = self.apply()
        self.assertEqual(result.outcome, "made-live", result.problem)
        stores = self.host.stores
        self.assertEqual(stores.points, [self.whole])
        self.assertEqual(stores.documents, [self.whole])
        self.assertEqual(self.host.reopens, [[{"kb_id": KB, "doc_id": self.short}]])
        self.assertEqual(self.host.rows_by_read["bindings"][1], [KB, self.short, "pending", 1])
        self.assertEqual(self.host.rows[self.name].state, "live")
        for store in (QDRANT_SERVICE_NAME, OPENSEARCH_SERVICE_NAME):
            self.assertEqual(stores.aliases[store]["matters"], (self.name,))
        self.assertCountEqual(self.host.owed, [(KB, self.short, "pending"), (KB, OTHER, "removing")])
        steps = [event.split("/")[-1] for event in stores.events]
        self.assertEqual(steps[steps.index("jobs") + 1:], [
            *(["delete?wait=true", "_refresh", "_delete_by_query?refresh=true"] * 2),
            "count", "_count", "count", "_count", "reopen", "record make live",
            "matters", "aliases", "_aliases", "aliases", "ask",
        ])

    def test_failed_read_back_keeps_the_hold_without_alias_writes(self) -> None:
        self.host.stores.ignored_deletes[QDRANT_SERVICE_NAME] = 4
        result = self.apply()
        self.assertEqual(result.outcome, "refused")
        assert result.problem is not None
        self.assertIn("still have points after two deletes", result.problem.problem)
        self.assert_held()
        self.assertFalse(any(self.host.stores.aliases.values()))
        self.assertFalse(any(path.endswith("aliases") for _, _, path, _ in self.host.stores.writes))
        self.assertNotIn("record make live", self.host.stores.events)
        self.assertNotIn("reopen", self.host.stores.events)
        self.assertNotIn("ask", self.host.stores.events)
