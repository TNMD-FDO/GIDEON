"""The sibling seat over a fake host and the container program over model doubles."""

import ast
import io
import os
import stat
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from gideon.evaluation.turns import seat
from gideon.host.render.owui import LEGAL_PIPE_ID, SERVICE_GROUP
from gideon.host.render.services.open_webui import OpenWebuiService
from gideon.host.report import Problem, StageResult, refusal, stage_line
from gideon.host.sysio import RealHost

TREE = Path("/example/worktrees/sample")
LABEL = f"{TREE.name}/{'a' * 64}"
MOUNT = stage_line(StageResult("mount", True, f"the sibling mounts {LABEL}", ""))
SOURCE = seat.PROGRAM.read_text()
SECRET = seat.Password("fictitious-secret")


def reply(lines: str, status: int = 0, *, last: str = MOUNT) -> subprocess.CompletedProcess[str]:
    detail = f"{OpenWebuiService.name}: status {status}; {len(lines.encode())} bytes"
    row = stage_line(StageResult("program", status == 0, detail, "Retry." if status else ""))
    return subprocess.CompletedProcess([], status, f"{MOUNT}\n{lines}\n{row}\n{last}\n", SECRET.value)


class SeatHelper(TestCase):
    def setUp(self) -> None:
        self.host = Mock(spec=RealHost)
        self.paths = seat.footprint(Path("/example/home"))
        self.host.geteuid.return_value = 1234
        self.host.read_text.return_value = SOURCE

    def test_single_wrapper_refusal_keeps_its_own_problem_and_fix(self) -> None:
        problem = "This sample worktree is outside the repository."
        fix = "Use a registered worktree of the calling account."
        for out, err in (
            (refusal("sample", problem, fix), ""),
            ("", f"{seat.WRAPPER.name}: {problem} Fix: {fix}\n"),
        ):
            self.host.run.return_value = subprocess.CompletedProcess([], 1, out, err)
            self.assertEqual(seat.read_mount(self.host, TREE), Problem(problem, fix))

    def test_script_refuses_root_before_any_read(self) -> None:
        self.host.geteuid.return_value = 0
        result = seat.script_session(TREE, TREE / "output", host=self.host)
        assert isinstance(result, Problem)
        self.assertIn("root", result.problem)
        self.assertTrue(result.fix)
        self.assertEqual([call[0] for call in self.host.method_calls], ["geteuid"])

    def test_script_closes_before_checking_the_tree_and_keeps_the_first_verdict(self) -> None:
        for final in (
            seat.SeatState(LABEL, "present", "", 0),
            seat.SeatState(LABEL.replace("a" * 64, "b" * 64), "present", "", 0),
            Problem("sample mount failure", "Retry from the sample worktree."),
        ):
            with self.subTest(final=final):
                self._check_session(final, (True, True))

    def test_session_refuses_missing_or_insecure_cookie_before_api_signin(self) -> None:
        for flags in ((False, False), (True, False)):
            with self.subTest(flags=flags):
                self._check_session(seat.SeatState(LABEL, "present", "", 0), flags)

    def _check_session(self, final: seat.SeatState | Problem, flags: tuple[bool, bool]) -> None:
        output = TREE / "output"
        initial = seat.SeatState(LABEL, "created", "joined", 0)
        order: list[str] = []
        page = Mock()
        page.url.return_value = initial.origin
        page.wait_until.side_effect = lambda ready, timeout: ready()
        page.count.return_value = 1
        factory = Mock()
        factory.return_value.signin.return_value = "example-session"
        cookie = Mock(return_value=flags)

        def read_mount(host: RealHost, worktree: Path) -> seat.SeatState | Problem:
            self.assertIs(host, self.host)
            self.assertEqual(worktree, TREE)
            order.append("mount")
            return final

        with (
            patch.object(seat, "password", return_value=SECRET),
            patch.object(seat, "browser_problem", return_value=None),
            patch.object(seat, "set_seat", return_value=initial),
            patch.object(seat, "read_mount", side_effect=read_mount),
            patch.object(seat.chromium, "launch_loopback", return_value=(page, lambda: order.append("close"), cookie)) as launch,
            patch.object(seat.owui, "loopback_client_factory", return_value=factory) as api,
        ):
            session = seat.script_session(TREE, output, host=self.host, home=Path("/example/home"), locale="en-US")
            if flags != (True, True):
                assert isinstance(session, Problem)
                self.assertIn("Secure", session.problem)
                self.assertNotIn(SECRET.value, repr(session))
                api.assert_not_called()
                self.assertEqual(order, ["close", "mount"])
                return
            assert isinstance(session, seat.ScriptSession)
            self.assertNotIn(SECRET.value, repr(session))
            self.assertIs(session.page, page)
            self.assertIs(session.request_log, launch.call_args.kwargs["request_log"])
            self.assertEqual(launch.call_args.kwargs["locale"], "en-US")
            cookie.assert_called_once_with()
            api.assert_called_once_with(initial.origin)
            factory.return_value.signin.assert_called_once_with(seat.EMAIL, SECRET.value)
            factory.assert_called_with(token="example-session")
            self.assertIs(session.client, factory.return_value)
            self.assertEqual(order, [])
            verdict = session.close()
            self.assertEqual(session.close(), verdict)
            self.assertEqual(order, ["close", "mount"])
            if isinstance(final, Problem):
                self.assertEqual(verdict, final)
            elif final.tree != initial.tree:
                assert isinstance(verdict, Problem)
                self.assertIn("changed", verdict.problem)
                self.assertIn(str(TREE), verdict.fix)
            else:
                self.assertIsNone(verdict)

    def test_create_only_when_absent_and_reuse_the_callers_private_file(self) -> None:
        directory = SimpleNamespace(st_uid=1234, st_mode=stat.S_IFDIR | 0o700)
        private = SimpleNamespace(st_uid=1234, st_mode=stat.S_IFREG | 0o600)
        self.host.lstat.side_effect = [directory, FileNotFoundError(), private, directory, private]
        files: dict[Path, str] = {}

        def create(path: Path, data: bytes, *, mode: int) -> bool:
            self.assertEqual(mode, 0o600)
            files[path] = data.decode()
            return True

        self.host.create_exclusive.side_effect = create
        self.host.read_text.side_effect = files.__getitem__
        first = seat.password(self.host, self.paths)
        assert isinstance(first, seat.Password)
        self.assertRegex(first.value, r"^[A-Za-z0-9_-]+$")
        self.assertNotIn(first.value, repr(first))
        self.assertEqual(seat.password(self.host, self.paths), first)
        self.host.create_exclusive.assert_called_once()
        self.host.mkdir.assert_called_with(self.paths.password.parent, mode=0o700, parents=True, exist_ok=True)

    def test_refuse_before_reading_or_replacing_unsafe_password(self) -> None:
        for uid, mode in (
            (42, stat.S_IFREG | 0o600), (1234, stat.S_IFREG | 0o640), (1234, stat.S_IFREG | 0o601),
            (1234, stat.S_IFDIR), (1234, stat.S_IFLNK), (1234, stat.S_IFIFO),
        ):
            with self.subTest(uid=uid, mode=mode):
                self.host.lstat.side_effect = [
                    SimpleNamespace(st_uid=1234, st_mode=stat.S_IFDIR | 0o700),
                    SimpleNamespace(st_uid=uid, st_mode=mode),
                ]
                issue = seat.password(self.host, self.paths)
                assert isinstance(issue, Problem)
                self.assertIn(str(self.paths.password), issue.fix)
                self.host.read_text.assert_not_called()
                self.host.create_exclusive.assert_not_called()

    def test_program_reports_only_declared_words_and_counts_with_its_status(self) -> None:
        source = "print('example')\n"
        for status in (0, 1):
            self.host.run.return_value = reply(f"example\n{SECRET.value}\ncount 3\ncount {SECRET.value}", status)
            result = seat.run_program(self.host, TREE, source, words=("example",), counts=("count",))
            self.assertEqual(result, seat.ProgramResult(LABEL, status, ("example", "count 3"), 2))
            self.assertEqual(self.host.run.call_args.kwargs["input"], source)
            self.assertNotIn(source, self.host.run.call_args.args[0])

    def test_set_and_read_through_stdin_only(self) -> None:
        self.host.run.side_effect = [
            reply(f"{SECRET.value}\ncreated joined"), reply("reset member"), reply("present"), reply("absent"),
        ]
        for index, (account, group) in enumerate((("created", "joined"), ("reset", "member"), ("present", ""), ("absent", ""))):
            result = seat.set_seat(self.host, TREE, SECRET) if group else seat.read_mount(self.host, TREE)
            self.assertEqual(result, seat.SeatState(LABEL, account, group, int(index == 0)))
            argv = self.host.run.call_args.args[0]
            self.assertEqual(argv, ["sudo", "-n", str(seat.WRAPPER), "--worktree", str(TREE), OpenWebuiService.name])
            self.assertNotIn(SECRET.value, repr((argv, result, SECRET)))
            kwargs = self.host.run.call_args.kwargs
            self.assertEqual(kwargs["timeout"], seat.WRAPPER_TIMEOUT_SECONDS)
            source, line = kwargs["input"].rstrip().rsplit("\n", 1)
            self.assertEqual(source, SOURCE.rstrip())
            compile(line, "<call>", "exec")
            for value in (SECRET.value, LEGAL_PIPE_ID, SERVICE_GROUP):
                self.assertEqual(value in line, bool(group))

    def test_mount_refusal_at_either_end_names_the_worktree_fix(self) -> None:
        refused = stage_line(StageResult("mount", False, SECRET.value, "Retry."))
        for result in (reply("present", last=refused), subprocess.CompletedProcess([], 1, refused, "")):
            self.host.run.return_value = result
            issue = seat.read_mount(self.host, TREE)
            assert isinstance(issue, Problem)
            self.assertIn(f"gideon-dev-ci-up --worktree {TREE}", issue.fix)
            self.assertNotIn(SECRET.value, repr(issue))

    def test_failed_missing_and_unrecognized_rows_disclose_only_status_and_fixed_words(self) -> None:
        good = reply("created member")
        for result in (
            reply(f"{SECRET.value}\njoin ValueError", 1), reply(SECRET.value), reply("present"),
            reply("created joined\nreset member"), reply("created member", last=""),
            subprocess.CompletedProcess([], 1, good.stdout, SECRET.value),
            subprocess.CompletedProcess([], 0, good.stdout.replace("program: ok", "program: refuse"), ""),
            subprocess.CompletedProcess([], 0, good.stdout.split("\n", 1)[1], ""),
            subprocess.CompletedProcess([], 0, f"{MOUNT}\ncreated member\n{MOUNT}", ""),
            subprocess.CompletedProcess([], 127, SECRET.value, SECRET.value),
        ):
            self.host.run.return_value = result
            issue = seat.set_seat(self.host, TREE, SECRET)
            assert isinstance(issue, Problem)
            self.assertTrue(issue.fix)
            self.assertNotIn(SECRET.value, repr(issue))
        self.host.run.side_effect = subprocess.TimeoutExpired([], 1, output=SECRET.value)
        self.assertIsInstance(seat.read_mount(self.host, TREE), Problem)

    def test_browser_fixes_belong_to_the_caller(self) -> None:
        with patch.object(seat.chromium, "playwright_problem", return_value=Problem("pin", "old")):
            issue = seat.browser_problem(self.host, self.paths)
            assert isinstance(issue, Problem)
            self.assertIn("pinned Playwright", issue.fix)
        with patch.object(seat.chromium, "playwright_problem", return_value=None):
            self.host.listdir.return_value = []
            issue = seat.browser_problem(self.host, self.paths)
            assert isinstance(issue, Problem)
            self.assertIn(str(self.paths.browsers), issue.fix)
            self.assertIn("install --only-shell chromium", issue.fix)
            self.host.listdir.return_value = ["chromium_headless_shell-example"]
            self.assertIsNone(seat.browser_problem(self.host, self.paths))

    def test_group_count_and_failure_step_survive_noisy_container_output(self) -> None:
        for line, expected in (("groups 2", "groups (2)"), ("join ValueError", "join")):
            self.host.run.return_value = reply(f"{SECRET.value}\n{line}", 1)
            issue = seat.set_seat(self.host, TREE, SECRET)
            assert isinstance(issue, Problem)
            self.assertIn(expected, issue.problem)
            self.assertNotIn(SECRET.value, repr(issue))
            self.assertNotIn("ValueError", repr(issue))


class SeatProgram(TestCase):
    def test_source_contract(self) -> None:
        tree = ast.parse(SOURCE)
        compile(tree, "<seat>", "exec")
        imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertEqual(imports, {
            "pathlib", "open_webui.models.auths", "open_webui.models.users",
            "open_webui.models.groups", "open_webui.models.access_grants",
        })
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertIn(name.name, sys.stdlib_module_names | {"bcrypt"})
        for forbidden in ("open_webui.config", "open_webui.utils.auth"):
            self.assertNotIn(forbidden, SOURCE)
        first = SOURCE.index("from open_webui")
        for key in ("WEBUI_SECRET_KEY", "ENABLE_DB_MIGRATIONS"):
            self.assertLess(SOURCE.index(f'os.environ["{key}"] ='), first)
        words = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in {"account", "membership", "step"} for target in node.targets
            ):
                words.add(ast.literal_eval(node.value))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"print", "refuse"}:
                words.update(
                    item.value for item in ast.walk(node) if isinstance(item, ast.Constant) and isinstance(item.value, str)
                )
        self.assertEqual(words, set(seat.PROGRAM_WORDS))

    def setUp(self) -> None:
        self.user = SimpleNamespace(id="fictional-user", role=seat.ROLE)
        self.users = SimpleNamespace(get_user_by_email=AsyncMock(return_value=None), update_user_role_by_id=AsyncMock())
        self.auths = SimpleNamespace(insert_new_auth=AsyncMock(return_value=self.user), update_user_password_by_id=AsyncMock())
        self.groups = SimpleNamespace(
            get_group_by_name=AsyncMock(return_value=SimpleNamespace(id="machine")),
            get_group_user_ids_by_id=AsyncMock(side_effect=[[], [self.user.id]]),
            add_users_to_group=AsyncMock(return_value=None),
        )
        self.grants = AsyncMock()
        self.grants.return_value = [self.grant("machine"), self.grant("ordinary"), self.grant("extra", "write"), self.grant("person", kind="user")]
        self.hashing = Mock()
        self.hashing.hashpw.return_value = b"fictional-hash"
        self.modules = {
            "bcrypt": self.hashing,
            "open_webui.models.access_grants": SimpleNamespace(AccessGrants=SimpleNamespace(get_grants_by_resource=self.grants)),
            "open_webui.models.auths": SimpleNamespace(Auths=self.auths),
            "open_webui.models.users": SimpleNamespace(Users=self.users),
            "open_webui.models.groups": SimpleNamespace(Groups=self.groups),
        }

    @staticmethod
    def grant(group: str, permission: str = "read", kind: str = "group") -> SimpleNamespace:
        return SimpleNamespace(principal_type=kind, principal_id=group, permission=permission)

    def execute(self, *, read: bool = False, algorithm: str = "bcrypt") -> tuple[int, str]:
        host = Mock(spec=RealHost)
        host.read_text.return_value = SOURCE
        host.run.return_value = reply("absent" if read else "created joined")
        if read:
            seat.read_mount(host, TREE)
        else:
            seat.set_seat(host, TREE, SECRET)
        source = host.run.call_args.kwargs["input"]
        output = io.StringIO()
        environment = {"WEBUI_SECRET_KEY_FILE": "example-key", "PASSWORD_HASH_ALGORITHM": algorithm}
        with (
            patch.dict(sys.modules, self.modules), patch.dict(os.environ, environment),
            patch.object(Path, "read_text", return_value="example-key-text"), redirect_stdout(output),
            self.assertRaises(SystemExit) as exit_status,
        ):
            exec(compile(source, "<seat>", "exec"), {})
        self.assertNotIn(SECRET.value, output.getvalue())
        status = exit_status.exception.code
        assert isinstance(status, int)
        return status, output.getvalue().strip()

    def assert_no_writes(self) -> None:
        self.auths.insert_new_auth.assert_not_called()
        self.auths.update_user_password_by_id.assert_not_called()
        self.users.update_user_role_by_id.assert_not_called()
        self.groups.add_users_to_group.assert_not_called()

    def test_ambiguous_missing_and_no_gpu_grants_stop_before_writes(self) -> None:
        for ids, count in ((["machine"], 0), (["machine", "first", "second"], 2), ([], 0)):
            with self.subTest(ids=ids):
                self.grants.return_value = [self.grant(group) for group in ids]
                self.assertEqual(self.execute(), (1, f"groups {count}"))
                self.assert_no_writes()
        self.assertEqual(self.execute(algorithm="fictional"), (1, "algorithm"))
        self.assert_no_writes()

    def test_create_and_join_require_both_read_backs_even_when_add_returns_none(self) -> None:
        self.users.get_user_by_email.side_effect = [None, self.user]
        self.assertEqual(self.execute(), (0, "created joined"))
        self.grants.assert_awaited_once_with("model", LEGAL_PIPE_ID)
        self.groups.get_group_by_name.assert_awaited_once_with(SERVICE_GROUP)
        self.auths.insert_new_auth.assert_awaited_once_with(seat.EMAIL, "fictional-hash", seat.NAME, role=seat.ROLE)
        self.groups.add_users_to_group.assert_awaited_once_with("ordinary", [self.user.id])
        self.assertEqual(self.groups.get_group_user_ids_by_id.await_count, 2)

    def test_lookup_exception_stops_before_any_write_and_prints_only_step_and_type(self) -> None:
        self.users.get_user_by_email.side_effect = RuntimeError(SECRET.value)
        self.assertEqual(self.execute(), (1, "lookup RuntimeError"))
        self.assert_no_writes()

    def test_failed_add_or_missing_membership_and_role_refuse(self) -> None:
        self.users.get_user_by_email.side_effect = [None, self.user]
        self.groups.get_group_user_ids_by_id.side_effect = [[], []]
        self.assertEqual(self.execute(), (1, "verify-group"))
        self.users.get_user_by_email.side_effect = [None, SimpleNamespace(id=self.user.id, role="pending")]
        self.groups.get_group_user_ids_by_id.side_effect = [[]]
        self.assertEqual(self.execute(), (1, "verify-user"))
        # A raising add is the newer release's failure; the read-back decides, as for one answering None.
        self.users.get_user_by_email.side_effect = [None, self.user]
        self.groups.get_group_user_ids_by_id.side_effect = [[], []]
        self.groups.add_users_to_group.side_effect = ValueError(SECRET.value)
        self.assertEqual(self.execute(), (1, "verify-group"))
        self.users.get_user_by_email.side_effect = [None, self.user]
        self.groups.get_group_user_ids_by_id.side_effect = [[], [self.user.id]]
        self.assertEqual(self.execute(), (0, "created joined"))

    def test_reset_corrects_role_and_skips_existing_member(self) -> None:
        self.users.get_user_by_email.side_effect = [SimpleNamespace(id=self.user.id, role="pending"), self.user]
        self.groups.get_group_user_ids_by_id.side_effect = [[self.user.id], [self.user.id]]
        self.assertEqual(self.execute(), (0, "reset member"))
        self.users.update_user_role_by_id.assert_awaited_once_with(self.user.id, seat.ROLE)
        self.auths.update_user_password_by_id.assert_awaited_once_with(self.user.id, "fictional-hash")
        self.groups.add_users_to_group.assert_not_called()

    def test_read_looks_up_only_the_seat(self) -> None:
        self.assertEqual(self.execute(read=True), (0, "absent"))
        self.users.get_user_by_email.return_value = self.user
        self.assertEqual(self.execute(read=True), (0, "present"))
        self.assert_no_writes()
        self.grants.assert_not_called()
        self.hashing.hashpw.assert_not_called()
