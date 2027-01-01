"""Local snapshot views and the offline PDF pipeline in a parse child."""

import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gideon.host import weights
from gideon.parse import converter, settings
from gideon.parse.limits import LAYOUT_THREADS, Limits


def snapshot(root: Path, repo: str, files: tuple[str, ...]) -> settings.ModelSnapshot:
    """Lay out a fictitious hub revision with relative links at each depth."""

    revision = "a" * 40
    directory = weights.repository_dir(repo, root) / "snapshots" / revision
    for index, relative in enumerate(files):
        digest = "sha256:" + f"{index:x}" * 64
        blob = weights.blob_path(repo, digest, root)
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_text(relative, encoding="ascii")
        link = directory / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(weights.blob_link_target(relative, digest))
    return settings.ModelSnapshot(repo.replace("/", "--"), str(directory), files)


class SnapshotView(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.view = root / "view"
        self.view.mkdir()
        self.layout = snapshot(root, "example/layout", ("model.bin", "unused.txt"))
        self.tables = snapshot(root, "example/table-model", ("nested/accurate/model.bin",))
        self.snapshots = (self.layout, self.tables)
        self.nested = Path(self.tables.path) / self.tables.files[0]

    def test_both_named_links_reach_the_original_blobs(self) -> None:
        converter.make_view(self.snapshots, self.view)
        self.assertEqual({path.name for path in self.view.iterdir()}, {
            "example--layout", "example--table-model",
        })
        for model in self.snapshots:
            folder = self.view / model.folder
            self.assertEqual(folder.readlink(), Path(model.path))
            for relative in model.files:
                with self.subTest(folder=model.folder, file=relative):
                    file = folder / relative
                    self.assertFalse(file.readlink().is_absolute())
                    self.assertEqual(file.resolve(strict=True).parent.name, "blobs")
                    self.assertEqual(file.read_text(encoding="ascii"), relative)

    def _refuses(self, kind: str, entry: str) -> None:
        with self.assertRaises(converter.ConverterError) as error:
            converter.make_view(self.snapshots, self.view)
        self.assertEqual(error.exception.kind, kind)
        self.assertEqual(error.exception.entry, entry)
        self.assertEqual(str(error.exception), f"{kind}: {entry}")

    def test_missing_snapshot_names_only_the_folder(self) -> None:
        Path(self.tables.path).rename(self.view.parent / "private-directory")
        self._refuses("folder", self.tables.folder)

    def test_deleted_pinned_file_names_the_nested_path(self) -> None:
        self.nested.unlink()
        self._refuses("file", f"{self.tables.folder}/{self.tables.files[0]}")

    def test_renamed_file_names_only_the_pinned_path(self) -> None:
        self.nested.rename(self.nested.with_name("private-name"))
        self._refuses("file", f"{self.tables.folder}/{self.tables.files[0]}")

    def test_dangling_link_names_the_entry_and_omits_the_blob(self) -> None:
        self.nested.resolve(strict=True).unlink()
        self.assertTrue(self.nested.is_symlink())
        self._refuses("file", f"{self.tables.folder}/{self.tables.files[0]}")

    def test_even_an_unused_pinned_file_must_exist(self) -> None:
        (Path(self.layout.path) / "unused.txt").unlink()
        self._refuses("file", f"{self.layout.folder}/unused.txt")


class OfflineGuard(unittest.TestCase):
    def test_missing_switch_or_mapping_refuses_before_import(self) -> None:
        for kind, environ in (
            ("offline", {}),
            ("snapshots", {settings.HUB_OFFLINE_ENV: settings.HUB_OFFLINE_VALUE}),
        ):
            with (
                self.subTest(kind=kind),
                patch.dict(os.environ, environ, clear=True),
                patch("builtins.__import__", side_effect=AssertionError) as attempted,
            ):
                with self.assertRaises(converter.ConverterError) as error:
                    if kind == "offline":
                        converter.load_converter(Path("/fictitious-view"))
                    else:
                        converter.measure(Path("private-input"), Path("output"), Limits())
                attempted.assert_not_called()
                self.assertEqual(error.exception.kind, kind)
                self.assertIsNone(error.exception.entry)
                self.assertEqual(str(error.exception), kind)


class Status(Enum):
    SUCCESS = "success"
    FAILURE = "failure"


class PdfPipeline(unittest.TestCase):
    """Exercise the child-facing contract with only the pinned API surface present."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "input"
        self.output = self.root / "output"
        self.text = "Fictitious document contents"
        self.source.write_text(self.text, encoding="utf-8")
        pin = snapshot(self.root, "example/layout", ("model.bin",))
        self.enterContext(patch.dict(os.environ, {
            settings.HUB_OFFLINE_ENV: settings.HUB_OFFLINE_VALUE,
            settings.MODEL_SNAPSHOTS_ENV: settings.write_model_snapshots((pin,)),
        }))
        self.enterContext(chdir(self.root))
        self.pdf = object()
        self.cpu = object()
        self.ocr = SimpleNamespace(enabled=False, _engine=None)
        pipeline = SimpleNamespace(ocr_model=self.ocr)
        document = SimpleNamespace(
            pages=[object()], tables=[object(), object()], export_to_markdown=lambda: self.text,
        )
        self.result = SimpleNamespace(status=Status.SUCCESS, document=document)
        self.factory = Mock()
        self.instance = self.factory.return_value
        self.instance.initialized_pipelines = {(type(pipeline), "example"): pipeline}
        self.instance.convert.return_value = self.result
        self.enterContext(patch.dict(sys.modules, {
            "docling.datamodel.accelerator_options": SimpleNamespace(
                AcceleratorDevice=SimpleNamespace(CPU=self.cpu), AcceleratorOptions=SimpleNamespace,
            ),
            "docling.datamodel.base_models": SimpleNamespace(
                InputFormat=SimpleNamespace(PDF=self.pdf), ConversionStatus=Status,
            ),
            "docling.datamodel.pipeline_options": SimpleNamespace(PdfPipelineOptions=SimpleNamespace),
            "docling.document_converter": SimpleNamespace(
                DocumentConverter=self.factory, PdfFormatOption=SimpleNamespace,
            ),
        }))

    def test_only_pdf_initialises_with_local_artifacts_and_ocr_off(self) -> None:
        view = self.root / "view"
        view.mkdir()
        loaded, _, _ = converter.load_converter(view)
        self.assertIs(loaded, self.instance)
        options = self.factory.call_args.kwargs
        self.assertEqual(options["allowed_formats"], [self.pdf])
        self.assertEqual(set(options["format_options"]), {self.pdf})
        pipeline = options["format_options"][self.pdf].pipeline_options
        self.assertEqual(pipeline.artifacts_path, view)
        self.assertIs(pipeline.do_ocr, False)
        self.assertIs(pipeline.enable_remote_services, False)
        self.assertIs(pipeline.allow_external_plugins, False)
        self.assertIs(pipeline.do_table_structure, True)
        self.assertIsNone(pipeline.document_timeout)
        self.assertIs(pipeline.accelerator_options.device, self.cpu)
        self.assertEqual(pipeline.accelerator_options.num_threads, LAYOUT_THREADS)
        self.assertEqual(pipeline.layout_batch_size, 1)
        self.assertEqual(pipeline.table_batch_size, 1)
        self.instance.initialize_pipeline.assert_called_once_with(self.pdf)

    def test_table_model_and_budget_are_independent(self) -> None:
        for tables, budget in ((False, None), (True, 17), (False, 17)):
            with self.subTest(tables=tables, budget=budget):
                converter.load_converter(self.root, table_model=tables, budget=budget)
                options = self.factory.call_args.kwargs["format_options"][self.pdf].pipeline_options
                self.assertIs(options.do_table_structure, tables)
                self.assertEqual(options.document_timeout, budget)
                self.assertIs(options.accelerator_options.device, self.cpu)
                self.assertEqual(options.accelerator_options.num_threads, LAYOUT_THREADS)
                self.assertEqual(options.layout_batch_size, 1)
                self.assertEqual(options.table_batch_size, 1)
                self.assertIs(options.do_ocr, False)

    def test_loaded_ocr_model_must_be_disabled_and_have_no_engine(self) -> None:
        for enabled, engine in ((True, None), (False, object())):
            with self.subTest(enabled=enabled, engine=engine):
                self.ocr.enabled = enabled
                self.ocr._engine = engine
                with self.assertRaises(converter.ConverterError) as error:
                    converter.load_converter(self.root)
                self.assertEqual(error.exception.kind, "ocr")

    def test_measure_writes_only_figures_and_times_each_stage_separately(self) -> None:
        with patch.object(converter, "perf_counter", side_effect=[1, 3, 6, 10, 15]):
            converter.measure(self.source, self.output, Limits())
        self.instance.convert.assert_called_once_with(self.source)
        output = self.output.read_text(encoding="ascii")
        self.assertNotIn(self.text, output)
        self.assertEqual(json.loads(output), {
            "import_seconds": 2,
            "load_seconds": 3,
            "conversion_seconds": 5,
            "status": Status.SUCCESS.value,
            "pages": len(self.result.document.pages),
            "tables": len(self.result.document.tables),
            "markdown_characters": len(self.text),
            "ocr_enabled": False,
        })

    def test_failed_status_leaves_no_output(self) -> None:
        self.result.status = Status.FAILURE
        with self.assertRaises(converter.ConverterError) as error:
            converter.measure(self.source, self.output, Limits())
        self.assertEqual(str(error.exception), "conversion")
        self.assertFalse(self.output.exists())
