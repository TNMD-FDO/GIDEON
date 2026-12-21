"""Run fixed wrappers with recording tools and a throwaway release copy."""

import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_upgrade import git

from gideon.host import logs, releasetag, report, siblingtree, sysio
from gideon.host.steps import devwrappers as wrappers


def lock_argv(path: Path, uid: str = "0", *arguments: str) -> list[str]:
    # Run the generated text in an isolated interpreter with only the uid supplied by the test.
    return [sys.executable, "-I", "-c",
            "import os, runpy, sys; os.geteuid = lambda uid=int(sys.argv[1]): uid; "
            "sys.argv = sys.argv[2:]; runpy.run_path(sys.argv[0], run_name='__main__')",
            uid, str(path), *arguments]


class WrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.copy = self.root / "release copy"
        self.caller = self.root / "caller"
        self.caller.mkdir()
        (self.copy / "gideon").mkdir(parents=True)
        (self.copy / "gideon/__init__.py").write_text("")
        (self.copy / "gideon/__main__.py").write_text(
            "import json, os, site, sys\n"
            "print(json.dumps(dict(args=sys.argv[1:], cwd=os.getcwd(), env=dict(os.environ), "
            "stdin=sys.stdin.read(), bytecode=sys.dont_write_bytecode, user_site=site.ENABLE_USER_SITE)))\n"
        )
        self.planted = self.caller / "planted"
        (self.caller / "gideon").mkdir()
        planted_code = f"from pathlib import Path\nPath({str(self.planted)!r}).write_text('ran')\n"
        (self.caller / "gideon/__init__.py").write_text(planted_code)
        (self.caller / "sitecustomize.py").write_text(planted_code)
        self.env_log = self.root / "env-called"
        self.python_log = self.root / "python-called"
        self.id_tool = self.root / "id"
        self.env_tool = self.tool("env", f"touch {shlex.quote(str(self.env_log))}\nexec /usr/bin/env \"$@\"\n")
        self.python_tool = self.tool("python", f"touch {shlex.quote(str(self.python_log))}\n"
                                     f"unset PWD\nexec {shlex.quote(sys.executable)} \"$@\"\n")
        self.wrapper = self.root / "wrapper"
        self.specs: dict[str, wrappers.WrapperSpec] = {spec.grammar: spec for spec in wrappers.WRAPPERS}
        services, units = logs.source_names()
        self.scheduled = tuple(name for name, files in units.items() if any(file.endswith(".timer") for file in files))
        self.service = next(name for name in services if name not in self.scheduled)
        self.unit_file = units[self.scheduled[0]][0]
        self.valid = {"tables-read": (), "window-show": (), "logs": (self.scheduled[0],), "locks": (),
                      "ci-up": ("--worktree", "/example/.claude/worktrees/example"),
                      "ci-smoke": ("--worktree", "/example/.claude/worktrees/example"), "ci-down": ()}
        self.lock_paths = tuple(str(self.root / f"example-{index}.lock") for index in range(len(wrappers.LOCK_PATHS)))

    def tool(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return path

    def invoke(self, spec: wrappers.WrapperSpec, *arguments: str, uid: str = "0", id_exit: int = 0) -> subprocess.CompletedProcess[str]:
        for marker in (self.env_log, self.python_log, self.planted):
            marker.unlink(missing_ok=True)
        if spec.grammar == "locks":
            self.wrapper.write_text(wrappers.locks_text(spec, paths=self.lock_paths))
            argv = lock_argv(self.wrapper, uid, *arguments)
        elif spec.grammar in {"ci-up", "ci-smoke", "ci-down"}:
            self.wrapper.write_text(wrappers.wrapper_text(spec))
            argv = lock_argv(self.wrapper, uid, *arguments)
        else:
            self.tool("id", f"printf '%s\\n' {shlex.quote(uid)}\nexit {id_exit}\n")
            self.wrapper.write_text(wrappers.wrapper_text(
                spec, copy=self.copy, id_tool=self.id_tool, env_tool=self.env_tool, python=self.python_tool,
            ))
            argv = ["/bin/sh", str(self.wrapper), *arguments]
        return subprocess.run(
            argv, cwd=self.caller,
            env={"PATH": str(self.caller), "HOME": str(self.caller), "LANG": "C", "PYTHONPATH": str(self.caller),
                 "PYTHONSTARTUP": str(self.caller / "sitecustomize.py"), "PYTHONUSERBASE": str(self.caller)},
            input="fictitious input\n", text=True, capture_output=True, check=False,
        )

    def assert_refused(self, spec: wrappers.WrapperSpec, result: subprocess.CompletedProcess[str], problem: str) -> None:
        self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
        self.assertTrue(result.stderr.startswith(f"{spec.name}: {problem}"), result.stderr)
        self.assertIn(" Fix: ", result.stderr)
        self.assertFalse(self.env_log.exists())
        self.assertFalse(self.python_log.exists())
        self.assertFalse(self.planted.exists())

    def test_each_wrapper_refuses_unknown_extra_path_and_inline_words(self) -> None:
        for spec in wrappers.WRAPPERS:
            for word in ("--unknown", "example-extra", "/tmp/example-path", "-c"):
                with self.subTest(wrapper=spec.name, word=word):
                    self.assert_refused(spec, self.invoke(spec, *self.valid[spec.grammar], word), "arguments")

    def test_each_wrapper_refuses_non_root_before_the_command(self) -> None:
        for spec in wrappers.WRAPPERS:
            with self.subTest(wrapper=spec.name):
                result = self.invoke(spec, *self.valid[spec.grammar], uid="12345")
                self.assert_refused(spec, result, "caller is not root")
                self.assertIn(f"sudo {wrappers.WRAPPER_HOME / spec.name}", result.stderr)

    def test_failed_identity_tool_refuses_even_if_it_prints_zero(self) -> None:
        for spec in wrappers.WRAPPERS:
            if spec.command:
                with self.subTest(wrapper=spec.name):
                    self.assert_refused(spec, self.invoke(spec, *self.valid[spec.grammar], id_exit=1), "caller is not root")

    def test_missing_copy_refuses_product_wrappers(self) -> None:
        (self.copy / "gideon/__main__.py").unlink()
        for spec in wrappers.WRAPPERS:
            if spec.command:
                with self.subTest(wrapper=spec.name):
                    result = self.invoke(spec, *self.valid[spec.grammar])
                    self.assert_refused(spec, result, "the release copy")
                    self.assertIn("host provision --only dev-wrappers", result.stderr)

    def assert_product_call(self, spec: wrappers.WrapperSpec, *arguments: str) -> None:
        result = self.invoke(spec, *arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["args"], [*spec.command, *arguments])
        self.assertEqual(payload["cwd"], str(self.copy))
        self.assertEqual(payload["stdin"], "fictitious input\n" if spec.passes_stdin else "")
        self.assertTrue(payload["bytecode"])
        self.assertFalse(payload["user_site"])
        self.assertEqual(payload["env"], {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"})
        self.assertTrue(self.env_log.exists())
        self.assertTrue(self.python_log.exists())
        self.assertFalse(self.planted.exists())

    def test_permitted_forms_run_the_copy_with_the_specs_stdin_rule_and_empty_environment(self) -> None:
        special = "example spaces 'quotes' * [glob] $dollar\nnewline"
        cases = {
            "tables-read": ((), ("--set", f"name={special}", "--set", "other=")),
            "window-show": ((), ("--note",)),
            "logs": ((self.scheduled[0],), (*self.scheduled, "--grep", special, "--since", "example time")),
        }
        for grammar, forms in cases.items():
            spec = self.specs[grammar]
            for arguments in forms:
                with self.subTest(wrapper=spec.name, arguments=arguments):
                    self.assert_product_call(spec, *arguments)

    def test_tables_read_requires_separate_set_pairs(self) -> None:
        spec = self.specs["tables-read"]
        for arguments in (("--set",), ("--set", "missing-equals"), ("--set", "-name=value"),
                          ("--set=name=value",), ("--set", "name=value", "--set"), ("--set", "")):
            with self.subTest(arguments=arguments):
                self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_window_show_refuses_repeated_note(self) -> None:
        spec = self.specs["window-show"]
        self.assert_refused(spec, self.invoke(spec, "--note", "--note"), "arguments")

    def test_logs_refuses_invalid_names_and_flags(self) -> None:
        spec = self.specs["logs"]
        name = self.scheduled[0]
        for arguments in ((), (self.service,), ("registry",), ("docker-user",), (self.unit_file,),
                          (name, "--follow"), (name, "--stack", "drill"), (name, "--stack=ci"),
                          (name, "--stack=ci", "example"), ("--since", "example", name),
                          (name, "--since"), (name, "--grep", ""), (name, "--grep", "-example"),
                          (name, "--since", "one", "--since", "two"), (name, "--grep", "one", "--grep", "two"),
                          (name, "--stack", "ci", "--stack", "ci"), (name, "--since", "one", "example"),
                          ("/tmp/example", "--stack", "ci"), ("", "--stack", "ci")):
            with self.subTest(arguments=arguments):
                self.assert_refused(spec, self.invoke(spec, *arguments), "arguments")

    def test_logs_accepts_sibling_names_and_all_flag_orders_without_rewriting_words(self) -> None:
        spec = self.specs["logs"]
        special = "name with 'quotes' * $sign\nnewline"
        options = (("--stack", "ci"), ("--since", "example time"), ("--grep", special))
        for order in itertools.permutations(options):
            with self.subTest(order=order):
                arguments = (special, "another-example", *(word for pair in order for word in pair))
                self.assert_product_call(spec, *arguments)

    def test_logs_reads_scheduled_names_when_built_and_quotes_case_patterns(self) -> None:
        spec = self.specs["logs"]
        with patch.object(logs, "source_names", return_value=((), {"example*": ("example.timer",)})):
            self.assert_product_call(spec, "example*")
            self.assert_refused(spec, self.invoke(spec, "example-other"), "arguments")

    def test_locks_is_independent_of_copy_stdin_and_hostile_environment(self) -> None:
        spec = self.specs["locks"]
        (self.copy / "gideon/__main__.py").unlink()
        result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in result.stdout.splitlines()],
                         [{"path": path, "missing": True} for path in self.lock_paths])
        self.assertFalse(self.planted.exists())
        self.assertTrue(wrappers.wrapper_text(spec).startswith("#!/usr/bin/python3 -I\n"))

    def test_unreadable_lock_refuses_without_partial_output_or_traceback(self) -> None:
        spec = self.specs["locks"]
        Path(self.lock_paths[0]).write_text("example record")
        Path(self.lock_paths[1]).mkdir()
        result = self.invoke(spec)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn(f"{spec.name}: cannot read {self.lock_paths[1]}. Fix: ", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_each_sibling_wrapper_is_bound_to_the_standalone_program(self) -> None:
        for grammar in ("ci-up", "ci-smoke", "ci-down"):
            with self.subTest(grammar=grammar):
                spec = self.specs[grammar]
                verb = spec.grammar.removeprefix("ci-")
                self.assertEqual(spec.command, ())
                text = wrappers.wrapper_text(spec)
                self.assertEqual(text, "#!/usr/bin/python3 -I\n" + wrappers._HEADER
                                 + Path(siblingtree.__file__).read_text().rstrip()
                                 + f"\nraise SystemExit(main({verb!r}, sys.argv[1:]))\n")
                self.assert_refused(spec, self.invoke(spec, *self.valid[grammar]), "caller has no resolvable non-root sudo account")
                if grammar in {"ci-up", "ci-smoke"}:
                    self.assert_refused(spec, self.invoke(spec, "--tag", "v9875.1.0"), "caller has no resolvable non-root sudo account")
                    self.assert_refused(spec, self.invoke(spec, "--tag", "v9875.01.0"), "arguments")
                self.assert_refused(spec, self.invoke(spec, "--checkout", "/example"), "arguments")
                result = subprocess.run([sys.executable, "-I", str(self.wrapper), "--unknown"],
                                        cwd=self.caller, text=True, capture_output=True, check=False)
                self.assert_refused(spec, result, "arguments")
        spec = self.specs["ci-down"]
        self.assert_refused(spec, self.invoke(spec, "--wipe"), "caller has no resolvable non-root sudo account")
        unbound = subprocess.run([sys.executable, "-I", siblingtree.__file__, *self.valid["ci-up"]],
                                 cwd=self.caller, capture_output=True, text=True, check=False)
        self.assertEqual((unbound.returncode, unbound.stdout), (2, ""), unbound.stderr)

    def test_wrapper_text_is_independent_of_invoking_command_form(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        report.set_installed_form(False)
        texts = [wrappers.wrapper_text(spec) for spec in wrappers.WRAPPERS]
        report.set_installed_form(True)
        self.assertEqual([wrappers.wrapper_text(spec) for spec in wrappers.WRAPPERS], texts)

    def test_marker_name_is_reserved_for_the_copy(self) -> None:
        root = Path(__file__).resolve().parent.parent
        self.assertFalse((root / wrappers.MARKER).exists())
        if (root / ".git").exists():
            result = subprocess.run(["git", "ls-files", "--", wrappers.MARKER], cwd=root,
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class ArchiveCommitTests(unittest.TestCase):
    def test_archive_exports_the_read_commit_into_a_private_file(self) -> None:
        with TemporaryDirectory() as temp, patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        }):
            root = Path(temp)
            checkout = root / "example checkout"
            checkout.mkdir()
            git(checkout, "init", "-q")
            payload = checkout / "example.txt"
            payload.write_text("first commit\n")
            git(checkout, "add", "example.txt")
            identity = ("-c", "user.name=Example", "-c", "user.email=example@example.invalid")
            git(checkout, *identity, "commit", "-qm", "first")
            commit = git(checkout, "rev-parse", "HEAD")
            payload.write_text("second commit\n")
            git(checkout, *identity, "commit", "-qam", "second")
            staging = root / "staging"
            staging.mkdir(mode=0o700)
            archive = staging / "archive $(example) 'quoted'.tar"
            with self.assertRaises(ValueError):
                releasetag.archive_commit(sysio.RealHost(), checkout, releasetag.CheckoutOwner("root", 0),
                                          "v9875.1.0", archive)
            self.assertFalse(archive.exists())
            result = releasetag.archive_commit(sysio.RealHost(), checkout, releasetag.CheckoutOwner("root", 0), commit, archive)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
            with tarfile.open(archive) as exported:
                member = exported.extractfile("example.txt")
                assert member is not None
                self.assertEqual(member.read(), b"first commit\n")
