"""The demand-map reader measures consecutive user-turn windows."""

import json
import re
import unittest
from dataclasses import replace
from datetime import timedelta

from test_improvement_omissionruns import NOW, reader_context
from test_improvement_proposals import (
    DEMAND_MAP_ROWS_PATH,
    REGISTRY_PATH,
    ReadOnlyHost,
    _reader_argv,
)

from gideon.extraction import contract
from gideon.guardrail.writer import USER_SOURCE
from gideon.host.report import Problem
from gideon.improvement import demandmap, triggers
from gideon.improvement.sections import demand, read_fix
from gideon.turn.snapshot import SNAPSHOT_VERDICTS


class DemandMapReader(unittest.TestCase):
    def setUp(self) -> None:
        loaded = triggers.load_trigger_registry(REGISTRY_PATH)
        assert loaded.registry is not None
        self.registry = loaded.registry
        self.slip = self.registry.by_id["slip-path"]
        assert self.slip.condition is not None
        self.clause, = self.slip.condition.clauses
        # [FICTIONAL TEST ONLY] Complete and unverdicted count lines for alternate windows.
        (self.newest, self.previous, self.older, self.unverdicted_previous, self.unverdicted_newest,
         self.unreadable) = DEMAND_MAP_ROWS_PATH.read_text(encoding="utf-8").splitlines()

    def test_statement_reads_one_aggregate_per_window_with_the_metrics_role(self) -> None:
        host = ReadOnlyHost(run_stdout=f"{self.newest}\n{self.previous}")
        clock = NOW + timedelta(microseconds=321)
        context = replace(reader_context(host, self.registry), now=clock.timestamp)
        counts = tuple(json.loads(line)["after"] for line in (self.newest, self.previous))
        self.assertEqual(demandmap.read(context), {self.clause.figure: counts})
        (argv, raw_sql), = host.calls
        self.assertEqual(argv, _reader_argv())
        self.assertFalse(host.write_attempted)
        assert raw_sql is not None
        sql = " ".join(raw_sql.split())
        cutoff = clock - timedelta(days=self.clause.runs * demandmap.WINDOW_DAYS)
        seconds = int(timedelta(days=demandmap.WINDOW_DAYS).total_seconds())
        words = ", ".join(f"'{word}'" for word in SNAPSHOT_VERDICTS)
        for fragment in (
            "FROM public.turn_log",
            f"WHERE source = '{USER_SOURCE}' AND at > '{cutoff.isoformat()}'::timestamptz "
            f"AND at <= '{clock.isoformat()}'::timestamptz",
            f"floor(extract(epoch FROM ('{clock.isoformat()}'::timestamptz - at)) / {seconds})",
            "LEFT JOIN LATERAL jsonb_array_elements(windowed.out_of_corpus_objects)",
            f"ON cite.entry->>'type' = '{demandmap.CASE_CITE_TYPE}'",
            "'after', count(*) FILTER (WHERE cite.entry->>'snapshot' = 'after')",
            f"'unverdicted', count(cite.entry) FILTER (WHERE coalesce(cite.entry->>'snapshot', '') NOT IN ({words}))",
            "GROUP BY window_index ORDER BY window_index",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, sql)
        self.assertNotRegex(sql, r"\b(?:message_id|chat_id|court|reporter|volume|provenance)\b|SELECT \*")

    def extended_registry(self) -> tuple[triggers.TriggerRegistry, int]:
        depth = json.loads(self.older)["window"] + 1
        extra = replace(
            self.slip, id="fictional-deeper-demand",
            condition=triggers.Condition((replace(self.clause, runs=depth),)),
        )
        unrelated = replace(
            self.slip, id="fictional-unrelated",
            measure="unavailable",
            condition=triggers.Condition((triggers.Clause("fictional_figure", "above", 1, runs=depth + 1),)),
        )
        return replace(self.registry, triggers=(*self.registry.triggers, extra, unrelated)), depth

    def test_depth_uses_the_largest_clause_and_empty_windows_are_zero_in_order(self) -> None:
        registry, depth = self.extended_registry()
        host = ReadOnlyHost(run_stdout=f"{self.older}\n{self.newest}")
        self.assertEqual(demandmap.read(reader_context(host, registry)), {
            self.clause.figure: (json.loads(self.newest)["after"], 0, json.loads(self.older)["after"]),
        })
        self.assertEqual(host.calls, [(_reader_argv(), demandmap.statement(NOW.timestamp(), depth))])

    def test_no_rows_are_measured_as_zero_and_depth_defaults_to_one(self) -> None:
        host = ReadOnlyHost()
        self.assertEqual(demandmap.read(reader_context(host)), {self.clause.figure: (0,)})
        self.assertEqual(host.calls, [(_reader_argv(), demandmap.statement(NOW.timestamp(), 1))])

    def test_an_unverdicted_window_ends_the_series_even_with_after_counts(self) -> None:
        registry, _ = self.extended_registry()
        for lines, expected in (
            ((self.older, self.unverdicted_previous, self.newest), {self.clause.figure: (json.loads(self.newest)["after"],)}),
            ((self.unverdicted_newest, self.previous, self.older), {}),
        ):
            with self.subTest(lines=lines):
                host = ReadOnlyHost(run_stdout="\n".join(lines))
                self.assertEqual(demandmap.read(reader_context(host, registry)), expected)

    def test_unreadable_output_is_counted_and_never_quoted(self) -> None:
        # [FICTIONAL TEST ONLY] Malformed JSON, a non-integer count, and out-of-range or duplicate windows.
        invalid = (
            self.unreadable, '[FICTIONAL TEST ONLY] invalid JSON',
            json.dumps({"window": 1, "after": True, "unverdicted": 0}),
            json.dumps({"window": self.clause.runs, "after": 1, "unverdicted": 0}),
            self.newest,
        )
        host = ReadOnlyHost(run_stdout="\n".join((self.newest, *invalid)))
        result = demandmap.read(reader_context(host, self.registry))
        self.assertEqual(result, Problem(f"metrics reader returned {len(invalid)} unreadable demand map rows", read_fix()))
        self.assertNotIn("private text", repr(result))
        self.assertNotIn("FICTIONAL TEST ONLY", repr(result))

    def test_failed_query_returns_the_metrics_problem_instead_of_zero(self) -> None:
        host = ReadOnlyHost(run_rc=9, run_stdout=self.newest, run_stderr=self.unreadable)
        result = demandmap.read(reader_context(host, self.registry))
        self.assertEqual(result, Problem("metrics reader failed with exit code 9", read_fix()))
        self.assertEqual(len(host.calls), 1)

    def test_words_and_window_length_match_the_writer_and_committed_m20(self) -> None:
        self.assertEqual((demandmap.CASE_CITE_TYPE,), contract.EYECITE_TYPES)
        self.assertEqual(demandmap.SNAPSHOT_VERDICTS, SNAPSHOT_VERDICTS)
        days = re.search(r"([0-9]+)-day windows", self.slip.says)
        assert days is not None
        self.assertEqual(self.slip.register, "M20")
        self.assertEqual(demandmap.WINDOW_DAYS, int(days[1]))

    def test_demand_section_still_counts_case_cites_with_the_added_keys(self) -> None:
        # [FICTIONAL TEST ONLY] One turn with a case cite carrying both new keys.
        row = json.dumps({
            "route": "lookup", "support_level": "ok", "turns": 1,
            "out_of_corpus_objects": [{
                "type": demandmap.CASE_CITE_TYPE, "resolved": "unresolved",
                "snapshot": "after", "court": "fictional-court",
            }],
        })
        parsed = demand.parse_rows((row,))
        self.assertEqual(parsed, (demand.DemandGroup("lookup", "ok", (("case_cite", "unresolved"),), 1),))
