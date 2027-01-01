"""Research requests, checked retrieval and full-turn replies, and the eval-only probe."""

import ast
import json
import subprocess
import unittest
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import fields, replace
from http import HTTPStatus
from itertools import product
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import urlsplit

from test_evaluation_baselines import assert_import_boundary
from test_turn_endpoint import replay_recorded_turns
from test_turn_events import MALFORMED_CLOSING_PARTS
from test_turn_finalset import documents, entry, found_pins
from test_turn_frozen import frozen_evidence_fixture
from test_turn_states import sample_failure
from test_turns_door import FakeHost

from gideon.evaluation import baselines, research_door
from gideon.evaluation.turns import door, doorclient
from gideon.host import report, stack
from gideon.host.render.api import (
    API_CHAT_HEADER,
    API_SECRET_NAME,
    API_SERVICE_NAME,
    API_SOURCE_HEADER,
    api_base_url,
)
from gideon.host.render.owui import EVAL_IDENTITY
from gideon.turn import events, frozen, notice, plan, research
from gideon.turn.carry import Thread, provenance_entry
from gideon.turn.config import (
    RETRIEVAL_CONFIG,
    OverrideRefusal,
    config_hash,
    effective_config,
)
from gideon.turn.finalset import SUPPORT_LEVELS, FinalSet, choose, support_level
from gideon.turn.history import HistoryCounts
from gideon.turn.provenance import frozen_reply_body
from gideon.turn.states import State, TurnFailure

FIXTURES = Path(__file__).with_name("fixtures") / "eval" / "turn-pool"
RENDERED = Path("/fictitious/research-rendered")
MESSAGE = "Fictitious confidential message for a retrieval turn"
PASSAGE_DOC_ID = "f" * 64


def turn_pool_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def turn_pool_reply(overrides: Mapping[str, object] | None = None, *, reranker: bool = True) -> dict[str, Any]:
    """Use the recorded ranking in a reply for the current retrieval config."""

    recorded = turn_pool_fixture("reply.json")
    config = effective_config(overrides, reranker=reranker)
    assert not isinstance(config, OverrideRefusal)
    pool = [
        {
            "controlling_rank": None, **entry, "rank": entry["pool_rank"],
            "stage2_score": None, "pinned": False, "object": None,
        }
        for entry in recorded["pool"]
    ]
    return {
        **recorded,
        "retrieval_config_hash": config_hash(config),
        "support_level": "ok",
        "pool": pool,
        "final_set": [
            {"number": number, "chunk_id": entry["chunk_id"], "pool_rank": entry["pool_rank"]}
            for number, entry in enumerate(pool[:config["final_k"]], start=1)
        ],
        "provenance": {
            **recorded["provenance"],
            "route": None,
            "rerank": {"depth": config["stage2_depth"]},
            "support": {"floor": config["abstention.floor"], "dropped": 0},
        },
    }


def expected_leg_chunk_ids(fixture: dict[str, Any]) -> dict[str, tuple[tuple[int, str], ...]]:
    return {
        leg: tuple(sorted(
            (entry["leg_ranks"][leg], entry["chunk_id"])
            for entry in fixture["pool"] if leg in entry["leg_ranks"]
        ))
        for leg in fixture["provenance"]["legs"] if leg not in ("controlling", "objects")
    }


def amendment_pool_reply(*, appended: bool) -> dict[str, Any]:
    """Use recorded coordinates for a held or appended amendment seat."""

    reply = turn_pool_reply({"amendment_search": "on", "pool_cap": 2 if appended else 3})
    first, second, change = sorted(reply["pool"], key=lambda entry: entry["pool_rank"])[:3]
    if appended:
        change = {**change, "leg_ranks": {}, "controlling_rank": None, "reserved": "amendment", "stage2_score": 0.9}
    reply["pool"] = [first, second, change]
    reply["final_set"] = [
        {"number": number, "chunk_id": entry["chunk_id"], "pool_rank": entry["pool_rank"], "seat": seat}
        for number, (entry, seat) in enumerate(((change, "amendment"), (first, "score")), start=1)
    ]
    reply["support_level"] = "thin"
    reply["provenance"]["amendment_search"] = {"ran": True, "appended": int(appended), "own_hits": 1}
    return reply


def envelope(body: object, status: HTTPStatus) -> subprocess.CompletedProcess[str]:
    records = (
        {"kind": "head", "status": status, "media_type": "application/json"},
        {"kind": "body", "text": body if isinstance(body, str) else json.dumps(body)},
        {"kind": "elapsed", "seconds": 0.1},
    )
    return subprocess.CompletedProcess(("fixture",), 0, "\n".join(map(json.dumps, records)), "")


class ResearchDoor(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()

    def send(self, body: object, status: HTTPStatus = HTTPStatus.OK) -> research_door.Reply | research_door.Failure:
        with patch.object(self.host, "run", return_value=envelope(body, status)) as run:
            result = research_door.send(self.host, RENDERED, MESSAGE)
        run.assert_called_once()
        return result

    def assert_invalid_reply(self, body: object) -> None:
        failure = self.send(body)
        self.assertEqual(failure, research_door.Failure("turn-reply-invalid"))
        self.assertNotIn(MESSAGE, repr(failure))

    def test_send_uses_the_eval_identity_and_includes_only_supplied_options(self) -> None:
        options: tuple[Mapping[str, object] | None, ...] = (None, {}, baselines.BASELINES["off"])
        name = turn_pool_fixture("reply.json")["generation"]["gen_id"]
        for message_id, overrides, generation, chat_id in product(
            (None, "fictitious-retrieve-message-id"), options, (None, name), (None, "fictitious-retrieve-chat-id"),
        ):
            fixture = turn_pool_reply(overrides)
            with (
                self.subTest(message_id=message_id, overrides=overrides, generation=generation, chat_id=chat_id),
                patch.object(self.host, "run", return_value=envelope(fixture, HTTPStatus.OK)) as run,
            ):
                result = research_door.send(
                    self.host, RENDERED, MESSAGE, overrides, message_id=message_id, generation=generation, chat_id=chat_id,
                )
                run.assert_called_once()
                argv = run.call_args.args[0]
                target = urlsplit(argv[-2])
                api = urlsplit(api_base_url())
                self.assertEqual((target.hostname, target.port, target.path), (
                    API_SERVICE_NAME, api.port, research_door.TURN_PATH,
                ))
                self.assertIsNotNone(api.port)
                self.assertEqual(float(argv[-1]), research_door.TURN_TIMEOUT_SECONDS)
                request = run.call_args.kwargs["input"]
                headers = door.identity_headers()
                self.assertEqual(headers[API_SOURCE_HEADER], EVAL_IDENTITY.email)
                if chat_id is not None:
                    headers[API_CHAT_HEADER] = chat_id
                expected: dict[str, object] = {"message": MESSAGE, "stop_after": fixture["stage"]}
                if message_id is not None:
                    expected["message_id"] = message_id
                if overrides:
                    expected["overrides"] = dict(overrides)
                if generation is not None:
                    expected["generation"] = generation
                self.assertEqual(request, json.dumps({"headers": headers, "body": expected}))
                self.assertNotIn(MESSAGE, repr(argv))
                self.assertNotIn(MESSAGE, repr(result))
                self.assertIsInstance(result, research_door.Reply)

    def test_reply_reads_the_recorded_pool_in_both_orders_and_the_numbered_final_set(self) -> None:
        fixture = turn_pool_reply()
        fused = sorted(fixture["pool"], key=lambda entry: entry["pool_rank"])
        ranked = [
            {**entry, "rank": rank} for rank, entry in enumerate(reversed(fused), start=1)
        ]
        first, second, *rest = fixture["final_set"]
        fixture["final_set"] = [{**second, "number": 1}, {**first, "number": 2}, *rest]
        expected = research_door.Reply(
            generation_id=fixture["generation"]["gen_id"],
            lockfiles=tuple(fixture["generation"]["lockfiles"]),
            config_hash=fixture["retrieval_config_hash"],
            chunk_ids=tuple(entry["chunk_id"] for entry in ranked),
            latency_ms=fixture["timings_ms"]["total"],
            support_level=fixture["support_level"],
            exemption=None,
            fused_chunk_ids=tuple(entry["chunk_id"] for entry in fused),
            floor_dropped_chunk_ids=frozenset(),
            final_set_chunk_ids=tuple(entry["chunk_id"] for entry in fixture["final_set"]),
            stage2_depth=fixture["provenance"]["rerank"]["depth"],
            scope_courts=None,
            scope_out_of_corpus=(),
            leg_chunk_ids=expected_leg_chunk_ids(fixture),
            controlling_chunk_ids=(),
            route=fixture["provenance"]["route"],
        )
        reply = self.send({**fixture, "pool": ranked[1:] + ranked[:1]})
        self.assertEqual(reply, expected)
        assert isinstance(reply, research_door.Reply)
        self.assertIsInstance(reply.leg_chunk_ids, MappingProxyType)

    def test_amendment_seat_is_read_at_its_first_pool_or_appended_rank(self) -> None:
        for appended in (False, True):
            with self.subTest(appended=appended):
                fixture = amendment_pool_reply(appended=appended)
                reply = self.send(fixture)
                self.assertIsInstance(reply, research_door.Reply)
                assert isinstance(reply, research_door.Reply)
                self.assertEqual(reply.fused_chunk_ids, tuple(entry["chunk_id"] for entry in fixture["pool"]))
                self.assertEqual(reply.final_set_chunk_ids, tuple(hit["chunk_id"] for hit in fixture["final_set"]))
                self.assertEqual(reply.leg_chunk_ids, expected_leg_chunk_ids(fixture))

    def test_retrieval_reads_every_plan_intent_and_explicit_null(self) -> None:
        fixture = turn_pool_reply()
        for route in (*plan.PLAN_INTENTS, None):
            with self.subTest(route=route):
                fixture["provenance"]["route"] = route
                reply = self.send(fixture)
                assert isinstance(reply, research_door.Reply)
                self.assertEqual(reply.route, route)

    def test_retrieval_refuses_a_missing_or_invalid_route(self) -> None:
        fixture = turn_pool_reply()
        del fixture["provenance"]["route"]
        self.assert_invalid_reply(fixture)
        invalid_routes: tuple[object, ...] = (MESSAGE, 1, False, [], {})
        for route in invalid_routes:
            with self.subTest(route=route):
                fixture["provenance"]["route"] = route
                self.assert_invalid_reply(fixture)

    def test_existence_exemption_requires_the_existence_route(self) -> None:
        fixture = {**turn_pool_reply(), "support_level": "none", "final_set": []}
        fixture["provenance"]["support"]["exemption"] = "existence"
        fixture["provenance"]["route"] = "existence"
        reply = self.send(fixture)
        assert isinstance(reply, research_door.Reply)
        self.assertEqual((reply.route, reply.exemption), ("existence", "existence"))
        for route in (*plan.PLAN_INTENTS, None):
            if route != "existence":
                with self.subTest(route=route):
                    fixture["provenance"]["route"] = route
                    self.assert_invalid_reply(fixture)

    def test_reply_keeps_message_legs_beside_numbered_legs(self) -> None:
        fixture = turn_pool_reply({"query_plan": "on", "query_plan.message_legs": "on"})
        legs = fixture["provenance"]["legs"]
        for index in range(1, plan.PLAN_MAX_SUB_QUERIES + 1):
            for kind in ("dense", "lexical"):
                name = f"{kind}_{index}"
                legs[name] = {"returned": 1}
                fixture["pool"][index]["leg_ranks"][name] = 1

        reply = self.send(fixture)

        assert isinstance(reply, research_door.Reply)
        self.assertEqual(reply.leg_chunk_ids, expected_leg_chunk_ids(fixture))

    def test_reply_keeps_stated_rank_gaps_and_legs_with_no_survivors(self) -> None:
        fixture = turn_pool_reply()
        first, second = fixture["pool"][:2]
        dense = "dense_1"
        lexical = f"lexical_{plan.PLAN_MAX_SUB_QUERIES}"
        fixture["provenance"]["legs"] = {
            dense: {"returned": 3}, lexical: {"returned": 1},
            "controlling": {"returned": 2}, "objects": {"returned": 0},
        }
        fixture["pool"] = [
            {**first, "leg_ranks": {dense: 3}, "controlling_rank": 2},
            {**second, "leg_ranks": {dense: 1}, "controlling_rank": 1},
        ]
        fixture["final_set"] = fixture["final_set"][:2]

        reply = self.send(fixture)

        assert isinstance(reply, research_door.Reply)
        self.assertEqual(reply.leg_chunk_ids, {dense: ((1, second["chunk_id"]), (3, first["chunk_id"])), lexical: ()})
        self.assertEqual(reply.controlling_chunk_ids, ((1, second["chunk_id"]), (2, first["chunk_id"])))

    def test_allows_an_empty_pool(self) -> None:
        fixture = turn_pool_reply()
        reply = self.send({**fixture, "pool": [], "final_set": [], "support_level": "none"})
        assert isinstance(reply, research_door.Reply)
        self.assertEqual(reply.chunk_ids, ())
        self.assertEqual(reply.fused_chunk_ids, ())
        self.assertEqual(reply.final_set_chunk_ids, ())
        self.assertEqual(reply.leg_chunk_ids, dict.fromkeys(fixture["provenance"]["legs"], ()))
        self.assertEqual(reply.controlling_chunk_ids, ())

    def test_retrieval_reply_requires_a_support_level_from_the_shared_vocabulary(self) -> None:
        fixture = turn_pool_reply()
        for level in SUPPORT_LEVELS:
            with self.subTest(level=level):
                final_set = [] if level == "none" else fixture["final_set"]
                reply = self.send({**fixture, "support_level": level, "final_set": final_set})
                assert isinstance(reply, research_door.Reply)
                self.assertEqual(reply.support_level, level)

        fixture.pop("support_level")
        expected = research_door.Failure("turn-reply-invalid")
        self.assertEqual(self.send(fixture), expected)
        invalid_levels: tuple[object, ...] = (None, False, 3, [], {}, MESSAGE, "THIN")
        for invalid in invalid_levels:
            with self.subTest(level=invalid):
                self.assertEqual(self.send({**fixture, "support_level": invalid}), expected)

    def test_success_rejects_invalid_stage_generation_hash_pool_and_latency(self) -> None:
        fixture = turn_pool_reply()
        first, second, *tail = fixture["pool"]
        generation = fixture["generation"]
        cases: dict[str, dict[str, object]] = {
            "stage": {"stage": "generate"},
            "generation id": {"generation": {**generation, "gen_id": MESSAGE}},
            "no lockfiles": {"generation": {**generation, "lockfiles": []}},
            "bad lockfile": {"generation": {**generation, "lockfiles": [MESSAGE]}},
            "hash": {"retrieval_config_hash": MESSAGE},
            "pool shape": {"pool": {}},
            "pool entry shape": {"pool": [MESSAGE]},
            "chunk id": {"pool": [{**first, "chunk_id": MESSAGE}, second, *tail]},
            "duplicate chunk": {"pool": [first, {**second, "chunk_id": first["chunk_id"]}, *tail]},
            "missing total": {"timings_ms": {}},
            "boolean total": {"timings_ms": {"total": True}},
            "negative total": {"timings_ms": {"total": -1}},
            "infinite total": {"timings_ms": {"total": float("inf")}},
        }
        for key in ("rank", "pool_rank"):
            cases[f"missing {key}"] = {"pool": [{name: value for name, value in first.items() if name != key}, second, *tail]}
            for value in (None, "1", True, 1.0, 0, len(fixture["pool"]) + 1, second[key]):
                cases[f"invalid {key} {value!r}"] = {"pool": [{**first, key: value}, second, *tail]}
        for name, changed in cases.items():
            with self.subTest(name=name):
                failure = self.send({**fixture, **changed})
                self.assertEqual(failure, research_door.Failure("turn-reply-invalid"))
                self.assertNotIn(MESSAGE, repr(failure))
        self.assertEqual(self.send(MESSAGE), research_door.Failure("turn-reply-invalid"))

    def test_pool_requires_valid_scores_and_pin_flags(self) -> None:
        fixture = turn_pool_reply()
        first, *rest = fixture["pool"]
        for key, invalid in (
            ("stage2_score", (MESSAGE, True, -0.1, 1.1, float("nan"), float("inf"))),
            ("pinned", (None, MESSAGE, 0, 1)),
        ):
            with self.subTest(missing=key):
                entry = {name: value for name, value in first.items() if name != key}
                self.assert_invalid_reply({**fixture, "pool": [entry, *rest]})
            for value in invalid:
                with self.subTest(key=key, value=value):
                    self.assert_invalid_reply({**fixture, "pool": [{**first, key: value}, *rest]})

    def test_pool_requires_unique_positive_leg_and_controlling_ranks(self) -> None:
        fixture = turn_pool_reply()
        first, second, *rest = fixture["pool"]
        leg, first_rank = next(iter(first["leg_ranks"].items()))
        cases: tuple[tuple[str, tuple[object, ...]], ...] = (
            ("leg_ranks", (None, [], {"dense_1": 1}, *({leg: rank} for rank in ("1", True, 1.0, 0, -1)))),
            ("controlling_rank", ("1", True, 1.0, 0, -1)),
        )
        for key, invalid in cases:
            with self.subTest(missing=key):
                entry = {name: value for name, value in first.items() if name != key}
                self.assert_invalid_reply({**fixture, "pool": [entry, second, *rest]})
            for value in invalid:
                with self.subTest(key=key, value=value):
                    self.assert_invalid_reply({**fixture, "pool": [{**first, key: value}, second, *rest]})
        duplicate_leg_rank = {**second, "leg_ranks": {**second["leg_ranks"], leg: first_rank}}
        self.assert_invalid_reply({**fixture, "pool": [first, duplicate_leg_rank, *rest]})
        self.assert_invalid_reply({
            **fixture, "pool": [{**first, "controlling_rank": 1}, {**second, "controlling_rank": 1}, *rest],
        })

    def test_provenance_requires_named_leg_counts_that_cover_the_surviving_entries(self) -> None:
        fixture = turn_pool_reply()
        provenance = fixture["provenance"]
        legs = provenance["legs"]
        dense_survivors = sum("dense" in entry["leg_ranks"] for entry in fixture["pool"])
        self.assert_invalid_reply({
            **fixture, "provenance": {name: value for name, value in provenance.items() if name != "legs"},
        })
        cases: tuple[object, ...] = (
            [], {**legs, "dense": []}, {**legs, "dense": {}},
            {**legs, "dense": {"returned": dense_survivors - 1}},
            {**legs, "dense_0": {"returned": 0}},
            {**legs, f"lexical_{plan.PLAN_MAX_SUB_QUERIES + 1}": {"returned": 0}},
            {**legs, "controlling": {"returned": -1}},
            {**legs, "objects": None},
            *({**legs, "dense": {"returned": count}} for count in (None, "1", True, 1.0, -1)),
        )
        for changed in cases:
            with self.subTest(legs=changed):
                self.assert_invalid_reply({**fixture, "provenance": {**provenance, "legs": changed}})

    def test_provenance_requires_valid_depth_floor_and_floor_drop_count(self) -> None:
        fixture = turn_pool_reply()
        provenance = fixture["provenance"]
        self.assert_invalid_reply({**fixture, "provenance": None})
        for section in ("rerank", "support"):
            with self.subTest(section=section):
                self.assert_invalid_reply({**fixture, "provenance": {**provenance, section: []}})
        for section, key, invalid in (
            ("rerank", "depth", (None, "1", True, 1.0, 0, -1)),
            ("support", "floor", (None, "0", False, -0.1, 1.1, float("nan"), float("inf"))),
            ("support", "dropped", (None, "0", False, 0.0, -1)),
        ):
            with self.subTest(missing=key):
                missing = {name: value for name, value in provenance[section].items() if name != key}
                self.assert_invalid_reply({**fixture, "provenance": {**provenance, section: missing}})
            for value in invalid:
                with self.subTest(key=key, value=value):
                    changed = {**provenance[section], key: value}
                    self.assert_invalid_reply({**fixture, "provenance": {**provenance, section: changed}})

    def test_effective_depth_and_floor_identify_only_scored_unpinned_drops(self) -> None:
        depth, floor = 9, 0.75
        fixture = turn_pool_reply({"stage2_depth": depth, "abstention.floor": floor})
        pin, at_floor, below_floor, above_floor, *tail = fixture["pool"]
        fixture["pool"] = [
            {**pin, "stage2_score": 0, "pinned": True},
            {**at_floor, "stage2_score": floor},
            {**below_floor, "stage2_score": floor / 2},
            {**above_floor, "stage2_score": 1},
            *tail,
        ]
        first_hit, second_hit, _, fourth_hit, *_ = fixture["final_set"]
        fixture["final_set"] = [first_hit, second_hit, {**fourth_hit, "number": 3}]
        fixture["provenance"]["support"]["dropped"] = 1
        reply = self.send(fixture)
        assert isinstance(reply, research_door.Reply)
        self.assertEqual(reply.stage2_depth, depth)
        self.assertEqual(reply.floor_dropped_chunk_ids, frozenset({below_floor["chunk_id"]}))

        fixture["provenance"]["support"]["dropped"] = 0
        self.assert_invalid_reply(fixture)
        fixture["provenance"]["support"]["floor"] = floor / 2
        reply = self.send(fixture)
        assert isinstance(reply, research_door.Reply)
        self.assertEqual(reply.floor_dropped_chunk_ids, frozenset())

    def test_a_pool_pin_past_its_share_does_not_count_as_a_floor_drop(self) -> None:
        overrides = {"final_reserved_exact_object": 1, "abstention.floor": 0.5}
        config = effective_config(overrides, reranker=True)
        assert not isinstance(config, OverrideRefusal)
        fixture = turn_pool_reply(overrides)
        first, second, third = sorted(fixture["pool"], key=lambda hit: hit["pool_rank"])[:3]
        floor = config["abstention.floor"]
        seated = entry(first["chunk_id"], first["pool_rank"], floor, pinned=True)
        excess = entry(second["chunk_id"], second["pool_rank"], floor / 2, pinned=True)
        below = entry(third["chunk_id"], third["pool_rank"], floor / 2)
        entries = [seated, excess, below]
        final_set = choose(entries, documents(entries), config, {}, found_pins(entries), stage_scored=True)
        fixture["pool"] = [hit.to_wire() for hit in entries]
        fixture["final_set"] = [hit.to_wire() for hit in final_set.hits]
        fixture["support_level"] = final_set.support_level
        fixture["provenance"]["support"]["dropped"] = final_set.counts["floor_dropped"]

        reply = self.send(fixture)

        assert isinstance(reply, research_door.Reply)
        self.assertEqual(final_set.counts["pins_past_share"], 1)
        self.assertEqual([(hit.chunk_id, hit.seat) for hit in final_set.hits], [
            (seated.chunk_id, "pin"), (excess.chunk_id, "score"),
        ])
        self.assertEqual(reply.floor_dropped_chunk_ids, frozenset({below.chunk_id}))
        self.assertEqual(len(reply.floor_dropped_chunk_ids), final_set.counts["floor_dropped"])

    def test_final_set_requires_ordered_numbers_and_distinct_chunks_at_their_fused_ranks(self) -> None:
        fixture = turn_pool_reply()
        first, second, *rest = fixture["final_set"]
        outside_pool = "f" * 64
        self.assertNotIn(outside_pool, {entry["chunk_id"] for entry in fixture["pool"]})
        cases: dict[str, object] = {
            "object": {},
            "non-object hit": [MESSAGE],
            "number gap": [{**first, "number": 2}],
            "number out of order": [second, first, *rest],
            "boolean number": [{**first, "number": True}],
            "outside pool": [{**first, "chunk_id": outside_pool}],
            "wrong pool rank": [{**first, "pool_rank": second["pool_rank"]}],
            "boolean pool rank": [{**first, "pool_rank": True}],
            "repeat": [first, {**first, "number": 2}],
        }
        for label, final_set in cases.items():
            with self.subTest(label=label):
                self.assert_invalid_reply({**fixture, "final_set": final_set})
        fixture.pop("final_set")
        self.assert_invalid_reply(fixture)

    def test_final_set_agrees_with_the_support_level(self) -> None:
        fixture = turn_pool_reply()
        self.assert_invalid_reply({**fixture, "support_level": "none"})
        for level in ("thin", "ok"):
            with self.subTest(level=level):
                self.assert_invalid_reply({**fixture, "support_level": level, "final_set": []})

    def test_scope_keeps_ordered_court_ids_and_distinguishes_null_from_empty(self) -> None:
        fixture = turn_pool_reply()
        filters = fixture["provenance"]["filters"]
        courts = ("fictitious3", "fictitious1", "fictitious2")
        out_of_corpus = (courts[2], courts[0])
        cases: tuple[tuple[object, tuple[str, ...] | None, tuple[str, ...]], ...] = (
            (None, None, ()),
            ({"courts": [], "out_of_corpus": []}, (), ()),
            ({"courts": list(courts), "out_of_corpus": list(out_of_corpus), "named": [MESSAGE]},
             courts, out_of_corpus),
        )
        for scope, expected_courts, expected_out_of_corpus in cases:
            with self.subTest(scope=scope):
                filters["user_stated_scope"] = scope
                reply = self.send(fixture)
                assert isinstance(reply, research_door.Reply)
                self.assertEqual(reply.scope_courts, expected_courts)
                self.assertEqual(reply.scope_out_of_corpus, expected_out_of_corpus)
                self.assertNotIn(MESSAGE, repr(reply))

    def test_malformed_scope_is_refused(self) -> None:
        fixture = turn_pool_reply()
        provenance = fixture["provenance"]
        filters = provenance.pop("filters")
        self.assert_invalid_reply(fixture)
        invalid_filters: tuple[object, ...] = (None, [], MESSAGE, {})
        for malformed in invalid_filters:
            with self.subTest(filters=malformed):
                provenance["filters"] = malformed
                self.assert_invalid_reply(fixture)
        provenance["filters"] = filters
        valid = {"courts": ["fictitious1"], "out_of_corpus": []}
        invalid_scopes: tuple[object, ...] = ([], MESSAGE, False, {})
        for malformed in invalid_scopes:
            with self.subTest(scope=malformed):
                filters["user_stated_scope"] = malformed
                self.assert_invalid_reply(fixture)
        invalid_lists: tuple[object, ...] = (None, {}, MESSAGE, [None], [True], [123], [""], ["A1"], ["court-1"], ["a" * 33])
        for key in valid:
            with self.subTest(missing=key):
                filters["user_stated_scope"] = {name: value for name, value in valid.items() if name != key}
                self.assert_invalid_reply(fixture)
            for malformed in invalid_lists:
                with self.subTest(key=key, value=malformed):
                    filters["user_stated_scope"] = {**valid, key: malformed}
                    self.assert_invalid_reply(fixture)

    def test_http_failure_keeps_only_a_known_state(self) -> None:
        refused = TurnFailure(State.OVERRIDE_INVALID, "overrides")
        body = refused.to_body()
        body["error"]["message"] = MESSAGE
        failure = self.send(body, refused.status)
        self.assertEqual(failure, research_door.Failure("turn-failed", refused.state))
        self.assertNotIn(MESSAGE, repr(failure))
        invalid_bodies: tuple[object, ...] = ({"error": {"code": MESSAGE}}, {"error": {"code": []}}, MESSAGE)
        for body_value in invalid_bodies:
            with self.subTest(body=body_value):
                failure = self.send(body_value, refused.status)
                self.assertEqual(failure, research_door.Failure("turn-failed", "unknown"))
                self.assertNotIn(MESSAGE, repr(failure))

    def test_both_client_and_outer_subprocess_timeouts_are_turn_cuts(self) -> None:
        inner = subprocess.CompletedProcess(
            ("fixture",), doorclient.FAILURE_EXIT_CODE,
            json.dumps({"kind": "failure", "exception": "TimeoutError"}), "",
        )
        outer = subprocess.TimeoutExpired("fixture", research_door.TURN_TIMEOUT_SECONDS, output=MESSAGE)
        with patch.object(self.host, "run", side_effect=(inner, outer)) as run:
            for source in ("client", "subprocess"):
                with self.subTest(source=source):
                    result = research_door.send(self.host, RENDERED, MESSAGE, None)
                    self.assertEqual(result, research_door.Failure("turn-cut"))
                    self.assertNotIn(MESSAGE, repr(result))
        self.assertEqual(run.call_count, 2)

    def test_probe_sends_an_unlisted_override_and_requires_its_refusal(self) -> None:
        self.assertNotIn(research_door.PROBE_KEY, RETRIEVAL_CONFIG)
        refused = TurnFailure(State.OVERRIDE_NOT_ALLOWED, "overrides")
        with patch.object(self.host, "run", return_value=envelope(refused.to_body(), refused.status)) as run:
            self.assertIsNone(research_door.probe(self.host, RENDERED))
        run.assert_called_once()
        headers = door.identity_headers()
        self.assertEqual(headers[API_SOURCE_HEADER], EVAL_IDENTITY.email)
        self.assertTrue(research_door.PROBE_MESSAGE.strip())
        self.assertEqual(run.call_args.kwargs["input"], json.dumps({
            "headers": headers,
            "body": {
                "message": research_door.PROBE_MESSAGE, "stop_after": "retrieve",
                "overrides": {research_door.PROBE_KEY: True},
            },
        }))

    def test_probe_refusals_name_the_fix_for_the_response(self) -> None:
        cases = (
            (HTTPStatus.NOT_FOUND, report.command("upgrade <tag>")),
            (HTTPStatus.UNAUTHORIZED, report.command(f"secrets rotate {API_SECRET_NAME}")),
            (HTTPStatus.FORBIDDEN, report.command("render --diff")),
            (HTTPStatus.BAD_REQUEST, stack.logs_fix(RENDERED, API_SERVICE_NAME)),
            (HTTPStatus.OK, stack.logs_fix(RENDERED, API_SERVICE_NAME)),
        )
        for status, fix in cases:
            with self.subTest(status=status), patch.object(self.host, "run", return_value=envelope(MESSAGE, status)):
                problem = research_door.probe(self.host, RENDERED)
                assert problem is not None
                self.assertIn(fix, problem.fix)
                self.assertNotIn(MESSAGE, repr(problem))

    def test_sibling_probe_refusals_name_the_siblings_re_render_never_production(self) -> None:
        for status in (HTTPStatus.NOT_FOUND, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            with self.subTest(status=status), patch.object(self.host, "run", return_value=envelope(MESSAGE, status)):
                problem = research_door.probe(self.host, RENDERED, sibling=True)
                assert problem is not None
                self.assertIn(research_door.SIBLING_FIX_COMMAND, problem.fix)
                for production_fix in ("upgrade", "secrets rotate", "apply"):
                    self.assertNotIn(report.command(production_fix), problem.fix)
        with patch.object(self.host, "run", return_value=envelope(MESSAGE, HTTPStatus.OK)):
            problem = research_door.probe(self.host, RENDERED, sibling=True)
        assert problem is not None
        self.assertIn(stack.logs_fix(RENDERED, API_SERVICE_NAME), problem.fix)

    def test_turn_path_holds_to_the_apps_registered_post_route(self) -> None:
        path = Path(__file__).resolve().parents[1] / "gideon" / "api" / "app.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        route = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Route"
            and len(node.args) >= 2 and isinstance(node.args[1], ast.Call)
            and isinstance(node.args[1].func, ast.Name) and node.args[1].func.id == "TurnEndpoint"
        )
        address = cast(ast.Name, route.args[0]).id
        value = next(
            node.value for node in tree.body if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == address for target in node.targets)
        )
        self.assertEqual(research_door.TURN_PATH, ast.literal_eval(value))
        self.assertIn("POST", ast.literal_eval(next(keyword.value for keyword in route.keywords if keyword.arg == "methods")))

    def test_imports_stay_within_the_door_shared_turn_modules_and_host_seams(self) -> None:
        assert_import_boundary(self, research_door, {
            "gideon.evaluation.turns", "gideon.evaluation.turns.door", "gideon.host",
            "gideon.host.render.api", "gideon.host.render.engine", "gideon.host.render.worker",
            "gideon.host.report", "gideon.host.stack", "gideon.host.staging", "gideon.host.sysio",
            "gideon.turn", "gideon.turn.events", "gideon.turn.finalset", "gideon.turn.notice", "gideon.turn.plan",
            "gideon.turn.frozen", "gideon.turn.research", "gideon.turn.states",
        })


def stream_envelope(frames: Sequence[bytes], elapsed: float) -> subprocess.CompletedProcess[str]:
    """Put service-encoded event frames into the client's stdout envelope."""

    records: list[dict[str, object]] = [
        {"kind": "head", "status": HTTPStatus.OK, "media_type": door.EVENT_STREAM_MEDIA_TYPE},
    ]
    for number, frame in enumerate(frames, start=1):
        name, payload, _ = frame.decode("utf-8").splitlines()
        records.append({
            "kind": "event", "name": name.removeprefix("event: "),
            "offset": elapsed * number / (len(frames) + 1),
            "payload": payload.removeprefix("data: "),
        })
    records.extend(({"kind": "end", "done": False}, {"kind": "elapsed", "seconds": elapsed}))
    return subprocess.CompletedProcess(("fixture",), 0, "\n".join(map(json.dumps, records)), "")


def passage_frame(
    number: int, chunk_id: str, pool_rank: int, document: str, *, doc_id: str = PASSAGE_DOC_ID, attribution: str = "",
    bare_citation: str = "", badges: Sequence[str] = (), risk_parenthetical: str | None = None,
) -> bytes:
    """Encode a passage fixture with fictitious chip content."""

    return events.passage(
        number, chunk_id, pool_rank, name=f"Fictitious party [{number}]",
        citation=f"Fictitious case [{number}]", document=document, attribution=attribution,
        bare_citation=bare_citation, badges=badges, risk_parenthetical=risk_parenthetical,
        risk_state="negative" if risk_parenthetical is not None else None,
        payload={
            "number": number, "chunk_id": chunk_id, "pool_rank": pool_rank,
            "doc_id": doc_id, "section_type": "majority", "case": doc_id, "writing": "majority",
        },
    )


class FullResearchTurn(unittest.TestCase):
    def test_cited_case_score_below_floor_does_not_count_as_a_pool_floor_drop(self) -> None:
        fixture = turn_pool_reply()
        floor = fixture["provenance"]["support"]["floor"]
        first, second = sorted(fixture["pool"], key=lambda item: item["pool_rank"])[:2]
        rank = max(first["pool_rank"], second["pool_rank"]) + 1
        new_id = "f" * 64
        self.assertNotIn(new_id, {first["chunk_id"], second["chunk_id"]})
        appended = {
            **first, "chunk_id": new_id, "pool_rank": rank, "rank": rank, "score": 0.0,
            "stage2_score": None, "leg_ranks": {}, "pinned": False, "object": None,
            "reserved": "cited_case", "controlling_rank": None,
        }
        fixture["pool"] = [{**first, "stage2_score": floor}, {**second, "stage2_score": floor / 2}, appended]
        fixture["final_set"] = [
            {"number": 1, "chunk_id": first["chunk_id"], "pool_rank": first["pool_rank"]},
            {"number": 2, "chunk_id": new_id, "pool_rank": rank, "rank": rank,
             "stage2_score": floor / 2, "seat": "cited_case"},
        ]
        fixture["support_level"] = "thin"
        fixture["provenance"]["support"]["dropped"] = 1
        with patch.object(self.host, "run", return_value=envelope(fixture, HTTPStatus.OK)):
            retrieval = research_door.send(self.host, RENDERED, MESSAGE)
        assert isinstance(retrieval, research_door.Reply)
        self.assertEqual(retrieval.floor_dropped_chunk_ids, frozenset({second["chunk_id"]}))
        self.assertEqual(retrieval.final_set_chunk_ids, (first["chunk_id"], new_id))
        frames = (
            *(passage_frame(hit["number"], hit["chunk_id"], hit["pool_rank"], "Fictitious passage.")
              for hit in fixture["final_set"]),
            events.phase("retrieve", fixture, line=self.retrieve_line),
            events.phase("generate", 1, line=self.generate_line),
            events.answer(self.answer, "complete", self.timings),
        )
        reply = self.send(stream_envelope(frames, self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        self.assertEqual(reply.retrieval, retrieval)

    def setUp(self) -> None:
        self.host = FakeHost()
        self.retrieval = turn_pool_reply()
        fused = sorted(self.retrieval["pool"], key=lambda entry: entry["pool_rank"])
        self.ranked_pool = [{**entry, "rank": rank} for rank, entry in enumerate(reversed(fused), start=1)]
        self.selected = (fused[-1], fused[0])
        document = "Fictitious confidential source chunk."
        self.passages = tuple(
            passage_frame(number, entry["chunk_id"], entry["pool_rank"], document)
            for number, entry in enumerate(self.selected, start=1)
        )
        self.retrieval["pool"] = self.ranked_pool[1:] + self.ranked_pool[:1]
        self.retrieve_line = "Fictitious retrieval status."
        self.generate_line = "Fictitious generation status."
        self.repair_line = "Fictitious repair status."
        self.retrieve = events.phase("retrieve", self.retrieval, line=self.retrieve_line)
        self.generate = events.phase("generate", 1, line=self.generate_line)
        self.prefix = (*self.passages, self.retrieve, self.generate)
        self.answer = "Fictitious confidential terminal answer."
        self.delta = "Fictitious confidential streamed delta."
        self.timings = {"total": 1234.5, "generation": 11.0, "first_text": None}
        self.elapsed = 2.5

    def send(
        self, response: subprocess.CompletedProcess[str],
    ) -> research_door.FullReply | research_door.Failure:
        with patch.object(self.host, "run", return_value=response) as run:
            result = research_door.send_full(self.host, RENDERED, MESSAGE)
        run.assert_called_once()
        return result

    def assert_failure(
        self, result: research_door.FullReply | research_door.Failure, expected: research_door.Failure,
    ) -> None:
        self.assertEqual(result, expected)
        for sentinel in (MESSAGE, self.answer, self.delta):
            self.assertNotIn(sentinel, repr(result))

    def retrieval_with_exemption(self, exemption: object) -> dict[str, Any]:
        provenance = self.retrieval["provenance"]
        return {
            **self.retrieval,
            "provenance": {
                **provenance,
                "route": "existence" if exemption == "existence" else provenance["route"],
                "support": {**provenance["support"], "exemption": exemption},
            },
        }

    def test_full_send_includes_only_supplied_options(self) -> None:
        response = stream_envelope(
            (*self.prefix, events.answer(self.answer, "complete", self.timings)), self.elapsed,
        )
        options: tuple[Mapping[str, object] | None, ...] = (None, {}, baselines.BASELINES["off"])
        name = self.retrieval["generation"]["gen_id"]
        for message_id, chat_id in product((None, "fictitious-message-123"), (None, "fictitious-chat-456")):
            for overrides, generation in product(options, (None, name)):
                with (
                    self.subTest(message_id=message_id, chat_id=chat_id, overrides=overrides, generation=generation),
                    patch.object(self.host, "run", return_value=response) as run,
                ):
                    result = research_door.send_full(
                        self.host, RENDERED, MESSAGE, overrides,
                        message_id=message_id, generation=generation, chat_id=chat_id,
                    )
                    self.assertIsInstance(result, research_door.FullReply)
                    run.assert_called_once()
                    argv = run.call_args.args[0]
                    target = urlsplit(argv[-2])
                    self.assertEqual((target.hostname, target.port, target.path), (
                        API_SERVICE_NAME, urlsplit(api_base_url()).port, research_door.TURN_PATH,
                    ))
                    self.assertEqual(float(argv[-1]), research_door.FULL_TURN_TIMEOUT_SECONDS)
                    request = json.loads(run.call_args.kwargs["input"])
                    self.assertEqual(request["headers"][API_SOURCE_HEADER], EVAL_IDENTITY.email)
                    expected: dict[str, object] = {"message": MESSAGE}
                    if message_id is not None:
                        expected["message_id"] = message_id
                    if overrides:
                        expected["overrides"] = dict(overrides)
                    if generation is not None:
                        expected["generation"] = generation
                    headers = door.identity_headers()
                    if chat_id is not None:
                        headers[API_CHAT_HEADER] = chat_id
                    self.assertEqual(run.call_args.kwargs["input"], json.dumps({"headers": headers, "body": expected}))
                    self.assertNotIn(MESSAGE, repr(argv))

    def test_stream_returns_ranked_pool_ordered_evidence_and_terminal_answer(self) -> None:
        ends: tuple[events.EndWord, ...] = ("complete", "truncated", "tripped", "unverified")
        for end in ends:
            family = "fictitious-family" if end == "tripped" else None
            refusal = "Fictitious confidential refusal." if family else None
            parts: tuple[events.ClosingPartPayload, ...] = ({"kind": "refusal", "text": refusal},) if refusal else ()
            for attempts, repair_seen in product((1, 2), (False, True)):
                with self.subTest(end=end, attempts=attempts, repair_seen=repair_seen):
                    retry = (events.phase("generate", 2, line=self.generate_line),) if attempts == 2 else ()
                    repair_phase = (events.phase("repair", 2, line=self.repair_line),) if repair_seen else ()
                    delta_span: events.SentencePayload = {
                        "start": 0, "end": len(self.delta), "kind": "analysis", "shown": "sentence", "details": (),
                        "citations": [], "quotations": [], "reason": None,
                    }
                    answer_span: events.SentencePayload = {**delta_span, "end": len(self.answer)}
                    delta = events.text(self.delta, (delta_span,))
                    displayed = () if end == "unverified" else (delta, delta)
                    frames = (
                        *self.prefix, *retry, *repair_phase, *displayed,
                        events.answer(
                            self.answer, end, self.timings, family=family,
                            sentences=(answer_span,) if displayed else (), parts=parts,
                        ),
                    )
                    reply = self.send(stream_envelope(frames, self.elapsed))
                    assert isinstance(reply, research_door.FullReply)
                    self.assertEqual(reply.retrieval, research_door.Reply(
                        generation_id=self.retrieval["generation"]["gen_id"],
                        lockfiles=tuple(self.retrieval["generation"]["lockfiles"]),
                        config_hash=self.retrieval["retrieval_config_hash"],
                        chunk_ids=tuple(entry["chunk_id"] for entry in self.ranked_pool),
                        latency_ms=self.retrieval["timings_ms"]["total"],
                        support_level=self.retrieval["support_level"],
                        exemption=None,
                        fused_chunk_ids=tuple(entry["chunk_id"] for entry in reversed(self.ranked_pool)),
                        floor_dropped_chunk_ids=frozenset(),
                        final_set_chunk_ids=tuple(entry["chunk_id"] for entry in self.retrieval["final_set"]),
                        stage2_depth=self.retrieval["provenance"]["rerank"]["depth"],
                        scope_courts=None,
                        scope_out_of_corpus=(),
                        leg_chunk_ids=expected_leg_chunk_ids(self.retrieval),
                        controlling_chunk_ids=(),
                        route=self.retrieval["provenance"]["route"],
                    ))
                    self.assertEqual(reply.evidence, tuple(entry["chunk_id"] for entry in self.selected))
                    self.assertEqual(reply.answer, f"{self.answer}\n\n{refusal}" if refusal else self.answer)
                    self.assertEqual((reply.released, reply.displayed), (self.answer, self.answer))
                    self.assertEqual((reply.streamed, reply.streamed_displayed), (self.delta * len(displayed),) * 2)
                    self.assertEqual(reply.refusal, refusal)
                    self.assertEqual(reply.end, end)
                    self.assertEqual(reply.family, family)
                    self.assertEqual(reply.attempts, attempts)
                    self.assertEqual(reply.repair_seen, repair_seen)
                    self.assertEqual(reply.text_events, len(displayed))
                    self.assertEqual(reply.timings_ms, self.timings)
                    self.assertEqual(reply.latency_ms, self.timings["total"])
                    self.assertEqual(reply.elapsed, self.elapsed)
                    for sentinel in (MESSAGE, self.answer, self.delta):
                        self.assertNotIn(sentinel, repr(reply))
                    if refusal is not None:
                        self.assertNotIn(refusal, repr(reply))

    def test_full_send_refuses_a_missing_or_invalid_route(self) -> None:
        provenance = dict(self.retrieval["provenance"])
        del provenance["route"]
        for facts in (provenance, {**provenance, "route": "fictional-route"}):
            with self.subTest(route=facts.get("route", "missing")):
                retrieval = {**self.retrieval, "provenance": facts}
                stream = (
                    *self.passages, events.phase("retrieve", retrieval, line=self.retrieve_line),
                    self.generate, events.answer(self.answer, "complete", self.timings),
                )
                self.assert_failure(self.send(stream_envelope(stream, self.elapsed)), research_door.Failure("turn-reply-invalid"))

    def test_full_reply_accepts_carry_provenance_and_preserves_carry_timing(self) -> None:
        original = self.send(stream_envelope((*self.prefix, events.answer(self.answer, "complete", self.timings)), self.elapsed))
        assert isinstance(original, research_door.FullReply)
        entry = provenance_entry(Thread("no_parent"), seated=0)
        retrieval = {
            **self.retrieval,
            "provenance": {**self.retrieval["provenance"], "carry": entry},
            "timings_ms": {**self.retrieval["timings_ms"], "carry": 0.0},
        }
        timings = {**self.timings, "carry": 0.0}
        changed = self.send(stream_envelope((
            *self.passages, events.phase("retrieve", retrieval, line=self.retrieve_line), self.generate,
            events.answer(self.answer, "complete", timings),
        ), self.elapsed))
        self.assertEqual(changed, replace(original, timings_ms=timings))

    def test_stream_reads_amendment_passages_with_held_and_appended_pool_entries(self) -> None:
        for appended in (False, True):
            with self.subTest(appended=appended):
                fixture = amendment_pool_reply(appended=appended)
                hits = fixture["final_set"]
                frames = (
                    *(passage_frame(hit["number"], hit["chunk_id"], hit["pool_rank"], "Fictitious amendment evidence.")
                      for hit in hits),
                    events.phase("retrieve", fixture, line=self.retrieve_line), self.generate,
                    events.text(self.answer), events.answer(self.answer, "complete", self.timings),
                )
                reply = self.send(stream_envelope(frames, self.elapsed))
                self.assertIsInstance(reply, research_door.FullReply)
                assert isinstance(reply, research_door.FullReply)
                self.assertEqual(reply.evidence, tuple(hit["chunk_id"] for hit in hits))
                self.assertEqual(reply.retrieval.final_set_chunk_ids, reply.evidence)
                self.assertEqual(reply.retrieval.fused_chunk_ids, tuple(entry["chunk_id"] for entry in fixture["pool"]))
                self.assertEqual([(passage.number, passage.chunk_id) for passage in reply.passages],
                                 [(hit["number"], hit["chunk_id"]) for hit in hits])

    def test_text_views_keep_inline_citations_only_in_displayed_text(self) -> None:
        clause = "The fictitious 🪧 stood at the quay"
        clean = clause + "."
        closing = "Fictitious closing text."
        rendered = "Fictitious Quay [1]"
        span: events.SentencePayload = {
            "start": 0, "end": len(clean), "kind": "source_claim", "shown": "sentence", "details": (),
            "citations": [{
                "offset": len(clause), "passage": 1, "before": " ", "text": rendered,
                "form": "full", "bare_text": "Fictitious Quay", "unpinciteable_line": None,
                "pages": None, "pincite": "none", "full_bare_text": "Fictitious Quay",
            }],
            "quotations": [], "reason": None,
        }
        delta = events.text(clean, (span,))
        closing_parts: tuple[events.ClosingPartPayload, ...] = (
            {"kind": "reach", "text": closing},
            {"kind": "cut_short", "text": "Fictitious skipped text."},
        )
        terminal = events.answer(clean, "complete", self.timings, sentences=(span,), parts=closing_parts)
        reply = self.send(stream_envelope((*self.prefix, delta, events.text(self.delta), terminal), self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        inline = f"{clause} {rendered}."
        self.assertEqual(reply.answer, f"{inline}\n\n{closing}")
        self.assertEqual((reply.released, reply.displayed), (clean, inline))
        self.assertEqual((reply.streamed, reply.streamed_displayed), (clean + self.delta, inline + self.delta))
        self.assertEqual(
            tuple((part.kind, part.text) for part in reply.parts),
            tuple((part["kind"], part["text"]) for part in closing_parts),
        )
        for value in (reply, reply.parts, *reply.parts):
            for part in closing_parts:
                self.assertNotIn(part["text"], repr(value))
        self.assertEqual(reply.text_events, 2)
        number = span["citations"][0]["passage"]
        placed = research_door.PlacedCitation(number, rendered, clause, run=(number,))
        self.assertEqual(reply.sentences, (
            research_door.SentenceSpan(0, len(clean), "source_claim", "sentence", (placed.passage,), (placed,), ()),
        ))
        decoded, = reply.sentences
        assert decoded.citations is not None
        self.assertEqual(decoded.passages, tuple(citation.passage for citation in decoded.citations))
        for value in (reply, reply.sentences, decoded, decoded.citations, *decoded.citations):
            self.assertNotIn(rendered, repr(value))
            self.assertNotIn(clause, repr(value))

    def test_leads_share_wordless_separators_and_stop_at_sentence_boundaries(self) -> None:
        first = "Fictitious harbor lanterns"
        second = ", then 42"
        third = " The invented pier"
        clean = f"{first}; {second}.;{third}."
        boundary = clean.index(".") + 1

        def cite(offset: int) -> dict[str, object]:
            return {"offset": offset, "passage": 1, "before": " ", "text": "Fictitious Harbor [1]"}

        spans = [
            {
                "start": 0, "end": boundary, "quotations": [],
                "citations": [cite(len(first)), cite(len(first) + 2), cite(boundary - 1)],
            },
            {"start": boundary, "end": len(clean), "quotations": [], "citations": [cite(boundary + 1), cite(len(clean) - 1)]},
        ]
        terminal = events.encode("answer", {
            "text": clean, "end": "complete", "timings_ms": self.timings, "sentences": spans,
        })
        reply = self.send(stream_envelope((*self.prefix, terminal), self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        for span, expected in zip(reply.sentences, ((first, first, second), (None, third)), strict=True):
            assert span.citations is not None
            self.assertEqual(tuple(cite.lead for cite in span.citations), expected)
            for value in (reply, reply.sentences, span, span.citations, *span.citations):
                for lead in (first, second, third):
                    self.assertNotIn(lead, repr(value))

    def test_quotations_pair_with_the_next_tag_run_or_the_last_and_name_the_run(self) -> None:
        lanterns, pier = "\u201cLanterns\u201d", "\u201cPier\u201d"
        opening = f"{lanterns} lit"
        clean = f"{opening} the pier; then {pier}."
        first = len(opening)
        second = clean.index(";") + len("; then")

        def cite(offset: int, passage: int) -> dict[str, object]:
            return {"offset": offset, "passage": passage, "before": " ", "text": f"Fictitious Harbor [{passage}]"}

        def quoted(text: str) -> dict[str, object]:
            start = clean.index(text)
            return {"start": start, "end": start + len(text), "whole": True}

        span: dict[str, object] = {
            "start": 0, "end": len(clean), "quotations": [quoted(lanterns), quoted(pier)],
            # Two adjacent tags form one run; the semicolon starts another.
            "citations": [cite(first, 1), cite(first, 2), cite(second, 3)],
        }
        for quotations, expected in (
            (span["quotations"], (((lanterns,), (1, 2)), ((lanterns,), (1, 2)), ((pier,), (3,)))),
            # A span whose quotations cannot be read pairs nothing, so it gives no lead.
            (None, (((), ()),) * 3),
        ):
            with self.subTest(readable=quotations is not None):
                terminal = events.encode("answer", {
                    "text": clean, "end": "complete", "timings_ms": self.timings,
                    "sentences": [{**span, "quotations": quotations}],
                })
                reply = self.send(stream_envelope((*self.prefix, terminal), self.elapsed))
                assert isinstance(reply, research_door.FullReply)
                decoded, = reply.sentences
                assert decoded.citations is not None
                self.assertEqual(tuple((cite.paired, cite.run) for cite in decoded.citations), expected)
                if quotations is None:
                    self.assertEqual(tuple(cite.lead for cite in decoded.citations), (None,) * 3)
                for placed in decoded.citations:
                    self.assertNotIn("Lanterns", repr(placed))

    def test_unreadable_citation_order_and_source_tags_leave_no_lead(self) -> None:
        for clean, offsets in (
            ("Fictitious lake and harbor.", (20, 5)),
            ("Fictitious lake [SRC:1].", (23,)),
        ):
            with self.subTest(clean=clean):
                citations = [
                    {"offset": offset, "passage": 1, "before": " ", "text": "Fictitious Harbor [1]"}
                    for offset in offsets
                ]
                terminal = events.encode("answer", {
                    "text": clean, "end": "complete", "timings_ms": self.timings,
                    "sentences": [{"start": 0, "end": len(clean), "citations": citations}],
                })
                reply = self.send(stream_envelope((*self.prefix, terminal), self.elapsed))
                assert isinstance(reply, research_door.FullReply)
                placed = reply.sentences[0].citations
                assert placed is not None
                self.assertEqual(tuple(item.lead for item in placed), (None,) * len(offsets))

    def test_terminal_quotation_offsets_are_read_in_clean_text_and_unreadable_fields_are_optional(self) -> None:
        first = "“(a) retain the ledger;\n\n(b) return the lantern.”"
        second = "“paper flag”"
        clean = f"The fictitious log says {first} and {second}."
        rendered = "Fictitious Quay [1]"
        first_start, second_start = clean.index(first), clean.index(second)
        quotations = [
            {"start": first_start, "end": first_start + len(first), "whole": True},
            {"start": second_start, "end": second_start + len(second), "whole": False},
        ]
        span = {
            "start": 0, "end": len(clean), "kind": "source_claim", "shown": "sentence", "details": [],
            "citations": [{"offset": second_start + len(second), "passage": 1, "before": " ", "text": rendered}],
        }
        expected = (
            research_door.QuotationSpan(first_start, first_start + len(first), True),
            research_door.QuotationSpan(second_start, second_start + len(second), False),
        )
        for label, metadata, reading in (
            ("two", {"quotations": quotations}, expected),
            ("empty", {"quotations": []}, ()),
            ("absent", {}, None),
            ("wrong container", {"quotations": {}}, None),
            ("wrong entry", {"quotations": [False]}, None),
            ("wrong flag", {"quotations": [quotations[0] | {"whole": 1}]}, None),
            ("boolean offset", {"quotations": [quotations[0] | {"start": True}]}, None),
            ("out of range", {"quotations": [quotations[1] | {"end": len(clean) + 1}]}, None),
        ):
            with self.subTest(label=label):
                sentence = span | metadata
                terminal = events.encode("answer", {
                    "text": clean, "end": "complete", "timings_ms": self.timings, "sentences": [sentence],
                })
                delta = events.encode("text", {"text": clean, "sentences": [sentence]})
                reply = self.send(stream_envelope((*self.prefix, delta, terminal), self.elapsed))
                assert isinstance(reply, research_door.FullReply)
                self.assertEqual(reply.released, clean)
                self.assertEqual(reply.displayed, clean[:-1] + " " + rendered + ".")
                decoded, = reply.sentences
                self.assertEqual(decoded.quotations, reading)
                if reading:
                    self.assertEqual(tuple(clean[quote.start:quote.end] for quote in reading), (first, second))

    def test_passage_attributions_are_kept_out_of_reprs(self) -> None:
        headings = (
            "Fictitious Quay v. Paper Harbor (Imaginary Court 2099) | Persuasive authority | Majority opinion",
            "Fictitious Bay v. Cardboard Island (Imaginary Court 2098) | Persuasive authority | Dissenting opinion",
        )
        passages = tuple(
            passage_frame(number, entry["chunk_id"], entry["pool_rank"], "Fictitious passage body.", attribution=heading)
            for number, (entry, heading) in enumerate(zip(self.selected, headings, strict=True), start=1)
        )
        terminal = events.answer(self.answer, "complete", self.timings)
        frames = (*passages, self.retrieve, self.generate, terminal)
        reply = self.send(stream_envelope(frames, self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        self.assertEqual(tuple(passage.attribution for passage in reply.passages), headings)
        for value in (reply, reply.passages, *reply.passages):
            for heading in headings:
                self.assertNotIn(heading, repr(value))

    def test_scope_sentence_counts_only_in_the_terminal_reach_part_of_a_generated_answer(self) -> None:
        scope = notice.EXISTENCE_SCOPE
        scoped = f"{self.answer} {scope}"
        cases: tuple[tuple[str, str, tuple[events.ClosingPartPayload, ...], bool], ...] = (
            (self.answer, self.delta, ({"kind": "reach", "text": scoped},), True),
            (self.answer, self.delta, ({"kind": "reach", "text": self.answer},), False),
            (self.answer, scope, (), False),
            (scoped, self.delta, (), False),
            (self.answer, self.delta, ({"kind": "footer", "text": scoped},), False),
        )
        retrieval = {**self.retrieval, "provenance": {**self.retrieval["provenance"], "route": "existence"}}
        retrieve = events.phase("retrieve", retrieval, line=self.retrieve_line)
        for text, delta, parts, expected in cases:
            with self.subTest(text=text, delta=delta, parts=parts):
                terminal = events.answer(text, "complete", self.timings, parts=parts)
                frames = (*self.passages, retrieve, self.generate, events.text(delta), terminal)
                reply = self.send(stream_envelope(frames, self.elapsed))
                assert isinstance(reply, research_door.FullReply)
                self.assertEqual(reply.retrieval.route, "existence")
                self.assertIs(reply.scope_line, expected)
                self.assertNotIn(self.answer, repr(reply))
                self.assertNotIn(scope, repr(reply))

    def test_older_stream_without_sentences_or_attribution_passes_through(self) -> None:
        terminal = events.encode("answer", {"text": self.answer, "end": "complete", "timings_ms": self.timings})
        first, second = (json.loads(frame.splitlines()[1].removeprefix(b"data: ")) for frame in self.passages)
        del first["attribution"]
        del second["attribution"]
        frames = (events.encode("passage", first), events.encode("passage", second), self.retrieve, self.generate, terminal)
        reply = self.send(stream_envelope(frames, self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        self.assertEqual(reply.answer, self.answer)
        self.assertEqual(reply.sentences, ())
        self.assertTrue(all(passage.attribution is None for passage in reply.passages))

    def test_unreadable_sentence_metadata_and_attribution_do_not_refuse_the_answer(self) -> None:
        first, second = (json.loads(frame.splitlines()[1].removeprefix(b"data: ")) for frame in self.passages)
        first["attribution"] = {"heading": "Fictitious wrong wire type."}
        second["attribution"] = ""
        boundary = self.answer.index(" ")
        length = len(self.answer)
        terminal = events.encode("answer", {
            "text": self.answer, "end": "complete", "timings_ms": self.timings,
            "sentences": [
                {"start": 0, "end": boundary, "kind": ["source_claim"], "shown": "fictitious-shown"},
                {"start": boundary, "end": length, "kind": "analysis", "shown": "sentence", "citations": []},
            ],
        })
        frames = (events.encode("passage", first), events.encode("passage", second), self.retrieve, self.generate, terminal)
        reply = self.send(stream_envelope(frames, self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        self.assertEqual((reply.answer, reply.released, reply.displayed), (self.answer,) * 3)
        self.assertTrue(all(passage.attribution is None for passage in reply.passages))
        self.assertEqual(reply.sentences, (
            research_door.SentenceSpan(0, boundary, None, None, None),
            research_door.SentenceSpan(boundary, length, "analysis", "sentence", (), ()),
        ))

    def test_text_and_terminal_spans_refuse_malformed_composition(self) -> None:
        citation = {"offset": 2, "passage": 1, "before": " ", "text": self.delta}
        span = {"start": 1, "end": len(self.answer) - 1, "citations": [citation]}
        cases: dict[str, object] = {
            "null sentences": None, "mapping instead of a list": {}, "non-object span": [False],
            "missing start": [{"end": span["end"], "citations": [citation]}],
            "missing end": [{"start": span["start"], "citations": [citation]}],
            "boolean start": [span | {"start": True}], "fractional end": [span | {"end": 2.5}],
            "negative start": [span | {"start": -1}], "end past the text": [span | {"end": len(self.answer) + 1}],
            "reversed span": [span | {"end": 0}], "empty span without citations": [span | {"end": 1, "citations": []}],
            "non-list citations": [span | {"citations": None}], "non-object citation": [span | {"citations": [False]}],
        }
        citation_changes: dict[str, dict[str, object]] = {
            "offset before span": {"offset": 0}, "offset after span": {"offset": len(self.answer)},
            "boolean offset": {"offset": True}, "fractional offset": {"offset": 2.0},
            "zero passage": {"passage": 0}, "negative passage": {"passage": -1},
            "boolean passage": {"passage": True}, "fractional passage": {"passage": 1.0},
            "non-string before": {"before": False}, "non-string text": {"text": []},
        }
        cases.update({label: [span | {"citations": [citation | change]}] for label, change in citation_changes.items()})
        cases.update({f"missing {key}": [span | {"citations": [{
            field: value for field, value in citation.items() if field != key
        }]}] for key in citation})
        valid_terminal = events.answer(self.answer, "complete", self.timings)
        for label, sentences in cases.items():
            data = {"text": self.answer, "sentences": sentences}
            terminal = events.encode("answer", {**data, "end": "complete", "timings_ms": self.timings})
            for event, tail in (("answer", (terminal,)), ("text", (events.encode("text", data), valid_terminal))):
                with self.subTest(label=label, event=event):
                    reply = self.send(stream_envelope((*self.prefix, *tail), self.elapsed))
                    self.assert_failure(reply, research_door.Failure("turn-reply-invalid"))

    def test_recorded_turns_compose_to_the_original_terminal_text(self) -> None:
        for record, emitted in replay_recorded_turns():
            with self.subTest(cases=record["cases"]):
                # Use the door's retrieval fixture for its digest-shaped chunk IDs.
                frames = tuple(
                    events.encode(cast(events.EventKind, kind), data) for kind, data in emitted if kind in {"text", "answer"}
                )
                reply = self.send(stream_envelope((*self.prefix, *frames), self.elapsed))
                assert isinstance(reply, research_door.FullReply)
                (terminal,) = (event for event in record["events"] if event["kind"] == "answer")
                self.assertEqual(reply.answer, terminal["text"])
                (answer,) = (data for kind, data in emitted if kind == "answer")
                self.assertEqual(reply.released, answer["text"])
                self.assertEqual(reply.displayed, events.compose_inline(answer["text"], answer["sentences"]))
                self.assertEqual(reply.streamed, "".join(data["text"] for kind, data in emitted if kind == "text"))
                self.assertEqual(reply.streamed_displayed, "".join(
                    event["text"] for event in record["events"] if event["kind"] == "text"
                ))
                self.assertEqual(reply.refusal, next((
                    part["text"] for part in answer["parts"] if part["kind"] == "refusal"
                ), None))

    def test_terminal_refusal_part_occurs_once_exactly_when_tripped(self) -> None:
        refusal: events.ClosingPartPayload = {"kind": "refusal", "text": "Fictitious refusal."}
        for terminal in (
            events.answer(self.answer, "complete", self.timings, parts=(refusal,)),
            events.answer(self.answer, "tripped", self.timings, family="fictitious-family"),
            events.answer(self.answer, "tripped", self.timings, family="fictitious-family", parts=(refusal, refusal)),
        ):
            with self.subTest(terminal=terminal):
                reply = self.send(stream_envelope((*self.prefix, terminal), self.elapsed))
                self.assert_failure(reply, research_door.Failure("turn-reply-invalid"))

    def test_terminal_parts_refuse_malformed_composition(self) -> None:
        for index, parts in enumerate(MALFORMED_CLOSING_PARTS):
            with self.subTest(case=index):
                terminal = events.encode("answer", {
                    "text": self.answer, "end": "complete", "timings_ms": self.timings, "parts": parts,
                })
                reply = self.send(stream_envelope((*self.prefix, terminal), self.elapsed))
                self.assert_failure(reply, research_door.Failure("turn-reply-invalid"))

    def test_passages_keep_chip_facts_in_number_order_with_text_out_of_reprs(self) -> None:
        frames = tuple(
            passage_frame(
                number, entry["chunk_id"], entry["pool_rank"], f"Fictitious source passage {number}.",
                bare_citation="Fictitious bare cite" if number == 1 else "",
                badges=("persuasive", "fictitious badge") if number == 1 else (),
                risk_parenthetical="(fictitious treatment)" if number == 1 else None,
            )
            for number, entry in enumerate(self.selected, start=1)
        )
        expected = tuple(json.loads(frame.splitlines()[1].removeprefix(b"data: ")) for frame in frames)
        sentinels = (
            *(body[key] for body in expected for key in ("name", "citation", "document", "bare_citation", "risk_parenthetical")
              if body[key]),
            *(badge for body in expected for badge in body["badges"]),
        )

        for terminal, reply_type in (
            (events.answer(self.answer, "complete", self.timings), research_door.FullReply),
            (events.failure(TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")), research_door.Failure),
        ):
            with self.subTest(reply_type=reply_type.__name__):
                tail = (self.retrieve, self.generate, events.text(self.delta), terminal)
                reply = self.send(stream_envelope((*frames, *tail), self.elapsed))
                self.assertIsInstance(reply, reply_type)
                if isinstance(reply, research_door.FullReply):
                    self.assertEqual(
                        tuple(
                            (p.number, p.chunk_id, p.doc_id, p.text, p.name, p.citation,
                             p.bare_citation, p.badges, p.risk_parenthetical)
                            for p in reply.passages
                        ),
                        tuple(
                            (body["number"], body["chunk_id"], body["payload"]["doc_id"],
                             body["document"], body["name"], body["citation"],
                             body["bare_citation"], tuple(body["badges"]), body["risk_parenthetical"])
                            for body in expected
                        ),
                    )
                    self.assertNotIn("passages=", repr(reply))
                    first = reply.passages[0]
                    self.assertEqual(first, replace(first, bare_citation="", badges=(), risk_parenthetical=None))
                for sentinel in sentinels:
                    self.assertNotIn(sentinel, repr(reply))
                    for field in fields(reply):
                        self.assertNotIn(sentinel, repr(getattr(reply, field.name)))

    def test_passage_ignores_renderer_fields_and_unknown_keys(self) -> None:
        first, *remaining = self.passages
        body = json.loads(first.splitlines()[1].removeprefix(b"data: "))
        tail = (*remaining, self.retrieve, self.generate, events.answer(self.answer, "complete", self.timings))
        original = self.send(stream_envelope((first, *tail), self.elapsed))
        self.assertIsInstance(original, research_door.FullReply)
        body.update(risk_state=True, unknown=self.delta)
        body["payload"]["unknown"] = self.delta
        changed = self.send(stream_envelope((events.encode("passage", body), *tail), self.elapsed))
        self.assertEqual(changed, original)

    def test_missing_and_malformed_passage_fields_are_refused(self) -> None:
        first, *remaining = self.passages
        body = json.loads(first.splitlines()[1].removeprefix(b"data: "))
        tail = (*remaining, self.retrieve, self.generate, events.answer(self.answer, "complete", self.timings))
        invalid = {
            "missing payload": {key: value for key, value in body.items() if key != "payload"},
            "missing doc_id": {**body, "payload": {key: value for key, value in body["payload"].items() if key != "doc_id"}},
            "malformed payload": {**body, "payload": self.delta},
        }
        malformed: tuple[object, ...] = (None, "", True, {})
        bad_fields = {
            "document": malformed, "name": malformed, "citation": malformed,
            "bare_citation": (None, True, 1, {}, []),
            "badges": (None, True, {}, "persuasive", ["persuasive", None], [1]),
            "risk_parenthetical": (True, 1, {}, []),
        }
        for field, values in bad_fields.items():
            invalid[f"missing {field}"] = {key: value for key, value in body.items() if key != field}
            for value in values:
                invalid[f"{field} {value!r}"] = {**body, field: value}
        for value in malformed:
            invalid[f"doc_id {value!r}"] = {**body, "payload": {**body["payload"], "doc_id": value}}
        for label, payload in invalid.items():
            with self.subTest(label=label):
                result = self.send(stream_envelope((events.encode("passage", payload), *tail), self.elapsed))
                self.assert_failure(result, research_door.Failure("turn-reply-invalid"))
                self.assertNotIn(body["document"], repr(result))

    def test_fixed_answer_streams_keep_the_pool_with_zero_evidence_and_attempts(self) -> None:
        timings = {"total": self.timings["total"]}
        exempt = self.retrieval_with_exemption("existence")
        scoped = f"{self.answer}\n\n{notice.EXISTENCE_SCOPE}"
        cases: tuple[tuple[dict[str, Any], events.EndWord, str | None, str, bool], ...] = (
            (self.retrieval, "abstained", None, self.answer, False),
            (self.retrieval_with_exemption(None), "abstained", None, scoped, False),
            (exempt, "complete", "existence", scoped, True),
            (exempt, "complete", "existence", self.answer, False),
        )
        for retrieval, end, exemption, text, scope_line in cases:
            with self.subTest(support=retrieval["provenance"]["support"], end=end, scope_line=scope_line):
                retrieve = events.phase(
                    "retrieve", {**retrieval, "support_level": "none", "final_set": []}, line=self.retrieve_line,
                )
                answer = events.answer(text, end, timings)

                reply = self.send(stream_envelope((retrieve, answer), self.elapsed))

                assert isinstance(reply, research_door.FullReply)
                self.assertEqual((reply.retrieval.support_level, reply.retrieval.exemption), ("none", exemption))
                self.assertEqual(reply.retrieval.chunk_ids, tuple(entry["chunk_id"] for entry in self.ranked_pool))
                self.assertEqual(reply.evidence, ())
                self.assertEqual(reply.passages, ())
                self.assertEqual((reply.attempts, reply.text_events), (0, 0))
                self.assertEqual((reply.end, reply.answer, reply.family), (end, text, None))
                self.assertEqual(
                    (reply.released, reply.displayed, reply.streamed, reply.streamed_displayed, reply.refusal),
                    (text, text, "", "", None),
                )
                self.assertIs(reply.scope_line, scope_line)
                self.assertEqual((reply.timings_ms, reply.latency_ms, reply.elapsed), (timings, timings["total"], self.elapsed))
                self.assertNotIn(self.answer, repr(reply))
                self.assertNotIn(notice.EXISTENCE_SCOPE, repr(reply))

    def test_retrieve_and_full_stream_accept_a_final_set_emptied_by_scope(self) -> None:
        fixture = turn_pool_reply()
        first, second = sorted(fixture["pool"], key=lambda entry: entry["pool_rank"])[:2]
        provenance = fixture["provenance"]
        floor = provenance["support"]["floor"]
        pool = [{**first, "stage2_score": floor}, {**second, "stage2_score": floor / 2}]
        court = "fixturecircuit"
        provenance["filters"]["user_stated_scope"] = {
            "courts": [court], "out_of_corpus": [court], "names_installed": False,
        }
        provenance["final_set"] = {"size": 0, "scope_dropped": 1}
        provenance["support"].update({"dropped": 1, "out_of_corpus_scope": True})
        fixture.update({"pool": pool, "support_level": "none", "final_set": []})

        with patch.object(self.host, "run", return_value=envelope(fixture, HTTPStatus.OK)) as run:
            retrieval = research_door.send(self.host, RENDERED, MESSAGE)
        run.assert_called_once()
        assert isinstance(retrieval, research_door.Reply)
        self.assertEqual((retrieval.support_level, retrieval.final_set_chunk_ids), ("none", ()))
        self.assertEqual(retrieval.chunk_ids, tuple(entry["chunk_id"] for entry in pool))
        self.assertEqual(retrieval.floor_dropped_chunk_ids, frozenset({second["chunk_id"]}))
        self.assertEqual(retrieval.scope_out_of_corpus, (court,))

        frames = (
            events.phase("retrieve", fixture, line=self.retrieve_line),
            events.answer(self.answer, "abstained", {"total": self.timings["total"]}),
        )
        reply = self.send(stream_envelope(frames, self.elapsed))
        assert isinstance(reply, research_door.FullReply)
        self.assertEqual(reply.retrieval, retrieval)
        self.assertEqual((reply.end, reply.answer, reply.evidence, reply.attempts), ("abstained", self.answer, (), 0))

    def test_malformed_abstention_streams_return_the_invalid_reply_code(self) -> None:
        unsupported = {**self.retrieval, "support_level": "none", "final_set": []}
        retrieve = events.phase("retrieve", unsupported, line=self.retrieve_line)
        abstained = events.answer(self.answer, "abstained", {"total": self.timings["total"]})
        complete = events.answer(self.answer, "complete", self.timings)
        unverified = events.answer(self.answer, "unverified", self.timings)
        frames = {
            "passage before retrieve": (self.passages[0], retrieve, abstained),
            "generate phase": (retrieve, self.generate, abstained),
            "text event": (retrieve, events.text(self.delta), abstained),
            "complete at none": (retrieve, self.generate, complete),
            "complete with no attempt": (self.retrieve, complete),
            "unverified at none": (retrieve, unverified),
            "unverified with no attempt": (*self.passages, self.retrieve, unverified),
            "abstained at ok": (self.retrieve, abstained),
            "abstained at thin": (
                events.phase("retrieve", {**self.retrieval, "support_level": "thin"}, line=self.retrieve_line),
                abstained,
            ),
        }
        for label, stream in frames.items():
            with self.subTest(label=label):
                self.assert_failure(self.send(stream_envelope(stream, self.elapsed)), research_door.Failure("turn-reply-invalid"))

    def test_malformed_exemption_streams_return_the_invalid_reply_code(self) -> None:
        exempt = self.retrieval_with_exemption("existence")
        retrieve = events.phase("retrieve", {**exempt, "support_level": "none", "final_set": []}, line=self.retrieve_line)
        unknown = events.phase("retrieve", {
            **self.retrieval_with_exemption(self.delta), "support_level": "none", "final_set": [],
        }, line=self.retrieve_line)
        timings = {"total": self.timings["total"]}
        complete = events.answer(self.answer, "complete", timings)
        abstained = events.answer(self.answer, "abstained", timings)
        frames: dict[str, tuple[bytes, ...]] = {
            "attempt": (retrieve, self.generate, complete),
            "evidence": (self.passages[0], retrieve, complete),
            "abstained": (retrieve, abstained),
            "truncated": (retrieve, events.answer(self.answer, "truncated", timings)),
            "tripped": (retrieve, events.answer(self.answer, "tripped", timings, family="fictitious-family")),
            "unknown word with complete": (unknown, complete),
            "unknown word with abstained": (unknown, abstained),
            **{
                level: (
                    *self.passages, events.phase("retrieve", {**exempt, "support_level": level}, line=self.retrieve_line),
                    self.generate, complete,
                )
                for level in SUPPORT_LEVELS if level != "none"
            },
        }
        for label, stream in frames.items():
            with self.subTest(label=label):
                self.assert_failure(self.send(stream_envelope(stream, self.elapsed)), research_door.Failure("turn-reply-invalid"))

    def test_malformed_streams_return_only_the_invalid_reply_code(self) -> None:
        terminal = events.answer(self.answer, "complete", self.timings)
        retry = events.phase("generate", 2, line=self.generate_line)
        repair_phase = events.phase("repair", 1, line=self.repair_line)
        rank = self.selected[0]["pool_rank"]
        chunk_id = self.selected[0]["chunk_id"]
        document = "Fictitious chunk for malformed streams."
        frames = {
            "no terminal": (*self.prefix, events.text(self.delta)),
            "two terminals": (*self.prefix, terminal, terminal),
            "text after terminal": (*self.prefix, terminal, events.text(self.delta)),
            "number gap": (passage_frame(2, chunk_id, rank, document), self.retrieve, self.generate, terminal),
            "wrong rank": (passage_frame(1, chunk_id, 1, document), self.retrieve, self.generate, terminal),
            "rank outside pool": (
                passage_frame(1, chunk_id, len(self.ranked_pool) + 1, document), self.retrieve, self.generate, terminal,
            ),
            "bad digest": (passage_frame(1, self.delta, rank, document), self.retrieve, self.generate, terminal),
            "passage after retrieve": (self.retrieve, *self.passages, self.generate, terminal),
            "text before generate": (self.retrieve, events.text(self.delta), self.generate, terminal),
            "bad text": (*self.prefix, events.encode("text", {"text": False}), terminal),
            "bad retrieval body": (
                events.phase("retrieve", {**self.retrieval, "retrieval_config_hash": self.delta}, line=self.retrieve_line),
                self.generate, terminal,
            ),
            **{
                f"bad retrieval {field}": (
                    *self.passages,
                    events.phase("retrieve", {
                        **self.retrieval, "pool": [{**self.ranked_pool[0], field: self.delta}, *self.ranked_pool[1:]],
                    }, line=self.retrieve_line),
                    self.generate, terminal,
                )
                for field in ("leg_ranks", "controlling_rank")
            },
            "missing retrieve": (*self.passages, self.generate, terminal),
            "repeated retrieve": (*self.passages, self.retrieve, self.retrieve, self.generate, terminal),
            "missing generate": (*self.passages, self.retrieve, terminal),
            "skipped attempt": (self.retrieve, retry, terminal),
            "repeated attempt": (*self.prefix, self.generate, terminal),
            "third attempt": (*self.prefix, retry, events.phase("generate", 3, line=self.generate_line), terminal),
            "repair before generate": (*self.passages, self.retrieve, repair_phase, self.generate, terminal),
            "repair after terminal": (*self.prefix, terminal, repair_phase),
            "repeated repair": (*self.prefix, repair_phase, repair_phase, terminal),
            "generate after repair": (*self.prefix, repair_phase, retry, terminal),
            "missing repair count": (
                *self.prefix, events.encode("phase", {"stage": "repair", "line": self.repair_line}), terminal,
            ),
            **{
                f"invalid repair count {sent!r}": (
                    *self.prefix, events.encode("phase", {"stage": "repair", "sent": sent, "line": self.repair_line}),
                    terminal,
                )
                for sent in (0, -1, True, 1.0, "1")
            },
            "unknown event": (
                *self.prefix, events.encode(cast(events.EventKind, "fictitious"), {"text": self.delta}), terminal,
            ),
            "malformed failure": (*self.prefix, events.encode("failure", {"error": self.delta})),
        }
        expected = research_door.Failure("turn-reply-invalid")
        for label, stream in frames.items():
            with self.subTest(label=label):
                self.assert_failure(self.send(stream_envelope(stream, self.elapsed)), expected)
        self.assert_failure(self.send(envelope(self.answer, HTTPStatus.OK)), expected)

    def test_rejects_malformed_answer_fields(self) -> None:
        body = {"text": self.answer, "end": "complete", "timings_ms": self.timings, "sentences": []}
        invalid: tuple[Mapping[str, object], ...] = (
            {"text": False}, {"end": self.delta}, {"family": self.delta}, {"end": "tripped"},
            {"end": "tripped", "family": False}, {"end": "unverified", "family": "fictitious-family"},
            {"timings_ms": {}}, {"timings_ms": self.delta},
            {"timings_ms": {"total": -1}}, {"timings_ms": {"total": True}},
            {"timings_ms": {"total": 10**400}},
            {"timings_ms": {**self.timings, "generation": self.delta}},
            {"timings_ms": {**self.timings, "generation": True}},
        )
        for changed in invalid:
            with self.subTest(changed=changed):
                terminal = events.encode("answer", {**body, **changed})
                result = self.send(stream_envelope((*self.prefix, terminal), self.elapsed))
                self.assert_failure(result, research_door.Failure("turn-reply-invalid"))

    def test_failure_event_returns_only_the_checked_state(self) -> None:
        refused = TurnFailure(State.GENERATOR_UNAVAILABLE, "generate")
        body = refused.to_body()
        body["error"]["message"] = self.answer
        cases = (
            (refused.state.value, research_door.Failure("turn-failed", refused.state)),
            (self.delta, research_door.Failure("turn-failed", "unknown")),
        )
        # The service's catch-all can fail a turn before its phases are sent.
        prefixes = {
            "after text": (*self.prefix, events.text(self.delta)),
            "after passages": self.passages,
            "first event": (),
        }
        for code, expected in cases:
            for label, prefix in prefixes.items():
                with self.subTest(state=expected.state, at=label):
                    failure = events.encode("failure", {"error": {**body["error"], "code": code}})
                    result = self.send(stream_envelope((*prefix, failure), self.elapsed))
                    self.assert_failure(result, expected)

    def test_pre_stream_refusals_keep_only_known_states(self) -> None:
        for state in State:
            with self.subTest(state=state):
                refused = sample_failure(state)
                body = refused.to_body()
                body["error"]["message"] = self.answer
                self.assert_failure(
                    self.send(envelope(body, refused.status)), research_door.Failure("turn-failed", state),
                )
        for status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
            with self.subTest(status=status):
                self.assert_failure(
                    self.send(envelope({"error": {"code": self.delta}}, status)),
                    research_door.Failure("turn-failed", "unknown"),
                )

    def test_client_errors_and_both_timeouts_use_fixed_failure_codes(self) -> None:
        cases = (
            ("OSError", research_door.Failure("turn-failed")),
            ("TimeoutError", research_door.Failure("turn-cut")),
        )
        for exception, expected in cases:
            with self.subTest(exception=exception):
                inner = subprocess.CompletedProcess(
                    ("fixture",), doorclient.FAILURE_EXIT_CODE,
                    json.dumps({"kind": "failure", "exception": exception}), self.delta,
                )
                self.assert_failure(self.send(inner), expected)

        outer = subprocess.TimeoutExpired("fixture", research_door.FULL_TURN_TIMEOUT_SECONDS, output=self.delta)
        with patch.object(self.host, "run", side_effect=outer) as run:
            result = research_door.send_full(self.host, RENDERED, MESSAGE)
        run.assert_called_once()
        self.assert_failure(result, research_door.Failure("turn-cut"))

    def test_full_turn_bound_exceeds_the_service_completion_read_bound(self) -> None:
        path = Path(__file__).resolve().parents[1] / "gideon" / "api" / "upstream.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        value = next(
            node.value for node in tree.body if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name) and node.target.id == "UPSTREAM_COMPLETION_READ_TIMEOUT_SECONDS"
        )
        assert value is not None
        self.assertGreater(research_door.FULL_TURN_TIMEOUT_SECONDS, ast.literal_eval(value))


class FrozenResearchTurn(unittest.TestCase):
    def setUp(self) -> None:
        self.host = FakeHost()
        self.evidence = frozen_evidence_fixture()
        self.evidence["lockfiles"].append("fixture-second-corpus")
        # Frozen chunk ids need only be bounded ids, as the service's reader allows.
        for number, passage in enumerate(self.evidence["passages"], start=1):
            passage["chunk_id"] = f"fixture-frozen-chunk-{number}"
        supplied = frozen.read(self.evidence)
        hits = tuple(passage.final_hit(number, "persuasive") for number, passage in enumerate(supplied.passages, 1))
        config = effective_config(None, reranker=False)
        assert not isinstance(config, OverrideRefusal)
        final_set = FinalSet(
            hits, {"floor": None, "floor_dropped": 0}, support_level(len(hits), config["abstention.thin_below"]), (),
        )
        self.retrieval: dict[str, Any] = frozen_reply_body(
            final_set, lockfiles=supplied.lockfiles, config=config, stated_scope=None,
            timings_ms={"extraction": 1.5, "total": 3.5}, history_counts=HistoryCounts(0, 0), every_instance=False,
        )
        self.passages = tuple(
            passage_frame(
                number, passage["chunk_id"], number, passage["text"], doc_id=passage["doc_id"],
                attribution=passage["case_name"], bare_citation=passage["reporter_cites"][0],
            )
            for number, passage in enumerate(self.evidence["passages"], 1)
        )
        self.answer = "Fictitious released answer over supplied evidence."
        self.delta = "Fictitious streamed paragraph."
        self.refusal = "Fictitious terminal refusal."
        self.timings = {"total": 12.5, "generation": 9.0, "first_text": None}
        self.elapsed = 1.25

    def stream(
        self, retrieval: Mapping[str, object], passages: Sequence[bytes], *, end: events.EndWord = "complete",
        cited: int = 1, streamed_cited: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        citation = self.evidence["passages"][0]["reporter_cites"][0]

        def cite(text: str, passage: int) -> events.SentencePayload:
            return {
                "start": 0, "end": len(text), "kind": "source_claim", "shown": "sentence", "details": (),
                "citations": [{
                    "offset": len(text) - 1, "passage": passage, "before": " ", "text": citation,
                    "form": "full", "bare_text": citation, "unpinciteable_line": None,
                    "pages": None, "pincite": "none", "full_bare_text": citation,
                }], "quotations": [], "reason": None,
            }

        span = cite(self.answer, cited)
        streamed = () if streamed_cited is None else (cite(self.delta, streamed_cited),)
        parts: tuple[events.ClosingPartPayload, ...] = (
            ({"kind": "refusal", "text": self.refusal},) if end == "tripped" else ()
        )
        return stream_envelope((
            *passages, events.phase("retrieve", retrieval, line="Fictitious frozen retrieval status."),
            events.phase("generate", 1, line="Fictitious generation status."),
            events.text(self.delta, streamed), events.answer(
                self.answer, end, self.timings, sentences=(span,), parts=parts,
                family="fictitious-family" if end == "tripped" else None,
            ),
        ), self.elapsed)

    def send(self, response: subprocess.CompletedProcess[str]) -> research_door.FrozenReply | research_door.Failure:
        with patch.object(self.host, "run", return_value=response) as run:
            reply = research_door.send_frozen(self.host, RENDERED, MESSAGE, self.evidence)
        run.assert_called_once()
        return reply

    def assert_private(self, value: object) -> None:
        for sentinel in (MESSAGE, self.answer, self.delta, self.refusal):
            self.assertNotIn(sentinel, repr(value))
        for passage in self.evidence["passages"]:
            for sentinel in (passage["text"], passage["case_name"], *passage["reporter_cites"]):
                self.assertNotIn(sentinel, repr(value))

    def test_frozen_send_body_and_chat_header(self) -> None:
        overrides: dict[str, object] = {key: research.RESEARCH_CONFIG[key] for key in research.RESEARCH_OVERRIDE_KEYS}
        overrides[research.PARAPHRASE_PINCITE] = "on"
        self.assertEqual(overrides.keys(), {
            research.THINKING_BUDGET, research.REPAIR_THINKING, research.ANALYSIS_REPAIR,
            research.PARAPHRASE_PINCITE, research.SAMPLING, research.INSTRUCTION, research.RELEASE_UNIT,
        })
        response = self.stream(self.retrieval, self.passages)
        for message_id, chat_id, options in product(
            (None, "fixture-message"), (None, "fixture-chat"), (None, {}, overrides),
        ):
            with self.subTest(message_id=message_id, chat_id=chat_id, overrides=options):
                with patch.object(self.host, "run", return_value=response) as run:
                    reply = research_door.send_frozen(
                        self.host, RENDERED, MESSAGE, self.evidence, options, message_id=message_id, chat_id=chat_id,
                    )
                self.assertIsInstance(reply, research_door.FrozenReply)
                run.assert_called_once()
                argv = run.call_args.args[0]
                target = urlsplit(argv[-2])
                self.assertEqual((target.hostname, target.port, target.path), (
                    API_SERVICE_NAME, urlsplit(api_base_url()).port, research_door.TURN_PATH,
                ))
                self.assertEqual(float(argv[-1]), research_door.FULL_TURN_TIMEOUT_SECONDS)
                headers = door.identity_headers()
                if chat_id is not None:
                    headers[API_CHAT_HEADER] = chat_id
                expected: dict[str, object] = {"message": MESSAGE, "evidence": self.evidence}
                if message_id is not None:
                    expected["message_id"] = message_id
                if options:
                    expected["overrides"] = options
                self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"headers": headers, "body": expected})
                self.assert_private(argv)

    def test_frozen_send_forwards_instruction_and_refuses_a_foreign_key(self) -> None:
        overrides = {research.INSTRUCTION: research.RESEARCH_CONFIG[research.INSTRUCTION]}
        with patch.object(self.host, "run", return_value=self.stream(self.retrieval, self.passages)) as run:
            reply = research_door.send_frozen(self.host, RENDERED, MESSAGE, self.evidence, overrides)
            self.assertIsInstance(reply, research_door.FrozenReply)
            self.assertEqual(json.loads(run.call_args.kwargs["input"])["body"]["overrides"], overrides)
            result = research_door.send_frozen(
                self.host, RENDERED, MESSAGE, self.evidence, {**overrides, "fictitious-key": True},
            )
            self.assertEqual(result, research_door.Failure("turn-failed", State.OVERRIDE_NOT_ALLOWED))
            run.assert_called_once()

    def test_frozen_send_refuses_retrieval_overrides_before_sending(self) -> None:
        for key in RETRIEVAL_CONFIG:
            with self.subTest(key=key), patch.object(self.host, "run") as run:
                result = research_door.send_frozen(
                    self.host, RENDERED, MESSAGE, self.evidence, {key: RETRIEVAL_CONFIG[key]},
                )
                self.assertEqual(result, research_door.Failure("turn-failed", State.OVERRIDE_NOT_ALLOWED))
                run.assert_not_called()

    def test_frozen_reply_keeps_the_retrieval_and_answer_fields_with_text_out_of_reprs(self) -> None:
        for level, end in product((level for level in SUPPORT_LEVELS if level != "none"), ("complete", "tripped")):
            with self.subTest(level=level, end=end):
                detail = {**self.retrieval, "support_level": level}
                reply = self.send(self.stream(detail, self.passages, end=cast(events.EndWord, end)))
                assert isinstance(reply, research_door.FrozenReply)
                ids = tuple(passage["chunk_id"] for passage in self.evidence["passages"])
                self.assertEqual(reply.retrieval, research_door.FrozenRetrieval(
                    tuple(self.evidence["lockfiles"]), level, ids, detail["timings_ms"]["total"],
                ))
                self.assertEqual(reply.evidence, ids)
                self.assertEqual(tuple(passage.chunk_id for passage in reply.passages), ids)
                self.assertEqual(tuple(passage.text for passage in reply.passages), tuple(
                    passage["text"] for passage in self.evidence["passages"]
                ))
                self.assertEqual((reply.end, reply.released, reply.streamed), (end, self.answer, self.delta))
                self.assertEqual((reply.attempts, reply.text_events, reply.timings_ms, reply.elapsed), (
                    1, 1, self.timings, self.elapsed,
                ))
                self.assertEqual(reply.latency_ms, self.timings["total"])
                self.assertEqual(reply.refusal, self.refusal if end == "tripped" else None)
                self.assertEqual(reply.streamed_displayed, self.delta)
                self.assertEqual(reply.sentences[0].passages, (1,))
                citations = reply.sentences[0].citations
                assert citations is not None
                self.assertIn(citations[0].text, reply.displayed)
                self.assertEqual(citations[0].lead, self.answer[:-1])
                self.assertIn(reply.displayed, reply.answer)
                for value in (reply, reply.retrieval, *reply.passages, *reply.sentences, *citations, *reply.parts):
                    self.assert_private(value)

    def test_frozen_reader_refuses_wrong_detail_fields(self) -> None:
        variants = {
            f"missing {key}": {k: value for k, value in self.retrieval.items() if k != key}
            for key in self.retrieval
        }
        provenance = self.retrieval["provenance"]
        variants.update({
            f"missing provenance {key}": {**self.retrieval, "provenance": {
                k: value for k, value in provenance.items() if k != key
            }} for key in provenance
        })
        provenance_variants: dict[str, tuple[object, ...]] = {
            "evidence": (None, "retrieved"), "plan_mode": (None, "on"),
            "corpus_lockfiles": (None, [], list(reversed(self.evidence["lockfiles"])), ["fixture-other-corpus"]),
        }
        for key, values in provenance_variants.items():
            for index, value in enumerate(values):
                variants[f"bad provenance {key} {index}"] = {**self.retrieval, "provenance": {**provenance, key: value}}
        detail_variants: dict[str, tuple[object, ...]] = {
            "support_level": (None, "none", "fictitious-level", []),
            "provenance": (None, []),
            "timings_ms": (None, {}, {"total": -1}, {"total": True}, {"total": "3"}, {"total": 10**400}),
            "final_set": (None, [], list(reversed(self.retrieval["final_set"])), self.retrieval["final_set"][:-1]),
        }
        for key, values in detail_variants.items():
            for index, value in enumerate(values):
                variants[f"bad {key} {index}"] = {**self.retrieval, key: value}
        for key, value in (("number", True), ("number", 2), ("chunk_id", "fixture-other-chunk"), ("pool_rank", 2)):
            detail = deepcopy(self.retrieval)
            detail["final_set"][0][key] = value
            variants[f"bad final hit {key} {value}"] = detail
        variants["wrong chunk order at valid ranks"] = {**self.retrieval, "final_set": [
            {**hit, "number": number, "pool_rank": number, "rank": number}
            for number, hit in enumerate(reversed(self.retrieval["final_set"]), 1)
        ]}
        variants["retrieved field"] = {**self.retrieval, "generation": turn_pool_reply()["generation"]}
        for name, detail in variants.items():
            with self.subTest(name=name):
                failure = self.send(self.stream(detail, self.passages))
                self.assertEqual(failure, research_door.Failure("turn-reply-invalid"))
                self.assert_private(failure)

    def test_frozen_reader_refuses_missing_extra_or_misnumbered_passages(self) -> None:
        first, second = self.evidence["passages"]
        variants = (
            (), self.passages[:-1], tuple(reversed(self.passages)),
            (passage_frame(1, second["chunk_id"], 1, first["text"]), self.passages[1]),
            (passage_frame(1, first["chunk_id"], 2, first["text"]), self.passages[1]),
            (*self.passages, passage_frame(3, "fixture-extra-chunk", 3, first["text"])),
        )
        for index, passages in enumerate(variants):
            with self.subTest(index=index):
                failure = self.send(self.stream(self.retrieval, passages))
                self.assertEqual(failure, research_door.Failure("turn-reply-invalid"))
                self.assert_private(failure)

    def test_frozen_reader_refuses_a_citation_of_an_unsupplied_passage(self) -> None:
        last = len(self.passages)
        for cited, streamed in ((0, None), (last + 1, None), (1, 0), (1, last + 1)):
            with self.subTest(cited=cited, streamed=streamed):
                failure = self.send(self.stream(self.retrieval, self.passages, cited=cited, streamed_cited=streamed))
                self.assertEqual(failure, research_door.Failure("turn-reply-invalid"))
        self.assertIsInstance(
            self.send(self.stream(self.retrieval, self.passages, cited=last, streamed_cited=last)), research_door.FrozenReply,
        )

    def test_retrieved_and_frozen_paths_never_cross(self) -> None:
        retrieved = turn_pool_reply()
        passages = tuple(
            passage_frame(hit["number"], hit["chunk_id"], hit["pool_rank"], self.delta)
            for hit in retrieved["final_set"]
        )
        expected = research_door.Failure("turn-reply-invalid")
        response = self.stream(retrieved, passages)
        with patch.object(self.host, "run", return_value=response):
            self.assertIsInstance(research_door.send_full(self.host, RENDERED, MESSAGE), research_door.FullReply)
        self.assertEqual(self.send(response), expected)
        for detail, frames in (
            (self.retrieval, self.passages),
            ({**retrieved, "provenance": {**retrieved["provenance"], "evidence": "frozen"}}, passages),
        ):
            with patch.object(self.host, "run", return_value=self.stream(detail, frames)):
                self.assertEqual(research_door.send_full(self.host, RENDERED, MESSAGE), expected)

    def test_frozen_send_keeps_service_refusals_and_rejects_nonstream_success(self) -> None:
        response = envelope({"error": {"code": State.INVALID_REQUEST.value, "message": self.answer}}, HTTPStatus.BAD_REQUEST)
        failure = self.send(response)
        self.assertEqual(failure, research_door.Failure("turn-failed", State.INVALID_REQUEST))
        self.assert_private(failure)
        self.assertEqual(self.send(envelope(self.retrieval, HTTPStatus.OK)), research_door.Failure("turn-reply-invalid"))
        with patch.object(self.host, "run", return_value=self.stream(self.retrieval, self.passages)):
            invalid = research_door.send_frozen(self.host, RENDERED, MESSAGE, {"passages": self.evidence["passages"]})
        self.assertEqual(invalid, research_door.Failure("turn-reply-invalid"))
