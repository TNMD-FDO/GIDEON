"""Matter query bodies require a non-empty, immutable tenant set."""

import ast
import inspect
import re
import sys
import unittest
from collections.abc import Iterable, Sequence
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import cast

from test_host_import_boundary import absolute_targets

from gideon.host.index import matterslayout
from gideon.host.render import worker
from gideon.turn import matterquery
from gideon.worker import binding

ROOT = Path(__file__).resolve().parents[1]
IDS = ("session:fictitious-chat", "Fictitious-KB", "fictitious_kb-2", "Fictitious-KB")


class TenantValue(unittest.TestCase):
    def test_iterables_produce_a_sorted_unique_immutable_tuple(self) -> None:
        expected = tuple(sorted(set(IDS)))
        for ids in (IDS, list(IDS), set(IDS), iter(IDS)):
            with self.subTest(ids=ids):
                tenants = matterquery.Tenants.of(ids)
                self.assertEqual(tenants.ids, expected)
                self.assertIsInstance(tenants.ids, tuple)
                self.assertEqual(tenants, matterquery.Tenants.of(reversed(IDS)))
        self.assertEqual(matterquery.Tenants(IDS).ids, expected)
        tenants = matterquery.Tenants.of(IDS)
        with self.assertRaises(FrozenInstanceError):
            tenants.ids = ()  # type: ignore[misc]

    def test_invalid_iterables_refuse_without_echoing_an_id(self) -> None:
        invalid: tuple[object, ...] = (
            None, (), [], set(), iter(()), "fictitious-kb", b"fictitious-kb", 17,
            (None,), (17,), ("fictitious-kb", False), ("",), ("session:",),
            ("FICTITIOUS PRIVATE TENANT",), ("session:session:fictitious-chat",),
            ("fictitious.kb",), ("fictitious/kb",), ("fictitious-kb\n",),
            ("fictitious-é",), ("x" * 129,), ("session:" + "x" * 129,),
        )
        for ids in invalid:
            with self.subTest(ids=ids), self.assertRaises(matterquery.TenantsRefused) as raised:
                matterquery.Tenants.of(cast(Iterable[str], ids))
            self.assertEqual(str(raised.exception), "A non-empty set of well-formed tenant ids is required.")
            self.assertIsInstance(raised.exception, ValueError)
        for identifier in ("x" * 128, "session:" + "x" * 128, "A", "-", "_"):
            with self.subTest(identifier=identifier):
                self.assertEqual(matterquery.Tenants.of((identifier,)).ids, (identifier,))

    def test_direct_construction_cannot_bypass_validation(self) -> None:
        invalid: tuple[object, ...] = (None, (), "fictitious-kb", ["fictitious-kb"], (None,),
                                      ("fictitious-kb", 17), ("FICTITIOUS PRIVATE TENANT",))
        for ids in invalid:
            with self.subTest(ids=ids), self.assertRaises(matterquery.TenantsRefused):
                matterquery.Tenants(cast(tuple[str, ...], ids))

    def test_iterable_failure_becomes_a_content_free_refusal(self) -> None:
        def broken() -> Iterable[str]:
            yield "fictitious-kb"
            raise ValueError("FICTITIOUS_PRIVATE_ITERATOR_ERROR")

        with self.assertRaises(matterquery.TenantsRefused) as raised:
            matterquery.Tenants.of(broken())
        self.assertNotIn("FICTITIOUS_PRIVATE_ITERATOR_ERROR", str(raised.exception))

    def test_tenant_grammar_matches_the_worker_host_and_migration(self) -> None:
        self.assertEqual(matterquery.TENANT_PATTERN, binding.TENANT_PATTERN)
        self.assertEqual(matterquery.TENANT_PATTERN, worker.TENANT_PATTERN)
        sql = (ROOT / "migrations" / f"{worker.BINDING_MIGRATION_STEM}.sql").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?:kb_id ~|p_kb_id !~) '([^']+)'", sql), [f"^{matterquery.TENANT_PATTERN}$"] * 3)


    def test_single_tenant_filters_follow_unique_id_order(self) -> None:
        tenants = matterquery.Tenants.of(IDS)
        self.assertEqual([single.ids for single in tenants.singles()], [(kb,) for kb in sorted(set(IDS))])

    def test_only_the_floor_builds_tenants_from_grants_in_the_package(self) -> None:
        package = ROOT / "gideon"
        factories = []
        for path in package.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                target = ast.unparse(node.func).split(".")
                if target[-2:] == ["Tenants", "of"]:
                    factories.append(path)
                if target[-1] == "Tenants":
                    self.assertEqual(path, package / "turn/matterquery.py", node.lineno)
        self.assertEqual(factories, [package / "turn/caller.py"])


class QueryBuilders(unittest.TestCase):
    def test_passage_read_requires_tenants_and_collapses_shared_chunks(self) -> None:
        signature = inspect.signature(matterquery.passages_body)
        self.assertEqual(tuple(signature.parameters), ("chunk_ids", "tenants"))
        parameter = signature.parameters["tenants"]
        self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(parameter.default, inspect.Parameter.empty)
        tenants = matterquery.Tenants.of(IDS)
        chunks = ["fixture-b", "fixture-a"]
        fields = ["text", "section_type", "doc_id", "token_count", "chunk_id", "kb_id"]
        self.assertLessEqual(set(fields), set(matterslayout.LEXICAL_FIELDS))
        self.assertEqual(matterquery.passages_body([*chunks, chunks[0]], tenants=tenants), {
            "query": {"bool": {"filter": [
                {"terms": {"kb_id": sorted(set(IDS))}},
                {"terms": {"chunk_id": chunks}},
            ]}},
            "collapse": {"field": "chunk_id"},
            "size": len(chunks),
            "_source": fields,
        })
        empty: Sequence[str]
        for empty in ((), "fixture-a"):
            with self.subTest(chunk_ids=empty), self.assertRaises(ValueError):
                matterquery.passages_body(empty, tenants=tenants)
        with self.assertRaises(matterquery.TenantsRefused):
            matterquery.passages_body(chunks, tenants=cast(matterquery.Tenants, IDS))

    def test_tenants_is_required_keyword_only_and_only_filter_parameter(self) -> None:
        for builder, argument in ((matterquery.dense_body, "vector"), (matterquery.lexical_body, "message")):
            with self.subTest(builder=builder.__name__):
                signature = inspect.signature(builder)
                self.assertEqual(tuple(signature.parameters), (argument, "limit", "tenants"))
                parameter = signature.parameters["tenants"]
                self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
                self.assertIs(parameter.default, inspect.Parameter.empty)
                with self.assertRaises(TypeError):
                    signature.bind(object(), 7)
                with self.assertRaises(TypeError):
                    signature.bind(object(), 7, matterquery.Tenants.of(IDS))

    def test_exact_dense_and_lexical_filters_and_fields(self) -> None:
        tenants = matterquery.Tenants.of(IDS)
        ids = sorted(set(IDS))
        vector, limit, message = (0.1, 0.2, 0.3), 7, "Fictitious matter query"
        fields = ["chunk_id", "doc_id", "kb_id", "dupe_cluster", "boilerplate", "section_type"]
        self.assertEqual(matterquery.dense_body(vector, limit, tenants=tenants), {
            "query": list(vector), "limit": limit,
            "with_payload": fields, "with_vector": False,
            "filter": {"must": [{"key": "kb_id", "match": {"any": ids}}]},
        })
        self.assertEqual(matterquery.lexical_body(message, limit, tenants=tenants), {
            "query": {"bool": {
                "must": [{"match": {"text": message}}],
                "filter": [{"terms": {"kb_id": ids}}],
            }},
            "size": limit, "_source": fields,
        })
        self.assertLessEqual(set(fields), set(matterslayout.PAYLOAD_KEYS))
        self.assertLessEqual(set(fields), set(matterslayout.LEXICAL_FIELDS))

    def test_one_tenant_still_requires_the_filter(self) -> None:
        identifier = IDS[0]
        tenants = matterquery.Tenants.of([identifier])
        dense = matterquery.dense_body([0.1], 1, tenants=tenants)
        lexical = matterquery.lexical_body("Fictitious query", 1, tenants=tenants)
        self.assertEqual(dense["filter"], {"must": [{"key": "kb_id", "match": {"any": [identifier]}}]})
        self.assertEqual(lexical["query"], {"bool": {
            "must": [{"match": {"text": "Fictitious query"}}], "filter": [{"terms": {"kb_id": [identifier]}}],
        }})

    def test_both_builders_refuse_a_non_tenants_argument(self) -> None:
        invalid: tuple[object, ...] = (None, IDS, [], "FICTITIOUS PRIVATE TENANT", 17, {"ids": IDS})
        for value in invalid:
            with self.subTest(value=value):
                for builder, argument in ((matterquery.dense_body, [0.1]), (matterquery.lexical_body, "Fictitious query")):
                    with self.subTest(builder=builder.__name__), self.assertRaises(matterquery.TenantsRefused) as raised:
                        builder(argument, 7, tenants=cast(matterquery.Tenants, value))  # type: ignore[arg-type]
                    self.assertNotIn("FICTITIOUS PRIVATE TENANT", str(raised.exception))

    def test_module_imports_the_standard_library_alone(self) -> None:
        path = Path(matterquery.__file__).resolve()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for target in absolute_targets(node, path):
                    self.assertIn(target.partition(".")[0], sys.stdlib_module_names, target)
