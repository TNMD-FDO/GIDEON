"""Sample text copies over temporary stores and separate record replies."""

import json
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import call, patch

from test_index_record import inputs_for

from gideon.host import cas, report, worker
from gideon.host.corpus.record import database_fix
from gideon.host.index import lexical, sample, sampletexts
from gideon.host.index.generations import GenerationInputs
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike, RealHost

PRODUCTION = "/fictitious-production-rendered"
SIBLING = "/fictitious-sibling-rendered"
COMMAND = "index build caselaw --sample"
SOURCE = "fictitious-opinions"
SHARED_TEXT = b"Fictitious shared opinion text."
FILL_TEXT = b"Fictitious fill opinion text."
OLD_TEXT = b"Fictitious formerly selected opinion text."
MATTER_TEXT = b"FICTITIOUS_PRIVATE_MATTER_TEXT"


class RecordHost(RealHost):
    """Serve fake database rows while the store uses the real byte seam."""

    def __init__(self) -> None:
        super().__init__()
        self.scope: list[dict[str, object]] = []
        self.manifest: list[dict[str, object]] = []
        self.jobs: list[dict[str, object]] = []
        self.scope_code = 0
        self.manifest_code = 0
        self.calls: list[tuple[list[str], str]] = []

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, env, timeout, passthrough
        assert input is not None
        args = list(argv)
        self.calls.append((args, input))
        if args == worker.psql_argv(PRODUCTION) and "FROM public.documents AS d" in input:
            rows, code = self.scope, self.scope_code
        elif args == worker.psql_argv(SIBLING) and "FROM public.generation_documents" in input:
            rows, code = self.manifest, self.manifest_code
        elif args == worker.psql_argv(SIBLING) and "procrastinate_jobs" in input:
            rows, code = self.jobs, 0
        else:
            raise AssertionError("unexpected record command")
        return subprocess.CompletedProcess(args, code, "\n".join(json.dumps(row) for row in rows), "")


class CopyTexts(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.production = Path(temporary.name) / "production"
        self.sibling = Path(temporary.name) / "sibling"
        self.host = RecordHost()
        for root in (self.production, self.sibling):
            self.host.mkdir(root, mode=cas.DIRECTORY_MODE)

        self.shared = self.store(SHARED_TEXT, self.production)
        self.fill = self.store(FILL_TEXT, self.production)
        self.old = self.store(OLD_TEXT, self.production)
        self.matter = self.store(MATTER_TEXT, self.production)
        inputs = inputs_for()
        rate = sample.SAMPLE_FILL_MAX // 2
        inside: list[int] = []
        outside: list[int] = []
        for number in range(1, 129):
            (inside if sample.in_fill(inputs.label, f"{number:064x}", rate) else outside).append(number)
        self.gold_id, self.cited_id, self.old_id = outside[:3]
        self.fill_id = inside[0]
        self.host.scope = [
            {"doc_id": f"{number:064x}", "source": SOURCE, "opinion_id": number, "canonical_text_sha256": digest}
            for number, digest in (
                (self.gold_id, self.shared), (self.cited_id, self.shared),
                (self.fill_id, self.fill), (self.old_id, self.old),
            )
        ]
        self.host.scope.sort(key=lambda row: str(row["doc_id"]))
        self.host.manifest = [
            self.manifest_row(number, digest) for number, digest in (
                (self.gold_id, self.shared), (self.cited_id, self.shared), (self.fill_id, self.fill),
            )
        ]
        self.selection = sample.SampleInputs(
            (sample.GoldDocument(sample.source_id(SOURCE, self.gold_id), self.shared),),
            rate, "fictitious-set", cited_source_ids=(sample.source_id(SOURCE, self.cited_id),),
        )
        self.inputs = replace(
            inputs, name=sample.sample_name(inputs.name), snapshot=f"{SOURCE}-2099-01-02",
            courts=("court2", "court1"), geography={**inputs.geography, "court2": inputs.geography["court1"]},
            sample=self.selection,
        )

    def store(self, data: bytes, root: Path) -> str:
        result = cas.put(self.host, data, root=root)
        assert isinstance(result, str), result
        return result

    def manifest_row(self, number: int, digest: str, *, source: str = SOURCE) -> dict[str, object]:
        return {"source_id": sample.source_id(source, number), "canonical_text_sha256": digest, "doc_id": f"{number:064x}"}

    def copy(self, inputs: GenerationInputs | None = None) -> sampletexts.TextCounts | Problem:
        self.host.calls.clear()
        return sampletexts.copy_texts(
            self.host, PRODUCTION, SIBLING, self.inputs if inputs is None else inputs, COMMAND,
            production_root=self.production, sibling_root=self.sibling, monotonic=iter((10.0, 13.0)).__next__,
        )

    def assert_record_reads(self) -> None:
        [(argv, scope), (sibling_argv, manifest)] = self.host.calls
        self.assertEqual(argv, worker.psql_argv(PRODUCTION))
        self.assertEqual(sibling_argv, worker.psql_argv(SIBLING))
        self.assertIn(worker.bind("v_collection", self.inputs.collection), scope)
        self.assertIn(worker.bind("v_source", SOURCE), scope)
        self.assertIn(worker.bind("v_snapshot_date", "2099-01-02"), scope)
        self.assertIn(worker.bind("v_courts", json.dumps(sorted(self.inputs.courts), separators=(",", ":"))), scope)
        self.assertIn("FROM public.documents AS d", scope)
        self.assertIn("FROM public.generation_documents", manifest)
        self.assertIn(worker.bind("v_name", self.inputs.name), manifest)

    def assert_rebuild(self, result: sampletexts.TextCounts | Problem, absent: int) -> None:
        assert isinstance(result, Problem)
        self.assertEqual(result.problem, f"sample manifest has {absent} absent texts")
        self.assertEqual(result.fix,
            "Run sudo python3 -m tools.cistack down --wipe, then sudo python3 -m tools.cistack up, "
            f"then {report.command(COMMAND)}, then {report.command(f'index promote {self.inputs.name}')}.",
        )

    def test_copies_gold_cited_and_fill_once_per_text_and_refills_only_missing_objects(self) -> None:
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
        ):
            self.assertEqual(self.copy(), sampletexts.TextCounts(3, 2, 2, 0, 3))
            self.assertEqual(read.call_args_list, [call(cas.object_path(digest, self.production)) for digest in sorted((self.shared, self.fill))])
            self.assertEqual({item.args[0] for item in create.call_args_list}, {
                cas.object_path(self.shared, self.sibling), cas.object_path(self.fill, self.sibling),
            })
            self.assertEqual(create.call_count, 2)
        self.assert_record_reads()
        for digest, data in ((self.shared, SHARED_TEXT), (self.fill, FILL_TEXT)):
            self.assertEqual(cas.get(self.host, digest, root=self.sibling), data)
        self.assertFalse(cas.object_path(self.old, self.sibling).exists())
        self.assertFalse(cas.object_path(self.matter, self.sibling).exists())

        shared_path = cas.object_path(self.shared, self.sibling)
        shared_state = shared_path.stat()
        cas.object_path(self.fill, self.sibling).unlink()
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
        ):
            self.assertEqual(self.copy(), sampletexts.TextCounts(3, 2, 1, 1, 3))
            read.assert_called_once_with(cas.object_path(self.fill, self.production))
            create.assert_called_once_with(cas.object_path(self.fill, self.sibling), FILL_TEXT, mode=cas.OBJECT_MODE)
            read.reset_mock()
            create.reset_mock()
            self.assertEqual(self.copy(), sampletexts.TextCounts(3, 2, 0, 2, 3))
            read.assert_not_called()
            create.assert_not_called()
        self.assertEqual(shared_path.stat().st_ino, shared_state.st_ino)

    def test_gold_hash_names_no_object_to_copy(self) -> None:
        gold = replace(self.selection.gold[0], sha256=self.matter)
        inputs = replace(self.inputs, sample=replace(self.selection, gold=(gold,)))
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
            patch.object(self.host, "stat", wraps=self.host.stat) as check,
        ):
            self.assertEqual(self.copy(inputs), sampletexts.TextCounts(3, 2, 2, 0, 3))
        self.assert_record_reads()
        self.assertEqual(read.call_count, 2)
        self.assertEqual(create.call_count, 2)
        for root in (self.production, self.sibling):
            path = cas.object_path(self.matter, root)
            self.assertNotIn(call(path), read.call_args_list)
            self.assertNotIn(call(path), check.call_args_list)
            self.assertNotIn(path, [item.args[0] for item in create.call_args_list])
        self.assertFalse(cas.object_path(self.matter, self.sibling).exists())

    def test_matter_manifest_names_are_stat_checked_only_in_the_sibling_and_refuse(self) -> None:
        matter_path = cas.object_path(self.matter, self.sibling)
        self.host.manifest.extend(
            self.manifest_row(number, self.matter, source="fictitious-matter") for number in (901, 902)
        )
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
            patch.object(self.host, "stat", wraps=self.host.stat) as check,
        ):
            result = self.copy()
        self.assert_rebuild(result, 1)
        self.assert_record_reads()
        self.assertEqual(read.call_count, 2)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(check.call_args_list.count(call(matter_path)), 1)
        self.assertNotIn(call(cas.object_path(self.matter, self.production)), check.call_args_list)
        self.assertNotIn(call(cas.object_path(self.matter, self.production)), read.call_args_list)
        self.assertNotIn(matter_path, [item.args[0] for item in create.call_args_list])
        self.assertFalse(matter_path.exists())
        self.assertNotIn(self.matter, repr(result))
        self.assertNotIn(MATTER_TEXT.decode(), repr(result))

    def test_job_arguments_are_never_read_for_text_names(self) -> None:
        gold = replace(self.selection.gold[0], sha256=self.matter)
        queued = replace(self.inputs, sample=replace(self.selection, gold=(gold,)))
        self.host.jobs.append({"id": 901, "args": lexical.job_arguments(queued)})
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
            patch.object(self.host, "stat", wraps=self.host.stat) as check,
        ):
            self.assertEqual(self.copy(), sampletexts.TextCounts(3, 2, 2, 0, 3))
        self.assert_record_reads()
        self.assertNotIn(call(cas.object_path(self.matter, self.production)), read.call_args_list)
        self.assertNotIn(call(cas.object_path(self.matter, self.production)), check.call_args_list)
        self.assertNotIn(call(cas.object_path(self.matter, self.sibling)), check.call_args_list)
        self.assertNotIn(cas.object_path(self.matter, self.sibling), [item.args[0] for item in create.call_args_list])
        self.assertFalse(cas.object_path(self.matter, self.sibling).exists())

    def test_earlier_gold_text_is_kept_if_present_and_never_refilled_from_the_manifest(self) -> None:
        self.host.manifest.append(self.manifest_row(self.old_id, self.old))
        old_gold = sample.GoldDocument(sample.source_id(SOURCE, self.old_id), self.old)
        earlier = replace(self.inputs, sample=replace(self.selection, gold=(*self.selection.gold, old_gold)))
        self.assertEqual(self.copy(earlier), sampletexts.TextCounts(4, 3, 3, 0, 3))
        old_path = cas.object_path(self.old, self.sibling)
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
        ):
            self.assertEqual(self.copy(), sampletexts.TextCounts(3, 2, 0, 2, 3))
            self.assertTrue(old_path.exists())
            old_path.unlink()
            self.assert_rebuild(self.copy(), 1)
            read.assert_not_called()
            create.assert_not_called()
        self.assertFalse(old_path.exists())
        self.assert_record_reads()

    def test_missing_production_text_returns_the_store_problem(self) -> None:
        cas.object_path(self.shared, self.production).unlink()
        expected = cas.get(self.host, self.shared, root=self.production)
        self.assertIsInstance(expected, Problem)
        self.assertEqual(self.copy(), expected)
        self.assertFalse(cas.object_path(self.shared, self.sibling).exists())
        self.assertEqual(len(self.host.calls), 1)

    def test_mismatched_production_text_returns_the_store_problem(self) -> None:
        path = cas.object_path(self.shared, self.production)
        path.chmod(0o600)
        path.write_bytes(b"Fictitious damaged opinion text.")
        expected = cas.get(self.host, self.shared, root=self.production)
        self.assertIsInstance(expected, Problem)
        self.assertEqual(self.copy(), expected)
        self.assertFalse(cas.object_path(self.shared, self.sibling).exists())
        self.assertEqual(len(self.host.calls), 1)

    def test_absent_sibling_root_refuses_before_the_scope_read(self) -> None:
        self.sibling.rmdir()
        result = self.copy()
        assert isinstance(result, Problem)
        self.assertIn("sibling case-law store root", result.problem)
        self.assertEqual(result.fix, f"Run sudo python3 -m tools.cistack up, then run {report.command(COMMAND)} again.")
        self.assertEqual(self.host.calls, [])
        self.assertFalse(self.sibling.exists())

    def test_empty_scope_and_manifest_copy_nothing(self) -> None:
        self.host.scope = []
        self.host.manifest = []
        with (
            patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
            patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
        ):
            self.assertEqual(self.copy(), sampletexts.TextCounts(0, 0, 0, 0, 3))
            read.assert_not_called()
            create.assert_not_called()
        self.assert_record_reads()

    def test_scope_read_failures_refuse_before_any_copy(self) -> None:
        valid = self.host.scope[:]
        cases: tuple[tuple[int, list[dict[str, object]], str], ...] = (
            (3, valid, "document scope read failed (exit 3)"),
            (0, [*valid, {"unexpected": "Fictitious private diagnostic"}], "document scope row is invalid"),
        )
        for code, rows, problem in cases:
            with self.subTest(code=code):
                self.host.scope, self.host.scope_code = rows, code
                with (
                    patch.object(self.host, "read_bytes", wraps=self.host.read_bytes) as read,
                    patch.object(self.host, "create_exclusive", wraps=self.host.create_exclusive) as create,
                ):
                    self.assertEqual(self.copy(), Problem(problem, database_fix(PRODUCTION, COMMAND)))
                    read.assert_not_called()
                    create.assert_not_called()
                self.assertEqual(len(self.host.calls), 1)

    def test_failed_or_invalid_manifest_read_returns_the_record_problem(self) -> None:
        valid = self.host.manifest[:]
        cases: tuple[tuple[int, list[dict[str, object]], str], ...] = (
            (3, valid, "generation manifest read failed (exit 3)"),
            (0, [*valid, {"unexpected": "Fictitious private diagnostic"}], "generation manifest row is invalid"),
        )
        for code, rows, problem in cases:
            with self.subTest(code=code):
                self.host.manifest, self.host.manifest_code = rows, code
                self.assertEqual(self.copy(), Problem(problem, database_fix(SIBLING, COMMAND)))
                self.assert_record_reads()
