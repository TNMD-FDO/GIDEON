"""The pure request, claim, and settlement steps for research turns, in their refusal order."""

import json
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import fields
from unittest.mock import patch

from test_turn_frozen import frozen_evidence_fixture

from gideon.turn import admission, notice, research
from gideon.turn.admission import (
    _FILE_IDS_LIMIT,
    _GENERATION_NAME_LIMIT,
    _KB_IDS_LIMIT,
    TurnRequest,
    claim,
    parse,
    read_evidence,
    settle,
)
from gideon.turn.config import RETRIEVAL_CONFIG
from gideon.turn.history import HistoryEntry
from gideon.turn.research import (
    ANALYSIS_REPAIR,
    INSTRUCTION,
    PARAPHRASE_PINCITE,
    RELEASE_UNIT,
    RELEASE_UNITS,
    REPAIR_THINKING,
    RESEARCH_CONFIG,
    SAMPLING,
    THINKING_BUDGET,
    thinking_arm,
    turn_hash,
)
from gideon.turn.states import TurnFailure

IDENTITY = "eval@example.invalid"
MESSAGE = {"message": "Fictitious research question"}


def _request(value: object) -> TurnRequest:
    return parse(json.dumps(value).encode())


class Admission(unittest.TestCase):
    @contextmanager
    def assert_refused(self, state: str, word: str | None = None) -> Iterator[None]:
        with self.assertRaises(TurnFailure) as raised:
            yield
        self.assertEqual((raised.exception.state, raised.exception.word), (state, word))

    def test_parse_refuses_malformed_json_non_object_and_unknown_keys(self) -> None:
        for body in (b'{"message":', json.dumps([MESSAGE]).encode(), b'{"fixture_unknown":"retrieve"}'):
            with self.subTest(body=body), self.assert_refused("invalid_request"):
                parse(body)

    def test_shared_body_reader_preserves_route_fields_and_refuses_non_objects(self) -> None:
        fields = {"kb_ids": ["fixture-b", "fixture-a", "fixture-b"], "session_token": "fixture.token.invented"}
        body = json.dumps(fields).encode()
        self.assertEqual(admission.request_fields(body), fields)
        self.assertEqual(admission.request_fields(bytearray(body)), fields)
        self.assertEqual(admission.kb_ids(admission.request_fields(body)), _request({**MESSAGE, **fields}).kb_ids)
        self.assertIsNone(admission.kb_ids({}))
        self.assertIsNone(_request(MESSAGE).kb_ids)
        self.assertEqual(admission.kb_ids({"kb_ids": []}), ())
        for invalid in (b"{", b"null", b"[]", b"false", b'{"fixture":NaN}', b"\xff"):
            with self.subTest(body=invalid), self.assert_refused("invalid_request"):
                admission.request_fields(invalid)

    def test_each_invalid_field_shape_is_refused_during_parse_even_with_an_eval_field(self) -> None:
        invalid_fields: dict[str, tuple[object, ...]] = {
            "message": (None, [], "  "),
            "message_id": ("Fictitious free text", 42, None),
            "form_request": (None, False, 42, [], {}),
            "parent_message_id": (None, [], {}, True, 42, "", "Fictitious free text", "fixture/id", "x" * 129),
            "history": (
                None,
                "Fictitious history",
                ["Fictitious history"],
                [{"role": "user"}],
                [{"text": "Fictitious question"}],
                [{"role": "user", "text": "Fictitious question", "extra": True}],
                [{"role": "system", "text": "Fictitious instruction"}],
                [{"role": [], "text": "Fictitious question"}],
                [{"role": "assistant", "text": False}],
                [{"role": "user", "text": "Fictitious question"}] * 13,
            ),
            "kb_ids": ("fixture-kb", [False], [""], ["fixture/kb"], ["fixture KB"], ["x" * 129]),
            "session_token": (None, []),
            "stop_after": (None, {}),
            "overrides": (None, []),
            "generation": (None, [], 42, "", "x" * (_GENERATION_NAME_LIMIT + 1)),
        }
        for key, invalid_values in invalid_fields.items():
            for value in invalid_values:
                with self.subTest(key=key, value=value), self.assert_refused("invalid_request", key):
                    _request({**MESSAGE, "stop_after": "retrieve", key: value})
        with self.assert_refused("invalid_request", "message"):
            _request({"stop_after": "retrieve"})
        for value in ("fixture-evidence", [False], None):
            with self.subTest(evidence=value):
                request = _request({**MESSAGE, "evidence": value})
                self.assertEqual(request.evidence, value)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assert_refused("invalid_request", "evidence"):
                    read_evidence(request)

    def test_parse_folds_knowledge_base_ids_in_first_order_and_bounds_the_distinct_count(self) -> None:
        ids = [f"fixture-kb_{index}" for index in range(_KB_IDS_LIMIT)]
        repeated = [ids[0], ids[1], ids[0], *ids[2:], ids[1]]
        request = _request({**MESSAGE, "kb_ids": repeated})
        self.assertEqual(request.kb_ids, tuple(ids))
        self.assertEqual(admission.kb_ids({"kb_ids": repeated}), tuple(ids))
        for bad in (None, False, "invented", ["bad/id"], [" "], ["x" * 129], [*repeated, "fixture-extra_kb"]):
            with self.subTest(value=bad), self.assert_refused("invalid_request", "kb_ids"):
                admission.kb_ids({"kb_ids": bad})
        with self.assert_refused("invalid_request", "kb_ids"):
            _request({**MESSAGE, "kb_ids": [*repeated, "fixture-extra_kb"]})

    def test_files_require_lowercase_uuid4_and_bound_distinct_reads_in_request_order(self) -> None:
        ids = [f"feedface-0000-4000-8000-{index:012x}" for index in range(_FILE_IDS_LIMIT)]
        repeated = [ids[-1], *ids, ids[0]]
        request = _request({**MESSAGE, "file_ids": repeated})
        self.assertEqual(request.file_ids, (ids[-1], *ids[:-1]))
        self.assertIsNone(_request({**MESSAGE, "file_ids": []}).file_ids)
        self.assertIsNone(_request(MESSAGE).file_ids)
        for value in (
            None, ids[0], [False], ["search"], [ids[0].upper()], [ids[0].replace("-4", "-3")],
            [ids[0].replace("-8", "-7")], [*ids, "feedface-0000-4000-8000-ffffffffffff"],
        ):
            with self.subTest(), self.assert_refused("invalid_request", "file_ids"):
                _request({**MESSAGE, "file_ids": value})

    def test_frozen_evidence_refuses_a_named_file(self) -> None:
        request = _request({
            **MESSAGE, "file_ids": ["feedface-0000-4000-8000-000000000001"], "evidence": frozen_evidence_fixture(),
        })
        with self.assert_refused("invalid_request", "evidence"):
            read_evidence(request)

    def test_claim_refuses_the_first_eval_field_for_a_user(self) -> None:
        body: dict[str, object] = {
            **MESSAGE, "overrides": {"thinking_budget": "off"}, "evidence": None, "stop_after": "",
            "generation": "fixture-generation",
        }
        sources = ("reader@example.invalid",)
        for field in ("stop_after", "evidence", "overrides", "generation"):
            with self.subTest(field=field):
                for value in ({**MESSAGE, field: body[field]}, body):
                    request = _request(value)
                    with self.assert_refused("eval_only_field", field):
                        claim(request, sources, IDENTITY)
            del body[field]
        self.assertEqual(claim(_request(body), sources, IDENTITY), "user")
        request = _request({**body, "message_id": "fixture-message_42", "history": [{"role": "user", "text": ""}]})
        self.assertEqual(claim(request, sources, IDENTITY), "user")

    def test_form_request_is_trimmed_and_bounded_in_characters(self) -> None:
        self.assertIsNone(_request(MESSAGE).form_request)
        for blank in ("", " \t\n"):
            self.assertIsNone(_request({**MESSAGE, "form_request": blank}).form_request)
        words = "界" * notice.FORM_REQUEST_LIMIT
        parsed = _request({**MESSAGE, "form_request": f"  {words}\n"})
        self.assertEqual(parsed.form_request, words)
        self.assertEqual(parsed.message, MESSAGE["message"])
        self.assertEqual(claim(parsed, ("reader@example.invalid",), IDENTITY), "user")
        with self.assert_refused("form_request_too_long", "form_request"):
            _request({**MESSAGE, "form_request": words + "界"})

    def test_form_request_is_independent_of_eval_evidence_and_retrieval(self) -> None:
        for extra in ({"evidence": frozen_evidence_fixture()}, {"stop_after": "retrieve"}):
            with self.subTest(extra=tuple(extra)):
                parsed = _request({**MESSAGE, **extra, "form_request": "Fictitious shorter version."})
                self.assertEqual(claim(parsed, (IDENTITY,), IDENTITY), "eval")
                admitted = read_evidence(parsed)
                self.assertEqual(admitted.form_request, parsed.form_request)
                self.assertEqual(settle(admitted, reranker=True).retrieval_config, RETRIEVAL_CONFIG)

    def test_parent_id_is_bounded_and_admitted_for_a_user(self) -> None:
        for parent_id in ("fixture-parent_42", "x" * 128):
            request = _request({**MESSAGE, "parent_message_id": parent_id})
            self.assertEqual(request.parent_message_id, parent_id)
            self.assertEqual(claim(request, ("reader@example.invalid",), IDENTITY), "user")
            self.assertEqual(settle(request, reranker=True).retrieval_config, RETRIEVAL_CONFIG)
            self.assertEqual(request.without_token().parent_message_id, parent_id)

    def test_parent_id_is_refused_beside_frozen_evidence(self) -> None:
        request = _request({**MESSAGE, "parent_message_id": "fixture-parent", "evidence": frozen_evidence_fixture()})
        self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
        with self.assert_refused("invalid_request", "evidence"):
            read_evidence(request)

    def test_carry_override_settles_for_eval_and_names_its_invalid_value(self) -> None:
        for value in ("on", "off"):
            request = _request({**MESSAGE, "overrides": {"carry.last_answer": value}})
            self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
            self.assertEqual(settle(request, reranker=True).retrieval_config["carry.last_answer"], value)
        with self.assert_refused("override_invalid", "carry.last_answer"):
            settle(_request({**MESSAGE, "overrides": {"carry.last_answer": "fictitious-arm"}}), reranker=True)

    def test_parse_keeps_a_generation_name_at_the_length_bound(self) -> None:
        for name in ("?", "Fictitious generation".ljust(_GENERATION_NAME_LIMIT, "x")):
            with self.subTest(length=len(name)):
                request = _request({**MESSAGE, "generation": name})
                self.assertEqual(request.generation, name)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")

    def test_claim_uses_a_single_matching_source_header(self) -> None:
        request = _request({**MESSAGE, "kb_ids": ["fixture-kb"]})
        self.assertEqual(claim(request, (f" {IDENTITY.upper()} ",), IDENTITY), "eval")
        for values in ((), ("",), (IDENTITY, IDENTITY), ("reader@example.invalid",)):
            with self.subTest(values=values):
                self.assertEqual(claim(request, values, IDENTITY), "user")

    def test_evidence_read_and_settlement_refusal_order(self) -> None:
        body = {**MESSAGE, "kb_ids": ["fixture-kb"]}
        for request_fields, state, word in (
            ({**body, "overrides": {"fixture_unknown": True}}, "override_not_allowed", "overrides"),
            ({**body, "overrides": {"pool_cap": 0}}, "override_invalid", "pool_cap"),
            ({**body, "stop_after": "generate"}, "stage_not_built", "stop_after"),
            ({**body, "stop_after": "retrieve", "evidence": []}, "invalid_request", "evidence"),
            ({**body, "evidence": []}, "invalid_request", "evidence"),
            ({**body, "evidence": frozen_evidence_fixture()}, "invalid_request", "evidence"),
        ):
            with self.subTest(request_fields=request_fields):
                request = _request(request_fields)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assert_refused(state, word):
                    settle(read_evidence(request), reranker=True)

        for admitted in (body, {**body, "stop_after": "retrieve"}):
            with self.subTest(request_fields=admitted):
                request = _request(admitted)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                self.assertEqual(settle(read_evidence(request), reranker=True).retrieval_config, RETRIEVAL_CONFIG)

    def test_eval_request_without_a_stop_stage_settles_to_the_release_config(self) -> None:
        request = _request(MESSAGE)
        self.assertIsNone(request.stop_after)
        self.assertIsNone(request.message_id)
        self.assertIsNone(request.parent_message_id)
        self.assertIsNone(request.generation)
        self.assertIsNone(request.history)
        self.assertEqual(request.message, MESSAGE["message"])
        self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
        self.assertEqual(settle(request, reranker=True).retrieval_config, RETRIEVAL_CONFIG)

    def test_eval_request_keeps_valid_fields_and_uses_the_release_config(self) -> None:
        history = [
            {"role": "user" if index % 2 else "assistant", "text": f"Fictitious earlier message {index}" if index else ""}
            for index in range(12)
        ]
        body = {
            **MESSAGE, "history": history, "kb_ids": [], "session_token": "fixture-session", "stop_after": "retrieve",
            "message_id": "fixture-message_42",
        }
        request = _request(body)
        self.assertEqual(request.message, MESSAGE["message"])
        self.assertEqual(request.message_id, body["message_id"])
        self.assertEqual(request.history, tuple(HistoryEntry(**entry) for entry in history))
        self.assertEqual(request.kb_ids, ())
        self.assertEqual(request.session_token, body["session_token"])
        self.assertEqual(request.stop_after, body["stop_after"])
        self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
        self.assertEqual(settle(request, reranker=True).retrieval_config, RETRIEVAL_CONFIG)

    def test_stage2_override_requires_a_reranker(self) -> None:
        request = _request({**MESSAGE, "overrides": {"rerank.stage2": "on"}})
        self.assertEqual(settle(request, reranker=True).retrieval_config["rerank.stage2"], "on")
        with self.assert_refused("override_invalid", "rerank.stage2"):
            settle(request, reranker=False)
        self.assertEqual(settle(_request(MESSAGE), reranker=False).retrieval_config["rerank.stage2"], "off")

    def test_thinking_budget_settles_separately_from_retrieval(self) -> None:
        """Carry the thinking override in the effective research config."""
        baseline = settle(_request(MESSAGE), reranker=True)
        self.assertIs(baseline.research_config, RESEARCH_CONFIG)
        self.assertEqual(baseline.thinking_arm, thinking_arm(None))
        for arm in (23, "off"):
            with self.subTest(arm=arm):
                overrides = {THINKING_BUDGET: arm}
                request = _request({**MESSAGE, "overrides": overrides})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                settled = settle(request, reranker=True)
                self.assertEqual(settled.thinking_arm, arm)
                self.assertEqual(settled.retrieval_config, baseline.retrieval_config)
                self.assertEqual(settled.research_config, {**RESEARCH_CONFIG, THINKING_BUDGET: arm})
                self.assertEqual(request.overrides, overrides)

    def test_thinking_budget_refusals_keep_the_retrieval_and_stage_checks(self) -> None:
        overrides = {"thinking_budget": "off"}
        body = {**MESSAGE, "overrides": overrides}
        for request_fields, state, word in (
            ({**body, "overrides": {**overrides, "fixture_unknown": True}}, "override_not_allowed", "overrides"),
            ({**body, "overrides": {"thinking_budget": None}}, "override_invalid", "thinking_budget"),
            ({**body, "overrides": {"thinking_budget": True}}, "override_invalid", "thinking_budget"),
            ({**body, "stop_after": "retrieve"}, "override_invalid", "thinking_budget"),
            ({**body, "stop_after": "retrieve", "evidence": []}, "invalid_request", "evidence"),
        ):
            with self.subTest(request_fields=request_fields):
                request = _request(request_fields)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assert_refused(state, word):
                    settle(read_evidence(request), reranker=True)

    def test_repair_thinking_changes_only_the_eval_turns_research_config_and_hash(self) -> None:
        baseline = settle(_request(MESSAGE), reranker=True)
        max_tokens = RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        for arm in ("off", 1, max_tokens):
            with self.subTest(arm=arm):
                overrides = {REPAIR_THINKING: arm}
                request = _request({**MESSAGE, "overrides": overrides})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assert_refused("eval_only_field", "overrides"):
                    claim(request, ("reader@example.invalid",), IDENTITY)
                settled = settle(request, reranker=True)
                self.assertEqual(request.overrides, overrides)
                self.assertEqual(settled.thinking_arm, baseline.thinking_arm)
                self.assertEqual(settled.retrieval_config, baseline.retrieval_config)
                self.assertEqual(settled.research_config, {**RESEARCH_CONFIG, REPAIR_THINKING: arm})
                self.assertEqual(
                    turn_hash(settled.retrieval_config, settled.research_config)
                    == turn_hash(baseline.retrieval_config, baseline.research_config),
                    arm == RESEARCH_CONFIG[REPAIR_THINKING],
                )

    def test_repair_thinking_refuses_malformed_values_and_retrieve_under_its_key(self) -> None:
        max_tokens = RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        body = {**MESSAGE, "overrides": {REPAIR_THINKING: "off"}}
        invalid = [
            {**body, "overrides": {REPAIR_THINKING: value}}
            for value in (None, True, 0, max_tokens + 1, 1.0, "unset", "Fictitious private budget")
        ]
        invalid.append({**body, "stop_after": "retrieve"})
        for request_fields in invalid:
            with self.subTest(request_fields=request_fields):
                request = _request(request_fields)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assertRaises(TurnFailure) as refused:
                    settle(request, reranker=True)
                error = refused.exception.to_body()["error"]
                self.assertEqual((error["code"], error["param"]), ("override_invalid", REPAIR_THINKING))

    def test_analysis_repair_changes_only_the_eval_turns_research_config_and_hash(self) -> None:
        """Admit E57 for the eval identity beside retrieved or frozen evidence."""
        for body in (MESSAGE, {**MESSAGE, "evidence": frozen_evidence_fixture()}):
            with self.subTest(frozen="evidence" in body):
                baseline = settle(read_evidence(_request(body)), reranker=True)
                overrides = {ANALYSIS_REPAIR: "on"}
                request = _request({**body, "overrides": overrides})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                settled = settle(read_evidence(request), reranker=True)
                self.assertEqual(request.overrides, overrides)
                self.assertEqual(settled.thinking_arm, baseline.thinking_arm)
                self.assertEqual(settled.retrieval_config, baseline.retrieval_config)
                self.assertEqual(settled.research_config, {**baseline.research_config, **overrides})
                self.assertNotEqual(
                    turn_hash(settled.retrieval_config, settled.research_config),
                    turn_hash(baseline.retrieval_config, baseline.research_config),
                )

    def test_user_claim_cannot_override_analysis_repair(self) -> None:
        """Reserve E57's per-turn override for the eval identity."""
        request = _request({**MESSAGE, "overrides": {ANALYSIS_REPAIR: "on"}})
        with self.assert_refused("eval_only_field", "overrides"):
            claim(request, ("reader@example.invalid",), IDENTITY)

    def test_analysis_repair_refuses_malformed_values_and_retrieve_under_its_key(self) -> None:
        """Name E57's key in an override refusal."""
        for value, stop in ((None, None), (True, None), (1, None), ("fixture-arm", None), ("on", "retrieve")):
            with self.subTest(value=value, stop=stop):
                stage = {} if stop is None else {"stop_after": stop}
                request = _request({**MESSAGE, **stage, "overrides": {ANALYSIS_REPAIR: value}})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assertRaises(TurnFailure) as refused:
                    settle(request, reranker=True)
                error = refused.exception.to_body()["error"]
                self.assertEqual((error["code"], error["param"]), ("override_invalid", ANALYSIS_REPAIR))

    def test_paraphrase_pincite_changes_only_the_eval_turns_research_config_and_hash(self) -> None:
        overrides = {PARAPHRASE_PINCITE: "on"}
        for body in (MESSAGE, {**MESSAGE, "evidence": frozen_evidence_fixture()}):
            with self.subTest(frozen="evidence" in body):
                baseline = settle(read_evidence(_request(body)), reranker=True)
                request = _request({**body, "overrides": overrides})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                settled = settle(read_evidence(request), reranker=True)
                self.assertEqual(settled.thinking_arm, baseline.thinking_arm)
                self.assertEqual(settled.retrieval_config, baseline.retrieval_config)
                self.assertEqual(settled.research_config, {**baseline.research_config, **overrides})
                self.assertNotEqual(
                    turn_hash(settled.retrieval_config, settled.research_config),
                    turn_hash(baseline.retrieval_config, baseline.research_config),
                )
        with self.assert_refused("eval_only_field", "overrides"):
            claim(_request({**MESSAGE, "overrides": overrides}), ("reader@example.invalid",), IDENTITY)

    def test_paraphrase_pincite_refuses_malformed_values_and_retrieve_under_its_key(self) -> None:
        for value, stop in ((None, None), (True, None), (1, None), ("fixture-arm", None), ("on", "retrieve"), ("off", "retrieve")):
            with self.subTest(value=value, stop=stop):
                stage = {} if stop is None else {"stop_after": stop}
                request = _request({**MESSAGE, **stage, "overrides": {PARAPHRASE_PINCITE: value}})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assertRaises(TurnFailure) as refused:
                    settle(request, reranker=True)
                error = refused.exception.to_body()["error"]
                self.assertEqual((error["code"], error["param"]), ("override_invalid", PARAPHRASE_PINCITE))

    def test_sampling_settles_separately_from_retrieval_with_live_or_frozen_evidence(self) -> None:
        overrides = {SAMPLING: "card-instruct@1"}
        for body in (MESSAGE, {**MESSAGE, "evidence": frozen_evidence_fixture()}):
            with self.subTest(frozen="evidence" in body):
                request = _request({**body, "overrides": overrides})
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                settled = settle(read_evidence(request), reranker=True)
                self.assertEqual(settled.retrieval_config, RETRIEVAL_CONFIG)
                self.assertEqual(settled.research_config, {**RESEARCH_CONFIG, **overrides})
                self.assertEqual(request.overrides, overrides)

    def test_instruction_settles_in_research_for_live_and_frozen_eval_turns(self) -> None:
        """Admit the instruction override independently of retrieval."""
        candidate = "legal-instruction-fictitious@1"
        with patch.object(research, "INSTRUCTION_IDS", (*research.INSTRUCTION_IDS, candidate)):
            for body in (MESSAGE, {**MESSAGE, "evidence": frozen_evidence_fixture()}):
                for version_id in research.INSTRUCTION_IDS:
                    with self.subTest(frozen="evidence" in body, version_id=version_id):
                        overrides = {INSTRUCTION: version_id}
                        request = _request({**body, "overrides": overrides})
                        self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                        settled = settle(read_evidence(request), reranker=True)
                        self.assertEqual(settled.retrieval_config, RETRIEVAL_CONFIG)
                        self.assertEqual(settled.research_config, {**RESEARCH_CONFIG, **overrides})
                        self.assertEqual(request.overrides, overrides)

    def test_user_claim_cannot_override_instruction(self) -> None:
        """Reserve the instruction override for the eval identity."""
        request = _request({**MESSAGE, "overrides": {INSTRUCTION: RESEARCH_CONFIG[INSTRUCTION]}})
        with self.assert_refused("eval_only_field", "overrides"):
            claim(request, ("reader@example.invalid",), IDENTITY)

    def test_instruction_refuses_unregistered_ids_non_strings_and_retrieve_under_its_key(self) -> None:
        """Name the instruction in the override refusal."""
        values: tuple[object, ...] = (None, True, 1, [], "legal-instruction-fictitious@1")
        invalid = [{**MESSAGE, "overrides": {INSTRUCTION: value}} for value in values]
        invalid.append({**MESSAGE, "stop_after": "retrieve", "overrides": {INSTRUCTION: RESEARCH_CONFIG[INSTRUCTION]}})
        for body in invalid:
            with self.subTest(body=body):
                request = _request(body)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assert_refused("override_invalid", "instruction"):
                    settle(request, reranker=True)

    def test_release_unit_is_admitted_for_eval_with_live_or_frozen_evidence(self) -> None:
        for body in (MESSAGE, {**MESSAGE, "evidence": frozen_evidence_fixture()}):
            baseline = settle(read_evidence(_request(body)), reranker=True)
            for unit in RELEASE_UNITS:
                with self.subTest(frozen="evidence" in body, unit=unit):
                    overrides = {RELEASE_UNIT: unit}
                    request = _request({**body, "overrides": overrides})
                    self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                    settled = settle(read_evidence(request), reranker=True)
                    self.assertEqual(settled.thinking_arm, baseline.thinking_arm)
                    self.assertEqual(settled.retrieval_config, baseline.retrieval_config)
                    self.assertEqual(settled.research_config, {**baseline.research_config, **overrides})
                    self.assertEqual(
                        turn_hash(settled.retrieval_config, settled.research_config)
                        == turn_hash(baseline.retrieval_config, baseline.research_config),
                        unit == RESEARCH_CONFIG[RELEASE_UNIT],
                    )

    def test_user_claim_cannot_override_release_unit(self) -> None:
        for unit in RELEASE_UNITS:
            with self.subTest(unit=unit), self.assert_refused("eval_only_field", "overrides"):
                claim(_request({**MESSAGE, "overrides": {RELEASE_UNIT: unit}}), ("reader@example.invalid",), IDENTITY)

    def test_release_unit_refuses_invalid_values_and_retrieve_under_its_key(self) -> None:
        invalid_values: tuple[object, ...] = (None, True, 1, [], "fictitious-unit")
        cases = [{**MESSAGE, "overrides": {RELEASE_UNIT: value}} for value in invalid_values]
        cases.extend({**MESSAGE, "stop_after": "retrieve", "overrides": {RELEASE_UNIT: unit}} for unit in RELEASE_UNITS)
        for body in cases:
            with self.subTest(body=body):
                request = _request(body)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assertRaises(TurnFailure) as refused:
                    settle(request, reranker=True)
                error = refused.exception.to_body()["error"]
                self.assertEqual((error["code"], error["param"]), ("override_invalid", RELEASE_UNIT))

    def test_user_claim_cannot_override_sampling(self) -> None:
        request = _request({**MESSAGE, "overrides": {SAMPLING: "card-instruct@1"}})
        with self.assert_refused("eval_only_field", "overrides"):
            claim(request, ("reader@example.invalid",), IDENTITY)

    def test_sampling_refuses_malformed_values_and_retrieve_under_its_key(self) -> None:
        invalid = [{**MESSAGE, "overrides": {SAMPLING: value}} for value in (None, True, 1, "fictitious-sampling@1")]
        invalid.append({**MESSAGE, "stop_after": "retrieve", "overrides": {SAMPLING: "card-instruct@1"}})
        for body in invalid:
            with self.subTest(body=body):
                request = _request(body)
                self.assertEqual(claim(request, (IDENTITY,), IDENTITY), "eval")
                with self.assertRaises(TurnFailure) as refused:
                    settle(request, reranker=True)
                error = refused.exception.to_body()["error"]
                self.assertEqual((error["code"], error["param"]), ("override_invalid", "sampling"))

    def test_repr_has_no_fields_and_the_copy_has_no_token(self) -> None:
        token = "fixture.session.token"
        request = _request({
            **MESSAGE, "history": [{"role": "user", "text": "Fictitious earlier question"}], "kb_ids": ["fixture-kb"],
            "form_request": "Fictitious private revision.",
            "session_token": token, "stop_after": "retrieve", "evidence": {"text": "Fictitious evidence"},
            "overrides": {"pool_cap": 5}, "message_id": "fixture-message_42",
            "generation": "fixture-generation", "parent_message_id": "fixture-parent",
        })
        stripped = request.without_token()
        self.assertIsNot(stripped, request)
        self.assertIsNone(stripped.session_token)
        self.assertEqual(request.session_token, token)
        for field in fields(request):
            with self.subTest(field=field.name):
                value = getattr(request, field.name)
                for rendered in (repr(request), str(request), repr(stripped), str(stripped)):
                    self.assertNotIn(field.name, rendered)
                    self.assertNotIn(str(value), rendered)
                if field.name != "session_token":
                    self.assertEqual(getattr(stripped, field.name), value)
