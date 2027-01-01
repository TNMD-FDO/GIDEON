"""The hold writer and list reader over invented matter ids and Postgres replies."""

import contextlib
import io
import subprocess
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from forms_harness import command_form, host_without_units
from test_stores import MIGRATIONS, ROOT, FakeHost

import gideon
from gideon.cli import main
from gideon.evaluation.evalset import ROLE_PATTERN
from gideon.host import audit, keptturns, matterhold, report, site, stack, stores
from gideon.host.render.worker import (
    METRICS_ROLE,
    WORKER_DATABASE_HOST,
    WORKER_DATABASE_NAME,
)

SITE = (Path(__file__).parent / "fixtures/site/second-office.yaml").read_text(encoding="utf-8")
CONFIG = site.load_site_text(SITE).config
assert CONFIG is not None
ZONE = ZoneInfo(CONFIG.office.timezone)
KB = "fixture_matter-2"
ASKER = "support-37"
PRIVATE = "Fictitious private matter name"
START = "2097-07-03T00:12:45Z"
INSTANT = datetime.fromisoformat(START)
LOCAL = INSTANT.astimezone(ZONE).strftime("%Y-%m-%d %H:%M")


def host_for(stdout: str = "", *, code: int = 0, stderr: str = "") -> FakeHost:
    reply = subprocess.CompletedProcess[str]([], code, stdout, stderr)
    return FakeHost(Mock(return_value=reply), {matterhold._SITE_PATH: SITE})


def invoke(host: FakeHost, *flags: str, installed: bool = False) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with (
        command_form(installed),
        patch.object(matterhold, "RealHost", return_value=host),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        code = main(["matters", "hold", *flags], host=host_without_units())
    return code, out.getvalue(), err.getvalue()


class Record(unittest.TestCase):
    def test_asker_vocabulary_matches_the_evaluator_less_unknown_and_the_sql_gate(self) -> None:
        expected = ROLE_PATTERN.pattern.replace("|unknown", "")
        self.assertEqual(matterhold.ASKER_PATTERN.pattern, expected)
        migration = MIGRATIONS[f"{ROOT}/migrations/0105_matter_holds.sql"]
        self.assertIn(f"p_asked_by !~ '^{expected.replace('(?:', '(')}$'", migration)

    def test_one_socket_call_binds_every_value_and_keeps_ids_off_argv(self) -> None:
        self.assertIn(stores.RoleSpec(matterhold.HOLDS_ROLE), stores.ROLE_SPECS)
        host = host_for(f"lifted|{START}\n")
        self.assertEqual(invoke(host, KB, "--asked-by", ASKER, "--lift")[0], 0)
        (argv, sql), = host.calls
        self.assertEqual(argv, tuple(keptturns.psql_argv(
            matterhold._RENDERED_DIR, matterhold.HOLDS_ROLE, keptturns.KEEPER_DATABASE, "-v", "VERBOSITY=sqlstate",
        )))
        assert sql is not None
        run_id = UUID(sql.splitlines()[0].split("'")[1])
        self.assertEqual(run_id.version, 4)
        for name, value in (
            ("v_run_id", str(run_id)), ("v_release", gideon.__version__), ("v_kb_id", KB),
            ("v_act", "lift"), ("v_asked_by", ASKER),
        ):
            self.assertIn(audit.set_variable(name, value), sql)
            self.assertNotIn(value, " ".join(argv))
        self.assertIn(
            "FROM public.matter_hold_record(:'v_run_id'::uuid, :'v_release', :'v_kb_id', :'v_act', :'v_asked_by');",
            sql,
        )
        self.assertIn("held_since AT TIME ZONE 'UTC'", sql)
        self.assertNotIn("name", sql)

    def test_an_omitted_asker_is_null_and_each_run_gets_its_own_id(self) -> None:
        host = host_for(f"set|{START}\n")
        for _ in range(2):
            self.assertEqual(invoke(host, KB)[0], 0)
        self.assertEqual(len(host.calls), 2)
        run_ids = {sql.splitlines()[0] for _, sql in host.calls if sql}
        self.assertEqual(len(run_ids), 2)
        for _, sql in host.calls:
            assert sql is not None
            self.assertIn(audit.set_variable("v_act", "set"), sql)
            self.assertIn(":'v_act', NULL);", sql)
            self.assertNotIn("v_asked_by", sql)

    def test_outcomes_in_both_command_forms(self) -> None:
        for installed in (False, True):
            for word, flags, start, detail in (
                ("set", [], START, f"held since {LOCAL}"),
                ("already_held", [], START, f"already held since {LOCAL}; nothing written"),
                ("lifted", ["--lift"], START, f"hold lifted, held since {LOCAL}"),
                ("not_held", ["--lift"], "", "not held; nothing written"),
            ):
                with self.subTest(installed=installed, word=word):
                    host = host_for(f"{word}|{start}\n")
                    self.assertEqual(invoke(host, KB, *flags, installed=installed), (0, f"matter {KB}: {detail}\n", ""))
            for flags in ([], ["--lift"]):
                with self.subTest(installed=installed, flags=flags):
                    code, out, err = invoke(host_for("no_matter|\n"), KB, *flags, installed=installed)
                    self.assertEqual((code, out), (1, ""))
                    with command_form(installed):
                        self.assertTrue(err.startswith(f"{report.command_name('matters hold')}: no matter has this id."))
                    self.assertIn("knowledge base's id", err)
                    self.assertIn("no file yet has no record to hold", err)

    def test_replies_have_only_the_public_fields_and_reject_free_text(self) -> None:
        host = host_for(f"already_held|{START}\n")
        outcome = matterhold._record(host, matterhold._RENDERED_DIR, KB, False, ASKER)
        self.assertEqual(outcome, matterhold.Outcome(KB, "already_held", INSTANT))
        held = matterhold.HeldMatter(KB, INSTANT)
        for value in (held, outcome):
            self.assertIn(KB, repr(value))
            self.assertNotIn(ASKER, repr(value))
            self.assertNotIn("name", repr(value))
        for invalid in (PRIVATE, "session:fixture", "fixture\n"):
            with self.assertRaises(ValueError):
                matterhold.HeldMatter(invalid, INSTANT)
            with self.assertRaises(ValueError):
                matterhold.Outcome(invalid, "set", INSTANT)
        with self.assertRaises(ValueError):
            matterhold.Outcome(KB, PRIVATE, INSTANT)

    def test_invalid_function_replies_are_one_refusal_with_the_logs_fix(self) -> None:
        for reply in (
            "", "\n", "set", "set|", "already_held|", f"set|{START}\nset|{START}\n", f"set|{START}|extra",
            f"{PRIVATE}|{START}", f"set|{PRIVATE}", "set|2097-02-30T01:02:03Z", "set|2097-01-01T1:02:03Z",
            f"no_matter|{START}", f"not_held|{START}", f"lifted|{START}", "not_held|",
        ):
            with self.subTest(reply=reply):
                host = host_for(reply)
                code, out, err = invoke(host, KB)
                self.assertEqual((code, out, len(host.calls)), (1, "", 1))
                self.assertNotIn(PRIVATE, err)
                self.assertIn(stack.logs_fix(matterhold._RENDERED_DIR, keptturns.POSTGRES_SERVICE), err)


class ListHolds(unittest.TestCase):
    def test_one_ordered_read_as_metrics_and_the_whole_list_in_office_time(self) -> None:
        other = "fixture_matter-3"
        winter = "2097-12-12T03:00:17Z"
        local = datetime.fromisoformat(winter).astimezone(ZONE).strftime("%Y-%m-%d %H:%M")
        for installed in (False, True):
            host = host_for(f"{KB}|{START}\n{other}|{winter}\n")
            self.assertEqual(invoke(host, "--list", installed=installed), (
                0, f"{KB} held since {LOCAL}\n{other} held since {local}\n", "",
            ))
            (argv, sql), = host.calls
            self.assertEqual(argv, tuple(stack.exec_argv(
                matterhold._RENDERED_DIR, WORKER_DATABASE_HOST, "psql", "-U", METRICS_ROLE,
                "-d", WORKER_DATABASE_NAME, "-X", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", "-tA", "-f", "-",
            )))
            assert sql is not None
            self.assertEqual(" ".join(sql.split()), (
                """SELECT kb_id, to_char(held_since AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') """
                "FROM public.held_matters ORDER BY held_since, kb_id;"
            ))
            self.assertEqual(invoke(host_for(), "--list", installed=installed), (0, "no matter is held\n", ""))

    def test_bad_list_rows_discard_even_the_first_good_row(self) -> None:
        for row in (PRIVATE, f"{PRIVATE}|{START}", f"{KB}|", f"{KB}|{PRIVATE}", f"{KB}|{START}|extra"):
            with self.subTest(row=row):
                code, out, err = invoke(host_for(f"{KB}|{START}\n{row}\n"), "--list")
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn(PRIVATE, err)
                self.assertIn("Fix:", err)


class Refusals(unittest.TestCase):
    def test_privilege_arguments_and_site_are_checked_before_any_child(self) -> None:
        for installed in (False, True):
            host = host_for()
            with patch.object(host, "geteuid", return_value=99), command_form(installed):
                code, out, err = invoke(host, "--list", KB, installed=installed)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(report.root_fix("matters hold"), err)
            for flags, fix in (
                ([], "<kb-id>"), (["--lift"], "<kb-id>"), (["--asked-by", ASKER], "<kb-id>"),
                (["--list", KB], "--list alone"), (["--list", "--lift"], "--list alone"),
                (["--list", "--asked-by", ASKER], "--list alone"),
                (["session:fixture"], "frontend"), ([PRIVATE], "frontend"), (["a" * 129], "frontend"),
                ([KB, "--asked-by", PRIVATE], "role ID"), ([KB, "--asked-by", "unknown-1"], "role ID"),
                ([KB, "--asked-by", "fixture-1"], "role ID"), ([KB, "--asked-by", "support-0"], "role ID"),
            ):
                with self.subTest(flags=flags, installed=installed):
                    code, out, err = invoke(host, *flags, installed=installed)
                    self.assertEqual((code, out), (1, ""))
                    self.assertIn("matters hold:", err)
                    self.assertIn(fix, err)
                    self.assertNotIn(PRIVATE, err)
            host.files[matterhold._SITE_PATH] = "office: []"
            code, out, err = invoke(host, "--list", installed=installed)
            self.assertEqual((code, out), (1, ""))
            self.assertIn("site file", err)
            self.assertEqual(host.calls, [])

    def test_missing_timezone_data_refuses_before_writing(self) -> None:
        host = host_for()
        with patch.object(matterhold, "ZoneInfo", side_effect=ZoneInfoNotFoundError):
            code, out, err = invoke(host, KB)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("office.timezone", err)
        self.assertEqual(host.calls, [])

    def test_children_that_fail_or_cannot_start_refuse_once_without_private_diagnostics(self) -> None:
        for flags in ([KB], ["--list"]):
            for failure in (OSError(PRIVATE), subprocess.SubprocessError(PRIVATE), None, "42883", "42P01", "42501"):
                with self.subTest(flags=flags, failure=failure), command_form(False):
                    detail = f"psql:<stdin>:7: ERROR:  {failure}\n{PRIVATE}" if failure else f"{PRIVATE} 42883"
                    host = host_for(f"set|{START}\n", code=3, stderr=detail)
                    if isinstance(failure, Exception):
                        host.respond = Mock(side_effect=failure)
                    code, out, err = invoke(host, *flags)
                    self.assertEqual((code, out, len(host.calls)), (1, "", 1))
                    self.assertNotIn(PRIVATE, err)
                    if failure in ("42P01", "42883"):
                        self.assertIn(report.apply_fix(), err)
                    elif flags == [KB]:
                        self.assertIn(stack.logs_fix(matterhold._RENDERED_DIR, keptturns.POSTGRES_SERVICE), err)
                    else:
                        self.assertIn(report.command("status"), err)
