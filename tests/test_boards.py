"""Browser board check rows over a fake page and host."""

from __future__ import annotations

import importlib.metadata
import io
import json
import os
import stat
import subprocess
import sys
import unittest
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

from forms_harness import assert_logs_fix, command_form
from test_grafana import canned_grafana_connection
from test_turns_browser import ProductionSeatHost

from gideon.evaluation.turns import browserseat, chromium, imageframes
from gideon.evaluation.turns.browser import PageError
from gideon.host import grafana, report, site, tls
from gideon.host.render import ARTIFACTS
from gideon.host.render.grafana import GRAFANA_ADMIN_USER
from gideon.host.render.services.caddy import CaddyService
from gideon.host.render.services.grafana import GrafanaService
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.report import Problem
from gideon.host.secrets import secret_path
from gideon.host.steps.browserenv import ACCOUNT, HOME, LAUNCHER, SESSION_RECORD, SHELL
from gideon.host.sysio import PathLike
from tools.boards import cli, inventory, page

ROOT = Path(__file__).resolve().parents[1]
SITE_PATH = Path("/example/site.yaml")
RENDERED_ROOT = Path("/example/rendered")
OUTPUT = Path("/example/output")
PASSWORD = "fictitious-board-password"
SITE_TEXT = (ROOT / "config/site.example.yaml").read_text()
BOARD_PATH = next(
    RENDERED_ROOT / artifact.relative_path
    for artifact in ARTIFACTS
    if PurePosixPath(artifact.relative_path).parent
    == PurePosixPath("grafana/dashboards")
)
DASHBOARD_PATHS = tuple(
    RENDERED_ROOT / artifact.relative_path
    for artifact in ARTIFACTS
    if PurePosixPath(artifact.relative_path).parent
    == PurePosixPath("grafana/dashboards")
)


def board_document(
    uid: str,
    panels: list[tuple[str, str]],
    *,
    rows: Sequence[tuple[str, Sequence[tuple[str, str]]]] = (),
) -> str:
    return json.dumps(
        {
            "uid": uid,
            "title": f"Board {uid}",
            "panels": [
                {
                    "title": title,
                    "type": kind,
                    "gridPos": {"x": 0, "y": index * 8, "w": 12, "h": 8},
                }
                for index, (title, kind) in enumerate(panels)
            ]
            + [
                {
                    "title": row_title,
                    "type": "row",
                    "collapsed": True,
                    "gridPos": {
                        "x": 0,
                        "y": (len(panels) + index) * 9,
                        "w": 24,
                        "h": 1,
                    },
                    "panels": [
                        {
                            "title": title,
                            "type": kind,
                            "gridPos": {
                                "x": 0,
                                "y": (len(panels) + index) * 9 + 1,
                                "w": 12,
                                "h": 8,
                            },
                        }
                        for title, kind in nested
                    ],
                }
                for index, (row_title, nested) in enumerate(rows)
            ],
        }
    )


class FakeHost:
    """Only the file and process seam the board command needs."""

    def __init__(self, document: str, *, password: str = PASSWORD) -> None:
        self.euid = 0
        self.files: dict[str, str] = {
            str(SITE_PATH): SITE_TEXT,
            str(secret_path("grafana_admin_password")): password + "\n",
            str(BOARD_PATH): document,
        }
        self.directories: dict[str, list[str]] = {
            str(chromium.BROWSERS_DIR): ["chromium_headless_shell-example"],
            str(chromium.BROWSERS_DIR / "chromium_headless_shell-example"): [],
        }
        self.commands: list[tuple[str, ...]] = []
        self.chowns: list[str] = []
        self.find_result: subprocess.CompletedProcess[str] | None = None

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
        key = os.fspath(path)
        self.files[key] = text
        parent = str(Path(key).parent)
        self.directories.setdefault(parent, [])
        if Path(key).name not in self.directories[parent]:
            self.directories[parent].append(Path(key).name)

    def exists(self, path: PathLike) -> bool:
        key = os.fspath(path)
        return key in self.files or key in self.directories

    def listdir(self, path: PathLike) -> list[str]:
        key = os.fspath(path)
        if key not in self.directories:
            raise NotADirectoryError(key)
        return list(self.directories[key])

    def mkdir(
        self,
        path: PathLike,
        *,
        mode: int = 0o755,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode, parents, exist_ok
        self.directories.setdefault(os.fspath(path), [])

    def geteuid(self) -> int:
        return self.euid

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = False,
        input: str | None = None,
        cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, input, cwd, env, timeout, passthrough
        self.commands.append(tuple(argv))
        if tuple(argv) == ("getent", "passwd", ACCOUNT):
            return subprocess.CompletedProcess(argv, 0, f"{ACCOUNT}:x:2042:2042::{HOME}:{SHELL}\n", "")
        if argv and argv[0] == "find" and self.find_result is not None:
            return self.find_result
        return subprocess.CompletedProcess(argv, 0, "", "")

    def chown(self, path: PathLike, uid: int, gid: int) -> None:
        del uid, gid
        self.chowns.append(os.fspath(path))

    def chmod(self, path: PathLike, mode: int) -> None:
        del path, mode

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        del missing_ok
        self.files.pop(os.fspath(path), None)

    def lstat(self, path: PathLike) -> os.stat_result:
        if Path(path) == LAUNCHER:
            return os.stat_result((stat.S_IFREG | 0o755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(os.fspath(path))

    def stat(self, path: PathLike) -> os.stat_result:
        raise FileNotFoundError(os.fspath(path))


class FakePage:
    """A selector keyed stand-in for a signed-in board page."""

    def __init__(
        self,
        host: FakeHost,
        panels: list[tuple[str, str, str]],
        *,
        redirect: bool = False,
        certificate: bool = False,
        boards: Mapping[str, list[tuple[str, str, str]]] | None = None,
        fail_navigation: set[str] | None = None,
        sections: Mapping[str, str] | None = None,
        rows: Mapping[str, list[tuple[str, str, str]]] | None = None,
        open_rows: set[str] | None = None,
        unopenable_rows: set[str] | None = None,
        grid_widths: Mapping[str, tuple[int, int]] | None = None,
        document_heights: Mapping[str, int] | None = None,
    ) -> None:
        self.host = host
        self.redirect = redirect
        self.certificate = certificate
        self.boards = boards or {}
        self.fail_navigation = fail_navigation or set()
        self.sections = sections or {}
        self.rows = rows or {}
        self.open_rows = open_rows or set()
        self.unopenable_rows = unopenable_rows or set()
        self.grid_widths = grid_widths or {}
        self.document_heights = document_heights or {}
        self.default_panels = panels
        self.current_url = ""
        self.tooltip = ""
        self.hovered = False
        self.cookies: list[str] = []
        self.events: list[str] = []
        self.goto_paths: list[str] = []
        self.click_selectors: list[str] = []
        self.count_selectors: list[str] = []
        self.resizes: list[tuple[int, int]] = []
        self.screenshot_full_pages: list[bool] = []
        self.sleeps: list[float] = []
        self.closed = False
        self.values: dict[str, str] = {}
        self.present: set[str] = set()
        self.row_buttons: dict[str, str] = {}

        self._install_panels(panels)

    def _install_panels(self, panels: list[tuple[str, str, str]]) -> None:
        self.values.clear()
        self.present.clear()
        self.hovered = False
        self._add_panels(panels)

    def _add_panels(self, panels: list[tuple[str, str, str]]) -> None:
        for title, kind, content in panels:
            section = self.sections.get(
                title, f'section[data-testid="{page.PANEL_SECTION_PREFIX}{title}"]'
            )
            self.present.add(section)
            self.values[f"{section} {page.PANEL_CONTENT_SELECTOR}"] = content
            if kind == "error":
                self.present.add(f"{section} {page.ERROR_SELECTOR}")
                self.values[f"{section} {page.DATA_ERROR_SELECTOR}"] = page.NO_DATA_TEXT
            elif kind == "empty":
                self.values[f"{section} {page.DATA_ERROR_SELECTOR}"] = page.NO_DATA_TEXT
            elif kind == "data_error":
                self.values[f"{section} {page.DATA_ERROR_SELECTOR}"] = content
            elif kind == "loading":
                self.present.add(f"{section} {page.LOADING_SELECTOR}")
            elif kind == "rendered_blank":
                self.present.add(f"{section} {page.PANEL_CONTENT_SELECTOR} *")

    def goto(self, path: str) -> None:
        self.events.append("goto")
        self.goto_paths.append(path)
        if self.certificate:
            raise PageError("certificate error", certificate=True)
        if self.redirect:
            self.current_url = f"{page.LOGIN_PATH}?redirect=1"
            return
        if "/d/" in urlsplit(path).path:
            uid = unquote(urlsplit(path).path.split("/d/", 1)[1])
            if uid in self.fail_navigation:
                raise PageError("navigation failed")
            self._install_panels(self.boards.get(uid, self.default_panels))
            self.row_buttons = {
                f'button[data-testid="{page.ROW_BUTTON_PREFIX}{title}"]': (
                    "Collapse row"
                    if title in self.open_rows
                    else page.ROW_EXPAND_LABEL_PREFIX
                )
                for title in self.rows
            }
            for title in self.open_rows:
                self._add_panels(self.rows[title])
        self.current_url = path

    def set_session_cookie(self, value: str) -> None:
        self.events.append("cookie")
        self.cookies.append(value)
        self.record = self.host.files[str(SESSION_RECORD)]

    def click(self, selector: str) -> None:
        self.click_selectors.append(selector)
        row_selector = selector.removesuffix(
            f'[aria-label^="{page.ROW_EXPAND_LABEL_PREFIX}"]'
        )
        if row_selector in self.row_buttons and row_selector != selector:
            self.events.append("row click")
            self.row_buttons[row_selector] = "Collapse row"
            title = row_selector.removeprefix(
                f'button[data-testid="{page.ROW_BUTTON_PREFIX}'
            ).removesuffix('"]')
            if title not in self.unopenable_rows:
                self._add_panels(self.rows[title])

    def count(self, selector: str) -> int:
        self.count_selectors.append(selector)
        if selector == page.TOOLTIP_SELECTOR:
            return int(self.hovered)
        if selector in self.row_buttons:
            return 1
        for label in (page.ROW_EXPAND_LABEL_PREFIX, "Collapse row"):
            row_selector = selector.removesuffix(f'[aria-label^="{label}"]')
            if row_selector != selector and row_selector in self.row_buttons:
                return int(self.row_buttons[row_selector].startswith(label))
        return int(selector in self.present or selector in self.values)

    def text(self, selector: str) -> str | None:
        if selector == page.TOOLTIP_SELECTOR and self.hovered:
            return self.tooltip
        return self.values.get(selector)

    def scroll_widths(self, selector: str) -> tuple[int, int] | None:
        return self.grid_widths.get(selector)

    def url(self) -> str:
        return self.current_url

    def hover(self, selector: str) -> None:
        assert selector in self.present
        self.events.append("hover")
        self.hovered = True
        self.tooltip = "Fictitious query refused"

    def resize(self, width: int, height: int) -> None:
        assert width > 0 and height > 0
        self.events.append("resize")
        self.resizes.append((width, height))

    def document_height(self) -> int:
        self.events.append("document height")
        uid = unquote(urlsplit(self.current_url).path.split("/d/", 1)[1])
        return self.document_heights.get(uid, self.resizes[-1][1])

    def screenshot(self, path: Path, *, full_page: bool) -> None:
        self.events.append("screenshot")
        self.screenshot_full_pages.append(full_page)
        self.host.write_text(path, "fictitious image")

    def wait_until(self, predicate: object, timeout_seconds: float) -> bool:
        assert timeout_seconds > 0
        assert callable(predicate)
        return bool(predicate())

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.events.append("sleep")
        self.sleeps.append(seconds)


class FakeClient:
    """A Grafana API response or safe failure, with its requests recorded."""

    def __init__(
        self,
        response: grafana.Response,
        *,
        failure: grafana.GrafanaError | None = None,
    ) -> None:
        self.response = response
        self.failure = failure
        self.requests: list[tuple[str, str]] = []

    def request(self, method: str, path: str) -> grafana.Response:
        self.requests.append((method, path))
        if self.failure is not None:
            raise self.failure
        return self.response


class BoardInventory(unittest.TestCase):
    """The viewport accounts for every grid item in the dashboard document."""

    def test_each_dashboard_has_exactly_one_image_policy(self) -> None:
        self.assertTrue(inventory.LISTED_BOARDS.isdisjoint(inventory.WITHHELD_BOARDS))
        rendered = set()
        for artifact in ARTIFACTS:
            if RENDERED_ROOT / artifact.relative_path in DASHBOARD_PATHS:
                document = ROOT / "compose" / artifact.template_paths[0]
                uid = json.loads(document.read_text())["uid"]
                self.assertIn(uid, inventory.LISTED_BOARDS | inventory.WITHHELD_BOARDS)
                rendered.add(uid)
        self.assertTrue(rendered >= inventory.LISTED_BOARDS)

    def test_stacked_grid_rows_include_rows_and_nested_panels(self) -> None:
        document = json.loads(
            board_document(
                "example-board",
                [("First", "stat"), ("Second", "table")],
                rows=[("Host detail", [("Host load", "timeseries")])],
            )
        )
        items = document["panels"] + document["panels"][-1]["panels"]
        board = inventory.parse_board(json.dumps(document))
        self.assertEqual(
            board.stacked_grid_rows, sum(item["gridPos"]["h"] for item in items)
        )
        self.assertEqual(
            board.lowest_grid_row,
            max(item["gridPos"]["y"] + item["gridPos"]["h"] for item in items),
        )
        self.assertNotEqual(board.stacked_grid_rows, board.lowest_grid_row)

    def test_full_width_stack_matches_lowest_grid_row(self) -> None:
        document = json.loads(
            board_document(
                "example-board", [("First", "stat"), ("Second", "timeseries")]
            )
        )
        for panel in document["panels"]:
            panel["gridPos"]["w"] = 24
        board = inventory.parse_board(json.dumps(document))
        self.assertEqual(
            board.stacked_grid_rows,
            sum(panel["gridPos"]["h"] for panel in document["panels"]),
        )
        self.assertEqual(board.stacked_grid_rows, board.lowest_grid_row)


class SessionRecovery(unittest.TestCase):
    def test_failed_close_retains_only_the_private_id_for_recovery(self) -> None:
        host = FakeHost(board_document("example-board", []))
        client = Mock(spec=grafana.Client)
        admin = grafana.Administrator[grafana.Client]("example", PASSWORD, Mock(return_value=client))
        client.request.side_effect = [
            grafana.Response(200, {}, "example-cookie"),
            grafana.Response(200, [{"id": 71, "isActive": True}]),
            grafana.Response(200, {"id": 9}),
            grafana.Response(200),
            grafana.Response(503),
        ]
        with (
            patch.object(host, "write_text", wraps=host.write_text) as write,
            self.assertRaises(grafana.GrafanaError),
            browserseat.board_session(host, admin),
        ):
            write.assert_called_once_with(SESSION_RECORD, "71\n", mode=0o600)
        self.assertEqual(host.files[str(SESSION_RECORD)], "71\n")
        client.request.assert_called_with("GET", "/api/admin/users/9/auth-tokens")

    def test_confirm_revocation_under_lock_before_starting_either_browser(self) -> None:
        for status, listing, allowed in (
            (200, grafana.Response(200, [{"id": 44}]), True),
            (404, grafana.Response(200, []), True),
            (200, grafana.Response(503), False),
            (200, grafana.Response(200, [{"id": 71}]), False),
        ):
            with self.subTest(status=status, listing=listing):
                self.check_recovery(status, listing, allowed)

    def check_recovery(self, status: int, listing: grafana.Response, allowed: bool) -> None:
        host = ProductionSeatHost()
        host.files[str(SESSION_RECORD)] = "71\n"
        host.stats[str(SESSION_RECORD)] = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)
        host.files[str(cli.DEFAULT_SITE_PATH)] = SITE_TEXT
        host.files[str(secret_path("grafana_admin_password"))] = PASSWORD
        api = Mock()
        start = api.sync_playwright.return_value.start
        client = Mock(spec=grafana.Client)
        replies = iter([grafana.Response(200, {"id": 9}), grafana.Response(status), listing])

        def reply(*args: object) -> grafana.Response:
            self.assertIn(str(browserseat.SEAT_LOCK), host.locks)
            start.assert_not_called()
            self.assertEqual(host.files[str(SESSION_RECORD)], "71\n")
            return next(replies)

        client.request.side_effect = reply

        def launch() -> tuple[chromium.PlaywrightPage, Callable[[], None]]:
            return chromium.launch(
                "example.invalid", browsers_dir=chromium.BROWSERS_DIR, browser_home=chromium.BROWSER_HOME,
                request_log=chromium.RequestLog(), page_timeout=chromium.PAGE_TIMEOUT_SECONDS, host=host,
            )

        with (
            patch.dict(sys.modules, {"playwright.sync_api": api}),
            patch.object(grafana, "ingress_client_factory", return_value=Mock(return_value=client)),
        ):
            if allowed:
                browser_page, close = launch()
                try:
                    self.assertNotIn(str(SESSION_RECORD), host.files)
                    start.assert_called_once()
                    driver = start.return_value.chromium.launch
                    self.assertNotIn(PASSWORD, repr(driver.call_args))
                    context = driver.return_value.new_context.return_value
                    browser_page.set_session_cookie("example-token")
                    context.new_page.assert_not_called()
                    cookie = context.add_cookies.call_args.args[0][0]
                    self.assertEqual(cookie["domain"], "example.invalid")
                    self.assertEqual(cookie["path"], page.GRAFANA_SUB_PATH)
                    self.assertNotIn("expires", cookie)
                    self.assertNotIn(PASSWORD, repr(context.mock_calls))
                finally:
                    close()
            else:
                with self.assertRaises(browserseat.SeatFailure):
                    launch()
                self.assertIn(str(SESSION_RECORD), host.files)
                api.sync_playwright.assert_not_called()
        self.assertEqual(client.request.call_args_list[1].args[-1], {"authTokenId": 71})
        client.request.assert_called_with("GET", "/api/admin/users/9/auth-tokens")
        self.assertFalse(host.locks)


class BoardRows(unittest.TestCase):
    def invoke(
        self,
        host: FakeHost,
        browser_page: FakePage,
        *,
        argv: Sequence[str] = ("--out", str(OUTPUT)),
        client_factory: Callable[..., inventory.BoardClient] | None = None,
        playwright_problem: Problem | None = None,
        refusal: grafana.GrafanaError | None = None,
    ) -> tuple[int, str, str]:
        wire = io.BytesIO()
        stdout, stderr = io.TextIOWrapper(wire, encoding="utf-8"), io.StringIO()

        def launch(hostname: str, log: chromium.RequestLog) -> tuple[FakePage, Callable[[], None]]:
            if "--images" in argv:
                log.append("request", "GET", f"https://{hostname}/example", "continue")
                log.append("request", "GET", "https://refused.invalid/private", "abort")
            return browser_page, lambda: setattr(browser_page, "closed", True)

        with (
            patch.object(grafana, "sign_in", side_effect=refusal, return_value=grafana.BrowserSession(71, "example-cookie", 1)),
            patch.object(grafana, "end_session"),
            patch.object(
                chromium, "playwright_problem", return_value=playwright_problem
            ),
            patch("tools.boards.cli.sudo_ids", return_value=(1000, 1000)),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main(
                argv,
                host=host,
                page_factory=launch,
                client_factory=client_factory,
                site_path=SITE_PATH,
                rendered_root=RENDERED_ROOT,
            )
        stdout.flush()
        return code, wire.getvalue().decode(), stderr.getvalue()

    def run_board(
        self,
        expected: list[tuple[str, str]],
        visible: list[tuple[str, str, str]],
        *,
        grid_widths: Mapping[str, tuple[int, int]] | None = None,
    ) -> tuple[int, str, str, FakeHost, FakePage]:
        document = board_document("example-board", expected)
        host = FakeHost(document)
        browser_page = FakePage(host, visible, grid_widths=grid_widths)
        code, stdout, stderr = self.invoke(host, browser_page)
        return code, stdout, stderr, host, browser_page

    def run_named_dashboard(
        self, dashboard: object, *, uid: str = "outside-board"
    ) -> tuple[int, str]:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(grafana.Response(200, {"dashboard": dashboard}))
        code, stdout, _ = self.invoke(
            host,
            FakePage(host, [("Figure", "drawn", "12 points")]),
            argv=[uid, "--out", str(OUTPUT)],
            client_factory=lambda *, credential=None: client,
        )
        return code, stdout

    def test_drawn_and_empty_panels_pass_with_their_rows(self) -> None:
        expected = [("Figure", "timeseries"), ("No results", "timeseries")]
        code, stdout, stderr, host, browser_page = self.run_board(
            expected,
            [
                ("Figure", "drawn", "12 points"),
                ("No results", "empty", page.NO_DATA_TEXT),
            ],
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        signin_row = next(row for row in stdout.splitlines() if row.startswith("signin:"))
        self.assertEqual(signin_row, f"signin: ok — signed in as {GRAFANA_ADMIN_USER}")
        self.assertNotIn("retry", signin_row)
        self.assertEqual(browser_page.cookies, ["example-cookie"])
        self.assertEqual(browser_page.record, "71\n")
        self.assertNotIn(str(SESSION_RECORD), host.files)
        self.assertNotIn(page.LOGIN_PATH, browser_page.goto_paths)
        self.assertIn(f"panel: ok — example-board: {expected[0][0]}: drawn", stdout)
        self.assertIn(f"panel: ok — example-board: {expected[1][0]}: empty", stdout)
        self.assertIn("board: ok", stdout)
        self.assertIn("summary: ok", stdout)
        self.assertIn("record: ok", stdout)
        self.assertTrue(browser_page.closed)
        self.assertEqual(browser_page.events[-1], "screenshot")
        self.assertIn(str(OUTPUT / "requests.log"), host.files)
        self.assertNotIn(
            PASSWORD, stdout + stderr + host.files[str(OUTPUT / "requests.log")]
        )
        self.assertTrue(host.commands)
        self.assertTrue(
            all(PASSWORD not in " ".join(command) for command in host.commands)
        )

    def test_drawn_table_row_carries_its_scroll_and_client_widths(self) -> None:
        selector = f'section[data-testid="{page.PANEL_SECTION_PREFIX}Rows"] {page.TABLE_GRID_SELECTOR}'
        for widths in ((500, 600), (750, 600)):
            with self.subTest(widths=widths):
                code, stdout, stderr, _, _ = self.run_board(
                    [("Rows", "table")], [("Rows", "drawn", "fictitious rows")],
                    grid_widths={selector: widths},
                )
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                self.assertIn(
                    f"panel: ok — example-board: Rows: drawn; scroll {widths[0]}/{widths[1]}",
                    stdout.splitlines(),
                )

    def test_drawn_chart_row_has_no_scroll_figure(self) -> None:
        selector = f'section[data-testid="{page.PANEL_SECTION_PREFIX}Figure"] {page.TABLE_GRID_SELECTOR}'
        code, stdout, stderr, _, _ = self.run_board(
            [("Figure", "timeseries")], [("Figure", "drawn", "fictitious points")],
            grid_widths={selector: (750, 600)},
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("panel: ok — example-board: Figure: drawn", stdout.splitlines())
        self.assertNotIn("scroll", stdout)

    def test_drawn_table_without_a_grid_has_no_scroll_figure(self) -> None:
        code, stdout, stderr, _, _ = self.run_board(
            [("Rows", "table")], [("Rows", "drawn", "fictitious rows")],
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("panel: ok — example-board: Rows: drawn", stdout.splitlines())
        self.assertNotIn("scroll", stdout)

    def test_scroll_read_leaves_request_log_and_record_unchanged(self) -> None:
        selector = f'section[data-testid="{page.PANEL_SECTION_PREFIX}Rows"] {page.TABLE_GRID_SELECTOR}'
        records = []
        for grid_widths in ({}, {selector: (750, 600)}):
            code, stdout, stderr, host, _ = self.run_board(
                [("Rows", "table")], [("Rows", "drawn", "fictitious rows")],
                grid_widths=grid_widths,
            )
            self.assertEqual(code, 0)
            self.assertEqual(stderr, "")
            self.assertNotIn("scroll", host.files[str(OUTPUT / "requests.log")])
            for value in (stdout, stderr, host.files[str(OUTPUT / "requests.log")]):
                self.assertNotIn(PASSWORD, value)
            records.append((
                host.files,
                host.chowns,
                [line for line in stdout.splitlines() if line.startswith(("requests:", "record:"))],
            ))
        self.assertEqual(records[0], records[1])

    def test_errored_panel_fails_and_carries_the_tooltip(self) -> None:
        expected = [("Faulty figure", "timeseries")]
        code, stdout, stderr, host, browser_page = self.run_board(
            expected, [("Faulty figure", "error", page.NO_DATA_TEXT)]
        )
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn(
            "panel: refuse — example-board: Faulty figure: errored; Fictitious query refused",
            stdout,
        )
        self.assertIn("board: refuse", stdout)
        self.assertIn("summary: refuse", stdout)
        self.assertLess(
            browser_page.events.index("screenshot"), browser_page.events.index("hover")
        )
        self.assertIn(str(OUTPUT / "example-board.png"), host.files)

    def test_images_print_an_errored_panels_state_without_its_message(self) -> None:
        uid = sorted(inventory.LISTED_BOARDS)[0]
        host = FakeHost(board_document(uid, [("Faulty figure", "timeseries")]))
        browser_page = FakePage(host, [("Faulty figure", "error", page.NO_DATA_TEXT)])
        code, stdout, _ = self.invoke(host, browser_page, argv=("--images",))
        self.assertEqual(code, 1)
        row = next(line for line in stdout.splitlines() if line.startswith("panel:"))
        self.assertTrue(row.startswith(f"panel: refuse — {uid}: Faulty figure: errored Fix: "), row)
        self.assertNotIn("Fictitious query refused", stdout)

    def test_password_is_absent_from_driver_rows_logs_and_argv(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [("Figure", "drawn", "Fictitious points")])
        code, stdout, stderr = self.invoke(host, browser_page)
        self.assertEqual(code, 0)
        self.assertLess(browser_page.events.index("cookie"), browser_page.events.index("goto"))
        for value in (stdout, stderr, host.files[str(OUTPUT / "requests.log")],
                      repr(host.commands), repr(browser_page.cookies), browser_page.record):
            self.assertNotIn(PASSWORD, value)

    def test_data_error_no_data_is_empty(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Empty figure", "timeseries")],
            [("Empty figure", "empty", page.NO_DATA_TEXT)],
        )
        self.assertEqual(code, 0)
        self.assertIn("Empty figure: empty; No data", stdout)

    def test_table_no_rows_is_empty(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Empty table", "table")],
            [("Empty table", "drawn", page.TABLE_EMPTY_TEXT)],
        )
        self.assertEqual(code, 0)
        self.assertIn("Empty table: empty; No rows", stdout)

    def test_stat_whole_no_data_is_empty(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Empty stat", "stat")],
            [("Empty stat", "drawn", page.STAT_EMPTY_TEXT)],
        )
        self.assertEqual(code, 0)
        self.assertIn("Empty stat: empty; No data", stdout)

    def test_bar_gauge_whole_no_data_is_empty(self) -> None:
        """A bar gauge without a series has Grafana's no-data text."""

        code, stdout, _, _, _ = self.run_board(
            [("Empty bar", "bargauge")],
            [("Empty bar", "drawn", page.STAT_EMPTY_TEXT)],
        )
        self.assertEqual(code, 0)
        self.assertIn("panel: ok — example-board: Empty bar: empty; No data", stdout)

    def test_alert_list_empty_text_is_empty(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Empty alerts", "alertlist")],
            [("Empty alerts", "drawn", page.ALERT_EMPTY_TEXT)],
        )
        self.assertEqual(code, 0)
        self.assertIn("Empty alerts: empty; No alerts matching filters", stdout)

    def test_stat_with_no_data_among_other_text_is_drawn(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Mixed stat", "stat")],
            [("Mixed stat", "drawn", "No data appears in a label, 42 is the value")],
        )
        self.assertEqual(code, 0)
        self.assertIn("Mixed stat: drawn", stdout)

    def test_panel_loading_at_bound_fails(self) -> None:
        code, stdout, _, _, browser_page = self.run_board(
            [("Slow figure", "timeseries")],
            [("Slow figure", "loading", "Loading")],
        )
        self.assertEqual(code, 1)
        self.assertIn("Slow figure: loading", stdout)
        self.assertIn("summary: refuse", stdout)
        self.assertEqual(
            len(browser_page.sleeps),
            page.SETTLE_SECONDS // page.SETTLE_INTERVAL_SECONDS,
        )

    def test_panel_missing_from_page_fails(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Present", "timeseries"), ("Absent", "table")],
            [("Present", "drawn", "12 points")],
        )
        self.assertEqual(code, 1)
        self.assertIn("Absent: missing", stdout)
        self.assertIn("board: refuse", stdout)

    def test_error_marker_wins_over_no_data_body(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Broken", "timeseries")],
            [("Broken", "error", page.NO_DATA_TEXT)],
        )
        self.assertEqual(code, 1)
        self.assertIn("Broken: errored", stdout)
        self.assertNotIn("Broken: empty", stdout)

    def test_data_error_other_than_no_data_is_errored(self) -> None:
        detail = "Data is missing a time field"
        code, stdout, _, _, browser_page = self.run_board(
            [("Wrong shape", "timeseries")],
            [("Wrong shape", "data_error", detail)],
        )
        self.assertEqual(code, 1)
        self.assertIn(f"Wrong shape: errored; {detail}", stdout)
        self.assertNotIn("hover", browser_page.events)

    def test_mounted_panel_without_content_is_loading(self) -> None:
        code, stdout, _, _, _ = self.run_board(
            [("Not started", "timeseries")],
            [("Not started", "drawn", "")],
        )
        self.assertEqual(code, 1)
        self.assertIn("Not started: loading", stdout)

    def run_rendered_blank(self, kind: str) -> tuple[int, str]:
        host = FakeHost(board_document("example-board", [("Blank", kind)]))
        browser_page = FakePage(host, [("Blank", "rendered_blank", "")])
        code, stdout, _ = self.invoke(host, browser_page)
        return code, stdout

    def test_rendered_blank_stat_is_drawn_for_the_screenshot(self) -> None:
        code, stdout = self.run_rendered_blank("stat")
        self.assertEqual(code, 0)
        self.assertIn("Blank: drawn; blank value", stdout)

    def test_rendered_blank_bar_gauge_is_drawn_for_the_screenshot(self) -> None:
        """A mounted bar gauge with a blank value is visible."""

        code, stdout = self.run_rendered_blank("bargauge")
        self.assertEqual(code, 0)
        self.assertIn("panel: ok — example-board: Blank: drawn; blank value", stdout)

    def test_rendered_blank_timeseries_is_still_loading(self) -> None:
        code, stdout = self.run_rendered_blank("timeseries")
        self.assertEqual(code, 1)
        self.assertIn("Blank: loading", stdout)

    def test_collapsed_row_opens_once_before_screenshot(self) -> None:
        """The screenshot and panel rows account for an opened row."""

        host = FakeHost(
            board_document(
                "example-board",
                [("Visible", "stat")],
                rows=[
                    (
                        "Host detail",
                        [("Host load", "timeseries"), ("Host memory", "stat")],
                    )
                ],
            )
        )
        browser_page = FakePage(
            host,
            [("Visible", "drawn", "up")],
            rows={
                "Host detail": [
                    ("Host load", "drawn", "12 points"),
                    ("Host memory", "drawn", "42 percent"),
                ]
            },
        )
        code, stdout, stderr = self.invoke(host, browser_page)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("panel: ok — example-board: Host load: drawn", stdout)
        self.assertIn("panel: ok — example-board: Host memory: drawn", stdout)
        self.assertEqual(browser_page.events.count("row click"), 1)
        self.assertLess(
            browser_page.events.index("row click"),
            browser_page.events.index("screenshot"),
        )
        button = f'button[data-testid="{page.ROW_BUTTON_PREFIX}Host detail"]'
        self.assertEqual(
            browser_page.click_selectors.count(
                f'{button}[aria-label^="{page.ROW_EXPAND_LABEL_PREFIX}"]'
            ),
            1,
        )
        self.assertEqual(browser_page.count(f'{button}[aria-label^="Collapse row"]'), 1)

    def test_already_open_row_is_not_clicked(self) -> None:
        """An open row stays open for its panel reading."""

        host = FakeHost(
            board_document(
                "example-board",
                [],
                rows=[("Host detail", [("Host load", "timeseries")])],
            )
        )
        browser_page = FakePage(
            host,
            [],
            rows={"Host detail": [("Host load", "drawn", "12 points")]},
            open_rows={"Host detail"},
        )
        code, stdout, stderr = self.invoke(host, browser_page)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("panel: ok — example-board: Host load: drawn", stdout)
        self.assertEqual(browser_page.events.count("row click"), 0)
        self.assertEqual(browser_page.click_selectors, [])

    def test_row_that_never_opens_reports_its_panels_missing(self) -> None:
        """A failed row opening names the row on each missing panel."""

        host = FakeHost(
            board_document(
                "example-board",
                [("Visible", "stat")],
                rows=[
                    (
                        "Host detail",
                        [("Host load", "timeseries"), ("Host memory", "stat")],
                    )
                ],
            )
        )
        browser_page = FakePage(
            host,
            [("Visible", "drawn", "up")],
            rows={
                "Host detail": [
                    ("Host load", "drawn", "12 points"),
                    ("Host memory", "drawn", "42 percent"),
                ]
            },
            unopenable_rows={"Host detail"},
        )
        code, stdout, stderr = self.invoke(host, browser_page)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("panel: ok — example-board: Visible: drawn", stdout)
        for title in ("Host load", "Host memory"):
            self.assertIn(
                f"panel: refuse — example-board: {title}: missing; row Host detail did not open",
                stdout,
            )
        self.assertIn("board: refuse", stdout)
        self.assertIn("summary: refuse", stdout)

    def test_screenshot_precedes_tooltip_hover(self) -> None:
        for width in (390, page.VIEWPORT_WIDTH):
            with self.subTest(width=width):
                host = FakeHost(
                    board_document("example-board", [("Broken", "timeseries")])
                )
                browser_page = FakePage(
                    host, [("Broken", "error", page.NO_DATA_TEXT)],
                    document_heights={"example-board": page.VIEWPORT_FLOOR + 100},
                )
                code, _, stderr = self.invoke(
                    host, browser_page,
                    argv=["--out", str(OUTPUT), "--width", str(width)],
                )
                self.assertEqual(code, 1)
                self.assertEqual(stderr, "")
                self.assertLess(
                    browser_page.events.index("screenshot"),
                    browser_page.events.index("hover"),
                )

    def test_unidentified_session_refuses_before_cookie_or_navigation(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [])
        code, stdout, _ = self.invoke(host, browser_page, refusal=grafana.GrafanaError("ambiguous session"))
        self.assertEqual(code, 1)
        self.assertIn("signin: refuse", stdout)
        self.assertFalse(browser_page.events)
        self.assertTrue(browser_page.closed)
        self.assertNotIn(str(SESSION_RECORD), host.files)

    def test_login_redirect_fails_signin_and_revokes_session(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [], redirect=True)
        code, stdout, _ = self.invoke(host, browser_page)
        self.assertEqual(code, 1)
        self.assertIn("signin: refuse", stdout)
        self.assertNotIn("signin: ok", stdout)
        self.assertNotIn("screenshot", browser_page.events)
        self.assertNotIn(str(SESSION_RECORD), host.files)
        self.assertTrue(browser_page.closed)

    def test_certificate_page_error_has_trust_ca_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [], certificate=True)
        code, stdout, stderr = self.invoke(host, browser_page)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn("signin: refuse — the browser does not trust", stdout)
        self.assertIn("Fix: Run with --trust-ca", stdout)
        self.assertNotIn(PASSWORD, stdout)
        self.assertEqual(browser_page.cookies, ["example-cookie"])

    def test_images_refuse_out_and_unlisted_uids_before_launch(self) -> None:
        for words in (("--out", str(OUTPUT)), ("stored-only",), ("../board",),
                      *((uid,) for uid in inventory.WITHHELD_BOARDS)):
            with self.subTest(words=words):
                host = FakeHost(board_document(words[0], [("Figure", "timeseries")]))
                browser_page = FakePage(host, [])
                with patch.object(cli, "sudo_ids") as owner:
                    code, stdout, stderr = self.invoke(host, browser_page, argv=("--images", *words))
                    owner.assert_not_called()
                self.assertNotEqual(code, 0)
                if "--out" in words:
                    self.assertIn("--out", stderr)
                else:
                    self.assertIn("preconditions: refuse", stdout)
                    self.assertTrue(stdout.endswith(" done 0 1\n"))
                self.assertFalse(browser_page.events)
                self.assertFalse(browser_page.closed)

    def test_images_never_fetch_a_missing_listed_board(self) -> None:
        uid = next(iter(inventory.LISTED_BOARDS))
        host = FakeHost(board_document("stored-only", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [])
        factory = Mock()
        code, stdout, _ = self.invoke(host, browser_page, argv=("--images", uid), client_factory=factory)
        self.assertEqual(code, 1)
        self.assertIn(f"board: refuse — {uid}", stdout)
        self.assertTrue(stdout.endswith(" done 0 1\n"))
        factory.assert_not_called()
        self.assertFalse(browser_page.goto_paths)

    def test_images_open_only_rendered_listed_boards_and_frame_after_counts(self) -> None:
        first, second = sorted(inventory.LISTED_BOARDS)[:2]
        panels = [("Figure", "timeseries")]
        host = FakeHost(board_document(first, panels))
        other = next(path for path in DASHBOARD_PATHS if path != BOARD_PATH)
        host.files[str(other)] = board_document(next(iter(inventory.WITHHELD_BOARDS)), panels)
        third = next(path for path in DASHBOARD_PATHS if path not in (BOARD_PATH, other))
        host.files[str(third)] = board_document(second, panels)
        paths: list[Path] = []
        for words in ((), (second,), (second, "--width", "900", first)):
            with self.subTest(words=words):
                browser_page = FakePage(host, [("Figure", "drawn", "example points")])
                paths.clear()

                def capture(path: Path, *, full_page: bool) -> None:
                    paths.append(path)
                    self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                    self.assertEqual(path.parent.stat().st_uid, os.geteuid())
                    path.write_bytes(b"\x89PNG\r\n\x1a\nexample")

                with (
                    patch.object(browser_page, "screenshot", side_effect=capture),
                    patch("tools.boards.cli.restore_ownership") as hand_back,
                    patch.dict(os.environ, {"SUDO_UID": "12345"}),
                ):
                    code, stdout, stderr = self.invoke(host, browser_page, argv=("--images", *words))
                self.assertEqual((code, stderr), (0, ""))
                hand_back.assert_not_called()
                expected = [uid for uid in words if uid in inventory.LISTED_BOARDS] or [first, second]
                self.assertCountEqual([path.stem for path in paths], expected)
                self.assertEqual(len(browser_page.goto_paths), len(expected))
                self.assertFalse(paths[0].parent.exists())
                self.assertFalse(host.chowns)
                self.assertNotIn("requests.log", stdout)
                self.assertNotIn("record:", stdout)
                self.assertNotIn(str(paths[0].parent), stdout)
                self.assertNotIn("requests.log", repr(host.files))
                row = next(line for line in stdout.splitlines() if line.startswith("requests:"))
                self.assertEqual(row, "requests: ok — 1 kept; 1 refused")
                self.assertNotIn("refused.invalid", stdout)
                self.assertIn(f"{row}\nGIDEON-IMAGE begin ", stdout)
                self.assertTrue(stdout.endswith(f" done {len(expected)} 0\n"))

    def test_images_count_an_unreadable_dashboard_file_as_a_failing_board(self) -> None:
        uid = sorted(inventory.LISTED_BOARDS)[0]
        host = FakeHost(board_document(uid, [("Figure", "timeseries")]))
        broken = next(path for path in DASHBOARD_PATHS if path != BOARD_PATH)
        host.files[str(broken)] = "{not json"
        browser_page = FakePage(host, [("Figure", "drawn", "example points")])
        code, stdout, _ = self.invoke(host, browser_page, argv=("--images",))
        self.assertEqual(code, 1)
        self.assertIn(f"board: refuse — {broken.name}: ", stdout)
        self.assertIn(f"panel: ok — {uid}: Figure: drawn", stdout)
        summary = next(line for line in stdout.splitlines() if line.startswith("summary:"))
        self.assertTrue(summary.startswith("summary: refuse — 1/2 boards opened"), summary)

    def test_images_remove_private_output_when_framing_fails(self) -> None:
        uid = next(iter(inventory.LISTED_BOARDS))
        host = FakeHost(board_document(uid, [("Figure", "timeseries")]))
        browser_page = FakePage(host, [("Figure", "drawn", "example points")])
        with patch.object(imageframes, "write_images", wraps=imageframes.write_images) as writer:
            code, stdout, _ = self.invoke(host, browser_page, argv=("--images",))
        self.assertEqual(code, 1)
        self.assertIn("images: refuse", stdout)
        self.assertTrue(stdout.endswith(" done 0 1\n"))
        self.assertFalse(writer.call_args_list[0].args[0][0].parent.exists())

    def test_no_out_refuses_on_stderr_with_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        code, stdout, stderr = self.invoke(host, FakePage(host, []), argv=[])
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("--out is required", stderr)
        self.assertIn("Fix: ", stderr)

    def test_nonempty_out_refuses_on_stderr_with_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        host.directories[str(OUTPUT)] = ["prior-file"]
        code, stdout, stderr = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("exists and is not empty", stderr)
        self.assertIn("Fix: ", stderr)

    def test_nonroot_precondition_refuses_with_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        host.euid = 1000
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse — root is required", stdout)
        self.assertIn("Fix: Run sudo", stdout)

    def test_nonpositive_width_refuses_before_any_row(self) -> None:
        """Invalid widths refuse before root checks or browser activity."""

        for width in (0, -1):
            with self.subTest(width=width):
                host = FakeHost(board_document("example-board", [("Figure", "stat")]))
                host.euid = 1000
                browser_page = FakePage(host, [])
                code, stdout, stderr = self.invoke(
                    host, browser_page,
                    argv=["--out", str(OUTPUT), "--width", str(width)],
                )
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("--width must be positive", stderr)
                self.assertIn(
                    "Fix: Pass --width with a positive pixel count, then retry.", stderr
                )
                self.assertEqual(browser_page.events, [])
                self.assertFalse(host.exists(OUTPUT))

    def test_noninteger_width_is_usage_error(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "stat")]))
        browser_page = FakePage(host, [])
        code, stdout, stderr = self.invoke(
            host, browser_page, argv=["--out", str(OUTPUT), "--width", "abc"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("--width", stderr)
        self.assertIn("invalid int value", stderr)
        self.assertEqual(browser_page.events, [])
        self.assertFalse(host.exists(OUTPUT))

    def test_bad_site_precondition_refuses_with_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        host.files[str(SITE_PATH)] = "{}"
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse", stdout)
        self.assertIn("Fix: Correct /etc/gideon/site.yaml", stdout)

    def test_missing_playwright_precondition_refuses_with_fix(self) -> None:
        def unavailable(_: str) -> str:
            raise importlib.metadata.PackageNotFoundError("playwright")

        problem = chromium.playwright_problem(unavailable)
        self.assertIsNotNone(problem)
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        code, stdout, _ = self.invoke(
            host, FakePage(host, []), playwright_problem=problem
        )
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse — Playwright is not installed", stdout)
        self.assertIn("Fix: ", stdout)

    def test_wrong_playwright_version_precondition_refuses_with_fix(self) -> None:
        problem = chromium.playwright_problem(lambda _: "1000.0.0")
        self.assertIsNotNone(problem)
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        code, stdout, _ = self.invoke(
            host, FakePage(host, []), playwright_problem=problem
        )
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse — Playwright 1000.0.0", stdout)
        self.assertIn("Fix: ", stdout)

    def test_missing_headless_shell_precondition_refuses_with_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        host.directories.pop(str(chromium.BROWSERS_DIR))
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn(
            "preconditions: refuse — Playwright Chromium headless shell", stdout
        )
        self.assertIn("host provision --only browser-env", stdout)

    def test_unreadable_secret_precondition_refuses_with_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        host.files.pop(str(secret_path("grafana_admin_password")))
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn("preconditions: refuse — Secret file is missing", stdout)
        self.assertIn("Fix: ", stdout)

    def test_empty_secret_precondition_refuses_without_exposing_password(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        path = secret_path("grafana_admin_password")
        host.files[str(path)] = "\t\n"
        code, stdout, stderr = self.invoke(host, FakePage(host, []))

        self.assertEqual((code, stderr), (1, ""))
        self.assertIn(f"preconditions: refuse — Secret file is empty: {path}.", stdout)
        self.assertIn(f"Rewrite {path} in place from the office password manager, then retry.", stdout)
        self.assertNotIn("\t", stdout)
        self.assertEqual(len(stdout.splitlines()), 1)

    def test_no_provisioned_board_without_uid_refuses_with_fix(self) -> None:
        for installed, prefix in ((False, "sudo python3 -m gideon"), (True, "gideon")):
            with self.subTest(installed=installed), patch.object(report, "_installed_form", installed):
                host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
                host.files.pop(str(BOARD_PATH))
                code, stdout, stderr = self.invoke(host, FakePage(host, []))
                self.assertEqual((code, stderr), (1, ""))
                self.assertEqual(
                    stdout,
                    f"preconditions: refuse — no provisioned boards are rendered Fix: Run {prefix} apply, then retry.\n",
                )

    def test_navigation_failure_continues_to_next_board(self) -> None:
        first_uid, second_uid = "first-board", "second-board"
        host = FakeHost(board_document(first_uid, [("First", "timeseries")]))
        host.files[str(DASHBOARD_PATHS[1])] = board_document(
            second_uid, [("Second", "timeseries")]
        )
        browser_page = FakePage(
            host,
            [],
            boards={second_uid: [("Second", "drawn", "12 points")]},
            fail_navigation={first_uid},
        )
        code, stdout, stderr = self.invoke(host, browser_page)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "")
        self.assertIn(
            f"board: refuse — {first_uid}: Grafana board could not be read", stdout
        )
        self.assertIn(f"panel: ok — {second_uid}: Second: drawn", stdout)
        self.assertIn(f"board: ok — {second_uid}", stdout)
        self.assertLess(
            stdout.index(f"board: refuse — {first_uid}"),
            stdout.index(f"board: ok — {second_uid}"),
        )
        self.assertNotIn(PASSWORD, stdout)

    def test_registry_inventory_uses_only_present_dashboard_artifacts(self) -> None:
        host = FakeHost(board_document("seed", [("Figure", "timeseries")]))
        expected_uids: set[str] = set()
        for index, path in enumerate(DASHBOARD_PATHS):
            uid = f"registry-{index}"
            host.files[str(path)] = board_document(uid, [("Figure", "timeseries")])
            expected_uids.add(uid)
        host.files[str(RENDERED_ROOT / "grafana/dashboards/foreign.json")] = (
            board_document("foreign", [("Figure", "timeseries")])
        )
        found = inventory.provisioned_boards(host, rendered_root=RENDERED_ROOT)
        self.assertEqual(
            {board.uid for board in found if isinstance(board, inventory.Board)},
            expected_uids,
        )
        self.assertEqual(len(found), len(DASHBOARD_PATHS))

    def test_no_gpu_rendered_tree_has_fewer_boards(self) -> None:
        host = FakeHost(board_document("seed", [("Figure", "timeseries")]))
        for index, path in enumerate(DASHBOARD_PATHS):
            host.files[str(path)] = board_document(
                f"registry-{index}", [("Figure", "timeseries")]
            )
        complete = inventory.provisioned_boards(host, rendered_root=RENDERED_ROOT)
        gpu_path = next(path for path in DASHBOARD_PATHS if path.name == "gpu.json")
        host.files.pop(str(gpu_path))
        without_gpu = inventory.provisioned_boards(host, rendered_root=RENDERED_ROOT)
        self.assertEqual(len(without_gpu), len(complete) - 1)

    def test_named_uid_uses_quoted_grafana_read_and_credential(self) -> None:
        uid = "outside/board with space"
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [("Figure", "drawn", "12 points")])
        client = FakeClient(
            grafana.Response(
                200,
                {
                    "dashboard": json.loads(
                        board_document(uid, [("Figure", "timeseries")])
                    )
                },
            )
        )
        credentials: list[tuple[str, str] | None] = []

        def make_client(*, credential: tuple[str, str] | None = None) -> FakeClient:
            credentials.append(credential)
            return client

        code, stdout, stderr = self.invoke(
            host,
            browser_page,
            argv=[uid, "--out", str(OUTPUT)],
            client_factory=make_client,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(credentials, [(GRAFANA_ADMIN_USER, PASSWORD)])
        self.assertEqual(
            client.requests,
            [("GET", "/api/dashboards/uid/outside%2Fboard%20with%20space")],
        )
        self.assertIn(f"board: ok — {uid}", stdout)
        self.assertNotIn(PASSWORD, stdout + host.files[str(OUTPUT / "requests.log")])
        self.assertTrue(all(PASSWORD not in " ".join(cmd) for cmd in host.commands))

    def test_default_named_client_uses_ingress_hostname_and_office_ca(self) -> None:
        uid = "outside-board"
        loaded = site.load_site_text(SITE_TEXT)
        self.assertIsNotNone(loaded.config)
        assert loaded.config is not None
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(
            grafana.Response(
                200,
                {
                    "dashboard": json.loads(
                        board_document(uid, [("Figure", "timeseries")])
                    )
                },
            )
        )
        ingress_calls: list[tuple[str, object]] = []
        credentials: list[tuple[str, str] | None] = []

        def make_client(*, credential: tuple[str, str] | None = None) -> FakeClient:
            credentials.append(credential)
            return client

        def ingress(hostname: str, *, ca_path: object) -> Callable[..., FakeClient]:
            ingress_calls.append((hostname, ca_path))
            return make_client

        with patch.object(grafana, "ingress_client_factory", side_effect=ingress):
            code, _, _ = self.invoke(
                host,
                FakePage(host, [("Figure", "drawn", "12 points")]),
                argv=[uid, "--out", str(OUTPUT)],
            )
        self.assertEqual(code, 0)
        self.assertEqual(ingress_calls, [(loaded.config.hostname, tls.CA_PATH)])
        self.assertEqual(credentials, [(GRAFANA_ADMIN_USER, PASSWORD)])

    def test_provisioned_uid_never_reaches_client_factory(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        browser_page = FakePage(host, [("Figure", "drawn", "12 points")])

        def forbidden_factory(
            *, credential: tuple[str, str] | None = None
        ) -> FakeClient:
            raise AssertionError("provisioned board requested a client")

        code, stdout, _ = self.invoke(
            host,
            browser_page,
            argv=["example-board", "--out", str(OUTPUT)],
            client_factory=forbidden_factory,
        )
        self.assertEqual(code, 0)
        self.assertIn("board: ok — example-board", stdout)

    def test_named_uid_404_row_names_provisioned_uids(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(grafana.Response(404))
        code, stdout, _ = self.invoke(
            host,
            FakePage(host, []),
            argv=["unknown-board", "--out", str(OUTPUT)],
            client_factory=lambda *, credential=None: client,
        )
        self.assertEqual(code, 1)
        self.assertIn("board: refuse — unknown-board: no such board", stdout)
        self.assertIn("example-board", stdout)
        self.assertIn("Fix: ", stdout)

    def test_named_uid_grafana_error_keeps_its_problem_and_fix(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(
            grafana.Response(200),
            failure=grafana.GrafanaError(
                "Fictitious Grafana refusal", "Repair fictitious service."
            ),
        )
        code, stdout, _ = self.invoke(
            host,
            FakePage(host, []),
            argv=["outside", "--out", str(OUTPUT)],
            client_factory=lambda *, credential=None: client,
        )
        self.assertEqual(code, 1)
        self.assertIn("board: refuse — outside: Fictitious Grafana refusal", stdout)
        self.assertIn("Fix: Repair fictitious service.", stdout)

    def test_named_uid_refused_sign_in_names_the_rotation(self) -> None:
        self.addCleanup(report.set_installed_form, False)
        uid = "outside-board"
        factory = partial(grafana.Client, "http://127.0.0.1/grafana")
        for installed in (False, True):
            report.set_installed_form(installed)
            for status in (401, 403):
                connection = canned_grafana_connection(status, {"message": "Fictitious refusal."})
                with (
                    self.subTest(installed=installed, status=status),
                    patch.object(grafana.Client, "_connection", return_value=connection),
                ):
                    host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
                    code, stdout, stderr = self.invoke(
                        host,
                        FakePage(host, []),
                        argv=[uid, "--out", str(OUTPUT)],
                        client_factory=factory,
                    )
                    self.assertEqual((code, stderr), (1, ""))
                    self.assertIn(
                        f"board: refuse — {uid}: Grafana refused the sign-in as {GRAFANA_ADMIN_USER}. "
                        f"Fix: {grafana.administrator_rotation_route()}",
                        stdout.splitlines(),
                    )

    def test_named_uid_invalid_json_client_error_is_board_refusal(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(
            grafana.Response(200),
            failure=grafana.GrafanaError(
                "Grafana returned invalid JSON for the dashboard.",
                "Correct the stored dashboard, then retry.",
            ),
        )
        code, stdout, _ = self.invoke(
            host,
            FakePage(host, []),
            argv=["outside", "--out", str(OUTPUT)],
            client_factory=lambda *, credential=None: client,
        )
        self.assertEqual(code, 1)
        self.assertIn("board: refuse — outside: Grafana returned invalid JSON", stdout)
        self.assertIn("Fix: Correct the stored dashboard", stdout)

    def test_named_uid_other_http_status_is_board_refusal(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(grafana.Response(503))
        code, stdout, _ = self.invoke(
            host,
            FakePage(host, []),
            argv=["outside", "--out", str(OUTPUT)],
            client_factory=lambda *, credential=None: client,
        )
        self.assertEqual(code, 1)
        self.assertIn(
            "board: refuse — outside: Grafana dashboard lookup returned HTTP 503",
            stdout,
        )
        self.assertIn("Fix: ", stdout)

    def test_named_uid_without_dashboard_object_is_board_refusal(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        client = FakeClient(grafana.Response(200, {"message": "no dashboard"}))
        code, stdout, _ = self.invoke(
            host,
            FakePage(host, []),
            argv=["outside", "--out", str(OUTPUT)],
            client_factory=lambda *, credential=None: client,
        )
        self.assertEqual(code, 1)
        self.assertIn(
            "board: refuse — outside: Grafana returned no dashboard object", stdout
        )
        self.assertIn("Fix: ", stdout)

    def test_non_json_rendered_document_is_one_board_refusal(self) -> None:
        host = FakeHost("{not JSON")
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn(
            f"board: refuse — {BOARD_PATH.name}: dashboard is not JSON", stdout
        )
        self.assertIn("Fix: ", stdout)

    def test_rendered_document_without_uid_is_board_refusal(self) -> None:
        document = json.loads(
            board_document("example-board", [("Figure", "timeseries")])
        )
        document.pop("uid")
        host = FakeHost(json.dumps(document))
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn("dashboard has no uid", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_rendered_panel_with_empty_title_is_board_refusal(self) -> None:
        host = FakeHost(board_document("example-board", [("", "timeseries")]))
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn("dashboard panel has no title", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_rendered_duplicate_titles_are_board_refusal(self) -> None:
        host = FakeHost(
            board_document(
                "example-board", [("Repeated", "timeseries"), ("Repeated", "table")]
            )
        )
        code, stdout, _ = self.invoke(host, FakePage(host, []))
        self.assertEqual(code, 1)
        self.assertIn("dashboard repeats panel title: Repeated", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_unreadable_rendered_board_does_not_stop_next_board(self) -> None:
        host = FakeHost("{not JSON")
        host.files[str(DASHBOARD_PATHS[1])] = board_document(
            "next-board", [("Figure", "timeseries")]
        )
        browser_page = FakePage(host, [("Figure", "drawn", "12 points")])
        code, stdout, _ = self.invoke(host, browser_page)
        self.assertEqual(code, 1)
        self.assertIn("dashboard is not JSON", stdout)
        self.assertIn("board: ok — next-board", stdout)

    def test_named_uid_never_falls_back_past_an_unreadable_rendered_board(
        self,
    ) -> None:
        host = FakeHost("{not JSON")

        def forbidden_factory(
            *, credential: tuple[str, str] | None = None
        ) -> FakeClient:
            raise AssertionError("an unreadable rendered tree reached Grafana's copy")

        code, stdout, _ = self.invoke(
            host,
            FakePage(host, [("Figure", "drawn", "12 points")]),
            argv=["outside-board", "--out", str(OUTPUT)],
            client_factory=forbidden_factory,
        )
        self.assertEqual(code, 1)
        self.assertIn(
            "board: refuse — outside-board: not among the readable rendered boards",
            stdout,
        )

    def test_named_dashboard_without_uid_is_board_refusal(self) -> None:
        dashboard = json.loads(
            board_document("outside-board", [("Figure", "timeseries")])
        )
        dashboard.pop("uid")
        code, stdout = self.run_named_dashboard(dashboard)
        self.assertEqual(code, 1)
        self.assertIn("dashboard has no uid", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_named_dashboard_empty_panel_title_is_board_refusal(self) -> None:
        dashboard = json.loads(board_document("outside-board", [("", "timeseries")]))
        code, stdout = self.run_named_dashboard(dashboard)
        self.assertEqual(code, 1)
        self.assertIn("dashboard panel has no title", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_named_dashboard_duplicate_titles_are_board_refusal(self) -> None:
        dashboard = json.loads(
            board_document(
                "outside-board", [("Repeated", "timeseries"), ("Repeated", "table")]
            )
        )
        code, stdout = self.run_named_dashboard(dashboard)
        self.assertEqual(code, 1)
        self.assertIn("dashboard repeats panel title: Repeated", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_named_dashboard_collapsed_row_without_title_is_board_refusal(self) -> None:
        """A collapsed row needs a title for its browser handle."""

        dashboard = json.loads(
            board_document(
                "outside-board", [], rows=[("", [("Host load", "timeseries")])]
            )
        )
        code, stdout = self.run_named_dashboard(dashboard)
        self.assertEqual(code, 1)
        self.assertIn("dashboard collapsed row has no title", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: Correct the dashboard in Grafana, then retry.", stdout)

    def test_named_dashboard_repeated_row_title_is_board_refusal(self) -> None:
        """Collapsed row handles must be unique on the board."""

        dashboard = json.loads(
            board_document(
                "outside-board",
                [],
                rows=[
                    ("Host detail", [("Host load", "timeseries")]),
                    ("Host detail", [("Host memory", "stat")]),
                ],
            )
        )
        code, stdout = self.run_named_dashboard(dashboard)
        self.assertEqual(code, 1)
        self.assertIn("dashboard repeats row title: Host detail", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: Correct the dashboard in Grafana, then retry.", stdout)

    def test_named_dashboard_non_object_document_is_board_refusal(self) -> None:
        code, stdout = self.run_named_dashboard("{not JSON")
        self.assertEqual(code, 1)
        self.assertIn("Grafana returned no dashboard object", stdout)
        self.assertIn("board: refuse", stdout)
        self.assertIn("Fix: ", stdout)

    def test_viewport_height_uses_grid_row_with_floor_and_allowance(self) -> None:
        document = json.loads(
            board_document("example-board", [("Figure", "timeseries")])
        )
        host = FakeHost(json.dumps(document))
        browser_page = FakePage(host, [("Figure", "drawn", "12 points")])
        code, stdout, _ = self.invoke(host, browser_page)
        self.assertEqual(code, 0)
        self.assertIn(f"viewport {page.VIEWPORT_WIDTH} px", stdout)
        self.assertIn(f"screenshot example-board.png at {page.VIEWPORT_WIDTH} px", stdout)
        self.assertEqual(
            browser_page.resizes, [(page.VIEWPORT_WIDTH, page.VIEWPORT_FLOOR)]
        )
        self.assertNotIn("document height", browser_page.events)
        self.assertEqual(browser_page.screenshot_full_pages, [True])
        self.assertNotIn("px tall", stdout)

        document["panels"][0]["gridPos"].update({"y": 44, "h": 7})
        host = FakeHost(json.dumps(document))
        browser_page = FakePage(host, [("Figure", "drawn", "12 points")])
        code, _, _ = self.invoke(host, browser_page)
        lowest = (
            document["panels"][0]["gridPos"]["y"]
            + document["panels"][0]["gridPos"]["h"]
        )
        expected_height = (
            lowest * (page.GRID_CELL_HEIGHT + page.GRID_CELL_MARGIN)
            + page.VIEWPORT_ALLOWANCE
        )
        self.assertEqual(code, 0)
        self.assertEqual(browser_page.resizes, [(page.VIEWPORT_WIDTH, expected_height)])
        self.assertNotIn("document height", browser_page.events)
        self.assertEqual(browser_page.screenshot_full_pages, [True])
        self.assertLess(
            browser_page.events.index("resize"), browser_page.events.index("goto", 1)
        )

    def test_custom_width_resizes_and_labels_browser_and_board_rows(self) -> None:
        """A desktop width keeps the grid-height rule even when no panel mounts."""

        document = json.loads(
            board_document("example-board", [("Figure", "timeseries")])
        )
        position = document["panels"][0]["gridPos"]
        position.update({"y": 44, "h": 7})
        expected_height = max(
            page.VIEWPORT_FLOOR,
            (position["y"] + position["h"])
            * (page.GRID_CELL_HEIGHT + page.GRID_CELL_MARGIN)
            + page.VIEWPORT_ALLOWANCE,
        )
        for mounted in (True, False):
            with self.subTest(mounted=mounted):
                host = FakeHost(json.dumps(document))
                browser_page = FakePage(
                    host, [("Figure", "drawn", "12 points")] if mounted else []
                )
                code, stdout, stderr = self.invoke(
                    host, browser_page,
                    argv=["example-board", "--out", str(OUTPUT), "--width", "1280"],
                )
                self.assertEqual(code, 0 if mounted else 1)
                self.assertEqual(stderr, "")
                self.assertEqual(browser_page.resizes, [(1280, expected_height)])
                self.assertNotIn("document height", browser_page.events)
                self.assertEqual(browser_page.screenshot_full_pages, [True])
                browser_row = next(row for row in stdout.splitlines() if row.startswith("browser:"))
                board_row = next(row for row in stdout.splitlines() if row.startswith("board:"))
                self.assertIn("viewport 1280 px", browser_row)
                self.assertIn("screenshot example-board.png at 1280 px", board_row)
                self.assertNotIn("px tall", board_row)
                if not mounted:
                    self.assertIn("no expected panel mounted", board_row)
                self.assertLess(
                    browser_page.events.index("resize"),
                    browser_page.events.index("goto", 1),
                )

    def test_narrow_width_sums_all_items_until_stack_breakpoint(self) -> None:
        """The stack includes a collapsed row and its nested panel below md."""

        document = json.loads(
            board_document(
                "example-board", [("First", "stat"), ("Second", "table")],
                rows=[("Host detail", [("Host load", "timeseries")])],
            )
        )
        first, second, row = document["panels"]
        second["gridPos"].update({"x": 12, "y": first["gridPos"]["y"]})
        row["gridPos"]["y"] = first["gridPos"]["h"]
        row["panels"][0]["gridPos"]["y"] = row["gridPos"]["y"] + row["gridPos"]["h"]
        items = document["panels"] + row["panels"]
        stacked = sum(item["gridPos"]["h"] for item in items)
        lowest = max(item["gridPos"]["y"] + item["gridPos"]["h"] for item in items)
        self.assertGreater(stacked, lowest)
        for width, rows in (
            (390, stacked),
            (page.STACK_BREAKPOINT_WIDTH - 1, stacked),
            (page.STACK_BREAKPOINT_WIDTH, lowest),
        ):
            with self.subTest(width=width):
                host = FakeHost(json.dumps(document))
                browser_page = FakePage(
                    host, [("First", "drawn", "42"), ("Second", "drawn", "one row")],
                    rows={"Host detail": [("Host load", "drawn", "12 points")]},
                )
                code, stdout, stderr = self.invoke(
                    host, browser_page,
                    argv=["--out", str(OUTPUT), "--width", str(width)],
                )
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                expected_height = max(
                    page.VIEWPORT_FLOOR,
                    rows * (page.GRID_CELL_HEIGHT + page.GRID_CELL_MARGIN)
                    + page.VIEWPORT_ALLOWANCE,
                )
                self.assertEqual(browser_page.resizes, [(width, expected_height)])
                stacked_capture = width < page.STACK_BREAKPOINT_WIDTH
                self.assertEqual(browser_page.screenshot_full_pages, [not stacked_capture])
                self.assertEqual(
                    browser_page.events.count("document height"), int(stacked_capture)
                )
                board_row = next(row for row in stdout.splitlines() if row.startswith("board:"))
                capture_detail = f"screenshot example-board.png at {width} px"
                if stacked_capture:
                    capture_detail += f", {expected_height} px tall"
                self.assertTrue(board_row.endswith(capture_detail))
                self.assertIn("Host load: drawn", stdout)
                self.assertEqual(browser_page.events.count("row click"), 1)
                self.assertLess(
                    browser_page.events.index("resize"),
                    browser_page.events.index("goto", 1),
                )

    def test_narrow_viewport_keeps_height_floor(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "stat")]))
        browser_page = FakePage(host, [("Figure", "drawn", "42")])
        code, stdout, stderr = self.invoke(
            host, browser_page, argv=["--out", str(OUTPUT), "--width", "390"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(browser_page.resizes, [(390, page.VIEWPORT_FLOOR)])
        self.assertEqual(browser_page.screenshot_full_pages, [False])
        self.assertIn(
            f"screenshot example-board.png at 390 px, {page.VIEWPORT_FLOOR} px tall",
            stdout,
        )

    def test_narrow_capture_grows_to_document_and_settles_new_panels(self) -> None:
        document = json.loads(
            board_document(
                "example-board", [("First", "timeseries"), ("Below", "timeseries")]
            )
        )
        host = FakeHost(json.dumps(document))
        document_heights = {"example-board": page.VIEWPORT_FLOOR + 1000}
        browser_page = FakePage(
            host, [("First", "drawn", "12 points")],
            document_heights=document_heights,
        )
        resize = browser_page.resize

        def mount_after_correction(width: int, height: int) -> None:
            resize(width, height)
            if height == document_heights["example-board"]:
                browser_page._add_panels([("Below", "drawn", "12 points")])

        with patch.object(browser_page, "resize", side_effect=mount_after_correction):
            code, stdout, stderr = self.invoke(
                host, browser_page, argv=["--out", str(OUTPUT), "--width", "390"]
            )
        first_height = max(
            page.VIEWPORT_FLOOR,
            sum(panel["gridPos"]["h"] for panel in document["panels"])
            * (page.GRID_CELL_HEIGHT + page.GRID_CELL_MARGIN)
            + page.VIEWPORT_ALLOWANCE,
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            browser_page.resizes,
            [(390, first_height), (390, document_heights["example-board"])],
        )
        first_settle_sleeps = page.SETTLE_SECONDS // page.SETTLE_INTERVAL_SECONDS
        self.assertEqual(len(browser_page.sleeps), first_settle_sleeps + 1)
        height_read = browser_page.events.index("document height")
        self.assertEqual(browser_page.events[:height_read].count("sleep"), first_settle_sleeps)
        self.assertEqual(
            browser_page.events[height_read:],
            ["document height", "resize", "sleep", "screenshot"],
        )
        self.assertEqual(browser_page.screenshot_full_pages, [False])
        self.assertIn("panel: ok — example-board: Below: drawn", stdout)
        self.assertIn(
            f"screenshot example-board.png at 390 px, {document_heights['example-board']} px tall",
            stdout,
        )
        self.assertIn(str(OUTPUT / "example-board.png"), host.files)

    def test_narrow_document_equal_to_viewport_needs_one_resize(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "stat")]))
        document_heights = {"example-board": page.VIEWPORT_FLOOR}
        browser_page = FakePage(
            host, [("Figure", "drawn", "42")], document_heights=document_heights,
        )
        code, stdout, stderr = self.invoke(
            host, browser_page, argv=["--out", str(OUTPUT), "--width", "390"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(browser_page.resizes, [(390, document_heights["example-board"])])
        self.assertEqual(len(browser_page.sleeps), 1)
        self.assertEqual(browser_page.screenshot_full_pages, [False])
        self.assertEqual(browser_page.events.count("document height"), 1)
        self.assertEqual(browser_page.events[-3:], ["sleep", "document height", "screenshot"])
        self.assertIn(
            f"screenshot example-board.png at 390 px, {document_heights['example-board']} px tall",
            stdout,
        )

    def test_desktop_capture_is_full_page_without_document_read(self) -> None:
        for width in (page.STACK_BREAKPOINT_WIDTH, page.VIEWPORT_WIDTH):
            with self.subTest(width=width):
                host = FakeHost(board_document("example-board", [("Figure", "stat")]))
                browser_page = FakePage(
                    host, [("Figure", "drawn", "42")],
                    document_heights={"example-board": page.VIEWPORT_FLOOR + 1000},
                )
                code, stdout, stderr = self.invoke(
                    host, browser_page,
                    argv=["--out", str(OUTPUT), "--width", str(width)],
                )
                self.assertEqual(code, 0)
                self.assertEqual(stderr, "")
                self.assertEqual(browser_page.resizes, [(width, page.VIEWPORT_FLOOR)])
                self.assertNotIn("document height", browser_page.events)
                self.assertEqual(browser_page.screenshot_full_pages, [True])
                board_row = next(row for row in stdout.splitlines() if row.startswith("board:"))
                self.assertTrue(board_row.endswith(f"screenshot example-board.png at {width} px"))

    def test_document_height_failure_refuses_board_and_continues(self) -> None:
        first_uid, second_uid = "first-board", "second-board"
        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                host = FakeHost(board_document(first_uid, [("Figure", "timeseries")]))
                host.files[str(DASHBOARD_PATHS[1])] = board_document(
                    second_uid, [("Figure", "timeseries")]
                )
                browser_page = FakePage(host, [("Figure", "drawn", "12 points")])
                read_height = browser_page.document_height

                def document_height(*, read_height=read_height, browser_page=browser_page) -> int:
                    height = read_height()
                    if urlsplit(browser_page.current_url).path.endswith(f"/d/{first_uid}"):
                        raise PageError(f"fictitious document read failure with {PASSWORD}")
                    return height

                with patch.object(browser_page, "document_height", side_effect=document_height):
                    code, stdout, stderr = self.invoke(
                        host, browser_page, argv=["--out", str(OUTPUT), "--width", "390"]
                    )
                self.assertEqual(code, 1)
                self.assertEqual(stderr, "")
                refusal = next(row for row in stdout.splitlines() if row.startswith("board: refuse"))
                self.assertIn(f"{first_uid}: Grafana board could not be read", refusal)
                tail = refusal.partition(" Fix: Run ")[2]
                read, separator, retry = tail.partition(", ")
                self.assertEqual(separator + retry, ", then retry.")
                assert_logs_fix(self, read, (CaddyService.name, GrafanaService.name), PRODUCTION_STACK)
                self.assertIn(f"panel: ok — {second_uid}: Figure: drawn", stdout)
                self.assertIn(f"board: ok — {second_uid}", stdout)
                self.assertLess(stdout.index(refusal), stdout.index(f"board: ok — {second_uid}"))
                self.assertEqual(browser_page.events.count("document height"), 2)
                self.assertEqual(browser_page.screenshot_full_pages, [False])
                self.assertNotIn(str(OUTPUT / f"{first_uid}.png"), host.files)
                self.assertIn(str(OUTPUT / f"{second_uid}.png"), host.files)
                self.assertNotIn(PASSWORD, stdout + stderr)

    def test_quoted_title_is_escaped_in_panel_selector(self) -> None:
        title = 'A "quoted" title'
        selector = (
            'section[data-testid="data-testid Panel header A \\"quoted\\" title"]'
        )
        host = FakeHost(board_document("example-board", [(title, "timeseries")]))
        browser_page = FakePage(
            host,
            [(title, "drawn", "12 points")],
            sections={title: selector},
        )
        code, stdout, _ = self.invoke(host, browser_page)
        self.assertEqual(code, 0)
        self.assertIn(f"{title}: drawn", stdout)
        self.assertIn(selector, browser_page.count_selectors)

    def test_record_hands_back_output_files_and_bytecode_caches(self) -> None:
        host = FakeHost(board_document("example-board", [("Figure", "timeseries")]))
        cache = ROOT / "tools/boards/__pycache__"
        host.directories[str(cache)] = ["example.pyc"]
        host.find_result = subprocess.CompletedProcess(["find"], 0, f"{cache}\n", "")
        browser_page = FakePage(host, [("Figure", "drawn", "12 points")])
        code, stdout, _ = self.invoke(host, browser_page)
        self.assertEqual(code, 0)
        self.assertIn("record: ok", stdout)
        for path in (
            OUTPUT,
            OUTPUT / "requests.log",
            OUTPUT / "example-board.png",
            cache,
            cache / "example.pyc",
        ):
            self.assertIn(str(path), host.chowns)


if __name__ == "__main__":
    unittest.main()
