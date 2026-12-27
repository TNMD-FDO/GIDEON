"""Contracts for the committed models lock and its refusal shapes."""

import json
import os
import re
import subprocess
import unittest
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, fields, is_dataclass
from fractions import Fraction
from pathlib import Path

from test_improvement_triggers import DictHost

from gideon.host.corpus.lockfile import LINE
from gideon.host.engine import CONCURRENT_SESSIONS_CEILING
from gideon.host.images import DIGEST
from gideon.host.models import (
    CORPUS_LINE,
    EMBEDDING_SPACE_ID,
    ENV_NAME,
    FILE_PATH,
    FLAG_NAME,
    FOLLOWS,
    GIGABYTE,
    HF_REPO,
    MODELS_LOCK_FIX,
    PROFILE_NAME,
    REVISION,
    ROLE_NAME,
    SERVICE_NAME,
    AdmittedCard,
    CandidatePin,
    ChunkGuards,
    CotenantReserve,
    EmbeddingSpace,
    GpuRequirements,
    HardwareProfile,
    MemoryRow,
    ModelPin,
    ModelsLock,
    ModelsLockLoadResult,
    PinnedFile,
    ProfileRequirements,
    ServeBaseline,
    UnservedPin,
    load_models_lock,
    load_models_lock_text,
    parse_models_lock,
    render_errors,
    select_profile,
)
from gideon.host.render import parse
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike
from gideon.parse import limits
from gideon.turn.answer import REASONING_END_MARK
from tools.exportboundary import absent_from_export

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "models.lock"
FAKE_REVISION = "a" * 40
FAKE_DIGEST = "sha256:" + "b" * 64

GUARDS = """    chunk_guards:
      serving_ceiling_million_chunks: 5
      build_refusal_million_chunks: 3
      resident_bytes_per_chunk: 1300
"""

GPU_CARD = """          - model: Example GPU
            architecture: Example
            compute_capability: "1.0"
"""
GPU_CARDS = f"        cards:\n{GPU_CARD}"
GPU_PATH = "profiles.2x96v-256d.requires.gpu"

VALID = f"""version: 1
reference: 2x96v-256d
profiles:
  2x96v-256d:
    requires:
      platform: x86_64
      gpu:
        count: 2
        vram_gb: 96
{GPU_CARDS}      dram_gb: 256
      data_volume_gb: 4000
    memory:
      caddy:
        gb: 1
      prometheus:
        gb: 2
      node-exporter:
        gb: 1
      grafana:
        gb: 3
      postgres:
        gb: 20
      qdrant:
        gb: 7
      open-webui:
        gb: 4
      gideon-generator:
        gb: 32
        role: generator
      searxng:
        gb: 1
      dcgm-exporter:
        gb: 2
      postgres-exporter:
        gb: 1
      cadvisor:
        gb: 5
      blackbox-exporter:
        gb: 1
      gideon-api:
        gb: 1
      gideon-worker:
        gb: 12
{GUARDS}    models:
      generator:
        repo: example/fixture
        revision: "{FAKE_REVISION}"
        gpu: 0
        serve:
          served_name: gideon-generator
          env:
            VLLM_USE_DEEP_GEMM: "0"
            HF_HUB_OFFLINE: "1"
            HF_HOME: /data/models
          flags:
            max-model-len: 262144
            max-num-seqs: 96
            max-num-batched-tokens: 8192
            enable-chunked-prefill: true
            long-prefill-token-threshold: 4096
            scheduling-policy: priority
            kv-cache-dtype: fp8
            gpu-memory-utilization: 0.92
            reasoning-parser: qwen3
        files:
          config.json:
            sha256: {FAKE_DIGEST}
            size: 1
          nested/tokenizer.json:
            sha256: {FAKE_DIGEST}
            size: 0
"""

SPACE = f"""    embedding_space:
      id: example-space-17
      role: generator
      revision: "{FAKE_REVISION}"
      dimensions: 17
"""
VALID_WITH_SPACE = VALID.replace("    models:\n", SPACE + "    models:\n")
RESERVE = """    cotenant_reserve_gb:
      0: 3
      1: 5
"""
VALID_WITH_RESERVE = VALID.replace("    memory:\n", RESERVE + "    memory:\n", 1)
CANDIDATE = f"""candidates:
  alternate-embed:
    role: embed
    repo: example/candidate
    revision: "{FAKE_REVISION}"
    serve:
      served_name: alternate-embed
      env:
        HF_HOME: /data/models
      flags:
        max-model-len: 1024
    files:
      config.json:
        sha256: {FAKE_DIGEST}
        size: 1
      nested/tokenizer.json:
        sha256: {FAKE_DIGEST}
        size: 0
"""
UNSERVED = f"""unserved:
  example-parser:
    repo: example/parser
    revision: "{FAKE_REVISION}"
    follows: example-main
    files:
      config.json:
        sha256: {FAKE_DIGEST}
        size: 1
      nested/model.bin:
        sha256: {FAKE_DIGEST}
        size: 0
"""


class FakeHost:
    """Minimal file-backed Host for read-path refusal tests."""

    def __init__(self, *, files: Mapping[str, str] | None = None, error: BaseException | None = None) -> None:
        self.files = dict(files or {})
        self.error = error

    def run(
        self,
        argv: Command,
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, input, cwd, env, timeout, passthrough
        return subprocess.CompletedProcess(list(argv), 127, "", "")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        if self.error is not None:
            raise self.error
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(self, path: PathLike, text: str, *, encoding: str = "utf-8", mode: int = 0o644) -> None:
        del encoding, mode
        self.files[os.fspath(path)] = text

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        raise NotImplementedError

    def mkdir(self, path: PathLike, *, mode: int = 0o755, parents: bool = False, exist_ok: bool = False) -> None:
        raise NotImplementedError

    def geteuid(self) -> int:
        return 0


def load_text(text: str) -> ModelsLockLoadResult:
    return load_models_lock_text(text)


def embedding_space_problems(lock: ModelsLock) -> list[str]:
    """Report each space whose recorded revision differs from its role's pin."""

    problems: list[str] = []
    for profile in lock.profiles:
        space = profile.embedding_space
        if space is None:
            continue
        pin = profile.model(space.role)
        assert pin is not None
        if space.revision != pin.revision:
            problems.append(
                f"Profile '{profile.name}': embedding_space '{space.id}' was typed "
                f"for revision '{space.revision}', but role '{space.role}' is pinned "
                f"at '{pin.revision}'. Move the id and the block's revision together."
            )
    return problems


class CommittedLock(unittest.TestCase):
    def test_parse_memory_rows_cover_each_container_backstop(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        for profile in result.lock.profiles:
            for name in parse.parse_service_names():
                with self.subTest(profile=profile.name, service=name):
                    row = profile.memory_row(name)
                    assert row is not None
                    self.assertIsNone(row.role)
                    self.assertGreater(
                        row.gb * GIGABYTE,
                        limits.MEMORY_BYTES + parse.PARSE_SCRATCH_BYTES + parse.PARSE_SHM_BYTES,
                    )

    def test_reference_profile_uses_the_default_corpus_line(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, result.errors)
        assert result.lock is not None and result.document is not None
        profiles = result.document["profiles"]
        assert isinstance(profiles, Mapping)
        raw = profiles[result.lock.reference]
        assert isinstance(raw, Mapping)
        self.assertNotIn("corpus_line", raw)

    def test_trial_profile_names_its_corpus_line(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, result.errors)
        assert result.lock is not None and result.document is not None
        profile = result.lock.profile("1x32v-120d")
        assert profile is not None
        profiles = result.document["profiles"]
        assert isinstance(profiles, Mapping)
        raw = profiles[profile.name]
        assert isinstance(raw, Mapping)
        self.assertIn("corpus_line", raw)
        self.assertEqual(raw["corpus_line"], profile.corpus_line)

    def test_chunk_guards_fit_each_profiles_memory_and_ceiling(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        for profile in result.lock.profiles:
            with self.subTest(profile=profile.name):
                qdrant = profile.memory_row("qdrant")
                self.assertIsNotNone(qdrant)
                assert qdrant is not None
                guards = profile.chunk_guards
                for field in fields(guards):
                    value = getattr(guards, field.name)
                    self.assertIs(type(value), int)
                    self.assertGreater(value, 0)
                self.assertLessEqual(
                    guards.serving_ceiling_million_chunks,
                    qdrant.gb * GIGABYTE // (guards.resident_bytes_per_chunk * 1_000_000),
                )
                self.assertLessEqual(
                    guards.build_refusal_million_chunks,
                    guards.serving_ceiling_million_chunks * 2 // 3,
                )
                self.assertEqual(guards.serving_ceiling_chunks, guards.serving_ceiling_million_chunks * 1_000_000)
                self.assertEqual(guards.build_refusal_chunks, guards.build_refusal_million_chunks * 1_000_000)

    def test_client_reserve_and_widest_batch_fit_each_generator_cap(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None and result.document is not None
        profiles_document = result.document["profiles"]
        assert isinstance(profiles_document, Mapping)
        for profile in result.lock.profiles:
            with self.subTest(profile=profile.name):
                profile_document = profiles_document[profile.name]
                assert isinstance(profile_document, Mapping)
                self.assertIn("client_reserve_seqs", profile_document)
                self.assertEqual(profile.client_reserve_seqs, profile_document["client_reserve_seqs"])
                generator = profile.model("generator")
                self.assertIsNotNone(generator)
                assert generator is not None
                cap = generator.serve.flags["max-num-seqs"]
                self.assertIs(type(cap), int)
                assert isinstance(cap, int)
                self.assertLessEqual(CONCURRENT_SESSIONS_CEILING + profile.client_reserve_seqs, cap)

    def test_committed_reserves_and_model_budgets_fit_each_card(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None and result.document is not None
        profiles_document = result.document["profiles"]
        assert isinstance(profiles_document, Mapping)
        for profile in result.lock.profiles:
            with self.subTest(profile=profile.name):
                profile_document = profiles_document[profile.name]
                assert isinstance(profile_document, Mapping)
                reserve_document = profile_document.get("cotenant_reserve_gb")
                self.assertIsInstance(reserve_document, Mapping)
                assert isinstance(reserve_document, Mapping)
                positions = set(range(profile.requires.gpu.count))
                self.assertEqual(set(reserve_document), positions)
                self.assertEqual({row.gpu for row in profile.cotenant_reserve}, positions)
                fractions: dict[int, list[Fraction]] = {position: [] for position in positions}
                for model in profile.models:
                    with self.subTest(role=model.role):
                        self.assertIn("gpu-memory-utilization", model.serve.flags)
                        value = model.serve.flags["gpu-memory-utilization"]
                        self.assertNotIsInstance(value, bool)
                        fraction = Fraction(str(value))
                        self.assertGreater(fraction, 0)
                        self.assertLessEqual(fraction, 1)
                        fractions[model.gpu].append(fraction)
                for position in positions:
                    reserve = profile.cotenant_reserve_gb(position)
                    self.assertEqual(reserve, reserve_document[position])
                    self.assertLessEqual(
                        sum(fractions[position], Fraction()) * profile.requires.gpu.vram_gb
                        + reserve,
                        profile.requires.gpu.vram_gb,
                    )

    def test_committed_kv_cache_bounds_are_below_each_model_budget(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        for profile in result.lock.profiles:
            card_bytes = profile.requires.gpu.vram_gb * GIGABYTE
            for model in profile.models:
                flags = model.serve.flags
                if "kv-cache-memory-bytes" not in flags:
                    continue
                with self.subTest(profile=profile.name, role=model.role):
                    bound = flags["kv-cache-memory-bytes"]
                    self.assertIs(type(bound), int)
                    assert isinstance(bound, int)
                    budget = Fraction(str(flags["gpu-memory-utilization"])) * card_bytes
                    self.assertLess(bound, budget)

    def test_gpu_one_budget_matches_shared_ledger(self) -> None:
        if absent_from_export("docs/box-ledger.md", ROOT):
            self.skipTest("shared GPU memory record is absent from the exported tree")
        text = (ROOT / "docs/box-ledger.md").read_text(encoding="utf-8")
        row = text.split("| GIDEON's plan", 1)[1].split("\n", 1)[0]
        match = re.search(r"([0-9]+) GB co-tenant reserve on GPU ([0-9]+)", row)
        self.assertIsNotNone(match)
        assert match is not None
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        profile = result.lock.profile(result.lock.reference)
        assert profile is not None
        position = int(match.group(2))
        reserve = profile.cotenant_reserve_gb(position)
        self.assertEqual(reserve, int(match.group(1)))
        total_match = re.search(r"([0-9]+) GB on the card as built", row)
        self.assertIsNotNone(total_match)
        assert total_match is not None
        fractions = sum(
            (Fraction(str(model.serve.flags["gpu-memory-utilization"]))
             for model in profile.models if model.gpu == position),
            Fraction(),
        )
        self.assertEqual(round(fractions * profile.requires.gpu.vram_gb + reserve), int(total_match.group(1)))

    def test_committed_lock_has_exact_release_facts_and_grammar_pins(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        self.assertIsInstance(result.lock, ModelsLock)
        assert result.lock is not None
        self.assertEqual(result.lock.version, 1)
        self.assertEqual(result.lock.reference, "2x96v-256d")
        self.assertEqual(len(result.lock.profiles), 2)
        self.assertEqual(result.lock.candidates, ())
        self.assertIsNone(result.lock.candidate("alternate-embed"))
        assert result.document is not None
        self.assertNotIn("candidates", result.document)

        profile = result.lock.profile(result.lock.reference)
        assert profile is not None
        self.assertEqual(profile.name, result.lock.reference)
        self.assertEqual(
            profile.requires,
            ProfileRequirements(
                platform="x86_64",
                gpu=GpuRequirements(
                    cards=(AdmittedCard("NVIDIA RTX PRO 6000 Blackwell", "Blackwell", "12.0"),),
                    count=2,
                    vram_gb=96,
                ),
                dram_gb=256,
                data_volume_gb=4000,
            ),
        )
        self.assertTrue(profile.memory)
        names = [row.service for row in profile.memory]
        self.assertEqual(len(names), len(set(names)))
        for row in profile.memory:
            with self.subTest(service=row.service):
                self.assertIs(type(row.gb), int)
                self.assertGreater(row.gb, 0)
                if row.role is not None:
                    self.assertIsNotNone(profile.model(row.role))
        self.assertEqual(profile.memory_row("gideon-generator"), MemoryRow("gideon-generator", 32, "generator"))
        self.assertIsNone(profile.memory_row("missing-service"))
        self.assertEqual(profile.chunk_guards, ChunkGuards(90, 60, 1200))
        self.assertEqual({pin.role for pin in profile.models}, {"generator", "embed", "rerank-2"})
        model = profile.model("generator")
        self.assertIsNotNone(model)
        assert model is not None
        self.assertEqual(model.role, "generator")
        self.assertEqual(model.gpu, 0)
        self.assertEqual(model.serve.served_name, "gideon-generator")
        self.assertEqual(
            dict(model.serve.env),
            {"VLLM_USE_DEEP_GEMM": "0", "HF_HUB_OFFLINE": "1", "HF_HOME": "/data/models"},
        )
        self.assertEqual(
            dict(model.serve.flags),
            {
                "max-model-len": 262144,
                "max-num-seqs": 96,
                "max-num-batched-tokens": 8192,
                "enable-chunked-prefill": True,
                "long-prefill-token-threshold": 4096,
                "scheduling-policy": "priority",
                "kv-cache-dtype": "fp8",
                "gpu-memory-utilization": 0.92,
                "reasoning-parser": "qwen3",
                "no-enable-prefix-caching": True,
                "no-enable-extensible-kv-cache": True,
            },
        )

        self.assertIsNotNone(HF_REPO.fullmatch(model.repo))
        self.assertIsNotNone(REVISION.fullmatch(model.revision))
        paths = [file.path for file in model.files]
        self.assertEqual(paths, sorted(paths))
        for file in model.files:
            with self.subTest(path=file.path):
                self.assertIsNotNone(FILE_PATH.fullmatch(file.path))
                self.assertIsNotNone(DIGEST.fullmatch(file.sha256))
                self.assertGreaterEqual(file.size, 0)

        embed = profile.model("embed")
        assert embed is not None
        self.assertEqual(
            dict(embed.serve.flags),
            {
                "runner": "pooling",
                "convert": "embed",
                "dtype": "bfloat16",
                "max-model-len": 8192,
                "no-enable-chunked-prefill": True,
                "gpu-memory-utilization": 0.25,
                "kv-cache-memory-bytes": 6_039_797_760,
                "hf-overrides": '{"matryoshka_dimensions": [1024]}',
                "pooler-config": '{"dimensions": 1024}',
            },
        )
        self.assertIs(type(embed.serve.flags["kv-cache-memory-bytes"]), int)

    def test_trial_profile_has_exact_release_facts(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        profile = result.lock.profile("1x32v-120d")
        assert profile is not None
        self.assertEqual(
            profile.requires,
            ProfileRequirements(
                platform="x86_64",
                gpu=GpuRequirements(
                    cards=(
                        AdmittedCard("NVIDIA RTX PRO 4500 Blackwell", "Blackwell", "12.0"),
                        AdmittedCard("NVIDIA GeForce RTX 5090", "Blackwell", "12.0"),
                    ),
                    count=1,
                    vram_gb=32,
                ),
                dram_gb=120,
                data_volume_gb=600,
            ),
        )
        self.assertEqual(profile.corpus_line, "scotus")
        self.assertEqual(profile.cotenant_reserve_gb(0), 0)
        self.assertEqual(profile.client_reserve_seqs, 5)
        self.assertEqual(profile.chunk_guards, ChunkGuards(3, 2, 1200))
        self.assertEqual(profile.memory_row("qdrant"), MemoryRow("qdrant", 4, None))
        self.assertEqual(profile.memory_row("gideon-generator"), MemoryRow("gideon-generator", 12, "generator"))
        self.assertEqual(profile.memory_row("gideon-embed"), MemoryRow("gideon-embed", 3, "embed"))
        reference = result.lock.profile(result.lock.reference)
        assert reference is not None
        self.assertEqual(
            [row.service for row in profile.memory],
            [row.service for row in reference.memory if row.service != "gideon-rerank-2"],
        )
        self.assertEqual({pin.role for pin in profile.models}, {"generator", "embed"})
        generator = profile.model("generator")
        embed = profile.model("embed")
        assert generator is not None and embed is not None
        self.assertEqual(generator.serve.served_name, "gideon-generator")
        self.assertEqual(embed.serve.served_name, "gideon-embed")
        for model in profile.models:
            with self.subTest(role=model.role):
                self.assertEqual(model.gpu, 0)
                self.assertEqual(dict(model.serve.env), {"HF_HUB_OFFLINE": "1", "HF_HOME": "/data/models"})
                self.assertIsNotNone(HF_REPO.fullmatch(model.repo))
                self.assertIsNotNone(REVISION.fullmatch(model.revision))
                self.assertTrue(model.files)
                paths = [file.path for file in model.files]
                self.assertEqual(paths, sorted(paths))
                for file in model.files:
                    with self.subTest(path=file.path):
                        self.assertIsNotNone(FILE_PATH.fullmatch(file.path))
                        self.assertIsNotNone(DIGEST.fullmatch(file.sha256))
                        self.assertGreaterEqual(file.size, 0)
        self.assertNotIn("VLLM_USE_DEEP_GEMM", generator.serve.env)
        self.assertEqual(
            dict(generator.serve.flags),
            {
                "max-model-len": 262144,
                "max-num-seqs": 20,
                "max-num-batched-tokens": 8192,
                "enable-chunked-prefill": True,
                "long-prefill-token-threshold": 4096,
                "scheduling-policy": "priority",
                "gpu-memory-utilization": 0.7709,
                "reasoning-parser": "gemma4",
                "no-enable-prefix-caching": True,
                "no-enable-extensible-kv-cache": True,
            },
        )
        self.assertEqual(
            dict(embed.serve.flags),
            {
                "runner": "pooling",
                "convert": "embed",
                "dtype": "bfloat16",
                "max-model-len": 4096,
                "no-enable-chunked-prefill": True,
                "gpu-memory-utilization": 0.1491,
                "kv-cache-memory-bytes": 604328510,
                "hf-overrides": '{"matryoshka_dimensions": [1024]}',
                "pooler-config": '{"dimensions": 1024}',
            },
        )
        self.assertIs(type(embed.serve.flags["kv-cache-memory-bytes"]), int)
        space = profile.embedding_space
        assert space is not None
        self.assertEqual(space.id, "qwen3-embedding-0-6b-1024-bf16")
        self.assertEqual(space.dimensions, 1024)
        self.assertEqual(space.role, "embed")

    def test_reference_reranker_baseline_and_memory_fit_its_pin(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        profile = result.lock.profile(result.lock.reference)
        assert profile is not None
        reranker = profile.model("rerank-2")
        assert reranker is not None
        self.assertIsNotNone(HF_REPO.fullmatch(reranker.repo))
        self.assertIsNotNone(REVISION.fullmatch(reranker.revision))
        self.assertTrue(reranker.files)
        for file in reranker.files:
            with self.subTest(file=file.path):
                self.assertIsNotNone(FILE_PATH.fullmatch(file.path))
                self.assertIsNotNone(DIGEST.fullmatch(file.sha256))
                self.assertGreaterEqual(file.size, 0)

        baseline = reranker.serve
        self.assertEqual(set(baseline.env), {"HF_HOME", "HF_HUB_OFFLINE"})
        self.assertEqual(baseline.env["HF_HUB_OFFLINE"], "1")
        flags = baseline.flags
        self.assertEqual(set(flags), {
            "runner", "convert", "dtype", "hf-overrides", "chat-template", "max-model-len",
            "no-enable-chunked-prefill", "gpu-memory-utilization", "kv-cache-memory-bytes",
        })
        self.assertEqual(flags["runner"], "pooling")
        self.assertEqual(flags["convert"], "classify")
        self.assertEqual(flags["dtype"], "bfloat16")
        self.assertIs(flags["no-enable-chunked-prefill"], True)
        overrides_text = flags["hf-overrides"]
        assert isinstance(overrides_text, str)
        overrides = json.loads(overrides_text)
        self.assertEqual(set(overrides), {
            "architectures", "classifier_from_token", "is_original_qwen3_reranker",
        })
        self.assertIs(overrides["is_original_qwen3_reranker"], True)

        # Read the model's cache geometry from the lock's documented byte basis.
        comment = LOCK.read_text().split(f"\n      {reranker.role}:\n", 1)[1].split("\n        serve:", 1)[0]
        basis = re.search(r"([\d,]+) bytes per token for this model", comment)
        assert basis is not None
        bytes_per_token = int(basis[1].replace(",", ""))
        window = flags["max-model-len"]
        bound = flags["kv-cache-memory-bytes"]
        assert type(window) is int and type(bound) is int
        windows, remainder = divmod(bound, window * bytes_per_token)
        self.assertGreater(windows, 0)
        self.assertEqual(remainder, 0)
        card_bytes = profile.requires.gpu.vram_gb * GIGABYTE
        self.assertLess(bound, Fraction(str(flags["gpu-memory-utilization"])) * card_bytes)
        row = profile.memory_row(baseline.served_name)
        assert row is not None
        self.assertEqual(row.role, reranker.role)

    def test_only_the_reference_pins_the_reranker(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        reference = result.lock.profile(result.lock.reference)
        trial = result.lock.profile("1x32v-120d")
        assert reference is not None and trial is not None
        self.assertEqual(tuple(pin.role for pin in reference.models), ("generator", "embed", "rerank-2"))
        self.assertEqual(tuple(pin.role for pin in trial.models), ("generator", "embed"))
        reranker = reference.model("rerank-2")
        assert reranker is not None
        self.assertIsNone(trial.memory_row(reranker.serve.served_name))

    def test_generator_forced_reasoning_end_matches_the_parser_and_content_mark(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        for profile in result.lock.profiles:
            with self.subTest(profile=profile.name):
                generator = profile.model("generator")
                assert generator is not None
                flags = generator.serve.flags
                if "reasoning-config" not in flags:
                    continue
                self.assertEqual(profile.name, result.lock.reference)
                self.assertEqual(flags["reasoning-parser"], "qwen3")
                value = flags["reasoning-config"]
                self.assertIsInstance(value, str)
                assert isinstance(value, str)
                config = json.loads(value)
                self.assertIsInstance(config, dict)
                self.assertEqual(set(config), {"reasoning_end_str"})
                end = config["reasoning_end_str"]
                self.assertIsInstance(end, str)
                self.assertTrue(end.endswith(REASONING_END_MARK))

    def test_committed_unserved_models_are_held_by_grammar(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        self.assertTrue(result.lock.unserved)
        for pin in result.lock.unserved:
            with self.subTest(name=pin.name):
                self.assertIsNotNone(ROLE_NAME.fullmatch(pin.name))
                self.assertIsNotNone(HF_REPO.fullmatch(pin.repo))
                self.assertIsNotNone(FOLLOWS.fullmatch(pin.follows))
                self.assertTrue(pin.files)
                for file in pin.files:
                    self.assertIsNotNone(FILE_PATH.fullmatch(file.path))
                    self.assertIsNotNone(DIGEST.fullmatch(file.sha256))
                    self.assertGreaterEqual(file.size, 0)

    def test_every_committed_revision_is_a_full_commit(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        revisions = [
            *(
                (f"{profile.name}.{model.role}", model.revision)
                for profile in result.lock.profiles
                for model in profile.models
            ),
            *(
                (f"{profile.name}.embedding_space", profile.embedding_space.revision)
                for profile in result.lock.profiles
                if profile.embedding_space is not None
            ),
            *((f"candidates.{pin.name}", pin.revision) for pin in result.lock.candidates),
            *((f"unserved.{pin.name}", pin.revision) for pin in result.lock.unserved),
        ]
        for name, revision in revisions:
            with self.subTest(pin=name):
                self.assertIsNotNone(REVISION.fullmatch(revision))

    def test_committed_embedding_space_matches_its_model_flags(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        for profile in result.lock.profiles:
            with self.subTest(profile=profile.name):
                space = profile.embedding_space
                self.assertIsNotNone(space)
                assert space is not None
                self.assertIsNotNone(EMBEDDING_SPACE_ID.fullmatch(space.id))
                pin = profile.model(space.role)
                self.assertIsNotNone(pin)
                assert pin is not None
                self.assertEqual(space.role, "embed")
                self.assertIs(type(space.dimensions), int)
                self.assertGreater(space.dimensions, 0)
                self.assertTrue(pin.serve.served_name)
                self.assertIn("HF_HOME", pin.serve.env)
                self.assertTrue(pin.files)
                hf_overrides = pin.serve.flags["hf-overrides"]
                pooler_config = pin.serve.flags["pooler-config"]
                self.assertIsInstance(hf_overrides, str)
                self.assertIsInstance(pooler_config, str)
                assert isinstance(hf_overrides, str) and isinstance(pooler_config, str)
                self.assertEqual(json.loads(hf_overrides)["matryoshka_dimensions"], [space.dimensions])
                self.assertEqual(json.loads(pooler_config)["dimensions"], space.dimensions)

    def test_committed_embedding_space_is_typed_for_its_pin(self) -> None:
        result = load_models_lock(LOCK)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        self.assertEqual(embedding_space_problems(result.lock), [])

    def test_embed_pin_moved_under_an_unmoved_block_fails_the_check(self) -> None:
        text = VALID_WITH_SPACE.replace(
            f'        revision: "{FAKE_REVISION}"\n',
            f'        revision: "{"c" * 40}"\n',
            1,
        )
        result = load_text(text)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        profile = result.lock.profiles[0]
        space = profile.embedding_space
        assert space is not None
        pin = profile.model(space.role)
        assert pin is not None
        problems = embedding_space_problems(result.lock)
        self.assertEqual(len(problems), 1)
        for value in (profile.name, space.id, space.revision, pin.revision):
            self.assertIn(value, problems[0])

    def test_models_dataclasses_are_frozen_and_slotted(self) -> None:
        card = AdmittedCard("Example GPU", "Example", "1.0")
        gpu = GpuRequirements((card,), 1, 1)
        requirements = ProfileRequirements("x86_64", gpu, 1, 1)
        for value in (
            PinnedFile("config.json", FAKE_DIGEST, 1),
            ServeBaseline("example", {}, {}),
            ModelPin("generator", "example/fixture", FAKE_REVISION, 0, ServeBaseline("example", {}, {}), ()),
            CandidatePin("alternate-embed", "embed", "example/candidate", FAKE_REVISION, ServeBaseline("example", {}, {}), ()),
            card,
            gpu,
            requirements,
            MemoryRow("example-service", 1, None),
            ChunkGuards(5, 3, 1300),
            CotenantReserve(0, 3),
            EmbeddingSpace("example-space", "generator", 17, FAKE_REVISION),
            HardwareProfile("2x1v-1d", requirements, (MemoryRow("example-service", 1, None),), (), ChunkGuards(5, 3, 1300)),
            ModelsLock(1, "2x1v-1d", ()),
        ):
            self.assertTrue(is_dataclass(value))
            self.assertTrue(hasattr(value, "__slots__"))
            field = fields(value)[0]
            with self.assertRaises(FrozenInstanceError):
                setattr(value, field.name, getattr(value, field.name))

    def test_gpu_model_matches_card_name_and_one_space_edition(self) -> None:
        """Editions of one card match, while different names refuse."""

        card = AdmittedCard(
            architecture="Example",
            compute_capability="1.0",
            model="Example Card 1000",
        )
        cases = (
            ("Example Card 1000", True),
            ("Example Card 1000 Server Edition", True),
            ("Example Card", False),
            ("Example Card 1000D", False),
            ("Other Example Card 1000", False),
            ("Example Card 1000  Server Edition", False),
        )
        for reported, expected in cases:
            with self.subTest(reported=reported):
                self.assertEqual(card.matches(reported), expected)

    def test_parse_then_load_split(self) -> None:
        parsed = parse_models_lock(VALID)
        self.assertFalse(parsed.ok)
        self.assertIsNotNone(parsed.document)
        self.assertIsNone(parsed.lock)
        loaded = load_models_lock_text(VALID)
        self.assertTrue(loaded.ok)
        self.assertIsNotNone(loaded.lock)

    def test_select_profile_returns_problem_with_available_profiles(self) -> None:
        result = load_models_lock_text(VALID)
        assert result.lock is not None
        selected = select_profile(result.lock, "9x9v-9d")
        self.assertIsInstance(selected, Problem)
        assert isinstance(selected, Problem)
        self.assertIn("9x9v-9d", selected.problem)
        self.assertIn("2x96v-256d", selected.problem)
        self.assertIn("hardware_profile", selected.fix)
        self.assertIn("2x96v-256d", selected.fix)


class Refusals(unittest.TestCase):
    def test_fix_restores_from_the_tag_and_points_to_the_lock_section(self) -> None:
        self.assertEqual(
            MODELS_LOCK_FIX,
            "Restore models.lock from the installed release tag; "
            "a change to it is a pull request; consult docs/runbooks/release-files.md §4.",
        )
        self.assertNotIn("Edit", MODELS_LOCK_FIX)
        runbook = Path("docs/runbooks/release-files.md").read_text(encoding="utf-8")
        self.assertIn("\n## 4. `models.lock`\n", runbook)

    def test_read_and_parse_failures_each_report_one_fix(self) -> None:
        path = "/fictitious/models.lock"
        cases: tuple[tuple[str | None, BaseException | None, str], ...] = (
            (None, None, "missing"),
            (None, PermissionError(path), "permissions"),
            (None, OSError("read failure"), "unreadable"),
            (None, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), "UTF-8"),
            ("", None, "empty"),
            ("[]", None, "root must be a mapping"),
            ("version: [", None, "YAML parse error"),
            ("version: 1\nversion: 1\n", None, "duplicate mapping key"),
        )
        for text, error, reason in cases:
            with self.subTest(text=text, error=error):
                host = DictHost(
                    files={} if text is None else {path: text},
                    errors={} if error is None else {path: error},
                )
                result = load_models_lock(path, host=host)
                self.assertFalse(result.ok)
                self.assertIsNone(result.lock)
                finding, = result.errors
                self.assertIsNone(finding.key_path)
                self.assertIn(reason, finding.problem)
                self.assertEqual(finding.fix, MODELS_LOCK_FIX)
                self.assertTrue(render_errors(result.errors).endswith(f"Fix: {finding.fix}"))

    def test_models_has_one_lock_fix(self) -> None:
        source = Path("gideon/host/models.py").read_text(encoding="utf-8")
        names = re.findall(r"^(\w+_FIX)\s*(?::[^=\n]+)?=", source, re.MULTILINE)
        self.assertEqual(names, ["MODELS_LOCK_FIX"])

    def test_corpus_line_grammar_and_default(self) -> None:
        absent = load_models_lock_text(VALID)
        assert absent.lock is not None
        self.assertIsNone(absent.lock.profiles[0].corpus_line)
        for value in ("scotus", "trial-2", "2-courts"):
            with self.subTest(valid=value):
                result = load_models_lock_text(VALID.replace("    requires:\n", f"    corpus_line: {value}\n    requires:\n"))
                self.assertTrue(result.ok, result.errors)
                assert result.lock is not None
                self.assertEqual(result.lock.profiles[0].corpus_line, value)
        for raw in ('""', "null", "true", "7", "Trial", "two--words", "-trial", "trial-", "two_words", "two words", "default"):
            with self.subTest(invalid=raw):
                result = load_models_lock_text(VALID.replace("    requires:\n", f"    corpus_line: {raw}\n    requires:\n"))
                self.assertFalse(result.ok)
                errors = [error for error in result.errors if error.key_path and error.key_path.endswith(".corpus_line")]
                self.assertTrue(errors, result.errors)
                for error in errors:
                    self.assertIn("docs/runbooks/release-files.md §4", error.fix)
                if raw == "default":
                    self.assertEqual(errors[0].fix, MODELS_LOCK_FIX)

    def test_corpus_line_grammar_matches_lockfiles(self) -> None:
        self.assertEqual(CORPUS_LINE.pattern, LINE.pattern)
        self.assertEqual(CORPUS_LINE.flags, LINE.flags)

    def assert_refused(self, text: str, fragment: str, *, key_path: str | None = None) -> None:
        result = load_text(text)
        self.assertIsNone(result.lock)
        self.assertTrue(result.errors)
        self.assertTrue(any(fragment in error.problem for error in result.errors), result.errors)
        if key_path is not None:
            self.assertIn(key_path, [error.key_path for error in result.errors])
        for error in result.errors:
            self.assertEqual(error.fix, MODELS_LOCK_FIX)
        self.assertEqual(render_errors(result.errors).count("Fix:"), len(result.errors))

    def assert_space_refused(self, text: str, fragment: str, key_path: str) -> None:
        self.assert_refused(text, fragment, key_path=key_path)
        result = load_text(text)
        self.assertTrue(all(error.fix == MODELS_LOCK_FIX for error in result.errors))

    def test_candidate_loads_with_nested_file(self) -> None:
        result = load_text(VALID + CANDIDATE)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        self.assertEqual(len(result.lock.candidates), 1)
        candidate = result.lock.candidate("alternate-embed")
        self.assertIsInstance(candidate, CandidatePin)
        assert candidate is not None
        self.assertEqual(candidate.name, "alternate-embed")
        self.assertEqual(candidate.role, "embed")
        self.assertEqual(candidate.repo, "example/candidate")
        self.assertEqual(candidate.revision, FAKE_REVISION)
        self.assertEqual(candidate.serve.served_name, "alternate-embed")
        self.assertEqual(candidate.serve.env, {"HF_HOME": "/data/models"})
        self.assertEqual(candidate.serve.flags, {"max-model-len": 1024})
        self.assertEqual(candidate.files, (
            PinnedFile("config.json", FAKE_DIGEST, 1),
            PinnedFile("nested/tokenizer.json", FAKE_DIGEST, 0),
        ))
        self.assertIsNone(result.lock.candidate("missing"))
        empty = load_text(VALID + "candidates: {}\n")
        self.assertTrue(empty.ok, render_errors(empty.errors))
        assert empty.lock is not None
        self.assertEqual(empty.lock.candidates, ())

    def test_candidate_shape_refusals(self) -> None:
        path = "candidates.alternate-embed"
        no_serve = CANDIDATE[:CANDIDATE.index("    serve:\n")] + CANDIDATE[CANDIDATE.index("    files:\n"):]
        no_files = CANDIDATE[:CANDIDATE.index("    files:\n")]
        cases = (
            (VALID + "candidates: []\n", "expected a mapping", "candidates"),
            (VALID + CANDIDATE.replace("alternate-embed:\n", "bad.name:\n", 1), "candidate name", "candidates.bad.name"),
            (VALID + CANDIDATE.replace("alternate-embed:\n", "generator:\n", 1), "is a model role of profile", "candidates.generator"),
            (VALID + "candidates:\n  alternate-embed: []\n", "expected a mapping", path),
            (VALID + CANDIDATE.replace("    role: embed\n", ""), "missing required key", f"{path}.role"),
            (VALID + CANDIDATE.replace("    role: embed", "    role: bad.name"), "role name", f"{path}.role"),
            (VALID + CANDIDATE.replace("repo: example/candidate", "repo: invalid"), "owner/name repository", f"{path}.repo"),
            (VALID + CANDIDATE.replace(FAKE_REVISION, "invalid"), "40-character lowercase", f"{path}.revision"),
            (VALID + no_serve, "missing required key", f"{path}.serve"),
            (VALID + no_files, "missing required key", f"{path}.files"),
            (VALID + no_files + "    files: {}\n", "non-empty mapping", f"{path}.files"),
            (VALID + CANDIDATE.replace("      config.json:", "      z.json:", 1), "sorted path order", f"{path}.files"),
        )
        for text, fragment, key_path in cases:
            with self.subTest(fragment=fragment, key_path=key_path):
                self.assert_refused(text, fragment, key_path=key_path)
                result = load_text(text)
                self.assertTrue(all("docs/runbooks/release-files.md §4" in error.fix for error in result.errors))

        clash = load_text(VALID + CANDIDATE.replace("alternate-embed:\n", "generator:\n", 1))
        self.assertTrue(any("2x96v-256d" in error.problem and error.fix == MODELS_LOCK_FIX for error in clash.errors))

        gpu = load_text(VALID + CANDIDATE.replace("    role: embed\n", "    role: embed\n    gpu: 0\n"))
        self.assertFalse(gpu.ok)
        unknown = next(error for error in gpu.errors if error.key_path == f"{path}.gpu")
        self.assertIn("Unknown key", unknown.problem)
        self.assertIn("nearest valid key is", unknown.problem)
        self.assertNotIn("nearest valid key is 'gpu'", unknown.problem)
        self.assertIn("docs/runbooks/release-files.md §4", unknown.fix)

    def test_unserved_loads_in_lock_order_and_is_optional(self) -> None:
        second = UNSERVED.removeprefix("unserved:\n").replace(
            "example-parser:", "another-parser:"
        ).replace("example/parser", "example/another-parser").replace(
            "example-main", "v1000.2_3-rc"
        )
        result = load_text(VALID + CANDIDATE + UNSERVED + second)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        files = (
            PinnedFile("config.json", FAKE_DIGEST, 1),
            PinnedFile("nested/model.bin", FAKE_DIGEST, 0),
        )
        self.assertEqual(result.lock.unserved, (
            UnservedPin("example-parser", "example/parser", FAKE_REVISION, "example-main", files),
            UnservedPin("another-parser", "example/another-parser", FAKE_REVISION, "v1000.2_3-rc", files),
        ))
        for section in ("", "unserved: {}\n"):
            with self.subTest(section=section):
                empty = load_text(VALID + section)
                self.assertTrue(empty.ok, render_errors(empty.errors))
                assert empty.lock is not None
                self.assertEqual(empty.lock.unserved, ())

    def test_unserved_shape_and_pin_refusals(self) -> None:
        path = "unserved.example-parser"
        no_files = UNSERVED[:UNSERVED.index("    files:\n")]
        cases = [
            ("unserved: []\n", "expected a mapping", "unserved"),
            ("unserved:\n  example-parser: []\n", "expected a mapping", path),
            (UNSERVED.replace("example-parser:", "bad.name:"), "unserved model name", "unserved.bad.name"),
            (UNSERVED.replace("    follows: example-main\n", ""), "missing required key", f"{path}.follows"),
            (UNSERVED.replace("    repo: example/parser\n", ""), "missing required key", f"{path}.repo"),
            (UNSERVED.replace("repo: example/parser", "repo: invalid"), "owner/name repository", f"{path}.repo"),
            (UNSERVED.replace("repo: example/parser", 'repo: ""'), "non-empty string", f"{path}.repo"),
            (UNSERVED.replace(f'    revision: "{FAKE_REVISION}"\n', ""), "missing required key", f"{path}.revision"),
            (UNSERVED.replace(FAKE_REVISION, "invalid"), "40-character lowercase", f"{path}.revision"),
            (UNSERVED.replace(FAKE_REVISION, ""), "non-empty string", f"{path}.revision"),
            (no_files, "missing required key", f"{path}.files"),
            (no_files + "    files: []\n", "expected a mapping", f"{path}.files"),
            (no_files + "    files: {}\n", "non-empty mapping", f"{path}.files"),
            (UNSERVED.replace("      config.json:", "      z.json:"), "sorted path order", f"{path}.files"),
            (UNSERVED.replace("      config.json:", "      .config.json:"), "relative POSIX file path", f"{path}.files..config.json"),
            (no_files + "    files:\n      config.json: []\n", "expected a mapping", f"{path}.files.config.json"),
            (UNSERVED.replace(FAKE_DIGEST, "sha256:abc", 1), "sha256:<64", f"{path}.files.config.json.sha256"),
            (UNSERVED.replace("        size: 1", "        size: -1"), "non-negative integer", f"{path}.files.config.json.size"),
            (UNSERVED.replace("        size: 1", "        size: true"), "non-negative integer", f"{path}.files.config.json.size"),
            (UNSERVED.replace(f"        sha256: {FAKE_DIGEST}\n", "", 1), "missing required key", f"{path}.files.config.json.sha256"),
            (UNSERVED.replace("        size: 1\n", ""), "missing required key", f"{path}.files.config.json.size"),
            (UNSERVED.replace("        size: 1\n", "        size: 1\n        future: true\n"), "Unknown key", f"{path}.files.config.json.future"),
        ]
        for value in ('"branch/name"', '".branch"', '""'):
            cases.append((
                UNSERVED.replace("follows: example-main", f"follows: {value}"),
                "non-empty string" if value == '""' else "branch or tag name",
                f"{path}.follows",
            ))
        for section, fragment, key_path in cases:
            with self.subTest(key_path=key_path, fragment=fragment):
                text = VALID + section
                self.assert_refused(text, fragment, key_path=key_path)
                result = load_text(text)
                self.assertEqual(len(result.errors), 1, render_errors(result.errors))
                self.assertIn("docs/runbooks/release-files.md §4", result.errors[0].fix)

    def test_unserved_refuses_serving_keys_and_clashing_names(self) -> None:
        path = "unserved.example-parser"
        for key, value in (("gpu", "0"), ("serve", "{}"), ("role", "generator")):
            with self.subTest(key=key):
                result = load_text(VALID + UNSERVED.replace(
                    "    files:\n", f"    {key}: {value}\n    files:\n"
                ))
                self.assertFalse(result.ok)
                self.assertEqual(len(result.errors), 1, render_errors(result.errors))
                error = result.errors[0]
                self.assertEqual(error.key_path, f"{path}.{key}")
                self.assertIn("Unknown key", error.problem)
                self.assertIn("nearest valid key is", error.problem)
                self.assertNotIn(f"nearest valid key is '{key}'", error.problem)
                self.assertIn("docs/runbooks/release-files.md §4", error.fix)

        for name, fragment in (("generator", "is a model role of profile"), ("alternate-embed", "is a candidate")):
            with self.subTest(name=name):
                text = VALID + CANDIDATE + UNSERVED.replace("example-parser:", f"{name}:")
                self.assert_refused(text, fragment, key_path=f"unserved.{name}")
                result = load_text(text)
                self.assertEqual(len(result.errors), 1, render_errors(result.errors))
                self.assertEqual(result.errors[0].fix, MODELS_LOCK_FIX)
                self.assertIn("docs/runbooks/release-files.md §4", result.errors[0].fix)

    def test_embedding_space_is_optional(self) -> None:
        result = load_text(VALID)
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.lock is not None
        self.assertIsNone(result.lock.profiles[0].embedding_space)

        with_space = load_text(VALID_WITH_SPACE)
        self.assertTrue(with_space.ok, render_errors(with_space.errors))
        assert with_space.lock is not None
        self.assertEqual(with_space.lock.profiles[0].embedding_space, EmbeddingSpace("example-space-17", "generator", 17, FAKE_REVISION))

    def test_cotenant_reserve_is_optional(self) -> None:
        absent = load_text(VALID)
        self.assertTrue(absent.ok, render_errors(absent.errors))
        assert absent.lock is not None
        self.assertEqual(absent.lock.profiles[0].cotenant_reserve, ())
        self.assertEqual(absent.lock.profiles[0].cotenant_reserve_gb(0), 0)

        present = load_text(VALID_WITH_RESERVE)
        self.assertTrue(present.ok, render_errors(present.errors))
        assert present.lock is not None
        profile = present.lock.profiles[0]
        self.assertEqual(profile.cotenant_reserve, (CotenantReserve(0, 3), CotenantReserve(1, 5)))
        self.assertEqual(profile.cotenant_reserve_gb(1), 5)
        self.assertEqual(profile.cotenant_reserve_gb(2), 0)

    def test_client_reserve_absent_and_zero_reserve_nothing(self) -> None:
        for text in (VALID, VALID.replace("    models:\n", "    client_reserve_seqs: 0\n    models:\n")):
            with self.subTest(text=text):
                result = load_text(text)
                self.assertTrue(result.ok, render_errors(result.errors))
                assert result.lock is not None
                self.assertEqual(result.lock.profiles[0].client_reserve_seqs, 0)

    def test_client_reserve_refusals_collect_with_another_error(self) -> None:
        fixture = load_text(VALID)
        self.assertTrue(fixture.ok, render_errors(fixture.errors))
        assert fixture.lock is not None
        profile = fixture.lock.profiles[0]
        generator = profile.model("generator")
        assert generator is not None
        cap = generator.serve.flags["max-num-seqs"]
        assert isinstance(cap, int)
        flag_line = f"            max-num-seqs: {cap}\n"
        path = f"profiles.{profile.name}.client_reserve_seqs"
        cases = (
            ("string", VALID, "one", "non-negative integer"),
            ("boolean", VALID, "true", "non-negative integer"),
            ("negative", VALID, "-1", "non-negative integer"),
            ("above cap", VALID, str(cap + 1), f"at or below models.generator.serve.flags.max-num-seqs ({cap})"),
            ("absent cap", VALID.replace(flag_line, ""), "1", "requires a whole-number models.generator.serve.flags.max-num-seqs"),
            ("zero cap", VALID.replace(flag_line, "            max-num-seqs: 0\n"), "1", "requires a whole-number models.generator.serve.flags.max-num-seqs"),
        )
        for name, text, reserve, fragment in cases:
            with self.subTest(case=name):
                text = text.replace("    models:\n", f"    client_reserve_seqs: {reserve}\n    models:\n")
                text = text.replace(f"reference: {fixture.lock.reference}\n", "")
                self.assert_refused(text, fragment, key_path=path)
                result = load_text(text)
                self.assertEqual({error.key_path for error in result.errors}, {path, "reference"})
                reserve_error = next(error for error in result.errors if error.key_path == path)
                self.assertIn(path, reserve_error.problem)
                self.assertIn(fragment, reserve_error.problem)
                self.assertTrue(all("docs/runbooks/release-files.md §4" in error.fix for error in result.errors))

    def test_cotenant_reserve_shape_refusals(self) -> None:
        path = "profiles.2x96v-256d.cotenant_reserve_gb"
        cases = (
            (VALID_WITH_RESERVE.replace(RESERVE, "    cotenant_reserve_gb: []\n"), "expected a mapping", path),
            (VALID_WITH_RESERVE.replace("      1: 5\n", "      2: 5\n"), "below requires.gpu.count", f"{path}.2"),
            (VALID_WITH_RESERVE.replace("      0: 3\n", "      0: -1\n"), "non-negative integer", f"{path}.0"),
            (VALID_WITH_RESERVE.replace("      0: 3\n", "      0: true\n"), "non-negative integer", f"{path}.0"),
            (VALID_WITH_RESERVE.replace("      0: 3\n", "      first: 3\n"), "whole-number GPU position", f"{path}.first"),
            (
                VALID_WITH_RESERVE.replace("      0: 3\n      1: 5\n", "      true: 3\n"),
                "whole-number GPU position",
                f"{path}.True",
            ),
        )
        for text, fragment, key_path in cases:
            with self.subTest(fragment=fragment, key_path=key_path):
                self.assert_refused(text, fragment, key_path=key_path)
                result = load_text(text)
                self.assertTrue(
                    all("docs/runbooks/release-files.md §4" in error.fix for error in result.errors)
                )

        collected = load_text(
            VALID_WITH_RESERVE.replace("      0: 3\n      1: 5\n", "      0: -1\n      2: true\n")
        )
        self.assertEqual(
            {error.key_path for error in collected.errors},
            {f"{path}.0", f"{path}.2"},
        )
        self.assertEqual(len(collected.errors), 3)

    def test_embedding_space_shape_refusals(self) -> None:
        path = "profiles.2x96v-256d.embedding_space"
        self.assert_space_refused(VALID_WITH_SPACE.replace(SPACE, "    embedding_space: []\n"), "expected a mapping", path)
        self.assert_space_refused(VALID_WITH_SPACE.replace("      dimensions: 17\n", "      dimensions: 17\n      future: true\n"), "Unknown key", f"{path}.future")
        for key, line in (
            ("id", "      id: example-space-17\n"),
            ("role", "      role: generator\n"),
            ("revision", f'      revision: "{FAKE_REVISION}"\n'),
            ("dimensions", "      dimensions: 17\n"),
        ):
            with self.subTest(missing=key):
                text = VALID_WITH_SPACE.replace(SPACE, SPACE.replace(line, ""))
                self.assert_space_refused(text, "missing required key", f"{path}.{key}")

        for bad_id in ("Example-space", "example--space", "-example-space", "example_space"):
            with self.subTest(id=bad_id):
                text = VALID_WITH_SPACE.replace("id: example-space-17", f"id: {bad_id}")
                self.assert_space_refused(text, "lowercase hyphenated embedding space id", f"{path}.id")

        for bad_revision in (FAKE_REVISION.upper(), FAKE_REVISION[:-1], "not-a-revision"):
            with self.subTest(revision=bad_revision):
                text = VALID_WITH_SPACE.replace(SPACE, SPACE.replace(FAKE_REVISION, bad_revision))
                self.assert_space_refused(text, "expected a 40-character lowercase hexadecimal revision", f"{path}.revision")

        text = VALID_WITH_SPACE.replace(SPACE, SPACE.replace("role: generator", "role: absent"))
        self.assert_space_refused(text, "not pinned", f"{path}.role")
        for bad_dimensions in ("0", "-1", "true", '"17"'):
            with self.subTest(dimensions=bad_dimensions):
                text = VALID_WITH_SPACE.replace("dimensions: 17", f"dimensions: {bad_dimensions}")
                self.assert_space_refused(text, "positive integer", f"{path}.dimensions")

    def test_unknown_key_names_nearest(self) -> None:
        result = load_text(VALID.replace("reference: 2x96v-256d", "referance: 2x96v-256d"))
        self.assertTrue(any("nearest valid key is 'reference'" in error.problem for error in result.errors))

    def test_missing_key(self) -> None:
        self.assert_refused(VALID.replace("      data_volume_gb: 4000\n", ""), "missing required key", key_path="profiles.2x96v-256d.requires.data_volume_gb")

    def assert_gpu_refusals(self, text: str, *expected: tuple[str, str]) -> None:
        result = load_text(text)
        self.assertIsNone(result.lock)
        self.assertCountEqual(
            [error.key_path for error in result.errors],
            [path for path, _ in expected],
        )
        for path, fragment in expected:
            error = next(error for error in result.errors if error.key_path == path)
            self.assertIn(fragment, error.problem)
            self.assertEqual(error.fix, MODELS_LOCK_FIX)

    def test_gpu_cards_shape_refusals(self) -> None:
        """Profile card requirements use a non-empty list of mappings."""

        path = f"{GPU_PATH}.cards"
        cases = (
            ("", path, "missing required key"),
            ("        cards: {}\n", path, "expected a non-empty list"),
            ("        cards: []\n", path, "expected a non-empty list"),
            ("        cards:\n          - Example GPU\n", f"{path}.0", "expected a mapping"),
            (
                GPU_CARDS.replace("            architecture: Example\n", ""),
                f"{path}.0.architecture",
                "missing required key",
            ),
            (GPU_CARDS + "            future: true\n", f"{path}.0.future", "Unknown key"),
        )
        for cards, key_path, fragment in cases:
            with self.subTest(cards=cards):
                self.assert_gpu_refusals(VALID.replace(GPU_CARDS, cards), (key_path, fragment))

    def test_gpu_cards_reject_duplicate_model_at_later_entry(self) -> None:
        self.assert_gpu_refusals(
            VALID.replace(GPU_CARDS, GPU_CARDS + GPU_CARD),
            (f"{GPU_PATH}.cards.1.model", "duplicate model 'Example GPU' already named at index 0"),
        )

    def test_gpu_cards_reject_edition_overlap_in_both_orders(self) -> None:
        edition = GPU_CARD.replace("model: Example GPU", "model: Example GPU Server Edition")
        for longer_index, entries in ((0, edition + GPU_CARD), (1, GPU_CARD + edition)):
            with self.subTest(longer_index=longer_index):
                self.assert_gpu_refusals(
                    VALID.replace(GPU_CARD, entries),
                    (
                        f"{GPU_PATH}.cards.{longer_index}.model",
                        f"the edition rule already selects this name under 'Example GPU' at index {1 - longer_index}",
                    ),
                )

    def test_gpu_cards_skip_cross_entry_checks_for_malformed_model(self) -> None:
        malformed = GPU_CARD.replace("model: Example GPU", 'model: "Example GPU Server Edition "')
        self.assert_gpu_refusals(
            VALID.replace(GPU_CARDS, GPU_CARDS + malformed),
            (f"{GPU_PATH}.cards.1.model", "the card's name must not begin or end with whitespace"),
        )

    def test_gpu_block_rejects_scalar_card_keys_with_or_without_cards(self) -> None:
        for key, value in (("model", "Example GPU"), ("architecture", "Example"), ("compute_capability", '"1.0"')):
            scalar = f"        {key}: {value}\n"
            refusal = (f"{GPU_PATH}.{key}", f"Unknown key '{GPU_PATH}.{key}'")
            with self.subTest(key=key, has_cards=True):
                self.assert_gpu_refusals(VALID.replace(GPU_CARDS, scalar + GPU_CARDS), refusal)
            with self.subTest(key=key, has_cards=False):
                self.assert_gpu_refusals(
                    VALID.replace(GPU_CARDS, scalar),
                    refusal,
                    (f"{GPU_PATH}.cards", "missing required key"),
                )

    def test_gpu_model_surrounding_whitespace_refuses(self) -> None:
        """Surrounding whitespace cannot be part of the card's name."""

        valid = load_text(VALID)
        assert valid.lock is not None
        model = valid.lock.profiles[0].requires.gpu.cards[0].model
        for value in (f" {model}", f"{model} "):
            with self.subTest(model=value):
                text = VALID.replace(f"model: {model}", f'model: "{value}"', 1)
                self.assert_refused(
                    text,
                    "the card's name must not begin or end with whitespace",
                    key_path="profiles.2x96v-256d.requires.gpu.cards.0.model",
                )
                result = load_text(text)
                self.assertTrue(all(
                    error.fix == MODELS_LOCK_FIX
                    for error in result.errors
                ))

    def test_memory_table_refusals(self) -> None:
        without_memory = VALID[: VALID.index("    memory:\n")] + VALID[VALID.index("    chunk_guards:\n") :]
        self.assert_refused(without_memory, "missing required key", key_path="profiles.2x96v-256d.memory")
        memory_start = VALID.index("    memory:\n")
        guards_start = VALID.index("    chunk_guards:\n")
        empty_memory = VALID[:memory_start] + "    memory: {}\n" + VALID[guards_start:]
        self.assert_refused(empty_memory, "non-empty mapping", key_path="profiles.2x96v-256d.memory")
        self.assert_refused(VALID.replace("      caddy:\n", "      bad.service:\n"), "service name")
        self.assert_refused(VALID.replace("        gb: 1\n", "        gb: one\n", 1), "positive integer", key_path="profiles.2x96v-256d.memory.caddy.gb")
        self.assert_refused(VALID.replace("        gb: 1\n", "        gb: 0\n", 1), "positive integer", key_path="profiles.2x96v-256d.memory.caddy.gb")
        self.assert_refused(VALID.replace("      caddy:\n        gb: 1", "      caddy:\n        gb: 1\n        future: true"), "Unknown key", key_path="profiles.2x96v-256d.memory.caddy.future")
        self.assert_refused(VALID.replace("        gb: 32\n        role: generator", "        gb: 32\n        role: alternate"), "not pinned", key_path="profiles.2x96v-256d.memory.gideon-generator.role")
        # The table's errors name the runbook section for this lock.
        result = load_text(without_memory)
        self.assertTrue(all("docs/runbooks/release-files.md §4" in error.fix for error in result.errors if error.key_path == "profiles.2x96v-256d.memory"))

    def test_chunk_guards_accept_bounds_and_lower_values(self) -> None:
        # This fictitious profile has fractional formula results at both bounds.
        for text in (
            VALID,
            VALID.replace("serving_ceiling_million_chunks: 5", "serving_ceiling_million_chunks: 4")
            .replace("build_refusal_million_chunks: 3", "build_refusal_million_chunks: 2"),
        ):
            with self.subTest(text=text):
                result = load_text(text)
                self.assertTrue(result.ok, render_errors(result.errors))

    def test_chunk_guards_refusals(self) -> None:
        path = "profiles.2x96v-256d.chunk_guards"
        cases = [
            (VALID.replace(GUARDS, ""), "missing required key", path),
            (VALID.replace(GUARDS, "    chunk_guards: []\n"), "expected a mapping", path),
            (VALID.replace(GUARDS, "    chunk_guards: null\n"), "expected a mapping", path),
            (
                VALID.replace("serving_ceiling_million_chunks: 5", "serving_ceiling_million_chunks: 6"),
                "at or below 5 million chunks from memory.qdrant.gb (7 GB) divided by resident_bytes_per_chunk (1300)",
                f"{path}.serving_ceiling_million_chunks",
            ),
            (
                VALID.replace("build_refusal_million_chunks: 3", "build_refusal_million_chunks: 4"),
                "at or below 3 million chunks from serving_ceiling_million_chunks (5) divided by 1.5",
                f"{path}.build_refusal_million_chunks",
            ),
            (
                VALID.replace("      qdrant:\n        gb: 7\n", ""),
                "the guards require memory.qdrant.gb to derive from", path,
            ),
        ]
        for key, value in (
            ("serving_ceiling_million_chunks", 5),
            ("build_refusal_million_chunks", 3),
            ("resident_bytes_per_chunk", 1300),
        ):
            line = f"      {key}: {value}\n"
            cases.append((VALID.replace(line, ""), "missing required key", f"{path}.{key}"))
            for invalid in ("0", "-1", "true", "1.5", '"one"'):
                cases.append((
                    VALID.replace(line, f"      {key}: {invalid}\n"),
                    "positive integer", f"{path}.{key}",
                ))
        for text, fragment, key_path in cases:
            with self.subTest(fragment=fragment, key_path=key_path, text=text):
                self.assert_refused(text, fragment, key_path=key_path)
                result = load_text(text)
                self.assertEqual(len(result.errors), 1, render_errors(result.errors))
                self.assertTrue(render_errors(result.errors).endswith(
                    f"Fix: {MODELS_LOCK_FIX}"
                ))

        unknown = load_text(VALID.replace("resident_bytes_per_chunk: 1300", "resident_bytes_per_chunck: 1300"))
        error = next(error for error in unknown.errors if error.key_path == f"{path}.resident_bytes_per_chunck")
        self.assertIn("nearest valid key is 'resident_bytes_per_chunk'", error.problem)
        self.assertTrue(all(error.fix == MODELS_LOCK_FIX for error in unknown.errors))
        collected = load_text(
            VALID.replace("serving_ceiling_million_chunks: 5", "serving_ceiling_million_chunks: 0")
            .replace("resident_bytes_per_chunk: 1300", "resident_bytes_per_chunk: true")
        )
        self.assertEqual({error.key_path for error in collected.errors}, {
            f"{path}.serving_ceiling_million_chunks", f"{path}.resident_bytes_per_chunk",
        })
        self.assertTrue(all(error.fix == MODELS_LOCK_FIX for error in collected.errors))

    def test_profile_role_and_flag_names_follow_grammars(self) -> None:
        self.assert_refused(VALID.replace("  2x96v-256d:\n", "  bad.name:\n").replace("reference: 2x96v-256d", "reference: bad.name"), "hardware profile name")
        self.assert_refused(VALID.replace("      generator:\n", "      bad.role:\n"), "lowercase hyphenated role name")
        self.assert_refused(VALID.replace("            max-model-len:", "            max.model-len:"), "hyphenated flag name")

    def test_pin_grammars(self) -> None:
        self.assert_refused(VALID.replace("repo: example/fixture", "repo: example"), "owner/name repository")
        self.assert_refused(VALID.replace(FAKE_REVISION, FAKE_REVISION[:-1]), "40-character lowercase")
        self.assert_refused(VALID.replace(FAKE_DIGEST, "sha256:abc"), "sha256:<64")

    def test_required_model_sections_and_scalar_values(self) -> None:
        self.assert_refused(VALID.replace("      generator:\n", "      alternate:\n"), "missing required key", key_path="profiles.2x96v-256d.models.generator")
        empty_files = VALID[: VALID.index("        files:\n")] + "        files: {}\n"
        self.assert_refused(empty_files, "non-empty mapping", key_path="profiles.2x96v-256d.models.generator.files")
        self.assert_refused(VALID.replace("            reasoning-parser: qwen3", "            reasoning-parser: [qwen3]"), "scalar flag value")
        self.assert_refused(VALID.replace("          config.json:\n", "          .config.json:\n"), "relative POSIX file path")
        self.assert_refused(VALID.replace("            size: 1\n", "            size: 1\n            future: true\n"), "nearest valid key is 'sha256'")
        capability_path = "profiles.2x96v-256d.requires.gpu.cards.0.compute_capability"
        self.assert_refused(
            VALID.replace('compute_capability: "1.0"', "compute_capability: 1.0"),
            "non-empty string",
            key_path=capability_path,
        )
        self.assert_refused(
            VALID.replace('compute_capability: "1.0"', 'compute_capability: "sm100"'),
            "major.minor",
            key_path=capability_path,
        )
        self.assert_refused(VALID.replace("      platform: x86_64", "      platform: X86-64"), "uname -m")

    def test_size_and_gpu_bounds(self) -> None:
        self.assert_refused(VALID.replace("            size: 1", "            size: -1"), "non-negative integer")
        self.assert_refused(VALID.replace("        gpu: 0", "        gpu: 2"), "below requires.gpu.count")

    def test_environment_names_must_be_uppercase_and_not_secret_like(self) -> None:
        self.assert_refused(VALID.replace("HF_HOME", "hf_home"), "environment name matching")
        self.assert_refused(VALID.replace("HF_HOME", "API_TOKEN"), "never be secret-like")

    def test_reference_must_name_a_profile(self) -> None:
        self.assert_refused(VALID.replace("reference: 2x96v-256d", "reference: missing-profile"), "must name a profile")

    def test_duplicate_empty_and_non_mapping_documents(self) -> None:
        self.assert_refused(VALID + "version: 2\n", "duplicate mapping key")
        self.assert_refused("", "is empty")
        self.assert_refused("[]", "root must be a mapping")

    def test_missing_permission_and_encoding_errors(self) -> None:
        missing = load_models_lock("/tmp/models-lock-not-found", host=FakeHost())
        self.assertIn("models lock is missing", missing.errors[0].problem)
        denied = load_models_lock("/tmp/models.lock", host=FakeHost(error=PermissionError("denied")))
        self.assertIn("permissions", denied.errors[0].problem)
        invalid = load_models_lock("/tmp/models.lock", host=FakeHost(error=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")))
        self.assertIn("not valid UTF-8", invalid.errors[0].problem)
        for result in (missing, denied, invalid):
            self.assertEqual(result.errors[0].fix, MODELS_LOCK_FIX)
            self.assertTrue(render_errors(result.errors).endswith(result.errors[0].fix))


class ExportedGrammars(unittest.TestCase):
    def test_exported_grammars_reject_unsafe_names(self) -> None:
        self.assertIsNotNone(PROFILE_NAME.fullmatch("2x96v-256d"))
        self.assertIsNotNone(ROLE_NAME.fullmatch("generator-1"))
        self.assertIsNotNone(FLAG_NAME.fullmatch("max-num-seqs"))
        self.assertIsNotNone(ENV_NAME.fullmatch("HF_HOME"))
        self.assertIsNotNone(SERVICE_NAME.fullmatch("open-webui"))
        for grammar in (ROLE_NAME, SERVICE_NAME, FLAG_NAME):
            for value in ("-bad", "bad.name", "bad/name"):
                self.assertIsNone(grammar.fullmatch(value))
