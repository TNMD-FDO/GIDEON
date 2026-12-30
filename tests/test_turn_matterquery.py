"""Matter query bodies require a non-empty, immutable tenant set."""

import ast
import inspect
import json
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
DOCS = ("cafefeed" * 8, "feedface" * 8)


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

    def test_restriction_follows_only_its_tenant_and_normalizes_documents(self) -> None:
        chat, kb = IDS[:2]
        first, second = DOCS
        tenants = matterquery.Tenants.of(IDS, restriction=(chat, (second, first, second)))
        self.assertEqual(tenants.restriction, (chat, DOCS))
        for single in tenants.singles():
            self.assertEqual(single.restriction, (chat, DOCS) if single.ids == (chat,) else None)
        self.assertTrue(tenants.permits(chat, first))
        self.assertFalse(tenants.permits(chat, "badc0ffe" * 8))
        self.assertTrue(tenants.permits(kb, "badc0ffe" * 8))
        self.assertFalse(tenants.permits("fixture-outside", first))
        with self.assertRaises(matterquery.TenantsRefused):
            matterquery._tenant_ids(tenants)

    def test_both_constructors_refuse_malformed_restrictions_without_echoing_values(self) -> None:
        chat = IDS[0]
        invalid: tuple[object, ...] = (
            (), (chat,), [chat, DOCS], ("fixture-outside", DOCS), (chat, ()), (chat, DOCS[0]),
            (chat, [DOCS[0]]), (chat, (None,)), (chat, (DOCS[0], DOCS[1].upper())),
            (chat, (DOCS[0][1:],)), (chat, (DOCS[0] + "a",)), (chat, ("z" * 64,)),
        )
        for value in invalid:
            restriction = cast(matterquery.Restriction, value)
            for constructor in (matterquery.Tenants, matterquery.Tenants.of):
                with self.subTest(), self.assertRaises(matterquery.TenantsRefused) as raised:
                    constructor(IDS, restriction=restriction)
                for secret in (chat, *DOCS, "fixture-outside"):
                    self.assertNotIn(secret, repr(raised.exception))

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
    def test_every_public_builder_uses_its_store_filter_and_never_reads_grants_directly(self) -> None:
        tree = ast.parse(inspect.getsource(matterquery))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name.startswith("_") or node.name == "point_id":
                continue
            expected = "_dense_filter" if node.name in ("dense_body", "seat_names_body") else "_lexical_filter"
            calls = [ast.unparse(call) for call in ast.walk(node) if isinstance(call, ast.Call)]
            self.assertIn(f"{expected}(tenants)", calls, node.name)
            for attribute in ast.walk(node):
                if isinstance(attribute, ast.Attribute):
                    self.assertNotIn(attribute.attr, ("ids", "restriction"), node.name)

    def test_document_filter_stays_paired_with_its_tenant_in_each_store(self) -> None:
        chat = IDS[0]
        whole = sorted(set(IDS) - {chat})
        dense: dict[str, object] = {"must": [
            {"key": "kb_id", "match": {"any": [chat]}},
            {"key": "doc_id", "match": {"any": list(DOCS)}},
        ]}
        lexical: list[dict[str, object]] = [{"terms": {"kb_id": [chat]}}, {"terms": {"doc_id": list(DOCS)}}]
        for ids in ((chat,), IDS):
            tenants = matterquery.Tenants.of(ids, restriction=(chat, DOCS))
            expected_dense = dense
            expected_lexical = lexical
            if ids == IDS:
                expected_dense = {"should": [{"key": "kb_id", "match": {"any": whole}}, dense]}
                expected_lexical = [{"bool": {
                    "should": [{"terms": {"kb_id": whole}}, {"bool": {"filter": lexical}}],
                    "minimum_should_match": 1,
                }}]
            self.assertEqual(matterquery.dense_body([0.1], 1, tenants=tenants)["filter"], expected_dense)
            self.assertEqual(matterquery.lexical_body("fixture", 1, tenants=tenants)["query"], {"bool": {
                "must": [{"match": {"text": "fixture"}}], "filter": expected_lexical,
            }})
            self.assertEqual(matterquery.passages_body(["fixture"], tenants=tenants)["query"], {"bool": {
                "filter": [*expected_lexical, {"terms": {"chunk_id": ["fixture"]}}],
            }})

    def test_copies_and_seat_names_limit_the_chat_documents_without_limiting_the_whole_matter(self) -> None:
        chat, matter = IDS[:2]
        tenants = matterquery.Tenants.of((chat, matter), restriction=(chat, DOCS))
        groups = {chat: {"chat-group": "shared"}, matter: {"whole-group": "shared"}}
        chunks = {kb: set(names.values()) for kb, names in groups.items()}
        copies = matterquery.copies_body(groups, tenants=tenants)
        self.assertEqual(copies["query"], {"bool": {
            "filter": [{"bool": {"should": [
                {"terms": {"kb_id": [matter]}},
                {"bool": {"filter": [{"terms": {"kb_id": [chat]}}, {"terms": {"doc_id": list(DOCS)}}]}},
            ], "minimum_should_match": 1}}],
            "should": [
                {"bool": {"filter": [{"term": {"kb_id": chat}}, {"terms": {"dupe_cluster": ["chat-group"]}}]}},
                {"bool": {"filter": [{"term": {"kb_id": matter}}, {"terms": {"dupe_cluster": ["whole-group"]}}]}},
            ], "minimum_should_match": 1,
        }})
        names = matterquery.seat_names_body(chunks, tenants=tenants)
        self.assertEqual(names["filter"], {
            "must": [
                {"should": [
                    {"key": "kb_id", "match": {"any": [matter]}},
                    {"must": [{"key": "kb_id", "match": {"any": [chat]}},
                              {"key": "doc_id", "match": {"any": list(DOCS)}}]},
                ]},
                {"has_id": sorted(binding.point_id("shared", kb) for kb in chunks)},
            ],
            "should": [
                {"must": [{"key": "kb_id", "match": {"value": kb}},
                          {"key": "chunk_id", "match": {"any": ["shared"]}}]}
                for kb in (chat, matter)
            ],
        })
        self.assertIn("doc_id", matterslayout.PAYLOAD_KEYS)
        self.assertEqual(names["with_payload"], ["kb_id", "chunk_id", "dupe_cluster", "doc_id"])
        for builder in (matterquery.copies_body, matterquery.seat_names_body):
            with self.subTest(builder=builder.__name__), self.assertRaises(matterquery.TenantsRefused):
                builder({"invented-foreign": {"group": "shared"}}, tenants=tenants)

    def assert_body(self, actual: dict[str, object], expected: dict[str, object]) -> None:
        self.assertEqual(actual, expected)
        self.assertEqual(json.dumps(actual).encode(), json.dumps(expected).encode())

    def test_point_ids_equal_the_bind_jobs(self) -> None:
        for chunk, kb in (("chunk-a", "fixture-a"), ("chunk-a", "session:fixture-b"), ("chunk-b", "fixture-a")):
            with self.subTest(chunk=chunk, kb=kb):
                self.assertEqual(matterquery.point_id(chunk, kb), binding.point_id(chunk, kb))

    def test_dense_seat_names_require_grants_and_pair_each_tenant_with_its_chunks(self) -> None:
        signature = inspect.signature(matterquery.seat_names_body)
        parameter = signature.parameters["tenants"]
        self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(parameter.default, inspect.Parameter.empty)
        tenants = matterquery.Tenants.of(IDS)
        first, second, _empty = tenants.ids
        chunks = {first: {"shared", "alpha"}, second: {"shared"}}
        with self.assertRaises(TypeError):
            signature.bind(chunks)
        with self.assertRaises(matterquery.TenantsRefused):
            matterquery.seat_names_body(chunks, tenants=cast(matterquery.Tenants, IDS))
        refused: tuple[dict[str, set[str]], ...] = (
            {}, {first: {"alpha"}, second: set()}, {"invented-foreign": {"alpha"}},
        )
        for invalid in refused:
            with self.subTest(chunks=invalid), self.assertRaises(matterquery.TenantsRefused):
                matterquery.seat_names_body(invalid, tenants=tenants)
        fields = ["kb_id", "chunk_id", "dupe_cluster"]
        self.assertLessEqual(set(fields), set(matterslayout.PAYLOAD_KEYS))
        self.assert_body(matterquery.seat_names_body(chunks, tenants=tenants), {
            "filter": {
                "must": [{"key": "kb_id", "match": {"any": list(tenants.ids)}}, {"has_id": sorted(
                    binding.point_id(chunk, kb) for kb, names in chunks.items() for chunk in names
                )}],
                "should": [
                    {"must": [{"key": "kb_id", "match": {"value": first}},
                              {"key": "chunk_id", "match": {"any": ["alpha", "shared"]}}]},
                    {"must": [{"key": "kb_id", "match": {"value": second}},
                              {"key": "chunk_id", "match": {"any": ["shared"]}}]},
                ],
            },
            "limit": sum(map(len, chunks.values())),
            "with_payload": fields,
            "with_vector": False,
        })

    def test_copies_require_grants_and_pair_each_name_with_its_own_tenant(self) -> None:
        signature = inspect.signature(matterquery.copies_body)
        parameter = signature.parameters["tenants"]
        self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(parameter.default, inspect.Parameter.empty)
        tenants = matterquery.Tenants.of(IDS)
        first, second, _empty = tenants.ids
        groups = {first: {"group-a": "shared", "solo-a": "alpha"}, second: {"group-b": "shared"}}
        with self.assertRaises(TypeError):
            signature.bind(groups)
        with self.assertRaises(matterquery.TenantsRefused):
            matterquery.copies_body(groups, tenants=cast(matterquery.Tenants, IDS))
        refused: tuple[dict[str, dict[str, str]], ...] = ({}, {first: {}}, {"invented-foreign": {"group-a": "shared"}})
        for invalid in refused:
            with self.subTest(groups=invalid), self.assertRaises(matterquery.TenantsRefused):
                matterquery.copies_body(invalid, tenants=tenants)
        fields = ["kb_id", "dupe_cluster", "chunk_id", "doc_id"]
        self.assertLessEqual(set(fields), set(matterslayout.LEXICAL_FIELDS))
        self.assert_body(matterquery.copies_body(groups, tenants=tenants), {
            "size": 0,
            "query": {"bool": {
                "filter": [{"terms": {"kb_id": list(tenants.ids)}}],
                "should": [
                    {"bool": {"filter": [{"term": {"kb_id": first}}, {"terms": {"dupe_cluster": ["group-a", "solo-a"]}}]}},
                    {"bool": {"filter": [{"term": {"kb_id": second}}, {"terms": {"dupe_cluster": ["group-b"]}}]}},
                ], "minimum_should_match": 1,
            }},
            "aggs": {"by_kb": {
                "terms": {"field": "kb_id", "size": len(groups)},
                "aggs": {"clusters": {
                    "terms": {"field": "dupe_cluster", "size": len(groups[first])},
                    "aggs": {
                        "seats": {"terms": {"field": "chunk_id", "include": ["alpha", "shared"], "size": 2}},
                        "members": {"top_hits": {
                            "size": matterquery.COPY_LIMIT + 1, "sort": [{"chunk_id": "asc"}], "_source": fields,
                        }},
                    },
                }},
            }},
        })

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
        self.assert_body(matterquery.passages_body([*chunks, chunks[0]], tenants=tenants), {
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

    def test_carry_read_requires_tenants_and_adds_cluster_and_boilerplate(self) -> None:
        signature = inspect.signature(matterquery.carry_body)
        self.assertEqual(tuple(signature.parameters), ("chunk_ids", "tenants"))
        parameter = signature.parameters["tenants"]
        self.assertIs(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(parameter.default, inspect.Parameter.empty)
        tenants = matterquery.Tenants.of(IDS)
        chunks = ["fixture-b", "fixture-a"]
        fields = ["text", "section_type", "doc_id", "token_count", "chunk_id", "kb_id", "dupe_cluster", "boilerplate"]
        self.assertLessEqual(set(fields), set(matterslayout.LEXICAL_FIELDS))
        self.assertEqual(matterquery.carry_body([*chunks, chunks[0]], tenants=tenants), {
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
                matterquery.carry_body(empty, tenants=tenants)
        with self.assertRaises(matterquery.TenantsRefused):
            matterquery.carry_body(chunks, tenants=cast(matterquery.Tenants, IDS))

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
        self.assert_body(matterquery.dense_body(vector, limit, tenants=tenants), {
            "query": list(vector), "limit": limit,
            "with_payload": fields, "with_vector": False,
            "filter": {"must": [{"key": "kb_id", "match": {"any": ids}}]},
        })
        self.assert_body(matterquery.lexical_body(message, limit, tenants=tenants), {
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
