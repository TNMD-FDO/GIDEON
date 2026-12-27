"""The standalone harness arguments, copy boundary and process replacement."""

import ast
import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from gideon import cli
from gideon.evaluation import command
from gideon.evaluation.turns import cases
from gideon.host import harnesswrap, releasetag, siblingtree
from gideon.host.corpus.lockfile import LABEL
from gideon.host.render.worker import GENERATION_PATTERN
from gideon.host.steps import devwrappers
from gideon.turn.research import (
    INSTRUCTION,
    INSTRUCTION_IDS,
    INSTRUCTION_PATTERN,
    RESEARCH_CONFIG,
    SAMPLING_IDS,
)
from tools.turns import cli as turns_cli

RELEASE_INSTRUCTION = str(RESEARCH_CONFIG[INSTRUCTION])
BAD_INSTRUCTIONS = (
    "legal-instruction/a@1", "-legal-instruction@1", "legal-instruction-A@1", "legal-instruction a@1",
    "legal-instruction@0", "legal-instruction@1000", "legal-instruction-a-b-c-d-e@1", "",
)

RUN_ID = "12345678-1234-1234-1234-123456789abc"
OTHER_ID = "abcdefab-1234-1234-1234-123456789abc"
FORMS = {
    "engine-verify": ((), ("gideon", "engine", "verify"), False),
    "eval-pair": (("--run", RUN_ID, "--against", OTHER_ID, "--assessed"),
                  ("gideon", "eval", "pair", "--run", RUN_ID, "--against", OTHER_ID, "--assessed", "-"), True),
    "eval-reference": (("--run", RUN_ID), ("gideon", "eval", "reference", "--print", "--run", RUN_ID), False),
    "eval-run": (("--slice", "judgments", "--kind", "manual", "--ranked"),
                 ("gideon", "eval", "run", "--slice", "judgments", "--kind", "manual", "--ranked", "-"), True),
    "turns": (("--case", "..", "--case", "example", "--answers"),
              ("tools.turns", "--case", "..", "--case", "example", "--answers", "-"), True),
}


class HarnessWrapper(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.tree = self.home / "tree-example"
        self.tree.mkdir()
        self.current = self.home / "current"
        self.current.symlink_to(self.tree.name)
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
                    verb, words, python="/example/python", release_copy=self.current,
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
            for word in ("--stack", "--set", "--keep", "--out", "--browser", "--trust-ca", "--beside",
                         "--challenger", "--fictional-flag=value", "fictional-positional"):
                with self.subTest(verb=verb, word=word):
                    self.refuse(verb, (word,), absent=word)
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
    def test_sibling_grammars(self) -> None:
        for verb in ("eval-run", "turns"):
            production, sibling = harnesswrap.VERBS[verb], siblingtree.VERBS[verb]
            self.assertEqual(sibling.switches, production.switches - {"--unfiltered", "--no-instruction"})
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
