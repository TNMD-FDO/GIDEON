"""Contracts for the engine-verification sample loader and artifact."""

import hashlib
import json
import os
import subprocess
import unittest
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import ClassVar

import yaml  # type: ignore[import-untyped]

from gideon.host import models, report
from gideon.host.enginesample import (
    EmbedLatencyCase,
    EmbedSection,
    EmbedThroughputCase,
    EmbedVectorsCase,
    FrontendCase,
    FrontendSection,
    NeedleCase,
    PlanCase,
    RerankLatencyCase,
    RerankSection,
    RerankThroughputCase,
    RerankTripleCase,
    ResearchCase,
    Sample,
    SampleError,
    SampleLoadResult,
    SmokeCase,
    StructuredCase,
    SupportingSection,
    blocks_for,
    build_embed_query,
    build_evidence,
    build_needle_prompt,
    build_rerank_documents,
    build_rerank_query,
    build_throughput_texts,
    check_schema,
    load_sample,
    render_errors,
    validate,
)
from gideon.host.sysio import Command, PathLike
from gideon.turn import frozen, plan

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "eval/engine-verify/sample.yaml"
SITE_EXAMPLE = ROOT / "config/site.example.yaml"
PLAN_DIGEST_MODEL = "plan-digest-model"
PLAN_REQUEST_DIGESTS = {
    "plan-stop-and-consent": "64ab0e7d5f2c94957f48a9ed238843917aeb0eb6709f5ec5af8df30fc26bce8f",
}


def plan_request_digest(message: str) -> str:
    """Fingerprint the plan request independently of the served model's name."""

    body = plan.request_body(PLAN_DIGEST_MODEL, plan.plan_messages((), message)[0])
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class DictHost:
    """Dict-backed Host seam for sample read and refusal tests."""

    def __init__(self, files: Mapping[str, str] | None = None) -> None:
        self.files = dict(files or {})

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
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        del encoding
        key = os.fspath(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        return self.files[key]

    def write_text(
        self,
        path: PathLike,
        text: str,
        *,
        encoding: str = "utf-8",
        mode: int = 0o644,
    ) -> None:
        del encoding, mode
        self.files[os.fspath(path)] = text

    def exists(self, path: PathLike) -> bool:
        return os.fspath(path) in self.files

    def listdir(self, path: PathLike) -> list[str]:
        del path
        raise NotImplementedError

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del path, missing_ok
        raise NotImplementedError

    def stat(self, path: PathLike) -> os.stat_result:
        del path
        raise NotImplementedError

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode
        raise NotImplementedError

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del path, uid, gid
        raise NotImplementedError

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del path, mode, parents, exist_ok
        raise NotImplementedError

    def geteuid(self) -> int:
        return 0


class SampleTests(unittest.TestCase):
    def test_committed_sample_loads_with_text_hash_and_fields(self) -> None:
        result = load_sample(SAMPLE, host=DictHost({str(SAMPLE): SAMPLE.read_text()}))

        self.assertTrue(result.ok, render_errors(result.errors))
        self.assertIsInstance(result.sample, Sample)
        assert result.sample is not None
        self.assertEqual(
            result.sample.sha256,
            hashlib.sha256(SAMPLE.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            result.sample.smoke,
            SmokeCase(
                id="open-tabletop-ideas",
                prompt=(
                    "Write three short paragraphs about turning a box of mismatched "
                    "buttons into a playful tabletop game. Keep the ideas concrete "
                    "and imaginative, and give the game a memorable name."
                ),
                max_tokens=256,
            ),
        )
        self.assertEqual(
            result.sample.needle,
            NeedleCase(
                id="archive-locker-recall",
                filler=(
                    "A quiet workshop keeps small inventions in labeled drawers. "
                    "Each afternoon, the caretaker rearranges ordinary materials "
                    "into playful experiments. The room is calm, practical, and "
                    "entirely made up for this exercise."
                ),
                planted="The archive locker code is 4471-ORCHID-92.",
                question="Reply with the archive locker code alone and nothing else.",
                expected="4471-ORCHID-92",
                depth=0.5,
            ),
        )
        self.assertEqual(
            result.sample.structured,
            StructuredCase(
                id="plan-shaped-json",
                prompt=(
                    "Create a short JSON plan for cataloguing a small workshop's "
                    "drawers over a week. Use the requested shape and answer with "
                    "JSON only."
                ),
                schema_name="gideon_plan",
                schema={
                    "type": "object",
                    "properties": {
                        "objective": {"type": "string", "minLength": 1},
                        "route": {"type": "string", "enum": ["map", "sort", "label"]},
                        "steps": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 5,
                        },
                        "confidence": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 100,
                        },
                    },
                    "required": ["objective", "route", "steps", "confidence"],
                    "additionalProperties": False,
                },
            ),
        )
        document = yaml.safe_load(SAMPLE.read_text())
        self.assertIsInstance(document, Mapping)
        assert isinstance(document, Mapping)
        frontend = document["frontend"]
        self.assertIsInstance(frontend, Mapping)
        assert isinstance(frontend, Mapping)
        positives = frontend["positives"]
        self.assertIsInstance(positives, list)
        assert isinstance(positives, list)
        expected_frontend = FrontendSection(
            positives=tuple(
                FrontendCase(id=case["id"], prompt=case["prompt"])
                for case in positives
                if isinstance(case, Mapping)
            ),
            trip=FrontendCase(
                id=frontend["trip"]["id"],
                prompt=frontend["trip"]["prompt"],
            ),
        )
        self.assertEqual(result.sample.frontend, expected_frontend)
        supporting = document["supporting"]
        assert isinstance(supporting, Mapping)
        embed = supporting["embed"]
        assert isinstance(embed, Mapping)
        vectors = embed["vectors"]
        assert isinstance(vectors, Mapping)
        throughput = embed["throughput"]
        assert isinstance(throughput, Mapping)
        embed_latency = embed["latency"]
        assert isinstance(embed_latency, Mapping)
        rerank = supporting["rerank-2"]
        assert isinstance(rerank, Mapping)
        triple = rerank["triple"]
        assert isinstance(triple, Mapping)
        rerank_latency = rerank["latency"]
        rerank_throughput = rerank["throughput"]
        assert isinstance(rerank_latency, Mapping) and isinstance(rerank_throughput, Mapping)
        self.assertEqual(
            result.sample.supporting,
            SupportingSection(
                embed=EmbedSection(
                    vectors=EmbedVectorsCase(id=vectors["id"], texts=tuple(vectors["texts"])),
                    throughput=EmbedThroughputCase(
                        id=throughput["id"], filler=throughput["filler"],
                        paragraphs=throughput["paragraphs"], inputs=throughput["inputs"],
                    ),
                    latency=EmbedLatencyCase(
                        embed_latency["id"], embed_latency["instruction"], embed_latency["query"],
                    ),
                ),
                rerank_2=RerankSection(
                    instruction=rerank["instruction"],
                    filler=rerank["filler"],
                    triple=RerankTripleCase(
                        id=triple["id"], query=triple["query"],
                        passage=triple["passage"], distractor=triple["distractor"],
                    ),
                    latency=RerankLatencyCase(
                        rerank_latency["id"], rerank_latency["query"], rerank_latency["paragraphs"],
                    ),
                    throughput=RerankThroughputCase(
                        rerank_throughput["id"], rerank_throughput["query"],
                        rerank_throughput["paragraphs"], rerank_throughput["inputs"],
                    ),
                ),
            ),
        )
        self.assertEqual(len(result.sample.supporting.embed.vectors.texts), 3)
        self.assertEqual(result.sample.supporting.embed.throughput.inputs, throughput["inputs"])

    def test_committed_plan_case_loads_and_names_profiles_in_the_lock(self) -> None:
        text = SAMPLE.read_text()
        result = load_sample(SAMPLE, host=DictHost({str(SAMPLE): text}))
        assert result.sample is not None, render_errors(result.errors)
        case = result.sample.plan
        document = yaml.safe_load(text)["plan"]
        self.assertEqual(case, PlanCase(document["id"], document["message"], document["sub_queries"]))
        locked = models.load_models_lock(ROOT / "models.lock")
        assert locked.lock is not None, locked.errors
        self.assertTrue(case.sub_queries)
        self.assertLessEqual(case.sub_queries.keys(), {profile.name for profile in locked.lock.profiles})

    def test_plan_case_repr_omits_its_message(self) -> None:
        result = load_sample(SAMPLE, host=DictHost({str(SAMPLE): SAMPLE.read_text()}))
        assert result.sample is not None, render_errors(result.errors)
        case = result.sample.plan
        self.assertNotIn(case.message, repr(case))
        self.assertIn(case.id, repr(case))

    def test_committed_plan_request_matches_its_reading(self) -> None:
        result = load_sample(SAMPLE, host=DictHost({str(SAMPLE): SAMPLE.read_text()}))
        assert result.sample is not None, render_errors(result.errors)
        case = result.sample.plan
        self.assertEqual(
            plan_request_digest(case.message), PLAN_REQUEST_DIGESTS.get(case.id),
            "Fix: the plan request moved. Read the committed plan case's count again on the box with "
            "`bash .scratch/slice-4-2/assets/33-on-box.sh reread`. On held, set this case's digest in "
            "PLAN_REQUEST_DIGESTS; on moved, supersede the case under a new id after a held reread of "
            "the successor; on mixed, fallback, or unread, do as the stage prints.",
        )

    def test_committed_research_cases_preserve_order_and_pass_the_frozen_reader(self) -> None:
        text = SAMPLE.read_text()
        result = load_sample(SAMPLE, host=DictHost({str(SAMPLE): text}))
        assert result.sample is not None, render_errors(result.errors)
        cases = result.sample.research
        self.assertEqual(len(cases), 8)
        self.assertEqual(cases[0].id, "quill-harbor")
        self.assertEqual(cases, tuple(
            ResearchCase(case["id"], case["question"], tuple(case["passages"]), tuple(case["citations"]))
            for case in yaml.safe_load(text)["research"]
        ))
        label = "corpus-2099-12-31"
        has_single_passage = False
        has_shared_opinion = False
        for case in cases:
            with self.subTest(case=case.id):
                evidence = frozen.read(build_evidence(case, label))
                self.assertEqual(evidence.lockfiles, (label,))
                self.assertEqual(
                    tuple(passage.chunk_id for passage in evidence.passages),
                    tuple(passage["chunk_id"] for passage in case.passages),
                )
                has_single_passage |= len(evidence.passages) == 1
                has_shared_opinion |= len({passage.doc_id for passage in evidence.passages}) < len(evidence.passages)
        self.assertTrue(has_single_passage)
        self.assertTrue(has_shared_opinion)


class RefusalTests(unittest.TestCase):
    research_cases: ClassVar[list[dict[str, object]]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.research_cases = yaml.safe_load(SAMPLE.read_text())["research"]

    def test_malformed_sample_fix_follows_the_run_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        for installed in (False, True):
            with self.subTest(installed=installed):
                report.set_installed_form(installed)
                result = self.load_text("version: [")
                self.assertFalse(result.ok)
                prefix = "gideon" if installed else "sudo python3 -m gideon"
                self.assertIn(
                    f"Fix: Edit eval/engine-verify/sample.yaml, then re-run {prefix} engine verify.",
                    render_errors(result.errors),
                )

    def load_text(self, text: str) -> SampleLoadResult:
        return load_sample(
            "/tmp/engine-sample.yaml",
            host=DictHost({"/tmp/engine-sample.yaml": text}),
        )

    def assert_refuses(self, text: str, fragment: str) -> None:
        result = self.load_text(text)
        self.assertFalse(result.ok)
        self.assertIsNone(result.sample)
        self.assertTrue(result.errors)
        self.assertIn(fragment, render_errors(result.errors))
        for error in result.errors:
            self.assertIsInstance(error, SampleError)
            self.assertEqual(
                error.fix,
                f"Edit eval/engine-verify/sample.yaml, then re-run {report.command('engine verify')}.",
            )
        rendered = render_errors(result.errors)
        self.assertEqual(len(rendered.splitlines()), len(result.errors))
        for line in rendered.splitlines():
            self.assertIn("Fix:", line)

    def valid_document(self) -> dict[str, object]:
        return {
            "version": 1,
            "needle": {
                "id": "fixture-needle",
                "filler": "An invented neutral paragraph.",
                "planted": "The locker code is FICTITIOUS-42.",
                "question": "Return the code alone.",
                "expected": "FICTITIOUS-42",
                "depth": 0.5,
            },
            "structured": {
                "id": "fixture-structured",
                "prompt": "Return JSON.",
                "schema_name": "fixture_schema",
                "schema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            },
            "plan": {
                "id": "fixture-plan",
                "message": "An invented search question.",
                "sub_queries": {"fixture-profile": plan.PLAN_MIN_SUB_QUERIES},
            },
            "smoke": {"id": "fixture", "prompt": "Say something.", "max_tokens": 1},
            "frontend": {
                "positives": [{"id": "fixture-positive", "prompt": "A fixture prompt."}],
                "trip": {"id": "fixture-trip", "prompt": "Another fixture prompt."},
            },
            "research": deepcopy(self.research_cases),
            "supporting": {
                "embed": {
                    "vectors": {"id": "fixture-vectors", "texts": ["Invented text."]},
                    "throughput": {
                        "id": "fixture-throughput", "filler": "Invented filler.",
                        "paragraphs": 2, "inputs": 3,
                    },
                    "latency": {
                        "id": "fixture-embed-latency",
                        "instruction": "Find the imaginary drawers.",
                        "query": "Where is the imaginary drawer?",
                    },
                },
                "rerank-2": {
                    "instruction": "Rank passages from an invented workshop.",
                    "filler": "An imaginary drawer holds purple paper.",
                    "triple": {
                        "id": "fixture-triple",
                        "query": "What color is the imaginary drawer?",
                        "passage": "The imaginary drawer is purple.",
                        "distractor": "The imaginary drawer holds paper.",
                    },
                    "latency": {"id": "fixture-rerank-latency", "query": "Where is the paper?", "paragraphs": 2},
                    "throughput": {
                        "id": "fixture-rerank-throughput", "query": "What is in the drawer?",
                        "paragraphs": 2, "inputs": 3,
                    },
                },
            },
        }

    def dump(self, document: object) -> str:
        return yaml.safe_dump(document, sort_keys=False)

    def test_missing_file_refuses_with_fix(self) -> None:
        result = load_sample("/tmp/missing-engine-sample.yaml", host=DictHost())
        self.assertFalse(result.ok)
        self.assertIn("missing", render_errors(result.errors))
        self.assertIn("Fix:", render_errors(result.errors))

    def test_invalid_yaml_refuses_with_fix(self) -> None:
        self.assert_refuses("version: [", "YAML parse error")

    def test_non_mapping_document_refuses_with_fix(self) -> None:
        self.assert_refuses("- one\n- two\n", "document")

    def test_wrong_version_refuses_with_fix(self) -> None:
        document = self.valid_document()
        document["version"] = 2
        self.assert_refuses(self.dump(document), "version")

    def test_unknown_top_level_key_refuses_with_fix(self) -> None:
        document = self.valid_document()
        document["verison"] = 1
        self.assert_refuses(self.dump(document), "verison")

    def test_unknown_nested_key_refuses_with_fix(self) -> None:
        document = self.valid_document()
        smoke = document["smoke"]
        assert isinstance(smoke, dict)
        smoke["extra"] = True
        self.assert_refuses(self.dump(document), "smoke.extra")

    def test_plan_refuses_missing_or_bad_shapes_with_fix(self) -> None:
        document = self.valid_document()
        self.assertTrue(self.load_text(self.dump(document)).ok)
        del document["plan"]
        self.assert_refuses(self.dump(document), "Invalid value for 'plan': missing required key")

        document = self.valid_document()
        document["plan"] = []
        self.assert_refuses(self.dump(document), "Invalid value for 'plan': expected a mapping")

        for key, value, fragment in (
            ("unexpected", True, "Unknown key 'plan.unexpected'"),
            ("id", "Bad Id", "Invalid value for 'plan.id': expected lowercase letters, digits, and hyphens"),
            ("id", "", "Invalid value for 'plan.id': expected a non-empty string"),
            ("message", "", "Invalid value for 'plan.message': expected a non-empty string"),
            ("message", "  ", "Invalid value for 'plan.message': expected a non-empty string"),
            ("sub_queries", [], "Invalid value for 'plan.sub_queries': expected a non-empty mapping"),
            ("sub_queries", {}, "Invalid value for 'plan.sub_queries': expected a non-empty mapping"),
            ("sub_queries", {"": plan.PLAN_MIN_SUB_QUERIES}, "expected non-empty string profile names"),
            ("sub_queries", {7: plan.PLAN_MIN_SUB_QUERIES}, "expected non-empty string profile names"),
        ):
            with self.subTest(key=key, value=value):
                document = self.valid_document()
                case = document["plan"]
                assert isinstance(case, dict)
                case[key] = value
                self.assert_refuses(self.dump(document), fragment)

        for key in ("id", "message", "sub_queries"):
            with self.subTest(missing=key):
                document = self.valid_document()
                case = document["plan"]
                assert isinstance(case, dict)
                del case[key]
                self.assert_refuses(self.dump(document), f"Invalid value for 'plan.{key}': missing required key")

    def test_plan_refuses_non_integer_and_out_of_range_counts_with_fix(self) -> None:
        minimum = plan.PLAN_MIN_SUB_QUERIES
        maximum = plan.PLAN_MAX_SUB_QUERIES
        for value, got in (
            (True, "bool"), (str(minimum), "str"), (minimum - 1, str(minimum - 1)),
            (maximum + 1, str(maximum + 1)),
        ):
            with self.subTest(value=value):
                document = self.valid_document()
                case = document["plan"]
                assert isinstance(case, dict)
                case["sub_queries"]["fixture-profile"] = value
                self.assert_refuses(
                    self.dump(document),
                    f"Invalid value for 'plan.sub_queries.fixture-profile': expected an integer "
                    f"from {minimum} to {maximum} (got {got})",
                )

    def test_frontend_refuses_missing_or_bad_shapes(self) -> None:
        document = self.valid_document()
        del document["frontend"]
        self.assert_refuses(self.dump(document), "frontend")

        document = self.valid_document()
        document["frontend"] = "not a mapping"
        self.assert_refuses(self.dump(document), "frontend")

        document = self.valid_document()
        frontend = document["frontend"]
        assert isinstance(frontend, dict)
        del frontend["positives"]
        self.assert_refuses(self.dump(document), "frontend.positives")

        document = self.valid_document()
        frontend = document["frontend"]
        assert isinstance(frontend, dict)
        frontend["positives"] = []
        self.assert_refuses(self.dump(document), "frontend.positives")

        document = self.valid_document()
        frontend = document["frontend"]
        assert isinstance(frontend, dict)
        del frontend["trip"]
        self.assert_refuses(self.dump(document), "frontend.trip")

    def assert_research_refuses(
        self, path: tuple[str | int, ...], value: object = None, *, remove: bool = False,
    ) -> None:
        document = self.valid_document()
        node: object = document
        for key in path[:-1]:
            if isinstance(key, int):
                assert isinstance(node, list)
                node = node[key]
            else:
                assert isinstance(node, dict)
                node = node[key]
        key = path[-1]
        if isinstance(key, int):
            assert isinstance(node, list)
            if remove:
                del node[key]
            else:
                node[key] = value
        else:
            assert isinstance(node, dict)
            if remove:
                del node[key]
            else:
                node[key] = value
        field = "".join(f"[{key}]" if isinstance(key, int) else f".{key}" for key in path)[1:]
        self.assert_refuses(self.dump(document), f"'{field}'")

    def test_research_requires_exactly_eight_cases(self) -> None:
        document = self.valid_document()
        cases = document["research"]
        assert isinstance(cases, list)
        for wrong in (cases[:-1], [*cases, {**deepcopy(cases[0]), "id": "fictitious-extra-case"}]):
            with self.subTest(count=len(wrong)):
                document["research"] = wrong
                self.assert_refuses(self.dump(document), f"'research': expected exactly 8 cases (got {len(wrong)})")

    def test_research_refuses_invalid_case_shapes_and_duplicate_values(self) -> None:
        root = ("research",)
        first = (*root, 0)
        cases = self.research_cases
        citations = cases[0]["citations"]
        assert isinstance(citations, list)
        self.assert_research_refuses(root, remove=True)
        for path, value in (
            (root, {}),
            (first, []),
            ((*first, "id"), "Fictitious_Invalid"),
            ((*root, 1, "id"), cases[0]["id"]),
            ((*first, "question"), "   "),
            ((*first, "question"), 7),
            ((*first, "passages"), []),
            ((*first, "passages"), {}),
            ((*first, "citations"), []),
            ((*first, "citations"), {}),
            ((*first, "citations", 0), ""),
            ((*first, "citations", 0), True),
            ((*first, "typo"), "Fictitious field."),
        ):
            with self.subTest(path=path, value=value):
                self.assert_research_refuses(path, value)
        self.assert_research_refuses((*first, "citations", 1), citations[0])
        for key in cases[0]:
            with self.subTest(missing=key):
                self.assert_research_refuses((*first, key), remove=True)

    def test_research_refuses_invalid_frozen_passage_field_shapes(self) -> None:
        passages = self.research_cases[0]["passages"]
        assert isinstance(passages, list)
        passage = passages[0]
        pages = passage["pages"]
        rows = pages["rows"]
        path = ("research", 0, "passages", 0)
        page_path = (*path, "pages")
        row_path = (*page_path, "rows", 0)
        for prefix, fields in ((path, passage), (page_path, pages), (row_path, rows[0])):
            self.assert_research_refuses((*prefix, "extra"), None)
            for key in fields:
                with self.subTest(path=(*prefix, key)):
                    self.assert_research_refuses((*prefix, key), remove=True)
                    self.assert_research_refuses((*prefix, key), True)
        for bad in (path, row_path, (*path, "reporter_cites", 0)):
            with self.subTest(path=bad):
                self.assert_research_refuses(bad, [])

    def test_research_collects_refusals_across_cases_and_fields(self) -> None:
        document = self.valid_document()
        cases = document["research"]
        assert isinstance(cases, list)
        cases[0]["question"] = ""
        cases[0]["passages"][0]["pages"]["rows"][0]["char_end"] = True
        cases[1]["citations"] = []
        result = self.load_text(self.dump(document))
        self.assertIsNone(result.sample)
        self.assertEqual({error.path for error in result.errors}, {
            "research[0].question",
            "research[0].passages[0].pages.rows[0].char_end",
            "research[1].citations",
        })
        self.assertTrue(all(error.fix for error in result.errors))

    def test_research_leaves_record_rules_to_the_frozen_reader(self) -> None:
        document = self.valid_document()
        cases = document["research"]
        assert isinstance(cases, list)
        cases[0]["passages"][0]["pages"]["rows"][0]["char_end"] = 0
        result = self.load_text(self.dump(document))
        assert result.sample is not None, render_errors(result.errors)
        with self.assertRaises(frozen.FrozenEvidenceError):
            frozen.read(build_evidence(result.sample.research[0], "corpus-2099-12-31"))

    def test_supporting_refuses_malformed_shapes_with_fixes(self) -> None:
        def changed(path: tuple[str, ...], value: object, *, remove: bool = False) -> str:
            document = self.valid_document()
            node: object = document
            for key in path[:-1]:
                assert isinstance(node, dict)
                node = node[key]
            assert isinstance(node, dict)
            if remove:
                del node[path[-1]]
            else:
                node[path[-1]] = value
            return self.dump(document)

        cases = (
            (changed(("supporting",), None, remove=True), "supporting"),
            (changed(("supporting",), []), "supporting"),
            (changed(("supporting", "embed"), None, remove=True), "supporting.embed"),
            (changed(("supporting", "embed"), []), "supporting.embed"),
            (changed(("supporting", "embed", "vectors"), None, remove=True), "supporting.embed.vectors"),
            (changed(("supporting", "embed", "vectors"), []), "supporting.embed.vectors"),
            (changed(("supporting", "embed", "vectors", "texts"), []), "supporting.embed.vectors.texts"),
            (changed(("supporting", "embed", "vectors", "texts"), ["okay", 7]), "supporting.embed.vectors.texts[1]"),
            (changed(("supporting", "embed", "vectors", "texts"), [""]), "supporting.embed.vectors.texts[0]"),
            (changed(("supporting", "embed", "vectors", "id"), None, remove=True), "supporting.embed.vectors.id"),
            (changed(("supporting", "embed", "vectors", "id"), "Bad Id"), "supporting.embed.vectors.id"),
            (changed(("supporting", "embed", "throughput"), None, remove=True), "supporting.embed.throughput"),
            (changed(("supporting", "embed", "throughput"), []), "supporting.embed.throughput"),
            (changed(("supporting", "embed", "throughput", "id"), None, remove=True), "supporting.embed.throughput.id"),
            (changed(("supporting", "embed", "throughput", "id"), "Bad Id"), "supporting.embed.throughput.id"),
            (changed(("supporting", "embed", "throughput", "filler"), ""), "supporting.embed.throughput.filler"),
            (changed(("supporting", "embed", "throughput", "filler"), None, remove=True), "supporting.embed.throughput.filler"),
        )
        for text, path in cases:
            with self.subTest(path=path):
                self.assert_refuses(text, path)

        rerank = ("supporting", "rerank-2")
        triple = (*rerank, "triple")
        for case_path in (
            rerank,
            (*rerank, "instruction"),
            triple,
            (*triple, "id"),
            (*triple, "query"),
            (*triple, "passage"),
            (*triple, "distractor"),
        ):
            with self.subTest(missing=case_path):
                self.assert_refuses(changed(case_path, None, remove=True), ".".join(case_path))

        for case_path, value in (
            (rerank, []),
            ((*rerank, "instruction"), ""),
            ((*rerank, "instruction"), 7),
            (triple, []),
            ((*triple, "id"), "Bad Id"),
            ((*triple, "query"), 7),
            ((*triple, "passage"), ""),
            ((*triple, "distractor"), []),
        ):
            with self.subTest(path=case_path, value=value):
                self.assert_refuses(changed(case_path, value), ".".join(case_path))

        for case_path, fields in (
            (("supporting", "embed", "latency"), ("id", "instruction", "query")),
            ((*rerank, "latency"), ("id", "query", "paragraphs")),
            ((*rerank, "throughput"), ("id", "query", "paragraphs", "inputs")),
        ):
            with self.subTest(case=case_path):
                self.assert_refuses(changed(case_path, None, remove=True), ".".join(case_path))
                self.assert_refuses(changed(case_path, []), ".".join(case_path))
            for field in fields:
                field_path = (*case_path, field)
                self.assert_refuses(changed(field_path, None, remove=True), ".".join(field_path))
                invalid: tuple[object, ...]
                if field in {"paragraphs", "inputs"}:
                    invalid = (0, -1, True, 2.5, "3")
                elif field == "id":
                    invalid = ("", "Bad Id", 7)
                else:
                    invalid = ("", 7)
                for invalid_value in invalid:
                    with self.subTest(path=field_path, value=invalid_value):
                        self.assert_refuses(changed(field_path, invalid_value), ".".join(field_path))
        for value in ("", 7):
            self.assert_refuses(changed((*rerank, "filler"), value), "supporting.rerank-2.filler")
        self.assert_refuses(changed((*rerank, "filler"), None, remove=True), "supporting.rerank-2.filler")

    def test_supporting_collects_errors_across_model_sections(self) -> None:
        document = self.valid_document()
        document["supporting"] = {"rerank-2": {"instruction": "", "triple": []}}
        result = self.load_text(self.dump(document))
        self.assertFalse(result.ok)
        self.assertIsNone(result.sample)
        self.assertEqual(
            {error.path for error in result.errors},
            {
                "supporting.embed", "supporting.rerank-2.instruction", "supporting.rerank-2.triple",
                "supporting.rerank-2.filler", "supporting.rerank-2.latency", "supporting.rerank-2.throughput",
            },
        )
        self.assertTrue(all(error.fix for error in result.errors))

    def test_supporting_unknown_keys_name_the_nearest_valid_key(self) -> None:
        for parent, typo, expected in (
            (("supporting",), "embd", "embed"),
            (("supporting", "embed"), "vector", "vectors"),
            (("supporting", "embed", "vectors"), "text", "texts"),
            (("supporting", "embed", "throughput"), "paragraph", "paragraphs"),
            (("supporting",), "rerank2", "rerank-2"),
            (("supporting", "rerank-2"), "instructon", "instruction"),
            (("supporting", "rerank-2", "triple"), "distrctor", "distractor"),
            (("supporting", "embed", "latency"), "instructon", "instruction"),
            (("supporting", "rerank-2", "latency"), "paragraph", "paragraphs"),
            (("supporting", "rerank-2", "throughput"), "input", "inputs"),
        ):
            with self.subTest(parent=parent):
                document = self.valid_document()
                node: object = document
                for key in parent:
                    assert isinstance(node, dict)
                    node = node[key]
                assert isinstance(node, dict)
                node[typo] = node.pop(expected)
                self.assert_refuses(self.dump(document), f"nearest valid key is '{expected}'")

    def test_throughput_counts_refuse_non_positive_or_non_integer_values(self) -> None:
        for key in ("paragraphs", "inputs"):
            for value in (0, -1, 1.5, True, "3"):
                with self.subTest(key=key, value=value):
                    document = self.valid_document()
                    supporting = document["supporting"]
                    assert isinstance(supporting, dict)
                    embed = supporting["embed"]
                    assert isinstance(embed, dict)
                    throughput = embed["throughput"]
                    assert isinstance(throughput, dict)
                    throughput[key] = value
                    self.assert_refuses(self.dump(document), f"supporting.embed.throughput.{key}")

        for key in ("paragraphs", "inputs"):
            with self.subTest(missing=key):
                document = self.valid_document()
                supporting = document["supporting"]
                assert isinstance(supporting, dict)
                embed = supporting["embed"]
                assert isinstance(embed, dict)
                throughput = embed["throughput"]
                assert isinstance(throughput, dict)
                del throughput[key]
                self.assert_refuses(self.dump(document), f"supporting.embed.throughput.{key}")

    def test_timed_queries_put_the_run_token_at_the_head_of_the_query(self) -> None:
        self.assertEqual(
            build_embed_query("Find invented text.", "Where is the drawer?", "f1c71005"),
            "Instruct: Find invented text.\nQuery: f1c71005 Where is the drawer?",
        )
        self.assertEqual(
            build_rerank_query("Where is the drawer?", "f1c71005"),
            "f1c71005 Where is the drawer?",
        )

    def test_rerank_documents_number_paragraphs_across_the_batch(self) -> None:
        self.assertEqual(build_rerank_documents("Fictitious filler.", 2, 3), (
            "Paragraph 1. Fictitious filler.\nParagraph 2. Fictitious filler.",
            "Paragraph 3. Fictitious filler.\nParagraph 4. Fictitious filler.",
            "Paragraph 5. Fictitious filler.\nParagraph 6. Fictitious filler.",
        ))

    def test_throughput_builder_numbers_distinct_texts_across_the_batch(self) -> None:
        case = EmbedThroughputCase("fixture-throughput", "Fictitious filler.", 2, 3)
        texts = build_throughput_texts(case)
        self.assertEqual(len(texts), case.inputs)
        self.assertEqual(len(set(texts)), case.inputs)
        lines = [line for text in texts for line in text.splitlines()]
        self.assertEqual(len(lines), case.inputs * case.paragraphs)
        self.assertEqual(
            lines,
            [f"Paragraph {number}. {case.filler}" for number in range(1, len(lines) + 1)],
        )

    def test_frontend_unknown_keys_name_the_nearest_valid_key(self) -> None:
        document = self.valid_document()
        frontend = document["frontend"]
        assert isinstance(frontend, dict)
        frontend["positivs"] = frontend.pop("positives")
        self.assert_refuses(self.dump(document), "nearest valid key is 'positives'")

        document = self.valid_document()
        frontend = document["frontend"]
        assert isinstance(frontend, dict)
        positives = frontend["positives"]
        assert isinstance(positives, list)
        case = positives[0]
        assert isinstance(case, dict)
        case["promt"] = case.pop("prompt")
        self.assert_refuses(self.dump(document), "nearest valid key is 'prompt'")

    def test_frontend_refuses_prompt_id_and_duplicate_violations(self) -> None:
        cases = (
            ("prompt", 7, "frontend.positives[0].prompt"),
            ("prompt", "", "frontend.positives[0].prompt"),
            ("id", "Not-a-row-id", "frontend.positives[0].id"),
        )
        for key, value, path in cases:
            with self.subTest(key=key, value=value):
                document = self.valid_document()
                frontend = document["frontend"]
                assert isinstance(frontend, dict)
                positives = frontend["positives"]
                assert isinstance(positives, list)
                case = positives[0]
                assert isinstance(case, dict)
                case[key] = value
                self.assert_refuses(self.dump(document), path)

        document = self.valid_document()
        frontend = document["frontend"]
        assert isinstance(frontend, dict)
        trip = frontend["trip"]
        assert isinstance(trip, dict)
        positives = frontend["positives"]
        assert isinstance(positives, list)
        first = positives[0]
        assert isinstance(first, dict)
        trip["id"] = first["id"]
        self.assert_refuses(self.dump(document), "must be unique within frontend")

    def test_missing_smoke_key_refuses_with_fix(self) -> None:
        self.assert_refuses(self.dump({"version": 1}), "smoke")

    def test_non_string_id_refuses_with_fix(self) -> None:
        document = self.valid_document()
        smoke = document["smoke"]
        assert isinstance(smoke, dict)
        smoke["id"] = 7
        self.assert_refuses(self.dump(document), "smoke.id")

    def test_non_string_prompt_refuses_with_fix(self) -> None:
        document = self.valid_document()
        smoke = document["smoke"]
        assert isinstance(smoke, dict)
        smoke["prompt"] = ["not", "text"]
        self.assert_refuses(self.dump(document), "smoke.prompt")

    def test_non_positive_max_tokens_refuses_with_fix(self) -> None:
        for value in (0, -1):
            with self.subTest(value=value):
                document = self.valid_document()
                smoke = document["smoke"]
                assert isinstance(smoke, dict)
                smoke["max_tokens"] = value
                self.assert_refuses(self.dump(document), "smoke.max_tokens")

    def test_non_integer_max_tokens_refuses_with_fix(self) -> None:
        for value in (1.5, True, "256"):
            with self.subTest(value=value):
                document = self.valid_document()
                smoke = document["smoke"]
                assert isinstance(smoke, dict)
                smoke["max_tokens"] = value
                self.assert_refuses(self.dump(document), "smoke.max_tokens")

    def test_needle_refusals(self) -> None:
        cases = (
            ("expected", "not planted", "needle.expected"),
            ("depth", 0, "needle.depth"),
            ("depth", 1, "needle.depth"),
            ("depth", 0.0, "needle.depth"),
            ("depth", 1.0, "needle.depth"),
            ("depth", 1.5, "needle.depth"),
        )
        for key, value, path in cases:
            with self.subTest(key=key, value=value):
                document = self.valid_document()
                needle = document["needle"]
                assert isinstance(needle, dict)
                needle[key] = value
                self.assert_refuses(self.dump(document), path)

        for missing in ("id", "filler", "planted", "question", "expected", "depth"):
            with self.subTest(missing=missing):
                document = self.valid_document()
                needle = document["needle"]
                assert isinstance(needle, dict)
                del needle[missing]
                self.assert_refuses(self.dump(document), f"needle.{missing}")

        document = self.valid_document()
        needle = document["needle"]
        assert isinstance(needle, dict)
        needle["unexpected"] = True
        self.assert_refuses(self.dump(document), "needle.unexpected")

    def test_blocks_and_needle_prompt(self) -> None:
        case = NeedleCase(
            "fixture-needle",
            "A neutral filler sentence.",
            "The locker code is FICTITIOUS-42.",
            "Return the code alone.",
            "FICTITIOUS-42",
            0.5,
        )
        self.assertEqual(blocks_for(100, 20, 10), 5)
        self.assertEqual(blocks_for(5, 20, 10), 1)
        messages = build_needle_prompt(case, 4)
        self.assertEqual(len(messages), 1)
        content = messages[0]["content"]
        paragraphs = content.splitlines()
        self.assertEqual(paragraphs[-1], case.question)
        self.assertEqual(paragraphs[2], case.planted)
        self.assertEqual(paragraphs[:2], [
            "Paragraph 1. A neutral filler sentence.",
            "Paragraph 2. A neutral filler sentence.",
        ])
        self.assertEqual(len(set(paragraphs[:4])), 4)


class SampleHygiene(unittest.TestCase):
    def test_sample_has_no_site_identity_or_dollar_placeholder(self) -> None:
        text = SAMPLE.read_text()
        site = yaml.safe_load(SITE_EXAMPLE.read_text())
        assert isinstance(site, dict)
        office = site["office"]
        alerts = site["alerts"]
        assert isinstance(office, dict)
        assert isinstance(alerts, dict)
        smtp = alerts["smtp"]
        recipients = alerts["recipients"]
        assert isinstance(smtp, dict)
        assert isinstance(recipients, list)
        mail_domains = {
            address.rsplit("@", 1)[1]
            for address in [smtp["from"], *recipients]
            if isinstance(address, str) and "@" in address
        }

        self.assertNotIn(site["hostname"], text)
        self.assertNotIn(office["name"], text)
        for domain in mail_domains:
            self.assertNotIn(domain, text)
        self.assertNotIn("$", text)


class SchemaTests(unittest.TestCase):
    def assert_schema_refused(self, schema: object, fragment: str) -> None:
        errors: list[SampleError] = []
        check_schema(schema, "structured.schema", errors)
        self.assertTrue(errors)
        self.assertIn(fragment, render_errors(errors))
        for error in errors:
            self.assertTrue(error.fix)

    def test_check_schema_refuses_unsupported_and_bad_shapes(self) -> None:
        base = {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }
        for schema, fragment in (
            ({**base, "pattern": "x"}, "unsupported schema keyword"),
            ({**base, "type": "string"}, "top-level schema type must be object"),
            ({**base, "additionalProperties": True}, "additionalProperties must be false"),
            ({**base, "additionalProperties": {}}, "additionalProperties must be false"),
            ({**base, "required": ["missing"]}, "missing from properties"),
            ({**base, "items": []}, "expected a mapping"),
            ({**base, "minItems": 1.5}, "non-negative integer"),
        ):
            with self.subTest(fragment=fragment):
                self.assert_schema_refused(schema, fragment)

    def test_nested_object_schema_is_accepted_and_typeless_object_refused(self) -> None:
        nested = {
            "type": "object",
            "properties": {
                "inner": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            },
            "required": ["inner"],
            "additionalProperties": False,
        }
        errors: list[SampleError] = []
        check_schema(nested, "structured.schema", errors)
        self.assertEqual(errors, [])
        self.assertEqual(validate({"inner": {"value": "x"}}, nested), ())
        self.assertEqual(validate({"inner": {"value": "x", "extra": 1}}, nested), ("/inner/<additional-property>",))
        typeless = {
            "type": "object",
            "properties": {"inner": {"properties": {"value": {"type": "string"}}}},
        }
        self.assert_schema_refused(typeless, "object keywords require type object")
        self.assertEqual(
            validate({"x": 1}, {"type": "object", "additionalProperties": False}), ("/<additional-property>",)
        )

    def test_validate_reports_supported_keyword_paths_only(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 2, "maxLength": 4},
                "kind": {"type": "string", "enum": ["map", "sort"]},
                "steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 2,
                },
                "confidence": {"type": "integer", "minimum": 0, "maximum": 10},
                "ratio": {"type": "number", "minimum": 0.1, "maximum": 1.0},
                "enabled": {"type": "boolean"},
            },
            "required": ["name", "kind", "steps", "confidence", "ratio", "enabled"],
            "additionalProperties": False,
        }
        valid = {
            "name": "box",
            "kind": "map",
            "steps": ["one"],
            "confidence": 5,
            "ratio": 0.5,
            "enabled": True,
        }
        self.assertEqual(validate(valid, schema), ())
        self.assertEqual(
            validate(
                {
                    "name": "",
                    "kind": "other",
                    "steps": [1, "two", "three"],
                    "confidence": True,
                    "ratio": 2,
                    "enabled": "yes",
                    "extra": "value",
                },
                schema,
            ),
            ("/name", "/kind", "/steps", "/steps/0", "/confidence", "/ratio", "/enabled", "/<additional-property>"),
        )
        self.assertEqual(validate({}, schema), ("/name", "/kind", "/steps", "/confidence", "/ratio", "/enabled"))
        self.assertEqual(validate(True, {"type": "integer"}), ("",))
        self.assertEqual(validate(True, {"type": "number"}), ("",))
        self.assertNotIn("value", validate({"value": 1}, {"type": "string"}))
