"""Load the pinned PDF pipeline offline and measure one conversion in a parse child."""

import json
import os
import stat
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from .limits import LAYOUT_THREADS, Limits
from .settings import (
    HUB_OFFLINE_ENV,
    HUB_OFFLINE_VALUE,
    MODEL_SNAPSHOTS_ENV,
    ModelSnapshot,
    read_model_snapshots,
)


class ConverterError(Exception):
    """A closed reason and, for a view failure, the release entry alone."""

    def __init__(
        self,
        kind: Literal[
            "snapshots", "folder", "file", "link", "offline", "load", "ocr", "conversion"
        ],
        entry: str | None = None,
    ) -> None:
        self.kind = kind
        self.entry = entry
        super().__init__(kind if entry is None else f"{kind}: {entry}")


def _mode(path: Path) -> int:
    """Follow snapshot links, treating inaccessible entries as missing."""

    try:
        return path.stat().st_mode
    except OSError:
        return 0


def make_view(snapshots: tuple[ModelSnapshot, ...], directory: Path) -> None:
    """Expose whole snapshots so their relative links still reach the repository blobs."""

    if not snapshots:
        raise ConverterError("snapshots")
    for folder, path, files in snapshots:
        snapshot = Path(path)
        if not stat.S_ISDIR(_mode(snapshot)):
            raise ConverterError("folder", folder)
        for relative in files:
            file = snapshot / relative
            if not stat.S_ISREG(_mode(file)) or not os.access(file, os.R_OK):
                raise ConverterError("file", f"{folder}/{relative}")
        try:
            (directory / folder).symlink_to(snapshot, target_is_directory=True)
        except OSError:
            raise ConverterError("link", folder) from None


def _ocr_state(converter: Any) -> bool:
    """Read back from the built pipeline that OCR is off and no engine exists."""

    (pipeline,) = converter.initialized_pipelines.values()
    model = pipeline.ocr_model
    enabled = model.enabled
    if enabled is not False or getattr(model, "_engine", None) is not None:
        raise ConverterError("ocr")
    return enabled


def load_converter(
    view: Path, *, table_model: bool = True, budget: int | None = None,
) -> tuple[Any, float, float]:
    """Load the offline PDF pipeline and return the converter, import seconds and load seconds."""

    if os.environ.get(HUB_OFFLINE_ENV) != HUB_OFFLINE_VALUE:
        raise ConverterError("offline")
    start = perf_counter()
    try:
        from docling.datamodel.accelerator_options import (  # type: ignore[import-not-found]
            AcceleratorDevice,
            AcceleratorOptions,
        )
        from docling.datamodel.base_models import InputFormat  # type: ignore[import-not-found]
        from docling.datamodel.pipeline_options import PdfPipelineOptions  # type: ignore[import-not-found]
        from docling.document_converter import DocumentConverter, PdfFormatOption  # type: ignore[import-not-found]

        imported = perf_counter()
        options = PdfPipelineOptions(
            artifacts_path=view,
            accelerator_options=AcceleratorOptions(device=AcceleratorDevice.CPU, num_threads=LAYOUT_THREADS),
            layout_batch_size=1,  # A failed batch should cost only the page that failed.
            table_batch_size=1,  # exempt: isolate table-stage failures to one page too.
            do_table_structure=table_model,
            document_timeout=budget,
            do_ocr=False,
            enable_remote_services=False,
            allow_external_plugins=False,
        )
        converter = DocumentConverter(
            allowed_formats=[InputFormat.PDF],
            format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)},
        )
        converter.initialize_pipeline(InputFormat.PDF)
    except Exception as exc:
        raise ConverterError("load") from exc
    _ocr_state(converter)
    return converter, imported - start, perf_counter() - imported


def measure(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Write figures alone for one PDF under the parse child's resource limits."""

    value = os.environ.get(MODEL_SNAPSHOTS_ENV)
    if value is None:
        raise ConverterError("snapshots")
    view = Path.cwd()
    make_view(read_model_snapshots(value), view)
    converter, import_seconds, load_seconds = load_converter(view)

    from docling.datamodel.base_models import ConversionStatus

    started = perf_counter()
    try:
        result = converter.convert(input_path)
        conversion_seconds = perf_counter() - started
        if result.status != ConversionStatus.SUCCESS:
            raise ConverterError("conversion")
        figures = {
            "import_seconds": import_seconds,
            "load_seconds": load_seconds,
            "conversion_seconds": conversion_seconds,
            "status": result.status.value,
            "pages": len(result.document.pages),
            "tables": len(result.document.tables),
            "markdown_characters": len(result.document.export_to_markdown()),
            "ocr_enabled": _ocr_state(converter),
        }
    except ConverterError:
        raise
    except Exception:  # noqa: BLE001 - conversion errors may include supplied text.
        raise ConverterError("conversion") from None
    output_path.write_text(json.dumps(figures), encoding="ascii")
