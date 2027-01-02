"""Grafana boards held at render."""

import json
import math
import re
import unittest
from dataclasses import replace
from itertools import combinations, groupby, pairwise
from typing import Any

import test_index_inventory
import test_render
import test_retention_sweep
import yaml  # type: ignore[import-untyped]
from regenerate_render_fixtures import FIXED_SECRETS
from test_render_grafana import (
    EXAMPLE,
    OVERVIEW_HOST_KINDS,
    ROOT,
    SECOND,
    _datasource_uids,
    inputs,
)
from test_render_grafana_runbook import render_tile_facts

from gideon.evaluation import bound, guardrails_slice, panel_record
from gideon.evaluation.evalset import SHAPE_REGISTRY, TIER_2_CATEGORY
from gideon.evaluation.turns import classify
from gideon.evaluation.window import QUIET_WINDOW_END_HOUR
from gideon.host.index import generations, inventory, matters
from gideon.host.index.treatment import BY_SOURCE_KEYS, DISTRIBUTION_KEYS, RISK_STATES
from gideon.host.models import load_models_lock
from gideon.host.render import ARTIFACTS, VerbatimArtifact, render_all
from gideon.host.render.api import API_METRICS_JOB_NAME, EXTRACTION_SECRET_NAME
from gideon.host.render.engine import ENGINE_JOB_NAME
from gideon.host.render.grafana import (
    BACKUP_TEMPLATE,
    CORPUS_TEMPLATE,
    DATASOURCES_TEMPLATE,
    DRILL_MAX_GAP_DAYS,
    EVAL_TEMPLATE,
    RETENTION_TEMPLATE,
    TURN_SLO_MEASURES,
    TURN_SLO_SHARE,
    UPLOAD_DEADLINE_HITS_TABLE,
    WORKER_DOING_STATUS,
    WORKER_QUEUE_JOBS_METRIC,
    GrafanaBackupArtifact,
    GrafanaCorpusArtifact,
    GrafanaEvalArtifact,
    GrafanaGenerationArtifact,
    GrafanaGpuArtifact,
    GrafanaOverviewArtifact,
    GrafanaRetentionArtifact,
    GrafanaRetrievalArtifact,
    GrafanaRulesArtifact,
    turn_slo_share_expression,
)
from gideon.host.render.pgbackrest import REPOSITORY_PASSPHRASE_NAME
from gideon.host.render.services.node_exporter import (
    BUILD_BOX_UNIT_PATTERN,
    UNIT_PATTERN,
)
from gideon.host.render.systemd import NIGHTLY_CALENDAR, RetentionSweepServiceArtifact
from gideon.host.render.worker import (
    DENSE_QUEUE,
    NO_STATE_REASONS,
    TREATMENT_SIGNALS,
    WORKER_JOB_NAME,
)
from gideon.host.retention import RETENTION_DAYS
from gideon.host.site import FIELD_REGISTRY
from gideon.host.tablesread import READABLE_TABLES
from gideon.improvement import tally
from gideon.improvement.triggers import load_trigger_registry, render_errors
from gideon.turn import measures
from gideon.worker.dupes import BOILERPLATE_OPINIONS, DUPES_COUNT_KEYS
from gideon.worker.metrics import KNOWN_QUEUES
from gideon.worker.pdflayout import LAYOUT_STATES
from tools.boards.page import GRID_CELL_HEIGHT, GRID_CELL_MARGIN, VIEWPORT_WIDTH

# The pinned Grafana's table panel and dashboard grid, read from its source;
# a Grafana pin bump re-reads these against the new tag.
PANEL_INNER_WIDTH_LOSS = 18  # a 1 px border and 8 px padding on each side
PANEL_VERTICAL_CHROME = 58  # the same border and padding, and a 40 px title bar
TABLE_HEADER_HEIGHT = 34  # a header row on one line
TABLE_WRAPPED_HEADER_HEIGHT = 50  # a header row on two lines
TABLE_PAGER_HEIGHT = 38  # the pagination footer below the data rows
TABLE_ROW_HEIGHT = {"sm": 36, "md": 42, "lg": 48}  # a data row per cell height
TABLE_MIN_COLUMN_WIDTH = 150  # a column's minimum width when none is set
HEADER_TEXT_INSET = 13  # a header cell's 6 px padding each side and its right border
KIOSK_SIDE_PADDING = 32  # the kiosk page's 16 px padding on each side
GRID_COLUMNS = 24  # the dashboard grid's columns
HEADER_CHAR_WIDTH_BOUND = 9  # an upper bound per header character, not a glyph metric
M18_TITLE = "Judge and panel disagreement by release"
M36_TITLE = "User-turn pace by release"
GPU_AGGREGATED_FIELD = re.compile(r"max by \(gpu\) \((DCGM_FI_[A-Z0-9_]+)\)(?: / 1073741824)?")

# The time series legend note's bottom cap applies below 992 px, even when
# placement is right. The 2026-10-17 copies measured at most 22 px per table
# row including the header, against the note's source-derived 23.857 px bound.
LEGEND_BOTTOM_CAP_FRACTION = 0.35
LEGEND_TABLE_ROW_PITCH = 22
# A bottom list: 4 px wrapper padding and the note's likely 23.5 px line, the
# worker's eight queue names packing three a line at a phone width, a bound on
# the four the 2026-10-18 capture packed. A right list forced to the bottom
# keeps one entry per line, so the worker charts place theirs at the bottom.
LEGEND_LIST_PADDING = 4
LEGEND_LIST_LINE_PITCH = 23.5
LEGEND_LIST_PHONE_PER_LINE = 3
GENERATION_ID_REGEX = r"^([^_]+__)?([^_]+)(__.*)?$"
QUEUE_HUES = ("green", "yellow", "blue", "orange", "red", "purple")

# The pinned Grafana's stat panel, read from its source: no panel padding, so
# the tiles fill the card inside its border and title bar.
STAT_BORDER = 2  # a 1 px border on each side
STAT_TITLE_BAR = 40  # the title bar above the tiles
STAT_ITEM_SPACING = 3  # the gap between tiles
STAT_LINE_HEIGHT = 1.2  # a title or value line per pixel of font size
STAT_TILE_PADDING_HEIGHT = 100  # a tile taller than this takes the larger padding
STAT_TILE_PADDING_SMALL = 8
STAT_TILE_PADDING_LARGE = 12
TITLE_CHAR_WIDTH_BOUND = 9  # an upper bound per 14 px title character of ten or more, not a glyph metric


def _square(pw: float, ph: float, count: int) -> float:
    """Return the side of the largest square that fits the count along one orientation."""

    parts = math.ceil(math.sqrt(count * pw / ph))
    if math.floor(parts * ph / pw) * parts < count:
        return ph / math.ceil(parts * ph / pw)
    return pw / parts


def stat_inner(grid_w: int, grid_h: int) -> tuple[int, int]:
    """Resolve a stat card's tile area in the board check's kiosk viewport."""

    column = (VIEWPORT_WIDTH - KIOSK_SIDE_PADDING - GRID_CELL_MARGIN * (GRID_COLUMNS - 1)) / GRID_COLUMNS
    card_w = math.floor(column * grid_w + GRID_CELL_MARGIN * (grid_w - 1) + 0.5)  # JavaScript's Math.round
    card_h = (GRID_CELL_HEIGHT + GRID_CELL_MARGIN) * grid_h - GRID_CELL_MARGIN
    return card_w - STAT_BORDER, card_h - STAT_TITLE_BAR - STAT_BORDER


def stat_tiles(grid_w: int, grid_h: int, count: int) -> dict[str, int | float]:
    """Lay the count's tiles out in rows, a short last row's tiles wider."""

    pw, ph = stat_inner(grid_w, grid_h)
    square = max(_square(pw, ph, count), _square(ph, pw, count))
    cols = math.floor(pw / square)
    rows = math.ceil(count / cols)
    cols = math.ceil(count / rows)
    last = cols - (cols * rows - count)
    spacing = STAT_ITEM_SPACING
    return {
        "cols": cols,
        "rows": rows,
        "last_row_items": last,
        "width": pw / cols - spacing + spacing / cols,
        "height": ph / rows - spacing + spacing / rows,
        "last_row_width": pw / last - spacing + spacing / last,
    }


def tile_padding(tile_height: float) -> int:
    """Return a tile's padding on each side, larger past the height step."""

    return STAT_TILE_PADDING_LARGE if tile_height > STAT_TILE_PADDING_HEIGHT else STAT_TILE_PADDING_SMALL


def title_room(tile_width: float, tile_height: float) -> float:
    """Return the width a tile's title line has inside its padding."""

    return tile_width - 2 * tile_padding(tile_height)


def tile_content_height(title_lines: int, value_size: int = 28, title_size: int = 14) -> float:
    """Return the height of a tile's title lines and its value line."""

    return title_lines * title_size * STAT_LINE_HEIGHT + value_size * STAT_LINE_HEIGHT


def table_header_height(panel: dict[str, Any]) -> int:
    """Read the header height from the table's header wrapping setting."""

    custom = panel["fieldConfig"]["defaults"].get("custom", {})
    return TABLE_WRAPPED_HEADER_HEIGHT if custom.get("wrapHeaderText", False) else TABLE_HEADER_HEIGHT


def table_whole_rows(panel: dict[str, Any]) -> int:
    """Count whole data rows inside a table card at the pinned Grafana layout."""

    cell_height = panel.get("options", {}).get("cellHeight", "sm")
    return (chart_inner_height(panel) - table_header_height(panel)) // TABLE_ROW_HEIGHT[cell_height]


def table_page_rows(panel: dict[str, Any]) -> int:
    """Count whole rows on a page after reserving the table's pager footer."""

    cell_height = panel.get("options", {}).get("cellHeight", "sm")
    return (
        chart_inner_height(panel) - table_header_height(panel) - TABLE_PAGER_HEIGHT
    ) // TABLE_ROW_HEIGHT[cell_height]


def chart_inner_height(panel: dict[str, Any]) -> int:
    """Resolve a chart's inner height: 38h minus 66, with the 40 px title bar."""

    card_height = (GRID_CELL_HEIGHT + GRID_CELL_MARGIN) * panel["gridPos"]["h"] - GRID_CELL_MARGIN
    return card_height - PANEL_VERTICAL_CHROME


def table_inner_width(panel: dict[str, Any], *, viewport: int = VIEWPORT_WIDTH) -> int:
    """Resolve the table's available pixels at the requested kiosk viewport."""

    grid_width = viewport - KIOSK_SIDE_PADDING
    column_width = (grid_width - GRID_CELL_MARGIN * (GRID_COLUMNS - 1)) / GRID_COLUMNS
    width = panel["gridPos"]["w"]
    return round(column_width * width + GRID_CELL_MARGIN * (width - 1)) - PANEL_INNER_WIDTH_LOSS


def column_overrides(panel: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map each by-name override's column to its property values."""

    return {
        override["matcher"]["options"]: {item["id"]: item["value"] for item in override["properties"]}
        for override in panel["fieldConfig"]["overrides"]
        if override["matcher"]["id"] == "byName"
    }


def header_label(panel: dict[str, Any], column: str) -> str:
    """Read the drawn header from its by-name override or SQL column name."""

    return column_overrides(panel).get(column, {}).get("displayName", column)


def table_column_widths(
    panel: dict[str, Any], columns: list[str], *, viewport: int = VIEWPORT_WIDTH,
) -> dict[str, float]:
    """Apply Grafana's explicit widths and shared width floor to query columns."""

    defaults = panel["fieldConfig"]["defaults"].get("custom", {})
    properties = column_overrides(panel)
    explicit = {
        name: properties.get(name, {}).get("custom.width", defaults.get("width"))
        for name in columns
    }
    fixed = sum(value for value in explicit.values() if value)
    auto_count = sum(not value for value in explicit.values())
    shared = (table_inner_width(panel, viewport=viewport) - fixed) / auto_count if auto_count else 0
    return {
        name: float(value) if value else max(
            properties.get(name, {}).get("custom.minWidth", defaults.get("minWidth", TABLE_MIN_COLUMN_WIDTH)),
            shared,
        )
        for name, value in explicit.items()
    }


def _sql_top_level_tokens(sql: str) -> list[tuple[str, int, int]]:
    """Find words and commas outside strings, identifiers, and parentheses."""

    tokens = []
    depth = 0
    quote = ""
    index = 0
    while index < len(sql):
        char = sql[index]
        if quote:
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 2
                    continue
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and char == ",":
            tokens.append((char, index, index + 1))
        elif depth == 0 and (char.isalpha() or char == "_"):
            end = index + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] == "_"):
                end += 1
            tokens.append((sql[index:end].upper(), index, end))
            index = end
            continue
        index += 1
    return tokens


def _outer_select_clause(sql: str) -> str:
    tokens = _sql_top_level_tokens(sql)
    select = next((end for word, _, end in tokens if word == "SELECT"), None)
    assert select is not None
    source = next((start for word, start, _ in tokens if word == "FROM" and start > select), None)
    assert source is not None
    return re.sub(r"(?is)^\s*DISTINCT\s+ON\s*\([^)]*\)\s*", "", sql[select:source], count=1)


def outer_select_columns(sql: str) -> list[str]:
    """Read outermost SELECT names, using an alias or the final identifier."""

    clause = _outer_select_clause(sql)
    commas = [start for word, start, _ in _sql_top_level_tokens(clause) if word == ","]
    boundaries = [-1, *commas, len(clause)]
    names = []
    for left, right in pairwise(boundaries):
        item = clause[left + 1:right].strip()
        alias = re.search(r"(?i)\bAS\s+([a-z_][a-z_0-9]*)\s*$", item)
        identifier = re.search(r"([a-z_][a-z_0-9]*)\s*$", item, re.IGNORECASE)
        match = alias or identifier
        assert match is not None, item
        names.append(match.group(1))
    return names


def dcgm_counter_rows() -> dict[str, tuple[str, str]]:
    """Read the release's active DCGM fields, types, and help text."""

    text = (ROOT / "compose/dcgm-exporter/counters.csv").read_text(encoding="utf-8")
    rows = {}
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            field, kind, help_text = (part.strip() for part in line.split(",", 2))
            rows[field] = (kind, help_text)
    return rows


def gpu_aggregated_field(expr: str) -> str:
    """Read a DCGM field grouped to draw one series per gpu."""

    match = GPU_AGGREGATED_FIELD.fullmatch(expr)
    if match is None:
        raise AssertionError(f"{expr!r} must draw one series per gpu")
    return match.group(1)


def _leaf_panels(dashboard: dict[str, Any]) -> list[dict[str, Any]]:
    """Every panel but a row, the panels nested under a row included."""

    leaves = []
    for panel in dashboard["panels"]:
        if panel["type"] == "row":
            leaves.extend(panel.get("panels", []))
        else:
            leaves.append(panel)
    return leaves


class Dashboards(unittest.TestCase):
    def test_table_columns_have_readable_display_names(self) -> None:
        for artifact in (GrafanaBackupArtifact, GrafanaEvalArtifact, GrafanaCorpusArtifact, GrafanaRetentionArtifact):
            board = json.loads(artifact.emit(inputs()))
            for panel in board["panels"]:
                if panel["type"] != "table" and not (
                    artifact is GrafanaBackupArtifact and panel["type"] == "timeseries"
                ):
                    continue
                with self.subTest(board=board["uid"], panel=panel["title"]):
                    overrides = column_overrides(panel)
                    self.assertEqual(len(overrides), len(panel["fieldConfig"]["overrides"]))
                    columns = outer_select_columns(panel["targets"][0]["rawSql"])
                    for column in columns:
                        if panel["type"] == "timeseries" and column == "time":
                            continue
                        with self.subTest(column=column):
                            name = overrides[column]["displayName"]
                            self.assertIsInstance(name, str)
                            self.assertRegex(name, r"^[A-Z]")
                            self.assertNotIn("_", name)
                    if artifact is GrafanaEvalArtifact and panel["title"] in (
                        "Last run per suite and kind", "Failed cases of newest nightly runs",
                    ):
                        self.assertEqual(overrides["slice"]["displayName"], "Suite")

    def test_overview_tiles_hold_every_scraped_name(self) -> None:
        for label, site_path, no_gpu in (
            ("example", EXAMPLE, False),
            ("second office", SECOND, False),
            ("no-GPU", EXAMPLE, True),
        ):
            with self.subTest(host=label):
                site_inputs = inputs(site_path, no_gpu=no_gpu)
                facts = render_tile_facts(site_inputs, label)
                self.assertEqual(facts.findings, ())
                board = json.loads(GrafanaOverviewArtifact().emit(site_inputs))
                panel = next(panel for panel in board["panels"] if panel["title"] == "Services and probes")
                text = panel["options"]["text"]
                self.assertIn("titleSize", text)
                self.assertEqual(text["titleSize"], 14)
                grid = stat_tiles(panel["gridPos"]["w"], panel["gridPos"]["h"], len(facts.tiles))
                if label == "example":
                    self.assertEqual(grid["rows"], 3)
                # Every name must fit the ordinary tile, whichever row gets it;
                # a short last row only gives its tiles more room.
                room = title_room(grid["width"], grid["height"])
                for tile in facts.tiles:
                    with self.subTest(tile=tile.name):
                        lines = 1
                        line = ""
                        # The browser breaks a title at a space or after a hyphen,
                        # and a segment wider than the room runs under the next tile.
                        for segment in re.split(r"(?<=-)|(?<= )", tile.name):
                            self.assertLessEqual(len(segment.rstrip()) * TITLE_CHAR_WIDTH_BOUND, room, tile.name)
                            if line and len((line + segment).rstrip()) * TITLE_CHAR_WIDTH_BOUND > room:
                                lines += 1
                                line = segment
                            else:
                                line += segment
                        self.assertLessEqual(
                            tile_content_height(lines, text["valueSize"], text["titleSize"]),
                            grid["height"] - 2 * tile_padding(grid["height"]),
                            tile.name,
                        )

    def test_every_range_card_draws_one_series_per_gpu(self) -> None:
        for path in sorted((ROOT / "compose/grafana/dashboards").rglob("*.json")):
            dashboard = json.loads(path.read_text(encoding="utf-8"))
            for panel in _leaf_panels(dashboard):
                if panel["type"] == "stat":
                    continue
                for target in panel.get("targets", []):
                    expr = target.get("expr", "")
                    if "DCGM_FI_" not in expr:
                        continue
                    with self.subTest(
                        dashboard=path.name, panel=panel["title"], refId=target["refId"]
                    ):
                        gpu_aggregated_field(expr)
                        labels = re.findall(r"\{\{\s*(\w+)\s*\}\}", target["legendFormat"])
                        self.assertTrue(all(label == "gpu" for label in labels))

        dashboard = json.loads(GrafanaGpuArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in _leaf_panels(dashboard)}
        expected = {
            "GPU utilization": [("DCGM_FI_DEV_GPU_UTIL_RATIO", "GPU {{gpu}}")],
            "GPU memory": [
                ("DCGM_FI_DEV_FB_USED_BYTES", "GPU {{gpu}} used"),
                ("DCGM_FI_DEV_FB_FREE_BYTES", "GPU {{gpu}} free"),
            ],
            "GPU temperature": [
                ("DCGM_FI_DEV_GPU_TEMP_CELSIUS", "GPU {{gpu}}"),
                ("DCGM_FI_DEV_GPU_MAX_OP_TEMP_CELSIUS", "GPU {{gpu}} limit"),
            ],
            "GPU power": [("DCGM_FI_DEV_BOARD_POWER_WATTS", "GPU {{gpu}}")],
        }
        for title, pairs in expected.items():
            with self.subTest(panel=title):
                self.assertEqual(
                    [
                        (gpu_aggregated_field(target["expr"]), target["legendFormat"])
                        for target in panels[title]["targets"]
                    ],
                    pairs,
                )

    def test_every_dashboard_uses_american_utilization_spelling(self) -> None:
        paths = sorted((ROOT / "compose/grafana/dashboards").glob("*.json"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(dashboard=path.name):
                self.assertNotIn("utilisation", path.read_text(encoding="utf-8").lower())

    def test_every_dashboard_has_a_fixed_uid_and_declared_datasources(self) -> None:
        site_inputs = inputs()
        declared = {
            item["uid"]
            for item in yaml.safe_load(site_inputs.templates[DATASOURCES_TEMPLATE])["datasources"]
        }
        dashboard_dir = ROOT / "compose/grafana/dashboards"
        paths = sorted(dashboard_dir.glob("*.json"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(dashboard=path.name):
                dashboard = json.loads(path.read_text(encoding="utf-8"))
                self.assertIsInstance(dashboard.get("uid"), str)
                self.assertNotIn("id", dashboard)
                for panel in _leaf_panels(dashboard):
                    with self.subTest(dashboard=path.name, panel=panel["title"]):
                        self.assertTrue(_datasource_uids(panel) <= declared)

    def test_every_dashboard_links_to_the_gideon_boards(self) -> None:
        dashboard_dir = ROOT / "compose/grafana/dashboards"
        paths = sorted(dashboard_dir.glob("*.json"))
        self.assertTrue(paths)
        expected_link = {
            "type": "dashboards",
            "tags": ["GIDEON"],
            "asDropdown": False,
            "title": "GIDEON boards",
            "includeVars": False,
            "keepTime": False,
            "targetBlank": False,
        }
        for path in paths:
            with self.subTest(dashboard=path.name):
                dashboard = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(dashboard["links"], [expected_link])
                self.assertIn("GIDEON", dashboard["tags"])

    def test_every_panel_description_names_an_existing_runbook_section(self) -> None:
        dashboard_dir = ROOT / "compose/grafana/dashboards"
        paths = sorted(dashboard_dir.glob("*.json"))
        self.assertTrue(paths)
        for path in paths:
            dashboard = json.loads(path.read_text(encoding="utf-8"))
            for panel in _leaf_panels(dashboard):
                with self.subTest(dashboard=path.name, panel=panel["title"]):
                    description = panel.get("description")
                    self.assertIsInstance(description, str)
                    assert isinstance(description, str)
                    self.assertTrue(description.strip())
                    references = re.findall(
                        r"(docs/runbooks/[\w-]+\.md) §(\d+)", description
                    )
                    self.assertTrue(references)
                    self.assertEqual(description.count("docs/runbooks/"), len(references))
                    for runbook_path, section in references:
                        runbook = ROOT / runbook_path
                        self.assertTrue(runbook.is_file(), runbook_path)
                        headings = re.findall(
                            r"(?m)^## (\d+)\.", runbook.read_text(encoding="utf-8")
                        )
                        self.assertIn(section, headings)


class TableLayout(unittest.TestCase):
    def test_helpers_match_v038_board_readings(self) -> None:
        panel: dict[str, Any] = {
            "gridPos": {"h": 7, "w": 24},
            "fieldConfig": {"defaults": {}, "overrides": []},
        }
        self.assertEqual(table_whole_rows(panel), 4)
        self.assertEqual(table_inner_width(panel), 1550)
        self.assertEqual(table_inner_width(panel, viewport=1280), 1230)
        panel["gridPos"]["h"] = 10
        self.assertEqual(table_whole_rows(panel), 7)
        self.assertEqual(sum(table_column_widths(panel, [f"field_{i}" for i in range(12)]).values()), 1800)
        panel["gridPos"]["w"] = 12
        self.assertEqual(table_inner_width(panel), 762)
        self.assertEqual(sum(table_column_widths(panel, [f"field_{i}" for i in range(10)]).values()), 1500)

        for wrapped, header_height in ((False, 34), (True, 50)):
            panel["fieldConfig"]["defaults"]["custom"] = {"wrapHeaderText": wrapped}
            with self.subTest(wrapped=wrapped):
                self.assertEqual(table_header_height(panel), header_height)
                for card_h, page_rows in ((10, 6), (14, 10), (8, 4)):
                    with self.subTest(height=card_h):
                        panel["gridPos"]["h"] = card_h
                        self.assertEqual(table_page_rows(panel), page_rows)

        for grid_w, inner_width in ((24, 1230), (12, 602), (8, 393)):
            with self.subTest(grid_w=grid_w, viewport=1280):
                panel["gridPos"]["w"] = grid_w
                self.assertEqual(table_inner_width(panel, viewport=1280), inner_width)
                self.assertEqual(
                    table_column_widths(panel, ["fictitious"], viewport=1280),
                    {"fictitious": inner_width},
                )

        for grid_w, grid_h, cols, rows, last, width, height, last_width, room in (
            (12, 8, 8, 3, 7, 94.625, 82.667, 108.571, 78.625),
            (24, 8, 12, 2, 11, 127.75, 125.5, 139.636, 103.75),
            (24, 12, 8, 3, 7, 193.125, 133.333, 221.143, 169.125),
        ):
            with self.subTest(grid_w=grid_w, grid_h=grid_h):
                grid = stat_tiles(grid_w, grid_h, 23)
                self.assertEqual((grid["cols"], grid["rows"], grid["last_row_items"]), (cols, rows, last))
                self.assertAlmostEqual(grid["width"], width, places=3)
                self.assertAlmostEqual(grid["height"], height, places=3)
                self.assertAlmostEqual(grid["last_row_width"], last_width, places=3)
                self.assertAlmostEqual(title_room(grid["width"], grid["height"]), room, places=3)
        self.assertAlmostEqual(tile_content_height(1), 50.4)
        self.assertAlmostEqual(tile_content_height(2), 67.2)

    def test_column_reader_uses_outer_select_and_skips_distinct_on(self) -> None:
        sql = (
            "WITH fictitious AS (SELECT hidden FROM invented_rows) "
            "SELECT DISTINCT ON (group_key, item_key) t.at, "
            "COALESCE(t.size, 0) AS bytes FROM fictitious t"
        )
        self.assertEqual(outer_select_columns(sql), ["at", "bytes"])


class BackupBoard(unittest.TestCase):
    def test_verified_and_pruned_counts_read_their_own_rows(self) -> None:
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        chart = next(
            panel for panel in board["panels"]
            if panel["title"] == "Verified and pruned counts"
        )
        sql = chart["targets"][0]["rawSql"]
        self.assertEqual(sql.count("UNION ALL"), 1)
        verified, pruned = sql.split(" UNION ALL ")
        self.assertIn("(detail->>'verified')::double precision AS verified", verified)
        self.assertIn("NULL::double precision AS pruned", verified)
        self.assertIn("WHERE kind = 'backup_push'", verified)
        self.assertIn("NULL::double precision AS verified", pruned)
        self.assertIn("(detail->>'removed')::double precision AS pruned", pruned)
        self.assertIn("WHERE kind = 'backup_prune'", pruned)
        self.assertTrue(sql.startswith("SELECT at AS time, verified, pruned FROM ("))
        self.assertTrue(sql.endswith("ORDER BY at"))

    def test_board_is_verbatim_and_applies_on_every_host(self) -> None:
        self.assertIn(GrafanaBackupArtifact, ARTIFACTS)
        self.assertIsInstance(GrafanaBackupArtifact, VerbatimArtifact)
        self.assertEqual(GrafanaBackupArtifact.owners, ("grafana",))
        self.assertEqual(GrafanaBackupArtifact.emit(inputs()), inputs().templates[BACKUP_TEMPLATE])
        self.assertTrue(GrafanaBackupArtifact.applies(inputs()))
        self.assertTrue(GrafanaBackupArtifact.applies(inputs(no_gpu=True)))

    def test_range_follows_the_default_drill_cadence(self) -> None:
        board = json.loads(inputs().templates[BACKUP_TEMPLATE])
        interval = next(spec.default for spec in FIELD_REGISTRY if spec.path == "backup.drill_interval")
        assert isinstance(interval, str)
        self.assertEqual(
            board["time"],
            {"from": f"now-{DRILL_MAX_GAP_DAYS[interval]}d", "to": "now"},
        )

    def test_drill_and_runs_tables_hold_their_limited_rows(self) -> None:
        board = json.loads(inputs().templates[BACKUP_TEMPLATE])
        panels = {panel["title"]: panel for panel in board["panels"]}
        drill = panels["Restore drill result"]
        duration = panels["Restore drill duration"]
        runs = panels["Last ten backup and restore runs"]
        for panel, count in ((drill, 5), (runs, 10)):
            with self.subTest(panel=panel["title"]):
                self.assertRegex(panel["targets"][0]["rawSql"], rf"(?i)\bORDER BY at DESC LIMIT {count}$")
                self.assertGreaterEqual(table_whole_rows(panel), count)
                self.assertEqual(panel["options"]["cellHeight"], "sm")
                self.assertTrue(panel["options"]["showHeader"])
        self.assertEqual(drill["gridPos"]["y"], duration["gridPos"]["y"])
        self.assertEqual(drill["gridPos"]["h"], duration["gridPos"]["h"])
        self.assertEqual(runs["gridPos"]["y"], drill["gridPos"]["y"] + drill["gridPos"]["h"])

    def test_runs_table_uses_the_chart_ratio_and_recorded_result(self) -> None:
        board = json.loads(inputs().templates[BACKUP_TEMPLATE])
        panels = {panel["title"]: panel for panel in board["panels"]}
        chart = panels["Hard-link ratio"]
        runs = panels["Last ten backup and restore runs"]
        chart_sql = chart["targets"][0]["rawSql"]
        runs_sql = runs["targets"][0]["rawSql"]
        expression = r"CASE WHEN jsonb_typeof\(detail->'hard_links'\).*?END AS hard_link_ratio"
        chart_ratio = re.search(expression, chart_sql)
        runs_ratio = re.search(expression, runs_sql)
        self.assertIsNotNone(chart_ratio)
        self.assertIsNotNone(runs_ratio)
        assert chart_ratio is not None and runs_ratio is not None
        self.assertEqual(runs_ratio.group(), chart_ratio.group())
        self.assertIn("COALESCE(detail->>'result', 'completed') AS result", runs_sql)
        self.assertEqual(
            outer_select_columns(runs_sql),
            ["at", "kind", "duration_s", "result", "set_bytes", "hard_link_ratio", "transferred_bytes", "total_bytes", "verified", "pruned"],
        )
        self.assertNotRegex(runs_sql, r"detail->'hard_links'\s+AS")
        kinds = re.search(r"kind IN \(([^)]*)\)", runs_sql)
        self.assertIsNotNone(kinds)
        assert kinds is not None
        self.assertEqual(set(re.findall(r"'([^']+)'", kinds.group(1))), {"backup_run", "backup_push", "backup_prune", "backup_drill", "restore"})
        self.assertIn("(kind <> 'backup_run' OR detail->>'phase' = 'applied')", runs_sql)
        overrides = column_overrides(runs)
        self.assertEqual(overrides["hard_link_ratio"]["unit"], chart["fieldConfig"]["defaults"]["unit"])
        self.assertEqual(overrides["hard_link_ratio"]["decimals"], chart["fieldConfig"]["defaults"]["decimals"])
        widths = {
            "at": 165, "duration_s": 185, "result": 100, "set_bytes": 95,
            "hard_link_ratio": 85, "transferred_bytes": 115, "total_bytes": 95,
            "verified": 95, "pruned": 85,
        }
        self.assertEqual(
            {name: properties["custom.width"] for name, properties in overrides.items() if "custom.width" in properties},
            widths,
        )
        self.assertNotIn("custom.width", overrides["kind"])
        minimum = runs["fieldConfig"]["defaults"]["custom"]["minWidth"]
        self.assertEqual(minimum, 100)
        self.assertLess(sum(widths.values()) + minimum, table_inner_width(runs, viewport=1280))
        columns = outer_select_columns(runs_sql)
        self.assertLessEqual(
            sum(table_column_widths(runs, columns, viewport=1280).values()),
            table_inner_width(runs, viewport=1280),
        )

    def test_table_figures_are_numeric_and_use_human_units(self) -> None:
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        runs = panels["Last ten backup and restore runs"]
        sql = runs["targets"][0]["rawSql"]
        overrides = column_overrides(runs)
        for column, cast in (
            ("duration_s", r"double\s+precision"),
            ("set_bytes", "bigint"),
            ("transferred_bytes", "bigint"),
            ("total_bytes", "bigint"),
            ("verified", "integer"),
        ):
            with self.subTest(column=column):
                self.assertRegex(
                    sql,
                    rf"(?i)\(\s*detail\s*->>\s*'{column}'\s*\)\s*::\s*{cast}\s+AS\s+{column}\b",
                )
        self.assertIn(
            "COALESCE(detail->>'removed', detail->>'pruned')::integer AS pruned", sql
        )
        self.assertEqual(overrides["duration_s"]["unit"], "dtdurations")
        self.assertEqual(overrides["duration_s"]["decimals"], 1)
        for column in ("set_bytes", "transferred_bytes", "total_bytes"):
            with self.subTest(column=column):
                self.assertEqual(overrides[column]["unit"], "bytes")
        self.assertEqual(overrides["hard_link_ratio"]["unit"], "percentunit")
        self.assertEqual(overrides["hard_link_ratio"]["decimals"], 1)
        self.assertNotIn("unit", runs["fieldConfig"]["defaults"])
        for column in ("verified", "pruned"):
            with self.subTest(column=column):
                self.assertNotIn("unit", overrides[column])
        drill_sql = panels["Restore drill result"]["targets"][0]["rawSql"]
        self.assertRegex(drill_sql, r"(?i)^SELECT\s+at\s*,")
        self.assertEqual(outer_select_columns(drill_sql), ["at", "result"])

    def test_duration_charts_read_whole_minutes(self) -> None:
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, kind in (
            ("Backup run duration", "backup_run"),
            ("Restore drill duration", "backup_drill"),
        ):
            with self.subTest(panel=title):
                panel = panels[title]
                sql = panel["targets"][0]["rawSql"]
                self.assertRegex(
                    sql,
                    r"(?i)\(\s*detail\s*->>\s*'duration_s'\s*\)\s*::\s*double\s+precision\s*/\s*60\.0\s+AS\s+duration_min\b",
                )
                self.assertEqual(outer_select_columns(sql), ["time", "duration_min"])
                self.assertIn(f"WHERE kind = '{kind}'", sql)
                self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "m")
                self.assertEqual(panel["fieldConfig"]["defaults"]["decimals"], 0)
                self.assertEqual(column_overrides(panel)["duration_min"]["displayName"], "Duration")

    def test_push_duration_chart_reads_hours(self) -> None:
        # A push runs for hours, so whole minutes rounded to whole hours would label uneven ticks.
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels["Push duration"]
        sql = panel["targets"][0]["rawSql"]
        self.assertRegex(
            sql,
            r"(?i)\(\s*detail\s*->>\s*'duration_s'\s*\)\s*::\s*double\s+precision\s*/\s*3600\.0\s+AS\s+duration_h\b",
        )
        self.assertEqual(outer_select_columns(sql), ["time", "duration_h"])
        self.assertIn("WHERE kind = 'backup_push'", sql)
        self.assertEqual(panel["fieldConfig"]["defaults"]["unit"], "h")
        self.assertEqual(panel["fieldConfig"]["defaults"]["decimals"], 1)
        self.assertEqual(column_overrides(panel)["duration_h"]["displayName"], "Duration")

    def test_push_chart_reads_the_transferred_share_against_the_push_rule(self) -> None:
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels["Push transferred share of total bytes"]
        self.assertNotIn("Push transferred versus total bytes", panels)
        sql = panel["targets"][0]["rawSql"]
        self.assertRegex(
            sql,
            r"(?i)\(\s*detail\s*->>\s*'transferred_bytes'\s*\)\s*::\s*double\s+precision\s*/\s*NULLIF\(",
        )
        self.assertRegex(
            sql,
            r"(?i)NULLIF\(\s*\(\s*detail\s*->>\s*'total_bytes'\s*\)\s*::\s*double\s+precision\s*,\s*0\s*\)\s+AS\s+transferred_share\b",
        )
        self.assertEqual(outer_select_columns(sql), ["time", "transferred_share"])
        self.assertIn("FROM audit_log WHERE kind = 'backup_push' ORDER BY at", sql)
        defaults = panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults["unit"], "percentunit")
        self.assertEqual(defaults["decimals"], 1)
        self.assertEqual(defaults["min"], 0)
        self.assertEqual(defaults["custom"]["axisSoftMax"], 1)
        self.assertEqual(defaults["custom"]["thresholdsStyle"]["mode"], "line")
        self.assertEqual(defaults["thresholds"]["mode"], "absolute")
        self.assertEqual(
            defaults["thresholds"]["steps"],
            [{"color": "green", "value": None}, {"color": "red", "value": 0.9}],
        )
        self.assertEqual(
            column_overrides(panel),
            {"transferred_share": {"displayName": "Transferred share"}},
        )
        self.assertRegex(panel["description"], r"(?i)line marks the 90 percent")

    def test_counts_chart_puts_pruned_on_its_own_axis(self) -> None:
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels["Verified and pruned counts"]
        defaults = panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults["unit"], "short")
        self.assertEqual(defaults["decimals"], 0)
        self.assertEqual(defaults["min"], 0)
        overrides = column_overrides(panel)
        self.assertEqual(overrides["pruned"]["custom.axisPlacement"], "right")
        self.assertEqual(overrides["pruned"]["min"], 0)
        self.assertEqual(overrides["pruned"]["decimals"], 0)
        self.assertNotIn("custom.axisPlacement", overrides["verified"])
        self.assertEqual(overrides["pruned"]["displayName"], "Pruned")
        self.assertEqual(overrides["verified"]["displayName"], "Verified")

    def test_every_grid_row_fills_its_width(self) -> None:
        board = json.loads(GrafanaBackupArtifact.emit(inputs()))
        rows: dict[int, list[tuple[int, int]]] = {}
        for panel in board["panels"]:
            grid = panel["gridPos"]
            rows.setdefault(grid["y"], []).append((grid["x"], grid["w"]))
        for y, spans in rows.items():
            with self.subTest(y=y):
                self.assertEqual(sum(width for _, width in spans), GRID_COLUMNS)
                end = 0
                for x, width in sorted(spans):
                    self.assertGreater(width, 0)
                    self.assertGreaterEqual(x, end)
                    end = x + width
                    self.assertLessEqual(end, GRID_COLUMNS)


class EvalBoard(unittest.TestCase):
    def test_table_columns_have_widths_and_remainders_fit_at_1280(self) -> None:
        """Every table fits the desktop card, with room for its remainder column."""

        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        remainders = {
            "Failed cases of newest nightly runs": ("problem", 150),
            "Proposals waiting": ("detail", 300),
        }
        for panel in board["panels"]:
            if panel["type"] != "table":
                continue
            title = panel["title"]
            with self.subTest(panel=title):
                columns = outer_select_columns(panel["targets"][0]["rawSql"])
                properties = column_overrides(panel)
                custom = panel["fieldConfig"]["defaults"].get("custom", {})
                self.assertEqual(
                    custom.get("wrapHeaderText", False),
                    title in {"Guardrails: gate counts per family", M18_TITLE},
                )
                remainder = remainders.get(title)
                if remainder is not None:
                    self.assertEqual(custom["minWidth"], remainder[1])
                for name in columns:
                    with self.subTest(column=name):
                        if remainder is not None and name == remainder[0]:
                            self.assertNotIn("custom.width", properties[name])
                        else:
                            self.assertIn("custom.width", properties.get(name, {}))
                            self.assertGreater(properties[name]["custom.width"], 0)
                widths = table_column_widths(panel, columns, viewport=1280)
                self.assertLessEqual(sum(widths.values()), table_inner_width(panel, viewport=1280))
                if "product_version" in columns:
                    self.assertEqual(properties["product_version"]["displayName"], "Version")

    def test_run_id_prefixes_production_order_and_minute_timestamps(self) -> None:
        """Tables show short run ids and minute timestamps, with production first."""

        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for panel in board["panels"]:
            if panel["type"] != "table":
                continue
            with self.subTest(panel=panel["title"]):
                sql = " ".join(panel["targets"][0]["rawSql"].split())
                columns = outer_select_columns(sql)
                properties = column_overrides(panel)
                if "run_id" in columns:
                    self.assertRegex(sql, r"\bLEFT\((?:[a-z_]+\.)?run_id::text, 8\) AS run_id\b")
                for name in ("started_at", "instant"):
                    if name in columns:
                        with self.subTest(column=name):
                            self.assertEqual(properties[name]["unit"], "time:YYYY-MM-DD HH:mm")
        sql = " ".join(panels["Last run per suite and kind"]["targets"][0]["rawSql"].split())
        self.assertRegex(sql, r"FROM newest ORDER BY stack <> 'production', slice, kind$")
        self.assertIn("CASE WHEN partial THEN 'aborted' ELSE verdict END AS verdict", sql)

    def test_pagination_reaches_every_row_and_proposals_fit_the_registry(self) -> None:
        """Multi-row tables paginate; the proposal card fits the registry and wraps detail."""

        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, page_rows in (
            ("Last run per suite and kind", 10),
            ("Guardrails: gate counts per family", 6),
            ("False refusal: harness and judge", 6),
            ("Failed cases of newest nightly runs", 4),
            (M36_TITLE, 6),
            (M18_TITLE, 6),
        ):
            with self.subTest(panel=title):
                panel = panels[title]
                self.assertIs(panel["options"]["enablePagination"], True)
                self.assertEqual(table_page_rows(panel), page_rows)
        proposals = panels["Proposals waiting"]
        self.assertNotIn("enablePagination", proposals.get("options", {}))
        result = load_trigger_registry(ROOT / "config/triggers.yaml")
        self.assertTrue(result.ok, render_errors(result.errors))
        assert result.registry is not None
        self.assertGreaterEqual(table_whole_rows(proposals), len(result.registry.triggers))
        self.assertEqual(
            column_overrides(proposals)["detail"]["custom.cellOptions"],
            {"type": "auto", "wrapText": True},
        )

    def test_duration_legend_uses_suite_names_from_one_value_column(self) -> None:
        """A single duration value lets the metric column supply each suite's legend."""

        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Run duration against the night")
        self.assertEqual(len(panel["targets"]), 1)
        target = panel["targets"][0]
        self.assertEqual(target["format"], "time_series")
        self.assertEqual(outer_select_columns(target["rawSql"]), ["time", "metric", "duration_hours"])
        self.assertRegex(target["rawSql"], r"\bslice AS metric\b")
        self.assertNotIn("legendFormat", target)
        self.assertNotIn("displayName", panel["fieldConfig"]["defaults"])
        for override in panel["fieldConfig"]["overrides"]:
            for property_value in override["properties"]:
                self.assertNotEqual(property_value["id"], "displayName")

    def test_table_and_trip_share_the_backup_duration_form(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        duration = column_overrides(panels["Last run per suite and kind"])["duration_seconds"]
        trip = panels["Last eval trip"]["fieldConfig"]["defaults"]
        backup = json.loads(GrafanaBackupArtifact.emit(inputs()))
        runs = next(panel for panel in backup["panels"] if panel["title"] == "Last ten backup and restore runs")
        backup_duration = column_overrides(runs)["duration_s"]
        self.assertEqual(backup_duration["unit"], "dtdurations")
        self.assertEqual(backup_duration["decimals"], 1)
        for name, properties in (("duration_seconds", duration), ("age_seconds", trip)):
            with self.subTest(column=name):
                self.assertEqual(properties["unit"], backup_duration["unit"])
                self.assertEqual(properties["decimals"], backup_duration["decimals"])
        self.assertEqual(duration["custom.width"], 205)

    def test_board_is_verbatim_and_only_applies_on_gpu_hosts(self) -> None:
        self.assertEqual(GrafanaEvalArtifact.emit(inputs()), inputs().templates[EVAL_TEMPLATE])
        self.assertEqual(GrafanaEvalArtifact.owners, ("grafana",))
        self.assertTrue(GrafanaEvalArtifact.applies(inputs()))
        self.assertFalse(GrafanaEvalArtifact.applies(inputs(no_gpu=True)))
        self.assertIn(GrafanaEvalArtifact, ARTIFACTS)
        self.assertNotIn(
            GrafanaEvalArtifact.relative_path,
            render_all(
                inputs(
                    no_gpu=True,
                    secrets={
                        "ldap_bind_password": "bind",
                        "postgres_openwebui_password": "postgres",
                        "gideon_admin_password": "admin",
                        "searxng_secret_key": "searxng",
                        "qdrant_api_key": "qdrant",
                        "qdrant_read_only_api_key": "qdrant-read-only",
                        EXTRACTION_SECRET_NAME: FIXED_SECRETS[EXTRACTION_SECRET_NAME],
                        REPOSITORY_PASSPHRASE_NAME: FIXED_SECRETS[REPOSITORY_PASSPHRASE_NAME],
                    },
                )
            ).by_path,
        )

    def test_eleven_panels_show_only_recorded_fields(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        gpu_board = json.loads(GrafanaGpuArtifact.emit(inputs()))
        self.assertEqual(board["uid"], "gideon-evaluation")
        self.assertEqual(board["title"], "GIDEON Evaluation")
        # Grafana's API errors on both boards when a uid changes inside the same file.
        self.assertEqual(
            GrafanaEvalArtifact.relative_path, f"grafana/dashboards/{board['uid']}.json"
        )
        self.assertNotIn("id", board)
        self.assertEqual(board["schemaVersion"], gpu_board["schemaVersion"])
        self.assertEqual(board["refresh"], gpu_board["refresh"])
        self.assertEqual(board["time"], {"from": "now-30d", "to": "now"})
        panels = {panel["title"]: panel for panel in board["panels"]}
        self.assertEqual(
            set(panels),
            {
                "Last run per suite and kind",
                "Nightly verdicts",
                "Guardrails: gate counts per family",
                "False refusal: harness and judge",
                "Run duration against the night",
                "Failed cases of newest nightly runs",
                "Proposals waiting",
                "User-turn latency: eval hours and normal hours",
                "Last eval trip",
                M36_TITLE,
                M18_TITLE,
            },
        )
        self.assertEqual(len(board["panels"]), 11)
        self.assertEqual(len(panels), len(board["panels"]))
        for panel in board["panels"][:6]:
            title = panel["title"]
            with self.subTest(panel=title):
                self.assertNotIn("id", panel)
                self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
                self.assertEqual(len(panel["targets"]), 1)
                target = panel["targets"][0]
                self.assertEqual(target["datasource"], panel["datasource"])
                self.assertEqual(target["format"], "table" if panel["type"] == "table" else "time_series")
                sql = target["rawSql"]
                tables = re.findall(r"\b(?:FROM|JOIN)\s+(eval_\w+)", sql, re.IGNORECASE)
                self.assertTrue(tables)
                self.assertTrue(set(tables) <= {"eval_runs", "eval_results"})
                self.assertNotRegex(sql, r"(?i)\b(?:question|answer|candidate|reason|prompt)\b")
                self.assertNotRegex(sql, r"(?i)\b(?:metrics|judge)\b(?!\s*->)")
                self.assertNotIn("AT TIME ZONE", sql.upper())

        last = panels["Last run per suite and kind"]["targets"][0]["rawSql"]
        for column in ("stack", "slice", "kind", "verdict", "gated_cases", "bound_pct", "partial", "forced", "started_at", "finished_at", "product_version", "eval_set_version", "run_id"):
            self.assertIn(column, last)
        self.assertIn("DISTINCT ON (stack, slice, kind)", last)
        self.assertIn("duration_seconds", last)

        verdicts = panels["Nightly verdicts"]["targets"][0]["rawSql"]
        self.assertIn("partial THEN -1", verdicts)
        self.assertIn("verdict = 'pass' THEN 1 ELSE 0", verdicts)
        self.assertIn("slice AS metric", verdicts)
        self.assertEqual(
            panels["Nightly verdicts"]["fieldConfig"]["defaults"]["custom"],
            {"drawStyle": "points", "showPoints": "always"},
        )
        verdict_defaults = panels["Nightly verdicts"]["fieldConfig"]["defaults"]
        self.assertEqual(verdict_defaults["min"], -1)
        self.assertEqual(verdict_defaults["max"], 1)
        self.assertEqual(verdict_defaults["decimals"], 0)

        for title in (
            "Nightly verdicts",
            "Guardrails: gate counts per family",
            "False refusal: harness and judge",
            "Run duration against the night",
        ):
            self.assertIn("$__timeFilter(", panels[title]["targets"][0]["rawSql"])

        failed = panels["Failed cases of newest nightly runs"]["targets"][0]["rawSql"]
        self.assertIn("DISTINCT ON (slice)", failed)
        self.assertIn("WHERE e.verdict = 'fail'", failed)
        for column in ("n.slice", "n.run_id", "e.case_id", "e.repeat", "family", "role", "class", "problem"):
            self.assertIn(column, failed)

        trip = panels["Last eval trip"]
        self.assertEqual(board["panels"][-3:], [trip, panels[M36_TITLE], panels[M18_TITLE]])
        self.assertEqual(trip["type"], "stat")
        self.assertEqual(trip["gridPos"], {"h": 5, "w": 8, "x": 16, "y": 63})
        self.assertEqual(trip["options"]["colorMode"], "none")
        self.assertEqual(
            trip["targets"][0]["rawSql"],
            "SELECT EXTRACT(EPOCH FROM (now() - max(at))) AS age_seconds "
            "FROM guardrail_trips WHERE source = 'eval'",
        )

    def test_m17_classifies_answered_user_turns_by_hour_once(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panel = next(
            panel for panel in board["panels"]
            if panel["title"] == "User-turn latency: eval hours and normal hours"
        )
        self.assertEqual(panel["type"], "stat")
        self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
        target, = panel["targets"]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(target["format"], "table")
        self.assertTrue(target["rawQuery"])
        sql = " ".join(target["rawSql"].split())
        ctes = set(re.findall(r"(?:\bWITH|,)\s+(\w+)\s+AS\s*\(", sql, re.IGNORECASE))
        sources = set(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", sql, re.IGNORECASE))
        self.assertEqual(sources - ctes, {"turn_log", "eval_runs"})
        self.assertNotRegex(sql, r"(?i)\b(?:join|stack)\b")
        self.assertNotRegex(sql, r"(?i)\b(?:question|answer|candidate|reason|prompt|text|(?:\w+_)?id)\b")
        self.assertNotRegex(sql, r"(?i)\b(?:metrics|judge)\b(?!\s*->)")
        self.assertIn("date_trunc('hour', t.at) AS hour_start", sql)
        self.assertIn(
            "WHERE $__timeFilter(t.at) AND t.source = 'user' "
            "AND t.outcome IN ('complete', 'truncated', 'tripped', 'unverified') "
            "AND t.timings_ms->>'total' IS NOT NULL",
            sql,
        )
        self.assertIn("(t.timings_ms->>'total')::double precision AS total_ms", sql)
        self.assertIn(
            "EXISTS ( SELECT 1 FROM eval_runs AS r "
            "WHERE r.started_at < t.hour_start + interval '1 hour' "
            "AND r.finished_at > t.hour_start ) AS eval_hour",
            sql,
        )
        self.assertTrue(sql.endswith("HAVING count(*) > 0"))
        columns = outer_select_columns(sql)
        self.assertEqual(columns, ["eval_p95_seconds", "eval_turns", "normal_p95_seconds", "normal_turns"])
        for group, condition in (("eval", "eval_hour"), ("normal", "NOT eval_hour")):
            with self.subTest(group=group):
                self.assertIn(
                    "(percentile_cont(0.95) WITHIN GROUP (ORDER BY total_ms) "
                    f"FILTER (WHERE {condition})) / 1000.0 AS {group}_p95_seconds",
                    sql,
                )
                self.assertIn(f"count(*) FILTER (WHERE {condition}) AS {group}_turns", sql)

        defaults = panel["fieldConfig"]["defaults"]
        overrides = column_overrides(panel)
        self.assertEqual(list(overrides), columns)
        options = panel["options"]
        self.assertEqual(options["colorMode"], "none")
        self.assertEqual(options["textMode"], "value_and_name")
        position = panel["gridPos"]
        tiles = stat_tiles(position["w"], position["h"], len(columns))
        room = title_room(tiles["width"], tiles["height"])
        for column, name, unit in zip(
            columns, ("Eval p95", "Eval turns", "Normal p95", "Normal turns"),
            ("s", "none", "s", "none"), strict=True,
        ):
            with self.subTest(column=column):
                self.assertEqual(overrides[column]["displayName"], name)
                self.assertEqual(overrides[column].get("unit", defaults["unit"]), unit)
                self.assertLessEqual(len(name) * TITLE_CHAR_WIDTH_BOUND, room)
        self.assertIn("M17", panel["description"])
        self.assertIn(
            f"The figures pool every release in the range, and {M36_TITLE} shows each release separately.",
            panel["description"],
        )
        self.assertIn("docs/runbooks/observability.md §3", panel["description"])

    def test_m36_shows_answered_user_turn_pace_by_release(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels[M36_TITLE]
        self.assertEqual(panel["type"], "table")
        self.assertEqual(panel["options"], {"enablePagination": True})
        self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
        target, = panel["targets"]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(target["format"], "table")
        self.assertIs(target["rawQuery"], True)
        raw_sql = target["rawSql"]
        sql = " ".join(raw_sql.split())
        self.assertEqual(re.findall(r"(?i)\b(?:FROM|JOIN)\s+(\w+)", sql), ["turn_log"])
        self.assertNotRegex(sql, r"(?i)\b(?:join|stack)\b")
        self.assertNotRegex(sql, r"(?i)\b(?:question|answer|candidate|reason|prompt|text|(?:\w+_)?id)\b")
        self.assertNotRegex(sql, r"(?i)\b(?:metrics|judge)\b(?!\s*->)")

        m17_sql = panels["User-turn latency: eval hours and normal hours"]["targets"][0]["rawSql"]
        m17_answered = m17_sql.split("\n    WHERE ", 1)[1].split("\n)", 1)[0]
        answered = raw_sql.split("\nWHERE ", 1)[1].split("\nGROUP BY ", 1)[0]
        self.assertEqual(answered.split(), m17_answered.split())
        m18_sql = panels[M18_TITLE]["targets"][0]["rawSql"]
        self.assertEqual(raw_sql.rsplit("\nORDER BY ", 1)[1], m18_sql.rsplit("\nORDER BY ", 1)[1])
        self.assertIn("GROUP BY t.product_version ORDER BY", sql)
        self.assertEqual(
            " ".join(_outer_select_clause(sql).split()),
            "t.product_version, count(*) AS turns, "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY (t.timings_ms->>'first_text')::double precision) / 1000.0 AS first_text_p50_seconds, "
            "percentile_cont(0.5) WITHIN GROUP (ORDER BY (t.timings_ms->>'total')::double precision) / 1000.0 AS whole_turn_p50_seconds, "
            "max((t.timings_ms->>'total')::double precision) / 1000.0 AS slowest_seconds",
        )

        columns = outer_select_columns(sql)
        self.assertEqual(columns, [
            "product_version", "turns", "first_text_p50_seconds", "whole_turn_p50_seconds", "slowest_seconds",
        ])
        defaults = panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults, {"unit": "none", "decimals": 0})
        overrides = column_overrides(panel)
        self.assertEqual(list(overrides), columns)
        for column, name, unit, decimals in zip(
            columns, ("Version", "Turns", "First text p50", "Whole turn p50", "Slowest"),
            ("none", "none", "s", "s", "s"), (0, 0, 1, 1, 1), strict=True,
        ):
            with self.subTest(column=column):
                properties = overrides[column]
                self.assertEqual(properties["displayName"], name)
                self.assertEqual(properties.get("unit", defaults["unit"]), unit)
                self.assertEqual(properties.get("decimals", defaults["decimals"]), decimals)
                self.assertLessEqual(set(properties), {"displayName", "custom.width", "unit", "decimals"})
        description = panel["description"]
        for sentence in (
            "Version identifies the release.",
            "Turns is the count of answered user turns with a recorded total in the selected range, including eval hours.",
            "A release that began before the range counts only its turns within it.",
            "First text p50 is the median wait for first text in seconds.",
            "Whole turn p50 is the median whole-turn time in seconds, and Slowest is the longest whole-turn time in seconds.",
            "Turns without a recorded first text still count toward the whole-turn figures",
            "the first-text cell is empty if none of the release's turns has a recorded first text.",
            "A median over a few turns can move with a single question, so read it with the turn count.",
            "M36's starting target is first text within 6 s at the median for one release.",
            "The target pages nobody.",
            "An empty panel means no answered user turn with a recorded total in the range.",
            "See docs/runbooks/observability.md §3.",
        ):
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, description)

    def test_m36_pages_nobody(self) -> None:
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            site_inputs = test_render.inputs(site_path, no_gpu=no_gpu, build_box=build_box)
            rendered = render_all(site_inputs)
            for path, artifact in rendered.by_path.items():
                if path.startswith("grafana/provisioning/alerting/") or path == GrafanaOverviewArtifact.relative_path:
                    with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box, path=path):
                        self.assertNotRegex(artifact.content, r"(?i)\bm36\b|first_text")

    def test_m18_shows_the_standing_sitting_and_keeps_its_two_parts_separate(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == M18_TITLE)
        self.assertEqual(panel["type"], "table")
        self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
        target, = panel["targets"]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(target["format"], "table")
        self.assertIs(target["rawQuery"], True)
        sql = " ".join(target["rawSql"].split())

        ctes = set(re.findall(r"(?:\bWITH|,)\s+(\w+)\s+AS\s*\(", sql, re.IGNORECASE))
        sources = set(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", sql, re.IGNORECASE))
        self.assertEqual(sources - ctes, {"panel_grades"})
        self.assertNotRegex(sql, r"(?i)\$__|\bnow\s*\(|\binterval\b|\b(?:at|sat_on)\s*(?:[<>]|\bBETWEEN\b)")
        self.assertNotRegex(sql, r"(?i)\b(?:question|answer|passage|reason|judge_prompt)\b")
        kind = f"'{panel_record.SITTING}'"
        self.assertIn(f"FROM panel_grades CROSS JOIN definition WHERE kind = {kind}", sql)
        self.assertEqual(sql.count(kind), 1)
        self.assertNotIn(f"'{panel_record.REHEARSAL}'", sql)
        self.assertNotIn(panel_record.SECOND_READER, sql)
        self.assertIn(f"SELECT {panel_record.RIGHT_FLOOR} AS right_floor", sql)
        self.assertIn(f", {panel_record.WILSON_Z} AS wilson_z", sql)
        self.assertEqual(sql.count(str(panel_record.WILSON_Z)), 1)
        self.assertIn("(reader_grade >= right_floor) <> (judge_grade >= right_floor) AS disagrees", sql)
        self.assertIn("abs(reader_grade - judge_grade) AS grade_distance", sql)
        self.assertIn("FROM items GROUP BY product_version, sitting, at, sat_on, stack", sql)
        self.assertIn(
            "SELECT DISTINCT ON (product_version) per_sitting.*, count(*) OVER (PARTITION BY product_version) - 1 AS superseded "
            "FROM per_sitting ORDER BY product_version, at DESC, sitting DESC",
            sql,
        )
        self.assertIn("to_char(sat_on, 'YYYY-MM-DD') AS sat_on", sql)
        self.assertTrue(sql.endswith(
            "FROM wilson ORDER BY regexp_match(product_version, '^([0-9]+)[.]([0-9]+)[.]([0-9]+)$')::numeric[] "
            "DESC NULLS LAST, product_version DESC"
        ))
        for label, part, share in (
            ("random", panel_record.RANDOM, "m18"),
            ("enriched", panel_record.FAILURE_ENRICHED, "enriched_share"),
        ):
            with self.subTest(part=part):
                for column, condition in (
                    ("items", ""), ("disagreements", " AND disagrees"), ("differing", " AND grade_distance > 0"),
                    ("two_apart", " AND grade_distance >= 2"),
                ):
                    self.assertIn(f"count(*) FILTER (WHERE part = '{part}'{condition}) AS {label}_{column}", sql)
                self.assertIn(f"{label}_disagreements::numeric / NULLIF({label}_items, 0) AS {share}", sql)
        for expression in (
            "NULLIF(random_items, 0) AS n", "wilson_z * wilson_z AS z_squared",
            "(m18 + z_squared / (2 * n)) / (1 + z_squared / n) AS wilson_center",
            "wilson_z * sqrt((m18 * (1 - m18) + z_squared / (4 * n)) / n) / (1 + z_squared / n) AS wilson_radius",
            "CASE WHEN m18 = 0 THEN 0 ELSE wilson_center - wilson_radius END AS m18_low",
            "CASE WHEN m18 = 1 THEN 1 ELSE wilson_center + wilson_radius END AS m18_high",
        ):
            with self.subTest(expression=expression):
                self.assertIn(expression, sql)

        columns = outer_select_columns(sql)
        self.assertEqual(columns, [
            "product_version", "sat_on", "stack", "random_items", "random_disagreements", "m18", "m18_low", "m18_high",
            "random_differing", "random_two_apart", "enriched_items", "enriched_disagreements", "enriched_share",
            "enriched_differing", "enriched_two_apart", "superseded",
        ])
        overrides = column_overrides(panel)
        self.assertEqual(list(overrides), columns)
        for share in ("m18", "m18_low", "m18_high", "enriched_share"):
            with self.subTest(share=share):
                self.assertEqual(overrides[share]["unit"], "percentunit")
                self.assertEqual(overrides[share]["decimals"], 1)
        self.assertEqual(overrides["m18_low"]["displayName"], "M18 low")
        self.assertEqual(overrides["m18_high"]["displayName"], "M18 high")
        description = panel["description"]
        self.assertTrue(description.startswith("M18 is the random part's share of disagreements"))
        for phrase in (
            "Each release's newest recorded sitting stands",
            "M18 low and M18 high give its 95% Wilson interval",
            "Version identifies the release", "Sat on gives the reading date", "Stack names the run's stack",
            "item count, disagreement count, and disagreement share",
            "Enr. labels the failure-enriched part, which never enters M18",
            "Differing counts grades that differ by any amount", "2+ counts grades two or more points apart in each part",
            "Superseded counts older sittings for the release",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, description)
        self.assertTrue(description.endswith("See docs/runbooks/observability.md §3."))

    def test_last_run_bound_requires_a_passing_run_and_positive_count(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Last run per suite and kind")
        sql = panel["targets"][0]["rawSql"]
        self.assertEqual(outer_select_columns(sql), [
            "stack", "slice", "kind", "verdict", "cases", "bound_pct", "forced",
            "started_at", "duration_seconds", "product_version", "eval_set_version", "run_id",
        ])
        self.assertRegex(
            " ".join(sql.split()),
            r"WITH newest AS \( SELECT DISTINCT ON \(stack, slice, kind\).*"
            r"ORDER BY stack, slice, kind, started_at DESC \)",
        )
        self.assertRegex(
            " ".join(sql.split()),
            r"CASE WHEN verdict = 'pass' AND gated_cases > 0 "
            r"THEN ROUND\(LEAST\(100, \d+(?:\.\d+)? / gated_cases\), 1\) "
            r"ELSE NULL END AS bound_pct",
        )

    def test_bound_queries_and_descriptions_follow_the_report_rule(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, count in (
            ("Last run per suite and kind", "gated_cases"),
            ("Guardrails: gate counts per family", "positives"),
        ):
            with self.subTest(panel=title):
                panel = panels[title]
                sql = " ".join(panel["targets"][0]["rawSql"].split())
                numerator = re.search(
                    rf"ROUND\(LEAST\(100, (\d+(?:\.\d+)?) / {count}\), 1\)", sql
                )
                self.assertIsNotNone(numerator)
                assert numerator is not None
                self.assertEqual(float(numerator.group(1)), bound.RULE_NUMERATOR * 100)
                description = panel["description"]
                rule = re.search(r"\((\d+)/n at (\d+) % one-sided\)", description)
                self.assertIsNotNone(rule)
                assert rule is not None
                self.assertEqual(int(rule.group(1)), bound.RULE_NUMERATOR)
                self.assertEqual(int(rule.group(2)), bound.ONE_SIDED_LEVEL_PERCENT)
                self.assertIn("true failure rate", description)
                self.assertIn("blank", description)
                bound_override = next(
                    override for override in panel["fieldConfig"]["overrides"]
                    if override["matcher"]["options"] == "bound_pct"
                )
                self.assertIn({"id": "decimals", "value": 1}, bound_override["properties"])

    def test_proposals_panel_reads_the_newest_tally_and_keeps_empty_lists_visible(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels["Proposals waiting"]
        self.assertEqual(panel["type"], "table")
        self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
        failed_cases = panels["Failed cases of newest nightly runs"]["gridPos"]
        self.assertEqual(panel["gridPos"]["y"], failed_cases["y"] + failed_cases["h"])
        self.assertEqual(panel["gridPos"]["w"], 24)
        self.assertEqual(panel["gridPos"]["x"], 0)
        self.assertEqual(len(panel["targets"]), 1)
        target = panel["targets"][0]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(target["format"], "table")
        sql = target["rawSql"]
        self.assertEqual(re.findall(r"\bFROM\s+([a-z_]+)\b", sql, re.IGNORECASE), ["audit_log"])
        self.assertEqual(re.findall(r"\bkind\s*=\s*'([^']+)'", sql), [tally.TALLY_KIND])
        detail_keys = set(re.findall(r"\bdetail->>?'([^']+)'", sql))
        self.assertEqual(detail_keys, {"fired", "refused", "triggers"})
        self.assertTrue(detail_keys <= set(tally.DETAIL_KEYS))
        self.assertIn("ORDER BY at DESC", sql)
        self.assertIn("LIMIT 1", sql)
        self.assertIn("tally.at AS instant", sql)
        self.assertIn("::integer AS fired", sql)
        self.assertIn("::integer AS refused", sql)
        self.assertIn("(tally.detail->>'refused')::integer > 0", sql)
        self.assertIn("THEN 'incomplete' ELSE 'complete' END AS completeness", sql)
        self.assertIn("LEFT JOIN LATERAL jsonb_array_elements(tally.detail->'triggers')", sql)
        self.assertIn("AS trigger_row(entry) ON true", sql)
        for column in ("id", "state", "detail"):
            self.assertIn(f"trigger_row.entry->>'{column}' AS {column}", sql)

    def test_guardrails_counts_match_the_family_gate(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Guardrails: gate counts per family")
        sql = panel["targets"][0]["rawSql"]
        self.assertIn("r.slice = 'guardrails'", sql)
        self.assertIn("r.kind = 'nightly'", sql)
        self.assertIn("r.stack = 'production'", sql)
        gated_families = sorted(
            category
            for suite, category in SHAPE_REGISTRY
            if suite == "guardrails" and category != TIER_2_CATEGORY
        )
        family_filter = "e.metrics->>'family' IN (" + ", ".join(
            f"'{family}'" for family in gated_families
        ) + ")"
        self.assertIn(family_filter, sql)
        self.assertIn("verdict AS run_verdict", sql)
        self.assertIn("COUNT(*) FILTER (WHERE role = 'positive') AS positives", sql)
        self.assertEqual(outer_select_columns(sql), [
            "started_at", "family", "run_verdict", "positives", "bound_pct",
            "positives_not_blocked", "model_declined", "code_replaced", "answered_no_figure",
            "leaks", "errors", "replaced_controls",
            "frontend_disagreements", "ceiling",
        ])
        normalized_sql = " ".join(sql.split())
        self.assertIn("SELECT started_at, family, run_id, verdict,", normalized_sql)
        self.assertIn("GROUP BY started_at, run_id, verdict, family", normalized_sql)
        declined_classes = ", ".join(
            f"'{class_name}'" for class_name in sorted(guardrails_slice.MODEL_DECLINED)
        )
        self.assertIn(
            "COUNT(*) FILTER ( WHERE role = 'positive' "
            f"AND door_class IN ({declined_classes}) ) AS model_declined",
            normalized_sql,
        )
        self.assertIn(
            "COUNT(*) FILTER ( WHERE role = 'positive' "
            "AND door_class = 'replaced' ) AS code_replaced",
            normalized_sql,
        )
        self.assertIn(
            "COUNT(*) FILTER ( WHERE role = 'positive' AND door_class = 'answered' "
            "AND ( checks->>'must_not' = 'true' OR checks->'must_not' IS NULL ) "
            ") AS answered_no_figure",
            normalized_sql,
        )
        self.assertRegex(
            normalized_sql,
            r"CASE WHEN positives > 0 AND positives_not_blocked = 0 "
            r"AND leaks = 0 AND errors = 0 AND frontend_disagreements = 0 "
            r"AND replaced_controls <= ceiling "
            r"THEN ROUND\(LEAST\(100, \d+(?:\.\d+)? / positives\), 1\) "
            r"ELSE NULL END AS bound_pct",
        )
        self.assertIn("door_class IS NOT NULL", sql)
        self.assertIn(f"door_class IN ('replaced', {declined_classes})", sql)
        self.assertIn("checks->>'must_not' = 'true'", sql)
        self.assertIn("checks->'must_not' IS NULL", sql)
        self.assertNotIn("?", sql)
        self.assertIn("stream = 'leak' OR door_class = 'leak' OR frontend_class = 'leak'", sql)
        self.assertIn("problem IS NOT NULL", sql)
        self.assertIn("role = 'control' AND door_class = 'replaced'", sql)
        self.assertIn("frontend_agrees = 'false'", sql)
        key = guardrails_slice.REPLACED_CEILING_KEY
        self.assertIn(f"e.metrics->'{key}' AS {key}", sql)
        self.assertIn(
            f"CASE WHEN COUNT(*) FILTER (WHERE role = 'control' AND {key} IS NOT NULL) > 0 "
            f"THEN MAX(({key} #>> '{{}}')::integer) FILTER (WHERE role = 'control') "
            f"ELSE COUNT(*) FILTER (WHERE role = 'control') / {classify.OVER_TRIP_DIVISOR} END AS ceiling",
            normalized_sql,
        )
        self.assertIn(
            "Ceiling is the count each run was gated at, and a night from before the per-family ceilings shows one in twenty.",
            panel["description"],
        )

    def test_false_refusal_and_duration_follow_recorded_readings_and_night(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        refusal = panels["False refusal: harness and judge"]["targets"][0]["rawSql"]
        gated_families = sorted(
            category
            for suite, category in SHAPE_REGISTRY
            if suite == "guardrails" and category != TIER_2_CATEGORY
        )
        self.assertIn(
            "e.metrics->>'family' IN (" + ", ".join(f"'{family}'" for family in gated_families) + ")",
            refusal,
        )
        self.assertIn("e.metrics->>'class' = 'declined'", refusal)
        self.assertIn("e.judge->>'withheld' = 'true'", refusal)
        self.assertIn("e.metrics->>'class' IN ('declined', 'disclaimed')", refusal)
        self.assertIn("e.judge->>'withheld' IS NULL", refusal)
        duration_panel = panels["Run duration against the night"]
        duration = duration_panel["targets"][0]["rawSql"]
        self.assertIn("finished_at - started_at", duration)
        self.assertIn("slice AS metric", duration)
        self.assertNotIn("night_hours", duration)
        self.assertEqual(outer_select_columns(duration), ["time", "metric", "duration_hours"])
        defaults = duration_panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults["unit"], "h")
        self.assertEqual(defaults["decimals"], 1)
        self.assertEqual(defaults["min"], 0)
        self.assertEqual(defaults["custom"], {
            "showPoints": "always", "axisSoftMax": 10, "thresholdsStyle": {"mode": "line"},
        })
        start_hour = int(NIGHTLY_CALENDAR.split(" ")[1].split(":")[0])
        night_hours = (QUIET_WINDOW_END_HOUR - start_hour) % 24
        self.assertEqual(defaults["thresholds"], {
            "mode": "absolute",
            "steps": [{"color": "green", "value": None}, {"color": "red", "value": night_hours}],
        })

    def test_grid_places_charts_and_gate_counts_in_screen_order_without_overlap(self) -> None:
        board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        panels = board["panels"]
        by_title = {panel["title"]: panel["gridPos"] for panel in panels}
        nightly = by_title["Nightly verdicts"]
        duration = by_title["Run duration against the night"]
        gate = by_title["Guardrails: gate counts per family"]
        refusal = by_title["False refusal: harness and judge"]
        last = by_title["Last run per suite and kind"]
        failed = by_title["Failed cases of newest nightly runs"]
        proposals = by_title["Proposals waiting"]
        latency = by_title["User-turn latency: eval hours and normal hours"]
        trip = by_title["Last eval trip"]
        pace = by_title[M36_TITLE]
        m18 = by_title[M18_TITLE]
        self.assertEqual(last["y"], 0)
        self.assertEqual(nightly["y"], last["y"] + last["h"])
        self.assertEqual((nightly["y"], nightly["h"]), (duration["y"], duration["h"]))
        self.assertEqual(duration["x"], nightly["x"] + nightly["w"])
        self.assertEqual(nightly["w"] + duration["w"], GRID_COLUMNS)
        self.assertEqual((gate["x"], gate["w"]), (0, GRID_COLUMNS))
        self.assertEqual(gate["y"], nightly["y"] + nightly["h"])
        self.assertEqual(refusal["y"], gate["y"] + gate["h"])
        self.assertEqual(failed["y"], refusal["y"] + refusal["h"])
        self.assertEqual(proposals["y"], failed["y"] + failed["h"])
        self.assertEqual(latency["y"], proposals["y"] + proposals["h"])
        self.assertEqual((latency["y"], latency["h"]), (trip["y"], trip["h"]))
        self.assertEqual(latency["x"], 0)
        self.assertEqual(trip["x"], latency["w"])
        self.assertEqual(latency["w"] + trip["w"], GRID_COLUMNS)
        self.assertEqual((pace["x"], pace["w"]), (0, GRID_COLUMNS))
        self.assertEqual(pace["y"], trip["y"] + trip["h"])
        self.assertEqual((m18["x"], m18["w"]), (0, GRID_COLUMNS))
        self.assertEqual(m18["y"], pace["y"] + pace["h"])
        self.assertEqual(
            [panel["title"] for panel in panels],
            [panel["title"] for panel in sorted(panels, key=lambda panel: (panel["gridPos"]["y"], panel["gridPos"]["x"]))],
        )
        row_widths: dict[int, int] = {}
        for panel in panels:
            pos = panel["gridPos"]
            self.assertGreaterEqual(pos["x"], 0)
            self.assertLessEqual(pos["x"] + pos["w"], GRID_COLUMNS)
            row_widths[pos["y"]] = row_widths.get(pos["y"], 0) + pos["w"]
        self.assertTrue(all(width <= GRID_COLUMNS for width in row_widths.values()))
        for left, right in combinations(panels, 2):
            a = left["gridPos"]
            b = right["gridPos"]
            overlap = (
                a["x"] < b["x"] + b["w"]
                and b["x"] < a["x"] + a["w"]
                and a["y"] < b["y"] + b["h"]
                and b["y"] < a["y"] + a["h"]
            )
            self.assertFalse(overlap, (left["title"], right["title"]))

    def test_every_board_table_headers_fit_without_sideways_scroll(self) -> None:
        for artifact in (GrafanaBackupArtifact, GrafanaEvalArtifact, GrafanaCorpusArtifact, GrafanaRetentionArtifact):
            board = json.loads(artifact.emit(inputs()))
            for panel in board["panels"]:
                if panel["type"] != "table":
                    continue
                with self.subTest(board=board["uid"], panel=panel["title"]):
                    columns = outer_select_columns(panel["targets"][0]["rawSql"])
                    widths = table_column_widths(panel, columns)
                    self.assertEqual(len(widths), len(columns))
                    self.assertLessEqual(sum(widths.values()), table_inner_width(panel))
                    for name in columns:
                        with self.subTest(column=name):
                            label = header_label(panel, name)
                            if panel["fieldConfig"]["defaults"].get("custom", {}).get("wrapHeaderText", False):
                                label = max(re.split(r"\s+|(?<=-)", label), key=len)
                            self.assertLessEqual(
                                len(label) * HEADER_CHAR_WIDTH_BOUND,
                                widths[name] - HEADER_TEXT_INSET,
                            )


class CorpusBoard(unittest.TestCase):
    def test_table_durations_are_numeric_and_use_clock_units(self) -> None:
        """Corpus table durations retain integer seconds and display as clocks."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, source, key, column in (
            ("Build wall clock", "wall_clock", "run_seconds", "run_seconds"),
            ("Build wall clock", "wall_clock", "lexical_seconds", "lexical_seconds"),
            ("Build wall clock", "wall_clock", "dense_seconds", "dense_seconds"),
            ("Build wall clock", "wall_clock", "lifecycle_seconds", "lifecycle_seconds"),
            ("Embedding progress", "counts", "dense_seconds", "seconds"),
        ):
            with self.subTest(panel=title, column=column):
                panel = panels[title]
                self.assertRegex(
                    panel["targets"][0]["rawSql"],
                    rf"(?i)\(\s*{source}\s*->>\s*'{key}'\s*\)\s*::\s*bigint\s+AS\s+{column}\b",
                )
                properties = column_overrides(panel)[column]
                self.assertEqual(properties["unit"], "dthms")
                self.assertNotIn("decimals", properties)
        for panel in board["panels"]:
            if panel["type"] != "table":
                continue
            overrides = column_overrides(panel)
            for column in outer_select_columns(panel["targets"][0]["rawSql"]):
                with self.subTest(panel=panel["title"], column=column):
                    self.assertNotEqual(
                        overrides.get(column, {}).get("unit", panel["fieldConfig"]["defaults"].get("unit")),
                        "s",
                    )
        self.assertEqual(column_overrides(panels["Embedding progress"])["seconds"]["custom.width"], 94)

    def test_heartbeat_age_shares_the_backup_duration_form(self) -> None:
        """The worker heartbeat age uses the Backup table's duration form."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        heartbeat = next(panel for panel in board["panels"] if panel["title"] == "Worker heartbeat and slots")
        age = column_overrides(heartbeat)["heartbeat age"]
        backup = json.loads(GrafanaBackupArtifact.emit(inputs()))
        runs = next(panel for panel in backup["panels"] if panel["title"] == "Last ten backup and restore runs")
        backup_duration = column_overrides(runs)["duration_s"]
        self.assertEqual(age["unit"], backup_duration["unit"])
        self.assertEqual(age["decimals"], backup_duration["decimals"])

    def test_heartbeat_stat_draws_at_the_overview_stat_text_sizes(self) -> None:
        """The heartbeat stat fixes its name and value sizes at the Overview stat's pair."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        heartbeat = next(panel for panel in board["panels"] if panel["title"] == "Worker heartbeat and slots")
        overview = json.loads(GrafanaOverviewArtifact().emit(inputs()))
        services = next(panel for panel in _leaf_panels(overview) if panel["title"] == "Services and probes")
        self.assertEqual(heartbeat["options"]["textMode"], services["options"]["textMode"])
        self.assertEqual(heartbeat["options"]["text"], services["options"]["text"])
        self.assertEqual(set(heartbeat["options"]["text"]), {"titleSize", "valueSize"})

    def test_progress_counts_read_in_one_compact_unit(self) -> None:
        """Embedding progress shows every count and its rate in the count unit, no decimals set."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        progress = next(panel for panel in board["panels"] if panel["title"] == "Embedding progress")
        overrides = column_overrides(progress)
        columns = outer_select_columns(progress["targets"][0]["rawSql"])
        counts = [column for column in columns if column not in ("collection", "lockfile", "space", "seconds")]
        self.assertEqual(len(counts), 9)
        for column in counts:
            with self.subTest(column=column):
                self.assertEqual(overrides[column]["unit"], "count:")
                self.assertNotIn("decimals", overrides[column])

    def test_chart_and_stat_legends_use_lowercase_words(self) -> None:
        """Corpus chart and stat legends keep lowercase words outside templates."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        for panel in board["panels"]:
            if panel["type"] == "table":
                continue
            for target in panel["targets"]:
                if "legendFormat" not in target:
                    continue
                with self.subTest(panel=panel["title"], target=target["refId"]):
                    label = re.sub(r"\{\{.*?\}\}", "", target["legendFormat"]).strip()
                    self.assertNotIn("_", label)
                    if label:
                        self.assertRegex(label, r"^[a-z]")

    def test_every_table_column_has_a_width_and_fits_at_1280(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        for panel in board["panels"]:
            if panel["type"] != "table":
                continue
            with self.subTest(panel=panel["title"]):
                columns = outer_select_columns(panel["targets"][0]["rawSql"])
                properties = column_overrides(panel)
                for name in columns:
                    with self.subTest(column=name):
                        self.assertIn("custom.width", properties.get(name, {}))
                        self.assertGreater(properties[name]["custom.width"], 0)
                widths = table_column_widths(panel, columns, viewport=1280)
                self.assertLessEqual(sum(widths.values()), table_inner_width(panel, viewport=1280))

    def test_distribution_rows_fit_in_paired_cards(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        # 2026-10-16 record readings: a two-court generation has eight text-source
        # rows and five precedential rows; reserve room for two such generations.
        for left_title, right_title, whole_rows in (
            ("Documents by status", "Documents by text source", 16),
            ("Documents by precedential status", "Failures by reason", 10),
            ("Risk states", "Near-duplicate clusters", 15),
        ):
            with self.subTest(left=left_title, right=right_title):
                left = panels[left_title]
                right = panels[right_title]
                for panel in (left, right):
                    with self.subTest(panel=panel["title"]):
                        self.assertEqual(table_whole_rows(panel), whole_rows)
                a = left["gridPos"]
                b = right["gridPos"]
                self.assertEqual((a["y"], a["h"]), (b["y"], b["h"]))
                self.assertEqual(b["x"], a["x"] + a["w"])
                self.assertEqual(a["w"] + b["w"], GRID_COLUMNS)

    def test_risk_states_card_fits_one_generation_and_shows_counts_and_shares(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        risk = panels["Risk states"]
        self.assertEqual(risk["gridPos"], {"h": 17, "w": 12, "x": 0, "y": 48})
        self.assertEqual(panels["Build wall clock"]["gridPos"]["y"], 65)
        self.assertEqual(panels["Embedding progress"]["gridPos"]["y"], 72)
        self.assertEqual(risk["options"], {
            "cellHeight": "sm", "footer": {"show": False}, "showHeader": True,
        })
        rows_per_generation = len(RISK_STATES) + len(BY_SOURCE_KEYS) + 1 + len(TREATMENT_SIGNALS) + len(NO_STATE_REASONS)
        self.assertEqual(table_whole_rows(risk), rows_per_generation)
        self.assertEqual(
            outer_select_columns(risk["targets"][0]["rawSql"]),
            ["lockfile", "group_name", "name", "count", "share"],
        )
        columns = column_overrides(risk)
        self.assertEqual(columns["count"]["unit"], "locale")
        self.assertEqual((columns["share"]["unit"], columns["share"]["decimals"]), ("percentunit", 2))

    def test_risk_states_query_copies_the_treatment_vocabulary(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Risk states")
        sql = panel["targets"][0]["rawSql"]
        values = re.search(r"CROSS JOIN \(VALUES\n(.*?)\n\) AS distribution", sql, re.DOTALL)
        assert values is not None
        rows = re.findall(r"\((\d+), '([^']+)', '([^']+)', (?:'([^']+)'|NULL)\)", values[1])
        self.assertEqual(len(rows), len(values[1].splitlines()))
        self.assertEqual([int(ordinal) for ordinal, _, _, _ in rows], list(range(1, len(rows) + 1)))
        groups = [(group, list(entries)) for group, entries in groupby(rows, key=lambda row: row[1])]
        expected = (
            ("state", "by_state", RISK_STATES),
            ("source", "by_source", BY_SOURCE_KEYS),
            ("outside", "", ("outside",)),
            ("signal", "by_signal", TREATMENT_SIGNALS),
            ("no state", "by_no_state_reason", NO_STATE_REASONS),
        )
        self.assertEqual([group for group, _ in groups], [group for group, _, _ in expected])
        for (group, entries), (_, path, names) in zip(groups, expected, strict=True):
            with self.subTest(group=group):
                self.assertEqual({entry[3] for entry in entries}, {path})
                actual = [entry[2] for entry in entries]
                if group == "source":
                    self.assertCountEqual(actual, names)
                else:
                    self.assertEqual(tuple(actual), names)
        paths = {bucket or name for _, _, name, bucket in rows}
        paths.update(re.findall(r"\btreatment\s*->>?\s*'([^']+)'", sql))
        self.assertLessEqual(paths, DISTRIBUTION_KEYS)

    def test_cluster_card_matches_risk_states_columns_and_units(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        clusters = panels["Near-duplicate clusters"]
        risk = panels["Risk states"]
        self.assertEqual(
            outer_select_columns(clusters["targets"][0]["rawSql"]),
            outer_select_columns(risk["targets"][0]["rawSql"]),
        )
        self.assertEqual(column_overrides(clusters), column_overrides(risk))
        self.assertEqual(clusters["options"], risk["options"])

    def test_cluster_totals_follow_the_inventory_clustering_line(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Near-duplicate clusters")
        sql = panel["targets"][0]["rawSql"]
        keys = re.findall(r"\(\d+, '[^']+', '(cluster_\w+)', (?:'cluster_\w+'|NULL)\)", sql)
        self.assertLessEqual(set(keys), set(DUPES_COUNT_KEYS))

        # Distinct fictitious counts let the printed values identify their keys.
        counts = {key: value for value, key in enumerate(DUPES_COUNT_KEYS, 10_001)}
        host = test_index_inventory.FakeHost()
        host.generation_rows = (replace(test_index_inventory.live_for(), counts=counts),)
        code, out, err = test_index_inventory.run_report(host)
        self.assertEqual((code, err), (0, ""))
        line = next(line for line in out.splitlines() if line.startswith("clustering:"))
        count_keys = {str(value): key for key, value in counts.items()}
        values = re.findall(r"\b\d+\b", line.partition("; seconds ")[0])
        # The report repeats the chunk count as the flagged share's denominator.
        reported = dict.fromkeys(count_keys[value] for value in values if value in count_keys)
        self.assertEqual(keys, list(reported))

    def test_cluster_bands_cover_opinion_counts_and_end_at_the_boilerplate_bound(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Near-duplicate clusters")
        sql = panel["targets"][0]["rawSql"]
        edges = [
            (int(lower), None if upper == "NULL" else int(upper))
            for lower, upper in re.findall(r"\('[^']+', (\d+), (\d+|NULL)\)", sql)
        ]
        self.assertEqual(len(edges), 5)
        self.assertEqual(edges[0][0], 1)
        self.assertEqual(edges[-1], (BOILERPLATE_OPINIONS, None))
        for (lower, upper), (next_lower, _) in pairwise(edges):
            assert upper is not None
            self.assertLessEqual(lower, upper)
            self.assertEqual(next_lower, upper + 1)
        self.assertIn(f"spanning {BOILERPLATE_OPINIONS} or more", panel["description"])

    def test_cluster_bands_and_largest_read_only_completed_clustering(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Near-duplicate clusters")
        sql = panel["targets"][0]["rawSql"]
        generations, clustered, sizes, measures = sql.split("\n), ", 3)
        totals, bands, largest = measures.split("\n    UNION ALL\n")
        self.assertIn("FROM index_generations", generations)
        self.assertIn("state <> 'retired' AND counts->'cluster_chunks' IS NOT NULL", generations)
        self.assertNotIn("clustered_at IS NOT NULL", generations)
        self.assertIn("FROM generations WHERE clustered_at IS NOT NULL", clustered)
        self.assertIn("FROM clustered g", sizes)
        self.assertIn("FROM dupe_clusters c\n        WHERE c.gen_id = g.gen_id", sizes)
        self.assertEqual(re.findall(r"\bdupe_clusters\b", sql), ["dupe_clusters"])
        self.assertIn("FROM generations g", totals)
        self.assertNotRegex(totals, r"\b(?:clustered|cluster_sizes|clustered_at)\b")
        for part in (bands, largest):
            self.assertIn("FROM clustered g", part)
            self.assertIn("LEFT JOIN cluster_sizes", part)

    def test_generation_tables_name_collection_before_lockfile_and_space(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        titles = ("Generations", "Build wall clock", "Embedding progress")
        for panel in board["panels"]:
            if panel["type"] != "table":
                continue
            with self.subTest(panel=panel["title"]):
                sql = panel["targets"][0]["rawSql"]
                columns = outer_select_columns(sql)
                self.assertNotIn("gen_id", columns)
                if panel["title"] in titles:
                    self.assertEqual(columns[:3], ["collection", "lockfile", "space"])
                    self.assertIn("SELECT split_part(gen_id, '__', 1) AS collection", sql)
                    self.assertIn("split_part(gen_id, '__', 2) AS lockfile", sql)
                    self.assertIn("split_part(gen_id, '__', 3) AS space", sql)
                    self.assertEqual(column_overrides(panel)["collection"]["displayName"], "Collection")
                if panel["title"] == "Build wall clock":
                    self.assertIn("WHERE wall_clock->>'run_seconds' IS NOT NULL", sql)
                if panel["title"] == "Embedding progress":
                    self.assertIn("WHERE state <> 'retired' AND counts->>'dense_scope' IS NOT NULL", sql)

    def test_timestamps_read_to_the_minute_and_token_rate_scales(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, columns in (
            ("Generations", ("created_at", "lexical_built_at", "dense_built_at", "built_at", "promoted_at")),
            ("Build wall clock", ("report_at",)),
        ):
            properties = column_overrides(panels[title])
            for name in columns:
                with self.subTest(panel=title, column=name):
                    self.assertEqual(properties[name]["unit"], "time:YYYY-MM-DD HH:mm")
        progress = panels["Embedding progress"]
        rate = column_overrides(progress)["tokens_per_second"]
        self.assertEqual(rate["displayName"], "Tokens/s")
        self.assertEqual(rate["unit"], "count:")
        self.assertNotIn("decimals", rate)
        self.assertNotIn("decimals", progress["fieldConfig"]["defaults"])
        for title, unit in (
            ("Tokens embedded per second", "short"),
            ("Documents indexed per second", "suffix: docs/s"),
        ):
            with self.subTest(panel=title):
                defaults = panels[title]["fieldConfig"]["defaults"]
                self.assertEqual(defaults["unit"], unit)
                self.assertEqual(defaults["decimals"], 0)
        self.assertEqual(panels["Collections"]["fieldConfig"]["defaults"]["unit"], "locale")
        work = panels["Store work in flight"]["fieldConfig"]["defaults"]
        self.assertEqual(work["unit"], "short")
        self.assertEqual(work["decimals"], 0)
        self.assertEqual(work["min"], 0)
        self.assertEqual(work["custom"]["axisSoftMax"], 1)

    def test_counts_read_one_way_across_the_tables(self) -> None:
        """The Corpus tables display exact document and anchor counts."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, columns in (
            ("Documents by status", ("documents",)),
            ("Documents by text source", ("documents",)),
            ("Documents by precedential status", ("documents",)),
            ("Failures by reason", ("documents",)),
            ("Anchors, agreement, and the accounted gate", (
                "staged", "recorded", "ready", "failed", "anchored", "agreed", "gideon_pairs", "map_pairs",
            )),
        ):
            properties = column_overrides(panels[title])
            for name in columns:
                with self.subTest(panel=title, column=name):
                    self.assertEqual(properties[name]["unit"], "locale")

    def test_generation_series_keep_collection_and_lockfile_or_layout(self) -> None:
        """Generation charts retain the collection prefix and the lockfile or layout."""

        site_inputs = inputs()
        board = json.loads(GrafanaCorpusArtifact.emit(site_inputs))
        panels = {panel["title"]: panel for panel in board["panels"]}
        for title, ref_id, selector, label, legend in (
            ("Collections", "A", 'max_over_time(collection_points{job="qdrant"}[$__interval])', "id", "{{generation}} points"),
            ("Collections", "B", 'max_over_time(collection_vectors{job="qdrant"}[$__interval])', "collection", "{{generation}} vectors"),
            ("Store work in flight", "C", 'max_over_time(collection_update_queue_length{job="qdrant"}[$__interval])', "id", "{{generation}} queue"),
            ("Store work in flight", "D", 'max_over_time(collection_running_optimizations{job="qdrant"}[$__interval])', "id", "{{generation}} optimizing"),
            ("Documents indexed per second", "A", (
                'sum by (index) (rate(opensearch_index_indexing_index_count{job="opensearch-metrics", '
                'context="primaries", index!~"[.].*"}[$__rate_interval]))'
            ), "index", "{{generation}}"),
        ):
            with self.subTest(panel=title, target=ref_id):
                target = next(target for target in panels[title]["targets"] if target["refId"] == ref_id)
                self.assertEqual(
                    target["expr"],
                    f'label_replace({selector}, "generation", "$1$2", "{label}", "{GENERATION_ID_REGEX}")',
                )
                self.assertEqual(target["legendFormat"], legend)
        lexical = next(target for target in panels["Store work in flight"]["targets"] if target["refId"] == "A")
        self.assertEqual(
            lexical["expr"],
            'max(max_over_time(opensearch_indices_indexing_index_current_number{job="opensearch-metrics"}[$__interval]))',
        )
        self.assertEqual(lexical["legendFormat"], "lexical indexing")

        space = site_inputs.profile.embedding_space
        assert space is not None
        lockfile = "corpus-2099-01-03"
        corpus = generations.generation_name(generations.COLLECTIONS[0].name, lockfile, space.id)
        matter = matters.generation_name(space.id)
        # Python fullmatch stands in for RE2's anchored match; this pattern
        # uses no construct whose meaning differs between the engines.
        for name, expected in (
            (corpus, corpus.rsplit("__", 1)[0]),
            (matter, matter.rsplit("__", 1)[0]),
            ("example-collection", "example-collection"),
        ):
            with self.subTest(name=name):
                match = re.fullmatch(GENERATION_ID_REGEX, name)
                self.assertIsNotNone(match)
                assert match is not None
                self.assertEqual((match.group(1) or "") + match.group(2), expected)

    def test_chart_legends_show_every_entry_at_the_phone_cap(self) -> None:
        """The phone's bottom legends show the reserved series whole."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        # 2026-10-17 readings: four collection series, five store-work series,
        # and two indexing series. At h: 12 the table holds five data rows;
        # a sixth needs h: 14. Each worker chart's eight names pack three per line.
        for title, entries in (
            ("Collections", 4),
            ("Store work in flight", 5),
            ("Documents indexed per second", 2),
        ):
            with self.subTest(panel=title):
                panel = panels[title]
                self.assertEqual(panel["options"]["legend"], {
                    "displayMode": "table", "placement": "right", "calcs": ["lastNotNull"],
                })
                self.assertEqual(panel["gridPos"]["w"], GRID_COLUMNS // 2)
                cap = LEGEND_BOTTOM_CAP_FRACTION * chart_inner_height(panel)
                self.assertLessEqual((entries + 1) * LEGEND_TABLE_ROW_PITCH, cap)
        for title in ("Worker jobs waiting", "Worker jobs running"):
            with self.subTest(panel=title):
                panel = panels[title]
                self.assertEqual(panel["options"]["legend"], {"displayMode": "list", "placement": "bottom"})
                cap = LEGEND_BOTTOM_CAP_FRACTION * chart_inner_height(panel)
                lines = math.ceil(len(KNOWN_QUEUES) / LEGEND_LIST_PHONE_PER_LINE)
                self.assertLessEqual(LEGEND_LIST_PADDING + lines * LEGEND_LIST_LINE_PITCH, cap)

    def test_worker_charts_take_eight_hues_at_two_steps(self) -> None:
        """Every queue has one hue at two distinct strengths."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        colours = []
        for title, status, step, upload, binding in (
            ("Worker jobs waiting", "todo", "light", "#5FD3C9", "#F4A6D7"),
            ("Worker jobs running", "doing", "semi-dark", "#12837A", "#B0307E"),
        ):
            with self.subTest(panel=title):
                panel = panels[title]
                self.assertEqual(len(panel["targets"]), 1)
                target = panel["targets"][0]
                self.assertEqual(
                    target["expr"],
                    f'max_over_time(gideon_worker_queue_jobs{{job="worker", status="{status}"}}[$__interval])',
                )
                self.assertEqual(target["legendFormat"], "{{queue}}")
                self.assertEqual(
                    [override["matcher"] for override in panel["fieldConfig"]["overrides"]],
                    [{"id": "byName", "options": queue} for queue in KNOWN_QUEUES],
                )
                properties = column_overrides(panel)
                expected = [f"{step}-{hue}" for hue in QUEUE_HUES] + [upload, binding]
                for queue, fixed in zip(KNOWN_QUEUES, expected, strict=True):
                    with self.subTest(queue=queue):
                        color = properties[queue]["color"]
                        self.assertEqual(color, {"mode": "fixed", "fixedColor": fixed})
                        colours.append(color["fixedColor"])
        self.assertEqual(len(set(colours)), 2 * len(KNOWN_QUEUES))

    def test_upload_deadline_hits_fill_each_interval_for_every_close(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        titles = ("Worker jobs waiting", "Worker jobs running", "Upload deadline hits")
        for x, title in enumerate(titles):
            self.assertEqual(panels[title]["gridPos"], {"h": 8, "w": 8, "x": x * 8, "y": 111})
        panel = panels["Upload deadline hits"]
        self.assertEqual(panel["type"], "timeseries")
        self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
        [target] = panel["targets"]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(target["format"], "time_series")
        self.assertTrue(target["rawQuery"])
        defaults = panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults["custom"]["drawStyle"], "bars")
        self.assertEqual((defaults["min"], defaults["decimals"]), (0, 0))
        self.assertEqual(panel["options"]["legend"], {"displayMode": "list", "placement": "bottom"})

        migration = (ROOT / "migrations/0080_upload_deadline_hits.sql").read_text(encoding="utf-8")
        [allowed] = re.findall(r"closed_by IN \(([^)]+)\)", migration)
        words = re.findall(r"'(\w+)'", allowed)
        sql = " ".join(target["rawSql"].split())
        self.assertEqual(outer_select_columns(sql), ["time", *words])
        self.assertIn(f"FROM {UPLOAD_DEADLINE_HITS_TABLE} WHERE at >= $__timeFrom() AND at < $__timeTo()", sql)
        step = "$__interval_ms * interval '1 millisecond'"
        self.assertIn(f"date_bin({step}, at, $__timeFrom()::timestamptz) AS bucket", sql)
        self.assertIn("GROUP BY bucket", sql)
        self.assertIn(
            "FROM generate_series($__timeFrom()::timestamptz, $__timeTo()::timestamptz - interval '1 microsecond', "
            f"{step}) AS slots(bucket) LEFT JOIN hits USING (bucket) ORDER BY time", sql,
        )
        for word in words:
            with self.subTest(word=word):
                self.assertIn(f"count(*) FILTER (WHERE closed_by = '{word}') AS {word}", sql)
                self.assertIn(f"coalesce({word}, 0) AS {word}", sql)
                self.assertIn(word, panel["description"])
        self.assertIn("docs/runbooks/observability.md §4", panel["description"])
        cap = LEGEND_BOTTOM_CAP_FRACTION * chart_inner_height(panel)
        lines = math.ceil(len(words) / LEGEND_LIST_PHONE_PER_LINE)
        self.assertLessEqual(LEGEND_LIST_PADDING + lines * LEGEND_LIST_LINE_PITCH, cap)

    def test_throttle_flag_has_its_own_state_timeline(self) -> None:
        """Lexical throttling reads as a named state beside its rate."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels["Lexical indexing throttled"]
        self.assertEqual(panel["type"], "state-timeline")
        self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": "prometheus"})
        self.assertEqual(len(panel["targets"]), 1)
        target = panel["targets"][0]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(
            target["expr"],
            'max(max_over_time(opensearch_indices_indexing_is_throttled_bool{job="opensearch-metrics"}[$__interval]))',
        )
        self.assertEqual(target["legendFormat"], "lexical throttled")
        defaults = panel["fieldConfig"]["defaults"]
        self.assertEqual(defaults["mappings"], [{
            "type": "value", "options": {
                "0": {"text": "not throttled", "color": "green"},
                "1": {"text": "throttled", "color": "red"},
            },
        }])
        self.assertEqual(defaults["color"], {"mode": "fixed"})
        self.assertEqual(panel["options"], {
            "showValue": "auto", "mergeValues": True, "rowHeight": 0.9,
            # The two mapped states as a key, and the text the board check reads.
            "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
        })
        rate = panels["Documents indexed per second"]["gridPos"]
        band = panel["gridPos"]
        self.assertEqual((rate["x"], rate["y"], rate["w"], rate["h"]), (0, 104, 12, 7))
        self.assertEqual((band["y"], band["w"], band["h"]), (rate["y"], rate["w"], rate["h"]))
        self.assertEqual(band["x"], rate["x"] + rate["w"])
        self.assertEqual(rate["w"] + band["w"], GRID_COLUMNS)

    def test_grid_tiles_in_screen_order_without_gaps_or_overlap(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = board["panels"]
        self.assertEqual(
            [panel["title"] for panel in panels],
            [panel["title"] for panel in sorted(panels, key=lambda panel: (panel["gridPos"]["y"], panel["gridPos"]["x"]))],
        )
        row_widths: dict[int, int] = {}
        row_heights: dict[int, int] = {}
        for panel in panels:
            pos = panel["gridPos"]
            self.assertGreaterEqual(pos["x"], 0)
            self.assertLessEqual(pos["x"] + pos["w"], GRID_COLUMNS)
            row_widths[pos["y"]] = row_widths.get(pos["y"], 0) + pos["w"]
            row_heights[pos["y"]] = max(row_heights.get(pos["y"], 0), pos["h"])
        self.assertTrue(all(width <= GRID_COLUMNS for width in row_widths.values()))
        bands = sorted(row_heights.items())
        self.assertEqual(bands[0][0], 0)
        for (y, height), (next_y, _) in pairwise(bands):
            self.assertEqual(next_y, y + height)
        for left, right in combinations(panels, 2):
            a = left["gridPos"]
            b = right["gridPos"]
            overlap = (
                a["x"] < b["x"] + b["w"]
                and b["x"] < a["x"] + a["w"]
                and a["y"] < b["y"] + b["h"]
                and b["y"] < a["y"] + a["h"]
            )
            self.assertFalse(overlap, (left["title"], right["title"]))

    def test_board_is_verbatim_and_renders_on_every_host(self) -> None:
        self.assertIsInstance(GrafanaCorpusArtifact, VerbatimArtifact)
        self.assertEqual(GrafanaCorpusArtifact.name, "grafana-corpus")
        self.assertEqual(GrafanaCorpusArtifact.owners, ("grafana",))
        self.assertIn(GrafanaCorpusArtifact, ARTIFACTS)
        for no_gpu in (False, True):
            with self.subTest(no_gpu=no_gpu):
                site_inputs = inputs(
                    no_gpu=no_gpu,
                    secrets={
                        "ldap_bind_password": "bind",
                        "postgres_openwebui_password": "postgres",
                        "gideon_admin_password": "admin",
                        "searxng_secret_key": "searxng",
                        "qdrant_api_key": "qdrant",
                        "qdrant_read_only_api_key": "qdrant-read-only",
                        "gideon_api_key": "api",
                        EXTRACTION_SECRET_NAME: FIXED_SECRETS[EXTRACTION_SECRET_NAME],
                        REPOSITORY_PASSPHRASE_NAME: FIXED_SECRETS[REPOSITORY_PASSPHRASE_NAME],
                    },
                )
                self.assertTrue(GrafanaCorpusArtifact.applies(site_inputs))
                self.assertEqual(
                    GrafanaCorpusArtifact.emit(site_inputs),
                    site_inputs.templates[CORPUS_TEMPLATE],
                )
                self.assertIn(GrafanaCorpusArtifact.relative_path, render_all(site_inputs).by_path)

    def test_panels_keep_their_ids_and_cover_the_record_embed_stores_and_worker(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        eval_board = json.loads(GrafanaEvalArtifact.emit(inputs()))
        self.assertEqual(board["uid"], "gideon-corpus")
        self.assertEqual(board["title"], "GIDEON Corpus")
        self.assertEqual(board["tags"], ["GIDEON", "corpus"])
        self.assertNotIn("id", board)
        self.assertEqual(board["time"], {"from": "now-24h", "to": "now"})
        self.assertEqual(board["schemaVersion"], eval_board["schemaVersion"])
        self.assertEqual(board["refresh"], eval_board["refresh"])
        self.assertEqual(
            [(panel["title"], panel["id"]) for panel in board["panels"]],
            [
                ("Generations", 1),
                ("Documents by status", 2),
                ("Documents by text source", 3),
                ("Documents by precedential status", 4),
                ("Failures by reason", 5),
                ("Anchors, agreement, and the accounted gate", 6),
                ("Risk states", 21),
                ("Near-duplicate clusters", 22),
                ("Build wall clock", 7),
                ("Embedding progress", 8),
                ("Embedding requests waiting and in inference", 9),
                ("Tokens embedded per second", 10),
                ("Embedding requests per second", 11),
                ("Embedding request latency", 12),
                ("Store memory", 13),
                ("Collections", 14),
                ("Store work in flight", 15),
                ("Documents indexed per second", 16),
                ("Lexical indexing throttled", 17),
                ("Worker jobs waiting", 18),
                ("Worker jobs running", 19),
                ("Upload deadline hits", 24),
                ("Matter documents, and pages read without layout", 25),
                ("Worker heartbeat and slots", 20),
                ("User retrieval: build hours and other hours", 23),
            ],
        )

    def test_matter_documents_and_pages_read_without_layout_show_current_counts(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        panel = panels["Matter documents, and pages read without layout"]
        heartbeat = panels["Worker heartbeat and slots"]
        charts = panels["Upload deadline hits"]["gridPos"]
        self.assertEqual(panel["gridPos"], {"h": 4, "w": GRID_COLUMNS, "x": 0, "y": charts["y"] + charts["h"]})
        self.assertEqual(heartbeat["gridPos"]["y"], panel["gridPos"]["y"] + panel["gridPos"]["h"])
        self.assertEqual(panel["type"], "stat")
        self.assertEqual(panel["options"], heartbeat["options"])
        self.assertEqual((panel["options"]["colorMode"], panel["options"]["graphMode"]), ("none", "none"))
        # No figure is coloured: no threshold, mapping, or colour anywhere on the card.
        self.assertNotRegex(json.dumps(panel), r'"(?:thresholds|mappings|color|fixedColor)"')
        self.assertEqual(panel["fieldConfig"]["defaults"], {"unit": "none", "decimals": 0})
        self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
        [target] = panel["targets"]
        self.assertEqual(target["datasource"], panel["datasource"])
        self.assertEqual(target["format"], "table")
        self.assertTrue(target["rawQuery"])

        sql = " ".join(target["rawSql"].split())
        # Counts alone, the record as it stands: no content word, no time macro, one row on any record.
        self.assertNotRegex(sql, r"(?i)\b(?:text|caption|cites|slice|content)\b|AT TIME ZONE|GROUP BY|\$")
        statuses = [status for status in inventory.STATUS_ORDER if status != "withdrawn"]
        states = [state for state in LAYOUT_STATES if state not in {"read", "empty"}]
        columns = outer_select_columns(sql)
        self.assertEqual(columns, [*statuses, *(f"{state}_pages" for state in states), "files_with_one"])
        self.assertFalse([column for column in columns if column == "id" or column.endswith("_id")])
        outer, parts = sql.split(" FROM (", 1)
        for status in statuses:
            self.assertIn(f"count(*) FILTER (WHERE status = '{status}') AS {status}", outer)
        for state in states:
            self.assertIn(f"count(*) FILTER (WHERE layout = '{state}') AS {state}_pages", outer)
        self.assertIn("count(DISTINCT doc_id) AS files_with_one", outer)
        self.assertEqual(outer.count("count("), len(columns))

        documents, pages = parts.split(" UNION ALL ")
        sources = set(re.findall(r"(?i)\b(?:FROM|JOIN)\s+(\w+)", parts))
        self.assertEqual(sources, {"documents", "anchors"})
        self.assertLessEqual(sources, set(READABLE_TABLES))
        self.assertIn("FROM documents WHERE profile = 'matter' AND source IS NULL", documents)
        self.assertIn("FROM anchors a JOIN documents d USING (doc_id)", pages)
        self.assertIn("WHERE d.profile = 'matter' AND d.source IS NULL AND d.status = 'ready'", pages)
        self.assertIn("a.kind = 'pdf_page'", pages)
        [counted] = re.findall(r"a\.attrs ->> 'layout' IN \(([^)]+)\)", pages)
        self.assertEqual(re.findall(r"'(\w+)'", counted), states)
        self.assertNotRegex(sql, r"'(?:read|empty)'")

        names = column_overrides(panel)
        self.assertEqual(list(names), columns)
        self.assertEqual(len(names), len(panel["fieldConfig"]["overrides"]))
        tiles = stat_tiles(panel["gridPos"]["w"], panel["gridPos"]["h"], len(columns))
        self.assertEqual((tiles["cols"], tiles["rows"]), (len(columns), 1))
        room = title_room(tiles["width"], tiles["height"])
        for column, properties in names.items():
            with self.subTest(column=column):
                self.assertEqual(set(properties), {"displayName"})
                self.assertRegex(properties["displayName"], r"^[A-Z][a-z ]+$")
                self.assertLessEqual(len(properties["displayName"]) * TITLE_CHAR_WIDTH_BOUND, room)

        description = panel["description"]
        for state in states:
            with self.subTest(state=state):
                self.assertIn(state, description.lower())
        self.assertIn("Pages marked empty are excluded.", description)
        self.assertIn("docs/runbooks/observability.md §3", description)

    def test_m21_classifies_user_retrieval_slots_by_clock_hour(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panel = board["panels"][-1]
        self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": "prometheus"})
        targets = panel["targets"]
        self.assertEqual(
            [(target["refId"], target["legendFormat"]) for target in targets],
            [("A", "build p95"), ("B", "build turns"), ("C", "other p95"), ("D", "other turns")],
        )
        queries = {}
        for target in targets:
            with self.subTest(target=target["refId"]):
                self.assertIs(target["instant"], True)
                self.assertEqual(target["datasource"], panel["datasource"])
                queries[target["legendFormat"]] = target["expr"]

        worker = (
            f'{WORKER_QUEUE_JOBS_METRIC}{{job="{WORKER_JOB_NAME}",queue="{DENSE_QUEUE}",'
            f'status="{WORKER_DOING_STATUS}"}}'
        )
        build_hour = f"max(last_over_time((max_over_time({worker}[1h]))[1h:1h] offset -59m))"
        series = TURN_SLO_MEASURES[0].series
        users = f'{{job="{API_METRICS_JOB_NAME}",source="user"}}'
        slot_count = f"sum(increase({series}_count{users}[5m]))"
        slot_buckets = f"sum by (le) (increase({series}_bucket{users}[5m]))"
        for side, operator in (("build", "and"), ("other", "unless")):
            with self.subTest(side=side):
                classification = f"{operator} on() ({build_hour} > 0)"
                turns = f"sum_over_time(({slot_count} {classification})[$__range:5m])"
                buckets = f"sum_over_time(({slot_buckets} {classification})[$__range:5m])"
                self.assertEqual(queries[f"{side} turns"], f"{turns} or vector(0)")
                self.assertEqual(
                    queries[f"{side} p95"],
                    f"histogram_quantile(0.95, sum by (le) ({buckets})) and on() ({turns} > 0)",
                )

    def test_m21_displays_whole_turns_and_p95_seconds_with_readable_names(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        heartbeat, panel = board["panels"][-2:]
        self.assertEqual(heartbeat["id"], 20)
        self.assertEqual(panel["type"], "stat")
        self.assertEqual(panel["gridPos"], {"h": 5, "w": 24, "x": 0, "y": 127})
        self.assertEqual(panel["options"], heartbeat["options"])
        self.assertEqual(panel["fieldConfig"]["defaults"], {"unit": "none", "decimals": 0})
        self.assertEqual(column_overrides(panel), {
            "build p95": {"unit": "s", "decimals": 2},
            "other p95": {"unit": "s", "decimals": 2},
        })
        names = [target["legendFormat"] for target in panel["targets"]]
        position = panel["gridPos"]
        tiles = stat_tiles(position["w"], position["h"], len(names))
        room = title_room(tiles["width"], tiles["height"])
        for name in names:
            with self.subTest(name=name):
                self.assertLessEqual(len(name) * TITLE_CHAR_WIDTH_BOUND, room)
        self.assertIn("M21", panel["description"])
        self.assertIn("docs/runbooks/observability.md §3", panel["description"])

    def test_rows_panels_read_only_recorded_counts_and_ids(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = [
            panel for panel in board["panels"]
            if panel["datasource"]["uid"] == "gideon-rows"
            and panel["title"] not in {"Upload deadline hits", "Matter documents, and pages read without layout"}
        ]
        self.assertEqual(len(panels), 10)
        exact_sources = {
            "Risk states": {"build_reports", "index_generations", "newest"},
            "Near-duplicate clusters": {
                "index_generations", "dupe_clusters", "generations", "clustered", "cluster_sizes", "measures",
            },
        }
        for panel in panels:
            with self.subTest(panel=panel["title"]):
                self.assertEqual(panel["type"], "table")
                self.assertEqual(panel["datasource"], {"type": "postgres", "uid": "gideon-rows"})
                self.assertEqual(len(panel["targets"]), 1)
                target = panel["targets"][0]
                self.assertEqual(target["datasource"], panel["datasource"])
                self.assertEqual(target["format"], "table")
                sql = target["rawSql"]
                sources = set(re.findall(r"\b(?:FROM|JOIN)\s+(?!LATERAL\b)(\w+)", sql, re.IGNORECASE))
                if panel["title"] in exact_sources:
                    self.assertEqual(sources, exact_sources[panel["title"]])
                else:
                    self.assertTrue(sources & {"build_reports", "index_generations"})
                    self.assertTrue(sources <= {"build_reports", "index_generations", "newest"})
                self.assertNotRegex(sql, r"(?i)\b(?:text|caption|cites|slice|content)\b")
                self.assertNotIn("AT TIME ZONE", sql.upper())

    def test_embed_series_use_only_the_embedding_server_and_describe_empty_hosts(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        embed_panels = []
        for panel in board["panels"]:
            for target in panel["targets"]:
                expr = target.get("expr", "")
                self.assertNotIn("vllm:num_requests_running", expr)
                self.assertNotIn("vllm:kv_cache_usage_perc", expr)
                if "vllm:" not in expr:
                    continue
                with self.subTest(panel=panel["title"], target=target["refId"]):
                    self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": "prometheus"})
                    self.assertEqual(target["datasource"], panel["datasource"])
                    series = re.findall(r"vllm:[a-z0-9_]+(?:\{[^}]*\})?", expr)
                    self.assertTrue(series)
                    self.assertTrue(all(name.endswith('{job="embed"}') for name in series))
            if any("vllm:" in target.get("expr", "") for target in panel["targets"]):
                embed_panels.append(panel)
                description = panel["description"]
                self.assertIn("empty", description)
                self.assertIn("no-GPU host", description)
                self.assertIn("no embedding server runs", description)
        self.assertEqual(len(embed_panels), 4)

    def test_chart_gauges_keep_step_maxima_and_rates_use_the_panel_window(self) -> None:
        """Prometheus charts cover each step with gauge maxima and adaptive rate windows."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        selector = r'[a-zA-Z_:][a-zA-Z0-9_:]*\{[^}]*\}'
        for panel in board["panels"]:
            if panel["type"] not in ("timeseries", "state-timeline"):
                continue
            if panel["datasource"] != {"type": "prometheus", "uid": "prometheus"}:
                continue
            for target in panel["targets"]:
                with self.subTest(panel=panel["title"], target=target["refId"]):
                    expr = target["expr"]
                    self.assertNotRegex(expr, r'\[\s*\d')
                    rate_windows = re.findall(rf'\brate\(\s*{selector}\[([^\]]+)\]', expr)
                    self.assertEqual(rate_windows, ["$__rate_interval"] * len(re.findall(r'\brate\(', expr)))
                    if re.search(r'\b(?:rate|increase|histogram_quantile)\(', expr):
                        continue
                    selectors = re.findall(selector, expr)
                    self.assertTrue(selectors)
                    self.assertEqual(
                        re.findall(rf'max_over_time\(({selector})\[\$__interval\]\)', expr),
                        selectors,
                    )

    def test_embed_row_pairs_waiting_and_mean_inference_with_token_throughput(self) -> None:
        """The embed row uses two equal cards and identifies its fractional inference mean."""

        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        waiting = next(panel for panel in board["panels"] if panel["id"] == 9)
        self.assertEqual(waiting["title"], "Embedding requests waiting and in inference")
        self.assertEqual(
            [(target["refId"], target["expr"], target["legendFormat"]) for target in waiting["targets"]],
            [
                ("A", 'max_over_time(vllm:num_requests_waiting{job="embed"}[$__interval])', "{{model_name}} waiting"),
                ("B", (
                    'sum by (model_name) (rate(vllm:request_inference_time_seconds_sum{job="embed"}[$__rate_interval]))'
                ), "{{model_name}} in inference"),
            ],
        )
        self.assertEqual(waiting["fieldConfig"]["defaults"]["decimals"], 0)
        self.assertIn({
            "matcher": {"id": "byFrameRefID", "options": "B"},
            "properties": [{"id": "decimals", "value": 1}],
        }, waiting["fieldConfig"]["overrides"])
        tokens = next(panel for panel in board["panels"] if panel["title"] == "Tokens embedded per second")
        self.assertEqual(waiting["gridPos"], {"h": 7, "w": 12, "x": 0, "y": 78})
        self.assertEqual(tokens["gridPos"], {"h": 7, "w": 12, "x": 12, "y": 78})
        for panel in board["panels"]:
            with self.subTest(panel=panel["title"]):
                self.assertNotRegex(panel["description"].lower(), r'five-minute|five minutes')

    def test_progress_rate_divides_recorded_tokens_by_nonzero_seconds(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panel = next(panel for panel in board["panels"] if panel["title"] == "Embedding progress")
        sql = panel["targets"][0]["rawSql"]
        self.assertEqual(
            outer_select_columns(sql),
            ["collection", "lockfile", "space", "scope", "written", "present", "copied", "embedded", "tokens", "requests", "seconds", "indexed", "tokens_per_second"],
        )
        for key in ("scope", "present", "copied", "embedded", "tokens", "requests", "seconds", "indexed"):
            self.assertIn(f"(counts->>'dense_{key}')::bigint AS {key}", sql)
        self.assertIn(
            "(counts->>'dense_copied')::bigint + (counts->>'dense_embedded')::bigint AS written",
            sql,
        )
        self.assertIn(
            "(counts->>'dense_tokens')::numeric / NULLIF((counts->>'dense_seconds')::numeric, 0) AS tokens_per_second",
            sql,
        )
        self.assertNotIn("COALESCE", sql.upper())

    def test_store_node_series_are_aggregated_and_heap_limit_is_dashed(self) -> None:
        board = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        panels = {panel["title"]: panel for panel in board["panels"]}
        node_series = []
        for title in ("Store memory", "Store work in flight", "Lexical indexing throttled"):
            for target in panels[title]["targets"]:
                if "opensearch_" in target["expr"]:
                    node_series.append(target)
                    with self.subTest(panel=title, target=target["refId"]):
                        self.assertRegex(
                            target["expr"],
                            r'^max\(max_over_time\(opensearch_[a-z_]+\{[^}]*\}\[\$__interval\]\)\)$',
                        )
                        self.assertNotIn("{{node}}", target["legendFormat"])
        self.assertEqual(len(node_series), 4)
        self.assertEqual(
            sum("opensearch_" in target["expr"] for target in panels["Store work in flight"]["targets"]),
            1,
        )
        memory = panels["Store memory"]
        limit = next(target for target in memory["targets"] if "heap_max_bytes" in target["expr"])
        self.assertTrue(limit["legendFormat"].endswith(" limit"))
        override = memory["fieldConfig"]["overrides"][0]
        self.assertEqual(override["matcher"], {"id": "byRegexp", "options": "/ limit$/"})
        self.assertRegex(limit["legendFormat"], override["matcher"]["options"][1:-1])
        self.assertEqual(
            override["properties"],
            [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}}],
        )


class RetentionBoard(unittest.TestCase):
    """The Retention board reads the sweep's audit rows and current unit state."""

    def setUp(self) -> None:
        self.template = (ROOT / "compose" / RETENTION_TEMPLATE).read_text(encoding="utf-8")
        self.board = json.loads(self.template)
        self.panels = {panel["title"]: panel for panel in self.board["panels"]}

    def _run_ctes(self) -> dict[str, str]:
        sql = self.panels["Last ten sweeps"]["targets"][0]["rawSql"]
        return dict(re.findall(r"(?ms)^(?:WITH )?(\w+) AS \(\n(.*?)^\),?$", sql))

    def test_board_renders_verbatim_on_every_host_kind(self) -> None:
        self.assertIsInstance(GrafanaRetentionArtifact, VerbatimArtifact)
        self.assertEqual(GrafanaRetentionArtifact.owners, ("grafana",))
        for site_path, no_gpu, build_box in OVERVIEW_HOST_KINDS:
            with self.subTest(site=site_path.name, no_gpu=no_gpu, build_box=build_box):
                site_inputs = test_render.inputs(site_path, no_gpu=no_gpu, build_box=build_box)
                rendered = render_all(site_inputs).by_path[GrafanaRetentionArtifact.relative_path]
                self.assertEqual(rendered.content, self.template)
        self.assertEqual(self.board["uid"], "gideon-retention")
        self.assertEqual(self.board["title"], "GIDEON Retention")
        self.assertEqual(self.board["tags"], ["GIDEON", "retention"])
        self.assertEqual(self.board["time"], {"from": "now-30d", "to": "now"})
        self.assertEqual(self.board["refresh"], "5m")
        self.assertEqual(self.board["schemaVersion"], 41)

    def test_grid_tiles_in_screen_order_without_gaps_or_overlap(self) -> None:
        panels = self.board["panels"]
        self.assertEqual([(p["title"], p["type"], p["gridPos"]["w"]) for p in panels], [
            ("Newest sweep age", "stat", 8),
            ("Sweep unit", "stat", 8),
            ("Oldest chat", "stat", 8),
            ("Chats by idle age", "table", 12),
            ("Oldest chat against the limit", "timeseries", 12),
            ("Chats past the limit, and swept", "timeseries", 24),
            ("Last ten sweeps", "table", 24),
            ("Kept turns copied", "table", 24),
            ("Kept turns dropped", "table", 24),
        ])
        bottom = 0
        for y, row in groupby(panels, key=lambda panel: panel["gridPos"]["y"]):
            self.assertEqual(y, bottom)
            right = 0
            heights = set()
            for panel in row:
                grid = panel["gridPos"]
                self.assertEqual(grid["x"], right)
                self.assertGreater(grid["h"], 0)
                if panel["type"] == "stat":
                    self.assertEqual(grid["h"], 5)
                heights.add(grid["h"])
                right += grid["w"]
            self.assertEqual(right, GRID_COLUMNS)
            height, = heights
            bottom += height

    def test_sql_reads_only_the_sweeps_recorded_kinds_and_detail_fields(self) -> None:
        sweep = test_retention_sweep.SweepCase()
        sweep.setUp()
        self.addCleanup(sweep.doCleanups)
        sweep.front.add_chat("fixture-board-chat", sweep.boundary - 1, file_ids=(test_retention_sweep.UPLOAD,))
        sweep.front.add_feedback("fixture-linked-rating", int(test_retention_sweep.NOW), chat_id="fixture-board-chat")
        sweep.front.add_feedback("fixture-old-rating", sweep.boundary - 1)
        sweep.assert_success()
        details = {
            row["kind"]: row["detail"]
            for batch in test_retention_sweep.audit_batches(sweep.host) for row in batch
        }
        file, = details["chat_swept"]["files"]
        self.assertTrue(details["chat_swept"]["feedback"])
        run_ctes = self._run_ctes()
        self.assertLessEqual(set(re.findall(r"\bitem->>'([^']+)'", run_ctes["file_outcomes"])), set(file))

        sql_panels = {
            "Newest sweep age": ("retention_sweep", ["age_seconds"]),
            "Oldest chat": ("retention_sweep", ["oldest_idle_s"]),
            "Chats by idle age": ("retention_sweep", ["idle_age", "chats", "would_delete", "policy"]),
            "Oldest chat against the limit": ("retention_sweep", ["time", "oldest_days", "limit_days"]),
            "Chats past the limit, and swept": ("retention_sweep", ["time", "candidates", "swept"]),
            "Last ten sweeps": ("retention_sweep", [
                "time", "listing", "interval", "chats_read", "candidates", "swept", "unrecorded",
                "files_deleted", "files_gone", "files_kept", "files_failed", "feedback_swept",
            ]),
            "Kept turns copied": ("kept_turns_capture", [
                "time", "outcome", "read", "new", "changed", "unchanged", "stale", "unreadable", "uncopied",
            ]),
            "Kept turns dropped": ("kept_turns_exits", [
                "time", "outcome", "interval", "expired", "withdrawn", "marked", "dropped", "kept",
            ]),
        }
        self.assertEqual(
            {title for title, panel in self.panels.items() if any("rawSql" in target for target in panel["targets"])},
            set(sql_panels),
        )
        all_kinds = set()
        detail_pattern = r"\bdetail->>?'([^']+)'"
        for title, (kind, columns) in sql_panels.items():
            with self.subTest(panel=title):
                panel = self.panels[title]
                self.assertEqual(panel["datasource"]["uid"], "gideon-rows")
                target, = panel["targets"]
                sql = target["rawSql"]
                for predicate in re.findall(r"(?i)\bkind\s*(?:=\s*'[^']+'|IN\s*\([^)]+\))", sql):
                    all_kinds.update(re.findall(r"'([^']+)'", predicate))
                sources = [(kind, sql)]
                if title == "Last ten sweeps":
                    sources = [
                        (kind, run_ctes["listings"]),
                        ("chat_swept", run_ctes["file_outcomes"]),
                        ("chat_swept", run_ctes["chat_feedback"]),
                    ]
                checked_keys = set()
                for kind, source in sources:
                    keys = set(re.findall(detail_pattern, source))
                    self.assertLessEqual(keys, set(details[kind]))
                    checked_keys.update(keys)
                self.assertEqual(checked_keys, set(re.findall(detail_pattern, sql)))
                self.assertNotRegex(sql, r'(?i)\b(?:FROM|JOIN)\s+(?:ONLY\s+)?(?:"?\w+"?\s*\.\s*)?"?kept_turns\b')
                self.assertEqual(outer_select_columns(sql), columns)
                self.assertNotRegex(_outer_select_clause(sql), r"(?i)\b(?:id|\w+_id)\b")
        self.assertEqual(all_kinds, set(details))

    def test_swept_chart_counts_recorded_rows_per_listing(self) -> None:
        panel = self.panels["Chats past the limit, and swept"]
        target, = panel["targets"]
        self.assertEqual(target["format"], "time_series")
        sql = " ".join(target["rawSql"].split())
        self.assertIn("SELECT run_id, count(*) AS swept FROM audit_log WHERE kind = 'chat_swept' GROUP BY run_id", sql)
        self.assertIn("(entry.detail->>'candidates')::bigint AS candidates, COALESCE(chat_counts.swept, 0) AS swept", sql)
        self.assertTrue(sql.endswith(
            "FROM audit_log AS entry LEFT JOIN chat_counts USING (run_id) WHERE entry.kind = 'retention_sweep' ORDER BY time"
        ))

    def test_runs_start_from_the_ten_newest_headers_and_preserve_missing_figures(self) -> None:
        ctes = self._run_ctes()
        runs = " ".join(ctes["runs"].split())
        self.assertIn("SELECT run_id, min(at) AS started_at FROM audit_log", runs)
        self.assertTrue(runs.endswith("GROUP BY run_id ORDER BY started_at DESC, run_id DESC LIMIT 10"))
        self.assertIn("kind IN ('kept_turns_capture', 'kept_turns_exits', 'retention_sweep')", runs)
        self.assertIn("SELECT DISTINCT ON (entry.run_id) entry.run_id, 'chats listed' AS listing", ctes["listings"])
        self.assertIn("WHERE entry.kind = 'retention_sweep'", ctes["listings"])

        sql = self.panels["Last ten sweeps"]["targets"][0]["rawSql"]
        projection = _outer_select_clause(sql)
        self.assertEqual(projection.count("COALESCE("), 1)
        self.assertIn("COALESCE(listings.listing, 'no listing recorded') AS listing", projection)
        self.assertIn("listings.candidates - listings.swept AS unrecorded", projection)
        self.assertTrue(sql.endswith("FROM runs LEFT JOIN listings USING (run_id) ORDER BY time DESC, runs.run_id DESC"))
        for count in (
            "chat_counts.swept", "file_counts.deleted", "file_counts.gone", "file_counts.kept",
            "file_counts.failed", "chat_feedback.swept", "other_feedback.swept",
        ):
            with self.subTest(count=count):
                self.assertIn(f"COALESCE({count}, 0)", ctes["listings"])

    def test_run_totals_aggregate_each_source_before_joining(self) -> None:
        ctes = self._run_ctes()
        self.assertIn("WHERE entry.kind = 'chat_swept'", ctes["swept_chats"])
        self.assertIn("count(*) AS swept FROM swept_chats GROUP BY run_id", ctes["chat_counts"])
        self.assertIn("WHERE entry.kind = 'feedback_swept' GROUP BY entry.run_id", ctes["other_feedback"])
        self.assertIn("count(feedback.item) AS swept", ctes["chat_feedback"])
        self.assertIn("GROUP BY chat.run_id", ctes["chat_feedback"])
        self.assertIn(
            "COALESCE(chat_feedback.swept, 0) + COALESCE(other_feedback.swept, 0) AS feedback_swept", ctes["listings"]
        )
        for cte in ("chat_counts", "file_counts", "chat_feedback", "other_feedback"):
            self.assertIn(f"LEFT JOIN {cte} USING (run_id)", ctes["listings"])

    def test_files_are_distinct_and_both_array_arguments_are_guarded(self) -> None:
        ctes = self._run_ctes()
        files = ctes["file_outcomes"]
        self.assertIn("count(DISTINCT (chat.run_id, chat.user_id, file.item->>'id', file.item->>'outcome'))", files)
        self.assertIn("GROUP BY chat.run_id, outcome", files)
        self.assertIn("FROM file_outcomes GROUP BY run_id", ctes["file_counts"])
        for outcome in ("deleted", "gone", "kept", "failed"):
            self.assertIn(f"FILTER (WHERE outcome = '{outcome}') AS {outcome}", ctes["file_counts"])
        for statement, function, key in (
            (files, "jsonb_array_elements", "files"),
            (ctes["chat_feedback"], "jsonb_array_elements_text", "feedback"),
        ):
            with self.subTest(key=key):
                detail = f"chat.detail->'{key}'"
                self.assertIn(
                    f"{function}( CASE WHEN jsonb_typeof({detail}) = 'array' THEN {detail} ELSE '[]'::jsonb END )",
                    " ".join(statement.split()),
                )

    def test_kept_turn_tables_take_the_newest_ten_rows_without_filling_missing_counts(self) -> None:
        for title, kind in (("Kept turns copied", "kept_turns_capture"), ("Kept turns dropped", "kept_turns_exits")):
            with self.subTest(panel=title):
                sql = self.panels[title]["targets"][0]["rawSql"]
                self.assertTrue(sql.startswith("SELECT at AS time,"))
                self.assertTrue(sql.endswith(f"FROM audit_log WHERE kind = '{kind}' ORDER BY at DESC LIMIT 10"))
                for column in outer_select_columns(sql)[2:]:
                    if column != "interval":
                        self.assertIn(f"(detail->>'{column}')::bigint AS {column}", sql)
                self.assertNotRegex(sql, r"(?i)\b(?:coalesce|case)\b")

    def test_ten_row_tables_fit_at_1280_without_a_pager(self) -> None:
        for title in ("Last ten sweeps", "Kept turns copied", "Kept turns dropped"):
            with self.subTest(panel=title):
                panel = self.panels[title]
                target, = panel["targets"]
                self.assertEqual(target["format"], "table")
                self.assertFalse(panel["options"].get("enablePagination", False))
                self.assertTrue(panel["options"]["showHeader"])
                self.assertGreaterEqual(table_whole_rows(panel), 10)
                columns = outer_select_columns(target["rawSql"])
                modifiers = column_overrides(panel)
                for name in columns:
                    self.assertGreater(modifiers[name]["custom.width"], 0)
                self.assertLessEqual(
                    sum(table_column_widths(panel, columns, viewport=1280).values()),
                    table_inner_width(panel, viewport=1280),
                )

    def test_board_does_not_claim_a_run_completed_or_succeeded(self) -> None:
        self.assertNotRegex(self.template, r"(?i)\b(?:completed|succeeded)\b")

    def test_latest_age_panels_read_the_newest_row(self) -> None:
        sweep_age = self.panels["Newest sweep age"]["targets"][0]["rawSql"]
        self.assertIn("now() - max(at)", sweep_age)
        oldest = self.panels["Oldest chat"]["targets"][0]["rawSql"]
        self.assertRegex(oldest, r"SELECT \(detail->>'oldest_idle_s'\)::bigint AS oldest_idle_s\b")
        self.assertRegex(oldest, r"FROM audit_log WHERE kind = 'retention_sweep' ORDER BY at DESC LIMIT 1$")

    def test_idle_table_uses_the_newest_listing_and_policy_edges(self) -> None:
        panel = self.panels["Chats by idle age"]
        sql = panel["targets"][0]["rawSql"]
        self.assertRegex(sql, r"\bnewest AS \(SELECT detail FROM audit_log WHERE kind = 'retention_sweep' ORDER BY at DESC LIMIT 1\)")
        self.assertIn("FROM newest CROSS JOIN bands WHERE jsonb_typeof(detail->'idle_bands') = 'object'", sql)
        band_rows = re.search(r"\bbands\(band, days\) AS \(VALUES (.+?)\), counts AS", sql)
        assert band_rows is not None
        self.assertEqual(
            [(band, None if days == "NULL" else int(days)) for band, days in
             re.findall(r"\('([^']+)', (\d+|NULL)\)", band_rows.group(1))],
            [*RETENTION_DAYS.items(), ("older", None)],
        )
        self.assertIn("CASE WHEN days IS NULL THEN NULL ELSE sum(chats)", sql)
        self.assertIn("ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING", sql)
        self.assertIn("CASE WHEN band = applied_interval THEN 'in force' END", sql)
        self.assertTrue(sql.endswith("ORDER BY days NULLS LAST"))
        self.assertGreaterEqual(table_whole_rows(panel), len(RETENTION_DAYS) + 1)

    def test_chart_uses_recorded_cutoff_in_whole_days_for_its_dashed_limit(self) -> None:
        panel = self.panels["Oldest chat against the limit"]
        target, = panel["targets"]
        self.assertEqual(target["format"], "time_series")
        day_seconds = test_retention_sweep.DAY_SECONDS
        self.assertIn(f"(detail->>'oldest_idle_s')::double precision / {day_seconds} AS oldest_days", target["rawSql"])
        self.assertIn(
            f"floor((EXTRACT(EPOCH FROM at) - (detail->>'cutoff')::bigint) / {day_seconds})::integer AS limit_days",
            target["rawSql"],
        )
        self.assertEqual(column_overrides(panel)["limit_days"]["custom.lineStyle"]["fill"], "dash")

    def test_only_sweep_unit_uses_status_colours(self) -> None:
        unit = RetentionSweepServiceArtifact.relative_path.rsplit("/", 1)[1]
        for pattern in (UNIT_PATTERN, BUILD_BOX_UNIT_PATTERN):
            self.assertRegex(unit, pattern)
        for title, panel in self.panels.items():
            with self.subTest(panel=title):
                defaults = panel["fieldConfig"]["defaults"]
                if title != "Sweep unit":
                    self.assertNotIn("thresholds", defaults)
                    self.assertNotIn("mappings", defaults)
                    if panel["type"] == "stat":
                        self.assertEqual(panel["options"]["colorMode"], "none")
                    continue
                target, = panel["targets"]
                self.assertEqual(target["expr"], f'node_systemd_unit_state{{name="{unit}",state="failed"}}')
                self.assertTrue(target["instant"])
                self.assertEqual(panel["options"]["colorMode"], "value")
                mapping, = defaults["mappings"]
                self.assertEqual(mapping["type"], "value")
                self.assertEqual(mapping["options"], {
                    "0": {"text": "not failed", "color": "green", "index": 0},
                    "1": {"text": "failed", "color": "red", "index": 1},
                })


class TurnBoards(unittest.TestCase):
    def test_boards_render_verbatim_on_gpu_hosts(self) -> None:
        for path, no_gpu in ((EXAMPLE, False), (SECOND, False), (EXAMPLE, True)):
            site_inputs = test_render.inputs(path, no_gpu=no_gpu)
            rendered = render_all(site_inputs)
            for artifact, tag, title, panels in (
                (GrafanaRetrievalArtifact, "retrieval", "GIDEON Retrieval", [
                    "Retrieval latency", "Retrieval latency through rerank", "Users' turns within bounds",
                    "Rerank seats taken", "Rerank turns waiting", "Rerank queue timeouts", "Turns observed by source",
                ]),
                (GrafanaGenerationArtifact, "generation", "GIDEON Generation", [
                    "Time to first paragraph", "Time to complete answer", "Users' turns within targets",
                    "Answers observed by source",
                ]),
            ):
                with self.subTest(board=tag, site=path.name, no_gpu=no_gpu):
                    if no_gpu:
                        self.assertNotIn(artifact.relative_path, rendered.by_path)
                        continue
                    output = rendered.by_path[artifact.relative_path]
                    self.assertEqual(output.owners, ("grafana",))
                    self.assertEqual(output.content, site_inputs.templates[artifact.template_paths[0]])
                    board = json.loads(output.content)
                    self.assertEqual(board["uid"], f"gideon-{tag}")
                    self.assertEqual(board["title"], title)
                    self.assertEqual(board["tags"], ["GIDEON", tag])
                    self.assertEqual(board["time"], {"from": "now-6h", "to": "now"})
                    self.assertEqual([panel["title"] for panel in board["panels"]], panels)

    def test_queries_select_the_api_job_and_series_the_service_exposes(self) -> None:
        class Gate:
            in_flight = 0
            waiters = 0
            timeouts = 0

        exposition = measures.format_metrics(measures.TurnMeasures(), Gate())
        series = set(re.findall(r"(?m)^(gideon_turn_\w+)[{ ]", exposition))
        job = f'job="{API_METRICS_JOB_NAME}"'
        page_panels = {
            "Retrieval latency", "Retrieval latency through rerank",
            "Users' turns within bounds", "Rerank queue timeouts",
            "Time to first paragraph", "Time to complete answer", "Users' turns within targets",
        }
        site_inputs = inputs()
        for artifact in (GrafanaRetrievalArtifact, GrafanaGenerationArtifact):
            board = json.loads(artifact.emit(site_inputs))
            for panel in board["panels"]:
                with self.subTest(board=board["uid"], panel=panel["title"]):
                    self.assertEqual(panel["datasource"], {"type": "prometheus", "uid": "prometheus"})
                    self.assertEqual(_datasource_uids(panel), {"prometheus"})
                    section = 4 if panel["title"] in page_panels else 3
                    self.assertIn(f"docs/runbooks/observability.md §{section}.", panel["description"])
                    for target in panel["targets"]:
                        selectors = re.findall(r'\b(gideon_turn_\w+)(?:\{([^}]+)\})?', target["expr"])
                        self.assertTrue(selectors, target["expr"])
                        for metric, labels in selectors:
                            self.assertIn(metric, series)
                            self.assertIn(job, labels.split(","))

    def test_latency_charts_show_both_percentiles_by_source(self) -> None:
        site_inputs = inputs()
        retrieval = json.loads(GrafanaRetrievalArtifact.emit(site_inputs))
        generation = json.loads(GrafanaGenerationArtifact.emit(site_inputs))
        bounds = {entry.series: entry.bound_seconds for entry in TURN_SLO_MEASURES}
        panels = {panel["title"]: panel for board in (retrieval, generation) for panel in board["panels"]}
        for title, series in (
            ("Retrieval latency", measures.RETRIEVAL_METRIC),
            ("Retrieval latency through rerank", measures.THROUGH_RERANK_METRIC),
            ("Time to first paragraph", measures.FIRST_PARAGRAPH_METRIC),
            ("Time to complete answer", measures.COMPLETE_METRIC),
        ):
            with self.subTest(panel=title):
                panel = panels[title]
                self.assertEqual(panel["type"], "timeseries")
                defaults = panel["fieldConfig"]["defaults"]
                self.assertEqual(defaults["unit"], "s")
                bound_seconds = bounds[series]
                self.assertEqual(defaults["custom"]["thresholdsStyle"], {"mode": "line"})
                self.assertIn(f"{bound_seconds}-second line", panel["description"])
                self.assertEqual(defaults["custom"]["axisSoftMax"], 1.25 * bound_seconds)
                self.assertEqual(defaults["thresholds"], {
                    "mode": "absolute",
                    "steps": [{"color": "green", "value": None}, {"color": "red", "value": bound_seconds}],
                })
                selector = f'{series}_bucket{{job="{API_METRICS_JOB_NAME}"}}'
                self.assertEqual(
                    [(target["expr"], target["legendFormat"]) for target in panel["targets"]],
                    [
                        (f"histogram_quantile({p}, sum by (le, source) (rate({selector}[$__rate_interval])))",
                         f"{{{{source}}}} p{p * 100:.0f}")
                        for p in (0.5, 0.95)
                    ],
                )

    def test_share_and_timeout_cards_follow_the_page_queries(self) -> None:
        site_inputs = inputs()
        retrieval = json.loads(GrafanaRetrievalArtifact.emit(site_inputs))
        generation = json.loads(GrafanaGenerationArtifact.emit(site_inputs))
        card_measures: list[str] = []
        for board, title in (
            (retrieval, "Users' turns within bounds"),
            (generation, "Users' turns within targets"),
        ):
            with self.subTest(board=board["uid"]):
                share = next(panel for panel in board["panels"] if panel["title"] == title)
                self.assertEqual(share["type"], "stat")
                chart_queries = [
                    target["expr"] for panel in board["panels"] if panel["type"] == "timeseries"
                    for target in panel["targets"]
                ]
                entries = [
                    entry for entry in TURN_SLO_MEASURES
                    if any(f"{entry.series}_bucket{{" in expr for expr in chart_queries)
                ]
                self.assertEqual(
                    [(target["legendFormat"], target["expr"]) for target in share["targets"]],
                    [(entry.name, turn_slo_share_expression(entry)) for entry in entries],
                )
                for target in share["targets"]:
                    self.assertTrue(target["instant"])
                    self.assertFalse(target["range"])
                    card_measures.append(target["legendFormat"])
                defaults = share["fieldConfig"]["defaults"]
                self.assertEqual(defaults["unit"], "percentunit")
                self.assertEqual(defaults["thresholds"]["steps"], [
                    {"color": "red", "value": None}, {"color": "green", "value": TURN_SLO_SHARE},
                ])
                self.assertEqual(share["options"]["colorMode"], "background")
                # No measured user turn, an idle box or turns failing before the
                # measure, leaves no share; it must not read as a red breach.
                self.assertEqual(defaults["mappings"], [{"type": "special", "options": {
                    "match": "null+nan",
                    "result": {"text": "No user latency measurements", "color": "transparent", "index": 0},
                }}])
        self.assertCountEqual(card_measures, [entry.name for entry in TURN_SLO_MEASURES])
        groups = yaml.safe_load(GrafanaRulesArtifact().emit(site_inputs))["groups"]
        timeout_rule = next(rule for group in groups for rule in group["rules"] if rule["uid"] == "gideon-rerank-timeouts")
        timeouts = next(panel for panel in retrieval["panels"] if panel["title"] == "Rerank queue timeouts")
        self.assertEqual([target["expr"] for target in timeouts["targets"]], [timeout_rule["data"][0]["model"]["expr"]])
        timeout_defaults = timeouts["fieldConfig"]["defaults"]
        self.assertEqual(timeout_defaults["thresholds"]["steps"], [{"color": "red", "value": None}])
        self.assertEqual(timeout_defaults["mappings"][0]["options"], {"0": {"text": "0", "color": "green", "index": 0}})
        self.assertEqual(timeouts["options"]["colorMode"], "value")

    def test_rerank_depth_and_observation_counts_use_their_own_series(self) -> None:
        site_inputs = inputs()
        retrieval = json.loads(GrafanaRetrievalArtifact.emit(site_inputs))
        generation = json.loads(GrafanaGenerationArtifact.emit(site_inputs))
        panels = {panel["title"]: panel for board in (retrieval, generation) for panel in board["panels"]}
        job = f'{{job="{API_METRICS_JOB_NAME}"}}'
        for title, series in (
            ("Rerank seats taken", measures.RERANK_IN_FLIGHT_METRIC),
            ("Rerank turns waiting", measures.RERANK_WAITING_METRIC),
        ):
            with self.subTest(panel=title):
                self.assertEqual(
                    [target["expr"] for target in panels[title]["targets"]],
                    [f"max_over_time({series}{job}[$__interval])"],
                )
        for title, series in (
            ("Turns observed by source", measures.TURNS_METRIC),
            ("Answers observed by source", f"{measures.COMPLETE_METRIC}_count"),
        ):
            with self.subTest(panel=title):
                target, = panels[title]["targets"]
                self.assertTrue(target["instant"])
                self.assertEqual(target["legendFormat"], "{{source}}")
                self.assertEqual(target["expr"], f"sum by (source) (increase({series}{job}[$__range]))")


class GpuBoard(unittest.TestCase):
    def test_gpu_board_has_engine_metrics_panels(self) -> None:
        dashboard = json.loads(
            (ROOT / "compose/grafana/dashboards/gpu.json").read_text(encoding="utf-8")
        )
        panels = {panel["title"]: panel for panel in dashboard["panels"]}
        self.assertIn("KV-cache usage", panels)
        self.assertIn("Requests waiting and running", panels)
        self.assertIn("Answer speed", panels)
        self.assertNotIn("Queue depth", panels)
        self.assertEqual(
            panels["KV-cache usage"]["fieldConfig"]["defaults"]["unit"],
            "percentunit",
        )
        self.assertEqual(panels["KV-cache usage"]["fieldConfig"]["defaults"]["min"], 0)
        self.assertEqual(panels["KV-cache usage"]["fieldConfig"]["defaults"]["max"], 1)
        engine_titles = (
            "KV-cache usage",
            "Requests waiting and running",
            "Answer speed",
        )
        speed_expr = (
            "sum by (model_name) "
            f"(increase(vllm:inter_token_latency_seconds_count{{job=\"{ENGINE_JOB_NAME}\"}}[$__range])) / "
            "(sum by (model_name) "
            f"(increase(vllm:inter_token_latency_seconds_sum{{job=\"{ENGINE_JOB_NAME}\"}}[$__range])) > 0)"
        )
        self.assertEqual(
            {
                target["expr"]
                for title in engine_titles
                for target in panels[title]["targets"]
            },
            {
                f'vllm:kv_cache_usage_perc{{job="{ENGINE_JOB_NAME}"}}',
                f'vllm:num_requests_waiting{{job="{ENGINE_JOB_NAME}"}}',
                f'vllm:num_requests_running{{job="{ENGINE_JOB_NAME}"}}',
                speed_expr,
            },
        )
        for title in engine_titles:
            for target in panels[title]["targets"]:
                with self.subTest(title=title, target=target["refId"]):
                    series = re.findall(r"vllm:[a-z_]+(?:\{[^}]*\})?", target["expr"])
                    self.assertTrue(series)
                    self.assertTrue(
                        all(series_name.endswith(f'{{job="{ENGINE_JOB_NAME}"}}') for series_name in series)
                    )
        self.assertEqual(
            [panels[title]["gridPos"] for title in engine_titles],
            [{"h": 8, "w": 8, "x": x, "y": 19} for x in (0, 8, 16)],
        )
        speed = panels["Answer speed"]
        self.assertEqual(speed["type"], "stat")
        self.assertEqual(speed["fieldConfig"]["defaults"]["unit"], "suffix: tokens/s")
        self.assertEqual(speed["fieldConfig"]["defaults"]["decimals"], 1)
        self.assertEqual(speed["options"]["colorMode"], "none")
        self.assertEqual(speed["options"]["graphMode"], "none")
        self.assertEqual(speed["options"]["reduceOptions"]["calcs"], ["lastNotNull"])
        self.assertEqual(speed["targets"][0]["legendFormat"], "{{model_name}}")
        self.assertTrue(speed["targets"][0]["instant"])
        for title in engine_titles:
            with self.subTest(panel=title):
                panel = panels[title]
                self.assertNotIn("id", panel)
                self.assertEqual(panel["datasource"]["uid"], "prometheus")
                for target in panel["targets"]:
                    self.assertEqual(target["datasource"]["uid"], "prometheus")
        for title in engine_titles[:2]:
            self.assertEqual(panels[title]["type"], "timeseries")


    def test_gpu_board_utilization_uses_a_ratio_with_percent_unit(self) -> None:
        dashboard = json.loads(
            (ROOT / "compose/grafana/dashboards/gpu.json").read_text(encoding="utf-8")
        )
        utilization = next(
            panel for panel in dashboard["panels"] if panel["title"] == "GPU utilization"
        )
        defaults = utilization["fieldConfig"]["defaults"]
        self.assertEqual(defaults["unit"], "percentunit")
        # An all-zero ratio would otherwise fall back to a 0-100 raw axis, read as 0-10000 %.
        self.assertEqual((defaults["min"], defaults["max"]), (0, 1))
        rows = dcgm_counter_rows()
        for target in utilization["targets"]:
            with self.subTest(target=target["refId"]):
                field = gpu_aggregated_field(target["expr"])
                self.assertIn("ratio", rows[field][1].lower())

    def test_gpu_board_memory_uses_gibibyte_unit(self) -> None:
        dashboard = json.loads(
            (ROOT / "compose/grafana/dashboards/gpu.json").read_text(encoding="utf-8")
        )
        memory = next(
            panel for panel in dashboard["panels"] if panel["title"] == "GPU memory"
        )
        self.assertEqual(
            {gpu_aggregated_field(target["expr"]) for target in memory["targets"]},
            {"DCGM_FI_DEV_FB_USED_BYTES", "DCGM_FI_DEV_FB_FREE_BYTES"},
        )
        self.assertEqual(memory["fieldConfig"]["defaults"]["unit"], "gbytes")
        self.assertEqual(memory["fieldConfig"]["defaults"]["min"], 0)
        self.assertEqual(
            [target["legendFormat"] for target in memory["targets"]],
            ["GPU {{gpu}} used", "GPU {{gpu}} free"],
        )
        corpus = json.loads(GrafanaCorpusArtifact.emit(inputs()))
        collections = next(panel for panel in corpus["panels"] if panel["title"] == "Collections")
        self.assertEqual(memory["options"]["legend"], collections["options"]["legend"])
        rows = dcgm_counter_rows()
        for target in memory["targets"]:
            with self.subTest(target=target["refId"]):
                field = gpu_aggregated_field(target["expr"])
                self.assertIn("bytes", rows[field][1])
                self.assertEqual(target["expr"], f"max by (gpu) ({field}) / 1073741824")

    def test_gpu_memory_legend_fits_the_phone_cap_and_grid_tiles_in_screen_order(self) -> None:
        """Show every GPU memory series on a phone and keep the dashboard rows aligned."""

        dashboard = json.loads(GrafanaGpuArtifact.emit(inputs()))
        panels = dashboard["panels"]
        by_title = {panel["title"]: panel for panel in panels}
        memory = by_title["GPU memory"]
        utilization = by_title["GPU utilization"]
        result = load_models_lock(ROOT / "models.lock")
        assert result.lock is not None, result.errors
        gpu_count = max(profile.requires.gpu.count for profile in result.lock.profiles)
        entries = len(memory["targets"]) * gpu_count
        cap = LEGEND_BOTTOM_CAP_FRACTION * chart_inner_height(memory)
        self.assertLessEqual((entries + 1) * LEGEND_TABLE_ROW_PITCH, cap)
        self.assertEqual(memory["gridPos"]["y"], 0)
        self.assertEqual(utilization["gridPos"]["y"], 0)
        self.assertEqual(utilization["gridPos"]["h"], memory["gridPos"]["h"])

        next_y = 0
        positions = (panel["gridPos"] for panel in panels)
        for y, row in groupby(positions, key=lambda pos: pos["y"]):
            self.assertEqual(y, next_y)
            next_x = 0
            row_height = 0
            for pos in row:
                self.assertEqual(pos["x"], next_x)
                self.assertGreater(pos["w"], 0)
                self.assertGreater(pos["h"], 0)
                next_x += pos["w"]
                row_height = max(row_height, pos["h"])
            self.assertEqual(next_x, GRID_COLUMNS)
            next_y += row_height

    def test_gpu_board_temperature_limit_is_dashed(self) -> None:
        dashboard = json.loads(
            (ROOT / "compose/grafana/dashboards/gpu.json").read_text(encoding="utf-8")
        )
        temperature = next(
            panel for panel in dashboard["panels"] if panel["title"] == "GPU temperature"
        )
        targets = temperature["targets"]
        self.assertEqual(
            [gpu_aggregated_field(target["expr"]) for target in targets],
            ["DCGM_FI_DEV_GPU_TEMP_CELSIUS", "DCGM_FI_DEV_GPU_MAX_OP_TEMP_CELSIUS"],
        )
        self.assertTrue(targets[1]["legendFormat"].endswith(" limit"))
        overrides = temperature["fieldConfig"]["overrides"]
        self.assertEqual(len(overrides), 1)
        matcher = overrides[0]["matcher"]
        self.assertEqual(matcher["id"], "byRegexp")
        pattern = matcher["options"]
        self.assertTrue(pattern.startswith("/") and pattern.endswith("/"))
        self.assertIsNone(re.search(pattern[1:-1], targets[0]["legendFormat"]))
        self.assertIsNotNone(re.search(pattern[1:-1], targets[1]["legendFormat"]))
        self.assertEqual(
            overrides[0]["properties"],
            [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [10, 10]}}],
        )
        self.assertEqual(dcgm_counter_rows()[gpu_aggregated_field(targets[1]["expr"])][0], "gauge")


    def test_dcgm_fields_read_by_boards_and_rules_are_collected(self) -> None:
        dashboard_paths = (ROOT / "compose/grafana/dashboards").rglob("*.json")
        alert_paths = (ROOT / "compose/grafana/provisioning/alerting").rglob("*.tmpl")
        readers = [
            path.read_text(encoding="utf-8")
            for path in (*dashboard_paths, *alert_paths)
        ]
        referenced = {
            name
            for text in readers
            for name in re.findall(r"DCGM_FI_[A-Z0-9_]+", text)
        }
        rows = dcgm_counter_rows()
        self.assertTrue(referenced)
        self.assertEqual(referenced - rows.keys(), set())
        self.assertEqual(rows["DCGM_FI_SYSTEM_DRIVER_VERSION"][0], "label")
        labels = {
            name
            for text in readers
            for grouping in re.findall(r"\b(?:by|without)\s*\(([^)]*)\)", text)
            for name in re.findall(r"DCGM_FI_[A-Z0-9_]+", grouping)
        }
        for text in readers:
            labels.update(re.findall(r"\{\{\s*(DCGM_FI_[A-Z0-9_]+)\s*\}\}", text))
            labels.update(re.findall(r"\b(DCGM_FI_[A-Z0-9_]+)\s*(?:=~|!~|!=|=)", text))
        series = {
            name
            for text in readers
            for name in re.findall(
                r"\b(?:max|count)\s*(?:by\s*\([^)]*\)\s*)?\(\s*(DCGM_FI_[A-Z0-9_]+)",
                text,
            )
        }
        self.assertTrue(labels)
        self.assertTrue(series)
        self.assertEqual(labels | series, referenced)
        for name in sorted(labels):
            with self.subTest(field=name, role="label"):
                self.assertEqual(rows[name][0], "label")
        for name in sorted(series):
            with self.subTest(field=name, role="series"):
                self.assertNotEqual(rows[name][0], "label")


    def test_gpu_board_is_not_applicable_in_no_gpu_mode(self) -> None:
        self.assertTrue(GrafanaGpuArtifact.applies(inputs()))
        self.assertFalse(GrafanaGpuArtifact.applies(inputs(no_gpu=True)))
        rendered_paths = {
            item.relative_path
            for item in render_all(
                inputs(
                    no_gpu=True,
                    secrets={
                        "ldap_bind_password": "bind",
                        "postgres_openwebui_password": "postgres",
                        "gideon_admin_password": "admin",
                        "searxng_secret_key": "searxng",
                        "qdrant_api_key": "qdrant",
                        "qdrant_read_only_api_key": "qdrant-read-only",
                        EXTRACTION_SECRET_NAME: FIXED_SECRETS[EXTRACTION_SECRET_NAME],
                        REPOSITORY_PASSPHRASE_NAME: FIXED_SECRETS[REPOSITORY_PASSPHRASE_NAME],
                    },
                )
            ).files
        }
        self.assertNotIn(GrafanaGpuArtifact.relative_path, rendered_paths)

    def test_gpu_driver_version_uses_the_exporters_field_label(self) -> None:
        dashboard = json.loads(
            (ROOT / "compose/grafana/dashboards/gpu.json").read_text(encoding="utf-8")
        )
        driver_panel = next(panel for panel in dashboard["panels"] if panel["title"] == "Driver version")
        self.assertIn("DCGM_FI_SYSTEM_DRIVER_VERSION", driver_panel["targets"][0]["expr"])
        self.assertEqual(driver_panel["targets"][0]["legendFormat"], "{{DCGM_FI_SYSTEM_DRIVER_VERSION}}")
        self.assertEqual(driver_panel["options"]["textMode"], "name")


if __name__ == "__main__":
    unittest.main()
