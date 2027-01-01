"""The recorded CLI surface, with `backup drill` beside it.

``--help`` lists every command group, and every stub prints "not
implemented" and exits non-zero. A bare invocation opens the terminal menu
or prints the start screen. Every stub names where it lands.
"""

import argparse
import contextlib
import io
import os
import re
import sys
import tempfile
import unittest
from functools import partial
from pathlib import Path
from typing import cast
from unittest.mock import patch

import test_drillretry
import test_importwalk
import test_install
import test_matterhold
import test_matterimport
import test_restore
import test_upgrade
from forms_harness import host_without_units
from test_style import (
    FakeTerminal,
    Screen,
    assert_safe_screen,
    drawn_output,
    sgr_codes,
    strip_sgr,
)

from gideon.cli import (
    _FOREIGN_STDOUT_COMMANDS,
    _ROTATION_CLASS_PHRASES,
    BASELINE_CHOICES,
    _label_stub_groups,
    _stub,
    build_parser,
    main,
)
from gideon.evaluation import cross_judge, keeping, self_agreement
from gideon.evaluation.baselines import BASELINES
from gideon.host import (
    backup,
    drill,
    drillretry,
    install,
    matterimport,
    report,
    restore,
    sysio,
    upgrade,
)
from gideon.host.index.generations import COLLECTIONS
from gideon.host.secrets import ROTATABLE_CLASSES, SECRET_REGISTRY, SUPPLIED_NAMES
from gideon.host.startscreen import SITUATIONS, start_screen
from gideon.host.steps import STEPS
from gideon.host.style import LiveRun
from gideon.host.tree import START_HERE_CARD
from gideon.turn.research import INSTRUCTION_IDS, SAMPLING_IDS

TOP_LEVEL = [
    "host", "render", "apply", "preflight", "install", "upgrade", "uninstall", "tls",
    "users", "matters", "secrets", "engine", "worker", "models", "corpus", "index", "registry", "eval", "proposals", "feedback",
    "status", "logs", "backup", "archive", "restore", "audit", "tables", "retention", "window", "announcements", "alerts",
]

# Each stub with the phrase its help and refusal must carry: the slice it
# lands in, or the command's own words.
STUBS = [
    (["host", "gpu"], "escape hatch"),
    (["registry", "gc"], "no slice scheduled"),
]


def collapsed(text: str) -> str:
    """Argparse wraps help lines, so a phrase is searched with whitespace collapsed."""
    return " ".join(text.split())


def help_entries(text: str) -> dict[str, str]:
    """Read argparse's four-space subcommand entries and their wrapped lines."""
    entries: dict[str, str] = {}
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("    ") and len(line) > 4 and not line[4].isspace():
            current, _, summary = line.strip().partition(" ")
            entries[current] = collapsed(summary)
        elif line.startswith("     ") and current is not None:
            entries[current] = collapsed(f"{entries[current]} {line}")
        else:
            current = None
    return entries


class Start(unittest.TestCase):
    def test_bare_invocation_with_either_side_piped_prints_screen_without_reading(self) -> None:
        for input_terminal, output_terminal in ((False, False), (True, False), (False, True)):
            with self.subTest(input_terminal=input_terminal, output_terminal=output_terminal):
                stdin = io.StringIO("unread fixture input\n")
                out, err = io.StringIO(), io.StringIO()
                host = host_without_units()
                with (
                    patch("sys.stdin", stdin),
                    patch.object(stdin, "isatty", return_value=input_terminal),
                    patch.object(out, "isatty", return_value=output_terminal),
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                ):
                    code = main([], host=host)
                self.assertEqual(code, 0)
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(stdin.tell(), 0)
                self.assertEqual(out.getvalue(), f"{start_screen()}\n")
                self.assertEqual(host.calls, [])
        screen = out.getvalue()
        self.assertEqual(screen.splitlines()[2:5], [
            "An alert email arrived, or something looks wrong",
            "  gideon status",
            "  gideon logs <service>",
        ])
        commands = [line.strip() for line in screen.splitlines() if line.startswith("  gideon ")]
        root = Path(__file__).resolve().parent.parent
        self.assertEqual(
            commands[-1],
            f"gideon --help, and the start-here card at {root / START_HERE_CARD}",
        )
        self.assertIn("runs as root", screen)
        self.assertIn("at most once a sitting", collapsed(screen))

    def test_bare_invocation_with_both_sides_terminal_opens_the_menu(self) -> None:
        stdin = io.StringIO("1\nb\nq\n")
        out, err = io.StringIO(), io.StringIO()
        host = host_without_units()
        with (
            patch("sys.stdin", stdin),
            patch.object(stdin, "isatty", return_value=True),
            patch.object(out, "isatty", return_value=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main([], host=host)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("  1. gideon status\n  2. gideon logs <service>\n", out.getvalue())
        self.assertIn("Enter to run", out.getvalue())
        self.assertEqual(stdin.read(), "")
        self.assertEqual(host.calls, [])

    def test_start_screen_names_the_card_under_a_given_tree(self) -> None:
        root = Path("/tmp/fictitious-tree")
        screen = start_screen(root)
        self.assertIn(
            f"  gideon --help, and the start-here card at {root / START_HERE_CARD}",
            screen.splitlines(),
        )

    def test_situation_commands_parse_and_are_not_stubs(self) -> None:
        stub_paths = {" ".join(argv[:2]) for argv, _ in STUBS}
        for situation in SITUATIONS:
            for entry in situation.entries:
                with self.subTest(path=entry.path):
                    self.assertNotIn(entry.path, stub_paths)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
                        main([*entry.path.split(), "--help"])
                    self.assertEqual(ctx.exception.code, 0)


class Help(unittest.TestCase):
    def test_menu_purposes_fit_their_column(self) -> None:
        parser = build_parser()
        for situation in SITUATIONS:
            for entry in situation.entries:
                with self.subTest(path=entry.path):
                    purpose = parser.command_help(entry.path)
                    self.assertTrue(purpose.strip())
                    self.assertEqual(purpose.splitlines(), [purpose])
                    self.assertLessEqual(len(purpose), 48)

    def test_shortened_purposes_keep_the_full_description_in_command_help(self) -> None:
        for path, description in (
            ("status", "the box status: needs attention, waiting on you, at a glance, developer (the build box); "
             "needs root; read-only unless --record writes the count of pages as root"),
            ("logs", "Print GIDEON's log lines from the system journal for services and scheduled jobs. "
             "Needs root and writes nothing."),
            ("proposals", "read the improvement proposals; read-only report unless --record writes one count row as root"),
            ("feedback review", "Review kept rated turns one at a time at a terminal and write adopted questions "
             "to the candidates file. Needs root."),
            ("apply", "render → diff → recreate changed services → verify"),
        ):
            with self.subTest(path=path):
                out = io.StringIO()
                with (
                    patch.dict(os.environ, {"COLUMNS": "160"}),
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_,
                ):
                    main([*path.split(), "--help"])
                self.assertEqual(exit_.exception.code, 0)
                self.assertIn(description, collapsed(out.getvalue()))

    def test_secrets_rotate_help_lists_only_the_rotatable_names_by_class(self) -> None:
        self.assertEqual(set(_ROTATION_CLASS_PHRASES), set(ROTATABLE_CLASSES))
        out = io.StringIO()
        with (
            patch.dict("os.environ", {"COLUMNS": "64"}),
            contextlib.redirect_stdout(out),
            self.assertRaises(SystemExit) as ctx,
        ):
            main(["secrets", "rotate", "--help"])
        self.assertEqual(ctx.exception.code, 0)

        # Argparse can wrap a hyphenated word across lines.
        text = collapsed(re.sub(r"(?<=\w)-\n[ \t]+(?=\w)", "-", out.getvalue()))
        _, prefix, remaining = text.partition("the secret to rotate: ")
        self.assertTrue(prefix)
        for rotation in ROTATABLE_CLASSES:
            with self.subTest(rotation=rotation):
                names, phrase, remaining = remaining.partition(_ROTATION_CLASS_PHRASES[rotation])
                self.assertTrue(phrase)
                self.assertEqual(
                    tuple(names.strip().removeprefix(", ").split(", ")),
                    tuple(secret.name for secret in SECRET_REGISTRY if secret.rotation == rotation),
                )
        self.assertTrue(remaining.startswith(
            "; every other registry name refuses before any change, naming the office's path"
        ))
        words = set(re.findall(r"[\w-]+", text))
        self.assertIn("gideon_api_key", words)
        excluded = SUPPLIED_NAMES | {
            secret.name for secret in SECRET_REGISTRY if secret.rotation not in ROTATABLE_CLASSES
        }
        self.assertEqual(words & excluded, set())

    def test_logs_help_names_its_flags_root_requirement_and_grep_rule(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["logs", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        text = collapsed(out.getvalue())
        for phrase in (
            "<name> [<name> ...]", "--since <time>", "--follow", "--grep <pattern>",
            "--stack {ci,drill}", "Needs root and writes nothing.",
            "case-insensitive when the pattern is all lowercase",
        ):
            self.assertIn(phrase, text)

    def test_announcements_group_lists_sync(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["announcements", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(help_entries(out.getvalue()), {
            "sync": "synchronize frontend banners with the standing announcements",
        })

    def test_window_group_and_help(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["window", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(set(help_entries(out.getvalue())), {"set", "withdraw", "show"})
        for subcommand, expected in (
            ("set", ("--start", "--end", "office timezone")),
            ("withdraw", ("window withdraw",)),
            ("show", ("--note", "release note sentence")),
        ):
            with self.subTest(subcommand=subcommand):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
                    main(["window", subcommand, "--help"])
                self.assertEqual(ctx.exception.code, 0)
                for phrase in expected:
                    self.assertIn(phrase, collapsed(out.getvalue()))

    def test_archive_group_is_plain_and_push_help_is_reachable(self) -> None:
        top = io.StringIO()
        with contextlib.redirect_stdout(top), self.assertRaises(SystemExit) as ctx:
            main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(
            help_entries(top.getvalue())["archive"],
            "the source archive: what the releases pin, copied off the box",
        )
        group = io.StringIO()
        with contextlib.redirect_stdout(group), self.assertRaises(SystemExit) as ctx:
            main(["archive", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(set(help_entries(group.getvalue())), {"push"})
        command = io.StringIO()
        with contextlib.redirect_stdout(command), self.assertRaises(SystemExit) as ctx:
            main(["archive", "push", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        text = collapsed(command.getvalue())
        for phrase in ("pinned snapshot file", "lockfiles directory", "model revision", "hash", "record row", "build box alone"):
            self.assertIn(phrase, text)
        for output in (top.getvalue(), group.getvalue(), text):
            self.assertNotIn("archive (not implemented", output)
        self.assertNotIn("lands in", text)
        self.assertNotIn("not implemented", text)
        args = build_parser().parse_args(["archive", "push"])
        self.assertEqual(args.command_path, "archive push")
        self.assertIsNot(args.handler, _stub)

    def test_retention_sweep_help_names_its_work(self) -> None:
        group = io.StringIO()
        with contextlib.redirect_stdout(group), self.assertRaises(SystemExit) as ctx:
            main(["retention", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(help_entries(group.getvalue())["sweep"], "delete expired chats, their uploads, and feedback rows")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["retention", "sweep", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "chats idle past the office's retention",
            "the files their messages name",
            "feedback rows past that interval or left on a swept chat",
            "The next sweep also deletes feedback rows from a chat its user deleted.",
            "one audit row per swept chat",
            "The sweep also drops operational records older than a year and the frontend audit archives of that age.",
            "When a chat expires or its user deletes it, that night's sweep removes the chat's files "
            "from the search index.",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, help_text)
        self.assertNotIn("not implemented", help_text)
        self.assertNotIn("lands in", help_text)
        self.assertNotIn("the partition drop", help_text)

    def test_retention_group_has_no_landing(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(help_entries(out.getvalue())["retention"], "retention sweeps")

    def test_index_gc_help_names_the_hold_and_never_promoted_drop(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("drop retired generations past their hold, never-promoted ones at once", collapsed(out.getvalue()))

    def test_index_reseed_help_describes_the_snapshot_and_rollback(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "reseed", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "reads its users and roles only when it first starts on empty data",
            "Take a snapshot", "set the old data aside", "start the store empty",
            "restore its indices from the snapshot", "--rollback", "put the old data back",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, help_text)

    def test_index_retire_help_names_the_never_promoted_generation(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(help_entries(out.getvalue())["retire"], "retire a generation that was never promoted")

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "retire", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "gen", "generation to retire", "building, built, or failed generation",
            "index gc drops its index and vectors", "both stores stand until the next gc",
            "live generation retires only when another is promoted",
            "name ending in __sample targets the CI sibling",
            "Run again on a retired generation to confirm it",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, help_text)

    def test_index_promote_help_names_the_built_generation(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("switch serving to a built generation", collapsed(out.getvalue()))

    def test_index_promote_stack_is_optional_and_selects_the_matters_stores(self) -> None:
        self.assert_stack_selection("promote")

    def test_index_promote_unattended_is_the_matters_timer_form(self) -> None:
        parser = build_parser()
        tokens = ["index", "promote", "matters__m1__fictitious-space"]
        self.assertFalse(parser.parse_args(tokens).unattended)
        args = parser.parse_args([*tokens, "--unattended", "--stack", "ci"])
        self.assertTrue(args.unattended)
        self.assertEqual((args.gen, args.stack), (tokens[2], "ci"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "promote", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "--unattended", "release's matters generation only", "exit 0 while a fill or another command is running",
            "never retry a failed fill",
        ):
            self.assertIn(phrase, help_text)

    def test_index_retire_stack_selects_the_matters_record(self) -> None:
        self.assert_stack_selection("retire")

    def assert_stack_selection(self, command: str) -> None:
        parser = build_parser()
        name = "matters__m1__fictitious-space"
        for stack in (None, "production", "ci"):
            tokens = ["index", command, name]
            if stack is not None:
                tokens.extend(["--stack", stack])
            with self.subTest(stack=stack):
                args = parser.parse_args(tokens)
                self.assertEqual((args.gen, args.stack, args.command_path), (name, stack, f"index {command}"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", command, "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        self.assertIn("--stack {production,ci}", help_text)
        self.assertIn("select the record", help_text)
        self.assertIn("matters", help_text)
        self.assertIn("__sample", help_text)

    def test_lists_every_top_level_command(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        for name in TOP_LEVEL:
            self.assertIn(name, out.getvalue())

    def test_upgrade_help_lists_disruption_acknowledgment(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["upgrade", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        self.assertIn("--acknowledge-disruption", help_text)
        self.assertIn(
            "pass the disruption acknowledgment to the new release's host provision",
            help_text,
        )

    def test_uninstall_help_names_purge_scope(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["uninstall", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        self.assertIn("--purge", help_text)
        self.assertIn("remove /etc/gideon, GIDEON's /data directories, and its volumes", help_text)
        self.assertIn("never /data itself", help_text)

    def test_corpus_help_names_the_watch(self) -> None:
        group = io.StringIO()
        with contextlib.redirect_stdout(group), self.assertRaises(SystemExit) as ctx:
            main(["corpus", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("upstream watch", group.getvalue())
        self.assertIn("watch", help_entries(group.getvalue()))

        command = io.StringIO()
        with contextlib.redirect_stdout(command), self.assertRaises(SystemExit) as ctx:
            main(["corpus", "watch", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("fetches no corpus file", command.getvalue().lower())
        self.assertIn("weekly timer", command.getvalue())

    def test_eval_help_names_the_set_and_slice_contract(self) -> None:
        group = io.StringIO()
        with contextlib.redirect_stdout(group), self.assertRaises(SystemExit) as ctx:
            main(["eval", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("run the eval suites", group.getvalue())

        command = io.StringIO()
        with contextlib.redirect_stdout(command), self.assertRaises(SystemExit) as ctx:
            main(["eval", "run", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--slice NAME", command.getvalue())
        self.assertIn("--stack {production,ci}", command.getvalue())
        self.assertIn("--kind {manual,smoke,nightly,candidate,weekly-off}", command.getvalue())
        self.assertIn("--set DIR", command.getvalue())
        self.assertIn("--ranked FILE|-", command.getvalue())
        choices = "{" + ",".join(BASELINES) + "}"
        self.assertIn(f"--baseline {choices}", command.getvalue())
        self.assertIn("--generation NAME", command.getvalue())
        self.assertIn("frozen slice to run", command.getvalue())
        self.assertIn("eval set version directory", command.getvalue())
        self.assertIn(
            "run the turns against the standing CI sibling instead of production",
            collapsed(command.getvalue()),
        )
        self.assertIn("the word the run's record carries for its purpose", command.getvalue())
        run_help = collapsed(command.getvalue())
        self.assertIn("Candidate records a full release candidate run on the CI sibling and runs its own list.", run_help)
        self.assertIn(
            "Weekly-off runs its own list on the weekend and records the shipped configuration and each Off arm. "
            "Only the shipped configuration gates the run.",
            run_help,
        )
        self.assertIn("For a kind with its own list, the names narrow that list.", run_help)
        self.assertIn("--ranked FILE|- ranked-list JSONL file or - for standard input, to score in place of calling /turn", run_help)
        self.assertIn("--assessed FILE|- model assessor's grades for the judgments report, from a file or - for standard input", run_help)
        self.assertIn(
            f"--baseline {choices} off runs with every model-driven stage off. "
            "plan-off runs with only the query plan off. plan-on runs with the query plan on. "
            "With rerank-off, both rerank stages are off and the floor is zero. "
            "With floor-0, only the abstention floor is set to zero. "
            "With rescore-off, only the dense search rescore is off.",
            run_help,
        )
        self.assertIn(
            "--override KEY=VALUE set one retrieval setting for this run; "
            "repeat for more, each laid over --baseline's settings",
            run_help,
        )
        self.assertIn(
            "--thinking-budget <n>|off run through /turn with the generator's reasoning bounded to this many tokens, or off",
            run_help,
        )
        self.assertIn(
            "--sampling <id> run through /turn with Legal's answer and repair calls sampling at this named set",
            run_help,
        )
        self.assertIn(
            "--instruction <id> run through /turn with Legal's answer and repair calls written from this named version of Legal's instruction",
            run_help,
        )
        self.assertIn("--unsigned also run the slice's unsigned cases, marked and counted in no gate", run_help)
        self.assertIn("--tuning run the tuning cases alone; a held-out case is never read", run_help)
        self.assertIn(
            "--generation NAME index generation to score. With /turn, "
            "NAME is a built or live generation of the selected stack, sent by name",
            run_help,
        )
        self.assertIn(
            "--keep [FILE] keep the run's graded answers in the box's root-only home by run id, "
            "or give an absolute path for a new root-only file outside backup roots and every checkout. "
            "Use one slice: research-qa-synthesis, research-qa-trap or research-qa-poisoned-premise "
            "with --kind manual or --kind candidate --stack ci.",
            run_help,
        )
        self.assertIn("Nightly waits for a held engine and stops at 06:00.", run_help)
        self.assertIn(
            "--decision a decision run: five repeats paired against --against's recorded run",
            run_help,
        )
        self.assertIn("--force start outside the window, recorded on the run row", run_help)
        self.assertIn("--against ID recorded run a --decision run pairs against", run_help)
        self.assertIn(
            "--challenger run the committed configuration experiment beside the release's configuration on the CI sibling",
            run_help,
        )

        reference = io.StringIO()
        with contextlib.redirect_stdout(reference), self.assertRaises(SystemExit) as ctx:
            main(["eval", "reference", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("--run ID", reference.getvalue())
        self.assertIn("recorded evaluation run id", reference.getvalue())
        self.assertIn("--print", reference.getvalue())

    def test_eval_pair_help_explains_the_read_only_comparison(self) -> None:
        group = io.StringIO()
        with contextlib.redirect_stdout(group), self.assertRaises(SystemExit) as ctx:
            main(["eval", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        entries = help_entries(group.getvalue())
        self.assertIn("compare two recorded judgments runs on retrieval metrics", entries["pair"])
        self.assertIn("Writes nothing and gives no pass or fail.", entries["pair"])
        self.assertEqual(list(entries).index("pair"), list(entries).index("reference") + 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["eval", "pair", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "--run <run id>", "--against <run id>", "--assessed <file>|-", "paired verdict", "from a file or - for standard input",
            "unjudged top-ten passages and lost gold", "writes nothing", "gives no pass or fail",
        ):
            self.assertIn(phrase, help_text)
        for text in (entries["pair"], help_text):
            self.assertRegex(text, r"two arms of recorded research-\s?qa-\s?synthesis runs on the judge's grades")
        self.assertNotRegex(entries["pair"] + help_text, r"(?i)\b(?:ADR[- ]?\d+|spec(?: section)? \d+)|§")

    def test_wrapper_internal_error_contains_only_the_type(self) -> None:
        from gideon.host.cli import _guarded

        sentinel = "fictitious private exception"
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                error = io.StringIO()
                environment = {report.GIDEON_SESSION_WRAPPER: "1"} if wrapped else {}
                with patch.dict(os.environ, environment, clear=True), contextlib.redirect_stderr(error):
                    def fail(args: argparse.Namespace) -> int:
                        raise RuntimeError(sentinel)

                    self.assertEqual(_guarded("eval pair", fail, argparse.Namespace()), 1)
                self.assertEqual(len(error.getvalue().splitlines()), 1)
                self.assertIn("RuntimeError", error.getvalue())
                self.assertEqual(sentinel in error.getvalue(), not wrapped)

    def test_eval_cross_judge_help_lists_the_form_after_pair(self) -> None:
        group = io.StringIO()
        with contextlib.redirect_stdout(group), self.assertRaises(SystemExit) as ctx:
            main(["eval", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        entries = help_entries(group.getvalue())
        self.assertEqual(entries["cross-judge"], "grade kept answers with the running judge")
        self.assertEqual(list(entries).index("cross-judge"), list(entries).index("pair") + 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["eval", "cross-judge", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        self.assertIn("Grade kept answers as root and compare the two judges' grades.", help_text)
        self.assertIn("Without --kept, read the run's kept answers from the box's root-only home.", help_text)
        self.assertIn("Omit --kept to read the run's kept answers from the box's root-only home", help_text)
        for name in cross_judge.SLICES:
            self.assertEqual(help_text.count(name), 1, help_text)
        self.assertIn("For synthesis, use --self-agreement with --seed", help_text)
        for phrase in (
            "--run <run id>", "--kept <file>", "--judge <repository>", "--rehearsal", "--force",
            "--close verify and remove the kept file", "without recording",
            f"--self-agreement {{{','.join(self_agreement.DECODINGS)}}}", "--seed <int>", "never 0",
            "regrade with the generator that wrote the kept answers", "shipped settings or sampling every grading",
        ):
            self.assertIn(phrase, help_text)

    def test_keep_accepts_a_bare_flag_or_a_file(self) -> None:
        parser = build_parser()
        for words, expected in (([], None), (["--keep"], keeping.KEEP_HOME), (["--keep", "/fictional"], "/fictional")):
            args = parser.parse_args(["eval", "run", *words, "--force"])
            self.assertEqual(args.keep, expected)
            self.assertTrue(args.force)

    def test_eval_baseline_choices_follow_the_closed_registry(self) -> None:
        parser = build_parser()
        argv = ["eval", "run", "--slice", "judgments", "--baseline"]
        self.assertEqual(BASELINE_CHOICES, tuple(BASELINES))
        for baseline in BASELINES:
            self.assertEqual(parser.parse_args([*argv, baseline]).baseline, baseline)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            parser.parse_args([*argv, "fictitious-baseline"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("invalid choice", stderr.getvalue())

    def test_retired_eval_candidates_is_a_usage_error(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            main(["eval", "candidates"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("invalid choice: 'candidates'", stderr.getvalue())

    def test_eval_override_parses_ordered_keys_and_raw_values(self) -> None:
        parser = build_parser()
        argv = ["eval", "run", "--slice", "judgments"]
        self.assertIsNone(parser.parse_args(argv).override)
        parsed = parser.parse_args([*argv, "--override", "z= 1 ", "--override", 'a="x=y"', "--override", "z="])
        self.assertEqual(parsed.override, [("z", " 1 "), ("a", '"x=y"'), ("z", "")])

    def test_eval_override_requires_an_equals_sign_and_a_key(self) -> None:
        for value in ("fictitious", "=fictitious"):
            with self.subTest(value=value):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                    main(["eval", "run", "--slice", "judgments", "--override", value])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("argument --override: expected KEY=VALUE with a nonempty key", stderr.getvalue())

    def test_eval_thinking_budget_parses_off_and_decimal_integers(self) -> None:
        """Keep the eval request's thinking flag to an integer or off."""
        parser = build_parser()
        argv = ["eval", "run", "--slice", "research-qa-synthesis", "--thinking-budget"]
        for value in ("off", 29):
            with self.subTest(value=value):
                self.assertEqual(parser.parse_args([*argv, str(value)]).thinking_budget, value)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            main([*argv, "fictitious-budget"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--thinking-budget", stderr.getvalue())
        self.assertIn("expected a decimal integer or off", stderr.getvalue())

    def test_eval_instruction_passes_plain_strings_to_the_command(self) -> None:
        parser = build_parser()
        argv = ["eval", "run", "--slice", "research-qa-synthesis"]
        self.assertIsNone(parser.parse_args(argv).instruction)
        for version in (*INSTRUCTION_IDS, "fictitious-instruction@1"):
            with self.subTest(version=version):
                self.assertEqual(parser.parse_args([*argv, "--instruction", version]).instruction, version)

    def test_eval_sampling_passes_plain_strings_to_the_command(self) -> None:
        parser = build_parser()
        argv = ["eval", "run", "--slice", "research-qa-synthesis"]
        self.assertIsNone(parser.parse_args(argv).sampling)
        for set_id in (*SAMPLING_IDS, "fictitious-sampling@1"):
            with self.subTest(set_id=set_id):
                self.assertEqual(parser.parse_args([*argv, "--sampling", set_id]).sampling, set_id)

    def test_status_help_names_its_blocks_and_read_only_root_policy(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["status", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "needs attention",
            "waiting on you",
            "at a glance",
            "developer",
            "root",
            "read-only unless --record writes the count of pages as root",
            "--record write the count of firing, unsilenced pages as root",
        ):
            self.assertIn(phrase, help_text)
        self.assertNotIn("brief", help_text)
        parser = build_parser()
        self.assertFalse(parser.parse_args(["status"]).record)
        self.assertTrue(parser.parse_args(["status", "--record"]).record)
        self.assertNotIn(".scratch", help_text)

    def test_audit_query_help_describes_selectors_window_and_output(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["audit", "query", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "match all supplied selectors", "at least one of --kb, --user, or --chat",
            "--since", "inclusive start in office time", "--until", "exclusive end in office time",
            "A date includes its whole day", "--json", "full rows as a JSON array",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, help_text)

    def test_tables_read_help_names_input_output_and_database_access(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["tables", "read", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in (
            "plain SQL on standard input", "CSV on standard output", "no access to the frontend database",
            "--set NAME=VALUE", "set a SQL variable (repeatable)", "Values are visible in command arguments",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, help_text)


class BackupDrill(unittest.TestCase):
    def test_retry_flag_dispatches_to_the_retry_handler(self) -> None:
        for retry in (False, True):
            with (
                self.subTest(retry=retry),
                patch("gideon.host.drill.run_backup_drill", return_value=0) as drill,
                patch("gideon.host.drillretry.run_backup_drill_retry", return_value=0) as schedule,
            ):
                argv = ["backup", "drill"]
                if retry:
                    argv.append("--retry")
                self.assertEqual(main(argv, host=host_without_units()), 0)
                if retry:
                    schedule.assert_called_once()
                    drill.assert_not_called()
                else:
                    drill.assert_called_once()
                    schedule.assert_not_called()

    def test_retry_help_names_when_the_job_starts(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["backup", "drill", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        self.assertIn("--retry", help_text)
        self.assertIn("another command held the engine, otherwise do nothing", help_text)

    def test_retry_rows_have_no_live_line_time_or_verdict(self) -> None:
        records = {1: test_drillretry.REFUSED}
        expected, plain, errors = test_drillretry.invoke(test_drillretry.retry_host(records))
        self.assertEqual((expected, errors), (0, ""))
        self.assertIn("start: ok", plain)
        host = test_drillretry.retry_host(records)
        retry = partial(
            drillretry.run_backup_drill_retry, host=host, now=test_drillretry.NOW,
            site_path=test_drillretry.SITE_PATH, rendered_dir=test_drillretry.RENDERED,
        )

        def emit(args: argparse.Namespace) -> int:
            # Try a declared stage so an armed retry would draw a frame and a verdict.
            report.start_stage(drill.STAGES[0])
            return retry(args)

        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        self.addCleanup(report.set_installed_form, report.installed_form())
        with (
            patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True),
            patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))),
            patch.object(drillretry, "run_backup_drill_retry", side_effect=emit),
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(main(("backup", "drill", "--retry"), host=host), expected)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(stdout.getvalue(), drawn_output(plain, 100, colour=False))


class MatterCommands(unittest.TestCase):
    def test_import_help_and_the_walk_and_list_forms(self) -> None:
        parser = build_parser()
        self.assertIn("ownership", parser.command_help("matters"))
        self.assertIn("import", parser.command_help("matters"))
        for path in (["matters"], ["matters", "import"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit:
                parser.parse_args([*path, "--help"])
            self.assertEqual(exit.exception.code, 0)
            help_text = collapsed(out.getvalue())
            for phrase in ("import home", "matter", "root", "stop", "resume"):
                self.assertIn(phrase, help_text)
            if path[-1] == "import":
                self.assertIn("<matter-id> <name>", help_text)
                self.assertIn("--list [all]", help_text)

        argv = ["matters", "import", "fictional-matter", "2099-07-18-01"]
        for suffix, mode in (([], None), (["--list"], "unread"), (["--list", "all"], "all")):
            args = parser.parse_args([*argv, *suffix])
            self.assertEqual((args.command_path, args.matter_id, args.name, args.list), ("matters import", *argv[2:], mode))
            self.assertNotIn(argv[2], repr(args))
            self.assertNotIn(argv[3], repr(args))

    def test_import_runs_through_the_guard_and_closes_the_record(self) -> None:
        host = test_matterimport.ImportHost()
        record = test_matterimport.Record(host)
        host.tree[1] = [test_importwalk.item(test_matterimport.PRIVATE.encode(), 2)]
        host.contents[2] = (b"x",)
        out, err = io.StringIO(), io.StringIO()
        with (
            tempfile.TemporaryDirectory() as store,
            patch.object(host, "run", side_effect=record.run),
            patch.object(matterimport, "run_matters_import", partial(
                matterimport.run_matters_import, host=host, rendered_dir=test_matterimport.RENDERED,
                store_root=store, import_home=test_matterimport.HOME, client_factory=host.client,
            )),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
        ):
            argv = ["matters", "import", test_matterimport.MATTER, test_matterimport.NAME]
            self.assertEqual(main(argv, host=host_without_units()), 0, err.getvalue())
        self.assertEqual(record.calls, ["find", "begin", "put", "seal", "counts"])
        self.assertIn("1 walked, 1 read", out.getvalue())
        self.assertNotIn(test_matterimport.PRIVATE, out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_import_requires_both_values_and_redacts_diagnostics(self) -> None:
        parser = build_parser()
        private = "fictional-private-folder"
        for values in ([], [private], ["kb", "name", private], ["kb", "name", "--list", private], [f"--help={private}"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as exit:
                parser.parse_args(["matters", "import", *values])
            self.assertEqual(exit.exception.code, 2)
            self.assertNotIn(private, err.getvalue())
            self.assertIn("production name", err.getvalue())
        err = io.StringIO()
        with (
            patch("gideon.host.matterimport.run_matters_import", side_effect=RuntimeError(private)),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(main(["matters", "import", "fictional-matter", private]), 1)
        self.assertIn("gideon matters import:", err.getvalue())
        self.assertIn("Fix:", err.getvalue())
        self.assertNotIn(private, err.getvalue())

    def test_group_and_reassign_help(self) -> None:
        """Describe the move, unchanged sharing and the reconcile that clears the mark."""
        for path, phrases in (
            (["matters"], ("reassign", "unowned matter", "active account", "sharing")),
            (["matters", "reassign"], ("<matter-id> <address>", "active account", "sharing", "users reconcile --now")),
        ):
            with self.subTest(path=path):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit:
                    main([*path, "--help"])
                self.assertEqual(exit.exception.code, 0)
                for phrase in phrases:
                    self.assertIn(phrase, collapsed(out.getvalue()))

    def test_reassignment_requires_both_values_and_dispatches_without_echoing_them(self) -> None:
        """Check required inputs, command routing and private diagnostics."""
        address = "fictional-astronomer@example.invalid"
        parser = build_parser()
        for argv in (
            ["matters"], ["matters", "reassign"], ["matters", "reassign", "kb-example"],
            ["matters", "reassign", address],
            ["matters", "reassign", "kb-example", "first", address],
            ["matters", "reassign", "kb-example", f"--help={address}"],
        ):
            with self.subTest(argc=len(argv)):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as exit:
                    parser.parse_args(argv)
                self.assertEqual(exit.exception.code, 2)
                self.assertNotIn(address, err.getvalue())
                if len(argv) >= 2:
                    self.assertIn("expected one matter id and one sign-in address", err.getvalue())

        argv = ["matters", "reassign", "kb-example", address]
        with patch("gideon.host.matterreassign.run_matters_reassign", return_value=0) as run:
            self.assertEqual(main(argv, host=host_without_units()), 0)
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual((args.command_path, args.matter_id, args.address), ("matters reassign", "kb-example", address))
            self.assertNotIn(address, repr(args))

        err = io.StringIO()
        with (
            patch("gideon.host.matterreassign.run_matters_reassign", side_effect=RuntimeError(address)),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(main(argv), 1)
        self.assertIn("gideon matters reassign:", err.getvalue())
        self.assertIn("Fix:", err.getvalue())
        self.assertNotIn(address, err.getvalue())


class MatterHoldCommands(unittest.TestCase):
    def test_hold_forms(self) -> None:
        parser = build_parser()
        for flags, expected in (
            (["fixture-kb"], ("fixture-kb", False, False, None)),
            (["fixture-kb", "--lift", "--asked-by", "fixture-role"], ("fixture-kb", True, False, "fixture-role")),
            (["--list"], (None, False, True, None)),
        ):
            with self.subTest(flags=flags):
                args = parser.parse_args(["matters", "hold", *flags])
                self.assertEqual(args.command_path, "matters hold")
                self.assertEqual((args.kb_id, args.lift, args.list, args.asked_by), expected)

    def test_hold_help(self) -> None:
        for path in (["matters"], ["matters", "hold"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                main([*path, "--help"])
            self.assertEqual(caught.exception.code, 0)
            help_text = collapsed(out.getvalue()).lower()
            for phrase in ("set or lift a litigation hold", "list held matters", "root"):
                self.assertIn(phrase, help_text)
        for flag in ("<kb-id>", "--list", "--lift", "--asked-by <role-id>"):
            self.assertIn(flag, help_text)

    def test_hold_runs_through_the_guard_to_postgres(self) -> None:
        host = test_matterhold.host_for(f"set|{test_matterhold.START}\n")
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("gideon.host.matterhold.RealHost", return_value=host),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(["matters", "hold", "fixture-kb"], host=host_without_units())
        self.assertEqual((code, out.getvalue(), err.getvalue()), (
            0, f"matter fixture-kb: held since {test_matterhold.LOCAL}\n", "",
        ))
        (_, sql), = host.calls
        self.assertIn("public.matter_hold_record", sql or "")

    def test_hold_guards_unexpected_errors(self) -> None:
        error = io.StringIO()
        with (
            patch("gideon.host.matterhold.run_matters_hold", side_effect=RuntimeError("fixture failure")),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(main(["matters", "hold", "--list"], host=host_without_units()), 1)
        self.assertIn("gideon matters hold: internal error", error.getvalue())

    def test_hold_usage_errors_echo_no_stray_value(self) -> None:
        stray = "fictional-astronomer"
        for flags in (["fixture-kb", "--asked-by", "fixture-role", stray], ["fixture-kb", f"--frobnicate={stray}"]):
            with self.subTest(argc=len(flags)):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
                    build_parser().parse_args(["matters", "hold", *flags])
                self.assertEqual(caught.exception.code, 2)
                self.assertNotIn(stray, err.getvalue())
                self.assertIn("expected <kb-id> [--lift] [--asked-by <role-id>], or --list alone", err.getvalue())


class TablesCommands(unittest.TestCase):
    def test_read_dispatches_repeatable_bindings_through_the_guard(self) -> None:
        bindings = ["label=fictitious observatory", "count=7"]
        with patch("gideon.host.tablesread.run_tables_read", return_value=0) as run:
            self.assertEqual(main(["tables", "read", "--set", bindings[0], "--set", bindings[1]], host=host_without_units()), 0)
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual(args.command_path, "tables read")
            self.assertEqual(args.set, bindings)

        error = io.StringIO()
        with (
            patch("gideon.host.tablesread.run_tables_read", side_effect=RuntimeError("fictitious failure")),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(main(["tables", "read"]), 1)
        self.assertIn("gideon tables read: internal error", error.getvalue())
        self.assertIn("Fix:", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())


class AnnouncementsCommands(unittest.TestCase):
    def test_sync_dispatches_through_the_guard(self) -> None:
        with patch("gideon.host.announcesync.run_announcements_sync", return_value=0) as run:
            self.assertEqual(main(["announcements", "sync"], host=host_without_units()), 0)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0].command_path, "announcements sync")
        error = io.StringIO()
        with patch("gideon.host.announcesync.run_announcements_sync", side_effect=RuntimeError("fictitious failure")), contextlib.redirect_stderr(error):
            self.assertEqual(main(["announcements", "sync"]), 1)
        self.assertIn("gideon announcements sync: internal error", error.getvalue())
        self.assertIn("Fix:", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())


class FeedbackCommands(unittest.TestCase):
    def test_feedback_lists_review_with_terminal_root_and_candidates_file_help(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["feedback", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(set(help_entries(out.getvalue())), {"review"})

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["feedback", "review", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        text = collapsed(out.getvalue())
        for phrase in ("--reviewer <role-id>", "one at a time at a terminal", "candidates file", "Needs root"):
            self.assertIn(phrase, text)

    def test_review_requires_reviewer_and_passes_its_raw_value_to_the_handler(self) -> None:
        argv = ["feedback", "review"]
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(argv)
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("required: --reviewer", err.getvalue())

        with patch("gideon.improvement.review.run_review", return_value=0) as run:
            self.assertEqual(main([*argv, "--reviewer", "<role-id>"], host=host_without_units()), 0)
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual((args.command_path, args.reviewer), ("feedback review", "<role-id>"))


class EvalPairCommands(unittest.TestCase):
    def test_pair_requires_both_ids(self) -> None:
        for supplied, missing in (("--run", "--against"), ("--against", "--run")):
            with self.subTest(missing=missing):
                error = io.StringIO()
                with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as ctx:
                    main(["eval", "pair", supplied, "fictitious-run-id"])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn(f"required: {missing}", error.getvalue())

    def test_pair_dispatches_through_the_guard(self) -> None:
        tested_id = "11111111-2222-4333-8444-555555555555"
        comparand_id = "22222222-3333-4444-8555-666666666666"
        tested_second = "33333333-4444-4555-8666-777777777777"
        comparand_second = "44444444-5555-4666-8777-888888888888"
        argv = ["eval", "pair", "--run", tested_id, "--against", comparand_id,
                "--run", tested_second, "--against", comparand_second]
        with patch("gideon.evaluation.pair_command.run_pair", return_value=0) as run:
            self.assertEqual(main(argv, host=host_without_units()), 0)
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual((args.command_path, args.run, args.against), (
                "eval pair", [tested_id, tested_second], [comparand_id, comparand_second],
            ))

        error = io.StringIO()
        with (
            patch("gideon.evaluation.pair_command.run_pair", side_effect=RuntimeError("fictitious failure")),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(main(argv), 1)
        self.assertIn("gideon eval pair: internal error", error.getvalue())
        self.assertIn("Fix:", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())


class WindowCommands(unittest.TestCase):
    def test_set_requires_both_times(self) -> None:
        for flag in ("--start", "--end"):
            with self.subTest(flag=flag):
                error = io.StringIO()
                with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as ctx:
                    main(["window", "set", flag, "2099-01-01 12:00"])
                self.assertEqual(ctx.exception.code, 2)
                other = "--end" if flag == "--start" else "--start"
                self.assertIn(f"required: {other}", error.getvalue())

    def test_set_parses_repeatable_silence_titles(self) -> None:
        parser = build_parser()
        argv = ["window", "set", "--start", "2099-01-01 12:00", "--end", "2099-01-01 13:00"]
        first = "Fictitious alert rule"
        second = "Another fictitious alert rule"
        self.assertEqual(parser.parse_args([*argv, "--silence", first]).silence, [first])
        self.assertEqual(
            parser.parse_args([*argv, "--silence", first, "--silence", second]).silence,
            [first, second],
        )
        self.assertEqual(parser.parse_args(argv).silence, [])

    def test_set_help_describes_the_silence_flag(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as caught:
            main(["window", "set", "--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("--silence <rule title>", output.getvalue())
        self.assertIn("silence the named alert rule for the window (repeatable)", collapsed(output.getvalue()))

    def test_each_subcommand_dispatches_to_its_guarded_handler(self) -> None:
        cases: tuple[tuple[str, list[str], dict[str, object]], ...] = (
            ("set", ["--start", "2099-01-01 12:00", "--end", "2099-01-01 13:00"],
             {"start": "2099-01-01 12:00", "end": "2099-01-01 13:00"}),
            ("withdraw", [], {}),
            ("show", ["--note"], {"note": True}),
        )
        for subcommand, flags, expected in cases:
            with self.subTest(subcommand=subcommand), patch(f"gideon.host.window.run_window_{subcommand}") as run:
                run.return_value = 0
                self.assertEqual(main(["window", subcommand, *flags], host=host_without_units()), 0)
                run.assert_called_once()
                args = run.call_args.args[0]
                self.assertEqual(args.command_path, f"window {subcommand}")
                for key, value in expected.items():
                    self.assertEqual(getattr(args, key), value)

    def test_window_handler_guards_unexpected_errors(self) -> None:
        error = io.StringIO()
        with patch("gideon.host.window.run_window_show", side_effect=RuntimeError("fictitious failure")), contextlib.redirect_stderr(error):
            self.assertEqual(main(["window", "show"]), 1)
        self.assertIn("gideon window show: internal error", error.getvalue())
        self.assertIn("Fix:", error.getvalue())
        self.assertNotIn("Traceback", error.getvalue())


class EvalCrossJudgeCommands(unittest.TestCase):
    def test_cross_judge_parser_accepts_each_decoding_and_an_integer_seed(self) -> None:
        parser = build_parser()
        argv = ["eval", "cross-judge", "--run", "fictional-run", "--kept", "/fictional-kept.jsonl"]
        args = parser.parse_args(argv)
        self.assertIsNone(args.self_agreement)
        self.assertIsNone(args.seed)
        for decoding in self_agreement.DECODINGS:
            with self.subTest(decoding=decoding):
                args = parser.parse_args([*argv, "--self-agreement", decoding, "--seed", "23"])
                self.assertEqual((args.self_agreement, args.seed), (decoding, 23))

    def test_cross_judge_requires_the_run_and_defaults_to_the_home(self) -> None:
        args = build_parser().parse_args(["eval", "cross-judge", "--run", "fictional-run"])
        self.assertIsNone(args.kept)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            main(["eval", "cross-judge", "--kept", "fictional-argument"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("required: --run", stderr.getvalue())

    def test_cross_judge_dispatches_through_the_guard(self) -> None:
        argv = ["eval", "cross-judge", "--run", "fictional-run", "--kept", "/fictional-kept.jsonl",
                "--judge", "example/fictional-judge", "--rehearsal", "--force"]
        handler = "gideon.evaluation.cross_judge_command.run_cross_judge"
        with patch(handler, return_value=0) as run:
            self.assertEqual(main(argv, host=host_without_units()), 0)
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual((args.command_path, args.run, args.kept, args.judge), (
                "eval cross-judge", "fictional-run", "/fictional-kept.jsonl", "example/fictional-judge",
            ))
            self.assertTrue(args.rehearsal and args.force)
            self.assertFalse(args.close)

        stderr = io.StringIO()
        with patch(handler, side_effect=RuntimeError("fictional failure")), contextlib.redirect_stderr(stderr):
            self.assertEqual(main(argv), 1)
        self.assertIn("gideon eval cross-judge: internal error", stderr.getvalue())
        self.assertIn("Fix:", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class Stubs(unittest.TestCase):
    def test_top_level_labels_only_groups_whose_commands_are_all_stubs(self) -> None:
        """A group holding only stubs carries their landing on its top-level line; any other group none."""
        top_help = io.StringIO()
        with contextlib.redirect_stdout(top_help), self.assertRaises(SystemExit) as ctx:
            main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        top_entries = help_entries(top_help.getvalue())
        mixed: set[str] = set()
        for group in {argv[0] for argv, _ in STUBS}:
            with self.subTest(group=group):
                group_help = io.StringIO()
                with contextlib.redirect_stdout(group_help), self.assertRaises(SystemExit) as ctx:
                    main([group, "--help"])
                self.assertEqual(ctx.exception.code, 0)
                stub_names = {argv[1] for argv, _ in STUBS if argv[0] == group}
                listed_names = set(help_entries(group_help.getvalue()))
                self.assertTrue(stub_names)
                self.assertTrue(listed_names)
                self.assertLessEqual(stub_names, listed_names)
                entry = top_entries[group]
                landings = {landing for argv, landing in STUBS if argv[0] == group}
                if stub_names == listed_names:
                    summary, separator, tail = entry.partition(" (")
                    self.assertTrue(summary)
                    self.assertEqual(separator, " (")
                    self.assertTrue(tail.endswith(")"))
                    for landing in landings:
                        self.assertIn(landing, tail[:-1])
                else:
                    mixed.add(group)
                    for landing in landings:
                        self.assertNotIn(landing, entry)
        self.assertTrue(mixed)

    def test_pass_deduplicates_landings_and_leaves_mixed_groups_plain(self) -> None:
        """The pass labels a stub-only group with its distinct landings in order and leaves the rest plain."""
        parser = argparse.ArgumentParser(prog="example")
        commands = parser.add_subparsers(dest="command")

        same = commands.add_parser("same", help="same summary")
        same_sub = same.add_subparsers(dest="subcommand")
        same_sub.add_parser("first").set_defaults(handler=_stub, landing="first place")
        same_sub.add_parser("second").set_defaults(handler=_stub, landing="first place")

        distinct = commands.add_parser("distinct", help="distinct summary")
        distinct_sub = distinct.add_subparsers(dest="subcommand")
        distinct_sub.add_parser("first").set_defaults(handler=_stub, landing="first place")
        distinct_sub.add_parser("second").set_defaults(handler=_stub, landing="second place")

        mixed = commands.add_parser("mixed", help="mixed summary")
        mixed_sub = mixed.add_subparsers(dest="subcommand")
        mixed_sub.add_parser("first").set_defaults(handler=_stub, landing="first place")
        mixed_sub.add_parser("working").set_defaults(handler=lambda _args: 0)

        commands.add_parser("plain", help="plain summary")
        _label_stub_groups(commands)
        entries = help_entries(parser.format_help())
        self.assertEqual(entries["same"], "same summary (first place)")
        self.assertEqual(entries["distinct"], "distinct summary (first place; second place)")
        self.assertEqual(entries["mixed"], "mixed summary")
        self.assertEqual(entries["plain"], "plain summary")

    def test_every_stub_names_its_landing_in_help_and_refusal(self) -> None:
        for argv, landing in STUBS:
            path = " ".join(argv[:2])
            with self.subTest(command=path):
                command_help = io.StringIO()
                with contextlib.redirect_stdout(command_help), self.assertRaises(SystemExit) as ctx:
                    main([*argv[:2], "--help"])
                self.assertEqual(ctx.exception.code, 0)
                normalized_command_help = collapsed(command_help.getvalue())
                self.assertIn(path, normalized_command_help)
                self.assertIn(landing, normalized_command_help)

                group_help = io.StringIO()
                with contextlib.redirect_stdout(group_help), self.assertRaises(SystemExit) as ctx:
                    main([argv[0], "--help"])
                self.assertEqual(ctx.exception.code, 0)
                normalized_group_help = collapsed(group_help.getvalue())
                self.assertIn(argv[1], normalized_group_help)
                self.assertIn(landing, normalized_group_help)

                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = main(argv)
                self.assertNotEqual(code, 0)
                self.assertIn("not implemented", err.getvalue())
                self.assertIn(landing, err.getvalue())


class IndexReport(unittest.TestCase):
    def test_help_describes_the_inventory_and_optional_generation(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "report", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for phrase in ("<generation>", "corpus inventory", "lockfiles", "live generation", "build report"):
            self.assertIn(phrase, help_text)

    def test_two_positionals_are_a_usage_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            main(["index", "report", "first", "second"])
        self.assertEqual(ctx.exception.code, 2)


class IndexBuild(unittest.TestCase):
    def test_sample_dispatches_to_the_non_host_entry_with_its_parsed_arguments(self) -> None:
        from gideon.evaluation import sample

        collection = COLLECTIONS[0].name
        for flags, label in (([], None), (["--lockfile", "corpus-2099-01-03"], "corpus-2099-01-03")):
            with (
                self.subTest(label=label),
                patch.object(sample, "run_sample_build", return_value=3) as run,
                patch("gideon.host.cli.run_index_build") as ordinary,
            ):
                self.assertEqual(main(["index", "build", collection, "--sample", *flags]), 3)
            ordinary.assert_not_called()
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual((args.collection, args.lockfile, args.sample), (collection, label, True))

    def test_sample_dispatch_guard_reports_an_exception_without_a_traceback(self) -> None:
        from gideon.evaluation import sample

        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(sample, "run_sample_build", side_effect=ValueError("Fictitious sample defect")),
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(main(["index", "build", COLLECTIONS[0].name, "--sample"]), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("gideon index build: internal error", errors.getvalue())
        self.assertIn("Fix:", errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())

    def test_ordinary_build_dispatches_to_the_host_entry(self) -> None:
        with patch("gideon.host.cli.run_index_build", return_value=3) as run:
            self.assertEqual(main(["index", "build", COLLECTIONS[0].name]), 3)
        run.assert_called_once()
        self.assertFalse(run.call_args.args[0].sample)

    def test_help_lists_collections_and_lockfile_selection(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "build", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        for collection in COLLECTIONS:
            self.assertIn(collection.name, help_text)
        for phrase in ("--lockfile LABEL", "newest", "--sample", "build the eval sample generation on the CI sibling",
                       "lexical index", "its near-duplicate clusters", "from the record",
                       "its vectors in the vector store", "build report",
                       "cited case's risk state for the generation", "distribution of risk states"):
            self.assertIn(phrase, help_text)

    def test_collection_required_for_real_build_and_unknown_choice_refuses(self) -> None:
        for argv in (["index", "build"], ["index", "build", "unknown"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                main(argv)
            self.assertEqual(ctx.exception.code, 2)

    def test_parser_and_real_handler_accept_lockfile_and_default_to_newest(self) -> None:
        for flags, label in (([], None), (["--lockfile", "corpus-2099-01-03"], "corpus-2099-01-03")):
            args = build_parser().parse_args(["index", "build", COLLECTIONS[0].name, *flags])
            self.assertEqual(args.collection, COLLECTIONS[0].name)
            self.assertEqual(args.lockfile, label)
            self.assertFalse(args.sample)
            self.assertFalse(hasattr(args, "dense_limit"))
            with patch("gideon.host.index.build.run_index_build", return_value=0) as run:
                self.assertEqual(main(["index", "build", COLLECTIONS[0].name, *flags], host=host_without_units()), 0)
            self.assertEqual(run.call_args.args[0].lockfile, label)
            self.assertNotIn("dense_limit", run.call_args.kwargs)

    def test_handler_guards_unexpected_errors(self) -> None:
        err = io.StringIO()
        with patch("gideon.host.index.build.run_index_build", side_effect=ValueError("fictitious defect")), contextlib.redirect_stderr(err):
            self.assertEqual(main(["index", "build", COLLECTIONS[0].name]), 1)
        self.assertIn("gideon index build: internal error", err.getvalue())
        self.assertIn("Fix:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class IndexLevel(unittest.TestCase):
    def test_bare_dispatch_and_guard(self) -> None:
        with patch("gideon.host.index.levelcommand.run_index_level", return_value=1) as run:
            self.assertEqual(main(["index", "level"]), 1)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0].command_path, "index level")
            self.assertFalse(run.call_args.args[0].repair)
        err = io.StringIO()
        with (
            patch("gideon.host.index.levelcommand.run_index_level", side_effect=ValueError("invented fault")),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(main(["index", "level"]), 1)
        self.assertIn("gideon index level: internal error", err.getvalue())
        self.assertIn("Fix:", err.getvalue())

    def test_help_and_no_positional_generation(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["index", "level", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        text = collapsed(out.getvalue())
        for phrase in ("search stores", "each matter", "Read only", "second read", "--repair"):
            self.assertIn(phrase, text)
        self.assertTrue(build_parser().parse_args(["index", "level", "--repair"]).repair)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            main(["index", "level", "invented-generation"])
        self.assertEqual(ctx.exception.code, 2)


class IndexReseed(unittest.TestCase):
    def test_both_forms_dispatch_to_the_host_handler(self) -> None:
        for options, rollback in (([], False), (["--rollback"], True)):
            with self.subTest(rollback=rollback), patch(
                "gideon.host.index.reseed.run_index_reseed", return_value=3,
            ) as run:
                self.assertEqual(main(["index", "reseed", *options]), 3)
                run.assert_called_once()
                args = run.call_args.args[0]
                self.assertEqual(args.command_path, "index reseed")
                self.assertIs(args.rollback, rollback)

    def test_reseed_rejects_the_sibling_flag(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            main(["index", "reseed", "--stack", "ci"])
        self.assertEqual(ctx.exception.code, 2)

    def test_handler_guards_unexpected_errors(self) -> None:
        err = io.StringIO()
        with patch("gideon.host.index.reseed.run_index_reseed", side_effect=ValueError("fictitious defect")), contextlib.redirect_stderr(err):
            self.assertEqual(main(["index", "reseed"]), 1)
        self.assertIn("gideon index reseed: internal error", err.getvalue())
        self.assertIn("Fix:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class RestoreSelection(unittest.TestCase):
    def test_at_and_archive_end_are_exclusive_at_parse_time(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["restore", "--from", "staging", "--at", "2026-09-03T01:00Z", "--archive-end"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("not allowed with argument --at", err.getvalue())

    def test_at_and_set_are_exclusive_at_parse_time(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["restore", "--from", "staging", "--at", "2026-09-03T01:00Z", "--set", "pre-v1.2.3"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("not allowed with argument --at", err.getvalue())


class EntryStreams(unittest.TestCase):
    def test_the_entry_point_line_buffers_stdout(self) -> None:
        from gideon.__main__ import line_buffered

        stream = io.TextIOWrapper(io.BytesIO(), write_through=False)
        with contextlib.redirect_stdout(stream):
            line_buffered()
            self.assertTrue(stream.line_buffering)


class TerminalOutput(unittest.TestCase):
    stage = report.StageResult("fixture stage", True, "A fictitious result.", "")
    foreign_commands = (
        (("logs", "fixture-service"), "host_cli.run_logs"),
        (("tables", "read"), "host_cli.run_tables_read"),
        (("audit", "query", "--kb", "fixture-kb"), "host_cli.run_audit_query"),
        (("render",), "host_cli.run_render"),
        (("feedback", "review", "--reviewer", "fixture-reviewer"), "_run_review"),
    )

    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm"}, clear=True))
        self.enterContext(patch("os.isatty", return_value=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((80, 24))))
        self.addCleanup(report.set_installed_form, report.installed_form())

    def run_rows(
        self, args: tuple[str, ...], stdout: io.StringIO, stderr: io.StringIO,
        *, handler: str = "host_cli.run_apply",
    ) -> tuple[bool, bool]:
        streams = []

        def emit(_args: argparse.Namespace) -> int:
            streams.append((sys.stdout is stdout, sys.stderr is stderr))
            report.print_stage(self.stage)
            print(report.stage_line(self.stage), file=sys.stderr)
            return 0

        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch(f"gideon.cli.{handler}", side_effect=emit),
        ):
            self.assertEqual(main(args, host=host_without_units()), 0)
        (identities,) = streams
        return identities

    def test_stdout_and_stderr_are_judged_independently(self) -> None:
        plain = report.stage_line(self.stage) + "\n"
        for stdout_terminal in (False, True):
            with self.subTest(stdout_terminal=stdout_terminal):
                terminal, file = FakeTerminal(), io.StringIO()
                stdout, stderr = (terminal, file) if stdout_terminal else (file, terminal)
                self.assertEqual(self.run_rows(("apply",), stdout, stderr), (not stdout_terminal, stdout_terminal))
                self.assertEqual(file.getvalue(), plain)
                self.assertIn("√", strip_sgr(terminal.getvalue()))
                self.assertIn(self.stage.detail, strip_sgr(terminal.getvalue()))

    def test_piped_stage_keeps_its_text_and_streams(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        self.assertEqual(self.run_rows(("apply",), stdout, stderr), (True, True))
        self.assertEqual(stdout.getvalue(), "fixture stage: ok — A fictitious result.\n")
        self.assertEqual(stderr.getvalue(), stdout.getvalue())

    def test_dumb_terminal_and_plain_flags_keep_both_streams(self) -> None:
        plain = report.stage_line(self.stage) + "\n"
        for term, flags in (("dumb", ()), ("xterm", ("--plain",)), ("xterm", ("--pl",))):
            with self.subTest(term=term, flags=flags), patch.dict(os.environ, {"TERM": term}):
                stdout, stderr = FakeTerminal(), FakeTerminal(102)
                self.assertEqual(self.run_rows((*flags, "apply"), stdout, stderr), (True, True))
                self.assertEqual((stdout.getvalue(), stderr.getvalue()), (plain, plain))

    def test_ascii_terminal_is_left_plain(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        stdout.encoding = "ascii"
        self.assertEqual(self.run_rows(("apply",), stdout, stderr), (True, False))
        self.assertEqual(stdout.getvalue(), report.stage_line(self.stage) + "\n")
        self.assertIn("√", strip_sgr(stderr.getvalue()))

    def test_no_color_drops_foregrounds_and_keeps_emphasis(self) -> None:
        stage = report.StageResult(self.stage.name, True, self.stage.detail, "Read the example again.")
        neutral = report.Row("stage", name="fixture neutral", state="inert", detail="No sample was needed.")

        def emit(_args: argparse.Namespace) -> int:
            report.print_stage(stage)
            print(report.write_row(neutral))
            return 0

        output = []
        for no_color, codes in (("1", {0, 1, 2}), ("", {0, 1, 2, 32})):
            with self.subTest(no_color=no_color), patch.dict(os.environ, {"NO_COLOR": no_color}):
                stdout = FakeTerminal()
                with (
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()),
                    patch("gideon.cli.host_cli.run_apply", side_effect=emit),
                ):
                    self.assertEqual(main(["apply"], host=host_without_units()), 0)
                self.assertEqual(set(sgr_codes(stdout.getvalue())), codes)
                output.append(strip_sgr(stdout.getvalue()))
        self.assertEqual(output[0], output[1])
        self.assertIn("√", output[0])
        self.assertIn("·", output[0])

    def test_foreign_stdout_set_matches_paths_in_the_parser(self) -> None:
        parser = build_parser()
        paths = {parser.parse_args(argv).command_path for argv, _ in self.foreign_commands}
        self.assertEqual(_FOREIGN_STDOUT_COMMANDS, paths)

    def test_foreign_text_keeps_stdout_and_styles_stderr(self) -> None:
        for argv, handler in self.foreign_commands:
            with self.subTest(argv=argv):
                stdout, stderr = FakeTerminal(), FakeTerminal(102)
                self.assertEqual(self.run_rows(argv, stdout, stderr, handler=handler), (True, False))
                self.assertEqual(stdout.getvalue(), report.stage_line(self.stage) + "\n")
                self.assertIn("√", strip_sgr(stderr.getvalue()))

    def test_main_copies_the_plain_output_of_styled_foreign_and_plain_runs(self) -> None:
        cases = (
            (("apply",), "host_cli.run_apply", (True, True)),
            (("logs", "fixture-service"), "host_cli.run_logs", (False, True)),
            (("--plain", "apply"), "host_cli.run_apply", (False, False)),
        )
        for args, handler, drawn in cases:
            with self.subTest(args=args):
                command = args[1:] if args[0] == "--plain" else args
                plain = io.StringIO()
                self.run_rows(("--plain", *command), plain, plain, handler=handler)

                stdout, stderr = FakeTerminal(), FakeTerminal(102)
                reader, writer = os.pipe()
                with os.fdopen(reader, encoding="utf-8") as copy:
                    try:
                        with patch.dict(os.environ, {sysio._PLAIN_COPY_FD: str(writer)}):
                            self.assertEqual(self.run_rows(args, stdout, stderr, handler=handler), (False, False))
                            self.assertNotIn(sysio._PLAIN_COPY_FD, os.environ)
                    finally:
                        with contextlib.suppress(OSError):
                            os.close(writer)
                    self.assertEqual(copy.read(), plain.getvalue())
                for stream, styled in zip((stdout, stderr), drawn, strict=True):
                    text = stream.getvalue()
                    if styled:
                        self.assertIn("√", strip_sgr(text))
                    else:
                        self.assertEqual(text, report.stage_line(self.stage) + "\n")

    def test_terminal_refusal_uses_the_parser_bound_for_its_fix(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with patch.object(report, "_installed_form", True):
            listing = report.command("index report")
            incomplete = report.command("corpus install")
        line = report.refusal(
            "logs", "The fixture could not be read.",
            f"Run {listing} to list the examples, then see {incomplete}.",
        )

        def emit(_args: argparse.Namespace) -> int:
            print(line)
            print(line, file=sys.stderr)
            return 1

        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch("gideon.cli.host_cli.run_logs", side_effect=emit),
        ):
            self.assertEqual(main(["logs", "fixture-service"]), 1)
        self.assertEqual(stdout.getvalue(), line + "\n")
        drawn = stderr.getvalue()
        self.assertIn("× gideon logs", strip_sgr(drawn))
        self.assertIn(f"\x1b[36m{listing}\x1b[0m to list", drawn)
        self.assertIn(f"\x1b[36m{incomplete}\x1b[0m.", drawn)

    def assert_run_restores(
        self, plain: bool, failure: type[BaseException] | None, original: dict[str, str],
    ) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)

        def handler(_args: argparse.Namespace) -> int:
            if plain:
                self.assertIs(sys.stdout, stdout)
                self.assertIs(sys.stderr, stderr)
                self.assertEqual(os.environ["TERM"], "dumb")
                self.assertEqual(os.environ["PYTHON_COLORS"], "0")
            else:
                self.assertIsNot(sys.stdout, stdout)
                self.assertIsNot(sys.stderr, stderr)
            if failure is not None:
                raise failure("fictitious handler exit")
            return 7

        argv = ["--plain", "apply"] if plain else ["apply"]
        with (
            patch.dict(os.environ, original, clear=True),
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch("gideon.cli.host_cli.run_apply", side_effect=handler),
        ):
            if failure is None:
                self.assertEqual(main(argv), 7)
            else:
                with self.assertRaises(failure):
                    main(argv)
            self.assertIs(sys.stdout, stdout)
            self.assertIs(sys.stderr, stderr)
            self.assertEqual(dict(os.environ), original)

    def test_run_restores_streams_and_environment_on_every_exit(self) -> None:
        for plain in (False, True):
            for original in ({"TERM": "xterm"}, {"PYTHON_COLORS": "1"}):
                for failure in (None, RuntimeError, KeyboardInterrupt, SystemExit):
                    with self.subTest(plain=plain, original=original, failure=failure):
                        self.assert_run_restores(plain, failure, original)

    def test_plain_suppresses_argparse_colour_even_with_force_color(self) -> None:
        for flag in ("--plain", "--pl"):
            for option, code in (("--help", 0), ("--fixture-unknown", 2)):
                with self.subTest(flag=flag, option=option), patch.dict(os.environ, {"FORCE_COLOR": "1"}):
                    stdout, stderr = FakeTerminal(), FakeTerminal(102)
                    with (
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
                        self.assertRaises(SystemExit) as exit_,
                    ):
                        main([flag, "apply", option])
                    self.assertEqual(exit_.exception.code, code)
                    if code == 0:
                        self.assertIn("usage: gideon apply", stdout.getvalue())
                    else:
                        self.assertIn(option, stderr.getvalue())
                    self.assertNotIn("\x1b", stdout.getvalue() + stderr.getvalue())
                    self.assertEqual(os.environ["TERM"], "xterm")
                    self.assertNotIn("PYTHON_COLORS", os.environ)

    def test_plain_after_the_command_is_a_usage_error(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exit_,
        ):
            main(["apply", "--plain"])
        self.assertEqual(exit_.exception.code, 2)
        self.assertIn("--plain", stderr.getvalue())

    def test_bare_invocation_keeps_both_streams_unwrapped(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)

        def menu(_parser: argparse.ArgumentParser, *, read_attention: object) -> int:
            self.assertIs(sys.stdout, stdout)
            self.assertIs(sys.stderr, stderr)
            self.assertTrue(callable(read_attention))
            return 7

        for argv in ([], ["--plain"]):
            with (
                self.subTest(argv=argv), patch("sys.stdin", FakeTerminal(103)),
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
                patch("gideon.cli.menu.run_menu", side_effect=menu),
            ):
                self.assertEqual(main(argv), 7)

    def test_plain_terminal_menu_matches_term_dumb_without_reading_status(self) -> None:
        rendered = []
        for term, argv in (("xterm", ["--plain"]), ("dumb", [])):
            with self.subTest(term=term, argv=argv):
                stdin, stdout, stderr = FakeTerminal(), FakeTerminal(), FakeTerminal(102)
                stdin.write("q\n")
                stdin.seek(0)
                with (
                    patch.dict(os.environ, {"TERM": term}, clear=True), patch("sys.stdin", stdin),
                    patch("gideon.cli._read_menu_attention") as read,
                    patch("gideon.host.menu.RealHost", return_value=host_without_units()),
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
                ):
                    self.assertEqual(main(argv), 0)
                read.assert_not_called()
                self.assertEqual(stderr.getvalue(), "")
                assert_safe_screen(self, stdout.getvalue())
                rendered.append(stdout.getvalue())
        self.assertEqual(rendered[0], rendered[1])
        self.assertEqual(
            rendered[0], start_screen(numbered=True) + "\nChoose a command by number (? for help, q to quit): \n",
        )

    def test_leaving_after_a_handler_closes_stdout_preserves_the_result(self) -> None:
        stdout, stderr = FakeTerminal(), FakeTerminal(102)

        def handler(_args: argparse.Namespace) -> int:
            self.assertIsNot(sys.stdout, stdout)
            sys.stdout.close()
            return 7

        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch("gideon.cli.host_cli.run_apply", side_effect=handler),
        ):
            self.assertEqual(main(["apply"]), 7)
            self.assertIs(sys.stdout, stdout)
            self.assertIs(sys.stderr, stderr)
            self.assertTrue(stdout.closed)
            self.assertFalse(stderr.closed)


class ApplyTerminalOutput(unittest.TestCase):
    def test_main_arms_only_top_level_apply_on_a_styled_terminal(self) -> None:
        stage = report.StageResult("preconditions", True, "Fictitious inputs are ready.", "")
        plain = report.stage_line(stage) + "\n"

        def emit(_args: argparse.Namespace) -> int:
            report.start_stage(stage.name)
            report.print_stage(stage)
            return 0

        self.addCleanup(report.set_installed_form, report.installed_form())
        for case in ("terminal", "pipe", "plain", "dumb", "child"):
            environment = {"TERM": "dumb" if case == "dumb" else "xterm"}
            if case == "child":
                environment[report.GIDEON_PASSTHROUGH_CHILD] = "1"
            stdout = io.StringIO() if case == "pipe" else FakeTerminal()
            stderr = FakeTerminal(102)
            args = ("--plain", "apply") if case == "plain" else ("apply",)
            with (
                self.subTest(case=case), patch.dict(os.environ, environment, clear=True),
                patch("os.get_terminal_size", return_value=os.terminal_size((80, 24))),
                patch("gideon.host.apply.run_apply", side_effect=emit),
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            ):
                self.assertEqual(main(args, host=host_without_units()), 0)
                self.assertEqual(stderr.getvalue(), "")
                raw = stdout.getvalue()
                if case == "terminal":
                    screen = Screen(raw)
                    self.assertEqual(screen.partial, "")
                    self.assertTrue(all(stage.name in frame for frame in screen.frames))
                    self.assertTrue(screen.frames)
                    self.assertTrue(screen.lines[0].endswith("0s"))
                    self.assertIn("√ applied in", screen.lines[-2])
                    self.assertIn("exit 0", screen.lines[-2])
                    self.assertTrue(screen.lines[-1].startswith("└"))
                else:
                    expected = drawn_output(plain, 80) if case == "child" else plain
                    self.assertEqual(raw, expected)


class UpgradeTerminalOutput(unittest.TestCase):
    def test_main_arms_forward_upgrade_on_an_unmarked_styled_terminal(self) -> None:
        self.assert_upgrade_arming(("upgrade", test_upgrade.HIGHER), upgrade.UPGRADE_STAGES, "upgraded")

    def test_main_arms_rollback_on_an_unmarked_styled_terminal(self) -> None:
        self.assert_upgrade_arming(("upgrade", "--rollback"), upgrade.ROLLBACK_STAGES, "rolled back")

    def assert_upgrade_arming(self, words: tuple[str, ...], stages: tuple[str, ...], outcome: str) -> None:
        stage = report.StageResult(stages[0], True, "The fictitious checkout is ready.", "")
        plain = report.stage_line(stage) + "\n"
        drawing: list[bool] = []

        def emit(_args: argparse.Namespace, *, live: LiveRun) -> int:
            drawing.append(live.drawing)
            report.start_stage(stage.name)
            report.print_stage(stage)
            return 0

        self.addCleanup(report.set_installed_form, report.installed_form())
        for case in ("terminal", "pipe", "plain", "dumb", "child"):
            environment = {"TERM": "dumb" if case == "dumb" else "xterm", "NO_COLOR": "1"}
            if case == "child":
                environment[report.GIDEON_PASSTHROUGH_CHILD] = "1"
            stdout = io.StringIO() if case == "pipe" else FakeTerminal()
            stderr = FakeTerminal(102)
            flags = ("--plain",) if case == "plain" else ()
            with (
                self.subTest(case=case), patch.dict(os.environ, environment, clear=True),
                patch("os.get_terminal_size", return_value=os.terminal_size((80, 24))),
                patch.object(upgrade, "run_upgrade", side_effect=emit),
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            ):
                drawing.clear()
                self.assertEqual(main((*flags, *words), host=host_without_units()), 0)
                self.assertEqual(drawing, [case == "terminal"])
                self.assertEqual(stderr.getvalue(), "")
                raw = stdout.getvalue()
                if case == "terminal":
                    screen = Screen(raw)
                    self.assertEqual(screen.partial, "")
                    self.assertTrue(screen.frames)
                    self.assertTrue(all(f" {stage.name} " in frame for frame in screen.frames))
                    self.assertRegex(screen.lines[0], r"  \d+s$")
                    self.assertIn(f"√ {outcome} in", screen.lines[-2])
                    self.assertIn("exit 0", screen.lines[-2])
                else:
                    expected = drawn_output(plain, 80, colour=False) if case == "child" else plain
                    self.assertEqual(raw, expected)

    def test_rollback_internal_error_keeps_the_plain_upgrade_refusal_prefix(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
            patch.object(upgrade, "run_upgrade", side_effect=RuntimeError("Fictitious rollback fault.")),
        ):
            self.assertEqual(main(("upgrade", "--rollback"), host=host_without_units()), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(
            err.getvalue(),
            "gideon upgrade: internal error: RuntimeError: Fictitious rollback fault. "
            "Fix: Report this with the command's transcript, then retry.\n",
        )


class BackupTerminalOutput(unittest.TestCase):
    """A nested backup prints into its parent's output and never shows live progress of its own."""

    def setUp(self) -> None:
        self.addCleanup(report.set_installed_form, report.installed_form())
        self.enterContext(patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}, clear=True))
        self.enterContext(patch("os.get_terminal_size", return_value=os.terminal_size((100, 24))))

    def test_main_arms_backup_run_only_on_a_styled_terminal_in_the_parent(self) -> None:
        stage = report.StageResult(backup.RUN_STAGES[0], True, "Fictitious backup intent recorded.", "")
        plain = report.stage_line(stage) + "\n"

        def emit(_args: object) -> int:
            report.start_stage(stage.name)
            report.print_stage(stage)
            return 0

        for case in ("terminal", "pipe", "plain", "dumb", "child"):
            environment = {"TERM": "dumb"} if case == "dumb" else {}
            if case == "child":
                environment[report.GIDEON_PASSTHROUGH_CHILD] = "1"
            stdout = io.StringIO() if case == "pipe" else FakeTerminal()
            stderr = FakeTerminal(102)
            flags = ("--plain",) if case == "plain" else ()
            with (
                self.subTest(case=case), patch.dict(os.environ, environment),
                patch.object(backup, "run_backup_run", side_effect=emit),
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            ):
                self.assertEqual(main((*flags, "backup", "run"), host=host_without_units()), 0)
                self.assertEqual(stderr.getvalue(), "")
                raw = stdout.getvalue()
                if case == "terminal":
                    screen = Screen(raw)
                    self.assertEqual(screen.partial, "")
                    self.assertTrue(screen.frames)
                    self.assertTrue(all(f" {stage.name} " in frame for frame in screen.frames))
                    self.assertRegex(screen.lines[0], r"  \d+s$")
                    self.assertIn("√ backup taken in", screen.lines[-2])
                    self.assertIn("exit 0", screen.lines[-2])
                    self.assertTrue(screen.lines[-1].startswith("└"))
                else:
                    expected = drawn_output(plain, 100, colour=False) if case == "child" else plain
                    self.assertEqual(raw, expected)

    def nested_backup_screen(self, *words: str) -> Screen:
        """Run a command whose backup is refused, and check the backup's rows are drawn whole and untimed."""

        stages = (
            report.StageResult(backup.RUN_STAGES[0], True, "Fictitious backup intent recorded.", ""),
            report.StageResult(backup.RUN_STAGES[1], False, "Fictitious snapshot failed.", "Retry the snapshot."),
        )

        def emit(_args: object, **_kwargs: object) -> int:
            for stage in stages:
                report.start_stage(stage.name)
                report.print_stage(stage)
            return 1

        stdout, stderr = FakeTerminal(), FakeTerminal(102)
        with (
            patch.object(backup, "run_backup_run", side_effect=emit),
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
        ):
            self.assertEqual(main(words, host=host_without_units()), 1)
        self.assertEqual(stderr.getvalue(), "")
        raw = stdout.getvalue()
        screen = Screen(raw)
        drawn = Screen(drawn_output("".join(report.stage_line(stage) + "\n" for stage in stages), 100, colour=False))
        at = screen.lines.index(drawn.lines[0])
        self.assertEqual(screen.lines[at:at + len(drawn.lines)], drawn.lines)
        self.assertEqual(screen.partial, "")
        return screen

    def assert_nested_backup_unarmed(self, *words: str) -> None:
        screen = self.nested_backup_screen(*words)
        self.assertEqual(screen.frames, [])
        self.assertFalse(any(line.startswith("┌") for line in screen.lines), screen.lines)

    def test_install_backup_rows_stay_unarmed(self) -> None:
        host = cast(install.InstallHost, test_install.FakeHost())
        defaults = install._default_runners(host, site_path=test_install.EXAMPLE, rendered_dir=test_install.RENDERED)
        runners = test_install.FakeRunners().mapping()
        runners["backup"] = defaults["backup"]
        run_install = partial(
            install.run_install, host=host, site_path=test_install.EXAMPLE,
            runners=runners, audit=test_install.FakeAudit(),
        )
        with patch.object(install, "run_install", side_effect=run_install):
            self.assert_nested_backup_unarmed("install")

    def test_upgrade_keeps_its_own_stage_on_the_line_through_its_backup(self) -> None:
        host = cast(upgrade.UpgradeHost, test_upgrade.FakeHost())
        run_upgrade = partial(
            upgrade.run_upgrade, host=host, site_path=test_upgrade.EXAMPLE,
            checkout=test_upgrade.CHECKOUT, now=test_upgrade.NOW,
        )
        with (
            patch.object(upgrade, "run_upgrade", side_effect=run_upgrade),
            patch.object(upgrade, "_run_current_preflight", return_value=0),
        ):
            screen = self.nested_backup_screen("upgrade", test_upgrade.HIGHER)
        self.assertLessEqual({frame.split()[1] for frame in screen.frames}, set(upgrade.UPGRADE_STAGES))
        self.assertEqual(screen.frames[-1].split()[1], "backup")
        title, = [line for line in screen.lines if line.startswith("┌")]
        self.assertIn("× upgrade stopped at backup", title)

    def test_restore_backup_rows_stay_unarmed(self) -> None:
        run_restore = partial(restore.run_restore, host=test_restore.make_host(running=True), now=test_restore.NOW)
        with patch.object(restore, "run_restore", side_effect=run_restore):
            self.assert_nested_backup_unarmed("restore", "--from", "staging")


class ProvisionList(unittest.TestCase):
    def test_list_prints_registry_names_and_summaries(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["host", "provision", "--list"], host=host_without_units())
        self.assertEqual(code, 0)
        self.assertEqual(
            out.getvalue(),
            "".join(
                f"{step.name}: {step.summary}"
                f"{' [gpu-host-only]' if step.gpu_host_only else ''}"
                f"{' [build-box-only]' if step.build_box_only else ''}\n"
                for step in STEPS
            ),
        )

    def test_provision_help_lists_the_no_gpu_flag(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            main(["host", "provision", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_text = collapsed(out.getvalue())
        self.assertIn(
            "--no-gpu",
            help_text,
        )
        self.assertIn(
            "declare a host without a GPU: the engine is pinned out",
            help_text,
        )
        self.assertIn("--build-box", help_text)
        self.assertIn("declare this host the build box", help_text)
        self.assertIn("KVM, registry, and", help_text)
        self.assertIn("--acknowledge-disruption", help_text)
        self.assertIn(
            "acknowledge that this run may restart or reboot every container on the box, "
            "after the maintenance window is announced",
            help_text,
        )

    def test_provision_modes_are_mutually_exclusive(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            main(["host", "provision", "--no-gpu", "--build-box"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("not allowed with argument", err.getvalue())
