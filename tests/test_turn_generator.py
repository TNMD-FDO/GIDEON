"""Named sampling sets and streamed request fields for the Legal generator."""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_turn_legs import turn_fixture

from gideon.evaluation.sampling import THINKING_SAMPLING
from gideon.host.models import HardwareProfile, ModelPin, load_models_lock
from gideon.host.render.engine import GENERATOR
from gideon.turn import generator, repair, research
from gideon.turn.prompt import LEGAL_INSTRUCTION_3, PromptProvenance, legal_messages

ROOT = Path(__file__).resolve().parent.parent
QUESTION = "What did the fictitious harbor board decide?"
PROVENANCE = PromptProvenance(("corpus-2099-01-01",), "off")


def generator_pin(profile: HardwareProfile | None) -> ModelPin:
    assert profile is not None, "The hardware profile must exist."
    pin = profile.model(GENERATOR.role)
    assert pin is not None, f"{profile.name} must pin a generator."
    return pin


class TurnGenerator(unittest.TestCase):
    def setUp(self) -> None:
        result = load_models_lock(ROOT / "models.lock")
        assert result.lock is not None, result.errors
        self.lock = result.lock

    def test_each_profile_has_verified_sampling_or_a_known_exclusion(self) -> None:
        trial = generator_pin(self.lock.profile("1x32v-120d"))
        exclusions = {
            trial.repo: "The snapshot was absent from the box at capture time. Read it at trial profile acceptance.",
        }
        covered = set()
        release_id = research.RESEARCH_CONFIG[research.SAMPLING]
        assert research.valid_sampling(release_id)
        for profile in self.lock.profiles:
            pin = generator_pin(profile)
            with self.subTest(profile=profile.name, repository=pin.repo):
                sampling = generator.sampling_for(pin.repo, release_id)
                if pin.repo in exclusions:
                    self.assertIsNone(sampling, exclusions[pin.repo])
                    continue
                assert sampling is not None, f"Read the pinned generation config and add sampling for {pin.repo}."
                covered.add(pin.repo)
                digests = [file.sha256 for file in pin.files if file.path == "generation_config.json"]
                self.assertEqual(
                    digests, [sampling.config_digest],
                    f"Read the pinned generation config and update sampling for {pin.repo}.",
                )
        self.assertEqual(set(generator.GENERATOR_SAMPLING), covered)

    def test_each_repository_holds_every_registered_set_and_sends_its_fields(self) -> None:
        served_name = "fictitious-harbor-model"
        prompt = legal_messages(QUESTION, (), PROVENANCE, version=LEGAL_INSTRUCTION_3, support_level="ok")
        budget = 23
        for repository, entry in generator.GENERATOR_SAMPLING.items():
            with self.subTest(repository=repository):
                self.assertEqual(entry.sets.keys(), set(research.SAMPLING_IDS))
            for set_id in research.SAMPLING_IDS:
                with self.subTest(repository=repository, set_id=set_id):
                    sampling = generator.sampling_for(repository, set_id)
                    assert sampling is not None
                    self.assertEqual(sampling.config_digest, entry.config_digest)
                    fields = entry.sets[set_id]
                    self.assertEqual(sampling.fields, fields)
                    args = served_name, prompt, sampling
                    expected = {
                        "model": served_name, "messages": prompt, "max_tokens": research.RESEARCH_CONFIG["max_tokens"],
                        **fields, "stream": True,
                        "stream_options": {"include_usage": True, "continuous_usage_stats": True},
                    }
                    self.assertEqual(generator.request_body(*args), expected)
                    self.assertEqual(
                        generator.request_body(*args, thinking_off=True),
                        {**expected, "chat_template_kwargs": {"enable_thinking": False}},
                    )
                    self.assertEqual(
                        generator.request_body(*args, thinking_budget=budget), {**expected, "thinking_token_budget": budget},
                    )
                    with self.assertRaises(ValueError):
                        generator.request_body(*args, thinking_off=True, thinking_budget=budget)

    def test_registered_sampling_sets_match_their_digest_pins(self) -> None:
        self.assertEqual(generator.SAMPLING_DIGESTS, {
            set_id: generator.sampling_digest(set_id) for set_id in research.SAMPLING_IDS
        })

    def test_changing_a_sampling_field_requires_a_new_digest(self) -> None:
        set_id = "card-thinking@1"
        repository = generator_pin(self.lock.profile(self.lock.reference)).repo
        entry = generator.GENERATOR_SAMPLING[repository]
        fields = entry.sets[set_id]
        changed = replace(entry, sets={
            **entry.sets, set_id: {**fields, "temperature": fields["temperature"] + 1},
        })
        with patch.object(generator, "GENERATOR_SAMPLING", {**generator.GENERATOR_SAMPLING, repository: changed}):
            self.assertNotEqual(generator.sampling_digest(set_id), generator.SAMPLING_DIGESTS[set_id])

    def test_sampling_lookup_returns_none_for_an_unknown_repository_or_id(self) -> None:
        reference = generator_pin(self.lock.profile(self.lock.reference))
        self.assertIsNone(generator.sampling_for("example/fictitious-harbor-model", "card-thinking@1"))
        self.assertIsNone(generator.sampling_for(reference.repo, "fictitious-sampling@1"))

    def test_release_bodies_match_the_recorded_json_bytes(self) -> None:
        fixture = turn_fixture("sampling-bodies.json")
        release_id = research.RESEARCH_CONFIG[research.SAMPLING]
        assert research.valid_sampling(release_id)
        reference = generator_pin(self.lock.profile(self.lock.reference))
        sampling = generator.sampling_for(reference.repo, release_id)
        assert sampling is not None
        model, messages, budget = fixture["served_model_name"], fixture["messages"], fixture["thinking_budget"]
        count = fixture["repair_count"]
        for arm in ("off", "budget"):
            with self.subTest(arm=arm):
                answer = generator.request_body(
                    model, messages, sampling, thinking_off=arm == "off", thinking_budget=budget if arm == "budget" else None,
                )
                rewrite = repair.request_body(
                    model, messages, sampling, thinking_arm="off" if arm == "off" else budget, count=count,
                )
                self.assertEqual(json.dumps(answer).encode(), fixture["answer"][arm].encode())
                self.assertEqual(json.dumps(rewrite).encode(), fixture["repair"][arm].encode())

    def test_request_reads_the_research_config(self) -> None:
        pin = generator_pin(self.lock.profile(self.lock.reference))
        release_id = research.RESEARCH_CONFIG[research.SAMPLING]
        assert research.valid_sampling(release_id)
        sampling = generator.sampling_for(pin.repo, release_id)
        assert sampling is not None
        prompt = legal_messages(QUESTION, (), PROVENANCE, version=LEGAL_INSTRUCTION_3, support_level="ok")
        baseline = generator.request_body(pin.serve.served_name, prompt, sampling)
        max_tokens = research.RESEARCH_CONFIG["max_tokens"]
        assert type(max_tokens) is int
        changed = max_tokens + 1
        with patch.object(generator, "RESEARCH_CONFIG", {**research.RESEARCH_CONFIG, "max_tokens": changed}):
            self.assertEqual(
                generator.request_body(pin.serve.served_name, prompt, sampling), {**baseline, "max_tokens": changed},
            )
        with (
            patch.object(generator, "RESEARCH_CONFIG", {**research.RESEARCH_CONFIG, "tag_grammar": "fixture-grammar"}),
            self.assertRaisesRegex(ValueError, "tag_grammar"),
        ):
            generator.request_body(pin.serve.served_name, prompt, sampling)

    def test_reference_sampling_matches_evaluation(self) -> None:
        reference = generator_pin(self.lock.profile(self.lock.reference))
        sampling = generator.sampling_for(reference.repo, "card-thinking@1")
        assert sampling is not None
        self.assertEqual(sampling.fields, THINKING_SAMPLING)
