"""Contracts for the host's shared Research request, row read, and poll."""

import json
import subprocess
import unittest
from collections.abc import Iterator
from uuid import UUID

from test_drillturn import _host
from test_engine_research import Clock

from gideon.api import app
from gideon.evaluation import research_door
from gideon.evaluation.turns import door, doorclient
from gideon.host import engine, stack, turndoor
from gideon.host.render.api import API_SECRET_NAME, API_SERVICE_NAME
from gideon.host.render.engine import ENGINE_PORT
from gideon.turn import turnlog

RENDERED = "/fictitious/rendered"
TEXT = "Fictitious private text about a lavender ledger."
KEY = "fictitious-mounted-door-key"
MESSAGE_ID = "12345678-1234-4abc-8def-123456789abc"
PSQL_ARGV = ["psql", "-d", "fictitious_database", "-tA", "-f", "-"]
COLUMNS = "outcome,\n    source"
ROW = {"outcome": "complete", "source": TEXT}


class WireWords(unittest.TestCase):
    def test_host_constants_match_their_owners(self) -> None:
        self.assertEqual(turndoor.TURN_PATH, app._TURN_PATH)
        self.assertEqual(turndoor.TURN_PATH, research_door.TURN_PATH)
        self.assertEqual(turndoor._DOOR_CLIENT_MODULE, doorclient.__name__)
        self.assertEqual(turndoor.TURN_DEADLINE_SECONDS, research_door.FULL_TURN_TIMEOUT_SECONDS)
        self.assertIs(engine.RUN_TIMEOUT_MARGIN_SECONDS, turndoor.RUN_TIMEOUT_MARGIN_SECONDS)


class Readers(unittest.TestCase):
    def test_object_reads_nested_fields_and_empty_objects(self) -> None:
        value = {"word": "fictitious", "nested": {"number": 1, "values": [None, True]}}
        self.assertEqual(turndoor.read_object(json.dumps(value)), value)
        self.assertEqual(turndoor.read_object("{}"), {})

    def test_object_refuses_invalid_json_and_non_objects(self) -> None:
        for line in (
            '{"word": 1, "word": 2}', '{"nested": {"word": 1, "word": 2}}',
            '{"number": NaN}', '{"number": Infinity}', '{"number": -Infinity}',
            '[]', 'null', '1', 'true', '"fictitious"', '{"broken":', '{} {}', '',
        ):
            with self.subTest(line=line):
                self.assertIsNone(turndoor.read_object(line))

    def test_word_requires_an_ascii_identifier(self) -> None:
        for word in ("fictitious", "_word", "word2", "two_words"):
            with self.subTest(word=word):
                self.assertEqual(turndoor.read_word(word), word)
        for value in ("", "two words", "two-words", "2words", "café", "word\n", None, 1, True):
            with self.subTest(value=value):
                self.assertIsNone(turndoor.read_word(value))

    def test_seconds_requires_a_finite_nonnegative_number(self) -> None:
        for value in (0, 1, 1.25, -0.0):
            with self.subTest(value=value):
                seconds = turndoor.read_seconds(value)
                self.assertEqual(seconds, float(value))
                self.assertIsInstance(seconds, float)
        for invalid in (None, True, False, "1", -1, -0.25, float("nan"), float("inf"), -float("inf"), 10**1000):
            with self.subTest(value=invalid):
                self.assertIsNone(turndoor.read_seconds(invalid))


class Send(unittest.TestCase):
    def test_request_uses_mounted_key_path_and_mints_a_fresh_version_four_id(self) -> None:
        io = _host(TEXT, returncode=doorclient.KEY_FILE_EXIT_CODE, stderr=KEY)
        evidence: dict[str, object] = {"passages": [{"text": TEXT}]}
        one, first = turndoor.send(io, RENDERED, TEXT)
        two, second = turndoor.send(io, RENDERED, TEXT, evidence)
        three, third = turndoor.send(io, RENDERED, TEXT, {})
        self.assertEqual(len({one, two, three}), 3)
        self.assertIs(first, io.run.return_value)
        self.assertIs(second, io.run.return_value)
        self.assertIs(third, io.run.return_value)
        for message_id, body, call in zip(
            (one, two, three),
            (
                {"message": TEXT, "message_id": one},
                {"message": TEXT, "message_id": two, "evidence": evidence},
                {"message": TEXT, "message_id": three, "evidence": {}},
            ),
            io.run.call_args_list, strict=True,
        ):
            with self.subTest(message_id=message_id):
                self.assertEqual(str(UUID(message_id)), message_id)
                self.assertEqual(UUID(message_id).version, 4)
                argv, = call.args
                self.assertEqual(argv, stack.exec_argv(
                    RENDERED, API_SERVICE_NAME, "python3", "-m", doorclient.__name__,
                    f"/run/secrets/{API_SECRET_NAME}", f"http://127.0.0.1:{ENGINE_PORT}{research_door.TURN_PATH}",
                    str(int(research_door.FULL_TURN_TIMEOUT_SECONDS)),
                ))
                self.assertEqual(call.kwargs["input"], json.dumps({"headers": door.identity_headers(), "body": body}))
                self.assertNotIn(KEY, repr(argv))
                self.assertNotIn(KEY, call.kwargs["input"])
                self.assertEqual(
                    call.kwargs["timeout"], research_door.FULL_TURN_TIMEOUT_SECONDS + engine.RUN_TIMEOUT_MARGIN_SECONDS,
                )
        self.assertEqual([call[0] for call in io.method_calls], ["run", "run", "run"])

    def test_unserializable_evidence_returns_only_the_exception_class_without_running(self) -> None:
        for label, value, exception in (
            ("NaN", float("nan"), ValueError),
            ("positive infinity", float("inf"), ValueError),
            ("negative infinity", -float("inf"), ValueError),
            ("set", {TEXT}, TypeError),
        ):
            with self.subTest(label=label):
                io = _host()
                message_id, result = turndoor.send(io, RENDERED, TEXT, {"value": value})
                self.assertEqual(UUID(message_id).version, 4)
                self.assertEqual(result, turndoor.SendFailure(exception.__name__))
                self.assertNotIn(TEXT, repr(result))
                self.assertEqual(io.method_calls, [])

    def test_client_run_failures_return_only_the_exception_class(self) -> None:
        for exception in (
            FileNotFoundError(TEXT),
            subprocess.TimeoutExpired([TEXT], turndoor.TURN_DEADLINE_SECONDS, output=TEXT, stderr=KEY),
            subprocess.CalledProcessError(1, [TEXT], output=TEXT, stderr=KEY),
            UnicodeError(TEXT),
            RecursionError(TEXT),
        ):
            with self.subTest(exception=type(exception).__name__):
                io = _host()
                io.run.side_effect = exception
                _, result = turndoor.send(io, RENDERED, TEXT)
                self.assertEqual(result, turndoor.SendFailure(type(exception).__name__))
                self.assertNotIn(TEXT, repr(result))
                self.assertNotIn(KEY, repr(result))
                self.assertEqual([call[0] for call in io.method_calls], ["run"])


class Row(unittest.TestCase):
    def test_read_binds_the_canonical_id_and_selects_the_supplied_columns(self) -> None:
        io = _host(f"\n{json.dumps(ROW)}\n")
        timeout = turndoor.ROW_WAIT_SECONDS / 2
        self.assertEqual(turndoor.read_row(io, PSQL_ARGV, MESSAGE_ID.upper(), COLUMNS, timeout=timeout), ROW)
        recent = turndoor.TURN_DEADLINE_SECONDS + turndoor.ROW_WAIT_SECONDS
        statement = f"""\\set v_message_id '{MESSAGE_ID}'
SELECT row_to_json(kept) FROM (
    SELECT {COLUMNS}
    FROM public.{turnlog.TURN_LOG_TABLE}
    WHERE message_id = :'v_message_id'
    AND at >= now() - interval '{recent} seconds'
    LIMIT 2
) AS kept;
"""
        io.run.assert_called_once_with(PSQL_ARGV, input=statement, timeout=timeout)
        self.assertNotIn(MESSAGE_ID, repr(io.run.call_args.args[0]))
        self.assertEqual([call[0] for call in io.method_calls], ["run"])

    def test_empty_output_returns_nothing_and_an_omitted_timeout_passes_none(self) -> None:
        io = _host(" \n\t\n")
        self.assertIsNone(turndoor.read_row(io, PSQL_ARGV, MESSAGE_ID, COLUMNS))
        io.run.assert_called_once()
        self.assertIsNone(io.run.call_args.kwargs["timeout"])

    def test_invalid_id_returns_a_failure_without_running(self) -> None:
        io = _host()
        failure = turndoor.read_row(io, PSQL_ARGV, TEXT, COLUMNS)
        self.assertEqual(failure, turndoor.RowFailure("invalid_id"))
        self.assertNotIn(TEXT, repr(failure))
        self.assertEqual(io.method_calls, [])

    def test_run_failure_retains_only_the_kind_and_exception_class(self) -> None:
        for exception in (
            FileNotFoundError(TEXT),
            subprocess.TimeoutExpired(PSQL_ARGV, turndoor.ROW_WAIT_SECONDS, output=TEXT, stderr=KEY),
            UnicodeError(TEXT),
        ):
            with self.subTest(exception=type(exception).__name__):
                io = _host()
                io.run.side_effect = exception
                failure = turndoor.read_row(io, PSQL_ARGV, MESSAGE_ID, COLUMNS)
                self.assertEqual(failure, turndoor.RowFailure("could_not_run", type(exception).__name__))
                self.assertNotIn(TEXT, repr(failure))
                self.assertNotIn(KEY, repr(failure))
                io.run.assert_called_once()

    def test_failed_row_reads_retain_only_the_kind_and_exit_code(self) -> None:
        line = json.dumps(ROW)
        for returncode, stdout, failure in (
            (1, line, turndoor.RowFailure("nonzero_exit", 1)),
            (0, f"{line}\n{line}", turndoor.RowFailure("multiple_rows")),
            (0, TEXT, turndoor.RowFailure("unreadable_row")),
            (0, f'{{"word": "{TEXT}", "word": "{KEY}"}}', turndoor.RowFailure("unreadable_row")),
        ):
            with self.subTest(kind=failure.kind):
                io = _host(stdout, returncode=returncode, stderr=KEY)
                result = turndoor.read_row(io, PSQL_ARGV, MESSAGE_ID, COLUMNS)
                self.assertEqual(result, failure)
                self.assertNotIn(TEXT, repr(result))
                self.assertNotIn(KEY, repr(result))
                io.run.assert_called_once()


class Poll(unittest.TestCase):
    def setUp(self) -> None:
        self.io = _host()
        self.clock = Clock()

    def _read(self, remaining: float) -> dict[str, object] | turndoor.RowFailure | None:
        return turndoor.read_row(self.io, PSQL_ARGV, MESSAGE_ID, COLUMNS, timeout=remaining)

    def test_absent_row_reads_and_sleeps_until_the_bound(self) -> None:
        wait, spacing = turndoor.ROW_WAIT_SECONDS, turndoor.ROW_POLL_SECONDS
        started = self.clock.read()
        self.assertIsNone(turndoor.poll(self._read, self.clock.sleep, self.clock.read))
        timeouts = list(range(wait, 0, -spacing))
        self.assertEqual([call.kwargs["timeout"] for call in self.io.run.call_args_list], timeouts)
        self.assertEqual(self.clock.sleeps, [min(spacing, remaining) for remaining in timeouts])
        self.assertEqual(self.clock.read(), started + wait)

    def test_last_sleep_is_limited_to_the_time_left(self) -> None:
        wait, spacing = turndoor.ROW_WAIT_SECONDS, turndoor.ROW_POLL_SECONDS
        started = self.clock.read()

        def replies() -> Iterator[subprocess.CompletedProcess[str]]:
            self.clock.now = started + wait - spacing / 2
            yield subprocess.CompletedProcess(PSQL_ARGV, 0, "", "")

        self.io.run.side_effect = replies()
        self.assertIsNone(turndoor.poll(self._read, self.clock.sleep, self.clock.read))
        self.assertEqual([call.kwargs["timeout"] for call in self.io.run.call_args_list], [wait])
        self.assertEqual(self.clock.sleeps, [spacing / 2])
        self.assertEqual(self.clock.read(), started + wait)

    def test_row_returned_at_the_bound_is_read_without_another_poll(self) -> None:
        wait, spacing = turndoor.ROW_WAIT_SECONDS, turndoor.ROW_POLL_SECONDS
        started = self.clock.read()

        def replies() -> Iterator[subprocess.CompletedProcess[str]]:
            yield subprocess.CompletedProcess(PSQL_ARGV, 0, "", "")
            self.clock.now = started + wait
            yield subprocess.CompletedProcess(PSQL_ARGV, 0, json.dumps(ROW), "")

        self.io.run.side_effect = replies()
        self.assertEqual(turndoor.poll(self._read, self.clock.sleep, self.clock.read), ROW)
        self.assertEqual([call.kwargs["timeout"] for call in self.io.run.call_args_list], [wait, wait - spacing])
        self.assertEqual(self.clock.sleeps, [spacing])
        self.assertEqual(self.clock.read(), started + wait)

    def test_failure_ends_the_poll_without_another_read_or_sleep(self) -> None:
        wait, spacing = turndoor.ROW_WAIT_SECONDS, turndoor.ROW_POLL_SECONDS
        self.io.run.side_effect = (subprocess.CompletedProcess(PSQL_ARGV, 0, "", ""), FileNotFoundError(TEXT))
        self.assertEqual(
            turndoor.poll(self._read, self.clock.sleep, self.clock.read),
            turndoor.RowFailure("could_not_run", FileNotFoundError.__name__),
        )
        self.assertEqual([call.kwargs["timeout"] for call in self.io.run.call_args_list], [wait, wait - spacing])
        self.assertEqual(self.clock.sleeps, [spacing])

    def test_query_time_counts_only_when_the_supplied_clock_counts_it(self) -> None:
        wait, spacing = turndoor.ROW_WAIT_SECONDS, turndoor.ROW_POLL_SECONDS
        query_seconds = spacing / 2
        for count_query_time in (True, False):
            with self.subTest(count_query_time=count_query_time):
                self.io.reset_mock()
                wall, sleep_count = Clock(), Clock()
                clock = wall if count_query_time else sleep_count

                def sleep(seconds: float, wall: Clock = wall, sleep_count: Clock = sleep_count) -> None:
                    wall.sleep(seconds)
                    sleep_count.sleep(seconds)

                def replies(wall: Clock = wall) -> Iterator[subprocess.CompletedProcess[str]]:
                    wall.now += query_seconds
                    yield subprocess.CompletedProcess(PSQL_ARGV, 0, "", "")
                    yield subprocess.CompletedProcess(PSQL_ARGV, 0, json.dumps(ROW), "")

                self.io.run.side_effect = replies()
                self.assertEqual(turndoor.poll(self._read, sleep, clock.read), ROW)
                spent = query_seconds if count_query_time else 0
                self.assertEqual(
                    [call.kwargs["timeout"] for call in self.io.run.call_args_list], [wait, wait - spacing - spent],
                )
                self.assertEqual(sleep_count.sleeps, [spacing])
