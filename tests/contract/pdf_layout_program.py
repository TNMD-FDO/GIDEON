"""Check the layout model's regions over the invented PDFs where its weights are mounted.

Run at a Docling or layout-model pin move as a program inside the gideon-ci
sibling's gideon-parse-1, with a call of main(files, reader) over the fixture
directory's bytes appended. It is no step of the hosted checks, since their
runner mounts no weights tree.
"""

import json
import os
import sys
import tempfile
from collections import Counter
from contextlib import chdir
from pathlib import Path
from typing import Any

from gideon.parse import layout, layoutwire, limits, pagewire, pdf, settings
from gideon.worker import pdflayout


def _report(**values: object) -> None:
    print("11", json.dumps(values), flush=True)


def _page(name: str, record: layoutwire.Page, state: str, plain: str, rendered: str, expected: dict[str, Any]) -> bool:
    lines = plain[:-1].split("\n") if plain != "\n" else []
    seen: list[int] = []
    rows: list[list[str]] = []
    for region in record.regions:
        seen.extend(region.lines)
        for row in region.rows:
            cells = []
            for cell in row:
                if isinstance(cell, int):
                    seen.append(cell)
                    cells.append(lines[cell])
                else:
                    if cell.start == 0:
                        seen.append(cell.line)
                    cells.append(lines[cell.line][cell.start:cell.end])
            rows.append(cells)
    if state == "read":
        once = sorted(seen) == list(range(len(lines))) and Counter(plain.split()) == Counter(rendered.split())
    else:
        once = plain == rendered
    wanted = expected.get("rows", [])
    matched = "rows" not in expected or rows == wanted
    _report(file=name, page=record.number, state=state, regions=[region.type for region in record.regions],
            lines=len(lines), once=once, rows=len(rows), expected=len(wanted), match=matched)
    for index, cells in enumerate(rows):
        target = wanted[index] if index < len(wanted) else []
        _report(file=name, page=record.number, row=index + 1, cells=len(cells), expected=len(target),
                matches=[position < len(target) and cell == target[position] for position, cell in enumerate(cells)],
                match=cells == target)
    return once and matched and state == record.state


def _cells_page(
    name: str, record: layoutwire.Page, state: str, plain: str, rendered: str, expected: dict[str, Any],
) -> bool:
    """Compare the worker's actual paragraphs with the print without gating on the model's choices."""

    once = Counter(plain.split()) == Counter(rendered.split())
    _report(file=name, page=record.number, state=state, wire=record.state, once=once)
    if state != record.state or state != "read":
        return once and state == record.state

    lines = plain[:-1].split("\n")
    printed = expected.get("printed_rows", expected.get("rows"))
    # Each body region and each written table row occupies one paragraph.
    paragraphs = rendered.removesuffix("\n\n").split("\n\n")
    offset = tables = 0
    ok = once
    for region in record.regions:
        if region.type != "table":
            offset += 1
            continue
        tables += 1
        outcome = region.kept
        count = len(region.rows)
        if region.grid is not None:
            if pdflayout._grid_fits(region, region.grid, lines):
                outcome = "cells"
                count = len(region.grid)
            else:
                outcome = "mismatch"
                ok = False
        rows = [row.split("\t") for row in paragraphs[offset:offset + count]]
        offset += count
        _report(file=name, page=record.number, table=tables, outcome=outcome,
                rows=len(rows), columns=max(map(len, rows), default=0),
                match=rows == printed if printed is not None else None)
        if len(rows) != count:
            ok = False
    return ok and offset == len(paragraphs)


def _check(source: Path, expected: dict[str, Any], reader: str) -> tuple[bool, int]:
    ends = []
    read_layout = layout.read_cells_path if reader == "layout-cells" else layout.read_path
    for read, destination in ((pdf.read_path, "plain"), (read_layout, "layout")):
        try:
            read(source, Path(destination), limits.Limits())
        except (limits.ReaderRefusal, limits.LimitExceeded) as error:
            ends.append(error.reason)
        except RuntimeError:
            # A reader's bare end is the wire's reason for any other failure.
            ends.append("reader")
        else:
            ends.append("success")
    _report(file=source.name, pdf=ends[0], layout=ends[1])
    if ends[0] != "success":
        return ends[0] == expected["end"] and ends[1] != "models", 0
    with Path("plain").open("rb") as stream:
        pages = pagewire.assemble(stream, limits.PDF_OUTPUT_BYTES)
    with Path("layout").open("rb") as stream:
        wire = layoutwire.assemble(stream)
    text, laid, sections, counts = pdflayout.build(pages, wire)
    figures = dict(counts)
    types = [section.section_type for section in sections]
    matched = types == expected.get("sections", types)
    _report(file=source.name, sections=types, match=matched)
    check_page = _cells_page if reader == "layout-cells" else _page
    ok = expected["end"] == "success"
    if reader == "layout-cells":
        ok = ok and wire.header.cells == layoutwire.CELL_RULE and figures["tables_kept_mismatch"] == 0
    else:
        ok = ok and matched
    for page, record, result, wanted in zip(pages.pages, wire.pages, laid, expected["pages"], strict=True):
        plain = pages.text[page.char_start:page.char_end]
        rendered = text[result.span.char_start:result.span.char_end]
        if not check_page(source.name, record, result.state, plain, rendered, wanted):
            ok = False
    return ok, figures["tables_cells"]


def main(files: dict[str, bytes], reader: str = "layout") -> None:
    """Use an independent model view for each file and keep library diagnostics private."""

    if reader not in ("layout", "layout-cells"):
        raise ValueError("unknown layout reader")
    sys.path.insert(0, os.getcwd())
    config = settings.load_settings()
    os.environ["HOME"] = str(config.scratch_root)
    os.environ[settings.HUB_OFFLINE_ENV] = settings.HUB_OFFLINE_VALUE
    os.environ["TMPDIR"] = str(config.scratch_root)
    tempfile.tempdir = None
    manifest = json.loads(files["manifest.json"])
    passed = cells = 0
    for name, expected in manifest.items():
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            source = Path(directory) / name
            source.write_bytes(files[name])
            try:
                ok, written = _check(source, expected, reader)
                passed += ok
                cells += written
            except Exception:  # noqa: BLE001 - keep paths, text and model diagnostics out of the report.
                _report(file=name, status="failed")
    if reader == "layout-cells":
        _report(files=len(manifest), passed=passed, tables_cells=cells, ok=passed == len(manifest) and cells > 0)
    else:
        _report(files=len(manifest), passed=passed)
