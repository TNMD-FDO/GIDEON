"""Gold and cited case intake and sample command loading over fictitious eval sets."""

import argparse
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import cast
from unittest.mock import patch

import test_index_build
from test_corpus_install import NOW, RENDERED, SITE_PATH, FakeHost
from test_evaluation_set import (
    _judgment,
    _judgment_case,
    _research_qa_case,
    _synthetic_case,
    _write,
    _write_research_cases,
    _write_signoffs,
)

from gideon.evaluation import evalset, judgments, sample, signoffs
from gideon.host import worker
from gideon.host.index.generations import COLLECTIONS, generation_name
from gideon.host.index.sample import SAMPLE_FILL_PER_MILLION, GoldDocument, SampleInputs
from gideon.host.render.ci import CI_ROOT

PRIVATE = "FICTITIOUS PRIVATE QUESTION AND ANSWER SENTINEL"


def _treatment_case(number: int, cited: int) -> dict[str, object]:
    case = _synthetic_case(f"research-qa-treatment-{number:03}", category="treatment")
    identifier = f"fictitious-treatment:opinion:{number}"
    case["cluster_id"] = identifier
    gold = cast(list[dict[str, object]], case["gold"])
    gold[0].update(source_id=identifier, cluster=cited)
    expected = cast(dict[str, object], case["expected"])
    expected["must_cite"] = [identifier]
    relation = cast(dict[str, object], expected["relation"])
    relation.update(citing=identifier, cited=cited, actor=identifier)
    return case


class GoldIntake(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.checkout = Path(directory.name)
        self.root = self.checkout / evalset.SET_ROOT
        cases = tuple(_judgment_case(f"judgments-{number:03}", question=PRIVATE) for number in range(1, 4))
        _write(self.root, "judgments/queries.jsonl", "\n".join(json.dumps(case) for case in cases))
        self.judged = (
            replace(_judgment("judgments-001"), source_id="fictitious:opinion:9", sha256="b" * 64),
            replace(_judgment("judgments-002"), source_id="fictitious:opinion:1", sha256="a" * 64),
            replace(_judgment("judgments-003"), source_id="fictitious:opinion:9", sha256="b" * 64),
        )
        _write(self.root, judgments.JUDGMENTS_PATH.as_posix(),
               "".join(judgments.serialize(row) for row in self.judged).rstrip("\n"))
        _write_research_cases(self.root, (_research_qa_case(question=PRIVATE),))
        self.signed = signoffs.SignOff(
            "research-qa-001", PRIVATE,
            ("fictitious:opinion:9", "fictitious:opinion:5", "fictitious:opinion:1"),
            "CHU-attorney-1", "2099-01-03",
        )
        _write_signoffs(self.root, (self.signed,))
        self.args = argparse.Namespace(collection=COLLECTIONS[0].name, sample=True, lockfile=None)

    def load(self) -> evalset.LoadedSet:
        result = evalset.load_set(self.root)
        self.assertTrue(result.ok, result.findings)
        assert result.loaded is not None
        return result.loaded

    def test_gold_is_sorted_deduplicated_and_keeps_judged_hashes(self) -> None:
        loaded = self.load()
        self.assertEqual(sample.gold_documents(loaded), (
            GoldDocument("fictitious:opinion:1", self.judged[1].sha256),
            GoldDocument("fictitious:opinion:5", None),
            GoldDocument("fictitious:opinion:9", self.judged[0].sha256),
        ))
        self.assertEqual(sample.gold_documents(replace(loaded, judgments=(), signoffs=())), ())
        self.assertEqual(sample.gold_documents(replace(loaded, judgments=())), tuple(
            GoldDocument(identifier, None) for identifier in sorted(self.signed.must_cite)
        ))

    def test_gold_hashes_keep_every_judged_hash_and_the_same_sorted_ids_as_documents(self) -> None:
        self.judged = (*self.judged[:2], replace(self.judged[2], sha256="c" * 64))
        _write(self.root, judgments.JUDGMENTS_PATH.as_posix(),
               "".join(judgments.serialize(row) for row in self.judged).rstrip("\n"))
        loaded = self.load()
        hashes = sample.gold_hashes(loaded)
        self.assertEqual(hashes, {
            self.judged[1].source_id: frozenset({self.judged[1].sha256}),
            self.signed.must_cite[1]: frozenset(),
            self.judged[0].source_id: frozenset({self.judged[0].sha256, self.judged[2].sha256}),
        })
        self.assertEqual(tuple(hashes), tuple(sorted(hashes)))
        documents = sample.gold_documents(loaded)
        self.assertEqual(tuple(hashes), tuple(document.source_id for document in documents))
        self.assertEqual(documents[-1].sha256, self.judged[2].sha256)
        self.assertEqual(sample.gold_hashes(replace(loaded, judgments=(), signoffs=())), {})
        self.assertEqual(sample.gold_hashes(replace(loaded, judgments=())), {
            source_id: frozenset() for source_id in sorted(self.signed.must_cite)
        })

    def test_cited_clusters_include_tuning_and_held_out_cases_and_skip_retired_and_disputed(self) -> None:
        retired = _treatment_case(1, 133)
        tuning = _treatment_case(2, 122)
        tuning["supersedes"] = retired["id"]
        held = _treatment_case(3, 111)
        shared = _treatment_case(4, 122)
        disputed = _treatment_case(5, 144)
        _write_research_cases(self.root, (
            _research_qa_case(question=PRIVATE), retired, tuning, held, shared, disputed,
            _synthetic_case(),
        ))
        _write(self.root, "research-qa/cases.held-out.ids", str(held["id"]))

        loaded = self.load()

        self.assertEqual(loaded.held_out_ids, {held["id"]})
        self.assertNotIn(retired["id"], loaded.active_ids)
        self.assertEqual(sample.cited_clusters(loaded), (111, 122, 144))
        # The sign-off file accepts disputes for synthesis. Exercise a treatment
        # dispute at the loaded-set boundary.
        disputed_set = replace(loaded, disputed_ids=frozenset({str(disputed["id"])}))
        self.assertEqual(sample.cited_clusters(disputed_set), (111, 122))

    def test_treatment_cited_cluster_leaves_both_gold_views_equal(self) -> None:
        harvest = _research_qa_case(question=PRIVATE)
        lookup = _synthetic_case()
        _write_research_cases(self.root, (harvest, lookup))
        without_cited = self.load()
        treatment = _synthetic_case(category="treatment")
        _write_research_cases(self.root, (harvest, treatment))
        with_cited = self.load()

        expected = cast(dict[str, object], treatment["expected"])
        relation = cast(dict[str, object], expected["relation"])
        self.assertEqual(sample.cited_clusters(without_cited), ())
        self.assertEqual(sample.cited_clusters(with_cited), (relation["cited"],))
        self.assertEqual(sample.gold_documents(with_cited), sample.gold_documents(without_cited))
        self.assertEqual(sample.gold_hashes(with_cited), sample.gold_hashes(without_cited))

    def test_sample_command_loads_the_release_set_and_passes_inputs_and_exit_code(self) -> None:
        cited = 111
        _write_research_cases(self.root, (_research_qa_case(question=PRIVATE), _treatment_case(1, cited)))
        loaded = self.load()
        output, errors = io.StringIO(), io.StringIO()
        host, site_path = FakeHost(), self.checkout / "fictitious-site.yaml"
        with (
            patch.object(sample, "__file__", str(self.checkout / "gideon/evaluation/sample.py")),
            patch.object(sample.build, "run_index_build", return_value=3) as build,
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(sample.run_sample_build(self.args, host=host, site_path=site_path), 3)
        build.assert_called_once_with(
            self.args, checkout=self.checkout, host=host, site_path=site_path, header=sample.context_header.RELEASE_HEADER,
            report_generation=None, sample=SampleInputs(
                sample.gold_documents(loaded), SAMPLE_FILL_PER_MILLION, loaded.version,
                cited_clusters=(cited,),
            ),
        )
        self.assertEqual((output.getvalue(), errors.getvalue()), ("", ""))
        self.assertNotIn(PRIVATE, repr(build.call_args))

    def test_sample_entry_builds_the_named_header_generation_on_the_ci_sibling(self) -> None:
        fixture = test_index_build.Build()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        label = fixture.fixture.labels[0]
        fixture.host.current_label = label
        args = argparse.Namespace(collection=self.args.collection, sample=True, lockfile=label)
        bare = fixture.inputs(label)
        space = f"{bare.embedding_space}-h1"
        name = f"{generation_name(bare.collection, label, space)}__sample"
        real_build = partial(
            sample.build.run_index_build, rendered_dir=RENDERED,
            work_root=fixture.fixture.work,
            sources=(fixture.fixture.source,),
            stage_clock=sample.build.StageClock(clock=lambda: NOW, sleep=lambda _seconds: None, monotonic=lambda: 0.0),
        )
        loaded = self.load()
        shutil.copytree(fixture.fixture.checkout, self.checkout, dirs_exist_ok=True)
        reported: list[str] = []
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(sample.build, "run_index_build", new=real_build),
            patch.object(fixture.host, "read_text", wraps=fixture.host.read_text) as read_text,
            patch.object(fixture.host, "read_bytes", wraps=fixture.host.read_bytes) as read_bytes,
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors),
        ):
            code = sample.run_sample_build(
                args, checkout=self.checkout, host=fixture.host, site_path=SITE_PATH,
                header="h1", report_generation=reported.append,
            )

        self.assertEqual((code, errors.getvalue()), (0, ""), output.getvalue())
        self.assertEqual(set(fixture.host.generations), {name})
        self.assertEqual(reported, [name])
        text_paths = {Path(item.args[0]) for item in read_text.call_args_list}
        self.assertTrue({self.checkout / path for path in ("models.lock", "courts.yaml", "config/egress.yaml")} <= text_paths)
        lockfiles = {self.checkout / "corpus/lockfiles" / f"{label}.yaml" for label in fixture.fixture.labels}
        self.assertTrue(lockfiles <= {Path(item.args[0]) for item in read_bytes.call_args_list})
        self.assertEqual(fixture.host.generations[name].embedding_space, space)
        reads = [directory for directory, sql in fixture.host.statement_directories
                 if "row_to_json(generation)" in sql and worker.bind("v_name", name) in sql]
        self.assertTrue(reads)
        self.assertEqual(set(reads), {str(CI_ROOT)})
        dense = fixture.host.deferred[-1]
        self.assertEqual((dense["name"], dense["header"]), (name, "h1"))
        self.assertEqual(dense["sample"], {
            "gold": [{"source_id": gold.source_id, "sha256": gold.sha256} for gold in sample.gold_documents(loaded)],
            "fill_per_million": SAMPLE_FILL_PER_MILLION,
        })

    def test_active_case_gold_keeps_hashes_over_must_cites_and_excludes_retired_cases(self) -> None:
        retired = _synthetic_case()
        retired_gold = cast(list[dict[str, object]], retired["gold"])
        retired_gold[0].update(source_id="fictitious:opinion:2", sha256="e" * 64)
        retired["cluster_id"] = retired_gold[0]["source_id"]
        retired["expected"] = {"answer": PRIVATE, "must_cite": [retired_gold[0]["source_id"]]}

        active = _synthetic_case("research-qa-lookup-002")
        gold = cast(list[dict[str, object]], active["gold"])
        gold[0].update(source_id="fictitious:opinion:5", sha256="c" * 64)
        gold.extend((
            {**gold[0], "source_id": "fictitious:opinion:3", "sha256": "d" * 64},
            {**gold[0], "source_id": self.judged[0].source_id, "sha256": self.judged[0].sha256},
            dict(gold[0]),
        ))
        active["expected"] = {"answer": PRIVATE, "must_cite": sorted({str(entry["source_id"]) for entry in gold})}
        active["cluster_id"] = gold[0]["source_id"]
        active["supersedes"] = retired["id"]
        _write_research_cases(self.root, (_research_qa_case(question=PRIVATE), retired, active))

        loaded = self.load()
        self.assertNotIn(retired["id"], loaded.active_ids)
        self.assertEqual(sample.gold_documents(loaded), (
            GoldDocument(self.judged[1].source_id, self.judged[1].sha256),
            GoldDocument(str(gold[1]["source_id"]), str(gold[1]["sha256"])),
            GoldDocument(str(gold[0]["source_id"]), str(gold[0]["sha256"])),
            GoldDocument(self.judged[0].source_id, self.judged[0].sha256),
        ))
        self.assertEqual(sample.gold_documents(replace(loaded, judgments=(), signoffs=())), (
            GoldDocument(str(gold[1]["source_id"]), str(gold[1]["sha256"])),
            GoldDocument(str(gold[0]["source_id"]), str(gold[0]["sha256"])),
            GoldDocument(str(gold[2]["source_id"]), str(gold[2]["sha256"])),
        ))
        # The gold-drop gate reads the same gold: a case's hash joins a
        # judged id's, and a retired case's gold reaches neither reader.
        hashes = sample.gold_hashes(loaded)
        self.assertEqual(tuple(hashes), tuple(document.source_id for document in sample.gold_documents(loaded)))
        self.assertEqual(hashes[str(gold[0]["source_id"])], frozenset({str(gold[0]["sha256"])}))
        self.assertEqual(hashes[str(gold[1]["source_id"])], frozenset({str(gold[1]["sha256"])}))
        self.assertIn(self.judged[0].sha256, hashes[self.judged[0].source_id])
        self.assertNotIn(str(retired_gold[0]["source_id"]), hashes)

    def test_disputed_case_gold_leaves_both_views_and_shared_documents_keep_other_hashes(self) -> None:
        shared = _synthetic_case("research-qa-synthesis-001", category="synthesis")
        shared_gold = cast(list[dict[str, object]], shared["gold"])
        shared_gold[0].update(source_id="fictitious:opinion:3", sha256="d" * 64)
        shared["cluster_id"] = shared_gold[0]["source_id"]
        shared["expected"] = {"answer": PRIVATE, "must_cite": [shared_gold[0]["source_id"]]}

        disputed = _synthetic_case("research-qa-synthesis-002", category="synthesis")
        gold = cast(list[dict[str, object]], disputed["gold"])
        gold[0].update(source_id="fictitious:opinion:7", sha256="f" * 64)
        gold.extend((
            {**gold[0], "source_id": shared_gold[0]["source_id"], "sha256": "e" * 64},
            {**gold[0], "source_id": self.judged[0].source_id, "sha256": "e" * 64},
        ))
        disputed["cluster_id"] = gold[0]["source_id"]
        disputed["expected"] = {"answer": PRIVATE, "must_cite": sorted(str(entry["source_id"]) for entry in gold)}
        _write_research_cases(self.root, (_research_qa_case(question=PRIVATE), shared, disputed))
        _write_signoffs(self.root, (self.signed, signoffs.Dispute(str(disputed["id"]), "CHU-attorney-1", "2099-01-04")))

        loaded = self.load()
        self.assertEqual(loaded.disputed_ids, frozenset({disputed["id"]}))
        self.assertIn(disputed["id"], loaded.active_ids)
        expected = {
            self.judged[1].source_id: frozenset({self.judged[1].sha256}),
            str(shared_gold[0]["source_id"]): frozenset({str(shared_gold[0]["sha256"])}),
            self.signed.must_cite[1]: frozenset(),
            self.judged[0].source_id: frozenset({self.judged[0].sha256}),
        }
        hashes = sample.gold_hashes(loaded)
        self.assertEqual(hashes, expected)
        self.assertEqual(tuple(hashes), tuple(sorted(expected)))
        self.assertEqual(sample.gold_documents(loaded), (
            GoldDocument(self.judged[1].source_id, self.judged[1].sha256),
            GoldDocument(str(shared_gold[0]["source_id"]), str(shared_gold[0]["sha256"])),
            GoldDocument(self.signed.must_cite[1], None),
            GoldDocument(self.judged[0].source_id, self.judged[0].sha256),
        ))
        self.assertNotIn(str(gold[0]["source_id"]), hashes)

        undisputed = sample.gold_hashes(replace(loaded, disputed_ids=frozenset()))
        self.assertEqual(undisputed[str(gold[0]["source_id"])], frozenset({str(gold[0]["sha256"])}))
        self.assertEqual(undisputed[self.judged[0].source_id], frozenset({self.judged[0].sha256, "e" * 64}))

    def test_loader_findings_refuse_before_build_and_hide_case_values(self) -> None:
        case = _judgment_case(question=PRIVATE)
        case["review"] = {"by": PRIVATE, "on": "2099-01-03", "accepted_flags": []}
        _write(self.root, "judgments/queries.jsonl", json.dumps(case))
        result = evalset.load_set(self.root)
        self.assertTrue(result.findings)
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(sample, "__file__", str(self.checkout / "gideon/evaluation/sample.py")),
            patch.object(sample.build, "run_index_build") as build,
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(sample.run_sample_build(self.args), 1)
        build.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue().splitlines(), [finding.text() for finding in result.findings])
        self.assertIn("judgments/queries.jsonl:id judgments-001", errors.getvalue())
        self.assertIn("Fix:", errors.getvalue())
        self.assertNotIn(PRIVATE, errors.getvalue())
