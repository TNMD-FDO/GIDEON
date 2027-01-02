"""The standalone harness arguments, copy boundary and process replacement."""

import ast
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from gideon import cli
from gideon.evaluation import command, kepthome
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from gideon.evaluation.turns import cases
from gideon.host import harnesswrap, releasetag, siblingtree
from gideon.host.browserenv import read_lock
from gideon.host.corpus.lockfile import LABEL
from gideon.host.models import HF_REPO
from gideon.host.render.worker import GENERATION_PATTERN
from gideon.host.steps import browserenv, devwrappers
from gideon.turn.research import (
    INSTRUCTION,
    INSTRUCTION_IDS,
    INSTRUCTION_PATTERN,
    RESEARCH_CONFIG,
    SAMPLING_IDS,
)
from tools.boards import inventory
from tools.turns import cli as turns_cli

RELEASE_INSTRUCTION = str(RESEARCH_CONFIG[INSTRUCTION])
BAD_INSTRUCTIONS = (
    "legal-instruction/a@1", "-legal-instruction@1", "legal-instruction-A@1", "legal-instruction a@1",
    "legal-instruction@0", "legal-instruction@1000", "legal-instruction-a-b-c-d-e@1", "",
)

RUN_ID = "12345678-1234-1234-1234-123456789abc"
OTHER_ID = "abcdefab-1234-1234-1234-123456789abc"
DIGEST = "a1" * 32
FORMS = {
    "engine-verify": ((), ("gideon", "engine", "verify"), False),
    "eval-pair": (("--run", RUN_ID, "--against", OTHER_ID, "--assessed"),
                  ("gideon", "eval", "pair", "--run", RUN_ID, "--against", OTHER_ID, "--assessed", "-"), True),
    "eval-reference": (("--run", RUN_ID), ("gideon", "eval", "reference", "--print", "--run", RUN_ID), False),
    "eval-run": (("--slice", "judgments", "--kind", "manual", "--keep", "--ranked"),
                 ("gideon", "eval", "run", "--slice", "judgments", "--kind", "manual", "--keep", "--ranked", "-"), True),
    "eval-cross-judge": (
        ("--run", RUN_ID, "--judge", "Example-org/Model_2.0", "--self-agreement", "sampled", "--seed", "1234567890",
         "--rehearsal", "--force", "--close"),
        ("gideon", "eval", "cross-judge", "--run", RUN_ID, "--judge", "Example-org/Model_2.0",
         "--self-agreement", "sampled", "--seed", "1234567890", "--rehearsal", "--force", "--close"), False,
    ),
    "judgments-holes": (
        ("--run", RUN_ID, "--run", OTHER_ID, "--prior", DIGEST, "--seed", "0", "--force"),
        ("tools.judgments.holegrades", "--run", RUN_ID, "--run", OTHER_ID, "--prior", DIGEST, "--seed", "0", "--force"),
        False,
    ),
    "panel-packets": (
        ("--run", RUN_ID, "--first-packet", DIGEST, "--reader", "CHU-attorney-42", "--random", "7",
         "--enriched", "2", "--seed", "0", "--claims", "--rehearsal"),
        ("tools.panel.packets", "--home", "--run", RUN_ID, "--first-packet", DIGEST, "--reader", "CHU-attorney-42",
         "--random", "7", "--enriched", "2", "--seed", "0", "--claims", "--rehearsal"), False,
    ),
    "panel-intake": (
        ("--packet", DIGEST, "--rehearsal", "--dry-run"),
        ("tools.panel.intake", "--packet", DIGEST, "--rehearsal", "--dry-run", "-"), True,
    ),
    "turns": (("--case", "..", "--case", "example", "--answers"),
              ("tools.turns", "--case", "..", "--case", "example", "--answers", "-"), True),
}


def browser_tree(copy: Path, current: Path) -> Path:
    """Use the release verifier with the test account in the root role."""

    program = copy / harnesswrap.PROGRAM
    program.parent.mkdir(parents=True, exist_ok=True)
    program.write_text(browserenv.PROGRAM.read_text().replace(
        "main(sys.argv[1:])", f"main(sys.argv[1:], root={os.getuid()})",
    ))
    lock = copy / harnesswrap.LOCK
    lock.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(b"sample").hexdigest()
    lock.write_text(json.dumps({
        "format": 1, "python": "cp399", "playwright": "99.0.0",
        "archives": [{"url": "https://example.invalid/sample.whl", "kind": "wheel", "size": 6, "sha256": digest}],
        "files": [{"archive": "sample.whl", "path": "packages/sample.py", "mode": 0o644, "sha256": digest}],
    }))
    current.parent.mkdir()
    directory = current.parent / read_lock(lock).directory_name()
    (directory / "packages").mkdir(parents=True)
    (directory / "packages/sample.py").write_bytes(b"sample")
    for folder in (program.parent, lock.parent, current.parent, directory, directory / "packages"):
        folder.chmod(0o755)
    for entry in (program, lock, directory / "packages/sample.py"):
        entry.chmod(0o644)
    current.symlink_to(directory.name)
    return directory


class HarnessWrapper(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.tree = self.home / "tree-example"
        self.tree.mkdir()
        self.current = self.home / "current"
        self.current.symlink_to(self.tree.name)
        self.browser_current = self.home / "browser/current"
        (self.tree / releasetag.MARKER).write_text("v9876.0.0\n" + "a" * 40 + "\n")
        for spec in harnesswrap.VERBS.values():
            entry = self.tree / spec.entrypoint
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text("")
            entry.chmod(0o644)
            for parent in entry.parents:
                if parent == self.home:
                    break
                parent.chmod(0o755)
        (self.tree / releasetag.MARKER).chmod(0o644)
        self.uid = os.getuid()
        self.saved_cwd = Path.cwd()
        self.addCleanup(os.chdir, self.saved_cwd)
        self.exec = Mock()

    def invoke(self, verb: str, words: tuple[str, ...], *, uid: int | None = None) -> tuple[int, str, str]:
        self.exec.reset_mock()
        stdout, stderr = io.StringIO(), io.StringIO()
        saved = os.dup(0)
        try:
            with tempfile.TemporaryFile() as source, redirect_stdout(stdout), redirect_stderr(stderr):
                source.write(b"fictitious input")
                source.seek(0)
                os.dup2(source.fileno(), 0)
                self.stdin_identity = os.fstat(0)
                code = harnesswrap.main(
                    verb, words, python=sys.executable if verb in {"boards", "turns-browser"} else "/example/python",
                    release_copy=self.current, browser_current=self.browser_current,
                    root=self.uid, geteuid=lambda: self.uid if uid is None else uid, execve=self.exec,
                )
        finally:
            os.dup2(saved, 0)
            os.close(saved)
            os.chdir(self.saved_cwd)
        return code, stdout.getvalue(), stderr.getvalue()

    def refuse(self, verb: str, words: tuple[str, ...], *, absent: str = "", uid: int | None = None) -> None:
        code, stdout, stderr = self.invoke(verb, words, uid=uid)
        self.assertEqual((code, stdout), (2, ""))
        self.assertEqual(len(stderr.splitlines()), 1)
        self.assertTrue(stderr.startswith(f"gideon-dev-{verb}: "), stderr)
        self.assertIn(" Fix: ", stderr)
        if absent:
            self.assertNotIn(absent, stderr)
        self.exec.assert_not_called()

    def test_boards_exact_vectors_environment_and_isolated_verifier(self) -> None:
        directory = browser_tree(self.tree, self.browser_current)
        words = ("gideon-overview", "--trust-ca", "--width", "1234", "gideon-corpus")
        with patch.object(subprocess, "run", wraps=subprocess.run) as verify:
            self.assertEqual(self.invoke("boards", words), (0, "", ""))
        verify.assert_called_once_with(
            [sys.executable, "-I", str(self.tree / harnesswrap.PROGRAM), "verify",
             str(self.tree / harnesswrap.LOCK), str(directory)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=harnesswrap.CHILD_ENV, timeout=harnesswrap._VERIFY_TIMEOUT, check=False,
        )
        self.exec.assert_called_once_with(
            sys.executable, (sys.executable, "-B", "-s", "-m", "tools.boards", "--images", *words),
            {**harnesswrap.CHILD_ENV, "PYTHONPATH": str(directory / "packages"),
             "PLAYWRIGHT_BROWSERS_PATH": str(directory / "browsers"),
             "PLAYWRIGHT_NODEJS_PATH": str(browserenv.LAUNCHER)},
        )

    def test_browser_turns_pass_cases_only_by_stdin(self) -> None:
        directory = browser_tree(self.tree, self.browser_current)
        words = ("--case", "first", "--case", "second", "--repeat", "123", "--force",
                 "--dry-run", "--trust-ca", "--beside")

        def record(path: str, argv: tuple[str, ...], env: dict[str, str]) -> None:
            self.assertEqual(os.fstat(0), self.stdin_identity)
            self.assertEqual(os.read(0, 100), b"fictitious input")
            self.assertEqual(path, sys.executable)
            self.assertEqual(argv, (path, "-B", "-s", "-m", "tools.turns", "--browser", "--images", *words, "-"))
            self.assertEqual(env, {
                **harnesswrap.CHILD_ENV, "PYTHONPATH": str(directory / "packages"),
                "PLAYWRIGHT_BROWSERS_PATH": str(directory / "browsers"),
                "PLAYWRIGHT_NODEJS_PATH": str(browserenv.LAUNCHER),
            })

        self.exec.side_effect = record
        self.assertEqual(self.invoke("turns-browser", words), (0, "", ""))
        self.exec.assert_called_once()

    def test_browser_turns_refuse_before_verification_or_exec(self) -> None:
        with patch.object(subprocess, "run") as verify:
            for words in (
                ("--out", "example"), ("--stack", "production"), ("--answers",), ("--stream",),
                ("--service",), ("--model", "general"), ("--concurrent", "1"), ("--unfiltered",),
                ("--case", "bad/path"), ("--case", "a" * 129), ("--case", "-flag"), ("--case", ""),
                ("--repeat", "1", "--repeat", "2"), ("--repeat", "1234"), ("--repeat", "١"),
                ("--repeat=1",), ("--force", "--force"), ("--browser",), ("--images",),
                ("--",), ("-",), ("file",), ("example/private",),
            ):
                with self.subTest(words=words):
                    self.refuse("turns-browser", words)
            verify.assert_not_called()

    def test_boards_grammar_before_verification(self) -> None:
        uid = next(iter(inventory.LISTED_BOARDS))
        with patch.object(subprocess, "run") as verify:
            for words in (
                (uid, uid), (uid + "suffix",), ("prefix" + uid,), ("stored-only",), ("",), ("/example",),
                ("--width", "012"), ("--width", "12"), ("--width", "12345"), ("--width", "١٢٣"),
                ("--width", "123", "--width", "234"), ("--trust-ca", "--trust-ca"), ("--width=123",),
                ("--out", "private"), ("--images",), ("--browser",), ("--stack", "production"), ("-",),
                *((name,) for name in inventory.WITHHELD_BOARDS),
            ):
                with self.subTest(words=words):
                    self.refuse("boards", words)
            verify.assert_not_called()

    def test_boards_rejects_unsafe_release_inputs_before_verification(self) -> None:
        browser_tree(self.tree, self.browser_current)
        with patch.object(subprocess, "run") as verify:
            for relative in (harnesswrap.LOCK, harnesswrap.PROGRAM, harnesswrap.VERBS["boards"].entrypoint):
                path = self.tree / relative
                saved = path.rename(path.with_suffix(".saved"))
                self.refuse("boards", ())
                path.symlink_to(saved)
                self.refuse("boards", ())
                path.unlink()
                saved.rename(path)
                path.chmod(0o666)
                self.refuse("boards", ())
                path.chmod(0o644)
            verify.assert_not_called()

    def test_boards_rejects_another_digest_unsafe_home_and_non_link(self) -> None:
        directory = browser_tree(self.tree, self.browser_current)
        with patch.object(subprocess, "run") as verify:
            self.browser_current.parent.chmod(0o777)
            self.refuse("boards", ())
            self.browser_current.parent.chmod(0o755)
            self.browser_current.unlink()
            self.browser_current.write_text(directory.name)
            self.refuse("boards", ())
            self.browser_current.unlink()
            self.browser_current.symlink_to(directory)
            lock = self.tree / harnesswrap.LOCK
            lock.write_bytes(lock.read_bytes() + b"\n")
            self.refuse("boards", ())
            verify.assert_not_called()

    def test_boards_verifies_bytes_members_links_and_ownership(self) -> None:
        directory = browser_tree(self.tree, self.browser_current)
        package = directory / "packages/sample.py"
        package.write_bytes(b"change")
        self.refuse("boards", ())
        package.unlink()
        self.refuse("boards", ())
        extra = package.with_name("extra.py")
        extra.write_bytes(b"sample")
        package.symlink_to(extra.name)
        self.refuse("boards", ())
        package.unlink()
        package.write_bytes(b"sample")
        self.refuse("boards", ())
        extra.unlink()
        program = self.tree / harnesswrap.PROGRAM
        program.write_text(program.read_text().replace(f"root={self.uid})", f"root={self.uid + 1})"))
        self.refuse("boards", ())

    def test_boards_verification_is_bounded_and_fails_closed(self) -> None:
        browser_tree(self.tree, self.browser_current)
        for error in (subprocess.TimeoutExpired("example", 1), OSError("example")):
            with patch.object(subprocess, "run", side_effect=error):
                code, stdout, stderr = self.invoke("boards", ())
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn("sudo /usr/local/sbin/gideon-dev-host-provision --only browser-env", stderr)
                self.exec.assert_not_called()

    def test_exact_vectors_environment_directory_and_stdin(self) -> None:
        for verb, (words, expected, passes) in FORMS.items():
            with self.subTest(verb=verb):
                def record(path, argv, env, expected=expected, passes=passes):
                    self.assertEqual(path, "/example/python")
                    self.assertEqual(argv, (path, "-B", "-s", "-m", *expected))
                    self.assertEqual(env, {
                        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8",
                        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "GIDEON_SESSION_WRAPPER": "1",
                    })
                    self.assertEqual(Path.cwd(), self.tree)
                    if passes:
                        self.assertEqual(os.fstat(0), self.stdin_identity)
                    self.assertEqual(os.read(0, 100), b"fictitious input" if passes else b"")
                self.exec.side_effect = record
                with patch.dict(os.environ, {"PYTHONPATH": "/example/hostile", "PATH": "/example/hostile"}):
                    self.assertEqual(self.invoke(verb, words), (0, "", ""))
                self.exec.assert_called_once()

    def test_optional_stdin_and_permitted_valued_words(self) -> None:
        generation = "caselaw__corpus-2030-01-02__fictional"
        for verb, words, expected, passes in (
            ("judgments-holes", ("--run", RUN_ID, "--prior", "core"), (), False),
            ("eval-pair", ("--run", RUN_ID, "--against", OTHER_ID),
             ("eval", "pair", "--run", RUN_ID, "--against", OTHER_ID), False),
            ("eval-run", ("--slice", "judgments", "--instruction", RELEASE_INSTRUCTION), (), False),
            ("eval-run", ("--slice", "judgments", "--assessed"),
             ("eval", "run", "--slice", "judgments", "--assessed", "-"), True),
            ("eval-run", ("--slice", "judgments", "--slice", "extraction", "--kind", "smoke",
                          "--force", "--decision", "--against", RUN_ID, "--width", "123",
                          "--baseline", cli.BASELINE_CHOICES[0], "--override", "fictional=1",
                          "--override", "fictional_word=true", "--thinking-budget", "off",
                          "--sampling", SAMPLING_IDS[0], "--generation", generation, "--unsigned", "--tuning"),
             (), False),
            ("turns", ("--service", "--model", "legal", "--unfiltered", "--no-instruction", "--stream",
                       "--repeat", "123", "--concurrent", "2", "--force", "--dry-run", "--answers"),
             (), True),
        ):
            with self.subTest(verb=verb, words=words):
                spec = harnesswrap.VERBS[verb]
                fixed = expected or (*spec.fixed_words, *words, *(("-",) if verb == "turns" else ()))
                def record(path, argv, env, spec=spec, fixed=fixed, passes=passes):
                    self.assertEqual(argv, (path, "-B", "-s", "-m", spec.module, *fixed))
                    self.assertEqual(os.read(0, 100), b"fictitious input" if passes else b"")
                self.exec.side_effect = record
                self.assertEqual(self.invoke(verb, words), (0, "", ""))
                self.exec.assert_called_once()

    def test_non_root_and_paths_in_every_position(self) -> None:
        path = "/example/private-file"
        for verb, (words, _, _) in FORMS.items():
            self.refuse(verb, words, uid=self.uid + 1)
            for index in range(len(words) + 1):
                with self.subTest(verb=verb, index=index):
                    self.refuse(verb, words[:index] + (path,) + words[index + 1:], absent=path)

    def test_instruction_refuses_bad_words_and_repetition_before_exec(self) -> None:
        for value in BAD_INSTRUCTIONS:
            with self.subTest(value=value):
                self.refuse("eval-run", ("--instruction", value))
        self.refuse("eval-run", ("--instruction", RELEASE_INSTRUCTION) * 2)

    def test_disallowed_words_and_kinds(self) -> None:
        for verb in FORMS:
            for word in ("--stack", "--set", "--kept", "--out", "--browser", "--trust-ca", "--beside",
                         "--challenger", "--fictional-flag=value", "fictional-positional"):
                with self.subTest(verb=verb, word=word):
                    self.refuse(verb, (word,), absent=word)
            if verb != "eval-run":
                self.refuse(verb, ("--keep",))
            self.refuse(verb, ("--first",))
        for kind in ("nightly", "weekly-off", "candidate"):
            self.refuse("eval-run", ("--kind", kind), absent=kind)

    def test_valued_flags_require_separate_safe_words(self) -> None:
        for verb, spec in harnesswrap.VERBS.items():
            for flag in spec.valued_flags:
                for value in ("", "--fictional-option", "/example/private-file"):
                    with self.subTest(verb=verb, flag=flag, value=value):
                        self.refuse(verb, (flag, value), absent=value)
                self.refuse(verb, (flag + "=fictional",), absent=flag + "=fictional")
            for flag in spec.switches - spec.repeatable_flags:
                self.refuse(verb, (flag, flag))
        for verb, flag in (("eval-run", "--width"), ("eval-run", "--thinking-budget"),
                           ("turns", "--repeat"), ("turns", "--concurrent")):
            self.refuse(verb, (flag, "١٢"), absent="١٢")
            self.refuse(verb, (flag, "123456789"), absent="123456789")
        for value in ('example=/example/private', 'example="fictional"', "example=[1,2]"):
            self.refuse("eval-run", ("--override", value), absent=value)
        self.refuse("eval-run", ("--ranked", "--assessed"))
        self.refuse("turns", ("--case", "x" * 129), absent="x" * 129)
        self.refuse("turns", ("--case", "-fictional"), absent="-fictional")
        self.refuse("eval-reference", ("--run", RUN_ID, "--run", OTHER_ID), absent=OTHER_ID)
        self.refuse("eval-run", ("--against", RUN_ID, "--against", OTHER_ID), absent=OTHER_ID)

    def test_home_words_are_checked_before_opening_the_copy(self) -> None:
        with patch.object(harnesswrap, "_linked_tree") as copy:
            for verb in ("eval-cross-judge", "panel-packets", "panel-intake"):
                words = FORMS[verb][0]
                for flag in ("--kept", "--out", "--first"):
                    self.refuse(verb, (*words, flag, "fictional"))
                self.refuse(verb, (f"{words[0]}={words[1]}", *words[2:]))
                self.refuse(verb, (*words, *words[:2]))
                self.refuse(verb, (*words, "fictional"))
            for verb in ("eval-cross-judge", "judgments-holes", "panel-packets"):
                for value in (RUN_ID.upper(), "part/" + RUN_ID, RUN_ID[:-1]):
                    self.refuse(verb, ("--run", value), absent=value)
            for value in ("owner", "owner/name/extra", "/name", "owner/", "../name", "owner/..", "owner/name\n"):
                self.refuse("eval-cross-judge", ("--judge", value), absent=value)
            self.refuse("eval-cross-judge", ("--self-agreement", "sampled-extra"))
            self.refuse("panel-packets", ("--reader", "CHU-attorney-0"))
            self.refuse("panel-packets", ("--home",))
            for verb, flag in (("panel-packets", "--first-packet"), ("panel-intake", "--packet")):
                for value in (DIGEST.upper(), DIGEST[:-1], DIGEST + "a"):
                    self.refuse(verb, (flag, value))
            for verb, flag in (("eval-cross-judge", "--seed"), ("judgments-holes", "--seed"), ("panel-packets", "--seed"),
                               ("panel-packets", "--random"), ("panel-packets", "--enriched")):
                for value in ("12345678901", "١٢", "1x"):
                    self.refuse(verb, (flag, value))
            copy.assert_not_called()

    def test_grading_refuses_person_forms_and_bad_words_before_opening_the_copy(self) -> None:
        words = FORMS["judgments-holes"][0]
        with patch.object(harnesswrap, "_linked_tree") as copy:
            for extra in (
                ("--out", "fictional"), ("--holes-only",), ("--enter-core", "fictional"), ("--remove", "core"),
                ("--prior", "core"), ("--seed", "1"), (f"--run={RUN_ID}",),
            ):
                with self.subTest(extra=extra):
                    self.refuse("judgments-holes", (*words, *extra))
            for prior in ("CORE", "corex", "xcore", DIGEST.upper(), DIGEST[:-1], DIGEST + "a", DIGEST + "\n"):
                with self.subTest(prior=prior):
                    self.refuse("judgments-holes", ("--run", RUN_ID, "--prior", prior))
            copy.assert_not_called()

    def test_copy_refusals_and_exec_failure(self) -> None:
        self.current.unlink()
        archive = self.home / "release-example"
        self.tree.rename(archive)
        self.current.symlink_to(archive.name)
        self.refuse("engine-verify", ())
        self.current.unlink()
        archive.rename(self.tree)
        self.current.write_text("example")
        self.refuse("engine-verify", ())
        self.current.unlink()
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory) / "tree-outside"
            shutil.copytree(self.tree, outside)
            self.current.symlink_to(outside)
            self.refuse("engine-verify", ())
            self.current.unlink()
        self.current.symlink_to(self.tree.name)
        marker = self.tree / releasetag.MARKER
        original = marker.read_text()
        marker.unlink()
        self.refuse("engine-verify", ())
        marker.write_text(original)
        marker.chmod(0o644)
        entry = self.tree / "gideon/__main__.py"
        entry.unlink()
        entry.symlink_to(marker)
        self.refuse("engine-verify", ())
        entry.unlink()
        entry.write_text("")
        entry.chmod(0o644)
        self.tree.chmod(0o777)
        self.refuse("engine-verify", ())
        self.tree.chmod(0o755)
        self.exec.side_effect = OSError("fictitious private failure")
        code, stdout, stderr = self.invoke("engine-verify", ())
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(len(stderr.splitlines()), 1)
        self.assertIn(" Fix: ", stderr)
        self.assertNotIn("fictitious private failure", stderr)


class GrammarCoupling(unittest.TestCase):
    def test_board_inventory_and_environment_paths(self) -> None:
        pattern = harnesswrap.VERBS["boards"].positional
        assert pattern is not None
        self.assertEqual(set(pattern.pattern.split("|")), inventory.LISTED_BOARDS)
        self.assertEqual(harnesswrap.CURRENT, browserenv.CURRENT)
        self.assertEqual(harnesswrap.LAUNCHER, browserenv.LAUNCHER)
        self.assertEqual(harnesswrap.PYTHON, browserenv.PYTHON)
        self.assertEqual(harnesswrap.LOCK, browserenv.LOCK.relative_to(browserenv.PROGRAM.parents[2]))
        self.assertEqual(harnesswrap.PROGRAM, browserenv.PROGRAM.relative_to(browserenv.PROGRAM.parents[2]))

    def test_home_grammars(self) -> None:
        judge = harnesswrap.VERBS["eval-cross-judge"]
        packets = harnesswrap.VERBS["panel-packets"]
        self.assertEqual(judge.valued_flags["--judge"], HF_REPO)
        self.assertEqual(packets.valued_flags["--reader"], ATTORNEY_ROLE_PATTERN)
        for verb, spec in harnesswrap.VERBS.items():
            self.assertEqual(spec.slash_flags, {"--judge"} if verb == "eval-cross-judge" else set())
            if "--run" in spec.valued_flags:
                self.assertEqual(spec.valued_flags["--run"], kepthome._RUN_ID)

    def test_sibling_grammars(self) -> None:
        for verb in ("eval-run", "turns"):
            production, sibling = harnesswrap.VERBS[verb], siblingtree.VERBS[verb]
            excluded = {"--unfiltered", "--no-instruction"} if verb == "turns" else set()
            self.assertEqual(sibling.switches, production.switches - excluded)
            self.assertEqual(sibling.repeatable_flags, production.repeatable_flags)
            self.assertEqual(sibling.stdin_flags, production.stdin_flags)
            self.assertEqual(sibling.passes_stdin, production.passes_stdin)
            self.assertEqual(sibling.valued_flags.keys(), production.valued_flags.keys() | {"--over"})
            for flag, rule in production.valued_flags.items():
                expected = rule.pattern + "|candidate" if flag == "--kind" else rule.pattern
                self.assertEqual(sibling.valued_flags[flag].pattern, expected)
        sample = siblingtree.VERBS["sample-build"]
        self.assertEqual(sample.switches, {"--promote"})
        self.assertEqual(sample.valued_flags, {"--over": siblingtree.SLUG_RE, "--lockfile": LABEL})
        self.assertEqual(sample.repeatable_flags | sample.stdin_flags, set())
        self.assertFalse(sample.passes_stdin)
        for verb in ("eval-run", "turns", "sample-build"):
            sibling = siblingtree.VERBS[verb]
            self.assertEqual(sibling.valued_flags["--over"], siblingtree.SLUG_RE)
            self.assertEqual(sibling.positionals, ())
        probe = siblingtree.VERBS["program"]
        self.assertEqual(probe.switches | probe.repeatable_flags | probe.stdin_flags, set())
        self.assertEqual(probe.valued_flags, {})
        self.assertEqual(len(probe.positionals), 1)
        self.assertTrue(probe.passes_stdin)
        parser = cli.build_parser()
        for kind in siblingtree.VERBS["eval-run"].valued_flags["--kind"].pattern.split("|"):
            self.assertEqual(parser.parse_args(["eval", "run", "--stack", "ci", "--kind", kind]).kind, kind)
        for model in siblingtree.VERBS["turns"].valued_flags["--model"].pattern.split("|"):
            self.assertEqual(turns_cli._parser().parse_args(["--stack", "ci", "--model", model, "-"]).model, model)
        label = "corpus-2030-01-02"
        self.assertEqual(parser.parse_args(["index", "build", "caselaw", "--sample", "--lockfile", label]).lockfile,
                         label)

    def test_instruction_grammar_matches_the_registry(self) -> None:
        pattern = harnesswrap.VERBS["eval-run"].valued_flags["--instruction"]
        self.assertEqual(pattern.pattern, INSTRUCTION_PATTERN.pattern)
        for version in INSTRUCTION_IDS:
            self.assertIsNotNone(pattern.fullmatch(version))

    def test_owner_grammars(self) -> None:
        rules = harnesswrap.VERBS["eval-run"].valued_flags
        for flag, choices in (("--baseline", cli.BASELINE_CHOICES), ("--sampling", SAMPLING_IDS)):
            self.assertEqual(set(rules[flag].pattern.split("|")), set(choices))
        self.assertEqual(rules["--generation"].pattern, GENERATION_PATTERN)
        self.assertEqual(harnesswrap.VERBS["turns"].valued_flags["--case"].pattern, cases._ID.pattern)
        self.assertEqual(set(rules["--kind"].pattern.split("|")), {"manual", "smoke"})
        parser = cli.build_parser()
        for kind in ("manual", "smoke"):
            self.assertEqual(parser.parse_args(["eval", "run", "--kind", kind]).kind, kind)
        for name in command.SLICE_RUNNERS:
            self.assertIsNotNone(rules["--slice"].fullmatch(name))

    def test_marker_and_standard_library(self) -> None:
        for name in (harnesswrap.MARKER, siblingtree.MARKER, devwrappers.MARKER):
            self.assertEqual(name, releasetag.MARKER)
        for node in ast.walk(ast.parse(Path(harnesswrap.__file__).read_text())):
            if isinstance(node, ast.Import):
                for imported in node.names:
                    self.assertIn(imported.name.split(".")[0], sys.stdlib_module_names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                self.assertIn((node.module or "").split(".")[0], sys.stdlib_module_names)
