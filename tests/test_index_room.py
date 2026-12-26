"""Search room statements and replies over the generation record's recording host."""

import json
import subprocess
import unittest
from pathlib import Path

from test_host_import_boundary import violations
from test_index_record import NAME, RENDERED, SPACE, FakeHost

from gideon.host import worker
from gideon.host.corpus.record import database_fix
from gideon.host.index import matters, room
from gideon.host.report import Problem

LIVE = matters.generation_name(SPACE)
BUILD = "index build"
PROMOTE = "index promote"
HOLD = {"gen_id": NAME, "held_chunks": 42, "read_points": 13}
EMPTY = {"named": [], "other_matters": 0, "other_chunks": 0, "unbound_documents": 0, "unbound_chunks": 0}
MATTER = {"kb_id": "fictitious", "chunks": 42, "documents": 3}


class Statements(unittest.TestCase):
    def statement(self, host: FakeHost) -> str:
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        self.assertIn("gideon_worker", argv)
        assert sql is not None
        self.assertEqual(sql.count(";"), 1)
        return sql

    def refusal(self, result: object, command: str) -> None:
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertEqual(result.fix, database_fix(RENDERED, command))
        self.assertNotIn("private", repr(result))

    def test_room_is_one_snapshot_of_the_singleton_and_all_holds(self) -> None:
        for holds in ([], [HOLD]):
            host = FakeHost(stdout=json.dumps({"reserved_chunks": 71, "release_count": 4, "holds": holds}) + "\n")
            expected = room.Room(71, 4, (room.Hold(NAME, 42, 13),) if holds else ())
            self.assertEqual(room.read_room(host, RENDERED, PROMOTE), expected)
            sql = self.statement(host)
            self.assertIn("FROM public.search_room AS r WHERE r.id = 1", sql)
            self.assertIn("FROM public.build_holds", sql)
            for field in ("reserved_chunks", "release_count", "gen_id", "held_chunks", "read_points"):
                self.assertIn(f".{field}", sql)
            self.assertNotIn("documents", sql)

    def test_room_refuses_invalid_figures_names_and_duplicate_holds(self) -> None:
        duplicate = '{"reserved_chunks":"private","reserved_chunks":7,"release_count":3,"holds":[]}'
        self.refusal(room.read_room(FakeHost(stdout=duplicate), RENDERED, PROMOTE), PROMOTE)
        row = {"reserved_chunks": 7, "release_count": 3, "holds": [HOLD]}
        for change in (
            {"reserved_chunks": True}, {"release_count": -1}, {"release_count": "1"},
            {"holds": None}, {"holds": [HOLD, HOLD]}, {"holds": [None]},
            {"holds": [dict(HOLD, gen_id="private")]}, {"holds": [dict(HOLD, read_points=False)]},
            {"holds": [dict(HOLD, held_chunks=-1)]}, {"holds": [dict(HOLD, name="private")]},
            {"holds": [{"gen_id": NAME}]}, {"file": "private"},
        ):
            with self.subTest(change=change):
                host = FakeHost(stdout=json.dumps(row | change))
                self.refusal(room.read_room(host, RENDERED, PROMOTE), PROMOTE)

    def test_admission_binds_parallel_arrays_including_the_candidate_and_accepts_each_word(self) -> None:
        for answer in ("held", "renewed", "skip", "room", "moved"):
            with self.subTest(answer=answer):
                host = FakeHost(stdout=answer + "\n")
                self.assertEqual(room.admit_build(host, RENDERED, NAME, 42, 500, {LIVE: 7, NAME: 13}, 3, command_path=BUILD), answer)
                sql = self.statement(host)
                self.assertEqual(sql.splitlines()[:6], [
                    worker.bind("v_name", NAME), worker.bind("v_chunks", "42"), worker.bind("v_ceiling", "500"),
                    worker.bind("v_names", f"{{{LIVE},{NAME}}}"), worker.bind("v_counts", "{7,13}"),
                    worker.bind("v_release_count", "3"),
                ])
                self.assertIn(
                    "SELECT public.build_admit(:'v_name', :'v_chunks'::bigint, :'v_ceiling'::bigint, "
                    ":'v_names'::text[], :'v_counts'::bigint[], :'v_release_count'::bigint);",
                    " ".join(sql.split()),
                )
        host = FakeHost(stdout="held")
        self.assertEqual(room.admit_build(host, RENDERED, NAME, 0, 0, {}, 0, command_path=BUILD), "held")
        self.assertIn(worker.bind("v_names", "{}"), self.statement(host))
        self.assertIn(worker.bind("v_counts", "{}"), self.statement(host))

    def test_release_binds_only_the_generation_and_accepts_both_words(self) -> None:
        for answer in ("released", "none"):
            host = FakeHost(stdout=answer + "\n")
            self.assertEqual(room.release_build(host, RENDERED, NAME, command_path=BUILD), answer)
            self.assertEqual(self.statement(host), worker.bind("v_name", NAME) + "\nSELECT public.build_release(:'v_name');\n")

    def test_invalid_arguments_never_reach_psql(self) -> None:
        host = FakeHost()
        for name in ("", "private", NAME + ",private", NAME + "\n", NAME + "'"):
            self.refusal(room.release_build(host, RENDERED, name, command_path=BUILD), BUILD)
            self.refusal(room.admit_build(host, RENDERED, name, 1, 2, {}, 0, command_path=BUILD), BUILD)
        for collection in ("", "..", NAME + ",private", NAME + "\n", NAME + "'", "private}"):
            self.refusal(room.admit_build(host, RENDERED, NAME, 1, 2, {collection: 0}, 0, command_path=BUILD), BUILD)
        for count in (-1, True):
            self.refusal(room.admit_build(host, RENDERED, NAME, count, 2, {}, 0, command_path=BUILD), BUILD)
            self.refusal(room.admit_build(host, RENDERED, NAME, 1, count, {}, 0, command_path=BUILD), BUILD)
            self.refusal(room.admit_build(host, RENDERED, NAME, 1, 2, {LIVE: count}, 0, command_path=BUILD), BUILD)
            self.refusal(room.admit_build(host, RENDERED, NAME, 1, 2, {}, count, command_path=BUILD), BUILD)
        self.assertEqual(host.calls, [])

    def test_admission_counts_a_store_collection_outside_the_generation_grammar(self) -> None:
        host = FakeHost(stdout="held\n")
        answer = room.admit_build(host, RENDERED, NAME, 1, 2, {"owui_files": 0, NAME: 3}, 0, command_path=BUILD)
        self.assertEqual(answer, "held")
        self.assertIn(worker.bind("v_names", "{owui_files," + NAME + "}"), self.statement(host))
        self.assertIn(worker.bind("v_counts", "{0,3}"), self.statement(host))

    def test_holdings_use_every_binding_and_count_the_unbound_once(self) -> None:
        self.assertEqual(room.NAMED_MATTERS, 5)
        host = FakeHost(stdout=json.dumps(EMPTY))
        self.assertEqual(room.read_holdings(host, RENDERED, BUILD), room.Holdings((), 0, 0, 0, 0))
        sql = " ".join(self.statement(host).split())
        self.assertIn(worker.bind("v_limit", str(room.NAMED_MATTERS)), sql)
        self.assertIn("SELECT b.kb_id, sum(d.room_chunks) AS chunks, count(*) AS documents", sql)
        self.assertIn(
            "FROM public.documents AS d LEFT JOIN public.kb_documents AS b ON b.doc_id = d.doc_id "
            "WHERE d.room_chunks IS NOT NULL GROUP BY b.kb_id", sql,
        )
        self.assertIn('ORDER BY chunks DESC, kb_id COLLATE "C"', sql)
        self.assertIn("FROM holdings WHERE kb_id IS NOT NULL", sql)
        self.assertIn("ORDER BY position) FILTER (WHERE position <= :'v_limit'::integer)", sql)
        self.assertIn("count(*) FILTER (WHERE position > :'v_limit'::integer)", sql)
        self.assertIn("sum(chunks) FILTER (WHERE position > :'v_limit'::integer)", sql)
        for field in ("chunks", "documents"):
            self.assertIn(f"SELECT {field} FROM holdings WHERE kb_id IS NULL", sql)
        self.assertNotRegex(sql, r"\b(state|status|filename|name|title|added_by|kb_registry)\b")

    def test_only_ids_and_counts_reach_the_holdings_value(self) -> None:
        named = tuple(room.Matter(f"session:fiction-{i}", 39 - i, i + 1) for i in range(room.NAMED_MATTERS))
        row = {
            "named": [{"kb_id": m.kb_id, "chunks": m.chunks, "documents": m.documents} for m in named],
            "other_matters": 3, "other_chunks": 64, "unbound_documents": 4, "unbound_chunks": 21,
        }
        host = FakeHost(stdout=json.dumps(row), stderr="private file and matter")
        result = room.read_holdings(host, RENDERED, PROMOTE)
        self.assertEqual(result, room.Holdings(named, 3, 64, 4, 21))
        self.assertNotIn("private", repr(result))
        tied = [dict(MATTER, kb_id=key) for key in ("a", "b")]
        host = FakeHost(stdout=json.dumps(dict(EMPTY, named=tied)))
        self.assertEqual(room.read_holdings(host, RENDERED, BUILD), room.Holdings((
            room.Matter("a", 42, 3), room.Matter("b", 42, 3),
        ), 0, 0, 0, 0))

    def test_holdings_refuse_extra_text_bad_totals_and_rows_out_of_rank(self) -> None:
        changes: tuple[dict[str, object], ...] = (
            {"other_matters": True}, {"other_chunks": -1}, {"unbound_documents": 1.5},
            {"unbound_chunks": "0"}, {"name": "private"}, {"named": {}}, {"named": [None]},
            {"named": [MATTER, MATTER]}, {"named": [MATTER, dict(MATTER, kb_id="a")]},
            {"named": [MATTER, dict(MATTER, kb_id="b", chunks=53)]},
            {"named": [dict(MATTER, kb_id=str(i)) for i in range(room.NAMED_MATTERS + 1)]},
            {"named": [dict(MATTER, kb_id="private name")]}, {"named": [dict(MATTER, chunks=True)]},
            {"named": [dict(MATTER, documents=-1)]}, {"named": [dict(MATTER, filename="private")]},
        )
        for change in changes:
            with self.subTest(change=change):
                host = FakeHost(stdout=json.dumps(EMPTY | change))
                self.refusal(room.read_holdings(host, RENDERED, BUILD), BUILD)

    def test_each_command_refuses_bad_replies_failed_children_and_unavailable_tools(self) -> None:
        for call in (
            lambda host: room.read_room(host, RENDERED, BUILD),
            lambda host: room.read_holdings(host, RENDERED, BUILD),
            lambda host: room.admit_build(host, RENDERED, NAME, 1, 2, {}, 0, command_path=BUILD),
            lambda host: room.release_build(host, RENDERED, NAME, command_path=BUILD),
        ):
            for host in (
                FakeHost(stdout=""), FakeHost(stdout="private"), FakeHost(stdout="[]"),
                FakeHost(stdout="held\nheld\n"), FakeHost(stdout="released\nheld\n"),
                FakeHost(code=1, stdout="held", stderr="private"), FakeHost(code=127),
                FakeHost(error=FileNotFoundError("private")), FakeHost(error=subprocess.TimeoutExpired("private", 1)),
            ):
                with self.subTest(call=call, code=host.code, error=host.error):
                    self.refusal(call(host), BUILD)
                    self.assertEqual(len(host.calls), 1)
        self.refusal(room.admit_build(FakeHost(stdout="released"), RENDERED, NAME, 1, 2, {}, 0, command_path=BUILD), BUILD)
        self.refusal(room.release_build(FakeHost(stdout="held"), RENDERED, NAME, command_path=BUILD), BUILD)

    def test_host_import_boundary(self) -> None:
        self.assertEqual(violations(frozenset({Path(room.__file__).resolve()}), module_level_only=False), [])
