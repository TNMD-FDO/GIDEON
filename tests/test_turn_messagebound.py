"""Legal's message bound and the release artifacts that determine it."""

import ast
import re
import sys
import unittest
from hashlib import sha256
from pathlib import Path

from gideon.host.models import ModelPin, load_models_lock
from gideon.host.render.scoretemplate import SCORE_TEMPLATE_SOURCE
from gideon.turn import messagebound
from gideon.turn.instruction import RETRIEVAL_INSTRUCTION, instructed
from gideon.worker.pipeline import PIPELINES

ROOT = Path(__file__).resolve().parents[1]


def _pinned_window(pin: ModelPin, constant: str) -> tuple[int, str]:
    window = pin.serve.flags.get("max-model-len")
    digest = next((file.sha256 for file in pin.files if file.path == "tokenizer.json"), None)
    if type(window) is not int or digest is None:
        raise AssertionError(f"{pin.repo} lacks a window or tokenizer pin. Revisit {constant}.")
    return window, digest


class ModelWindows(unittest.TestCase):
    def setUp(self) -> None:
        loaded = load_models_lock(ROOT / "models.lock")
        assert loaded.lock is not None, loaded.errors
        self.lock = loaded.lock
        reference = self.lock.profile(self.lock.reference)
        assert reference is not None
        embedder = reference.model("embed")
        assert embedder is not None, "The reference embedder is missing. Revisit EMBEDDER_WINDOWS."
        self.reference_embedder = embedder

    def test_reference_bound_follows_the_stage_switch(self) -> None:
        repository = self.reference_embedder.repo
        self.assertEqual(messagebound.message_bound(repository, stage2=True), 4_000)
        self.assertEqual(messagebound.message_bound(repository, stage2=False), 4_500)

    def test_embedder_rows_match_the_lock_in_both_directions(self) -> None:
        expected = {
            (pin.repo, _pinned_window(pin, "EMBEDDER_WINDOWS"))
            for profile in self.lock.profiles
            if (pin := profile.model("embed")) is not None
        }
        self.assertEqual(
            set(messagebound.EMBEDDER_WINDOWS.items()), expected, "Revisit EMBEDDER_WINDOWS."
        )

    def test_reranker_row_matches_every_pinning_profile(self) -> None:
        expected = {
            (pin.repo, *_pinned_window(pin, "RERANKER_WINDOW"))
            for profile in self.lock.profiles
            if (pin := profile.model("rerank-2")) is not None
        }
        self.assertEqual({messagebound.RERANKER_WINDOW}, expected, "Revisit RERANKER_WINDOW.")

    def test_ratio_tokenizer_matches_every_registered_pipeline(self) -> None:
        repository = messagebound.CHARACTERS_PER_TOKEN_REPOSITORY
        revisit = "Revisit CHARACTERS_PER_TOKEN and CHARACTERS_PER_TOKEN_REPOSITORY."
        self.assertEqual(repository, self.reference_embedder.repo, revisit)
        row = messagebound.EMBEDDER_WINDOWS.get(repository)
        assert row is not None, f"{revisit} Revisit EMBEDDER_WINDOWS for the missing row."
        _, digest = row
        expected = {
            (pipeline.tokenizer.repository, dict(pipeline.tokenizer.files).get("tokenizer.json"))
            for pipeline in PIPELINES.values()
        }
        self.assertEqual({(repository, digest)}, expected, revisit)


class MessageBound(unittest.TestCase):
    def test_the_smaller_available_window_binds(self) -> None:
        embedder_window, chunk_maximum = 10_500, 300  # Fictitious windows and chunk size.
        self.assertEqual(messagebound.calculate_bound(embedder_window, None, chunk_maximum), 5_500)
        self.assertEqual(messagebound.calculate_bound(embedder_window, 9_900, chunk_maximum), 5_000)
        self.assertEqual(messagebound.calculate_bound(embedder_window, 12_300, chunk_maximum), 5_500)

    def test_rounds_a_half_up(self) -> None:
        # A fictitious window leaving exactly 8,250 words before rounding.
        window = 15_000 + messagebound.EMBEDDER_ALLOWANCE
        self.assertEqual(messagebound.calculate_bound(window - 1, None, 300), 8_000)
        self.assertEqual(messagebound.calculate_bound(window, None, 300), 8_500)

    def test_refuses_a_bound_below_one_step(self) -> None:
        with self.assertRaises(ValueError) as caught:
            messagebound.calculate_bound(10_500, 1_500, 1_300)
        self.assertEqual(str(caught.exception), f"0 < {messagebound.ROUNDING_STEP}")

    def test_refuses_an_unlisted_repository(self) -> None:
        repository = "fictitious/unknown-embedder"
        with self.assertRaises(ValueError) as caught:
            messagebound.message_bound(repository, stage2=False)
        self.assertEqual(str(caught.exception), repository)

    def test_chunk_maximum_matches_the_largest_registered_pipeline_maximum(self) -> None:
        expected = max((pipeline.chunk_maximum for pipeline in PIPELINES.values()), default=0)
        self.assertEqual(messagebound.CHUNK_MAXIMUM, expected, "Revisit CHUNK_MAXIMUM.")

    def test_embedder_allowance_covers_its_pinned_prompt_and_end_token(self) -> None:
        prompt = instructed("")
        self.assertEqual(
            messagebound.EMBEDDER_PROMPT_SHA256, sha256(prompt.encode()).hexdigest(),
            "Revisit EMBEDDER_ALLOWANCE and EMBEDDER_PROMPT_SHA256.",
        )
        self.assertLessEqual(
            len(prompt), (messagebound.EMBEDDER_ALLOWANCE - 1) * messagebound.CHARACTERS_PER_TOKEN,
            "Revisit EMBEDDER_ALLOWANCE. Reserve one token for the appended end token.",
        )

    def test_reranker_allowance_covers_its_pinned_rendered_prompt(self) -> None:
        template = (ROOT / SCORE_TEMPLATE_SOURCE).read_bytes()
        revisit = "Revisit RERANKER_ALLOWANCE and RERANKER_PROMPT_SHA256."
        self.assertEqual(
            messagebound.RERANKER_PROMPT_SHA256,
            sha256(RETRIEVAL_INSTRUCTION.encode() + template).hexdigest(),
            revisit,
        )
        prompt = re.sub(r"\A\{#-.*?-#\}\s*", "", template.decode(), flags=re.DOTALL)
        prompt = re.sub(
            r"\{\{ instruction \| default\(.*?\) \}\}", lambda _: RETRIEVAL_INSTRUCTION, prompt
        )
        for role in ("query", "document"):
            expression = (
                "{{ "
                f'messages | selectattr("role", "eq", "{role}") | map(attribute="content") | first'
                " }}"
            )
            prompt = prompt.replace(expression, "")
        prompt = re.sub(r'\{\{ "\\n" -\}\}\s*\Z', "\n", prompt)
        self.assertNotRegex(prompt, r"\{(?:\{|#|%)", revisit)
        self.assertLessEqual(
            len(prompt), messagebound.RERANKER_ALLOWANCE * messagebound.CHARACTERS_PER_TOKEN,
            "Revisit RERANKER_ALLOWANCE.",
        )

    def test_imports_only_the_standard_library(self) -> None:
        tree = ast.parse((ROOT / "gideon/turn/messagebound.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports = [name.name for name in node.names]
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                imports = [node.module or ""]
            else:
                continue
            for name in imports:
                self.assertIn(name.partition(".")[0], sys.stdlib_module_names)
