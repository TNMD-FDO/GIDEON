"""The column contract and content-free snapshot of the frontend's four tables."""

import unittest
from dataclasses import FrozenInstanceError

from gideon.host import owuifeedbackshapes, owuitables


class TestTableContract(unittest.TestCase):
    def test_claims_are_read_separately_in_snapshot_order(self) -> None:
        self.assertTrue(owuitables.CLAIMS_FUNCTION.startswith(f"{owuitables.CLAIMS_SCHEMA}."))
        self.assertEqual(owuitables.CLAIMS_SIGNATURE, f"{owuitables.CLAIMS_FUNCTION}()")
        self.assertEqual(
            owuitables.CLAIMS_STATEMENT,
            f"SELECT knowledge_id::text, file_id::text FROM {owuitables.CLAIMS_SIGNATURE};",
        )

    def test_statements_follow_the_granted_columns(self) -> None:
        self.assertEqual(tuple(owuitables.STATEMENTS), tuple(owuitables.TABLE_COLUMNS))
        for table, columns in owuitables.TABLE_COLUMNS.items():
            with self.subTest(table=table):
                statement = owuitables.STATEMENTS[table]
                projection, source = statement.removeprefix("SELECT ").split(" FROM ")
                self.assertEqual(source, f"{table};")
                self.assertEqual(projection.split(", "), [
                    column.name if column.data_type == "bigint" else f"{column.name}::text"
                    for column in columns if column.read
                ])
                self.assertEqual(len({column.name for column in columns}), len(columns))

    def test_catalog_and_projection_contract(self) -> None:
        self.assertEqual(tuple(owuitables.TABLE_COLUMNS), (
            "public.knowledge", "public.knowledge_file", "public.file", "public.chat",
        ))
        # The timed rows hold their creation second. All four grants include
        # both time columns, and the membership grant includes its row id.
        for table, columns in owuitables.TABLE_COLUMNS.items():
            with self.subTest(table=table):
                id_type = "text" if table in ("public.knowledge", "public.knowledge_file") else "character varying"
                ids = ["id", "user_id"]
                if table == "public.knowledge_file":
                    ids = ["id", "knowledge_id", "file_id", "user_id"]
                self.assertEqual([(column.name, column.data_type) for column in columns], [
                    *((name, id_type) for name in ids),
                    ("created_at", "bigint"), ("updated_at", "bigint"),
                ])
                projected = [column.name for column in columns if column.read]
                if table == "public.knowledge_file":
                    self.assertEqual(projected, ["knowledge_id", "file_id", "user_id", "created_at"])
                elif table == "public.knowledge":
                    self.assertEqual(projected, ["id", "user_id", "created_at"])
                else:
                    self.assertEqual(projected, ["id", "user_id"])
        self.assertEqual(owuitables.SOFT_DELETE_MARKERS, {"deleted_at", "archived_at", "status"})

    def test_column_list_and_statements_are_immutable(self) -> None:
        table = next(iter(owuitables.TABLE_COLUMNS))
        columns = owuitables.TABLE_COLUMNS[table]
        with self.assertRaises(TypeError):
            owuitables.TABLE_COLUMNS[table] = ()  # type: ignore[index]
        with self.assertRaises(TypeError):
            columns[0] = columns[-1]  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            columns[0].name = "invented_column"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            owuitables.STATEMENTS[table] = "SELECT invented_column;"  # type: ignore[index]


class TestSnapshot(unittest.TestCase):
    def test_claims_require_both_validated_ids_and_count_each_rejected_row(self) -> None:
        pair = ("sample-kb", "sample-file")
        bad = [
            None, "ab", ("sample-kb",), (*pair, "extra"), (None, pair[1]), (pair[0], 42),
            ("bad id", pair[1]), (pair[0], "bad id"), ("missing", pair[1]), (pair[0], "missing"),
            ("invalid-kb", pair[1]), (pair[0], "invalid-file"),
        ]
        snapshot = owuitables.build_snapshot(
            [(pair[0], "sample-owner", 1), ("invalid-kb", "sample-owner", None)], [],
            [(pair[1], "sample-uploader"), ("invalid-file", None)], [], iter([pair, pair, *bad]),
        )
        self.assertIsInstance(snapshot.claims, frozenset)
        self.assertEqual(snapshot.claims, {pair})
        self.assertEqual(snapshot.dropped_claims, len(bad))
        self.assertEqual(snapshot.dropped_rows, {
            "public.knowledge": 1, "public.file": 1, "public.knowledge_file": 0, "public.chat": 0,
        })
        self.assertIn("claims=1", repr(snapshot))
        self.assertIn(f"dropped_claims={len(bad)}", repr(snapshot))
        self.assertNotIn("sample-", repr(snapshot))

    def test_valid_rows_become_sets_and_times_are_integers(self) -> None:
        snapshot = owuitables.build_snapshot(
            iter([("kb-example", "kb-owner", "123"), ("kb-example", "kb-owner", 123)]),
            [("kb-example", "file-example", "file-adder", 456)],
            [("file-example", "file-owner")],
            [("chat-example", "chat-owner")],
        )
        self.assertEqual(snapshot.knowledge_bases, {("kb-example", "kb-owner", 123)})
        self.assertEqual(snapshot.memberships, {("kb-example", "file-example", "file-adder", 456)})
        self.assertEqual(snapshot.files, {("file-example", "file-owner")})
        self.assertEqual(snapshot.chats, {("chat-example", "chat-owner")})
        self.assertEqual(snapshot.dropped_rows, dict.fromkeys(owuitables.TABLE_COLUMNS, 0))
        self.assertEqual(snapshot.dangling_memberships, 0)
        for rows in (snapshot.knowledge_bases, snapshot.memberships, snapshot.files, snapshot.chats):
            self.assertIsInstance(rows, frozenset)
            for row in rows:
                for value in row:
                    self.assertNotIn(str(value), repr(snapshot))

    def test_each_bad_row_is_dropped_by_its_table(self) -> None:
        rows = (
            ("sample-kb", "sample-owner", 17),
            ("sample-kb", "sample-file", "sample-adder", 18),
            ("sample-file", "sample-uploader"),
            ("sample-chat", "sample-account"),
        )
        baseline = owuitables.build_snapshot(*([row] for row in rows))
        bad_ids = (None, False, 19, b"bytes", "", "invented text", "bad\nid", "é", "x" * 129)
        bad_times = (None, True, 1.0, 1.5, "1.5", "1e2", "invented time", "", "1_2")
        for table_index, table in enumerate(owuitables.TABLE_COLUMNS):
            good = rows[table_index]
            bad: list[object] = [good[:-1], (*good, "extra field"), None, "x" * len(good)]
            for position, value in enumerate(good):
                replacements = bad_ids if isinstance(value, str) else bad_times
                bad.extend((*good[:position], wrong, *good[position + 1:]) for wrong in replacements)
            with self.subTest(table=table):
                supplied: list[list[object]] = [[row] for row in rows]
                supplied[table_index].extend(bad)
                snapshot = owuitables.build_snapshot(*supplied)
                self.assertEqual(snapshot.knowledge_bases, baseline.knowledge_bases)
                self.assertEqual(snapshot.memberships, baseline.memberships)
                self.assertEqual(snapshot.files, baseline.files)
                self.assertEqual(snapshot.chats, baseline.chats)
                expected = dict.fromkeys(owuitables.TABLE_COLUMNS, 0)
                expected[table] = len(bad)
                self.assertEqual(snapshot.dropped_rows, expected)
                self.assertEqual(snapshot.dangling_memberships, 0)
                self.assertNotIn("invented", repr(snapshot))

    def test_ids_follow_the_shared_grammar(self) -> None:
        for candidate in ("a", "Example_9-id", "x" * 128, "x" * 129, "with space", "a\n"):
            with self.subTest(candidate=candidate):
                snapshot = owuitables.build_snapshot([], [], [(candidate, "sample-owner")], [])
                accepted = owuifeedbackshapes.ID_SHAPE.fullmatch(candidate) is not None
                self.assertEqual(snapshot.files, {(candidate, "sample-owner")} if accepted else set())
                self.assertEqual(snapshot.dropped_rows["public.file"], int(not accepted))

    def test_dangling_memberships_are_kept_and_counted_once_each(self) -> None:
        memberships = [
            ("sample-kb", "sample-file", "sample-adder", 1),
            ("missing-kb", "sample-file", "sample-adder", 2),
            ("sample-kb", "missing-file", "sample-adder", 3),
            ("missing-kb", "missing-file", "sample-adder", 4),
        ]
        snapshot = owuitables.build_snapshot(
            [("sample-kb", "sample-owner", 0), ("missing-kb", None, 0)],
            [*memberships, memberships[-1]],
            [("sample-file", "sample-owner"), ("missing-file", None)], [],
        )
        self.assertEqual(snapshot.memberships, set(memberships))
        self.assertEqual(snapshot.dangling_memberships, 3)
        self.assertEqual(snapshot.dropped_rows["public.knowledge"], 1)
        self.assertEqual(snapshot.dropped_rows["public.file"], 1)
        self.assertIn("memberships=4", repr(snapshot))
        self.assertIn("dangling_memberships=3", repr(snapshot))
        self.assertNotIn("sample-", repr(snapshot))
        self.assertNotIn("missing-", repr(snapshot))

    def test_empty_snapshot_and_counts_are_immutable(self) -> None:
        snapshot = owuitables.build_snapshot([], [], [], [])
        self.assertEqual(snapshot.claims, frozenset())
        self.assertEqual(snapshot.dropped_claims, 0)
        self.assertEqual(snapshot.knowledge_bases, frozenset())
        self.assertEqual(snapshot.memberships, frozenset())
        self.assertEqual(snapshot.files, frozenset())
        self.assertEqual(snapshot.chats, frozenset())
        self.assertEqual(snapshot.dropped_rows, dict.fromkeys(owuitables.TABLE_COLUMNS, 0))
        self.assertEqual(snapshot.dangling_memberships, 0)
        with self.assertRaises(FrozenInstanceError):
            snapshot.dangling_memberships = 1  # type: ignore[misc]
        with self.assertRaises(TypeError):
            snapshot.dropped_rows[next(iter(owuitables.TABLE_COLUMNS))] = 1  # type: ignore[index]
