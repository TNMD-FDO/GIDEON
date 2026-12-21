"""Discovery document metadata counts and the unproven command verdict."""

import hashlib
import json
import unittest
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from test_evaluation_run import EvalHost, _invoke, _run_context, _run_kwargs
from test_evaluation_set import _write

from gideon.evaluation import discovery_slice
from gideon.evaluation.evalset import LoadedSet, load_set, select_cases
from gideon.evaluation.results import CaseResult
from gideon.evaluation.slices import SLICE_RUNNERS


def _document_case(case_id: str, data: bytes, pages: int) -> dict[str, object]:
    return {
        "id": case_id,
        "suite": "build-gates",
        "category": "discovery-50",
        "branch": "legal",
        "source": {
            "collection": "govinfo",
            "ref": f"fictional-{case_id}",
            "url": f"https://example.test/{case_id}.pdf",
            "name": f"fictional-{case_id}.pdf",
            "retrieved": "2099-01-03",
        },
        "rights": "government-work",
        "file": {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "pages": pages},
        "shapes": ["unstamped"],
        "labels": ["public"],
        "cluster_id": case_id,
        "review": {"by": "CSA-1", "on": "2099-01-04"},
        "notes": "Fictitious stand-in document.",
    }


class DiscoverySlice(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())) / "eval-v9"
        self.documents = self.root / "build-gates/discovery-50"
        self.documents.mkdir(parents=True)
        cases = []
        for index, pages in enumerate((4, 2, 7), start=901):
            case_id = f"discovery-{index}"
            data = f"Fictitious stand-in bytes for {case_id}.".encode()
            (self.documents / f"{case_id}.pdf").write_bytes(data)
            cases.append(_document_case(case_id, data, pages))
        cases[-1]["supersedes"] = cases[0]["id"]
        _write(self.root, "build-gates/discovery-50.jsonl", "\n".join(json.dumps(case) for case in cases))
        _write(self.root, "slices/discovery-50/sample.ids", "\n".join(str(case["id"]) for case in reversed(cases)))
        result = load_set(self.root)
        self.assertTrue(result.ok, result.findings)
        self.loaded = cast(LoadedSet, result.loaded)
        self.counted = select_cases(self.loaded, "discovery-50").counted
        self.pages = sum(
            cast(int, cast(Mapping[str, object], self.loaded.cases_by_id[case_id]["file"])["pages"])
            for case_id in self.counted
        )

    def test_runner_reports_only_counted_documents_and_pages(self) -> None:
        context = _run_context()
        result = discovery_slice.run_discovery(self.loaded, "discovery-50", context)
        self.assertFalse(result.verdict)
        self.assertIsNone(result.gated_cases)
        self.assertEqual(result.results, tuple(
            CaseResult(case_id, 1, "fail", {"problem": discovery_slice.REASON}) for case_id in self.counted
        ))
        self.assertEqual(result.report.splitlines(), [
            f"{len(self.counted)} documents counted, {self.pages} pages",
            discovery_slice.UNPROVEN_LINE,
        ])
        self.assertIn("unproven", result.report)
        self.assertIn("no reader exists", result.report)
        self.assertNotIn("Fictitious stand-in", result.report)
        self.assertEqual(cast(EvalHost, context.host).calls, [])

    def test_a_listed_case_of_another_category_fails_by_id_and_is_not_counted(self) -> None:
        rule = {
            "id": "count-gates-staged-01", "suite": "build-gates", "category": "count-gates",
            "branch": "legal", "rule": "Every court is staged.", "labels": ["spec"],
            "cluster_id": "count-gates-staged-01", "review": {"by": "CSA-1", "on": "2099-01-04"},
        }
        _write(self.root, "build-gates/count-gates.jsonl", json.dumps(rule))
        ids = (self.root / "slices/discovery-50/sample.ids").read_text(encoding="utf-8")
        _write(self.root, "slices/discovery-50/sample.ids", f"{ids.rstrip()}\ncount-gates-staged-01")
        result = load_set(self.root)
        self.assertTrue(result.ok, result.findings)
        loaded = cast(LoadedSet, result.loaded)
        self.assertIn("count-gates-staged-01", select_cases(loaded, "discovery-50").counted)

        outcome = discovery_slice.run_discovery(loaded, "discovery-50", _run_context())
        self.assertFalse(outcome.verdict)
        self.assertIn(
            CaseResult("count-gates-staged-01", 1, "fail", {"problem": discovery_slice.MISPLACED}),
            outcome.results,
        )
        self.assertEqual(outcome.report.splitlines(), [
            f"{len(self.counted)} documents counted, {self.pages} pages",
            f"count-gates-staged-01: fail ({discovery_slice.MISPLACED})",
            discovery_slice.UNPROVEN_LINE,
        ])

    def test_temporary_set_bytes_and_command_path(self) -> None:
        self.assertEqual(self.counted, tuple(
            case_id for case_id in self.loaded.slices["discovery-50"] if case_id in self.loaded.active_ids
        ))
        for case_id, case in self.loaded.cases_by_id.items():
            with self.subTest(case_id=case_id):
                data = (self.documents / f"{case_id}.pdf").read_bytes()
                document = cast(Mapping[str, object], case["file"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), document["sha256"])
                self.assertEqual(len(data), document["bytes"])

        host = EvalHost()
        spec = SLICE_RUNNERS["discovery-50"]
        code, stdout, stderr = _invoke(
            ["eval", "run", "--slice", "discovery-50", "--set", str(self.root)], **_run_kwargs(host),
        )
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("load: ok", stdout)
        self.assertIn(f"{len(self.counted)} documents counted, {self.pages} pages", stdout)
        self.assertIn(discovery_slice.UNPROVEN_LINE, stdout.splitlines())
        self.assertIn("verdict FAIL", stdout)
        self.assertIn("record: ok — skipped", stdout)
        self.assertIn(spec.gate_fail, stdout)
        self.assertIn(spec.gate_fix, stdout)
        self.assertNotIn("Fictitious stand-in", stdout + stderr)
        self.assertFalse(host.calls)
